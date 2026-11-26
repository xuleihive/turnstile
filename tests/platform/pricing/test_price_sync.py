"""What the sync decides, and what it refuses to decide.

A wrong rate here is silent -- the dashboard renders, the bill adds up, and nobody notices for
weeks. So most of these cases are about *not* writing.

The last two are contract tests: the in-memory repository stands in for PostgreSQL in every
other test in this suite, so wherever the two disagree, the suite agrees with the fake.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any
from unittest.mock import Mock, patch
from uuid import UUID, uuid4

import pytest

from turnstile_core.domain.runtime_models import (
    ManagedModel,
    PendingListPrice,
    PriceSource,
    PriceSyncStatus,
    StoredContextPriceTier,
)
from turnstile_core.persistence.in_memory_registry import InMemoryRegistryRepositoryMixin
from turnstile_core.pricing.catalog import CatalogEntry, CompositeCatalog
from turnstile_core.pricing.sync import plan_price_sync, price_sync_changes

REFERENCE = "azure_retail:Azure OpenAI:gpt 4.1 mini:Global:*"


class StubCatalog(CompositeCatalog):
    """Answers one reference, and can be told to fail the way a network source fails."""

    def __init__(self, entry: CatalogEntry | None, *, raises: bool = False) -> None:
        self._entry = entry
        self._raises = raises
        self.lookups: list[str] = []

    def for_sync(
        self, references: Sequence[str], *, sources: Iterable[PriceSource] = (),
    ) -> StubCatalog:
        return self

    def lookup(self, reference: str) -> CatalogEntry | None:
        self.lookups.append(reference)
        if self._raises:
            raise TimeoutError("price API unreachable")
        return self._entry if reference == REFERENCE else None


def entry(
    input_per_million: float = 0.40,
    output_per_million: float = 1.60,
    cached_per_million: float | None = 0.10,
) -> CatalogEntry:
    return CatalogEntry(
        reference=REFERENCE,
        label="gpt 4.1 mini",
        source=PriceSource.AZURE_RETAIL,
        input_per_million=input_per_million,
        output_per_million=output_per_million,
        cached_per_million=cached_per_million,
        cache_write_per_million=None,
    )


def model(**overrides: Any) -> ManagedModel:
    base: dict[str, Any] = {
        "id": uuid4(),
        "provider_id": uuid4(),
        "runtime_id": uuid4(),
        "model_key": "gpt-4.1-mini",
        "display_name": "gpt 4.1 mini",
        "provider_name": "Foundry",
        "runtime_name": "connection",
        "family_key": "generic",
        "upstream_model_id": "gpt-4.1-mini",
        "price_source": PriceSource.AZURE_RETAIL,
        "price_reference": REFERENCE,
        "created_at": datetime.now(UTC),
        "updated_at": datetime.now(UTC),
    }
    return ManagedModel.model_validate(base | overrides)


def only(summary: Any) -> Any:
    assert len(summary.updates) == 1, summary.updates
    return summary.updates[0]


# ------------------------------------------------------------------------------------------
# The arithmetic
# ------------------------------------------------------------------------------------------


def context_model() -> ManagedModel:
    return model(context_price_tiers=[StoredContextPriceTier(
        key=f"tier-{index}", label=f"Tier {index}",
        reference=f"azure_retail:Unit:meter-{index}:Global:*",
        min_input_tokens=0 if index == 0 else 1001,
        max_input_tokens=1000 if index == 0 else None,
        input_price_per_million=2 + index, output_price_per_million=10 + index,
        cached_price_per_million=0.2, cache_write_price_per_million=1.0,
        list_prices=PendingListPrice(input=2 + index, output=10 + index, cached=0.2, cache_write=1),
    ) for index in range(2)])


@pytest.mark.parametrize("bucket", ["input", "output", "cached", "cache_write"])
def test_preview_reasons_compare_every_catalog_bucket_before_discount(bucket: str) -> None:
    current = model(
        list_input_cost_per_million=0.4, list_output_cost_per_million=1.6,
        list_cached_cost_per_million=0.1, list_cache_write_cost_per_million=0.2,
        input_cost_per_million=0.36, output_cost_per_million=1.44,
        cached_cost_per_million=0.09, cache_write_cost_per_million=0.18,
        effective_discount_percent=90,
    )
    proposed = PendingListPrice(input=0.4, output=1.6, cached=0.1, cache_write=0.2)
    assert price_sync_changes(current, proposed, None) == ([], False)
    setattr(proposed, bucket, getattr(proposed, bucket) * 1.05)
    assert price_sync_changes(current, proposed, None) == (["catalog_price_changed"], True)
    current.list_input_cost_per_million = None
    assert price_sync_changes(current, proposed, None)[1] is None


@pytest.mark.parametrize("kind", ["metadata", "rules", "reference", "tiers", "all", "unknown"])
def test_context_preview_reasons_ignore_metadata_but_preserve_independent_changes(
    kind: str,
) -> None:
    from turnstile_core.domain.models import PriceCatalogRuleSource

    current = context_model()
    for tier in current.context_price_tiers:
        tier.input_range_source = PriceCatalogRuleSource(
            rule_id="unit-rule", revision="first", verified_on="2026-11-09",
        )
    updated = [tier.model_copy(deep=True) for tier in current.context_price_tiers]
    expected: list[str] = []
    catalog_changed: bool | None = False
    if kind == "metadata":
        updated[0].label = "Refreshed label"
        assert updated[0].input_range_source is not None
        updated[0].input_range_source.verified_on = "2026-11-10"
        updated[0].input_range_source.revision = "later-observation"
    if kind in {"rules", "all"}:
        updated[0].max_input_tokens = 900
        updated[1].min_input_tokens = 901
        expected.append("pricing_rule_changed")
    if kind == "reference":
        updated[0].reference += "different"
        expected.append("pricing_rule_changed")
    if kind == "tiers":
        updated = updated[:1]
        expected.append("pricing_rule_changed")
        catalog_changed = None
    if kind == "all":
        current.effective_discount_percent = 90
        assert updated[0].list_prices.cache_write is not None
        updated[0].list_prices.cache_write *= 1.05
        expected = ["catalog_price_changed", *expected, "discount_pending"]
        catalog_changed = True
    if kind == "unknown":
        current.context_price_tiers[0].list_prices.input = None
        catalog_changed = None
    assert price_sync_changes(current, None, updated) == (expected, catalog_changed)
    with patch("turnstile_core.pricing.sync.resolve_context_prices", return_value=updated):
        update = only(plan_price_sync([current], Mock(spec=CompositeCatalog)))
    assert (update.status is PriceSyncStatus.REVIEW_NEEDED) == (
        kind in {"rules", "reference", "tiers", "all", "unknown"}
    )


def test_context_sync_updates_every_tier_without_flattening_the_prices() -> None:
    current = context_model()
    updated = [tier.model_copy(deep=True) for tier in current.context_price_tiers]
    for tier in updated:
        assert tier.list_prices.input is not None
        tier.list_prices.input *= 1.05
        tier.input_price_per_million *= 1.05
    with patch("turnstile_core.pricing.sync.resolve_context_prices", return_value=updated):
        change = only(plan_price_sync([current], Mock(spec=CompositeCatalog)))
    assert change.writes
    assert change.context_price_tiers == [tier.model_dump(mode="json") for tier in updated]
    assert change.input_cost_per_million is None
    assert change.expected_context_price_tiers == [
        tier.model_dump(mode="json") for tier in current.context_price_tiers
    ]


@pytest.mark.parametrize("kind", ["price", "threshold", "unavailable"])
def test_context_sync_holds_the_whole_schedule_on_price_or_rule_changes(kind: str) -> None:
    current = context_model()
    updated = [tier.model_copy(deep=True) for tier in current.context_price_tiers]
    if kind == "price":
        updated[1].list_prices.output = 100
    if kind == "threshold":
        updated[0].max_input_tokens = 900
        updated[1].min_input_tokens = 901
    with patch(
        "turnstile_core.pricing.sync.resolve_context_prices", return_value=updated,
    ) as resolve:
        if kind == "unavailable":
            resolve.side_effect = TimeoutError("offline")
        first = only(plan_price_sync([current], Mock(spec=CompositeCatalog)))
        second = only(plan_price_sync([current], Mock(spec=CompositeCatalog)))
    assert not first.writes and not second.writes
    expected = PriceSyncStatus.STALE if kind == "unavailable" else PriceSyncStatus.REVIEW_NEEDED
    assert first.status is expected
    if kind != "unavailable":
        assert first.pending_context_price_tiers == [
            tier.model_dump(mode="json") for tier in updated
        ]
    assert current.context_price_tiers[0].max_input_tokens == 1000
    assert current.context_price_tiers[1].list_prices.output == 11


def test_the_charged_rate_is_the_list_price_times_the_discount() -> None:
    update = only(plan_price_sync([model(effective_discount_percent=90)], StubCatalog(entry())))
    assert update.status is PriceSyncStatus.OK
    assert update.writes is True
    assert update.list_input_cost_per_million == pytest.approx(0.40)
    assert update.input_cost_per_million == pytest.approx(0.36)
    assert update.output_cost_per_million == pytest.approx(1.44)
    assert update.cached_cost_per_million == pytest.approx(0.09)


def test_no_discount_charges_the_list_price() -> None:
    update = only(plan_price_sync([model()], StubCatalog(entry())))
    assert update.input_cost_per_million == pytest.approx(0.40)


def test_a_bucket_the_vendor_does_not_publish_stays_empty() -> None:
    """Not zero. Zero is a price, and it would quietly stop charging for cache writes."""
    update = only(
        plan_price_sync(
            [model(effective_discount_percent=66)],
            StubCatalog(entry(cached_per_million=None)),
        )
    )
    assert update.cached_cost_per_million is None
    assert update.cache_write_cost_per_million is None


# ------------------------------------------------------------------------------------------
# The refusals
# ------------------------------------------------------------------------------------------


def test_a_model_priced_by_hand_is_not_touched_at_all() -> None:
    """The contract that lets this ship without disturbing anyone's existing rates."""
    catalog = StubCatalog(entry())
    summary = plan_price_sync(
        [model(price_source=PriceSource.MANUAL, price_reference=None)], catalog
    )
    assert summary.updates == ()
    assert catalog.lookups == [], "a manual model should not even be looked up"


