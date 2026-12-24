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

# ONE composition root for the agent: agentconfig/bin/run-session reads
# LLM_BACKEND (agy-sub, claude-sub, opencode-sub, or OpenCode default) and sends
# this prompt inside $REPO using the active tool's native session mechanism.
RUN_SESSION="${RUN_SESSION:-$HOME/agentconfig/bin/run-session}"
SESSION_NAME="Jobs scan $TODAY"
SENTINEL="$LOG_DIR/.done-$TODAY.flag"
DIGEST="$LOG_DIR/$TODAY.digest.md"
UNATTENDED_NOTE="This is a scheduled, unattended run: nobody will answer a question. Never stop to wait for input or approval; finish with the digest as your final message."

cd "$REPO" || exit 1
{
  echo "=== $(date '+%F %T') — daily jobs-scan (backend: ${LLM_BACKEND:-opencode})"
  "$RUN_SESSION" \
    --cwd "$REPO" \
    --title "$SESSION_NAME" \
    --role llm \
    --skill jobs-scan \
    --prompt "$PROMPT" \
    --timeout 3600 \
    --unattended-note "$UNATTENDED_NOTE" \
    --sentinel "$SENTINEL" \
    --digest-file "$DIGEST"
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
