from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import time
from collections.abc import Iterator
from pathlib import Path
from threading import Thread
from typing import Any
from urllib.parse import quote, unquote, urlencode
from urllib.request import Request, urlopen
from uuid import UUID

LOG_PATH = Path("/tmp/turnstile-envoy/usage.jsonl")
EVENT_HUB_RESOURCE = "https://eventhubs.azure.net/"


def _text(row: dict[str, Any], key: str, default: str = "unattributed") -> str:
    value = row.get(key)
    return str(value) if value not in (None, "", "-") else default


def _display_text(row: dict[str, Any], key: str) -> str:
    value = _text(row, key)
    if _text(row, "display_metadata_encoding", "") == "percent-v1":
        return unquote(value, encoding="utf-8", errors="strict")
    return value


def _number(row: dict[str, Any], key: str) -> int:
    value = row.get(key)
    return int(float(value)) if value not in (None, "", "-") else 0


def _exact_counter(row: dict[str, Any], key: str, *, optional: bool = False) -> int:
    value = row.get(key)
    if optional and value in (None, "", "-"):
        return 0
    if value is None or type(value) not in {int, float, str}:
        raise ValueError("Usage counter is not numeric")
    if isinstance(value, str):
        if not re.fullmatch(r"[0-9]+", value):
            raise ValueError("Usage counter is not an integer")
        value = int(value)
    if not 0 <= value <= 2**53 - 1 or int(value) != value:
        raise ValueError("Usage counter exceeds exact metadata precision")
    return int(value)


def _observer_identity(row: dict[str, Any]) -> dict[str, Any]:
    gateway_profile_id = UUID(row["gateway_profile_id"])
    context_fields = {
        name: _text(row, name, "") for name in (
            "native_gateway_id", "native_gateway_instance_id", "apim_service_id",
            "apim_region", "api_revision",
        )
    }
    if not all(context_fields.values()):
        raise ValueError("Execution usage requires complete Gateway context")
    managed = _text(row, "gateway_is_managed", "").casefold()
    if managed not in {"true", "false"}:
        raise ValueError("Execution usage requires trusted Gateway management state")
    identity_parts = [
        str(gateway_profile_id), context_fields["apim_service_id"].strip().casefold(),
        context_fields["native_gateway_id"].strip().casefold(),
        _text(row, "correlation_id", "").strip().casefold(),
    ]
    if not all(identity_parts):
        raise ValueError("Execution usage identity requires complete APIM context")
    canonical = ".".join(base64.b64encode(value.encode()).decode() for value in identity_parts)
    usage_id = "turnstile-v2-" + hashlib.sha256(canonical.encode()).hexdigest()
    if row.get("usage_id") != usage_id:
        raise ValueError("Execution usage identity does not match its Gateway context")
    return {
        "event_schema_version": 2, "id": usage_id, "usage_id": usage_id,
        **context_fields, "gateway_is_managed": managed == "true",
        "usage_event_source": "observer",
        "gateway_profile_id": str(gateway_profile_id),
        "apim_subscription_id": _text(row, "apim_subscription_id", "") or None,
        "application_actor_type": _text(row, "application_actor_type", "") or None,
        "application_actor_id": _text(row, "application_actor_id", "") or None,
    }


def _responses_stream(row: dict[str, Any]) -> bool:
    return (
        row.get("api_format") == "openai_responses"
        and _text(row, "response_content_type", "").split(";", 1)[0].strip().lower()
        == "text/event-stream"
    )


def _measured_usage(
    row: dict[str, Any], result: dict[str, Any], input_tokens: int, read: int,
    write: int, output_tokens: int, total_tokens: int,
) -> None:
    from turnstile_core.domain.budget_completion import validate_completion

    evidence = validate_completion({
        "source": "observer", "observed_at": row["timestamp"],
        "input_tokens": input_tokens, "cached_tokens": read + write, "cache_write_tokens": write,
        "output_tokens": output_tokens, "total_tokens": total_tokens,
    })
    result.update(
        input_tokens=evidence["input_tokens"], cached_tokens=evidence["cached_tokens"],
        cache_write_tokens=evidence["cache_write_tokens"], output_tokens=evidence["output_tokens"],
        tokens_consumed=evidence["total_tokens"], estimated=False,
        ingest_error=None, usage_complete=True,
        runtime_authoritative=(
            _text(row, "pool_runtime", "") not in {"", "unattributed"}
            or _text(row, "pool_deployment", "") not in {"", "unattributed"}
        ),
    )


