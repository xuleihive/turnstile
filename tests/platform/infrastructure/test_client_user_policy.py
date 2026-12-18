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
from turnstile_core.domain.budget_delegation import BudgetDelegationTrust
from turnstile_core.integrations.apim_budget_execution import (
    bind_budget_delegation,
    compose_budget_execution_parent,
)
from turnstile_core.integrations.apim_control_plane_contract import PolicyCompilationError
from turnstile_core.integrations.apim_model_availability import compose_availability_parent
from turnstile_core.integrations.apim_policy_compiler import ApimPolicyCompiler
from turnstile_core.integrations.apim_policy_components import (
    component_digest,
    expression_tokens,
    parse_policy,
    validate_parent_policy,
)
from turnstile_core.integrations.apim_storage_routes import compact_fixed_policy
from turnstile_core.integrations.budget_delegation_headers import (
    DELEGATION_METADATA_SNAPSHOTS,
    delegation_metadata_variable,
)
from turnstile_core.integrations.client_gateway_policy import (
    compose_gateway_user_policy,
    gateway_user_authentication,
    gateway_user_router_guard,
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


@pytest.mark.parametrize("mutation", ["valid", "gateway", "grant"])
def test_router_entry_reuses_the_verified_parent_user_authentication(mutation: str) -> None:
    from tests.platform.infrastructure.test_budget_execution_policy import direct_identity_policy
    from turnstile_core.integrations.apim_policy_components import serialize_policy

    parent = direct_identity_policy()
    gateway = parent.findtext(
        ".//validate-jwt/required-claims/claim[@name='gateway_profile_id']/value", "",
    )
    if mutation == "gateway":
        gateway = str(uuid4())
    elif mutation == "grant":
        guard = parent.find(".//set-variable[@name='gatewayUserGrantAllowed']")
        assert guard is not None
        guard.set("value", "@(true)")
    source = serialize_policy(parent)
    if mutation != "valid":
        with pytest.raises(ValueError):
            gateway_user_router_guard(source, gateway)
        return
    stage = gateway_user_router_guard(source, gateway)
    assert stage is not None
    validator = stage.find(".//validate-jwt")
    original = parent.find(".//validate-jwt")
    assert validator is not None and original is not None
    assert ET.tostring(validator) == ET.tostring(original)
    assert stage.find(".//send-request[@response-variable-name='gatewayUserGrantRead']") is not None
    assert stage.find(".//set-variable[@name='gatewayUserGrantAllowed']") is not None
    assert stage.find(".//set-header[@name='Authorization']") is None
    assert stage.find(".//set-body") is not None
    assert serialize_policy(parent) == source


def test_legacy_parent_can_be_verified_but_cannot_silently_enable_budget_execution() -> None:
    source = (REPOSITORY_ROOT / "infra/policies/foundry-finops-policy.schema1.xml").read_text()
    validate_parent_policy(source, source)
    with pytest.raises(PolicyCompilationError, match="schema-two"):
        compose_budget_execution_parent(source, source, enabled=True)


@pytest.mark.parametrize("proof_key_available,decision_upgrade", [
    (False, False), (True, False), (True, True),
])
def test_personal_router_program_upgrade_registers_both_authenticated_entry_points(
    proof_key_available: bool, decision_upgrade: bool,
) -> None:
    from unittest.mock import Mock

    from tests.backend.model_platform.test_apim_onboarding import (
        onboarding_configuration,
        onboarding_plan,
    )
    from turnstile_core.config import Settings
    from turnstile_core.domain.gateway_targets import CapabilitySupport
    from turnstile_core.integrations.apim_onboarding_policy import (
        onboarding_canonical_parent,
        render_onboarding_fixed_program,
    )
    from turnstile_core.integrations.apim_policy_components import serialize_policy
    from turnstile_core.integrations.apim_storage_routes import (
        _without_fixed_route_parent,
        compile_fixed_route_program,
        prepare_budget_delegation_upgrade,
        prepare_capability_upgrade,
        upgrade_fixed_pool_program,
    )
    from turnstile_core.integrations.apim_target_client_factory import ApimTargetClientConfig
    from turnstile_core.services.storage_route_publisher import _validate_program_cutover

    plan = onboarding_plan(service_tier="StandardV2")
    template = (REPOSITORY_ROOT / "infra/policies/foundry-finops-policy.xml").read_text()
    program = render_onboarding_fixed_program(
        plan.request, onboarding_configuration(),
        template,
        self_hosted_gateway=CapabilitySupport.UNSUPPORTED,
    )
    if proof_key_available:
        baseline = serialize_policy(_without_fixed_route_parent(
            program.parent_policy, program.binding,
        ))
        program = compile_fixed_route_program(
            baseline, program.binding.model_copy(update={
                "observer_key_named_value": "unit-observer-key",
                "decision_enabled": not decision_upgrade,
                "supported_profiles": tuple(
                    profile for profile in program.binding.supported_profiles
                    if not decision_upgrade or profile != "microsoft-decision"
                ),
            }), canonical_parent=compose_availability_parent(onboarding_canonical_parent(
                template, plan.request.api_id,
            )),
        )
    public = gateway_verification_key(
        rsa.generate_private_key(public_exponent=65537, key_size=2048), "router-parent-key",
    )
    source = compose_gateway_user_policy(
        program.parent_policy, issuer="https://platform.example.com",
        gateway_profile_id=plan.request.gateway_profile_id, public_keys=[public],
        ledger_endpoint=program.binding.ledger_table_endpoint,
        ledger_table=program.binding.ledger_table_name,
    )
    assert not program.binding.personal_router_enabled
    upgraded = upgrade_fixed_pool_program(source, program.binding)
    assert upgraded.binding.personal_router_enabled is proof_key_available
    if not proof_key_available:
        for operation in ("chat-completions", "models"):
            root = parse_policy(dict(upgraded.operation_policies)[operation])
            assert root.find(".//validate-jwt") is None
        return
    installation = upgraded.installation("a" * 64, "https://gateway.example.test/llm")
    assert installation.personal_router_enabled
    policies = dict(upgraded.operation_policies)
    registration, _ = prepare_budget_delegation_upgrade(
        program.installation("a" * 64, "https://gateway.example.test/llm"), str(uuid4()),
        upgraded.parent_policy, {
            name: (method, path, policies[name])
            for name, method, path in upgraded.operation_contracts
        },
    )
    assert registration.installation.personal_router_enabled
    for operation in ("chat-completions", "models"):
        root = parse_policy(dict(upgraded.operation_policies)[operation])
        validator = root.find(".//validate-jwt")
        assert validator is not None
        assert validator.findtext("issuers/issuer") == "https://platform.example.com"
        key = validator.find("issuer-signing-keys/key")
        assert key is not None and key.get("n") == public["n"]
        assert root.find(".//set-variable[@name='gatewayUserGrantAllowed']") is not None
    chat = parse_policy(dict(upgraded.operation_policies)["chat-completions"])
    inbound = chat.find("inbound")
    assert inbound is not None
    admission = inbound.find(".//set-variable[@name='gatewayUserRouterModel']")
    assert admission is not None
    assert inbound.find(
        ".//set-header[@name='x-turnstile-router-proof'][@exists-action='delete']",
    ) is not None
    assert chat.find(".//set-header[@name='x-turnstile-router-proof']/value") is not None
    assert upgraded.binding.program_sha256 != program.binding.program_sha256
    assert split_verified_gateway_user_policy(upgraded.parent_policy)[1] is not None
    if decision_upgrade:
        binding = upgraded.binding
        operations = {
            name: (method, path, policies[name])
            for name, method, path in upgraded.operation_contracts
        }
        upgrade, parent, changed = prepare_capability_upgrade(
            installation, str(uuid4()), upgraded.parent_policy, operations,
            binding.ledger_table_endpoint, binding.ledger_table_name,
            binding.observer_key_named_value, enable_decision=True, enable_images=False,
        )
        management = Mock()
        management.route_program_operations.return_value = operations
        config = ApimTargetClientConfig(
            gateway_profile_id=plan.request.gateway_profile_id,
            target_identity_sha256="a" * 64, enforce_identity_snapshot=False,
            settings=Settings(
                ledger_table_endpoint=binding.ledger_table_endpoint,
                ledger_table_name=binding.ledger_table_name,
                apim_usage_observer_key_named_value=binding.observer_key_named_value,
                apim_usage_observer_url="https://observer.example.test",
            ),
        )
        _validate_program_cutover(
            parent, installation, upgrade.installation, config, management, changed,
        )


@pytest.mark.parametrize("tampered", [False, True])
def test_original_gateway_delegate_remains_verifiable_only_with_its_full_guard(
    tampered: bool,
) -> None:
    from tests.platform.infrastructure.test_budget_execution_policy import direct_identity_policy
    from turnstile_core.integrations.apim_policy_components import serialize_policy

    root = direct_identity_policy()
    original, _ = split_verified_gateway_user_policy(serialize_policy(root))
    guard = root.find(".//set-variable[@name='gatewayUserGrantAllowed']")
    assert guard is not None
    guard.set(
        "value",
        "@(true)" if tampered else guard.attrib["value"].replace(
            "character => char.IsControl(character)", "char.IsControl",
        ),
    )
    source = serialize_policy(root)
    if tampered:
        with pytest.raises(ValueError, match="integrity"):
            split_verified_gateway_user_policy(source)
        return
    restored, configuration = split_verified_gateway_user_policy(source)
    assert configuration is not None
    assert component_digest(parse_policy(restored)) == component_digest(parse_policy(original))
    assert gateway_user_router_guard(source, str(configuration["gateway_profile_id"])) is not None


def test_legacy_personal_parent_is_verifiable_without_advertising_router_support() -> None:
    from tests.platform.infrastructure.test_budget_execution_policy import direct_identity_policy
    from turnstile_core.integrations.apim_policy_components import serialize_policy

    current = direct_identity_policy()
    source, configuration = split_verified_gateway_user_policy(serialize_policy(current))
    assert configuration is not None
    original = parse_policy(source)
    branch = current.find("./inbound/choose/when/validate-jwt/..")
    assert branch is not None
    for node in list(branch):
        if (node.tag == "set-variable" and node.get("name") == "gatewayUserPhysicalModel"
            or node.tag == "set-header" and node.get("name") in {"x-model-id", "x-hive-model"}):
            branch.remove(node)
    application = current.find(".//set-variable[@name='applicationRequestedModel']")
    original_application = original.find(".//set-variable[@name='applicationRequestedModel']")
    assert application is not None and original_application is not None
    application.set("value", original_application.attrib["value"])
    marker = current.find(".//set-variable[@name='gatewayUserPolicyVersion']")
    assert marker is not None
    marker.set("value", "@(1)")
    legacy = serialize_policy(current)
    restored, old_configuration = split_verified_gateway_user_policy(legacy)
    assert component_digest(parse_policy(restored)) == component_digest(original)
    assert old_configuration == configuration
    assert gateway_user_router_guard(legacy, str(configuration["gateway_profile_id"])) is None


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


@pytest.mark.parametrize("user_gateway", [False, True])
@pytest.mark.parametrize("compacted", [False, True])
def test_delegation_trust_transitions_preserve_snapshot_precedence_and_reversal(
    user_gateway: bool, compacted: bool,
) -> None:
    template = ApimPolicyCompiler._patch_provider_header_hygiene(
        (REPOSITORY_ROOT / "infra/policies/foundry-finops-policy.xml").read_text(),
    )
    base = compose_availability_parent(
        compose_budget_execution_parent(template, template, enabled=True),
    )
    original = parse_policy(base)
    snapshots = {}
    for header, name in DELEGATION_METADATA_SNAPSHOTS.items():
        snapshot = original.find(f"./inbound/set-variable[@name='{name}']")
        assert snapshot is not None
        snapshots[header] = snapshot.attrib["value"]
    gateway_id = uuid4()
    trust = BudgetDelegationTrust(
        tenant_id=uuid4(), audience="api://trusted", client_ids=(uuid4(),), object_ids=(uuid4(),),
    )
    current = base
    if user_gateway:
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        current = compose_gateway_user_policy(
            current, issuer="https://platform.example.com", gateway_profile_id=gateway_id,
            public_keys=[gateway_verification_key(key, "transition-key")],
            ledger_endpoint="https://ledger.example.com", ledger_table="Ledger",
        )
    for selected in (trust, trust, None, None):
        if compacted:
            current = compact_fixed_policy(current)
        current = bind_budget_delegation(current, selected, gateway_profile_id=gateway_id)
        assert bind_budget_delegation(
            current, selected, gateway_profile_id=gateway_id,
        ) == current
        restored, configuration = split_verified_gateway_user_policy(current)
        assert (configuration is not None) is user_gateway
        if configuration is not None:
            assert configuration["gateway_profile_id"] == gateway_id
        root = parse_policy(restored)
        for header, name in DELEGATION_METADATA_SNAPSHOTS.items():
            snapshot = root.find(f"./inbound/set-variable[@name='{name}']")
            assert snapshot is not None
            expected = snapshots[header]
            if selected is not None:
                expected = (
                    '@(context.Variables.GetValueOrDefault<string>("'
                    + delegation_metadata_variable(header) + '", ' + expected[2:-1] + '))'
                )
            assert expression_tokens(snapshot.attrib["value"]) == expression_tokens(expected)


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
            capture = identity.find(f"set-variable[@name='{name}']")
            assert capture is not None
            identity.remove(capture)
            value = identity.find(f"set-header[@name='{header}']/value")
            snapshot = composed.find(f"./inbound/set-variable[@name='{name}']")
            assert value is not None and snapshot is not None
            value.text = ('@(((Jwt)context.Variables["budgetDelegationToken"]).Claims.'
                          f'GetValueOrDefault("{claim}", ""))')
            original_snapshot = original.find(f"./inbound/set-variable[@name='{name}']")
            assert original_snapshot is not None
            snapshot.set("value", original_snapshot.attrib["value"])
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


@pytest.mark.parametrize("compacted", [False, True])
@pytest.mark.parametrize("parent_expression", ['@("登记公司%20")', '@{ return "登记公司%20"; }'])
def test_gateway_name_snapshot_roundtrip_preserves_parent_expression(
    compacted: bool, parent_expression: str,
) -> None:
    template = ApimPolicyCompiler._patch_provider_header_hygiene(
        (REPOSITORY_ROOT / "infra/policies/foundry-finops-policy.xml").read_text(),
    )
    source = compose_availability_parent(compose_budget_execution_parent(
        template, template, enabled=True,
    ))
    original = parse_policy(source)
    snapshot = original.find("./inbound/set-variable[@name='telemetryOrganization']")
    assert snapshot is not None
    snapshot.set("value", parent_expression)
    source = ET.tostring(original, encoding="unicode")
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    composed = compose_gateway_user_policy(
        source, issuer="https://platform.example.com", gateway_profile_id=uuid4(),
        public_keys=[gateway_verification_key(key, "parent-snapshot-key")],
        ledger_endpoint="https://ledger.example.com", ledger_table="Ledger",
    )
    if compacted:
        composed = compact_fixed_policy(composed)
    restored, configuration = split_verified_gateway_user_policy(composed)
    assert configuration is not None
    assert component_digest(parse_policy(restored)) == component_digest(original)
    restored_snapshot = parse_policy(restored).find(
        "./inbound/set-variable[@name='telemetryOrganization']",
    )
    assert restored_snapshot is not None
    assert expression_tokens(restored_snapshot.attrib["value"]) == expression_tokens(
        parent_expression,
    )


def test_gateway_snapshot_guard_tampering_is_rejected() -> None:
    from tests.platform.infrastructure.test_budget_execution_policy import direct_identity_policy

    root = direct_identity_policy()
    snapshot = root.find("./inbound/set-variable[@name='telemetryOrganization']")
    assert snapshot is not None
    snapshot.set("value", snapshot.attrib["value"].replace(
        '"gatewayUserGrantAllowed", false', '"gatewayUserGrantAllowed", true',
    ))
    with pytest.raises(ValueError, match="integrity"):
        split_verified_gateway_user_policy(ET.tostring(root, encoding="unicode"))


@pytest.mark.parametrize("delegated_metadata", [False, True])
def test_gateway_legacy_encoded_snapshots_keep_complete_verification(
    delegated_metadata: bool,
) -> None:
    template = ApimPolicyCompiler._patch_provider_header_hygiene(
        (REPOSITORY_ROOT / "infra/policies/foundry-finops-policy.xml").read_text(),
    )
    source = compose_availability_parent(compose_budget_execution_parent(
        template, template, enabled=True,
    ))
    names = {
        "x-user-name": ("telemetryUser", "user_name"),
        "x-org-name": ("telemetryOrganization", "organization_name"),
        "x-department-name": ("telemetryDepartment", "department_name"),
    }
    base = parse_policy(source)
    for header, (name, _) in names.items():
        snapshot = base.find(f"./inbound/set-variable[@name='{name}']")
        assert snapshot is not None
        snapshot.set("value", '@(context.Request.Headers.GetValueOrDefault('
                     f'"{header}", "unattributed"))')
    source = ET.tostring(base, encoding="unicode")
    gateway_id = uuid4()
    if delegated_metadata:
        source = bind_budget_delegation(source, BudgetDelegationTrust(
            tenant_id=uuid4(), audience="api://legacy", client_ids=(uuid4(),),
            object_ids=(uuid4(),),
        ), gateway_profile_id=gateway_id)
    original = parse_policy(source)
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    root = parse_policy(compose_gateway_user_policy(
        source, issuer="https://platform.example.com", gateway_profile_id=gateway_id,
        public_keys=[gateway_verification_key(key, "legacy-snapshot-key")],
        ledger_endpoint="https://ledger.example.com", ledger_table="Ledger",
    ))
    identity = root.find("./inbound/choose/when/validate-jwt/..")
    assert identity is not None
    for header, (name, claim) in names.items():
        capture = identity.find(f"set-variable[@name='{name}']")
        value = identity.find(f"set-header[@name='{header}']/value")
        assert capture is not None and value is not None
        identity.remove(capture)
        value.text = (
            '@(Uri.EscapeDataString(((Jwt)context.Variables["budgetDelegationToken"]).Claims.'
            f'GetValueOrDefault("{claim}", "")))'
        )
        fallback = f'context.Request.Headers.GetValueOrDefault("{header}", "unattributed")'
        if delegated_metadata:
            fallback = ('context.Variables.GetValueOrDefault<string>("'
                        + delegation_metadata_variable(header) + '", ' + fallback + ')')
        snapshot = root.find(f"./inbound/set-variable[@name='{name}']")
        assert snapshot is not None
        snapshot.set("value",
                     '@(context.Variables.GetValueOrDefault<bool>("gatewayUserGrantAllowed", false)'
                     ' ? ((Jwt)context.Variables["budgetDelegationToken"]).Claims.'
                     f'GetValueOrDefault("{claim}", "") : {fallback})')
    restored, configuration = split_verified_gateway_user_policy(
        compact_fixed_policy(ET.tostring(root, encoding="unicode")),
    )
    assert configuration is not None
    assert component_digest(parse_policy(restored)) == component_digest(original)
    snapshot = root.find("./inbound/set-variable[@name='telemetryOrganization']")
    assert snapshot is not None
    snapshot.set("value", snapshot.attrib["value"].replace(
        '"gatewayUserGrantAllowed", false', '"gatewayUserGrantAllowed", true',
    ))
    with pytest.raises(ValueError, match="integrity"):
        split_verified_gateway_user_policy(ET.tostring(root, encoding="unicode"))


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
            node.set("value", "@(3)")
        else:
            node = root.find(".//set-variable[@name='gatewayUserGrantAllowed']")
            assert node is not None
            parents = {child: parent for parent in root.iter() for child in parent}
            parents[node].remove(node)
        candidate = ET.tostring(root, encoding="unicode")
    with pytest.raises(PolicyCompilationError):
        validate_parent_policy(candidate, canonical)
