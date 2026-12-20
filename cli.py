"""Outreach CLI — run the pipeline directly (no MCP required).

Coding agents drive this. Every run streams timestamped step lines to stdout AND
appends them to state/runs/<run_id>.log, so a caller can either read the terminal
output or tail the log to keep the user updated.

python -m cli start <url> [--steer "..."] [--force-fit]
                                            → background run; prints {run_id, log}
python -m cli poll <run_id> [since_line]    → new log lines + {next_line, done, status}
python -m cli pipeline <url> [--steer "..."] [--force-fit]
                                            → blocking run, live stdout
      --force-fit = explicit user-authorized exception: run even if the fit gate
      rejects the posting (recorded as fit_exception on the result). Off by default.
python -m cli intake <url>                  → dry-run: print the intake plan for a link
python -m cli prepare [--limit N] [--rerun] → open pre-filled invite tabs (stopped at Send)
python -m cli send-all [--confirm]         → preview the staged batch; after ONE explicit
                                             approval (--confirm) click Send for ALL of it
python -m cli one-time <profile-url> --note "..." --confirm → send exactly one request
python -m cli staged                        → current STAGED rows
python -m cli verify                        → read-only sent-invitations reconciliation
python -m cli close-tabs                    → close leftover invite tabs (Chrome hygiene)
python -m cli emails                        → STAGED application-email rows
python -m cli prepare-emails [--limit N]    → Gmail compose tabs pre-filled (human sends)
python -m cli email-sent <to>               → mark a queued email SENT
python -m cli check <parser>                → contract-test a parser vs its latest fixture
python -m cli resume build --company <slug> → code-based resume: tailor, compile, fit
                                             1 page, gate, file Gmail+Outlook to Drive
python -m cli resume check <file>           → the resume gate (em dashes, POS, dates…)
python -m cli resume gate                   → resume gate contract tests
python -m cli resume variants               → list resume variants + content counts
python -m cli scan                          → standalone past-week scan (utility, no LLM)
python -m cli run <url> / chat              → interactive chat orchestrator (REPL)
python -m cli seed --handles-from <old-ledger.md> [--reqs-from <scan.md>]
python -m cli turn "<message>"              → one chat turn against the persistent session
"""
import asyncio
import json
import sys

from prompt_toolkit import PromptSession
from prompt_toolkit.history import FileHistory

from agents import Runner
from agents.exceptions import MaxTurnsExceeded
from agents.memory import SQLiteSession

from agents_module import build_orchestrator
from core import CFG, Ledger, State, git_commit, HANDLE_RE
from stage import reconcile
from scrape import sent_page_text

WELCOME = """[bold cyan]LinkedIn Outreach — orchestrator[/]
Paste a LinkedIn job URL and I'll run: JD → fit → people → picks → drafts → stage.
You approve before anything is staged. Nothing is ever sent by this tool.
Type /help for commands."""


def _summarize(tool_name: str, result) -> str:
    """One-line summary of a tool's JSON result for live CLI output."""
    import json as _json
    try:
        d = _json.loads(result) if isinstance(result, str) else result
    except Exception:
        return str(result)[:90].replace("\n", " ")
    if not isinstance(d, dict):
        return str(d)[:90]
    if "get_job_details" in tool_name:
        return f"{str(d.get('title', ''))[:50]} @ {d.get('company', '')} — fit: {d.get('fit_drop') or 'ok'}"
    if "get_job_description" in tool_name:
        return f"{len(d.get('description', ''))} chars of JD text"
    if "find_candidates" in tool_name:
        return (f"{len(d.get('candidates', []))} candidates "
                f"({d.get('skipped_known', 0)} already contacted)")
    if "pick_people" in tool_name:
        if d.get("picks"):
            return "picked " + ", ".join(p.get("name", "?") for p in d["picks"])
        return d.get("error", "no picks")
    if "draft_note" in tool_name:
        if d.get("note"):
            return f"{len(d['note'])} chars, evals ✓"
        return f"evals failed: {d.get('errors')}"
    if "stage_note_rows" in tool_name:
        return str(d.get("detail") or d)[:90]
    return str(d)[:90]


def _make_hooks(echo):
    """RunHooks instance that prints live step lines while the orchestrator works."""
    from agents.lifecycle import RunHooks

    class Emitter(RunHooks):
        async def on_tool_start(self, context, agent, tool):
            echo(f"[dim]⚙ {tool.name}…[/]")

        async def on_tool_end(self, context, agent, tool, result):
            echo(f"[dim]✓ {_summarize(tool.name, result)}[/]")

    return Emitter()



