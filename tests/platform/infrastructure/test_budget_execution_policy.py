from __future__ import annotations

import base64
import hashlib
import json
import shutil
import subprocess
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from functools import cache
from pathlib import Path
from threading import Event
from typing import Any, cast
from unittest.mock import Mock, patch
from urllib.parse import quote, unquote
from uuid import UUID
from xml.etree import ElementTree as ET

import pytest

from scripts.prepare_budget_execution import CutoverReadback, render_candidate
from tests.backend.persistence.test_price_sync_concurrency import (
    pricing_postgres as pricing_postgres,
)
from tests.backend.telemetry.test_atomic_ledger import (
    EPOCH,
    NOW,
    batch_response,
    completion,
    identity,
    summary,
)
from tests.platform.api.test_model_router_api import router_repository as router_repository
from tests.platform.infrastructure.test_envoy_cache_adapter import execution_row, load_shipper
from turnstile_core.domain.budget_delegation import BudgetDelegationTrust
from turnstile_core.domain.gateway_targets import canonical_usage_id_v2
from turnstile_core.domain.ledger import (
    BudgetPriceProjection,
    LedgerAdmissionReceipt,
    LedgerAttempt,
    LedgerCharge,
    LedgerProtocolConflict,
    LedgerScope,
    LedgerSummary,
    complete_ledger,
    reserve_ledger,
    settle_ledger,
)
from turnstile_core.domain.models import ModelPrice, UsageEvent
from turnstile_core.domain.storage_routes import RouteScope
from turnstile_core.integrations import apim_budget_execution as compiler
from turnstile_core.integrations import apim_model_availability as availability
from turnstile_core.integrations import apim_storage_routes as storage_routes
from turnstile_core.integrations import budget_completion as completion_client
from turnstile_core.integrations.apim_control_plane_contract import PolicyCompilationError
from turnstile_core.integrations.apim_policy_components import expression_token_spans, parse_policy
from turnstile_core.integrations.client_gateway_policy import (
    GATEWAY_USER_BODY,
    GATEWAY_USER_GRANT_ALLOWED,
    GATEWAY_USER_PHYSICAL_MODEL,
    GATEWAY_USER_SUBSCRIPTION,
    GATEWAY_USER_TOKEN_INVALID,
)
from turnstile_core.integrations.client_jwt_gateway_policy import (
    _adapt_expression,
    compile_jwt_only_operations,
    compose_jwt_only_parent,
)
from turnstile_core.integrations.table_batch import conditional_batch

ROOT = Path(__file__).resolve().parents[3]


def test_budget_events_supply_public_reader_identity_on_success_and_error() -> None:
    source = (ROOT / "infra/policies/foundry-finops-policy.xml").read_text()
    root = parse_policy(compiler.compose_budget_execution_parent(source, source, enabled=True))
    native = root.find("./inbound/set-variable[@name='telemetryNativeGatewayId']")
    assert native is not None and native.get("value") == "@(context.Deployment.Gateway.Id)"
    canonical = root.find("./inbound/set-variable[@name='telemetryUsageId']")
    assert canonical is not None and "turnstile-v2-" in canonical.get("value", "")
    assert "context.Request.Headers" not in canonical.get("value", "")
    for section in ("outbound", "on-error"):
        events = root.findall(f"./{section}//log-to-eventhub")
        assert events
        for event in events:
            expression = event.text or ""
            assert 'context.Variables["telemetryNativeGatewayId"]' in expression
            assert 'new JProperty("usage_event_source", "apim")' in expression
            assert 'new JProperty("correlation_id", context.RequestId.ToString())' in expression
            assert "turnstile-v2-" not in expression


def test_confirmed_admission_binds_observer_model_to_immutable_receipt() -> None:
    admission = compiler._admission()
    trusted = admission.find(".//set-variable[@name='telemetryModelId']")
    header = admission.find(".//set-variable[@name='executionReceiptHeader']")
    assert trusted is not None and header is not None
    assert trusted.attrib["value"] == '@((string)context.Variables["executionModelId"])'
    parents = {child: node for node in admission.iter() for child in node}
    assert parents[trusted] is parents[header]
    assert list(parents[trusted]).index(trusted) > list(parents[header]).index(header)


HARNESS = r"""
using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Text;
using Newtonsoft.Json;
using Newtonsoft.Json.Linq;
sealed class Values : Dictionary<string, object> {
  public T GetValueOrDefault<T>(string key, T fallback) {
    object value; return TryGetValue(key, out value) ? (T)value : fallback;
  }
}
sealed class Headers : Dictionary<string, string> {
  public Headers() : base(StringComparer.OrdinalIgnoreCase) {}
  public string GetValueOrDefault(string key, string fallback) {
    string value; return TryGetValue(key, out value) ? value : fallback;
  }
}
sealed class Claims : Dictionary<string, string[]> {
    public string GetValueOrDefault(string key, string fallback) {
        string[] value; return TryGetValue(key, out value) ? string.Join(",", value) : fallback;
    }
}
sealed class Jwt {
    public Claims Claims = new Claims();
    public string Subject;
    public string Algorithm;
    public string Type;
    public Jwt(JObject source) {
        Algorithm = (string)source["__algorithm"];
        Type = (string)source["__type"];
        foreach (var item in source.Properties()) {
            Claims[item.Name] = item.Value is JArray ? item.Value.Values<string>().ToArray()
                : new[] { item.Value.ToString() };
        }
        Subject = Claims.GetValueOrDefault("sub", "");
    }
}
sealed class Body {
  readonly string text;
  public Body(string value) { text = value; }
  public T As<T>(bool preserveContent = false) {
    if (typeof(T) == typeof(string)) { return (T)(object)text; }
    if (typeof(T) == typeof(byte[])) { return (T)(object)Encoding.UTF8.GetBytes(text); }
    if (typeof(T) == typeof(JObject)) { return (T)(object)JObject.Parse(text); }
    throw new Exception("unsupported body type");
  }
}
interface IResponse {
  int StatusCode {get;} string StatusReason {get;} Headers Headers {get;} Body Body {get;}
}
sealed class Response : IResponse {
  public int StatusCode {get;set;}
  public string StatusReason {get;set;}
  public Headers Headers {get;set;}
  public Body Body {get;set;}
  public Response(JObject source) {
    StatusReason = (string)source["reason"];
    StatusCode = (int)source["status"]; Headers = new Headers();
    foreach (var item in ((JObject)source["headers"]).Properties()) {
      Headers[item.Name] = (string)item.Value;
    }
    Body = new Body((string)source["body"]);
  }
}
sealed class Request {
    public Body Body; public Headers Headers = new Headers(); public string Method = "POST";
    public Uri OriginalUrl = new Uri("https://unit.azure-api.net/turnstile/chat/completions");
}
sealed class Operation { public string Id; }
sealed class Subscription { public string Id; public string Name; }
sealed class Api {
  public string Id = "unit-turnstile"; public string Revision = "candidate";
  public string Path = "turnstile";
}
sealed class Gateway {
    public string Id = "managed"; public bool IsManaged = true;
    public string InstanceId = "managed";
}
sealed class Deployment {
  public Gateway Gateway = new Gateway();
  public string ServiceId = "unit-service"; public string Region = "unit-region";
}
sealed class PolicyError {
  public string Section; public string Source; public string Reason;
}
sealed class Context {
  public Values Variables = new Values(); public Request Request; public IResponse Response;
  public Operation Operation; public Api Api = new Api();
  public Deployment Deployment = new Deployment(); public Subscription Subscription;
  public Guid RequestId = Guid.Parse("11111111-2222-3333-4444-555555555555");
  public PolicyError LastError;
  public Context(JObject source) {
    if (source["last_error"] is JObject) {
      LastError = new PolicyError { Section = (string)source["last_error"]["section"],
        Source = (string)source["last_error"]["source"],
        Reason = (string)source["last_error"]["reason"] };
    }
    Api.Id = (string)source["api_id"] ?? "unit-turnstile";
    Api.Revision = (string)source["api_revision"] ?? "candidate";
        Request = new Request {
            Body = new Body((string)source["body"] ?? "{}"),
            Method = (string)source["method"] ?? "POST"
        };
        Deployment.Gateway.Id = (string)source["gateway"] ?? "managed";
        Deployment.Gateway.InstanceId = (string)source["instance"] ?? "managed";
        Deployment.Gateway.IsManaged = Deployment.Gateway.Id == "managed";
        Response = new Response(new JObject(
            new JProperty("status", (int?)source["response_status"] ?? 200),
            new JProperty("reason", (string)source["response_reason"]),
            new JProperty("headers", new JObject()),
            new JProperty("body", (string)source["response"] ?? "{}")));
    Operation = new Operation { Id = (string)source["operation"] ?? "responses" };
    Subscription = (bool?)source["subscription"] == true
      ? new Subscription {
          Id = (string)source["subscription_id"] ?? "unit-subscription",
          Name = (string)source["subscription_name"] ?? "Unit subscription"
        } : null;
    if (source["headers"] is JObject) {
      foreach (var item in ((JObject)source["headers"]).Properties()) {
        Request.Headers[item.Name] = (string)item.Value;
      }
    }
    foreach (var item in ((JObject)source["variables"]).Properties()) {
      var value = item.Value;
            Variables[item.Name] = item.Name == "budgetDelegationToken" && value is JObject
                ? (object)new Jwt((JObject)value)
                : item.Name == "requestStarted"
        ? (object)DateTime.Parse((string)value).ToUniversalTime()
                : item.Name == "budgetExecutionVersion"
                    || item.Name == "availabilityProtocolVersion"
                    ? (object)(int)value
        : value is JObject && value["__response"] != null ? new Response((JObject)value)
        : value is JValue ? ((JValue)value).Value : value;
    }
  }
}
static class Expressions {
__METHODS__
  public static object Run(string name, Context context) {
    switch(name) { __SWITCH__ default: throw new Exception("unknown expression"); }
  }
}
static class Program {
  static int Main(string[] args) {
    var results = new JArray();
    foreach (JObject item in JArray.Parse(File.ReadAllText(args[0]))) {
      try {
        var context = new Context(item);
        if (item["steps"] is JArray) {
          foreach (JObject step in (JArray)item["steps"]) {
                        if (step["condition"] != null
                            && !(bool)Expressions.Run((string)step["condition"], context)) {
                            continue;
                        }
                        var value = Expressions.Run((string)step["expression"], context);
                        if (step["header"] != null) {
                            context.Request.Headers[(string)step["header"]] = (string)value;
                        } else if ((bool?)step["body"] == true) {
                            context.Request.Body = new Body((string)value);
                        } else { context.Variables[(string)step["variable"]] = value; }
          }
        }
        results.Add(new JObject(new JProperty("value", JToken.FromObject(
          Expressions.Run((string)item["expression"], context))),
          new JProperty("body_after", context.Request.Body.As<string>(true))));
      } catch (Exception error) {
        results.Add(new JObject(new JProperty("exception", error.GetType().Name)));
      }
    }
    Console.WriteLine(results.ToString(Formatting.None)); return 0;
  }
}
"""


def expression_id(expression: str) -> str:
    return hashlib.sha256(expression.encode()).hexdigest()[:20]


def policy_compaction_expressions() -> tuple[str, str]:
    expression = '''@{
        var url = "https://unit.example.test/a b";
        // The URL is a string, and this comment must not survive compaction.
        var n = 2; n += -1;
        var keep = n > 0 && !false || !true;
        return url + (n + +n - -n).ToString() + (keep ? "]]>&gt;" : "");
    }'''
    root = ET.Element("inbound")
    ET.SubElement(root, "set-variable", {"name": "unit", "value": expression})
    compacted = parse_policy(storage_routes.compact_fixed_policy(ET.tostring(
        root, encoding="unicode",
    )))
    node = compacted.find("set-variable")
    assert node is not None
    return expression, node.attrib["value"]


def test_policy_compaction_preserves_native_expression_results(
    compiled_expressions: tuple[Path, str], tmp_path: Path,
) -> None:
    expressions = policy_compaction_expressions()
    result = run_cases(compiled_expressions, tmp_path, [{
        "expression": expression_id(expression), "body": "{}", "variables": {},
    } for expression in expressions])
    assert result == ["https://unit.example.test/a b3]]>&gt;"] * 2


def text_usage_expression() -> str:
    root = parse_policy((ROOT / "infra/policies/foundry-finops-policy.xml").read_text())
    node = root.find(
        "./outbound/choose/otherwise/choose/otherwise/set-variable[@name='usagePayload']",
    )
    assert node is not None
    return node.attrib["value"]


def responses_observer_event(
    receipt: LedgerAdmissionReceipt, native: dict[str, Any], streamed: bool,
) -> dict[str, Any]:
    request = receipt.identity
    event = load_shipper().normalize_access_row(execution_row(
        request_id=request.correlation_id, correlation_id=request.correlation_id,
        usage_id=canonical_usage_id_v2(
            request.gateway_profile_id, "unit-service", request.native_gateway_id,
            request.correlation_id,
        ),
        model_id=request.model_id, user_id=request.scope.scope_id, api_format="openai_responses",
        budget_execution=base64.b64encode(json.dumps(
            [receipt.model_dump(mode="json")],
        ).encode()).decode(),
        response_content_type="text/event-stream" if streamed else "application/json",
        response_status="completed", last_event_type="response.completed",
        prompt_tokens=native["input_tokens"], output_tokens=native["output_tokens"],
        total_tokens=native["total_tokens"],
        cache_read_tokens=native["input_tokens_details"]["cached_tokens"],
        cache_write_tokens=native["input_tokens_details"]["cache_write_tokens"],
    ))
    assert event is not None
    return cast(dict[str, Any], event)


def application_tpm_expressions() -> dict[str, str]:
    source = (ROOT / "infra/policies/foundry-finops-policy.xml").read_text()
    composed = compiler.compose_budget_execution_parent(source, source, enabled=True)
    root = parse_policy(composed.replace("__TOKENS_PER_MINUTE__", "100000"))
    names = {
        "applicationLedgerUrl", "applicationLedgerState", "applicationTokensPerMinute",
        "applicationRateLimitPartition", "applicationRateLimitUrl",
    }
    return {node.attrib["name"]: node.attrib["value"]
            for node in root.iter("set-variable") if node.get("name") in names}


def application_attribution_expressions() -> dict[str, str]:
    root = parse_policy((ROOT / "infra/policies/foundry-finops-policy.xml").read_text())
    return {
        node.attrib["name"]: node.findtext("value", "")
        for node in root.iter("set-header")
        if ("applicationMapState" in node.findtext("value", "")
            or "telemetry" in node.findtext("value", ""))
        and node.get("name") in {"x-org-id", "x-org-name", "x-department-id", "x-department-name"}
    }


def usage_name_expressions(event: str, names: set[str] | None = None) -> dict[str, str]:
    if names is None:
        names = {"organization", "department", "team", "agent", "request_source"}
    spans = expression_token_spans(event)
    result = {}
    for index in range(len(spans) - 5):
        if [token for token, _, _ in spans[index:index + 3]] != ["new", "JProperty", "("]:
            continue
        name = spans[index + 3][0].strip('"')
        if name not in names or spans[index + 4][0] != ",":
            continue
        closing, depth = index + 5, 1
        while closing < len(spans):
            if spans[closing][0] == "(":
                depth += 1
            elif spans[closing][0] == ")":
                depth -= 1
                if depth == 0:
                    break
            closing += 1
        assert depth == 0 and name not in result
        value = event[spans[index + 5][1]:spans[closing][1]]
        result[name] = f"@({value})"
    return result


def application_name_expressions(*, budget_execution: bool = True) -> dict[str, str]:
    source = (ROOT / "infra/policies/foundry-finops-policy.xml").read_text()
    root = parse_policy(compiler.compose_budget_execution_parent(source, source, enabled=True)
                        if budget_execution else source)
    parents = {child: node for node in root.iter() for child in node}
    result = {
        node.attrib["name"]: node.findtext("value", "")
        for node in root.iter("set-header")
        if ("applicationMapState" in node.findtext("value", "")
            or "telemetry" in node.findtext("value", ""))
        and node.get("name") in {"x-org-name", "x-department-name", "x-agent-name"}
        or node.get("name") == "x-request-source" and node.get("exists-action") == "skip"
    }
    result.update({
        node.attrib["name"]: node.attrib["value"]
        for node in root.findall("./inbound/set-variable")
        if node.get("name") in {
            "telemetryOrganization", "telemetryDepartment", "telemetryAgent",
            "telemetryRequestSource",
        }
    })
    source_snapshot = root.find(".//set-variable[@name='subscriptionRequestSource']")
    assert source_snapshot is not None
    result["subscriptionRequestSource"] = source_snapshot.attrib["value"]
    for header, name in (
        ("x-org-name", "telemetryOrganization"), ("x-department-name", "telemetryDepartment"),
        ("x-agent-name", "telemetryAgent"),
    ):
        for node in root.findall(f".//set-header[@name='{header}']"):
            if node.find("value") is None:
                continue
            capture = parents[node].find(f"set-variable[@name='{name}']")
            if capture is not None:
                result["capture." + name] = capture.attrib["value"]
    response = next(node for node in root.iter("return-response")
                    if node.find("set-header[@name='x-application-budget-remaining-tokens']")
                    is not None)
    owner = next(node for node in root.iter() if response in list(node))
    event = owner.find("log-to-eventhub")
    assert event is not None
    result["denial_event"] = event.text or ""
    result.update({f"denial.{name}": value
                   for name, value in usage_name_expressions(event.text or "").items()})
    error = root.find("./on-error//log-to-eventhub")
    assert error is not None
    result["on_error"] = error.text or ""
    return result


def observer_name_expressions() -> dict[str, str]:
    inbound = ET.Element("inbound")
    storage_routes.observer_headers(inbound)
    names = {
        "x-org-name", "x-department-name", "x-project-name", "x-agent-name", "x-user-name",
        "x-hive-workflow", "x-hive-model", "x-hive-runtime", "x-request-source",
    }
    return {node.attrib["name"]: node.findtext("value", "")
            for node in inbound.findall("set-header") if node.get("name") in names}


def native_router_expressions(*, personal: bool = False) -> dict[str, str]:
    from turnstile_core.integrations.apim_router_global_policy import (
        build_router_global_service_policy,
        fixed_router_operation_stages,
    )

    user_policy = ET.tostring(direct_identity_policy(), encoding="unicode") if personal else None
    inbound, outbound = fixed_router_operation_stages(
        "https://unitstore.table.core.windows.net", "Ledger", "unit-turnstile",
        str(EPOCH) if personal else "90000000-0000-4000-8000-000000000002",
        user_gateway_policy=user_policy, proof_key="unit-router-proof" if personal else None,
    )
    result = {}
    for node in inbound.iter("set-variable"):
        if node.get("name") in {"routerNativeDocumentReady", "routerPlanState"}:
            name = node.attrib["name"]
            result[name if name not in result else "routerDecisionResult"] = node.attrib["value"]
    decision = inbound.find(
        ".//send-request[@response-variable-name='routerDecisionHttp']/set-body",
    )
    assert decision is not None
    decision_body = inbound.find(".//set-variable[@name='routerDecisionBody']")
    result["routerDecisionBody"] = (
        decision_body.attrib["value"] if decision_body is not None else decision.text or ""
    )
    result["routerDecisionUrl"] = inbound.findtext(
        ".//send-request[@response-variable-name='routerDecisionHttp']/set-url", "",
    )
    lookups = inbound.findall(".//set-variable[@name='routerLookupRowKey']")
    result["routerLookupRowKey"] = lookups[0].attrib["value"]
    result["routerIdLookupRowKey"] = lookups[1].attrib["value"]
    parents = {child: owner for owner in inbound.iter() for child in owner}
    result["routerIdFallbackCondition"] = parents[lookups[1]].attrib["condition"]
    rewrite = next(node for node in inbound.iter("set-body")
                   if 'context.Variables["routerOriginalRequestBody"]' in (node.text or ""))
    result["routerCandidateBody"] = rewrite.text or ""
    rejection = next(
        (node.text or "" for node in inbound.iter("set-body")
         if "router_configuration_unavailable" in (node.text or "")), "",
    )
    if rejection.startswith("@"):
        result["routerRejectionBody"] = rejection
    result["routerStickyState"] = next(
        node.attrib["value"] for node in inbound.iter("set-variable")
        if node.get("name") == "routerPlanState"
        and "routerStickyTableResp" in node.attrib["value"]
    )
    for node in outbound.iter("set-variable"):
        name = node.attrib["name"]
        if name in {"routerPlanState", "routerOutboundCompleted"}:
            key = "routerFailedAttempt" if name == "routerPlanState" else name
            result[key] = node.attrib["value"]
    result["routerNameHeader"] = next(
        node.findtext("value", "") for node in outbound.iter("set-header")
        if node.get("name") == "x-router-name"
    )
    legacy = parse_policy(build_router_global_service_policy(
        "<policies><inbound></inbound><outbound></outbound></policies>",
        ledger_table_endpoint="https://unitstore.table.core.windows.net",
        ledger_table_name="Ledger", api_id="unit-turnstile",
    ))
    for state_variable in ("routerPlanState", "routerAnthropicCompleted"):
        result[f"{state_variable}NameHeader"] = next(
            node.findtext("value", "") for node in legacy.iter("set-header")
            if node.get("name") == "x-router-name"
            and state_variable in node.findtext("value", "")
        )
    result["directModelResponseBody"] = next(
        node.text or "" for node in legacy.iter("set-body")
        if 'new JProperty("decision_basis", "direct_model")' in (node.text or "")
    )
    trace = outbound.find(
        ".//send-request[@response-variable-name='routerOutboundTraceWrite']/set-body",
    )
    assert trace is not None
    result["routerTraceBody"] = trace.text or ""
    if personal:
        from turnstile_core.integrations.apim_router_global_policy import (
            fixed_router_catalog_stage,
            fixed_router_user_admission,
        )

        assert user_policy is not None
        parent = parse_policy(user_policy)
        result["gatewayUserPhysicalModel"] = GATEWAY_USER_PHYSICAL_MODEL
        for name in (
            "applicationRequestedModel", "applicationModelAdmission",
            "modelAdmission",
        ):
            identity_node = parent.find(f".//set-variable[@name='{name}']")
            assert identity_node is not None
            result[name] = identity_node.attrib["value"]
        result["requestedModel"] = next(
            variable.attrib["value"]
            for variable in parent.findall(".//set-variable[@name='requestedModel']")
            if "x-model-id" in variable.attrib["value"]
        )
        result["personalModelHeader"] = parent.findtext(
            "./inbound/choose/when/validate-jwt/../set-header[@name='x-model-id']/value", "",
        )
        result["physicalModelHeader"] = next(
            header.findtext("value", "")
            for header in parent.findall(".//set-header[@name='x-hive-model']")
            if "requestedModel" in header.findtext("value", "")
        )
        result["routerModelAdmission"] = next(
            node.attrib["value"] for node in inbound.iter("set-variable")
            if node.get("name") == "gatewayUserRouterModel"
        )
        result["personalRouterMatched"] = next(
            node.attrib["value"] for node in inbound.iter("set-variable")
            if node.get("name") == "routerMatched"
            and "router_allowed_models" in node.attrib["value"]
        )
        unmatched = next(
            node for node in inbound.iter("when")
            if node.get("condition") == '@(!(bool)context.Variables["routerMatched"])'
        )
        result["routerPhysicalBody"] = unmatched.findtext("set-body", "")
        result["routerNotMatchedCondition"] = unmatched.attrib["condition"]
        result["routerMatchedCondition"] = '@((bool)context.Variables["routerMatched"])'
        result["routerDecisionProof"] = inbound.findtext(
            ".//send-request[@response-variable-name='routerDecisionHttp']"
            "/set-header[@name='x-turnstile-router-proof']/value", "",
        )
        proof = fixed_router_user_admission(str(EPOCH), "unit-turnstile", "unit-router-proof")
        proof_node = proof.find(".//set-variable[@name='gatewayUserRouterModel']")
        assert proof_node is not None
        result["routerDecisionAdmission"] = proof_node.attrib["value"]
        catalog = fixed_router_catalog_stage(
            "https://unitstore.table.core.windows.net", "Ledger", "unit-turnstile", str(EPOCH),
            "/v1/models", user_gateway_policy=user_policy,
        )
        result["personalRouterCatalog"] = next(
            node.attrib["value"] for node in catalog.iter("set-variable")
            if node.get("name") == "routerMergedCatalogBody"
        )
    return result


@cache
def jwt_native_router_expressions(legacy: bool = False) -> dict[str, str]:
    from cryptography.hazmat.primitives.asymmetric import rsa

    from backend.services.client_user_gateway import gateway_verification_key
    from tests.backend.model_platform.test_client_jwt_gateway import router_source_program

    program = router_source_program(legacy=legacy)
    installation = program.installation("a" * 64, "https://gateway.example/llm")
    public = gateway_verification_key(
        rsa.generate_private_key(public_exponent=65537, key_size=2048), "current-jwt-router-key",
    )
    policies = compile_jwt_only_operations(
        program.parent_policy, {
            name: (*contract, dict(program.operation_policies)[name])
            for name, contract in installation.operation_contracts.items()
        }, installation, issuer="https://platform.example.com", public_keys=[public],
        ledger_endpoint=program.binding.ledger_table_endpoint,
        ledger_table=program.binding.ledger_table_name,
        gateway_url="https://gateway.example/llm-users-" + "a" * 24,
    )
    chat = parse_policy(policies["chat-completions"])
    models = parse_policy(policies["models"])
    decision = parse_policy(policies["microsoft-decision"])
    lookup = chat.find(".//set-variable[@name='routerLookupRowKey']")
    catalog = models.find(".//set-variable[@name='routerMergedCatalogBody']")
    assert lookup is not None and catalog is not None
    result = {
        "proof": chat.findtext(
            ".//send-request[@response-variable-name='routerDecisionHttp']"
            "/set-header[@name='x-turnstile-router-proof']/value", "",
        ),
        "lookup": lookup.attrib["value"],
        "catalog": catalog.attrib["value"],
    }
    for name, root in (("chat", chat), ("decision", decision)):
        inbound = root.find("inbound")
        assert inbound is not None
        stages = list(inbound)
        guarded = next(node for node in stages if node.find(".//validate-jwt") is not None)
        admission = next(node for node in stages if any(
            "HMACSHA256" in candidate.get("value", "")
            for candidate in node.iter("set-variable")
        ))
        base = inbound.find("base")
        assert base is not None
        assert stages.index(guarded) < stages.index(admission) < stages.index(base)
        assert guarded.find(".//set-variable[@name='gatewayUserGrantAllowed']") is not None
        result[name + "Admission"] = next(
            node.attrib["value"] for node in admission.iter("set-variable")
            if node.get("name") == "gatewayUserRouterModel"
        )
    parents = {child: owner for owner in chat.iter() for child in owner}
    rejection = next(node for node in chat.iter("return-response") if (
        node.findtext("set-body") == '{"error":{"code":"router_subscription_auth_required"}}'
    ))
    result["reject"] = parents[rejection].attrib["condition"]
    parents = {child: owner for owner in models.iter() for child in owner}
    request = models.find(".//send-request[@response-variable-name='routerInternalCatalogResp']")
    assert request is not None
    result["catalogCondition"] = parents[request].attrib["condition"]
    assert request.find("set-header[@name='Ocp-Apim-Subscription-Key']") is None
    assert request.find("set-header[@name='Authorization']") is not None
    return result


def business_denial_expressions() -> dict[str, str]:
    from turnstile_core.integrations.apim_router_global_policy import fixed_router_operation_stages

    source = parse_policy((ROOT / "infra/policies/foundry-finops-policy.xml").read_text())
    identity = source.find("./inbound/set-variable[@name='telemetryUsageId']")
    assert identity is not None
    model = availability.admission_guard(logger_id="__LOGGER_ID__")
    router, _ = fixed_router_operation_stages(
        "https://unitstore.table.core.windows.net", "Ledger", "unit-turnstile",
        "90000000-0000-4000-8000-000000000002",
        usage_identity=identity.attrib["value"],
    )
    result = {"usageIdentity": identity.attrib["value"]}
    for name, guard in (("model_disabled", model), ("router_configuration_unavailable", router)):
        event = guard.find(".//log-to-eventhub")
        assert event is not None
        result[name] = event.text or ""
        if name == "model_disabled":
            owner = next(node for node in guard.iter() if event in list(node))
            result["availabilityEventAllowed"] = owner.attrib["condition"]
    inference = source.find("./inbound/set-variable[@name='isInferenceOperation']")
    assert inference is not None
    result["isInferenceOperation"] = inference.attrib["value"]
    denial = next(
        node for node in source.iter("return-response")
        if node.find("set-header[@name='x-application-budget-remaining-tokens']") is not None
    )
    body = denial.findtext("set-body", "")
    if body.startswith("@"):
        result["applicationDenialBody"] = body
    return result


def test_model_disabled_denial_emits_before_early_return() -> None:
    guard = availability.admission_guard(logger_id="__LOGGER_ID__")
    response = next(node for node in guard.iter("return-response")
                    if node.find("set-status[@code='403']") is not None)
    owners = {child: owner for owner in guard.iter() for child in owner}
    denied = owners[response]
    events = denied.findall(".//log-to-eventhub")
    assert len(events) == 1
    sender = next(node for node in denied if events[0] in node.iter())
    assert list(denied).index(sender) < list(denied).index(response)
    assert events[0].attrib["logger-id"] == "__LOGGER_ID__"
    assert '"correlation_id"' in (events[0].text or "")
    assert '"prompt_tokens"' not in (events[0].text or "")


def test_native_router_configuration_denial_emits_before_early_return() -> None:
    from turnstile_core.integrations.apim_router_global_policy import fixed_router_operation_stages

    guard, _ = fixed_router_operation_stages(
        "https://unitstore.table.core.windows.net", "Ledger", "unit-turnstile",
        "90000000-0000-4000-8000-000000000002",
    )
    response = next(node for node in guard.iter("return-response")
                    if '"router_configuration_unavailable"' in (node.findtext("set-body") or ""))
    owners = {child: owner for owner in guard.iter() for child in owner}
    denied = owners[response]
    events = denied.findall(".//log-to-eventhub")
    assert len(events) == 1
    sender = next(node for node in denied if events[0] in node.iter())
    assert list(denied).index(sender) < list(denied).index(response)
    assert events[0].attrib["logger-id"] == "__LOGGER_ID__"
    assert '"correlation_id"' in (events[0].text or "")
    assert '"prompt_tokens"' not in (events[0].text or "")


@pytest.mark.parametrize("surface,status_code", [
    ("model_disabled", 403), ("router_configuration_unavailable", 503),
])
@pytest.mark.parametrize("known", [False, True])
@pytest.mark.parametrize("gateway", ["managed", "unit-self-hosted"])
@pytest.mark.parametrize("request_source", [None, "unit-client", "copilot-assistant-tool"])
def test_business_denial_event_is_ingested_without_usage_or_sensitive_content(
    compiled_expressions: tuple[Path, str], tmp_path: Path, surface: str,
    status_code: int, known: bool, gateway: str, request_source: str | None,
) -> None:
    from tests.backend.telemetry.test_processor import RecordingRepository
    from turnstile_core.domain.gateway_targets import canonical_usage_id_v2
    from turnstile_core.domain.models import UsageEvent
    from turnstile_core.ingestion.processor import CoefficientResolver, UsageProcessor

    target = UUID("90000000-0000-4000-8000-000000000002")
    correlation = "11111111-2222-3333-4444-555555555555"
    request_id = "22222222-3333-4444-5555-666666666666"
    usage_id = canonical_usage_id_v2(target, "unit-service", gateway, correlation)
    variables: dict[str, Any] = {
        "callerRequestId": request_id, "routerCallerRequestId": request_id,
        "availabilityModelId": "90000000-0000-4000-8000-000000000003",
        "availabilityFixedModelAlias": "unit-model", "routerRequestedModel": "unit-router",
    }
    if known:
        variables["telemetryUsageId"] = usage_id
    expressions = business_denial_expressions()
    has_identity = known or surface == "router_configuration_unavailable"
    payload = json.loads(run_cases(compiled_expressions, tmp_path, [{
        "expression": expression_id(expressions[surface]),
        "body": json.dumps({"messages": [{"role": "user", "content": "unit-private-prompt"}]}),
        "headers": {"Ocp-Apim-Subscription-Key": "unit-private-key",
                    "x-user-id": "forged-person@example.test",
                    **({"x-request-source": request_source} if request_source else {})},
        "operation": "chat-completions", "subscription": True,
        "gateway": gateway, "instance": gateway, "variables": variables,
        "steps": [{"variable": "telemetryUsageId",
               "expression": expression_id(expressions["usageIdentity"])}]
        if surface == "router_configuration_unavailable" else [],
    }])[0])
    assert payload["request_id"] == request_id
    assert payload["correlation_id"] == correlation
    assert payload["status_code"] == status_code
    assert payload["event_schema_version"] == (2 if has_identity else 1)
    assert payload["model_admission"] == surface
    assert payload["model"] == ("unit-model" if surface == "model_disabled" else "unit-router")
    if has_identity:
        assert payload["id"] == usage_id
        assert payload["gateway_profile_id"] == str(target)
        assert payload["native_gateway_id"] == gateway
        assert payload["native_gateway_instance_id"] == gateway
        assert payload["gateway_is_managed"] is (gateway == "managed")
    else:
        assert all(payload.get(name) is None for name in (
            "gateway_profile_id", "native_gateway_id", "native_gateway_instance_id",
            "gateway_is_managed", "apim_service_id", "apim_region", "api_revision",
        ))
    assert payload["apim_subscription_id"] == "unit-subscription"
    assert payload["user_id"] == "unattributed"
    assert payload["request_source"] == (request_source or "unattributed")
    assert not {"input_tokens", "cached_tokens", "output_tokens", "tokens_consumed",
                "budget_execution", "budget_terminal", "usd_cost"} & payload.keys()
    assert "unit-private-prompt" not in json.dumps(payload)
    assert "unit-private-key" not in json.dumps(payload)
    assert "forged-person@example.test" not in json.dumps(payload)
    parsed = UsageEvent.model_validate(payload)
    assert parsed.budget_execution == []
    assert parsed.usage_complete is False
    repository = RecordingRepository()
    processor = UsageProcessor(repository, CoefficientResolver({"default": 1.0}))
    assert processor.process(payload) is True
    assert len(repository.records) == 1
    record = repository.records[0]
    assert record.request_id == request_id
    assert record.status_code == status_code
    assert record.model_admission == surface
    assert record.usage_domain == (
        "github_copilot" if request_source == "copilot-assistant-tool" else "apim"
    )
    assert record.estimated is True
    assert record.usd_cost is None
    assert repository.execution_writes == []
    if has_identity:
        assert repository.gateway_attributions[0].apim_target_id == target
    else:
        assert repository.gateway_attributions == []


@pytest.mark.parametrize("operation,allowed", [
    ("chat-completions", True), ("responses", True), ("responses-compact", True),
    ("anthropic-messages", True), ("images-generations", True),
    ("anthropic-count-tokens", False), ("models", False), ("unknown", False),
])
def test_business_denial_event_preserves_non_inference_exclusions(
    compiled_expressions: tuple[Path, str], tmp_path: Path, operation: str, allowed: bool,
) -> None:
    expressions = business_denial_expressions()
    result = run_cases(compiled_expressions, tmp_path, [{
        "expression": expression_id(expressions["availabilityEventAllowed"]),
        "body": "{}", "operation": operation,
        "variables": {"isImagesOperation": operation == "images-generations",
                      "isResponsesOperation": operation in {"responses", "responses-compact"}},
        "steps": [{"variable": "isInferenceOperation",
                   "expression": expression_id(expressions["isInferenceOperation"])}],
    }])[0]
    assert result is allowed
    assert availability.availability_probe_guard().find(".//log-to-eventhub") is None


@pytest.mark.parametrize("fault", [
    None, "digest", "target", "unpublished", "direct-provider", "fallback",
    "prepared", "multiple-gateways", "system-one", "unknown-protocol",
])
def test_native_router_definition_proof_executes_before_paid_routing(
    compiled_expressions: tuple[Path, str], tmp_path: Path, fault: str | None,
) -> None:
    from turnstile_core.integrations.router_table_projection import router_row_key

    document = {
        "status": "draft" if fault == "unpublished" else "published", "router_version": 1,
        "gateway_profile_id": "foreign" if fault == "target"
        else None if fault == "multiple-gateways"
        else "90000000-0000-4000-8000-000000000002",
        "candidates_by_id": {"candidate": {"profile": "openai-v1"}},
        "definition": {"nodes": [{"fallback_on": ["timeout"] if fault == "fallback" else []}]},
        "routing_models_by_id": {"decision": {
            "decision_protocol": {"system-one": "system_one", "unknown-protocol": "unit"}.get(
                fault or "", "chat_json",
            ),
            "auth_mode": "managed_identity" if fault == "direct-provider" else "gateway_route",
        }},
    }
    serialized = json.dumps(document, separators=(",", ":"), sort_keys=True)
    entity = {
        "PartitionKey": "model-router-prepared|v1" if fault == "prepared" else "model-router|v1",
        "RowKey": router_row_key("unit-router"),
        "SchemaVersion": 2, "Status": "prepared" if fault == "prepared" else "published",
        "Document": serialized,
        "Sha256": ("0" * 64 if fault == "digest"
               else hashlib.sha256(serialized.encode()).hexdigest()),
    }
    result = run_cases(compiled_expressions, tmp_path, [{
        "expression": expression_id(native_router_expressions()["routerNativeDocumentReady"]),
        "body": "{}", "subscription": True, "variables": {
            "routerCachedEntityJson": json.dumps(entity),
            "routerLookupRowKey": router_row_key("unit-router"),
        },
    }])[0]
    assert result is (fault in {None, "system-one"})


