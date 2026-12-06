from __future__ import annotations

import json
from copy import deepcopy
from dataclasses import replace
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import httpx
import pytest

from backend.api import app, control_plane_service
from backend.http.session import require_authenticated_session
from backend.services.runtime_service import ModelRuntimeService
from tests.platform.api.test_model_management_api import (
    bedrock_publication,
    client,
    foundry_publication,
    gateway_id,
)
from tests.platform.api.test_model_management_api import (
    management_runtime_service as management_runtime_service,
)
from tests.platform.api.test_model_management_api import (
    publication_api as publication_api,
)
from tests.platform.pricing.test_models_dev import document, image_document, reference_document
from tests.platform.pricing.test_price_catalog import GPT_41_MODEL, StubAzure, meter
from tests.platform.pricing.test_price_sync import context_model
from turnstile_core.persistence.in_memory import InMemoryRepository
from turnstile_core.pricing.catalog import CompositeCatalog
from turnstile_core.pricing.models_dev import ModelsDevCatalog


def test_owner_preview_is_read_only(
    publication_api: InMemoryRepository, management_runtime_service: ModelRuntimeService,
) -> None:
    model = publication_api.models[0]
    management_runtime_service._price_catalog = CompositeCatalog([
        ModelsDevCatalog(fetch=document),
    ])
    before = deepcopy(publication_api.models)
    response = client.post(
        "/api/v1/model-management/price-preview", headers={"Origin": "http://localhost:5173"},
        json={"model_id": str(model["id"]), "upstream_model_id": "gpt-5"},
    )
    assert response.status_code == 200
    assert response.json()["status"] == "matched"
    assert response.json()["context_window"] == 400000
    assert publication_api.models == before


def test_preview_rejects_an_untrusted_origin(
    publication_api: InMemoryRepository, management_runtime_service: ModelRuntimeService,
) -> None:
    del management_runtime_service
    response = client.post(
        "/api/v1/model-management/price-preview", headers={"Origin": "https://untrusted.test"},
        json={"model_id": str(publication_api.models[0]["id"])},
    )
    assert response.status_code == 403


def test_preview_is_owner_only(
    publication_api: InMemoryRepository, management_runtime_service: ModelRuntimeService,
) -> None:
    del management_runtime_service

    owner = app.dependency_overrides[require_authenticated_session]()
    app.dependency_overrides[require_authenticated_session] = lambda: replace(owner, role="member")
    try:
        response = client.post(
            "/api/v1/model-management/price-preview",
            headers={"Origin": "http://localhost:5173"},
            json={"model_id": str(publication_api.models[0]["id"])},
        )
        assert response.status_code == 403
    finally:
        app.dependency_overrides[require_authenticated_session] = lambda: owner


def test_source_filter_returns_quote_digest_without_other_sources(
    publication_api: InMemoryRepository,
    management_runtime_service: ModelRuntimeService,
) -> None:
    management_runtime_service._price_catalog = CompositeCatalog([
        ModelsDevCatalog(fetch=reference_document),
    ])
    response = client.get(
        "/api/v1/model-management/price-catalog/models",
        params={"source": "models_dev"},
    )
    assert response.status_code == 200
    entry = response.json()["models"][0]
    assert entry["source"] == "models_dev"
    options = client.get(
        "/api/v1/model-management/price-catalog/options",
        params={"model": entry["key"]},
    )
    assert options.status_code == 200
    quote = options.json()["options"][0]
    assert len(quote["entry_digest"]) == 64
    assert quote["source_metadata"]["provider_id"] == "openai"


@pytest.mark.parametrize("role", ["owner", "member"])
def test_price_options_expose_each_selected_region_digest_on_the_real_route(
    publication_api: InMemoryRepository,
    management_runtime_service: ModelRuntimeService,
    role: str,
) -> None:
    rows = [
        meter(name, price, region=region)
        for region, factor in (("eastus", 1), ("westus", 1), ("northeurope", 2))
        for name, price in (
            ("gpt 4.1 Inp regnl Tokens", 0.002 * factor),
            ("gpt 4.1 Outp regnl Tokens", 0.008 * factor),
        )
    ]
    catalog = StubAzure(rows)
    management_runtime_service._price_catalog = CompositeCatalog([catalog])
    identity = app.dependency_overrides[require_authenticated_session]()
    app.dependency_overrides[require_authenticated_session] = lambda: replace(identity, role=role)
    try:
        response = client.get(
            "/api/v1/model-management/price-catalog/options",
            params={"model": GPT_41_MODEL.key},
        )
    finally:
        app.dependency_overrides[require_authenticated_session] = lambda: identity
    assert response.status_code == 200
    grouped = next(option for option in response.json()["options"] if "westus" in option["regions"])
    for reference in grouped["references_by_region"].values():
        entry = catalog.entry(reference)
        assert entry is not None and entry.reference == reference
        assert grouped["entry_digests_by_reference"][reference] == entry.digest
    assert len(set(grouped["entry_digests_by_reference"].values())) == 2