def _staged_table() -> str:
    rows = Ledger(CFG["paths"]["ledger"]).staged()
    if not rows:
        return "no STAGED rows"
    return "\n".join(f"• {r['person']} → {r['company']} ({r['role'][:40]})" for r in rows)


def _seed(args) -> None:
    import argparse
    p = argparse.ArgumentParser(prog="seed")
    p.add_argument("--handles-from", required=True)
    p.add_argument("--reqs-from")
    a = p.parse_args(args)
    import re
    state = State(CFG["paths"]["state_dir"])
    handles = set(re.findall(r"in/([a-z0-9-]+)", open(a.handles_from).read()))
    state.mark(state.seen_handles, handles)
    if a.reqs_from:
        reqs = set(re.findall(r"\b4\d{9}\b", open(a.reqs_from).read()))
        state.mark(state.seen_reqs, reqs)
    print(f"seeded: {len(handles)} handles" + (f", {len(reqs)} reqs" if a.reqs_from else ""))


def _verify() -> None:
    staged = Ledger(CFG["paths"]["ledger"]).staged()
    if not staged:
        print("no STAGED rows")
        return
    text = sent_page_text()
    handle_by_person = {}
    for row in staged:
        h = HANDLE_RE.search(row.get("url") or "")
        if h:
            handle_by_person[row["person"]] = h.group(1)
    for r in reconcile(staged, text):
        print(("✅ SENT " if r["sent"] else "⬜ not yet ") + f"— {r['name']} → {r['company']}")
        if r["sent"]:
            Ledger(CFG["paths"]["ledger"]).mark_sent(r["person"])
        else:
            # Verify proved the earlier send attempt never landed — clear the
            # prepared-state guard ("sent"/"sent_unverified") so a later
            # explicitly-approved batch may re-send this row.
            import prepare as _prep
            prep = _prep._load_state()
            handle = handle_by_person.get(r["person"])
            if handle and prep.get(handle, {}).get("status") in ("sent", "sent_unverified"):
                prep.pop(handle, None)
                _prep._save_state(prep)
    print("(read-only scan complete; ledger updated where SENT found)")


def _scan() -> None:
    from scrape import scan_jobs
    from evals import fit_title
    from core import State
    state = State(CFG["paths"]["state_dir"])
    seen = state.ids()
    fresh = [j for j in scan_jobs() if j["id"] not in seen and not fit_title(j["title"])]
    print(f"{len(fresh)} fresh fitting reqs:")
    for j in fresh:
        print(f"  [{j['posted']}] {j['title'][:60]} @ {j['company']} — {j['location']} ({j['id']})")


def _split_url_steer(args: list[str]) -> tuple[str, str, bool]:
    """Parse `<url> [--steer "..."] [--force-fit]` (bare trailing words also steer).

    --force-fit is the explicit user-authorized exception: run the flow even if
    the fit gate rejects the posting. Off unless the caller passes it.
    """
    url, steering, force_fit, i = "", "", False, 0
    while i < len(args):
        if args[i] == "--steer" and i + 1 < len(args):
            steering = args[i + 1]
            i += 2
        elif args[i] == "--force-fit":
            force_fit = True
            i += 1
        elif not url:
            url = args[i]
            i += 1
        else:
            steering = (steering + " " + args[i]).strip()
            i += 1
    if not url:
        raise SystemExit('usage: cli {pipeline|start} <linkedin-job-url> '
                         '[--steer "..."] [--force-fit]')
    return url, steering, force_fit


def _stream(msg: str) -> None:
    """Live step line — timestamped, flushed, so a tailing agent sees it now."""
    from datetime import datetime
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


def _pipeline(url: str, steering: str, force_fit: bool = False) -> None:
    """Blocking run with live step logs on stdout (terminals / long timeouts)."""
    from pipeline_headless import run_pipeline
    print(f"outreach: {url}" + (f" — steering: {steering}" if steering else "")
          + (" [force-fit: fit gate overridden]" if force_fit else ""), flush=True)
    result = run_pipeline(url, steering, _stream, force_fit=force_fit)
    print(json.dumps(result, ensure_ascii=False, indent=1), flush=True)


def _start(url: str, steering: str, force_fit: bool = False) -> None:
    """Spawn the pipeline detached; print run_id + log path immediately.

    The caller polls with `cli poll <run_id>` and pastes new lines to the user.
    """
    import subprocess
    from core import state_dir
    from pipeline_headless import _run_id
    run_id = _run_id(url)
    runs = state_dir() / "runs"
    runs.mkdir(parents=True, exist_ok=True)
    args = [sys.executable, "-m", "cli", "_work", url, "--run-id", run_id]
    if steering:
        args += ["--steer", steering]
    if force_fit:
        args += ["--force-fit"]
    with open(runs / f"{run_id}.out", "ab") as fh:
        subprocess.Popen(args, stdout=fh, stderr=subprocess.STDOUT,
                         stdin=subprocess.DEVNULL, start_new_session=True)
    print(json.dumps({"run_id": run_id, "log": str(runs / f"{run_id}.log"),
                      "poll": f"{sys.executable} -m cli poll {run_id} 0"}), flush=True)