_CODE_MODEL, _GENERAL_MODEL = str(UUID(int=911)), str(UUID(int=912))


def _native_router_choice(
    compiled_expressions: tuple[Path, str], tmp_path: Path, body: dict[str, Any],
    *, sticky_cost: float,
) -> dict[str, Any]:
    """Plan a request on a Router whose code branch excludes the session's sticky model."""
    def branch(name: str, model: str, y: int) -> list[dict[str, Any]]:
        return [
            {"id": f"pool-{name}", "type": "candidate_models", "label": name,
             "position": {"x": 420, "y": y}, "candidates": [{"model_id": model}]},
            {"id": f"strat-{name}", "type": "strategy", "label": name,
             "position": {"x": 620, "y": y}, "strategy_type": "priority",
             "model_configs": [{"model_id": model, "priority": 1, "weight": 100}]},
        ]

    document = {
        "router_id": str(UUID(int=904)), "router_name": "unit-router", "router_version": 1,
        "gateway_profile_id": "90000000-0000-4000-8000-000000000002",
        "status": "published", "owner_email": "offline@example.test",
        "assigned_user_ids": [], "allowed_subscription_ids": ["unit-subscription"],
        "definition": {"schema_version": 2, "nodes": [
            {"id": "start", "type": "start", "label": "Start", "position": {"x": 0, "y": 0}},
            {"id": "task", "type": "condition", "label": "Task", "position": {"x": 200, "y": 0},
             "condition": {"field": "task_type", "operator": "equals", "value": "code"}},
            *branch("code", _CODE_MODEL, 80), *branch("general", _GENERAL_MODEL, 240),
            {"id": "output", "type": "output", "label": "Output", "position": {"x": 840, "y": 0}},
        ], "edges": [
            {"id": "e1", "source": "start", "target": "task"},
            {"id": "e2", "source": "task", "target": "pool-code", "label": "Match"},
            {"id": "e3", "source": "task", "target": "pool-general", "label": "Else"},
            {"id": "e4", "source": "pool-code", "target": "strat-code"},
            {"id": "e5", "source": "pool-general", "target": "strat-general"},
            {"id": "e6", "source": "strat-code", "target": "output"},
            {"id": "e7", "source": "strat-general", "target": "output"},
        ]},
        "candidates_by_id": {model_id: {
            "model_id": model_id, "apim_alias": alias, "display_name": alias,
            "provider_name": "Unit", "runtime_name": "Unit", "profile": "openai-v1",
            "capabilities": [], "context_window": 16384,
            "input_cost_per_million": cost, "output_cost_per_million": cost,
            "effective_cost_per_million": cost,
        } for model_id, alias, cost in (
            (_CODE_MODEL, "code-model", 1.0), (_GENERAL_MODEL, "general-model", sticky_cost),
        )},
        "routing_models_by_id": {},
    }
    text = json.dumps({**body, "model": "unit-router",
                       "router_context": {"task_type": "code", "session_id": "s1"}})
    plan_expression = expression_id(native_router_expressions()["routerPlanState"])
    case: dict[str, Any] = {
        "body": text, "subscription": True, "operation": "chat-completions",
        "expression": plan_expression, "variables": {
            "routerCachedEntityJson": json.dumps({"Document": json.dumps(document)}),
            "routerOriginalRequestBody": text,
            "routerCallerRequestId": str(UUID(int=906)),
            "routerRequestedModel": "unit-router",
            "routerDecisionRequestId": str(UUID(int=905)),
        },
    }
    plan = json.loads(run_cases(compiled_expressions, tmp_path, [case])[0])
    session = next(key for key in plan["lookup_keys"] if key["tier"] == "session")
    binding = {"model_id": _GENERAL_MODEL, "updated_epoch": int(datetime.now(UTC).timestamp())}
    sticky = {**case, "expression": expression_id(native_router_expressions()["routerStickyState"]),
              "steps": [{"variable": "routerPlanState", "expression": plan_expression}],
              "variables": {**case["variables"], "routerStickyTableResp": {
                  "__response": True, "status": 200, "headers": {}, "body": json.dumps({
                      "value": [{"RowKey": session["row_key"], "Document": json.dumps(binding)}],
                  })}}}
    return dict(json.loads(run_cases(compiled_expressions, tmp_path, [sticky])[0]))


# The code branch is pricier than the sticky model. [False] one user message, which the
# old rule never treated as a new turn; [True] a multi-turn conversation.
@pytest.mark.parametrize("multi_turn", [False, True])
def test_native_router_branch_takes_precedence_over_sticky_model_on_user_turns(
    compiled_expressions: tuple[Path, str], tmp_path: Path, multi_turn: bool,
) -> None:
    earlier = [{"role": "user", "content": "Summarize the news"},
               {"role": "assistant", "content": "Here is the summary."}] if multi_turn else []
    result = _native_router_choice(
        compiled_expressions, tmp_path,
        {"messages": [*earlier, {"role": "user", "content": "Refactor queue.ts"}]},
        sticky_cost=0.5,
    )
    assert result["selected_candidate"]["model_id"] == _CODE_MODEL
    assert result["decision_basis"] == "highest_priority_success"


@pytest.mark.parametrize("multi_turn", [False, True])
def test_native_router_user_turns_keep_the_sticky_model_when_the_branch_is_cheaper(
    compiled_expressions: tuple[Path, str], tmp_path: Path, multi_turn: bool,
) -> None:
    earlier = [{"role": "user", "content": "Summarize the news"},
               {"role": "assistant", "content": "Here is the summary."}] if multi_turn else []
    result = _native_router_choice(
        compiled_expressions, tmp_path,
        {"messages": [*earlier, {"role": "user", "content": "Refactor queue.ts"}]},
        sticky_cost=35.0,
    )
    assert result["selected_candidate"]["model_id"] == _GENERAL_MODEL
    assert result["decision_basis"] == "session_sticky"


# [False] Anthropic Messages tool_result turn; [True] Responses function_call_output item.
@pytest.mark.parametrize("responses", [False, True])
def test_native_router_tool_continuations_keep_the_sticky_model(
    compiled_expressions: tuple[Path, str], tmp_path: Path, responses: bool,
) -> None:
    if responses:
        field, text_type = "input", "input_text"
        history: list[dict[str, Any]] = [
            {"role": "user", "content": [{"type": "input_text", "text": "Refactor queue.ts"}]},
            {"type": "function_call", "call_id": "c1", "name": "read", "arguments": "{}"},
            {"type": "function_call_output", "call_id": "c1", "output": "export class Q {}"},
        ]
    else:
        field, text_type = "messages", "text"
        history = [
            {"role": "user", "content": "Refactor queue.ts"},
            {"role": "assistant", "content": [
                {"type": "tool_use", "id": "c1", "name": "read", "input": {}}]},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "c1", "content": "export class Q {}"}]},
        ]
    continued = _native_router_choice(
        compiled_expressions, tmp_path, {field: history}, sticky_cost=0.5,
    )
    assert continued["selected_candidate"]["model_id"] == _GENERAL_MODEL
    assert continued["decision_basis"] == "session_sticky"
    fresh = _native_router_choice(compiled_expressions, tmp_path, {field: [
        *history, {"role": "user", "content": [{"type": text_type, "text": "Now add tests"}]},
    ]}, sticky_cost=0.5)
    assert fresh["selected_candidate"]["model_id"] == _CODE_MODEL


@pytest.mark.parametrize("fallback", [False, True])
def test_native_router_rejection_names_the_unsupported_fallback_node(
    compiled_expressions: tuple[Path, str], tmp_path: Path, fallback: bool,
) -> None:
    document = {
        "status": "published", "router_version": 1,
        "gateway_profile_id": "90000000-0000-4000-8000-000000000002",
        "definition": {"nodes": [
            {"id": "start", "label": "Start", "fallback_on": []},
            {"id": "backup", "label": "Backup \"tier\"",
             "fallback_on": ["timeout"] if fallback else []},
        ]},
    }
    result = run_cases(compiled_expressions, tmp_path, [{
        "expression": expression_id(native_router_expressions()["routerRejectionBody"]),
        "body": "{}", "subscription": True, "variables": {
            "routerCachedEntityJson": json.dumps({"Document": json.dumps(document)}),
        },
    }])[0]
    error = json.loads(result)["error"]
    assert error["code"] == "router_configuration_unavailable"
    assert error.get("message") == (
        "Router Fallback node 'Backup \"tier\"' is not supported by the gateway; "
        "remove the Fallback node and publish the Router again" if fallback else None
    )


@pytest.mark.parametrize("reason,kind,param", [
    ("application_model_not_assigned", "permission_error", "model"),
    ("application_monthly_token_budget_exhausted", "insufficient_quota", None),
])
def test_application_denial_uses_the_standard_error_envelope_and_request_id(
    compiled_expressions: tuple[Path, str], tmp_path: Path,
    reason: str, kind: str, param: str | None,
) -> None:
    source = parse_policy((ROOT / "infra/policies/foundry-finops-policy.xml").read_text())
    denial = next(
        node for node in source.iter("return-response")
        if node.find("set-header[@name='x-application-budget-remaining-tokens']") is not None
    )
    assert denial.findtext("set-header[@name='x-request-id']/value") == (
        '@((string)context.Variables["callerRequestId"])'
    )
    body = json.loads(run_cases(compiled_expressions, tmp_path, [{
        "expression": expression_id(business_denial_expressions()["applicationDenialBody"]),
        "body": "{}", "variables": {"applicationDenialReason": reason},
    }])[0])
    assert body["type"] == "error"
    assert body["error"]["type"] == kind and body["error"]["code"] == reason
    assert body["error"]["param"] == param and body["error"]["message"]


@pytest.mark.parametrize("prompt", [
    "Pick the cheaper model.\n{catalog}", "Answer with model_id only.",
])
def test_native_router_custom_decision_prompt_always_asks_for_json(
    compiled_expressions: tuple[Path, str], tmp_path: Path, prompt: str,
) -> None:
    from tests.platform.api.test_model_router_api import model_based_definition

    first, second, decision = (UUID(int=value) for value in (901, 902, 903))
    definition = model_based_definition(decision, first, second)
    definition["nodes"] = [node for node in definition["nodes"] if node["type"] != "fallback"]
    definition["edges"] = [edge for edge in definition["edges"]
                           if edge["source"] != "fallback" and edge["target"] != "fallback"]
    next(node for node in definition["nodes"]
         if node["type"] == "strategy")["decision_prompt"] = prompt
    document = {
        "router_id": str(UUID(int=904)), "router_name": "unit-router", "router_version": 1,
        "gateway_profile_id": "90000000-0000-4000-8000-000000000002",
        "status": "published", "owner_email": "offline@example.test",
        "assigned_user_ids": [], "allowed_subscription_ids": ["unit-subscription"],
        "definition": definition,
        "candidates_by_id": {str(model_id): {
            "model_id": str(model_id), "apim_alias": alias, "display_name": alias,
            "provider_name": "Unit", "runtime_name": "Unit", "profile": "openai-v1",
            "capabilities": [], "context_window": 16384,
            "input_cost_per_million": 1.0, "output_cost_per_million": 2.0,
            "effective_cost_per_million": 2.0,
        } for model_id, alias in ((first, "candidate-a"), (second, "candidate-b"))},
        "routing_models_by_id": {str(decision): {
            "model_id": str(decision), "apim_alias": "decision-alias",
            "upstream_model": "decision-deployment", "display_name": "Decision",
            "provider_name": "Unit", "runtime_name": "Unit",
            "decision_protocol": "chat_json", "auth_mode": "gateway_route",
            "capabilities": [], "max_tokens_field": "max_completion_tokens",
            "input_cost_per_million": 1.0, "output_cost_per_million": 2.0,
        }},
    }
    body = json.dumps({"model": "unit-router",
                       "messages": [{"role": "user", "content": "Select a candidate"}]})
    expressions = native_router_expressions()
    request = run_cases(compiled_expressions, tmp_path, [{
        "body": body, "subscription": True, "operation": "chat-completions",
        "expression": expression_id(expressions["routerDecisionBody"]),
        "variables": {
            "routerCachedEntityJson": json.dumps({"Document": json.dumps(document)}),
            "routerOriginalRequestBody": body,
            "routerCallerRequestId": str(UUID(int=906)),
            "routerRequestedModel": "unit-router",
            "routerDecisionRequestId": str(UUID(int=905)),
        },
        "steps": [{"variable": "routerPlanState",
                   "expression": expression_id(expressions["routerPlanState"])}],
    }])[0]
    decision_body = json.loads(request)
    assert decision_body["response_format"] == {"type": "json_object"}
    system = decision_body["messages"][0]["content"]
    assert system.startswith(prompt.split("\n")[0])
    assert "json" in system.casefold()


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("status_code,outcome", [
    (200, "succeeded"), (429, "rate_limited"), (504, "timeout"),
])
def test_native_router_model_decision_rewrites_only_to_an_eligible_gateway_alias(
    compiled_expressions: tuple[Path, str], tmp_path: Path, stream: bool,
    status_code: int, outcome: str,
) -> None:
    from tests.platform.api.test_model_router_api import model_based_definition

    first, second, decision = (UUID(int=value) for value in (901, 902, 903))
    definition = model_based_definition(decision, first, second)
    definition["nodes"] = [node for node in definition["nodes"] if node["type"] != "fallback"]
    definition["edges"] = [edge for edge in definition["edges"]
                           if edge["source"] != "fallback" and edge["target"] != "fallback"]
    candidates = {str(model_id): {
        "model_id": str(model_id), "apim_alias": alias, "display_name": alias,
        "provider_name": "Unit", "runtime_name": "Unit", "profile": "openai-v1",
        "capabilities": [], "context_window": 16384,
        "input_cost_per_million": 1.0, "output_cost_per_million": 2.0,
        "effective_cost_per_million": 2.0,
    } for model_id, alias in ((first, "candidate-a"), (second, "candidate-b"))}
    document = {
        "router_id": str(UUID(int=904)), "router_name": "unit-router", "router_version": 1,
        "gateway_profile_id": "90000000-0000-4000-8000-000000000002",
        "status": "published", "owner_email": "offline@example.test",
        "assigned_user_ids": [], "allowed_subscription_ids": ["unit-subscription"],
        "definition": definition,
        "candidates_by_id": candidates,
        "routing_models_by_id": {str(decision): {
            "model_id": str(decision), "apim_alias": "decision-alias",
            "upstream_model": "provider-deployment-not-a-public-alias",
            "display_name": "Decision", "provider_name": "Unit", "runtime_name": "Unit",
            "decision_protocol": "chat_json", "auth_mode": "gateway_route",
            "capabilities": [], "max_tokens_field": "max_completion_tokens",
            "input_cost_per_million": 1.0, "output_cost_per_million": 2.0,
        }},
    }
    body = json.dumps({
        "model": "unit-router", "messages": [{"role": "user", "content": "Select candidate B"}],
        "stream": stream, "router_context": {"task_type": "unit"},
    })
    expressions = native_router_expressions()
    variables = {
        "routerCachedEntityJson": json.dumps({"Document": json.dumps(document)}),
        "routerOriginalRequestBody": body,
        "routerCallerRequestId": str(UUID(int=906)),
        "routerRequestedModel": "unit-router",
        "routerDecisionRequestId": str(UUID(int=905)),
        "routerDecisionHttp": {
            "__response": True, "status": 200, "headers": {}, "body": json.dumps({
                "choices": [{"message": {"content": json.dumps({
                    "model_id": str(second), "rationale": "Eligible candidate B",
                })}}], "usage": {"prompt_tokens": 11, "completion_tokens": 2, "total_tokens": 13},
            }),
        },
    }
    case: dict[str, Any] = {"body": body, "subscription": True, "operation": "chat-completions",
            "variables": variables, "steps": [{
                "variable": "routerPlanState",
                "expression": expression_id(expressions["routerPlanState"]),
            }]}
    request, routed = run_cases(compiled_expressions, tmp_path, [
        {**case, "expression": expression_id(expressions["routerDecisionBody"])},
        {**case, "steps": [*case["steps"], {
            "variable": "routerPlanState",
            "expression": expression_id(expressions["routerDecisionResult"]),
        }], "expression": expression_id(expressions["routerCandidateBody"])},
    ])
    decision_body = json.loads(request)
    assert decision_body["model"] == "decision-alias" and decision_body["stream"] is False
    result = json.loads(routed)
    assert result["model"] == "candidate-b" and result["stream"] is stream
    assert "router_context" not in result
    assert result["messages"] == json.loads(body)["messages"]
    completion_steps = [*case["steps"], {
        "variable": "routerPlanState",
        "expression": expression_id(expressions["routerDecisionResult"]),
    }]
    if status_code >= 400 and "routerFailedAttempt" in expressions:
        completion_steps.append({
            "variable": "routerPlanState",
            "expression": expression_id(expressions["routerFailedAttempt"]),
        })
    completion_case = {**case, "response_status": status_code, "steps": [*completion_steps, {
        "variable": "routerOutboundCompleted",
        "expression": expression_id(expressions["routerOutboundCompleted"]),
    }], "expression": expression_id(expressions["routerTraceBody"])}
    entity = json.loads(run_cases(compiled_expressions, tmp_path, [completion_case])[0])
    trace = json.loads(entity["Document"])
    assert trace["native_usage_recorded"] is True
    assert trace["selected_model_id"] == str(second)
    assert len(trace["attempts"]) == 2
    decision_attempt, candidate_attempt = trace["attempts"]
    assert decision_attempt["attempt_role"] == "routing_decision"
    assert decision_attempt["outcome"] == "succeeded"
    assert candidate_attempt["attempt_role"] == "candidate"
    assert candidate_attempt["model_id"] == str(second)
    assert candidate_attempt["model_name"] == "candidate-b"
    assert candidate_attempt["status_code"] == status_code
    assert candidate_attempt["outcome"] == outcome
    assert candidate_attempt["sequence"] == 2


@pytest.mark.parametrize("operation,details_field,prompt_field,output_field", [
    ("chat-completions", "prompt_tokens_details", "prompt_tokens", "completion_tokens"),
    ("responses", "input_tokens_details", "input_tokens", "output_tokens"),
])
@pytest.mark.parametrize("read,write", [(0, 4520), (1000, 3520), (4520, 0), (0, 0)])
@pytest.mark.parametrize("normalized", [False, True])
@pytest.mark.parametrize("attempt_role", ["candidate", "routing_decision"])
def test_native_router_usage_counts_cache_writes_once(
    compiled_expressions: tuple[Path, str], tmp_path: Path, operation: str,
    details_field: str, prompt_field: str, output_field: str, read: int, write: int,
    normalized: bool, attempt_role: str,
) -> None:
    from tests.platform.api.test_model_router_api import model_based_definition

    first, second, decision = (UUID(int=value) for value in (901, 902, 903))
    definition = model_based_definition(decision, first, second)
    definition["nodes"] = [node for node in definition["nodes"] if node["type"] != "fallback"]
    definition["edges"] = [edge for edge in definition["edges"]
                           if edge["source"] != "fallback" and edge["target"] != "fallback"]
    document = {
        "router_id": str(UUID(int=904)), "router_name": "unit-router", "router_version": 1,
        "gateway_profile_id": "90000000-0000-4000-8000-000000000002",
        "status": "published", "owner_email": "offline@example.test",
        "assigned_user_ids": [], "allowed_subscription_ids": ["unit-subscription"],
        "definition": definition,
        "candidates_by_id": {str(model_id): {
            "model_id": str(model_id), "apim_alias": alias, "display_name": alias,
            "provider_name": "Unit", "runtime_name": "Unit", "profile": "openai-v1",
            "capabilities": [], "context_window": 16384,
            "input_cost_per_million": 1.25, "cached_cost_per_million": 0.125,
            "cache_write_cost_per_million": 1.5, "output_cost_per_million": 10.0,
            "effective_cost_per_million": 10.0,
        } for model_id, alias in ((first, "candidate-a"), (second, "candidate-b"))},
        "routing_models_by_id": {str(decision): {
            "model_id": str(decision), "apim_alias": "decision-alias",
            "upstream_model": "decision-deployment", "display_name": "Decision",
            "provider_name": "Unit", "runtime_name": "Unit",
            "decision_protocol": "chat_json", "auth_mode": "gateway_route",
            "capabilities": [], "max_tokens_field": "max_completion_tokens",
            "input_cost_per_million": 1.25, "cached_cost_per_million": 0.125,
            "cache_write_cost_per_million": 1.5, "output_cost_per_million": 10.0,
        }},
    }
    body = json.dumps({"model": "unit-router",
                       "messages": [{"role": "user", "content": "Select candidate B"}]})
    expressions = native_router_expressions()
    steps = [{"variable": "routerPlanState",
              "expression": expression_id(expressions[name])}
             for name in ("routerPlanState", "routerDecisionResult")]
    usage = {
        prompt_field: 4523, details_field: {"cached_tokens": read, "cache_write_tokens": write},
        output_field: 5, "total_tokens": 4528,
        **({"cached_tokens": read + write, "cache_write_tokens": write} if normalized else {}),
    }
    other_usage = {prompt_field: 11, output_field: 2, "total_tokens": 13}
    response = json.dumps({"model": "candidate-b", "usage": (
        usage if attempt_role == "candidate" else other_usage
    )})
    case: dict[str, Any] = {
        "body": body, "subscription": True, "operation": operation, "response": response,
        "variables": {
            "routerCachedEntityJson": json.dumps({"Document": json.dumps(document)}),
            "routerOriginalRequestBody": body,
            "routerCallerRequestId": str(UUID(int=906)),
            "routerRequestedModel": "unit-router",
            "routerDecisionRequestId": str(UUID(int=905)),
            "routerDecisionHttp": {
                "__response": True, "status": 200, "headers": {}, "body": json.dumps({
                    "choices": [{"message": {"content": json.dumps({
                        "model_id": str(second), "rationale": "Eligible candidate B",
                    })}}],
                    "usage": usage if attempt_role == "routing_decision" else other_usage,
                }),
            },
        },
        "steps": steps,
        "expression": expression_id(expressions["routerOutboundCompleted"]),
    }
    completed, stored = run_cases(compiled_expressions, tmp_path, [case, {
        **case,
        "steps": [*steps, {"variable": "routerOutboundCompleted",
                           "expression": expression_id(expressions["routerOutboundCompleted"])}],
        "expression": expression_id(expressions["routerTraceBody"]),
    }])
    trace = json.loads(json.loads(stored)["Document"])
    attempt = next(item for item in trace["attempts"] if item["attempt_role"] == attempt_role)
    assert (attempt["input_tokens"], attempt["cached_tokens"],
            attempt["cache_write_tokens"], attempt["output_tokens"]) == (
        4523 - read - write, read + write, write, 5,
    )
    assert attempt["input_tokens"] + attempt["cached_tokens"] + attempt["output_tokens"] == 4528
    assert attempt["estimated_cost"] == round(
        ((4523 - read - write) * 1.25 + read * 0.125 + write * 1.5 + 5 * 10.0) / 1_000_000, 8,
    )
    completion_result = json.loads(completed)
    if attempt_role == "candidate":
        assert completion_result["body"]["usage"] == {
            **usage, "cached_tokens": read + write, "cache_write_tokens": write,
        }
    else:
        decision_usage = trace["usage_records"][0]
        for field in ("input_tokens", "cached_tokens", "cache_write_tokens", "output_tokens",
                      "estimated_cost"):
            assert decision_usage[field] == attempt[field]


@pytest.mark.parametrize("normalized", [False, True])
@pytest.mark.parametrize("read,write", [(0, 4520), (1000, 3520), (4520, 0), (0, 0)])
def test_direct_model_client_usage_normalizes_cache_writes_once(
    compiled_expressions: tuple[Path, str], tmp_path: Path,
    normalized: bool, read: int, write: int,
) -> None:
    usage = {
        "prompt_tokens": 4523, "completion_tokens": 5, "total_tokens": 4528,
        "prompt_tokens_details": {"cached_tokens": read, "cache_write_tokens": write},
        **({"cached_tokens": read + write, "cache_write_tokens": write} if normalized else {}),
    }
    response = {"id": "unit-provider-request", "model": "unit-model", "usage": usage}
    expression = native_router_expressions()["directModelResponseBody"]
    case = {
        "body": "{}", "operation": "chat-completions", "response": json.dumps(response),
        "variables": {"routerCallerRequestId": str(UUID(int=906)),
                      "routerRequestedModel": "unit-model"},
        "expression": expression_id(expression),
    }
    rewritten = json.loads(run_cases(compiled_expressions, tmp_path, [case])[0])
    assert rewritten["usage"] == {
        **usage, "cached_tokens": read + write, "cache_write_tokens": write,
    }
    assert rewritten["usage"]["cached_tokens"] == read + write
    assert rewritten["usage"]["prompt_tokens"] == 4523
    assert rewritten["usage"]["total_tokens"] == 4528
    repeated = json.loads(run_cases(compiled_expressions, tmp_path, [{
        **case, "response": json.dumps(rewritten),
    }])[0])
    assert repeated["usage"] == rewritten["usage"]


@pytest.mark.parametrize("stream", [False, True])
def test_native_router_system_one_decision_uses_the_gateway_decision_operation(
    compiled_expressions: tuple[Path, str], tmp_path: Path, stream: bool,
) -> None:
    from tests.platform.api.test_model_router_api import model_based_definition

    first, second, decision = (UUID(int=value) for value in (901, 902, 903))
    definition = model_based_definition(decision, first, second)
    definition["nodes"] = [node for node in definition["nodes"] if node["type"] != "fallback"]
    definition["edges"] = [edge for edge in definition["edges"]
                           if edge["source"] != "fallback" and edge["target"] != "fallback"]
    document: dict[str, Any] = {
        "router_id": str(UUID(int=904)), "router_name": "unit-router", "router_version": 1,
        "gateway_profile_id": "90000000-0000-4000-8000-000000000002",
        "status": "published", "owner_email": "offline@example.test",
        "assigned_user_ids": [], "allowed_subscription_ids": ["unit-subscription"],
        "definition": definition,
        "candidates_by_id": {str(model_id): {
            "model_id": str(model_id), "apim_alias": alias, "display_name": alias,
            "provider_name": "Unit", "runtime_name": "Unit", "profile": "openai-v1",
            "capabilities": [], "context_window": 16384,
            "input_cost_per_million": 1.0, "output_cost_per_million": 2.0,
            "effective_cost_per_million": 2.0,
        } for model_id, alias in ((first, "candidate-a"), (second, "candidate-b"))},
        "routing_models_by_id": {str(decision): {
            "model_id": str(decision), "apim_alias": "decision-1",
            "upstream_model": "Decision-1-deployment", "display_name": "Decision-1",
            "provider_name": "Microsoft Foundry", "runtime_name": "Unit",
            "decision_protocol": "system_one", "auth_mode": "gateway_route",
            "capabilities": ["decision"], "input_cost_per_million": 0.042,
            "output_cost_per_million": 0.0,
        }},
    }
    body = json.dumps({
        "model": "unit-router", "messages": [{"role": "user", "content": "Prove a theorem"}],
        "stream": stream,
    })
    expressions = native_router_expressions()
    case: dict[str, Any] = {"body": body, "subscription": True, "operation": "chat-completions",
            "variables": {
                "routerCachedEntityJson": json.dumps({"Document": json.dumps(document)}),
                "routerOriginalRequestBody": body,
                "routerCallerRequestId": str(UUID(int=906)),
                "routerRequestedModel": "unit-router",
                "routerDecisionRequestId": str(UUID(int=905)),
                "routerDecisionHttp": {
                    "__response": True, "status": 200, "headers": {}, "body": json.dumps({
                        "answers": {"route": {
                            "choice": str(second), "confidence": 0.86, "type": "choice",
                            "probabilities": {str(first): 0.14, str(second): 0.86},
                        }},
                        "usage": {"input_tokens": 92, "output_tokens": 3},
                    }),
                },
            }, "steps": [{
                "variable": "routerPlanState",
                "expression": expression_id(expressions["routerPlanState"]),
            }]}
    decided = [*case["steps"], {
        "variable": "routerPlanState",
        "expression": expression_id(expressions["routerDecisionResult"]),
    }]
    url, request, routed, stored = run_cases(compiled_expressions, tmp_path, [
        {**case, "expression": expression_id(expressions["routerDecisionUrl"])},
        {**case, "expression": expression_id(expressions["routerDecisionBody"])},
        {**case, "steps": decided, "expression": expression_id(expressions["routerCandidateBody"])},
        {**case, "steps": [*decided, {
            "variable": "routerOutboundCompleted",
            "expression": expression_id(expressions["routerOutboundCompleted"]),
        }], "expression": expression_id(expressions["routerTraceBody"])},
    ])
    assert url == "https://unit.azure-api.net/turnstile/providers/microsoft/v1/systemone"
    decision_body = json.loads(request)
    assert set(decision_body) == {"model", "state", "questions"}
    assert decision_body["model"] == "decision-1"
    route = decision_body["questions"]["route"]
    assert route["type"] == "choice" and set(route["criteria"]) == {str(first), str(second)}
    assert analyze(compiled_expressions, tmp_path, "microsoft-decision", decision_body)[
        "error"] == ""
    assert json.loads(routed)["model"] == "candidate-b"
    trace = json.loads(json.loads(stored)["Document"])
    assert trace["native_usage_recorded"] is True
    assert trace["selected_model_id"] == str(second)
    decision_attempt = trace["attempts"][0]
    assert decision_attempt["attempt_role"] == "routing_decision"
    assert decision_attempt["decision_protocol"] == "system_one"
    assert decision_attempt["outcome"] == "succeeded"
    assert decision_attempt["request_id"] == str(UUID(int=905))
    assert decision_attempt["decision_probabilities"] == {str(first): 0.14, str(second): 0.86}
    chat = {**document["routing_models_by_id"][str(decision)], "decision_protocol": "chat_json"}
    chat_document = {**document, "routing_models_by_id": {str(decision): chat}}
    chat_url = run_cases(compiled_expressions, tmp_path, [{
        **case, "variables": {**case["variables"], "routerCachedEntityJson": json.dumps({
            "Document": json.dumps(chat_document),
        })}, "expression": expression_id(expressions["routerDecisionUrl"]),
    }])[0]
    assert chat_url == "https://unit.azure-api.net/turnstile/chat/completions"


@pytest.mark.parametrize("state_variable,expression_name", [
    ("routerOutboundCompleted", "routerNameHeader"),
    ("routerPlanState", "routerPlanStateNameHeader"),
    ("routerAnthropicCompleted", "routerAnthropicCompletedNameHeader"),
])
def test_native_router_name_header_is_ascii_for_any_router_name(
    compiled_expressions: tuple[Path, str], tmp_path: Path,
    state_variable: str, expression_name: str,
) -> None:
    expression = native_router_expressions()[expression_name]
    cases = [
        ("Unified Router 1", "Unified Router 1"),
        ("统一条件路由", "%E7%BB%9F%E4%B8%80%E6%9D%A1%E4%BB%B6%E8%B7%AF%E7%94%B1"),
        ("50% router", "50% router"), ("50%20 router", "50%20 router"),
        ("Printable ~% /?+;=,:\"", "Printable ~% /?+;=,:\""),
        ("Router\r\nx-injected: yes", "Router%0D%0Ax-injected%3A%20yes"),
        ("Router café \U0001f600", "Router%20caf%C3%A9%20%F0%9F%98%80"),
        ("路由 %\t名", "%E8%B7%AF%E7%94%B1%20%25%09%E5%90%8D"),
        *[(f"Router{chr(codepoint)}name", f"Router%{codepoint:02X}name")
          for codepoint in (*range(0x20), 0x7F)],
    ]

    values = run_cases(compiled_expressions, tmp_path, [{
        "body": "{}", "expression": expression_id(expression),
        "variables": {state_variable: json.dumps({"router_name": name})},
    } for name, _ in cases])

    assert values == [header for _, header in cases]
    assert all(" " <= character <= "~" for value in values for character in value)


