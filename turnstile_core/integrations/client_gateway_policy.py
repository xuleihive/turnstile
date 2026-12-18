from __future__ import annotations

import base64
import re
from collections.abc import Sequence
from copy import deepcopy
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID
from xml.etree import ElementTree as ET

from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicNumbers

from ..domain.client_gateway import gateway_token_audience
from .apim_policy_components import (
    component_digest,
    expression_token_spans,
    expression_tokens,
    parse_policy,
    serialize_policy,
)
from .budget_delegation_headers import DELEGATION_ENCODING_HEADER, delegation_metadata_variable

_IDENTITY_HEADERS = {
    "x-user-id": "person_id", "x-user-name": "user_name",
    "x-org-id": "organization_id", "x-org-name": "organization_name",
    "x-department-id": "department_id", "x-department-name": "department_name",
}
_NAME_SNAPSHOTS = {
    "x-user-name": "telemetryUser",
    "x-org-name": "telemetryOrganization",
    "x-department-name": "telemetryDepartment",
}


def _legacy_name_snapshot(header: str, delegated_metadata: bool = False) -> str:
    claim = _IDENTITY_HEADERS[header]
    fallback = f'context.Request.Headers.GetValueOrDefault("{header}", "unattributed")'
    if delegated_metadata:
        fallback = ('context.Variables.GetValueOrDefault<string>("'
                    + delegation_metadata_variable(header) + '", ' + fallback + ')')
    return ('@(context.Variables.GetValueOrDefault<bool>("gatewayUserGrantAllowed", false) ? '
            '((Jwt)context.Variables["budgetDelegationToken"]).Claims.'
            f'GetValueOrDefault("{claim}", "") : {fallback})')


def _name_snapshot(header: str, parent_value: str) -> str:
    allowed = 'context.Variables.GetValueOrDefault<bool>("gatewayUserGrantAllowed", false)'
    claim = ('((Jwt)context.Variables["budgetDelegationToken"]).Claims.'
             f'GetValueOrDefault("{_IDENTITY_HEADERS[header]}", "")')
    if parent_value.startswith("@(") and parent_value.endswith(")"):
        return f'@({allowed} ? {claim} : (' + parent_value[2:-1] + '))'
    if parent_value.startswith("@{") and parent_value.endswith("}"):
        return f'@{{ if ({allowed}) {{ return {claim}; }}' + parent_value[2:-1] + '}'
    raise ValueError("User gateway name snapshot requires a parent policy expression")


def _without_name_snapshot(header: str, value: str) -> str | None:
    spans = expression_token_spans(value)
    tokens = tuple(token for token, _, _ in spans)
    for empty, suffix, opening, closing in (
        ("@()", (")", ")"), "@(", ")"),
        ("@{}", ("}",), "@{", "}"),
    ):
        prefix = expression_tokens(_name_snapshot(header, empty))[:-len(suffix)]
        if (len(tokens) > len(prefix) + len(suffix) and tokens[:len(prefix)] == prefix
            and tokens[-len(suffix):] == suffix):
            original = value[spans[len(prefix)][1]:spans[-len(suffix)][1]].strip()
            return opening + original + closing
    return None


GATEWAY_USER_SUBSCRIPTION = (
    '@(context.Subscription != null && System.Text.RegularExpressions.Regex.IsMatch('
    'context.Subscription.Id.Split(\'/\').Last(), "^turnstile-user-[a-f0-9]{32}$"))'
)
GATEWAY_USER_TOKEN_INVALID = (
    '@(((Jwt)context.Variables["budgetDelegationToken"]).Algorithm != "RS256"'
    ' || ((Jwt)context.Variables["budgetDelegationToken"]).Type != "at+jwt")'
)

GATEWAY_USER_PHYSICAL_MODEL = '''@{
    try {
        var model = context.Request.Body.As<JObject>(true)["model"];
        return model?.Type == JTokenType.String ? (string)model : "";
    } catch { return ""; }
}'''

_APPLICATION_MODEL_PREFIX = '''@{
    if ((bool)context.Variables["gatewayUserPresented"]) {
        return ((string)context.Variables["selectedBudgetModelKey"]).Trim().ToLowerInvariant();
    }
'''