def _work(url: str, run_id: str, steering: str, force_fit: bool = False) -> None:
    """Background worker entry (spawned by `start`); writes the run log."""
    try:
        from pipeline_headless import run_pipeline
        run_pipeline(url, steering, _stream, run_id=run_id, force_fit=force_fit)
    except Exception as e:
        # import/spawn-level failure — still drop a terminal result so poll ends
        from core import state_dir
        runs = state_dir() / "runs"
        runs.mkdir(parents=True, exist_ok=True)
        (runs / f"{run_id}.log").open("a").write(f"[error] {str(e)[:200]}\n")
        (runs / f"{run_id}.json").write_text(
            json.dumps({"status": "error", "detail": str(e)[:300]}))


def _poll(run_id: str, since: int) -> None:
    """Print new log lines for a run, then a JSON tail: {next_line, done, status, result}."""
    from core import state_dir
    runs = state_dir() / "runs"
    log, res = runs / f"{run_id}.log", runs / f"{run_id}.json"
    lines = log.read_text().splitlines() if log.exists() else []
    for line in lines[since:]:
        print(line, flush=True)
    done = res.exists()
    tail: dict = {"next_line": len(lines), "done": done}
    if done:
        try:
            tail["result"] = json.loads(res.read_text())
            tail["status"] = tail["result"].get("status")
        except Exception:
            pass
    print(json.dumps(tail, ensure_ascii=False), flush=True)


def _prepare(limit: int, rerun: bool, job_id: str = "") -> None:
    import prepare as _prep
    print(json.dumps(_prep.prepare(limit=limit, rerun_prepared=rerun, job_id=job_id),
                     ensure_ascii=False, indent=1))


def _check(name: str) -> None:
    if name == "gate":
        from evals import check_gate
        fails = check_gate()
        for f in fails:
            print(f"FAIL {f}")
        print(f"gate contract: {'FAIL' if fails else 'PASS'} ({len(fails)} failures)")
        raise SystemExit(1 if fails else 0)
    import parsers
    code, report = parsers.check_fixture(name)
    print(report)
    raise SystemExit(code)


async def _turn(message: str) -> None:
    from rich.console import Console
    from rich.markdown import Markdown
    from agents_module import build_orchestrator
    console = Console()
    agent = build_orchestrator()
    session = SQLiteSession("outreach", str((State(CFG["paths"]["state_dir"]).dir / "sessions.db")))
    res = await Runner.run(agent, message, session=session,
                           hooks=_make_hooks(console.print),
                           max_turns=__import__("core").agent_config("orchestrator").get("max_turns", 25))
    console.print(Markdown((res.final_output or "(no output)").strip()))