def test_native_router_keeps_other_owner_name_access_after_stale_backfill(
    compiled_expressions: tuple[Path, str], tmp_path: Path,
    router_repository: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.platform.api.test_model_router_api import same_name_router_backfill_scenario

    before, after, second_id = same_name_router_backfill_scenario(router_repository, monkeypatch)
    expressions = native_router_expressions()
    body = json.dumps({
        "model": "Shared owner backfill", "messages": [{"role": "user", "content": "Hello"}],
    })
    cases = [{
        "expression": expression_id(expressions["routerPlanState"]),
        "body": body, "subscription": True, "operation": "chat-completions", "variables": {
            "routerCachedEntityJson": json.dumps(entity),
            "routerOriginalRequestBody": body,
            "routerRequestedModel": "Shared owner backfill",
            "routerCallerRequestId": str(UUID(int=907)),
        },
    } for entity in (before, after)]
    for result in run_cases(compiled_expressions, tmp_path, cases):
        planned = json.loads(result)
        assert not planned.get("access_denied", False)
        assert planned["router_id"] == str(second_id)
        assert planned["selected_candidate"]["model_id"]


def personal_router_document(*, assigned: bool = True) -> dict[str, Any]:
    from tests.platform.api.test_model_router_api import valid_definition

    candidate = str(UUID(int=901))
    return {
        "router_id": str(UUID(int=904)), "router_name": "Personal router",
        "router_version": 1, "gateway_profile_id": str(EPOCH), "status": "published",
        "owner_email": "another-owner",
        "assigned_user_ids": ["verified-person"] if assigned else [],
        "allowed_subscription_ids": ["unit-subscription"],
        "candidate_model_ids": [candidate], "definition": valid_definition(UUID(candidate)),
        "candidates_by_id": {candidate: {
            "model_id": candidate, "apim_alias": "candidate-a", "display_name": "Candidate",
            "provider_name": "Unit", "runtime_name": "Unit", "profile": "openai-v1",
            "capabilities": ["chat"], "context_window": 32768,
            "input_cost_per_million": 1.0, "output_cost_per_million": 2.0,
            "effective_cost_per_million": 2.0,
        }}, "routing_models_by_id": {},
    }


@pytest.mark.parametrize("assigned", [False, True])
def test_native_personal_router_uses_the_verified_person_not_the_shared_subscription(
    compiled_expressions: tuple[Path, str], tmp_path: Path, assigned: bool,
) -> None:
    document = personal_router_document(assigned=assigned)
    body = json.dumps({
        "model": document["router_id"], "messages": [{"role": "user", "content": "Hello"}],
    })
    planned = json.loads(run_cases(compiled_expressions, tmp_path, [{
        "expression": expression_id(native_router_expressions(personal=True)["routerPlanState"]),
        "body": body, "subscription": True, "operation": "chat-completions",
        "variables": {
            "routerCachedEntityJson": json.dumps({"Document": json.dumps(document)}),
            "routerOriginalRequestBody": body, "routerRequestedModel": document["router_id"],
            "routerCallerRequestId": str(UUID(int=907)), "gatewayUserGrantAllowed": True,
            "budgetDelegationToken": {"person_id": "verified-person"},
        },
    }])[0])
    assert bool(planned.get("access_denied")) is not assigned
    if assigned:
        assert planned["router_id"] == document["router_id"]
        assert planned["selected_candidate"]["model_id"] == document["candidate_model_ids"][0]


def test_native_creator_metadata_cannot_restore_a_revoked_router_assignment(
    compiled_expressions: tuple[Path, str], tmp_path: Path,
) -> None:
    document = personal_router_document(assigned=False)
    document["owner_email"] = "verified-person"
    body = json.dumps({
        "model": document["router_id"], "messages": [{"role": "user", "content": "Hello"}],
    })
    expressions = native_router_expressions(personal=True)
    planned, catalog = run_cases(compiled_expressions, tmp_path, [{
        "expression": expression_id(expressions["routerPlanState"]),
        "body": body, "subscription": True, "operation": "chat-completions",
        "variables": {
            "routerCachedEntityJson": json.dumps({"Document": json.dumps(document)}),
            "routerOriginalRequestBody": body, "routerRequestedModel": document["router_id"],
            "routerCallerRequestId": str(UUID(int=907)), "gatewayUserGrantAllowed": True,
            "budgetDelegationToken": {"person_id": "verified-person"},
        },
    }, {
        "expression": expression_id(expressions["personalRouterCatalog"]),
        "body": "{}", "method": "GET", "operation": "models", "subscription": True,
        "variables": {
            "gatewayUserGrantAllowed": True,
            "budgetDelegationToken": {"person_id": "verified-person"},
            "gatewayUserGrantRead": {
                "__response": True, "status": 200, "headers": {},
                "body": json.dumps({"Document": json.dumps({
                    "role_allowed_models": [document["router_id"]],
                    "router_allowed_models": [document["router_id"]],
                })}),
            },
            "routerCatalogPage": json.dumps({"value": [{
                "PrimaryEntry": True, "Status": "published", "Document": json.dumps(document),
            }]}),
            "routerInternalCatalogResp": {
                "__response": True, "status": 200, "headers": {}, "body": '{"data":[]}',
            },
        },
    }])
    assert json.loads(planned)["access_denied"] is True
    assert json.loads(catalog)["data"] == []


@pytest.mark.parametrize("authorized", [False, True])
def test_native_personal_router_catalog_respects_live_role_authorization(
    compiled_expressions: tuple[Path, str], tmp_path: Path, authorized: bool,
) -> None:
    document = personal_router_document()
    result = run_cases(compiled_expressions, tmp_path, [{
        "expression": expression_id(
            native_router_expressions(personal=True)["personalRouterCatalog"],
        ),
        "body": "{}", "method": "GET", "operation": "models", "subscription": True,
        "variables": {
            "gatewayUserGrantAllowed": True,
            "budgetDelegationToken": {"person_id": "verified-person"},
            "gatewayUserGrantRead": {
                "__response": True, "status": 200, "headers": {},
                "body": json.dumps({"Document": json.dumps({
                    "role_allowed_models": [document["router_id"]],
                    "router_allowed_models": [document["router_id"]] if authorized else [],
                })}),
            },
            "routerCatalogPage": json.dumps({"value": [{
                "PrimaryEntry": True, "Status": "published", "Document": json.dumps(document),
            }]}),
            "routerInternalCatalogResp": {
                "__response": True, "status": 200, "headers": {}, "body": '{"data":[]}',
            },
        },
    }])[0]
    assert [row["id"] for row in json.loads(result)["data"]] == (
        [document["router_id"]] if authorized else []
    )


def test_personal_router_uuid_lookup_isolates_other_owners_with_the_same_name(
    compiled_expressions: tuple[Path, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from dataclasses import replace
    from uuid import uuid4

    from tests.backend.model_platform.test_client_user_service import client_service
    from tests.platform.api.test_model_router_api import (
        fallback_definition,
        router_table_transport,
        valid_definition,
    )
    from turnstile_core.domain.model_router import ModelRouter
    from turnstile_core.integrations.router_table_projection import (
        ROUTER_CATALOG_PARTITION,
        RouterTableProjector,
        router_id_row_key,
        router_row_key,
    )

    expressions = native_router_expressions(personal=True)
    service, repository, person = client_service()
    person = replace(person, role="member", governance_user_id="verified-person")
    selected = service.default_subscription(person)
    first, second = (UUID(row["model_id"]) for row in selected["models"][:2])
    routers = []
    for definition, assigned in (
        (valid_definition(first), True),
        (valid_definition(second), True),
        (fallback_definition(first, second), False),
    ):
        owner_id = uuid4()
        owner = str(owner_id)
        row = repository.create_model_router(owner_id, owner, {
            "name": "Shared router", "description": "", "definition": definition,
            "updated_by": owner,
        })
        assert row is not None
        router_id = UUID(str(row["id"]))
        published = repository.publish_model_router(router_id, owner_id, owner)
        assert published is not None
        if assigned:
            repository.set_model_router_assignment(router_id, person.effective_user_id, True, owner)
        routers.append(ModelRouter.model_validate(published))
    repository.user_model_policies[person.effective_user_id] = {
        "user_id": person.effective_user_id, "model_ids": [],
    }
    repository.gateway_publications[0]["resource_manifest"] = {"fixed_route_program": {
        "router_enabled": True, "personal_router_enabled": True,
        "program": {"scope": {"target_id": selected["gateway_id"]}},
    }}
    service.settings.client_gateway_enabled = True
    catalog = service.catalog({"id": uuid4(), "selection": selected}, person, fresh=True)
    assert set(catalog["models"]) == {str(router.id) for router in routers[:2]}
    assert {row["name"] for row in catalog["models"].values()} == {"Shared router"}
    table = router_table_transport(monkeypatch)
    projector = RouterTableProjector("https://unitstore.table.core.windows.net", "Ledger")
    for router in routers:
        assert projector.upsert_router(
            router, repository.registry(), assigned_user_ids=[person.effective_user_id]
            if router is not routers[2] else [],
        )
    assert "AlternateDocuments" in table.entities[
        ROUTER_CATALOG_PARTITION, router_row_key("Shared router")
    ]
    for router, expected in zip(routers[:2], (first, second), strict=True):
        body = json.dumps({
            "model": str(router.id), "messages": [{"role": "user", "content": "Hello"}],
        })
        lookup = run_cases(compiled_expressions, tmp_path, [{
            "expression": expression_id(expressions["routerLookupRowKey"]),
            "body": body, "subscription": True,
            "subscription_id": "turnstile-user-" + "7" * 32,
            "variables": {"routerRequestedModel": str(router.id)},
        }])[0]
        assert lookup == router_id_row_key(router.id)
        entity = table.entities[ROUTER_CATALOG_PARTITION, lookup]
        document = json.loads(entity["Document"])
        document["gateway_profile_id"] = str(EPOCH)
        serialized = json.dumps(document)
        entity = {
            **entity, "Document": serialized,
            "Sha256": hashlib.sha256(serialized.encode()).hexdigest(),
        }
        variables = {
            "routerCachedEntityJson": json.dumps(entity), "routerLookupRowKey": lookup,
            "routerOriginalRequestBody": body, "routerRequestedModel": str(router.id),
            "routerCallerRequestId": str(UUID(int=907)), "gatewayUserGrantAllowed": True,
            "budgetDelegationToken": {"person_id": person.effective_user_id},
        }
        cases = [{
            "expression": expression_id(expressions[key]),
            "body": body, "subscription": True, "operation": "chat-completions",
            "variables": variables,
        } for key in ("routerNativeDocumentReady", "routerPlanState")]
        ready, planned = run_cases(compiled_expressions, tmp_path, cases)
        assert ready is True
        assert json.loads(planned)["selected_candidate"]["model_id"] == str(expected)


def test_router_uuid_namespace_survives_ordinary_publication_and_deletion_of_a_uuid_named_router(
    compiled_expressions: tuple[Path, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from dataclasses import replace
    from uuid import uuid4

    from backend.services.model_router_service import ModelRouterService
    from tests.backend.model_platform.test_client_user_service import client_service
    from tests.platform.api.test_model_router_api import (
        fallback_definition,
        router_table_transport,
        valid_definition,
    )
    from turnstile_core.domain.model_router import ModelRouterDefinition, ModelRouterWrite
    from turnstile_core.integrations.router_table_projection import (
        ROUTER_CATALOG_PARTITION,
        RouterTableProjector,
        router_id_row_key,
        router_row_key,
    )

    service, repository, person = client_service()
    person = replace(person, role="member", governance_user_id="verified-person")
    selected = service.default_subscription(person)
    first, second = (UUID(row["model_id"]) for row in selected["models"][:2])
    table = router_table_transport(monkeypatch)
    owner = uuid4()
    lifecycle = ModelRouterService(repository, identity=replace(
        person, id=str(owner), email=str(owner), role="owner", governance_user_id=None,
    ))
    draft = lifecycle.create(
        ModelRouterWrite(
            name="Assigned Router",
            definition=ModelRouterDefinition.model_validate(valid_definition(first)),
        ),
        owner, str(owner), "owner",
    )
    assert lifecycle.validate(draft.id, owner, str(owner), "owner").valid
    assigned = lifecycle.publish(draft.id, owner, str(owner), "owner")
    repository.set_model_router_assignment(
        assigned.id, person.effective_user_id, True, str(owner),
    )
    projector = RouterTableProjector("https://unitstore.table.core.windows.net", "Ledger")
    assert projector.upsert_router(
        assigned, repository.registry(), assigned_user_ids=[person.effective_user_id],
    )
    identity_key = (ROUTER_CATALOG_PARTITION, router_id_row_key(assigned.id))
    before = dict(table.entities[identity_key])
    legacy_key = (ROUTER_CATALOG_PARTITION, router_row_key(str(assigned.id)))
    table.entities[legacy_key] = {**before, "RowKey": legacy_key[1]}
    table.etags[legacy_key] = 'W/"legacy-id"'
    other_owner = uuid4()
    lifecycle = ModelRouterService(repository, identity=replace(
        person, id=str(other_owner), email=str(other_owner), role="owner", governance_user_id=None,
    ))
    draft = lifecycle.create(
        ModelRouterWrite(
            name=str(assigned.id), definition=ModelRouterDefinition.model_validate(
                fallback_definition(first, second),
            ),
        ), other_owner, str(other_owner), "owner",
    )
    assert lifecycle.validate(draft.id, other_owner, str(other_owner), "owner").valid
    conflicting = lifecycle.publish(draft.id, other_owner, str(other_owner), "owner")
    assert table.entities[identity_key] == before
    assert table.entities[legacy_key]["RouterId"] == str(conflicting.id)
    assert projector.upsert_router(
        assigned, repository.registry(), assigned_user_ids=[person.effective_user_id],
    )
    assert "AlternateDocuments" not in table.entities[legacy_key]
    assert table.entities[legacy_key]["RouterId"] == str(conflicting.id)
    expressions = native_router_expressions(personal=True)
    body = json.dumps({
        "model": str(assigned.id), "messages": [{"role": "user", "content": "Hello"}],
    })
    lookup = run_cases(compiled_expressions, tmp_path, [{
        "expression": expression_id(expressions["routerLookupRowKey"]),
        "body": body, "subscription": True,
        "subscription_id": "turnstile-user-" + "7" * 32,
        "variables": {"routerRequestedModel": str(assigned.id)},
    }])[0]
    assert lookup == identity_key[1] and lookup != legacy_key[1]
    cases: list[dict[str, Any]] = []
    for entity in (before, table.entities[identity_key]):
        document = json.loads(entity["Document"])
        document["gateway_profile_id"] = str(EPOCH)
        serialized = json.dumps(document)
        variables = {
            "routerLookupRowKey": lookup, "routerRequestedModel": str(assigned.id),
            "routerCachedEntityJson": json.dumps({
                **entity, "Document": serialized,
                "Sha256": hashlib.sha256(serialized.encode()).hexdigest(),
            }),
            "routerOriginalRequestBody": body, "routerCallerRequestId": str(UUID(int=907)),
            "gatewayUserGrantAllowed": True,
            "budgetDelegationToken": {"person_id": person.effective_user_id},
        }
        cases.extend({
            "expression": expression_id(expressions[key]),
            "body": body, "variables": variables,
            "operation": "chat-completions", "subscription": True,
        } for key in ("routerNativeDocumentReady", "routerPlanState"))
    ready_before, plan_before, ready_after, plan_after = run_cases(
        compiled_expressions, tmp_path, cases,
    )
    assert ready_before is ready_after is True
    assert all(
        json.loads(plan)["selected_candidate"]["model_id"] == str(first)
        for plan in (plan_before, plan_after)
    )
    projector.delete_router(assigned.id, assigned.name)
    assert identity_key not in table.entities
    assert table.entities[legacy_key]["RouterId"] == str(conflicting.id)
    conflicting_key = (ROUTER_CATALOG_PARTITION, router_id_row_key(conflicting.id))
    assert conflicting_key in table.entities
    projector.delete_router(conflicting.id, conflicting.name)
    assert conflicting_key not in table.entities and legacy_key not in table.entities


def test_router_lookup_keeps_legacy_name_priority_and_personal_uuid_isolation(
    compiled_expressions: tuple[Path, str], tmp_path: Path,
) -> None:
    from turnstile_core.integrations.router_table_projection import (
        router_id_row_key,
        router_row_key,
    )

    router_id = str(UUID(int=904))
    expressions = native_router_expressions(personal=True)
    cases = []
    for personal in (False, True):
        cases.append({
            "expression": expression_id(expressions["routerLookupRowKey"]),
            "body": "{}", "subscription": True,
            "subscription_id": "turnstile-user-" + "7" * 32 if personal else "unit-subscription",
            "variables": {"routerRequestedModel": router_id},
        })
    for cached, key in (
        ("turnstile-router-miss", router_row_key(router_id)),
        ('{"Document":"present"}', router_row_key(router_id)),
        ("turnstile-router-miss", router_id_row_key(router_id)),
    ):
        cases.append({
            "expression": expression_id(expressions["routerIdFallbackCondition"]), "body": "{}",
            "variables": {
                "routerRequestedModel": router_id, "routerLookupRowKey": key,
                "routerCachedEntityJson": cached,
            },
        })
    assert run_cases(compiled_expressions, tmp_path, cases) == [
        router_row_key(router_id), router_id_row_key(router_id), True, False, False,
    ]


@pytest.mark.parametrize("collision", [False, True])
def test_hidden_personal_router_cannot_intercept_a_physical_model_invocation(
    compiled_expressions: tuple[Path, str], tmp_path: Path, collision: bool,
) -> None:
    from tests.platform.api.test_model_router_api import valid_definition

    expressions = native_router_expressions(personal=True)
    document = personal_router_document()
    candidate_id = str(UUID(int=902))
    candidate = {
        **next(iter(document["candidates_by_id"].values())),
        "model_id": candidate_id, "apim_alias": "candidate-b",
    }
    document.update(
        router_name="candidate-a" if collision else "Personal router",
        candidate_model_ids=[candidate_id], candidates_by_id={candidate_id: candidate},
        definition=valid_definition(UUID(candidate_id)),
    )
    requested_model = "candidate-a" if collision else document["router_id"]
    body = json.dumps({
        "model": requested_model, "messages": [{"role": "user", "content": "Hello"}],
        "router_context": {"session_id": "fixture"},
    })
    steps = [{
        "variable": "routerMatched", "expression": expression_id(
            expressions["personalRouterMatched"],
        ),
    }, {
        "body": True, "expression": expression_id(expressions["routerPhysicalBody"]),
        "condition": expression_id(expressions["routerNotMatchedCondition"]),
    }]
    for key, target in (
        ("routerPlanState", {"variable": "routerPlanState"}),
        ("routerModelAdmission", {"variable": "gatewayUserRouterModel"}),
        ("routerCandidateBody", {"body": True}),
    ):
        steps.append({
            **target, "expression": expression_id(expressions[key]),
            "condition": expression_id(expressions["routerMatchedCondition"]),
        })
    expected = "candidate-a" if collision else "candidate-b"
    result = run_cases(compiled_expressions, tmp_path, [{
        "expression": expression_id(expressions["gatewayUserPhysicalModel"]),
        "body": body, "steps": steps, "subscription": True, "operation": "chat-completions",
        "expected_body": json.dumps({
            "model": expected, "messages": [{"role": "user", "content": "Hello"}],
        }, separators=(",", ":")),
        "variables": {
            "gatewayUserGrantAllowed": True,
            "gatewayUserGrantRead": {
                "__response": True, "status": 200, "headers": {},
                "body": json.dumps({"Document": json.dumps({
                    "role_allowed_models": ["candidate-a", "candidate-b", document["router_id"]],
                    "router_allowed_models": [document["router_id"]],
                })}),
            },
            "budgetDelegationToken": {"person_id": "verified-person"},
            "routerCachedEntityJson": json.dumps({"Document": json.dumps(document)}),
            "routerOriginalRequestBody": body, "routerRequestedModel": requested_model,
            "routerCallerRequestId": str(UUID(int=907)),
        },
    }])[0]
    assert result == expected


@pytest.mark.parametrize("routed", [False, True])
@pytest.mark.parametrize("subrequest", [False, True])
def test_personal_router_and_restricted_application_use_distinct_admission_models(
    compiled_expressions: tuple[Path, str], tmp_path: Path, routed: bool, subrequest: bool,
) -> None:
    expressions = native_router_expressions(personal=True)
    document = personal_router_document()
    body = json.dumps({
        "model": document["router_id"] if routed else "candidate-a",
        "messages": [{"role": "user", "content": "Hello"}],
    })
    steps = []
    if routed:
        steps.extend([
            {"variable": "routerPlanState", "expression": expression_id(
                expressions["routerPlanState"],
            )},
            {"variable": "gatewayUserRouterModel", "expression": expression_id(
                expressions["routerModelAdmission"],
            )},
            {"body": True, "expression": expression_id(expressions["routerCandidateBody"])},
        ])
    steps.extend([
        {"variable": "requestedModel", "expression": expression_id(
            expressions["gatewayUserPhysicalModel"],
        )},
        {"header": "x-hive-model", "expression": expression_id(expressions["physicalModelHeader"])},
        {"header": "x-model-id", "expression": expression_id(expressions["personalModelHeader"])},
        {"variable": "requestedModel", "expression": expression_id(expressions["requestedModel"])},
        {"variable": "applicationRequestedModel", "expression": expression_id(
            expressions["applicationRequestedModel"],
        )},
    ])
    case = {
        "body": body, "steps": steps, "subscription": True, "operation": "chat-completions",
        "expected_body": json.dumps({
            "model": "candidate-a", "messages": [{"role": "user", "content": "Hello"}],
        }, separators=(",", ":")) if routed else body,
        "headers": {
            "x-model-id": "router:" + document["router_id"],
            **({"x-turnstile-router-subrequest": "1"} if subrequest else {}),
        },
        "variables": {
            "gatewayUserPresented": True, "gatewayUserGrantAllowed": True,
            "budgetDelegatedPerson": True, "selectedBudgetModelKey": "candidate-a",
            "budgetDelegationToken": {"person_id": "verified-person"},
            "routerCachedEntityJson": json.dumps({"Document": json.dumps(document)}),
            "routerOriginalRequestBody": body, "routerRequestedModel": document["router_id"],
            "routerCallerRequestId": str(UUID(int=907)),
            "ledgerState": {"modelStatus": "ok", "modelsAllowed": (
                "|router:" + document["router_id"] + "|"
            )},
            "applicationLedgerState": {"modelStatus": "ok", "modelsAllowed": "|candidate-a|"},
        },
    }
    results = run_cases(compiled_expressions, tmp_path, [
        {**case, "expression": expression_id(expressions[name])}
        for name in ("modelAdmission", "applicationModelAdmission")
    ])
    assert results == ["ok" if routed else "denied", "ok"]


@pytest.mark.parametrize("mutation", [
    "valid", "missing", "body", "token", "subscription", "operation", "request", "signature",
    "expired",
])
def test_personal_router_decision_proof_is_bound_to_the_actual_internal_request(
    compiled_expressions: tuple[Path, str], tmp_path: Path, mutation: str,
) -> None:
    import hmac

    expressions = native_router_expressions(personal=True)
    document = personal_router_document()
    request_id = str(UUID(int=907))
    body = '{"model":"routing-model","messages":[{"role":"user","content":"Hello"}]}'
    subscription = "turnstile-user-" + "7" * 32
    token = "Bearer signed-personal-token"
    proof = run_cases(compiled_expressions, tmp_path, [{
        "expression": expression_id(expressions["routerDecisionProof"]),
        "body": "{}", "subscription": True, "subscription_id": subscription,
        "headers": {"Authorization": token},
        "variables": {
            "gatewayUserGrantAllowed": True, "routerDecisionRequestId": request_id,
            "routerDecisionBody": body, "routerPlanState": json.dumps({
                "router_id": document["router_id"], "routing_model_id": "routing-model",
                "routing_models_by_id": {"routing-model": {"decision_protocol": "chat_json"}},
            }),
        },
    }])[0]
    if mutation == "expired":
        metadata = base64.b64encode(json.dumps({
            "router": "router:" + document["router_id"],
            "expires": int(datetime.now(UTC).timestamp()) - 1,
        }).encode()).decode()
        message = (
            f"turnstile-router-decision-v1\n{EPOCH}\nunit-turnstile\nchat-completions\n"
            f"{subscription}\n{token}\n{request_id}\n{metadata}\n{body}"
        )
        signature = base64.b64encode(hmac.digest(
            b"{{unit-router-proof}}", message.encode(), "sha256",
        )).decode()
        proof = metadata + "." + signature
    headers = {
        "Authorization": token + ("-other" if mutation == "token" else ""),
        "x-request-id": str(UUID(int=908)) if mutation == "request" else request_id,
        "x-turnstile-router-proof": proof + ("A" if mutation == "signature" else ""),
    }
    if mutation == "missing":
        del headers["x-turnstile-router-proof"]
    result = run_cases(compiled_expressions, tmp_path, [{
        "expression": expression_id(expressions["routerDecisionAdmission"]),
        "body": body + (" " if mutation == "body" else ""),
        "subscription": True,
        "subscription_id": "other" if mutation == "subscription" else subscription,
        "operation": "microsoft-decision" if mutation == "operation" else "chat-completions",
        "headers": headers, "variables": {},
    }])[0]
    assert result == ("router:" + document["router_id"] if mutation == "valid" else "")


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("operation", ["chat-completions", "microsoft-decision"])
def test_jwt_only_router_admits_keyless_decisions_and_catalog_with_verified_identity(
    compiled_expressions: tuple[Path, str], tmp_path: Path, legacy: bool, operation: str,
) -> None:
    expressions = jwt_native_router_expressions(legacy)
    document = personal_router_document()
    from tests.backend.model_platform.test_client_jwt_gateway import router_source_program

    document["gateway_profile_id"] = router_source_program(legacy=legacy).binding.scope.target_id
    body = '{"model":"routing-model","messages":[{"role":"user","content":"Hello"}]}'
    request = str(UUID(int=907))
    identity = {
        "person_id": "verified-person",
        "apim_subscription_id": "turnstile-user-" + "7" * 32,
    }
    variables: dict[str, Any] = {
        "gatewayUserGrantAllowed": True, "budgetDelegationToken": identity,
        "routerDecisionRequestId": request, "routerDecisionBody": body,
        "routerRequestedModel": document["router_id"],
        "routerPlanState": json.dumps({
            "router_id": document["router_id"], "routing_model_id": "routing-model",
            "routing_models_by_id": {"routing-model": {
                "decision_protocol": (
                    "system_one" if operation == "microsoft-decision" else "chat_json"
                ),
            }},
        }),
    }
    proof, rejected, catalog_allowed, lookup = run_cases(compiled_expressions, tmp_path, [{
        "expression": expression_id(expressions["proof"]), "body": "{}",
        "subscription": False, "headers": {"Authorization": "Bearer verified-jwt"},
        "variables": variables,
    }, {
        "expression": expression_id(expressions["reject"]), "body": "{}",
        "subscription": False, "variables": variables,
    }, {
        "expression": expression_id(expressions["catalogCondition"]), "body": "{}",
        "subscription": False, "method": "GET", "operation": "models", "variables": variables,
    }, {
        "expression": expression_id(expressions["lookup"]), "body": "{}",
        "subscription": False, "variables": variables,
    }])
    assert proof and rejected is False and catalog_allowed is True
    assert lookup == "router-id:" + hashlib.sha256(document["router_id"].encode()).hexdigest()
    admission = expressions[
        "decisionAdmission" if operation == "microsoft-decision" else "chatAdmission"
    ]
    result = run_cases(compiled_expressions, tmp_path, [{
        "expression": expression_id(admission), "body": body, "operation": operation,
        "subscription": False, "variables": variables,
        "headers": {"Authorization": "Bearer verified-jwt", "x-request-id": request,
                    "x-turnstile-router-proof": proof},
    }])[0]
    assert result == "router:" + document["router_id"]
    variables.update({
        "gatewayUserGrantRead": {
            "__response": True, "status": 200, "headers": {},
            "body": json.dumps({"Document": json.dumps({
                "role_allowed_models": [document["router_id"]],
                "router_allowed_models": [document["router_id"]],
            })}),
        },
        "routerCatalogPage": json.dumps({"value": [{
            "PrimaryEntry": True, "Status": "published", "Document": json.dumps(document),
        }]}),
        "routerInternalCatalogResp": {
            "__response": True, "status": 200, "headers": {}, "body": '{"data":[]}',
        },
    })
    catalog = run_cases(compiled_expressions, tmp_path, [{
        "expression": expression_id(expressions["catalog"]), "body": "{}",
        "subscription": False, "method": "GET", "operation": "models", "variables": variables,
    }])[0]
    assert [item["id"] for item in json.loads(catalog)["data"]] == [document["router_id"]]


def native_router_catalog_policy(models_path: str = "/v1/models") -> ET.Element:
    from tests.backend.model_platform.test_apim_onboarding import (
        onboarding_configuration,
        onboarding_plan,
    )
    from turnstile_core.domain.gateway_targets import CapabilitySupport
    from turnstile_core.integrations.apim_onboarding_policy import render_onboarding_fixed_program

    plan = onboarding_plan(service_tier="StandardV2")
    program = render_onboarding_fixed_program(
        plan.request, onboarding_configuration(),
        (ROOT / "infra/policies/foundry-finops-policy.xml").read_text(),
        self_hosted_gateway=CapabilitySupport.UNSUPPORTED,
    )
    assert program.binding.router_enabled
    if models_path != program.binding.models_path:
        return ET.fromstring(storage_routes.models_operation(
            program.binding.model_copy(update={"models_path": models_path}),
        ))
    return ET.fromstring(dict(program.operation_policies)["models"])


def test_router_enabled_models_operation_merges_routers_before_fixed_catalog_returns() -> None:
    inbound = native_router_catalog_policy().find("inbound")
    assert inbound is not None
    stage = next(
        (child for child in inbound
         if child.find(".//set-variable[@name='routerMergedCatalogBody']") is not None),
        None,
    )
    assert stage is not None, "Router-enabled models operation omits the published Router catalogue"
    inherited = inbound.find("base")
    assert inherited is not None
    assert list(inbound).index(stage) < list(inbound).index(inherited)
    merged = stage.find(".//set-variable[@name='routerMergedCatalogBody']")
    complete = stage.find(".//set-variable[@name='routerCatalogComplete']")
    assert merged is not None and complete is not None
    owner = next(node for node in stage.iter() if merged in list(node))
    failure = next(node for node in owner
                   if node.find(".//set-status[@code='502']") is not None)
    success = next(node for node in owner
                   if node.find(".//set-status[@code='200']") is not None)
    children = list(owner)
    assert children.index(merged) < children.index(complete) < children.index(failure)
    assert children.index(failure) < children.index(success)


def native_router_catalog_expressions(models_path: str = "/v1/models") -> dict[str, str]:
    policy = native_router_catalog_policy(models_path)
    expressions = {
        node.attrib["name"]: node.attrib["value"]
        for node in policy.iter("set-variable")
        if node.attrib["value"].startswith("@")
    }
    guard = policy.find("./inbound/choose/when")
    assert guard is not None
    expressions["catalogCondition"] = guard.attrib["condition"]
    internal_catalog = guard.find("choose/when")
    assert internal_catalog is not None
    expressions["internalCatalogSuccess"] = internal_catalog.attrib["condition"]
    forwarded = guard.find("choose/otherwise/choose/when")
    if forwarded is not None:
        expressions["internalCatalogResponsePresent"] = forwarded.attrib["condition"]
    url = policy.find(
        ".//send-request[@response-variable-name='routerInternalCatalogResp']/set-url",
    )
    assert url is not None and url.text is not None
    expressions["catalogUrl"] = url.text
    page_url = policy.find(
        ".//send-request[@response-variable-name='routerCatalogTableResp']/set-url",
    )
    assert page_url is not None and page_url.text is not None
    expressions["routerCatalogUrl"] = page_url.text
    failure = next(node for node in policy.iter("when")
                   if node.find("./return-response/set-status[@code='502']") is not None)
    expressions["catalogFailureCondition"] = failure.attrib["condition"]
    return expressions


@pytest.mark.parametrize("status", [None, 401, 403, 503])
def test_fixed_router_catalog_internal_failures_never_fall_through_to_physical_success(
    compiled_expressions: tuple[Path, str], tmp_path: Path, status: int | None,
) -> None:
    expressions = native_router_catalog_expressions()
    variables = {} if status is None else {
        "routerInternalCatalogResp": {
            "__response": True, "status": status, "headers": {},
            "body": '{"error":{"code":"unit-catalog-denied"}}',
        },
    }
    assert run_cases(compiled_expressions, tmp_path, [{
        "expression": expression_id(expressions["internalCatalogSuccess"]),
        "body": "{}", "operation": "models", "variables": variables,
    }])[0] is False
    policy = native_router_catalog_policy()
    fallback = policy.find("./inbound/choose/when/choose/otherwise/choose")
    assert fallback is not None, "Internal catalogue failure falls through to a physical-only 200"
    forwarded = run_cases(compiled_expressions, tmp_path, [{
        "expression": expression_id(expressions["internalCatalogResponsePresent"]),
        "body": "{}", "operation": "models", "variables": variables,
    }])[0]
    assert forwarded is (status is not None)
    response = fallback.find("when/return-response" if forwarded else "otherwise/return-response")
    assert response is not None
    if forwarded:
        assert response.attrib == {"response-variable-name": "routerInternalCatalogResp"}
        assert not list(response)
    else:
        code = response.find("set-status")
        body = response.find("set-body")
        assert code is not None and code.attrib["code"] == "502"
        assert body is not None and "router_catalog_unavailable" in (body.text or "")


@pytest.mark.parametrize("headers,subscription_id,allowed", [
    ({"Ocp-Apim-Subscription-Key": "unit-only-key"}, "unit-subscription", True),
    ({}, "unit-subscription", False),
    ({"Ocp-Apim-Subscription-Key": "unit-only-key", "Authorization": "Bearer opaque"},
     "unit-subscription", False),
    ({"Ocp-Apim-Subscription-Key": "unit-only-key", "x-turnstile-delegation-token": "opaque"},
     "unit-subscription", False),
    ({"Ocp-Apim-Subscription-Key": "unit-only-key", "x-turnstile-internal-catalog": "1"},
     "unit-subscription", False),
    ({"Ocp-Apim-Subscription-Key": "unit-only-key", "x-turnstile-availability-probe": "1"},
     "unit-subscription", False),
    ({"Ocp-Apim-Subscription-Key": "unit-only-key"}, "unit-publisher-probe", False),
])
def test_fixed_router_catalog_preserves_probe_and_other_auth_modes(
    compiled_expressions: tuple[Path, str], tmp_path: Path,
    headers: dict[str, str], subscription_id: str, allowed: bool,
) -> None:
    result = run_cases(compiled_expressions, tmp_path, [{
        "expression": expression_id(native_router_catalog_expressions()["catalogCondition"]),
        "body": "{}", "method": "GET", "operation": "models",
        "subscription": True, "subscription_id": subscription_id,
        "headers": headers, "variables": {},
    }])[0]
    assert result is allowed


@pytest.mark.parametrize("fault", [
    None, "subscription", "candidate", "gateway", "empty-base",
    "bad-version", "bad-document", "empty-document",
])
def test_fixed_router_catalog_preserves_models_and_excludes_unauthorized_routers(
    compiled_expressions: tuple[Path, str], tmp_path: Path, fault: str | None,
) -> None:
    from tests.backend.model_platform.test_apim_onboarding import onboarding_plan

    document = {
        "router_id": str(UUID(int=931)),
        "router_name": "Published Router",
        "gateway_profile_id": "foreign" if fault == "gateway"
        else str(onboarding_plan().gateway_profile_id),
        "router_version": 1,
        "allowed_subscription_ids": ["other" if fault == "subscription" else "unit-subscription"],
        "candidate_model_ids": ["missing" if fault == "candidate" else _CODE_MODEL],
        "candidates_by_id": {_CODE_MODEL: {"apim_alias": "published-model"}},
        "definition": {"nodes": []},
    }
    if fault == "bad-version":
        document["router_version"] = "bad"
    encoded = (
        "invalid-json" if fault == "bad-document"
        else "" if fault == "empty-document" else json.dumps(document)
    )
    entity = {"PrimaryEntry": True, "Status": "published", "Document": encoded}
    model = {
        "id": "published-model", "model_id": _CODE_MODEL,
        "object": "model", "owned_by": "turnstile",
    }
    expressions = native_router_catalog_expressions()
    expression = expressions["routerMergedCatalogBody"]
    result = run_cases(compiled_expressions, tmp_path, [{
        "expression": expression_id(expression),
        "body": "{}",
        "method": "GET",
        "operation": "models",
        "subscription": True,
        "headers": {"Ocp-Apim-Subscription-Key": "unit-only-key"},
        "variables": {
            "routerCatalogPage": '{"ok":true,"pages":0,"value":[]}',
            "routerInternalCatalogResp": {
                "__response": True, "status": 200, "headers": {},
                "body": json.dumps({"data": [] if fault == "empty-base" else [model]}),
            },
            "routerCatalogTableResp": {
                "__response": True, "status": 200, "headers": {},
                "body": json.dumps({"value": [entity]}),
            },
        },
        "steps": [{
            "variable": "routerCatalogPage",
            "expression": expression_id(expressions["routerCatalogPage"]),
        }],
    }])[0]
    if fault in {"bad-version", "bad-document", "empty-document"}:
        assert result == ""
        ready = run_cases(compiled_expressions, tmp_path, [{
            "expression": expression_id(expressions["routerCatalogComplete"]),
            "body": "{}", "operation": "models", "variables": {
                "routerMergedCatalogBody": result,
                "routerCatalogPage": json.dumps({
                    "ok": True, "pages": 1, "value": [entity],
                    "next_partition": None, "next_row": None,
                }),
            },
        }])[0]
        assert ready is False
        assert run_cases(compiled_expressions, tmp_path, [{
            "expression": expression_id(expressions["catalogFailureCondition"]),
            "body": "{}", "operation": "models",
            "variables": {"routerCatalogComplete": ready},
        }])[0] is True
        return
    data = json.loads(result)["data"]
    if fault == "empty-base":
        assert data == []
    else:
        assert model in data
    routers = [item for item in data if item.get("type") == "model_router"]
    assert [item["id"] for item in routers] == (["Published Router"] if fault is None else [])


@pytest.mark.parametrize("models_path", ["/models", "/v1/models"])
def test_fixed_router_catalog_internal_request_uses_the_bound_models_path(
    compiled_expressions: tuple[Path, str], tmp_path: Path, models_path: str,
) -> None:
    result = run_cases(compiled_expressions, tmp_path, [{
        "expression": expression_id(native_router_catalog_expressions(models_path)["catalogUrl"]),
        "body": "{}", "method": "GET", "operation": "models",
        "subscription": True, "variables": {},
    }])[0]
    assert result == "https://unit.azure-api.net/turnstile" + models_path


@pytest.mark.parametrize("status,continuation,complete", [
    (200, {}, True),
    (200, {"x-ms-continuation-NextPartitionKey": "model-router|v1",
           "x-ms-continuation-NextRowKey": "router:next"}, False),
    (503, {}, False),
])
def test_fixed_router_catalog_never_accepts_failed_or_incomplete_table_reads(
    compiled_expressions: tuple[Path, str], tmp_path: Path,
    status: int, continuation: dict[str, str], complete: bool,
) -> None:
    expressions = native_router_catalog_expressions()
    result = run_cases(compiled_expressions, tmp_path, [{
        "expression": expression_id(expressions["routerCatalogComplete"]),
        "body": "{}", "method": "GET", "operation": "models", "subscription": True,
        "variables": {
            "routerCatalogPage": '{"ok":true,"pages":0,"value":[]}',
            "routerMergedCatalogBody": "{}",
            "routerCatalogTableResp": {
                "__response": True, "status": status, "headers": continuation,
                "body": '{"value":[]}',
            },
        },
        "steps": [{
            "variable": "routerCatalogPage",
            "expression": expression_id(expressions["routerCatalogPage"]),
        }],
    }])[0]
    assert result is complete
    policy = native_router_catalog_policy()
    assert policy.find(".//set-status[@code='502']") is not None


def test_fixed_router_catalog_combines_all_pages_before_returning(
    compiled_expressions: tuple[Path, str], tmp_path: Path,
) -> None:
    expressions = native_router_catalog_expressions()
    state = '{"ok":true,"pages":0,"value":[]}'
    for index in range(2):
        state = run_cases(compiled_expressions, tmp_path, [{
            "expression": expression_id(expressions["routerCatalogPage"]),
            "body": "{}", "operation": "models", "variables": {
                "routerCatalogPage": state,
                "routerCatalogTableResp": {
                    "__response": True, "status": 200,
                    "headers": {
                        "x-ms-continuation-NextPartitionKey": "model-router|v1",
                        "x-ms-continuation-NextRowKey": "router:next",
                    } if index == 0 else {},
                    "body": json.dumps({"value": [{"RowKey": f"router:{index}"}]}),
                },
            },
        }])[0]
    result = json.loads(state)
    assert result["value"] == [{"RowKey": "router:0"}, {"RowKey": "router:1"}]
    assert run_cases(compiled_expressions, tmp_path, [{
        "expression": expression_id(expressions["routerCatalogComplete"]),
        "body": "{}", "operation": "models",
        "variables": {"routerCatalogPage": state, "routerMergedCatalogBody": "{}"},
    }])[0] is True


def test_fixed_router_catalog_page_request_preserves_continuation_tokens(
    compiled_expressions: tuple[Path, str], tmp_path: Path,
) -> None:
    from urllib.parse import parse_qs, urlparse

    result = run_cases(compiled_expressions, tmp_path, [{
        "expression": expression_id(native_router_catalog_expressions()["routerCatalogUrl"]),
        "body": "{}", "operation": "models", "variables": {
            "routerCatalogPage": json.dumps({
                "ok": True, "pages": 1, "value": [],
                "next_partition": "model-router|v1", "next_row": "router:a+b/next",
            }),
        },
    }])[0]
    query = parse_qs(urlparse(result).query)
    assert query["NextPartitionKey"] == ["model-router|v1"]
    assert query["NextRowKey"] == ["router:a+b/next"]
    assert query["$top"] == ["1000"]


@pytest.mark.parametrize("mode,version,subscription,person,allowed", [
    ("active", 2, False, False, True), ("active", 1, False, False, False),
    ("paused", 2, False, True, False), ("paused", 2, True, False, False),
    ("paused", 2, True, True, True), ("prepared", 1, False, False, True),
    ("prepared", 2, True, False, True), ("unknown", 2, False, False, False),
])
def test_shared_fence_executes_version_and_validation_scope_gates(
    compiled_expressions: tuple[Path, str], tmp_path: Path, mode: str, version: int,
    subscription: bool, person: bool, allowed: bool,
) -> None:
    node = compiler.budget_execution_fence(["unit-turnstile"]).find(
        ".//set-variable[@name='budgetExecutionFence']"
    )
    assert node is not None
    document = {
        "protocol_version": 2, "mode": mode, "api_id": "unit-turnstile",
        "apim_service_id": "unit-service", "gateways": {"managed": ["candidate"]},
        "validation_revision": "candidate", "validation_subscription_id": "unit-subscription",
        "validation_person_id": "unit-person" if person else None,
    }
    result = run_cases(compiled_expressions, tmp_path, [{
        "body": "{}", "subscription": subscription,
        "expression": expression_id(node.attrib["value"]),
        "variables": {"budgetExecutionVersion": version, "budgetExecutionFenceRead": {
            "__response": True, "status": 200, "headers": {},
            "body": json.dumps({"Document": json.dumps(document)}),
        }},
    }])[0]
    assert bool(result) is allowed
    if allowed:
        assert json.loads(result) == document


def direct_identity_policy() -> ET.Element:
    from cryptography.hazmat.primitives.asymmetric import rsa

    from backend.services.client_user_gateway import gateway_verification_key
    from turnstile_core.integrations.apim_policy_compiler import ApimPolicyCompiler
    from turnstile_core.integrations.client_gateway_policy import compose_gateway_user_policy

    template = ApimPolicyCompiler._patch_provider_header_hygiene(
        (ROOT / "infra/policies/foundry-finops-policy.xml").read_text(),
    )
    source = availability.compose_availability_parent(
        compiler.compose_budget_execution_parent(template, template, enabled=True),
    )
    public = gateway_verification_key(
        rsa.generate_private_key(public_exponent=65537, key_size=2048), "identity-test-key",
    )
    return parse_policy(compose_gateway_user_policy(
        source, issuer="https://platform.example.com", gateway_profile_id=EPOCH,
        public_keys=[public], ledger_endpoint="https://ledger.example.com", ledger_table="Ledger",
    ))


@cache
def jwt_only_identity_policy() -> ET.Element:
    from cryptography.hazmat.primitives.asymmetric import rsa

    from backend.services.client_user_gateway import gateway_verification_key
    from tests.backend.model_platform.test_apim_onboarding import (
        onboarding_configuration,
        onboarding_plan,
    )
    from turnstile_core.domain.gateway_targets import CapabilitySupport
    from turnstile_core.integrations.apim_onboarding_policy import render_onboarding_fixed_program
    from turnstile_core.integrations.apim_policy_components import serialize_policy

    plan = onboarding_plan()
    program = render_onboarding_fixed_program(
        plan.request, onboarding_configuration(),
        (ROOT / "infra/policies/foundry-finops-policy.xml").read_text(),
        self_hosted_gateway=CapabilitySupport.UNSUPPORTED,
    )
    public = gateway_verification_key(
        rsa.generate_private_key(public_exponent=65537, key_size=2048), "jwt-only-test",
    )
    source = compose_jwt_only_parent(
        program.parent_policy, source_api_id=program.binding.scope.api_id,
        source_api_revision=program.binding.api_revision,
        gateway_profile_id=plan.request.gateway_profile_id, issuer="https://platform.example.com",
        public_keys=[public], ledger_endpoint=program.binding.ledger_table_endpoint,
        ledger_table=program.binding.ledger_table_name,
        gateway_url="https://gateway.example/llm-users-" + "a" * 24,
    )
    assert "context.Subscription" not in serialize_policy(parse_policy(source))
    return parse_policy(source)


def jwt_only_grant_expression() -> str:
    guard = jwt_only_identity_policy().find(".//set-variable[@name='gatewayUserGrantAllowed']")
    assert guard is not None
    return guard.attrib["value"]


def test_jwt_only_parent_authenticates_and_checks_live_grants_before_inheritance() -> None:
    root = jwt_only_identity_policy()
    inbound = root.find("inbound")
    assert inbound is not None
    validator = inbound.find("validate-jwt")
    assert validator is not None
    assert validator.findtext(
        "required-claims/claim[@name='credential_version']/value",
    ) == "2"
    endpoint = "https://gateway.example/llm-users-" + "a" * 24
    assert validator.findtext("audiences/audience", "").endswith(
        ":user:v2:" + hashlib.sha256(endpoint.encode()).hexdigest(),
    )
    grant = next(node for node in inbound if node.find(
        ".//set-variable[@name='gatewayUserGrantAllowed']",
    ) is not None)
    base = inbound.find("base")
    assert base is not None
    assert list(inbound).index(validator) < list(inbound).index(grant) < list(inbound).index(
        base,
    )


def delegated_identity_policy() -> ET.Element:
    from turnstile_core.integrations.apim_policy_compiler import ApimPolicyCompiler

    template = ApimPolicyCompiler._patch_provider_header_hygiene(
        (ROOT / "infra/policies/foundry-finops-policy.xml").read_text(),
    )
    return parse_policy(compiler.compose_budget_execution_parent(
        template, template, enabled=True,
        delegation=BudgetDelegationTrust(
            tenant_id=EPOCH, audience="api://unit", client_ids=(EPOCH,), object_ids=(EPOCH,),
        ),
    ))


def directory_name_expressions() -> dict[str, str]:
    from turnstile_core.integrations.apim_directory_policy import compose_directory_identity_policy

    root = parse_policy(compose_directory_identity_policy(
        (ROOT / "infra/policies/foundry-finops-policy.xml").read_text(),
        cloud="public", endpoint="__LEDGER_TABLE_ENDPOINT__", table="__LEDGER_TABLE_NAME__",
    ))
    names = {"x-user-name": "user", "x-org-name": "organization",
             "x-department-name": "department"}
    identity = root.find(".//set-variable[@name='directoryIdentityCloud']/..")
    assert identity is not None
    result = {
        "header." + names[node.attrib["name"]]: node.findtext("value", "")
        for node in identity.findall("set-header") if node.get("name") in names
    }
    for name, variable in (
        ("user", "telemetryUser"), ("organization", "telemetryOrganization"),
        ("department", "telemetryDepartment"),
    ):
        snapshot = root.find(f"./inbound/set-variable[@name='{variable}']")
        assert snapshot is not None
        result["snapshot." + name] = snapshot.attrib["value"]
        capture = identity.find(f"set-variable[@name='{variable}']")
        assert capture is not None
        result["capture." + name] = capture.attrib["value"]
    employee = root.find("./inbound/choose/when/validate-azure-ad-token/..")
    assert employee is not None
    for index, event in enumerate(employee.iter("log-to-eventhub")):
        for name, value in usage_name_expressions(
            event.text or "", {"user", "organization", "department", "team"},
        ).items():
            result[f"denial{index}.{name}"] = value
    assert sum(name.startswith("denial") for name in result) == 8
    return result


def personal_name_error_expressions(scope: str) -> dict[str, str]:
    if scope == "directory":
        from turnstile_core.integrations.apim_directory_policy import (
            compose_directory_identity_policy,
        )

        root = parse_policy(compose_directory_identity_policy(
            (ROOT / "infra/policies/foundry-finops-policy.xml").read_text(),
            cloud="public", endpoint="__LEDGER_TABLE_ENDPOINT__", table="__LEDGER_TABLE_NAME__",
        ))
        identity = root.find(".//set-variable[@name='directoryIdentityCloud']/..")
    else:
        root = direct_identity_policy()
        identity = root.find("./inbound/choose/when/validate-jwt/..")
    assert identity is not None
    result = {}
    for header, name in (
        ("x-user-name", "telemetryUser"), ("x-org-name", "telemetryOrganization"),
        ("x-department-name", "telemetryDepartment"),
    ):
        headers = identity.findall(f"set-header[@name='{header}']")
        assert len(headers) == 1
        result[header] = headers[0].findtext("value", "")
        capture = identity.find(f"set-variable[@name='{name}']")
        if capture is not None:
            result["capture." + name] = capture.attrib["value"]
    event = root.find("./on-error//log-to-eventhub")
    assert event is not None and event.text is not None
    result["on_error"] = event.text
    return result


@pytest.mark.parametrize("scope", ["directory", "gateway"])
@pytest.mark.parametrize("application_mapping", [False, True])
def test_personal_names_are_raw_in_on_error_before_snapshots(
    compiled_expressions: tuple[Path, str], tmp_path: Path, scope: str, application_mapping: bool,
) -> None:
    names = {
        "telemetryUser": "门禁员工%20", "telemetryOrganization": "门禁研发集团",
        "telemetryDepartment": "门禁研发部",
    }
    variables: dict[str, Any] = {"hasEmployeeToken": True}
    if scope == "directory":
        variables.update({
            "directoryIdentityStatus": "ok",
            "directoryIdentityJson": json.dumps({
                "UserName": names["telemetryUser"],
                "OrganizationName": names["telemetryOrganization"],
                "DepartmentName": names["telemetryDepartment"],
            }, ensure_ascii=False),
        })
    else:
        variables.update({
            "gatewayUserGrantAllowed": True, "budgetDelegationToken": {
                "user_name": names["telemetryUser"],
                "organization_name": names["telemetryOrganization"],
                "department_name": names["telemetryDepartment"],
            },
        })
    expressions = personal_name_error_expressions(scope)
    case = {"body": "{}", "response_status": 429}
    for name, expression in expressions.items():
        if name.startswith("capture."):
            variables[name.removeprefix("capture.")] = run_cases(
                compiled_expressions, tmp_path, [{
                    **case, "headers": {}, "variables": variables,
                    "expression": expression_id(expression),
                }],
            )[0]
    header_names = ["x-user-name", "x-org-name", "x-department-name"]
    headers = dict(zip(header_names, run_cases(compiled_expressions, tmp_path, [{
        **case, "headers": {}, "variables": variables,
        "expression": expression_id(expressions[name]),
    } for name in header_names]), strict=True))
    assert all(isinstance(value, str) and all(32 <= ord(char) <= 126 for char in value)
               for value in headers.values())
    if application_mapping:
        variables["applicationMapState"] = {
            "status": "ok", "organizationName": "Unrelated app organization",
            "departmentName": "Unrelated app department",
        }
        application = application_name_expressions()
        for header, name in (
            ("x-org-name", "telemetryOrganization"),
            ("x-department-name", "telemetryDepartment"),
        ):
            variables[name] = run_cases(compiled_expressions, tmp_path, [{
                **case, "headers": headers, "variables": variables,
                "expression": expression_id(application["capture." + name]),
            }])[0]
            headers[header] = run_cases(compiled_expressions, tmp_path, [{
                **case, "headers": headers, "variables": variables,
                "expression": expression_id(application[header]),
            }])[0]
    result = run_cases(compiled_expressions, tmp_path, [{
        **case, "headers": headers, "variables": variables,
        "expression": expression_id(expressions["on_error"]),
    }])[0]
    assert isinstance(result, str)
    event = json.loads(result)
    assert {name: event[name] for name in ("user", "organization", "department", "team")} == {
        "user": names["telemetryUser"], "organization": names["telemetryOrganization"],
        "department": names["telemetryDepartment"], "team": names["telemetryDepartment"],
    }


@pytest.mark.parametrize("scope", ["directory", "gateway"])
def test_application_denial_keeps_raw_personal_user(
    compiled_expressions: tuple[Path, str], tmp_path: Path, scope: str,
) -> None:
    name = "目录员工%20"
    expressions = personal_name_error_expressions(scope)
    variables: dict[str, Any] = {
        "telemetryUsageId": "unit-usage", "telemetryNativeGatewayId": "managed",
        "telemetryNativeGatewayInstanceId": "managed", "telemetryGatewayIsManaged": True,
        "telemetryApimServiceId": "unit-service", "telemetryApimRegion": "unit-region",
        "telemetryApiRevision": "candidate", "callerRequestId": "unit-request",
        "providerName": "unit-provider", "apimSubscriptionId": "unit-subscription",
        "hasEmployeeToken": scope == "directory", "employeeName": "unit-person",
        "applicationAdmission": "application_monthly_token_budget_exhausted",
        "applicationDenialReason": "application_monthly_token_budget_exhausted",
        "requestStarted": NOW.isoformat(),
    }
    if scope == "directory":
        variables["directoryIdentityJson"] = json.dumps({"UserName": name}, ensure_ascii=False)
    else:
        variables["budgetDelegationToken"] = {"user_name": name}
    steps = [
        {"variable": "telemetryUser",
         "expression": expression_id(expressions["capture.telemetryUser"])},
        {"header": "x-user-name", "expression": expression_id(expressions["x-user-name"])},
    ]
    denial = application_name_expressions(budget_execution=False)["denial_event"]
    result = run_cases(compiled_expressions, tmp_path, [{
        "body": "{}", "variables": variables, "steps": steps,
        "expression": expression_id(denial),
    }])[0]
    event = json.loads(result)
    assert event["user"] == name
    assert event["status_code"] == 403
    assert event["application_admission"] == variables["applicationAdmission"]
    fallback = run_cases(compiled_expressions, tmp_path, [{
        "body": "{}", "variables": variables, "headers": {"x-user-name": "Legacy%20literal"},
        "expression": expression_id(denial),
    }])[0]
    assert json.loads(fallback)["user"] == "Legacy%20literal"


@pytest.mark.parametrize("unicode_names", [False, True])
def test_directory_names_keep_utf8_in_snapshots_and_denials(
    compiled_expressions: tuple[Path, str], tmp_path: Path, unicode_names: bool,
) -> None:
    names = ({"user": "张三", "organization": "研发集团%20", "department": "核心研发部"}
             if unicode_names else
             {"user": "User%20", "organization": "Org%20", "department": "Dept%20"})
    names["team"] = names["department"]
    headers = {
        header: quote(names[name], safe="") if unicode_names else names[name]
        for header, name in (
            ("x-user-name", "user"), ("x-org-name", "organization"),
            ("x-department-name", "department"),
        )
    }
    expressions = directory_name_expressions()
    variables: dict[str, Any] = {
        "hasEmployeeToken": True, "directoryIdentityStatus": "ok",
        "directoryIdentityJson": json.dumps({
            "UserName": names["user"], "OrganizationName": names["organization"],
            "DepartmentName": names["department"],
        }, ensure_ascii=False),
    }
    for name, variable in (
        ("user", "telemetryUser"), ("organization", "telemetryOrganization"),
        ("department", "telemetryDepartment"),
    ):
        variables[variable] = run_cases(compiled_expressions, tmp_path, [{
            "body": "{}", "headers": {}, "variables": variables,
            "expression": expression_id(expressions["capture." + name]),
        }])[0]
    values = run_cases(compiled_expressions, tmp_path, [{
        "body": "{}", "headers": headers, "variables": variables,
        "expression": expression_id(expression),
    } for expression in expressions.values()])
    for key, value in zip(expressions, values, strict=True):
        expected = names[key.split(".", 1)[1]]
        if key.startswith("header."):
            assert isinstance(value, str) and all(32 <= ord(char) <= 126 for char in value)
            assert value == (quote(expected, safe="") if unicode_names else expected)
        else:
            assert value == expected


@pytest.mark.parametrize("allowed", [False, True])
def test_gateway_names_preserve_parent_mapping_without_authorization(
    compiled_expressions: tuple[Path, str], tmp_path: Path, allowed: bool,
) -> None:
    root = direct_identity_policy()
    claims = {"user_name": "张三", "organization_name": "授权公司", "department_name": "授权部门"}
    names = {
        "telemetryUser": "legacy-user%20", "telemetryOrganization": "登记公司%20",
        "telemetryDepartment": "登记部门",
    }
    expressions = {}
    for name in names:
        snapshot = root.find(f"./inbound/set-variable[@name='{name}']")
        assert snapshot is not None
        expressions[name] = snapshot.attrib["value"]
    variables: dict[str, Any] = {
        "hasEmployeeToken": False, "gatewayUserGrantAllowed": allowed,
        "budgetDelegationToken": claims, "applicationMapState": {
            "status": "ok", "organizationName": names["telemetryOrganization"],
            "departmentName": names["telemetryDepartment"],
        },
    }
    captures = (personal_name_error_expressions("gateway") if allowed
                else application_name_expressions())
    for name in names:
        capture = captures.get("capture." + name)
        if capture is not None:
            variables[name] = run_cases(compiled_expressions, tmp_path, [{
                "body": "{}", "headers": {}, "variables": variables,
                "expression": expression_id(capture),
            }])[0]
    results = run_cases(compiled_expressions, tmp_path, [{
        "body": "{}", "headers": {
            "x-user-name": names["telemetryUser"],
            "x-org-name": quote(names["telemetryOrganization"], safe=""),
            "x-department-name": quote(names["telemetryDepartment"], safe=""),
        }, "variables": variables, "expression": expression_id(expression),
    } for expression in expressions.values()])
    assert results == (list(claims.values()) if allowed else list(names.values()))
    if allowed:
        denials = {name: value for name, value in directory_name_expressions().items()
                   if name.startswith("denial")}
        results = run_cases(compiled_expressions, tmp_path, [{
            "body": "{}", "headers": {
                "x-user-name": quote(claims["user_name"], safe=""),
                "x-org-name": quote(claims["organization_name"], safe=""),
                "x-department-name": quote(claims["department_name"], safe=""),
            }, "variables": variables, "expression": expression_id(expression),
        } for expression in denials.values()])
        expected = {"user": claims["user_name"], "organization": claims["organization_name"],
                    "department": claims["department_name"], "team": claims["department_name"]}
        assert results == [expected[name.split(".", 1)[1]] for name in denials]


def observer_identity_policy() -> ET.Element:
    root = ET.Element("inbound")
    storage_routes.observer_headers(root)
    return root


def error_event_expression() -> str:
    source = (ROOT / "infra/policies/foundry-finops-policy.xml").read_text()
    root = parse_policy(compiler.compose_budget_execution_parent(source, source, enabled=True))
    event = root.find("./on-error//log-to-eventhub")
    assert event is not None and event.text is not None
    return event.text


def storage_route_reader() -> ET.Element:
    return storage_routes.fixed_reader(storage_routes.FixedRouteBinding(
        scope=RouteScope(target_id=str(UUID(int=1)), api_id="unit-api", gateway_id="managed"),
        api_revision="1", table_endpoint="https://unitstore.table.core.windows.net",
        table_name="Routes", ledger_table_endpoint="https://unitstore.table.core.windows.net",
        ledger_table_name="TurnstileLedger", trust_binding_sha256="a" * 64,
        model_additions_enabled=True,
    ))


@pytest.fixture(scope="module")
def compiled_expressions(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, str]:
    executable = shutil.which("dotnet")
    assert executable is not None, "The policy execution gate requires the .NET SDK"
    directory = tmp_path_factory.mktemp("budget-policy-csharp")
    expressions = {
        value
        for name, value in vars(compiler).items()
        if name.isupper() and isinstance(value, str) and value.startswith("@")
    }
    expressions.update(application_tpm_expressions().values())
    expressions.update(application_attribution_expressions().values())
    expressions.update(application_name_expressions().values())
    expressions.update(application_name_expressions(budget_execution=False).values())
    expressions.update(observer_name_expressions().values())
    expressions.update(directory_name_expressions().values())
    expressions.update(personal_name_error_expressions("directory").values())
    expressions.update(personal_name_error_expressions("gateway").values())
    expressions.update(native_router_expressions().values())
    expressions.update(native_router_expressions(personal=True).values())
    expressions.update(jwt_native_router_expressions(False).values())
    expressions.update(jwt_native_router_expressions(True).values())
    expressions.update(policy_compaction_expressions())
    for models_path in ("/models", "/v1/models"):
        expressions.update(native_router_catalog_expressions(models_path).values())
    expressions.update(business_denial_expressions().values())
    expressions.add(text_usage_expression())
    expressions.add(GATEWAY_USER_GRANT_ALLOWED)
    expressions.add(GATEWAY_USER_BODY)
    expressions.add(GATEWAY_USER_PHYSICAL_MODEL)
    expressions.add(GATEWAY_USER_SUBSCRIPTION)
    expressions.add(GATEWAY_USER_TOKEN_INVALID)
    expressions.add(jwt_only_grant_expression())
    expressions.add(_adapt_expression(compiler.PLAN, "unit-turnstile"))
    expressions.add(error_event_expression())
    observer_headers = ET.Element("inbound")
    storage_routes.observer_headers(observer_headers)
    expressions.update(node.text or "" for node in observer_headers.iter("value")
                       if (node.text or "").startswith("@"))
    expressions.update(value for name, value in vars(availability).items()
                       if name.isupper() and isinstance(value, str) and value.startswith("@"))
    expressions.add(storage_routes.READ_FIXED_CONTENT)
    for node in observer_identity_policy().findall("set-header"):
        value = node.findtext("value", "")
        if "GetValueOrDefault<string>" in value or "Uri.EscapeDataString" in value:
            expressions.add(value)
    expressions.update((storage_routes.READ_FIXED_HEAD, storage_routes.READ_FIXED_MEMBER))
    expressions.update(node.attrib["condition"] for node in storage_route_reader().iter("when")
                       if node.find("return-response") is not None)
    assembled = ET.Element("inbound")
    compiler._native_count(assembled)
    compiler._deny(assembled, "@(true)", "budget_request_invalid", cancel_preparing=True)
    assembled.append(compiler._admission())
    assembled.append(compiler._completion())
    assembled.append(compiler._pre_dispatch_completion())
    assembled.append(compiler.budget_execution_fence(["unit-turnstile"]))
    delegated = delegated_identity_policy()
    for node in delegated.findall(".//set-variable"):
        value = node.get("value", "")
        if "Uri.UnescapeDataString" in value or "delegation_x_" in value:
            expressions.add(value)
    direct = direct_identity_policy()
    branch = direct.find("./inbound/choose/when/validate-jwt/..")
    assert branch is not None
    expressions.update(node.findtext("value", "") for node in branch.findall("set-header")
                       if node.findtext("value", "").startswith("@"))
    for name in (
        "employeeName", "ledgerPartition", "ledgerUrl",
        "telemetryUser", "telemetryOrganization", "telemetryDepartment",
    ):
        identity_node = (direct.find(f"./inbound/set-variable[@name='{name}']")
                         if name.startswith("telemetry") else
                         direct.find(f".//set-variable[@name='{name}']"))
        assert identity_node is not None
        expressions.add(identity_node.attrib["value"])
    for node in assembled.iter():
        for expression in [*node.attrib.values(), node.text or ""]:
            if expression.strip().startswith("@"):
                expressions.add(expression.strip())
    methods, branches = [], []
    for expression in sorted(expressions):
        name = "Expression_" + expression_id(expression)
        body = expression[2:-1] if expression.startswith("@{") else "return " + expression[1:] + ";"
        body = body.replace("__GATEWAY_PROFILE_ID__", "90000000-0000-4000-8000-000000000002")
        methods.append(f"public static object {name}(Context context) {{ {body} }}")
        branches.append(f'case "{expression_id(expression)}": return {name}(context);')
    (directory / "Program.cs").write_text(
        HARNESS.replace("__METHODS__", "\n".join(methods)).replace(
            "__SWITCH__", "\n".join(branches)
        )
    )
    (directory / "NuGet.Config").write_text(
        "<configuration><packageSources><clear /></packageSources></configuration>"
    )
    (directory / "BudgetPolicy.csproj").write_text("""<Project Sdk="Microsoft.NET.Sdk">
      <PropertyGroup><OutputType>Exe</OutputType><TargetFramework>net8.0</TargetFramework>
        <LangVersion>7.3</LangVersion><ImplicitUsings>disable</ImplicitUsings><Nullable>disable</Nullable>
      </PropertyGroup><ItemGroup><Reference Include="Newtonsoft.Json">
        <HintPath>$(MSBuildSDKsPath)/../Newtonsoft.Json.dll</HintPath>
      </Reference></ItemGroup></Project>""")
    result = subprocess.run(
        [
            executable,
            "build",
            str(directory / "BudgetPolicy.csproj"),
            "--nologo",
            "--verbosity",
            "quiet",
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return directory / "bin/Debug/net8.0/BudgetPolicy.dll", executable


def run_cases(
    compiled: tuple[Path, str],
    tmp_path: Path,
    cases: list[dict[str, Any]],
) -> list[Any]:
    assembly, executable = compiled
    path = tmp_path / "cases.json"
    path.write_text(json.dumps(cases))
    result = subprocess.run(
        [executable, str(assembly), str(path)],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    results: list[dict[str, Any]] = json.loads(result.stdout)
    assert all("exception" not in result for result in results), results
    for case, evaluated in zip(cases, results, strict=True):
        assert evaluated["body_after"] == case.get("expected_body", case["body"])
    return [result["value"] for result in results]


def test_observer_unicode_headers_keep_raw_metadata_and_canonical_ids(
    compiled_expressions: tuple[Path, str], tmp_path: Path,
) -> None:
    from urllib.parse import unquote

    variables = {
        "telemetryUser": "演示 · 使用者 %2F",
        "telemetryOrganization": "组织 %25",
        "telemetryDepartment": "部门",
        "telemetryProject": "项目",
        "telemetryAgent": "代理",
        "telemetryWorkflow": "交互调用",
        "telemetryModel": "模型 · Mini",
        "selectedRuntimeName": "运行时",
        "telemetryRequestSource": "调用页面",
        "telemetryUserId": "person%2F@example.test",
        "telemetryOrganizationId": "org%2F",
        "telemetryDepartmentId": "department%2F",
        "telemetryRunId": "run%2F",
        "executionModelId": "model%2F",
    }
    expected = {
        "x-user-name": "telemetryUser", "x-org-name": "telemetryOrganization",
        "x-department-name": "telemetryDepartment", "x-project-name": "telemetryProject",
        "x-agent-name": "telemetryAgent", "x-hive-workflow": "telemetryWorkflow",
        "x-hive-model": "telemetryModel", "x-hive-runtime": "selectedRuntimeName",
        "x-request-source": "telemetryRequestSource",
    }
    identifiers = {
        "x-user-id": "telemetryUserId", "x-org-id": "telemetryOrganizationId",
        "x-department-id": "telemetryDepartmentId", "x-hive-run-id": "telemetryRunId",
        "x-model-id": "executionModelId",
    }
    headers = {node.attrib["name"]: node.findtext("value", "")
               for node in observer_identity_policy().findall("set-header")}
    names = [*expected, *identifiers]
    results = run_cases(compiled_expressions, tmp_path, [{
        "body": "{}", "expression": expression_id(headers[name]), "variables": variables,
    } for name in names])
    for name, result in zip(names, results, strict=True):
        if name in expected:
            assert result.isascii(), (name, result)
            assert unquote(result) == variables[expected[name]]
        else:
            assert result == variables[identifiers[name]]


@pytest.mark.parametrize("person_id", ["person@example.test", "person%40example.test"])
def test_direct_gateway_identity_headers_keep_original_person_model_and_budget_partition(
    compiled_expressions: tuple[Path, str], tmp_path: Path, person_id: str,
) -> None:
    from urllib.parse import unquote

    root = direct_identity_policy()
    branch = root.find("./inbound/choose/when/validate-jwt/..")
    assert branch is not None
    steps = [
        {"variable": "gatewayUserPhysicalModel", "expression": expression_id(
            GATEWAY_USER_PHYSICAL_MODEL,
        )},
    ]
    for producer in branch:
        if producer.tag == "set-variable" and producer.get("name") in {
            "telemetryUser", "telemetryOrganization", "telemetryDepartment",
        }:
            steps.append({"variable": producer.attrib["name"],
                          "expression": expression_id(producer.attrib["value"])})
        elif producer.tag == "set-header" and producer.findtext("value", "").startswith("@"):
            steps.append({"header": producer.attrib["name"],
                          "expression": expression_id(producer.findtext("value", ""))})
    for name in ("employeeName", "ledgerPartition"):
        node = root.find(f".//set-variable[@name='{name}']")
        assert node is not None
        steps.append({"variable": name, "expression": expression_id(node.attrib["value"])})
    ledger = root.find(".//set-variable[@name='ledgerUrl']")
    assert ledger is not None
    result = run_cases(compiled_expressions, tmp_path, [{
        "expression": expression_id(ledger.attrib["value"]), "body": "{}", "steps": steps,
        "variables": {
            "budgetDelegationToken": {"person_id": person_id}, "budgetDelegatedPerson": True,
        },
    }])[0]
    query = unquote(result.split("$filter=", 1)[1])
    assert f"PartitionKey eq '{person_id}|{datetime.now(UTC):%Y-%m}'" in query


@pytest.mark.parametrize("header,claim", [
    ("x-user-name", "user_name"), ("x-org-name", "organization_name"),
    ("x-department-name", "department_name"),
])
def test_direct_gateway_verified_unicode_identity_names_are_header_safe(
    compiled_expressions: tuple[Path, str], tmp_path: Path, header: str, claim: str,
) -> None:
    from urllib.parse import unquote

    root = direct_identity_policy()
    node = root.find(f"./inbound/choose/when/validate-jwt/../set-header[@name='{header}']/value")
    assert node is not None
    name = "\u7814\u53d1 %2F Original Name"
    variable = {
        "x-user-name": "telemetryUser", "x-org-name": "telemetryOrganization",
        "x-department-name": "telemetryDepartment",
    }[header]
    capture = root.find(
        f"./inbound/choose/when/validate-jwt/../set-variable[@name='{variable}']",
    )
    assert capture is not None
    variables: dict[str, Any] = {"budgetDelegationToken": {claim: name}}
    variables[variable] = run_cases(compiled_expressions, tmp_path, [{
        "expression": expression_id(capture.attrib["value"]), "body": "{}",
        "variables": variables,
    }])[0]
    result = run_cases(compiled_expressions, tmp_path, [{
        "expression": expression_id(node.text or ""), "body": "{}",
        "variables": variables,
    }])[0]
    assert result.isascii()
    assert unquote(result) == name
    variable = {
        "x-user-name": "telemetryUser", "x-org-name": "telemetryOrganization",
        "x-department-name": "telemetryDepartment",
    }[header]
    snapshot = root.find(f"./inbound/set-variable[@name='{variable}']")
    assert snapshot is not None
    assert run_cases(compiled_expressions, tmp_path, [{
        "expression": expression_id(snapshot.attrib["value"]), "body": "{}",
        "variables": {"budgetDelegationToken": {claim: name}, "gatewayUserGrantAllowed": True},
        "headers": {header: result},
    }, {
        "expression": expression_id(snapshot.attrib["value"]), "body": "{}",
        "variables": {}, "headers": {header: "Original %2F Name"},
    }]) == [name, "Original %2F Name"]


@pytest.mark.parametrize("operation", [
    "responses", "chat-completions", "anthropic-messages", "images-generations",
])
def test_direct_gateway_attributes_request_body_like_the_old_trusted_server(
    compiled_expressions: tuple[Path, str], tmp_path: Path, operation: str,
) -> None:
    from backend.http.client_user import attributed_body

    body = {"model": "model-alias", "user": "forged-person", "input": "private prompt",
            "metadata": {"user_id": "forged-anthropic-person", "keep": "metadata"}}
    person = "person-original"
    result = run_cases(compiled_expressions, tmp_path, [{
        "expression": expression_id(GATEWAY_USER_BODY), "body": json.dumps(body),
        "operation": operation, "variables": {"budgetDelegationToken": {"person_id": person}},
    }])[0]
    protocol = "anthropic_messages" if operation == "anthropic-messages" else "openai_responses"
    assert json.loads(result) == json.loads(attributed_body(body, person, protocol))


@pytest.mark.parametrize("subscription_id,allowed", [
    ("turnstile-user-70000000000040008000000000000007", True),
    ("/subscriptions/turnstile-user-70000000000040008000000000000007", True),
    ("turnstile-dashboard", False), ("turnstile-user-reports", False),
    ("turnstile-user-7000000000004000800000000000000", False),
    ("turnstile-user-AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA", False), (None, False),
])
def test_direct_gateway_subscription_classifier_in_native_policy(
    compiled_expressions: tuple[Path, str], tmp_path: Path,
    subscription_id: str | None, allowed: bool,
) -> None:
    result = run_cases(compiled_expressions, tmp_path, [{
        "expression": expression_id(GATEWAY_USER_SUBSCRIPTION), "body": '{"model":"test-model"}',
        "variables": {}, "subscription": subscription_id is not None,
        "subscription_id": subscription_id,
    }])[0]
    assert result is allowed


@pytest.mark.parametrize("algorithm,token_type,denied", [
    ("RS256", "at+jwt", False), ("HS256", "at+jwt", True),
    ("none", "at+jwt", True), ("RS256", "JWT", True), ("RS256", None, True),
])
def test_direct_gateway_token_type_in_native_policy(
    compiled_expressions: tuple[Path, str], tmp_path: Path,
    algorithm: str, token_type: str | None, denied: bool,
) -> None:
    result = run_cases(compiled_expressions, tmp_path, [{
        "expression": expression_id(GATEWAY_USER_TOKEN_INVALID), "body": '{"model":"test-model"}',
        "variables": {"budgetDelegationToken": {"__algorithm": algorithm, "__type": token_type}},
    }])[0]
    assert result is denied


@pytest.mark.parametrize("mutation", [
    "valid", "revoked", "expired", "permission_revision", "user_revision", "grant_revision",
    "application_id",
    "subscription_id", "person_id", "organization_id", "department_id", "gateway_profile_id",
    "user_id", "installation_id", "role", "missing_field", "wrong_partition", "wrong_row",
    "missing_document", "wrong_version", "string_revision", "boolean_revision", "wrong_sub",
    "wrong_sid", "missing_token", "read_failure", "missing_read",
    "apim_subscription_id", "missing_native_subscription",
    "user_name", "organization_name", "department_name",
    "image_valid", "image_text_denied", "image_revoked", "image_revision", "image_expired",
    "text_image_revoked", "text_image_revision",
    "missing_scope", "wrong_scope",
    "model_role_restricted", "runtime_role_restricted", "tightened_role_restricted",
    "owner_role_valid", "missing_role_models", "invalid_role_models",
    "jwt_valid", "jwt_revoked", "jwt_expired", "jwt_application_id", "jwt_image_valid",
    "jwt_image_text_denied", "jwt_image_revoked", "jwt_text_image_denied",
])
def test_direct_gateway_grant_checks_revoke_and_binding_in_native_policy(
    compiled_expressions: tuple[Path, str], tmp_path: Path, mutation: str,
) -> None:
    jwt_only = mutation.startswith("jwt_")
    mutation = mutation.removeprefix("jwt_")
    identity_fields: dict[str, Any] = {
        "user_id": "10000000-0000-4000-8000-000000000001", "person_id": "person-test",
        "user_name": "Test Person",
        "grant_id": "20000000-0000-4000-8000-000000000002",
        "installation_id": "30000000-0000-4000-8000-000000000003",
        "gateway_profile_id": "40000000-0000-4000-8000-000000000004",
        "application_id": "50000000-0000-4000-8000-000000000005",
        "subscription_id": "60000000-0000-4000-8000-000000000006",
        "apim_subscription_id": "turnstile-user-70000000000040008000000000000007",
        "organization_id": "org-test", "organization_name": "Test Organization",
        "department_id": "department-test", "department_name": "Test Department", "role": "member",
        "permission_revision": 7, "user_revision": 2, "grant_revision": 3,
    }
    if mutation == "owner_role_valid":
        identity_fields["role"] = "owner"
    claims = {key: str(value) for key, value in identity_fields.items()}
    claims.update(sub=identity_fields["user_id"], sid=identity_fields["grant_id"])
    claims["scp"] = "Model.Invoke.Images" if mutation.startswith("image_") else "Model.Invoke"
    claims["image_revision"] = "2"
    if jwt_only:
        claims["credential_version"] = "2"
    if mutation == "missing_scope":
        del claims["scp"]
    elif mutation == "wrong_scope":
        claims["scp"] = "Other.Permission"
    document = {
        "version": 1, "identity": dict(identity_fields), "active": True,
        "expires_at": (datetime.now(UTC) + timedelta(minutes=5)).isoformat(),
        "image_revision": 2,
        "image_expires_at": (datetime.now(UTC) + timedelta(minutes=2)).isoformat(),
        "role_allowed_models": ["test-model"],
    }
    if mutation.endswith("role_restricted"):
        document["role_allowed_models"] = []
    elif mutation == "missing_role_models":
        del document["role_allowed_models"]
    elif mutation == "invalid_role_models":
        document["role_allowed_models"] = "test-model"
    if mutation in {"image_revoked", "text_image_revoked"}:
        document["image_expires_at"] = None
    elif mutation in {"image_revision", "text_image_revision"}:
        document["image_revision"] = 3
    elif mutation == "image_expired":
        document["image_expires_at"] = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
    if mutation == "revoked":
        document["active"] = False
    elif mutation == "expired":
        document["expires_at"] = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
    elif mutation in identity_fields:
        fields = cast(dict[str, Any], document["identity"])
        fields[mutation] = fields[mutation] + 1 if isinstance(fields[mutation], int) else "other"
    elif mutation == "missing_field":
        del cast(dict[str, Any], document["identity"])["person_id"]
    elif mutation == "wrong_version":
        document["version"] = 2
    elif mutation == "string_revision":
        cast(dict[str, Any], document["identity"])["grant_revision"] = "3"
    elif mutation == "boolean_revision":
        cast(dict[str, Any], document["identity"])["permission_revision"] = True
    elif mutation == "wrong_sub":
        claims["sub"] = "other"
    elif mutation == "wrong_sid":
        claims["sid"] = "other"
    entity: dict[str, Any] = {
        "PartitionKey": "client-user|" + identity_fields["gateway_profile_id"],
        "RowKey": "G|" + identity_fields["grant_id"], "Document": json.dumps(document),
    }
    if mutation == "wrong_partition":
        entity["PartitionKey"] = "client-user|other"
    elif mutation == "wrong_row":
        entity["RowKey"] = "G|other"
    elif mutation == "missing_document":
        del entity["Document"]
    variables: dict[str, Any] = {
        "budgetDelegationToken": claims,
        "gatewayUserGrantRead": {
            "__response": True, "status": 503 if mutation == "read_failure" else 200,
            "headers": {}, "body": json.dumps(entity),
        },
    }
    if mutation == "missing_token":
        del variables["budgetDelegationToken"]
    elif mutation == "missing_read":
        del variables["gatewayUserGrantRead"]
    result = run_cases(compiled_expressions, tmp_path, [{
        "expression": expression_id(
            jwt_only_grant_expression() if jwt_only else GATEWAY_USER_GRANT_ALLOWED,
        ),
        "body": '{"model":"test-model"}', "variables": variables,
        "subscription": not jwt_only and mutation != "missing_native_subscription",
        "subscription_id": identity_fields["apim_subscription_id"],
        "operation": "images-generations" if (
            mutation.startswith("image_") and mutation != "image_text_denied"
            or mutation == "text_image_denied"
        ) else "responses",
    }])[0]
    assert result is (mutation in {
        "valid", "image_valid", "text_image_revoked", "text_image_revision", "owner_role_valid",
    })


@pytest.mark.parametrize("change,status,outcome", [
    ({}, 200, "disabled"), ({"Enabled": True}, 200, "enabled"),
    ({"Enabled": "true"}, 200, "unavailable"), ({"Revision": True}, 200, "unavailable"),
    ({"Revision": 0}, 200, "unavailable"), ({"SchemaVersion": True}, 200, "unavailable"),
    ({"ModelId": "other"}, 200, "unavailable"), ({"RowKey": "other"}, 200, "unavailable"),
    ({"Lifecycle": "deleted", "Enabled": True}, 200, "unavailable"),
    ({}, 404, "unavailable"), ({}, 503, "unavailable"),
])
def test_availability_state_expression_rejects_unknown_or_wrong_identity(
    compiled_expressions: tuple[Path, str], tmp_path: Path,
    change: dict[str, Any], status: int, outcome: str,
) -> None:
    model_id = "00000000-0000-0000-0000-000000000002"
    entity = {"PartitionKey": "model-availability|v1", "RowKey": model_id,
              "ModelId": model_id, "SchemaVersion": 1, "Revision": 2,
              "Lifecycle": "active", "Enabled": False, **change}
    result = run_cases(compiled_expressions, tmp_path, [{
        "expression": expression_id(availability.READ_STATE), "body": "{}",
        "variables": {"availabilityModelId": model_id, "availabilityRead": {
            "__response": True, "status": status, "headers": {"ETag": '"unit"'},
            "body": json.dumps(entity),
        }},
    }])[0]
    assert json.loads(result)["outcome"] == outcome


@pytest.mark.parametrize("method,operation,kind,accepted", [
    ("POST", "chat-completions", "inference", False),
    ("HEAD", "chat-completions", "inference", False),
    ("HEAD", "availability-probe-chat-completions", "inference", True),
    ("HEAD", "availability-probe-models", "catalog", True),
    ("HEAD", "models", "catalog", False),
    ("GET", "models", "catalog", True),
])
def test_availability_probe_cannot_bypass_normal_inference(
    compiled_expressions: tuple[Path, str], tmp_path: Path,
    method: str, operation: str, kind: str, accepted: bool,
) -> None:
    nonce = "0123456789abcdef0123456789abcdef"
    result = run_cases(compiled_expressions, tmp_path, [{
        "expression": expression_id(availability.PROBE_NONCE), "body": "{}", "method": method,
        "operation": operation, "headers": {"x-turnstile-availability-probe": nonce},
        "variables": {"availabilitySurfaceKind": kind},
    }])[0]
    assert result == (nonce if accepted else "")


@pytest.mark.parametrize("enabled", [False, True])
def test_availability_catalog_filters_actual_state_and_preserves_model_shape(
    compiled_expressions: tuple[Path, str], tmp_path: Path, enabled: bool,
) -> None:
    model_id = "00000000-0000-0000-0000-000000000002"
    result = json.loads(run_cases(compiled_expressions, tmp_path, [{
        "expression": expression_id(availability.FILTER_CATALOG), "body": "{}",
        "variables": {
            "availabilityCatalogPage": json.dumps({"ok": True, "pages": 1,
                "states": {model_id: {"enabled": enabled, "revision": 2}},
                "next_partition": None, "next_row": None}),
            "availabilityCatalogScope": json.dumps([
                {"id": "unit-model", "owned_by": "unit-provider", "logical_model_id": model_id},
            ]),
        },
    }])[0])
    assert result["ok"] is True
    assert result["body"]["data"] == (
        [{"id": "unit-model", "owned_by": "unit-provider"}] if enabled else []
    )
    expected = f"{model_id}:2:{1 if enabled else 0}"
    assert result["digest"] == hashlib.sha256(expected.encode()).hexdigest()


@pytest.mark.parametrize("change", [
    {}, {"InstanceId": "other"}, {"CapabilityDigest": "other"}, {"ApiRevision": "other"},
    {"SchemaVersion": True}, {"IssuedEpoch": "01"}, {"ExpiresEpoch": "1"},
    {"IssuedEpoch": "999999999999"}, {"Lifetime": -1}, {"ETag": "*"},
])
def test_availability_native_node_lease_requires_exact_identity_and_short_lifetime(
    compiled_expressions: tuple[Path, str], tmp_path: Path, change: dict[str, Any],
) -> None:
    now = int(datetime.now(UTC).timestamp())
    target = "90000000-0000-4000-8000-000000000002"
    key = hashlib.sha256(b'["candidate","edge","node-one"]').hexdigest()
    entity = {
        "PartitionKey": f"model-availability-nodes|v1|{target}|unit-turnstile",
        "RowKey": key, "TargetId": target, "ApiId": "unit-turnstile", "ApiRevision": "candidate",
        "NativeGatewayId": "edge", "InstanceId": "node-one", "CapabilityDigest": "a" * 64,
        "SchemaVersion": 1, "IssuedEpoch": str(now - 1),
        "ExpiresEpoch": str(now + change.get("Lifetime", 60)), **change,
    }
    actual = run_cases(compiled_expressions, tmp_path, [{
        "expression": expression_id(availability.READ_NODE), "body": "{}",
        "gateway": "edge", "instance": "node-one",
        "variables": {"availabilityTargetId": target, "availabilityNodeKey": key,
            "availabilityCapabilityDigest": "a" * 64, "availabilityNodeRead": {
                "__response": True, "status": 200,
                "headers": {"ETag": change.get("ETag", '"unit"')}, "body": json.dumps(entity),
            }},
    }])[0]
    assert actual is (not change)


@pytest.mark.parametrize("gateway,routes,body,expected", [
    ("managed", None, {"model": " UNIT "}, True),
    ("edge", ["edge"], {"model": "unit"}, True),
    ("managed", ["edge"], {"model": "unit"}, False),
    ("managed", None, {"model": 1}, False),
    ("managed", None, {"model": "other"}, False),
])
def test_availability_native_alias_resolution_honors_serving_scope(
    compiled_expressions: tuple[Path, str], tmp_path: Path,
    gateway: str, routes: list[str] | None, body: dict[str, Any], expected: bool,
) -> None:
    model_id = "00000000-0000-0000-0000-000000000002"
    result = run_cases(compiled_expressions, tmp_path, [{
        "expression": expression_id(availability.RESOLVE_MODEL), "body": json.dumps(body),
        "gateway": gateway, "variables": {"availabilityRoutes": json.dumps([
            {"alias": "unit", "model_id": model_id, "gateways": routes},
        ])},
    }])[0]
    assert result == (model_id if expected else "")


@pytest.mark.parametrize("gateway,routes,alias,expected", [
    ("managed", None, "unit", True),
    ("edge", ["edge"], "unit", True),
    ("managed", ["edge"], "unit", False),
    ("edge", ["edge"], "UNIT", False),
    ("edge", ["edge"], "other", False),
])
def test_availability_fixed_alias_does_not_read_the_request_body(
    compiled_expressions: tuple[Path, str], tmp_path: Path,
    gateway: str, routes: list[str] | None, alias: str, expected: bool,
) -> None:
    model_id = "00000000-0000-0000-0000-000000000002"
    result = run_cases(compiled_expressions, tmp_path, [{
        "expression": expression_id(availability.RESOLVE_FIXED_MODEL),
        "body": '{"model":"different-body-model"}', "gateway": gateway,
        "variables": {
            "availabilityFixedModelAlias": alias,
            "availabilityRoutes": json.dumps([
                {"alias": "unit", "model_id": model_id, "gateways": routes},
            ]),
        },
    }])[0]
    assert result == (model_id if expected else "")


@pytest.mark.parametrize("failure", ["duplicate", "foreign", "boolean", "revision", "continuation"])
def test_availability_native_catalog_pages_reject_invalid_rows(
    compiled_expressions: tuple[Path, str], tmp_path: Path, failure: str,
) -> None:
    model_id = "00000000-0000-0000-0000-000000000002"
    entity = {"PartitionKey": "model-availability|v1", "RowKey": model_id, "ModelId": model_id,
              "SchemaVersion": 1, "Revision": 2, "Enabled": False, "Lifecycle": "active"}
    if failure == "foreign":
        entity["PartitionKey"] = "other"
    if failure == "boolean":
        entity["Enabled"] = "false"
    if failure == "revision":
        entity["Revision"] = 2147483648
    result = run_cases(compiled_expressions, tmp_path, [{
        "expression": expression_id(availability.CATALOG_PAGE), "body": "{}",
        "variables": {
            "availabilityCatalogPage": json.dumps({"ok": True, "pages": 0, "states": {}}),
            "availabilityCatalogRead": {"__response": True, "status": 200,
                "headers": {"x-ms-continuation-NextRowKey": "next"}
                if failure == "continuation" else {},
                "body": json.dumps({
                    "value": [entity, entity] if failure == "duplicate" else [entity],
                })},
        },
    }])[0]
    assert json.loads(result) == {"ok": False}


@pytest.mark.parametrize("failure", ["incomplete", "missing", "failed"])
def test_availability_native_catalog_never_returns_partial_success(
    compiled_expressions: tuple[Path, str], tmp_path: Path, failure: str,
) -> None:
    model_id = "00000000-0000-0000-0000-000000000002"
    page = {"ok": failure != "failed", "pages": 4,
            "next_partition": "next" if failure == "incomplete" else None, "next_row": None,
            "states": {} if failure == "missing" else {model_id: {"revision": 2, "enabled": False}}}
    result = run_cases(compiled_expressions, tmp_path, [{
        "expression": expression_id(availability.FILTER_CATALOG), "body": "{}",
        "variables": {"availabilityCatalogPage": json.dumps(page),
                      "availabilityCatalogScope": json.dumps([
                          {"id": "unit", "logical_model_id": model_id},
                      ])},
    }])[0]
    assert json.loads(result) == {"ok": False}


def test_execution_retains_configured_public_application_tpm(
    compiled_expressions: tuple[Path, str], tmp_path: Path,
) -> None:
    expressions = application_tpm_expressions()
    values = run_cases(compiled_expressions, tmp_path, [{
        "body": "{}", "expression": expression_id(expressions["applicationTokensPerMinute"]),
        "variables": {
            "applicationAdmission": "ok",
            "applicationRateLimitPartition": "app-tpm|unit-application",
            "applicationRateLimitRead": {
                "__response": True, "status": 200, "headers": {"ETag": 'W/"unit"'},
                "body": json.dumps({
                    "PartitionKey": "app-tpm|unit-application", "RowKey": "T",
                    "TokensPerMinute": 4321,
                }),
            },
        },
    }, {
        "body": "{}", "expression": expression_id(expressions["applicationLedgerUrl"]),
        "variables": {"applicationLedgerPartition": "unit-app|2026-09",
                      "applicationMapState": {"applicationType": "service"}},
    }, {
        "body": "{}", "expression": expression_id(expressions["applicationRateLimitUrl"]),
        "variables": {"applicationRateLimitPartition": "app-tpm|unit-application"},
    }])
    assert values[0] == 4321
    from urllib.parse import unquote

    query = unquote(values[1])
    assert "RowKey eq 'M'" in query and "RowKey eq 'Q'" not in query
    assert "RowKey eq 'C'" not in query and "RowKey eq 'R" not in query
    assert values[2] == (
        "__LEDGER_TABLE_ENDPOINT__/__LEDGER_TABLE_NAME__"
        "(PartitionKey='app-tpm%7Cunit-application',RowKey='T')"
    )


@pytest.mark.parametrize("status,etag,changes", [
    (404, 'W/"unit"', {}), (200, "", {}), (200, "*", {}),
    (200, 'W/"unit"', {"PartitionKey": "foreign-application"}),
    (200, 'W/"unit"', {"RowKey": "Q"}),
    (200, 'W/"unit"', {"TokensPerMinute": True}),
    (200, 'W/"unit"', {"TokensPerMinute": 1.5}),
    (200, 'W/"unit"', {"TokensPerMinute": 0}),
    (200, 'W/"unit"', {"TokensPerMinute": -1}),
    (200, 'W/"unit"', {"TokensPerMinute": 2**31}),
])
def test_execution_tpm_rejects_unproven_or_invalid_rate_without_a_default(
    compiled_expressions: tuple[Path, str], tmp_path: Path,
    status: int, etag: str, changes: dict[str, object],
) -> None:
    expression = application_tpm_expressions()["applicationTokensPerMinute"]
    row = {"PartitionKey": "app-tpm|unit-application", "RowKey": "T",
           "TokensPerMinute": 4321, **changes}
    result = run_cases(compiled_expressions, tmp_path, [{
        "body": "{}", "expression": expression_id(expression),
        "variables": {
            "applicationRateLimitPartition": "app-tpm|unit-application",
            "applicationRateLimitRead": {
                "__response": True, "status": status, "headers": {"ETag": etag},
                "body": json.dumps(row),
            },
        },
    }])[0]
    assert result == 0


@pytest.mark.parametrize("person", [True, False])
def test_application_traffic_keeps_validated_person_organization(
    compiled_expressions: tuple[Path, str], tmp_path: Path, person: bool,
) -> None:
    expressions = application_attribution_expressions()
    person_headers = {
        "x-org-id": "org-person", "x-org-name": "Person Org",
        "x-department-id": "department-person", "x-department-name": "Person Department",
    }
    registered = {
        "organizationId": "org-application", "organizationName": "Application Org",
        "departmentId": "department-application", "departmentName": "Application Department",
    }
    variables: dict[str, Any] = {"hasEmployeeToken": person, "applicationMapState": registered}
    for name in ("telemetryOrganization", "telemetryDepartment"):
        variables[name] = run_cases(compiled_expressions, tmp_path, [{
            "body": "{}", "expression": expression_id(
                application_name_expressions()["capture." + name],
            ), "headers": person_headers, "variables": variables,
        }])[0]
    values = run_cases(compiled_expressions, tmp_path, [{
        "body": "{}", "expression": expression_id(expression), "headers": person_headers,
        "variables": variables,
    } for expression in expressions.values()])
    assert dict(zip(expressions, values, strict=True)) == (
        person_headers if person else dict(zip(person_headers, registered.values(), strict=True))
    )


@pytest.mark.parametrize("unicode_names", [False, True])
@pytest.mark.parametrize("scenario", ["execution_snapshot", "application_denial"])
def test_application_names_keep_utf8_when_admission_is_not_ok(
    compiled_expressions: tuple[Path, str], tmp_path: Path,
    unicode_names: bool, scenario: str,
) -> None:
    expressions = application_name_expressions()
    names = (["研发集团", "核心研发部", "代理助手%20", "应用订阅"]
             if unicode_names else
             ["Research 50%", "Core ~", "Agent%20literal", "Subscription%20literal"])
    registered = {
        "status": "ok", "applicationType": "agent", "applicationName": names[2],
        "organizationName": names[0], "departmentName": names[1],
    }
    variables: dict[str, Any] = {
        "hasEmployeeToken": False, "applicationAdmission": "ok",
        "applicationMapState": registered,
    }
    case = {"body": "{}", "subscription": True, "subscription_name": names[3]}
    if "subscriptionRequestSource" in expressions:
        variables["subscriptionRequestSource"] = run_cases(compiled_expressions, tmp_path, [{
            **case, "expression": expression_id(expressions["subscriptionRequestSource"]),
            "headers": {}, "variables": variables,
        }])[0]
    for name, expression in expressions.items():
        if name.startswith("capture."):
            variables[name.removeprefix("capture.")] = run_cases(
                compiled_expressions, tmp_path, [{
                    **case, "expression": expression_id(expression), "headers": {},
                    "variables": variables,
                }],
            )[0]
    expected_headers = dict(zip(
        ["x-org-name", "x-department-name", "x-agent-name", "x-request-source"],
        names, strict=True,
    ))
    headers = dict(zip(expected_headers, run_cases(compiled_expressions, tmp_path, [{
        **case, "expression": expression_id(expressions[name]),
        "headers": {}, "variables": variables,
    } for name in expected_headers]), strict=True))
    for name, value in headers.items():
        assert isinstance(value, str)
        assert all(32 <= ord(character) <= 126 for character in value), (name, value)
        if unicode_names:
            assert unquote(value) == expected_headers[name]
        else:
            assert value == expected_headers[name]
    variables["applicationAdmission"] = (
        "application_budget_unconfigured" if scenario == "execution_snapshot"
        else "application_budget_exhausted"
    )
    assert variables["applicationAdmission"] != "ok"
    expected = ({
        "telemetryOrganization": names[0], "telemetryDepartment": names[1],
        "telemetryAgent": names[2], "telemetryRequestSource": names[3],
    } if scenario == "execution_snapshot" else {
        "denial.organization": names[0], "denial.department": names[1],
        "denial.team": names[1], "denial.agent": names[2], "denial.request_source": names[3],
    })
    actual = run_cases(compiled_expressions, tmp_path, [{
        **case, "expression": expression_id(expressions[name]),
        "headers": headers, "variables": variables,
    } for name in expected])
    assert dict(zip(expected, actual, strict=True)) == expected


@pytest.mark.parametrize("budget_execution", [False, True])
def test_application_names_are_raw_in_on_error_before_snapshots(
    compiled_expressions: tuple[Path, str], tmp_path: Path, budget_execution: bool,
) -> None:
    expressions = application_name_expressions(budget_execution=budget_execution)
    names = ["门禁研发集团", "门禁研发部", "门禁助手", "门禁订阅"]
    variables: dict[str, Any] = {
        "hasEmployeeToken": False, "applicationAdmission": "ok",
        "applicationMapState": {
            "status": "ok", "applicationType": "agent", "applicationName": names[2],
            "organizationName": names[0], "departmentName": names[1],
        },
    }
    case = {"body": "{}", "subscription": True, "subscription_name": names[3],
            "response_status": 429}
    for name, expression in expressions.items():
        if name.startswith("capture.") or name == "subscriptionRequestSource":
            variables[name.removeprefix("capture.")] = run_cases(
                compiled_expressions, tmp_path, [{
                    **case, "expression": expression_id(expression), "headers": {},
                    "variables": variables,
                }],
            )[0]
    header_names = ["x-org-name", "x-department-name", "x-agent-name", "x-request-source"]
    headers = dict(zip(header_names, run_cases(compiled_expressions, tmp_path, [{
        **case, "expression": expression_id(expressions[name]),
        "headers": {}, "variables": variables,
    } for name in header_names]), strict=True))
    assert all(isinstance(value, str) and all(32 <= ord(char) <= 126 for char in value)
               for value in headers.values())
    expected = {
        "organization": names[0], "department": names[1],
        "team": names[1], "agent": names[2], "request_source": names[3],
    }
    actual = run_cases(compiled_expressions, tmp_path, [{
        **case, "expression": expression_id(expressions["on_error"]),
        "headers": headers, "variables": variables,
    }])[0]
    assert isinstance(actual, str)
    event = json.loads(actual)
    assert {name: event[name] for name in expected} == expected


def test_observer_name_headers_transport_raw_snapshots_as_ascii(
    compiled_expressions: tuple[Path, str], tmp_path: Path,
) -> None:
    expressions = observer_name_expressions()
    variables = {
        "telemetryOrganization": "研发集团%20", "telemetryDepartment": "核心研发部",
        "telemetryProject": "项目 ~", "telemetryAgent": "代理助手", "telemetryUser": "员工",
        "telemetryWorkflow": "工作流", "telemetryModel": "模型", "selectedRuntimeName": "运行时",
        "telemetryRequestSource": "应用订阅",
    }
    header_variables = {
        "x-org-name": "telemetryOrganization", "x-department-name": "telemetryDepartment",
        "x-project-name": "telemetryProject", "x-agent-name": "telemetryAgent",
        "x-user-name": "telemetryUser", "x-hive-workflow": "telemetryWorkflow",
        "x-hive-model": "telemetryModel", "x-hive-runtime": "selectedRuntimeName",
        "x-request-source": "telemetryRequestSource",
    }
    assert set(expressions) == set(header_variables)
    expected = {header: variables[variable] for header, variable in header_variables.items()}
    actual = run_cases(compiled_expressions, tmp_path, [{
        "body": "{}", "expression": expression_id(expression), "variables": variables,
    } for expression in expressions.values()])
    for name, value in zip(expressions, actual, strict=True):
        assert isinstance(value, str)
        assert all(32 <= ord(character) <= 126 for character in value), (name, value)
        assert unquote(value) == expected[name]
    inbound = ET.Element("inbound")
    storage_routes.observer_headers(inbound)
    assert inbound.findtext("set-header[@name='x-turnstile-display-metadata-encoding']/value") == (
        "percent-v1"
    )


def analyze(
    compiled: tuple[Path, str],
    tmp_path: Path,
    operation: str,
    body: Any,
) -> dict[str, Any]:
    analysis: dict[str, Any] = run_cases(
        compiled,
        tmp_path,
        [
            {
                "expression": expression_id(compiler.REQUEST_ANALYSIS),
                "operation": operation,
                "body": json.dumps(body),
                "variables": {},
            }
        ],
    )[0]
    return analysis


@pytest.mark.parametrize("operation", ["anthropic-messages", "chat-completions", "responses"])
@pytest.mark.parametrize(
    "business",
    [
        {"type": ["string", "null"]},
        {"type": {"nested": [1, 2]}},
        {"type": "image", "source": {"type": "url", "url": "https://business.example/file"}},
        {"encrypted_content": "business-secret", "url": "https://business.example"},
        {"nested": [{"input": {"type": "web_search"}}]},
        {"text": '{"type":"image","url":"https://business.example"}'},
        {"background": "transparent"},
        {"conversation": "business-data"},
    ],
)
def test_business_json_is_not_protocol_content(
    compiled_expressions: tuple[Path, str],
    tmp_path: Path,
    operation: str,
    business: dict[str, Any],
) -> None:
    if operation == "anthropic-messages":
        body = {
            "messages": [
                {
                    "role": "assistant",
                    "content": [
                        {"type": "tool_use", "id": "unit", "name": "unit", "input": business},
                    ],
                }
            ],
            "tools": [{"name": "unit", "input_schema": business}],
            "metadata": business,
        }
    elif operation == "chat-completions":
        body = {
            "messages": [
                {
                    "role": "assistant",
                    "content": json.dumps(business),
                    "tool_calls": [
                        {
                            "type": "function",
                            "function": {"name": "unit", "arguments": json.dumps(business)},
                        }
                    ],
                }
            ],
            "tools": [{"type": "function", "function": {"name": "unit", "parameters": business}}],
            "metadata": business,
        }
    else:
        body = {
            "input": [{"type": "function_call", "arguments": json.dumps(business)}],
            "tools": [{"type": "function", "name": "unit", "parameters": business}],
            "metadata": business,
        }
    result = analyze(compiled_expressions, tmp_path, operation, body)
    assert result == {
        "error": "",
        "version": 1,
        "complete": True,
        "remote_content": False,
        "required_features": [],
        "request_controls": [],
    }


@pytest.mark.parametrize(
    "operation,body,features,remote",
    [
        (
            "anthropic-messages",
            {
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "tool_result",
                                "tool_use_id": "unit",
                                "content": [
                                    {
                                        "type": "image",
                                        "source": {
                                            "type": "url",
                                            "url": "https://content.example/image",
                                        },
                                    },
                                ],
                            },
                        ],
                    }
                ]
            },
            ["multimodal_input"],
            True,
        ),
        (
            "chat-completions",
            {
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "image_url",
                                "image_url": {"url": "data:image/png;base64,unit"},
                            },
                        ],
                    }
                ]
            },
            ["multimodal_input"],
            False,
        ),
        (
            "responses",
            {
                "input": [
                    {
                        "type": "function_call_output",
                        "output": [
                            {"type": "input_file", "file_id": "file-unit"},
                        ],
                    }
                ]
            },
            ["multimodal_input"],
            True,
        ),
        (
            "responses",
            {"input": [{"type": "reasoning", "encrypted_content": "opaque"}]},
            ["opaque_state"],
            False,
        ),
        (
            "responses",
            {"input": [{"type": "item_reference", "id": "unit"}]},
            ["conversation_state"],
            True,
        ),
        ("responses", {"input": "unit", "background": True}, ["background"], False),
        (
            "responses",
            {"input": "unit", "tools": [{"type": "web_search"}]},
            ["server_tools"],
            False,
        ),
        (
            "images-generations",
            {"prompt": "unit", "background": "transparent", "size": "auto"},
            [],
            False,
        ),
    ],
)
def test_real_protocol_features_remain_visible(
    compiled_expressions: tuple[Path, str],
    tmp_path: Path,
    operation: str,
    body: dict[str, Any],
    features: list[str],
    remote: bool,
) -> None:
    result = analyze(compiled_expressions, tmp_path, operation, body)
    assert result["error"] == "" and result["complete"] is True
    assert result["required_features"] == features and result["remote_content"] is remote


