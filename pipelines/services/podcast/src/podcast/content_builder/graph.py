"""LangGraph workflow definition for the content generation pipeline.

Graph topology (mirrors the original Dify workflow):

    start
      │
      ▼
  extract_events
      │
      ├──────────────────────────────┐
      ▼                              ▼
  cluster_sentences          build_events_markdown ──► END
      │
      ├────────────────────┬──────────────────┐
      ▼                    ▼                  ▼
 consolidate_chapters  write_marp_slides  extract_tickers
      │                    │                  │
      ▼                    ▼                  ▼
  write_article        convert_marp     convert_marp_ticker ──► END
      │                    │             (deterministic deck
      ▼                    ▼              from ticker_insights)
  transform_md           END
      │
      ▼
 extract_key_insights
      │
      ▼
     END

(cluster_sentences also fans out to derive_sector_exposures ──► END.
 consolidate_chapters merges the fine clustered_events into a small,
 length-scaled set of chapter_events that only the writer + markdown
 timestamp anchoring read.)
"""

from __future__ import annotations

from typing import Any

from langgraph.graph import END, StateGraph

from .nodes.chapter_consolidator import consolidate_chapters
from .nodes.clusterer import cluster_sentences
from .nodes.events_markdown import build_events_markdown
from .nodes.extractor import extract_events
from .nodes.key_insights_extractor import extract_key_insights
from .nodes.macro_extractor import extract_macro
from .nodes.markdown_transform import transform_to_markdown
from .nodes.marp_converter import convert_marp, convert_marp_ticker
from .nodes.marp_writer import write_marp_slides
from .nodes.sector_exposures import derive_sector_exposures
from .nodes.social_cards_builder import build_social_cards
from .nodes.social_copy_writer import write_social_copy
from .nodes.tags_tickers import derive_tags_tickers
from .nodes.ticker_extractor import extract_tickers
from .nodes.writer import write_article
from .state import PipelineState


def build_graph() -> StateGraph:
    """Construct and compile the content generation LangGraph."""
    graph = StateGraph(PipelineState)

    # Add nodes
    graph.add_node("extract_events", extract_events)
    graph.add_node("cluster_sentences", cluster_sentences)
    graph.add_node("consolidate_chapters", consolidate_chapters)
    graph.add_node("build_events_markdown", build_events_markdown)
    graph.add_node("write_article", write_article)
    graph.add_node("transform_to_markdown", transform_to_markdown)
    graph.add_node("derive_tags_tickers", derive_tags_tickers)
    graph.add_node("extract_key_insights", extract_key_insights)
    graph.add_node("write_marp_slides", write_marp_slides)
    graph.add_node("convert_marp", convert_marp)
    graph.add_node("build_social_cards", build_social_cards)
    graph.add_node("write_social_copy", write_social_copy)
    graph.add_node("derive_sector_exposures", derive_sector_exposures)
    graph.add_node("extract_tickers", extract_tickers)
    graph.add_node("extract_macro", extract_macro)
    graph.add_node("convert_marp_ticker", convert_marp_ticker)

    # Entry point
    graph.set_entry_point("extract_events")

    # After extraction: fan out to clusterer + events_markdown (parallel branches)
    graph.add_edge("extract_events", "cluster_sentences")
    graph.add_edge("extract_events", "build_events_markdown")

    # Events markdown is a terminal branch
    graph.add_edge("build_events_markdown", END)

    # After clustering: fan out to marp_writer + ticker_extractor + sector
    # exposures (all on the fine clustered_events), and to chapter consolidation
    # which feeds the writer with the coarse, length-scaled chapters.
    graph.add_edge("cluster_sentences", "consolidate_chapters")
    graph.add_edge("cluster_sentences", "write_marp_slides")
    graph.add_edge("cluster_sentences", "extract_tickers")
    # Macro claims: a terminal branch off the same clustered events. Nothing joins on it,
    # and the node swallows its own failures, so it can never hold up or sink an episode.
    graph.add_edge("cluster_sentences", "extract_macro")
    graph.add_edge("extract_macro", END)
    graph.add_edge("consolidate_chapters", "write_article")

    # Article branch (markdown → tags/tickers → key_insights, from the finished summary)
    graph.add_edge("write_article", "transform_to_markdown")
    graph.add_edge("transform_to_markdown", "derive_tags_tickers")
    graph.add_edge("derive_tags_tickers", "extract_key_insights")

    # Marp branch. convert_marp also joins on derive_tags_tickers so the canonical
    # related_tickers exist in state before the deck's ticker cards are filtered to
    # them (page-consistent) — without this edge convert_marp runs first and the
    # filter no-ops. No latency cost: build_social_cards already waits on that chain.
    graph.add_edge("write_marp_slides", "convert_marp")
    graph.add_edge("derive_tags_tickers", "convert_marp")

    # Join: the unified carousel needs the marp slides, the key insights AND the
    # ticker insights (for the overview grid + analysis cards), so build_social_cards
    # fans in on all three branches before it runs.
    graph.add_edge("extract_key_insights", "build_social_cards")
    graph.add_edge("convert_marp", "build_social_cards")
    graph.add_edge("extract_tickers", "build_social_cards")
    # Social copy reads the assembled cards + summary, then ends the branch.
    graph.add_edge("build_social_cards", "write_social_copy")
    graph.add_edge("write_social_copy", END)

    # Deterministic exposure branch runs after ticker extraction so it has access
    # to the validated ticker insights for cross-filtering.
    graph.add_edge("extract_tickers", "derive_sector_exposures")
    graph.add_edge("derive_sector_exposures", END)

    # Ticker branch — the deck is now built deterministically from ticker_insights
    # (overview grid + focus-analysis cards), so no LLM marp step in between. Also
    # joins on derive_tags_tickers so its cards filter to the canonical related_tickers.
    graph.add_edge("extract_tickers", "convert_marp_ticker")
    graph.add_edge("derive_tags_tickers", "convert_marp_ticker")
    graph.add_edge("convert_marp_ticker", END)

    return graph.compile()


