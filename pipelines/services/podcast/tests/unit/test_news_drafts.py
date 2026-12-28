"""Offline checks for selection boundaries, paid-call replay, and evidence provenance."""
import copy
import json
import os
from unittest.mock import Mock

import pytest
from podcast.content_builder import news_drafts as drafts

NOW = drafts.timestamp("2026-10-02T10:00:00Z")


def article(aid="a"):
    return {"id": aid, "language": "en", "title": "New customer deployment",
            "url": "https://example.com/news", "published_at": "2026-10-02T08:00:00Z",
            "publication_verified": True,
            "paragraphs": [{"id": "0", "text": "A named customer deployed a new product. " * 8}]}


def answer(value=0.9):
    return {"answers": {key: {"type": "noul", "noul": value} for key in drafts.QUESTIONS}}


@pytest.mark.parametrize("change", [
    {"publication_verified": "true"}, {"language": "zh-TW"},
    {"published_at": "2026-09-01T00:00:00Z"},
    {"published_at": "2026-10-03T00:00:00Z"},
    {"published_at": "2026-10-02T08:00:00"},
    {"paragraphs": [{"id": "0", "text": "headline only"}]},
    {"url": "http://example.com/news"},
])
def test_ineligible_never_calls_models(tmp_path, monkeypatch, change):
    source = article() | change
    call = Mock(side_effect=AssertionError("Unexpected paid call"))
    monkeypatch.setattr(drafts, "jev", call)
    monkeypatch.setattr(drafts, "write", call)
    result = drafts.run({"articles": [source]}, tmp_path, as_of=NOW, select_with_jev=True)
    assert not result["candidates"] and result["draft"] is None
    call.assert_not_called()


def test_posted_identity_dedup_precedes_dates_and_order():
    posted = article("posted") | {"published_at": "2020-01-01T00:00:00Z"}
    duplicate = article("copy") | {"url": "https://example.com/news/?utm_source=rss#top"}
    for sources in ([duplicate, posted], [posted, duplicate]):
        kept, _ = drafts.prefilter({"articles": sources, "already_posted_ids": ["posted"]}, NOW)
        assert kept == []
    second_url = article("other") | {"url": "https://example.org/other"}
    kept, _ = drafts.prefilter({"articles": [article(), second_url]}, NOW)
    assert len(kept) == 1


@pytest.mark.parametrize("value", [True, "0.9", -0.1, 1.1, float("nan"), None])
def test_invalid_jev_probabilities_rejected(value):
    with pytest.raises(ValueError):
        drafts.selection_score(answer(value))


def test_uncertain_skips_writer_and_malformed_answers_fail_closed(tmp_path, monkeypatch):
    monkeypatch.setattr(drafts, "jev", lambda _: answer(0.79))
    writer = Mock(side_effect=AssertionError("Unexpected writer"))
    monkeypatch.setattr(drafts, "write", writer)
    assert drafts.run({"articles": [article()]}, tmp_path, as_of=NOW,
                      select_with_jev=True)["draft"] is None
    writer.assert_not_called()
    with pytest.raises(ValueError):
        drafts.selection_score({"answers": {}})


def test_english_source_cache_and_separate_comment(tmp_path, monkeypatch):
    source = article() | {"screenshot_path": str(tmp_path / "missing.png")}
    selector = Mock(return_value=answer())
    quote = source["paragraphs"][0]["text"][:40]
    writer = Mock(return_value={"draft": {"post": "新設備在 9 月開始交貨\n\n客戶已經用上 3 套",
                                          "evidence_ids": ["0"], "highlights": [quote]},
                                "usage": {"input_tokens": 25}})
    monkeypatch.setattr(drafts, "jev", selector)
    monkeypatch.setattr(drafts, "write", writer)
    monkeypatch.setenv("SOCIAL_COPY_WRITER_MODEL", "original-model")
    for _ in range(2):
        result = drafts.run({"articles": [source]}, tmp_path, as_of=NOW, select_with_jev=True)
        assert not result["publish_ready"]
        assert result["draft"]["first_comment"] == source["url"]
        assert not result["draft"]["screenshot_exists"]
        assert result["draft"]["review_required"]
        assert result["draft"]["highlights"] == [" ".join(quote.split())]
        assert result["draft"]["post"] == "新設備在9月開始交貨\n\n客戶已經用上3套"
    assert selector.call_count == writer.call_count == 1
    assert writer.call_args.args[0]["prompt_version"] == 6
    sent_state = json.loads(selector.call_args.args[0]["state"])
    assert sent_state == {"title": source["title"], "paragraphs": source["paragraphs"]}
    assert os.environ["SOCIAL_COPY_WRITER_MODEL"] == "original-model"
    user_data = json.loads(writer.call_args.args[0]["messages"][1]["content"])
    assert user_data["article"] == source
    assert all(call["cache_hit"] for call in result["calls"])