def _responses_evidence(row: dict[str, Any]) -> dict[str, Any]:
    from turnstile_core.domain.budget_completion import safe_provider_error_code

    result: dict[str, Any] = {
        **_observer_identity(row), "provider_outcome": "unknown", "provider_error_code": None,
        "verified_stream_total": None, "stream_started_at": row["timestamp"],
        "input_tokens": None, "cached_tokens": None, "cache_write_tokens": None,
        "output_tokens": None, "tokens_consumed": None, "estimated": True,
        "usage_complete": False, "ingest_error": "stream_usage_breakdown_unavailable",
        "runtime_authoritative": False,
    }
    event, status = row.get("responses_event"), row.get("responses_status")
    if event == "error":
        result["provider_outcome"] = "failed"
        result["provider_error_code"] = (
            safe_provider_error_code(row.get("responses_error"))
            or safe_provider_error_code(row.get("responses_root_code"))
        )
        if status != "failed":
            return result
    elif status not in {"completed", "incomplete", "failed"} or event != f"response.{status}":
        if row.get("response_flags") not in {None, "", "-"}:
            result["provider_outcome"] = "interrupted"
        return result
    result["provider_outcome"] = status
    if event == "response.failed":
        result["provider_error_code"] = safe_provider_error_code(row.get("responses_error"))
    try:
        prompt = (_exact_counter(row, "responses_input")
                  if row.get("responses_input") not in (None, "", "-") else None)
        output = (_exact_counter(row, "responses_output")
                  if row.get("responses_output") not in (None, "", "-") else None)
        known = (prompt or 0) + (output or 0)
        if row.get("responses_total") in (None, "", "-"):
            if prompt is None or output is None or known > 2**53 - 1:
                return result
            total = known
        else:
            total = _exact_counter(row, "responses_total")
        if known > total or (prompt is not None and output is not None and known != total):
            return result
        read = (_exact_counter(row, "responses_cache_read")
                if row.get("responses_cache_read") not in (None, "", "-") else None)
        write = _exact_counter(row, "responses_cache_write", optional=True)
        if (read or 0) + write > (prompt if prompt is not None else total - (output or 0)):
            return result
        result["verified_stream_total"] = total
        if prompt is None or output is None or read is None:
            return result
        write = _exact_counter(
            row, "responses_cache_write",
            optional=row.get("provider") in {"openai", "microsoft_foundry"},
        )
        _measured_usage(row, result, prompt - read - write, read, write, output, total)
    except (KeyError, TypeError, ValueError, OverflowError):
        pass
    return result


