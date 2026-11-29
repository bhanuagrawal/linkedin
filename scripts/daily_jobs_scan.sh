#!/bin/zsh
# Daily jobs-scan via OpenCode (run by the LaunchAgent at 07:00).
# Creates a NEW OpenCode session in this repo each day (a bare `opencode run`
# produces a fresh session), sends "Run job scan" (the jobs-scan skill has the
# full flow; the search link lives in state/daily-scan/search-url.txt), and
# tees the full transcript to state/daily-scan/<date>.log.

set -u
# Repo root = two levels up from this script, so a clone works anywhere.
REPO="$(cd "$(dirname "$0")/.." && pwd)"
PATH="/opt/homebrew/bin:/usr/bin:/bin:/usr/local/bin:$PATH"
TODAY="$(date +%F)"

# Model comes from the agentconfig session env — never hardcode an id here.
# agentconfig publishes OPENCODE_ORCHESTRATOR_PROVIDER/MODEL into the launchd
# user session, so this LaunchAgent (and the zsh it spawns) already has them; no
# source line needed.
#
# `opencode run --model` wants a QUALIFIED ref ("provider/model"). The
# orchestrator pair (OPENCODE_ORCHESTRATOR_PROVIDER / OPENCODE_ORCHESTRATOR_MODEL)
# is exactly that: bare model id + its provider, published by agentconfig into
# the launchd session. Use those directly — never LLM_MODEL, which is the
# OpenAI-SDK-style bare id for a different consumer. Nothing is hardcoded here;
# switching the orchestrator via `llmctl orchestrator <provider> <model>` flows
# through automatically.
MODEL_ARGS=()
if [ -n "${OPENCODE_ORCHESTRATOR_PROVIDER:-}" ] && [ -n "${OPENCODE_ORCHESTRATOR_MODEL:-}" ]; then
  MODEL_ARGS=(--model "${OPENCODE_ORCHESTRATOR_PROVIDER}/${OPENCODE_ORCHESTRATOR_MODEL}")
fi
PROMPT="Run job scan.

First page only, skip already-processed jobs; post the digest as your final
message. (The jobs-scan skill has the full flow.)"

LOG_DIR="$REPO/state/daily-scan"
mkdir -p "$LOG_DIR"
LOG="$LOG_DIR/$TODAY.log"

# ONE composition root for the agent: agentconfig publishes LLM_BACKEND.
# `claude-sub` runs the bundled Claude CLI headlessly on the Claude Pro login
# (no API key, Sonnet by default); anything else keeps OpenCode Go. Swapping
# back next month is one env change in agentconfig, not a script rewrite.
CLAUDE_CLI="${CLAUDE_CLI:-$HOME/Generic/.venv-opencode-go-test/lib/python3.15/site-packages/claude_agent_sdk/_bundled/claude}"

claude_role_model() {
  python3 -c 'import sys, pathlib; sys.path.insert(0, str(pathlib.Path.home() / "agentconfig")); from llm_backends import role_model; print(role_model(sys.argv[1]))' "$1" 2>/dev/null
}
cd "$REPO" || exit 1
{
  echo "=== $(date '+%F %T') — daily jobs-scan (model: ${MODEL_ARGS[*]:-config default})"
  if [ "${LLM_BACKEND:-}" = "claude-sub" ]; then
    # The Claude path's model is models.json's role `llm`, never a hard-coded alias.
    CLAUDE_MODEL="${CLAUDE_MODEL:-$(claude_role_model llm)}"
    if [ -z "$CLAUDE_MODEL" ]; then
      echo "ERROR: no Claude model for role llm (check ~/agentconfig/claude-config/models.json)"
      exit 1
    fi
    echo "--- backend: claude-sub (model $CLAUDE_MODEL)"
    "$CLAUDE_CLI" -p "Use the jobs-scan skill. $PROMPT" \
      --model "$CLAUDE_MODEL" --permission-mode bypassPermissions
  else
    opencode run "${MODEL_ARGS[@]}" --title "Jobs scan $TODAY" --auto "$PROMPT"
  fi
} >> "$LOG" 2>&1
RC=$?

# A failed run used to look like a quiet morning: opencode's non-zero exit was
# swallowed here and the transcript just stopped after the banner (10-22, 10-26,
# 10-27). Fail loudly instead — macOS notification + non-zero exit for launchd.
if [ "$RC" -ne 0 ]; then
  echo "=== $(date '+%F %T') — FAILED (exit $RC) — full log: $LOG" >> "$LOG"
  osascript -e "display notification \"exit $RC — see state/daily-scan/$TODAY.log\" with title \"Daily job scan failed\"" >/dev/null 2>&1 || true
  exit "$RC"
fi
echo "=== $(date '+%F %T') — done (exit 0)" >> "$LOG"