def test_transport_failures_cached_and_evidence_invalid(tmp_path, monkeypatch):
    failed = Mock(side_effect=TimeoutError())
    monkeypatch.setattr(drafts, "jev", failed)
    for _ in range(2):
        with pytest.raises(RuntimeError):
            drafts.run({"articles": [article()]}, tmp_path, as_of=NOW, select_with_jev=True)
    assert failed.call_count == 1
    report = json.loads((tmp_path / "report.json").read_text())
    assert report["draft"] is None and not report["publish_ready"]
    with pytest.raises(ValueError):  # no usable quote and no real paragraph ID: nothing supports it
        drafts.validate_draft({"draft": {"post": "內容", "evidence_ids": ["invented"],
                                         "highlights": ["never printed in the source at all"]}}, article())
    text = article()["paragraphs"][0]["text"]
    kept = drafts.source_quotes({"highlights": [text[:300], text[:60], "never printed in the source", 7]}, article())
    assert kept == [" ".join(text[:60].split())]  # over-long, paraphrased and non-string are dropped
    with pytest.raises(ValueError, match="length limit"):
        drafts.validate_draft({"draft": {"post": "字" * 501, "evidence_ids": ["0"],
                                         "highlights": [text[:60]]}}, article())
    for marks in ([], ["a paraphrase that the source never printed"], ["short"], [text[:300]], "not a list"):
        with pytest.raises(ValueError, match="highlight"):
            drafts.validate_draft({"draft": {"post": "內容", "evidence_ids": ["0"], "highlights": marks}},
                                  article())


def test_candidate_cap_and_no_selection_default(tmp_path, monkeypatch):
    articles = []
    for index in range(drafts.MAX_CANDIDATES + 4):
        item = copy.deepcopy(article(str(index)))
        item["url"] += str(index)
        item["paragraphs"][0]["text"] += str(index)
        articles.append(item)
    result = drafts.run({"articles": articles}, tmp_path, as_of=NOW)
    assert len(result["candidates"]) == drafts.MAX_CANDIDATES
    assert result["calls"] == [] and result["draft"] is None


def test_jev_http_contract(monkeypatch):
    monkeypatch.setenv("PIPELINE_LLM_PROVIDERS", "openrouter")
    from podcast.content_builder import llm

    monkeypatch.setenv("OPENROUTER_API_KEY", "test-only-placeholder")
    response = Mock()
    response.status_code = 200
    response.json.return_value = answer()
    import requests
    post = Mock(return_value=response)
    monkeypatch.setattr(requests, "post", post)
    original_decide = llm.decide
    decided = []

    def capture_decide(*args, **kwargs):
        decided.append((args, kwargs))
        return original_decide(*args, **kwargs)

    monkeypatch.setattr(llm, "decide", capture_decide)
    payload = {"model": drafts.JEV_MODEL, "state": article(), "questions": drafts.QUESTIONS}
    assert drafts.jev(payload) == answer()
    assert post.call_args.args == ("https://openrouter.ai/api/alpha/decisions",)
    assert post.call_args.kwargs["json"] == {
        "model": drafts.JEV_MODEL,
        "state": json.dumps(article(), ensure_ascii=False),
        "questions": drafts.QUESTIONS,
    }
    assert post.call_args.kwargs["headers"]["Authorization"] == "Bearer test-only-placeholder"
    assert post.call_args.kwargs["timeout"] == 30
    assert decided == [(("news_selector", article(), drafts.QUESTIONS), {
        "model_override": "decisions:typesafe/jev-1.13", "timeout": 30, "max_retries": 0})]
    post.assert_called_once()


