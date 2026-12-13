from __future__ import annotations

import argparse
import getpass
import hashlib
import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import tomllib
import urllib.error
import urllib.request
import zipfile
from collections import Counter
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from importlib.metadata import distributions
from pathlib import Path
from typing import Any, cast
from urllib.parse import quote, urlsplit
from uuid import UUID, uuid5
from xml.etree import ElementTree as ET

import httpx
from cryptography.fernet import Fernet
from pydantic import HttpUrl, TypeAdapter

from backend.bootstrap_storage_route import (
    FixedInstallationDescriptor,
    installation_record,
    prepare_budget_delegation_upgrade,
)
from backend.services.auth_service import hash_password
from backend.services.gateway_targets import DEFAULT_SEEDED_APIM_GATEWAY_ID
from scripts.apim_upgrade import (
    UPGRADE_VERSION,
    ApimUpgradeError,
    AzureUpgradeBackend,
    GatewaySnapshot,
    ImageUpgradePlan,
    document_digest,
    execute_image_upgrade,
    plan_image_upgrade,
    upgrade_parameters,
    validate_upgrade_what_if,
)
from scripts.stage_deployment import REPOSITORY_ROOT, stage_deployment, validate_source_snapshot
from turnstile_core.config import core_runtime_digest
from turnstile_core.domain.budget_delegation import BudgetDelegationTarget, BudgetDelegationTrust
from turnstile_core.domain.gateway_targets import (
    ApimOnboardingConfiguration,
    native_gateway_scope_for_capability,
    self_hosted_gateway_capability_for_tier,
)
from turnstile_core.domain.image_profiles import DEFAULT_IMAGE_GENERATION_LIMITS
from turnstile_core.domain.storage_routes import (
    FixedProgramCutover,
    FixedProgramInstallation,
    FixedProgramUpgrade,
    RouteScope,
)
from turnstile_core.domain.storage_routes import document_digest as route_document_digest
from turnstile_core.integrations.apim_budget_execution import bind_budget_delegation
from turnstile_core.integrations.apim_model_availability import compose_availability_parent
from turnstile_core.integrations.apim_onboarding_policy import onboarding_canonical_parent
from turnstile_core.integrations.apim_policy_components import (
    encode_policy_xml,
    parse_policy,
    serialize_policy,
)
from turnstile_core.integrations.apim_storage_routes import (
    FULL_PROGRAM_PROFILES,
    FixedRouteBinding,
    compile_fixed_route_program,
    fixed_operation_contracts,
    fixed_policy_digest,
    fixed_program_digest,
    prepare_capability_upgrade,
)
from turnstile_core.persistence.repository_support import _registered_program_installation

JsonObject = dict[str, Any]
PasswordReader = Callable[[str], str]
SECRET_PARAMETER_NAMES = {
    "postgresAdministratorPassword",
    "credentialEncryptionKey",
    "apimSubscriptionKey",
    "apimProbeSubscriptionKey",
    "bootstrapOwnerPasswordHash",
}
STATE_SECRET_NAMES = SECRET_PARAMETER_NAMES | {"observerAdapterSharedKey"}
EXPECTED_FUNCTIONS = {
    "telemetryFunctionName": {
        "telemetry_health",
        "process_usage_events",
        "reconcile_stream_usage",
        "sync_budget_ledger",
    },
    "controlPlaneFunctionName": {
        "cutover_gateway_program",
        "prepare_model_availability",
        "process_publisher_work",
    },
}
FIXED_ZIP_TIMESTAMP = (2020, 1, 1, 0, 0, 0)
CAPABILITY_UPGRADE_VERSION = "capabilities-v1"
POSTGRES_VERSION = "16"
POSTGRES_AVAILABILITY_ZONE = "1"
DEFAULT_POSTGRES_SKU_NAME = "Standard_B1ms"
DEFAULT_POSTGRES_TIER = "Burstable"
DEFAULT_OBSERVER_PLAN_SKU_NAME = "P0v3"
DEFAULT_OBSERVER_PLAN_WORKER_COUNT = 1
OBSERVER_PLAN_SKU_NAMES = frozenset({"P0v3", "P1v3", "P2v3", "P3v3"})
OBSERVER_ORCHESTRATOR_PARAMETERS = {
    "observerPlanSkuName",
    "observerPlanWorkerCount",
}
OBSERVER_SHARED_PATHS = (
    "turnstile_core/domain/budget_completion.py",
    "turnstile_core/integrations/budget_completion.py",
    "turnstile_core/integrations/table_batch.py",
)
OBSERVER_RUNTIME_FILES = (
    "Dockerfile", "entrypoint.py", "shipper.py", "envoy.yaml.template", "stream_heartbeat.lua",
)


class DeploymentError(RuntimeError):
    pass


@dataclass(frozen=True)
class DeploymentInputs:
    subscription: str
    parameters_path: Path
    parameters: JsonObject
    resource_group_name: str
    resource_prefix: str
    location: str
    postgres_location: str
    postgres_sku_name: str
    postgres_tier: str
    observer_plan_sku_name: str
    observer_plan_worker_count: int
    owner_email: str
    state_path: Path

    @classmethod
    def load(
        cls,
        subscription: str,
        parameters_path: Path,
        state_path: Path | None = None,
    ) -> DeploymentInputs:
        try:
            document = json.loads(parameters_path.read_text(encoding="utf-8"))
            raw_parameters = document["parameters"]
        except (OSError, KeyError, TypeError, json.JSONDecodeError) as error:
            raise DeploymentError(f"Invalid ARM parameter file: {parameters_path}") from error
        if not isinstance(raw_parameters, dict):
            raise DeploymentError("The ARM parameter file must contain a parameters object")
        parameters: JsonObject = {}
        for name, entry in raw_parameters.items():
            if not isinstance(entry, dict) or "value" not in entry:
                raise DeploymentError(f"Parameter {name} must contain a value")
            parameters[str(name)] = entry["value"]
        leaked = sorted(name for name in SECRET_PARAMETER_NAMES if name in parameters)
        if leaked:
            raise DeploymentError(
                "Keep secure parameters out of the public parameter file: " + ", ".join(leaked)
            )
        if _string_parameter(parameters, "apimSkuName", "StandardV2") not in {
            "Developer", "StandardV2",
        }:
            raise DeploymentError(
                "Private-ledger bootstrap supports Developer or StandardV2; "
                "BasicV2 cannot reach the private ledger"
            )
        resource_prefix = _required_string(parameters, "resourcePrefix")
        location = _required_string(parameters, "location")
        postgres_location = _string_parameter(parameters, "postgresLocation", location)
        postgres_sku_name = _string_parameter(
            parameters, "postgresSkuName", DEFAULT_POSTGRES_SKU_NAME
        )
        postgres_tier = _string_parameter(parameters, "postgresTier", DEFAULT_POSTGRES_TIER)
        observer_plan_sku_name = _string_parameter(
            parameters, "observerPlanSkuName", DEFAULT_OBSERVER_PLAN_SKU_NAME
        )
        if observer_plan_sku_name not in OBSERVER_PLAN_SKU_NAMES:
            raise DeploymentError(
                "Parameter observerPlanSkuName must be one of: "
                + ", ".join(sorted(OBSERVER_PLAN_SKU_NAMES))
            )
        observer_plan_worker_count = _integer_parameter(
            parameters,
            "observerPlanWorkerCount",
            DEFAULT_OBSERVER_PLAN_WORKER_COUNT,
            minimum=1,
            maximum=30,
        )
        owner_email = _required_string(parameters, "bootstrapOwnerEmail").strip().lower()
        if "@" not in owner_email:
            raise DeploymentError("bootstrapOwnerEmail must be an email address")
        resource_group_name = str(
            parameters.get("resourceGroupName") or f"{resource_prefix}-platform"
        )
        resolved_state = state_path or (
            REPOSITORY_ROOT / ".turnstile" / "deployments" / f"{resource_group_name}.json"
        )
        return cls(
            subscription=subscription,
            parameters_path=parameters_path,
            parameters=parameters,
            resource_group_name=resource_group_name,
            resource_prefix=resource_prefix,
            location=location,
            postgres_location=postgres_location,
            postgres_sku_name=postgres_sku_name,
            postgres_tier=postgres_tier,
            observer_plan_sku_name=observer_plan_sku_name,
            observer_plan_worker_count=observer_plan_worker_count,
            owner_email=owner_email,
            state_path=resolved_state,
        )


@dataclass(frozen=True)
class SecretMaterial:
    values: dict[str, str]
    owner_password: str | None


@dataclass(frozen=True)
class ExistingCore:
    apim_name: str
    apim_resource_group_name: str
    apim_principal_id: str
    apim_gateway_url: str

    @classmethod
    def from_outputs(cls, outputs: Mapping[str, Any]) -> ExistingCore:
        apim_resource_group_name = outputs.get("apimResourceGroupName")
        if not isinstance(apim_resource_group_name, str) or not apim_resource_group_name:
            apim_resource_group_name = _output_string(outputs, "resourceGroupName")
        return cls(
            apim_name=_output_string(outputs, "apimName"),
            apim_resource_group_name=apim_resource_group_name,
            apim_principal_id=_output_string(outputs, "apimPrincipalId"),
            apim_gateway_url=_output_string(outputs, "apimGatewayUrl"),
        )

    @classmethod
    def from_parameters(cls, parameters: Mapping[str, Any]) -> ExistingCore | None:
        fields = {
            "existingApimName": "apim_name",
            "existingApimResourceGroupName": "apim_resource_group_name",
            "existingApimPrincipalId": "apim_principal_id",
            "existingApimGatewayUrl": "apim_gateway_url",
        }
        configured = {
            field: str(parameters.get(parameter) or "").strip()
            for parameter, field in fields.items()
        }
        if not any(configured.values()):
            return None
        missing = [parameter for parameter, field in fields.items() if not configured[field]]
        if missing:
            raise DeploymentError("Existing APIM adoption requires: " + ", ".join(sorted(missing)))
        return cls(**configured)