def test_price_match_is_read_only_uses_the_serving_provider_and_never_implicitly_calls_ai(
    publication_api: InMemoryRepository,
    management_runtime_service: ModelRuntimeService,
) -> None:
    payload = reference_document()
    payload["azure"] = {"name": "Azure", "models": payload["openai"]["models"]}
    management_runtime_service._price_catalog = CompositeCatalog(
        [
            ModelsDevCatalog(fetch=lambda: payload),
        ]
    )
    row = publication_api.models[0]
    before = deepcopy(publication_api.models)
    with patch.object(management_runtime_service, "invoke") as invoke:
        response = client.post(
            "/api/v1/model-management/price-match",
            headers={"Origin": "http://localhost:5173"},
            json={"runtime_id": str(row["runtime_id"]), "names": ["gpt-example"]},
        )
        invoke.assert_not_called()
    assert response.status_code == 200
    assert response.json()["model_entry"]["key"] == "models_dev:azure:gpt-example"
    assert response.json()["method"] == "exact" and publication_api.models == before


@pytest.mark.parametrize("upstream", ["gpt-5-mini", "gpt-5-2026-01-01"])
def test_price_match_route_never_replaces_primary_identity_with_a_generic_display_name(
    publication_api: InMemoryRepository,
    management_runtime_service: ModelRuntimeService,
    upstream: str,
) -> None:
    row = publication_api.models[0]
    row.update(upstream_model_id=upstream, display_name="GPT 5")
    payload = {
        "azure": {
            "models": {
                "gpt-5": {
                    "name": "GPT 5",
                    "cost": {"input": 7, "output": 20},
                    "modalities": {"output": ["text"]},
                }
            }
        }
    }
    management_runtime_service._price_catalog = CompositeCatalog(
        [
            ModelsDevCatalog(fetch=lambda: payload),
        ]
    )
    before = deepcopy(publication_api.models)
    with patch.object(management_runtime_service, "invoke") as invoke:
        response = client.post(
            "/api/v1/model-management/price-match",
            headers={"Origin": "http://localhost:5173"},
            json={
                "runtime_id": str(row["runtime_id"]),
                "model_id": str(row["id"]),
                "names": [upstream],
            },
        )
        invoke.assert_not_called()
    assert response.status_code == 200 and publication_api.models == before
    assert response.json()["model_entry"] is None


def test_price_match_is_owner_only_and_rejects_an_untrusted_origin(
    publication_api: InMemoryRepository,
    management_runtime_service: ModelRuntimeService,
) -> None:
    row = publication_api.models[0]
    values = {"runtime_id": str(row["runtime_id"]), "names": ["gpt-example"], "allow_ai": True}
    with patch.object(management_runtime_service, "invoke") as invoke:
        denied_origin = client.post(
            "/api/v1/model-management/price-match",
            headers={"Origin": "https://untrusted.test"},
            json=values,
        )
        assert denied_origin.status_code == 403
        owner = app.dependency_overrides[require_authenticated_session]()
        app.dependency_overrides[require_authenticated_session] = lambda: replace(
            owner, role="member"
        )
        try:
            denied_member = client.post(
                "/api/v1/model-management/price-match",
                headers={"Origin": "http://localhost:5173"},
                json=values,
            )
            assert denied_member.status_code == 403
        finally:
            app.dependency_overrides[require_authenticated_session] = lambda: owner
        invoke.assert_not_called()