def _without_application_model_prefix(value: str) -> str:
    prefix = expression_tokens(_APPLICATION_MODEL_PREFIX)
    tokens = expression_token_spans(value)
    if tuple(token for token, _, _ in tokens[:len(prefix)]) == prefix:
        return "@{" + value[tokens[len(prefix) - 1][2]:]
    return value


GATEWAY_USER_BODY = '''@{
    try {
        var body = context.Request.Body.As<JObject>(preserveContent: true);
        var token = (Jwt)context.Variables["budgetDelegationToken"];
        var person = token.Claims.GetValueOrDefault("person_id", "");
        if (context.Operation.Id == "anthropic-messages"
            || context.Operation.Id == "anthropic-count-tokens") {
            var metadata = body["metadata"] as JObject ?? new JObject();
            using (var digest = System.Security.Cryptography.SHA256.Create()) {
                metadata["user_id"] = BitConverter.ToString(
                    digest.ComputeHash(Encoding.UTF8.GetBytes(person)))
                    .Replace("-", "").ToLowerInvariant();
            }
            body["metadata"] = metadata;
            body.Remove("user");
        } else { body["user"] = person; }
        return body.ToString(Newtonsoft.Json.Formatting.None);
    } catch { return ""; }
}'''

GATEWAY_USER_GRANT_ALLOWED = """@{
    try {
        var token = context.Variables.GetValueOrDefault<Jwt>("budgetDelegationToken", null);
        var response = context.Variables.GetValueOrDefault<IResponse>("gatewayUserGrantRead", null);
        if (token == null || response == null || response.StatusCode != 200) { return false; }
        var entity = response.Body.As<JObject>(preserveContent: true);
        var gateway = token.Claims.GetValueOrDefault("gateway_profile_id", "");
        var grantId = token.Claims.GetValueOrDefault("grant_id", "");
        if (context.Subscription == null || context.Subscription.Id.Split('/').Last()
            != token.Claims.GetValueOrDefault("apim_subscription_id", "")) { return false; }
        if ((string)entity["PartitionKey"] != "client-user|" + gateway
            || (string)entity["RowKey"] != "G|" + grantId
            || entity["Document"]?.Type != JTokenType.String) { return false; }
        var grant = JObject.Parse((string)entity["Document"]);
        if (grant["version"]?.Type != JTokenType.Integer || (long)grant["version"] != 1L
            || grant["active"]?.Type != JTokenType.Boolean || !(bool)grant["active"]
            || (grant["expires_at"]?.Type != JTokenType.String
                && grant["expires_at"]?.Type != JTokenType.Date)) { return false; }
        DateTimeOffset expires;
        if (grant["expires_at"].Type == JTokenType.Date) {
            expires = new DateTimeOffset(grant["expires_at"].Value<DateTime>());
        } else if (!DateTimeOffset.TryParse((string)grant["expires_at"], out expires)) {
            return false;
        }
        if (expires <= DateTimeOffset.UtcNow) { return false; }
        var identity = grant["identity"] as JObject;
        if (identity == null) { return false; }
        var scope = token.Claims.GetValueOrDefault("scp", "");
        if (scope != "Model.Invoke" && scope != "Model.Invoke.Images") { return false; }
        if (scope == "Model.Invoke.Images") {
            long imageRevision;
            var imageClaim = token.Claims.GetValueOrDefault("image_revision", "");
            var imageExpiry = grant["image_expires_at"];
            DateTimeOffset imageExpires;
            if (context.Operation.Id != "images-generations"
                || grant["image_revision"]?.Type != JTokenType.Integer
                || (long)grant["image_revision"] < 1L
                                || !long.TryParse(imageClaim, out imageRevision)
                                || imageRevision != (long)grant["image_revision"]
                                || imageExpiry == null) {
                            return false;
                        }
            if (imageExpiry.Type == JTokenType.Date) {
                imageExpires = new DateTimeOffset(imageExpiry.Value<DateTime>());
                        } else {
                            if (imageExpiry.Type != JTokenType.String) { return false; }
                            var imageExpiryText = (string)imageExpiry;
                            if (!DateTimeOffset.TryParse(imageExpiryText, out imageExpires)) {
                                return false;
                            }
                        }
            if (imageExpires <= DateTimeOffset.UtcNow) { return false; }
        }
        var fields = new[] { "user_id", "person_id", "grant_id", "installation_id",
            "gateway_profile_id", "application_id", "subscription_id", "apim_subscription_id",
            "organization_id", "department_id", "role",
            "user_name", "organization_name", "department_name" };
        foreach (var field in fields) {
            var expected = identity[field];
            if (expected?.Type != JTokenType.String || string.IsNullOrWhiteSpace((string)expected)
                || ((string)expected).Length > 255
                || ((string)expected).Any(character => char.IsControl(character))
                || (string)expected != token.Claims.GetValueOrDefault(field, "")) { return false; }
        }
        if ((string)identity["role"] != "owner" && (string)identity["role"] != "member") {
            return false;
        }
        var versions = new[] { "permission_revision", "user_revision", "grant_revision" };
        foreach (var field in versions) {
            var expected = identity[field];
            long actual;
            if (expected?.Type != JTokenType.Integer || (long)expected < 0L
                || (field != "permission_revision" && (long)expected == 0L)
                || !long.TryParse(token.Claims.GetValueOrDefault(field, ""), out actual)
                || (long)expected != actual) { return false; }
        }
        if (context.Request.Method == "POST") {
            var allowedModels = grant["role_allowed_models"] as JArray;
            if (allowedModels == null
                || allowedModels.Any(alias => alias.Type != JTokenType.String)) {
                return false;
            }
            JObject body = null;
            try { body = context.Request.Body.As<JObject>(preserveContent: true); }
            catch { }
            if (body?["model"]?.Type == JTokenType.String
                && !allowedModels.Any(alias => (string)alias == (string)body["model"])) {
                return false;
            }
        }
        return token.Subject == (string)identity["user_id"]
            && token.Claims.GetValueOrDefault("sid", "") == (string)identity["grant_id"];
    } catch { return false; }
}"""


