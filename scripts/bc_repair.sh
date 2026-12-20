#!/bin/zsh
# browser-control wedge repair — run by any agent when Chrome automation wedges.
#
# Recovery chain (in order): probe → relay restart → probe → human handoff.
# The final extension-reload step is HUMAN-ONLY by design: Chromium forbids
# debugging another extension and chrome:// pages, so no agent can do it.
#
# Usage: ./scripts/bc_repair.sh     → exit 0 = healthy/recovered, exit 1 = needs human

if [ -n "${ANTIGRAVITY_AGENT:-}" ] || [ "${LLM_BACKEND:-}" = "claude-sub" ] || [ -n "${CLAUDECODE:-}" ]; then
  echo "host uses native browser control (Antigravity/Claude) — OpenCode browser-control relay repair is skipped"
  exit 0
fi

probe='return 1'
prox() {
  browser-control execute "$probe" --json 2>/dev/null \
    | python3 -c "
import json,sys
raw=sys.stdin.read()
d=json.loads(raw[raw.find('{'):]) if '{' in raw else {}
print('ok' if d.get('ok') else 'bad')" 2>/dev/null || echo bad
}

if [ "$(prox)" = "ok" ]; then
  echo "relay healthy — no repair needed"
  return 0 2>/dev/null || exit 0
fi

echo "relay wedged — restarting (tabs preserved; resets JS state/snapshot refs)"
browser-control relay restart >/dev/null 2>&1 || true
sleep 6

if [ "$(prox)" = "ok" ]; then
  echo "recovered after relay restart"
  exit 0
fi

echo "RESTART FAILED (hanging drain keeps the old relay alive)."
echo "HUMAN STEP REQUIRED:"
echo "  1. chrome://extensions → Browser Control → Reload"
echo "  2. Click the Browser Control toolbar button on any LinkedIn tab (re-attach)"
echo "  3. Re-run this script — it should print 'relay healthy'."
exit 1
