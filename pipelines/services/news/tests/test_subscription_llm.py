"""News enrichment may only use the local Claude subscription, no paid API."""
import json
from types import SimpleNamespace

import pytest
from news import llm


def test_news_uses_haiku_subscription_and_strips_billable_env(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "synthetic-never-use")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "synthetic-never-use")
    monkeypatch.setenv("CLAUDE_CODE_USE_VERTEX", "1")
    monkeypatch.setenv("NEWS_ENRICH_MODEL", "claude-haiku-5-5")
    calls = []
    def run(command, **kwargs):
        calls.append((command, kwargs))
        return SimpleNamespace(stdout=json.dumps({"result": '{"ok": true}'}), stderr="", returncode=0)
    monkeypatch.setattr(llm.subprocess, "run", run)
    assert llm.call_json("system rules", "synthetic news") == {"ok": True}
    command, kwargs = calls[0]
    assert command[command.index("--model")+1] == "claude-haiku-5-5"
    assert kwargs["input"] == "synthetic news"
    assert not {"ANTHROPIC_API_KEY", "CLAUDE_CODE_USE_VERTEX", "OPENROUTER_API_KEY"} & kwargs["env"].keys()
    assert command[command.index("--tools")+1] == ""


def test_news_rejects_stale_openrouter_model_without_any_call(monkeypatch):
    monkeypatch.setenv("NEWS_ENRICH_MODEL", "google/gemini-2.5-flash-lite")
    monkeypatch.setattr(llm.subprocess, "run", lambda *a, **k: pytest.fail("spawned"))
    with pytest.raises(RuntimeError, match="Haiku"):
        llm.call_json("system", "user")


def test_news_cli_failure_not_retried(monkeypatch):
    monkeypatch.delenv("NEWS_ENRICH_MODEL", raising=False)
    calls=[]
    def run(*a, **k):
        calls.append(1)
        return SimpleNamespace(stdout=json.dumps({"is_error": True, "result": "limit"}), stderr="", returncode=1)
    monkeypatch.setattr(llm.subprocess, "run", run)
    with pytest.raises(RuntimeError, match="Claude"):
        llm.call_json("system", "user")
    assert len(calls)==1


@pytest.mark.parametrize("result", [
    'Here is the JSON:\n```json\n{"ok": true}\n```',
    '{"ok": true}\n\n**Note** synthetic',
])
def test_news_accepts_cli_prose_around_the_object_in_one_call(monkeypatch, result):
    monkeypatch.delenv("NEWS_ENRICH_MODEL", raising=False)
    calls = []
    def run(*a, **k):
        calls.append(1)
        return SimpleNamespace(stdout=json.dumps({"result": result}), stderr="", returncode=0)
    monkeypatch.setattr(llm.subprocess, "run", run)
    assert llm.call_json("system", "user") == {"ok": True}
    assert len(calls) == 1


def test_news_reply_without_an_object_is_still_an_error(monkeypatch):
    monkeypatch.delenv("NEWS_ENRICH_MODEL", raising=False)
    monkeypatch.setattr(llm.subprocess, "run", lambda *a, **k: SimpleNamespace(
        stdout=json.dumps({"result": "no json here"}), stderr="", returncode=0))
    with pytest.raises(ValueError):
        llm.call_json("system", "user")


@pytest.mark.parametrize("result", ['{}\n{"ok": true}', '[{"ok": true}]', 'Prose: [{"ok": true}]'])
def test_news_rejects_ambiguous_or_non_object_replies(monkeypatch, result):
    monkeypatch.delenv("NEWS_ENRICH_MODEL", raising=False)
    monkeypatch.setattr(llm.subprocess, "run", lambda *a, **k: SimpleNamespace(
        stdout=json.dumps({"result": result}), stderr="", returncode=0))
    with pytest.raises(ValueError):
        llm.call_json("system", "user")