def main() -> None:
    cmd = sys.argv[1] if len(sys.argv) > 1 else "chat"
    if cmd == "turn":
        asyncio.run(_turn(" ".join(sys.argv[2:])))
        return
    if cmd == "seed":
        _seed(sys.argv[2:])
        return
    if cmd == "verify":
        _verify()
        return
    if cmd == "close-tabs":
        import os as _os
        import prepare as _prep
        from browser_host import uses_browser_control as _uses_bc
        session = ""
        if _uses_bc():
            try:
                session = (_os.environ.get("BROWSER_CONTROL_SESSION")
                           or _prep.CFG["browser"].get("session", "")
                           or _prep._discover_browser_control_session())
            except Exception:
                session = ""
        print(json.dumps(_prep.close_invite_tabs(session), ensure_ascii=False, indent=1))
        return
    if cmd == "intake":
        from intake import decide, describe
        plan = decide(sys.argv[2])
        print(describe(plan))
        print(json.dumps(plan, ensure_ascii=False, indent=1))
        return
    if cmd == "emails":
        from emails import EmailQueue
        rows = EmailQueue().queued()
        print("\n".join(f"• {r['to']} → {r['company']} ({r['subject'][:48]})" for r in rows) or "no STAGED emails")
        return
    if cmd == "prepare-emails":
        from emails import prepare_emails
        args = sys.argv[2:]
        limit = 3
        i = 0
        while i < len(args):
            if args[i] == "--limit":
                limit, i = int(args[i + 1]), i + 2
            else:
                i += 1
        print(json.dumps(prepare_emails(limit), ensure_ascii=False, indent=1))
        return
    if cmd == "email-sent":
        from emails import EmailQueue
        to = sys.argv[2]
        print("✅ SENT" if EmailQueue().mark_sent(to) else "no STAGED row for that address")
        return
    if cmd == "resume":
        from resume import main as resume_main
        resume_main(sys.argv[2:])
        return
    if cmd == "scan":
        _scan()
        return
    if cmd == "pipeline":
        _pipeline(*_split_url_steer(sys.argv[2:]))
        return
    if cmd == "start":
        _start(*_split_url_steer(sys.argv[2:]))
        return
    if cmd == "_work":
        args = sys.argv[2:]
        url, run_id, steering, force_fit, i = args[0], "", "", False, 1
        while i < len(args):
            if args[i] == "--run-id":
                run_id, i = args[i + 1], i + 2
            elif args[i] == "--steer":
                steering, i = args[i + 1], i + 2
            elif args[i] == "--force-fit":
                force_fit, i = True, i + 1
            else:
                i += 1
        _work(url, run_id, steering, force_fit)
        return
    if cmd == "poll":
        _poll(sys.argv[2], int(sys.argv[3]) if len(sys.argv) > 3 else 0)
        return
    if cmd == "prepare":
        args, limit, rerun, job_id, i = sys.argv[2:], 50, False, "", 0
        while i < len(args):
            if args[i] == "--limit":
                limit, i = int(args[i + 1]), i + 2
            elif args[i] in ("--rerun", "--rerun-prepared"):
                rerun, i = True, i + 1
            elif args[i] == "--job-id":
                job_id, i = args[i + 1], i + 2
            else:
                i += 1
        _prepare(limit, rerun, job_id)
        return
    if cmd == "send-all":
        import prepare as _prep
        confirm, job_id, i = False, "", 0
        a = sys.argv[2:]
        while i < len(a):
            if a[i] == "--job-id" and i + 1 < len(a):
                job_id, i = a[i + 1], i + 2
            elif a[i] == "--confirm":
                confirm, i = True, i + 1
            else:
                i += 1
        print(json.dumps(_prep.send_all(confirm=confirm, job_id=job_id),
                         ensure_ascii=False, indent=1))
        return
    if cmd == "one-time":
        args = sys.argv[2:]
        if not args:
            raise SystemExit('usage: cli one-time <linkedin-profile-url> --note "..." --confirm')
        profile_url, note, confirm, i = args[0], "", False, 1
        while i < len(args):
            if args[i] == "--note" and i + 1 < len(args):
                note, i = args[i + 1], i + 2
            elif args[i] == "--confirm":
                confirm, i = True, i + 1
            else:
                i += 1
        import prepare as _prep
        print(json.dumps(_prep.send_one_time_request(profile_url, note, confirm), ensure_ascii=False, indent=1))
        return
    if cmd == "staged":
        print(_staged_table())
        return
    if cmd == "check":
        _check(sys.argv[2])
        return
    if cmd != "chat" and cmd != "run":
        print(__doc__)
        return

    from rich.console import Console
    from rich.markdown import Markdown
    console = Console()
    print(WELCOME)

    agent = build_orchestrator()
    session = SQLiteSession("outreach", str((State(CFG["paths"]["state_dir"]).dir / "sessions.db")))
    initial = " ".join(sys.argv[2:]) if cmd == "run" and len(sys.argv) > 2 else ""

    hist = (State(CFG["paths"]["state_dir"]).dir / "cli-history")
    ps = PromptSession(history=FileHistory(str(hist)))
    pending = initial

    async def loop():
        nonlocal pending
        while True:
            try:
                user = await asyncio.to_thread(
                    ps.prompt, "you› ") if pending == "" else pending
            except (EOFError, KeyboardInterrupt):
                break
            if pending:
                pending = ""
                print(f"you› {user}")
            user = user.strip()
            if not user:
                continue
            if user in {"/exit", "exit", "quit"}:
                break
            if user == "/staged":
                console.print(_staged_table())
                continue
            if user == "/help":
                console.print("/staged /exit | paste a job link | plain chat steers the flow")
                continue
            console.print("[dim]… orchestrator working[/]")
            try:
                res = await Runner.run(
                    agent, user, session=session,
                    hooks=_make_hooks(console.print),
                    max_turns=__import__("core").agent_config("orchestrator").get("max_turns", 25))
                out = (res.final_output or "").strip()
                console.print(Markdown(out or "(no output)"))
            except MaxTurnsExceeded:
                console.print("[red]hit max turns — type 'continue' to resume[/]")
            except Exception as e:
                console.print(f"[red]error:[/] {e}")

    try:
        asyncio.run(loop())
    finally:
        git_commit("chat session ended")


if __name__ == "__main__":
    main()
