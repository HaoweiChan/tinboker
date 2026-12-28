"""``claude:<model>`` roles run through the Claude Code CLI, and must fail loudly."""

import json
from types import SimpleNamespace

import pytest
from shared.tickers import TickerInfo
from src.podcast.content_builder import llm
from src.podcast.content_builder.nodes import ticker_extractor

MESSAGES = [{"role": "system", "content": "rules"}, {"role": "user", "content": "transcript"}]


@pytest.fixture
def cli(monkeypatch):
    """Route ``writer`` at the CLI and replay queued replies instead of spawning it."""
    monkeypatch.setattr(llm, "_LLM_OVERRIDES", {})
    monkeypatch.setenv("WRITER_MODEL", "claude:claude-haiku-5-5")
    monkeypatch.setattr(llm.time, "sleep", lambda _: None)
    state = SimpleNamespace(replies=[], calls=[])

    def run(command, **kwargs):
        state.calls.append((command, kwargs))
        reply = state.replies.pop(0)
        stdout = reply if isinstance(reply, str) else json.dumps(reply)
        return SimpleNamespace(stdout=stdout, stderr="boom", returncode=1)

    monkeypatch.setattr(llm.subprocess, "run", run)
    return state


def test_prompt_goes_through_stdin_and_never_bills_an_api_key(cli, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "must-not-leak")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "subscription")
    cli.replies = [{"result": '{"ok": true}', "modelUsage": {"claude-haiku-5-5": {}}}]
    calls = []

    with llm.generation_context(None, calls):
        assert llm.invoke_json("writer", MESSAGES) == {"ok": True}

    command, kwargs = cli.calls[0]
    assert command[command.index("--model") + 1] == "claude-haiku-5-5"
    assert command[command.index("--effort") + 1] == "medium"
    assert command[command.index("--system-prompt") + 1] == "rules"
    assert kwargs["input"] == "transcript"
    assert "ANTHROPIC_API_KEY" not in kwargs["env"]
    assert kwargs["env"]["CLAUDE_CODE_OAUTH_TOKEN"] == "subscription"
    assert (calls[0]["provider"], calls[0]["model"]) == ("claude", "claude-haiku-5-5")


@pytest.mark.parametrize("reply", [
    {"is_error": True, "result": "Failed to authenticate: OAuth session expired"},
    {"result": ""},
    "not json at all",
])
def test_cli_failure_raises_once_instead_of_retrying(cli, reply):
    cli.replies = [reply]
    with pytest.raises(RuntimeError, match="claude CLI"):
        llm.invoke_json("writer", MESSAGES)
    assert len(cli.calls) == 1


def test_draft_that_forbids_the_provider_never_spawns_the_cli(cli):
    with llm.generation_context(["local"], []), pytest.raises(llm.ProviderNotAllowed):
        llm.invoke_json("writer", MESSAGES)
    assert cli.calls == []


@pytest.mark.parametrize(("text", "expected"), [
    ('{"a": 1}', {"a": 1}),
    ('```json\n[{"a": 1}, {"a": 2}]\n```', [{"a": 1}, {"a": 2}]),
    ('Here you go:\n\n```json\n[{"a": 1}, {"a": 2}]\n```\n**Note** {x}', [{"a": 1}, {"a": 2}]),
    ('{"a": [1]}\n**Note** done', {"a": [1]}),
])
def test_json_survives_surrounding_prose(text, expected):
    assert llm._parse_json(text, allow_prose=True) == expected


def test_other_providers_retry_a_reply_with_more_than_one_json_value(monkeypatch):
    monkeypatch.setattr(llm, "_LLM_OVERRIDES", {})
    monkeypatch.setenv("EXTRACTOR_MODEL", "openrouter:some/model")
    monkeypatch.setattr(llm.time, "sleep", lambda _: None)
    replies = ['{}\n{"events": [1]}', '{"events": [1, 2]}']
    model = SimpleNamespace(invoke=lambda *_, **__: SimpleNamespace(content=replies.pop(0)))
    monkeypatch.setattr(llm, "get_model", lambda *_, **__: model)
    assert llm.invoke_json("extractor", MESSAGES) == {"events": [1, 2]}


@pytest.mark.parametrize("text", ["no json here", '[{"a": 1}, {"a"', ""])
def test_missing_or_truncated_json_is_still_an_error(text):
    with pytest.raises(json.JSONDecodeError):
        llm._parse_json(text, allow_prose=True)


def test_insight_filed_under_another_company_is_dropped(monkeypatch):
    names = {"2303": "聯電", "3711": "日月光投控", "ASML": "艾司摩爾"}
    monkeypatch.setattr("shared.tickers.prime_tickers", lambda symbols: None)
    monkeypatch.setattr("shared.tickers.lookup_ticker", lambda code: TickerInfo(
        code, names[code], names[code], "TW" if code.isdigit() else "US", "", "company",
    ) if code in names else None)
    rows = [
        {"ticker": "2303", "company_name": "日月光"},
        {"ticker": "3711", "company_name": "日月光"},
        {"ticker": "ASML", "company_name": "艾司摩爾"},
        {"ticker": "9999", "company_name": "未收錄公司"},
        {"ticker": "2303"},
    ]
    result = ticker_extractor.postprocess({"ticker_insights": rows}, {})
    assert result["ticker_insights"]["ticker_insights"] == [
        {"ticker": "3711"}, {"ticker": "ASML"}, {"ticker": "9999"}, {"ticker": "2303"},
    ]


def test_mishearing_hints_reach_only_the_prompts_that_name_companies():
    assert "台燿" in llm.load_prompt("ticker_extractor")["system"]
    assert "台燿" not in llm.load_prompt("sector_verifier")["system"]
    assert "台燿" not in llm.load_prompt("name_normalizer")["system"]


def test_quarterly_growth_hint_preserves_ordinary_language():
    text = llm.load_prompt("asr_mishearings")["system"]
    line = next(row for row in text.splitlines() if "即增率" in row)
    assert "→ 季增、季增率、季增長" in line
    assert "不可寫成年增" in line
    for phrase in ("立即增強", "立即增長", "隨即增加", "旋即增資"):
        assert phrase in line
