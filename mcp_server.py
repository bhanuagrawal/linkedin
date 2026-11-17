"""Outreach MCP server — expose the LinkedIn outreach pipeline to any MCP client.

Design:
- Privacy: allowlist (`config.json mcp.expose`) + stdio transport by default.
- Atomic tools: callers get the pipeline, not bypass-able internals.
- Live output, three ways:
    1. progress notifications (`notifications/progress`) while `outreach_run` runs
    2. logging notifications (`notifications/message`) for the same events
    3. `outreach_start` + `outreach_poll` — non-blocking, chat-renderable: the
       client/agent prints each poll's new lines, so progress shows up in ANY
       chat UI even if it ignores MCP progress.
- Playbook: shipped as an MCP prompt (`outreach_workflow`) so clients without a
  skill system still get the rules; `.agents/skills/linkedin-outreach/SKILL.md`
  is the same content for CLIs that support skills.

Run:  outreach-mcp            (console script, stdio)
      python -m mcp_server
"""
import json
import threading

from mcp.server.mcpserver import Context, MCPServer

from core import CFG, Ledger, ledger_path, state_dir

EXPOSE = set(CFG.get("mcp", {}).get("expose", ["outreach_run", "outreach_status", "shorten_link", "verify_sent", "send_one_time_request", "send_all_invites"]))
ALLOW_START = CFG.get("mcp", {}).get("allow_start", True)

server = MCPServer(
    name="outreach",
    instructions=(
        "LinkedIn outreach for one job link: fetch → fit-check → find referral people → "
        "pick → draft connect notes → STAGE them. The separate send_all_invites tool "
        "batch-sends the staged queue ONLY after one explicit user approval "
        "(confirm=true); send_one_time_request sends exactly one confirmed request. "
        "Statuses: staged | needs_approval | no_fit | inactive | no_candidates | error. "
        "For live progress in chat, prefer outreach_start + outreach_poll, or read the run log."))

# In-process registry of background runs (per server session)
_RUNS: dict[str, dict] = {}

PLAYBOOK = """LinkedIn outreach workflow (house rules)

1. outreach_run(job_url, steering?) — atomic; returns a JSON status.
   Use outreach_start + outreach_poll when you want live progress echoed in chat.
2. Fit rules: android/mobile/kotlin preferred; skip junior/intern/fresher,
   flutter/react-native-only, ios-only, bpo/analyst/PM/security roles.
3. Notes (enforced in code): 120-300 chars, open 'Hi {FirstName},', lead with the
   stack the role wants (never years first), include the da.gd short link AND the
   portfolio, referral/consideration ask, no self-labels ('strong fit').
4. Dedupe is authoritative: people in the ledger/state are never re-contacted.
5. steering: freeform special asks ('exclude Pooja', 'prefer Bengaluru'). Named
   exclusions are hard-dropped in code before the picker sees the list.
6. Workflow runs never send invites by themselves. After staging, show every
   name + drafted note, get ONE explicit user approval ('approved'), then
   send_all_invites(confirm=true) clicks Send for the whole batch at once.
   send_one_time_request is only for one explicitly confirmed request.

When a tool returns a parser error:
  a. read the fixture at state/fixtures/<parser>-<ts>.json
  b. rewrite parsers/<parser>_vN.py (pure function parse(input), re/json only)
  c. run:  python -m mcp_server --check <parser>      (contract test vs the fixture)
  d. promote in parsers/active.json and commit
Read the run log at state/runs/<run_id>.log for the authoritative step record."""


# ---------------------------------------------------------------- helpers ---
def _run_log_path(run_id: str):
    return state_dir() / "runs" / f"{run_id}.log"


def _result_path(run_id: str):
    return state_dir() / "runs" / f"{run_id}.json"


def _emit_bridge(ctx, anyio):
    """on_event callable usable from the pipeline worker thread."""
    counter = {"n": 0}

    def on_event(msg: str) -> None:
        counter["n"] += 1
        if anyio is None or ctx is None:
            return
        try:
            anyio.from_thread.run(ctx.report_progress, float(counter["n"]), None, msg)
        except Exception:
            pass
        try:
            anyio.from_thread.run(ctx.log, "info", msg)   # notifications/message
        except Exception:
            pass

    return on_event


# ------------------------------------------------------------------ tools ---
if "outreach_run" in EXPOSE:
    @server.tool()
    async def outreach_run(job_url: str, steering: str = "", ctx: Context = None) -> str:
        """Run the full outreach pipeline (blocking) for one LinkedIn job URL.
        Emits progress + log notifications while it runs; also writes
        state/runs/<run_id>.log. Returns JSON: status, staged/drafts, run_id."""
        import anyio
        from pipeline_headless import run_pipeline
        try:
            on_event = _emit_bridge(ctx, anyio)
            result = await anyio.to_thread.run_sync(run_pipeline, job_url, steering, on_event)
            return json.dumps(result)
        except Exception as e:
            return json.dumps({"status": "error", "detail": str(e)[:300]})