def test_jev_failure_stops_after_one_transport_attempt(monkeypatch):
    monkeypatch.setenv("PIPELINE_LLM_PROVIDERS", "openrouter")
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-only-placeholder")
    response = Mock(status_code=503, text="provider unavailable")
    post = Mock(return_value=response)
    import requests
    monkeypatch.setattr(requests, "post", post)
    payload = {"model": drafts.JEV_MODEL, "state": article(), "questions": drafts.QUESTIONS}
    with pytest.raises(RuntimeError, match="decisions call failed after 1 attempts"):
        drafts.jev(payload)
    post.assert_called_once()


def test_cli_bootstraps_only_openrouter_key(tmp_path, monkeypatch):
    import sys

    import shared.secrets

    source = tmp_path / "input.json"
    source.write_text('{"articles": []}')
    monkeypatch.setattr(sys, "argv", ["news_drafts", "--input", str(source), "--out", str(tmp_path / "out"), "--select-with-jev"])
    bootstrap = Mock()
    monkeypatch.setattr(shared.secrets, "bootstrap", bootstrap)
    result = Mock()
    monkeypatch.setattr(drafts, "run", result)
    drafts.main()
    bootstrap.assert_called_once_with(gsm_vars=(), optional_vars=("OPENROUTER_API_KEY",))
    result.assert_called_once()


def test_selector_wire_limit_counts_ascii_escaped_state(tmp_path, monkeypatch):
    source = article() | {"paragraphs": [{"id": "0", "text": "新聞" * 2800}]}
    assert len(json.dumps(source, ensure_ascii=False).encode()) < 24000
    call = Mock(side_effect=AssertionError("Oversize request reached Jev"))
    monkeypatch.setattr(drafts, "jev", call)
    with pytest.raises(ValueError, match="Run call/input budget exceeded"):
        drafts.run({"articles": [source]}, tmp_path, as_of=NOW, select_with_jev=True)
    call.assert_not_called()


def test_cached_provider_error_keeps_status_without_response_body(tmp_path, monkeypatch):
    monkeypatch.setattr(drafts, "jev", Mock(side_effect=RuntimeError(
        "decisions call failed after 1 attempts: decisions endpoint 503: echoed source text")))
    with pytest.raises(RuntimeError, match="provider_http_error:503"):
        drafts.run({"articles": [article()]}, tmp_path, as_of=NOW, select_with_jev=True)
    cached = next(tmp_path.glob("jev-*.json")).read_text()
    report = (tmp_path / "report.json").read_text()
    assert "503" in cached and "503" in report
    assert "echoed source text" not in cached and "echoed source text" not in report


def test_newest_revision_wins_and_english_only_is_rejected():
    old = article("old") | {"published_at": "2026-10-02T01:00:00Z"}
    new = article("corrected")
    kept, _ = drafts.prefilter({"articles": [old, new]}, NOW)
    assert [a["id"] for a in kept] == ["corrected"]
    with pytest.raises(ValueError, match="Chinese"):
        drafts.validate_draft({"draft": {"post": "English only", "evidence_ids": ["0"],
                                         "highlights": [new["paragraphs"][0]["text"][:40]]}}, new)


def test_explicit_writer_model_beats_db_override(monkeypatch):
    monkeypatch.setenv("PIPELINE_LLM_PROVIDERS", "openrouter")
    import langchain_openai
    from podcast.content_builder import llm

    monkeypatch.setattr(llm, "_LLM_OVERRIDES", {"social_copy_writer_model": "expensive/model"})
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-only-placeholder")
    constructor = Mock()
    monkeypatch.setattr(langchain_openai, "ChatOpenAI", constructor)
    llm.get_model("social_copy_writer", model_override="deepseek/deepseek-v4-pro")
    assert constructor.call_args.kwargs["model"] == "deepseek/deepseek-v4-pro"
    assert constructor.call_args.kwargs["base_url"] == "https://openrouter.ai/api/v1"


