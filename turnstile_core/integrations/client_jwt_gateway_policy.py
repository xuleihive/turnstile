from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from copy import deepcopy
from typing import Any
from uuid import UUID
from xml.etree import ElementTree as ET

from ..domain.client_gateway import gateway_token_audience
from ..domain.storage_routes import FixedProgramInstallation
from .apim_control_plane_contract import PolicyCompilationError
from .apim_policy_components import (
    expression_tokens,
    parse_policy,
    serialize_policy,
    validate_executable_policy,
    validate_policy_upload,
)
from .client_gateway_policy import (
    GATEWAY_USER_SUBSCRIPTION,
    compose_gateway_user_policy,
    gateway_user_authentication,
    gateway_user_router_guard,
    split_verified_gateway_user_policy,
)

_SUBSCRIPTION = (
    '(context.Variables.GetValueOrDefault<Jwt>("budgetDelegationToken", null)'
    '?.Claims.GetValueOrDefault("apim_subscription_id", "") ?? "")'
)
_SUBSCRIPTION_BINDING = (
    "if (context.Subscription == null || context.Subscription.Id.Split('/').Last()\n"
    '            != token.Claims.GetValueOrDefault("apim_subscription_id", "")) { return false; }'
)


def _adapt_expression(
    value: str, source_api_id: str, source_api_revision: str | None = None,
) -> str:
    if value.startswith("@") and expression_tokens(value) == expression_tokens(
        GATEWAY_USER_SUBSCRIPTION,
    ):
        return "@(true)"
    value = value.replace(_SUBSCRIPTION_BINDING, (
        'if (token.Claims.GetValueOrDefault("credential_version", "") != "2") '
        "{ return false; }"
    ))
    value = value.replace('var scope = token.Claims.GetValueOrDefault("scp", "");', (
        'var scope = token.Claims.GetValueOrDefault("scp", "");'
        ' if (context.Operation.Id == "images-generations" && scope != "Model.Invoke.Images")'
        " { return false; }"
    ))
    value = value.replace("context.Subscription?.Id", _SUBSCRIPTION)
    value = value.replace("context.Subscription.Id", f"({_SUBSCRIPTION})")
    value = value.replace("context.Subscription.Name", '"aigateway-user"')
    value = re.sub(r"context\.Subscription\s*!=\s*null", "true", value)
    value = re.sub(r"context\.Subscription\s*==\s*null", "false", value)
    value = value.replace("context.Api.Id.Split(';')[0]", json.dumps(source_api_id))
    if source_api_revision is not None:
        value = value.replace("context.Api.Revision", json.dumps(source_api_revision))
    if "context.Subscription" in value:
        raise PolicyCompilationError("JWT-only policy has an unsupported subscription dependency")
    if "context.Product" in value:
        raise PolicyCompilationError("JWT-only policy has an unsupported Product dependency")
    return value


def adapt_jwt_only_policy(
    source: str, source_api_id: str, gateway_profile_id: UUID,
    *, gateway_url: str, source_api_revision: str | None = None,
    issuer: str | None = None, public_keys: Sequence[dict[str, Any]] | None = None,
) -> str:
    """Adapt only the dedicated ingress; retain the original program and ledger identities."""
    from .apim_storage_routes import compact_fixed_policy

    root = parse_policy(source)
    parents = {child: parent for parent in root.iter() for child in parent}
    for node in list(root.iter()):
        if not isinstance(node.tag, str):
            continue
        if node.tag in {"rate-limit", "quota"}:
            raise PolicyCompilationError(
                "JWT-only access requires explicitly keyed rate and quota limits",
            )
        for name, value in tuple(node.attrib.items()):
            node.set(name, _adapt_expression(value, source_api_id, source_api_revision))
        if node.text:
            node.text = _adapt_expression(node.text, source_api_id, source_api_revision)
        if node.tag == "validate-jwt" and node.get("output-token-variable-name") == (
            "budgetDelegationToken"
        ):
            if public_keys is not None:
                if issuer is None:
                    raise PolicyCompilationError(
                        "JWT-only signing keys require their trusted issuer",
                    )
                validator, _ = gateway_user_authentication(
                    issuer, gateway_profile_id, public_keys, jwt_only=True,
                    gateway_url=gateway_url,
                )
                parent = parents[node]
                parent[list(parent).index(node)] = validator
                continue
            audience = node.find("audiences/audience")
            required = node.find("required-claims")
            if audience is None or required is None:
                raise PolicyCompilationError("JWT-only authentication contract is incomplete")
            audience.text = gateway_token_audience(
                gateway_profile_id, jwt_only=True, gateway_url=gateway_url,
            )
            if required.find("claim[@name='credential_version']") is None:
                claim = ET.SubElement(
                    required, "claim", {"name": "credential_version", "match": "all"},
                )
                ET.SubElement(claim, "value").text = "2"
        if node.tag == "set-variable" and node.get("name") == "gatewayUserPresented":
            node.set("value", "@(true)")
    return validate_executable_policy(compact_fixed_policy(serialize_policy(root)))