def _header(parent: ET.Element, name: str, value: str) -> None:
    node = ET.SubElement(parent, "set-header", {"name": name, "exists-action": "override"})
    ET.SubElement(node, "value").text = value


def gateway_user_authentication(
    issuer: str, gateway_profile_id: UUID, public_keys: Sequence[dict[str, Any]],
    *, jwt_only: bool = False, gateway_url: str | None = None,
) -> tuple[ET.Element, ET.Element]:
    if not public_keys:
        raise ValueError("User gateway authentication requires a public signing key")
    key_ids = set()
    for public in public_keys:
        if (
            set(public) != {"kty", "n", "e", "kid", "use", "alg"}
            or public["kty"] != "RSA" or public["alg"] != "RS256" or public["use"] != "sig"
            or not isinstance(public["kid"], str) or not public["kid"]
            or public["kid"] in key_ids
            or not isinstance(public["n"], str) or not isinstance(public["e"], str)
        ):
            raise ValueError("User gateway signing keys require distinct public RS256 identities")
        modulus = int.from_bytes(base64.urlsafe_b64decode(
            public["n"] + "=" * (-len(public["n"]) % 4),
        ))
        exponent = int.from_bytes(base64.urlsafe_b64decode(
            public["e"] + "=" * (-len(public["e"]) % 4),
        ))
        key = RSAPublicNumbers(exponent, modulus).public_key()
        if key.key_size < 2048:
            raise ValueError("User gateway signing keys require at least 2048-bit RSA")
        key_ids.add(public["kid"])
    validator = ET.Element("validate-jwt", {
        "header-name": "Authorization", "require-scheme": "Bearer",
        "output-token-variable-name": "budgetDelegationToken",
        "require-expiration-time": "true", "require-signed-tokens": "true",
        "clock-skew": "5", "failed-validation-httpcode": "401",
        "failed-validation-error-message": "Invalid user gateway token",
    })
    signing = ET.SubElement(validator, "issuer-signing-keys")
    for public in public_keys:
        ET.SubElement(signing, "key", {"id": public["kid"], "n": public["n"], "e": public["e"]})
    ET.SubElement(ET.SubElement(validator, "audiences"), "audience").text = (
        gateway_token_audience(
            gateway_profile_id, jwt_only=jwt_only, gateway_url=gateway_url,
        )
    )
    ET.SubElement(ET.SubElement(validator, "issuers"), "issuer").text = issuer
    required = ET.SubElement(validator, "required-claims")
    scope = ET.SubElement(required, "claim", {"name": "scp", "match": "any", "separator": " "})
    for value in ("Model.Invoke", "Model.Invoke.Images"):
        ET.SubElement(scope, "value").text = value
    claim = ET.SubElement(required, "claim", {"name": "gateway_profile_id", "match": "all"})
    ET.SubElement(claim, "value").text = str(gateway_profile_id)
    if jwt_only:
        claim = ET.SubElement(
            required, "claim", {"name": "credential_version", "match": "all"},
        )
        ET.SubElement(claim, "value").text = "2"
    verification = ET.Element("choose")
    denied = ET.SubElement(verification, "when", {"condition": GATEWAY_USER_TOKEN_INVALID})
    rejection = ET.SubElement(denied, "return-response")
    ET.SubElement(rejection, "set-status", {"code": "401", "reason": "Unauthorized"})
    _header(rejection, "Content-Type", "application/json")
    ET.SubElement(rejection, "set-body").text = '{"error":"Invalid user gateway token"}'
    return validator, verification


