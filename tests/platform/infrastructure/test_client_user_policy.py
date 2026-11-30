from __future__ import annotations

from uuid import uuid4
from xml.etree import ElementTree as ET

import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from backend.services.client_user_gateway import gateway_verification_key
from backend.services.client_user_policy import (
    CONTEXT_KEY_NAME,
    compose_client_user_policy,
    strip_verified_client_user_policy,
)
from tests.support.paths import REPOSITORY_ROOT
from turnstile_core.integrations.apim_budget_execution import compose_budget_execution_parent
from turnstile_core.integrations.apim_control_plane_contract import PolicyCompilationError
from turnstile_core.integrations.apim_model_availability import compose_availability_parent
from turnstile_core.integrations.apim_policy_compiler import ApimPolicyCompiler
from turnstile_core.integrations.apim_policy_components import (
    component_digest,
    parse_policy,
    validate_parent_policy,
)
from turnstile_core.integrations.client_gateway_policy import (
    compose_gateway_user_policy,
    gateway_user_authentication,
    split_verified_gateway_user_policy,
)


@pytest.mark.parametrize("template", [
    "foundry-finops-policy.xml", "foundry-finops-policy.schema1.xml",
])
def test_offline_client_policy_reversal_proves_the_entire_composition(template: str) -> None:
    source = (REPOSITORY_ROOT / "infra/policies" / template).read_text()
    installed = compose_client_user_policy(source)
    restored = strip_verified_client_user_policy(installed)
    assert component_digest(parse_policy(source)) == component_digest(parse_policy(restored))
    validate_parent_policy(restored, source)


@pytest.mark.parametrize("mutation", ["signing_key", "binding", "cleanup", "version"])
def test_offline_client_policy_reversal_refuses_tampered_or_unknown_authentication(
    mutation: str,
) -> None:
    source = (REPOSITORY_ROOT / "infra/policies/foundry-finops-policy.schema1.xml").read_text()
    root = parse_policy(compose_client_user_policy(source))
    if mutation == "signing_key":
        node = root.find(".//validate-jwt/issuer-signing-keys/key")
        assert node is not None
        node.text = "other-secret"
    elif mutation == "binding":
        node = root.find(".//validate-jwt/../choose/when")
        assert node is not None
        node.set("condition", "@(false)")
    elif mutation == "cleanup":
        node = root.find("./inbound/set-header[@name='x-turnstile-client-context']")
        assert node is not None
        node.set("exists-action", "override")
    else:
        node = root.find(".//set-variable[@name='clientContextPolicyVersion']")
        assert node is not None
        node.set("value", "@(2)")
    with pytest.raises(ValueError):
        strip_verified_client_user_policy(ET.tostring(root, encoding="unicode"))


def test_legacy_parent_can_be_verified_but_cannot_silently_enable_budget_execution() -> None:
    source = (REPOSITORY_ROOT / "infra/policies/foundry-finops-policy.schema1.xml").read_text()
    validate_parent_policy(source, source)
    with pytest.raises(PolicyCompilationError, match="schema-two"):
        compose_budget_execution_parent(source, source, enabled=True)


def test_trusted_client_preserves_employee_and_subscription_branches() -> None:
    original = (REPOSITORY_ROOT / "infra/policies/foundry-finops-policy.xml").read_text()
    before = ET.fromstring(original)
    after = ET.fromstring(compose_client_user_policy(original))
    prior = next(
        x
        for x in before.findall("./inbound/choose")
        if x.find("./when/validate-azure-ad-token") is not None
    )
    current = next(
        x
        for x in after.findall("./inbound/choose")
        if x.find("./when/validate-azure-ad-token") is not None
    )
    assert len(current.findall("when")) == 2
    old_employee = prior.find("when")
    old_subscription, new_subscription = prior.find("otherwise"), current.find("otherwise")
    assert old_employee is not None
    assert old_subscription is not None and new_subscription is not None
    assert ET.tostring(old_employee) == ET.tostring(current.findall("when")[1])
    assert ET.tostring(old_subscription) == ET.tostring(new_subscription)
    trusted = current.findall("when")[0]
    validator = trusted.find("validate-jwt")
    assert validator is not None
    assert validator.get("require-signed-tokens") == "true"
    assert validator.findtext("issuer-signing-keys/key") == "{{" + CONTEXT_KEY_NAME + "}}"
    predicate = trusted.find("./choose/when")
    assert predicate is not None
    check = predicate.get("condition", "")
    assert 'token.Claims.GetValueOrDefault("subscription"' in check
    assert 'token.Claims.GetValueOrDefault("model"' in check
    assert trusted.find(".//set-variable[@name='ledgerUrl']") is not None
    assert trusted.find(".//set-variable[@name='applicationLedgerUrl']") is None
    common_application = after.find(".//set-variable[@name='applicationLedgerUrl']")
    assert common_application is not None
    assert (
        len(after.findall(".//send-request[@response-variable-name='applicationLedgerWrite']")) == 1
    )
    removed = after.find("./inbound/set-header[@name='x-turnstile-client-context']")
    assert removed is not None and removed.get("exists-action") == "delete"
    with pytest.raises(ValueError, match="already installed"):
        compose_client_user_policy(ET.tostring(after, encoding="unicode"))