@pytest.mark.parametrize(
    "operation,body",
    [
        ("responses", {"input": "unit", "future_option": {"anything": True}}),
        ("responses-compact", {"input": "unit", "background": "transparent"}),
        ("anthropic-messages", {"messages": [{"role": "user", "content": [{"type": "future"}]}]}),
        ("chat-completions", {"messages": [], "tools": [{"type": "future_tool"}]}),
    ],
)
def test_unknown_structure_is_incomplete_not_plain_text(
    compiled_expressions: tuple[Path, str],
    tmp_path: Path,
    operation: str,
    body: dict[str, Any],
) -> None:
    result = analyze(compiled_expressions, tmp_path, operation, body)
    assert result["error"] == "" and result["complete"] is False


def test_request_analysis_distinguishes_malformed_json_from_unknown_operation(
    compiled_expressions: tuple[Path, str],
    tmp_path: Path,
) -> None:
    expression = expression_id(compiler.REQUEST_ANALYSIS)
    results = run_cases(
        compiled_expressions,
        tmp_path,
        [
            {"expression": expression, "operation": "responses", "body": "{", "variables": {}},
            {"expression": expression, "operation": "unknown", "body": "{}", "variables": {}},
        ],
    )
    assert results == [
        {"error": "budget_request_invalid"},
        {"error": "budget_request_analysis_failed"},
    ]