def compose_gateway_user_policy(
    source: str,
    *,
    issuer: str,
    gateway_profile_id: UUID,
    public_keys: Sequence[dict[str, Any]],
    ledger_endpoint: str,
    ledger_table: str,
) -> str:
    endpoint = urlsplit(ledger_endpoint)
    if (
        endpoint.scheme != "https" or not endpoint.netloc or endpoint.username or endpoint.password
        or endpoint.path not in {"", "/"} or endpoint.query or endpoint.fragment
        or not ledger_table.isascii() or not ledger_table.isalnum()
    ):
        raise ValueError("User gateway authorization requires its trusted Table endpoint")
    root = parse_policy(source)
    inbound = root.find("inbound")
    if inbound is None:
        raise ValueError("APIM inbound policy is missing")
    if root.find(".//set-variable[@name='gatewayUserPolicyVersion']") is not None:
        raise ValueError("Direct user gateway policy is already installed")
    delegated = inbound.find("set-variable[@name='budgetDelegatedPerson']")
    presented = inbound.find("set-variable[@name='budgetDelegationPresented']")
    if (delegated is None or delegated.get("value") != "@(false)" or presented is None
        or list(inbound).index(delegated) >= list(inbound).index(presented)):
        raise ValueError("User gateway authorization requires the existing execution budget parent")
    if inbound.find("set-variable[@name='availabilityProtocolVersion']") is None:
        raise ValueError(
            "User gateway authorization requires existing model availability admission",
        )
    version = ET.Element("set-variable", {"name": "gatewayUserPolicyVersion", "value": "@(2)"})
    selected = ET.Element("set-variable", {
        "name": "gatewayUserPresented", "value": GATEWAY_USER_SUBSCRIPTION,
    })
    authentication = ET.Element("choose")
    branch = ET.SubElement(authentication, "when", {"condition": (
        '@((bool)context.Variables["gatewayUserPresented"])'
    )})
    branch.extend(gateway_user_authentication(issuer, gateway_profile_id, public_keys))
    _header(branch, "x-model-id", (
        '@(context.Variables.GetValueOrDefault<string>("gatewayUserRouterModel", ""))'
    ))
    ET.SubElement(branch, "set-header", {"name": "x-hive-model", "exists-action": "delete"})
    application_model = root.find(".//set-variable[@name='applicationRequestedModel']")
    if application_model is None or not application_model.get("value", "").startswith("@{"):
        raise ValueError("User gateway authorization requires application model admission")
    application_model.set(
        "value", _APPLICATION_MODEL_PREFIX + application_model.attrib["value"][2:],
    )
    grant_guard = ET.Element("choose")
    grant_branch = ET.SubElement(grant_guard, "when", {"condition": (
        '@((bool)context.Variables["gatewayUserPresented"])'
    )})
    read = ET.SubElement(grant_branch, "send-request", {
        "mode": "new", "response-variable-name": "gatewayUserGrantRead",
        "timeout": "2", "ignore-error": "true",
    })
    ET.SubElement(read, "set-url").text = (
        '@{ var token = (Jwt)context.Variables["budgetDelegationToken"];'
        ' var partition = "client-user|"'
        ' + token.Claims.GetValueOrDefault("gateway_profile_id", "");'
        ' var row = "G|" + token.Claims.GetValueOrDefault("grant_id", "");'
        f' return "{ledger_endpoint.rstrip("/")}/{ledger_table}'
        '(PartitionKey=\\u0027" + Uri.EscapeDataString(partition)'
        ' + "\\u0027,RowKey=\\u0027" + Uri.EscapeDataString(row) + "\\u0027)"; }'
    )
    ET.SubElement(read, "set-method").text = "GET"
    _header(read, "x-ms-version", "2020-12-06")
    _header(read, "Accept", "application/json;odata=nometadata")
    ET.SubElement(read, "authentication-managed-identity", {
        "resource": "https://storage.azure.com/",
    })
    ET.SubElement(grant_branch, "set-variable", {
        "name": "gatewayUserGrantAllowed", "value": GATEWAY_USER_GRANT_ALLOWED,
    })
    check = ET.SubElement(grant_branch, "choose")
    denied = ET.SubElement(check, "when", {"condition": (
        '@(!(bool)context.Variables["gatewayUserGrantAllowed"])'
    )})
    response = ET.SubElement(denied, "return-response")
    ET.SubElement(response, "set-status", {"code": "403", "reason": "Forbidden"})
    _header(response, "Content-Type", "application/json")
    ET.SubElement(response, "set-body").text = (
        '{"error":"User gateway authorization is unavailable"}'
    )
    bodies = ET.SubElement(grant_branch, "choose")
    post = ET.SubElement(bodies, "when", {"condition": '@(context.Request.Method == "POST")'})
    ET.SubElement(post, "set-variable", {"name": "gatewayUserBody", "value": GATEWAY_USER_BODY})
    malformed = ET.SubElement(ET.SubElement(post, "choose"), "when", {"condition": (
        '@(string.IsNullOrEmpty((string)context.Variables["gatewayUserBody"]))'
    )})
    rejected = ET.SubElement(malformed, "return-response")
    ET.SubElement(rejected, "set-status", {"code": "400", "reason": "Bad Request"})
    _header(rejected, "Content-Type", "application/json")
    ET.SubElement(rejected, "set-body").text = '{"error":"A JSON model request is required"}'
    ET.SubElement(post, "set-body").text = '@((string)context.Variables["gatewayUserBody"])'
    ET.SubElement(branch, "set-variable", {"name": "budgetDelegatedPerson", "value": "@(true)"})
    ET.SubElement(branch, "set-variable", {
        "name": "userBudgetEnforce", "value": (
            '@(context.Request.Headers.GetValueOrDefault('
            '"x-turnstile-personal-budget-enforce", "") == "true")'
        ),
    })
    for header, claim in _IDENTITY_HEADERS.items():
        value = ('((Jwt)context.Variables["budgetDelegationToken"]).Claims.'
                 f'GetValueOrDefault("{claim}", "")')
        if header in _NAME_SNAPSHOTS:
            ET.SubElement(branch, "set-variable", {
                "name": _NAME_SNAPSHOTS[header], "value": f"@({value})",
            })
            value = f'(string)context.Variables["{_NAME_SNAPSHOTS[header]}"]'
        _header(branch, header, f'@(Uri.EscapeDataString({value}))'
                if header in _NAME_SNAPSHOTS else f'@({value})')
        if header in _NAME_SNAPSHOTS:
            snapshot = inbound.find(f"set-variable[@name='{_NAME_SNAPSHOTS[header]}']")
            if snapshot is not None:
                snapshot.set("value", _name_snapshot(header, snapshot.attrib["value"]))
    _header(branch, "x-request-source", "aigateway-user")
    for header in (
        "Authorization", "x-turnstile-client-context", "x-turnstile-delegation-token",
        DELEGATION_ENCODING_HEADER,
    ):
        ET.SubElement(branch, "set-header", {"name": header, "exists-action": "delete"})
    position = list(inbound).index(delegated) + 1
    employee = next((
        node for node in inbound.findall("./choose/when")
        if node.find("set-variable[@name='employeeName']") is not None
    ), None)
    if employee is None:
        raise ValueError(
            "User gateway authorization requires the reviewed person authentication branch",
        )
    if inbound.find("set-variable[@name='storageRouteAbi']") is not None:
        employee.append(grant_guard)
    else:
        from .apim_model_availability import _admission_locations

        admission = next(
            anchor for branch, anchor in _admission_locations(root) if branch is employee
        )
        employee.insert(list(employee).index(admission) - 1, grant_guard)
    for offset, node in enumerate((version, selected, authentication)):
        inbound.insert(position + offset, node)
    return serialize_policy(root)


