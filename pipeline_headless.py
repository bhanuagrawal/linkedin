"""Headless pipeline — same flow as the chat agent, no conversation.

Used by the MCP server (cross-process callers). Deterministic sequence with
worker-LLM judgment at pick/draft; code evals gate everything.

Emits progress via `on_event(msg)` (optional) and ALWAYS writes a per-run log to
state/runs/<run_id>.log. The run_id is returned in every result.

Status contract (machine-readable):
  staged          — notes written to ledger (send is still human-only)
  needs_approval  — mcp.auto_stage=false and drafts are ready
  no_fit          — req failed the fit filter (reason included)
  inactive        — posting looks closed
  no_candidates   — zero fresh candidates after dedupe
  error           — anything failed (detail included)
"""
import asyncio
import json
import re
from datetime import datetime

from core import (ROOT, CFG, Ledger, RunLog, State, agent_config, git_commit, make_llm,
                  parse_job_url, greenhouse_job, zoho_job, clanx_job, person_type,
                  render_agent_prompt,
                  extract_json)
from evals import eval_note
import posts
import intake
import emails
from emails import emails_in_text
from scrape import fetch_job, search_people
from stage import stage_rows
import shorten as _short


def _picker():
    """Fresh agent + fresh client per call. Sharing one AsyncOpenAI client across
    asyncio.run() loops causes 'Event loop is closed' (pool bound to dead loop)."""
    from agents import Agent, ModelSettings
    cfg = agent_config("picker")
    llm = make_llm(cfg.get("model_key", "worker_model"))
    temps = CFG["llm"].get("temperature", {})
    return Agent(
        name=cfg["name"],
        model=llm,
        model_settings=ModelSettings(
            temperature=temps.get(cfg.get("temperature_key", "pick"), 0.2),
            max_tokens=CFG["llm"].get("max_tokens")),
        instructions=render_agent_prompt(
            "picker", picker_priorities="; ".join(cfg.get("priorities", [])),
            picks_per_req=CFG["people"]["picks_per_req"]),
    )


def _drafter():
    from agents import Agent, ModelSettings
    cfg = agent_config("drafter")
    llm = make_llm(cfg.get("model_key", "worker_model"))
    return Agent(
        name=cfg["name"],
        model=llm,
        model_settings=ModelSettings(
            temperature=CFG["llm"].get("temperature", {}).get(cfg.get("temperature_key", "draft"), 0.4),
            max_tokens=CFG["llm"].get("max_tokens")),
        instructions=render_agent_prompt(
            "drafter", min_chars=CFG["note"]["min_chars"], max_chars=CFG["note"]["max_chars"],
            proof_points="; ".join(CFG["proof_points"]),
            recruiter_facts=CFG["note"].get("recruiter_facts", ""),
            portfolio=CFG["note"]["portfolio"]),
    )


# An over-length note is shrunk by the LLM first (keep it almost identical, just
# cut a few characters) and only then by code. This agent only edits an existing
# note; it never re-drafts from scratch.
_TRIMMER_INSTRUCTIONS = (
    "You shorten an existing LinkedIn connection note so it fits a hard character "
    "limit. Keep it ALMOST IDENTICAL: preserve the greeting, the sentence order, "
    "both links and the closing ask verbatim, and keep the company name. Make the "
    "smallest possible edit — delete only filler and redundant words, the city's "
    "region/state words, or a parenthetical job id. Never rephrase into new "
    "sentences and never drop a link or the ask. Return ONLY the revised note text."
)


def _trimmer():
    from agents import Agent, ModelSettings
    cfg = agent_config("drafter")
    llm = make_llm(cfg.get("model_key", "worker_model"))
    return Agent(
        name="NoteTrimmer",
        model=llm,
        model_settings=ModelSettings(temperature=0.0,
                                     max_tokens=CFG["llm"].get("max_tokens")),
        instructions=_TRIMMER_INSTRUCTIONS,
    )