@pytest.mark.parametrize(
    "body",
    [
        [],
        {"messages": {}},
        {"messages": [{"content": [{"type": ["text"]}]}]},
        {"messages": [{"content": [{"type": {"secret": "value"}}]}]},
        {"messages": [{"content": [{"type": "text", "text": {"secret": "value"}}]}]},
        {"messages": [], "stream": "true"},
    ],
)
def test_invalid_protocol_reports_only_fixed_structure_categories(
    compiled_expressions: tuple[Path, str],
    tmp_path: Path,
    body: Any,
) -> None:
    result = analyze(compiled_expressions, tmp_path, "anthropic-messages", body)
    assert result["error"] == "budget_request_invalid"
    assert result.get("error_path") in {
        None,
        "anthropic-messages",
        "anthropic-block",
        "required-text",
    }
    assert "secret" not in json.dumps(result) and "value" not in json.dumps(result)


def planned_case(
    body: dict[str, Any], operation: str = "anthropic-messages", *, legacy: bool = False
) -> dict[str, Any]:
    contract: dict[str, Any] = {
        "model_id": "90000000-0000-4000-8000-000000000003",
        "algorithm": "legacy_request_estimate_v1" if legacy else "context_input_ceiling_v1",
        "input_ceiling": 10000,
        "output_ceiling": 4096,
        "output_estimate": 4096,
        "output_field": "max_tokens",
        "operations": [operation],
        "evidence_sha256": "a" * 64,
        "supported_features": ["multimodal_input", "opaque_state", "conversation_state"],
        "native_counter": {
            "kind": "anthropic_messages",
            "assurance": "upper_bound",
            "endpoint": "https://count.example/v1/messages/count_tokens",
            "supported_features": ["multimodal_input"],
            "upper_bound_padding_tokens": 8,
        },
    }


    return {
        "expression": expression_id(compiler.PLAN),
        "body": json.dumps(body),
        "operation": operation,
        "subscription": True,
        "variables": {
            "budgetExecutionFence": json.dumps(
                {
                    "mode": "active",
                    "protocol_version": 2,
                    "gateway_profile_id": "90000000-0000-4000-8000-000000000002",
                    "epoch": "90000000-0000-4000-8000-000000000001",
                    "model_contracts": {"unit-model": contract},
                }
            ),
            "selectedBudgetModelKey": "unit-model",
            "selectedBudgetObserver": True,
            "selectedBudgetUpstreamModel": "unit-upstream",
            "selectedBudgetCounterOrigin": "https://count.example/v1",
            "selectedBudgetCounterAuth": "managed_identity",
            "requestStarted": "2026-09-22T00:00:00Z",
            "applicationMapState": {
                "status": "ok",
                "applicationType": "service",
                "applicationId": "90000000-0000-4000-8000-000000000004",
            },
        },
        "steps": [
            {
                "expression": expression_id(compiler.REQUEST_ANALYSIS),
                "variable": "executionRequestAnalysis",
            }
        ],
    }


def test_jwt_only_and_key_entries_reserve_the_same_person_and_application_scopes(
    compiled_expressions: tuple[Path, str], tmp_path: Path,
) -> None:
    legacy = planned_case({"model": "unit-model", "max_tokens": 32, "messages": []})
    legacy["variables"].update({
        "hasEmployeeToken": True, "employeeName": "person@example.test",
        "modelAdmission": "allowed",
    })
    direct = {
        **legacy, "subscription": False,
        "variables": {**legacy["variables"], "jwtOnlySubscriptionId": "logical-user-binding"},
        "expression": expression_id(_adapt_expression(compiler.PLAN, "unit-turnstile")),
    }
    first, second = run_cases(compiled_expressions, tmp_path, [legacy, direct])
    assert first["error"] == second["error"] == ""
    for key in ("scope", "gateway_profile_id", "native_gateway_id", "correlation_id", "model_id"):
        assert [row["identity"][key] for row in first["receipts"]] == [
            row["identity"][key] for row in second["receipts"]
        ]
    assert {row["identity"]["scope"]["scope_type"] for row in second["receipts"]} == {
        "person", "application",
    }
    assert first["attempt_key"] == second["attempt_key"]


@pytest.mark.parametrize("mode,expected", [
    ("default", 16000), ("explicit", 6000), ("legacy", None), ("passthrough", None),
])
def test_responses_forwarded_output_limit_uses_contract_ceiling(
    compiled_expressions: tuple[Path, str], tmp_path: Path, mode: str, expected: int | None,
) -> None:
    body: dict[str, Any] = {"model": "unit-model", "input": "unit"}
    if mode == "explicit":
        body["max_output_tokens"] = 6000
    case = planned_case(body, "responses", legacy=mode == "legacy")
    fence = json.loads(case["variables"]["budgetExecutionFence"])
    contract = fence["model_contracts"]["unit-model"]
    contract.update(output_field="max_output_tokens", output_ceiling=16000)
    if mode == "passthrough":
        contract.update(algorithm="request_total_ceiling_v1", request_token_ceiling=32000,
                        output_field="none")
    case["variables"]["budgetExecutionFence"] = json.dumps(fence)
    plan = run_cases(compiled_expressions, tmp_path, [case])[0]
    assert plan["error"] == ""
    forward = next(node.text for node in compiler._admission().iter("set-body")
                   if 'body[(string)plan["output_field"]]' in (node.text or ""))
    assert forward is not None
    forwarded = json.loads(run_cases(compiled_expressions, tmp_path, [{
        "expression": expression_id(forward), "body": case["body"], "operation": "responses",
        "variables": {"executionPlan": plan},
    }])[0])
    assert forwarded.get("max_output_tokens") == expected
    if mode == "passthrough":
        reserved = 32000
    elif mode == "legacy":
        reserved = len(case["body"].encode()) + 4096
    else:
        assert expected is not None
        reserved = 10000 + expected
    assert plan["receipts"][0]["reserved_tokens"] == reserved


@pytest.mark.parametrize("operation,field", [
    ("responses", "max_output_tokens"),
    ("chat-completions", "max_tokens"),
    ("chat-completions", "max_completion_tokens"),
    ("anthropic-messages", "max_tokens"),
])
@pytest.mark.parametrize("requested", [None, 6000])
def test_legacy_output_estimate_is_not_an_openai_forwarded_limit(
    compiled_expressions: tuple[Path, str], tmp_path: Path,
    operation: str, field: str, requested: int | None,
) -> None:
    body: dict[str, Any] = {"model": "unit-model"}
    if operation == "responses":
        body["input"] = "unit"
    else:
        body["messages"] = [{"role": "user", "content": "unit"}]
    if requested is not None:
        body[field] = requested
    case = planned_case(body, operation, legacy=True)
    fence = json.loads(case["variables"]["budgetExecutionFence"])
    fence["model_contracts"]["unit-model"]["output_field"] = field
    case["variables"]["budgetExecutionFence"] = json.dumps(fence)
    plan = run_cases(compiled_expressions, tmp_path, [case])[0]
    assert plan["error"] == "" and plan["count_assurance"] == "estimate"
    output = requested if requested is not None else 4096
    assert plan["output_limit"] == plan["output_reserve_tokens"] == output
    assert plan["receipts"][0]["reserved_tokens"] == len(case["body"].encode()) + output
    inject = requested is not None or operation == "anthropic-messages"
    assert plan["output_field"] == (field if inject else "")
    forward = next(node.text for node in compiler._admission().iter("set-body")
                   if 'body[(string)plan["output_field"]]' in (node.text or ""))
    assert forward is not None
    forwarded = json.loads(run_cases(compiled_expressions, tmp_path, [{
        "expression": expression_id(forward), "body": case["body"], "operation": operation,
        "variables": {"executionPlan": plan},
    }])[0])
    assert forwarded == ({**body, field: output} if inject else body)
    if not inject:
        assert not {"max_tokens", "max_completion_tokens", "max_output_tokens"} & forwarded.keys()


@pytest.mark.parametrize("limit", [0, -1, True, "6000", 6000.5, 16001])
def test_responses_output_limit_rejections_remain_strict(
    compiled_expressions: tuple[Path, str], tmp_path: Path, limit: Any,
) -> None:
    case = planned_case({"model": "unit-model", "input": "unit", "max_output_tokens": limit},
                        "responses")
    fence = json.loads(case["variables"]["budgetExecutionFence"])
    fence["model_contracts"]["unit-model"].update(
        output_field="max_output_tokens", output_ceiling=16000,
    )
    case["variables"]["budgetExecutionFence"] = json.dumps(fence)
    assert run_cases(compiled_expressions, tmp_path, [case])[0]["error"] == (
        "budget_output_limit_invalid"
    )