def compile_jwt_only_operations(
    source: str, operations: Mapping[str, tuple[str, str, str]],
    installation: FixedProgramInstallation, *, issuer: str, public_keys: Sequence[dict[str, Any]],
    ledger_endpoint: str, ledger_table: str,
    gateway_url: str,
) -> dict[str, str]:
    from .apim_budget_execution import eventhub_logger_id, usage_identity_expression
    from .apim_router_global_policy import (
        fixed_router_catalog_stage,
        fixed_router_operation_stages,
        fixed_router_user_admission,
    )

    profile = UUID(installation.program.scope.target_id)
    api_id = installation.program.scope.api_id
    baseline, _ = split_verified_gateway_user_policy(source)
    trusted_parent = compose_gateway_user_policy(
        baseline, issuer=issuer, gateway_profile_id=profile, public_keys=public_keys,
        ledger_endpoint=ledger_endpoint, ledger_table=ledger_table,
    )
    proof_keys = {
        match.group(1)
        for _, _, policy in operations.values()
        for value in parse_policy(policy).findall(".//set-header[@name='x-adapter-key']/value")
        if (match := re.fullmatch(r"\{\{([A-Za-z0-9_.-]+)\}\}", value.text or "")) is not None
    }
    if installation.router_enabled and len(proof_keys) != 1:
        raise PolicyCompilationError(
            "JWT-only Routers require one verified gateway-owned proof key",
        )
    proof_key = next(iter(proof_keys), None)
    result: dict[str, str] = {}
    for name, (_, _, policy) in operations.items():
        root = parse_policy(policy)
        if installation.router_enabled and name in {
            "chat-completions", "microsoft-decision", "models",
        }:
            inbound = root.find("inbound")
            if inbound is None or inbound.find("base") is None:
                raise PolicyCompilationError("JWT-only Router operation inheritance is missing")
            base = inbound.find("base")
            assert base is not None
            for node in list(inbound)[:list(inbound).index(base)]:
                if (node.get("name") == "turnstileRouterEngineVersion"
                    or node.find(".//set-variable[@name='routerRequestedModel']") is not None
                    or node.find(".//set-variable[@name='gatewayUserRouterModel']") is not None
                    or node.find(
                        ".//send-request[@response-variable-name='routerInternalCatalogResp']",
                    )
                    is not None):
                    inbound.remove(node)
            guard = gateway_user_router_guard(trusted_parent, str(profile))
            if guard is None:
                raise PolicyCompilationError("JWT-only Router authentication is missing")
            prefix = [guard]
            if name in {"chat-completions", "microsoft-decision"}:
                assert proof_key is not None
                prefix.append(fixed_router_user_admission(str(profile), api_id, proof_key))
            if name == "chat-completions":
                router_inbound, _ = fixed_router_operation_stages(
                    ledger_endpoint, ledger_table, api_id, str(profile),
                    logger_id=eventhub_logger_id(parse_policy(source)),
                    usage_identity=usage_identity_expression(parse_policy(source)),
                    user_gateway_policy=trusted_parent, proof_key=proof_key, jwt_only=True,
                )
                prefix.extend([
                    ET.Element(
                        "set-variable", {"name": "turnstileRouterEngineVersion", "value": "@(2)"},
                    ),
                    router_inbound,
                ])
            elif name == "models":
                prefix.append(fixed_router_catalog_stage(
                    ledger_endpoint, ledger_table, api_id, str(profile),
                    installation.operation_contracts["models"][1],
                    user_gateway_policy=trusted_parent, jwt_only=True,
                ))
            for index, node in enumerate(prefix):
                inbound.insert(index, node)
        result[name] = adapt_jwt_only_policy(
            serialize_policy(root), api_id, profile,
            source_api_revision=installation.program.api_revision,
            issuer=issuer, public_keys=public_keys, gateway_url=gateway_url,
        )
    return result