async def _llm_trim(agent, note: str, first: str, steering: str, emit,
                    attempts: int = 3) -> str:
    """Ask the LLM to shrink an over-length note by a few chars, keeping it as-is.

    Retries with the exact remaining excess until the note is eval-clean (or the
    model stops making progress). Returns a shorter eval-clean note, or the input
    unchanged — the caller falls back to the deterministic trim.
    """
    from agents import Runner
    from agents_module import steer

    maxc = CFG["note"]["max_chars"]
    cur = note
    for i in range(attempts + 1):
        errs = eval_note(cur, person_first=first)
        if not errs:
            return cur
        over = len(cur) - maxc
        if over <= 0 or not any(e.startswith("too long") for e in errs):
            break
        nudge = (" If you already tried, cut more aggressively: you may drop the city clause "
                 "entirely (e.g. ', in Bengaluru'), the adjectives 'modern'/'strong', or a "
                 "parenthetical job id." if i else "")
        prompt = (f"This note is {len(cur)} characters but the hard maximum is {maxc}. It MUST end "
                  f"up at {maxc} characters or fewer, so remove at least {over} characters. Keep "
                  f"everything else the same: the greeting, the sentence order, both links, the "
                  f"company, and the closing ask.{nudge} Return ONLY the note text — no counts, no "
                  f"quotes, no commentary.\n\n{cur}")
        try:
            res = await Runner.run(agent, steer(prompt, steering),
                                   max_turns=agent_config("drafter").get("max_turns", 4))
        except Exception as e:
            emit(f"trim: LLM trim failed — {str(e)[:80]}")
            break
        # Keep only the note line; models sometimes append a count or a note.
        lines = [ln.strip() for ln in (res.final_output or "").splitlines() if ln.strip()]
        cand = (max(lines, key=len) if lines else "").strip().strip('"')
        if len(cand) >= len(cur):
            break
        cur = cand
    # Best effort: keep a shorter note as long as the edit didn't break anything
    # other than length — the deterministic trim then finishes the job.
    hard = [e for e in eval_note(cur, person_first=first) if not e.startswith("too long")]
    return cur if (cur != note and len(cur) < len(note) and not hard) else note



def _prepare_invites(emit, job_id: str = "") -> dict:
    """Open one Chrome tab per STAGED person with the note pre-filled (human clicks Send).

    Gated by mcp.prepare_after_stage; batch size from mcp.prepare_limit. This never
    sends — it only pre-fills the invite box and leaves the tab open.
    """
    if not CFG["mcp"].get("prepare_after_stage", True):
        emit("prepare: skipped (mcp.prepare_after_stage=false)")
        return {"skipped": "disabled"}
    limit = int(CFG["mcp"].get("prepare_limit", CFG["people"].get("stage_limit", 10)))
    emit(f"prepare: opening Chrome tabs with notes pre-filled (limit {limit}; Send is manual)")
    try:
        import prepare as _prep
        report = _prep.prepare(limit=limit, job_id=job_id)
        emit(f"prepare: {len(report.get('prepared', []))} ready, "
             f"{len(report.get('manual', []))} manual, "
             f"{len(report.get('needs_redraft', []))} needs_redraft, "
             f"{len(report.get('skipped', []))} skipped")
        return report
    except Exception as e:
        emit(f"prepare: FAILED — {str(e)[:120]}")
        return {"error": str(e)[:150]}


def _body_ends_clean(note: str) -> bool:
    """True when the text before the 'Role:'/'Portfolio:' tail ends as a real
    sentence, not a dangling fragment (e.g. '...I bring 9 yrs Android, ~5,')."""
    m = re.search(r"\s(?:Role|Portfolio):", note)
    body = (note[:m.start()] if m else note).strip()
    return body.endswith((".", "!", "?")) and not re.search(r"[,;:]\s*$", body)