if ALLOW_START and "outreach_start" in EXPOSE:
    @server.tool()
    async def outreach_start(job_url: str, steering: str = "") -> str:
        """Start the pipeline in the background and return {run_id} immediately.
        Poll with outreach_poll to stream progress into chat. Use this when the
        client does not render MCP progress notifications."""
        from pipeline_headless import run_pipeline

        run_id = f"{__import__('datetime').datetime.now().strftime('%Y%m%d-%H%M%S')}-{abs(hash(job_url)) % 10000:04d}"

        def _work():
            try:
                run_pipeline(job_url, steering, None, run_id=run_id)
            except Exception as e:
                try:
                    _run_log_path(run_id).open("a").write(f"[error] {e}\n")
                except Exception:
                    pass

        t = threading.Thread(target=_work, daemon=True)
        _RUNS[run_id] = {"thread": t, "job_url": job_url}
        t.start()
        return json.dumps({"run_id": run_id, "log": str(_run_log_path(run_id)),
                           "poll": "outreach_poll(run_id, since_line)"})


if ALLOW_START and "outreach_poll" in EXPOSE:
    @server.tool()
    async def outreach_poll(run_id: str, since_line: int = 0, ctx: Context = None) -> str:
        """Return new log lines for a background run (and the final result once done).
        Print the lines in chat to show live progress. Returns
        {lines, next_line, done, status?, result?}."""
        log = _run_log_path(run_id)
        lines = log.read_text().splitlines() if log.exists() else []
        new = lines[since_line:]
        out: dict = {"lines": new, "next_line": len(lines), "done": False}
        if any(l.startswith("[") and "done: " in l for l in lines) or not _RUNS.get(run_id, {}).get("thread", threading.current_thread()).is_alive():
            res = _result_path(run_id)
            out["done"] = True
            if res.exists():
                try:
                    out["result"] = json.loads(res.read_text())
                    out["status"] = out["result"].get("status")
                except Exception:
                    pass
        return json.dumps(out)


if "outreach_status" in EXPOSE:
    @server.tool()
    def outreach_status() -> str:
        """Read-only: current STAGED rows (manual send queue) from the ledger."""
        return json.dumps({"staged": Ledger(CFG["paths"]["ledger"]).staged(),
                           "ledger": str(ledger_path())})


if "shorten_link" in EXPOSE:
    @server.tool()
    def shorten_link(url: str) -> str:
        """Shorten a URL via da.gd (instant 301, no interstitial); is.gd fallback.
        House rule: da.gd in outreach notes; never tinyurl."""
        import shorten
        try:
            return json.dumps({"short": shorten.shorten(url)})
        except Exception as e:
            return json.dumps({"error": str(e)[:200]})


if "prepare_invites" in EXPOSE:
    @server.tool()
    def prepare_invites(limit: int = 5, rerun_prepared: bool = False) -> str:
        """Open one Chrome tab per STAGED person with the connect note PRE-FILLED,
        stopping at the Send button (the human clicks Send). Skips rows whose note
        fails the house evals, and rows already prepared. Returns a report."""
        import prepare as _prep
        try:
            return json.dumps(_prep.prepare(limit=limit, rerun_prepared=rerun_prepared))
        except Exception as e:
            return json.dumps({"error": str(e)[:250]})


if "send_one_time_request" in EXPOSE:
    @server.tool()
    def send_one_time_request(profile_url: str, note: str, confirm: bool = False) -> str:
        """Send exactly one explicitly confirmed LinkedIn invite without workflow state."""
        import prepare as _prep
        return json.dumps(_prep.send_one_time_request(profile_url, note, confirm))


if "send_all_invites" in EXPOSE:
    @server.tool()
    def send_all_invites(confirm: bool = False, job_id: str = "") -> str:
        """One-batch send of staged LinkedIn invites. Call confirm=false first:
        returns every name + drafted note awaiting a single user approval. Scope
        the batch to one run with job_id (the job id) — otherwise the whole
        staged backlog is the batch. Confirm=true then clicks Send for the whole
        batch in one pass — in the open pre-filled tabs, re-opening + re-filling
        where no live tab exists."""
        import prepare as _prep
        try:
            return json.dumps(_prep.send_all(confirm=confirm, job_id=job_id))
        except Exception as e:
            return json.dumps({"error": str(e)[:250]})


if "verify_sent" in EXPOSE:
    @server.tool()
    def verify_sent() -> str:
        """Read-only: reconcile STAGED rows against LinkedIn sent-invitations page."""
        from scrape import sent_page_text
        from stage import reconcile
        staged = Ledger(CFG["paths"]["ledger"]).staged()
        if not staged:
            return json.dumps({"reconciled": []})
        try:
            return json.dumps({"reconciled": reconcile(staged, sent_page_text())})
        except Exception as e:
            return json.dumps({"error": str(e)[:200]})


# ---------------------------------------------------------------- prompts ---
@server.prompt()
def outreach_workflow() -> str:
    """The outreach playbook: flow, house rules, steering, and the parser repair procedure."""
    return PLAYBOOK


# ------------------------------------------------------------------- main ---
def _check(parser_name: str) -> int:
    """Contract-test the active parser against its most recent fixture (repair workflow)."""
    import parsers
    code, report = parsers.check_fixture(parser_name)
    print(report)
    return code


def main() -> None:
    import sys
    if len(sys.argv) > 2 and sys.argv[1] == "--check":
        raise SystemExit(_check(sys.argv[2]))
    server.run(transport=CFG.get("mcp", {}).get("transport", "stdio"))


if __name__ == "__main__":
    main()