def test_direct_gateway_authentication_pins_public_keys_and_gateway_identity() -> None:
    gateway_id = uuid4()
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public = gateway_verification_key(private_key, "test-key")
    validator, verification = gateway_user_authentication(
        "https://platform.example.com", gateway_id, [public],
    )
    assert validator.tag == "validate-jwt"
    assert validator.get("header-name") == "Authorization"
    assert validator.get("require-scheme") == "Bearer"
    assert validator.get("require-expiration-time") == "true"
    assert validator.get("require-signed-tokens") == "true"
    assert validator.get("failed-validation-httpcode") == "401"
    key = validator.find("issuer-signing-keys/key")
    assert key is not None
    assert key.attrib == {"id": "test-key", "n": public["n"], "e": public["e"]}
    assert not key.text
    assert validator.findtext("audiences/audience") == f"urn:turnstile:gateway:{gateway_id}"
    assert validator.findtext("issuers/issuer") == "https://platform.example.com"
    assert validator.findtext("required-claims/claim[@name='scp']/value") == "Model.Invoke"
    assert validator.findtext("required-claims/claim[@name='gateway_profile_id']/value") == str(
        gateway_id,
    )
    assert validator.find("openid-config") is None
    assert validator.find("send-request") is None
    predicate = verification.find("when")
    assert predicate is not None
    assert '.Algorithm != "RS256"' in predicate.get("condition", "")
    assert '.Type != "at+jwt"' in predicate.get("condition", "")
    status = predicate.find("return-response/set-status")
    assert status is not None and status.get("code") == "401"


@pytest.mark.parametrize("mutation", ["missing", "symmetric", "private", "duplicate", "weak"])
def test_direct_gateway_authentication_rejects_untrusted_key_configuration(mutation: str) -> None:
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public = gateway_verification_key(private_key, "test-key")
    keys = [public]
    if mutation == "missing":
        keys = []
    elif mutation == "symmetric":
        public.update(kty="oct", alg="HS256")
    elif mutation == "private":
        public["d"] = "private-material-must-not-be-published"
    elif mutation == "duplicate":
        keys.append(dict(public))
    else:
        weak = rsa.generate_private_key(public_exponent=65537, key_size=1024)
        keys = [gateway_verification_key(weak, "weak-key")]
    with pytest.raises(ValueError):
        gateway_user_authentication("https://platform.example.com", uuid4(), keys)