def test_writer_transport_has_no_retries_and_bounded_timeout(monkeypatch):
    from types import SimpleNamespace

    from podcast.content_builder import llm
    model = Mock()
    model.model_copy.return_value.invoke.return_value = SimpleNamespace(
        content='{"post":"測試內容","evidence_ids":["0"]}',
        usage_metadata={}, response_metadata={})
    factory = Mock(return_value=model)
    monkeypatch.setattr(llm, "get_model", factory)
    drafts.write({"model": "deepseek/deepseek-v4-pro", "messages": []})
    factory.assert_called_once_with("social_copy_writer", model_override="deepseek/deepseek-v4-pro")
    model.root_client.with_options.assert_called_once_with(timeout=60, max_retries=0)
    assert model.model_copy.call_args.kwargs["update"]["max_tokens"] == 2048


def test_writer_gets_one_retry_then_gives_up(tmp_path, monkeypatch):
    source = article()
    good = {"draft": {"post": "新設備開始交貨", "evidence_ids": ["0"],
                      "highlights": [source["paragraphs"][0]["text"][:40]]}}
    bad = {"draft": good["draft"] | {"post": "我們開始交貨"}}
    monkeypatch.setattr(drafts, "jev", Mock(return_value=answer()))
    writer = Mock(side_effect=[bad, good])
    monkeypatch.setattr(drafts, "write", writer)
    result = drafts.run({"articles": [source]}, tmp_path / "a", as_of=NOW, select_with_jev=True)
    assert result["draft"]["post"] == "新設備開始交貨" and writer.call_count == 2

    writer = Mock(side_effect=[bad, TimeoutError(), good])
    monkeypatch.setattr(drafts, "write", writer)
    with pytest.raises(RuntimeError):
        drafts.run({"articles": [source]}, tmp_path / "b", as_of=NOW, select_with_jev=True)
    assert writer.call_count == 2


def test_periods_inside_a_paragraph_and_writer_tics():
    source = article()
    quote = source["paragraphs"][0]["text"][:40]

    def draft(post):
        return {"draft": {"post": post, "evidence_ids": ["0"], "highlights": [quote]}}

    assert drafts.validate_draft(draft("新設備開始交貨。客戶已經用上了。\n\n下一批在路上。"), source) \
        == "新設備開始交貨。客戶已經用上了\n\n下一批在路上"
    assert drafts.validate_draft(draft("分析師 Siegel 講得很直接：新設備開始交貨"), source) \
        == "分析師 Siegel 說，新設備開始交貨"
    assert drafts.validate_draft(draft("營收30 ～40億，主席講得更直接，到  40億就飽和"), source) \
        == "營收30～40億，主席說，到40億就飽和"


def test_cached_verdicts_are_free_and_new_ones_are_bounded(tmp_path, monkeypatch):
    articles = []
    for index in range(drafts.MAX_PAID_JEV + 3):
        item = copy.deepcopy(article(str(index)))
        item["url"] += str(index)
        item["paragraphs"][0]["text"] += str(index)
        articles.append(item)
    selector = Mock(return_value=answer(0.1))  # every article rejected
    monkeypatch.setattr(drafts, "jev", selector)
    monkeypatch.setattr(drafts, "write", Mock(side_effect=AssertionError("no writer call")))
    first = drafts.run({"articles": articles}, tmp_path, as_of=NOW, select_with_jev=True)
    assert selector.call_count == drafts.MAX_PAID_JEV
    assert list(first["skipped"].values()).count("jev_budget") == 3
    second = drafts.run({"articles": articles}, tmp_path, as_of=NOW, select_with_jev=True)
    assert selector.call_count == drafts.MAX_PAID_JEV + 3  # the rest, with the first batch from cache
    assert "jev_budget" not in second["skipped"].values() and second["draft"] is None


def test_evidence_comes_from_the_quotes_not_the_writers_numbering():
    source = article() | {"paragraphs": [{"id": "0", "text": "Background that nobody quoted. " * 6},
                                          {"id": "1", "text": "A named customer deployed a new product. " * 6}]}
    quote = "A named customer deployed a new product."
    draft = {"post": "客戶開始用新產品", "evidence_ids": ["45", "46"], "highlights": [quote]}
    assert drafts.evidence_ids(draft, source) == ["1"]          # invented IDs ignored
    assert drafts.validate_draft({"draft": draft}, source) == "客戶開始用新產品"
    assert drafts.evidence_ids(draft | {"evidence_ids": ["0"]}, source) == ["0", "1"]  # a real ID is kept


