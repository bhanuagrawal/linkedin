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

sub_role_model() {
  python3 -c 'import sys, pathlib; sys.path.insert(0, str(pathlib.Path.home() / "agentconfig")); from llm_backends import backend_role_model; print(backend_role_model(sys.argv[1], sys.argv[2]))' "$1" "$2" 2>/dev/null
}
cd "$REPO" || exit 1
{
  echo "=== $(date '+%F %T') — daily jobs-scan (model: ${MODEL_ARGS[*]:-config default})"
  if [ "${LLM_BACKEND:-}" = "agy-sub" ]; then
    AGY_CLI="${AGY_CLI:-$(command -v agy || echo "$HOME/.local/bin/agy")}"
    AGY_MODEL="${AGY_MODEL:-$(sub_role_model agy-sub llm)}"
    if [ -z "$AGY_MODEL" ]; then
      echo "ERROR: no Antigravity model for role llm (check ~/agentconfig/agy-config/models.json)"
      exit 1
    fi
    echo "--- backend: agy-sub (model $AGY_MODEL, remote-control)"
    "$AGY_CLI" -p "Use the jobs-scan skill. $PROMPT" \
      --model "$AGY_MODEL" --remote-control --dangerously-skip-permissions
  elif [ "${LLM_BACKEND:-}" = "opencode-sub" ]; then
    OC_MODEL="${OC_MODEL:-$(sub_role_model opencode-sub llm)}"
    echo "--- backend: opencode-sub (model $OC_MODEL)"
    opencode run --model "$OC_MODEL" --title "Jobs scan $TODAY" --auto "$PROMPT"
  elif [ "${LLM_BACKEND:-}" = "claude-sub" ]; then
    # The Claude path's model is models.json's role `llm`, never a hard-coded alias.
    CLAUDE_MODEL="${CLAUDE_MODEL:-$(sub_role_model claude-sub llm)}"
    if [ -z "$CLAUDE_MODEL" ]; then
      echo "ERROR: no Claude model for role llm (check ~/agentconfig/claude-config/models.json)"
      exit 1
    fi
    echo "--- backend: claude-sub (model $CLAUDE_MODEL)"
    # Hosted as its OWN named background Remote Control session ("Jobs scan
    # <date>", visible in the Claude app / claude.ai/code) so the digest is
    # readable like an OpenCode session was — same pattern as dev-team's
    # nightly.sh. JOBS_SCAN_RC=0 (or a failed start) falls back to headless -p.
    SESSION_NAME="Jobs scan $TODAY"
    SENTINEL="$LOG_DIR/.done-$TODAY.flag"
    DIGEST="$LOG_DIR/$TODAY.digest.md"
    rm -f "$SENTINEL" "$DIGEST"
    BG_ID=""
    if [ "${JOBS_SCAN_RC:-1}" != "0" ]; then
      UNATTENDED_NOTE="This is a scheduled, unattended run: nobody will answer a question. Never stop to wait for input or approval; finish with the digest as your final message."
      # Start from the repo: a --bg session refuses an untrusted folder.
      OUT=$("$CLAUDE_CLI" --bg --remote-control "$SESSION_NAME" -n "$SESSION_NAME" \
        --model "$CLAUDE_MODEL" --permission-mode bypassPermissions \
        --disallowedTools=AskUserQuestion,EnterPlanMode,ExitPlanMode \
        --append-system-prompt="$UNATTENDED_NOTE" \
        "Use the jobs-scan skill. $PROMPT When finished, write the final digest text to $DIGEST, then create an empty file at $SENTINEL, using your Bash tool." 2>&1)
      BG_ID=$(printf '%s\n' "$OUT" | sed -nE 's/.*backgrounded · ([0-9a-f]+).*/\1/p' | head -1)
    fi
    if [ -n "$BG_ID" ]; then
      echo "--- session '$SESSION_NAME' id=$BG_ID"
      waited=0; settled=0
      while [ ! -f "$SENTINEL" ] && [ "$waited" -lt 3600 ]; do
        sleep 10; waited=$((waited + 10))
        st=$("$CLAUDE_CLI" agents --json 2>/dev/null | python3 -c '
import json, sys
for a in json.load(sys.stdin):
    if a.get("id") == sys.argv[1]:
        print(a.get("state") or ""); break
' "$BG_ID" 2>/dev/null)
        [ -z "$st" ] && break
        if [ "$st" = "done" ]; then settled=$((settled + 1)); else settled=0; fi
        [ "$settled" -ge 3 ] && break
      done
      # `claude logs` is a TUI dump (escape codes); the digest file is the readable copy.
      if [ -s "$DIGEST" ]; then cat "$DIGEST"; else echo "(no digest file written; open session '$SESSION_NAME' in the Claude app)"; fi
      if [ ! -f "$SENTINEL" ] && [ "$settled" -lt 3 ]; then
        echo "ERROR: session $BG_ID did not finish in ${waited}s; stopping it"
        "$CLAUDE_CLI" stop "$BG_ID" 2>&1
        RUN_FAIL=1
      fi
    else
      echo "--- session start failed or disabled, running headless: $(printf '%s' "${OUT:-}" | tail -1)"
      "$CLAUDE_CLI" -p "Use the jobs-scan skill. $PROMPT" \
        --model "$CLAUDE_MODEL" --permission-mode bypassPermissions
    fi
  else
    opencode run "${MODEL_ARGS[@]}" --title "Jobs scan $TODAY" --auto "$PROMPT"
  fi
  [ "${RUN_FAIL:-0}" = 0 ]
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