def test_a_reference_that_resolves_to_nothing_keeps_the_current_rates() -> None:
    update = only(plan_price_sync([model(price_reference="azure_retail:gone:x:Global:*")],
                                  StubCatalog(entry())))
    assert update.status is PriceSyncStatus.UNMAPPED
    assert update.writes is False
    assert update.input_cost_per_million is None


def test_a_source_that_cannot_be_read_keeps_the_current_rates() -> None:
    update = only(plan_price_sync([model()], StubCatalog(entry(), raises=True)))
    assert update.status is PriceSyncStatus.STALE
    assert update.writes is False


def test_an_entry_missing_half_its_price_is_not_used() -> None:
    update = only(plan_price_sync([model()], StubCatalog(entry(output_per_million=None))))  # type: ignore[arg-type]
    assert update.status is PriceSyncStatus.UNMAPPED
    assert update.writes is False


def test_a_list_price_that_jumped_waits_for_a_person() -> None:
    """A parser reading the wrong column looks exactly like a repricing. Stop for both."""
    update = only(
        plan_price_sync(
            [model(list_input_cost_per_million=0.40, effective_discount_percent=90)],
            StubCatalog(entry(input_per_million=4.0)),
        )
    )
    assert update.status is PriceSyncStatus.REVIEW_NEEDED
    assert update.writes is False
    assert update.input_cost_per_million is None
    assert update.pending_list_price == {
        "input": 4.0, "output": 1.60, "cached": 0.10, "cache_write": None,
    }, "the figure is still reported, so a person can see what it wants to become"
    assert update.list_input_cost_per_million is None, (
        "but it must not reach the accepted baseline, or the next run compares it with itself"
    )