def validate_jwt_only_policy_upload(
    source: str, *, gateway_profile_id: UUID, api_id: str, api_revision: str,
    table_endpoint: str | None, table_name: str | None, operation_id: str | None = None,
    gateway_url: str,
) -> str:
    from .apim_model_availability import BINDING_VALID

    root = parse_policy(source)
    audience = gateway_token_audience(
        gateway_profile_id, jwt_only=True, gateway_url=gateway_url,
    )
    for validator in root.findall(
        ".//validate-jwt[@output-token-variable-name='budgetDelegationToken']",
    ):
        if validator.findtext("audiences/audience") != audience:
            raise PolicyCompilationError("JWT-only audience differs from its verified endpoint")
    original = BINDING_VALID.replace("__GATEWAY_PROFILE_ID__", str(gateway_profile_id))
    expected = expression_tokens(_adapt_expression(original, api_id, api_revision))
    for node in root.findall(".//set-variable[@name='availabilityBindingValid']"):
        if expression_tokens(node.get("value", "")) != expected:
            raise PolicyCompilationError(
                "JWT-only availability guard differs from its verified source",
            )
        node.set("value", original)
    validate_policy_upload(
        serialize_policy(root), gateway_profile_id=gateway_profile_id,
        api_id=api_id, api_revision=api_revision, table_endpoint=table_endpoint,
        table_name=table_name, operation_id=operation_id,
    )
    return source


def compose_jwt_only_parent(
    source: str, *, source_api_id: str, gateway_profile_id: UUID,
    issuer: str, public_keys: Sequence[dict[str, Any]], ledger_endpoint: str, ledger_table: str,
    global_policy: str | None = None,
    source_api_revision: str | None = None,
    personal_router_enabled: bool = False,
    gateway_url: str,
) -> str:
    baseline, _ = split_verified_gateway_user_policy(source)
    root = parse_policy(compose_gateway_user_policy(
        baseline, issuer=issuer, gateway_profile_id=gateway_profile_id, public_keys=public_keys,
        ledger_endpoint=ledger_endpoint, ledger_table=ledger_table,
    ))
    inbound = root.find("inbound")
    if inbound is None:
        raise PolicyCompilationError("JWT-only parent inbound is missing")
    if personal_router_enabled:
        router = root.find(".//set-variable[@name='routeRouterEnabled']")
        if router is None or router.get("value") != "@(true)":
            raise PolicyCompilationError(
                "JWT-only personal Routers require the verified Router program",
            )
        personal = root.find(".//set-variable[@name='routePersonalRouterEnabled']")
        if personal is not None:
            personal.set("value", "@(true)")
        else:
            owner = next(parent for parent in root.iter() if router in list(parent))
            owner.insert(list(owner).index(router) + 1, ET.Element(
                "set-variable", {"name": "routePersonalRouterEnabled", "value": "@(true)"},
            ))
    selected = inbound.find("set-variable[@name='gatewayUserPresented']")
    authentication = inbound.find("./choose/when/validate-jwt/../..")
    employee = next(
        (node for node in inbound.findall("./choose/when")
         if node.find("set-variable[@name='employeeName']") is not None), None,
    )
    if selected is None or authentication is None or employee is None:
        raise PolicyCompilationError("JWT-only parent authentication anchors are missing")
    branch = authentication.find("when")
    guard = next(
        (node for node in employee if node.find(
            ".//set-variable[@name='gatewayUserGrantAllowed']",
        ) is not None), None,
    )
    if branch is None or guard is None:
        raise PolicyCompilationError("JWT-only parent live grant check is missing")
    employee.remove(guard)
    for node in list(branch)[:2]:
        branch.remove(node)
    inbound.remove(selected)
    prefix = [
        ET.Element("set-variable", {"name": "jwtOnlyApiVersion", "value": "@(2)"}),
        ET.Element("set-variable", {"name": "gatewayUserPresented", "value": "@(true)"}),
        *gateway_user_authentication(
            issuer, gateway_profile_id, public_keys, jwt_only=True, gateway_url=gateway_url,
        ),
        ET.Element("set-variable", {
            "name": "jwtOnlySubscriptionId",
            "value": '@(((Jwt)context.Variables["budgetDelegationToken"]).Claims.'
                     'GetValueOrDefault("apim_subscription_id", ""))',
        }),
        guard,
    ]
    if global_policy is not None:
        global_root = parse_policy(global_policy)
        # APIM's default service policy omits the optional, empty error section.
        if global_root.find("on-error") is None:
            ET.SubElement(global_root, "on-error")
        for section in ("inbound", "backend", "outbound", "on-error"):
            parent = root.find(section)
            inherited = global_root.find(section)
            if parent is None or inherited is None:
                raise PolicyCompilationError("Inherited gateway policy is incomplete")
            bases = parent.findall("base")
            for base in bases:
                position = list(parent).index(base)
                parent.remove(base)
                for offset, node in enumerate(inherited):
                    if node.tag != "base":
                        parent.insert(position + offset, deepcopy(node))
    for offset, node in enumerate(prefix):
        inbound.insert(offset, node)
    return adapt_jwt_only_policy(
        serialize_policy(root), source_api_id, gateway_profile_id,
        source_api_revision=source_api_revision,
        issuer=issuer, public_keys=public_keys, gateway_url=gateway_url,
    )