def split_verified_gateway_user_policy(source: str) -> tuple[str, dict[str, Any] | None]:
    root = parse_policy(source)
    markers = root.findall(".//set-variable[@name='gatewayUserPolicyVersion']")
    if not markers:
        return source, None
    inbound = root.find("inbound")
    if (inbound is None or len(markers) != 1 or markers[0] not in list(inbound)
        or markers[0].get("value") not in {"@(1)", "@(2)"}):
        raise ValueError("User gateway policy marker changed")
    grants = root.findall(".//set-variable[@name='gatewayUserGrantAllowed']")
    if len(grants) != 1:
        raise ValueError("User gateway revocation guard is incomplete")
    legacy_allowed = GATEWAY_USER_GRANT_ALLOWED.replace(
        "character => char.IsControl(character)", "char.IsControl",
    )
    if expression_tokens(grants[0].get("value", "")) == expression_tokens(legacy_allowed):
        grants[0].set("value", GATEWAY_USER_GRANT_ALLOWED)
    digest = component_digest(root)
    position = list(inbound).index(markers[0])
    nodes = list(inbound)[position:position + 3]
    if len(nodes) != 3:
        raise ValueError("User gateway authentication is incomplete")
    validator = nodes[2].find(
        "./when/validate-jwt[@output-token-variable-name='budgetDelegationToken']",
    )
    read_url = root.findtext(
        ".//send-request[@response-variable-name='gatewayUserGrantRead']/set-url", "",
    )
    location = re.search(r'\breturn\s*"(https://[^"()]+)/([A-Za-z0-9]+)\(PartitionKey=', read_url)
    if validator is None or location is None:
        raise ValueError("User gateway authentication binding is incomplete")
    audience = validator.findtext("audiences/audience", "")
    audience_prefix = "urn:turnstile:gateway:"
    if not audience.startswith(audience_prefix):
        raise ValueError("User gateway audience changed")
    keys = []
    for key in validator.findall("issuer-signing-keys/key"):
        if set(key.attrib) != {"id", "n", "e"} or (key.text or "").strip():
            raise ValueError("User gateway public key changed")
        keys.append({"kty": "RSA", "alg": "RS256", "use": "sig", "kid": key.attrib["id"],
                     "n": key.attrib["n"], "e": key.attrib["e"]})
    configuration: dict[str, Any] = {
        "issuer": validator.findtext("issuers/issuer", ""),
        "gateway_profile_id": UUID(audience[len(audience_prefix):]), "public_keys": keys,
        "ledger_endpoint": location[1], "ledger_table": location[2],
    }
    parents = {child: parent for parent in root.iter() for child in parent}
    grant_guard = parents[parents[grants[0]]]
    parents[grant_guard].remove(grant_guard)
    for node in nodes:
        inbound.remove(node)
    application_model = root.find(".//set-variable[@name='applicationRequestedModel']")
    if application_model is not None:
        application_model.set(
            "value", _without_application_model_prefix(application_model.attrib["value"]),
        )
    original_snapshots = {}
    legacy_snapshots = set()
    for header, name in _NAME_SNAPSHOTS.items():
        snapshot = inbound.find(f"set-variable[@name='{name}']")
        if snapshot is not None:
            original_snapshots[name] = snapshot.attrib["value"]
            tokens = expression_tokens(snapshot.attrib["value"])
            parent_value = _without_name_snapshot(header, snapshot.attrib["value"])
            if parent_value is not None:
                snapshot.set("value", parent_value)
            elif tokens == expression_tokens(_legacy_name_snapshot(header)):
                legacy_snapshots.add(name)
                snapshot.set("value", '@(context.Request.Headers.GetValueOrDefault('
                             f'"{header}", "unattributed"))')
            elif tokens == expression_tokens(_legacy_name_snapshot(header, True)):
                legacy_snapshots.add(name)
                snapshot.set("value", '@(context.Variables.GetValueOrDefault<string>("'
                             + delegation_metadata_variable(header)
                             + '", context.Request.Headers.GetValueOrDefault('
                             f'"{header}", "unattributed")))')
    base = serialize_policy(root)
    rebuilt = compose_gateway_user_policy(base, **configuration)
    if component_digest(parse_policy(rebuilt)) != digest:
        legacy = parse_policy(rebuilt)
        legacy_marker = legacy.find(".//set-variable[@name='gatewayUserPolicyVersion']")
        assert legacy_marker is not None
        legacy_marker.set("value", "@(1)")
        branch = legacy.find("./inbound/choose/when/validate-jwt/..")
        assert branch is not None
        for node in list(branch):
            if (node.tag == "set-variable" and node.get("name") == "gatewayUserPhysicalModel"
                or node.tag == "set-header" and node.get("name") in {"x-model-id", "x-hive-model"}):
                branch.remove(node)
        application_model = legacy.find(".//set-variable[@name='applicationRequestedModel']")
        if application_model is not None:
            application_model.set(
                "value", _without_application_model_prefix(application_model.attrib["value"]),
            )
        verified = False
        candidates = []
        for candidate in (parse_policy(rebuilt), legacy):
            candidates.append(candidate)
            previous = deepcopy(candidate)
            previous_branch = previous.find("./inbound/choose/when/validate-jwt/..")
            assert previous_branch is not None
            for header, name in _NAME_SNAPSHOTS.items():
                capture = previous_branch.find(f"set-variable[@name='{name}']")
                assert capture is not None
                previous_branch.remove(capture)
                value = previous_branch.find(f"set-header[@name='{header}']/value")
                assert value is not None
                value.text = (
                    '@(Uri.EscapeDataString(((Jwt)context.Variables["budgetDelegationToken"]).Claims.'
                    f'GetValueOrDefault("{_IDENTITY_HEADERS[header]}", "")))'
                )
            candidates.append(previous)
        for candidate in candidates:
            if component_digest(candidate) == digest:
                verified = True
                break
            for name in legacy_snapshots:
                snapshot = candidate.find(f"./inbound/set-variable[@name='{name}']")
                assert snapshot is not None
                snapshot.set("value", original_snapshots[name])
            if component_digest(candidate) == digest:
                verified = True
                break
            branch = candidate.find("./inbound/choose/when/validate-jwt/..")
            assert branch is not None
            for header, name in _NAME_SNAPSHOTS.items():
                value = branch.find(f"set-header[@name='{header}']/value")
                assert value is not None
                value.text = ('@(((Jwt)context.Variables["budgetDelegationToken"]).Claims.'
                              f'GetValueOrDefault("{_IDENTITY_HEADERS[header]}", ""))')
                snapshot = candidate.find(f"./inbound/set-variable[@name='{name}']")
                if snapshot is not None:
                    snapshot.set("value", original_snapshots[name])
            if component_digest(candidate) == digest:
                verified = True
                break
        if not verified:
            raise ValueError("User gateway authentication integrity changed")
    return base, configuration


def gateway_user_router_guard(
    source: str | None, gateway_profile_id: str,
) -> ET.Element | None:
    if source is None:
        return None
    _, configuration = split_verified_gateway_user_policy(source)
    if configuration is None:
        return None
    if str(configuration["gateway_profile_id"]) != gateway_profile_id:
        raise ValueError("Router user authorization belongs to another gateway")
    root = parse_policy(source)
    validator = root.find(
        ".//validate-jwt[@output-token-variable-name='budgetDelegationToken']",
    )
    assert validator is not None
    parents = {child: owner for owner in root.iter() for child in owner}
    authentication = parents[validator]
    marker = root.find(".//set-variable[@name='gatewayUserPolicyVersion']")
    if marker is None or marker.get("value") != "@(2)":
        return None
    grant = root.find(".//set-variable[@name='gatewayUserGrantAllowed']")
    assert grant is not None
    stage = ET.Element("choose")
    branch = ET.SubElement(stage, "when", {"condition": GATEWAY_USER_SUBSCRIPTION})
    branch.extend(deepcopy(node) for node in list(authentication)[:2])
    branch.extend(deepcopy(node) for node in list(parents[grant])[:3])
    return stage