@pytest.mark.parametrize("with_model_id", [False, True])
def test_ai_match_requires_explicit_request_and_uses_the_signed_in_actor(
    publication_api: InMemoryRepository,
    management_runtime_service: ModelRuntimeService,
    with_model_id: bool,
) -> None:
    model = publication_api.models[0]
    model.update(
        is_default=True, enabled=True, capabilities=["chat"],
        model_key="FW GPT 5", upstream_model_id="FW GPT 5", display_name="FW GPT 5",
    )
    next(item for item in publication_api.runtimes if item["id"] == model["runtime_id"])[
        "enabled"
    ] = True
    next(item for item in publication_api.providers if item["id"] == model["provider_id"])[
        "enabled"
    ] = True
    payload = {
        "azure": {
            "name": "Azure",
            "models": {
                "gpt-5": {
                    "name": "GPT 5",
                    "cost": {"input": 7, "output": 20},
                    "canonical_model_id": "openai/gpt-5",
                    "modalities": {"output": ["text"]},
                }
            },
        }
    }
    management_runtime_service._price_catalog = CompositeCatalog(
        [
            ModelsDevCatalog(fetch=lambda: payload),
        ]
    )
    names = ["FW GPT 5", "Customer-supplied alias"]
    values = {
        "runtime_id": str(model["runtime_id"]), "names": names,
        **({"model_id": str(model["id"])} if with_model_id else {}),
    }
    before = deepcopy(publication_api.models)
    with patch.object(
        management_runtime_service,
        "invoke",
        return_value=SimpleNamespace(
            content='{"decision":"match","candidate_id":"models_dev:azure:gpt-5"}',
        ),
    ) as invoke:
        response = client.post(
            "/api/v1/model-management/price-match",
            headers={"Origin": "http://localhost:5173"},
            json=values,
        )
        assert response.json()["requires_ai"] is True
        invoke.assert_not_called()
        matched = client.post(
            "/api/v1/model-management/price-match",
            headers={"Origin": "http://localhost:5173"},
            json={**values, "allow_ai": True},
        )
        assert matched.status_code == 200 and matched.json()["method"] == "ai"
        assert matched.json()["model_entry"]["key"] == "models_dev:azure:gpt-5"
        invoke.assert_called_once()
        request = invoke.call_args.args[0]
        actor = app.dependency_overrides[require_authenticated_session]()
        assert request.metadata.user_id == actor.email
        assert request.metadata.request_source == "model-pricing-match"
        assert request.max_output_tokens == 512
        assert invoke.call_args.kwargs["timeout_ms"] == 15000
        prompt = json.loads(request.messages[-1].content)
        assert all(name in prompt["names"] for name in names)
    assert publication_api.models == before


def _catalog_publication(
    repository: InMemoryRepository, runtime_service: ModelRuntimeService, *, existing: bool,
) -> tuple[dict[str, Any], dict[str, Any]]:
    catalog = CompositeCatalog([StubAzure([
        meter("gpt 4.1 Inp regnl Tokens", 0.002),
        meter("gpt 4.1 Outp regnl Tokens", 0.008),
    ])])
    runtime_service._price_catalog = catalog
    app.dependency_overrides[control_plane_service]()._price_catalog = catalog
    response = client.get(
        "/api/v1/model-management/price-catalog/options",
        params={"model": GPT_41_MODEL.key},
    )
    assert response.status_code == 200
    quote = response.json()["options"][0]
    row = repository.models[0]
    payload: dict[str, Any] = foundry_publication(gateway_id(repository))
    payload["provider"] = {"existing_id": str(row["provider_id"])}
    payload["runtime"] = {
        "foundry_project_endpoint": "https://unit-new.services.ai.azure.com/api/projects/unit",
    }
    if existing:
        runtime = next(item for item in repository.runtimes if item["id"] == row["runtime_id"])
        endpoint = "https://unit.services.ai.azure.com/api/projects/unit"
        runtime["config"].update(
            backend_url=endpoint, project_endpoint=endpoint, auth_strategy="managed_identity",
            managed_identity_resource="https://ai.azure.com", control_plane_managed=True,
        )
        payload["runtime"] = {"existing_id": str(row["runtime_id"])}
    payload["model"].update(
        deployment_name="gpt-4.1", price_source="azure_retail",
        price_reference=quote["reference"],
    )
    return payload, quote


@pytest.mark.parametrize("existing", [False, True])
@pytest.mark.parametrize("valid_digest", [False, True])
def test_catalog_publication_preserves_selected_quote_identity(
    publication_api: InMemoryRepository, management_runtime_service: ModelRuntimeService,
    existing: bool, valid_digest: bool,
) -> None:
    payload, quote = _catalog_publication(
        publication_api, management_runtime_service, existing=existing,
    )
    payload["model"]["price_entry_digest"] = quote["entry_digest"] if valid_digest else "0" * 64
    before = deepcopy(publication_api.gateway_publications)
    response = client.post(
        "/api/v1/model-management/publications",
        headers={"Origin": "http://localhost:5173"}, json=payload,
    )
    assert response.status_code == (202 if valid_digest else 409), response.text
    if not valid_digest:
        assert publication_api.gateway_publications == before


