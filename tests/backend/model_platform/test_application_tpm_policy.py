
import xml.etree.ElementTree as ET

import pytest

from tests.support.paths import REPOSITORY_ROOT
from turnstile_core.integrations.apim_application_tpm import (
    TPM_EXPRESSION,
    compose_application_tpm_policy,
)
from turnstile_core.integrations.apim_control_plane_contract import PolicyCompilationError
from turnstile_core.integrations.apim_policy_components import (
    parse_policy,
    serialize_policy,
    validate_parent_policy,
)


def _legacy_policy() -> str:
    source = (REPOSITORY_ROOT / "infra/policies/foundry-finops-policy.xml").read_text()
    root = parse_policy(source)
    for node in root.iter("llm-token-limit"):
        if "finops:subscription:" in node.get("counter-key", ""):
            node.set("tokens-per-minute", TPM_EXPRESSION)
    for node in root.iter("rate-limit-by-key"):
        if "finops:images:subscription:" in node.get("counter-key", ""):
            node.set("calls", TPM_EXPRESSION)
    consumer = root.find(".//set-variable[@name='consumerId']")
    assert consumer is not None
    parent = next(node for node in root.iter() if consumer in list(node))
    parent.insert(list(parent).index(consumer) + 1, ET.Element("set-variable", {
        "name": "effectiveApplicationTpm",
        "value": """@{
          var fallback = (long)__TOKENS_PER_MINUTE__;
          var state = context.Variables.GetValueOrDefault<JObject>("applicationLedgerState", null);
          var mapping = context.Variables.GetValueOrDefault<JObject>("applicationMapState", null);
          var mapped = mapping != null && (string)mapping["status"] == "ok";
          var configured = state != null && ((bool?)state["available"] ?? false);
          var requested = configured ? ((long?)state["tokensPerMinute"] ?? fallback) : fallback;
          return (int)(mapped && configured && requested > 0 && requested <= int.MaxValue
            ? requested : fallback);
        }""",
    }))
    return serialize_policy(root)


def test_application_tpm_is_used_by_text_and_image_branches() -> None:
    source = (REPOSITORY_ROOT / "infra/policies/foundry-finops-policy.xml").read_text()
    root = parse_policy(source)
    value = root.find(".//set-variable[@name='applicationTokensPerMinute']")
    assert value is not None
    expression = value.attrib["value"]
    assert 'row["TokensPerMinute"]' in expression
    assert 'GetValueOrDefault<IResponse>("applicationRateLimitRead", null)' in expression
    assert 'applicationAdmission' not in expression
    assert 'modelStatus' not in expression
    assert "configuredRate.Type == JTokenType.Integer" in expression
    assert "int.TryParse" in expression
    assert "applicationLedgerState" not in expression
    assert "__TOKENS_PER_MINUTE__" not in expression
    primary_rate = '@((int)(long)context.Variables["applicationTokensPerMinute"])'
    subscription = [node for node in root.iter("llm-token-limit")
                    if "finops:subscription:" in node.attrib["counter-key"]]
    assert subscription[0].attrib["tokens-per-minute"] == primary_rate
    images = [node for node in root.iter("rate-limit-by-key")
              if "finops:images:subscription:" in node.attrib["counter-key"]]
    assert images[0].attrib["calls"] == primary_rate
    assert source.index('name="applicationTokensPerMinute"') < source.index(
        'name="consumerId"'
    )
    assert root.find(".//set-variable[@name='effectiveApplicationTpm']") is None
    assert compose_application_tpm_policy(source) == source


@pytest.mark.parametrize("change", ["missing", "duplicate", "identity", "skip"])
def test_current_application_tpm_rejects_subscription_control_changes(change: str) -> None:
    from copy import deepcopy

    source = (REPOSITORY_ROOT / "infra/policies/foundry-finops-policy.xml").read_text()
    root = parse_policy(source)
    consumer = root.find(".//set-variable[@name='consumerId']")
    assert consumer is not None
    branch = next(node for node in root.iter() if consumer in list(node))
    if change == "missing":
        branch.remove(consumer)
    elif change == "duplicate":
        branch.insert(0, deepcopy(consumer))
    elif change == "identity":
        consumer.set("value", "@(context.RequestId.ToString())")
    else:
        branch.set("condition", "@(false)")
    with pytest.raises(PolicyCompilationError):
        validate_parent_policy(serialize_policy(root), source)


def test_legacy_policy_upgrade_preserves_other_policy_components() -> None:
    source = _legacy_policy()
    import re
    legacy = re.sub(r'\n        <set-variable name="effectiveApplicationTpm".*?/>', '', source,
                    flags=re.DOTALL)
    legacy = legacy.replace(
        '@((int)context.Variables[&quot;effectiveApplicationTpm&quot;])', '__TOKENS_PER_MINUTE__',
    )
    upgraded = compose_application_tpm_policy(legacy)
    assert upgraded == source
    assert compose_application_tpm_policy(upgraded) == upgraded
    assert validate_parent_policy(legacy, source)
    before, after = parse_policy(legacy), parse_policy(upgraded)
    for section in ["backend", "outbound", "on-error"]:
        import xml.etree.ElementTree as ET
        left, right = before.find(section), after.find(section)
        assert left is not None and right is not None
        assert ET.tostring(left) == ET.tostring(right)
    with pytest.raises(PolicyCompilationError):
        compose_application_tpm_policy(legacy.replace("finops:subscription:", "unexpected:"))


def test_upgrade_normalizes_only_ledger_origin_trailing_slash() -> None:
    source = (REPOSITORY_ROOT / "infra/policies/foundry-finops-policy.xml").read_text()
    source = source.replace("__LEDGER_TABLE_ENDPOINT__", "https://ledger.table.core.windows.net/")
    assert "https://ledger.table.core.windows.net//" in source
    upgraded = compose_application_tpm_policy(source)
    assert "https://ledger.table.core.windows.net//" not in upgraded
    assert "https://ledger.table.core.windows.net/TurnstileLedger" in upgraded.replace(
        "__LEDGER_TABLE_NAME__", "TurnstileLedger"
    )
    assert compose_application_tpm_policy(upgraded) == upgraded


def test_early_candidate_upgrade_separates_model_admission_from_tpm() -> None:
    source = _legacy_policy()
    previous = source.replace(
        'var mapping = context.Variables.GetValueOrDefault&lt;JObject&gt;('
        '&quot;applicationMapState&quot;, null);\n'
        '          var mapped = mapping != null &amp;&amp; '
        '(string)mapping[&quot;status&quot;] == &quot;ok&quot;;',
        'var admission = context.Variables.GetValueOrDefault&lt;string&gt;('
        '&quot;applicationAdmission&quot;, &quot;&quot;);',
    ).replace('mapped &amp;&amp; configured', 'admission == &quot;ok&quot; &amp;&amp; configured')
    assert previous != source
    assert compose_application_tpm_policy(previous) == source
    assert validate_parent_policy(previous, source)
    assert compose_application_tpm_policy(source) == source
    custom = previous.replace('admission == &quot;ok&quot; &amp;&amp; configured', 'configured')
    with pytest.raises(PolicyCompilationError):
        validate_parent_policy(custom, source)