def test_a_price_held_for_review_is_still_held_on_the_next_run() -> None:
    """The first version marked the jump, then moved the baseline to the unapproved figure.

    The second run then measured 4 against 4, found no drift, and charged the discounted price
    that nobody had approved. A threshold that approves itself on the second attempt is not a
    threshold, so the baseline only moves when a run actually accepts the price.
    """
    catalog = StubCatalog(entry(input_per_million=4.0))
    priced = model(list_input_cost_per_million=0.40, effective_discount_percent=90)

    first = only(plan_price_sync([priced], catalog))
    assert first.status is PriceSyncStatus.REVIEW_NEEDED

    # The registry after the first run: baseline untouched, proposal recorded.
    after_first = model(
        id=priced.id,
        list_input_cost_per_million=first.list_input_cost_per_million or 0.40,
        effective_discount_percent=90,
    )
    second = only(plan_price_sync([after_first], catalog))
    assert second.status is PriceSyncStatus.REVIEW_NEEDED, (
        "the same unapproved price must stop the second run exactly as it stopped the first"
    )
    assert second.writes is False


@pytest.mark.parametrize(
    ("moved", "label"),
    [
        ({"output_per_million": 16.0}, "输出价"),
        ({"cached_per_million": 1.0}, "缓存读取价"),
    ],
)
def test_any_bucket_moving_far_enough_waits_for_a_person(
    moved: dict[str, float], label: str
) -> None:
    """Checking only the input rate let an output price triple with nobody asked."""
    update = only(
        plan_price_sync(
            [model(list_input_cost_per_million=0.40, list_output_cost_per_million=1.60,
                   list_cached_cost_per_million=0.10, effective_discount_percent=90)],
            StubCatalog(entry(**moved)),
        )
    )
    assert update.status is PriceSyncStatus.REVIEW_NEEDED
    assert update.writes is False
    assert label in (update.message or "")