@pytest.mark.parametrize("subjects,tickers,expected", [
    ([{"name": "Oracle", "ticker": "ORCL"}], ["ORCL", "SPGI", "CRWV"], "ORCL"),
    ([], ["ORCL"], None),
    (None, ["ORCL"], None),
    ([{"name": "Oracle", "ticker": "ORCL"}, {"name": "CoreWeave", "ticker": "CRWV"}], ["ORCL", "CRWV"], None),
    ([{"name": "Oracle", "ticker": "ORCL"}, {"name": "CoreWeave", "ticker": None}], ["ORCL"], None),
    ([{"name": "Oracle", "ticker": None}], ["ORCL"], None),
    ([{"name": "Oracle", "ticker": "SPGI"}], ["ORCL", "SPGI", "CRWV"], None),
    ([{"name": "Oracle", "ticker": "MADEUP"}], ["ORCL"], None),
    ([{"name": "absent company", "ticker": "ORCL"}], ["ORCL"], None),
    ([{"name": "Oracle", "ticker": "../ORCL"}], ["../ORCL"], None),
    ([{"name": "Oracle", "ticker": "ORCL"}], [], None),
    (["ORCL"], ["ORCL"], None),
])
def test_chart_requires_one_grounded_post_subject(subjects, tickers, expected):
    source = article() | {"tickers": tickers}
    draft = {"post": "Oracle 的 CDS 上升，S&P Global 的分析師說接近高收益債，與 CoreWeave 相比仍低",
             "stock_subjects": subjects}
    assert drafts.single_stock_ticker(draft, source) == expected


def test_writer_subject_metadata_reaches_report_without_extra_calls(tmp_path, monkeypatch):
    source = article() | {"tickers": ["ORCL", "SPGI", "CRWV"]}
    writer = Mock(return_value={"draft": {
        "post": "Oracle 的信用風險升高，S&P 的分析師提出觀察", "evidence_ids": ["0"],
        "highlights": [source["paragraphs"][0]["text"][:40]],
        "stock_subjects": [{"name": "Oracle", "ticker": "ORCL"}],
    }})
    monkeypatch.setattr(drafts, "write", writer)
    report = drafts.run({"articles": [source]}, tmp_path, as_of=NOW, article_id="a")
    assert report["draft"]["chart_ticker"] == "ORCL"
    assert writer.call_count == 1
    prompt = writer.call_args.args[0]["messages"][0]["content"]
    assert "Exclude organizations mentioned only as attribution" in prompt
    assert "Count a comparator if" in prompt


def test_chart_rejects_wrong_registered_company_binding(monkeypatch):
    from shared.tickers import TickerInfo
    monkeypatch.setattr(drafts, "lookup_ticker", lambda _: TickerInfo(
        symbol="SPGI", name="標普全球", name_en="S&P Global", market="US", sector="", type="company"))
    draft = {"post": "Oracle 的 CDS 上升，S&P Global 分析師說接近高收益債", "stock_subjects": [{"name": "Oracle", "ticker": "SPGI"}]}
    assert drafts.single_stock_ticker(draft, {"tickers": ["ORCL", "SPGI", "CRWV"]}) is None


def test_chart_accepts_curated_alias_and_rejects_non_stock(monkeypatch):
    from shared.tickers import TickerInfo
    draft = {"post": "甲骨文的信用風險上升", "stock_subjects": [{"name": "甲骨文", "ticker": "ORCL"}]}
    for kind, expected in [("company", "ORCL"), ("index", None)]:
        monkeypatch.setattr(drafts, "lookup_ticker", lambda _, kind=kind: TickerInfo(
            symbol="ORCL", name="Oracle", name_en="Oracle", market="US", sector="", type=kind, aliases=("甲骨文",)))
        assert drafts.single_stock_ticker(draft, {"tickers": ["ORCL"]}) == expected


def test_chart_skips_unknown_registry_metadata(monkeypatch):
    monkeypatch.setattr(drafts, "lookup_ticker", lambda _: None)
    draft = {"post": "Oracle 的信用風險上升", "stock_subjects": [{"name": "Oracle", "ticker": "ORCL"}]}
    assert drafts.single_stock_ticker(draft, {"tickers": ["ORCL"]}) is None