def _trim_note(note: str, first: str, max_chars: int) -> str:
    """Deterministically shrink an over-length note.

    A last resort for when the drafter still overruns after its retries (it
    repeats the same over-long text at low temperature). This repairs it in
    code: greet/links/ask are preserved, only template filler is removed, and
    only an eval-clean, sentence-shaped result is returned. Returns the note
    unchanged if nothing safe fits.
    """
    if len(note) <= max_chars:
        return note

    def clean(n: str) -> bool:
        return not eval_note(n, person_first=first) and _body_ends_clean(n)

    # Conservative compressions, cheapest and most redundant first, applied
    # cumulatively. We never strip an "at <Company>" clause — it once ate a real
    # proof point ("~5 at <Company> (<Title>)") and the company must stay named.
    # Extra project-specific fillers go in config.json note.trim_patterns.
    pats = (
        r"\s*\[[^\]]{1,30}\]",                    # bracketed req id, e.g. "[T500-30313]"
        r",?\s+in\s+[A-Z][A-Za-z.'-]*(?:\s+[A-Z][A-Za-z.'-]*)*"
        r"(?:,\s*[A-Z][A-Za-z.'-]*(?:\s+[A-Z][A-Za-z.'-]*)*)*",   # whole ", in <City, Region, Country>" run
        r",\s*~?\d+\s+at\s+[A-Z][^,]*",           # the "~N at <Company> (<Title>)" phrase
    ) + tuple(CFG["note"].get("trim_patterns", []) or ())
    cur = note
    for pat in pats:
        if len(cur) <= max_chars:
            break
        nxt = re.sub(pat, "", cur, count=1)
        if nxt != cur and len(nxt) < len(cur):
            cur = nxt
    if cur != note and len(cur) <= max_chars and clean(cur):
        return cur

    # Last resort: trim trailing body words, never the greeting, the links or the ask tail.
    m = re.search(r"\sRole:", note)
    if m:
        body, tail = note[:m.start()].rstrip(), note[m.start():]
    else:
        m = re.search(r"https?://", note)
        body, tail = (note[:m.start()].rstrip(), note[m.start():]) if m else (note, "")
    words = body.split()
    while words and len(" ".join(words)) + len(tail) > max_chars:
        words.pop()
    cand = (" ".join(words) + tail).strip()
    if len(cand) <= max_chars and clean(cand):
        return cand
    return note


def _drop_unknown_city(note: str, company: str, location: str) -> str:
    """With no known job location, remove any " in <city>" the drafter made up."""
    if (location or "").strip():
        return note
    return re.sub(rf"(\brole at (?:{re.escape(company)}|[^,.]+?)) in\b[^,.]*(?=[,.])",
                  r"\1", note)


async def _draft_one(agent, cand: dict, req: dict, company: str, job_link: str,
                     portfolio: str, steering: str, emit, context: str = "") -> dict:
    """Draft and validate one contact; requests run concurrently in _draft_all."""
    from agents_module import steer

    first = cand["name"].split(" ")[0]
    ptype = person_type(cand.get("headline", ""))
    dprompt = (f"Recipient type: {ptype.upper()}\n"
              f"Person: {cand['name']} ({cand.get('headline', '')})\n"
              f"Req: {req['title']} @ {company} ({req.get('location', '')})\n"
              f"City: {(req.get('location') or '').split(',')[0].strip() or 'unknown'}\n"
              f"Job link to include: {job_link}\nPortfolio to include: https://{portfolio}\n"
              + (f"Context: {context}\n" if context else "")
              + f"Write the {ptype} variant. Draft the note now.")
    errs, note = [], ""
    for attempt in range(CFG["note"]["retries"] + 1):
        feedback = ""
        if any("leads with years" in e for e in errs):
            feedback = ("\nRewrite the opening: start 'Hi {name}, <STACK> here —' with zero years. "
                        "Years may appear only later, if at all.")
        if any(e.startswith("too long") for e in errs):
            over = max(len(note) - CFG["note"]["max_chars"], 5)
            feedback += (f"\nThe note is {len(note)} chars but the hard max is {CFG['note']['max_chars']}. "
                         f"Rewrite shorter — cut at least {over} chars. Apply the shortening order in your "
                         f"instructions (drop the city's region/state words, then the whole ', in <city>', "
                         f"then the company to its acronym, then the '~N at <Company> (<Title>)' phrase). "
                         f"State the consideration/referral ask ONCE, in the closing sentence only. "
                         f"Keep the greeting, both links, and that ask.")
        from agents import Runner
        res = await Runner.run(agent, steer(
            dprompt + (f"\nPrevious attempt failed evals: {errs}.{feedback}" if errs else ""),
            steering), max_turns=agent_config("drafter").get("max_turns", 4))
        note = (res.final_output or "").strip().strip('"')
        note = _drop_unknown_city(note, company, req.get("location", ""))
        errs = eval_note(note, person_first=first)
        if not errs:
            break
        emit(f"draft {cand['name']}: attempt {attempt + 1} failed evals — {errs}")
    if errs and note and any(e.startswith("too long") for e in errs):
        # The note is otherwise good — have the LLM shrink it minimally (keep
        # the wording, just cut a few chars) before any code-side trimming.
        shrunk = await _llm_trim(_trimmer(), note, first, steering, emit)
        if shrunk != note:
            note = shrunk
            errs = eval_note(note, person_first=first)
            if not errs:
                emit(f"draft {cand['name']}: trimmed to {len(note)} chars by LLM")
    if errs:
        trimmed = _trim_note(note, first, CFG["note"]["max_chars"])
        if trimmed != note:
            note, errs = trimmed, eval_note(trimmed, person_first=first)
            if not errs:
                emit(f"draft {cand['name']}: trimmed to {len(note)} chars deterministically")
    if errs and job_link not in note:
        tail = f" {job_link} · https://{portfolio}"
        if len(note) + len(tail) <= CFG["note"]["max_chars"]:
            note += tail
            errs = eval_note(note, person_first=first)
            if not errs:
                emit(f"draft {cand['name']}: links appended deterministically")
    if errs:
        emit(f"draft {cand['name']}: FAILED — {errs}")
        return {**cand, "errors": errs}
    emit(f"draft {cand['name']}: ✓ {len(note)} chars, evals pass")
    return {**cand, "note": note}