def test_a_source_read_only_in_part_keeps_the_rates_it_cannot_confirm() -> None:
    """Page 2 of the price feed fails. Page 1 carried input and output; cached lived on page 2.

    Writing what arrived would set the cached rate to NULL -- indistinguishable from a vendor
    that does not publish one -- and the billing path would silently start charging cached
    tokens at the full input rate.
    """
    partial = entry(cached_per_million=None)
    update = only(
        plan_price_sync(
            [model(cached_cost_per_million=0.45, effective_discount_percent=90)],
            StubCatalog(replace(partial, complete=False)),
        )
    )
    assert update.status is PriceSyncStatus.STALE
    assert update.writes is False
    assert update.cached_cost_per_million is None
    assert "只读到一部分" in (update.message or "")


def test_an_ordinary_repricing_passes_unattended() -> None:
    update = only(
        plan_price_sync(
            [model(list_input_cost_per_million=0.40, effective_discount_percent=90)],
            StubCatalog(entry(input_per_million=0.44)),
        )
    )
    assert update.status is PriceSyncStatus.OK
    assert update.input_cost_per_million == pytest.approx(0.396)


@pytest.mark.parametrize("previous,current", [(None, 0.1), (0.1, None), (0.0, 0.1)])
def test_sync_reviews_added_removed_and_previously_free_buckets(
    previous: float | None, current: float | None,
) -> None:
    update = only(plan_price_sync([
        model(list_input_cost_per_million=0.4, list_output_cost_per_million=1.6,
              list_cached_cost_per_million=previous),
    ], StubCatalog(entry(cached_per_million=current))))
    assert update.status is PriceSyncStatus.REVIEW_NEEDED and not update.writes


def test_flat_sync_cannot_replace_a_price_with_only_one_context_tier() -> None:
    update = only(plan_price_sync([model()], StubCatalog(replace(
        entry(), label="Future model ShortCo Std",
    ))))
    assert update.status is PriceSyncStatus.REVIEW_NEEDED and not update.writes