def run_pipeline(
    transcript: str,
    sentences: list[dict[str, Any]],
    source: str = "Podcast",
    episode_title: str = "Episode",
) -> dict[str, Any]:
    """Run the full content generation pipeline and return outputs.

    Returns a dict with keys matching the old Dify API output:
        - markdown_report
        - events_markdown
        - marp_markdown
        - ticker_insights
        - ticker_marp_markdown
        - key_insights
        - social_cards
    """
    from .llm import generation_context
    from .profiles import load_profile

    app = build_graph()

    initial_state: PipelineState = {
        "transcript": transcript,
        "sentences": sentences,
        "source": source,
        "episode_title": episode_title,
        # Per-show structure prior + segment policy; drives the extractor prompt
        # and the clusterer's policy router. Defaults cover unprofiled shows.
        "show_profile": load_profile(source),
    }

    generation_calls: list[dict[str, Any]] = []
    with generation_context(None, generation_calls):
        result = app.invoke(initial_state)

    related_tickers = result.get("related_tickers", [])
    ticker_insights = result.get("ticker_insights")
    if ticker_insights and not related_tickers:
        from src.podcast.exporters.ticker_insights import iter_insight_tickers
        related_tickers = sorted(set(iter_insight_tickers(ticker_insights)))

    # Tags duplicating a fired sector are redundant on the episode page — the
    # sector chip already covers the concept (dedup at assembly because the tags
    # and sector branches run in parallel inside the graph).
    from .nodes.tags_tickers import dedup_tags_against_sectors
    tags = dedup_tags_against_sectors(
        result.get("tags", []), result.get("sector_exposures", [])
    )

    outputs = {
        "markdown_report": result.get("markdown_report", ""),
        "events_markdown": result.get("events_markdown", ""),
        "marp_markdown": result.get("marp_markdown", ""),
        "ticker_insights": ticker_insights,
        "ticker_marp_markdown": result.get("ticker_marp_markdown", ""),
        "key_insights": result.get("key_insights", []),
        "tags": tags,
        "related_tickers": related_tickers,
        "social_cards": result.get("social_cards", []),
        "social_thread": result.get("social_thread") or {"post": "", "comments": []},
        "sector_exposures": result.get("sector_exposures", []),
        "unresolved_market_trends": result.get("unresolved_market_trends", []),
        "macro_claims": result.get("macro_claims", []),
        "sector_exposure_ids": result.get("sector_exposure_ids", []),
        "sector_ids": result.get("sector_ids", []),
        "unresolved_market_trend_ids": result.get("unresolved_market_trend_ids", []),
        "generation_metadata": _generation_metadata(generation_calls),
    }

    # One proper-noun pass over everything the reader sees. It has to run here, after
    # the join: the branches correct the ASR's mishearings independently (only the
    # writer is even told to), so an episode reaches this point holding two spellings
    # of the same company. One map applied to every artifact is what makes them agree.
    from shared.tickers import lookup_ticker

    from .name_normalizer import normalize_names

    ticker_names = [
        info.name for info in (lookup_ticker(str(t)) for t in related_tickers) if info
    ]
    # The post-graph normalizer is an actual model role too. Keep its call in the
    # same provenance ledger as graph nodes, then rebuild metadata after it runs.
    with generation_context(None, generation_calls):
        outputs = normalize_names(
            outputs, source=source, episode_title=episode_title, ticker_names=ticker_names
        )
    outputs["generation_metadata"] = _generation_metadata(generation_calls)
    return outputs


def _generation_metadata(calls: list[dict[str, Any]]) -> dict[str, Any]:
    """Persist execution evidence collected from successful model responses.

    `model` and `provider` come from response metadata when the provider returns
    them, otherwise they are explicitly marked as request/route evidence.
    Route and requested_model record the server dispatch path, not billing.
    Prompt and completion content never leave memory; only hashes are stored.
    """
    role_aliases = {"key_insights_extractor": "key_insights"}
    roles: dict[str, dict[str, Any]] = {}
    for call in calls:
        role = role_aliases.get(call.get("role"), call.get("role"))
        if not isinstance(role, str) or not call.get("output_sha256"):
            continue
        roles[role] = {
            "source": "generated",
            "provider": call["provider"],
            "provider_evidence": call.get("provider_evidence", "route"),
            "model": call["model"],
            "model_evidence": call.get("model_evidence", "request"),
            "generated_at": call["generated_at"],
            "output_sha256": call["output_sha256"],
            **{key: call[key] for key in ("route", "requested_model") if key in call},
        }
    return {"version": 1, "roles": roles, "calls": calls}