_OMIT_POLICY = object()


def _compaction_request_policy(
    output_requirements: Any = _OMIT_POLICY, *, version: int = 2,
) -> dict[str, Any]:
    policy: dict[str, Any] = {
        "version": version,
        "evidence_sha256": "b" * 64,
        "verified_at": "2026-09-21T00:00:00Z",
    }
    if version >= 2:
        policy["operation"] = "responses"
    if output_requirements is not _OMIT_POLICY:
        policy["output_requirements"] = output_requirements
    return policy


def _responses_compaction_case(
    mode: str,
    *,
    requested: Any = None,
    request_policy: Any = _OMIT_POLICY,
    supports_compaction: bool | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    body: dict[str, Any] = {
        "model": "unit-model",
        "input": [{"role": "user", "content": "unit"}, {"type": "compaction_trigger"}],
    }
    if requested is not None:
        body["max_output_tokens"] = requested
    case = planned_case(body, "responses", legacy=mode == "legacy")
    fence = json.loads(case["variables"]["budgetExecutionFence"])
    contract = fence["model_contracts"]["unit-model"]
    contract.update(output_field="max_output_tokens", output_ceiling=16000)
    if mode == "passthrough":
        contract.update(
            algorithm="request_total_ceiling_v1",
            request_token_ceiling=32000,
            output_field="none",
        )
    if supports_compaction is None:
        supports_compaction = mode != "legacy"
    if supports_compaction:
        contract["supported_features"].append("compaction")
    if request_policy is not _OMIT_POLICY:
        contract["request_policy"] = request_policy
    case["variables"]["budgetExecutionFence"] = json.dumps(fence)
    return body, case


def _forward_plan_body(
    compiled_expressions: tuple[Path, str],
    tmp_path: Path,
    case: dict[str, Any],
    plan: dict[str, Any],
) -> dict[str, Any]:
    forward = next(
        node.text
        for node in compiler._admission().iter("set-body")
        if 'body[(string)plan["output_field"]]' in (node.text or "")
    )
    assert forward is not None
    raw = run_cases(
        compiled_expressions,
        tmp_path,
        [
            {
                "expression": expression_id(forward),
                "body": case["body"],
                "operation": case["operation"],
                "variables": {"executionPlan": plan},
            }
        ],
    )[0]
    assert isinstance(raw, str)
    forwarded = json.loads(raw)
    assert isinstance(forwarded, dict)
    return forwarded


@pytest.mark.parametrize(
    "mode,policy_state,requested",
    [
        ("legacy", "omitted", None),
        ("legacy", "missing_requirements", None),
        ("legacy", "empty_requirements", None),
        ("legacy", "other_control_only", None),
        ("verified", "omitted", None),
        ("verified", "empty_requirements", None),
        ("passthrough", "omitted", None),
        ("passthrough", "omitted", 6000),
    ],
)
def test_responses_compaction_trigger_allows_missing_output_requirement(
    compiled_expressions: tuple[Path, str],
    tmp_path: Path,
    mode: str,
    policy_state: str,
    requested: int | None,
) -> None:
    policy_map: dict[str, Any] = {
        "omitted": _OMIT_POLICY,
        "missing_requirements": _compaction_request_policy(),
        "empty_requirements": _compaction_request_policy({}),
        "other_control_only": _compaction_request_policy(
            {"other_control": {"minimum_output_tokens": 1000}}, version=1,
        ),
    }
    body, case = _responses_compaction_case(
        mode, requested=requested, request_policy=policy_map[policy_state],
    )
    plan = run_cases(compiled_expressions, tmp_path, [case])[0]
    assert plan["error"] == ""
    assert plan["request_controls"] == ["compaction_trigger"]
    assert plan["required_features"] == ["compaction"]
    forwarded = _forward_plan_body(compiled_expressions, tmp_path, case, plan)
    if mode == "legacy":
        assert plan["count_assurance"] == "estimate"
        assert plan["output_field"] == ""
        assert plan["output_limit"] == plan["output_reserve_tokens"] == 4096
        assert plan["receipts"][0]["reserved_tokens"] == len(case["body"].encode()) + 4096
        assert forwarded == body
        assert "max_output_tokens" not in forwarded
    elif mode == "verified":
        assert plan["count_assurance"] == "verified_upper_bound"
        assert plan["output_field"] == "max_output_tokens"
        assert plan["output_limit"] == plan["output_reserve_tokens"] == 16000
        assert plan["receipts"][0]["reserved_tokens"] == 10000 + 16000
        assert forwarded == {**body, "max_output_tokens": 16000}
    else:
        assert plan["count_assurance"] == "verified_upper_bound"
        assert plan["output_field"] == ""
        assert plan["output_limit"] == plan["output_reserve_tokens"] == 0
        assert plan["receipts"][0]["reserved_tokens"] == 32000
        assert forwarded == body
        assert forwarded.get("max_output_tokens") == requested


@pytest.mark.parametrize(
    "mode,minimum,requested,expected_error",
    [
        ("legacy", 8000, None, ""),
        ("legacy", 8000, 6000, "budget_output_limit_invalid"),
        ("legacy", 8000, 10000, ""),
        ("verified", 8000, None, ""),
        ("verified", 8000, 6000, "budget_output_limit_invalid"),
        ("verified", 20000, None, "budget_output_limit_invalid"),
        ("passthrough", 8000, None, ""),
        ("passthrough", 8000, 6000, "budget_output_limit_invalid"),
        ("passthrough", 8000, 8000, ""),
    ],
)
def test_responses_compaction_trigger_enforces_configured_output_requirement(
    compiled_expressions: tuple[Path, str],
    tmp_path: Path,
    mode: str,
    minimum: int,
    requested: int | None,
    expected_error: str,
) -> None:
    policy = _compaction_request_policy(
        {"compaction_trigger": {"minimum_output_tokens": minimum}},
    )
    body, case = _responses_compaction_case(mode, requested=requested, request_policy=policy)
    plan = run_cases(compiled_expressions, tmp_path, [case])[0]
    assert plan["error"] == expected_error
    if expected_error:
        return
    forwarded = _forward_plan_body(compiled_expressions, tmp_path, case, plan)
    if mode == "legacy":
        expected_output = requested if requested is not None else minimum
        assert plan["output_limit"] == plan["output_reserve_tokens"] == expected_output
        assert plan["receipts"][0]["reserved_tokens"] == (
            len(case["body"].encode()) + expected_output
        )
        if requested is None:
            assert plan["output_field"] == ""
            assert forwarded == body
            assert "max_output_tokens" not in forwarded
        else:
            assert plan["output_field"] == "max_output_tokens"
            assert forwarded == {**body, "max_output_tokens": requested}
    elif mode == "verified":
        assert plan["output_field"] == "max_output_tokens"
        assert plan["output_limit"] == plan["output_reserve_tokens"] == 16000
        assert plan["receipts"][0]["reserved_tokens"] == 10000 + 16000
        assert forwarded == {**body, "max_output_tokens": 16000}
    else:
        assert plan["output_field"] == ""
        assert plan["output_limit"] == plan["output_reserve_tokens"] == 0
        assert plan["receipts"][0]["reserved_tokens"] == 32000
        assert forwarded == body
        assert forwarded.get("max_output_tokens") == requested


@pytest.mark.parametrize("mode", ["verified", "passthrough"])
def test_responses_compaction_trigger_still_requires_verified_capability(
    compiled_expressions: tuple[Path, str], tmp_path: Path, mode: str,
) -> None:
    _, case = _responses_compaction_case(mode, supports_compaction=False)
    assert run_cases(compiled_expressions, tmp_path, [case])[0]["error"] == (
        "budget_count_bound_unavailable"
    )


@pytest.mark.parametrize(
    "request_policy",
    [
        None,
        [],
        "invalid",
        _compaction_request_policy(None),
        _compaction_request_policy([]),
        _compaction_request_policy("invalid"),
        _compaction_request_policy(123),
        _compaction_request_policy(True),
        _compaction_request_policy({"compaction_trigger": None}),
        _compaction_request_policy({"compaction_trigger": 8000}),
        _compaction_request_policy({"compaction_trigger": []}),
        _compaction_request_policy({"compaction_trigger": "invalid"}),
        _compaction_request_policy({"compaction_trigger": {}}),
        _compaction_request_policy({"compaction_trigger": {"minimum_output_tokens": 0}}),
        _compaction_request_policy({"compaction_trigger": {"minimum_output_tokens": -1}}),
        _compaction_request_policy({"compaction_trigger": {"minimum_output_tokens": "8000"}}),
        _compaction_request_policy({"compaction_trigger": {"minimum_output_tokens": True}}),
        _compaction_request_policy({"compaction_trigger": {"minimum_output_tokens": 8000.5}}),
        _compaction_request_policy(
            {"compaction_trigger": {"minimum_output_tokens": 8000, "extra": 1}},
        ),
    ],
)
def test_responses_compaction_trigger_rejects_invalid_output_requirements(
    compiled_expressions: tuple[Path, str], tmp_path: Path, request_policy: Any,
) -> None:
    _, case = _responses_compaction_case("legacy", request_policy=request_policy)
    assert run_cases(compiled_expressions, tmp_path, [case])[0]["error"] == (
        "budget_configuration_invalid"
    )


@pytest.mark.parametrize(
    "request_policy,include_trigger,requested,expected_error",
    [
        (
            {
                **_compaction_request_policy(version=1),
                "terminal_rejections": [
                    {
                        "status_code": 400,
                        "error_type": "invalid_request_error",
                        "error_code": "context_length_exceeded",
                    }
                ],
            },
            True,
            6000,
            "",
        ),
        (
            {
                **_compaction_request_policy({}, version=2),
                "terminal_rejections": [
                    {
                        "status_code": 400,
                        "error_type": {"state": "value", "value": "invalid_request_error"},
                        "error_code": {"state": "absent"},
                        "error_param": {"state": "null"},
                    }
                ],
            },
            True,
            6000,
            "",
        ),
        (
            _compaction_request_policy(
                {"compaction_trigger": {"minimum_output_tokens": 8000}}, version=1,
            ),
            True,
            6000,
            "budget_output_limit_invalid",
        ),
        (
            _compaction_request_policy(
                {"compaction_trigger": {"minimum_output_tokens": 8000}}, version=2,
            ),
            True,
            6000,
            "budget_output_limit_invalid",
        ),
        (
            {
                **_compaction_request_policy(version=2),
                "output_requirement": {"compaction_trigger": {"minimum_output_tokens": 8000}},
            },
            True,
            6000,
            "budget_configuration_invalid",
        ),
        (
            {
                **_compaction_request_policy(version=1),
                "output_requirement": {"compaction_trigger": {"minimum_output_tokens": 8000}},
            },
            True,
            6000,
            "budget_configuration_invalid",
        ),
        (
            {**_compaction_request_policy(version=2), "unknown": None},
            True,
            6000,
            "budget_configuration_invalid",
        ),
        (
            {
                **_compaction_request_policy(
                    {"compaction_trigger": {"minimum_output_tokens": 8000}}, version=2,
                ),
                "extra": 1,
            },
            True,
            8000,
            "budget_configuration_invalid",
        ),
        (
            {
                **_compaction_request_policy(version=2),
                "output_requirement": {"compaction_trigger": {"minimum_output_tokens": 8000}},
            },
            False,
            6000,
            "budget_configuration_invalid",
        ),
    ],
)
def test_request_policy_outer_fields_reject_unknown_and_keep_v1_v2_compatible(
    compiled_expressions: tuple[Path, str],
    tmp_path: Path,
    request_policy: dict[str, Any],
    include_trigger: bool,
    requested: int,
    expected_error: str,
) -> None:
    body, case = _responses_compaction_case(
        "legacy", requested=requested, request_policy=request_policy,
    )
    if not include_trigger:
        body = {"model": "unit-model", "input": "unit", "max_output_tokens": requested}
        case["body"] = json.dumps(body)
    plan = run_cases(compiled_expressions, tmp_path, [case])[0]
    assert plan["error"] == expected_error
    if not expected_error:
        assert plan["rejection_policy"]["version"] == request_policy["version"]
        if request_policy["version"] >= 2:
            assert plan["rejection_policy"]["operation"] == "responses"
        forwarded = _forward_plan_body(compiled_expressions, tmp_path, case, plan)
        assert forwarded == {**body, "max_output_tokens": requested}


@pytest.mark.parametrize(
    "operation,body,injected_controls,expected_error",
    [
        (
            "responses-compact",
            {"model": "unit-model", "input": [{"type": "compaction_trigger"}]},
            None,
            "budget_request_invalid",
        ),
        (
            "responses",
            {
                "model": "unit-model",
                "input": [{"type": "compaction_trigger"}, {"type": "compaction_trigger"}],
            },
            None,
            "budget_request_invalid",
        ),
        (
            "responses",
            {"model": "unit-model", "input": [{"type": "compaction_trigger", "extra": True}]},
            None,
            "budget_request_invalid",
        ),
        (
            "responses",
            {"model": "unit-model", "input": "unit"},
            ["unknown_control"],
            "budget_request_analysis_failed",
        ),
        (
            "chat-completions",
            {"model": "unit-model", "messages": [{"role": "user", "content": "unit"}]},
            ["compaction_trigger"],
            "budget_output_limit_unavailable",
        ),
        (
            "responses-compact",
            {"model": "unit-model", "input": "unit"},
            ["compaction_trigger"],
            "budget_output_limit_unavailable",
        ),
    ],
)
def test_responses_compaction_trigger_protocol_and_control_rejections_remain_strict(
    compiled_expressions: tuple[Path, str],
    tmp_path: Path,
    operation: str,
    body: dict[str, Any],
    injected_controls: list[str] | None,
    expected_error: str,
) -> None:
    case = planned_case(body, operation, legacy=True)
    fence = json.loads(case["variables"]["budgetExecutionFence"])
    contract = fence["model_contracts"]["unit-model"]
    contract["output_field"] = (
        "none" if operation == "responses-compact"
        else "max_output_tokens" if operation == "responses"
        else "max_tokens"
    )
    case["variables"]["budgetExecutionFence"] = json.dumps(fence)
    if injected_controls is not None:
        case["steps"] = []
        case["variables"]["executionRequestAnalysis"] = {
            "error": "",
            "version": 1,
            "complete": True,
            "remote_content": False,
            "required_features": ["compaction"],
            "request_controls": injected_controls,
        }
    assert run_cases(compiled_expressions, tmp_path, [case])[0]["error"] == expected_error


def _admission_receipt_expression() -> str:
    node = compiler._admission().find(".//set-variable[@name='executionReceipt']")
    assert node is not None
    return node.attrib["value"]


def _responses_usd_case(
    mode: str,
    *,
    include_trigger: bool,
    requested: int | None = None,
    request_policy: Any = _OMIT_POLICY,
) -> tuple[dict[str, Any], dict[str, Any]]:
    body, case = _responses_compaction_case(
        mode, requested=requested, request_policy=request_policy,
    )
    if not include_trigger:
        body = {"model": "unit-model", "input": [{"role": "user", "content": "unit"}]}
        if requested is not None:
            body["max_output_tokens"] = requested
        case["body"] = json.dumps(body)
    return body, case


_UNIT_MODEL_ID = UUID("90000000-0000-4000-8000-000000000003")


def _unit_usd_price_projection(
    *,
    model_id: UUID = _UNIT_MODEL_ID,
    price: ModelPrice | None = None,
    updated_at: datetime = NOW,
) -> BudgetPriceProjection:
    resolved = price if price is not None else ModelPrice(
        input_price_per_million=1,
        cached_price_per_million=1,
        cache_write_price_per_million=1,
        output_price_per_million=10,
    )
    return BudgetPriceProjection.create(model_id, resolved, updated_at)


def _usd_policy_chain_case(
    plan_case: dict[str, Any],
    summary_state: LedgerSummary,
    price_response: dict[str, Any],
    *,
    include_dispatch: bool = False,
) -> dict[str, Any]:
    steps: list[dict[str, str]] = [
        *plan_case["steps"],
        {"expression": expression_id(compiler.PLAN), "variable": "executionPlan"},
    ]
    variables: dict[str, Any] = {
        **plan_case["variables"],
        "executionSummaryRead": stored_response(summary_state.model_dump(mode="json")),
        "executionPriceProjectionRead": price_response,
    }
    if include_dispatch:
        dispatch_node = compiler._admission().find(".//set-variable[@name='executionDispatch']")
        assert dispatch_node is not None
        variables["callerRequestId"] = "req-total-ceiling-usd"
        steps.append(
            {
                "expression": expression_id(dispatch_node.attrib["value"]),
                "variable": "executionDispatch",
            }
        )
    steps.extend(
        [
            {
                "expression": expression_id(_admission_receipt_expression()),
                "variable": "executionReceipt",
            },
            {
                "expression": expression_id(compiler.USD_PRICE_PROJECTION),
                "variable": "executionPriceProjection",
            },
            {
                "expression": expression_id(compiler.USD_RESERVATION),
                "variable": "executionUsdReservation",
            },
        ]
    )
    return {
        **plan_case,
        "expression": expression_id(compiler.RESERVATION),
        "variables": variables,
        "steps": steps,
    }


def _application_scope(period_start: Any = None) -> LedgerScope:
    return LedgerScope.model_validate(
        {
            "scope_type": "application",
            "scope_id": "90000000-0000-4000-8000-000000000004",
            "period_start": period_start or identity().scope.period_start,
        }
    )


@pytest.mark.parametrize(
    "mode,include_trigger,requested,minimum_output,expected_tokens,expected_usd,expected_forwarded",
    [
        ("passthrough", False, None, None, 32000, Decimal("0.32"), None),
        ("passthrough", False, 6000, None, 32000, Decimal("0.32"), 6000),
        ("passthrough", True, None, None, 32000, Decimal("0.32"), None),
        ("passthrough", True, 6000, None, 32000, Decimal("0.32"), 6000),
        ("passthrough", True, None, 8000, 32000, Decimal("0.32"), None),
        ("passthrough", True, 8000, 8000, 32000, Decimal("0.32"), 8000),
        ("legacy", True, None, None, None, None, None),
        ("verified", True, None, None, 26000, Decimal("0.17"), 16000),
    ],
)
def test_request_total_ceiling_usd_reservation_chain_and_neighbors(
    compiled_expressions: tuple[Path, str],
    tmp_path: Path,
    mode: str,
    include_trigger: bool,
    requested: int | None,
    minimum_output: int | None,
    expected_tokens: int | None,
    expected_usd: Decimal | None,
    expected_forwarded: int | None,
) -> None:
    policy: Any = _OMIT_POLICY
    if minimum_output is not None:
        policy = _compaction_request_policy(
            {"compaction_trigger": {"minimum_output_tokens": minimum_output}},
        )
    body, case = _responses_usd_case(
        mode, include_trigger=include_trigger, requested=requested, request_policy=policy,
    )
    tokens = (
        expected_tokens
        if expected_tokens is not None
        else len(case["body"].encode()) + 4096
    )
    usd = (
        expected_usd
        if expected_usd is not None
        else Decimal(tokens) * Decimal("10") / Decimal(1_000_000)
    )
    plan = run_cases(compiled_expressions, tmp_path, [case])[0]
    assert plan["error"] == ""
    assert plan["receipts"][0]["reserved_tokens"] == tokens

    forwarded = _forward_plan_body(compiled_expressions, tmp_path, case, plan)
    assert forwarded.get("max_output_tokens") == expected_forwarded
    if mode != "verified":
        assert forwarded == body

    projection = _unit_usd_price_projection().model_dump(mode="json")
    scope = _application_scope()
    usd_state = summary(
        limit=0,
        scope=scope,
        budget_mode="usd",
        usd_limit=Decimal("5"),
        require_verified_bound=mode != "legacy",
    )
    usd_reserved = run_cases(
        compiled_expressions,
        tmp_path,
        [_usd_policy_chain_case(case, usd_state, stored_response(projection))],
    )[0]
    if mode == "legacy":
        assert usd_reserved["error"] == "budget_count_bound_unavailable"
        assert "attempt" not in usd_reserved
    else:
        assert usd_reserved["error"] == ""
        assert usd_reserved["attempt"]["budget_mode"] == "usd"
        assert usd_reserved["attempt"]["reserved_tokens"] == tokens
        assert Decimal(usd_reserved["attempt"]["reserved_usd"]) == usd
        assert Decimal(usd_reserved["summary"]["active_reserved_usd"]) == usd
        assert usd_reserved["attempt"]["price_snapshot"] == projection
        assert usd_reserved["attempt"]["price_etag"] == 'W/"unit"'

    if mode == "passthrough":
        assert plan["algorithm"] == "request_total_ceiling_v1"
        assert plan["request_token_ceiling"] == 32000
        assert plan["output_field"] == "" and plan["output_limit"] == 0
        assert plan["count_assurance"] == "verified_upper_bound"
    else:
        assert "request_token_ceiling" not in plan

    token_state = summary(
        limit=40000,
        scope=scope,
        require_verified_bound=mode != "legacy",
    )
    token_case = {
        **case,
        "expression": expression_id(compiler.RESERVATION),
        "variables": {
            **case["variables"],
            "executionSummaryRead": stored_response(token_state.model_dump(mode="json")),
        },
        "steps": [
            *case["steps"],
            {"expression": expression_id(compiler.PLAN), "variable": "executionPlan"},
            {
                "expression": expression_id(_admission_receipt_expression()),
                "variable": "executionReceipt",
            },
        ],
    }
    token_reserved = run_cases(compiled_expressions, tmp_path, [token_case])[0]
    assert token_reserved["error"] == ""
    assert token_reserved["summary"]["active_reserved_tokens"] == tokens
    assert token_reserved["attempt"]["reserved_tokens"] == tokens


def test_request_total_ceiling_usd_reservation_uses_highest_applicable_rate(
    compiled_expressions: tuple[Path, str],
    tmp_path: Path,
) -> None:
    from turnstile_core.domain.models import ModelPriceTier

    _, case = _responses_usd_case("passthrough", include_trigger=True)
    tiered_price = ModelPrice(
        input_price_per_million=1,
        cached_price_per_million=1,
        cache_write_price_per_million=1,
        output_price_per_million=10,
        context_tiers=[
            ModelPriceTier(
                key="base",
                min_input_tokens=0,
                max_input_tokens=127999,
                input_price_per_million=1,
                cached_price_per_million=1,
                cache_write_price_per_million=1,
                output_price_per_million=10,
            ),
            ModelPriceTier(
                key="long",
                min_input_tokens=128000,
                max_input_tokens=None,
                input_price_per_million=2,
                cached_price_per_million=1,
                cache_write_price_per_million=12.5,
                output_price_per_million=10,
            ),
        ],
    )
    projection = _unit_usd_price_projection(price=tiered_price).model_dump(mode="json")
    usd_state = summary(
        limit=0,
        scope=_application_scope(),
        budget_mode="usd",
        usd_limit=Decimal("5"),
        require_verified_bound=True,
    )
    reserved = run_cases(
        compiled_expressions,
        tmp_path,
        [_usd_policy_chain_case(case, usd_state, stored_response(projection))],
    )[0]
    assert reserved["error"] == ""
    assert Decimal(reserved["attempt"]["reserved_usd"]) == Decimal("0.40")
    assert Decimal(reserved["summary"]["active_reserved_usd"]) == Decimal("0.40")


def test_request_total_ceiling_usd_reservation_rejections_remain_strict(
    compiled_expressions: tuple[Path, str],
    tmp_path: Path,
) -> None:
    _, case = _responses_usd_case("passthrough", include_trigger=True)
    scope = _application_scope()
    valid_projection = _unit_usd_price_projection().model_dump(mode="json")

    balance_cases = [
        (
            summary(limit=0, scope=scope, budget_mode="usd", usd_limit=Decimal("0.31")),
            "budget_request_bound_exceeds_balance",
        ),
        (
            summary(
                limit=0,
                scope=scope,
                budget_mode="usd",
                usd_limit=Decimal("0.50"),
                active_reserved_usd=Decimal("0.30"),
            ),
            "budget_temporarily_reserved",
        ),
        (
            summary(
                limit=0,
                scope=scope,
                budget_mode="usd",
                usd_limit=Decimal("0.50"),
                confirmed_usd=Decimal("0.50"),
            ),
            "budget_exhausted",
        ),
    ]
    balance_results = run_cases(
        compiled_expressions,
        tmp_path,
        [
            _usd_policy_chain_case(case, state, stored_response(valid_projection))
            for state, _ in balance_cases
        ],
    )
    for result, (_, expected_error) in zip(balance_results, balance_cases, strict=True):
        assert result["error"] == expected_error

    usd_state = summary(limit=0, scope=scope, budget_mode="usd", usd_limit=Decimal("5"))
    missing_price_response = {"__response": True, "status": 404, "headers": {}, "body": "{}"}
    null_price_doc = BudgetPriceProjection.create(
        UUID("90000000-0000-4000-8000-000000000003"), None, NOW,
    ).model_dump(mode="json")
    negative_rate_doc = json.loads(json.dumps(valid_projection))
    negative_rate_doc["rate_schedules"][0]["output_rate_units"] = -1
    wrong_model_doc = _unit_usd_price_projection(
        model_id=UUID("90000000-0000-4000-8000-000000000099"),
    ).model_dump(mode="json")
    future_price_doc = _unit_usd_price_projection(
        updated_at=datetime.now(UTC) + timedelta(days=365),
    ).model_dump(mode="json")
    price_responses = [
        missing_price_response,
        stored_response(null_price_doc),
        stored_response(negative_rate_doc),
        stored_response(wrong_model_doc),
        stored_response(future_price_doc),
        stored_response(valid_projection, etag="*"),
    ]
    price_results = run_cases(
        compiled_expressions,
        tmp_path,
        [_usd_policy_chain_case(case, usd_state, response) for response in price_responses],
    )
    assert [result["error"] for result in price_results] == [
        "budget_price_unavailable"
    ] * len(price_responses)

    invalid_ceilings: list[Any] = [None, 0, -1, "32000", True]
    invalid_plan_cases = []
    for bad_ceiling in invalid_ceilings:
        _, bad_case = _responses_usd_case("passthrough", include_trigger=True)
        fence = json.loads(bad_case["variables"]["budgetExecutionFence"])
        fence["model_contracts"]["unit-model"]["request_token_ceiling"] = bad_ceiling
        bad_case["variables"]["budgetExecutionFence"] = json.dumps(fence)
        invalid_plan_cases.append(bad_case)
    invalid_plan_results = run_cases(compiled_expressions, tmp_path, invalid_plan_cases)
    assert [result["error"] for result in invalid_plan_results] == [
        "budget_count_bound_unavailable"
    ] * len(invalid_ceilings)

    tampered_usd_cases = []
    for bad_ceiling in ["__omit__", None, 0, -1, "32000", True, 32000.5]:
        tampered_plan: dict[str, Any] = {
            "algorithm": "request_total_ceiling_v1",
            "model_id": "90000000-0000-4000-8000-000000000003",
        }
        if bad_ceiling != "__omit__":
            tampered_plan["request_token_ceiling"] = bad_ceiling
        tampered_usd_cases.append(
            {
                "body": "{}",
                "operation": "responses",
                "expression": expression_id(compiler.USD_RESERVATION),
                "variables": {
                    "executionPlan": tampered_plan,
                    "executionPriceProjection": {
                        "error": "",
                        "document": valid_projection,
                        "etag": 'W/"unit"',
                    },
                },
            }
        )
    tampered_results = run_cases(compiled_expressions, tmp_path, tampered_usd_cases)
    assert [result["error"] for result in tampered_results] == [
        "budget_count_bound_unavailable"
    ] * len(tampered_usd_cases)


def test_request_total_ceiling_usd_admission_and_settlement_preserve_snapshot_semantics(
    compiled_expressions: tuple[Path, str],
    tmp_path: Path,
) -> None:
    from turnstile_core.domain.budget_counting import ModelCountContract

    now = datetime.now(UTC)
    period_start = now.date().replace(day=1)
    _, case = _responses_usd_case("passthrough", include_trigger=True)
    fence = json.loads(case["variables"]["budgetExecutionFence"])
    raw_protocol = {
        "algorithm": "request_total_ceiling_v1",
        "request_token_ceiling": 32000,
        "output_field": "none",
        "supported_features": ["compaction"],
        "operations": ["responses"],
        "evidence_sha256": "a" * 64,
        "verified_at": "2026-09-21T00:00:00Z",
    }
    model_contract = ModelCountContract.model_validate(
        {
            "model_id": "90000000-0000-4000-8000-000000000003",
            **raw_protocol,
            "protocols": {"responses": raw_protocol},
        }
    ).model_dump(mode="json")
    case["variables"]["selectedBudgetCountContract"] = json.dumps(
        {
            "version": 1,
            "epoch": fence["epoch"],
            "gateway_profile_id": fence["gateway_profile_id"],
            "model_key": "unit-model",
            "contract": model_contract,
        }
    )
    fence["model_contracts"] = {}
    case["variables"]["budgetExecutionFence"] = json.dumps(fence)
    case["variables"]["requestStarted"] = now.isoformat().replace("+00:00", "Z")
    projection = _unit_usd_price_projection()
    price_doc = projection.model_dump(mode="json")
    scope = _application_scope(period_start=period_start)
    initial = summary(
        limit=0,
        scope=scope,
        budget_mode="usd",
        usd_limit=Decimal("5"),
        require_verified_bound=True,
    )
    reserved = run_cases(
        compiled_expressions,
        tmp_path,
        [
            _usd_policy_chain_case(
                case, initial, stored_response(price_doc), include_dispatch=True,
            )
        ],
    )[0]
    assert reserved["error"] == ""
    current = LedgerSummary.model_validate(reserved["summary"])
    attempt = LedgerAttempt.model_validate(reserved["attempt"])
    assert current.active_reserved_usd == Decimal("0.32")
    assert attempt.budget_mode == "usd"
    assert attempt.reserved_tokens == 32000
    assert attempt.reserved_usd == Decimal("0.32")
    assert attempt.price_snapshot == projection

    receipt = LedgerAdmissionReceipt(
        identity=attempt.identity,
        epoch=EPOCH,
        reserved_tokens=attempt.reserved_tokens,
        budget_mode="usd",
        reserved_usd=attempt.reserved_usd,
        price_snapshot=projection,
    )
    native = {
        "input_tokens": 1000,
        "output_tokens": 500,
        "total_tokens": 1500,
        "input_tokens_details": {"cached_tokens": 200, "cache_write_tokens": 100},
    }
    expected_actual = Decimal("0.006")
    usage = run_cases(
        compiled_expressions,
        tmp_path,
        [
            {
                "expression": expression_id(compiler.COMPLETE_USAGE),
                "body": "{}",
                "operation": "responses",
                "response": json.dumps({"status": "completed", "usage": native}),
                "variables": {
                    "executionDispatch": {"receipts": [receipt.model_dump(mode="json")]},
                    "executionPlan": {"model_id": str(projection.model_id)},
                },
            }
        ],
    )[0]
    assert usage["usage_complete"] is True
    assert Decimal(usage["usd_cost"]) == expected_actual
    assert usage["budget_price_projection"] == price_doc

    completion_case: dict[str, Any] = {
        "expression": expression_id(compiler.COMPLETION),
        "body": "{}",
        "operation": "responses",
        "variables": {
            "usagePayload": usage,
            "executionReceipt": receipt.model_dump(mode="json"),
            "executionSummaryRead": stored_response(current.model_dump(mode="json")),
            "executionAttemptRead": stored_response(attempt.model_dump(mode="json")),
        },
    }
    completed = run_cases(compiled_expressions, tmp_path, [completion_case])[0]
    assert completed["error"] == "" and completed["already_settled"] is False
    settled_summary = LedgerSummary.model_validate(completed["summary"])
    settled_attempt = LedgerAttempt.model_validate(completed["attempt"])
    assert settled_summary.active_reserved_usd == Decimal("0")
    assert settled_summary.confirmed_usd == expected_actual
    assert settled_attempt.actual_tokens == 1500
    assert settled_attempt.actual_usd == expected_actual
    assert settled_attempt.reserved_usd == Decimal("0.32")

    completion_case["variables"]["executionSummaryRead"] = stored_response(completed["summary"])
    completion_case["variables"]["executionAttemptRead"] = stored_response(completed["attempt"])
    replay = run_cases(compiled_expressions, tmp_path, [completion_case])[0]
    assert replay["already_settled"] is True

    formal = LedgerCharge(
        identity=attempt.identity,
        epoch=EPOCH,
        revision=1,
        evidence_rank=3,
        evidence_key="observer:request-total-ceiling-usd",
        total_tokens=1500,
        budget_mode="usd",
        actual_usd=expected_actual,
        price_snapshot=projection,
    )
    again_summary, again_attempt = settle_ledger(
        settled_summary, settled_attempt, formal, settled_summary.updated_at,
    )
    assert again_summary is settled_summary and again_attempt is settled_attempt
    with pytest.raises(LedgerProtocolConflict, match="conflicting amount"):
        settle_ledger(
            settled_summary,
            settled_attempt,
            formal.model_copy(update={"actual_usd": expected_actual + Decimal("0.000001")}),
            settled_summary.updated_at,
        )
    with pytest.raises(LedgerProtocolConflict, match="admitted price snapshot"):
        settle_ledger(
            settled_summary,
            settled_attempt,
            formal.model_copy(
                update={"price_snapshot": projection.model_copy(update={"price_sha256": "f" * 64})},
            ),
            settled_summary.updated_at,
        )


@pytest.mark.parametrize("tier", ["Developer", "StandardV2"])
def test_request_total_ceiling_policy_refresh_compatible_across_tiers(
    tier: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.backend.model_platform.test_apim_onboarding import (
        onboarding_configuration,
        onboarding_plan,
    )
    from turnstile_core.domain.gateway_targets import self_hosted_gateway_capability_for_tier
    from turnstile_core.integrations.apim_model_availability import compose_availability_parent
    from turnstile_core.integrations.apim_onboarding_policy import (
        onboarding_canonical_parent,
        render_onboarding_fixed_program,
    )
    from turnstile_core.integrations.apim_policy_components import component_digest
    from turnstile_core.integrations.apim_storage_routes import (
        refresh_fixed_budget_execution_policy,
        upgrade_fixed_pool_program,
    )

    plan = onboarding_plan(service_tier=tier)
    capability = self_hosted_gateway_capability_for_tier(plan.service_tier)
    template = (ROOT / "infra/policies/foundry-finops-policy.xml").read_text()
    current = render_onboarding_fixed_program(
        plan.request, onboarding_configuration(), template, self_hosted_gateway=capability,
    )
    current_plan_var = parse_policy(current.parent_policy).find(
        ".//set-variable[@name='executionPlan']"
    )
    assert current_plan_var is not None
    assert 'result["request_token_ceiling"]' in current_plan_var.attrib["value"]

    pre_fix_line = (
        '      if (algorithm == "request_total_ceiling_v1") '
        '{ result["request_token_ceiling"] = bound; }\n'
    )
    pre_fix_usd_guard = (
        '        if (plan["request_token_ceiling"]?.Type != JTokenType.Integer\n'
        '          || (long)plan["request_token_ceiling"] <= 0) {\n'
        '          result["error"] = "budget_count_bound_unavailable"; return result;\n'
        '        }\n'
    )
    assert pre_fix_line in compiler.PLAN
    assert pre_fix_usd_guard in compiler.USD_RESERVATION
    with monkeypatch.context() as patched:
        patched.setattr(compiler, "PLAN", compiler.PLAN.replace(pre_fix_line, "", 1))
        patched.setattr(
            compiler,
            "USD_RESERVATION",
            compiler.USD_RESERVATION.replace(pre_fix_usd_guard, "", 1),
        )
        installed = render_onboarding_fixed_program(
            plan.request, onboarding_configuration(), template, self_hosted_gateway=capability,
        )
    assert installed.parent_policy != current.parent_policy

    canonical = compose_availability_parent(
        onboarding_canonical_parent(template, plan.request.api_id),
    )
    refreshed = upgrade_fixed_pool_program(
        refresh_fixed_budget_execution_policy(
            installed.parent_policy, installed.binding, canonical,
        ),
        installed.binding,
    )
    again = upgrade_fixed_pool_program(
        refresh_fixed_budget_execution_policy(
            refreshed.parent_policy, refreshed.binding, canonical,
        ),
        refreshed.binding,
    )
    assert component_digest(parse_policy(refreshed.parent_policy)) == component_digest(
        parse_policy(current.parent_policy)
    )
    assert refreshed.operation_policies == current.operation_policies
    assert again.parent_policy == refreshed.parent_policy
    assert again.operation_policies == refreshed.operation_policies


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("unknown", [False, True])
def test_plan_uses_shared_analysis_and_keeps_complete_byte_estimate(
    compiled_expressions: tuple[Path, str],
    tmp_path: Path,
    legacy: bool,
    unknown: bool,
) -> None:
    body: dict[str, Any] = {
        "messages": [{"role": "user", "content": "unit"}],
        "max_tokens": 32,
        "tools": [
            {
                "name": "unit",
                "input_schema": {
                    "type": ["object", "null"],
                    "url": "https://business.example",
                    "data": "x" * 1024,
                },
            }
        ],
    }
    if unknown:
        body["unknown_extension"] = True
    case = planned_case(body, legacy=legacy)
    result = run_cases(compiled_expressions, tmp_path, [case])[0]
    if unknown and not legacy:
        assert result["error"] == "budget_count_bound_unavailable"
        return
    assert result["error"] == ""
    assert result["body_bytes_estimate"] == len(case["body"].encode())
    assert result["receipts"][0]["reserved_tokens"] == (
        len(case["body"].encode()) + 32 if legacy else 10032
    )
    assert result["request_analysis"]["complete"] is not unknown
    assert result["count_assurance"] == ("estimate" if legacy else "verified_upper_bound")


@pytest.mark.parametrize("samples", [1, 3])
def test_whole_request_bound_reaches_usd_reservation_without_rewriting_output(
    compiled_expressions: tuple[Path, str], tmp_path: Path, samples: int,
) -> None:
    case = planned_case({
        "model": "unit-model", "messages": [{"role": "user", "content": "hello"}],
        "n": samples, "max_completion_tokens": 17,
    }, operation="chat-completions")
    fence = json.loads(case["variables"]["budgetExecutionFence"])
    contract = fence["model_contracts"]["unit-model"]
    contract.update(algorithm="request_total_ceiling_v1", output_field="none",
                    request_token_ceiling=10000)
    case["variables"]["budgetExecutionFence"] = json.dumps(fence)
    plan = run_cases(compiled_expressions, tmp_path, [case])[0]
    assert plan["error"] == ""
    assert plan["request_token_ceiling"] == 10000 * samples
    assert plan["receipts"][0]["reserved_tokens"] == 10000 * samples
    assert plan["output_field"] == ""
    assert "normalized_body" not in plan
    result = run_cases(compiled_expressions, tmp_path, [{
        "body": "{}", "expression": expression_id(compiler.USD_RESERVATION),
        "variables": {
            "executionPlan": plan,
            "executionPriceProjection": {"error": "", "etag": 'W/"unit"', "document": {
                "rate_schedules": [{"input_rate_units": 200000000, "cached_rate_units": 0,
                                    "cache_write_rate_units": 0, "output_rate_units": 400000000}],
            }},
        },
    }])[0]
    assert result["error"] == ""
    assert result["reserved_usd"] == pytest.approx(0.04 * samples)


def test_usd_reservation_refuses_unverified_legacy_estimates(
    compiled_expressions: tuple[Path, str], tmp_path: Path,
) -> None:
    result = run_cases(compiled_expressions, tmp_path, [{
        "body": "{}", "expression": expression_id(compiler.USD_RESERVATION),
        "variables": {
            "executionPlan": {"algorithm": "legacy_request_estimate_v1",
                              "body_bytes_estimate": 10, "output_limit": 32, "output_samples": 1},
            "executionPriceProjection": {"error": "", "etag": 'W/"unit"', "document": {
                "rate_schedules": [{"input_rate_units": 200000000, "cached_rate_units": 0,
                                    "cache_write_rate_units": 0, "output_rate_units": 400000000}],
            }},
        },
    }])[0]
    assert result["error"] == "budget_count_bound_unavailable"
    assert "reserved_usd" not in result


@pytest.mark.parametrize("header,snapshot_name", [
    ("x-user-name", "telemetryUser"), ("x-org-name", "telemetryOrganization"),
    ("x-department-name", "telemetryDepartment"),
])
def test_delegated_unicode_metadata_decodes_exactly_once(
    compiled_expressions: tuple[Path, str], tmp_path: Path,
    header: str, snapshot_name: str,
) -> None:
    from turnstile_core.integrations.budget_delegation_headers import delegation_metadata_variable

    root = delegated_identity_policy()
    variable = delegation_metadata_variable(header)
    decoded = root.find(f".//set-variable[@name='{variable}']")
    snapshot = root.find(f"./inbound/set-variable[@name='{snapshot_name}']")
    assert decoded is not None and snapshot is not None
    parents = {child: node for node in root.iter() for child in node}
    assert parents[decoded].find(f"set-header[@name='{header}']") is None
    assert run_cases(compiled_expressions, tmp_path, [{
        "body": "{}", "expression": expression_id(snapshot.attrib["value"]), "variables": {},
        "headers": {header: "%E7%A0%94%E5%8F%91%20%2520"},
        "steps": [{"variable": variable, "expression": expression_id(decoded.attrib["value"])}],
    }]) == ["研发 %20"]


@pytest.mark.parametrize("remote", [False, True])
def test_native_count_uses_protocol_remote_state_not_business_urls(
    compiled_expressions: tuple[Path, str],
    tmp_path: Path,
    remote: bool,
) -> None:
    content: list[dict[str, Any]] = [
        {
            "type": "tool_use",
            "input": {
                "type": ["object"],
                "url": "https://business.example",
                "encrypted_content": "data",
            },
        }
    ]
    if remote:
        content.append(
            {
                "type": "tool_result",
                "content": [
                    {
                        "type": "image",
                        "source": {"type": "url", "url": "https://content.example/image"},
                    }
                ],
            }
        )
    case = planned_case({"messages": [{"role": "assistant", "content": content}], "max_tokens": 32})
    case["steps"].append({"expression": expression_id(compiler.PLAN), "variable": "executionPlan"})
    case["expression"] = expression_id(compiler.NATIVE_COUNT_PLAN)
    result = run_cases(compiled_expressions, tmp_path, [case])[0]
    assert result["enabled"] is not remote
    if not remote:
        assert result["payload"]["messages"][0]["content"] == content
        assert result["payload"]["model"] == "unit-upstream"
        assert "max_tokens" not in result["payload"]


@pytest.mark.parametrize(
    "assurance,count,expected",
    [
        ("estimate", 7, 10032),
        ("upper_bound", 7, 47),
        ("upper_bound", "7", 10032),
        ("upper_bound", -1, 10032),
        ("upper_bound", True, 10032),
    ],
)
def test_native_count_apply_never_shrinks_from_estimate_or_invalid_response(
    compiled_expressions: tuple[Path, str],
    tmp_path: Path,
    assurance: str,
    count: Any,
    expected: int,
) -> None:
    case = planned_case({"messages": [{"role": "user", "content": "unit"}], "max_tokens": 32})
    case["steps"].append({"expression": expression_id(compiler.PLAN), "variable": "executionPlan"})
    case["variables"].update(
        {
            "executionCountPlan": {"assurance": assurance, "padding": 8, "fingerprint": "unit"},
            "executionCountResponse": {
                "__response": True,
                "status": 200,
                "headers": {},
                "body": json.dumps({"input_tokens": count}),
            },
        }
    )
    case["expression"] = expression_id(compiler.NATIVE_COUNT_APPLY)
    result = run_cases(compiled_expressions, tmp_path, [case])[0]
    assert result["receipts"][0]["reserved_tokens"] == expected
    assert result["output_limit"] == 32 and result["output_samples"] == 1


@pytest.mark.parametrize("populated", [False, True])
def test_budget_decision_preserves_complete_diagnostics(
    compiled_expressions: tuple[Path, str], tmp_path: Path, populated: bool,
) -> None:
    expected: dict[str, Any] = {
        "code": "budget_request_bound_exceeds_balance", "error_path": "responses",
        "limit": 200, "confirmed": 10, "active_reserved": 20, "upper_bound": 30,
        "request_bound": 400, "algorithm": "legacy_request_estimate_v1",
        "count_assurance": "estimate", "body_bytes_estimate": 100,
        "non_media_body_bytes_estimate": 80, "input_ceiling": None,
        "input_reserve_tokens": 130, "output_field": "", "output_limit": 4096,
        "output_samples": 3, "output_reserve_tokens": 12288,
        "required_features": ["multimodal_input"], "remote_content": False,
        "inline_media_count": 1, "inline_media_bytes": 20,
        "remote_media_count": 0, "remote_media_bytes": 0, "media_sources": ["base64"],
        "media_reserve_tokens": 50, "ledger_version": 7, "ledger_updated_at": "snapshot-time",
    }
    plan = {key: value for key, value in expected.items() if key not in {
        "code", "limit", "confirmed", "active_reserved", "upper_bound", "request_bound",
        "remote_content", "ledger_version", "ledger_updated_at",
    }}
    plan.update(request_analysis={"remote_content": False}, private_extra="not a diagnostic")
    variables: dict[str, Any] = {"executionError": expected["code"]}
    if populated:
        variables.update(
            executionPlan=plan, executionReceipt={"reserved_tokens": 400},
            executionReservation={"snapshot": {
                "token_limit": 200, "confirmed_tokens": 10, "active_reserved_tokens": 20,
                "upper_bound_tokens": 30, "version": 7, "updated_at": "snapshot-time",
            }},
        )
    else:
        expected = {key: value if key == "code" else None for key, value in expected.items()}
    node = compiler._admission().find(".//set-variable[@name='executionDecision']")
    assert node is not None
    results = run_cases(compiled_expressions, tmp_path, [{
        "expression": expression_id(expression), "body": "{}", "variables": variables,
    } for expression in (node.attrib["value"], compiler.LEGACY_EXECUTION_DECISION)])
    assert results == [expected, expected]


@pytest.mark.parametrize("populated", [False, True])
def test_budget_denial_preserves_all_business_metadata(
    compiled_expressions: tuple[Path, str], tmp_path: Path, populated: bool,
) -> None:
    names = {
        "organization": "Organization", "organization_id": "OrganizationId",
        "department": "Department", "department_id": "DepartmentId",
        "project": "Project", "project_id": "ProjectId", "agent": "Agent", "agent_id": "AgentId",
        "workflow": "Workflow", "run_id": "RunId", "request_source": "RequestSource",
        "model": "Model", "model_id": "ModelId", "user": "User", "user_id": "UserId",
        "runtime": "Runtime",
    }
    variables: dict[str, Any] = {
        "executionError": "budget_output_limit_invalid",
        "executionDecision": {"code": "budget_output_limit_invalid"},
    }
    if populated:
        variables.update({"telemetry" + name: "value-" + name for name in names.values()})
    node = compiler._admission().find(".//log-to-eventhub")
    status = compiler._admission().find(".//set-variable[@name='executionStatus']")
    assert node is not None and status is not None
    event = json.loads(run_cases(compiled_expressions, tmp_path, [{
        "expression": expression_id(node.text or ""), "body": "{}", "variables": variables,
        "steps": [{"expression": expression_id(status.attrib["value"]),
                   "variable": "executionStatus"}],
    }])[0])
    assert {field: event[field] for field in names} == {
        field: "value-" + name if populated else "unattributed" for field, name in names.items()
    }
    assert event["team"] == event["department"]
    assert event["status_code"] == 400
    assert json.loads(event["error_message"]) == {"code": "budget_output_limit_invalid"}


@pytest.mark.parametrize(
    "code,status",
    [
        ("budget_request_invalid", 400),
        ("budget_request_analysis_failed", 500),
        ("budget_plan_failed", 500),
        ("budget_configuration_invalid", 503),
        ("budget_identity_unavailable", 503),
        ("budget_ledger_unavailable", 503),
        ("budget_temporarily_reserved", 429),
        ("budget_exhausted", 403),
        ("budget_output_limit_invalid", 400),
    ],
)
def test_error_owner_preserves_status_contract(
    compiled_expressions: tuple[Path, str],
    tmp_path: Path,
    code: str,
    status: int,
) -> None:
    owner = compiler._admission().find(".//set-variable[@name='executionStatus']")
    assert owner is not None
    result = run_cases(
        compiled_expressions,
        tmp_path,
        [
            {
                "expression": expression_id(owner.attrib["value"]),
                "body": "{}",
                "variables": {"executionError": code},
            }
        ],
    )[0]
    assert result == status


@pytest.mark.parametrize("header_count,fault,accepted", [
    (0, None, True), (90, None, True), (91, None, False),
    (0, "separate-runtime", True), (0, "duplicate-backend", False),
    (0, "duplicate-backend-case", False), (0, "invalid-runtime", False),
    (0, "pool-disabled", False),
    (90, "configuration-sha", True), (0, "invalid-configuration-sha", False),
])
def test_fixed_content_csharp_accepts_deployments_not_unique_runtimes(
    compiled_expressions: tuple[Path, str], tmp_path: Path,
    header_count: int, fault: str | None, accepted: bool,
) -> None:
    from tests.backend.model_platform.test_storage_route_contracts import route_fixture
    from turnstile_core.domain.storage_routes import canonical_document

    route, _ = route_fixture()
    document = route.model_dump(mode="json")
    members = [
        {"runtime_id": str(UUID(int=80)), "backend_id": "unit-member-" + str(index),
         "dependency_sha256": "a" * 64, "priority": 0, "weight": 1}
        for index in range(2)
    ]
    if fault == "separate-runtime":
        members[1]["runtime_id"] = str(UUID(int=81))
    elif fault == "duplicate-backend":
        members[1]["backend_id"] = members[0]["backend_id"]
    elif fault == "duplicate-backend-case":
        members[1]["backend_id"] = str(members[0]["backend_id"]).upper()
    elif fault == "invalid-runtime":
        members[1]["runtime_id"] = "not-a-uuid"
    document["connection"]["pool"] = {
        "members": members,
        "rate_limit": {
            "max_attempts_per_request": 2, "retry_interval_seconds": 1,
            "first_fast_retry": True, "backend_timeout_seconds": 120,
            "circuit_breaker": {
                "failure_count": 1, "interval_seconds": 60, "trip_duration_seconds": 60,
                "accept_retry_after": True,
                "status_code_ranges": [
                    {"minimum": 429, "maximum": 429},
                    {"minimum": 408, "maximum": 408},
                    {"minimum": 500, "maximum": 599},
                ],
                "error_reasons": ["BackendConnectionFailure", "Timeout"],
            },
        },
        "session_cookie_name": None, "credential_versions": {},
        "header_values": {"unit-header-" + str(index): "value" for index in range(header_count)},
    }
    if fault in {"configuration-sha", "invalid-configuration-sha"}:
        document["connection"]["pool"]["configuration_sha256"] = (
            "a" * 64 if fault == "configuration-sha" else "invalid"
        )
    content = canonical_document(document)
    result = run_cases(compiled_expressions, tmp_path, [{
        "expression": expression_id(storage_routes.READ_FIXED_CONTENT), "body": "{}",
        "operation": "chat-completions",
        "variables": {
            "routeCachedContent": content,
            "routeScope": json.dumps(document["scope"]),
            "routeBudgetEpoch": document["budget_epoch"],
            "routePoolEnabled": fault != "pool-disabled",
            "routeHead": json.dumps({"approval": {"required_profiles": [document["profile"]]}}),
            "routeMember": json.dumps({
                "model_id": document["model_id"], "alias": document["alias"],
                "content_sha256": hashlib.sha256(content.encode()).hexdigest(),
                "connection_approval": {"connection": document["connection"]},
            }),
        },
    }])[0]
    if accepted:
        assert json.loads(result) == document
    else:
        assert result == ""


def stored_response(document: dict[str, Any], etag: str = 'W/"unit"') -> dict[str, Any]:
    return {
        "__response": True,
        "status": 200,
        "headers": {"ETag": etag},
        "body": json.dumps({"Document": json.dumps(document)}),
    }


@pytest.mark.parametrize("budget_mode", ["tokens", "usd"])
@pytest.mark.parametrize("forced,opt_in,user_client,scope_type,denied", [
    (True, "false", True, "person", True),
    (False, "false", True, "person", False),
    (False, "true", True, "person", True),
    (False, "true", False, "person", False),
    (False, "true", True, "application", False),
])
def test_direct_user_budget_opt_in_only_tightens_its_person_scope_without_changing_policy(
    compiled_expressions: tuple[Path, str], tmp_path: Path, budget_mode: str,
    forced: bool, opt_in: str, user_client: bool, scope_type: str, denied: bool,
) -> None:
    document = summary().model_dump(mode="json")
    document.update(
        enforce=forced, token_limit=10, confirmed_tokens=0, active_reserved_tokens=0,
        upper_bound_tokens=0, budget_mode=budget_mode, require_verified_bound=False,
    )
    document["scope"]["scope_type"] = scope_type
    receipt = LedgerAdmissionReceipt(identity=identity(), epoch=EPOCH, reserved_tokens=500)
    receipt_document = receipt.model_dump(mode="json")
    receipt_document["identity"]["scope"] = document["scope"]
    variables: dict[str, Any] = {
        "executionSummaryRead": stored_response(document), "executionReceipt": receipt_document,
        "userBudgetEnforce": user_client and opt_in == "true",
    }
    if budget_mode == "usd":
        document.update(
            usd_limit="1", confirmed_usd="0", active_reserved_usd="0", upper_bound_usd="0",
        )
        variables["executionSummaryRead"] = stored_response(document)
        variables["executionUsdReservation"] = {
            "error": "", "reserved_usd": 2, "price_snapshot": {}, "price_etag": '"unit-price"',
        }
    result = run_cases(compiled_expressions, tmp_path, [{
        "expression": expression_id(compiler.RESERVATION), "body": "{}", "variables": variables,
        "headers": {"x-turnstile-personal-budget-enforce": opt_in},
    }])[0]
    assert result["error"] == ("budget_request_bound_exceeds_balance" if denied else "")
    if denied:
        assert "summary" not in result and "attempt" not in result
    else:
        assert result["summary"]["enforce"] is forced
        assert result["summary"]["scope"]["scope_type"] == scope_type


@pytest.mark.parametrize(("section", "admitted", "expected"), [
    ("inbound", True, True),
    ("backend", True, False),
    ("outbound", True, False),
    ("on-error", True, False),
    ("inbound", False, False),
    (None, True, False),
])
def test_pre_dispatch_failure_requires_native_inbound_error_and_admission(
    compiled_expressions: tuple[Path, str], tmp_path: Path,
    section: str | None, admitted: bool, expected: bool,
) -> None:
    case = {
        "body": "{}", "expression": expression_id(compiler.PRE_DISPATCH_FAILURE),
        "headers": {"x-error-section": "inbound"},
        "last_error": {"section": section, "source": "set-header"},
        "variables": {"executionReceiptHeader": "trusted-receipts"} if admitted else {},
    }
    assert run_cases(compiled_expressions, tmp_path, [case])[0] is expected


@pytest.mark.parametrize("streaming", [False, True])
def test_pre_dispatch_error_returns_admitted_reservation_without_a_charge(
    compiled_expressions: tuple[Path, str], tmp_path: Path,
    streaming: bool,
) -> None:
    initial = summary()
    reserved, attempt = reserve_ledger(initial, identity(), 500, NOW)
    receipt = LedgerAdmissionReceipt(identity=identity(), epoch=EPOCH, reserved_tokens=500)
    case = {
        "body": "{}", "response_status": 500, "subscription": True,
        "last_error": {"section": "inbound", "source": "set-header"},
        "expression": expression_id(compiler.COMPLETION),
        "steps": [{"variable": "usagePayload",
                   "expression": expression_id(compiler.PRE_DISPATCH_USAGE)}],
        "variables": {
            "isStreamedResponse": streaming,
            "executionPlan": {"receipts": [receipt.model_dump(mode="json")]},
            "executionSummaryRead": stored_response(reserved.model_dump(mode="json")),
            "executionAttemptRead": stored_response(attempt.model_dump(mode="json")),
            "executionReceipt": receipt.model_dump(mode="json"),
        },
    }
    result = run_cases(compiled_expressions, tmp_path, [case])[0]
    assert result["error"] == ""
    assert result["summary"]["active_reserved_tokens"] == 0
    assert result["summary"]["confirmed_tokens"] == 0
    assert result["attempt"]["actual_tokens"] == 0
    assert result["attempt"]["completion_evidence"]["source"] == "apim"
    assert result["attempt"]["state"] == "settled"


def test_pre_dispatch_completion_precedes_the_durable_error_event() -> None:
    source = (ROOT / "infra/policies/foundry-finops-policy.xml").read_text()
    root = parse_policy(compiler.compose_budget_execution_parent(source, source, enabled=True))
    error = root.find("on-error")
    assert error is not None
    first = list(error)[0]
    payload = first.find(".//set-variable[@name='usagePayload']")
    assert payload is not None and "executionNoForwardUsage" in payload.get("value", "")
    gate = first.find("when")
    assert gate is not None and gate.get("condition") == compiler.PRE_DISPATCH_FAILURE
    for event in error.iter("log-to-eventhub"):
        expression = event.text or ""
        assert 'new JProperty("estimated", !beforeDispatch)' in expression
        assert 'new JProperty("tokens_consumed", beforeDispatch ?' in expression
        assert 'new JProperty("ingest_error", beforeDispatch ? (string)null :' in expression


@pytest.mark.parametrize("section", ["inbound", "backend", "early-return"])
@pytest.mark.parametrize("budget_mode", ["tokens", "usd"])
def test_gateway_terminal_event_closes_both_admissions_only_before_upstream(
    compiled_expressions: tuple[Path, str], tmp_path: Path,
    section: str, budget_mode: str,
) -> None:
    correlation = "11111111-2222-3333-4444-555555555555"
    model_id = UUID("90000000-0000-4000-8000-000000000004")
    projection = BudgetPriceProjection.create(model_id, ModelPrice(
        input_price_per_million=10, output_price_per_million=30,
        cached_price_per_million=1, cache_write_price_per_million=20,
    ), NOW)
    receipts: list[dict[str, Any]] = []
    read_states: list[tuple[dict[str, Any], str]] = []
    for kind in ("person", "application"):
        scope = LedgerScope(scope_type=kind, scope_id=(
            "unit-person" if kind == "person" else "90000000-0000-4000-8000-000000000006"
        ), period_start=NOW.date().replace(day=1))
        admission = identity(correlation, scope=scope, model_id=str(model_id))
        usd = budget_mode == "usd"
        initial = summary(
            scope=scope, budget_mode=budget_mode, token_limit=0 if usd else 1000,
            usd_limit=Decimal("1") if usd else None,
        )
        reserved, attempt = reserve_ledger(
            initial, admission, 500, NOW,
            reserved_usd=Decimal("0.5") if usd else None,
            price_snapshot=projection if usd else None,
        )
        receipt = LedgerAdmissionReceipt.model_validate({
            "identity": admission, "epoch": EPOCH, "reserved_tokens": 500,
            "budget_mode": budget_mode, "reserved_usd": Decimal("0.5") if usd else None,
            "price_snapshot": projection if usd else None,
        })
        receipts.append(receipt.model_dump(mode="json"))
        read_states.extend([
            (reserved.model_dump(mode="json"), 'W/"summary"'),
            (attempt.model_dump(mode="json"), 'W/"attempt"'),
        ])
    header = base64.b64encode(json.dumps(receipts).encode()).decode()
    steps = [{"variable": "executionNoForwardUsage",
              "expression": expression_id(compiler.PRE_DISPATCH_USAGE)}]
    if section == "inbound":
        steps.append({"variable": "usagePayload", "expression": expression_id(
            '@(((JObject)context.Variables["executionNoForwardUsage"]).DeepClone())',
        )})
    expression = (
        business_denial_expressions()["model_disabled"]
        if section == "early-return" else error_event_expression()
    )
    case = {
        "body": "{}", "response_status": 500,
        "last_error": {"section": section, "source": "set-header", "reason": "invalid header"},
        "steps": steps, "expression": expression_id(expression),
        "variables": {
            "executionReceiptHeader": header, "executionPlan": {"receipts": receipts},
            "telemetryUsageId": canonical_usage_id_v2(
                identity().gateway_profile_id, "unit-service", "managed", correlation,
            ),
            "telemetryNativeGatewayId": "managed", "telemetryNativeGatewayInstanceId": "managed",
            "telemetryGatewayIsManaged": True, "telemetryApimServiceId": "unit-service",
            "telemetryApimRegion": "unit-region", "telemetryApiRevision": "candidate",
            "telemetryModelId": str(model_id), "telemetryUserId": "unit-person",
            "availabilityModelId": str(model_id), "isInferenceOperation": True,
            "apimSubscriptionId": "unit-subscription",
            "telemetryApimSubscriptionId": "unit-subscription",
            "hasEmployeeToken": True, "employeeName": "unit-person",
        },
    }
    event = json.loads(run_cases(compiled_expressions, tmp_path, [case])[0])
    UsageEvent.model_validate(event)
    client = completion_client.BudgetCompletionClient(
        "https://ledger.example", "Unit", lambda: "unit",
    )
    captured: list[list[dict[str, Any]]] = []
    batch = conditional_batch

    def capture(*args: Any, **kwargs: Any) -> tuple[str, bytes]:
        captured.append([json.loads(entity[1]["Document"]) for entity in args[3]])
        return batch(*args, **kwargs)

    with (
        patch.object(client, "_read", side_effect=read_states) as read,
        patch.object(client, "_request", return_value=(
            202, {"content-type": "multipart/mixed; boundary=unit"}, batch_response([204, 204]),
        )) as write,
        patch.object(completion_client, "conditional_batch", side_effect=capture),
    ):
        if section == "backend":
            assert event["estimated"] is True and event["usage_complete"] is False
            with pytest.raises(ValueError):
                client.complete_event(event)
            read.assert_not_called()
            write.assert_not_called()
        else:
            assert client.complete_event(event) == 2
            assert event["estimated"] is False and event["tokens_consumed"] == 0
            for settled_state, settled_attempt in captured:
                assert (
                    settled_state["active_reserved_tokens"]
                    == settled_state["confirmed_tokens"] == 0
                )
                assert Decimal(str(settled_state.get("active_reserved_usd", 0))) == 0
                assert Decimal(str(settled_state.get("confirmed_usd", 0))) == 0
                assert settled_attempt["actual_tokens"] == 0
            read.side_effect = [(document, 'W/"completed"')
                                for pair in captured for document in pair]
            assert client.complete_event(event) == 2
            assert write.call_count == 2


def test_fixed_operation_keeps_admission_cancellable_until_all_inbound_work_is_ready() -> None:
    binding = storage_routes.FixedRouteBinding.model_validate({
        "scope": {"target_id": str(identity().gateway_profile_id),
                  "api_id": "unit-turnstile", "gateway_id": "managed"},
        "api_revision": "1", "table_endpoint": "https://unitstore.table.core.windows.net",
        "table_name": "Routes", "ledger_table_endpoint": "https://unitstore.table.core.windows.net",
        "ledger_table_name": "Ledger", "trust_binding_sha256": "a" * 64,
        "observer_key_named_value": "observer-key",
    })
    policy = storage_routes.fixed_operation("responses", binding, logger_id="unit-logger")
    root = parse_policy(policy)
    inbound = root.find("inbound")
    assert inbound is not None
    children, nodes = list(inbound), list(inbound.iter())
    deferred = inbound.find("set-variable[@name='executionDispatchDeferred']")
    inherited = inbound.find("base")
    assert deferred is not None and inherited is not None
    assert deferred.get("value") == "@(true)"
    assert children.index(deferred) < children.index(inherited)
    authorization = children[-1].find(
        ".//send-request[@response-variable-name='executionDispatchAuthorized']",
    )
    headers = inbound.findall(".//set-header[@name='x-user-name']")
    assert authorization is not None and headers
    assert all(nodes.index(header) < nodes.index(authorization) for header in headers)
    assert all(nodes.index(body) < nodes.index(authorization)
               for body in inbound.findall("set-body"))
    url = children[-1].find(".//set-variable[@name='executionDispatchUrl']")
    assert url is not None and "unitstore.table.core.windows.net/Ledger(" in url.get("value", "")
    assert "__LEDGER_" not in policy and "__GATEWAY_PROFILE_ID__" not in policy
    assert "__LOGGER_ID__" not in policy
    admission = compiler._admission()
    parent_auth = admission.find(
        ".//send-request[@response-variable-name='executionDispatchAuthorized']",
    )
    assert parent_auth is not None
    parents = {child: owner for owner in admission.iter() for child in owner}
    owner = parent_auth
    while owner in parents and "executionDispatchDeferred" not in owner.get("condition", ""):
        owner = parents[owner]
    assert "executionDispatchDeferred" in owner.get("condition", "")


@pytest.mark.parametrize(("admitted", "prepared", "needed"), [
    (True, True, True), (True, False, False), (False, True, False),
])
def test_dispatch_authorization_recognizes_old_and_deferred_parent_admissions(
    compiled_expressions: tuple[Path, str], tmp_path: Path,
    admitted: bool, prepared: bool, needed: bool,
) -> None:
    gate = compiler.budget_dispatch_authorization().find("when")
    assert gate is not None
    variables: dict[str, Any] = {}
    if admitted:
        variables["executionReceiptHeader"] = "trusted-receipts"
    if prepared:
        variables["executionNoForwardUsage"] = {}
    assert run_cases(compiled_expressions, tmp_path, [{
        "body": "{}", "expression": expression_id(gate.attrib["condition"]), "variables": variables,
    }])[0] is needed


@pytest.mark.parametrize(("length", "allowed"), [(16_384, True), (16_388, False)])
def test_dispatch_rejects_receipts_exceeding_the_existing_observer_transport_limit(
    compiled_expressions: tuple[Path, str], tmp_path: Path, length: int, allowed: bool,
) -> None:
    from turnstile_core.domain.ledger import LedgerDispatch

    now = datetime.now(UTC)
    scope = identity().scope.model_copy(update={"period_start": now.date().replace(day=1)})
    receipt = LedgerAdmissionReceipt(
        identity=identity(scope=scope, admitted_at=now), epoch=EPOCH, reserved_tokens=500,
    )
    dispatch = LedgerDispatch(owner=UUID(int=7), receipts=[receipt],
                              expires_at=now + timedelta(seconds=45), updated_at=now)
    node = compiler.budget_dispatch_authorization().find(
        ".//set-variable[@name='executionDispatchEtag']",
    )
    assert node is not None
    result = run_cases(compiled_expressions, tmp_path, [{
        "body": "{}", "expression": expression_id(node.attrib["value"]),
        "variables": {
            "executionReceiptHeader": "A" * length,
            "executionDispatchInitial": dispatch.model_dump(mode="json"),
            "executionDispatchRead": stored_response(dispatch.model_dump(mode="json")),
        },
    }])[0]
    assert result == ('W/"unit"' if allowed else "")


@pytest.mark.parametrize("display", [
    "\u6f14\u793a \u00b7 \u666e\u901a\u5458\u5de5", "A+B 100%", "line\r\nbreak",
])
def test_observer_display_header_is_http_safe_without_encoding_admission_identity(
    compiled_expressions: tuple[Path, str], tmp_path: Path, display: str,
) -> None:
    headers = ET.Element("inbound")
    storage_routes.observer_headers(headers)
    value = headers.find("./set-header[@name='x-user-name']/value")
    assert value is not None and value.text is not None
    result = run_cases(compiled_expressions, tmp_path, [{
        "body": "{}", "expression": expression_id(value.text),
        "variables": {"telemetryUser": display},
    }])[0]
    assert result == quote(display, safe="")
    assert result.isascii() and "\r" not in result and "\n" not in result
    for name in ("x-user-id", "x-model-id", "x-turnstile-budget-execution"):
        identity_header = headers.find(f"./set-header[@name='{name}']/value")
        assert identity_header is not None
        assert "EscapeDataString" not in (identity_header.text or "")


@pytest.mark.parametrize("budget_mode", ["tokens", "usd"])
def test_native_unused_proof_persists_and_refunds_once_without_rewriting_history(
    pricing_postgres: tuple[str, Event], budget_mode: str,
) -> None:
    from uuid import uuid4

    from turnstile_core.domain.ledger import LedgerDispatch
    from turnstile_core.domain.models import ReservationTerminalEvidence
    from turnstile_core.ingestion.processor import CoefficientResolver, UsageProcessor
    from turnstile_core.persistence.repository import PostgreSqlOpsDbProxy
    from turnstile_core.services.budget_settlement import BudgetSettlementService

    info, _waiting = pricing_postgres
    repository = PostgreSqlOpsDbProxy(info)
    scope = identity().scope.model_copy(update={"scope_id": "unused-" + uuid4().hex})
    request = identity("unused-" + uuid4().hex, scope=scope, model_id=str(UUID(int=4)))
    price = BudgetPriceProjection.create(UUID(int=4), ModelPrice(
        input_price_per_million=10, output_price_per_million=30,
        cached_price_per_million=1, cache_write_price_per_million=20,
    ), NOW)
    usd = budget_mode == "usd"
    initial = summary(
        scope=scope, budget_mode=budget_mode, token_limit=0 if usd else 1000,
        usd_limit=Decimal("1") if usd else None,
    )
    current, attempt = reserve_ledger(
        initial, request, 500, NOW, reserved_usd=Decimal("0.5") if usd else None,
        price_snapshot=price if usd else None,
    )
    receipt = LedgerAdmissionReceipt.model_validate({
        "identity": request, "epoch": EPOCH, "reserved_tokens": 500,
        **({"budget_mode": "usd", "reserved_usd": Decimal("0.5"),
            "price_snapshot": price} if usd else {}),
    })
    try:
        with repository._connection() as connection:
            connection.execute(
                "INSERT INTO gateway_profile(id,name,implementation) VALUES(%s,%s,'apim') "
                "ON CONFLICT DO NOTHING", (request.gateway_profile_id, "Unused proof test"),
            )
            connection.execute(
                """INSERT INTO budget_execution_scope (
                   scope_type,scope_id,period_start,epoch,state,admitted_after,legacy_fence_verified_at
                   ) VALUES ('person',%s,%s,%s,'active',%s,%s)""",
                (scope.scope_id, scope.period_start, EPOCH, NOW, NOW),
            )
        repository.register_budget_dispatch(LedgerDispatch(
            owner=uuid4(), caller_request_id=request.correlation_id, receipts=[receipt],
            state="dispatching", expires_at=NOW + timedelta(seconds=45), updated_at=NOW,
        ))
        processor = UsageProcessor(repository, CoefficientResolver({}), execution_enabled=True)
        record = processor.normalize({
            "id": request.correlation_id, "ts": NOW.isoformat(),
            "request_id": request.correlation_id, "correlation_id": request.correlation_id,
            "model_id": request.model_id, "model": "unit-model", "provider": "microsoft_foundry",
            "user_id": scope.scope_id, "user": scope.scope_id,
            "status": "500", "status_code": 500, "estimated": True,
            "input_tokens": 0, "cached_tokens": 0, "output_tokens": 0,
            "turn_index": 1, "latency_ms": 100,
            "ingest_source": "eventhub", "ingest_error": "apim_policy_error",
        })
        assert record is not None
        repository.write_token_usage(record)
        with repository._connection() as connection:
            connection.execute(
                "UPDATE budget_execution_attempt SET usage_id=%s WHERE scope_id=%s",
                (record.id, scope.scope_id),
            )
            original = connection.execute(
                "SELECT to_jsonb(usage) AS document FROM token_usage usage WHERE id=%s",
                (record.id,),
            ).fetchone()
        assert original is not None
        observed = ReservationTerminalEvidence(
            correlation_id=request.correlation_id, observed_at=NOW + timedelta(seconds=1),
            status_code=500, last_error_section="inbound", last_error_source="set-header",
        )
        repository.record_budget_completion(receipt, None, terminal_usage=observed)
        repository.record_budget_completion(receipt, None, terminal_usage=observed)
        with repository._connection() as connection:
            rows = connection.execute(
                "SELECT * FROM budget_settlement_task WHERE scope_id=%s", (scope.scope_id,),
            ).fetchall()
        assert len(rows) == 1
        assert (rows[0]["evidence_rank"], rows[0]["revision"], rows[0]["total_tokens"]) == (2, 1, 0)
        assert rows[0]["actual_usd"] == (Decimal(0) if usd else None)

        def apply(charge: LedgerCharge) -> tuple[LedgerSummary, LedgerAttempt]:
            nonlocal current, attempt
            current, attempt = settle_ledger(current, attempt, charge, datetime.now(UTC))
            return current, attempt

        ledger = Mock()
        ledger.settle.side_effect = apply
        settlement = BudgetSettlementService(repository, ledger)
        assert settlement.drain(record.id, limit=1) == 1
        assert settlement.drain(record.id, limit=1) == 0
        assert current.active_reserved_tokens == current.confirmed_tokens == 0
        assert current.active_reserved_usd == current.confirmed_usd == 0
        with repository._connection() as connection:
            retained = connection.execute(
                "SELECT to_jsonb(usage) AS document FROM token_usage usage WHERE id=%s",
                (record.id,),
            ).fetchone()
            task = connection.execute(
                "SELECT revision,applied_revision FROM budget_settlement_task WHERE scope_id=%s",
                (scope.scope_id,),
            ).fetchone()
        assert retained == original
        assert task is not None and task["revision"] == task["applied_revision"] == 1
    finally:
        repository.close()


@pytest.mark.parametrize("actual", [0, 100, 1200])
def test_csharp_reservation_and_completion_match_domain_math(
    compiled_expressions: tuple[Path, str],
    tmp_path: Path,
    actual: int,
) -> None:
    initial = summary()
    expected, attempt = reserve_ledger(initial, identity(), 500, NOW)
    receipt = LedgerAdmissionReceipt(identity=identity(), epoch=EPOCH, reserved_tokens=500)
    base = {
        "body": "{}",
        "variables": {
            "executionSummaryRead": stored_response(initial.model_dump(mode="json")),
            "executionReceipt": receipt.model_dump(mode="json"),
        },
    }
    reserved = run_cases(
        compiled_expressions,
        tmp_path,
        [
            {
                **base,
                "expression": expression_id(compiler.RESERVATION),
            }
        ],
    )[0]
    assert reserved["error"] == ""
    for field in ("confirmed_tokens", "active_reserved_tokens", "upper_bound_tokens", "version"):
        assert reserved["summary"][field] == getattr(expected, field)
    expected_settled, expected_attempt = complete_ledger(
        expected,
        attempt,
        receipt,
        completion(actual),
        NOW,
    )
    case: dict[str, Any] = {
        "body": "{}",
        "expression": expression_id(compiler.COMPLETION),
        "variables": {
            "executionSummaryRead": stored_response(expected.model_dump(mode="json")),
            "executionAttemptRead": stored_response(attempt.model_dump(mode="json")),
            "executionReceipt": receipt.model_dump(mode="json"),
            "usagePayload": {
                "input_tokens": actual,
                "cached_tokens": 0,
                "cache_write_tokens": 0,
                "output_tokens": 0,
                "tokens_consumed": actual,
                "usage_complete": True,
                "estimated": False,
                "ingest_error": None,
            },
        },
    }
    result = run_cases(compiled_expressions, tmp_path, [case])[0]
    assert result["error"] == "" and result["already_settled"] is False
    for field in ("confirmed_tokens", "active_reserved_tokens", "upper_bound_tokens", "version"):
        assert result["summary"][field] == getattr(expected_settled, field)
    assert result["attempt"]["actual_tokens"] == expected_attempt.actual_tokens
    case["variables"]["executionSummaryRead"] = stored_response(result["summary"])
    case["variables"]["executionAttemptRead"] = stored_response(result["attempt"])
    assert run_cases(compiled_expressions, tmp_path, [case])[0]["already_settled"] is True


@pytest.mark.parametrize(
    "statuses,expected",
    [
        ([204, 204], "ok"),
        ([204], "unavailable"),
        ([204, 412], "conflict"),
        ([409], "conflict"),
        ([204, 500], "unavailable"),
        ([], "unavailable"),
    ],
)
def test_batch_requires_both_successful_financial_writes(
    compiled_expressions: tuple[Path, str],
    tmp_path: Path,
    statuses: list[int],
    expected: str,
) -> None:
    result = run_cases(
        compiled_expressions,
        tmp_path,
        [
            {
                "body": "{}",
                "expression": expression_id(compiler.BATCH_RESULT),
                "variables": {
                    "executionWrite": {
                        "__response": True,
                        "status": 202,
                        "headers": {"Content-Type": "multipart/mixed; boundary=unit"},
                        "body": "\r\n".join(f"HTTP/1.1 {status} Result" for status in statuses),
                    }
                },
            }
        ],
    )[0]
    assert result == expected


def test_native_counter_keeps_authentication_and_exact_plan_apply() -> None:
    root = ET.Element("inbound")
    compiler._native_count(root)
    plans = root.findall(".//set-variable[@name='executionPlan']")
    assert len(plans) == 1 and plans[0].get("value") == compiler.NATIVE_COUNT_APPLY
    requests = root.findall(".//send-request")
    assert len(requests) == 5
    assert all(request.findtext("set-method") == "POST" for request in requests)
    assert all(request.get("timeout") == "2" for request in requests)
    assert root.find(".//authentication-managed-identity") is not None
    for request in requests:
        for header in request.findall("set-header"):
            if header.get("name") in {"api-key", "x-api-key"}:
                assert "Bearer" not in (header.findtext("value") or "")


def test_analysis_precedes_every_reservation_and_dispatch_authorization() -> None:
    root = compiler._admission()
    nodes = list(root.iter())
    analysis = root.find(".//set-variable[@name='executionRequestAnalysis']")
    plans = root.findall(".//set-variable[@name='executionPlan']")
    assert analysis is not None and len(plans) == 2
    assert analysis.get("value") == compiler.REQUEST_ANALYSIS
    assert plans[0].get("value") == compiler.PLAN
    assert plans[1].get("value") == compiler.NATIVE_COUNT_APPLY
    assert nodes.index(analysis) < nodes.index(plans[0]) < nodes.index(plans[1])
    writes = root.findall(".//send-request")
    assert all(nodes.index(request) > nodes.index(plans[0]) for request in writes)
    authorization = root.find(
        ".//send-request[@response-variable-name='executionDispatchAuthorized']"
    )
    header = root.find(".//set-variable[@name='executionReceiptHeader']")
    assert authorization is not None and header is not None
    reservations = root.findall(".//send-request[@response-variable-name='executionWrite']")
    assert reservations and all(nodes.index(write) < nodes.index(header) for write in reservations)
    assert nodes.index(header) < nodes.index(authorization)
    assert authorization.find("set-header[@name='If-Match']") is not None
    assert len(root.findall(".//set-variable[@name='executionReservation']")) == 2


def test_execution_composition_preserves_public_identity_limits_and_routing() -> None:
    template = (ROOT / "infra/policies/foundry-finops-policy.xml").read_text()
    assert compiler.compose_budget_execution_parent(template, template) == template
    original = parse_policy(template)
    candidate = parse_policy(
        compiler.compose_budget_execution_parent(template, template, enabled=True)
    )
    assert (
        len(candidate.findall(".//llm-token-limit"))
        == len(original.findall(".//llm-token-limit"))
        == 2
    )
    for before, after in zip(
        original.findall(".//llm-token-limit"), candidate.findall(".//llm-token-limit"), strict=True
    ):
        assert after.attrib == before.attrib
    assert [ET.tostring(node) for node in candidate.findall(".//validate-azure-ad-token")] == [
        ET.tostring(node) for node in original.findall(".//validate-azure-ad-token")
    ]
    assert candidate.find(".//set-variable[@name='executionRequestAnalysis']") is not None
    enforcement = candidate.find(".//set-variable[@name='ledgerEnforced']")
    event = candidate.find("./outbound//log-to-eventhub")
    header = candidate.find("./inbound/set-header[@name='x-turnstile-budget-execution']")
    assert enforcement is not None and enforcement.get("value") == "@(false)"
    assert event is not None and event.text and "budget_execution" in event.text
    assert header is not None and header.get("exists-action") == "delete"
    with pytest.raises(PolicyCompilationError):
        compiler.compose_budget_execution_parent(
            template.replace('header-name="Authorization"', 'header-name="untrusted"'),
            template,
            enabled=True,
        )


def test_execution_composition_settles_image_responses() -> None:
    from turnstile_core.integrations.apim_policy_components import (
        _image_usage,
        serialize_policy,
        validate_parent_policy,
    )

    template = (ROOT / "infra/policies/foundry-finops-policy.xml").read_text()
    composed = compiler.compose_budget_execution_parent(template, template, enabled=True)
    root = parse_policy(composed)
    image, text = (root.find(
        f"./outbound/choose/otherwise/choose/{branch}/set-variable[@name='usagePayload']",
    ) for branch in ("when", "otherwise"))
    assert image is not None and image.get("value") == compiler.COMPLETE_IMAGE_USAGE
    assert text is not None and text.get("value") == compiler.COMPLETE_USAGE
    image.set("value", _image_usage().attrib["value"])
    validate_parent_policy(serialize_policy(root), composed)


def image_response(change: dict[str, int]) -> str:
    cached = change.get("cached")
    usage = {
        "input_tokens": 20, "output_tokens": 229, "total_tokens": 249 + change.get("total", 0),
        "input_tokens_details": {
            "text_tokens": 20 - change.get("input_image", 0),
            "image_tokens": change.get("input_image", 0),
            **({"cached_tokens": cached} if cached is not None else {}),
        },
        "output_tokens_details": {
            "text_tokens": change.get("output_text", 0),
            "image_tokens": 229 - change.get("output_text", 0),
        },
    }
    return json.dumps({"created": 1, "data": [{"b64_json": "A" * 2_000_000}], "usage": usage})


@pytest.mark.parametrize("change,complete", [
    ({}, True), ({"cached": 5}, True), ({"input_image": 3}, False),
    ({"output_text": 4}, False), ({"total": 1}, False),
])
def test_image_completion_usage_settles_only_exact_text_to_image_usage(
    compiled_expressions: tuple[Path, str], tmp_path: Path,
    change: dict[str, int], complete: bool,
) -> None:
    result = run_cases(compiled_expressions, tmp_path, [{
        "expression": expression_id(compiler.COMPLETE_IMAGE_USAGE), "body": "{}",
        "operation": "images-generations", "response": image_response(change), "variables": {},
    }])[0]
    assert result["usage_complete"] is complete
    if complete:
        cached = change.get("cached", 0)
        assert (result["input_tokens"], result["cached_tokens"], result["cache_write_tokens"],
                result["output_tokens"], result["tokens_consumed"]) == (
            20 - cached, cached, 0, 229, 249,
        )
    else:
        assert result["ingest_error"] == "usage_parse_failed"


@pytest.mark.parametrize("operation", ["responses", "responses-compact", "chat-completions"])
@pytest.mark.parametrize("reader", ["template", "fixed_program"])
@pytest.mark.parametrize("details,expected", [
    ({"cache_write_tokens": 2115, "cached_tokens": 0}, (3, 2115, 2115, 5, 2123)),
    ({"cache_write_tokens": 0, "cached_tokens": 2115}, (3, 2115, 0, 5, 2123)),
    ({"cache_write_tokens": 1115, "cached_tokens": 1000}, (3, 2115, 1115, 5, 2123)),
    ({}, (2118, 0, 0, 5, 2123)),
])
def test_responses_completion_preserves_cache_buckets(
    compiled_expressions: tuple[Path, str], tmp_path: Path,
    operation: str, reader: str, details: dict[str, int], expected: tuple[int, int, int, int, int],
) -> None:
    chat = operation == "chat-completions"
    response = json.dumps({"status": "completed", "usage": {
        "prompt_tokens" if chat else "input_tokens": 2118,
        "prompt_tokens_details" if chat else "input_tokens_details": details,
        "completion_tokens" if chat else "output_tokens": 5, "total_tokens": 2123,
    }})
    model_id = UUID(int=4)
    projection = BudgetPriceProjection.create(model_id, ModelPrice(
        input_price_per_million=10, cached_price_per_million=1,
        cache_write_price_per_million=20, output_price_per_million=30,
    ), NOW)
    receipt = LedgerAdmissionReceipt(
        identity=identity(model_id=str(model_id)), epoch=EPOCH, reserved_tokens=3000,
        budget_mode="usd", reserved_usd=Decimal("1"), price_snapshot=projection,
    )
    expression = compiler.COMPLETE_USAGE if reader == "fixed_program" else text_usage_expression()
    result = run_cases(compiled_expressions, tmp_path, [{
        "expression": expression_id(expression), "body": "{}",
        "operation": operation, "response": response,
        "variables": {
            "isResponsesOperation": not chat,
            "executionDispatch": {"receipts": [receipt.model_dump(mode="json")]},
            "executionPlan": {"model_id": str(model_id)},
        },
    }])[0]
    assert result["estimated"] is False
    assert tuple(result[field] for field in (
        "input_tokens", "cached_tokens", "cache_write_tokens", "output_tokens",
    )) == expected[:4]
    assert result["input_tokens"] + result["cached_tokens"] + result["output_tokens"] == 2123
    if reader == "fixed_program":
        assert result["usage_complete"] is True and result["tokens_consumed"] == expected[4]
        expected_usd = (Decimal(expected[0]) * Decimal("10")
                        + Decimal(expected[1] - expected[2]) * Decimal("1")
                        + Decimal(expected[2]) * Decimal("20")
                        + Decimal(expected[3]) * Decimal("30")) / Decimal(1_000_000)
        assert Decimal(result["usd_cost"]) == expected_usd
        assert result["budget_price_projection"] == projection.model_dump(mode="json")


@pytest.mark.parametrize("details", [
    {"cached_tokens": 2115, "cache_write_tokens": 2115},
    {"cached_tokens": 0, "cache_write_tokens": 2119},
    {"cached_tokens": 0, "cache_write_tokens": -1},
    {"cached_tokens": 0, "cache_write_tokens": "2115"},
    {"cached_tokens": 0, "cache_write_tokens": None},
])
def test_responses_completion_rejects_inconsistent_cache_buckets(
    compiled_expressions: tuple[Path, str], tmp_path: Path, details: dict[str, Any],
) -> None:
    result = run_cases(compiled_expressions, tmp_path, [{
        "expression": expression_id(compiler.COMPLETE_USAGE), "body": "{}",
        "operation": "responses", "response": json.dumps({"status": "completed", "usage": {
            "input_tokens": 2118, "input_tokens_details": details,
            "output_tokens": 5, "total_tokens": 2123,
        }}), "variables": {},
    }])[0]
    assert result["usage_complete"] is False and result["estimated"] is True
    assert result["input_tokens"] is None and result["cached_tokens"] is None


@pytest.mark.parametrize("scope_type", ["person", "application"])
def test_responses_cache_usage_settles_original_price_once(
    compiled_expressions: tuple[Path, str], tmp_path: Path, scope_type: str,
) -> None:
    scope = LedgerScope.model_validate({
        "scope_type": scope_type,
        "scope_id": "unit-cache-budget" if scope_type == "person" else str(UUID(int=8)),
        "period_start": identity().scope.period_start,
    })
    current = summary(
        limit=0, scope=scope, budget_mode="usd", usd_limit=Decimal("5"),
        confirmed_usd=Decimal("0.004196000"),
    )
    model_id = UUID(int=4)
    projection = BudgetPriceProjection.create(model_id, ModelPrice(
        input_price_per_million=1.25, cached_price_per_million=0.125,
        cache_write_price_per_million=0.125, output_price_per_million=10,
    ), NOW)
    expected = (Decimal(3) * Decimal("1.25") + Decimal(2115) * Decimal("0.125")
                + Decimal(5) * Decimal("10")) / Decimal(1_000_000)
    assert expected == Decimal("0.000318125")

    for streamed in (False, True):
        request = identity(f"cache-{scope_type}-{streamed}", scope=scope, model_id=str(model_id))
        current, attempt = reserve_ledger(
            current, request, 3000, current.updated_at,
            reserved_usd=Decimal("0.01"), price_snapshot=projection,
        )
        receipt = LedgerAdmissionReceipt(
            identity=request, epoch=EPOCH, reserved_tokens=3000, budget_mode="usd",
            reserved_usd=Decimal("0.01"), price_snapshot=projection,
        )
        native = {"input_tokens": 2118, "output_tokens": 5, "total_tokens": 2123,
                  "input_tokens_details": {
                      "cached_tokens": 2115 if streamed else 0,
                      "cache_write_tokens": 0 if streamed else 2115,
                  }}
        response = json.dumps({"status": "completed", "usage": native})
        if streamed:
            response = "event: response.completed\ndata: " + json.dumps({
                "type": "response.completed", "response": {"status": "completed", "usage": native},
            }) + "\n\n"
        variables = {
            "executionDispatch": {"receipts": [receipt.model_dump(mode="json")]},
            "executionPlan": {"model_id": str(model_id)},
        }
        usage = run_cases(compiled_expressions, tmp_path, [{
            "expression": expression_id(compiler.COMPLETE_USAGE), "body": "{}",
            "operation": "responses", "response": response, "variables": variables,
        }])[0]
        if streamed:
            assert usage["usage_complete"] is False
        else:
            assert usage["usage_complete"] is True
            assert Decimal(usage["usd_cost"]) == expected
            completed = run_cases(compiled_expressions, tmp_path, [{
                "expression": expression_id(compiler.COMPLETION), "body": "{}",
                "operation": "responses", "variables": {
                    "usagePayload": usage, "executionReceipt": receipt.model_dump(mode="json"),
                    "executionSummaryRead": stored_response(current.model_dump(mode="json")),
                    "executionAttemptRead": stored_response(attempt.model_dump(mode="json")),
                },
            }])[0]
            assert completed["error"] == "" and completed["already_settled"] is False
            current = LedgerSummary.model_validate(completed["summary"])
            attempt = LedgerAttempt.model_validate(completed["attempt"])
            assert attempt.actual_usd == expected
            assert attempt.completion_evidence is not None

        observed = responses_observer_event(receipt, native, streamed)
        assert observed["usage_complete"] is True
        assert (observed["input_tokens"], observed["cached_tokens"], observed["output_tokens"]) == (
            3, 2115, 5,
        )
        assert observed["cache_write_tokens"] == (0 if streamed else 2115)
        formal = LedgerCharge(
            identity=request, epoch=EPOCH, revision=1, evidence_rank=3,
            evidence_key="observer:" + observed["id"], total_tokens=2123,
            budget_mode="usd", actual_usd=expected, price_snapshot=projection,
        )
        previous = current
        current, attempt = settle_ledger(current, attempt, formal, current.updated_at)
        if not streamed:
            assert current is previous
        duplicate, duplicate_attempt = settle_ledger(current, attempt, formal, current.updated_at)
        assert duplicate is current and duplicate_attempt is attempt
        assert attempt.actual_usd == expected and attempt.actual_tokens == 2123
        assert current.active_reserved_usd == 0
        with pytest.raises(LedgerProtocolConflict, match="conflicting amount"):
            settle_ledger(current, attempt, formal.model_copy(update={
                "actual_usd": expected + Decimal("0.00000000000001"),
            }), current.updated_at)
        with pytest.raises(LedgerProtocolConflict, match="admitted price snapshot"):
            settle_ledger(current, attempt, formal.model_copy(update={
                "price_snapshot": projection.model_copy(update={"price_sha256": "f" * 64}),
            }), current.updated_at)

    assert current.confirmed_usd == Decimal("0.004832250")
    assert current.confirmed_usd - Decimal("0.004196000") == Decimal("0.000636250")


@pytest.mark.parametrize("case_name,cache_read,cache_write", [
    ("json_write", 0, 2115), ("json_read", 2115, 0), ("json_uncached", 0, 0),
    ("sse_write", 0, 2115), ("sse_read", 2115, 0), ("sse_uncached", 0, 0),
    ("old_json", 0, 2115),
])
def test_responses_formal_tasks_apply_once_without_hiding_conflicts(
    compiled_expressions: tuple[Path, str], tmp_path: Path,
    pricing_postgres: tuple[str, Event], case_name: str, cache_read: int, cache_write: int,
) -> None:
    from unittest.mock import Mock
    from uuid import uuid4

    from turnstile_core.domain.gateway_targets import gateway_deployment_id_for
    from turnstile_core.ingestion.processor import CoefficientResolver, UsageProcessor
    from turnstile_core.persistence.repository import PostgreSqlOpsDbProxy
    from turnstile_core.services.budget_settlement import BudgetSettlementService

    scope = identity().scope.model_copy(update={"scope_id": "cache-" + uuid4().hex})
    request = identity("formal-" + uuid4().hex, scope=scope, model_id=str(UUID(int=4)))
    projection = BudgetPriceProjection.create(UUID(int=4), ModelPrice(
        input_price_per_million=1.25, cached_price_per_million=0.125,
        cache_write_price_per_million=0.125, output_price_per_million=10,
    ), NOW)
    current, attempt = reserve_ledger(
        summary(limit=0, scope=scope, budget_mode="usd", usd_limit=Decimal("5")),
        request, 3000, NOW, reserved_usd=Decimal("0.01"), price_snapshot=projection,
    )
    receipt = LedgerAdmissionReceipt(
        identity=request, epoch=EPOCH, reserved_tokens=3000, budget_mode="usd",
        reserved_usd=Decimal("0.01"), price_snapshot=projection,
    )
    streamed = case_name.startswith("sse")
    native = {"input_tokens": 2118, "output_tokens": 5, "total_tokens": 2123,
              "input_tokens_details": {
                  "cached_tokens": cache_read, "cache_write_tokens": cache_write,
              }}
    if not streamed:
        usage = run_cases(compiled_expressions, tmp_path, [{
            "expression": expression_id(compiler.COMPLETE_USAGE), "body": "{}",
            "operation": "responses",
            "response": json.dumps({"status": "completed", "usage": native}),
            "variables": {},
        }])[0]
        if case_name == "old_json":
            usage.update(input_tokens=2118, cached_tokens=0, cache_write_tokens=0)
        current, attempt = complete_ledger(current, attempt, receipt, completion(
            2123, input_tokens=usage["input_tokens"], cached_tokens=usage["cached_tokens"],
            cache_write_tokens=usage["cache_write_tokens"], output_tokens=usage["output_tokens"],
        ), NOW)
    before = current
    observed = responses_observer_event(receipt, native, streamed)
    expected = (Decimal(2118 - cache_read - cache_write) * Decimal("1.25")
                + Decimal(cache_read + cache_write) * Decimal("0.125")
                + Decimal(5) * Decimal("10")) / Decimal(1_000_000)
    info, _waiting = pricing_postgres
    repository = PostgreSqlOpsDbProxy(info)
    try:
        with repository._connection() as connection:
            connection.execute(
                "INSERT INTO gateway_profile(id,name,implementation) VALUES(%s,%s,'apim') "
                "ON CONFLICT DO NOTHING", (request.gateway_profile_id, "Unit cache accounting"),
            )
            connection.execute(
                """INSERT INTO apim_target_metadata (
                   gateway_profile_id, arm_resource_id, tenant_id, subscription_id, resource_group,
                   service_name, api_id, api_path, service_tier, tier_family, service_location,
                   ownership_mode
                   ) VALUES (%s,%s,%s,%s,'unit','unit-service','unit','unit','Developer',
                             'classic','unit','turnstile_managed') ON CONFLICT DO NOTHING""",
                (
                    request.gateway_profile_id,
                    "/subscriptions/" + str(EPOCH) + "/resourceGroups/unit/"
                    "providers/Microsoft.ApiManagement/service/unit-service", EPOCH, EPOCH,
                ),
            )
            connection.execute(
                """INSERT INTO gateway_deployment (
                   id,apim_target_id,native_gateway_id,kind,display_name,hosting_mode,lifecycle_ownership
                   ) VALUES (%s,%s,'managed','managed','Unit','azure_managed','turnstile_iac')
                   ON CONFLICT DO NOTHING""",
                (
                    gateway_deployment_id_for(request.gateway_profile_id, "managed"),
                    request.gateway_profile_id,
                ),
            )
            connection.execute(
                """INSERT INTO budget_execution_scope (
                   scope_type,scope_id,period_start,epoch,state,admitted_after,legacy_fence_verified_at
                   ) VALUES ('person',%s,%s,%s,'active',%s,%s)""",
                (scope.scope_id, scope.period_start, EPOCH, NOW, NOW),
            )
        processor = UsageProcessor(repository, CoefficientResolver({}), execution_enabled=True)
        assert processor.process(observed) is True
        with repository._connection() as connection:
            queued = connection.execute(
                "SELECT * FROM budget_settlement_task WHERE scope_id=%s", (scope.scope_id,),
            ).fetchone()
        assert queued is not None
        assert queued["actual_usd"] == expected
        assert queued["price_snapshot"] == projection.model_dump(mode="json")
        assert (
            queued["evidence_rank"], queued["revision"], queued["applied_revision"],
        ) == (3, 1, 0)

        def apply(charge: LedgerCharge) -> tuple[LedgerSummary, LedgerAttempt]:
            nonlocal current, attempt
            current, attempt = settle_ledger(current, attempt, charge, datetime.now(UTC))
            return current, attempt

        ledger = Mock()
        ledger.settle.side_effect = apply
        service = BudgetSettlementService(repository, ledger)
        assert service.drain(observed["id"], limit=1) == int(case_name != "old_json")
        with repository._connection() as connection:
            applied = connection.execute(
                "SELECT * FROM budget_settlement_task WHERE id=%s", (queued["id"],),
            ).fetchone()
        assert applied is not None and applied["attempts"] == 1
        if case_name == "old_json":
            assert current is before and current.confirmed_usd == Decimal("0.002697500")
            assert applied["applied_revision"] == 0 and applied["applied_at"] is None
            assert applied["last_error"] == "LedgerProtocolConflict"
        else:
            assert applied["applied_revision"] == 1 and applied["applied_at"] is not None
            assert applied["last_error"] is None
            assert current.confirmed_usd == expected and current.active_reserved_usd == 0
            assert processor.process(observed) is True
            assert service.drain(observed["id"], limit=1) == 0
            with repository._connection() as connection:
                repeated = connection.execute(
                    "SELECT revision,applied_revision,attempts FROM budget_settlement_task "
                    "WHERE id=%s",
                    (queued["id"],),
                ).fetchone()
            assert repeated is not None
            assert (
                repeated["revision"], repeated["applied_revision"], repeated["attempts"],
            ) == (1, 1, 1)
            duplicate, duplicate_attempt = settle_ledger(
                current, attempt, ledger.settle.call_args.args[0], datetime.now(UTC),
            )
            assert duplicate is current and duplicate_attempt is attempt
            assert current.confirmed_usd == expected
    finally:
        repository.close()


def test_image_response_settles_its_ledger_reservation(
    compiled_expressions: tuple[Path, str], tmp_path: Path,
) -> None:
    initial = summary()
    reserved, attempt = reserve_ledger(initial, identity(), 500, NOW)
    receipt = LedgerAdmissionReceipt(identity=identity(), epoch=EPOCH, reserved_tokens=500)
    expected, expected_attempt = complete_ledger(reserved, attempt, receipt, completion(249), NOW)
    result = run_cases(compiled_expressions, tmp_path, [{
        "expression": expression_id(compiler.COMPLETION), "body": "{}",
        "operation": "images-generations", "response": image_response({}),
        "variables": {
            "executionSummaryRead": stored_response(reserved.model_dump(mode="json")),
            "executionAttemptRead": stored_response(attempt.model_dump(mode="json")),
            "executionReceipt": receipt.model_dump(mode="json"),
        },
        "steps": [{"variable": "usagePayload",
                   "expression": expression_id(compiler.COMPLETE_IMAGE_USAGE)}],
    }])[0]
    assert result["error"] == "" and result["already_settled"] is False
    assert result["attempt"]["actual_tokens"] == expected_attempt.actual_tokens == 249
    for field in ("confirmed_tokens", "active_reserved_tokens", "upper_bound_tokens"):
        assert result["summary"][field] == getattr(expected, field)


@pytest.mark.parametrize(
    "defect",
    [
        None,
        "not_fenced",
        "active",
        "upper",
        "wrong_balance",
        "stale",
        "duplicate",
        "wrong_epoch",
    ],
)
def test_cutover_requires_fresh_drained_unchanged_balances(defect: str | None) -> None:
    state = summary(confirmed_tokens=400)
    scope = {
        "summary": state.model_dump(mode="json"),
        "legacy_active_reservations": int(defect == "active"),
        "legacy_upper_bound_rows": int(defect == "upper"),
        "legacy_confirmed_tokens": 401 if defect == "wrong_balance" else 400,
        "legacy_snapshot_sha256": "a" * 64,
        "observed_at": NOW,
    }
    readback = CutoverReadback.model_validate(
        {
            "observed_at": NOW - timedelta(seconds=31) if defect == "stale" else NOW,
            "old_admission_fenced": defect != "not_fenced",
            "old_inflight_drained": True,
            "all_gateway_revisions_verified": True,
            "compatible_readers_verified": True,
            "scopes": [scope, scope] if defect == "duplicate" else [scope],
        }
    )
    if defect is None:
        assert readback.summaries(EPOCH, NOW) == [state]
    else:
        with pytest.raises(ValueError):
            readback.summaries(
                identity().gateway_profile_id if defect == "wrong_epoch" else EPOCH, NOW
            )


def test_offline_candidate_uses_public_template_without_enabling_it() -> None:
    template = (ROOT / "infra/policies/foundry-finops-policy.xml").read_text()
    rendered = parse_policy(render_candidate(template))
    assert rendered.find(".//set-variable[@name='executionRequestAnalysis']") is not None
    assert rendered.find(".//set-variable[@name='budgetExecutionFence']") is None


def test_dispatch_lease_uses_fresh_admission_timestamp_after_slow_request_upload(
    compiled_expressions: tuple[Path, str],
    tmp_path: Path,
) -> None:
    from turnstile_core.domain.ledger import LedgerDispatch

    admission = compiler._admission()
    dispatch_node = admission.find(".//set-variable[@name='executionDispatch']")
    etag_node = admission.find(".//set-variable[@name='executionDispatchEtag']")
    assert dispatch_node is not None and etag_node is not None
    case = planned_case({"messages": [{"role": "user", "content": "unit"}], "max_tokens": 32})
    case["variables"]["requestStarted"] = (
        datetime.now(UTC) - timedelta(seconds=900)
    ).isoformat()
    case["variables"]["callerRequestId"] = "caller-slow-upload"
    case["steps"].append({"expression": expression_id(compiler.PLAN), "variable": "executionPlan"})
    case["expression"] = expression_id(dispatch_node.attrib["value"])
    dispatch_raw = run_cases(compiled_expressions, tmp_path, [case])[0]
    validated = LedgerDispatch.model_validate(dispatch_raw)
    assert validated.expires_at - validated.receipts[0].identity.admitted_at == timedelta(
        seconds=45
    )
    etag_case = {
        "body": "{}",
        "expression": expression_id(etag_node.attrib["value"]),
        "variables": {
            "executionDispatchInitial": dispatch_raw,
            "executionDispatchRead": stored_response(dispatch_raw, etag='W/"fresh-dispatch"'),
        },
    }
    assert run_cases(compiled_expressions, tmp_path, [etag_case])[0] == 'W/"fresh-dispatch"'


def test_multimodal_reservation_bounds_base64_and_url_without_byte_inflation(
    compiled_expressions: tuple[Path, str],
    tmp_path: Path,
) -> None:
    uncompressed_data_url = "data:image/png;base64," + ("A" * 1_049_696)
    compressed_data_url = "data:image/png;base64," + ("B" * 1_988)
    remote_url = "https://cdn.example/image.png"

    def make_chat_body(url: str) -> dict[str, Any]:
        return {
            "model": "unit-model",
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "Describe this image."},
                        {"type": "image_url", "image_url": {"url": url}},
                    ],
                }
            ],
        }

    cases = []
    for url in (uncompressed_data_url, compressed_data_url, remote_url):
        case = planned_case(make_chat_body(url), operation="chat-completions", legacy=True)
        Fence = json.loads(case["variables"]["budgetExecutionFence"])
        Fence["model_contracts"]["unit-model"]["output_field"] = "max_tokens"
        case["variables"]["budgetExecutionFence"] = json.dumps(Fence)
        cases.append(case)

    for url in (uncompressed_data_url, compressed_data_url, remote_url):
        case = planned_case(make_chat_body(url), operation="chat-completions", legacy=False)
        Fence = json.loads(case["variables"]["budgetExecutionFence"])
        Fence["model_contracts"]["unit-model"]["multimodal_item_ceiling"] = 1700
        case["variables"]["budgetExecutionFence"] = json.dumps(Fence)
        cases.append(case)

    results = run_cases(compiled_expressions, tmp_path, cases)
    legacy_uncompressed, legacy_compressed, legacy_url = results[:3]
    verified_uncompressed, verified_compressed, verified_url = results[3:]

    # 1. Both uncompressed (~1.05MB) and compressed (~2KB) inline Base64 images produce
    # identical non-media byte estimates and identical total reservations (~8,357 tokens),
    # well within the 862,562 available balance from incident ecce1223-4255-458e-b21d-ec6d5154ec7e.
    assert legacy_uncompressed["error"] == ""
    assert legacy_compressed["error"] == ""
    assert legacy_uncompressed["body_bytes_estimate"] > 1_000_000
    assert legacy_compressed["body_bytes_estimate"] < 3_000
    assert (
        legacy_uncompressed["non_media_body_bytes_estimate"]
        == legacy_compressed["non_media_body_bytes_estimate"]
    )
    assert legacy_uncompressed["media_reserve_tokens"] == 4096
    assert (
        legacy_uncompressed["receipts"][0]["reserved_tokens"]
        == legacy_compressed["receipts"][0]["reserved_tokens"]
    )
    assert legacy_uncompressed["receipts"][0]["reserved_tokens"] < 10_000
    assert legacy_uncompressed["inline_media_count"] == 1
    assert legacy_uncompressed["remote_media_count"] == 0
    assert legacy_uncompressed["media_sources"] == ["data_url"]

    # 2. Switching to a short URL still reserves media_reserve_tokens (4,096) and cannot
    # bypass multimodal reservation with a 29-byte URL string.
    assert legacy_url["error"] == ""
    assert legacy_url["inline_media_count"] == 0
    assert legacy_url["remote_media_count"] == 1
    assert legacy_url["media_sources"] == ["url"]
    assert legacy_url["media_reserve_tokens"] == 4096
    assert (
        legacy_url["receipts"][0]["reserved_tokens"]
        == legacy_uncompressed["receipts"][0]["reserved_tokens"]
    )

    # 3. Verified context_input_ceiling_v1 with multimodal_item_ceiling = 1700 bounds all three
    # to non_media_body_bytes_estimate + 1700 + 4096 with verified_upper_bound assurance.
    for verified in (verified_uncompressed, verified_compressed, verified_url):
        assert verified["error"] == ""
        assert verified["count_assurance"] == "verified_upper_bound"
        assert verified["media_reserve_tokens"] == 1700
        assert (
            verified["receipts"][0]["reserved_tokens"]
            == verified["non_media_body_bytes_estimate"] + 1700 + 4096
        )