def _execution_usage(row: dict[str, Any]) -> dict[str, Any]:
    from turnstile_core.domain.budget_completion import (
        exact_integer,
        exact_usd_amount,
        normalized_identity,
        usd_completion_charge,
    )

    encoded = row.get("budget_execution")
    if not isinstance(encoded, str) or not 1 <= len(encoded) <= 16384:
        raise ValueError("Execution receipt header is invalid")
    receipts = json.loads(base64.b64decode(encoded, validate=True).decode("utf-8"))
    if not isinstance(receipts, list) or not 1 <= len(receipts) <= 2:
        raise ValueError("Execution requires bounded admission receipts")
    seen: set[str] = set()
    for receipt in receipts:
        if not isinstance(receipt, dict):
            raise ValueError("Execution receipt must be an object")
        mode = receipt.get("budget_mode", "tokens")
        fields = {"identity", "epoch", "reserved_tokens"}
        if mode == "usd":
            fields.update({"budget_mode", "reserved_usd", "price_snapshot"})
        elif "budget_mode" in receipt:
            fields.add("budget_mode")
        if mode not in {"tokens", "usd"} or set(receipt) != fields:
            raise ValueError("Execution receipt fields do not match its budget mode")
        identity = normalized_identity(receipt["identity"])
        UUID(receipt["epoch"])
        if exact_integer(receipt["reserved_tokens"]) == 0:
            raise ValueError("Execution receipt must reserve tokens")
        if mode == "usd":
            exact_usd_amount(receipt["reserved_usd"])
            projection = receipt["price_snapshot"]
            if (not isinstance(projection, dict)
                    or projection.get("model_id") != identity["model_id"]):
                raise ValueError("USD receipt price belongs to another model")
            usd_completion_charge(projection, {
                "input_tokens": 0, "cached_tokens": 0,
                "cache_write_tokens": 0, "output_tokens": 0,
            })
        scope = identity["scope"]
        if (scope["scope_type"] in seen or any(identity[field] != row.get(field) for field in (
                "gateway_profile_id", "native_gateway_id", "correlation_id", "model_id",
        )) or (scope["scope_type"] == "person" and scope["scope_id"] != row.get("user_id"))):
            raise ValueError("Execution receipt differs from trusted request metadata")
        seen.add(scope["scope_type"])
    result: dict[str, Any] = {
        **_observer_identity(row), "budget_execution": receipts, "usage_complete": False,
        "application_admission": "ok", "budget_admission": "ok",
        "input_tokens": None, "cached_tokens": None, "cache_write_tokens": None,
        "output_tokens": None, "tokens_consumed": None, "estimated": True,
        "ingest_error": "budget_usage_incomplete", "runtime_authoritative": False,
    }
    if _responses_stream(row):
        try:
            code = _exact_counter(row, "response_code")
        except (KeyError, TypeError, ValueError, OverflowError):
            return result
        if 200 <= code < 300:
            stream = _responses_evidence(row)
            if not stream["usage_complete"]:
                stream["ingest_error"] = "budget_usage_incomplete"
            return {**result, **stream}
    return _complete_scalar_usage(row, result)