def test_drift_is_measured_against_the_list_price_not_the_charged_rate() -> None:
    """Otherwise changing a discount would read as a suspicious price move and block itself."""
    update = only(
        plan_price_sync(
            [model(list_input_cost_per_million=0.40, input_cost_per_million=0.36,
                   effective_discount_percent=20)],
            StubCatalog(entry(input_per_million=0.40)),
        )
    )
    assert update.status is PriceSyncStatus.OK
    assert update.input_cost_per_million == pytest.approx(0.08)


def test_only_narrows_the_run_to_the_models_asked_for() -> None:
    wanted, other = model(), model()
    summary = plan_price_sync([wanted, other], StubCatalog(entry()), only=[wanted.id])
    assert [update.model_id for update in summary.updates] == [wanted.id]


# ------------------------------------------------------------------------------------------
# Repository contract: the fake has to answer the same question as the database
# ------------------------------------------------------------------------------------------


class Registry(InMemoryRegistryRepositoryMixin):
    def __init__(self, runtimes: list[dict[str, Any]], models: list[dict[str, Any]]) -> None:
        self.gateways = []
        self.providers = []
        self.runtimes = runtimes
        self.models = models
        self.gateway_publications = []
        self.effective_gateway_releases = {}


def registry_with(model_discount: float | None, runtime_discount: float | None) -> Registry:
    runtime_id = uuid4()
    return Registry(
        runtimes=[{"id": runtime_id, "provider_id": uuid4(),
                   "price_discount_percent": runtime_discount}],
        models=[{"id": uuid4(), "runtime_id": runtime_id, "model_key": "m",
                 "price_source": "azure_retail", "price_reference": REFERENCE,
                 "price_discount_percent": model_discount}],
    )


def sync_result(model_id: UUID, **overrides: Any) -> dict[str, Any]:
    """A planned write, carrying the configuration it was planned against."""
    planned: dict[str, Any] = {
        "model_id": model_id, "writes": True, "status": "ok", "message": None,
        "input_cost_per_million": 0.36, "output_cost_per_million": 1.44,
        "cached_cost_per_million": 0.09, "cache_write_cost_per_million": None,
        "list_input_cost_per_million": 0.40, "list_output_cost_per_million": 1.60,
        "list_cached_cost_per_million": 0.10, "list_cache_write_cost_per_million": None,
        "pending_list_price": None,
        "expected_source": "azure_retail", "expected_reference": REFERENCE,
        "expected_discount_percent": 90,
        "expected_list_prices": {
            "list_input_cost_per_million": None, "list_output_cost_per_million": None,
            "list_cached_cost_per_million": None, "list_cache_write_cost_per_million": None,
        },
        "expected_context_price_tiers": [],
    }
    planned.update(overrides)
    return planned


@pytest.mark.parametrize(
    ("model_discount", "runtime_discount", "expected"),
    [
        (None, 90, 90),   # inherited from the connection -- the usual case
        (66, 90, 66),     # the model overrides its connection
        (None, None, None),  # nobody set one: list price
        (66, None, 66),
    ],
)
def test_the_fake_resolves_the_discount_the_way_the_query_does(
    model_discount: float | None, runtime_discount: float | None, expected: float | None
) -> None:
    registry = registry_with(model_discount, runtime_discount)
    assert registry.registry()["models"][0]["effective_discount_percent"] == expected


def test_a_sync_result_lands_on_the_model_the_fake_reports() -> None:
    registry = registry_with(None, 90)
    model_id: UUID = registry.models[0]["id"]
    written = registry.apply_model_price_sync([sync_result(model_id)])
    assert written == 1
    stored = registry.registry()["models"][0]
    assert stored["input_cost_per_million"] == pytest.approx(0.36)
    assert stored["list_input_cost_per_million"] == pytest.approx(0.40)
    assert stored["price_sync_status"] == "ok"