def test_publication_reports_unavailable_catalog_as_service_unavailable(
    publication_api: InMemoryRepository, management_runtime_service: ModelRuntimeService,
) -> None:
    payload, _ = _catalog_publication(
        publication_api, management_runtime_service, existing=True,
    )

    class UnavailableAzure(StubAzure):
        def entry(self, reference: str) -> None:
            raise httpx.ConnectError("Unit catalog unavailable")

    catalog = CompositeCatalog([UnavailableAzure([])])
    management_runtime_service._price_catalog = catalog
    app.dependency_overrides[control_plane_service]()._price_catalog = catalog
    before = deepcopy(publication_api.gateway_publications)
    response = client.post(
        "/api/v1/model-management/publications",
        headers={"Origin": "http://localhost:5173"}, json=payload,
    )
    assert response.status_code == 503
    assert publication_api.gateway_publications == before


def test_owner_price_preview_is_read_only_and_member_is_denied(
    publication_api: InMemoryRepository,
    management_runtime_service: ModelRuntimeService,
) -> None:
    model = publication_api.models[0]
    model.update(price_source="models_dev", price_reference="models_dev:openai:gpt-example")
    management_runtime_service._price_catalog = CompositeCatalog([
        ModelsDevCatalog(fetch=reference_document),
    ])
    before = deepcopy(publication_api.models)
    response = client.post(
        "/api/v1/model-management/price-sync",
        headers={"Origin": "http://localhost:5173"},
        json={"model_ids": [str(model["id"])], "dry_run": True},
    )
    assert response.status_code == 200
    assert response.json()["dry_run"] and response.json()["confirmation_digest"]
    assert "change_reasons" in response.json()["details"][0]
    assert "catalog_price_changed" in response.json()["details"][0]
    assert publication_api.models == before
    owner = app.dependency_overrides[require_authenticated_session]()
    app.dependency_overrides[require_authenticated_session] = lambda: replace(owner, role="member")
    try:
        denied = client.post(
            "/api/v1/model-management/price-sync",
            headers={"Origin": "http://localhost:5173"},
            json={"dry_run": True},
        )
        assert denied.status_code == 403 and publication_api.models == before
    finally:
        app.dependency_overrides[require_authenticated_session] = lambda: owner


@pytest.mark.parametrize(
    ("role", "origin", "upstream", "status", "reference"),
    [
        ("owner", "http://localhost:5173", "gpt-5", 200, "models_dev:openai:gpt-5"),
        ("owner", "http://localhost:5173", "gpt-5-mini", 200, None),
        ("member", "http://localhost:5173", "gpt-5", 403, None),
        ("owner", "https://untrusted.test", "gpt-5", 403, None),
    ],
)
def test_price_match_uses_exact_identity_and_owner_origin(
    publication_api: InMemoryRepository, management_runtime_service: ModelRuntimeService,
    role: str, origin: str, upstream: str, status: int, reference: str | None,
) -> None:
    model = publication_api.models[0]
    model.update(upstream_model_id=upstream, display_name="GPT-5")
    management_runtime_service._price_catalog = CompositeCatalog([ModelsDevCatalog(fetch=document)])
    before = deepcopy(publication_api.models)
    owner = app.dependency_overrides[require_authenticated_session]()
    app.dependency_overrides[require_authenticated_session] = lambda: replace(owner, role=role)
    try:
        with patch.object(management_runtime_service, "invoke") as invoke:
            response = client.post(
                "/api/v1/model-management/price-match", headers={"Origin": origin},
                json={
                    "runtime_id": str(model["runtime_id"]), "model_id": str(model["id"]),
                    "names": [upstream, "GPT-5"],
                },
            )
            invoke.assert_not_called()
    finally:
        app.dependency_overrides[require_authenticated_session] = lambda: owner
    assert response.status_code == status
    if status == 200:
        assert (response.json()["model_entry"] or {}).get("key") == reference
    assert publication_api.models == before


def test_creation_carries_manual_choice_in_the_publication_snapshot(
    publication_api: InMemoryRepository, management_runtime_service: ModelRuntimeService,
) -> None:
    del management_runtime_service
    payload = bedrock_publication(gateway_id(publication_api))
    payload["model"]["price_source"] = "manual"  # type: ignore[index]
    response = client.post(
        "/api/v1/model-management/publications",
        headers={"Origin": "http://localhost:5173"}, json=payload,
    )
    assert response.status_code == 202
    snapshot = publication_api.gateway_publications[-1]["desired_spec"]["bindings"][-1]["model"]
    assert snapshot["price_configuration"]["price_source"] == "manual"


