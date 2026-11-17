"""Application-email channel — a parallel queue next to the LinkedIn ledger.

House rules carry over: the pipeline only STAGES (status ⬜ STAGED);
`prepare_emails` opens Gmail compose tabs pre-filled (to/subject/body) and the
HUMAN clicks Send. `email-sent <to>` marks a row SENT. Evals gate every draft.

Compose URL: Gmail web compose with auto-filled to/su/body — no account writes
beyond what the logged-in user manually confirms.
"""
import json
import re
import urllib.parse
from datetime import date
from pathlib import Path

from core import CFG, state_dir, git_commit, agent_config, make_llm, render_agent_prompt

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_ASSET_RE = re.compile(r"\.(png|jpg|jpeg|gif|svg|webp|css|js)$", re.I)
_NON_PERSONAL = ("example.", "yourname", "user@", "email.com", "@sentry",
                 "noreply", "no-reply", "donotreply", "linkedin.com", "github.io")


def emails_in_text(text: str) -> list[str]:
    """Application-relevant addresses from post/JD text, ordered, deduped."""
    out: list[str] = []
    for raw in EMAIL_RE.findall(text or ""):
        e = raw.strip().strip(".,;:<>").lower()
        if _ASSET_RE.search(e) or any(t in e for t in _NON_PERSONAL):
            continue
        if e not in out:
            out.append(e)
    return out


class EmailQueue:
    """Append-only markdown queue at state/email_queue.md."""

    ROW_RE = re.compile(r"^\| 20\d\d-\d\d-\d\d \|")

    def __init__(self):
        self.path = state_dir() / "email_queue.md"
        if not self.path.exists():
            self.path.write_text(
                "# Email queue — STAGED rows await manual send (Gmail compose tab); "
                "verify manually then `email-sent <address>`.\n\n"
                "| Date | Company | Role | To | Subject | Draft | Status | Check |\n"
                "|------|---------|------|----|---------|-------|--------|-------|\n")

    def append(self, company: str, role: str, to: str, subject: str, body: str,
               status: str = "STAGED — awaiting manual send") -> None:
        row = (f"| {date.today().isoformat()} | {company} | {role} | {to} | {subject} "
               f"| {body.replace(chr(10), ' ¶ ')} | {status} | ⬜ |")
        lines = self.path.read_text().splitlines()
        at = max((i for i, l in enumerate(lines) if self.ROW_RE.match(l)), default=-1)
        lines.insert(at + 1, row)
        self.path.write_text("\n".join(lines) + "\n")

    def _rows(self) -> list[dict]:
        rows = []
        for line in self.path.read_text().splitlines():
            if not line.startswith("| 20"):
                continue
            c = [x.strip() for x in line.split("|")]
            if len(c) < 9:
                continue
            rows.append({"date": c[1], "company": c[2], "role": c[3], "to": c[4],
                         "subject": c[5], "draft": c[6], "status": c[7], "check": c[8]})
        return rows

    def queued(self) -> list[dict]:
        return [r for r in self._rows() if " STAGED " in f" {r['status']} ".replace("STAGED —", "STAGED")
                or r["status"].startswith("STAGED")]

    def mark_sent(self, to: str) -> bool:
        lines = self.path.read_text().splitlines()
        hit = False
        for i, line in enumerate(lines):
            if line.startswith("| 20") and " STAGED " in line.replace("|", " ") and to.lower() in line.lower():
                lines[i] = re.sub(r"(STAGED[^|]*)\|", " SENT — verified |", line, count=1)
                hit = True
        if hit:
            self.path.write_text("\n".join(lines) + "\n")
        return hit


def stage_email(company: str, role: str, to: str, subject: str, body: str) -> str:
    """Queue one STAGED email + git commit. Ceiling — sending is human."""
    EmailQueue().append(company, role, to, subject, body)
    committed = git_commit(f"outreach: stage application email → {to} — {company} (manual send queue)")
    return f"email queued → {to} | committed={committed}"


