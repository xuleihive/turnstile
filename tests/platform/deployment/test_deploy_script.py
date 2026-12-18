from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import tomllib
import urllib.error
import zipfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from unittest.mock import Mock

import httpx
import pytest
from packaging.tags import cpython_tags
from packaging.utils import parse_wheel_filename

from scripts.deploy import (
    OBSERVER_RUNTIME_FILES,
    OBSERVER_SHARED_PATHS,
    CommandRunner,
    DeploymentError,
    DeploymentInputs,
    ExistingCore,
    SecretMaterial,
    _install_linux_dependencies,
    _upgrade_lock,
    _write_private_json,
    build_and_start_observer,
    build_parser,
    deploy_packages,
    deploy_webapp_package,
    deployment_parameters,
    deterministic_zip,
    execute,
    frontend_asset,
    initialize_fixed_program,
    linux_dependency_command,
    load_existing_core,
    load_or_create_secret_material,
    observer_build_context,
    observer_names,
    observer_parameters,
    observer_plan_name,
    observer_source_version,
    owner_credentials_password,
    pip_linux_dependency_command,
    repeated_startup_failure,
    restart_runtime_apps,
    runtime_release_parameters,
    temporary_parameter_file,
    validate_flex_consumption_capabilities,
    validate_packaged_dependencies,
    validate_postgres_capabilities,
    verify_initial_fixed_program,
    verify_owner_login,
    wait_for_health,
    wait_for_observer_health,
    what_if,
)
from scripts.stage_deployment import REPOSITORY_ROOT


def _parameters(path: Path) -> Path:
    path.write_text(
        json.dumps(
            {
                "parameters": {
                    "resourcePrefix": {"value": "turnstile"},
                    "resourceGroupName": {"value": "turnstile-test"},
                    "location": {"value": "eastus2"},
                    "apimPublisherEmail": {"value": "admin@example.com"},
                    "bootstrapOwnerEmail": {"value": "owner@example.com"},
                }
            }
        ),
        encoding="utf-8",
    )
    return path


def test_secret_state_is_private_stable_and_excludes_plaintext(tmp_path: Path) -> None:
    inputs = DeploymentInputs.load(
        "00000000-0000-0000-0000-000000000001",
        _parameters(tmp_path / "parameters.json"),
        tmp_path / "state.json",
    )
    answers = iter(("a-secure-owner-password", "a-secure-owner-password"))
    first = load_or_create_secret_material(
        inputs,
        read_password=lambda _: next(answers),
        require_owner_password=True,
    )
    second = load_or_create_secret_material(
        inputs,
        read_password=lambda _: "a-secure-owner-password",
        require_owner_password=True,
    )

    assert first.values == second.values
    assert first.owner_password == "a-secure-owner-password"
    assert "managementApiKey" not in first.values
    assert first.values["observerAdapterSharedKey"] != first.values["credentialEncryptionKey"]
    assert "a-secure-owner-password" not in inputs.state_path.read_text(encoding="utf-8")
    assert stat.S_IMODE(inputs.state_path.stat().st_mode) == 0o600


def test_existing_state_accepts_changed_owner_password_without_resetting_secrets(
    tmp_path: Path,
) -> None:
    inputs = DeploymentInputs.load(
        "subscription",
        _parameters(tmp_path / "parameters.json"),
        tmp_path / "state.json",
    )
    first = load_or_create_secret_material(
        inputs,
        read_password=lambda _: "original-owner-password",
        require_owner_password=True,
    )
    original_state = inputs.state_path.read_bytes()
    prompts: list[str] = []

    def current_password(prompt: str) -> str:
        prompts.append(prompt)
        return "changed-owner-password"

    resumed = load_or_create_secret_material(
        inputs,
        read_password=current_password,
        require_owner_password=True,
    )

    assert resumed.owner_password == "changed-owner-password"
    assert resumed.values == first.values
    assert inputs.state_path.read_bytes() == original_state
    assert prompts == ["Owner password for verification: "]
    assert "changed-owner-password" not in original_state.decode()


def test_public_parameter_file_rejects_secure_values(tmp_path: Path) -> None:
    path = _parameters(tmp_path / "parameters.json")
    document = json.loads(path.read_text(encoding="utf-8"))
    document["parameters"]["credentialEncryptionKey"] = {"value": "do-not-store-here"}
    path.write_text(json.dumps(document), encoding="utf-8")

    with pytest.raises(DeploymentError, match="Keep secure parameters out"):
        DeploymentInputs.load("subscription", path)


@pytest.mark.parametrize("with_retired_key", [False, True])
def test_existing_secret_state_does_not_require_or_deploy_management_key(
    tmp_path: Path, with_retired_key: bool,
) -> None:
    inputs = DeploymentInputs.load(
        "00000000-0000-0000-0000-000000000001", _parameters(tmp_path / "parameters.json"),
        tmp_path / "state.json",
    )
    answers = iter(("a-secure-owner-password", "a-secure-owner-password"))
    original = load_or_create_secret_material(
        inputs, read_password=lambda _: next(answers), require_owner_password=False,
    )
    if with_retired_key:
        document = json.loads(inputs.state_path.read_text())
        document["parameters"]["managementApiKey"] = "unit-retired-management-key"
        inputs.state_path.write_text(json.dumps(document))
    retained_bytes = inputs.state_path.read_bytes()
    reused = load_or_create_secret_material(
        inputs, read_password=lambda _: "not-needed", require_owner_password=False,
    )
    assert inputs.state_path.read_bytes() == retained_bytes
    parameters = deployment_parameters(inputs, reused)["parameters"]
    assert "managementApiKey" not in parameters
    for name, value in original.values.items():
        assert reused.values[name] == value
    for name in ("credentialEncryptionKey", "apimSubscriptionKey", "apimProbeSubscriptionKey"):
        assert parameters[name]["value"] == original.values[name]


@pytest.mark.parametrize(
    ("name", "value", "message"),
    (
        ("observerPlanSkuName", "", "must be a non-empty string"),
        ("observerPlanSkuName", False, "must be a non-empty string"),
        ("observerPlanWorkerCount", 0, "must be at least 1"),
        ("observerPlanWorkerCount", "2", "must be an integer"),
    ),
)
def test_observer_plan_parameters_are_validated_before_deployment(
    tmp_path: Path, name: str, value: object, message: str
) -> None:
    path = _parameters(tmp_path / "parameters.json")
    document = json.loads(path.read_text(encoding="utf-8"))
    document["parameters"][name] = {"value": value}
    path.write_text(json.dumps(document), encoding="utf-8")

    with pytest.raises(DeploymentError, match=message):
        DeploymentInputs.load("subscription", path)