@pytest.mark.parametrize(
    ("edit", "what_changed"),
    [
        ({"price_source": "manual", "price_reference": None, "input_cost_per_million": 7.0},
         "切回手工并自己填了单价"),
        ({"price_reference": "azure_retail:Azure OpenAI:gpt 4.1:Global:*"},
         "改指向了另一个价目条目"),
        ({"price_discount_percent": 50}, "改了这个模型的折扣"),
    ],
)
def test_a_result_planned_before_an_edit_does_not_land_after_it(
    edit: dict[str, Any], what_changed: str
) -> None:
    """The sync reads every model, talks to a price feed over the network, then writes.

    Someone opening the model in that window and saving is not a race anyone can see: the write
    lands on a row that no longer means what the plan assumed, and the rate it leaves behind is
    one nobody chose. `manual` with a synced rate on it is the worst version -- the screen says
    the number was typed by a person.
    """
    registry = registry_with(None, 90)
    model = registry.models[0]
    model["input_cost_per_million"] = 7.0
    planned = sync_result(model["id"])

    model.update(edit)  # the person saves while the sync is still out on the network

    written = registry.apply_model_price_sync([planned])

    assert written == 0, what_changed
    stored = registry.registry()["models"][0]
    assert stored["input_cost_per_million"] == pytest.approx(
        edit.get("input_cost_per_million", 7.0)
    ), "the rate the person is looking at has to survive"
    assert stored.get("price_sync_status") is None, (
        "do not stamp an old result on new configuration"
    )


def test_an_unchanged_configuration_still_lets_the_write_through() -> None:
    """The guard has to be narrow enough to be invisible in the normal case."""
    registry = registry_with(None, 90)
    written = registry.apply_model_price_sync([sync_result(registry.models[0]["id"])])
    assert written == 1


@pytest.mark.parametrize("writes", [False, True])
def test_sync_result_cannot_overwrite_a_newly_accepted_baseline(writes: bool) -> None:
    registry = registry_with(None, 90)
    current = registry.models[0]
    planned = sync_result(
        current["id"], writes=writes, status="ok" if writes else "review_needed",
        pending_list_price={"input": 99},
    )
    current["list_input_cost_per_million"] = 0.7
    current["pending_list_price"] = {"input": 0.8}
    assert registry.apply_model_price_sync([planned]) == 0
    assert current["list_input_cost_per_million"] == 0.7
    assert current["pending_list_price"] == {"input": 0.8}
    assert current["price_sync_status"] == "superseded"


def test_accepting_a_price_clears_the_proposal_waiting_on_it() -> None:
    registry = registry_with(None, 90)
    model = registry.models[0]
    model["pending_list_price"] = {"input": 4.0, "output": 16.0,
                                   "cached": None, "cache_write": None}
    registry.apply_model_price_sync([sync_result(model["id"])])
    assert registry.registry()["models"][0]["pending_list_price"] is None


def test_a_run_that_could_not_read_the_source_leaves_the_proposal_standing() -> None:
    """Forgetting what is waiting for review because the next run timed out loses the ask."""
    registry = registry_with(None, 90)
    model = registry.models[0]
    model["pending_list_price"] = {"input": 4.0, "output": 16.0,
                                   "cached": None, "cache_write": None}
    registry.apply_model_price_sync([
        sync_result(model["id"], writes=False, status="stale", message="读不到",
                    pending_list_price=None),
    ])
    stored = registry.registry()["models"][0]
    assert stored["pending_list_price"] == {"input": 4.0, "output": 16.0,
                                            "cached": None, "cache_write": None}


def test_a_skipped_sync_records_the_reason_without_moving_the_rates() -> None:
    registry = registry_with(None, 90)
    registry.models[0]["input_cost_per_million"] = 1.2345
    registry.apply_model_price_sync([
        sync_result(registry.models[0]["id"], writes=False, status="unmapped", message="找不到"),
    ])
    stored = registry.registry()["models"][0]
    assert stored["input_cost_per_million"] == pytest.approx(1.2345)
    assert stored["price_sync_status"] == "unmapped"
    assert stored["price_sync_message"] == "找不到"