async def _draft_all(picks: list[dict], cands: list[dict], req: dict,
                     company: str, job_link: str, portfolio: str,
                     steering: str, emit) -> list[dict]:
    """Run independent note drafts concurrently and preserve picker order."""
    agent = _drafter()
    by_url = {c["url"]: c for c in cands}
    gate = asyncio.Semaphore(int(CFG["llm"].get("draft_concurrency", 5)))

    async def limited(pick):
        async with gate:
            return await _draft_one(agent, by_url[pick["url"]], req, company,
                                    job_link, portfolio, steering, emit)

    return await asyncio.gather(*(
        limited(p)
        for p in picks
    ))


def _run_id(job_url: str) -> str:
    try:
        jid = parse_job_url(job_url)
    except Exception:
        g = greenhouse_job(job_url or "") or zoho_job(job_url or "")
        jid = (g[1] if g else "") or clanx_job(job_url or "") or "job"
    return f"{jid}-{datetime.now().strftime('%Y%m%d-%H%M%S')}"


def run_pipeline(job_url: str, steering: str = "", on_event=None, run_id: str | None = None,
                 force_fit: bool = False) -> dict:
    """Full outreach flow for one job URL.

    steering: user special instructions ("exclude Pooja", "prefer Bengaluru").
    force_fit: explicit user-authorized exception — proceed even when the fit gate
      rejects the posting. Off by default; never implied by anything else.
    on_event: optional callable(str) for progress; every event also goes to the run log.
    run_id:   caller-supplied id (used by MCP start/poll); auto-generated otherwise.
    """
    run_id = run_id or _run_id(job_url)
    runlog = RunLog(CFG["paths"]["state_dir"], run_id)

    def emit(msg: str) -> None:
        runlog.append(msg)
        if on_event:
            try:
                on_event(msg)
            except Exception:
                pass  # progress must never break the run

    try:
        result = _run(job_url, steering, emit, force_fit=force_fit)
    except Exception as e:
        # never leave a background run hanging: log + a terminal result so pollers end
        emit(f"error: {str(e)[:200]}")
        result = {"status": "error", "detail": str(e)[:300]}
    result["run_id"] = run_id
    emit(f"done: {result.get('status')}")
    # persist the final result next to the log so pollers can fetch it
    import json as _json
    try:
        (runlog.path.parent / f"{run_id}.json").write_text(_json.dumps(result, ensure_ascii=False, indent=1))
    except Exception:
        pass
    return result