def _complete_scalar_usage(row: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
    try:
        code = _exact_counter(row, "response_code")
        if (not 200 <= code < 300
                or row.get("response_flags") not in {"", "-"}):
            return result
        api_format = _text(row, "api_format")
        streamed = "text/event-stream" in _text(row, "response_content_type", "").lower()
        if api_format == "anthropic_messages":
            terminal = (row.get("last_event_type") == "message_stop" if streamed else
                        row.get("response_type") == "message"
                        and row.get("stop_reason") not in (None, "", "-"))
        elif api_format == "openai_responses":
            terminal = not streamed and row.get("response_status") in {"completed", "incomplete"}
        else:
            terminal = api_format == "openai_chat"
        if not terminal:
            return result
        prompt = _exact_counter(row, "prompt_tokens")
        output = _exact_counter(row, "output_tokens")
        cache_key = ("cache_read_tokens" if row.get("cache_read_tokens") not in (None, "", "-")
                     else "cache_read_tokens_fallback")
        read = _exact_counter(row, cache_key, optional=api_format != "anthropic_messages")
        write = _exact_counter(
            row, "cache_write_tokens", optional=api_format != "anthropic_messages",
        )
        cached = read + write
        input_tokens = prompt if api_format == "anthropic_messages" else prompt - cached
        total = input_tokens + cached + output
        if api_format != "anthropic_messages" and _exact_counter(row, "total_tokens") != total:
            return result
        _measured_usage(row, result, input_tokens, read, write, output, total)
    except (KeyError, TypeError, ValueError, OverflowError):
        pass
    return result


def normalize_access_row(row: dict[str, Any]) -> dict[str, Any] | None:
    # The local 403 route rejects the request before any trusted upstream dispatch.
    if (row.get("response_code_details") == "direct_response"
            and _number(row, "response_code") == 403):
        return None
    request_id = _text(row, "request_id", "")
    execution = (_execution_usage(row)
                 if row.get("budget_execution") not in (None, "", "-") else None)
    if execution is None and request_id and _responses_stream(row):
        if not 200 <= _number(row, "response_code") < 300 or not _text(row, "usage_id", ""):
            return None
        execution = _responses_evidence(row)
    elif (
        execution is None and request_id and row.get("api_format") == "openai_responses"
        and _text(row, "usage_id", "") and row.get("response_status") in {"completed", "incomplete"}
        and _text(row, "response_content_type", "").split(";", 1)[0].strip().lower()
        == "application/json"
        and 200 <= _number(row, "response_code") < 300
    ):
        execution = _complete_scalar_usage(row, {
            **_observer_identity(row), "input_tokens": None, "cached_tokens": None,
            "cache_write_tokens": None, "output_tokens": None, "tokens_consumed": None,
            "estimated": True, "usage_complete": False,
            "ingest_error": "stream_usage_breakdown_unavailable",
        })
    if not request_id or (execution is None and _number(row, "response_code") >= 400):
        return None
    counts = row if execution is None else {}
    prompt_tokens = _number(counts, "prompt_tokens")
    output_tokens = _number(counts, "output_tokens")
    cache_read_tokens = _number(
        counts,
        "cache_read_tokens"
        if row.get("cache_read_tokens") not in (None, "", "-")
        else "cache_read_tokens_fallback",
    )
    cache_write_tokens = _number(counts, "cache_write_tokens")
    cached_tokens = cache_read_tokens + cache_write_tokens
    if execution is None and prompt_tokens + output_tokens + cached_tokens == 0:
        return None
    api_format = _text(row, "api_format", "openai_chat")
    input_tokens = (
        prompt_tokens
        if api_format == "anthropic_messages"
        else max(prompt_tokens - cached_tokens, 0)
    )
    pool_runtime = _text(row, "pool_runtime", "")
    if pool_runtime == "unattributed":
        pool_runtime = ""
    pool_deployment = _text(row, "pool_deployment", "")
    if pool_deployment == "unattributed":
        pool_deployment = ""
    effective_runtime = pool_runtime or _display_text(row, "runtime")
    status_code = _number(row, "response_code")
    disconnect_reason = "; ".join(
        _text(row, field, "") for field in ("response_flags", "response_code_details")
        if _text(row, field, "")
    )
    return {
        "id": request_id,
        "request_id": request_id,
        "correlation_id": _text(row, "correlation_id", request_id),
        "ts": _text(row, "timestamp"),
        "team": _display_text(row, "department"),
        "organization": _display_text(row, "organization"),
        "organization_id": _text(row, "organization_id"),
        "department": _display_text(row, "department"),
        "department_id": _text(row, "department_id"),
        "project": _display_text(row, "project"),
        "project_id": _text(row, "project_id"),
        "user": _display_text(row, "user"),
        "user_id": _text(row, "user_id"),
        "agent": _display_text(row, "agent"),
        "agent_id": _text(row, "agent_id"),
        "workflow": _display_text(row, "workflow"),
        "run_id": _text(row, "run_id", request_id),
        "turn_index": max(_number(row, "turn_index"), 1),
        "provider": _text(row, "provider", "microsoft_foundry"),
        "model": _display_text(row, "model"),
        "model_id": _text(row, "model_id"),
        "runtime": effective_runtime,
        "runtime_authoritative": bool(pool_runtime or pool_deployment),
        "request_source": _display_text(row, "request_source"),
        "input_tokens": input_tokens,
        "cached_tokens": cached_tokens,
        "cache_write_tokens": cache_write_tokens,
        "output_tokens": output_tokens,
        "latency_ms": _number(row, "latency_ms"),
        "status": str(status_code),
        "status_code": status_code,
        "estimated_cost": None,
        "error_message": disconnect_reason[:2000] or None if status_code == 0 else None,
        "estimated": False,
        "ingest_source": "eventhub",
        "ingest_error": None,
        "budget_admission": None,
        "model_admission": None,
        **(execution or {}),
    }


class ManagedIdentityToken:
    def __init__(self, resource: str = EVENT_HUB_RESOURCE) -> None:
        self._token = ""
        self._expires_on = 0
        self._resource = resource

    def get(self) -> str:
        now = int(time.time())
        if self._token and self._expires_on - now > 300:
            return self._token
        endpoint = os.environ["IDENTITY_ENDPOINT"]
        separator = "&" if "?" in endpoint else "?"
        url = endpoint + separator + urlencode(
            {"resource": self._resource, "api-version": "2019-08-01"}
        )
        request = Request(
            url,
            headers={"X-IDENTITY-HEADER": os.environ["IDENTITY_HEADER"]},
        )
        with urlopen(request, timeout=10) as response:
            payload = json.load(response)
        self._token = str(payload["access_token"])
        self._expires_on = int(payload["expires_on"])
        return self._token


class EventHubSender:
    def __init__(self) -> None:
        namespace = os.environ["EVENT_HUB_FQDN"].strip()
        event_hub = quote(os.environ["EVENT_HUB_NAME"].strip(), safe="")
        self._url = f"https://{namespace}/{event_hub}/messages"
        self._tokens = ManagedIdentityToken()
        self._completion: Any = None
        if os.environ.get("BUDGET_COMPLETION_ENABLED", "false").lower() == "true":
            from turnstile_core.integrations.budget_completion import BudgetCompletionClient

            tokens = ManagedIdentityToken("https://storage.azure.com/")
            self._completion = BudgetCompletionClient(
                os.environ["LEDGER_TABLE_ENDPOINT"], os.environ["LEDGER_TABLE_NAME"], tokens.get,
            )

    def try_complete(self, event: dict[str, Any]) -> None:
        if (self._completion is not None and event.get("budget_execution")
                and event.get("usage_complete") is True):
            try:
                self._completion.complete_event(event)
            except Exception as error:
                print(f"budget completion deferred ({type(error).__name__})", flush=True)

    def send(self, event: dict[str, Any], *, complete: bool = True) -> None:
        if complete:
            self.try_complete(event)
        body = json.dumps(event, separators=(",", ":")).encode("utf-8")
        request = Request(
            self._url,
            data=body,
            method="POST",
            headers={
                "Authorization": f"Bearer {self._tokens.get()}",
                "Content-Type": "application/json; charset=utf-8",
                "BrokerProperties": json.dumps({"PartitionKey": event["id"]}),
            },
        )
        with urlopen(request, timeout=10) as response:
            if response.status not in (200, 201, 202):
                raise RuntimeError(f"Event Hub returned HTTP {response.status}")


def _access_events() -> Iterator[dict[str, Any]]:
    with LOG_PATH.open("r", encoding="utf-8") as source:
        while True:
            position = source.tell()
            line = source.readline()
            if not line:
                time.sleep(0.05)
                continue
            if not line.endswith("\n"):
                source.seek(position)
                time.sleep(0.05)
                continue
            try:
                row = json.loads(line)
                event = normalize_access_row(row)
                if event is not None:
                    yield event
            except (KeyError, TypeError, ValueError, json.JSONDecodeError) as error:
                print(f"skipped malformed access row ({type(error).__name__})", flush=True)


def run() -> None:
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    LOG_PATH.touch(exist_ok=True)
    sender = EventHubSender()

    def complete_access_events() -> None:
        for event in _access_events():
            sender.try_complete(event)

    if sender._completion is not None:
        # Table completion continues even while Event Hub retries the preceding event.
        Thread(target=complete_access_events, name="table-completion", daemon=True).start()
    for event in _access_events():
        while True:
            try:
                sender.send(event, complete=False)
                break
            except (OSError, RuntimeError) as error:
                print(f"usage send failed ({type(error).__name__}); retrying", flush=True)
                time.sleep(1)


if __name__ == "__main__":
    run()