def test_catalog_api_reads_only_the_requested_source(
    publication_api: InMemoryRepository, management_runtime_service: ModelRuntimeService,
) -> None:
    del publication_api

    def forbidden() -> dict[str, object]:
        raise AssertionError("Azure query must not fetch models.dev")

    management_runtime_service._price_catalog = CompositeCatalog([
        ModelsDevCatalog(fetch=forbidden),
        StubAzure([
            meter("4.7 Inp glbl Tokens", 0.002, product="Azure Grok"),
            meter("4.7 Outp glbl Tokens", 0.006, product="Azure Grok"),
        ]),
    ])
    response = client.get(
        "/api/v1/model-management/price-catalog/models",
        params={"q": "grok", "source": "azure_retail"},
    )
    assert response.status_code == 200
    assert [row["source"] for row in response.json()["models"]] == ["azure_retail"]
    assert response.json()["unavailable"] == []
    response = client.get(
        "/api/v1/model-management/price-catalog/models", params={"source": "unknown"},
    )
    assert response.status_code == 422


def test_image_publication_carries_accepted_public_prices_without_paid_probe(
    publication_api: InMemoryRepository, management_runtime_service: ModelRuntimeService,
) -> None:
    from backend.api import control_plane_service
    from tests.backend.model_platform.test_image_publication import image_publication
    from turnstile_core.services.control_plane import GatewayControlPlaneService

    service = GatewayControlPlaneService(
        publication_api, image_generation_enabled=True, apim_principal_id="unit-principal",
    )
    app.dependency_overrides[control_plane_service] = lambda: service
    management_runtime_service._price_catalog = CompositeCatalog([
        ModelsDevCatalog(fetch=image_document),
    ])
    payload = image_publication(publication_api).model_dump(mode="json")
    runtime_id = publication_api.models[0]["runtime_id"]
    runtime = next(item for item in publication_api.runtimes if item["id"] == runtime_id)
    endpoint = "https://unit.services.ai.azure.com/api/projects/unit"
    runtime["config"].update(
        backend_url=endpoint, project_endpoint=endpoint, auth_strategy="managed_identity",
        managed_identity_resource="https://ai.azure.com", control_plane_managed=True,
    )
    payload["provider"] = {"existing_id": str(publication_api.models[0]["provider_id"])}
    payload["runtime"] = {"existing_id": str(runtime_id)}
    payload["model"].update({
        "deployment_name": "gpt-image-2.5-flare", "operation": "image_generation",
        "input_cost_per_million": 5, "output_cost_per_million": 30,
        "cached_cost_per_million": 1.25, "price_source": "models_dev",
        "price_reference": "models_dev:azure:gpt-image-2.5-flare",
    })
    response = client.post(
        "/api/v1/model-management/publications",
        headers={"Origin": "http://localhost:5173"}, json=payload,
    )
    assert response.status_code == 202, response.text
    snapshot = publication_api.gateway_publications[-1]["desired_spec"]["bindings"][-1]["model"]
    assert snapshot["price_configuration"]["price_source"] == "models_dev"
    assert snapshot["price_configuration"]["price_reference"] == (
        "models_dev:azure:gpt-image-2.5-flare"
    )
    assert snapshot["output_cost_per_million"] == 30


def test_price_preview_route_returns_both_context_schedules_without_scalar_replacement(
    publication_api: InMemoryRepository,
    management_runtime_service: ModelRuntimeService,
) -> None:
    row = publication_api.models[0]
    tiered = context_model()
    row.update(
        tiered.model_dump(
            mode="python",
            include={
                "price_source",
                "price_reference",
                "context_price_tiers",
                "input_cost_per_million",
                "output_cost_per_million",
                "cached_cost_per_million",
                "cache_write_cost_per_million",
            },
        )
    )
    before = deepcopy(publication_api.models)
    proposed = [tier.model_copy(deep=True) for tier in tiered.context_price_tiers]
    proposed[1].list_prices.output = 11.5
    proposed[1].output_price_per_million = 11.5
    with patch("turnstile_core.pricing.sync.resolve_context_prices", return_value=proposed):
        response = client.post(
            "/api/v1/model-management/price-sync",
            headers={"Origin": "http://localhost:5173"},
            json={"model_ids": [str(row["id"])], "dry_run": True},
        )
    assert response.status_code == 200
    detail = response.json()["details"][0]
    assert len(detail["current_context_price_tiers"]) == 2
    assert len(detail["proposed_context_price_tiers"]) == 2
    assert detail["current_context_price_tiers"][0]["max_input_tokens"] == 1000
    assert detail["proposed_context_price_tiers"][1]["output_price_per_million"] == 11.5
    assert detail["catalog_price_changed"] is True
    assert detail["change_reasons"] == ["catalog_price_changed"]
    assert detail["current_prices"] is None and detail["proposed_prices"] is None
    assert publication_api.models == before