class CommandRunner:
    def run(
        self,
        command: Sequence[str],
        *,
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
        capture: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        print("$ " + " ".join(command))
        return subprocess.run(
            list(command),
            cwd=cwd,
            env=dict(env) if env is not None else None,
            check=True,
            capture_output=capture,
            text=True,
        )

    def run_json(
        self,
        command: Sequence[str],
        *,
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
    ) -> JsonObject:
        result = self.run(command, cwd=cwd, env=env, capture=True)
        try:
            value = json.loads(result.stdout)
        except json.JSONDecodeError as error:
            raise DeploymentError(f"Command did not return JSON: {' '.join(command)}") from error
        if not isinstance(value, dict):
            raise DeploymentError(f"Command returned a non-object JSON value: {' '.join(command)}")
        return value


def _required_string(parameters: Mapping[str, Any], name: str) -> str:
    value = parameters.get(name)
    if not isinstance(value, str) or not value.strip():
        raise DeploymentError(f"Parameter {name} is required")
    return value.strip()


def _string_parameter(parameters: Mapping[str, Any], name: str, default: str) -> str:
    value = parameters.get(name, default)
    if not isinstance(value, str) or not value.strip():
        raise DeploymentError(f"Parameter {name} must be a non-empty string")
    return value.strip()


def _integer_parameter(
    parameters: Mapping[str, Any],
    name: str,
    default: int,
    *,
    minimum: int,
    maximum: int,
) -> int:
    value = parameters.get(name, default)
    if isinstance(value, bool) or not isinstance(value, int):
        raise DeploymentError(f"Parameter {name} must be an integer")
    if value < minimum or value > maximum:
        raise DeploymentError(f"Parameter {name} must be between {minimum} and {maximum}")
    return value


def _read_owner_password(read_password: PasswordReader) -> str:
    password = read_password("Initial Owner password: ")
    if password != read_password("Repeat Initial Owner password: "):
        raise DeploymentError("Initial Owner passwords do not match")
    if len(password) < 12:
        raise DeploymentError("Initial Owner password must be at least 12 characters")
    return password


def owner_credentials_password(path: Path, expected_email: str) -> str:
    mode = stat.S_IMODE(path.stat().st_mode)
    if mode & 0o077:
        raise DeploymentError(f"Owner credentials permissions must be 0600: {path}")
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise DeploymentError(f"Invalid Owner credentials file: {path}") from error
    if not isinstance(document, dict) or set(document) != {"email", "password"}:
        raise DeploymentError("Owner credentials must contain only email and password")
    email = document.get("email")
    password = document.get("password")
    if not isinstance(email, str) or email.strip().lower() != expected_email:
        raise DeploymentError("Owner credentials email does not match bootstrapOwnerEmail")
    if not isinstance(password, str) or len(password) < 12:
        raise DeploymentError("Owner password must be at least 12 characters")
    return password


def load_or_create_secret_material(
    inputs: DeploymentInputs,
    *,
    read_password: PasswordReader = getpass.getpass,
    require_owner_password: bool,
) -> SecretMaterial:
    state_path = inputs.state_path
    owner_password: str | None = None
    if state_path.exists():
        mode = stat.S_IMODE(state_path.stat().st_mode)
        if mode & 0o077:
            raise DeploymentError(f"Secret state permissions must be 0600: {state_path}")
        try:
            document = json.loads(state_path.read_text(encoding="utf-8"))
            values = document["parameters"]
        except (OSError, KeyError, TypeError, json.JSONDecodeError) as error:
            raise DeploymentError(f"Invalid secret state: {state_path}") from error
        if not isinstance(values, dict) or any(
            not isinstance(values.get(name), str) or not values[name] for name in STATE_SECRET_NAMES
        ):
            raise DeploymentError(f"Secret state is incomplete: {state_path}")
        if require_owner_password:
            owner_password = read_password("Owner password for verification: ")
        return SecretMaterial(dict(values), owner_password)

    owner_password = _read_owner_password(read_password)
    values = {
        "postgresAdministratorPassword": secrets.token_urlsafe(32),
        "credentialEncryptionKey": Fernet.generate_key().decode("ascii"),
        "apimSubscriptionKey": secrets.token_hex(32),
        "apimProbeSubscriptionKey": secrets.token_hex(32),
        "bootstrapOwnerPasswordHash": hash_password(owner_password),
        "observerAdapterSharedKey": secrets.token_urlsafe(32),
    }
    state_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor = os.open(state_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        json.dump({"version": 1, "parameters": values}, handle, indent=2)
        handle.write("\n")
    print(f"Created secret state: {state_path}")
    return SecretMaterial(values, owner_password if require_owner_password else None)


def deployment_parameters(
    inputs: DeploymentInputs,
    secrets_: SecretMaterial,
    *,
    observer: Mapping[str, str] | None = None,
    existing_core: ExistingCore | None = None,
    resume_existing_environment: bool = False,
) -> JsonObject:
    values = dict(inputs.parameters)
    initialize_directory = values.get("directoryEmptyInitializationAllowed", False)
    if not isinstance(initialize_directory, bool):
        raise DeploymentError("directoryEmptyInitializationAllowed must be a boolean")
    if initialize_directory:
        if resume_existing_environment:
            raise DeploymentError("Existing installations require a reviewed directory upgrade")
        values["directoryExpectedCoreDigest"] = core_runtime_digest()
    for name in OBSERVER_ORCHESTRATOR_PARAMETERS:
        values.pop(name, None)
    if existing_core is not None and not resume_existing_environment:
        isolated_apim_defaults = {
            "apimApiId": f"{inputs.resource_prefix}-llm",
            "gatewayApiRelativePath": f"{inputs.resource_prefix}/llm",
            "apimProductId": f"{inputs.resource_prefix}-ai-consumers",
            "apimDashboardSubscriptionId": f"{inputs.resource_prefix}-dashboard",
            "apimProbeSubscriptionId": f"{inputs.resource_prefix}-publisher-probe",
            "apimAppInsightsLoggerId": f"{inputs.resource_prefix}-appinsights",
            "apimEventHubLoggerId": f"{inputs.resource_prefix}-eventhub",
            "apimDiagnosticSettingName": f"{inputs.resource_prefix}-gateway-logs",
            "observerAdapterKeyNamedValueName": f"{inputs.resource_prefix}-observer-key",
        }
        for name, default in isolated_apim_defaults.items():
            if not str(values.get(name) or "").strip():
                values[name] = default
    values.update({name: secrets_.values[name] for name in SECRET_PARAMETER_NAMES})
    values.update(
        bootstrapOwnerEmail=inputs.owner_email,
        provisionControlPlane=True,
        gatewayApplicationKeyManagementEnabled=True,
        controlPlaneEnabled=observer is not None,
        gatewayReleaseWorkerEnabled=observer is not None,
        provisionApimService=existing_core is None,
        provisionPostgres=not resume_existing_environment,
        deployApimBootstrap=not resume_existing_environment,
        existingApimName=existing_core.apim_name if existing_core else "",
        existingApimResourceGroupName=(
            existing_core.apim_resource_group_name if existing_core else ""
        ),
        existingApimPrincipalId=(existing_core.apim_principal_id if existing_core else ""),
        existingApimGatewayUrl=existing_core.apim_gateway_url if existing_core else "",
    )
    if observer is None:
        values["apimUsageObserver"] = {
            "mode": "disabled",
            "url": "",
            "keyNamedValue": "",
            "legacyFoundryUpstreamHost": "",
            "legacyFoundryUpstreamBasePath": "",
            "legacyDatabricksUpstreamHost": "",
            "legacyDatabricksUpstreamBasePath": "",
        }
    else:
        values["apimUsageObserver"] = {
            "mode": "enabled",
            "url": observer["webAppUrl"],
            "keyNamedValue": observer["adapterKeyNamedValueName"],
            "legacyFoundryUpstreamHost": "unused.invalid",
            "legacyFoundryUpstreamBasePath": "/",
            "legacyDatabricksUpstreamHost": "unused.invalid",
            "legacyDatabricksUpstreamBasePath": "/",
        }
    return _arm_parameter_document(values)


def _arm_parameter_document(values: Mapping[str, Any]) -> JsonObject:
    return {
        "$schema": (
            "https://schema.management.azure.com/schemas/2019-04-01/deploymentParameters.json#"
        ),
        "contentVersion": "1.0.0.0",
        "parameters": {name: {"value": value} for name, value in values.items()},
    }


@contextmanager
def temporary_parameter_file(document: Mapping[str, Any], directory: Path) -> Iterator[Path]:
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor, raw_path = tempfile.mkstemp(prefix="parameters-", suffix=".json", dir=directory)
    path = Path(raw_path)
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(document, handle)
            handle.write("\n")
        yield path
    finally:
        path.unlink(missing_ok=True)


def require_prerequisites(runner: CommandRunner, subscription: str) -> None:
    missing = [name for name in ("az", "git", "uv", "npm") if shutil.which(name) is None]
    if missing:
        raise DeploymentError("Missing required tools: " + ", ".join(missing))
    runner.run_json(["az", "account", "show", "--subscription", subscription, "--output", "json"])
    runner.run(["az", "bicep", "version"], capture=True)


def validate_flex_consumption_capabilities(runner: CommandRunner, inputs: DeploymentInputs) -> None:
    provider = runner.run(
        [
            "az",
            "provider",
            "show",
            "--subscription",
            inputs.subscription,
            "--namespace",
            "Microsoft.App",
            "--query",
            "registrationState",
            "--output",
            "tsv",
        ],
        capture=True,
    )
    if provider.stdout.strip() != "Registered":
        raise DeploymentError(
            "Microsoft.App must be registered before deploying Flex Consumption apps"
        )
    locations = runner.run(
        [
            "az",
            "functionapp",
            "list-flexconsumption-locations",
            "--subscription",
            inputs.subscription,
            "--query",
            "[].name",
            "--output",
            "tsv",
        ],
        capture=True,
    )
    available = {location.strip().lower() for location in locations.stdout.splitlines()}
    if inputs.location.lower() not in available:
        raise DeploymentError(
            f"Flex Consumption is unavailable in {inputs.location} for this subscription"
        )


def validate_postgres_capabilities(runner: CommandRunner, inputs: DeploymentInputs) -> None:
    if inputs.parameters.get("provisionPostgres", True) is False:
        return
    capabilities = runner.run_json(
        [
            "az",
            "postgres",
            "flexible-server",
            "list-skus",
            "--subscription",
            inputs.subscription,
            "--location",
            inputs.postgres_location,
            "--query",
            (
                "[0].{reason:reason,versions:supportedServerVersions[].name,"
                "editions:supportedServerEditions[].{name:name,"
                "skus:supportedServerSkus[].{name:name,zones:supportedZones}}}"
            ),
            "--output",
            "json",
        ]
    )
    versions = capabilities.get("versions")
    if not isinstance(versions, list) or POSTGRES_VERSION not in versions:
        reason = capabilities.get("reason")
        detail = f": {reason}" if isinstance(reason, str) and reason else ""
        raise DeploymentError(
            f"PostgreSQL {POSTGRES_VERSION} is unavailable in {inputs.postgres_location}{detail}"
        )

    combination_supported = False
    editions = capabilities.get("editions")
    if isinstance(editions, list):
        for edition in editions:
            if not isinstance(edition, dict) or edition.get("name") != inputs.postgres_tier:
                continue
            skus = edition.get("skus")
            if not isinstance(skus, list):
                continue
            for sku in skus:
                if not isinstance(sku, dict) or sku.get("name") != inputs.postgres_sku_name:
                    continue
                zones = sku.get("zones")
                combination_supported = (
                    isinstance(zones, list) and POSTGRES_AVAILABILITY_ZONE in zones
                )
                if combination_supported:
                    break
    if not combination_supported:
        raise DeploymentError(
            f"PostgreSQL {inputs.postgres_tier}/{inputs.postgres_sku_name} in zone "
            f"{POSTGRES_AVAILABILITY_ZONE} is unavailable in {inputs.postgres_location}"
        )


def _deployment_command(
    action: str,
    inputs: DeploymentInputs,
    template: Path,
    parameter_file: Path,
    deployment_name: str,
) -> list[str]:
    command = [
        "az",
        "deployment",
        "sub",
        action,
        "--subscription",
        inputs.subscription,
        "--name",
        deployment_name,
        "--location",
        inputs.location,
        "--template-file",
        str(template),
        "--parameters",
        f"@{parameter_file}",
        "--output",
        "json",
    ]
    if action == "what-if":
        command.extend(["--no-pretty-print", "--result-format", "FullResourcePayloads"])
    return command


def _resource_group_deployment_command(
    action: str,
    inputs: DeploymentInputs,
    template: Path,
    parameter_file: Path,
    deployment_name: str,
) -> list[str]:
    command = [
        "az",
        "deployment",
        "group",
        action,
        "--subscription",
        inputs.subscription,
        "--resource-group",
        inputs.resource_group_name,
        "--name",
        deployment_name,
        "--template-file",
        str(template),
        "--parameters",
        f"@{parameter_file}",
        "--output",
        "json",
    ]
    if action == "what-if":
        command.extend(["--no-pretty-print", "--result-format", "FullResourcePayloads"])
    return command


def _what_if_counts(result: Mapping[str, Any]) -> Counter[str]:
    changes = result.get("changes")
    if not isinstance(changes, list):
        properties = result.get("properties")
        changes = properties.get("changes", []) if isinstance(properties, dict) else []
    if not isinstance(changes, list):
        raise DeploymentError("Azure what-if returned an invalid changes value")
    counts = Counter(
        str(change.get("changeType", "Unknown")) for change in changes if isinstance(change, dict)
    )
    print("What-if: " + ", ".join(f"{name}={count}" for name, count in sorted(counts.items())))
    # Reviewers need the actual creates, role assignments and network changes, not counts.
    for change_type, resource_id in sorted(
        (str(change.get("changeType", "Unknown")), str(change.get("resourceId", "")))
        for change in changes
        if isinstance(change, dict) and change.get("changeType") not in {"NoChange", "Ignore"}
    ):
        print(f"  {change_type} {resource_id}")
    if counts["Delete"]:
        raise DeploymentError("What-if contains Delete changes; deployment stopped")
    return counts


def what_if(
    runner: CommandRunner,
    inputs: DeploymentInputs,
    template: Path,
    parameters: Mapping[str, Any],
    deployment_name: str,
) -> Counter[str]:
    with temporary_parameter_file(parameters, inputs.state_path.parent) as parameter_file:
        result = runner.run_json(
            _deployment_command("what-if", inputs, template, parameter_file, deployment_name)
        )
    return _what_if_counts(result)


def what_if_resource_group(
    runner: CommandRunner,
    inputs: DeploymentInputs,
    template: Path,
    parameters: Mapping[str, Any],
    deployment_name: str,
) -> Counter[str]:
    with temporary_parameter_file(parameters, inputs.state_path.parent) as parameter_file:
        result = runner.run_json(
            _resource_group_deployment_command(
                "what-if", inputs, template, parameter_file, deployment_name
            )
        )
    return _what_if_counts(result)


def deploy_template(
    runner: CommandRunner,
    inputs: DeploymentInputs,
    template: Path,
    parameters: Mapping[str, Any],
    deployment_name: str,
) -> JsonObject:
    with temporary_parameter_file(parameters, inputs.state_path.parent) as parameter_file:
        return runner.run_json(
            _deployment_command("create", inputs, template, parameter_file, deployment_name)
        )


def deploy_resource_group_template(
    runner: CommandRunner,
    inputs: DeploymentInputs,
    template: Path,
    parameters: Mapping[str, Any],
    deployment_name: str,
) -> JsonObject:
    with temporary_parameter_file(parameters, inputs.state_path.parent) as parameter_file:
        return runner.run_json(
            _resource_group_deployment_command(
                "create", inputs, template, parameter_file, deployment_name
            )
        )


def deployment_outputs(result: Mapping[str, Any]) -> dict[str, Any]:
    properties = result.get("properties")
    raw_outputs = properties.get("outputs") if isinstance(properties, dict) else None
    if not isinstance(raw_outputs, dict):
        raise DeploymentError("Azure deployment returned no outputs")
    outputs: dict[str, Any] = {}
    for name, entry in raw_outputs.items():
        if isinstance(entry, dict) and "value" in entry:
            outputs[str(name)] = entry["value"]
    return outputs


def source_version(runner: CommandRunner) -> str:
    result = runner.run(
        ["git", "rev-parse", "--short=12", "HEAD"],
        cwd=REPOSITORY_ROOT,
        capture=True,
    )
    return result.stdout.strip()


def observer_source_version(runner: CommandRunner) -> str:
    result = runner.run(
        ["git", "rev-parse", "HEAD:infra/envoy-cache-adapter",
         *(f"HEAD:{path}" for path in OBSERVER_SHARED_PATHS)],
        cwd=REPOSITORY_ROOT,
        capture=True,
    )
    return hashlib.sha256(result.stdout.strip().encode()).hexdigest()[:12]


@contextmanager
def observer_build_context(root: Path = REPOSITORY_ROOT) -> Iterator[Path]:
    with tempfile.TemporaryDirectory(prefix="turnstile-observer-build-") as temporary:
        context = Path(temporary)
        sources = {
            **{name: root / "infra/envoy-cache-adapter" / name for name in OBSERVER_RUNTIME_FILES},
            **{name: root / name for name in OBSERVER_SHARED_PATHS},
        }
        for relative, source in sources.items():
            if not source.is_file() or source.is_symlink():
                raise DeploymentError("Observer build requires regular allowlisted source files")
            destination = context / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, destination)
        yield context


def deterministic_zip(source: Path, destination: Path) -> None:
    with zipfile.ZipFile(
        destination, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9
    ) as archive:
        for path in sorted(item for item in source.rglob("*") if item.is_file()):
            relative = path.relative_to(source).as_posix()
            info = zipfile.ZipInfo(relative, FIXED_ZIP_TIMESTAMP)
            info.compress_type = zipfile.ZIP_DEFLATED
            source_mode = path.stat().st_mode
            archive_permissions = 0o755 if source_mode & 0o111 else 0o644
            info.create_system = 3
            info.external_attr = (stat.S_IFREG | archive_permissions) << 16
            archive.writestr(info, path.read_bytes(), compress_type=zipfile.ZIP_DEFLATED)


def linux_dependency_command(staged: Path) -> list[str]:
    target = staged / ".python_packages" / "lib" / "site-packages"
    target.mkdir(parents=True)
    return [
        "uv",
        "pip",
        "install",
        "--python-platform",
        "x86_64-manylinux_2_28",
        "--python-version",
        "3.11",
        "--target",
        str(target),
        "--requirements",
        str(staged / "requirements.txt"),
        "--constraint",
        str(staged / "constraints.txt"),
    ]


def pip_linux_dependency_command(staged: Path, python: str | Sequence[str]) -> list[str]:
    target = staged / ".python_packages" / "lib" / "site-packages"
    target.mkdir(parents=True, exist_ok=True)
    return [
        *([python, "-I", "-m", "pip"] if isinstance(python, str) else python),
        "install",
        "--disable-pip-version-check",
        "--no-compile",
        "--only-binary=:all:",
        "--platform",
        "manylinux_2_28_x86_64",
        "--platform",
        "manylinux_2_17_x86_64",
        "--platform",
        "manylinux2014_x86_64",
        "--implementation",
        "cp",
        "--python-version",
        "3.11",
        "--target",
        str(target),
        "--requirement",
        str(staged / "requirements.txt"),
        "--constraint",
        str(staged / "constraints.txt"),
    ]


def validate_packaged_dependencies(staged: Path) -> None:
    lock_bytes = (REPOSITORY_ROOT / "uv.lock").read_bytes()
    lock = tomllib.loads(lock_bytes.decode("utf-8"))
    allowed: dict[str, set[str]] = {}
    for package in lock["package"]:
        name = re.sub(r"[-_.]+", "-", package["name"]).lower()
        allowed.setdefault(name, set()).add(package["version"])
    installed: dict[str, str] = {}
    target = staged / ".python_packages" / "lib" / "site-packages"
    for distribution in distributions(path=[str(target)]):
        name = re.sub(r"[-_.]+", "-", distribution.metadata["Name"] or "").lower()
        version = distribution.version
        if name in installed or version not in allowed.get(name, set()):
            raise DeploymentError(f"Packaged dependency does not match uv.lock: {name}=={version}")
        installed[name] = version
    if not installed:
        raise DeploymentError("The deployment package contains no installed dependencies")
    (staged / "dependency-manifest.json").write_text(
        json.dumps(
            {
                "lock_sha256": hashlib.sha256(lock_bytes).hexdigest(),
                "packages": dict(sorted(installed.items())),
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )


def _install_linux_dependencies(runner: CommandRunner, staged: Path) -> None:
    runner.run(
        [
            "uv",
            "export",
            "--locked",
            "--no-dev",
            "--no-emit-project",
            "--no-hashes",
            "--format",
            "requirements-txt",
            "--output-file",
            str(staged / "constraints.txt"),
        ],
        cwd=REPOSITORY_ROOT,
        capture=True,
    )
    try:
        runner.run(linux_dependency_command(staged), cwd=REPOSITORY_ROOT)
    except subprocess.CalledProcessError:
        build_python = os.environ.get("TURNSTILE_BUILD_PYTHON") or sys.executable
        print("uv dependency installation failed; retrying with pip.")
        runner.run(
            [build_python, "-I", "-m", "ensurepip", "--upgrade"],
            cwd=REPOSITORY_ROOT,
        )
        runner.run(
            pip_linux_dependency_command(staged, build_python),
            cwd=REPOSITORY_ROOT,
        )
    validate_packaged_dependencies(staged)


def build_packages(
    runner: CommandRunner,
    inputs: DeploymentInputs,
    version: str,
) -> dict[str, Path]:
    environment = dict(os.environ)
    environment["VITE_ENTRA_CLIENT_ID"] = str(inputs.parameters.get("entraClientId") or "")
    runner.run(["npm", "--prefix", "frontend", "ci"], cwd=REPOSITORY_ROOT)
    runner.run(
        ["npm", "--prefix", "frontend", "run", "build"],
        cwd=REPOSITORY_ROOT,
        env=environment,
    )
    build_root = inputs.state_path.parent / "build" / version
    if build_root.exists():
        shutil.rmtree(build_root)
    build_root.mkdir(parents=True)
    packages: dict[str, Path] = {}
    for target in ("api", "telemetry", "control-plane"):
        staged = build_root / target
        stage_deployment(target, staged)
        _install_linux_dependencies(runner, staged)
        archive = build_root / f"{target}.zip"
        deterministic_zip(staged, archive)
        packages[target] = archive
    return packages


def _management_access_token(runner: CommandRunner, inputs: DeploymentInputs) -> str:
    token_result = runner.run_json(
        [
            "az",
            "account",
            "get-access-token",
            "--subscription",
            inputs.subscription,
            "--resource",
            "https://management.azure.com/",
            "--query",
            "{accessToken:accessToken}",
            "--output",
            "json",
        ]
    )
    return _output_string(token_result, "accessToken")


def deploy_webapp_package(
    runner: CommandRunner,
    inputs: DeploymentInputs,
    app_name: str,
    package: Path,
) -> None:
    access_token = _management_access_token(runner, inputs)
    publish_url = (
        f"https://{app_name}.scm.azurewebsites.net/api/publish?type=zip&clean=true&restart=true"
    )
    try:
        payload = package.read_bytes()
        request = urllib.request.Request(
            publish_url,
            data=payload,
            headers={
                "Authorization": f"Bearer {access_token}",
                "Content-Type": "application/zip",
            },
            method="POST",
        )
        print(f"$ POST {publish_url} (Microsoft Entra authentication)")
        _open_without_proxy(request, 1800)
    except (OSError, urllib.error.URLError) as error:
        raise DeploymentError(
            f"Microsoft Entra package deployment failed for {app_name}: {error}"
        ) from error


def deploy_packages(
    runner: CommandRunner,
    inputs: DeploymentInputs,
    outputs: Mapping[str, Any],
    packages: Mapping[str, Path],
    *,
    defer_api_health: bool = False,
) -> None:
    resource_group = _output_string(outputs, "resourceGroupName")
    api_name = _output_string(outputs, "apiName")
    published_after = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime())
    deploy_webapp_package(runner, inputs, api_name, packages["api"])
    if not defer_api_health:
        wait_for_health(
            _output_string(outputs, "apiUrl"),
            timeout_seconds=1800,
            startup_failure=_startup_failure_probe(runner, inputs, api_name, published_after),
        )
    for output_name, package_name in (
        ("telemetryFunctionName", "telemetry"),
        ("controlPlaneFunctionName", "control-plane"),
    ):
        function_name = _output_string(outputs, output_name)
        deploy_function_package(
            runner,
            inputs,
            resource_group,
            function_name,
            packages[package_name],
        )


def deploy_function_package(
    runner: CommandRunner,
    inputs: DeploymentInputs,
    resource_group: str,
    function_name: str,
    package: Path,
) -> None:
    for attempt in range(1, 4):
        try:
            deploy_webapp_package(runner, inputs, function_name, package)
            return
        except DeploymentError:
            if attempt == 3:
                raise
            print(
                f"Function package deployment failed for {function_name}; "
                f"restarting before retry {attempt + 1}/3."
            )
            runner.run(
                [
                    "az",
                    "functionapp",
                    "restart",
                    "--subscription",
                    inputs.subscription,
                    "--resource-group",
                    resource_group,
                    "--name",
                    function_name,
                ]
            )
            time.sleep(15)


def restart_runtime_apps(
    runner: CommandRunner,
    inputs: DeploymentInputs,
    outputs: Mapping[str, Any],
) -> None:
    resource_group = _output_string(outputs, "resourceGroupName")
    api_name = _output_string(outputs, "apiName")
    api_url = _output_string(outputs, "apiUrl")
    try:
        replaced = _api_instance(api_url, 15)
    except (OSError, urllib.error.URLError):
        replaced = None
    for action in ("stop", "start"):
        runner.run(
            [
                "az",
                "webapp",
                action,
                "--subscription",
                inputs.subscription,
                "--resource-group",
                resource_group,
                "--name",
                api_name,
            ]
        )
    runner.run(
        [
            "az",
            "functionapp",
            "restart",
            "--subscription",
            inputs.subscription,
            "--resource-group",
            resource_group,
            "--name",
            _output_string(outputs, "controlPlaneFunctionName"),
        ]
    )
    wait_for_restarted_api(api_url, replaced)


def _output_string(outputs: Mapping[str, Any], name: str) -> str:
    value = outputs.get(name)
    if not isinstance(value, str) or not value:
        raise DeploymentError(f"Deployment output {name} is missing")
    return value


def observer_names(inputs: DeploymentInputs) -> tuple[str, str]:
    digest = hashlib.sha256(
        f"{inputs.subscription}:{inputs.resource_group_name}".encode()
    ).hexdigest()[:12]
    compact_prefix = re.sub(r"[^a-z0-9]", "", inputs.resource_prefix.lower())
    return f"cr{compact_prefix}{digest}"[:50], f"obs-{compact_prefix}-{digest}"[:60]


def observer_plan_name(inputs: DeploymentInputs) -> str:
    digest = hashlib.sha256(
        f"{inputs.subscription}:{inputs.resource_group_name}".encode()
    ).hexdigest()[:12]
    return f"plan-obs-{digest}"


def observer_parameters(
    inputs: DeploymentInputs,
    platform_outputs: Mapping[str, Any],
    secrets_: SecretMaterial,
    version: str,
    existing_observer: Mapping[str, Any] | None = None,
) -> JsonObject:
    if existing_observer is None:
        acr_name, web_app_name = observer_names(inputs)
    else:
        acr_name = _output_string(existing_observer, "acrName")
        web_app_name = _output_string(existing_observer, "webAppName")
    apim_resource_group_name = platform_outputs.get("apimResourceGroupName")
    if not isinstance(apim_resource_group_name, str) or not apim_resource_group_name:
        apim_resource_group_name = _output_string(platform_outputs, "resourceGroupName")
    if existing_observer is None:
        acr_resource_group_name = _output_string(platform_outputs, "resourceGroupName")
    elif "acrResourceGroupName" in existing_observer:
        acr_resource_group_name = _output_string(existing_observer, "acrResourceGroupName")
    else:
        acr_resource_group_name = apim_resource_group_name
    adapter_key_named_value_name = platform_outputs.get("observerAdapterKeyNamedValueName")
    if not isinstance(adapter_key_named_value_name, str) or not adapter_key_named_value_name:
        adapter_key_named_value_name = "turnstile-envoy-adapter-key"
    return _arm_parameter_document(
        {
            "resourceGroupName": _output_string(platform_outputs, "resourceGroupName"),
            "apimResourceGroupName": apim_resource_group_name,
            "location": inputs.location,
            "appServicePlanName": observer_plan_name(inputs),
            "appServicePlanSkuName": inputs.observer_plan_sku_name,
            "appServicePlanWorkerCount": inputs.observer_plan_worker_count,
            "webAppName": web_app_name,
            "acrName": acr_name,
            "acrResourceGroupName": acr_resource_group_name,
            "provisionAcr": existing_observer is None,
            "imageTag": version,
            "eventHubNamespaceName": _output_string(platform_outputs, "eventHubNamespaceName"),
            "eventHubName": "token-usage",
            "apimName": _output_string(platform_outputs, "apimName"),
            "adapterKeyNamedValueName": adapter_key_named_value_name,
            "publisherPrincipalId": platform_outputs.get("controlPlanePrincipalId", ""),
            "adapterSharedKey": secrets_.values["observerAdapterSharedKey"],
        }
    )


def deployment_budget_delegation(
    runner: CommandRunner, inputs: DeploymentInputs, outputs: Mapping[str, Any],
) -> BudgetDelegationTrust:
    scope = (
        f"/subscriptions/{inputs.subscription}/resourceGroups/{inputs.resource_group_name}"
        f"/providers/Microsoft.Web/sites/{_output_string(outputs, 'apiName')}"
    )
    identity = runner.run_json([
        "az", "rest", "--subscription", inputs.subscription, "--method", "GET", "--url",
        "https://management.azure.com" + scope
        + "/providers/Microsoft.ManagedIdentity/identities/default?api-version=2024-11-30",
    ])["properties"]
    trust = BudgetDelegationTrust(
        tenant_id=identity["tenantId"], audience="https://management.azure.com/",
        client_ids=(identity["clientId"],), object_ids=(identity["principalId"],),
    )
    if str(trust.object_ids[0]) != _output_string(outputs, "apiPrincipalId"):
        raise DeploymentError("Budget delegation API identity differs from deployment outputs")
    return trust


def publisher_queue_upgrade_parameters(
    runner: CommandRunner, inputs: DeploymentInputs, outputs: Mapping[str, Any],
) -> JsonObject:
    settings = current_app_settings(
        runner, inputs, _output_string(outputs, "controlPlaneFunctionName"),
    )
    account = _output_string(settings, "AzureWebJobsStorage__accountName")
    if not re.fullmatch(r"[a-z0-9]{3,24}", account):
        raise DeploymentError("Control Plane storage account name is invalid")
    principal_id = _output_string(outputs, "apiPrincipalId")
    try:
        principal_id = str(UUID(principal_id))
    except ValueError as error:
        raise DeploymentError("API managed identity principal ID is invalid") from error
    return _arm_parameter_document({
        "storageAccountName": account, "apiPrincipalId": principal_id,
    })


def publisher_delivery_settings(
    runner: CommandRunner, inputs: DeploymentInputs, outputs: Mapping[str, Any],
    fixed_descriptor: Mapping[str, Any] | None,
) -> dict[str, str]:
    name = _output_string(outputs, "controlPlaneFunctionName")
    queue_origin = _output_string(outputs, "publisherQueueOrigin")
    keys = runner.run_json([
        "az", "functionapp", "function", "keys", "list", "--subscription", inputs.subscription,
        "--resource-group", _output_string(outputs, "resourceGroupName"), "--name", name,
        "--function-name", "prepare_model_availability", "--output", "json",
    ])
    key = keys.get("default")
    if not isinstance(key, str) or not key:
        raise DeploymentError("Publisher availability Function credential is unavailable")
    settings = {
        "PUBLISHER_QUEUE_ORIGIN": queue_origin,
        "PUBLISHER_API_ORIGIN": f"https://{name}.azurewebsites.net",
        "PUBLISHER_AVAILABILITY_KEY": key,
    }
    if fixed_descriptor is not None:
        settings["PUBLISHER_BOOTSTRAP_TARGET_ID"] = str(
            fixed_descriptor["registration"]["gateway_profile_id"],
        )
    return settings


def runtime_release_parameters(
    secrets_: SecretMaterial,
    platform_outputs: Mapping[str, Any],
    observer_outputs: Mapping[str, Any],
    current_api_settings: Mapping[str, str],
    current_control_plane_settings: Mapping[str, str],
    fixed_descriptor: Mapping[str, Any] | None = None,
    current_telemetry_settings: Mapping[str, str] | None = None,
    delegation: BudgetDelegationTrust | None = None,
) -> JsonObject:
    api_settings = dict(current_api_settings)
    control_plane_settings = dict(current_control_plane_settings)
    client_origin = api_settings.get("CLIENT_PLATFORM_ORIGIN", "").rstrip("/")
    personal_client_enabled = TypeAdapter(bool).validate_python(
        api_settings.get("CLIENT_USER_ENABLED", "false"),
    )
    client_gateway_enabled = TypeAdapter(bool).validate_python(api_settings.get(
        "CLIENT_GATEWAY_ENABLED",
        personal_client_enabled and api_settings.get("DIRECTORY_SOURCE") == "database"
        and bool(client_origin),
    ))
    client_jwt_only_enabled = TypeAdapter(bool).validate_python(
        api_settings.get("CLIENT_GATEWAY_JWT_ONLY_ENABLED", "false"),
    )
    for current in (api_settings, control_plane_settings):
        current.update({
            "CLIENT_GATEWAY_ENABLED": str(client_gateway_enabled).lower(),
            "CLIENT_GATEWAY_JWT_ONLY_ENABLED": str(client_jwt_only_enabled).lower(),
            "CLIENT_GATEWAY_ISSUER": client_origin if client_gateway_enabled else "",
        })
    fixed_parameters: JsonObject = {}
    if delegation is not None:
        target = str(fixed_descriptor["registration"]["gateway_profile_id"]) if (
            fixed_descriptor is not None
        ) else api_settings.get("APIM_GATEWAY_PROFILE_ID", str(DEFAULT_SEEDED_APIM_GATEWAY_ID))
        origin = urlsplit(_output_string(platform_outputs, "gatewayApiPath"))
        configuration = BudgetDelegationTarget(
            audience=delegation.audience,
            allowed_origins=(HttpUrl(f"{origin.scheme}://{origin.netloc}"),),
        )
        targets = json.loads(api_settings.get("BUDGET_DELEGATION_TARGETS", "{}"))
        targets[target] = configuration.model_dump(mode="json")
        api_settings["BUDGET_DELEGATION_TARGETS"] = json.dumps(targets)
        for current in (api_settings, control_plane_settings):
            selected = json.loads(current.get("BUDGET_EXECUTION_TARGET_IDS", "[]"))
            if target not in selected:
                selected.append(target)
            trust = json.loads(current.get("BUDGET_DELEGATION_TRUST", "{}"))
            trust[target] = delegation.model_dump(mode="json")
            current["BUDGET_EXECUTION_TARGET_IDS"] = json.dumps(selected)
            current["BUDGET_DELEGATION_TRUST"] = json.dumps(trust)
    if fixed_descriptor is not None or any(
        values.get("DIRECTORY_SOURCE") == "database"
        for values in (api_settings, control_plane_settings)
    ):
        telemetry_settings = dict(current_telemetry_settings or {})
        directory_runtime = {
            "api": api_settings, "control-plane": control_plane_settings,
            "telemetry": telemetry_settings,
        }
        if any(values.get("DIRECTORY_SOURCE") == "database"
               for values in directory_runtime.values()):
            validate_directory_runtime_release(
                directory_runtime,
                expected_core_digest=api_settings.get("DIRECTORY_EXPECTED_CORE_DIGEST", ""),
            )
            for values in directory_runtime.values():
                values["DIRECTORY_EXPECTED_CORE_DIGEST"] = core_runtime_digest()
        if fixed_descriptor is not None:
            api_settings.update({
                "APIM_PROBE_SUBSCRIPTION_KEY": secrets_.values["apimProbeSubscriptionKey"],
                "APIM_PROBE_SUBSCRIPTION_ID": str(
                    fixed_descriptor["registration"]["probe_subscription_id"]
                ),
                "BUDGET_EXECUTION_ENABLED": "true",
                "BUDGET_SETTLEMENT_ENABLED": "true",
            })
            control_plane_settings.update({
                "BUDGET_EXECUTION_ENABLED": "true",
                "TURNSTILE_FIXED_BOOTSTRAP_DESCRIPTOR": json.dumps(fixed_descriptor),
            })
            telemetry_settings.update({
                "BUDGET_EXECUTION_ENABLED": "true",
                "BUDGET_SETTLEMENT_ENABLED": "true",
            })
        validate_directory_runtime_release({
            "api": api_settings, "control-plane": control_plane_settings,
            "telemetry": telemetry_settings,
        })
        fixed_parameters = {
            "telemetryFunctionName": _output_string(platform_outputs, "telemetryFunctionName"),
            "currentTelemetrySettings": telemetry_settings,
        }
    return _arm_parameter_document(
        {
            "apiName": _output_string(platform_outputs, "apiName"),
            "controlPlaneFunctionName": _output_string(
                platform_outputs, "controlPlaneFunctionName"
            ),
            "apimGatewayUrl": _output_string(platform_outputs, "gatewayApiPath"),
            "apimSubscriptionKey": secrets_.values["apimSubscriptionKey"],
            "usageObserverUrl": _output_string(observer_outputs, "webAppUrl"),
            "usageObserverKeyNamedValue": _output_string(
                observer_outputs, "adapterKeyNamedValueName"
            ),
            "publicationWorkerEnabled": True,
            "releaseWorkerEnabled": True,
            "currentApiSettings": api_settings,
            "currentControlPlaneSettings": control_plane_settings,
            **fixed_parameters,
        }
    )


def current_app_settings(
    runner: CommandRunner,
    inputs: DeploymentInputs,
    app_name: str,
) -> dict[str, str]:
    resource_id = (
        f"/subscriptions/{inputs.subscription}/resourceGroups/{inputs.resource_group_name}"
        f"/providers/Microsoft.Web/sites/{app_name}/config/appsettings/list"
    )
    result = runner.run_json(
        [
            "az",
            "rest",
            "--method",
            "post",
            "--url",
            f"https://management.azure.com{resource_id}?api-version=2024-11-01",
            "--subscription",
            inputs.subscription,
            "--output",
            "json",
        ]
    )
    properties = result.get("properties")
    if not isinstance(properties, dict) or any(
        not isinstance(name, str) or not isinstance(value, str)
        for name, value in properties.items()
    ):
        raise DeploymentError(f"App Service returned invalid settings for {app_name}")
    return dict(properties)


def build_and_start_observer(
    runner: CommandRunner,
    inputs: DeploymentInputs,
    observer_outputs: Mapping[str, Any],
    version: str,
) -> None:
    acr_name = _output_string(observer_outputs, "acrName")
    image = _output_string(observer_outputs, "image")
    image_repository_and_tag = image.split("/", maxsplit=1)[1]
    try:
        runner.run(
            [
                "az",
                "acr",
                "repository",
                "show",
                "--subscription",
                inputs.subscription,
                "--name",
                acr_name,
                "--image",
                image_repository_and_tag,
                "--output",
                "none",
            ],
            capture=True,
        )
    except subprocess.CalledProcessError:
        pass
    else:
        print(f"Observer image already exists: {image_repository_and_tag} ({version})")
        return
    with observer_build_context() as context:
        runner.run(
            [
                "az", "acr", "build", "--subscription", inputs.subscription,
                "--registry", acr_name, "--image", image_repository_and_tag,
                "--file", "Dockerfile", ".",
            ],
            cwd=context,
        )
    web_app_name = _output_string(observer_outputs, "webAppName")
    runner.run(
        [
            "az",
            "webapp",
            "restart",
            "--subscription",
            inputs.subscription,
            "--resource-group",
            inputs.resource_group_name,
            "--name",
            web_app_name,
        ]
    )
    print(f"Observer image ready: {image_repository_and_tag} ({version})")


def _open_without_proxy(request: urllib.request.Request, timeout: float) -> bytes:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(request, timeout=timeout) as response:
        body = response.read()
    if not isinstance(body, bytes):
        raise DeploymentError("HTTP response body was not bytes")
    return body


STARTUP_FAILURE_PROBE_SECONDS = 60
STARTUP_FAILURE_ATTEMPTS = 3
_STARTUP_EXCEPTION = re.compile(r"[A-Za-z_][\w.]*(?:Error|Exception)\w*: .+")
_CONTAINER_EXIT = re.compile(r"Container has finished running with exit code: \d+")
_STARTUP_FAILURE_LOG = re.compile(r"[A-Za-z0-9_.-]+_failure\.log")
_CREDENTIAL_HINT = re.compile(r"://|password|secret|token|key=|sig=", re.IGNORECASE)


def repeated_startup_failure(log: str, published_after: str) -> str | None:
    """Return the startup exception repeated by the latest container exits after publish."""
    exits: list[str | None] = []
    exception: str | None = None
    for line in log.splitlines():
        if "New Cold Start Attempt" in line:
            exception = None
            continue
        stamp, _, entry = line.partition(" ")
        source, _, text = entry.partition(": ")
        text = text.strip()
        if source == "ContainerStream" and _STARTUP_EXCEPTION.fullmatch(text):
            exception = text
        elif source == "ContainerStatus" and _CONTAINER_EXIT.match(text):
            if stamp[:19] >= published_after:
                exits.append(exception)
            exception = None
    recent = exits[-STARTUP_FAILURE_ATTEMPTS:]
    error = recent[0] if len(recent) == STARTUP_FAILURE_ATTEMPTS else None
    if error is None or len(set(recent)) != 1:
        return None
    if _CREDENTIAL_HINT.search(error):
        return "a startup exception that may contain credentials (redacted)"
    return error[:500]


def _startup_failure_probe(
    runner: CommandRunner, inputs: DeploymentInputs, app_name: str, published_after: str,
) -> Callable[[], str | None]:
    logs_url = f"https://{app_name}.scm.azurewebsites.net/api/vfs/LogFiles/StartupLogs/"
    tokens: list[str] = []

    def probe() -> str | None:
        if not tokens:
            tokens.append(_management_access_token(runner, inputs))
        headers = {"Authorization": f"Bearer {tokens[0]}"}
        try:
            listing = json.loads(
                _open_without_proxy(urllib.request.Request(logs_url, headers=headers), 30)
            )
            names = sorted(
                (
                    entry for entry in listing
                    if isinstance(entry, dict)
                    and _STARTUP_FAILURE_LOG.fullmatch(str(entry.get("name", "")))
                ),
                key=lambda entry: str(entry.get("mtime", "")),
            )
            if not names:
                return None
            log = _open_without_proxy(
                urllib.request.Request(logs_url + str(names[-1]["name"]), headers=headers), 30
            ).decode("utf-8", errors="replace")
        except (OSError, urllib.error.URLError, ValueError):
            return None
        return repeated_startup_failure(log, published_after)

    return probe


def wait_for_health(
    api_url: str,
    timeout_seconds: int = 180,
    *,
    expected_asset: str | None = None,
    startup_failure: Callable[[], str | None] | None = None,
) -> str:
    deadline = time.monotonic() + timeout_seconds
    next_probe = time.monotonic() + STARTUP_FAILURE_PROBE_SECONDS
    last_error = "no response"
    stage = "API health"
    while time.monotonic() < deadline:
        try:
            stage = "API health"
            body = _open_without_proxy(
                urllib.request.Request(f"{api_url.rstrip('/')}/health"),
                min(15, deadline - time.monotonic()),
            ).decode("utf-8")
            if expected_asset is not None:
                stage = "Frontend readiness"
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    last_error = "homepage was not checked before the startup deadline"
                    break
                verify_frontend_asset(api_url, expected_asset, timeout_seconds=min(30, remaining))
            return body
        except (OSError, urllib.error.URLError) as error:
            last_error = f"{type(error).__name__}: {error}"
        if startup_failure is not None and time.monotonic() >= next_probe:
            next_probe = time.monotonic() + STARTUP_FAILURE_PROBE_SECONDS
            repeated = startup_failure()
            if repeated is not None:
                raise DeploymentError(
                    f"{stage} check stopped early: the container exited "
                    f"{STARTUP_FAILURE_ATTEMPTS} times during startup with the same error: "
                    f"{repeated}"
                )
        remaining = deadline - time.monotonic()
        if remaining > 0:
            time.sleep(min(3, remaining))
    expected = expected_asset if stage == "Frontend readiness" else "HTTP 200 from /health"
    raise DeploymentError(
        f"{stage} check did not recover within {timeout_seconds}s: "
        f"expected {expected}; actual {last_error}"
    )


def wait_for_observer_health(observer_url: str) -> str:
    return wait_for_health(observer_url, timeout_seconds=1800)


def _api_instance(api_url: str, timeout: float) -> str | None:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(
        urllib.request.Request(f"{api_url.rstrip('/')}/health"), timeout=timeout,
    ) as response:
        return cast(str | None, response.headers.get("X-Turnstile-Instance"))


def wait_for_restarted_api(
    api_url: str, replaced: str | None, timeout_seconds: int = 1800,
) -> None:
    deadline = time.monotonic() + timeout_seconds
    last_error = "no response"
    while (remaining := deadline - time.monotonic()) > 0:
        try:
            instance = _api_instance(api_url, min(15, remaining))
        except (OSError, urllib.error.URLError) as error:
            last_error = f"{type(error).__name__}: {error}"
        else:
            if instance and instance != replaced:
                return
            last_error = (
                "the replaced API instance is still serving" if instance
                else "health response has no instance identity"
            )
        time.sleep(min(3, max(0, deadline - time.monotonic())))
    raise DeploymentError(
        f"API restart did not complete within {timeout_seconds}s: "
        f"expected a new API instance; actual {last_error}"
    )


def verify_owner_login(
    api_url: str, email: str, password: str, timeout_seconds: int = 180
) -> None:
    payload = json.dumps({"email": email, "password": password}).encode()
    deadline = time.monotonic() + timeout_seconds
    last_error = "no response"
    while time.monotonic() < deadline:
        request = urllib.request.Request(
            f"{api_url.rstrip('/')}/api/v1/auth/login",
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            response = json.loads(_open_without_proxy(request, 30))
            if (
                isinstance(response, dict)
                and response.get("email") == email
                and response.get("role") == "owner"
                and response.get("method") == "password"
            ):
                print(f"Initial Owner verified: {email} (role=owner, method=password)")
                return
            last_error = "unexpected identity response"
        except (OSError, urllib.error.URLError, json.JSONDecodeError) as error:
            last_error = str(error)
        time.sleep(3)
    raise DeploymentError(f"Initial Owner password login failed: {last_error}")


def frontend_asset(index_path: Path = REPOSITORY_ROOT / "frontend" / "dist" / "index.html") -> str:
    match = re.search(r"assets/index-[A-Za-z0-9_-]+\.js", index_path.read_text(encoding="utf-8"))
    if match is None:
        raise DeploymentError("Frontend index does not identify its built JavaScript asset")
    return match.group(0)


def verify_frontend_asset(
    api_url: str, expected_asset: str, *, timeout_seconds: float = 30,
) -> None:
    body = _open_without_proxy(
        urllib.request.Request(f"{api_url.rstrip('/')}/"), timeout_seconds,
    ).decode("utf-8")
    if expected_asset not in body:
        actual = re.search(r"assets/index-[A-Za-z0-9_-]+\.js", body)
        raise DeploymentError(
            f"Frontend version check failed: expected {expected_asset}; "
            f"actual {actual.group(0) if actual else 'no hashed frontend entry'}"
        )
    print(f"Frontend asset verified: {expected_asset}")


def verify_function_indexing(
    runner: CommandRunner,
    inputs: DeploymentInputs,
    outputs: Mapping[str, Any],
) -> None:
    resource_group = _output_string(outputs, "resourceGroupName")
    for output_name, expected in EXPECTED_FUNCTIONS.items():
        function_name = _output_string(outputs, output_name)
        result = runner.run(
            [
                "az",
                "functionapp",
                "function",
                "list",
                "--subscription",
                inputs.subscription,
                "--resource-group",
                resource_group,
                "--name",
                function_name,
                "--query",
                "[].name",
                "--output",
                "tsv",
            ],
            capture=True,
        )
        indexed = {name.rsplit("/", maxsplit=1)[-1] for name in result.stdout.splitlines()}
        missing = expected - indexed
        if missing:
            raise DeploymentError(
                f"Function app {function_name} did not index: {', '.join(sorted(missing))}"
            )
        if output_name == "controlPlaneFunctionName" and indexed != expected:
            raise DeploymentError(f"Function app {function_name} has unexpected Publisher triggers")


def verify_telemetry_function_health(outputs: Mapping[str, Any]) -> None:
    function_name = _output_string(outputs, "telemetryFunctionName")
    health_url = f"https://{function_name}.azurewebsites.net/api"
    wait_for_health(health_url, timeout_seconds=1800)
    print(f"Telemetry Function host verified: {function_name}")


def _confirm_deployment(assume_yes: bool) -> None:
    if assume_yes:
        return
    if input("Type 'deploy' to create or update these resources: ").strip() != "deploy":
        raise DeploymentError("Deployment cancelled")


def _outputs_path(inputs: DeploymentInputs) -> Path:
    return inputs.state_path.with_name(inputs.state_path.stem + ".outputs.json")


def load_saved_outputs(inputs: DeploymentInputs) -> dict[str, Any] | None:
    path = _outputs_path(inputs)
    if not path.exists():
        return None
    try:
        outputs = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise DeploymentError(f"Invalid deployment outputs: {path}") from error
    if not isinstance(outputs, dict):
        raise DeploymentError(f"Deployment outputs must be an object: {path}")
    return outputs


def load_existing_core(inputs: DeploymentInputs) -> ExistingCore | None:
    outputs = load_saved_outputs(inputs)
    return ExistingCore.from_outputs(outputs) if outputs is not None else None


def _write_outputs(inputs: DeploymentInputs, outputs: Mapping[str, Any]) -> None:
    destination = _outputs_path(inputs)
    _write_private_json(destination, outputs)
    print(f"Deployment outputs: {destination}")


def _write_private_json(path: Path, value: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor, temporary = tempfile.mkstemp(prefix="upgrade-", dir=path.parent)
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as output:
            json.dump(value, output, indent=2)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


@contextmanager
def _upgrade_lock(directory: Path) -> Iterator[None]:
    try:
        import fcntl
    except ImportError as error:
        raise DeploymentError("APIM upgrades require a POSIX deployment host") from error
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (directory / ".lock").open("a+") as lock:
        os.chmod(lock.name, 0o600)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise DeploymentError("Another process owns this APIM upgrade") from error
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def _approved_fixed_installation(
    installed: FixedInstallationDescriptor, registration: Mapping[str, Any],
) -> FixedProgramInstallation:
    try:
        initial = FixedProgramInstallation.model_validate_json(
            json.dumps(registration["initial_installation"]),
        )
        original = installation_record(installed, initial.target_identity_sha256)
        if initial != original:
            # A later publication records the upgraded program; its first upgrade starts here.
            first = FixedProgramUpgrade.model_validate_json(json.dumps(
                [*registration["registration_history"], registration["registration"]][0],
            ))
            first.require_previous(first.previous_publication_id, original)
        approved = _registered_program_installation(
            registration["previous_publication_id"], initial, {
                "fixed_route_program_upgrade": registration["registration"],
                "fixed_route_program_upgrade_history": registration["registration_history"],
            },
        )
        if approved.model_dump(mode="json") != registration["current_installation"]:
            raise ValueError("Registered current program differs from its approval chain")
    except (KeyError, TypeError, ValueError) as error:
        raise DeploymentError("Installed fixed program approval chain is invalid") from error
    return cast(FixedProgramInstallation, approved)


def _validate_installed_fixed_program(
    current: GatewaySnapshot, installed: FixedInstallationDescriptor,
    inputs: DeploymentInputs, outputs: Mapping[str, Any],
    delegation: BudgetDelegationTrust | None = None,
    registration: Mapping[str, Any] | None = None,
) -> None:
    approved = (
        _approved_fixed_installation(installed, registration) if registration is not None else None
    )
    if delegation is not None and bind_budget_delegation(
        current.parent_policy, delegation,
        gateway_profile_id=installed.registration.gateway_profile_id,
    ) != current.parent_policy:
        raise DeploymentError("Installed fixed program delegation differs from API identity")
    core = ExistingCore.from_outputs(outputs)
    target = installed.registration
    contracts = fixed_operation_contracts(
        approved.operation_contracts["models"][1] if approved is not None
        else installed.binding.models_path,
        approved.operation_contracts["anthropic-messages"][1] if approved is not None
        else installed.binding.messages_path,
        approved.retired_operations if approved is not None
        else installed.binding.retired_operations,
        decision_enabled=approved.decision_enabled if approved is not None
        else installed.binding.decision_enabled,
    )
    if approved is not None and contracts != approved.operation_contracts:
        raise DeploymentError("Installed fixed program approved operation contract changed")
    if (
        (str(target.subscription_id), target.resource_group.casefold(),
         target.service_name.casefold(), target.api_id)
        != (inputs.subscription, core.apim_resource_group_name.casefold(),
            core.apim_name.casefold(), _output_string(outputs, "apimApiId"))
        or installed.api_name != _output_string(outputs, "controlPlaneFunctionName")
        or target.api_path != current.api_properties.get("path")
        or installed.binding.api_revision != current.revision
        or fixed_policy_digest(current.parent_policy) != (
            approved.parent_policy_sha256 if approved is not None
            else installed.parent_policy_sha256
        )
        or set(current.operations) != set(contracts)
        or set(current.operation_policies) != set(contracts)
    ):
        raise DeploymentError("Installed fixed program identity or parent changed")
    policies: dict[str, str] = {}
    for name, (method, path) in contracts.items():
        operation = current.operations[name]
        policy = current.operation_policies[name]
        if (
            operation.get("method") != method or operation.get("urlTemplate") != path
            or operation.get("templateParameters", []) != [] or policy is None
            or fixed_policy_digest(policy) != (
                approved.operation_policies_sha256[name] if approved is not None
                else installed.operation_policies_sha256[name]
            )
        ):
            raise DeploymentError("Installed fixed program operation changed")
        policies[name] = policy
    if fixed_program_digest(
        current.parent_policy, policies,
        tuple((name, method, path) for name, (method, path) in contracts.items()),
    ) != (approved.program.program_sha256 if approved is not None
          else installed.binding.program_sha256):
        raise DeploymentError("Installed fixed program digest changed")


def gateway_upgrade(
    runner: CommandRunner,
    inputs: DeploymentInputs,
    outputs: Mapping[str, Any],
    action: str,
    *,
    assume_yes: bool = False,
    owner_credentials: Path | None = None,
    fixed_program_source: Path | None = None,
) -> tuple[FixedProgramCutover, str] | None:
    if (
        _output_string(outputs, "resourceGroupName").casefold()
        != inputs.resource_group_name.casefold()
    ):
        raise DeploymentError("Saved deployment outputs belong to a different resource group")
    core = ExistingCore.from_outputs(outputs)
    api_id = _output_string(outputs, "apimApiId")
    resource_id = (
        f"/subscriptions/{inputs.subscription}/resourceGroups/{core.apim_resource_group_name}"
        f"/providers/Microsoft.ApiManagement/service/{core.apim_name}/apis/{api_id}"
    )
    application_ids = tuple(
        f"/subscriptions/{inputs.subscription}/resourceGroups/{inputs.resource_group_name}"
        f"/providers/Microsoft.Web/sites/{_output_string(outputs, name)}"
        for name in ("apiName", "controlPlaneFunctionName")
    )
    template = REPOSITORY_ROOT / "infra/apim-upgrade.bicep"
    parent_path = REPOSITORY_ROOT / "infra/policies/foundry-finops-policy.xml"
    denial_path = REPOSITORY_ROOT / "infra/policies/provider-neutral-images-policy.xml"
    canonical = parent_path.read_text(encoding="utf-8")
    denial = denial_path.read_text(encoding="utf-8")
    bindings = {
        "apiResourceId": resource_id,
        "applications": list(application_ids),
        "templates": {
            str(path.relative_to(REPOSITORY_ROOT)): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in (
                template,
                REPOSITORY_ROOT / "infra/modules/apim-upgrade.bicep",
                parent_path,
                denial_path,
                REPOSITORY_ROOT / "scripts/apim_upgrade.py",
                REPOSITORY_ROOT / "scripts/deploy.py",
            )
        },
    }
    directory = inputs.state_path.with_suffix(".upgrades") / UPGRADE_VERSION
    credentials = runner.run_json(
        [
            "az",
            "account",
            "get-access-token",
            "--subscription",
            inputs.subscription,
            "--resource",
            "https://management.azure.com/",
            "--output",
            "json",
        ]
    )
    token = credentials.pop("accessToken")
    with (
        _upgrade_lock(directory),
        httpx.Client(
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
            timeout=60,
            trust_env=False,
        ) as client,
    ):
        token = ""

        def preview(
            plan: ImageUpgradePlan,
            stage: str,
            revision: str,
            create_revision: bool,
        ) -> tuple[JsonObject, str]:
            parameters = _arm_parameter_document(
                upgrade_parameters(plan, stage, revision, create_revision=create_revision)
            )
            name = f"apim-{document_digest(plan.document())[:24]}-{stage}"
            with temporary_parameter_file(parameters, directory) as parameter_file:
                result = runner.run_json(
                    _deployment_command("what-if", inputs, template, parameter_file, name)
                )
            validate_upgrade_what_if(result, plan, stage, revision)
            _what_if_counts(result)
            _write_private_json(directory / f"what-if-{stage}.json", result)
            return parameters, name

        def deploy(
            plan: ImageUpgradePlan,
            stage: str,
            revision: str,
            create_revision: bool,
        ) -> None:
            name = f"apim-{document_digest(plan.document())[:24]}-{stage}"
            prior = client.get(
                f"https://management.azure.com/subscriptions/{inputs.subscription}"
                f"/providers/Microsoft.Resources/deployments/{name}",
                params={"api-version": "2025-04-01"},
            )
            if prior.status_code == 200:
                state = prior.json().get("properties", {}).get("provisioningState")
                if state not in {"Succeeded", "Failed", "Canceled"}:
                    raise ApimUpgradeError(
                        "The previous ARM upgrade operation is not terminal; do not retry"
                    )
            elif prior.status_code != 404:
                raise ApimUpgradeError("The previous ARM upgrade status could not be verified")
            parameters, name = preview(plan, stage, revision, create_revision)
            with temporary_parameter_file(parameters, directory) as parameter_file:
                result = runner.run_json(
                    _deployment_command("create", inputs, template, parameter_file, name)
                )
            if result.get("properties", {}).get("provisioningState") != "Succeeded":
                raise ApimUpgradeError("ARM upgrade has not completed successfully")

        backend = AzureUpgradeBackend(
            client, resource_id, (application_ids[0], application_ids[1]), deploy
        )
        current = backend.read()
        if current is None:
            raise DeploymentError("Saved API is absent; an upgrade cannot initialize a new API")
        if action == "check":
            descriptor = None
            if parse_policy(current.parent_policy).find(
                ".//set-variable[@name='storageRouteAbi']",
            ) is not None:
                descriptor = current_app_settings(
                    runner, inputs, _output_string(outputs, "controlPlaneFunctionName"),
                ).get("TURNSTILE_FIXED_BOOTSTRAP_DESCRIPTOR")
            if descriptor:
                installed = FixedInstallationDescriptor.model_validate_json(descriptor)
                marker = parse_policy(current.parent_policy).find(
                    ".//set-variable[@name='routeProgram']",
                )
                if (
                    fixed_policy_digest(current.parent_policy) != installed.parent_policy_sha256
                    and (marker is None or marker.get("value") == installed.binding.program_sha256)
                ):
                    raise DeploymentError("Installed fixed program parent changed without upgrade")
                delegation = deployment_budget_delegation(runner, inputs, outputs) if (
                    fixed_policy_digest(current.parent_policy) != installed.parent_policy_sha256
                ) else None
                registration = None
                if delegation is not None:
                    password = (
                        owner_credentials_password(owner_credentials, inputs.owner_email)
                        if owner_credentials is not None
                        else getpass.getpass("Existing Owner password: ")
                    )
                    registration = verify_initial_fixed_program(
                        _output_string(outputs, "apiUrl"), inputs.owner_email, password,
                        installed.model_dump(mode="json"),
                    )
                if registration is not None and delegation is not None:
                    approved = _approved_fixed_installation(installed, registration)
                    if fixed_policy_digest(current.parent_policy) != approved.parent_policy_sha256:
                        if fixed_program_source is None:
                            raise DeploymentError(
                                "Fixed program recovery requires --fixed-program-source with "
                                "retained original outputs containing pendingFixedBootstrap and "
                                "pendingFixedProgramParameters; ARM history hides secure values",
                            )
                        try:
                            original = json.loads(fixed_program_source.read_text(encoding="utf-8"))
                            source_descriptor = FixedInstallationDescriptor.model_validate_json(
                                json.dumps(original["pendingFixedBootstrap"]),
                            )
                            values = {name: entry["value"] for name, entry in original[
                                "pendingFixedProgramParameters"
                            ]["parameters"].items()}
                            source_target = (
                                values["apimResourceGroupName"], values["apimName"],
                                values["apiId"],
                                values["sourceRevision"], values["revision"], values["stage"],
                            )
                            source = GatewaySnapshot(
                                values["revision"], values["apiProperties"], values["parentPolicy"],
                                current.operations, current.operation_policies,
                            )
                        except (OSError, KeyError, TypeError, ValueError) as error:
                            raise DeploymentError(
                                "Fixed program recovery source is unreadable or incomplete; "
                                "retained original outputs with secure policy values are required",
                            ) from error
                        if (source_descriptor != installed
                            or current.revision != approved.program.api_revision
                            or current.api_properties.get("path")
                                != source.api_properties.get("path")) or source_target != (
                            core.apim_resource_group_name, core.apim_name, api_id,
                            approved.program.api_revision, approved.program.api_revision, "prepare",
                        ):
                            raise DeploymentError("Fixed program recovery source target changed")
                        _validate_installed_fixed_program(
                            source, installed, inputs, outputs, registration=registration,
                        )
                        upgrade, candidate_parent = prepare_budget_delegation_upgrade(
                            approved, registration["previous_publication_id"],
                            bind_budget_delegation(
                                source.parent_policy, delegation,
                                gateway_profile_id=installed.registration.gateway_profile_id,
                            ),
                            {name: (*approved.operation_contracts[name], cast(str, policy))
                             for name, policy in current.operation_policies.items()},
                        )
                        normalized = ET.tostring(
                            ET.fromstring(candidate_parent), encoding="unicode",
                        )
                        if fixed_policy_digest(current.parent_policy) not in {
                            upgrade.installation.parent_policy_sha256,
                            fixed_policy_digest(normalized),
                        }:
                            raise DeploymentError(
                                "Installed fixed program identity or parent changed",
                            )
                        observed = client.head(
                            "https://management.azure.com" + resource_id
                            + ";rev=" + current.revision + "/policies/policy",
                            params={"api-version": "2024-05-01"},
                        )
                        observed.raise_for_status()
                        return FixedProgramCutover(
                            upgrade=upgrade, parent_policy=candidate_parent,
                            expected_parent_etag=observed.headers.get("ETag", ""),
                        ), registration["config_sha256"]
                _validate_installed_fixed_program(
                    current, installed, inputs, outputs, delegation, registration,
                )
                return None
            if plan_image_upgrade(resource_id, current, canonical).required:
                raise DeploymentError(
                    "APIM infrastructure upgrade required before package deployment: "
                    "run scripts.deploy plan-upgrade, then upgrade in a maintenance window"
                )
            return None
        plan_path, journal_path = directory / "plan.json", directory / "journal.json"
        if plan_path.exists():
            document = json.loads(plan_path.read_text(encoding="utf-8"))
            if document.get("binding") != bindings:
                raise DeploymentError(
                    "The saved upgrade plan inputs changed; review the prior plan"
                )
            raw = document["plan"]
            plan = ImageUpgradePlan(**{**raw, "source": GatewaySnapshot(**raw["source"])})
            if (
                plan.document()
                != plan_image_upgrade(resource_id, plan.source, canonical).document()
            ):
                raise DeploymentError("The saved upgrade plan failed validation")
        else:
            if action != "plan-upgrade":
                raise DeploymentError("Run plan-upgrade before applying or rolling back an upgrade")
            plan = plan_image_upgrade(resource_id, current, canonical)
            _write_private_json(plan_path, {"binding": bindings, "plan": plan.document()})
        if not plan.required:
            if plan_image_upgrade(resource_id, current, canonical).required:
                raise DeploymentError("The API no longer satisfies the recorded no-change plan")
            print("APIM infrastructure is current; no resource writes are required")
            return None
        journal = (
            json.loads(journal_path.read_text(encoding="utf-8")) if journal_path.exists() else None
        )
        if (
            action != "rollback-upgrade"
            and journal is not None
            and journal.get("status") == "passed"
            and current.revision != plan.revision
            and not plan_image_upgrade(resource_id, current, canonical).required
        ):
            print("The current revision retains the completed upgrade; no resource writes required")
            return None
        if action == "plan-upgrade":
            candidate = backend.read(plan.revision)
            preview(plan, "prepare", plan.revision, candidate is None)
            print(f"APIM upgrade plan: {plan_path}")
            print("Drain publication work and stop API/Control-plane before applying this plan")
            return None
        _confirm_deployment(assume_yes)
        result = execute_image_upgrade(
            plan,
            backend,
            denial,
            journal,
            lambda value: _write_private_json(journal_path, value),
            rollback=action == "rollback-upgrade",
        )
        print(f"APIM infrastructure upgrade: {result['status']}")
        print("API and Control-plane remain stopped; resume through the reviewed package rollout")
        return None


def initialize_fixed_program(
    runner: CommandRunner,
    inputs: DeploymentInputs,
    outputs: Mapping[str, Any],
    api_settings: Mapping[str, str],
    delegation: BudgetDelegationTrust | None = None,
) -> JsonObject:
    pending = outputs.get("pendingFixedBootstrap")
    template = REPOSITORY_ROOT / "infra/apim-upgrade.bicep"
    name = f"{inputs.resource_prefix}-fixed-program"
    core = ExistingCore.from_outputs(outputs)
    api_id = _output_string(outputs, "apimApiId")
    service_id = (
        f"/subscriptions/{inputs.subscription}/resourceGroups/{core.apim_resource_group_name}"
        f"/providers/Microsoft.ApiManagement/service/{core.apim_name}"
    )
    credentials = runner.run_json([
        "az", "account", "get-access-token", "--subscription", inputs.subscription,
        "--resource", "https://management.azure.com/", "--output", "json",
    ])
    with httpx.Client(
        headers={"Authorization": f"Bearer {credentials.pop('accessToken')}",
                 "Accept": "application/json"},
        timeout=60, trust_env=False,
    ) as client:
        service = client.get(
            "https://management.azure.com" + service_id,
            params={"api-version": "2024-05-01"},
        )
        service.raise_for_status()
        configuration = None
        if pending is None:
            governance = client.get(
                "https://management.azure.com" + service_id
                + "/namedValues/turnstile-platform-governance",
                params={"api-version": "2024-05-01"},
            )
            governance.raise_for_status()
            configuration = ApimOnboardingConfiguration.model_validate_json(
                governance.json()["properties"]["value"],
            )
        application_root = (
            f"/subscriptions/{inputs.subscription}/resourceGroups/{inputs.resource_group_name}"
            "/providers/Microsoft.Web/sites/"
        )
        snapshot = AzureUpgradeBackend(
            client, service_id + "/apis/" + api_id,
            (application_root + _output_string(outputs, "apiName"),
             application_root + _output_string(outputs, "controlPlaneFunctionName")),
            lambda *_args: None,
        ).read()
        if pending is not None:
            pending_descriptor = FixedInstallationDescriptor.model_validate_json(
                json.dumps(pending),
            )
            if snapshot is None:
                raise DeploymentError("Pending fixed installation API is missing")
            if parse_policy(snapshot.parent_policy).find(
                ".//set-variable[@name='storageRouteAbi']",
            ) is not None:
                _validate_installed_fixed_program(snapshot, pending_descriptor, inputs, outputs)
                return pending_descriptor.model_dump(mode="json")
            parameters = outputs["pendingFixedProgramParameters"]
            values = {key: entry["value"] for key, entry in parameters["parameters"].items()}
            if (
                values["apimResourceGroupName"], values["apimName"], values["apiId"],
                values["sourceRevision"], values["revision"], values["stage"],
            ) != (
                core.apim_resource_group_name, core.apim_name, api_id,
                pending_descriptor.binding.api_revision,
                pending_descriptor.binding.api_revision, "prepare",
            ):
                raise DeploymentError("Pending fixed installation target changed")
            operations = values["fixedOperations"]
            expected = GatewaySnapshot(
                values["revision"], values["apiProperties"], values["parentPolicy"],
                {item["name"]: {"method": item["method"], "urlTemplate": item["path"]}
                 for item in operations},
                {item["name"]: item["policy"] for item in operations},
            )
            _validate_installed_fixed_program(expected, pending_descriptor, inputs, outputs)
            previous = client.get(
                f"https://management.azure.com/subscriptions/{inputs.subscription}"
                f"/providers/Microsoft.Resources/deployments/{name}",
                params={"api-version": "2025-04-01"},
            )
            if previous.status_code == 200:
                if previous.json()["properties"]["provisioningState"] not in {"Failed", "Canceled"}:
                    raise DeploymentError("Previous fixed program deployment requires readback")
            elif previous.status_code != 404:
                previous.raise_for_status()
            # Parameters saved by earlier versions hold verbose XML that APIM rejects as oversized.
            parameters = _arm_parameter_document({
                **values,
                "parentPolicy": encode_policy_xml(parse_policy(values["parentPolicy"])),
                "fixedOperations": [
                    {**item, "policy": encode_policy_xml(parse_policy(item["policy"]))}
                    for item in operations
                ],
            })
            what_if(runner, inputs, template, parameters, name)
            deploy_template(runner, inputs, template, parameters, name)
            return pending_descriptor.model_dump(mode="json")
    if snapshot is None:
        raise DeploymentError("Initial APIM API is missing")
    assert configuration is not None
    delegation = delegation or deployment_budget_delegation(runner, inputs, outputs)
    if delegation.tenant_id != configuration.management_tenant_id:
        raise DeploymentError("Budget delegation API tenant differs from the Gateway tenant")
    target_id = UUID(api_settings.get(
        "APIM_GATEWAY_PROFILE_ID", str(DEFAULT_SEEDED_APIM_GATEWAY_ID),
    ))
    routes = configuration.route_table_resource_id.split("/")
    ledger = configuration.ledger_table_resource_id.split("/")
    vault = configuration.credential_vault_resource_id.rsplit("/", 1)[-1]
    binding = FixedRouteBinding(
        scope=RouteScope(target_id=str(target_id), api_id=api_id, gateway_id="managed"),
        api_revision=snapshot.revision,
        table_endpoint=f"https://{routes[8]}.table.core.windows.net", table_name=routes[-1],
        ledger_table_endpoint=f"https://{ledger[8]}.table.core.windows.net",
        ledger_table_name=ledger[-1], trust_binding_sha256=route_document_digest(configuration),
        trusted_vault_origins=(f"https://{vault}.vault.azure.net",),
        publisher_subscription_id=_output_string(outputs, "apimProbeSubscriptionId"),
        observer_key_named_value=_output_string(outputs, "observerAdapterKeyNamedValueName"),
        supported_profiles=FULL_PROGRAM_PROFILES,
        image_limits=DEFAULT_IMAGE_GENERATION_LIMITS,
        decision_enabled=True,
        model_additions_enabled=True,
        pool_enabled=True,
        router_enabled=True,
        native_gateway_scope=native_gateway_scope_for_capability(
            self_hosted_gateway_capability_for_tier(service.json()["sku"]["name"]),
        ),
        models_path="/v1/models", messages_path="/v1/messages",
        retired_operations={"anthropic-models": ("POST", "/_turnstile/retired/anthropic-models")},
    )
    canonical = (REPOSITORY_ROOT / "infra/policies/foundry-finops-policy.xml").read_text()
    parent = parse_policy(compose_availability_parent(
        onboarding_canonical_parent(snapshot.parent_policy, api_id, delegation=delegation),
    ))
    logger_id = parse_policy(snapshot.parent_policy).findall(".//log-to-eventhub")[0].attrib[
        "logger-id"
    ]
    parameters = {
        "__GATEWAY_PROFILE_ID__": str(target_id),
        "__LEDGER_TABLE_ENDPOINT__": binding.ledger_table_endpoint,
        "__LEDGER_TABLE_NAME__": binding.ledger_table_name,
        "__LOGGER_ID__": logger_id,
    }
    for node in parent.iter():
        for marker, value in parameters.items():
            for attribute, content in node.attrib.items():
                node.set(attribute, content.replace(marker, value))
            if node.text:
                node.text = node.text.replace(marker, value)
    from turnstile_core.integrations.apim_control_plane_contract import PolicyCompilationError
    from turnstile_core.integrations.apim_policy_components import (
        component_digest,
        policy_document_digest,
    )
    from turnstile_core.integrations.apim_storage_routes import upgrade_fixed_program_parent

    canonical_parent = compose_availability_parent(
        onboarding_canonical_parent(canonical, api_id, delegation=delegation),
    )
    consumers = parent.findall(".//set-variable[@name='consumerId']")
    expected_consumers = parse_policy(canonical_parent).findall(
        ".//set-variable[@name='consumerId']",
    )
    if len(consumers) != 1 or len(expected_consumers) != 1 or component_digest(
        consumers[0],
    ) != component_digest(expected_consumers[0]):
        raise PolicyCompilationError("Initial bootstrap subscription identity changed")
    baseline = serialize_policy(parent)
    baseline = upgrade_fixed_program_parent(
        baseline, binding, canonical_parent, policy_document_digest(baseline),
    )
    program = compile_fixed_route_program(
        baseline,
        binding,
        canonical_parent=canonical_parent,
    )
    installed = program.installation(
        route_document_digest(configuration), _output_string(outputs, "gatewayApiPath"),
    )
    database = urlsplit(api_settings["DATABASE_URL"])
    descriptor = FixedInstallationDescriptor.model_validate({
        "database_name": database.path.removeprefix("/"), "expected_server": database.hostname,
        "api_name": _output_string(outputs, "controlPlaneFunctionName"),
        "epoch": uuid5(target_id, "initial-budget-execution"),
        "registration": {
            "gateway_profile_id": target_id, "name": core.apim_name,
            "tenant_id": configuration.management_tenant_id,
            "subscription_id": inputs.subscription, "resource_group": core.apim_resource_group_name,
            "service_name": core.apim_name, "service_principal_id": core.apim_principal_id,
            "api_id": api_id, "api_path": snapshot.api_properties["path"],
            "managed_gateway_url": _output_string(outputs, "gatewayApiPath"),
            "dashboard_subscription_id": api_settings.get(
                "APIM_DASHBOARD_SUBSCRIPTION_ID", "turnstile-dashboard",
            ),
            "probe_subscription_id": binding.publisher_subscription_id,
        },
        "binding": program.binding,
        "parent_policy_sha256": installed.parent_policy_sha256,
        "operation_policies_sha256": installed.operation_policies_sha256,
    })
    policies = dict(program.operation_policies)
    operations = [
        {"name": name, "method": method, "path": path,
         "policy": encode_policy_xml(parse_policy(policies[name]))}
        for name, method, path in sorted(
            program.operation_contracts,
            key=lambda contract: (contract[0] not in binding.retired_operations, contract[0]),
        )
    ]
    parameters = _arm_parameter_document({
        "apimResourceGroupName": core.apim_resource_group_name, "apimName": core.apim_name,
        "apiId": api_id, "sourceRevision": snapshot.revision, "revision": snapshot.revision,
        "stage": "prepare", "apiProperties": snapshot.api_properties,
        "parentPolicy": encode_policy_xml(parse_policy(program.parent_policy)),
        "fixedOperations": operations,
    })
    _write_outputs(inputs, {
        **outputs, "pendingFixedBootstrap": descriptor.model_dump(mode="json"),
        "pendingFixedProgramParameters": parameters,
    })
    what_if(runner, inputs, template, parameters, name)
    deploy_template(runner, inputs, template, parameters, name)
    return descriptor.model_dump(mode="json")


def recover_fixed_program(
    runner: CommandRunner, inputs: DeploymentInputs, outputs: Mapping[str, Any],
    recovery: tuple[FixedProgramCutover, str],
) -> None:
    write, config_sha256 = recovery
    name = _output_string(outputs, "controlPlaneFunctionName")
    keys = runner.run_json([
        "az", "functionapp", "function", "keys", "list", "--subscription", inputs.subscription,
        "--resource-group", _output_string(outputs, "resourceGroupName"), "--name", name,
        "--function-name", "cutover_gateway_program", "--output", "json",
    ])
    key = keys.get("default")
    if not isinstance(key, str) or not key:
        raise DeploymentError("Fixed program recovery Function credential is unavailable")
    target = write.upgrade.installation.program.scope.target_id
    with httpx.Client(timeout=90, follow_redirects=False, trust_env=False) as http:
        response = http.post(
            f"https://{name}.azurewebsites.net/api/model-programs/{target}/cutover",
            headers={"x-functions-key": key, "If-Match": config_sha256},
            json=write.model_dump(mode="json"),
        )
        response.raise_for_status()
        if response.json() != write.upgrade.model_dump(mode="json"):
            raise DeploymentError("Fixed program recovery registration differs from its candidate")


def enable_program_capabilities(
    runner: CommandRunner, inputs: DeploymentInputs, outputs: Mapping[str, Any],
    *, assume_yes: bool = False, owner_credentials: Path | None = None,
) -> None:
    if "pendingInstallation" in outputs or "pendingFixedBootstrap" in outputs:
        raise DeploymentError("Complete the pending installation before enabling capabilities")
    core = ExistingCore.from_outputs(outputs)
    api_id = _output_string(outputs, "apimApiId")
    resource_id = (
        f"/subscriptions/{inputs.subscription}/resourceGroups/{core.apim_resource_group_name}"
        f"/providers/Microsoft.ApiManagement/service/{core.apim_name}/apis/{api_id}"
    )
    application_root = (
        f"/subscriptions/{inputs.subscription}/resourceGroups/{inputs.resource_group_name}"
        "/providers/Microsoft.Web/sites/"
    )
    descriptor = current_app_settings(
        runner, inputs, _output_string(outputs, "controlPlaneFunctionName"),
    ).get("TURNSTILE_FIXED_BOOTSTRAP_DESCRIPTOR")
    if not descriptor:
        raise DeploymentError("Enabling capabilities requires a fixed program installed by deploy")
    installed = FixedInstallationDescriptor.model_validate_json(descriptor)
    password = (
        owner_credentials_password(owner_credentials, inputs.owner_email)
        if owner_credentials is not None else getpass.getpass("Existing Owner password: ")
    )
    api_url = _output_string(outputs, "apiUrl")

    def approved_program() -> tuple[FixedProgramInstallation, JsonObject]:
        preview = verify_initial_fixed_program(
            api_url, inputs.owner_email, password, installed.model_dump(mode="json"),
        )
        return _approved_fixed_installation(installed, preview), preview

    approved, preview = approved_program()
    if approved.decision_enabled and approved.image_limits is not None:
        print("Decision and image generation are already enabled; no changes are required")
        return
    directory = inputs.state_path.with_suffix(".upgrades") / CAPABILITY_UPGRADE_VERSION
    credentials = runner.run_json([
        "az", "account", "get-access-token", "--subscription", inputs.subscription,
        "--resource", "https://management.azure.com/", "--output", "json",
    ])
    with _upgrade_lock(directory), httpx.Client(
        headers={"Authorization": f"Bearer {credentials.pop('accessToken')}",
                 "Accept": "application/json"},
        timeout=60, trust_env=False,
    ) as client:
        current = AzureUpgradeBackend(
            client, resource_id,
            (application_root + _output_string(outputs, "apiName"),
             application_root + _output_string(outputs, "controlPlaneFunctionName")),
            lambda *_args: None,
        ).read()
        if current is None:
            raise DeploymentError("Saved API is absent; capabilities cannot be enabled")
        plan_path = directory / "plan.json"
        plan = json.loads(plan_path.read_text(encoding="utf-8")) if plan_path.exists() else None
        upgrade = (FixedProgramUpgrade.model_validate_json(json.dumps(plan["upgrade"]))
                   if plan is not None else None)
        if upgrade is not None and upgrade.previous_installation_sha256 != route_document_digest(
            approved,
        ):
            if fixed_policy_digest(current.parent_policy) != approved.parent_policy_sha256:
                raise DeploymentError(
                    "The saved capability plan no longer matches the live API; review it first",
                )
            plan_path.rename(directory / f"plan-superseded-{int(time.time())}.json")
            plan = upgrade = None
        if plan is None or upgrade is None:
            _validate_installed_fixed_program(
                current, installed, inputs, outputs,
                deployment_budget_delegation(runner, inputs, outputs), preview,
            )
            upgrade, parent_policy, operation_policies = prepare_capability_upgrade(
                approved, preview["previous_publication_id"], current.parent_policy,
                {name: (operation["method"], operation["urlTemplate"],
                        cast(str, current.operation_policies[name]))
                 for name, operation in current.operations.items()},
                installed.binding.ledger_table_endpoint, installed.binding.ledger_table_name,
                installed.binding.observer_key_named_value,
                enable_decision=True, enable_images=True,
            )
            plan = {"upgrade": upgrade.model_dump(mode="json"), "parent_policy": parent_policy,
                    "operation_policies": operation_policies}
            _write_private_json(plan_path, plan)
        assert upgrade is not None
        target = upgrade.installation
        if fixed_policy_digest(current.parent_policy) not in {
            approved.parent_policy_sha256, target.parent_policy_sha256,
        }:
            raise DeploymentError("The live API parent is neither the approved nor the planned one")
        print(f"Gateway program: {target.program.scope.target_id} ({core.apim_name}/{api_id})")
        print("Profiles: " + ", ".join(approved.supported_profiles)
              + " -> " + ", ".join(target.supported_profiles))
        print("Operations added or replaced: " + ", ".join(sorted(
            name for name, digest in target.operation_policies_sha256.items()
            if approved.operation_policies_sha256.get(name) != digest
        )))
        _confirm_deployment(assume_yes)
        revision = resource_id + ";rev=" + quote(target.program.api_revision, safe="")
        etags: dict[str, str | None] = {}
        for name in target.operation_contracts:
            response = client.head(
                "https://management.azure.com" + revision + "/operations/"
                + quote(name, safe="") + "/policies/policy",
                params={"api-version": "2024-05-01"},
            )
            if response.status_code == 404 and name == "microsoft-decision":
                etags[name] = None
                continue
            response.raise_for_status()
            etags[name] = response.headers.get("ETag", "")
        parent = client.head(
            "https://management.azure.com" + revision + "/policies/policy",
            params={"api-version": "2024-05-01"},
        )
        parent.raise_for_status()
    write = FixedProgramCutover(
        upgrade=upgrade, parent_policy=plan["parent_policy"],
        expected_parent_etag=parent.headers.get("ETag", ""),
        operation_policies=plan["operation_policies"], expected_operation_etags=etags,
    )
    try:
        recover_fixed_program(runner, inputs, outputs, (write, preview["config_sha256"]))
    except httpx.HTTPStatusError as error:
        if error.response.status_code != 409:
            raise
    final = approved_program()[1]
    if upgrade.model_dump(mode="json") not in [
        *final.get("registration_history", []), final.get("registration"),
    ]:
        raise DeploymentError(
            "The capability cutover was not confirmed; review the Control-plane logs and rerun "
            "the same command to read back and resume",
        )
    print("Decision and image generation are enabled on the gateway program")


def verify_initial_fixed_program(
    api_url: str, owner_email: str, owner_password: str, descriptor: Mapping[str, Any],
) -> JsonObject:
    target = descriptor["registration"]["gateway_profile_id"]
    path = f"/api/v1/model-management/gateways/{target}/program-upgrades/preview"
    deadline = time.monotonic() + 180
    with httpx.Client(
        base_url=api_url, timeout=15, follow_redirects=False, trust_env=False,
    ) as http:
        while (remaining := deadline - time.monotonic()) > 0:
            try:
                login = http.post("/api/v1/auth/login", json={
                    "email": owner_email, "password": owner_password,
                }, timeout=min(15, remaining))
            except httpx.TransportError:
                time.sleep(min(3, max(0, deadline - time.monotonic())))
                continue
            login.raise_for_status()
            break
        else:
            raise DeploymentError("Initial fixed program Owner login timed out")
        try:
            unreachable: str | None = None
            while (remaining := deadline - time.monotonic()) > 0:
                try:
                    response = http.get(path, timeout=min(15, remaining))
                except httpx.TransportError as error:
                    unreachable = type(error).__name__
                    time.sleep(min(3, max(0, deadline - time.monotonic())))
                    continue
                unreachable = None
                if response.status_code == 200:
                    preview = response.json()
                    installation = preview["current_installation"]
                    if installation["program"]["program_sha256"] != (
                        descriptor["binding"]["program_sha256"]
                    ):
                        try:
                            initial = FixedInstallationDescriptor.model_validate_json(
                                json.dumps(descriptor),
                            )
                        except ValueError as error:
                            raise DeploymentError(
                                "Initial fixed program binding differs",
                            ) from error
                        _approved_fixed_installation(
                            initial, preview,
                        )
                        installation = installation_record(
                            initial, preview["initial_installation"]["target_identity_sha256"],
                        ).model_dump(mode="json")
                    if (
                        installation["program"]["program_sha256"]
                        != descriptor["binding"]["program_sha256"]
                        or installation["program"]["scope"]["target_id"] != str(target)
                        or installation.get("model_additions_enabled") is not True
                    ):
                        raise DeploymentError("Initial fixed program binding differs")
                    return cast(JsonObject, preview)
                if response.status_code != 409:
                    response.raise_for_status()
                time.sleep(min(3, max(0, deadline - time.monotonic())))
            raise DeploymentError(
                "Initial fixed program is not ready for model publication"
                + (f"; the API was unreachable ({unreachable})" if unreachable else ""),
            )
        finally:
            http.post("/api/v1/auth/logout")


def validate_directory_runtime_release(
    settings: Mapping[str, Mapping[str, Any]], *, expected_core_digest: str | None = None,
) -> None:
    if not any(values.get("DIRECTORY_SOURCE") == "database" for values in settings.values()):
        return
    expected = core_runtime_digest() if expected_core_digest is None else expected_core_digest
    if re.fullmatch(r"[a-f0-9]{64}", expected) is None or (
        set(settings) != {"api", "telemetry", "control-plane"}
    ) or any(
        values.get("DIRECTORY_SOURCE") != "database"
        or values.get("DIRECTORY_EXPECTED_CORE_DIGEST") != expected
        for values in settings.values()
    ):
        raise DeploymentError(
            "Active database directory requires a compatible three-package maintenance update. "
            "Do not publish a changed core against the old expected digest. "
            "Deploy matching API, Control-plane and Telemetry packages "
            "with the current core digest."
        )


def execute(args: argparse.Namespace, runner: CommandRunner) -> None:
    inputs = DeploymentInputs.load(
        args.subscription,
        args.parameters.resolve(),
        args.state.resolve() if args.state else None,
    )
    require_prerequisites(runner, inputs.subscription)
    if not args.allow_dirty:
        validate_source_snapshot(REPOSITORY_ROOT)
    saved_outputs = load_saved_outputs(inputs)
    complete_installation = args.complete_installation
    if complete_installation and saved_outputs is None:
        raise DeploymentError("Completing an installation requires original deployment outputs")
    pending_stage = (saved_outputs or {}).get("pendingInstallation")
    if pending_stage not in (None, "platform", "observer"):
        raise DeploymentError("Saved deployment outputs have an invalid installation stage")
    pending_installation = saved_outputs is not None and (
        pending_stage is not None or "pendingFixedBootstrap" in saved_outputs
    )
    if saved_outputs is not None and (
        _output_string(saved_outputs, "resourceGroupName").casefold()
        != inputs.resource_group_name.casefold()
    ):
        raise DeploymentError("Saved deployment outputs belong to a different resource group")
    if args.action in {"plan-upgrade", "upgrade", "rollback-upgrade"}:
        if saved_outputs is None:
            raise DeploymentError("An incremental upgrade requires the original deployment outputs")
        gateway_upgrade(
            runner, inputs, saved_outputs, args.action, assume_yes=args.yes,
            owner_credentials=args.owner_credentials,
        )
        return
    if args.action == "enable-capabilities":
        if saved_outputs is None:
            raise DeploymentError("Enabling capabilities requires the original deployment outputs")
        enable_program_capabilities(
            runner, inputs, saved_outputs, assume_yes=args.yes,
            owner_credentials=args.owner_credentials,
        )
        return
    recovery = None
    if saved_outputs is not None and not pending_installation:
        recovery = gateway_upgrade(
            runner, inputs, saved_outputs, "check", owner_credentials=args.owner_credentials,
            fixed_program_source=args.fixed_program_source,
        )
    if saved_outputs is None:
        validate_flex_consumption_capabilities(runner, inputs)
        validate_postgres_capabilities(runner, inputs)
    password_reader: PasswordReader = getpass.getpass
    if args.owner_credentials is not None:
        configured_password = owner_credentials_password(
            args.owner_credentials.resolve(), inputs.owner_email
        )

        def configured_password_reader(_: str) -> str:
            return configured_password

        password_reader = configured_password_reader
    secrets_ = load_or_create_secret_material(
        inputs,
        read_password=password_reader,
        require_owner_password=args.action == "deploy",
    )
    existing_core = (
        ExistingCore.from_outputs(saved_outputs)
        if saved_outputs is not None
        else ExistingCore.from_parameters(inputs.parameters)
    )
    main_template = REPOSITORY_ROOT / "infra" / "main.bicep"
    release_template = REPOSITORY_ROOT / "infra" / "runtime-release.bicep"
    publisher_template = REPOSITORY_ROOT / "infra" / "publisher-work-upgrade.bicep"
    publisher_parameters = None
    directory_runtime_update = False
    if saved_outputs is None or pending_installation or complete_installation:
        base_parameters = deployment_parameters(
            inputs,
            secrets_,
            existing_core=existing_core,
            resume_existing_environment=saved_outputs is not None and not pending_installation,
        )
    if saved_outputs is None:
        what_if(
            runner,
            inputs,
            main_template,
            base_parameters,
            f"{inputs.resource_prefix}-platform",
        )
        if args.action == "plan":
            return
        _confirm_deployment(args.yes)
        base_result = deploy_template(
            runner,
            inputs,
            main_template,
            base_parameters,
            f"{inputs.resource_prefix}-platform",
        )
        platform_outputs = deployment_outputs(base_result)
        platform_outputs = {**platform_outputs, "pendingInstallation": "platform"}
        _write_outputs(inputs, platform_outputs)
    else:
        platform_outputs = saved_outputs
        if not platform_outputs.get("publisherQueueOrigin"):
            publisher_parameters = publisher_queue_upgrade_parameters(
                runner, inputs, platform_outputs,
            )
            what_if_resource_group(
                runner, inputs, publisher_template, publisher_parameters,
                f"{inputs.resource_prefix}-publisher-work",
            )
        if pending_stage in {"platform", "observer"}:
            observer_document = observer_parameters(
                inputs, platform_outputs, secrets_, observer_source_version(runner),
                existing_observer=platform_outputs if "acrName" in platform_outputs else None,
            )
            what_if(
                runner, inputs, REPOSITORY_ROOT / "infra/envoy-cache-adapter/main.bicep",
                observer_document, f"{inputs.resource_prefix}-observer",
            )
        else:
            api_settings = current_app_settings(
                runner, inputs, _output_string(platform_outputs, "apiName")
            )
            control_plane_settings = current_app_settings(
                runner,
                inputs,
                _output_string(platform_outputs, "controlPlaneFunctionName"),
            )
            telemetry_settings = None
            if (
                api_settings.get("DIRECTORY_SOURCE") == "database"
                or control_plane_settings.get("DIRECTORY_SOURCE") == "database"
            ):
                telemetry_settings = current_app_settings(
                    runner, inputs, _output_string(platform_outputs, "telemetryFunctionName"),
                )
            release_parameters = runtime_release_parameters(
                secrets_,
                platform_outputs,
                platform_outputs,
                api_settings,
                control_plane_settings,
                current_telemetry_settings=telemetry_settings,
            )
            directory_runtime_update = telemetry_settings is not None and (
                api_settings.get("DIRECTORY_EXPECTED_CORE_DIGEST") != core_runtime_digest()
            )
            what_if_resource_group(
                runner,
                inputs,
                release_template,
                release_parameters,
                f"{inputs.resource_prefix}-runtime-release",
            )
        if args.action == "plan":
            return
        _confirm_deployment(args.yes)
    if publisher_parameters is not None:
        upgraded = deployment_outputs(deploy_resource_group_template(
            runner, inputs, publisher_template, publisher_parameters,
            f"{inputs.resource_prefix}-publisher-work",
        ))
        platform_outputs = {
            **platform_outputs,
            "publisherQueueOrigin": _output_string(upgraded, "publisherQueueOrigin"),
        }
        _write_outputs(inputs, platform_outputs)
    _output_string(platform_outputs, "publisherQueueOrigin")
    version = source_version(runner)
    observer_version = observer_source_version(runner)
    packages = build_packages(runner, inputs, version)
    expected_asset = frontend_asset()
    deploy_packages(
        runner, inputs, platform_outputs, packages,
        defer_api_health=directory_runtime_update or (
            pending_installation and inputs.parameters.get(
                "directoryEmptyInitializationAllowed",
            ) is True
        ),
    )

    observer_document = observer_parameters(
        inputs,
        platform_outputs,
        secrets_,
        observer_version,
        existing_observer=(
            platform_outputs if saved_outputs is not None and (
                pending_stage != "platform" or "acrName" in platform_outputs
            ) else None
        ),
    )
    observer_template = REPOSITORY_ROOT / "infra" / "envoy-cache-adapter" / "main.bicep"
    what_if(
        runner,
        inputs,
        observer_template,
        observer_document,
        f"{inputs.resource_prefix}-observer",
    )
    observer_result = deploy_template(
        runner,
        inputs,
        observer_template,
        observer_document,
        f"{inputs.resource_prefix}-observer",
    )
    observer_outputs = deployment_outputs(observer_result)
    if saved_outputs is None or pending_installation:
        platform_outputs = {
            **platform_outputs, **observer_outputs, "pendingInstallation": "observer",
        }
        _write_outputs(inputs, platform_outputs)
    build_and_start_observer(runner, inputs, observer_outputs, observer_version)
    wait_for_observer_health(_output_string(observer_outputs, "webAppUrl"))

    api_settings = current_app_settings(runner, inputs, _output_string(platform_outputs, "apiName"))
    control_plane_settings = current_app_settings(
        runner,
        inputs,
        _output_string(platform_outputs, "controlPlaneFunctionName"),
    )
    fixed_descriptor = None
    telemetry_settings = None
    delegation = deployment_budget_delegation(runner, inputs, platform_outputs) if (
        saved_outputs is None or pending_installation
        or api_settings.get("BUDGET_EXECUTION_ENABLED", "false").casefold() == "true"
    ) else None
    if recovery is None and (
        saved_outputs is None or pending_installation
    ):
        fixed_descriptor = initialize_fixed_program(
            runner, inputs, {**platform_outputs, **observer_outputs}, api_settings, delegation,
        )
    if fixed_descriptor is not None or any(
        values.get("DIRECTORY_SOURCE") == "database"
        for values in (api_settings, control_plane_settings)
    ):
        telemetry_settings = current_app_settings(
            runner, inputs, _output_string(platform_outputs, "telemetryFunctionName"),
        )
    release_parameters = runtime_release_parameters(
        secrets_,
        platform_outputs,
        observer_outputs,
        {**api_settings, **publisher_delivery_settings(
            runner, inputs, platform_outputs, fixed_descriptor,
        )},
        control_plane_settings,
        fixed_descriptor,
        telemetry_settings,
        delegation,
    )
    what_if_resource_group(
        runner,
        inputs,
        release_template,
        release_parameters,
        f"{inputs.resource_prefix}-runtime-release",
    )
    deploy_resource_group_template(
        runner,
        inputs,
        release_template,
        release_parameters,
        f"{inputs.resource_prefix}-runtime-release",
    )
    final_outputs = platform_outputs
    restart_runtime_apps(runner, inputs, final_outputs)
    if recovery is not None:
        verify_function_indexing(runner, inputs, final_outputs)
        recover_fixed_program(runner, inputs, final_outputs, recovery)
    api_url = _output_string(final_outputs, "apiUrl")
    wait_for_health(api_url, timeout_seconds=1800, expected_asset=expected_asset)
    if secrets_.owner_password is None:
        raise DeploymentError("Initial Owner password is required for verification")
    verify_owner_login(api_url, inputs.owner_email, secrets_.owner_password)
    if recovery is None:
        verify_function_indexing(runner, inputs, final_outputs)
    verify_telemetry_function_health(final_outputs)
    if recovery is not None and gateway_upgrade(
        runner, inputs, final_outputs, "check", owner_credentials=args.owner_credentials,
        fixed_program_source=args.fixed_program_source,
    ) is not None:
        raise DeploymentError("Fixed program recovery has not completed registration")
    if fixed_descriptor is not None:
        verify_initial_fixed_program(
            api_url, inputs.owner_email, secrets_.owner_password, fixed_descriptor,
        )
    completed_outputs = {
        key: value for key, value in {**final_outputs, **observer_outputs}.items()
        if key not in {
            "pendingInstallation", "pendingFixedBootstrap", "pendingFixedProgramParameters",
        }
    }
    if complete_installation:
        assert saved_outputs is not None
        original_outputs = {
            key: value for key, value in saved_outputs.items()
            if key not in {
                "pendingInstallation", "pendingFixedBootstrap", "pendingFixedProgramParameters",
            }
        }
        if any(completed_outputs.get(key) != value for key, value in original_outputs.items()):
            raise DeploymentError("Completing installation changed an existing output binding")
    _write_outputs(inputs, completed_outputs)
    print("Turnstile deployment completed.")
    print(f"Open: {api_url}")
    print(
        "Foundry onboarding uses APIM principal "
        f"{_output_string(final_outputs, 'apimPrincipalId')} with Cognitive Services User."
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Plan or deploy a complete self-hosted Turnstile environment."
    )
    parser.add_argument(
        "action", choices=(
            "plan", "deploy", "plan-upgrade", "upgrade", "rollback-upgrade", "enable-capabilities",
        ),
    )
    parser.add_argument("--subscription", required=True)
    parser.add_argument("--parameters", type=Path, required=True)
    parser.add_argument("--state", type=Path)
    parser.add_argument(
        "--owner-credentials",
        type=Path,
        help="Optional private 0600 JSON file containing the Owner email and current password.",
    )
    parser.add_argument(
        "--fixed-program-source", type=Path,
        help="Retained original outputs JSON containing pendingFixedBootstrap and "
        "pendingFixedProgramParameters; required only for an interrupted fixed-program recovery.",
    )
    parser.add_argument("--yes", action="store_true")
    parser.add_argument(
        "--complete-installation",
        action="store_true",
        help="Resume an incomplete installation using its original resources and outputs; "
        "an already completed fixed program is not reinitialized.",
    )
    parser.add_argument(
        "--allow-dirty",
        action="store_true",
        help="Development only: package the current dirty worktree.",
    )
    return parser


_SECRET_NAME = (
    r"(?:(?:[a-z0-9]+_)*(?:sig|accountkey|sharedaccesskey|password|secret|token|key)"
    # camelCase such as clientSecret or primaryKey; PascalCase PartitionKey is a diagnostic.
    r"|(?-i:[a-z][a-z0-9]*(?:Secret|Token|Key|Password)))"
)
_SECRET_ASSIGNMENT = re.compile(rf"(?i)\b({_SECRET_NAME})=[^&\s;\"']+")
_SECRET_JSON_VALUE = re.compile(rf"(?i)(\"{_SECRET_NAME}\"\s*:\s*\")[^\"]*\"")
# Function URLs carry their key in the query string.
_FUNCTION_KEY = re.compile(r"(?i)([?&]code=)[^&\s\"']+")
_SECRET_HEADER = re.compile(r"(?i)\b((?:x-functions-key|ocp-apim-subscription-key)\s*:\s*)\S+")
_BEARER_TOKEN = re.compile(r"(?i)\bbearer\s+[a-z0-9._~+/=-]+")


def _redacted(text: str) -> str:
    text = _SECRET_ASSIGNMENT.sub(r"\1=[redacted]", text)
    text = _SECRET_JSON_VALUE.sub(r'\1[redacted]"', text)
    text = _FUNCTION_KEY.sub(r"\1[redacted]", text)
    text = _SECRET_HEADER.sub(r"\1[redacted]", text)
    return _BEARER_TOKEN.sub("Bearer [redacted]", text)[-4000:]


def main(argv: Sequence[str] | None = None) -> int:
    try:
        execute(build_parser().parse_args(argv), CommandRunner())
    except (
        DeploymentError,
        ApimUpgradeError,
        httpx.HTTPError,
        subprocess.CalledProcessError,
    ) as error:
        print(f"Deployment failed: {error}", file=sys.stderr)
        # Captured az output is otherwise lost, and it holds the actual cause.
        if isinstance(error, subprocess.CalledProcessError) and error.stderr:
            print(_redacted(str(error.stderr)), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