def test_hard_budget_rejects_legacy_estimate_and_denial_includes_media_diagnostics(
    compiled_expressions: tuple[Path, str],
    tmp_path: Path,
) -> None:
    from turnstile_core.domain.ledger import LedgerAdmissionDenied

    # 1. Python LedgerSummary with require_verified_bound=True rejects estimate assurance
    hard_summary = summary().model_copy(update={"require_verified_bound": True})
    with pytest.raises(LedgerAdmissionDenied) as exc_info:
        reserve_ledger(hard_summary, identity(), 500, NOW, count_assurance="estimate")
    assert exc_info.value.code == "budget_count_bound_unavailable"

    # 2. C# RESERVATION with require_verified_bound=True rejects estimate assurance
    receipt = LedgerAdmissionReceipt(identity=identity(), epoch=EPOCH, reserved_tokens=8357)
    res_case = {
        "body": "{}",
        "expression": expression_id(compiler.RESERVATION),
        "variables": {
            "executionSummaryRead": stored_response(
                {**hard_summary.model_dump(mode="json"), "require_verified_bound": True}
            ),
            "executionReceipt": receipt.model_dump(mode="json"),
            "executionPlan": {"count_assurance": "estimate"},
        },
    }
    res_result = run_cases(compiled_expressions, tmp_path, [res_case])[0]
    assert res_result["error"] == "budget_count_bound_unavailable"

    # 3. C# executionDecision on denial includes reservation breakdown without leaking base64 data
    secret_payload = "SECRET_IMAGE_PAYLOAD_" + ("Z" * 512)
    chat_body = {
        "messages": [
            {
                "role": "user",
                "content": [
                    {
                        "type": "image_url",
                        "image_url": {"url": "data:image/png;base64," + secret_payload},
                    }
                ],
            }
        ],
        "max_tokens": 2048,
    }
    plan_case = planned_case(chat_body, operation="chat-completions", legacy=True)
    fence = json.loads(plan_case["variables"]["budgetExecutionFence"])
    fence["model_contracts"]["unit-model"]["output_field"] = "max_tokens"
    plan_case["variables"]["budgetExecutionFence"] = json.dumps(fence)
    plan_result = run_cases(compiled_expressions, tmp_path, [plan_case])[0]

    decision_node = compiler._admission().find(".//set-variable[@name='executionDecision']")
    assert decision_node is not None
    tight_summary = summary(
        token_limit=1_000_000, confirmed_tokens=995_000, upper_bound_tokens=0
    )
    decision_case = {
        "body": json.dumps(chat_body),
        "operation": "chat-completions",
        "expression": expression_id(decision_node.attrib["value"]),
        "variables": {
            "executionError": "budget_request_bound_exceeds_balance",
            "executionPlan": plan_result,
            "executionReceipt": plan_result["receipts"][0],
            "executionReservation": {"snapshot": tight_summary.model_dump(mode="json")},
        },
    }
    decision = run_cases(compiled_expressions, tmp_path, [decision_case])[0]
    assert decision["code"] == "budget_request_bound_exceeds_balance"
    assert decision["count_assurance"] == "estimate"
    assert decision["inline_media_count"] == 1
    assert decision["inline_media_bytes"] == len("data:image/png;base64," + secret_payload)
    assert decision["media_sources"] == ["data_url"]
    assert decision["media_reserve_tokens"] == 4096
    assert decision["output_reserve_tokens"] == 2048
    assert (
        decision["request_bound"]
        == decision["input_reserve_tokens"] + decision["output_reserve_tokens"]
    )
    assert secret_payload not in json.dumps(decision)
    assert secret_payload not in json.dumps(plan_result)