def _agent():
    from agents import Agent, ModelSettings
    cfg = agent_config("email")
    llm = make_llm(cfg.get("model_key", "worker_model"))
    return Agent(
        name=cfg["name"], model=llm,
        model_settings=ModelSettings(
            temperature=CFG["llm"].get("temperature", {}).get(cfg.get("temperature_key", "draft"), 0.4),
            max_tokens=CFG["llm"].get("max_tokens")),
        instructions=render_agent_prompt(
            "email",
            max_subject=CFG["email"].get("max_subject", 70),
            min_body_chars=CFG["email"].get("min_body_chars", 200),
            max_body_chars=CFG["email"].get("max_body_chars", 1200),
            portfolio=CFG["note"]["portfolio"],
            profile_name=CFG["profile"]["name"],
            sender_years=CFG["profile"].get("years", 9)),
    )


def _run_agent(agent, prompt: str, max_turns: int = 4):
    import asyncio
    from agents import Runner
    return asyncio.run(Runner.run(agent, prompt, max_turns=max_turns))


def draft_application_email(req: dict, to: str, job_link: str,
                            require_job_link: bool = True, emit=None) -> dict:
    """LLM subject+body with eval retries. Returns {subject, body} or {errors}.

    require_job_link=False for post-located routes where no LinkedIn JD exists
    (the eval skips its da.gd gate; portfolio stays mandatory).
    """
    from evals import eval_email
    cfg = agent_config("email")
    agent = _agent()
    ask = (f"ROLE: {req.get('title', '')} @ {req.get('company', '')} ({req.get('location', '')})\n"
           f"TO: {to}\n"
           f"Job link to include: {job_link or '(none — omit any job link)'}\n"
           f"Portfolio to include: https://{CFG['note']['portfolio']}\n"
           f"{'' if job_link else 'No job link exists — write it as a general application note without one.'}\n"
           "Draft the email now.")
    errs: list[str] = []
    payload = None
    for attempt in range(int(CFG["email"].get("retries", 2)) + 1):
        res = _run_agent(agent, ask + (f"\nPrevious attempt failed evals: {errs}. Fix them."
                                       if errs else ""),
                         max_turns=cfg.get("max_turns", 4))
        try:
            payload = json.loads((res.final_output or "").strip().strip("`"))
        except Exception:
            payload = None
        if isinstance(payload, dict) and payload.get("subject") and payload.get("body"):
            errs = eval_email(payload["subject"], payload["body"],
                              require_job_link=require_job_link)
            if not errs:
                return {"subject": payload["subject"].strip(), "body": payload["body"].strip()}
        if emit:
            emit(f"email: attempt {attempt + 1} failed evals — {errs}")
    return {"errors": errs or ["unparseable LLM output"], "last": payload}


def prepare_emails(limit: int | None = None) -> dict:
    """Open a Gmail compose tab per STAGED email; to/subject/body pre-filled."""
    limit = limit or int(CFG.get("email", {}).get("prepare_limit", 3))
    rows = EmailQueue().queued()
    url_tpl = CFG["email"]["compose_url"]
    report = {"prepared": [], "skipped": [], "errors": []}
    from scrape import Browser
    b = Browser()
    try:
        for r in rows:
            if len(report["prepared"]) >= limit:
                break
            body = r["draft"].replace(" ¶ ", "\n")
            url = (url_tpl
                   .replace("{to}", urllib.parse.quote(r["to"], safe=""))
                   .replace("{su}", urllib.parse.quote(r["subject"], safe=""))
                   .replace("{body}", urllib.parse.quote(body, safe="")))
            try:
                page = b.new_tab()
                page.goto(url, wait_until="domcontentloaded", timeout=45000)
                page.wait_for_timeout(2500)
                box = page.locator('input[type="email"], input[aria-label="To recipients"], '
                                   'input[name="to"]').first
                filled = False
                val = False
                if box.count():
                    val = (box.input_value() or "").lower().find(r["to"].lower()) >= 0
                chips = page.locator('span[email], span[data-hovercard-id]').all_inner_texts()
                chips.extend(page.evaluate(
                    "() => [...document.querySelectorAll('span[email]')].map(e => e.getAttribute('email'))"))
                filled = filled or val or any(
                    r["to"].lower() in (c + "").lower() for c in chips)
                if not filled:
                    report["errors"].append({"to": r["to"], "reason": "compose did not pre-fill (not logged in?)"})
                    page.close()
                    continue
                report["prepared"].append(r["to"])
            except Exception as e:
                report["errors"].append({"to": r["to"], "reason": str(e)[:90]})
    finally:
        b.detach()
    report["next"] = "Click Send in each Gmail tab. Then: python -m cli email-sent <address>"
    return report