@pytest.mark.parametrize("legacy_names", [False, True])
def test_direct_gateway_composition_preserves_old_guards_and_requires_user_key_and_token(
    legacy_names: bool,
) -> None:
    template = ApimPolicyCompiler._patch_provider_header_hygiene(
        (REPOSITORY_ROOT / "infra/policies/foundry-finops-policy.xml").read_text(),
    )
    source = compose_availability_parent(
        compose_budget_execution_parent(template, template, enabled=True),
    )
    original = parse_policy(source)
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    gateway_id = uuid4()
    result = compose_gateway_user_policy(
        source, issuer="https://platform.example.com", gateway_profile_id=gateway_id,
        public_keys=[gateway_verification_key(private_key, "test-key")],
        ledger_endpoint="https://ledger.example.com", ledger_table="Ledger",
    )
    composed = parse_policy(result)
    if legacy_names:
        identity = composed.find("./inbound/choose/when/validate-jwt/..")
        assert identity is not None
        for header, claim, name in (
            ("x-user-name", "user_name", "telemetryUser"),
            ("x-org-name", "organization_name", "telemetryOrganization"),
            ("x-department-name", "department_name", "telemetryDepartment"),
        ):
            value = identity.find(f"set-header[@name='{header}']/value")
            snapshot = composed.find(f"./inbound/set-variable[@name='{name}']")
            assert value is not None and snapshot is not None
            value.text = ('@(((Jwt)context.Variables["budgetDelegationToken"]).Claims.'
                          f'GetValueOrDefault("{claim}", ""))')
            snapshot.set("value", '@(context.Request.Headers.GetValueOrDefault('
                         f'"{header}", "unattributed"))')
        result = ET.tostring(composed, encoding="unicode")
    restored, configuration = split_verified_gateway_user_policy(result)
    assert component_digest(parse_policy(restored)) == component_digest(original)
    assert configuration is not None and configuration["gateway_profile_id"] == gateway_id
    validate_parent_policy(result, result)
    before = next(node for node in original.findall("./inbound/choose")
                  if node.find("./when/set-variable[@name='employeeName']") is not None)
    after = next(node for node in composed.findall("./inbound/choose")
                 if node.find("./when/set-variable[@name='employeeName']") is not None)
    original_employee = before.find("when")
    current_employee = after.find("when")
    original_subscription = before.find("otherwise")
    current_subscription = after.find("otherwise")
    assert original_employee is not None and current_employee is not None
    assert original_subscription is not None and current_subscription is not None
    assert ET.tostring(original_subscription) == ET.tostring(current_subscription)
    assert len(after.findall("when")) == 1
    user = composed.find("./inbound/choose/when/validate-jwt/..")
    assert user is not None
    selector = composed.find("./inbound/set-variable[@name='gatewayUserPresented']")
    assert selector is not None
    assert "context.Subscription != null" in selector.get("value", "")
    assert '"^turnstile-user-[a-f0-9]{32}$"' in selector.get("value", "")
    validator = user.find("validate-jwt")
    assert validator is not None
    assert composed.find(".//set-variable[@name='budgetDelegationToken']") is None
    assert validator.get("output-token-variable-name") == "budgetDelegationToken"
    assert user.find(".//set-variable[@name='ledgerUrl']") is None
    assert user.find(".//set-variable[@name='applicationLedgerUrl']") is None
    old_guards = [node for node in original_employee.findall(".//when")
                  if "selectedModelKnown" in node.get("condition", "")]
    new_guards = [node for node in current_employee.findall(".//when")
                  if "selectedModelKnown" in node.get("condition", "")]
    assert [ET.tostring(node) for node in old_guards] == [ET.tostring(node) for node in new_guards]
    read = current_employee.find(
        "choose/when/send-request[@response-variable-name='gatewayUserGrantRead']",
    )
    assert read is not None
    assert "ledger.example.com/Ledger" in read.findtext("set-url", "")
    assert "platform.example.com" not in read.findtext("set-url", "")
    assert read.find("authentication-managed-identity") is not None
    grant = current_employee.find(".//set-variable[@name='gatewayUserGrantAllowed']")
    assert grant is not None
    assert ".ToUniversalTime(" not in grant.get("value", "")
    assert len(composed.findall(".//set-variable[@name='applicationLedgerUrl']")) == 1
    assert len(composed.findall(".//set-variable[@name='ledgerUrl']")) == 1
    children = list(current_employee)
    guard = next(node for node in children if node.find(
        ".//set-variable[@name='gatewayUserGrantAllowed']",
    ) is not None)
    availability = next(node for node in children if node.find(
        ".//set-variable[@name='availabilityBindingValid']",
    ) is not None)
    budget = next(node for node in children if node.find(
        ".//set-variable[@name='ledgerUrl']",
    ) is not None)
    assert children.index(guard) < children.index(availability) < children.index(budget)
    current_employee.remove(guard)
    assert ET.tostring(current_employee) == ET.tostring(original_employee)
    for header in ("x-user-id", "x-org-id", "x-department-id", "x-request-source"):
        node = user.find(f"set-header[@name='{header}']")
        assert node is not None
        assert "__EMPLOYEE_" not in node.findtext("value", "")
    assert user.findtext("set-header[@name='x-request-source']/value") == "aigateway-user"
    removed = user.find("set-header[@name='Authorization']")
    assert removed is not None and removed.get("exists-action") == "delete"


@pytest.mark.parametrize("mutation", [
    "identity", "allow", "signing_key", "native_key", "version", "grant_missing", "removed",
])
def test_direct_gateway_integrity_rejects_tampering_or_unapproved_trust(mutation: str) -> None:
    template = (REPOSITORY_ROOT / "infra/policies/foundry-finops-policy.xml").read_text()
    source = compose_availability_parent(
        compose_budget_execution_parent(template, template, enabled=True),
    )
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    canonical = compose_gateway_user_policy(
        source, issuer="https://platform.example.com", gateway_profile_id=uuid4(),
        public_keys=[gateway_verification_key(private_key, "test-key")],
        ledger_endpoint="https://ledger.example.com", ledger_table="Ledger",
    )
    root = parse_policy(canonical)
    if mutation == "removed":
        candidate = source
    else:
        if mutation == "identity":
            node = root.find(
                "./inbound/choose/when/validate-jwt/../set-header[@name='x-user-id']/value",
            )
            assert node is not None
            node.text = "another-person"
        elif mutation == "allow":
            node = root.find(".//set-variable[@name='gatewayUserGrantAllowed']")
            assert node is not None
            node.set("value", "@(true)")
        elif mutation == "signing_key":
            node = root.find(".//validate-jwt/issuer-signing-keys/key")
            assert node is not None
            node.set("id", "other-key")
        elif mutation == "native_key":
            node = root.find("./inbound/set-variable[@name='gatewayUserPresented']")
            assert node is not None
            node.set("value", '@(context.Subscription != null)')
        elif mutation == "version":
            node = root.find("./inbound/set-variable[@name='gatewayUserPolicyVersion']")
            assert node is not None
            node.set("value", "@(2)")
        else:
            node = root.find(".//set-variable[@name='gatewayUserGrantAllowed']")
            assert node is not None
            parents = {child: parent for parent in root.iter() for child in parent}
            parents[node].remove(node)
        candidate = ET.tostring(root, encoding="unicode")
    with pytest.raises(PolicyCompilationError):
        validate_parent_policy(candidate, canonical)
