"""Host-aware browser adapter for the job outreach workspace: the orchestrator's OWN browser tool.

This repo never drives a browser relay. Whoever orchestrates the run owns a browser
tool, and every browser step is handed to it as a structured `browser_host_required`
payload / `[BROWSER_HOST_REQUEST]`:

- Claude (`CLAUDECODE` / `LLM_BACKEND=claude-sub`) -> Claude in Chrome
- Antigravity (`ANTIGRAVITY_*` env) -> Antigravity's built-in `browser` subagent
- any other host (OpenCode, Codex, ...) -> that host's own built-in browser tool

The one exception is an explicit `browser.cdp_url` in config.json that points at a
Chrome the owner started with a remote-debugging port: `scrape.Browser` attaches to
that. Left empty (the default), scraping is delegated too.
(Owner, 2026-12-21: the old `browser-control` relay was removed.)
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Mapping

OPENCODE_HARNESS_CONFIGS = (
    ".config/opencode/opencode.jsonc",
    ".config/opencode/opencode.json",
    ".opencode/opencode.json",
    ".codex/config.json",
)

_ANTIGRAVITY_ENV_KEYS = (
    "ANTIGRAVITY_AGENT",
    "ANTIGRAVITY_CONVERSATION_ID",
    "ANTIGRAVITY_ROOT_CONVERSATION_ID",
    "ANTIGRAVITY_AGENTAPI_EXE",
    "ANTIGRAVITY_APP_DATA_DIR",
)

_CLAUDE_ENV_KEYS = (
    "CLAUDECODE",
    "CLAUDE_CODE_ENTRYPOINT",
    "CLAUDE_SESSION_ID",
    "CLAUDE_PROJECT_DIR",
)

_OPENCODE_ENV_KEYS = (
    "OPENCODE_CLIENT",
    "OPENCODE_SESSION_ID",
    "OPENCODE_ORCHESTRATOR_PROVIDER",
    "OPENCODE_ORCHESTRATOR_MODEL",
    "OPENCODE_API_KEY",
    "OPENCODE_SERVER_PASSWORD",
)

_HOST_ALIASES = {
    "antigravity": "antigravity",
    "agy": "antigravity",
    "gemini": "antigravity",
    "claude": "claude",
    "claude-code": "claude",
    "claude-sub": "claude",
    "opencode": "opencode",
    "codex": "opencode",
}


class HostBrowserRequired(RuntimeError):
    """Raised when a browser call needs the orchestrator's own browser tool."""


def detect_agent_host(env: Mapping[str, str] | None = None,
                      home: Path | None = None) -> str:
    """Return active agentic host: antigravity | claude | opencode."""
    env_map = os.environ if env is None else env
    home_dir = Path(home or Path.home())

    for key in ("JOB_BROWSER_HOST", "AGENT_HOST"):
        raw = (env_map.get(key) or "").strip().lower()
        if raw in _HOST_ALIASES:
            return _HOST_ALIASES[raw]

    if any((env_map.get(k) or "").strip() for k in _ANTIGRAVITY_ENV_KEYS):
        return "antigravity"
    backend = (env_map.get("LLM_BACKEND") or "").strip().lower()
    if backend == "claude-sub" or any((env_map.get(k) or "").strip() for k in _CLAUDE_ENV_KEYS):
        return "claude"
    if backend == "opencode" or any((env_map.get(k) or "").strip() for k in _OPENCODE_ENV_KEYS):
        return "opencode"

    if any((home_dir / rel).is_file() for rel in OPENCODE_HARNESS_CONFIGS):
        return "opencode"
    if (home_dir / ".claude.json").is_file() or (home_dir / ".claude").is_dir():
        return "claude"
    if (home_dir / ".gemini" / "antigravity").is_dir():
        return "antigravity"
    return "opencode"


def host_browser_profile(env: Mapping[str, str] | None = None,
                         home: Path | None = None) -> dict[str, Any]:
    """Describe the browser control mechanism owned by the active agentic host."""
    host = detect_agent_host(env=env, home=home)
    if host == "antigravity":
        return {
            "host": "antigravity",
            "driver": "antigravity-browser",
            "label": "Antigravity built-in browser subagent (`browser`)",
            "how": "Delegate to Antigravity's built-in `browser` subagent to execute these steps.",
        }
    if host == "claude":
        return {
            "host": "claude",
            "driver": "claude-browser",
            "label": "Claude native browser control (Claude in Chrome / browser MCP)",
            "how": "Use Claude's native browser tool (Claude in Chrome / browser MCP) to execute these steps.",
        }
    return {
        "host": "opencode",
        "driver": "host-browser",
        "label": "the host agent's own browser tool (the orchestrator's built-in browser)",
        "how": "Use your own browser tool to execute these steps in the owner's signed-in Chrome.",
    }


def delegation_response(
    action: str,
    *,
    summary: str,
    instructions: list[str] | None = None,
    items: list[dict[str, Any]] | None = None,
    extra: dict[str, Any] | None = None,
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
) -> dict[str, Any]:
    """Return a structured request asking the active host agent to drive its browser."""
    prof = host_browser_profile(env=env, home=home)
    out: dict[str, Any] = {
        "status": "browser_host_required",
        "action": action,
        "host": prof["host"],
        "driver": prof["driver"],
        "requested_tool": prof["label"],
        "how": prof["how"],
        "summary": summary,
        "instructions": instructions or [],
        "items": items or [],
    }
    if extra:
        out.update(extra)
    return out


def host_request_text(
    action: str,
    *,
    summary: str,
    url: str = "",
    instructions: list[str] | None = None,
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
) -> str:
    """Human- and agent-readable `[BROWSER_HOST_REQUEST]` string."""
    payload = delegation_response(
        action,
        summary=summary,
        instructions=instructions,
        extra=({"url": url} if url else None),
        env=env,
        home=home,
    )
    return (
        f"[BROWSER_HOST_REQUEST] Host `{payload['host']}` must perform `{action}` using "
        f"{payload['requested_tool']}. {payload['how']} "
        f"Payload: {json.dumps(payload, ensure_ascii=False)}"
    )