def _run(job_url: str, steering: str, emit, force_fit: bool = False) -> dict:
    post_ctx: dict = {}
    fit_exception = False

    def fin(r: dict) -> dict:
        if post_ctx and isinstance(r, dict) and "post" not in r:
            r["post"] = post_ctx
        if fit_exception and isinstance(r, dict):
            r["fit_exception"] = True
        return r

    # ---------------- INTAKE: decide what this link means ----------------
    author: dict = {}
    emails_found: list[str] = []
    run_job = False

    if posts.is_post_url(job_url):
        emit("intake: planning…")
        try:
            plan = intake.decide(job_url)
        except Exception as e:
            emit(f"intake: FAILED — {str(e)[:160]}")
            return fin({"status": "error", "detail": f"intake failed: {str(e)[:160]}"})
        emit(intake.describe(plan))
        jobs = plan.get("jobs", {})
        author = plan.get("author", {})
        emails_found = list(plan.get("emails") or [])
        post_ctx = {"author": author, "mentions": plan.get("mentions", []),
                    "external_links": plan.get("external", []),
                    "titles": plan.get("titles", {}), "emails_seen": emails_found}
        if jobs:
            chosen = next(a for a in plan["actions"] if a["type"] == "job_flow")
            for jid in chosen.get("others_skipped", []):
                emit(f"post: skipped job {jid} — '{(plan['jobs'][jid].get('title') or '?')[:55]}' (not Android/fit)")
            job_url = f"https://www.linkedin.com/jobs/view/{chosen['job_id']}/"
            run_job = True
        elif not author.get("url") and not emails_found:
            return fin({"status": "no_jobs_in_post",
                        "detail": "no LinkedIn job twin, no author, no email — nothing actionable",
                        "post": post_ctx})
        else:
            job_url = ""  # poster/email-only fallback (no runnable JD)

    req: dict = {}
    company = ""
    if job_url:
        run_job = True  # plain job link or post twin — a runnable JD, run the people flow
        emit(f"fetch: {job_url}")
        req = fetch_job(job_url)
        title, company = req.get("title", ""), req.get("company", "")
        emit(f"jd: {title} @ {company} — {req.get('location', '')} ({req.get('posted', '')})")

        if not req.get("active", False):
            emit("posting: inactive/closed")
            return fin({"status": "inactive", "req": {k: req.get(k) for k in ("id", "title", "company")}})

        # Intelligent fit: LLM reads the FULL description (not just the title), with a
        # deterministic hard-reject + stack guardrail in fit.py.
        emit(f"fit: assessing '{title}' from the description…")
        from fit import assess
        verdict = assess(title, req.get("description", ""), company, req.get("location", ""))
        if not verdict["fit"] and not force_fit:
            emit(f"fit: REJECTED — {verdict['reason']} [{verdict['source']}]")
            return fin({"status": "no_fit", "reason": verdict["reason"], "fit": verdict,
                        "req": {k: req.get(k) for k in ("id", "title", "company")}})
        if not verdict["fit"]:
            fit_exception = True
            emit(f"fit: EXCEPTION — user override, proceeding despite reject: "
                 f"{verdict['reason']} [{verdict['source']}]")
        else:
            emit(f"fit: OK — {verdict['reason']} (score {verdict['score']}, {verdict['source']}"
                 + (f", {verdict['family']}" if verdict.get("family") else "") + ")")

        # Apps-by-email signal: JD text often carries a careers@ address.
        for e in emails_in_text(req.get("description", "")):
            if e not in emails_found:
                emails_found.append(e)

        # Select the final application URL, then shorten it for every posting.
        from scrape import Browser
        linkedin_url = f"https://www.linkedin.com/jobs/view/{req['id']}/"
        target = _short.apply_target(req.get("apply_href", ""), linkedin_url)
        if "linkedin.com" not in target:
            b = Browser()
            try:
                target = _short.resolve_redirect(target, b)
            finally:
                b.close()
            emit(f"job link target: {target[:70]} (career site)")
        else:
            emit(f"job link target: {target} (linkedin)")
        job_link = _short.shorten(target)
        emit(f"job link: {job_link} (shortened)")
    else:
        company = plan.get("company", "")
        if not company:
            company = (author.get("headline", "").split(" at ")[-1].strip() or "the posting company")
        req = {"id": "post", "title": "roles from the hiring post", "company": company,
               "location": "", "posted": "", "description": ""}
        title = req["title"]
        emit(f"intake: no LinkedIn twin — poster/email route (company: {company})")
        try:
            link_target = _short.follow_redirect(plan.get("link", job_url))
            if link_target.split("?")[0] != plan.get("link", job_url):
                emit(f"job link: resolved redirect → {link_target.split('?')[0][:70]}")
            job_link = _short.shorten(link_target)
            emit(f"job link: {job_link} (post permalink, shortened)")
        except Exception as e:
            emit(f"job link: shorten FAILED — {str(e)[:90]}")
            job_link = ""
    portfolio = CFG["note"]["portfolio"]

    def _final_status(result: dict) -> dict:
        """Stamp poster/email phase artifacts on the result + prepare gmail tabs."""
        if email_draft:
            result["email"] = email_draft
        if poster_note:
            result["poster"] = poster_note
        if email_prepare:
            result["email_prepare"] = email_prepare
        if not result.get("staged") and (poster_note or email_draft):
            if result.get("status") in ("no_candidates",):
                result["status"] = "staged_poster"
                result["detail"] = "no people pool — executed poster/email routes instead"
        return result

    # ---------------- POSTER NOTE (always when an author is known) ----------------
    poster_note: dict = {}
    from evals import competes_company
    if author.get("url"):
        h = author.get("headline", "")
        if competes_company(h, company) and req.get("id") != "post":
            emit(f"poster: skipped — author headline names another employer ({h[:60]})")
        else:
            used = (Ledger(CFG["paths"]["ledger"]).active_handles()
                    | Ledger(CFG["paths"]["ledger"]).recent_sent_handles(int(CFG["people"].get("sent_gate_days", 90))))
            handle = author["url"].rstrip("/").split("/in/")[-1]
            if handle in used:
                emit(f"poster: already contacted ({handle}) — skipping author note")
            else:
                ptype = person_type(h)
                emit(f"poster: drafting note for {author['name']} ({ptype})…")
                try:
                    d = asyncio.run(_draft_one(_drafter(), author, req, company,
                                               job_link, portfolio, steering, emit,
                                               context=("this recipient is the AUTHOR of the recruiting post; "
                                                        "acknowledge seeing it and the roles, and ask whether they "
                                                        "can route you to the hiring team or refer.")))
                except Exception as e:
                    d = {"errors": [str(e)[:120]]}
                if d.get("note"):
                    note = d["note"]
                    try:
                        role = f"{req.get('title', '')[:52]} — note to post author"
                        Ledger(CFG["paths"]["ledger"]).append(
                            company, role, author["url"],
                            f"{author['name']} ({(author.get('headline') or '')[:60]}, {author.get('degree', '2nd')})",
                            f"Referral — post-author connect note drafted ({len(note)} chars): \"{note}\"",
                            "STAGED — awaiting manual send")
                        git_commit(f"outreach: stage post-author note — {company}")
                        poster_note = {"name": author["name"], "url": author["url"], "note": note}
                    except Exception as e:
                        emit(f"poster: draft OK but staging FAILED — {str(e)[:110]}")
                        poster_note = {"name": author["name"], "url": author["url"],
                                       "note": note, "staged": False}
                else:
                    emit(f"poster: draft FAILED — {d.get('errors')}")

    # ---------------- EMAIL ROUTE (application address found) ----------------
    email_draft: dict = {}
    email_prepare: dict = {}
    if emails_found:
        to = emails_found[0]
        if len(emails_found) > 1:
            emit(f"email: also seen {emails_found[1:4]} — using {to}")
        emit(f"email: drafting application email → {to}…")
        try:
            out = emails.draft_application_email(req, to, job_link,
                                                 require_job_link=bool(job_link), emit=emit)
        except Exception as e:
            out = {"errors": [str(e)[:120]]}
        if out.get("subject"):
            emails.stage_email(req.get("company", ""), req.get("title", ""), to,
                               out["subject"], out["body"])
            email_draft = {"to": to, "subject": out["subject"], "body": out["body"]}
            emit(f"email: staged → {to}")
            if CFG["mcp"].get("prepare_emails_after_stage", True):
                try:
                    email_prepare = emails.prepare_emails()
                    emit(f"email: Gmail compose tabs — {len(email_prepare.get('prepared', []))} ready, "
                         f"{len(email_prepare.get('errors', []))} errors")
                except Exception as e:
                    emit(f"email: prepare FAILED — {str(e)[:110]}")
        else:
            emit(f"email: draft FAILED — {out.get('errors')}")

    # ---------------- PEOPLE FLOW (only for a runnable JD) ----------------
    if not run_job:
        return fin(_final_status({"status": "staged_poster" if (poster_note or email_draft)
                                  else "poster_only",
                                  "detail": "post had no LinkedIn job twin — poster/email routes executed",
                                  "req": {k: req.get(k) for k in ("id", "title", "company")}}))

    from agents_module import _excluded_names, steer
    stats: dict = {}
    raw_cands = search_people(company, req.get("company_slug", ""), stats=stats)
    by_cat = stats.get("by_category", {})
    emit(f"people search: {company} → {len(raw_cands)} usable "
         f"(size {stats.get('company_size', '?')}, {stats.get('raw_cards', 0)} cards, "
         f"{stats.get('parsed', 0)} parsed, {stats.get('company_filtered', 0)} off-company, "
         f"{stats.get('degree_filtered', 0)} off-degree)"
         + (f" — {by_cat}" if by_cat else ""))
    excluded = _excluded_names(steering, raw_cands)
    if excluded:
        raw_cands = [c for c in raw_cands if c["name"] not in excluded]
        emit(f"steering exclusions: {', '.join(excluded)}")

    ledger, state = Ledger(CFG["paths"]["ledger"]), State(CFG["paths"]["state_dir"])
    sent_window = int(CFG["people"].get("sent_gate_days", 90))
    used = ledger.active_handles() | ledger.recent_sent_handles(sent_window)
    cands = [c for c in raw_cands if c["url"].rstrip("/").split("/in/")[-1] not in used]
    emit(f"dedupe: {len(cands)} fresh ({len(raw_cands) - len(cands)} already contacted)")

    # Company gate — the note asks for a referral/consideration at THIS company,
    # so anyone whose headline names a different employer is out (code-validated).
    gated = [c for c in cands if not competes_company(c.get("headline", ""), company)]
    if len(gated) != len(cands):
        dropped = [f"{c['name']} ({(c.get('headline') or '')[:40]})" for c in cands if c not in gated]
        emit(f"company gate: {len(cands) - len(gated)} dropped — not {company}: "
             + "; ".join(dropped[:10]) + ("; …" if len(dropped) > 10 else ""))
    cands = gated

    if not cands:
        return fin(_final_status({"status": "no_candidates",
                                  "req": {k: req.get(k) for k in ("id", "title", "company")}}))

    # pick
    valid = {c["url"] for c in cands}
    prompt = (f"REQ: {req['title']} @ {company} ({req.get('location', '')})\n"
              f"HARD RULE: every pick MUST currently work at {company} — drop anyone whose headline names "
              "another employer (\"at X\", \"@X\", \"Ex-X\" with X ≠ our company); headline without any "
              "employer is acceptable but rate it after above priorities.\nCANDIDATES:\n"
              + "\n".join(f"- {c['name']} | {c['headline']} | {c['degree']} | "
                          f"[{c.get('category', 'engineer')}] | {c['url']}" for c in cands)
              + (f"\n(EXCLUDED per user: {', '.join(excluded)})" if excluded else ""))
    emit(f"pick: asking picker for ≤{CFG['people']['picks_per_req']} of {len(cands)}")
    cand_by_url = {c["url"]: c for c in cands}
    picks = []
    for attempt in range(2):
        res = Runner_run(_picker(), steer(prompt, steering),
                         max_turns=agent_config("picker").get("max_turns", 4))
        try:
            data = extract_json(res.final_output or "")
            picks = [p for p in data.get("picks", []) if p.get("url") in valid][:CFG["people"]["picks_per_req"]]
            # company gate also validates LLM proposals (picker may slip external staff in)
            viol = [p["name"] for p in picks
                    if competes_company(cand_by_url[p["url"]].get("headline", ""), company)]
            if viol:
                emit(f"pick: company-gate rejected {', '.join(viol)} — re-validating")
                picks = [p for p in picks if p["name"] not in viol]
            if picks:
                break
        except Exception as exc:
            raw = res.final_output or ""
            _fx = ROOT / "state/fixtures"
            _fx.mkdir(parents=True, exist_ok=True)
            (_fx / f"picker-{datetime.now().strftime('%Y%m%d-%H%M%S')}.json").write_text(
                json.dumps({"error": str(exc), "raw": raw}))
            emit(f"pick: attempt {attempt + 1} — unparseable output (fixture saved): {exc}")
    if not picks:
        emit("pick: FAILED — no valid picks")
        return fin(_final_status({"status": "error", "detail": "picker returned no valid candidates"}))
    emit(f"picked: {', '.join(p.get('name', '?') for p in picks)}")

    # Profile gate — card headlines can be stale or employer-free (the M365
    # incident: contractors listed under the agency, real profile says @Client).
    # Verify each pick's LIVE profile headline against the same company gate.
    from scrape import profile_headline
    verified, profile_drops = [], []
    for p in picks:
        c = cand_by_url[p["url"]]
        live = profile_headline(p["url"])
        if not live:
            emit(f"profile gate: {p.get('name', '?')} — headline unreadable; kept (picker already judged)")
            verified.append(p)
            continue
        c["profile_headline"] = live
        if competes_company(live, company):
            profile_drops.append(f"{c['name']} (profile: {live[:40]})")
        else:
            verified.append(p)
    if profile_drops:
        emit(f"profile gate: {len(profile_drops)} dropped — profile names another employer: "
             + "; ".join(profile_drops[:10]) + ("; …" if len(profile_drops) > 10 else ""))
        picks = verified
    if not picks:
        emit("pick: FAILED — profile gate dropped every pick (no employees at target)")
        return fin(_final_status({"status": "no_candidates",
                                  "req": {k: req.get(k) for k in ("id", "title", "company")},
                                  "detail": "all picks failed the live-profile company gate"}))

    # Drafts are independent; validation and retries remain per-contact gates.
    drafts = asyncio.run(_draft_all(
        picks, cands, req, company, job_link, portfolio, steering, emit))

    ok = [d for d in drafts if d.get("note")]
    auto = CFG["mcp"].get("auto_stage", True)
    base = {"excluded": excluded} if excluded else {}
    if ok and auto:
        emit(f"stage: writing {len(ok)} row(s) → ledger (manual send queue)")
        summary = stage_rows(ok, {"title": req["title"], "company": company,
                                  "location": req.get("location", ""), "id": req["id"],
                                  "posted": req.get("posted", ""),
                                  "apply_href": req.get("apply_href", "")})
        result = {"status": "staged", "detail": summary, **base,
                  "staged": [{"name": d["name"], "url": d["url"], "note": d["note"]} for d in ok],
                  "failed_evals": [{"name": d["name"], "errors": d.get("errors")}
                                   for d in drafts if not d.get("note")]}
        result["prepare"] = _prepare_invites(emit, req.get("id", ""))
        return fin(_final_status(result))
    return fin(_final_status({"status": "needs_approval" if ok else "error", **base,
                              "drafts": drafts,
                              "req": {k: req.get(k) for k in ("id", "title", "company", "location")}}))


def Runner_run(agent, prompt: str, max_turns: int = 4):
    """Fresh event loop per call — safe from sync context / worker threads."""
    import agents
    return asyncio.run(agents.Runner.run(agent, prompt, max_turns=max_turns))
