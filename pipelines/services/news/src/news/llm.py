"""News enrichment through the local Claude Code subscription (Haiku only).

Tests inject the call seam; no OpenRouter fallback or API-key billing.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile

DEFAULT_MODEL = "claude-haiku-5-5"


def enrich_model() -> str:
    """Configured model; call_json enforces the subscription Haiku pin."""
    return os.getenv("NEWS_ENRICH_MODEL", DEFAULT_MODEL)


def _sanitize_json(text: str) -> str:
    """Strip markdown fences some models wrap JSON in."""
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*\n?", "", text)
        text = re.sub(r"\n?```\s*$", "", text)
    return text


def call_json(
    system: str,
    user: str,
    *,
    model: str | None = None,
    max_tokens: int = 4096,
) -> dict:
    """Parse one subscription response as JSON; failures never fall back."""
    selected = (model or enrich_model()).removeprefix("claude:")
    if selected != DEFAULT_MODEL:
        raise RuntimeError("News enrichment requires the pinned Haiku subscription model")
    env = {
        k: v for k, v in os.environ.items()
        if not k.startswith(("ANTHROPIC_", "CLAUDE_CODE_USE_", "OPENROUTER_"))
    }
    command = [
        "claude", "-p", "--model", DEFAULT_MODEL,
        "--effort", "medium", "--system-prompt",
        system + f"\nReturn only a JSON object; aim for at most {max_tokens} output tokens.",
        "--output-format", "json", "--tools", "", "--strict-mcp-config",
        "--setting-sources", "", "--no-session-persistence",
    ]
    done = subprocess.run(
        command, input=user, text=True, capture_output=True, check=False,
        timeout=180, cwd=tempfile.gettempdir(), env=env,
    )
    try:
        reply = json.loads(done.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError("Claude news enrichment returned invalid CLI metadata") from exc
    if done.returncode or reply.get("is_error") or not reply.get("result"):
        raise RuntimeError("Claude news enrichment failed; no paid fallback")
    text = _sanitize_json(reply["result"])
    try:
        parsed = json.loads(text, strict=False)
    except json.JSONDecodeError:
        # CLI has no JSON mode; accept a single JSON object wrapped in prose.
        start = re.search(r"```(?:json)?\s*(?=[\[{])", text) or re.search(r"(?=[\[{])", text)
        if not start:
            raise
        parsed, end = json.JSONDecoder(strict=False).raw_decode(text, start.end())
        suffix = text[end:].strip().removeprefix("```").strip()
        # Don't silently choose between multiple adjacent JSON values.
        if suffix.startswith(("{", "[", "```")):
            raise ValueError("news enrichment returned multiple or ambiguous JSON values")
    if not isinstance(parsed, dict):
        raise ValueError(f"expected a JSON object from the LLM, got {type(parsed).__name__}")
    return parsed