def test_postgres_preflight_rejects_restricted_region(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    inputs = DeploymentInputs.load(
        "subscription",
        _parameters(tmp_path / "parameters.json"),
        tmp_path / "state.json",
    )
    runner = CommandRunner()
    monkeypatch.setattr(
        runner,
        "run_json",
        lambda *_args, **_kwargs: {
            "reason": "Subscriptions are restricted from provisioning in this region.",
            "versions": [],
            "editions": [],
        },
    )

    with pytest.raises(DeploymentError, match="PostgreSQL 16 is unavailable in eastus2"):
        validate_postgres_capabilities(runner, inputs)


def test_flex_preflight_accepts_registered_supported_region(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    inputs = DeploymentInputs.load(
        "subscription",
        _parameters(tmp_path / "parameters.json"),
        tmp_path / "state.json",
    )
    runner = CommandRunner()
    responses = iter(("Registered\n", "eastus2\nwestus3\n"))

    def run(command: Sequence[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(command, 0, stdout=next(responses))

    monkeypatch.setattr(runner, "run", run)

    validate_flex_consumption_capabilities(runner, inputs)


def test_flex_preflight_rejects_unsupported_region(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    inputs = DeploymentInputs.load(
        "subscription",
        _parameters(tmp_path / "parameters.json"),
        tmp_path / "state.json",
    )
    runner = CommandRunner()
    responses = iter(("Registered\n", "westus3\n"))

    def run(command: Sequence[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(command, 0, stdout=next(responses))

    monkeypatch.setattr(runner, "run", run)

    with pytest.raises(DeploymentError, match="Flex Consumption is unavailable"):
        validate_flex_consumption_capabilities(runner, inputs)


def test_postgres_preflight_accepts_requested_sku_and_zone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    inputs = DeploymentInputs.load(
        "subscription",
        _parameters(tmp_path / "parameters.json"),
        tmp_path / "state.json",
    )
    runner = CommandRunner()
    commands: list[Sequence[str]] = []

    def run_json(command: Sequence[str], **_kwargs: object) -> dict[str, object]:
        commands.append(command)
        return {
            "reason": None,
            "versions": ["16"],
            "editions": [
                {
                    "name": "Burstable",
                    "skus": [{"name": "Standard_B1ms", "zones": ["1", "2", "3"]}],
                }
            ],
        }

    monkeypatch.setattr(runner, "run_json", run_json)

    validate_postgres_capabilities(runner, inputs)

    assert commands[0][:4] == ["az", "postgres", "flexible-server", "list-skus"]
    assert commands[0][commands[0].index("--location") + 1] == "eastus2"


def test_owner_credentials_are_private_and_match_public_email(tmp_path: Path) -> None:
    path = tmp_path / "owner.credentials.json"
    path.write_text(
        json.dumps(
            {
                "email": "owner@example.com",
                "password": "a-secure-owner-password",
            }
        ),
        encoding="utf-8",
    )
    path.chmod(0o600)

    assert owner_credentials_password(path, "owner@example.com") == "a-secure-owner-password"
    with pytest.raises(DeploymentError, match="does not match"):
        owner_credentials_password(path, "other@example.com")


def test_owner_credentials_reject_group_or_world_access(tmp_path: Path) -> None:
    path = tmp_path / "owner.credentials.json"
    path.write_text(
        json.dumps(
            {
                "email": "owner@example.com",
                "password": "a-secure-owner-password",
            }
        ),
        encoding="utf-8",
    )
    path.chmod(0o644)

    with pytest.raises(DeploymentError, match="permissions must be 0600"):
        owner_credentials_password(path, "owner@example.com")


def test_base_parameters_disable_workers_until_observer_exists(tmp_path: Path) -> None:
    inputs = DeploymentInputs.load(
        "subscription",
        _parameters(tmp_path / "parameters.json"),
        tmp_path / "state.json",
    )
    answers = iter(("a-secure-owner-password", "a-secure-owner-password"))
    material = load_or_create_secret_material(
        inputs,
        read_password=lambda _: next(answers),
        require_owner_password=False,
    )

    parameters = deployment_parameters(inputs, material)["parameters"]

    assert parameters["provisionControlPlane"]["value"] is True
    assert parameters["controlPlaneEnabled"]["value"] is False
    assert parameters["gatewayReleaseWorkerEnabled"]["value"] is False
    assert parameters["apimUsageObserver"]["value"]["mode"] == "disabled"
    assert "observerAdapterSharedKey" not in parameters


def test_external_apim_still_provisions_a_clean_platform(tmp_path: Path) -> None:
    inputs = DeploymentInputs.load(
        "subscription",
        _parameters(tmp_path / "parameters.json"),
        tmp_path / "state.json",
    )
    answers = iter(("a-secure-owner-password", "a-secure-owner-password"))
    material = load_or_create_secret_material(
        inputs,
        read_password=lambda _: next(answers),
        require_owner_password=False,
    )
    core = ExistingCore(
        apim_name="apim-existing",
        apim_resource_group_name="apim-shared",
        apim_principal_id="00000000-0000-4000-8000-000000000010",
        apim_gateway_url="https://apim-existing.azure-api.net",
    )

    parameters = deployment_parameters(inputs, material, existing_core=core)["parameters"]

    assert parameters["provisionApimService"]["value"] is False
    assert parameters["provisionPostgres"]["value"] is True
    assert parameters["deployApimBootstrap"]["value"] is True
    assert parameters["existingApimName"]["value"] == core.apim_name
    assert parameters["existingApimResourceGroupName"]["value"] == core.apim_resource_group_name
    assert parameters["existingApimPrincipalId"]["value"] == core.apim_principal_id
    assert parameters["existingApimGatewayUrl"]["value"] == core.apim_gateway_url
    assert parameters["apimApiId"]["value"] == "turnstile-llm"
    assert parameters["gatewayApiRelativePath"]["value"] == "turnstile/llm"
    assert parameters["observerAdapterKeyNamedValueName"]["value"] == ("turnstile-observer-key")


def test_external_apim_adoption_rejects_partial_configuration(tmp_path: Path) -> None:
    path = _parameters(tmp_path / "parameters.json")
    document = json.loads(path.read_text(encoding="utf-8"))
    document["parameters"]["existingApimName"] = {"value": "apim-existing"}
    path.write_text(json.dumps(document), encoding="utf-8")
    inputs = DeploymentInputs.load("subscription", path, tmp_path / "state.json")

    with pytest.raises(
        DeploymentError,
        match="Existing APIM adoption requires:.*existingApimResourceGroupName",
    ):
        ExistingCore.from_parameters(inputs.parameters)


def test_resume_skips_existing_platform_and_gateway_bootstrap(tmp_path: Path) -> None:
    inputs = DeploymentInputs.load(
        "subscription",
        _parameters(tmp_path / "parameters.json"),
        tmp_path / "state.json",
    )
    answers = iter(("a-secure-owner-password", "a-secure-owner-password"))
    material = load_or_create_secret_material(
        inputs,
        read_password=lambda _: next(answers),
        require_owner_password=False,
    )
    core = ExistingCore(
        apim_name="apim-existing",
        apim_resource_group_name="turnstile-test",
        apim_principal_id="00000000-0000-4000-8000-000000000010",
        apim_gateway_url="https://apim-existing.azure-api.net",
    )

    parameters = deployment_parameters(
        inputs,
        material,
        existing_core=core,
        resume_existing_environment=True,
    )["parameters"]

    assert parameters["provisionApimService"]["value"] is False
    assert parameters["provisionPostgres"]["value"] is False
    assert parameters["deployApimBootstrap"]["value"] is False


@pytest.mark.parametrize("existing", [True, "platform", "observer"])
def test_incomplete_installation_parameters_keep_new_directory_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, existing: bool | str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from scripts import deploy

    test_deployment_initializes_fixed_program_only_for_a_new_platform(
        tmp_path, monkeypatch, existing, True, "plan", capsys,
    )
    parameters = deploy.deployment_parameters
    assert isinstance(parameters, Mock)
    assert parameters.call_args.kwargs["resume_existing_environment"] is (existing is True)


def test_observer_pending_plan_does_not_treat_prior_core_as_a_runtime_upgrade(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    test_deployment_initializes_fixed_program_only_for_a_new_platform(
        tmp_path, monkeypatch, "observer", True, "plan", capsys, True,
    )


@pytest.mark.parametrize("origin", [
    "https://platform.example.test",
    "https://platform.example.test/",
    "https://platform.example.test///",
])
@pytest.mark.parametrize(("preference", "enabled", "personal_enabled", "directory_source"), [
    (None, True, "True", "database"),
    ("false", False, "True", "database"),
    ("False", False, "True", "database"),
    ("true", True, "True", "database"),
    ("True", True, "True", "database"),
    (None, False, "False", "database"),
    (None, False, "True", "legacy"),
])
def test_runtime_release_user_gateway_origin_is_normalized(
    origin: str, preference: str | None, enabled: bool,
    personal_enabled: str, directory_source: str,
) -> None:
    from turnstile_core.config import Settings, core_runtime_digest

    directory = {
        "DIRECTORY_SOURCE": "database",
        "DIRECTORY_EXPECTED_CORE_DIGEST": core_runtime_digest(),
    } if directory_source == "database" else {}

    api = {
        "CLIENT_USER_ENABLED": personal_enabled,
        "DIRECTORY_SOURCE": directory_source,
        "CLIENT_PLATFORM_ORIGIN": origin,
        "keep": "api",
        **directory,
    }
    if preference is not None:
        api["CLIENT_GATEWAY_ENABLED"] = preference
    original = dict(api)
    publisher = {"keep": "publisher", **directory}
    values = runtime_release_parameters(
        SecretMaterial({"apimSubscriptionKey": "test-key"}, None),
        {
            "apiName": "api-test",
            "controlPlaneFunctionName": "publisher-test",
            "telemetryFunctionName": "telemetry-test",
            "gatewayApiPath": "https://gateway.example.test/llm",
        },
        {
            "webAppUrl": "https://observer.example.test",
            "adapterKeyNamedValueName": "observer-key",
        },
        api,
        publisher,
        current_telemetry_settings=directory if directory else None,
    )["parameters"]
    for name in ("currentApiSettings", "currentControlPlaneSettings"):
        current = values[name]["value"]
        assert current["CLIENT_GATEWAY_ENABLED"] == str(enabled).lower()
        assert current["CLIENT_GATEWAY_ISSUER"] == (
            "https://platform.example.test" if enabled else ""
        )
        settings = Settings.model_validate({
            "directory_source": directory_source,
            "database_url": "postgresql://localhost/unused",
            "ledger_table_endpoint": "https://ledger.example.test",
            "client_gateway_enabled": current["CLIENT_GATEWAY_ENABLED"],
            "client_gateway_issuer": current["CLIENT_GATEWAY_ISSUER"],
        })
        assert settings.client_gateway_enabled is enabled
    assert values["currentApiSettings"]["value"]["CLIENT_PLATFORM_ORIGIN"] == origin
    assert values["currentApiSettings"]["value"]["keep"] == "api"
    assert values["currentControlPlaneSettings"]["value"]["keep"] == "publisher"
    assert api == original
    assert publisher == {"keep": "publisher", **directory}


@pytest.mark.parametrize("fixed_installation", [False, True])
def test_database_directory_runtime_binds_matching_digest_to_all_three_packages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fixed_installation: bool,
) -> None:
    from scripts import deploy
    from turnstile_core.config import core_runtime_digest

    observed = Mock(wraps=deploy.runtime_release_parameters)
    monkeypatch.setattr(sys.modules[__name__], "runtime_release_parameters", observed)
    test_initial_fixed_program_binds_compiled_policies_before_registration(
        tmp_path, monkeypatch, False, "StandardV2",
    )
    arguments = list(observed.call_args.args)
    if not fixed_installation:
        arguments[5] = None
    old = {"DIRECTORY_SOURCE": "database", "DIRECTORY_EXPECTED_CORE_DIGEST": "d" * 64}
    for index in (3, 4, 6):
        arguments[index] = {**arguments[index], **old, "keep": "unchanged"}
        if not fixed_installation:
            arguments[index]["BUDGET_EXECUTION_ENABLED"] = "false"
    values = deploy.runtime_release_parameters(*arguments)["parameters"]
    for name in ("currentApiSettings", "currentControlPlaneSettings", "currentTelemetrySettings"):
        settings = values[name]["value"]
        assert settings["DIRECTORY_EXPECTED_CORE_DIGEST"] == core_runtime_digest()
        assert settings["DIRECTORY_SOURCE"] == "database"
        assert settings["keep"] == "unchanged"
        if not fixed_installation:
            assert settings["BUDGET_EXECUTION_ENABLED"] == "false"
    assert all(arguments[index]["DIRECTORY_EXPECTED_CORE_DIGEST"] == "d" * 64
               for index in (3, 4, 6))
    arguments[4] = {**arguments[4], "DIRECTORY_SOURCE": "legacy"}
    with pytest.raises(DeploymentError, match="compatible three-package"):
        deploy.runtime_release_parameters(*arguments)
    arguments[4] = {**arguments[4], "DIRECTORY_SOURCE": "database"}
    arguments[3] = {**arguments[3], "DIRECTORY_SOURCE": "legacy"}
    with pytest.raises(DeploymentError, match="compatible three-package"):
        deploy.runtime_release_parameters(*arguments)
    arguments[3] = {**arguments[3], "DIRECTORY_SOURCE": "database"}
    for bad_digest in ("e" * 64, ""):
        arguments[6] = {**arguments[6], "DIRECTORY_EXPECTED_CORE_DIGEST": bad_digest}
        with pytest.raises(DeploymentError, match="compatible three-package"):
            deploy.runtime_release_parameters(*arguments)


@pytest.mark.parametrize("initialization", [False, True])
def test_pending_directory_install_defers_only_early_api_health(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    initialization: bool,
) -> None:
    from scripts import deploy

    test_deployment_initializes_fixed_program_only_for_a_new_platform(
        tmp_path, monkeypatch, "observer", True, "readiness", capsys, False, initialization,
    )
    assert isinstance(deploy.deploy_packages, Mock)
    assert deploy.deploy_packages.call_args.kwargs["defer_api_health"] is initialization


@pytest.mark.parametrize(
    ("existing", "complete_installation", "failure_stage"),
    [
        (existing, complete, failure)
        for existing, complete in [
            (False, False), (True, False), ("pending", False), (True, True), ("pending", True),
            ("platform", False), ("platform", True), ("observer", False), ("observer", True),
            ("platform-with-observer", False), ("platform-with-observer", True),
        ]
        for failure in (None, "readiness")
    ] + [
        (False, False, "packages"), (False, False, "observer"),
        (True, False, "missing_queue"), (True, True, "missing_queue"),
        (True, False, "missing_queue_plan"), (True, False, "missing_queue_packages"),
        (False, False, "plan"), ("platform", False, "plan"), ("observer", False, "plan"),
    ],
)
def test_deployment_initializes_fixed_program_only_for_a_new_platform(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, existing: bool | str,
    complete_installation: bool, failure_stage: str | None, capsys: pytest.CaptureFixture[str],
    directory_active: bool = False,
    directory_initialization: bool = False,
) -> None:
    program_ready = failure_stage != "readiness"
    outputs: dict[str, object] = {
        "resourceGroupName": "turnstile-test",
        "apiName": "api-test",
        "apiPrincipalId": "00000000-0000-4000-8000-000000000091",
        "apiUrl": "https://api-test.example.test",
        "controlPlaneFunctionName": "control-test",
        "telemetryFunctionName": "telemetry-test",
        "publisherQueueOrigin": "https://unitstore.queue.core.windows.net/",
        "webAppUrl": "https://observer-test.example.test",
        "apimPrincipalId": "00000000-0000-0000-0000-000000000002",
        "acrName": "retained-registry",
    }
    deployed_outputs = dict(outputs)
    missing_queue = failure_stage in {
        "missing_queue", "missing_queue_plan", "missing_queue_packages",
    }
    if missing_queue:
        outputs.pop("publisherQueueOrigin")
    if existing == "pending":
        outputs["pendingFixedBootstrap"] = {}
    elif existing in {"platform", "observer", "platform-with-observer"}:
        outputs["pendingInstallation"] = "observer" if existing == "observer" else "platform"
        if existing == "platform":
            outputs.pop("webAppUrl")
            outputs.pop("acrName")
    arguments = build_parser().parse_args([
        "plan" if failure_stage in {"plan", "missing_queue_plan"} else "deploy",
        "--subscription", "00000000-0000-0000-0000-000000000001",
        "--parameters", str(_parameters(tmp_path / "parameters.json")),
        "--state", str(tmp_path / "state.json"), "--yes",
        *(["--complete-installation"] if complete_installation else []),
    ])
    if directory_initialization:
        values = json.loads(arguments.parameters.read_text())
        values["parameters"]["directoryEmptyInitializationAllowed"] = {"value": True}
        arguments.parameters.write_text(json.dumps(values))
    for name in (
        "require_prerequisites", "validate_source_snapshot", "gateway_upgrade",
        "deployment_budget_delegation",
        "validate_flex_consumption_capabilities", "validate_postgres_capabilities",
        "_confirm_deployment", "what_if", "what_if_resource_group", "wait_for_health",
        "wait_for_observer_health", "verify_frontend_asset", "verify_owner_login",
        "verify_function_indexing", "verify_telemetry_function_health", "restart_runtime_apps",
    ):
        monkeypatch.setattr(f"scripts.deploy.{name}", Mock())
    monkeypatch.setattr("scripts.deploy.gateway_upgrade", Mock(return_value=None))
    monkeypatch.setattr("scripts.deploy.load_saved_outputs", Mock(
        return_value=outputs if existing else None,
    ))
    monkeypatch.setattr("scripts.deploy.ExistingCore.from_outputs", Mock(return_value=None))
    monkeypatch.setattr("scripts.deploy.load_or_create_secret_material", Mock(
        return_value=Mock(owner_password="offline-owner-password"),
    ))
    for name in (
        "deployment_parameters", "runtime_release_parameters", "observer_parameters",
        "deploy_template", "build_packages", "current_app_settings", "publisher_delivery_settings",
    ):
        monkeypatch.setattr(f"scripts.deploy.{name}", Mock(return_value={}))
    if directory_active:
        monkeypatch.setattr("scripts.deploy.current_app_settings", Mock(return_value={
            "DIRECTORY_SOURCE": "database", "DIRECTORY_EXPECTED_CORE_DIGEST": "d" * 64,
        }))
    if missing_queue:
        execute.__globals__["current_app_settings"].return_value[
            "AzureWebJobsStorage__accountName"
        ] = "unitpublisher"
    monkeypatch.setattr("scripts.deploy.deployment_outputs", Mock(return_value={
        **deployed_outputs,
    }))
    for name in ("source_version", "observer_source_version", "frontend_asset"):
        monkeypatch.setattr(f"scripts.deploy.{name}", Mock(return_value="offline-candidate"))
    events: list[str] = []

    def record_event(*args: object, event: str) -> None:
        events.append(event)
        if (failure_stage in {"packages", "missing_queue_packages"}
            and event == "deploy_packages") or (
            failure_stage == "observer" and event == "build_and_start_observer"
        ):
            raise DeploymentError("Checkpoint interruption")

    for name in (
        "deploy_packages", "build_and_start_observer",
        "deploy_resource_group_template",
    ):
        monkeypatch.setattr(
            f"scripts.deploy.{name}",
            Mock(side_effect=lambda *args, event=name, **kwargs: record_event(*args, event=event)),
            raising=False,
        )

    checkpoints: list[dict[str, object]] = []
    write_outputs = execute.__globals__["_write_outputs"]

    def save_checkpoint(inputs: DeploymentInputs, values: dict[str, object]) -> None:
        events.append("_write_outputs")
        checkpoints.append(dict(values))
        write_outputs(inputs, values)

    monkeypatch.setattr("scripts.deploy._write_outputs", Mock(side_effect=save_checkpoint))
    descriptor = {
        "registration": {"gateway_profile_id": "unit-target"},
        "binding": {"program_sha256": "a" * 64},
    }

    def initialize_program(*args: object) -> dict[str, dict[str, str]]:
        events.append("initialize_fixed_program")
        return descriptor

    monkeypatch.setattr("scripts.deploy.initialize_fixed_program", Mock(
        side_effect=initialize_program,
    ))

    def verify_program(*args: object) -> None:
        events.append("verify_initial_fixed_program")
        if not program_ready:
            raise DeploymentError("Initial fixed program is not ready for model publication")

    program_readiness = Mock(side_effect=verify_program)
    monkeypatch.setattr("scripts.deploy.verify_initial_fixed_program", program_readiness)
    readiness = Mock()
    isolated_frontend_read = Mock(side_effect=AssertionError(
        "Frontend must share startup deadline",
    ))
    monkeypatch.setattr("scripts.deploy.wait_for_health", readiness)
    monkeypatch.setattr("scripts.deploy.verify_frontend_asset", isolated_frontend_read)
    initializes_program = existing is not True
    if failure_stage in {"packages", "observer", "missing_queue_packages"} or (
        initializes_program and not program_ready
    ):
        with pytest.raises(DeploymentError):
            execute(arguments, CommandRunner())
    else:
        execute(arguments, CommandRunner())

    if missing_queue:
        upgrade_previews = [call for call in execute.__globals__[
            "what_if_resource_group"
        ].call_args_list if call.args[2].name == "publisher-work-upgrade.bicep"]
        assert len(upgrade_previews) == 1
        assert upgrade_previews[0].args[3]["parameters"] == {
            "storageAccountName": {"value": "unitpublisher"},
            "apiPrincipalId": {"value": outputs["apiPrincipalId"]},
        }
    if failure_stage in {"plan", "missing_queue_plan"}:
        assert events == []
        assert checkpoints == []
        assert not (tmp_path / "state.outputs.json").exists()
        return
    if failure_stage == "missing_queue_packages":
        assert events == [
            "deploy_resource_group_template", "_write_outputs", "build_and_start_observer",
            "deploy_packages",
        ]
        assert checkpoints == [deployed_outputs]
        assert json.loads((tmp_path / "state.outputs.json").read_text()) == deployed_outputs
        execute.__globals__["load_saved_outputs"].return_value = deployed_outputs
        failure_stage = None
        execute(arguments, CommandRunner())
        upgrade_writes = [call for call in execute.__globals__[
            "deploy_resource_group_template"
        ].call_args_list if call.args[2].name == "publisher-work-upgrade.bicep"]
        assert len(upgrade_writes) == 1
        execute.__globals__["initialize_fixed_program"].assert_not_called()
        return
    if checkpoints:
        outputs_path = tmp_path / "state.outputs.json"
        assert json.loads(outputs_path.read_text()) == checkpoints[-1]
        assert stat.S_IMODE(outputs_path.stat().st_mode) == 0o600
    if failure_stage in {"packages", "observer"}:
        expected = ["_write_outputs", "_write_outputs", "build_and_start_observer"]
        if failure_stage == "packages":
            expected.append("deploy_packages")
        assert events == expected
        assert checkpoints[-1]["pendingInstallation"] == "observer"
        readiness.assert_not_called()
        program_readiness.assert_not_called()
        assert "Turnstile deployment completed." not in capsys.readouterr().out
        return

    readiness.assert_called_once_with(
        "https://api-test.example.test", timeout_seconds=1800, expected_asset="offline-candidate",
    )
    isolated_frontend_read.assert_not_called()
    expected = []
    platform_deployed = not existing
    if platform_deployed:
        expected.append("_write_outputs")
    if missing_queue:
        expected.extend(("deploy_resource_group_template", "_write_outputs"))
        assert checkpoints[0]["publisherQueueOrigin"] == deployed_outputs["publisherQueueOrigin"]
    if initializes_program:
        expected.append("_write_outputs")
    expected.append("build_and_start_observer")
    expected.append("deploy_packages")
    if initializes_program:
        expected.append("initialize_fixed_program")
    expected.append("deploy_resource_group_template")
    if initializes_program:
        expected.append("verify_initial_fixed_program")
        owner_email = json.loads(arguments.parameters.read_text())["parameters"][
            "bootstrapOwnerEmail"
        ]["value"]
        program_readiness.assert_called_once_with(
            "https://api-test.example.test", owner_email, "offline-owner-password", descriptor,
        )
    else:
        program_readiness.assert_not_called()
    if not initializes_program or program_ready:
        expected.append("_write_outputs")
    assert events == expected
    assert ("Turnstile deployment completed." in capsys.readouterr().out) == (
        not initializes_program or program_ready
    )
    if initializes_program:
        phases = [values["pendingInstallation"] for values in checkpoints
                  if "pendingInstallation" in values]
        assert phases == (["platform", "observer"] if platform_deployed else ["observer"])
        assert checkpoints[-1].get("pendingInstallation") == (
            None if program_ready else "observer"
        )
    if complete_installation and program_ready:
        observer = execute.__globals__["observer_parameters"].call_args.kwargs["existing_observer"]
        if existing == "platform":
            assert observer is None
        else:
            assert observer["acrName"] == "retained-registry"
        assert execute.__globals__["_write_outputs"].call_args.args[1] == deployed_outputs
    if missing_queue:
        upgrade_writes = [call for call in execute.__globals__[
            "deploy_resource_group_template"
        ].call_args_list if call.args[2].name == "publisher-work-upgrade.bicep"]
        assert len(upgrade_writes) == 1
        execute.__globals__["load_saved_outputs"].return_value = checkpoints[-1]
        execute(arguments, CommandRunner())
        assert len([call for call in execute.__globals__[
            "deploy_resource_group_template"
        ].call_args_list if call.args[2].name == "publisher-work-upgrade.bicep"]) == 1
        execute.__globals__["initialize_fixed_program"].assert_not_called()


@pytest.mark.parametrize(
    "fault", [None, "missing_account", "invalid_account", "missing_id", "invalid_id"],
)
def test_publisher_queue_upgrade_uses_original_storage_and_api_identity(
    tmp_path: Path, fault: str | None,
) -> None:
    from scripts.deploy import publisher_queue_upgrade_parameters

    inputs = DeploymentInputs.load(
        "00000000-0000-0000-0000-000000000001", _parameters(tmp_path / "parameters.json"),
        tmp_path / "state.json",
    )
    principal_id = "00000000-0000-4000-8000-000000000091"
    outputs = {"controlPlaneFunctionName": "unit-publisher", "apiPrincipalId": principal_id}
    settings = {"AzureWebJobsStorage__accountName": "unitpublisher"}
    if fault == "missing_account":
        settings.clear()
    elif fault == "invalid_account":
        settings["AzureWebJobsStorage__accountName"] = "https://foreign.example/storage"
    elif fault == "missing_id":
        outputs.pop("apiPrincipalId")
    elif fault == "invalid_id":
        outputs["apiPrincipalId"] = "not-a-principal"
    runner = Mock(spec=CommandRunner)
    runner.run_json.return_value = {"properties": settings}
    if fault:
        with pytest.raises(DeploymentError, match="is missing|is invalid"):
            publisher_queue_upgrade_parameters(runner, inputs, outputs)
    else:
        actual = publisher_queue_upgrade_parameters(runner, inputs, outputs)
        assert actual["parameters"] == {
            "storageAccountName": {"value": "unitpublisher"},
            "apiPrincipalId": {"value": principal_id},
        }
    runner.run_json.assert_called_once_with([
        "az", "rest", "--method", "post", "--url",
        "https://management.azure.com/subscriptions/00000000-0000-0000-0000-000000000001"
        "/resourceGroups/turnstile-test/providers/Microsoft.Web/sites/unit-publisher"
        "/config/appsettings/list?api-version=2024-11-01",
        "--subscription", inputs.subscription, "--output", "json",
    ])


def test_delivery_settings_bind_only_the_scoped_preflight_function(tmp_path: Path) -> None:
    from scripts.deploy import publisher_delivery_settings

    inputs = DeploymentInputs.load(
        "unit-subscription", _parameters(tmp_path / "parameters.json"), tmp_path / "state.json",
    )
    runner = Mock(spec=CommandRunner)
    runner.run_json.return_value = {"default": "unit-function-only"}
    target = "00000000-0000-0000-0000-000000000037"
    actual = publisher_delivery_settings(runner, inputs, {
        "resourceGroupName": "unit-resource-group", "controlPlaneFunctionName": "unit-publisher",
        "publisherQueueOrigin": "https://unitstore.queue.core.windows.net/",
    }, {"registration": {"gateway_profile_id": target}})
    assert actual == {
        "PUBLISHER_QUEUE_ORIGIN": "https://unitstore.queue.core.windows.net/",
        "PUBLISHER_API_ORIGIN": "https://unit-publisher.azurewebsites.net",
        "PUBLISHER_AVAILABILITY_KEY": "unit-function-only",
        "PUBLISHER_BOOTSTRAP_TARGET_ID": target,
    }
    runner.run_json.assert_called_once_with([
        "az", "functionapp", "function", "keys", "list", "--subscription", "unit-subscription",
        "--resource-group", "unit-resource-group", "--name", "unit-publisher",
        "--function-name", "prepare_model_availability", "--output", "json",
    ])


@pytest.mark.parametrize("action", ["plan", "deploy"])
@pytest.mark.parametrize("core_changed", [False, True])
def test_existing_directory_runtime_never_replays_empty_initialization(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    action: str, core_changed: bool,
) -> None:
    monkeypatch.setattr(
        "scripts.deploy.core_runtime_digest", lambda: ("e" if core_changed else "d") * 64,
    )
    test_deployment_initializes_fixed_program_only_for_a_new_platform(
        tmp_path, monkeypatch, existing=True, complete_installation=False,
        failure_stage="plan" if action == "plan" else None, capsys=capsys,
        directory_active=True, directory_initialization=True,
    )
    execute.__globals__["deployment_parameters"].assert_not_called()
    runtime = execute.__globals__["runtime_release_parameters"]
    assert runtime.call_args_list[0].kwargs["current_telemetry_settings"] == {
        "DIRECTORY_SOURCE": "database", "DIRECTORY_EXPECTED_CORE_DIGEST": "d" * 64,
    }
    if action == "deploy":
        assert execute.__globals__["deploy_packages"].call_args.kwargs[
            "defer_api_health"
        ] is core_changed


def test_existing_installation_still_rejects_empty_directory_initialization(tmp_path: Path) -> None:
    path = _parameters(tmp_path / "parameters.json")
    document = json.loads(path.read_text())
    document["parameters"]["directoryEmptyInitializationAllowed"] = {"value": True}
    path.write_text(json.dumps(document))
    inputs = DeploymentInputs.load("00000000-0000-0000-0000-000000000001", path)
    with pytest.raises(DeploymentError, match="reviewed directory upgrade"):
        deployment_parameters(inputs, Mock(), resume_existing_environment=True)


def test_invalid_installation_checkpoint_is_rejected_before_cloud_actions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    arguments = build_parser().parse_args([
        "deploy", "--subscription", "unit",
        "--parameters", str(_parameters(tmp_path / "parameters.json")),
        "--state", str(tmp_path / "state.json"),
    ])
    outputs_path = tmp_path / "state.outputs.json"
    original = json.dumps({"pendingInstallation": "unknown-stage"})
    outputs_path.write_text(original)
    monkeypatch.setattr("scripts.deploy.require_prerequisites", Mock())
    monkeypatch.setattr("scripts.deploy.validate_source_snapshot", Mock())
    runner = Mock(spec=CommandRunner)

    with pytest.raises(DeploymentError, match="invalid installation stage"):
        execute(arguments, runner)

    runner.run.assert_not_called()
    runner.run_json.assert_not_called()
    assert outputs_path.read_text() == original


def test_saved_outputs_enable_existing_core_on_rerun(tmp_path: Path) -> None:
    inputs = DeploymentInputs.load(
        "subscription",
        _parameters(tmp_path / "parameters.json"),
        tmp_path / "state.json",
    )
    outputs_path = tmp_path / "state.outputs.json"
    outputs_path.write_text(
        json.dumps(
            {
                "resourceGroupName": "turnstile-test",
                "apimName": "apim-existing",
                "apimPrincipalId": "00000000-0000-4000-8000-000000000010",
                "apimGatewayUrl": "https://apim-existing.azure-api.net",
            }
        ),
        encoding="utf-8",
    )

    core = load_existing_core(inputs)

    assert core is not None
    assert core.apim_name == "apim-existing"
    assert core.apim_resource_group_name == "turnstile-test"


def test_initial_fixed_program_adopts_prior_bootstrap_subscription_tpm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    test_initial_fixed_program_binds_compiled_policies_before_registration(
        tmp_path, monkeypatch, False, "StandardV2", True,
    )


@pytest.mark.parametrize("change", ["identity", "counter", "rate", "unknown"])
def test_initial_fixed_program_rejects_unreviewed_raw_bootstrap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    from scripts import deploy
    from turnstile_core.integrations.apim_control_plane_contract import PolicyCompilationError

    with pytest.raises(PolicyCompilationError):
        test_initial_fixed_program_binds_compiled_policies_before_registration(
            tmp_path, monkeypatch, False, "StandardV2", True, change,
        )
    assert isinstance(deploy.what_if, Mock)
    assert isinstance(deploy.deploy_template, Mock)
    deploy.what_if.assert_not_called()
    deploy.deploy_template.assert_not_called()


@pytest.mark.parametrize("sku", ["Developer", "StandardV2"])
@pytest.mark.parametrize("installation_fails", [False, True])
def test_initial_fixed_program_binds_compiled_policies_before_registration(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    installation_fails: bool,
    sku: str,
    legacy_snapshot: bool = False,
    bootstrap_change: str | None = None,
) -> None:
    from uuid import UUID

    from backend.bootstrap_storage_route import FixedInstallationDescriptor
    from scripts.apim_upgrade import GatewaySnapshot
    from tests.backend.model_platform.test_apim_onboarding import (
        onboarding_configuration,
        onboarding_plan,
    )
    from turnstile_core.domain.budget_delegation import BudgetDelegationTrust
    from turnstile_core.integrations.apim_onboarding_policy import _render_onboarding_parent
    from turnstile_core.integrations.apim_policy_components import parse_policy, serialize_policy
    from turnstile_core.integrations.apim_storage_routes import fixed_policy_digest

    configuration = onboarding_configuration()
    configuration = configuration.model_copy(update={
        "ledger_table_resource_id": configuration.ledger_table_resource_id.rsplit("/", 1)[0]
        + "/UnitLongUsageLedgerTable",
    })
    request = onboarding_plan().request
    inputs = DeploymentInputs.load(
        str(request.subscription_id),
        _parameters(tmp_path / "parameters.json"),
        tmp_path / "state.json",
    )
    outputs = {
        "resourceGroupName": inputs.resource_group_name,
        "apiName": "api-test",
        "apiPrincipalId": "00000000-0000-4000-8000-000000000091",
        "controlPlaneFunctionName": "control-test",
        "telemetryFunctionName": "telemetry-test",
        "apimName": request.service_name,
        "apimResourceGroupName": request.resource_group,
        "apimPrincipalId": "00000000-0000-4000-8000-000000000003",
        "apimGatewayUrl": f"https://{request.service_name}.azure-api.net",
        "apimApiId": request.api_id,
        "apimProbeSubscriptionId": request.probe_subscription_id,
        "gatewayApiPath": f"https://{request.service_name}.azure-api.net/{request.api_path}",
        "observerAdapterKeyNamedValueName": "turnstile-observer-key",
    }
    settings = {
        "DATABASE_URL": "postgresql://unit@unit-server.postgres.database.azure.com/turnstile",
        "APIM_GATEWAY_PROFILE_ID": str(request.gateway_profile_id),
        "APIM_DASHBOARD_SUBSCRIPTION_ID": request.dashboard_subscription_id,
    }
    canonical = (REPOSITORY_ROOT / "infra/policies/foundry-finops-policy.xml").read_text()
    snapshot_template = canonical
    if legacy_snapshot:
        from tests.backend.model_platform.test_application_tpm_policy import _legacy_policy

        snapshot_template = _legacy_policy()
    parent_policy = _render_onboarding_parent(request, configuration, snapshot_template)
    if bootstrap_change:
        root = parse_policy(parent_policy)
        consumer = root.find(".//set-variable[@name='consumerId']")
        assert consumer is not None
        limit = next(node for node in root.iter("llm-token-limit")
                     if "finops:subscription:" in node.get("counter-key", ""))
        if bootstrap_change == "identity":
            consumer.set("value", "@(context.RequestId.ToString())")
        elif bootstrap_change == "counter":
            limit.set("counter-key", "@(context.RequestId.ToString())")
        elif bootstrap_change == "rate":
            limit.set("tokens-per-minute", "2147483647")
        else:
            status = root.find(".//set-variable[@name='applicationTokensPerMinute']")
            assert status is not None
            status.set("name", "unknownApplicationRate")
        parent_policy = serialize_policy(root)
    snapshot = GatewaySnapshot(
        "1",
        {"path": request.api_path, "subscriptionRequired": False},
        parent_policy,
        {},
        {},
    )
    client_factory = httpx.Client

    def read_arm(arm_request: httpx.Request) -> httpx.Response:
        if arm_request.url.path.endswith("/namedValues/turnstile-platform-governance"):
            return httpx.Response(
                200,
                json={
                    "properties": {
                        "value": configuration.model_dump_json(),
                    }
                },
            )
        return httpx.Response(200, json={"sku": {"name": sku}})

    monkeypatch.setattr(
        "scripts.deploy.httpx.Client",
        lambda **kwargs: client_factory(
            **kwargs,
            transport=httpx.MockTransport(read_arm),
        ),
    )
    monkeypatch.setattr("scripts.deploy.AzureUpgradeBackend.read", Mock(return_value=snapshot))
    preview = Mock()
    apply = Mock(
        side_effect=DeploymentError("ARM installation failed") if installation_fails else None
    )
    monkeypatch.setattr("scripts.deploy.what_if", preview)
    monkeypatch.setattr("scripts.deploy.deploy_template", apply)
    runner = Mock(spec=CommandRunner)
    runner.run_json.side_effect = lambda command: (
        {"properties": {"clientId": "00000000-0000-4000-8000-000000000092",
         "principalId": outputs["apiPrincipalId"],
         "tenantId": str(configuration.management_tenant_id)}}
        if "rest" in command else {"accessToken": "offline-token"}
    )

    if installation_fails:
        with pytest.raises(DeploymentError, match="ARM installation failed"):
            initialize_fixed_program(runner, inputs, outputs, settings)
        return
    descriptor = FixedInstallationDescriptor.model_validate_json(
        json.dumps(
            initialize_fixed_program(runner, inputs, outputs, settings),
        )
    )

    preview.assert_called_once()
    apply.assert_called_once_with(*preview.call_args.args)
    parameters = apply.call_args.args[3]["parameters"]
    operations = parameters["fixedOperations"]["value"]
    # APIM rejects API policies above 512 KiB; keep a 32 KiB margin on every tier.
    parent_bytes = len(parameters["parentPolicy"]["value"].encode())
    assert 512 * 1024 - parent_bytes >= 32 * 1024, (sku, parent_bytes)
    assert all(len(item["policy"].encode()) <= 480 * 1024 for item in operations)
    assert operations[0]["name"] == "anthropic-models"
    assert operations[0]["method"] == "POST"
    assert {item["name"]: fixed_policy_digest(item["policy"]) for item in operations} == (
        descriptor.operation_policies_sha256
    )
    assert (
        fixed_policy_digest(parameters["parentPolicy"]["value"]) == descriptor.parent_policy_sha256
    )
    assert descriptor.binding.model_additions_enabled
    assert descriptor.binding.models_path == "/v1/models"
    assert descriptor.registration.gateway_profile_id == request.gateway_profile_id
    assert descriptor.registration.probe_subscription_id == request.probe_subscription_id
    assert descriptor.api_name == "control-test"
    assert descriptor.expected_server == "unit-server.postgres.database.azure.com"
    parent = parse_policy(parameters["parentPolicy"]["value"])
    for header in (
        "x-turnstile-client-context", "x-turnstile-delegation-token",
        "x-turnstile-personal-budget-enforce",
    ):
        cleanup = parent.findall(f"./inbound/set-header[@name='{header}']")
        assert len(cleanup) == 1 and cleanup[0].get("exists-action") == "delete"
    token_limit = next(
        node for node in parent.iter("llm-token-limit")
        if "finops:subscription:" in node.get("counter-key", "")
    )
    assert token_limit.get("tokens-per-minute") == (
        '@((int)(long)context.Variables["applicationTokensPerMinute"])'
    )
    assert parent.find(".//set-variable[@name='effectiveApplicationTpm']") is None
    assert parent.find(
        ".//send-request[@response-variable-name='applicationRateLimitRead']",
    ) is not None
    router_marker = parent.find(".//set-variable[@name='routeRouterEnabled']")
    assert router_marker is not None and router_marker.get("value") == "@(true)"
    assert descriptor.binding.pool_enabled is True
    pool_marker = parent.find(".//set-variable[@name='routePoolEnabled']")
    assert pool_marker is not None and pool_marker.get("value") == "@(true)"
    chat = parse_policy(next(item["policy"] for item in operations
                             if item["name"] == "chat-completions"))
    assert chat.find("./backend/choose/when") is not None
    from tests.backend.model_platform.test_apim_onboarding import (
        assert_decision_and_image_program,
    )

    assert_decision_and_image_program(
        descriptor.binding, parameters["parentPolicy"]["value"],
        {item["name"]: item["policy"] for item in operations},
        {item["name"]: (item["method"], item["path"]) for item in operations},
    )
    delegation = parent.find(
        ".//validate-azure-ad-token[@header-name='x-turnstile-delegation-token']",
    )
    assert delegation is not None
    assert delegation.attrib["tenant-id"] == str(configuration.management_tenant_id)
    assert delegation.findtext("client-application-ids/application-id") == (
        "00000000-0000-4000-8000-000000000092"
    )
    assert delegation.findtext("required-claims/claim[@name='oid']/value") == (
        outputs["apiPrincipalId"]
    )
    trust = BudgetDelegationTrust(
        tenant_id=configuration.management_tenant_id,
        audience="https://management.azure.com/",
        client_ids=(UUID("00000000-0000-4000-8000-000000000092"),),
        object_ids=(UUID(outputs["apiPrincipalId"]),),
    )

    runtime = runtime_release_parameters(
        SecretMaterial(
            {"apimSubscriptionKey": "dashboard-key", "apimProbeSubscriptionKey": "probe-key"}, None
        ),
        outputs,
        {
            "webAppUrl": "https://observer.example.test",
            "adapterKeyNamedValueName": "turnstile-observer-key",
        },
        {"keep": "api"},
        {"keep": "publisher"},
        descriptor.model_dump(mode="json"),
        {"keep": "telemetry"},
        trust,
    )["parameters"]
    assert "TURNSTILE_FIXED_BOOTSTRAP_DESCRIPTOR" not in runtime["currentApiSettings"]["value"]
    publisher = runtime["currentControlPlaneSettings"]["value"]
    assert json.loads(publisher["TURNSTILE_FIXED_BOOTSTRAP_DESCRIPTOR"]) == (
        descriptor.model_dump(mode="json")
    )
    assert publisher["keep"] == "publisher"
    api = runtime["currentApiSettings"]["value"]
    target_id = str(request.gateway_profile_id)
    assert json.loads(api["BUDGET_DELEGATION_TARGETS"])[target_id] == {
        "audience": trust.audience,
        "allowed_origins": [f"https://{request.service_name}.azure-api.net/"],
    }
    for current in (api, publisher):
        assert json.loads(current["BUDGET_EXECUTION_TARGET_IDS"]) == [target_id]
        assert json.loads(current["BUDGET_DELEGATION_TRUST"]) == {
            target_id: trust.model_dump(mode="json"),
        }
    assert runtime["currentTelemetrySettings"]["value"] == {
        "keep": "telemetry",
        "BUDGET_EXECUTION_ENABLED": "true",
        "BUDGET_SETTLEMENT_ENABLED": "true",
    }
    saved = json.loads(inputs.state_path.with_suffix(".outputs.json").read_text())
    assert saved["pendingFixedBootstrap"] == descriptor.model_dump(mode="json")


def test_observer_is_ready_before_upgraded_runtime_packages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from scripts import deploy

    outputs = {
        "resourceGroupName": "turnstile-test", "apiName": "api-test",
        "apiPrincipalId": "00000000-0000-4000-8000-000000000091",
        "apimPrincipalId": "00000000-0000-0000-0000-000000000002",
        "apiUrl": "https://api-test.example.test", "controlPlaneFunctionName": "control-test",
        "telemetryFunctionName": "telemetry-test",
        "publisherQueueOrigin": "https://unitstore.queue.core.windows.net/",
        "webAppUrl": "https://observer-test.example.test", "acrName": "retained-registry",
    }
    arguments = build_parser().parse_args([
        "deploy", "--subscription", "00000000-0000-0000-0000-000000000001",
        "--parameters", str(_parameters(tmp_path / "parameters.json")),
        "--state", str(tmp_path / "state.json"), "--yes",
    ])
    for name in (
        "require_prerequisites", "validate_source_snapshot", "gateway_upgrade",
        "deployment_budget_delegation", "validate_flex_consumption_capabilities",
        "validate_postgres_capabilities", "_confirm_deployment", "what_if",
        "what_if_resource_group", "wait_for_health", "verify_frontend_asset", "verify_owner_login",
        "verify_function_indexing", "verify_telemetry_function_health", "restart_runtime_apps",
        "deployment_parameters", "runtime_release_parameters", "observer_parameters",
        "build_packages", "current_app_settings", "publisher_delivery_settings",
        "deploy_resource_group_template", "_write_outputs",
    ):
        monkeypatch.setattr(deploy, name, Mock(return_value={}))
    monkeypatch.setattr(deploy, "gateway_upgrade", Mock(return_value=None))
    monkeypatch.setattr(deploy, "load_saved_outputs", Mock(return_value=outputs))
    monkeypatch.setattr(deploy.ExistingCore, "from_outputs", Mock(return_value=None))
    monkeypatch.setattr(deploy, "load_or_create_secret_material", Mock(
        return_value=Mock(owner_password="offline-owner-password"),
    ))
    monkeypatch.setattr(deploy, "deployment_outputs", Mock(return_value=outputs))
    for name in ("source_version", "observer_source_version", "frontend_asset"):
        monkeypatch.setattr(deploy, name, Mock(return_value="offline-candidate"))
    events: list[str] = []
    for name in ("deploy_template", "build_and_start_observer",
                 "wait_for_observer_health", "deploy_packages"):
        monkeypatch.setattr(deploy, name, Mock(
            side_effect=lambda *args, event=name, **kwargs: events.append(event),
        ))
    execute(arguments, CommandRunner())
    assert events == [
        "deploy_template", "build_and_start_observer", "wait_for_observer_health",
        "deploy_packages",
    ]


@pytest.mark.parametrize("fault", [
    None, "parent", "operation", "contract", "missing_policy", "target", "digest",
    "missing_operation",
])
def test_new_fixed_program_can_be_redeployed_without_policy_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str | None,
) -> None:
    from typing import cast

    from scripts import deploy
    from scripts.apim_upgrade import ApimUpgradeError, AzureUpgradeBackend, GatewaySnapshot
    from turnstile_core.integrations.apim_policy_components import parse_policy, serialize_policy

    runtime = Mock(wraps=runtime_release_parameters)
    monkeypatch.setattr(sys.modules[__name__], "runtime_release_parameters", runtime)
    with monkeypatch.context() as initialization:
        test_initial_fixed_program_binds_compiled_policies_before_registration(
            tmp_path, initialization, False, "StandardV2",
        )
        applied = cast(Mock, deploy.deploy_template)
        inputs = applied.call_args.args[1]
        outputs = runtime.call_args.args[1]
        parameters = applied.call_args.args[3]["parameters"]
        descriptor = runtime.call_args.args[5]
    values = {name: entry["value"] for name, entry in parameters.items()}
    operations = values["fixedOperations"]
    current = GatewaySnapshot(
        values["revision"], values["apiProperties"], values["parentPolicy"],
        {operation["name"]: {
            "displayName": operation["name"], "method": operation["method"],
            "urlTemplate": operation["path"], "templateParameters": [], "responses": [],
        } for operation in operations},
        {operation["name"]: operation["policy"] for operation in operations},
    )
    if fault == "parent":
        from dataclasses import replace

        root = parse_policy(current.parent_policy)
        trust = root.find(".//set-variable[@name='routeTrust']")
        assert trust is not None
        trust.set("value", "f" * 64)
        current = replace(current, parent_policy=serialize_policy(root))
    elif fault == "operation":
        current.operation_policies["chat-completions"] = (
            "<policies><inbound><return-response /></inbound></policies>"
        )
    elif fault == "contract":
        current.operations["chat-completions"]["method"] = "GET"
    elif fault == "missing_policy":
        current.operation_policies["chat-completions"] = None
    elif fault == "target":
        descriptor["registration"]["resource_group"] = "other-resource-group"
    elif fault == "digest":
        descriptor["binding"]["program_sha256"] = "f" * 64
    elif fault == "missing_operation":
        del current.operations["chat-completions"]
    runner = Mock(spec=CommandRunner)
    runner.run_json.return_value = {"accessToken": "offline-token"}
    monkeypatch.setattr(AzureUpgradeBackend, "read", Mock(return_value=current))
    monkeypatch.setattr(deploy, "current_app_settings", Mock(return_value={
        "TURNSTILE_FIXED_BOOTSTRAP_DESCRIPTOR": json.dumps(descriptor),
    }))
    writes = Mock(side_effect=AssertionError("Redeployment must not rewrite fixed policies"))
    monkeypatch.setattr(deploy, "deploy_template", writes)
    monkeypatch.setattr(deploy, "_write_private_json", writes)

    if fault:
        with pytest.raises((DeploymentError, ApimUpgradeError)):
            deploy.gateway_upgrade(runner, inputs, outputs, "check")
    else:
        deploy.gateway_upgrade(runner, inputs, outputs, "check")
    writes.assert_not_called()
    assert runner.run_json.call_count == 1


@pytest.mark.parametrize("phase", ["complete", "missing", "changed_target", "checkpoint_conflict"])
def test_existing_program_delegation_uses_guarded_cutover(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: str,
) -> None:
    from contextlib import nullcontext
    from types import SimpleNamespace
    from typing import Any, cast

    from fastapi import Response

    from backend import bootstrap_storage_route as bootstrap
    from backend.http.model_platform import preview_gateway_program_upgrade
    from scripts import deploy
    from scripts.apim_upgrade import GatewaySnapshot
    from turnstile_core.config import Settings
    from turnstile_core.integrations.apim_budget_execution import bind_budget_delegation
    from turnstile_core.integrations.apim_policy_components import parse_policy, serialize_policy
    from turnstile_core.integrations.apim_storage_routes import (
        compact_fixed_policy,
        fixed_policy_digest,
        fixed_program_digest,
    )
    from turnstile_core.services.storage_route_publisher import _validate_program_cutover

    runtime = Mock(wraps=runtime_release_parameters)
    monkeypatch.setattr(sys.modules[__name__], "runtime_release_parameters", runtime)
    with monkeypatch.context() as initialization:
        test_initial_fixed_program_binds_compiled_policies_before_registration(
            tmp_path, initialization, False, "StandardV2",
        )
        descriptor = bootstrap.FixedInstallationDescriptor.model_validate_json(
            json.dumps(runtime.call_args.args[5]),
        )
        inputs = cast(Mock, deploy.deploy_template).call_args.args[1]
        parameters = cast(Mock, deploy.deploy_template).call_args.args[3]["parameters"]
        outputs = runtime.call_args.args[1]
        parent = parameters["parentPolicy"]["value"]
        trust = runtime.call_args.args[7]
    policies = {item["name"]: item["policy"]
                for item in parameters["fixedOperations"]["value"]}
    installed = bootstrap.installation_record(descriptor, "a" * 64)
    if phase != "complete":
        parent = compact_fixed_policy(bind_budget_delegation(
            parent, None, gateway_profile_id=descriptor.registration.gateway_profile_id,
        ))
        contracts = tuple(
            (name, *contract) for name, contract in installed.operation_contracts.items()
        )
        digest = fixed_program_digest(parent, policies, contracts)
        root = parse_policy(parent)
        marker = root.find(".//set-variable[@name='routeProgram']")
        assert marker is not None
        marker.set("value", digest)
        parent = serialize_policy(root)
        installed = installed.model_copy(update={
            "program": installed.program.model_copy(update={"program_sha256": digest}),
            "parent_policy_sha256": fixed_policy_digest(parent),
        })
    if phase == "changed_target":
        parent = parent.replace('name="routeTrust"', 'name="changedTrust"')
    repository = Mock()
    target_id = descriptor.registration.gateway_profile_id
    publication_id = "00000000-0000-4000-8000-000000000093"
    repository.effective_gateway_publication.return_value = {
        "id": publication_id, "resource_manifest": {"fixed_route_program": installed.model_dump()},
    }
    repository.get_gateway_profiles.return_value = [{"id": target_id, "config": {}}]
    connection = Mock()
    connection.transaction.side_effect = lambda: nullcontext()
    repository._connection.side_effect = lambda: nullcontext(connection)
    def save_checkpoint(statement: str, parameters: Any) -> Mock:
        assert "AND config = %s RETURNING id" in statement
        if phase == "checkpoint_conflict":
            return Mock(fetchone=Mock(return_value=None))
        repository.get_gateway_profiles.return_value[0]["config"] = parameters[0].obj
        return Mock(fetchone=Mock(return_value={"id": target_id}))
    connection.execute.side_effect = save_checkpoint
    management = Mock()
    management._read_policy.return_value = (
        httpx.Response(200, headers={"ETag": '"unit-etag"'}), parent,
    )
    management.route_program_operations.return_value = {
        name: (*contract, policies[name])
        for name, contract in installed.operation_contracts.items()
    }
    monkeypatch.setattr(bootstrap, "AzureApimPublisherClient", Mock(return_value=management))
    register = Mock()
    monkeypatch.setattr(bootstrap, "register_verified_program_upgrade", register)
    settings = Settings.model_construct(
        budget_delegation_trust={target_id: trust},
        ledger_table_endpoint=descriptor.binding.ledger_table_endpoint,
        ledger_table_name=descriptor.binding.ledger_table_name,
        apim_usage_observer_key_named_value=descriptor.binding.observer_key_named_value,
    )
    if phase in {"changed_target", "checkpoint_conflict"}:
        message = ("Gateway configuration changed" if phase == "checkpoint_conflict"
                   else "approved parent changed")
        with pytest.raises(RuntimeError, match=message):
            bootstrap.configure_budget_delegation(repository, settings, target_id)
        register.assert_not_called()
        management._request.assert_not_called()
    else:
        bootstrap.configure_budget_delegation(repository, settings, target_id)
        if phase == "complete":
            register.assert_not_called()
        else:
            upgrade = register.call_args.args[2]
            upgrade.require_previous(publication_id, installed)
            assert upgrade.installation.program.scope == installed.program.scope
            assert upgrade.installation.operation_policies_sha256 == (
                installed.operation_policies_sha256
            )
            assert register.call_args.kwargs["expected_parent_etag"] == '"unit-etag"'
            policy = parse_policy(register.call_args.kwargs["parent_policy"])
            assert policy.find(
                ".//validate-azure-ad-token[@header-name='x-turnstile-delegation-token']",
            ) is not None
            legacy = policy.find(".//set-variable[@name='routeLegacyProgram']")
            assert legacy is not None
            assert legacy.get("value") == installed.program.program_sha256
            _validate_program_cutover(
                register.call_args.kwargs["parent_policy"], installed, upgrade.installation,
                cast(Any, SimpleNamespace(gateway_profile_id=target_id, settings=SimpleNamespace(
                    ledger_table_endpoint=descriptor.binding.ledger_table_endpoint,
                    ledger_table_name=descriptor.binding.ledger_table_name,
                ))), management,
            )
            original = descriptor.model_copy(update={
                "binding": descriptor.binding.model_copy(update={
                    "program_sha256": installed.program.program_sha256,
                }),
                "parent_policy_sha256": installed.parent_policy_sha256,
            })
            repository.get_gateway_profiles.return_value = [{
                "id": target_id, "config": {
                    "fixed_route_program_upgrade": upgrade.model_dump(mode="json"),
                },
            }]
            registration = preview_gateway_program_upgrade(
                target_id, repository, "unit-owner", Response(),
            )
            for tampered in (
                None, "behavior", "legacy", "predecessor", "unregistered", "approval_history",
                "unbound_current",
            ):
                candidate = parse_policy(register.call_args.kwargs["parent_policy"])
                approval = json.loads(json.dumps(registration))
                if tampered == "behavior":
                    granted = candidate.find(
                        ".//set-variable[@name='budgetDelegatedPerson'][@value='@(true)']",
                    )
                    assert granted is not None
                    granted.set("value", "@(false)")
                elif tampered in {"legacy", "predecessor"}:
                    history = candidate.find(".//set-variable[@name='routeLegacyProgram']")
                    assert history is not None
                    if tampered == "predecessor":
                        owner = next(node for node in candidate.iter() if history in list(node))
                        index = list(owner).index(history) + 1
                        history = owner.makeelement(
                            "set-variable", {"name": "routePredecessorPrograms"},
                        )
                        owner.insert(index, history)
                    history.set("value", "f" * 64 if tampered == "legacy"
                                else json.dumps(["f" * 64]))
                elif tampered == "unregistered":
                    approval = None
                elif tampered == "approval_history":
                    approval["registration"]["installation"]["legacy_program_sha256"] = "f" * 64
                elif tampered == "unbound_current":
                    approval["current_installation"]["legacy_program_sha256"] = "f" * 64
                program_marker = candidate.find(".//set-variable[@name='routeProgram']")
                assert program_marker is not None
                program_marker.set("value", fixed_program_digest(
                    serialize_policy(candidate), policies, contracts,
                ))
                snapshot = GatewaySnapshot(
                    descriptor.binding.api_revision, parameters["apiProperties"]["value"],
                    serialize_policy(candidate),
                    {item["name"]: {"method": item["method"], "urlTemplate": item["path"]}
                     for item in parameters["fixedOperations"]["value"]}, policies,
                )
                if tampered:
                    with pytest.raises(DeploymentError):
                        deploy._validate_installed_fixed_program(
                            snapshot, original, inputs, outputs, trust, approval,
                        )
                else:
                    deploy._validate_installed_fixed_program(
                        snapshot, original, inputs, outputs, trust, approval,
                    )


@pytest.mark.parametrize("native_state", [
    "old", "candidate", "foreign", "interrupted", "proof_written", "proof_expired",
    "entry_interrupted", "entry_proof_written", "entry_proof_expired",
    "entry_missing_checkpoint", "entry_changed_trust", "entry_changed_publication",
    "entry_changed_target", "entry_changed_revision", "entry_changed_source",
    "entry_changed_candidate", "entry_foreign",
    "deployment_candidate", "deployment_foreign", "deployment_source",
    "deployment_source_target", "deployment_revision", "deployment_operation",
    "deployment_contract", "deployment_approval", "deployment_etag", "deployment_write_failure",
    "deployment_missing_source", "deployment_unreadable_source", "deployment_redacted_source",
    "deployment_source_descriptor", "deployment_path", "deployment_unknown", "deployment_mismatch",
    "deployment_healthy", "deployment_incomplete_target",
    "pool_upgrade", "pool_partial", "pool_written", "pool_operation_drift", "pool_registered",
    "router_upgrade", "router_registered",
    "trace_upgrade", "trace_current", "trace_candidate_operation", "trace_etag", "trace_partial",
    "trace_written", "catalog_upgrade", "catalog_expired_proof", "catalog_short_proof",
    "catalog_proof_conflict", "catalog_future_proof", "user_refresh",
])
def test_real_delegation_cutover_xml_roundtrip_and_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native_state: str,
    legacy_budget_profile: tuple[str, int, bool, bool] | None = None,
) -> None:
    from contextlib import nullcontext
    from dataclasses import replace
    from types import SimpleNamespace
    from typing import Any, cast
    from uuid import UUID
    from xml.etree import ElementTree as ET

    from pydantic import SecretStr

    from backend import bootstrap_storage_route as bootstrap
    from scripts import deploy
    from tests.backend.model_platform.control_plane_support import (
        GatewayControlPlaneService,
        bedrock_publication,
    )
    from turnstile_core.config import Settings
    from turnstile_core.domain.control_plane import (
        GatewayReleaseSpec,
        PublicationKind,
        PublicationStatus,
    )
    from turnstile_core.domain.storage_routes import (
        ActiveRouteHead,
        ConfigurationApproval,
        ProgramCapabilityProof,
        RouteSnapshot,
        catalog_digest,
        configuration_manifests,
        document_digest,
    )
    from turnstile_core.integrations.apim_control_plane_contract import PolicyCompilationError
    from turnstile_core.integrations.apim_storage_routes import (
        compile_fixed_route_program,
        fixed_policy_digest,
        fixed_program_digest,
    )
    from turnstile_core.integrations.storage_route_projection import RouteProjectionConflict
    from turnstile_core.persistence.in_memory import InMemoryRepository
    from turnstile_core.services import storage_route_publisher as routes

    runtime = Mock(wraps=runtime_release_parameters)
    monkeypatch.setattr(sys.modules[__name__], "runtime_release_parameters", runtime)
    monkeypatch.setattr(bootstrap, "_CONVERGED_REFRESH", {})
    verification_keys: list[dict[str, Any]] = []
    with monkeypatch.context() as setup:
        compiler = Mock(wraps=compile_fixed_route_program)
        setup.setattr(deploy, "compile_fixed_route_program", compiler)
        test_initial_fixed_program_binds_compiled_policies_before_registration(
            tmp_path, setup, False,
            legacy_budget_profile[0] if legacy_budget_profile else "StandardV2",
        )
        parameters = cast(Mock, deploy.deploy_template).call_args.args[3]["parameters"]
        deployment_inputs = cast(Mock, deploy.deploy_template).call_args.args[1]
        deployment_outputs = {
            **runtime.call_args.args[1], "apiUrl": "https://api-test.example.test",
            "publisherQueueOrigin": "https://unitstore.queue.core.windows.net/",
        }
        descriptor = bootstrap.FixedInstallationDescriptor.model_validate_json(
            json.dumps(runtime.call_args.args[5]),
        )
        old_parent = parameters["parentPolicy"]["value"]
        trust = runtime.call_args.args[7]
        if legacy_budget_profile is not None:
            from cryptography.hazmat.primitives.asymmetric import rsa

            from backend.services.client_user_gateway import gateway_verification_key
            from turnstile_core.integrations.apim_budget_execution import LEGACY_EXECUTION_DECISION
            from turnstile_core.integrations.apim_policy_components import (
                parse_policy,
                serialize_policy,
            )
            from turnstile_core.integrations.client_gateway_policy import (
                compose_gateway_user_policy,
            )

            verification_keys = [
                gateway_verification_key(
                    rsa.generate_private_key(public_exponent=65537, key_size=2048),
                    f"unit-legacy-signer-{index}",
                )
                for index in range(legacy_budget_profile[1])
            ]
            def authorize(policy: str) -> str:
                return compose_gateway_user_policy(
                    policy, issuer="https://platform.example.com",
                    gateway_profile_id=descriptor.registration.gateway_profile_id,
                    public_keys=verification_keys,
                    ledger_endpoint=descriptor.binding.ledger_table_endpoint,
                    ledger_table=descriptor.binding.ledger_table_name,
                )
            original = compiler._mock_wraps(
                authorize(compiler.call_args.args[0]), compiler.call_args.args[1],
                **{**compiler.call_args.kwargs,
                   "canonical_parent": authorize(compiler.call_args.kwargs["canonical_parent"])},
            )
            # Recreate the approved legacy format without changing the runtime byte gate.
            def previous_diagnostics(policy: str) -> str:
                root = parse_policy(policy)
                for decision in root.findall(".//set-variable[@name='executionDecision']"):
                    decision.set("value", LEGACY_EXECUTION_DECISION)
                variables = (
                    "Organization", "OrganizationId", "Department", "DepartmentId",
                    "Project", "ProjectId", "Agent", "AgentId", "Workflow", "RunId",
                    "RequestSource", "Model", "ModelId", "User", "UserId", "Runtime",
                )
                for event in root.iter("log-to-eventhub"):
                    if event.text is not None:
                        event.text = re.sub(
                            r"foreach\s*\(\s*var\s+field\s+in\s+fields\s*\)\s*\{[^}]*\}",
                            "var variables = new[] { "
                            + ", ".join(json.dumps("telemetry" + field) for field in variables)
                            + ' }; for (int i = 0; i < fields.Length; i++) { '
                            'e[fields[i]] = v.GetValueOrDefault<string>(variables[i], '
                            '"unattributed"); }',
                            event.text,
                        )
                return serialize_policy(root)
            policies = {name: previous_diagnostics(policy)
                        for name, policy in original.operation_policies}
            parent = parse_policy(previous_diagnostics(original.parent_policy))
            if native_state.startswith("legacy_"):
                decisions = parent.findall(".//set-variable[@name='executionDecision']")
                assert len(decisions) > 1
                for decision in decisions[-1:] if native_state.endswith("_last") else decisions:
                    if native_state.startswith("legacy_modified"):
                        decision.set("value", LEGACY_EXECUTION_DECISION.replace(
                            'new JProperty("limit",', 'new JProperty("forged_limit",', 1,
                        ))
                    else:
                        decision.set("name", "unknownExecutionDecision")
            digest = fixed_program_digest(
                serialize_policy(parent), policies, original.operation_contracts,
            )
            marker = parent.find(".//set-variable[@name='routeProgram']")
            assert marker is not None
            marker.set("value", digest)
            old_parent = serialize_policy(parent)
            assert len(old_parent.encode("utf-8")) > 491520
            parameters = {**parameters, "fixedOperations": {"value": [
                {"name": name, "method": method, "path": path, "policy": policies[name]}
                for name, method, path in original.operation_contracts
            ]}}
            descriptor = descriptor.model_copy(update={
                "binding": original.binding.model_copy(update={"program_sha256": digest}),
                "parent_policy_sha256": fixed_policy_digest(old_parent),
                "operation_policies_sha256": {
                    name: fixed_policy_digest(policy) for name, policy in policies.items()
                },
            })
        if native_state.startswith("catalog_"):
            from turnstile_core.integrations.apim_policy_components import (
                parse_policy,
                serialize_policy,
            )
            from turnstile_core.integrations.apim_storage_routes import auxiliary_operation

            original = compiler._mock_wraps(*compiler.call_args.args, **compiler.call_args.kwargs)
            parent = parse_policy(original.parent_policy)
            policies = dict(original.operation_policies)
            policies["models"] = auxiliary_operation()
            digest = fixed_program_digest(
                serialize_policy(parent), policies, original.operation_contracts,
            )
            program_marker = parent.find(".//set-variable[@name='routeProgram']")
            assert program_marker is not None
            program_marker.set("value", digest)
            previous_program = replace(
                original, binding=original.binding.model_copy(update={"program_sha256": digest}),
                parent_policy=serialize_policy(parent), operation_policies=tuple(policies.items()),
            )
            old_parent = previous_program.parent_policy
            assert previous_program.binding.pool_enabled and previous_program.binding.router_enabled
            parameters = {**parameters, "fixedOperations": {"value": [
                {"name": name, "method": method, "path": path, "policy": policies[name]}
                for name, method, path in previous_program.operation_contracts
            ]}}
            descriptor = descriptor.model_copy(update={
                "binding": previous_program.binding,
                "parent_policy_sha256": fixed_policy_digest(old_parent),
                "operation_policies_sha256": {
                    name: fixed_policy_digest(policy) for name, policy in policies.items()
                },
            })
        if native_state.startswith("trace_") and native_state != "trace_current":
            from turnstile_core.integrations.apim_model_availability import admission_guard
            from turnstile_core.integrations.apim_policy_components import (
                parse_policy,
                serialize_policy,
            )

            original = compiler._mock_wraps(*compiler.call_args.args, **compiler.call_args.kwargs)
            parent = parse_policy(original.parent_policy)
            owners = {child: owner for owner in parent.iter() for child in owner}
            for marker in parent.findall(".//set-variable[@name='availabilityBindingValid']"):
                guard = owners[owners[marker]]
                legacy = serialize_policy(admission_guard(
                    native_gateway_scope=original.binding.native_gateway_scope,
                ))
                for parameter, value in (
                    ("__GATEWAY_PROFILE_ID__", original.binding.scope.target_id),
                    ("__LEDGER_TABLE_ENDPOINT__", original.binding.ledger_table_endpoint),
                    ("__LEDGER_TABLE_NAME__", original.binding.ledger_table_name),
                ):
                    legacy = legacy.replace(parameter, value)
                owner = owners[guard]
                owner[list(owner).index(guard)] = parse_policy(legacy)
            policies = dict(original.operation_policies)
            chat = parse_policy(policies["chat-completions"])
            denied = next(node for node in chat.iter("when") if node.get("condition") ==
                          '@(!(bool)context.Variables["routerNativeDocumentReady"])')
            for node in list(denied):
                if node.tag == "log-to-eventhub" or node.get("name") == "telemetryUsageId":
                    denied.remove(node)
            policies["chat-completions"] = serialize_policy(chat)
            digest = fixed_program_digest(
                serialize_policy(parent), policies, original.operation_contracts,
            )
            program_marker = parent.find(".//set-variable[@name='routeProgram']")
            assert program_marker is not None
            program_marker.set("value", digest)
            previous_program = replace(
                original, binding=original.binding.model_copy(update={"program_sha256": digest}),
                parent_policy=serialize_policy(parent), operation_policies=tuple(policies.items()),
            )
            old_parent = previous_program.parent_policy
            assert previous_program.binding.pool_enabled and previous_program.binding.router_enabled
            parameters = {**parameters, "fixedOperations": {"value": [
                {"name": name, "method": method, "path": path, "policy": policies[name]}
                for name, method, path in previous_program.operation_contracts
            ]}}
            descriptor = descriptor.model_copy(update={
                "binding": previous_program.binding,
                "parent_policy_sha256": fixed_policy_digest(old_parent),
                "operation_policies_sha256": {
                    name: fixed_policy_digest(policy) for name, policy in policies.items()
                },
            })
        if native_state.startswith(("pool_", "router_")):
            previous_program = compiler._mock_wraps(
                compiler.call_args.args[0],
                compiler.call_args.args[1].model_copy(update=(
                    {"router_enabled": False} if native_state.startswith("router_")
                    else {"pool_enabled": False}
                )),
                **compiler.call_args.kwargs,
            )
            old_parent = previous_program.parent_policy
            previous_policies = dict(previous_program.operation_policies)
            parameters = {**parameters, "fixedOperations": {"value": [
                {"name": name, "method": method, "path": path, "policy": previous_policies[name]}
                for name, method, path in previous_program.operation_contracts
            ]}}
            descriptor = descriptor.model_copy(update={
                "binding": previous_program.binding,
                "parent_policy_sha256": fixed_policy_digest(old_parent),
                "operation_policies_sha256": {
                    name: fixed_policy_digest(policy) for name, policy in previous_policies.items()
                },
            })
    target = descriptor.registration.gateway_profile_id
    deployment = native_state.startswith("deployment_")
    arm_parameters = json.loads(json.dumps(parameters))
    if native_state == "deployment_source":
        arm_parameters["parentPolicy"]["value"] = old_parent.replace(
            'name="routeTrust"', 'name="drift"',
        )
    elif native_state == "deployment_source_target":
        arm_parameters["apimName"]["value"] = "other-apim"
    previous = bootstrap.installation_record(descriptor, "b" * 64)
    operations = {item["name"]: (item["method"], item["path"], item["policy"])
                  for item in parameters["fixedOperations"]["value"]}
    repository, management = Mock(), Mock()
    registration = Mock()
    repository.get_gateway_profiles.return_value = [{"id": target, "config": {}}]
    connection = Mock()
    connection.transaction.side_effect = lambda: nullcontext()
    repository._connection.side_effect = lambda: nullcontext(connection)
    def save_checkpoint(statement: str, parameters: Any) -> Mock:
        repository.get_gateway_profiles.return_value[0]["config"] = parameters[0].obj
        return Mock(fetchone=Mock(return_value={"id": target}))
    connection.execute.side_effect = save_checkpoint
    repository.effective_gateway_publication.return_value = {
        "id": str(UUID(int=75)),
        "resource_manifest": {"fixed_route_program": previous.model_dump()},
    }
    management._read_policy.return_value = (
        httpx.Response(200, headers={"ETag": '"old"'}), old_parent,
    )
    management.route_program_operations.return_value = operations
    settings = Settings.model_construct(
        budget_delegation_trust={target: (
            trust if native_state.startswith(("trace_", "catalog_"))
            or legacy_budget_profile is not None and not legacy_budget_profile[3]
            else trust.model_copy(update={"client_ids": (UUID(int=94),)})
        )},
        ledger_table_endpoint=descriptor.binding.ledger_table_endpoint,
        ledger_table_name=descriptor.binding.ledger_table_name,
        apim_usage_observer_key_named_value=descriptor.binding.observer_key_named_value,
    )
    if native_state == "user_refresh" or (
        legacy_budget_profile is not None and legacy_budget_profile[2]
    ):
        from cryptography.hazmat.primitives.asymmetric import rsa

        from backend.services.client_user_gateway import gateway_verification_key

        signing = verification_keys[0] if verification_keys else gateway_verification_key(
            rsa.generate_private_key(public_exponent=65537, key_size=2048), "unit-user-signer",
        )
        authorization_store = Mock()
        authorization_store.gateway_authorizations.return_value = [{"gateway_profile_id": target}]
        authorization_store.active_gateway_signing_key.return_value = {"public_key": signing}
        monkeypatch.setattr(
            "turnstile_core.services.client_gateway_authorization.ClientGatewayStore",
            Mock(return_value=authorization_store),
        )
        settings = settings.model_copy(update={
            "client_gateway_enabled": True, "client_gateway_issuer": "https://platform.example.com",
            "database_url": "postgresql:///isolated",
            "budget_delegation_trust": settings.budget_delegation_trust
            if legacy_budget_profile is not None else {target: trust},
        })
    prior_config: dict[str, Any] = {}
    current_installation = previous
    if native_state in {"pool_registered", "router_registered"}:
        from turnstile_core.integrations.apim_budget_execution import bind_budget_delegation

        prior_upgrade, old_parent = bootstrap.prepare_budget_delegation_upgrade(
            previous, str(UUID(int=75)), bind_budget_delegation(
                old_parent, settings.budget_delegation_trust[target], gateway_profile_id=target,
            ), operations,
        )
        if native_state == "router_registered":
            prior_config["fixed_route_program_upgrade_history"] = [
                prior_upgrade.model_dump(mode="json"),
            ]
            prior_upgrade, old_parent = bootstrap.prepare_budget_delegation_upgrade(
                prior_upgrade.installation, str(UUID(int=75)), bind_budget_delegation(
                    old_parent, settings.budget_delegation_trust[target].model_copy(update={
                        "client_ids": (UUID(int=95),),
                    }), gateway_profile_id=target,
                ), operations,
            )
        current_installation = prior_upgrade.installation
        prior_config["fixed_route_program_upgrade"] = prior_upgrade.model_dump(mode="json")
        repository.get_gateway_profiles.return_value[0]["config"] = dict(prior_config)
        management._read_policy.return_value = (
            httpx.Response(200, headers={"ETag": '"old"'}), old_parent,
        )
    with monkeypatch.context() as capture:
        capture.setattr(bootstrap, "AzureApimPublisherClient", Mock(return_value=management))
        capture.setattr(bootstrap, "register_verified_program_upgrade", registration)
        capture.setattr(bootstrap, "apim_target_client_config_resolver", Mock())
        if native_state.startswith("legacy_"):
            with pytest.raises(PolicyCompilationError, match="control flow changed"):
                bootstrap.configure_budget_delegation(repository, settings, target)
            registration.assert_not_called()
            connection.execute.assert_not_called()
            management._request.assert_not_called()
            return
        bootstrap.configure_budget_delegation(repository, settings, target)
    if native_state == "trace_current":
        registration.assert_not_called()
        management.route_program_operations.assert_not_called()
        management._request.assert_not_called()
        return
    if native_state.startswith(("trace_", "catalog_")):
        registration.assert_called_once()
    upgrade = registration.call_args.args[2]
    candidate = registration.call_args.kwargs["parent_policy"]
    repository.get_gateway_profiles.return_value = [{"id": target, "config": dict(prior_config)}]
    version = str(UUID(int=76))
    _, manifest, dependencies = configuration_manifests(
        previous.program.scope, version, (), {}, 1100,
    )
    approval = ConfigurationApproval(
        approval_id=str(UUID(int=77)), scope=previous.program.scope, route_version=version,
        generation=1, manifest_sha256=manifest, dependency_manifest_sha256=dependencies,
        catalog_sha256=catalog_digest(()), entry_count=0,
        required_program_sha256=previous.program.program_sha256, required_profiles=(),
        budget_epoch=str(descriptor.epoch), issued_epoch=1100, activate_before_epoch=1700,
    )
    snapshot = RouteSnapshot.prepare(approval, (), {}, 1100)
    head = ActiveRouteHead(approval=approval, activated_epoch=1100)
    source = GatewayControlPlaneService(InMemoryRepository()).publish(bedrock_publication(), "unit")
    source = source.model_copy(update={
        "id": UUID(int=75), "gateway_profile_id": target, "status": PublicationStatus.ACTIVE,
        "publication_kind": PublicationKind.ROUTE_RECONCILE, "generation": 1,
        "base_release_id": None, "apim_revision": previous.program.api_revision,
        "policy_sha256": previous.program.program_sha256,
        "desired_spec": GatewayReleaseSpec(
            gateway_profile_id=target, bindings=[], discovery_models=[],
        ),
        "resource_manifest": {"fixed_route_program": previous.model_dump(mode="json"),
                              "fixed_route_snapshot": snapshot.model_dump(mode="json"),
                              "fixed_route_head": head.model_dump(mode="json")},
    })
    repository.effective_gateway_publication.return_value = source.model_dump(mode="python")
    original_publication = source.model_dump(mode="python")
    repository.model_availability_proof_guard.side_effect = lambda *_, **__: nullcontext()
    proof = ProgramCapabilityProof(
        proof_id=str(UUID(int=78)), identity=current_installation.program,
        supported_profiles=previous.supported_profiles,
        issued_epoch=(
            1120 if native_state == "catalog_future_proof" else 950 if native_state in {
                "catalog_expired_proof", "catalog_proof_conflict",
            } else 1010 if native_state == "catalog_short_proof" else 1050
        ),
        expires_epoch=(
            1150 if native_state == "catalog_future_proof" else 1070 if native_state in {
                "catalog_expired_proof", "catalog_proof_conflict",
            } else 1130 if native_state == "catalog_short_proof" else 1170
        ),
    )
    already_written = native_state in {
        "candidate", "proof_written", "proof_expired", "deployment_candidate",
    }
    current: dict[str, Any] = {"parent": candidate if already_written else
               ET.tostring(ET.fromstring(candidate), encoding="unicode")
               if deployment else
               '<policies><inbound><return-response /></inbound></policies>'
               if native_state == "foreign" else old_parent,
               "etag": '"old"', "proof": proof}
    if native_state == "deployment_healthy":
        current["parent"] = old_parent
    if native_state in {"proof_written", "proof_expired"}:
        current["proof"] = proof.model_copy(update={
            "identity": upgrade.installation.program,
                **({"issued_epoch": 900, "expires_epoch": 1020}
                    if native_state == "proof_expired" else {}),
        })
    writes: list[str] = []
    interrupt_pool = [native_state in {"pool_partial", "trace_partial"}]
    operation_heads: dict[str, int] = {}
    deployment_events: list[str] = []
    cutover_inputs: list[Any] = []
    arm_history_reads: list[str] = []
    def request(method: str, path: str, **kwargs: Any) -> httpx.Response:
        if native_state == "trace_etag" and method == "HEAD" and "/operations/" in path:
            operation_heads[path] = operation_heads.get(path, 0) + 1
            if operation_heads[path] > 1:
                return httpx.Response(200, headers={"ETag": '"concurrent"'})
        if method == "PUT":
            assert kwargs["extra_headers"] == {"If-Match": current["etag"]}
            stored = ET.tostring(ET.fromstring(
                kwargs["json_body"]["properties"]["value"],
            ), encoding="unicode")
            if "/operations/" in path:
                name = path.split("/operations/", 1)[1].split("/", 1)[0]
                method_name, template, _ = operations[name]
                operations[name] = (method_name, template, stored)
            else:
                current["parent"] = stored
                current["etag"] = '"new"'
            writes.append(path)
            if interrupt_pool[0] and "/operations/" in path:
                interrupt_pool[0] = False
                raise ValueError("Injected Pool operation interruption")
        return httpx.Response(200, headers={"ETag": current["etag"]})
    management._request.side_effect = request
    management._read_policy.side_effect = lambda *_: (
        httpx.Response(200, headers={"ETag": current["etag"]}), current["parent"],
    )
    management.current_revision.return_value = previous.program.api_revision
    management.revision_api_policy.side_effect = lambda *_: current["parent"]
    entry = native_state.startswith("entry_")
    registration_failure = [native_state in {"entry_proof_written", "entry_proof_expired"}]
    reject = [native_state in {
        "interrupted", "deployment_write_failure", "pool_written", "trace_written",
    } or entry and not registration_failure[0]]
    def probe(request: httpx.Request) -> httpx.Response:
        if request.url.host == "management.azure.com":
            if request.method == "GET":
                arm_history_reads.append(str(request.url))
            return httpx.Response(200, headers={"ETag": current["etag"]}, json={"properties": {
                "provisioningState": "Succeeded", "parameters": {
                    name: {} if name in {"parentPolicy", "apiProperties", "fixedOperations"}
                    else value for name, value in arm_parameters.items()
                },
            }})
        if request.url.host == "control-test.azurewebsites.net":
            import azure.functions as func

            from functions.control_plane import function_app as control_plane

            assert deployment_events[-1] == "indexing"
            assert "packages" in deployment_events and "started" in deployment_events
            assert request.headers["x-functions-key"] == "offline-function-key"
            cutover_inputs.append(json.loads(request.content))
            result = control_plane.cutover_gateway_program(func.HttpRequest(
                method="POST", url=str(request.url), headers=dict(request.headers),
                body=request.content, route_params={"target_id": str(target)},
            ))
            deployment_events.append("cutover")
            if native_state == "deployment_unknown":
                raise httpx.ReadTimeout("Injected unknown cutover result", request=request)
            if native_state == "deployment_mismatch":
                return httpx.Response(200, json={"unconfirmed": True})
            return httpx.Response(result.status_code, content=result.get_body())
        is_new = fixed_policy_digest(current["parent"]) == upgrade.installation.parent_policy_sha256
        if reject[0] and is_new:
            reject[0] = False
            return httpx.Response(503)
        program = upgrade.installation.program if is_new else current_installation.program
        headers = {"abi": "2", "nonce": request.headers["x-turnstile-route-probe"],
                   "target": program.scope.target_id, "api": program.scope.api_id,
                   "revision": program.api_revision, "gateway": program.scope.gateway_id,
                   "instance": program.instance_id, "program": program.program_sha256,
                   "trust": program.trust_binding_sha256}
        if request.url.path.endswith("/configuration"):
            headers.update(version=version, generation="1", epoch=str(descriptor.epoch))
        return httpx.Response(204, headers={"x-turnstile-route-" + name: value
                                          for name, value in headers.items()})
    projection = Mock()
    def read_proof(identity: Any) -> Any:
        if current["proof"].identity != identity:
            raise RouteProjectionConflict("ROUTE_PROGRAM_PROOF_IDENTITY_CHANGED")
        return current["proof"], 'W/"proof"'
    projection.read_program_proof.side_effect = read_proof
    projection.read_active.return_value = (head, 'W/"head"')
    projection.publish_upgraded_program_proof.side_effect = lambda *args: current.update(
        proof=args[2],
    )
    projection.publish_program_proof.side_effect = lambda *args: current.update(proof=args[0])
    if native_state == "catalog_proof_conflict":
        projection.publish_program_proof.side_effect = RouteProjectionConflict(
            "UNIT_PROGRAM_PROOF_ETAG_CHANGED",
        )
    configurations = Mock()
    configurations.resolve.return_value = SimpleNamespace(
        gateway_profile_id=target, route_target_identity_sha256=previous.target_identity_sha256,
        settings=SimpleNamespace(apim_api_id=previous.program.scope.api_id,
            client_gateway_enabled=settings.client_gateway_enabled,
            client_gateway_issuer=settings.client_gateway_issuer,
            database_url=settings.database_url,
            apim_gateway_url=previous.gateway_endpoint,
            apim_probe_subscription_id=previous.publisher_subscription_id,
            apim_probe_subscription_key=SecretStr("unit-key"),
            ledger_table_endpoint=descriptor.binding.ledger_table_endpoint,
            ledger_table_name=descriptor.binding.ledger_table_name,
            apim_usage_observer_key_named_value=descriptor.binding.observer_key_named_value,
            control_plane_parent_policy_path=Path(__file__).resolve().parents[3]
            / "infra/policies/foundry-finops-policy.xml",
            budget_delegation_trust=settings.budget_delegation_trust),
    )
    recorded: list[Any] = []
    def record(value: Any, digest: str, **options: Any) -> None:
        options["before_record"]()
        if registration_failure[0]:
            registration_failure[0] = False
            raise ValueError("Injected registration failure")
        recorded.append(value)
    repository.record_fixed_program_upgrade.side_effect = record
    real_client = httpx.Client
    monkeypatch.setattr(routes, "AzureApimPublisherClient", Mock(return_value=management))
    monkeypatch.setattr(routes, "TableRouteProjection", Mock(return_value=projection))
    monkeypatch.setattr(httpx, "Client", lambda **kwargs: real_client(
        **kwargs, transport=httpx.MockTransport(probe),
    ))
    def register_from_entry(*args: Any, **kwargs: Any) -> None:
        if native_state == "trace_candidate_operation":
            from turnstile_core.integrations.apim_policy_components import (
                parse_policy,
                serialize_policy,
            )

            candidate_operations = dict(kwargs["operation_policies"])
            operation = parse_policy(candidate_operations["chat-completions"])
            inbound = operation.find("inbound")
            assert inbound is not None
            header = ET.Element("set-header", {"name": "x-user-id", "exists-action": "override"})
            ET.SubElement(header, "value").text = "forged-person@example.test"
            inbound.insert(0, header)
            candidate_operations["chat-completions"] = serialize_policy(operation)
            changed, changed_parent = bootstrap.prepare_budget_delegation_upgrade(
                current_installation, str(source.id), kwargs["parent_policy"],
                {name: (method, path, candidate_operations[name])
                 for name, (method, path, _) in operations.items()},
            )
            args = (*args[:2], changed, *args[3:])
            kwargs = {**kwargs, "parent_policy": changed_parent,
                      "operation_policies": candidate_operations}
        routes.register_verified_program_upgrade(*args, **kwargs, clock=lambda: 1100)
    entry_registration = Mock(side_effect=register_from_entry)
    monkeypatch.setattr(bootstrap, "AzureApimPublisherClient", Mock(return_value=management))
    monkeypatch.setattr(bootstrap, "register_verified_program_upgrade", entry_registration)
    monkeypatch.setattr(bootstrap, "apim_target_client_config_resolver", lambda *_: configurations)
    def cutover() -> None:
        if entry or native_state.startswith(("pool_", "router_", "trace_", "catalog_", "user_")):
            bootstrap.configure_budget_delegation(repository, settings, target)
            return
        routes.register_verified_program_upgrade(
            repository, configurations, upgrade, document_digest({}), clock=lambda: 1100,
            parent_policy=candidate, expected_parent_etag=current["etag"],
        )
    if native_state == "catalog_proof_conflict":
        with pytest.raises(RouteProjectionConflict, match="UNIT_PROGRAM_PROOF_ETAG_CHANGED"):
            cutover()
        assert not writes and not recorded
        assert current["proof"] == proof
        assert current["parent"] == old_parent
        return
    if native_state == "catalog_future_proof":
        with pytest.raises(PolicyCompilationError, match="previous proof window is too short"):
            cutover()
        projection.publish_program_proof.assert_not_called()
        assert not writes and not recorded
        assert current["proof"] == proof and current["parent"] == old_parent
        return
    if native_state in {"trace_candidate_operation", "trace_etag"}:
        with pytest.raises(PolicyCompilationError):
            cutover()
        assert not writes and not recorded
        assert repository.effective_gateway_publication.return_value == original_publication
        return
    if deployment:
        import getpass

        from fastapi import Response

        from backend.http.model_platform import preview_gateway_program_upgrade
        from functions.control_plane import function_app as control_plane
        from scripts.apim_upgrade import AzureUpgradeBackend, GatewaySnapshot

        source_path = tmp_path / "original-fixed-program.outputs.json"
        deploy._write_private_json(source_path, {
            "pendingFixedBootstrap": descriptor.model_dump(mode="json"),
            "pendingFixedProgramParameters": {"parameters": arm_parameters},
        })
        if native_state in {
            "deployment_redacted_source", "deployment_source_descriptor",
            "deployment_incomplete_target",
        }:
            retained = json.loads(source_path.read_text())
            if native_state == "deployment_redacted_source":
                del retained["pendingFixedProgramParameters"]["parameters"]["parentPolicy"]["value"]
            elif native_state == "deployment_incomplete_target":
                del retained["pendingFixedProgramParameters"]["parameters"]["apimName"]
            else:
                retained["pendingFixedBootstrap"]["registration"]["api_id"] = "other"
            deploy._write_private_json(source_path, retained)
        elif native_state in {"deployment_unreadable_source", "deployment_healthy"}:
            source_path = tmp_path / "absent-original.outputs.json"
        runner = Mock(spec=CommandRunner)
        runner.run_json.side_effect = lambda command: (
            {"default": "offline-function-key"} if "keys" in command
            else {"accessToken": "offline-token"}
        )
        if native_state == "deployment_foreign":
            current["parent"] = candidate.replace('name="routeTrust"', 'name="drift"')
        elif native_state == "deployment_operation":
            operation = operations["chat-completions"]
            operations["chat-completions"] = (
                operation[0], operation[1], "<policies><inbound /></policies>",
            )
        elif native_state == "deployment_contract":
            operation = operations["chat-completions"]
            operations["chat-completions"] = ("GET", operation[1], operation[2])
        monkeypatch.setattr(AzureUpgradeBackend, "read", lambda *_: GatewaySnapshot(
            "other" if native_state == "deployment_revision" else previous.program.api_revision,
            {**parameters["apiProperties"]["value"],
             **({"path": "other"} if native_state == "deployment_path" else {})}, current["parent"],
            {name: {"method": method, "urlTemplate": path}
             for name, (method, path, _) in operations.items()},
            {name: policy for name, (_, _, policy) in operations.items()},
        ))
        monkeypatch.setattr(deploy, "current_app_settings", lambda *_: {
            "TURNSTILE_FIXED_BOOTSTRAP_DESCRIPTOR": descriptor.model_dump_json(),
        })
        monkeypatch.setattr(deploy, "deployment_budget_delegation", lambda *_: (
            settings.budget_delegation_trust[target]
        ))
        monkeypatch.setattr(getpass, "getpass", lambda *_: "offline-owner-password")
        def approved_preview(*args: Any) -> Any:
            result = preview_gateway_program_upgrade(target, repository, "unit-owner", Response())
            if native_state == "deployment_approval":
                result["current_installation"]["parent_policy_sha256"] = "f" * 64
            return result
        monkeypatch.setattr(deploy, "verify_initial_fixed_program", approved_preview)
        def deployment_args(action: str) -> Any:
            return deploy.build_parser().parse_args([
                action, "--subscription", deployment_inputs.subscription,
                "--parameters", str(deployment_inputs.parameters_path),
                "--state", str(deployment_inputs.state_path), "--yes",
                *([] if native_state == "deployment_missing_source"
                  else ["--fixed-program-source", str(source_path)]),
            ])
        if native_state in {
            "deployment_foreign", "deployment_source", "deployment_source_target",
            "deployment_revision", "deployment_operation", "deployment_contract",
            "deployment_approval",
            "deployment_missing_source", "deployment_unreadable_source",
            "deployment_redacted_source",
            "deployment_source_descriptor", "deployment_path",
            "deployment_incomplete_target",
        }:
            monkeypatch.setattr(deploy, "require_prerequisites", lambda *_: None)
            monkeypatch.setattr(deploy, "validate_source_snapshot", lambda *_: None)
            monkeypatch.setattr(deploy, "load_saved_outputs", lambda *_: deployment_outputs)
            unavailable = "requires --fixed-program-source" if (
                native_state == "deployment_missing_source"
            ) else "recovery source" if native_state in {
                "deployment_unreadable_source", "deployment_redacted_source",
                "deployment_source_descriptor", "deployment_incomplete_target",
            } else None
            with pytest.raises(DeploymentError, match=unavailable):
                deploy.execute(deployment_args("plan"), runner)
            assert not writes and not recorded and not deployment_events
            assert not arm_history_reads
            return
        recovery = deploy.gateway_upgrade(
            runner, deployment_inputs, deployment_outputs, "check",
            fixed_program_source=source_path,
        )
        assert not writes and not recorded
        if native_state == "deployment_healthy":
            assert recovery is None
        else:
            assert recovery is not None
            assert recovery[0].upgrade == upgrade
            assert recovery[0].parent_policy == candidate
        monkeypatch.setattr(control_plane, "get_settings", lambda: Settings.model_construct(
            control_plane_enabled=True,
        ))
        monkeypatch.setattr(control_plane, "create_repository", lambda *_: repository)
        monkeypatch.setattr(control_plane, "apim_target_client_config_resolver", lambda *_: (
            configurations
        ))
        monkeypatch.setattr(
            control_plane, "register_verified_program_upgrade", lambda *args, **kwargs: (
                routes.register_verified_program_upgrade(*args, **kwargs, clock=lambda: 1100)
            ),
        )
        def finish_registration(value: Any, digest: str, **options: Any) -> None:
            record(value, digest, **options)
            repository.get_gateway_profiles.return_value[0]["config"] = {
                "fixed_route_program_upgrade": value,
            }
        repository.record_fixed_program_upgrade.side_effect = finish_registration
        monkeypatch.setattr(deploy, "load_saved_outputs", lambda *_: deployment_outputs)
        monkeypatch.setattr(deploy, "load_or_create_secret_material", lambda *_, **kwargs: (
            Mock(owner_password="offline-owner-password")
        ))
        for name in (
            "require_prerequisites", "validate_source_snapshot", "what_if_resource_group",
            "deploy_resource_group_template", "what_if", "build_and_start_observer",
            "wait_for_observer_health", "verify_owner_login", "verify_telemetry_function_health",
            "_confirm_deployment", "_write_outputs",
        ):
            monkeypatch.setattr(deploy, name, Mock())
        completion = Mock()
        monkeypatch.setattr(deploy, "_write_outputs", completion)
        printed = Mock()
        monkeypatch.setattr(deploy, "print", printed, raising=False)
        for name in (
            "deployment_parameters", "runtime_release_parameters", "observer_parameters",
            "build_packages", "deploy_template", "publisher_delivery_settings",
        ):
            monkeypatch.setattr(deploy, name, Mock(return_value={}))
        for name in ("source_version", "observer_source_version", "frontend_asset"):
            monkeypatch.setattr(deploy, name, lambda *_: "offline-fixed-runtime")
        monkeypatch.setattr(deploy, "deployment_outputs", lambda *_: {
            "webAppUrl": "https://observer.example.test",
        })
        def uploaded(*args: Any, defer_api_health: bool = False) -> None:
            assert defer_api_health is False
            assert not writes and not recorded
            deployment_events.append("packages")
            if native_state == "deployment_etag":
                current["etag"] = '"changed"'
        monkeypatch.setattr(deploy, "deploy_packages", uploaded)
        monkeypatch.setattr(deploy, "restart_runtime_apps", lambda *_: (
            deployment_events.append("started")
        ))
        monkeypatch.setattr(deploy, "verify_function_indexing", lambda *_: (
            deployment_events.append("indexing")
        ))
        def healthy(*args: Any, **kwargs: Any) -> None:
            assert len(recorded) == (native_state != "deployment_healthy")
            deployment_events.append("healthy")
        monkeypatch.setattr(deploy, "wait_for_health", healthy)
        for action in ("plan", "deploy"):
            arguments = deployment_args(action)
            if action == "deploy" and native_state in {
                "deployment_etag", "deployment_write_failure", "deployment_unknown",
                "deployment_mismatch",
            }:
                expected_error = (httpx.ReadTimeout if native_state == "deployment_unknown"
                                  else DeploymentError if native_state == "deployment_mismatch"
                                  else httpx.HTTPStatusError)
                with pytest.raises(expected_error):
                    deploy.execute(arguments, runner)
                assert deployment_events == ["packages", "started", "indexing", "cutover"]
                assert len(cutover_inputs) == 1
                assert len(recorded) == (
                    native_state in {"deployment_unknown", "deployment_mismatch"}
                )
                assert not writes
                completion.assert_not_called()
                assert all(call.args != ("Turnstile deployment completed.",)
                           for call in printed.call_args_list)
                assert repository.effective_gateway_publication.return_value == original_publication
                assert not arm_history_reads
                return
            deploy.execute(arguments, runner)
            if action == "plan":
                assert not writes and not recorded and not deployment_events
                completion.assert_not_called()
        if native_state == "deployment_healthy":
            assert deployment_events == ["packages", "started", "healthy", "indexing"]
            assert not writes and not recorded and not cutover_inputs
            assert not arm_history_reads
            return
        assert deployment_events == ["packages", "started", "indexing", "cutover", "healthy"]
        assert len(recorded) == len(cutover_inputs) == 1
        assert not writes
        assert recovery is not None
        assert cutover_inputs[0] == recovery[0].model_dump(mode="json")
        assert fixed_policy_digest(current["parent"]) == upgrade.installation.parent_policy_sha256
        assert repository.effective_gateway_publication.return_value == original_publication
        assert "recorded_usage" not in str(repository.mock_calls)
        assert not arm_history_reads
        return
    if native_state == "pool_operation_drift":
        method, template, _ = operations["chat-completions"]
        operations["chat-completions"] = (method, template, "<policies><inbound /></policies>")
        with pytest.raises(ValueError):
            cutover()
        assert not writes and not recorded
        return
    if native_state in {"pool_partial", "pool_written", "trace_partial", "trace_written"}:
        with pytest.raises(ValueError, match=(
            "Pool operation interruption" if native_state.endswith("_partial")
            else "authenticated probe"
        )):
            cutover()
        assert not recorded
    if native_state == "foreign":
        with pytest.raises(ValueError):
            cutover()
        assert not writes and not recorded
        return
    if native_state == "interrupted" or entry:
        message = "registration failure" if registration_failure[0] else "authenticated probe"
        with pytest.raises(ValueError, match=message):
            cutover()
        assert not recorded and len(writes) == (
            len(operations) + 1 if legacy_budget_profile is not None else 1
        )
    if entry:
        checkpoint = repository.get_gateway_profiles.return_value[0]["config"][
            "budget_delegation_cutover"
        ]
        assert checkpoint["parent_policy"] == old_parent
        assert checkpoint["candidate_parent_policy_sha256"] == (
            upgrade.installation.parent_policy_sha256
        )
        if native_state == "entry_proof_expired":
            current["proof"] = current["proof"].model_copy(update={
                "issued_epoch": 900, "expires_epoch": 1020,
            })
        elif native_state == "entry_missing_checkpoint":
            del repository.get_gateway_profiles.return_value[0]["config"][
                "budget_delegation_cutover"
            ]
        elif native_state == "entry_changed_trust":
            settings = settings.model_copy(update={"budget_delegation_trust": {
                target: trust.model_copy(update={"client_ids": (UUID(int=95),)}),
            }})
        elif native_state == "entry_changed_publication":
            repository.effective_gateway_publication.return_value["id"] = str(UUID(int=95))
        elif native_state in {"entry_changed_target", "entry_changed_revision"}:
            identity = repository.effective_gateway_publication.return_value[
                "resource_manifest"
            ]["fixed_route_program"]["program"]
            if native_state == "entry_changed_target":
                identity["scope"]["target_id"] = str(UUID(int=95))
            else:
                identity["api_revision"] = "other"
        elif native_state == "entry_changed_source":
            checkpoint["parent_policy"] = old_parent.replace('name="routeTrust"', 'name="drift"')
        elif native_state == "entry_changed_candidate":
            checkpoint["candidate_parent_policy_sha256"] = "f" * 64
        elif native_state == "entry_foreign":
            current["parent"] = candidate.replace('name="routeTrust"', 'name="drift"')
        if native_state in {
            "entry_missing_checkpoint", "entry_changed_trust", "entry_changed_publication",
            "entry_changed_target", "entry_changed_revision", "entry_changed_source",
            "entry_changed_candidate", "entry_foreign",
        }:
            with pytest.raises(RuntimeError, match="approved parent changed"):
                cutover()
            assert entry_registration.call_count == 1
            assert not recorded and len(writes) == 1
            return
    recovery_etag = current["etag"]
    cutover()
    assert len(recorded) == 1
    assert fixed_policy_digest(current["parent"]) == upgrade.installation.parent_policy_sha256
    assert len(writes) == (
        len(operations) + 1 if native_state in {
            "pool_upgrade", "pool_registered", "router_upgrade", "router_registered",
            "trace_upgrade", "catalog_upgrade", "catalog_expired_proof", "catalog_short_proof",
            "user_refresh",
        } else
        len(operations) + 2 if native_state in {"pool_partial", "trace_partial"} else
        2 * len(operations) + 1 if native_state in {"pool_written", "trace_written"}
        or legacy_budget_profile is not None else
        0 if already_written else 1
    )
    if native_state.startswith("pool_"):
        assert upgrade.installation.pool_enabled is True
        assert previous.pool_enabled is False
    if native_state.startswith("router_"):
        assert upgrade.installation.router_enabled is True
        assert previous.router_enabled is False
    if native_state in {"catalog_expired_proof", "catalog_short_proof"}:
        renewed, identity, etag, instant = projection.publish_program_proof.call_args.args
        assert identity == previous.program and etag == 'W/"proof"' and instant == 1100
        assert renewed.identity == previous.program and renewed.expires_epoch > instant + 60
    if entry:
        assert entry_registration.call_count == 2
        first, second = entry_registration.call_args_list
        assert first.args[2] == second.args[2] == upgrade
        assert first.kwargs["parent_policy"] == second.kwargs["parent_policy"] == candidate
        assert first.args[3] == second.args[3]
        assert second.kwargs["expected_parent_etag"] == recovery_etag
        if legacy_budget_profile is not None:
            from turnstile_core.integrations.apim_budget_execution import LEGACY_EXECUTION_DECISION
            from turnstile_core.integrations.apim_policy_components import (
                encode_policy_xml,
                parse_policy,
            )

            for call in (first, second):
                submitted = (
                    call.kwargs["parent_policy"], *call.kwargs["operation_policies"].values(),
                )
                assert all(len(encode_policy_xml(parse_policy(policy)).encode("utf-8"))
                           <= 491520 for policy in submitted)
                assert all(decision.attrib["value"] != LEGACY_EXECUTION_DECISION
                           for policy in submitted for decision in parse_policy(policy).findall(
                               ".//set-variable[@name='executionDecision']",
                           ))
                delegation = parse_policy(call.kwargs["parent_policy"]).find(
                    ".//validate-azure-ad-token[@header-name='x-turnstile-delegation-token']",
                )
                assert delegation is not None
                assert delegation.findtext("client-application-ids/application-id") == str(
                    settings.budget_delegation_trust[target].client_ids[0],
                )
    from turnstile_core.persistence.repository_support import _fixed_program_upgrade_config

    profile = repository.get_gateway_profiles.return_value[0]
    profile["config"] = _fixed_program_upgrade_config(
        repository.effective_gateway_publication.return_value, profile["config"], recorded[0],
        document_digest(profile["config"]),
    )
    calls, written = entry_registration.call_count, len(writes)
    bootstrap.configure_budget_delegation(repository, settings, target)
    assert entry_registration.call_count == calls and len(writes) == written
    monkeypatch.setattr(bootstrap, "refresh_fixed_budget_execution_policy", Mock(
        side_effect=AssertionError("converged refresh recompiled"),
    ))
    bootstrap.configure_budget_delegation(repository, settings, target)
    if native_state == "user_refresh":
        with pytest.raises(AssertionError, match="converged refresh recompiled"):
            bootstrap.configure_budget_delegation(repository, settings.model_copy(update={
                "client_gateway_issuer": "https://other.example.com",
            }), target)
    with pytest.raises(AssertionError, match="converged refresh recompiled"):
        bootstrap.configure_budget_delegation(repository, settings.model_copy(update={
            "apim_usage_observer_key_named_value": "changed-observer-key",
        }), target)
    assert entry_registration.call_count == calls and len(writes) == written


@pytest.mark.parametrize("tier", ["Developer", "StandardV2"])
@pytest.mark.parametrize("key_count", [1, 2])
@pytest.mark.parametrize("client_enabled", [False, True])
@pytest.mark.parametrize("trust_changed", [False, True])
def test_legacy_bound_budget_delegation_refreshes_via_entry_and_recovers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tier: str, key_count: int,
    client_enabled: bool, trust_changed: bool,
) -> None:
    test_real_delegation_cutover_xml_roundtrip_and_recovery(
        tmp_path, monkeypatch, "entry_interrupted",
        legacy_budget_profile=(tier, key_count, client_enabled, trust_changed),
    )


@pytest.mark.parametrize("native_state", [
    "legacy_modified", "legacy_unknown", "legacy_modified_last", "legacy_unknown_last",
])
def test_legacy_bound_budget_delegation_rejects_unverified_diagnostics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native_state: str,
) -> None:
    test_real_delegation_cutover_xml_roundtrip_and_recovery(
        tmp_path, monkeypatch, native_state,
        legacy_budget_profile=("StandardV2", 2, True, False),
    )


@pytest.mark.parametrize("scenario", [
    "complete", "interrupt_operation", "interrupt_verification", "tampered_images",
    "tampered_operation", "stale_program", "cli",
])
def test_capability_cutover_enables_decision_and_images_resumes_and_converges(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scenario: str,
) -> None:
    from contextlib import nullcontext
    from types import SimpleNamespace
    from typing import Any, cast
    from uuid import UUID
    from xml.etree import ElementTree as ET

    from pydantic import SecretStr

    from backend import bootstrap_storage_route as bootstrap
    from scripts import deploy
    from tests.backend.model_platform.control_plane_support import (
        GatewayControlPlaneService,
        bedrock_publication,
    )
    from turnstile_core.config import Settings
    from turnstile_core.domain.control_plane import (
        GatewayReleaseSpec,
        PublicationKind,
        PublicationStatus,
    )
    from turnstile_core.domain.image_profiles import DEFAULT_IMAGE_GENERATION_LIMITS
    from turnstile_core.domain.storage_routes import (
        ActiveRouteHead,
        ConfigurationApproval,
        ProgramCapabilityProof,
        RouteSnapshot,
        catalog_digest,
        configuration_manifests,
        document_digest,
    )
    from turnstile_core.integrations.apim_control_plane_contract import PolicyCompilationError
    from turnstile_core.integrations.apim_policy_components import parse_policy, serialize_policy
    from turnstile_core.integrations.apim_storage_routes import (
        compile_fixed_route_program,
        fixed_policy_digest,
        prepare_budget_delegation_upgrade,
        prepare_capability_upgrade,
    )
    from turnstile_core.integrations.storage_route_projection import RouteProjectionConflict
    from turnstile_core.persistence.in_memory import InMemoryRepository
    from turnstile_core.services import storage_route_publisher as routes

    runtime = Mock(wraps=runtime_release_parameters)
    monkeypatch.setattr(sys.modules[__name__], "runtime_release_parameters", runtime)
    monkeypatch.setattr(bootstrap, "_CONVERGED_REFRESH", {})
    with monkeypatch.context() as setup:
        compiler = Mock(wraps=compile_fixed_route_program)
        setup.setattr(deploy, "compile_fixed_route_program", compiler)
        test_initial_fixed_program_binds_compiled_policies_before_registration(
            tmp_path, setup, False, "StandardV2",
        )
        descriptor = bootstrap.FixedInstallationDescriptor.model_validate_json(
            json.dumps(runtime.call_args.args[5]),
        )
        trust = runtime.call_args.args[7]
        deployment_inputs = cast(Mock, deploy.deploy_template).call_args.args[1]
        api_properties = cast(Mock, deploy.deploy_template).call_args.args[3]["parameters"][
            "apiProperties"
        ]["value"]
        deployment_outputs = {**runtime.call_args.args[1], "apiUrl": "https://api.example.test"}
        # The program a 1815c2a installation compiled: no Decision operation, images denied.
        program = compiler._mock_wraps(
            compiler.call_args.args[0], compiler.call_args.args[1].model_copy(update={
                "supported_profiles": ("openai-v1", "anthropic-messages"),
                "decision_enabled": False, "image_limits": None,
            }), **compiler.call_args.kwargs,
        )
    descriptor = descriptor.model_copy(update={
        "binding": program.binding, "parent_policy_sha256": fixed_policy_digest(
            program.parent_policy,
        ), "operation_policies_sha256": {
            name: fixed_policy_digest(policy) for name, policy in program.operation_policies
        },
    })
    previous = bootstrap.installation_record(descriptor, "b" * 64)
    target = descriptor.registration.gateway_profile_id
    policies = dict(program.operation_policies)
    state: dict[str, Any] = {
        "parent": program.parent_policy, "parent_etag": '"parent0"', "counter": 0,
        "operations": {name: (method, path, policies[name])
                       for name, method, path in program.operation_contracts},
    }
    state["etags"] = {name: '"operation0"' for name in state["operations"]}
    binding = descriptor.binding
    if scenario == "stale_program":
        method, path, _ = state["operations"]["responses"]
        state["operations"]["responses"] = (method, path, policies["chat-completions"])
        with pytest.raises(PolicyCompilationError, match="not current"):
            prepare_capability_upgrade(
                previous, str(UUID(int=75)), state["parent"], state["operations"],
                binding.ledger_table_endpoint, binding.ledger_table_name,
                binding.observer_key_named_value, enable_decision=True, enable_images=True,
            )
        return
    upgrade, candidate, operation_policies = prepare_capability_upgrade(
        previous, str(UUID(int=75)), state["parent"], dict(state["operations"]),
        binding.ledger_table_endpoint, binding.ledger_table_name,
        binding.observer_key_named_value, enable_decision=True, enable_images=True,
    )
    installed = upgrade.installation
    assert installed.supported_profiles == (
        "openai-v1", "anthropic-messages", "openai-images", "microsoft-decision",
    )
    assert installed.decision_enabled and installed.image_limits == DEFAULT_IMAGE_GENERATION_LIMITS
    assert {name for name, digest in installed.operation_policies_sha256.items()
            if previous.operation_policies_sha256.get(name) != digest} == {
        "images-generations", "microsoft-decision",
    }
    if scenario.startswith("tampered_"):
        changed = dict(operation_policies)
        if scenario == "tampered_images":
            changed["images-generations"] = policies["images-generations"]
        else:
            chat = parse_policy(changed["chat-completions"])
            inbound = chat.find("inbound")
            assert inbound is not None
            header = ET.Element("set-header", {"name": "x-user-id", "exists-action": "override"})
            ET.SubElement(header, "value").text = "forged@example.test"
            inbound.insert(0, header)
            changed["chat-completions"] = serialize_policy(chat)
        upgrade, candidate = prepare_budget_delegation_upgrade(
            previous, str(UUID(int=75)), candidate,
            {name: (*installed.operation_contracts[name], changed[name]) for name in changed},
            enable_decision=True, image_limits=DEFAULT_IMAGE_GENERATION_LIMITS,
        )
        operation_policies = changed
    version = str(UUID(int=76))
    _, manifest, dependencies = configuration_manifests(
        previous.program.scope, version, (), {}, 1100,
    )
    approval = ConfigurationApproval(
        approval_id=str(UUID(int=77)), scope=previous.program.scope, route_version=version,
        generation=1, manifest_sha256=manifest, dependency_manifest_sha256=dependencies,
        catalog_sha256=catalog_digest(()), entry_count=0,
        required_program_sha256=previous.program.program_sha256, required_profiles=(),
        budget_epoch=str(descriptor.epoch), issued_epoch=1100, activate_before_epoch=1700,
    )
    head = ActiveRouteHead(approval=approval, activated_epoch=1100)
    source = GatewayControlPlaneService(InMemoryRepository()).publish(bedrock_publication(), "unit")
    source = source.model_copy(update={
        "id": UUID(int=75), "gateway_profile_id": target, "status": PublicationStatus.ACTIVE,
        "publication_kind": PublicationKind.ROUTE_RECONCILE, "generation": 1,
        "base_release_id": None, "apim_revision": previous.program.api_revision,
        "policy_sha256": previous.program.program_sha256,
        "desired_spec": GatewayReleaseSpec(
            gateway_profile_id=target, bindings=[], discovery_models=[],
        ),
        "resource_manifest": {
            "fixed_route_program": previous.model_dump(mode="json"),
            "fixed_route_snapshot": RouteSnapshot.prepare(approval, (), {}, 1100).model_dump(
                mode="json",
            ),
            "fixed_route_head": head.model_dump(mode="json"),
        },
    })
    repository = Mock()
    repository.effective_gateway_publication.return_value = source.model_dump(mode="python")
    repository.get_gateway_profiles.return_value = [{"id": target, "config": {}}]
    repository.model_availability_proof_guard.side_effect = lambda *_, **__: nullcontext()
    recorded: list[Any] = []

    def record(value: Any, digest: str, **options: Any) -> None:
        options["before_record"]()
        recorded.append(value)
        repository.get_gateway_profiles.return_value = [{
            "id": target, "config": {"fixed_route_program_upgrade": value},
        }]

    repository.record_fixed_program_upgrade.side_effect = record
    writes: list[str] = []

    def write(kind: str) -> None:
        writes.append(kind)
        if scenario == "interrupt_operation" and len(writes) == 2:
            raise ValueError("Injected capability interruption")

    def operation_name(path: str) -> str:
        return path.split("/operations/", 1)[1].split("/", 1)[0]

    def request(method: str, path: str, **kwargs: Any) -> httpx.Response:
        if "/operations/" not in path:
            if method == "PUT":
                assert kwargs["extra_headers"] == {"If-Match": state["parent_etag"]}
                write("parent")
                state["parent"] = ET.tostring(ET.fromstring(
                    kwargs["json_body"]["properties"]["value"],
                ), encoding="unicode")
                state["counter"] += 1
                state["parent_etag"] = f'"parent{state["counter"]}"'
            return httpx.Response(200, headers={"ETag": state["parent_etag"]})
        name = operation_name(path)
        if name not in state["operations"]:
            return httpx.Response(404)
        if method == "PUT":
            assert kwargs["extra_headers"] == {"If-Match": state["etags"][name]}
            write("operation:" + name)
            method_name, template, _ = state["operations"][name]
            state["operations"][name] = (method_name, template, ET.tostring(ET.fromstring(
                kwargs["json_body"]["properties"]["value"],
            ), encoding="unicode"))
            state["counter"] += 1
            state["etags"][name] = f'"operation{state["counter"]}"'
        return httpx.Response(200, headers={"ETag": state["etags"][name]})

    def create_operation(revision: str, operation: Any, *, create_only: bool) -> None:
        assert create_only and operation.id not in state["operations"]
        write("create:" + operation.id)
        state["operations"][operation.id] = (operation.method, operation.path, "")

    def put_operation_policy(revision: str, name: str, policy: str, *, create_only: bool) -> None:
        assert create_only and not state["operations"][name][2]
        method_name, template, _ = state["operations"][name]
        state["operations"][name] = (method_name, template, policy)
        state["counter"] += 1
        state["etags"][name] = f'"operation{state["counter"]}"'

    management = Mock()
    management._request.side_effect = request
    management._read_policy.side_effect = lambda *_: (
        httpx.Response(200, headers={"ETag": state["parent_etag"]}), state["parent"],
    )
    management._policy_response_value.side_effect = lambda _: state["parent"]
    management.route_program_operations.side_effect = lambda *_: dict(state["operations"])
    management.current_revision.return_value = previous.program.api_revision
    management.revision_api_policy.side_effect = lambda *_: state["parent"]
    management.ensure_operation.side_effect = create_operation
    management.put_operation_policy.side_effect = put_operation_policy
    proof = {"current": ProgramCapabilityProof(
        proof_id=str(UUID(int=78)), identity=previous.program,
        supported_profiles=previous.supported_profiles, issued_epoch=1050, expires_epoch=1170,
    )}

    def read_proof(identity: Any) -> Any:
        if proof["current"].identity != identity:
            raise RouteProjectionConflict("ROUTE_PROGRAM_PROOF_IDENTITY_CHANGED")
        return proof["current"], 'W/"proof"'

    projection = Mock()
    projection.read_program_proof.side_effect = read_proof
    projection.read_active.return_value = (head, 'W/"head"')
    projection.publish_upgraded_program_proof.side_effect = lambda *args: proof.update(
        current=args[2],
    )
    projection.publish_program_proof.side_effect = lambda *args: proof.update(current=args[0])

    def probe(request: httpx.Request) -> httpx.Response:
        if request.url.host == "management.azure.com":
            assert request.method == "HEAD"
            if "/operations/" not in request.url.path:
                return httpx.Response(200, headers={"ETag": state["parent_etag"]})
            name = operation_name(request.url.path)
            return httpx.Response(404) if name not in state["operations"] else httpx.Response(
                200, headers={"ETag": state["etags"][name]},
            )
        upgraded = fixed_policy_digest(state["parent"]) == installed.parent_policy_sha256
        if scenario == "interrupt_verification" and upgraded and not state.get("rejected"):
            state["rejected"] = True
            return httpx.Response(503)
        identity = installed.program if upgraded else previous.program
        headers = {"abi": "2", "nonce": request.headers["x-turnstile-route-probe"],
                   "target": identity.scope.target_id, "api": identity.scope.api_id,
                   "revision": identity.api_revision, "gateway": identity.scope.gateway_id,
                   "instance": identity.instance_id, "program": identity.program_sha256,
                   "trust": identity.trust_binding_sha256}
        if request.url.path.endswith("/configuration"):
            headers.update(version=version, generation="1", epoch=str(descriptor.epoch))
        return httpx.Response(204, headers={"x-turnstile-route-" + key: value
                                          for key, value in headers.items()})

    settings = Settings.model_construct(
        budget_delegation_trust={target: trust},
        ledger_table_endpoint=binding.ledger_table_endpoint,
        ledger_table_name=binding.ledger_table_name,
        apim_usage_observer_key_named_value=binding.observer_key_named_value,
    )
    configurations = Mock()
    configurations.resolve.return_value = SimpleNamespace(
        gateway_profile_id=target, route_target_identity_sha256=previous.target_identity_sha256,
        settings=SimpleNamespace(
            apim_api_id=previous.program.scope.api_id, apim_gateway_url=previous.gateway_endpoint,
            apim_probe_subscription_id=previous.publisher_subscription_id,
            apim_probe_subscription_key=SecretStr("unit-key"),
            ledger_table_endpoint=binding.ledger_table_endpoint,
            ledger_table_name=binding.ledger_table_name,
            apim_usage_observer_key_named_value=binding.observer_key_named_value,
        ),
    )
    real_client = httpx.Client
    monkeypatch.setattr(routes, "AzureApimPublisherClient", Mock(return_value=management))
    monkeypatch.setattr(routes, "TableRouteProjection", Mock(return_value=projection))
    monkeypatch.setattr(httpx, "Client", lambda **kwargs: real_client(
        **kwargs, transport=httpx.MockTransport(probe),
    ))

    def cutover() -> None:
        routes.register_verified_program_upgrade(
            repository, configurations, upgrade,
            document_digest(repository.get_gateway_profiles.return_value[0]["config"]),
            clock=lambda: 1100, parent_policy=candidate,
            expected_parent_etag=state["parent_etag"], operation_policies=operation_policies,
            expected_operation_etags={
                name: state["etags"][name] if name in state["operations"] else None
                for name in operation_policies
            },
        )

    if scenario.startswith("tampered_"):
        with pytest.raises(PolicyCompilationError, match="protected operation behavior"):
            cutover()
        assert not writes and not recorded
        return
    if scenario == "cli":
        import getpass

        from fastapi import Response

        from backend.http.model_platform import preview_gateway_program_upgrade
        from scripts.apim_upgrade import AzureUpgradeBackend, GatewaySnapshot

        submissions: list[Any] = []

        def submit(_runner: Any, _inputs: Any, _outputs: Any, recovery: Any) -> None:
            write_request, config_sha256 = recovery
            submissions.append(write_request)
            routes.register_verified_program_upgrade(
                repository, configurations, write_request.upgrade, config_sha256,
                clock=lambda: 1100, parent_policy=write_request.parent_policy,
                expected_parent_etag=write_request.expected_parent_etag,
                operation_policies=write_request.operation_policies or None,
                expected_operation_etags=write_request.expected_operation_etags or None,
            )

        monkeypatch.setattr(deploy, "current_app_settings", lambda *_: {
            "TURNSTILE_FIXED_BOOTSTRAP_DESCRIPTOR": descriptor.model_dump_json(),
        })
        monkeypatch.setattr(getpass, "getpass", lambda *_: "offline-owner-password")
        monkeypatch.setattr(deploy, "verify_initial_fixed_program", lambda *_: (
            preview_gateway_program_upgrade(target, repository, "unit-owner", Response())
        ))
        monkeypatch.setattr(deploy, "deployment_budget_delegation", lambda *_: trust)
        monkeypatch.setattr(deploy, "recover_fixed_program", submit)
        monkeypatch.setattr(AzureUpgradeBackend, "read", lambda *_: GatewaySnapshot(
            previous.program.api_revision, api_properties, state["parent"],
            {name: {"method": method, "urlTemplate": path}
             for name, (method, path, _) in state["operations"].items()},
            {name: policy for name, (_, _, policy) in state["operations"].items()},
        ))
        runner = Mock(spec=CommandRunner)
        runner.run_json.return_value = {"accessToken": "offline-token"}
        deploy.enable_program_capabilities(
            runner, deployment_inputs, deployment_outputs, assume_yes=True,
        )
        assert [item.upgrade for item in submissions] == [upgrade]
        assert submissions[0].expected_operation_etags["microsoft-decision"] is None
        plan = json.loads((deployment_inputs.state_path.with_suffix(".upgrades")
                           / "capabilities-v1" / "plan.json").read_text())
        assert plan["upgrade"] == recorded[0]
        written = len(writes)
        deploy.enable_program_capabilities(
            runner, deployment_inputs, deployment_outputs, assume_yes=True,
        )
        assert len(submissions) == len(recorded) == 1 and len(writes) == written
    if scenario.startswith("interrupt_"):
        with pytest.raises(ValueError, match="capability interruption|authenticated probe"):
            cutover()
        assert not recorded and writes[0] == "parent"
        assert fixed_policy_digest(state["parent"]) == installed.parent_policy_sha256
        assert ("microsoft-decision" in state["operations"]) == (
            scenario == "interrupt_verification"
        )
    if scenario != "cli":
        cutover()
    assert len(recorded) == 1 and recorded[0] == upgrade.model_dump(mode="json")
    assert fixed_policy_digest(state["parent"]) == installed.parent_policy_sha256
    assert {name: fixed_policy_digest(policy) for name, (_, _, policy)
            in state["operations"].items()} == installed.operation_policies_sha256
    assert state["operations"]["microsoft-decision"][:2] == (
        "POST", "/providers/microsoft/v1/systemone",
    )
    written = len(writes)
    registration = Mock()
    monkeypatch.setattr(bootstrap, "AzureApimPublisherClient", Mock(return_value=management))
    monkeypatch.setattr(bootstrap, "register_verified_program_upgrade", registration)
    bootstrap.configure_budget_delegation(repository, settings, target)
    registration.assert_not_called()
    assert len(writes) == written


@pytest.mark.parametrize("phase", ["complete", "failed", "running", "changed_target"])
def test_partial_fixed_installation_reuses_bound_checkpoint_without_policy_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: str,
) -> None:
    from scripts import deploy
    from scripts.apim_upgrade import AzureUpgradeBackend, GatewaySnapshot

    runtime = Mock(wraps=runtime_release_parameters)
    monkeypatch.setattr(sys.modules[__name__], "runtime_release_parameters", runtime)
    with monkeypatch.context() as initialization:
        test_initial_fixed_program_binds_compiled_policies_before_registration(
            tmp_path, initialization, False, "StandardV2",
        )
        from typing import cast

        applied = cast(Mock, deploy.deploy_template)
        inputs = applied.call_args.args[1]
        parameters = applied.call_args.args[3]["parameters"]
        descriptor = runtime.call_args.args[5]
        initial_snapshot = cast(Mock, AzureUpgradeBackend.read).return_value
    saved = json.loads(inputs.state_path.with_suffix(".outputs.json").read_text())
    values = {name: entry["value"] for name, entry in parameters.items()}
    current = GatewaySnapshot(
        values["revision"], values["apiProperties"], values["parentPolicy"],
        {item["name"]: {"method": item["method"], "urlTemplate": item["path"],
                        "templateParameters": []} for item in values["fixedOperations"]},
        {item["name"]: item["policy"] for item in values["fixedOperations"]},
    )
    if phase != "complete":
        current = initial_snapshot
    if phase == "changed_target":
        saved["pendingFixedProgramParameters"]["parameters"]["apimName"]["value"] = "other-apim"
    if phase == "failed":
        from xml.etree import ElementTree as ET

        retained = saved["pendingFixedProgramParameters"]["parameters"]
        retained["parentPolicy"]["value"] = ET.tostring(
            ET.fromstring(values["parentPolicy"]), encoding="unicode",
        )
        for item in retained["fixedOperations"]["value"]:
            item["policy"] = ET.tostring(ET.fromstring(item["policy"]), encoding="unicode")
    monkeypatch.setattr(AzureUpgradeBackend, "read", Mock(return_value=current))
    writes = Mock()
    monkeypatch.setattr(deploy, "what_if", writes)
    monkeypatch.setattr(deploy, "deploy_template", writes)
    runner = Mock(spec=CommandRunner)
    runner.run_json.return_value = {"accessToken": "offline-token"}
    real_client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kwargs: real_client(
        **kwargs, transport=httpx.MockTransport(lambda _: httpx.Response(
            200, json={"sku": {"name": "StandardV2"}, "properties": {
                "provisioningState": "Running" if phase == "running" else "Failed",
            }},
        )),
    ))

    if phase in {"running", "changed_target"}:
        with pytest.raises(DeploymentError):
            initialize_fixed_program(runner, inputs, saved, {})
    else:
        assert initialize_fixed_program(runner, inputs, saved, {}) == descriptor
    assert writes.call_count == (2 if phase == "failed" else 0)
    if phase == "failed":
        assert writes.call_args.args[3]["parameters"] == parameters


@pytest.mark.parametrize("wrong_binding", [False, True])
def test_initial_fixed_program_readiness_requires_verified_binding_and_logout(
    monkeypatch: pytest.MonkeyPatch,
    wrong_binding: bool,
) -> None:
    calls: list[str] = []
    client_factory = httpx.Client

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.method == "POST":
            return httpx.Response(200, json={})
        return httpx.Response(
            200,
            json={
                "current_installation": {
                    "program": {
                        "program_sha256": "b" * 64 if wrong_binding else "a" * 64,
                        "scope": {"target_id": "unit-target"},
                    },
                    "model_additions_enabled": True,
                }
            },
        )

    monkeypatch.setattr(
        "scripts.deploy.httpx.Client",
        lambda **kwargs: client_factory(
            **kwargs,
            transport=httpx.MockTransport(respond),
        ),
    )
    descriptor = {
        "registration": {"gateway_profile_id": "unit-target"},
        "binding": {"program_sha256": "a" * 64},
    }
    arguments = ("https://api.example.test", "owner@example.test", "offline", descriptor)
    if wrong_binding:
        with pytest.raises(DeploymentError, match="binding differs"):
            verify_initial_fixed_program(*arguments)
    else:
        verify_initial_fixed_program(*arguments)
    assert calls == [
        "/api/v1/auth/login",
        "/api/v1/model-management/gateways/unit-target/program-upgrades/preview",
        "/api/v1/auth/logout",
    ]


@pytest.mark.parametrize("failure", ["once", "always", "401", "403", "preview-pending"])
def test_initial_fixed_program_login_retries_within_shared_deadline(
    monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    elapsed = [0.0]
    calls = {"login": 0, "preview": 0, "logout": 0}
    client_factory = httpx.Client

    def advance(seconds: float) -> None:
        elapsed[0] += seconds

    def respond(request: httpx.Request) -> httpx.Response:
        timeout = request.extensions["timeout"]["read"]
        assert 0 < timeout <= 15
        if request.url.path.endswith("/auth/login"):
            calls["login"] += 1
            if failure == "always" or (
                failure in {"once", "preview-pending"} and calls["login"] == 1
            ):
                advance(timeout)
                raise httpx.ReadTimeout("Offline transient login timeout", request=request)
            if failure in {"401", "403"}:
                return httpx.Response(int(failure), json={"detail": "Rejected"})
            return httpx.Response(
                200, json={}, headers={"Set-Cookie": "offline-owner=verified; Path=/"},
            )
        if request.url.path.endswith("/auth/logout"):
            calls["logout"] += 1
            return httpx.Response(204)
        calls["preview"] += 1
        assert request.headers["Cookie"] == "offline-owner=verified"
        if failure == "preview-pending":
            advance(timeout)
            return httpx.Response(409, json={"detail": "A current fixed program is required"})
        return httpx.Response(200, json={"current_installation": {
            "program": {"program_sha256": "a" * 64, "scope": {"target_id": "unit-target"}},
            "model_additions_enabled": True,
        }})

    monkeypatch.setattr("scripts.deploy.time.monotonic", lambda: elapsed[0])
    monkeypatch.setattr("scripts.deploy.time.sleep", advance)
    monkeypatch.setattr("scripts.deploy.httpx.Client", lambda **kwargs: client_factory(
        **kwargs, transport=httpx.MockTransport(respond),
    ))
    descriptor = {
        "registration": {"gateway_profile_id": "unit-target"},
        "binding": {"program_sha256": "a" * 64},
    }
    arguments = ("https://offline.example.test", "owner@example.test", "offline", descriptor)
    if failure in {"401", "403"}:
        with pytest.raises(httpx.HTTPStatusError) as rejected:
            verify_initial_fixed_program(*arguments)
        assert rejected.value.response.status_code == int(failure)
        assert calls == {"login": 1, "preview": 0, "logout": 0}
    elif failure in {"always", "preview-pending"}:
        with pytest.raises(DeploymentError):
            verify_initial_fixed_program(*arguments)
        assert elapsed[0] == 180
        assert calls["logout"] == (1 if failure == "preview-pending" else 0)
    else:
        verify_initial_fixed_program(*arguments)
        assert calls == {"login": 2, "preview": 1, "logout": 1}
        assert elapsed[0] < 180


@pytest.mark.parametrize("failure", ["once", "always"])
def test_initial_fixed_program_preview_retries_read_timeouts_within_shared_deadline(
    monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    elapsed = [0.0]
    calls = {"login": 0, "preview": 0, "logout": 0}
    client_factory = httpx.Client

    def advance(seconds: float) -> None:
        elapsed[0] += seconds

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/auth/login"):
            calls["login"] += 1
            return httpx.Response(200, json={})
        if request.url.path.endswith("/auth/logout"):
            calls["logout"] += 1
            return httpx.Response(204)
        calls["preview"] += 1
        if failure == "always" or calls["preview"] == 1:
            timeout = request.extensions["timeout"]["read"]
            assert 0 < timeout <= 15
            advance(timeout)
            raise httpx.ReadTimeout("Offline slow preview", request=request)
        return httpx.Response(200, json={"current_installation": {
            "program": {"program_sha256": "a" * 64, "scope": {"target_id": "unit-target"}},
            "model_additions_enabled": True,
        }})

    monkeypatch.setattr("scripts.deploy.time.monotonic", lambda: elapsed[0])
    monkeypatch.setattr("scripts.deploy.time.sleep", advance)
    monkeypatch.setattr("scripts.deploy.httpx.Client", lambda **kwargs: client_factory(
        **kwargs, transport=httpx.MockTransport(respond),
    ))
    descriptor = {
        "registration": {"gateway_profile_id": "unit-target"},
        "binding": {"program_sha256": "a" * 64},
    }
    arguments = ("https://offline.example.test", "owner@example.test", "offline", descriptor)
    if failure == "always":
        with pytest.raises(DeploymentError, match="not ready for model publication"):
            verify_initial_fixed_program(*arguments)
        assert elapsed[0] == 180
        assert calls == {"login": 1, "preview": 10, "logout": 1}
    else:
        verify_initial_fixed_program(*arguments)
        assert calls == {"login": 1, "preview": 2, "logout": 1}
        assert elapsed[0] < 180


@pytest.mark.parametrize("fault", [None, "second_upgrade", "foreign_origin", "forged_base"])
def test_upgrade_recorded_by_a_later_publication_keeps_its_deployed_origin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str | None,
) -> None:
    from typing import Any
    from uuid import UUID

    from fastapi import Response

    from backend import bootstrap_storage_route as bootstrap
    from backend.http.model_platform import preview_gateway_program_upgrade
    from scripts import deploy
    from turnstile_core.domain.storage_routes import (
        FixedProgramInstallation,
        FixedProgramUpgrade,
        document_digest,
    )

    runtime = Mock(wraps=runtime_release_parameters)
    monkeypatch.setattr(sys.modules[__name__], "runtime_release_parameters", runtime)
    with monkeypatch.context() as initialization:
        test_initial_fixed_program_binds_compiled_policies_before_registration(
            tmp_path, initialization, False, "StandardV2",
        )
    descriptor = bootstrap.FixedInstallationDescriptor.model_validate_json(
        json.dumps(runtime.call_args.args[5]),
    )
    original = bootstrap.installation_record(descriptor, "a" * 64)

    def upgrade(previous: FixedProgramInstallation, value: str) -> FixedProgramInstallation:
        legacy = previous.legacy_program_sha256 or previous.program.program_sha256
        return previous.model_copy(update={
            "program": previous.program.model_copy(update={"program_sha256": value * 64}),
            "parent_policy_sha256": value * 64, "model_additions_enabled": True,
            "legacy_program_sha256": legacy,
            "predecessor_program_sha256": tuple(item for item in (
                *previous.predecessor_program_sha256, previous.program.program_sha256,
            ) if item != legacy),
        })

    installation_id, configuration_id = str(UUID(int=93)), str(UUID(int=94))
    upgraded = upgrade(original, "1")
    first = FixedProgramUpgrade(
        previous_publication_id=installation_id,
        previous_installation_sha256=document_digest(
            upgrade(original, "3") if fault == "foreign_origin" else original,
        ),
        installation=upgraded,
    )
    config: dict[str, Any] = {"fixed_route_program_upgrade": first.model_dump(mode="json")}
    current = upgraded
    if fault == "second_upgrade":
        current = upgrade(upgraded, "2")
        config = {
            "fixed_route_program_upgrade_history": [first.model_dump(mode="json")],
            "fixed_route_program_upgrade": FixedProgramUpgrade(
                previous_publication_id=configuration_id,
                previous_installation_sha256=document_digest(upgraded), installation=current,
            ).model_dump(mode="json"),
        }
    target_id = descriptor.registration.gateway_profile_id
    repository = Mock()
    repository.effective_gateway_publication.return_value = {
        "id": configuration_id,
        "resource_manifest": {"fixed_route_program": upgraded.model_dump(mode="json")},
    }
    repository.get_gateway_profiles.return_value = [{"id": target_id, "config": config}]
    preview = preview_gateway_program_upgrade(target_id, repository, "unit-owner", Response())
    if fault == "forged_base":
        preview["initial_installation"] = upgrade(original, "3").model_dump(mode="json")
    client_factory = httpx.Client
    monkeypatch.setattr("scripts.deploy.httpx.Client", lambda **kwargs: client_factory(
        **kwargs, transport=httpx.MockTransport(lambda request: httpx.Response(
            200, json=preview if request.method == "GET" else {},
        )),
    ))
    arguments = ("https://offline.example.test", "owner@example.test", "offline",
                 descriptor.model_dump(mode="json"))
    if fault in {"foreign_origin", "forged_base"}:
        with pytest.raises(DeploymentError, match="approval chain is invalid"):
            deploy.verify_initial_fixed_program(*arguments)
    else:
        assert deploy.verify_initial_fixed_program(*arguments) == preview
        assert deploy._approved_fixed_installation(descriptor, preview) == current


def test_temporary_parameter_file_is_private_and_deleted(tmp_path: Path) -> None:
    with temporary_parameter_file({"parameters": {}}, tmp_path) as path:
        assert path.is_file()
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert not path.exists()


def test_observer_names_are_stable_and_azure_safe(tmp_path: Path) -> None:
    inputs = DeploymentInputs.load(
        "00000000-0000-0000-0000-000000000001",
        _parameters(tmp_path / "parameters.json"),
    )

    acr_name, web_app_name = observer_names(inputs)

    assert acr_name == observer_names(inputs)[0]
    assert acr_name.isalnum() and acr_name.islower() and len(acr_name) <= 50
    assert web_app_name.startswith("obs-turnstile-") and len(web_app_name) <= 60
    assert observer_plan_name(inputs).startswith("plan-obs-")
    assert len(observer_plan_name(inputs)) <= 40


@pytest.mark.parametrize("sku,workers", [("P0v3", 1), ("B1", 1), ("P0v3", 31)])
def test_observer_parameters_reuse_apps_but_isolate_the_observer_plan(
    tmp_path: Path, sku: str, workers: int,
) -> None:
    path = _parameters(tmp_path / "parameters.json")
    parameters = json.loads(path.read_text())
    parameters["parameters"].update(
        observerPlanSkuName={"value": sku}, observerPlanWorkerCount={"value": workers},
    )
    path.write_text(json.dumps(parameters))
    inputs = DeploymentInputs.load(
        "subscription",
        path,
        tmp_path / "state.json",
    )
    answers = iter(("a-secure-owner-password", "a-secure-owner-password"))
    material = load_or_create_secret_material(
        inputs,
        read_password=lambda _: next(answers),
        require_owner_password=False,
    )
    document = observer_parameters(
        inputs,
        {
            "resourceGroupName": "turnstile-test",
            "apimResourceGroupName": "shared-apim",
            "appServicePlanName": "plan-turnstile-test",
            "eventHubNamespaceName": "eh-turnstile-test",
            "apimName": "apim-turnstile-test",
            "observerAdapterKeyNamedValueName": "turnstile-test-observer-key",
        },
        material,
        "abc123",
        existing_observer={
            "acrName": "acrexisting",
            "webAppName": "observer-existing",
            "observerAppServicePlanName": "plan-observer-existing",
        },
    )

    assert document["parameters"]["acrName"]["value"] == "acrexisting"
    assert document["parameters"]["webAppName"]["value"] == "observer-existing"
    assert document["parameters"]["apimResourceGroupName"]["value"] == "shared-apim"
    assert document["parameters"]["adapterKeyNamedValueName"]["value"] == (
        "turnstile-test-observer-key"
    )
    assert document["parameters"]["appServicePlanName"]["value"] == observer_plan_name(inputs)
    assert document["parameters"]["appServicePlanName"]["value"] != "plan-turnstile-test"
    assert document["parameters"]["appServicePlanSkuName"]["value"] == sku
    assert document["parameters"]["appServicePlanWorkerCount"]["value"] == workers
    assert document["parameters"]["provisionAcr"]["value"] is False


@pytest.mark.parametrize(
    ("existing_observer", "expected_acr_group"),
    (
        (None, "turnstile-test"),
        ({"acrName": "acrexisting", "webAppName": "observer-existing"}, "shared-apim"),
        (
            {
                "acrName": "acrexisting",
                "webAppName": "observer-existing",
                "acrResourceGroupName": "turnstile-test",
            },
            "turnstile-test",
        ),
    ),
)
def test_observer_registry_scope_is_independent_of_reused_apim(
    tmp_path: Path,
    existing_observer: dict[str, str] | None,
    expected_acr_group: str,
) -> None:
    inputs = DeploymentInputs.load(
        "subscription",
        _parameters(tmp_path / "parameters.json"),
        tmp_path / "state.json",
    )
    answers = iter(("a-secure-owner-password", "a-secure-owner-password"))
    material = load_or_create_secret_material(
        inputs,
        read_password=lambda _: next(answers),
        require_owner_password=False,
    )
    document = observer_parameters(
        inputs,
        {
            "resourceGroupName": "turnstile-test",
            "apimResourceGroupName": "shared-apim",
            "eventHubNamespaceName": "eh-turnstile-test",
            "apimName": "apim-shared",
        },
        material,
        "abc123",
        existing_observer=existing_observer,
    )

    assert document["parameters"]["acrResourceGroupName"]["value"] == expected_acr_group
    assert document["parameters"]["apimResourceGroupName"]["value"] == "shared-apim"


def test_deterministic_zip_has_stable_bytes_and_order(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "b.txt").write_text("b", encoding="utf-8")
    (source / "a.txt").write_text("a", encoding="utf-8")
    (source / "b.txt").chmod(0o600)
    (source / "a.txt").chmod(0o700)
    first = tmp_path / "first.zip"
    second = tmp_path / "second.zip"

    deterministic_zip(source, first)
    deterministic_zip(source, second)

    assert first.read_bytes() == second.read_bytes()
    with zipfile.ZipFile(first) as archive:
        assert archive.namelist() == ["a.txt", "b.txt"]
        assert stat.S_IMODE(archive.getinfo("a.txt").external_attr >> 16) == 0o755
        assert stat.S_IMODE(archive.getinfo("b.txt").external_attr >> 16) == 0o644


def test_observer_version_is_scoped_to_its_source_tree(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = CommandRunner()
    commands: list[Sequence[str]] = []

    def run(command: Sequence[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        commands.append(command)
        return subprocess.CompletedProcess(command, 0, stdout="ee355910a942\n")

    monkeypatch.setattr(runner, "run", run)

    assert observer_source_version(runner) == hashlib.sha256(b"ee355910a942").hexdigest()[:12]
    assert commands == [["git", "rev-parse", "HEAD:infra/envoy-cache-adapter",
                         *(f"HEAD:{path}" for path in OBSERVER_SHARED_PATHS)]]


@pytest.mark.parametrize("budget_mode", ["tokens", "usd"])
def test_observer_context_contains_only_runtime_and_shared_stdlib_modules(
    budget_mode: str,
) -> None:
    import base64
    from decimal import Decimal
    from uuid import UUID

    from tests.backend.telemetry.test_atomic_ledger import EPOCH, identity
    from tests.platform.infrastructure.test_envoy_cache_adapter import execution_row
    from turnstile_core.domain.ledger import BudgetPriceProjection, LedgerAdmissionReceipt
    from turnstile_core.domain.models import ModelPrice

    row = execution_row()
    if budget_mode == "usd":
        admitted = identity(model_id=str(UUID(int=4)))
        row = execution_row(model_id=admitted.model_id)
        projection = BudgetPriceProjection.create(
            UUID(admitted.model_id), ModelPrice(input_price_per_million=2,
                cached_price_per_million=0.5, cache_write_price_per_million=2,
                output_price_per_million=6), admitted.admitted_at,
        )
        receipt = LedgerAdmissionReceipt(identity=admitted, epoch=EPOCH, reserved_tokens=2000,
            budget_mode="usd", reserved_usd=Decimal("0.012"), price_snapshot=projection)
        row["budget_execution"] = base64.b64encode(
            json.dumps([receipt.model_dump(mode="json")]).encode(),
        ).decode()

    with observer_build_context() as context:
        files = {
            path.relative_to(context).as_posix() for path in context.rglob("*") if path.is_file()
        }
        assert files == {*OBSERVER_RUNTIME_FILES, *OBSERVER_SHARED_PATHS}
        for path in context.rglob("*.py"):
            ast.parse(path.read_text(), feature_version=(3, 10))
        subprocess.run([
            sys.executable, "-I", "-S", "-c",
            "import sys; sys.path.insert(0, sys.argv[1]); import shipper; "
            "from turnstile_core.integrations.budget_completion import BudgetCompletionClient; "
            "BudgetCompletionClient('https://ledger.example.test', 'TurnstileLedger', lambda: ''); "
            "import json; event = shipper.normalize_access_row(json.load(sys.stdin)); "
            "assert event['usage_complete'] is True; "
            "assert len(event['budget_execution']) == 1",
            str(context),
        ], input=json.dumps(row), check=True, capture_output=True, text=True,
           timeout=10)
    assert not context.exists()


def test_existing_observer_image_skips_rebuild_and_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    inputs = DeploymentInputs.load(
        "subscription",
        _parameters(tmp_path / "parameters.json"),
        tmp_path / "state.json",
    )
    runner = CommandRunner()
    commands: list[Sequence[str]] = []

    def run(command: Sequence[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        commands.append(command)
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(runner, "run", run)

    build_and_start_observer(
        runner,
        inputs,
        {
            "acrName": "acrexisting",
            "image": ("acrexisting.azurecr.io/turnstile/envoy-cache-adapter:ee355910a942"),
            "webAppName": "observer-existing",
        },
        "ee355910a942",
    )

    assert len(commands) == 1
    assert commands[0][:4] == ["az", "acr", "repository", "show"]


@pytest.mark.parametrize("defer", [False, True])
def test_package_upload_api_health_is_deferred_only_for_initial_runtime_binding(
    monkeypatch: pytest.MonkeyPatch, defer: bool,
) -> None:
    from scripts import deploy

    events: list[str] = []
    monkeypatch.setattr(
        deploy, "deploy_webapp_package", lambda *_args: events.append("api"),
    )
    monkeypatch.setattr(
        deploy, "deploy_function_package", lambda *_args: events.append("function"),
    )
    monkeypatch.setattr(
        deploy, "wait_for_health", lambda *_args, **_kwargs: events.append("health"),
    )
    deploy.deploy_packages(
        Mock(), Mock(),
        {"resourceGroupName": "unit-group", "apiName": "unit-api",
         "apiUrl": "https://unit-api.example.test", "telemetryFunctionName": "unit-telemetry",
         "controlPlaneFunctionName": "unit-control"},
        {"api": Path("api.zip"), "telemetry": Path("telemetry.zip"),
         "control-plane": Path("control.zip")},
        defer_api_health=defer,
    )
    assert events == (["api", "function", "function"] if defer else
                      ["api", "health", "function", "function"])


def test_api_deployment_uses_entra_publish_and_turnstile_health_gate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    commands: list[list[str]] = []
    api_deployments: list[tuple[str, Path]] = []
    health_calls: list[tuple[str, int, bool]] = []

    class Runner:
        def run(self, command: Sequence[str], **_: object) -> None:
            commands.append(list(command))

    monkeypatch.setattr(
        "scripts.deploy.wait_for_health",
        lambda url, timeout_seconds=180, startup_failure=None: health_calls.append(
            (url, timeout_seconds, callable(startup_failure))
        ),
    )
    monkeypatch.setattr(
        "scripts.deploy.deploy_webapp_package",
        lambda _runner, _inputs, app_name, package: api_deployments.append((app_name, package)),
    )
    deploy_packages(
        Runner(),  # type: ignore[arg-type]
        type("Inputs", (), {"subscription": "sub", "resource_group_name": "rg"})(),
        {
            "resourceGroupName": "rg",
            "apiName": "api",
            "apiUrl": "https://api.example.test",
            "telemetryFunctionName": "telemetry",
            "controlPlaneFunctionName": "control",
        },
        {
            "api": Path("api.zip"),
            "telemetry": Path("telemetry.zip"),
            "control-plane": Path("control-plane.zip"),
        },
    )

    assert api_deployments == [
        ("api", Path("api.zip")),
        ("telemetry", Path("telemetry.zip")),
        ("control", Path("control-plane.zip")),
    ]
    assert health_calls == [("https://api.example.test", 1800, True)]


def _startup_log(*attempts: tuple[str, str]) -> str:
    lines = ["========== New Cold Start Attempt (2026-11-07T07:40:00+00:00) =========="]
    for stamp, output in attempts:
        lines += [
            f"{stamp}.1+00:00 ContainerStream: Traceback (most recent call last):",
            f"{stamp}.2+00:00 ContainerStream: {output}",
            f"{stamp}.3+00:00 ContainerStatus: Container has finished running with exit code: 1.",
            f"========== New Cold Start Attempt ({stamp}.4+00:00) ==========",
        ]
    return "\n".join(lines)


def test_repeated_startup_failure_needs_three_identical_exits_after_publish() -> None:
    dns = (
        "psycopg.OperationalError: failed to resolve host 'pg.postgres.database.azure.com': "
        "[Errno -3] Temporary failure in name resolution"
    )
    before = [
        ("2026-11-07T07:41:31", "/opt/python/bin/python: Error while finding module "
         "specification for 'backend.migrate' (ModuleNotFoundError: No module named "
         "'backend')"),
        ("2026-11-07T07:43:45", dns),
        ("2026-11-07T07:45:24", dns),
    ]
    after = "2026-11-07T07:55:27"
    assert repeated_startup_failure(_startup_log(*before), after) is None
    two = [("2026-11-07T07:58:40", dns), ("2026-11-07T08:03:05", dns)]
    assert repeated_startup_failure(_startup_log(*before, *two), after) is None
    three = [*two, ("2026-11-07T08:06:52", dns)]
    assert repeated_startup_failure(_startup_log(*before, *three), after) == dns
    changed = [*two, ("2026-11-07T08:06:52", "RuntimeError: bootstrap failed")]
    assert repeated_startup_failure(_startup_log(*changed), after) is None
    silent = [(stamp, "INFO: Waiting for application startup.") for stamp, _ in three]
    assert repeated_startup_failure(_startup_log(*silent), after) is None
    leaked = "ValueError: invalid dsn postgresql://owner:hunter2@db/turnstile"
    redacted = repeated_startup_failure(
        _startup_log(*[(stamp, leaked) for stamp, _ in three]), after,
    )
    assert redacted is not None and "hunter2" not in redacted and "redacted" in redacted


def test_api_health_gate_stops_early_when_startup_keeps_crashing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from scripts import deploy

    elapsed = [0.0]
    probes: list[float] = []
    repeated: list[str | None] = [None, None, "psycopg.OperationalError: failed"]

    def unavailable(request: urllib.request.Request, _timeout: float) -> bytes:
        raise urllib.error.URLError("HTTP Error 503: Service Unavailable")

    def advance(seconds: float) -> None:
        elapsed[0] += seconds

    def startup_failure() -> str | None:
        probes.append(elapsed[0])
        return repeated[len(probes) - 1] if len(probes) <= len(repeated) else None

    monkeypatch.setattr(deploy, "_open_without_proxy", unavailable)
    monkeypatch.setattr("scripts.deploy.time.monotonic", lambda: elapsed[0])
    monkeypatch.setattr("scripts.deploy.time.sleep", advance)
    with pytest.raises(DeploymentError) as failure:
        wait_for_health(
            "https://api.example.test", timeout_seconds=1800, startup_failure=startup_failure,
        )
    assert "stopped early" in str(failure.value)
    assert "psycopg.OperationalError: failed" in str(failure.value)
    assert len(probes) == 3
    assert all(later - earlier >= 60 for earlier, later in zip(probes, probes[1:], strict=False))
    assert elapsed[0] < 300

    elapsed[0] = 0.0
    probes.clear()
    repeated.clear()

    def slow_start(request: urllib.request.Request, _timeout: float) -> bytes:
        if elapsed[0] < 900:
            raise TimeoutError("read timed out")
        return b'{"status":"ok"}'

    monkeypatch.setattr(deploy, "_open_without_proxy", slow_start)
    assert wait_for_health(
        "https://api.example.test", timeout_seconds=1800, startup_failure=startup_failure,
    ) == '{"status":"ok"}'
    assert len(probes) >= 10


def test_startup_failure_probe_reads_newest_failure_log_with_one_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from scripts import deploy

    commands: list[list[str]] = []
    requests: list[tuple[str, str | None]] = []
    dns = "psycopg.OperationalError: failed to resolve host 'pg': [Errno -3] Temporary failure"
    listing = [
        {"name": "2026_11_07_old_failure.log", "mtime": "2026-11-07T07:00:00Z"},
        {"name": "2026_11_07_new_failure.log", "mtime": "2026-11-07T08:26:00Z"},
        {"name": "../escape_failure.log", "mtime": "2026-11-07T09:00:00Z"},
        {"name": "2026_11_07_later_success.log", "mtime": "2026-11-07T09:30:00Z"},
    ]
    log = _startup_log(*[(f"2026-11-07T08:0{minute}:00", dns) for minute in (1, 4, 7)])
    listing_missing = [False]

    class Runner:
        def run_json(self, command: Sequence[str], **_: object) -> dict[str, str]:
            commands.append(list(command))
            return {"accessToken": "secret-token"}

    def request(request: urllib.request.Request, _timeout: float) -> bytes:
        requests.append((request.full_url, request.get_header("Authorization")))
        if request.full_url.endswith("/StartupLogs/"):
            if listing_missing[0]:
                raise urllib.error.URLError("HTTP Error 404: Not Found")
            return json.dumps(listing).encode()
        return log.encode()

    monkeypatch.setattr(deploy, "_open_without_proxy", request)
    probe = deploy._startup_failure_probe(
        Runner(),  # type: ignore[arg-type]
        type("Inputs", (), {"subscription": "sub"})(),
        "api-unit",
        "2026-11-07T07:55:27",
    )
    assert probe() == dns
    base = "https://api-unit.scm.azurewebsites.net/api/vfs/LogFiles/StartupLogs/"
    assert requests == [
        (base, "Bearer secret-token"),
        (base + "2026_11_07_new_failure.log", "Bearer secret-token"),
    ]
    listing_missing[0] = True
    assert probe() is None
    assert len(commands) == 1 and "--subscription" in commands[0]


def test_webapp_package_deployment_uses_entra_without_logging_token(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    commands: list[list[str]] = []
    requests: list[tuple[urllib.request.Request, float]] = []
    package = tmp_path / "api.zip"
    package.write_bytes(b"package-bytes")

    class Runner:
        def run_json(self, command: Sequence[str], **_: object) -> dict[str, str]:
            commands.append(list(command))
            return {"accessToken": "secret-token"}

    def capture_request(request: urllib.request.Request, timeout: float) -> bytes:
        requests.append((request, timeout))
        return b"{}"

    monkeypatch.setattr(
        "scripts.deploy._open_without_proxy",
        capture_request,
    )

    deploy_webapp_package(
        Runner(),  # type: ignore[arg-type]
        type("Inputs", (), {"subscription": "sub"})(),
        "api",
        package,
    )

    assert commands == [
        [
            "az",
            "account",
            "get-access-token",
            "--subscription",
            "sub",
            "--resource",
            "https://management.azure.com/",
            "--query",
            "{accessToken:accessToken}",
            "--output",
            "json",
        ]
    ]
    request, timeout = requests[0]
    assert request.full_url == (
        "https://api.scm.azurewebsites.net/api/publish?type=zip&clean=true&restart=true"
    )
    assert request.get_header("Authorization") == "Bearer secret-token"
    assert request.data == b"package-bytes"
    assert timeout == 1800
    assert "secret-token" not in capsys.readouterr().out


def test_function_package_deployment_restarts_and_retries_after_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    commands: list[list[str]] = []
    deployments: list[tuple[str, Path]] = []

    class Runner:
        def run(self, command: Sequence[str], **_: object) -> None:
            commands.append(list(command))

    def deploy_package(_runner: object, _inputs: object, app_name: str, package: Path) -> None:
        if app_name == "api":
            return
        deployments.append((app_name, package))
        if len(deployments) == 1:
            raise DeploymentError("transient deployment failure")

    monkeypatch.setattr("scripts.deploy.wait_for_health", lambda *_args, **_kwargs: None)
    monkeypatch.setattr("scripts.deploy.deploy_webapp_package", deploy_package)
    monkeypatch.setattr("scripts.deploy.time.sleep", lambda _: None)
    deploy_packages(
        Runner(),  # type: ignore[arg-type]
        type("Inputs", (), {"subscription": "sub", "resource_group_name": "rg"})(),
        {
            "resourceGroupName": "rg",
            "apiName": "api",
            "apiUrl": "https://api.example.test",
            "telemetryFunctionName": "telemetry",
            "controlPlaneFunctionName": "control",
        },
        {
            "api": Path("api.zip"),
            "telemetry": Path("telemetry.zip"),
            "control-plane": Path("control-plane.zip"),
        },
    )

    assert deployments == [
        ("telemetry", Path("telemetry.zip")),
        ("telemetry", Path("telemetry.zip")),
        ("control", Path("control-plane.zip")),
    ]
    assert len(commands) == 1
    assert commands[0][:3] == ["az", "functionapp", "restart"]
    assert commands[0][commands[0].index("--name") + 1] == "telemetry"


@pytest.mark.parametrize("scenario", [
    "frontend_recovers", "frontend_unreachable", "frontend_wrong_version", "health_recovers",
])
def test_runtime_readiness_requires_the_expected_frontend_within_one_deadline(
    monkeypatch: pytest.MonkeyPatch, scenario: str,
) -> None:
    from scripts import deploy

    expected = "assets/index-new-build.js"
    elapsed = [0.0]
    attempts: dict[str, int] = {}
    timeouts: list[float] = []

    def request_page(request: urllib.request.Request, timeout: float) -> bytes:
        path = request.full_url.removeprefix("https://api.example.test")
        attempts[path] = attempts.get(path, 0) + 1
        timeouts.append(timeout)
        unavailable = "/health" if scenario == "health_recovers" else "/"
        if scenario != "frontend_wrong_version" and path == unavailable and (
            attempts[path] == 1 or scenario == "frontend_unreachable"
        ):
            elapsed[0] += 1
            raise TimeoutError("read timed out")
        if path == "/health":
            return b'{"status":"ok"}'
        asset = "assets/index-old-build.js" if scenario == "frontend_wrong_version" else expected
        return f'<script type="module" src="/{asset}"></script>'.encode()

    def advance(seconds: float) -> None:
        elapsed[0] += seconds

    monkeypatch.setattr(deploy, "_open_without_proxy", request_page)
    monkeypatch.setattr("scripts.deploy.time.monotonic", lambda: elapsed[0])
    monkeypatch.setattr("scripts.deploy.time.sleep", advance)
    if scenario in {"frontend_unreachable", "frontend_wrong_version"}:
        with pytest.raises(DeploymentError) as failure:
            wait_for_health("https://api.example.test", timeout_seconds=6, expected_asset=expected)
        message = str(failure.value)
        assert "Frontend" in message and expected in message
        if scenario == "frontend_wrong_version":
            assert "assets/index-old-build.js" in message
            assert attempts["/"] == 1 and elapsed[0] == 0
        else:
            assert "read timed out" in message and "6" in message
    else:
        assert wait_for_health(
            "https://api.example.test", timeout_seconds=6, expected_asset=expected,
        ) == '{"status":"ok"}'
        assert attempts["/"] >= 1
    assert elapsed[0] <= 6
    assert all(0 < timeout <= 6 for timeout in timeouts)


def test_health_gate_accepts_successful_empty_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("scripts.deploy._open_without_proxy", lambda *_: b"")

    assert wait_for_health("https://observer.example.test") == ""


def test_observer_health_gate_allows_slow_container_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, int]] = []

    def wait_for_health(url: str, timeout_seconds: int = 180) -> str:
        calls.append((url, timeout_seconds))
        return "ok"

    monkeypatch.setattr("scripts.deploy.wait_for_health", wait_for_health)

    assert wait_for_observer_health("https://observer.example.test") == "ok"
    assert calls == [("https://observer.example.test", 1800)]


def test_owner_login_retries_transient_http_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    responses: list[object] = [
        urllib.error.URLError("app restarting"),
        json.dumps(
            {
                "email": "owner@example.com",
                "role": "owner",
                "method": "password",
            }
        ).encode(),
    ]

    def open_request(*_: object) -> bytes:
        response = responses.pop(0)
        if isinstance(response, Exception):
            raise response
        assert isinstance(response, bytes)
        return response

    monkeypatch.setattr("scripts.deploy._open_without_proxy", open_request)
    monkeypatch.setattr("scripts.deploy.time.sleep", lambda _: None)

    verify_owner_login(
        "https://api.example.test", "owner@example.com", "secret", timeout_seconds=10
    )

    assert responses == []


def test_linux_dependency_command_uses_pinned_target_platform(tmp_path: Path) -> None:
    staged = tmp_path / "staged"
    staged.mkdir()
    (staged / "requirements.txt").write_text("fastapi==0.139.2\n", encoding="utf-8")

    command = linux_dependency_command(staged)

    assert command[:3] == ["uv", "pip", "install"]
    assert "x86_64-manylinux_2_28" in command
    assert "3.11" in command
    assert "--compile-bytecode" not in command
    assert "--no-compile" not in command
    assert "--requirements" in command
    assert command[command.index("--constraint") + 1] == str(staged / "constraints.txt")


def test_pip_fallback_uses_pinned_target_platform(tmp_path: Path) -> None:
    staged = tmp_path / "staged"
    staged.mkdir()
    (staged / "requirements.txt").write_text("fastapi==0.139.2\n", encoding="utf-8")

    command = pip_linux_dependency_command(staged, sys.executable)

    assert command[:5] == [sys.executable, "-I", "-m", "pip", "install"]
    assert "--no-compile" in command
    assert "manylinux_2_28_x86_64" in command
    assert "manylinux_2_17_x86_64" in command
    assert "manylinux2014_x86_64" in command
    assert "3.11" in command
    assert "--only-binary=:all:" in command
    assert "--requirement" in command
    assert command[command.index("--constraint") + 1] == str(staged / "constraints.txt")


@pytest.mark.parametrize("fallback", [False, True])
def test_pip_fallback_installs_cross_target_wheel_without_host_bytecode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fallback: bool,
) -> None:
    environment = {
        key: value for key, value in os.environ.items()
        if key not in {"PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV", "CONDA_PREFIX"}
    }
    environment["PYTHONNOUSERSITE"] = "1"
    environment["PIP_NO_INDEX"] = "1"
    virtualenv = tmp_path / "clean-venv"
    subprocess.run(
        ["uv", "venv", "--offline", "--python", sys.executable,
         str(virtualenv)],
        env=environment, capture_output=True, text=True, check=True, timeout=30,
    )
    python = str(virtualenv / "bin/python")
    probe = [python, "-I", "-c", "import importlib.util; print(importlib.util.find_spec('pip'))"]
    before = subprocess.run(probe, env=environment, capture_output=True, text=True, check=True)
    assert before.stdout.strip() == "None"

    lock_bytes = (REPOSITORY_ROOT / "uv.lock").read_bytes()
    lock = tomllib.loads(lock_bytes.decode())
    package = next(item for item in lock["package"] if item["name"] == "pycparser")
    version = package["version"]
    wheel = tmp_path / f"pycparser-{version}-py3-none-any.whl"
    source = "def select(value):\n    match value:\n        case 1:\n            return True\n"
    metadata = f"pycparser-{version}.dist-info"
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr("pycparser/__init__.py", source)
        archive.writestr(
            f"{metadata}/METADATA",
            f"Metadata-Version: 2.1\nName: pycparser\nVersion: {version}\n"
            "Requires-Python: >=3.11\n",
        )
        archive.writestr(
            f"{metadata}/WHEEL",
            "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        )
        archive.writestr(f"{metadata}/RECORD", "")
    staged = tmp_path / "staged"
    staged.mkdir()
    for name in ("requirements.txt", "constraints.txt"):
        (staged / name).write_text(f"pycparser=={version}\n", encoding="utf-8")
    commands: list[list[str]] = []
    runner = CommandRunner()

    def run(command: Sequence[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        command = list(command)
        commands.append(command)
        if command[:2] == ["uv", "export"]:
            return subprocess.CompletedProcess(command, 0, "", "")
        if command[:3] == ["uv", "pip", "install"] and fallback:
            raise subprocess.CalledProcessError(1, command)
        if command[:3] == ["uv", "pip", "install"] or "pip" in command:
            command.extend(["--no-index", "--find-links", str(tmp_path), "--no-deps"])
        return subprocess.run(
            command, env=environment, capture_output=True, text=True, check=True, timeout=30,
        )

    monkeypatch.setattr(runner, "run", run)
    monkeypatch.setattr("scripts.deploy.sys.executable", python)
    _install_linux_dependencies(runner, staged)
    installed = staged / ".python_packages/lib/site-packages"
    assert (installed / "pycparser/__init__.py").read_text() == source
    assert not list(installed.rglob("*.pyc"))
    assert not list(installed.rglob("__pycache__"))
    assert not (installed / "pip").exists()
    manifest = json.loads((staged / "dependency-manifest.json").read_text())
    assert manifest["packages"] == {"pycparser": version}
    assert manifest["lock_sha256"] == hashlib.sha256(lock_bytes).hexdigest()
    assert any("ensurepip" in command for command in commands) is fallback
    if fallback:
        origin = subprocess.run(
            [python, "-I", "-c", "import pip; print(pip.__file__)"],
            env=environment, capture_output=True, text=True, check=True,
        )
        assert Path(origin.stdout.strip()).is_relative_to(virtualenv)
    else:
        after = subprocess.run(probe, env=environment, capture_output=True, text=True, check=True)
        assert after.stdout.strip() == "None"


@pytest.mark.parametrize("fallback", [False, True])
def test_linux_install_locks_primary_and_fallback_dependencies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fallback: bool
) -> None:
    staged = tmp_path / "staged"
    staged.mkdir()
    commands: list[list[str]] = []
    runner = CommandRunner()

    def run(command: Sequence[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        commands.append(list(command))
        if list(command[:2]) == ["uv", "export"]:
            return subprocess.CompletedProcess(command, 0, "", "")
        if fallback and list(command[:3]) == ["uv", "pip", "install"]:
            raise subprocess.CalledProcessError(1, command)
        metadata = staged / ".python_packages/lib/site-packages/fastapi-0.139.2.dist-info"
        metadata.mkdir(parents=True, exist_ok=True)
        (metadata / "METADATA").write_text("Name: fastapi\nVersion: 0.139.2\n")
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(runner, "run", run)
    monkeypatch.setattr(
        "scripts.deploy.subprocess.run",
        lambda *args, **kwargs: subprocess.CompletedProcess(args[0], 0, "", ""),
    )
    _install_linux_dependencies(runner, staged)
    if fallback:
        assert commands[-2] == [sys.executable, "-I", "-m", "ensurepip", "--upgrade"]
        assert commands[-1][:5] == [sys.executable, "-I", "-m", "pip", "install"]
        assert "--no-compile" in commands[-1]
    assert commands[0][:3] == ["uv", "export", "--locked"]
    assert "--no-dev" in commands[0] and "--no-emit-project" in commands[0]
    assert commands[0][-1] == str(staged / "constraints.txt")
    for command in (item for item in commands[1:] if "install" in item):
        assert command[command.index("--constraint") + 1] == str(staged / "constraints.txt")
    manifest = json.loads((staged / "dependency-manifest.json").read_text())
    assert manifest["packages"] == {"fastapi": "0.139.2"}
    assert len(manifest["lock_sha256"]) == 64


@pytest.mark.parametrize("name,version", [("fastapi", "0.1.0"), ("unexpected-package", "1.0")])
def test_packaged_dependencies_reject_versions_outside_the_lock(
    tmp_path: Path, name: str, version: str
) -> None:
    metadata = tmp_path / ".python_packages/lib/site-packages/unit.dist-info"
    metadata.mkdir(parents=True)
    (metadata / "METADATA").write_text(f"Name: {name}\nVersion: {version}\n")
    with pytest.raises(DeploymentError, match="does not match uv.lock"):
        validate_packaged_dependencies(tmp_path)


def test_linux_fallback_accepts_locked_pillow_and_older_binary_wheels(tmp_path: Path) -> None:
    command = pip_linux_dependency_command(tmp_path / "staged", sys.executable)
    platforms = [command[index + 1] for index, value in enumerate(command) if value == "--platform"]
    compatible = set(cpython_tags(python_version=(3, 11), abis=["cp311"], platforms=platforms))
    lock = tomllib.loads((REPOSITORY_ROOT / "uv.lock").read_text(encoding="utf-8"))
    for package_name in ("pillow", "cryptography", "psycopg-binary"):
        package = next(item for item in lock["package"] if item["name"] == package_name)
        available = set().union(
            *(
                parse_wheel_filename(wheel["url"].rsplit("/", 1)[-1])[3]
                for wheel in package["wheels"]
            )
        )
        assert compatible.intersection(available), f"No compatible locked wheel for {package_name}"


def test_frontend_asset_reads_the_hashed_entrypoint(tmp_path: Path) -> None:
    index = tmp_path / "index.html"
    index.write_text(
        '<script type="module" src="/assets/index-Ab_12-c.js"></script>',
        encoding="utf-8",
    )

    assert frontend_asset(index) == "assets/index-Ab_12-c.js"


def test_runtime_release_recycles_updated_apps_without_stale_api_health(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    inputs = DeploymentInputs.load(
        "subscription",
        _parameters(tmp_path / "parameters.json"),
        tmp_path / "state.json",
    )
    runner = CommandRunner()
    commands: list[Sequence[str]] = []

    def run(command: Sequence[str], **_kwargs: object) -> None:
        commands.append(command)

    monkeypatch.setattr(runner, "run", run)
    instances = iter(["replaced-instance", "restarted-instance"])
    monkeypatch.setattr("scripts.deploy._api_instance", lambda *_: next(instances))

    restart_runtime_apps(
        runner,
        inputs,
        {
            "resourceGroupName": "turnstile-test",
            "apiName": "api-turnstile-test",
            "apiUrl": "https://api-turnstile-test.example.test",
            "controlPlaneFunctionName": "func-turnstile-control-test",
        },
    )

    assert [command[:3] for command in commands] == [
        ["az", "webapp", "stop"],
        ["az", "webapp", "start"],
        ["az", "functionapp", "restart"],
    ]
    assert [command[command.index("--name") + 1] for command in commands] == [
        "api-turnstile-test",
        "api-turnstile-test",
        "func-turnstile-control-test",
    ]


@pytest.mark.parametrize("scenario", [
    "recovers", "restart_never_completes", "program_unready", "api_lost_after_restart",
])
def test_fixed_program_readiness_starts_after_the_restarted_api_serves(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scenario: str,
) -> None:
    inputs = DeploymentInputs.load(
        "subscription", _parameters(tmp_path / "parameters.json"), tmp_path / "state.json",
    )
    runner = CommandRunner()
    commands: list[Sequence[str]] = []
    elapsed = [0.0]
    started = [-1.0]

    def advance(seconds: float) -> None:
        elapsed[0] += seconds

    def serving() -> bool:
        # The replaced instance answers for 20 seconds after start; its successor needs 200.
        since = elapsed[0] - started[0]
        if started[0] < 0 or since < 20:
            return True
        return scenario != "restart_never_completes" and since >= 200

    def instance(_url: str, timeout: float) -> str:
        if not serving():
            advance(timeout)
            raise TimeoutError("read timed out")
        return "replaced-instance" if started[0] < 0 or elapsed[0] - started[0] < 20 else "new"

    def run(command: Sequence[str], **_kwargs: object) -> None:
        commands.append(command)
        if command[:3] == ["az", "webapp", "start"]:
            started[0] = elapsed[0]

    def respond(request: httpx.Request) -> httpx.Response:
        if not serving() or scenario == "api_lost_after_restart" and request.method == "GET":
            advance(request.extensions["timeout"]["read"])
            raise httpx.ReadTimeout("Offline unreachable API", request=request)
        if request.method == "POST":
            return httpx.Response(200, json={})
        if scenario == "program_unready":
            advance(1)
            return httpx.Response(409, json={"detail": "A current fixed program is required"})
        return httpx.Response(200, json={"current_installation": {
            "program": {"program_sha256": "a" * 64, "scope": {"target_id": "unit-target"}},
            "model_additions_enabled": True,
        }})

    client_factory = httpx.Client
    monkeypatch.setattr(runner, "run", run)
    monkeypatch.setattr("scripts.deploy._api_instance", instance, raising=False)
    monkeypatch.setattr("scripts.deploy.time.monotonic", lambda: elapsed[0])
    monkeypatch.setattr("scripts.deploy.time.sleep", advance)
    monkeypatch.setattr("scripts.deploy.httpx.Client", lambda **kwargs: client_factory(
        **kwargs, transport=httpx.MockTransport(respond),
    ))
    outputs = {
        "resourceGroupName": "turnstile-test", "apiName": "api-turnstile-test",
        "apiUrl": "https://api-turnstile-test.example.test",
        "controlPlaneFunctionName": "func-turnstile-control-test",
    }
    descriptor = {
        "registration": {"gateway_profile_id": "unit-target"},
        "binding": {"program_sha256": "a" * 64},
    }
    if scenario == "restart_never_completes":
        with pytest.raises(DeploymentError, match="API restart did not complete within 1800s"):
            restart_runtime_apps(runner, inputs, outputs)
        assert elapsed[0] >= 1800
        return
    restart_runtime_apps(runner, inputs, outputs)
    assert elapsed[0] - started[0] >= 200
    arguments = (outputs["apiUrl"], "owner@example.test", "offline", descriptor)
    if scenario == "recovers":
        verify_initial_fixed_program(*arguments)
    else:
        with pytest.raises(DeploymentError) as failure:
            verify_initial_fixed_program(*arguments)
        message = str(failure.value)
        assert message.startswith("Initial fixed program is not ready for model publication")
        assert ("the API was unreachable (ReadTimeout)" in message) is (
            scenario == "api_lost_after_restart"
        )
    assert [command[:3] for command in commands] == [
        ["az", "webapp", "stop"], ["az", "webapp", "start"], ["az", "functionapp", "restart"],
    ]


def test_upgrade_files_are_private_and_concurrent_execution_is_rejected(tmp_path: Path) -> None:
    directory = tmp_path / "upgrade"
    path = directory / "journal.json"
    _write_private_json(path, {"status": "preparing"})
    _write_private_json(path, {"status": "passed"})
    assert json.loads(path.read_text()) == {"status": "passed"}
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    with (
        _upgrade_lock(directory),
        pytest.raises(DeploymentError, match="Another process"),
        _upgrade_lock(directory),
    ):
        pass
    with _upgrade_lock(directory):
        pass


@pytest.mark.parametrize("action", ["plan-upgrade", "upgrade", "rollback-upgrade"])
def test_incremental_commands_do_not_recreate_secrets_or_deploy_packages(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    action: str,
) -> None:
    from scripts import deploy

    arguments = build_parser().parse_args(
        [
            action,
            "--subscription",
            "subscription",
            "--parameters",
            str(_parameters(tmp_path / "parameters.json")),
            "--state",
            str(tmp_path / "state.json"),
        ]
    )
    outputs = {"resourceGroupName": "turnstile-test"}
    monkeypatch.setattr(deploy, "require_prerequisites", lambda *_: None)
    monkeypatch.setattr(deploy, "validate_source_snapshot", lambda *_: None)
    monkeypatch.setattr(deploy, "load_saved_outputs", lambda *_: outputs)
    calls: list[str] = []

    def upgrade(*args: object, **kwargs: object) -> None:
        assert args[2] is outputs
        calls.append(str(args[3]))

    def forbidden(*args: object, **kwargs: object) -> None:
        pytest.fail("An upgrade must not touch platform secrets, packages or bootstrap")

    monkeypatch.setattr(deploy, "gateway_upgrade", upgrade)
    monkeypatch.setattr(deploy, "load_or_create_secret_material", forbidden)
    monkeypatch.setattr(deploy, "build_packages", forbidden)
    monkeypatch.setattr(deploy, "deploy_template", forbidden)
    execute(arguments, CommandRunner())
    assert calls == [action]


def test_rerun_checks_apim_upgrade_before_secrets_or_packages(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from scripts import deploy

    arguments = build_parser().parse_args(
        [
            "deploy",
            "--subscription",
            "subscription",
            "--parameters",
            str(_parameters(tmp_path / "parameters.json")),
        ]
    )
    monkeypatch.setattr(deploy, "require_prerequisites", lambda *_: None)
    monkeypatch.setattr(deploy, "validate_source_snapshot", lambda *_: None)
    monkeypatch.setattr(deploy, "load_saved_outputs", lambda *_: {
        "existing": True, "resourceGroupName": "turnstile-test",
    })

    def blocked(*args: object, **kwargs: object) -> None:
        assert args[3] == "check"
        raise DeploymentError("APIM upgrade required")

    monkeypatch.setattr(deploy, "gateway_upgrade", blocked)
    with pytest.raises(DeploymentError, match="APIM upgrade required"):
        execute(arguments, CommandRunner())


def test_repository_parameter_example_and_generated_documents_match_bicep(
    tmp_path: Path,
) -> None:
    inputs = DeploymentInputs.load(
        "00000000-0000-0000-0000-000000000001",
        REPOSITORY_ROOT / "infra" / "main.parameters.example.json",
        tmp_path / "state.json",
    )
    answers = iter(("a-secure-owner-password", "a-secure-owner-password"))
    material = load_or_create_secret_material(
        inputs,
        read_password=lambda _: next(answers),
        require_owner_password=False,
    )
    platform_outputs = {
        "resourceGroupName": inputs.resource_group_name,
        "appServicePlanName": "plan-turnstile-test",
        "eventHubNamespaceName": "eh-turnstile-test",
        "apimName": "apim-turnstile-test",
    }
    root_document = deployment_parameters(inputs, material)
    observer_document = observer_parameters(inputs, platform_outputs, material, "abc123")
    release_document = runtime_release_parameters(
        material,
        {
            "apiName": "api-turnstile-test",
            "controlPlaneFunctionName": "func-turnstile-control-test",
            "gatewayApiPath": "https://apim.test/turnstile/llm",
        },
        {
            "webAppUrl": "https://observer.test",
            "adapterKeyNamedValueName": "turnstile-observer-key",
        },
        {"EXISTING_API_SETTING": "preserved"},
        {"EXISTING_CONTROL_SETTING": "preserved"},
    )

    root_declared = set(
        re.findall(
            r"(?m)^param\s+(\w+)",
            (REPOSITORY_ROOT / "infra" / "main.bicep").read_text(encoding="utf-8"),
        )
    )
    observer_declared = set(
        re.findall(
            r"(?m)^param\s+(\w+)",
            (REPOSITORY_ROOT / "infra" / "envoy-cache-adapter" / "main.bicep").read_text(
                encoding="utf-8"
            ),
        )
    )
    release_declared = set(
        re.findall(
            r"(?m)^param\s+(\w+)",
            (REPOSITORY_ROOT / "infra" / "runtime-release.bicep").read_text(encoding="utf-8"),
        )
    )

    assert set(root_document["parameters"]) <= root_declared
    assert set(observer_document["parameters"]) <= observer_declared
    assert set(release_document["parameters"]) <= release_declared
    assert release_document["parameters"]["currentApiSettings"]["value"] == {
        "EXISTING_API_SETTING": "preserved",
        "CLIENT_GATEWAY_ENABLED": "false",
        "CLIENT_GATEWAY_JWT_ONLY_ENABLED": "false",
        "CLIENT_GATEWAY_ISSUER": "",
    }


class WhatIfRunner(CommandRunner):
    def __init__(self, result: dict[str, object]) -> None:
        self.result = result

    def run_json(
        self,
        command: Sequence[str],
        *,
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
    ) -> dict[str, object]:
        del command, cwd, env
        return self.result


def test_what_if_reads_root_level_changes_and_rejects_delete(tmp_path: Path) -> None:
    inputs = DeploymentInputs.load(
        "subscription",
        _parameters(tmp_path / "parameters.json"),
        tmp_path / "state.json",
    )
    runner = WhatIfRunner(
        {
            "status": "Succeeded",
            "changes": [
                {"changeType": "Deploy", "resourceId": "/safe"},
                {"changeType": "Delete", "resourceId": "/unsafe"},
            ],
        }
    )

    with pytest.raises(DeploymentError, match="contains Delete changes"):
        what_if(
            runner,
            inputs,
            Path("infra/main.bicep"),
            {"parameters": {}},
            "test-deployment",
        )


def test_failed_az_command_prints_its_redacted_stderr(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    import scripts.deploy as deploy

    failure = subprocess.CalledProcessError(
        1, ["az", "deployment", "sub", "create"], output="",
        stderr=(
            "ERROR: InvalidTemplateDeployment: quota exceeded in eastus2\n"
            "https://unit.blob.core.windows.net/c/x?sv=2024&sig=SECRETSIG&se=1 "
            "AccountKey=SECRETKEY; Authorization: Bearer SECRETTOKEN\n"
        ),
    )

    def fail(*_args: object) -> None:
        raise failure

    monkeypatch.setattr(deploy, "execute", fail)
    assert deploy.main([
        "plan", "--subscription", "00000000-0000-0000-0000-000000000000",
        "--parameters", "unit.json",
    ]) == 1
    printed = capsys.readouterr().err
    assert "quota exceeded in eastus2" in printed
    assert "SECRETSIG" not in printed and "SECRETKEY" not in printed
    assert "SECRETTOKEN" not in printed


@pytest.mark.parametrize("raw,secret,redacted", [
    ("client_secret=abc123", "abc123", "client_secret=[redacted]"),
    ("access_token=xyz", "xyz", "access_token=[redacted]"),
    ("https://f.azurewebsites.net/api/x?code=FUNCKEY", "FUNCKEY",
     "https://f.azurewebsites.net/api/x?code=[redacted]"),
    ('"password": "P@ss"', "P@ss", '"password": "[redacted]"'),
    ("?sv=2024&sig=SECRETSIG&se=1", "SECRETSIG", "?sv=2024&sig=[redacted]&se=1"),
    ("AccountKey=SECRETKEY;", "SECRETKEY", "AccountKey=[redacted];"),
    ("password=hunter2", "hunter2", "password=[redacted]"),
    ("Authorization: Bearer SECRETTOKEN", "SECRETTOKEN", "Authorization: Bearer [redacted]"),
])
def test_az_stderr_redaction_covers_common_secret_shapes(
    raw: str, secret: str, redacted: str,
) -> None:
    from scripts.deploy import _redacted

    printed = _redacted(f"ERROR: {raw} (statusCode=400)")
    assert secret not in printed
    assert f"ERROR: {redacted} (statusCode=400)" == printed


@pytest.mark.parametrize("raw,secret,redacted", [
    ("clientSecret=abc123", "abc123", "clientSecret=[redacted]"),
    ('"primaryKey": "PRIMARY"', "PRIMARY", '"primaryKey": "[redacted]"'),
])
def test_az_stderr_redaction_covers_camel_case_secret_names(
    raw: str, secret: str, redacted: str,
) -> None:
    from scripts.deploy import _redacted

    diagnostics = 'statusCode=400 code=InvalidTemplate "code": "InvalidTemplate" PartitionKey=p1'
    printed = _redacted(f"ERROR: {raw} {diagnostics}")
    assert secret not in printed
    assert printed == f"ERROR: {redacted} {diagnostics}"


@pytest.mark.parametrize("raw,secret,redacted", [
    ("x-functions-key: abc123", "abc123", "x-functions-key: [redacted]"),
    ("Ocp-Apim-Subscription-Key: PRIMARY", "PRIMARY", "Ocp-Apim-Subscription-Key: [redacted]"),
])
def test_az_stderr_redaction_covers_secret_headers(raw: str, secret: str, redacted: str) -> None:
    from scripts.deploy import _redacted

    printed = _redacted(f"ERROR: {raw}\nstatusCode=401 code=InvalidTemplate")
    assert secret not in printed
    assert printed == f"ERROR: {redacted}\nstatusCode=401 code=InvalidTemplate"


def test_what_if_lists_each_changed_resource(capsys: pytest.CaptureFixture[str]) -> None:
    from scripts.deploy import _what_if_counts

    role = "/subscriptions/s/providers/Microsoft.Authorization/roleAssignments/r1"
    network = "/subscriptions/s/resourceGroups/g/providers/Microsoft.Network/virtualNetworks/v"
    counts = _what_if_counts({"changes": [
        {"changeType": "Create", "resourceId": role},
        {"changeType": "Modify", "resourceId": network},
        {"changeType": "NoChange", "resourceId": "/unchanged"},
    ]})

    printed = capsys.readouterr().out.splitlines()
    assert counts == {"Create": 1, "Modify": 1, "NoChange": 1}
    assert printed == [
        "What-if: Create=1, Modify=1, NoChange=1",
        f"  Create {role}",
        f"  Modify {network}",
    ]
