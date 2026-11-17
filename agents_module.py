"""Agents — OpenAI Agents SDK.

Orchestrator (chat lead) has function tools; picker/drafter are worker agents
exposed through those tools (agents-as-tool pattern). Guardrails are code inside
the tools: LLM output is validated by eval_note()/URL matching before staging.

The workflow is stage-only until one explicit user approval; send_all_invites then
batch-sends the staged queue in one pass. send_one_time_request is an explicit
single-request escape hatch.
"""
import asyncio
import json

from agents import Agent, ModelSettings, Runner, function_tool

from core import CFG, Ledger, State, agent_config, make_llm, person_type, render_agent_prompt, extract_json
from evals import eval_note
from fit import assess
from scrape import fetch_job, search_people
from stage import stage_rows

PROOF = "; ".join(CFG["proof_points"])


def _excluded_names(steering: str, cands: list[dict]) -> list[str]:
    """Names from the candidate list that the steering text explicitly excludes
    ('ignore/skip/exclude/don't contact X'). Deterministic: word-boundary match."""
    if not steering:
        return []
    low = steering.lower()
    out = []
    for c in cands:
        first = c["name"].split(" ")[0].lower()
        if first in low and any(k in low for k in ("ignore", "skip", "exclude", "not", "don't", "dont")):
            out.append(c["name"])
    return out


def steer(prompt: str, steering: str) -> str:
    """Append the user's special instructions to a worker prompt (LLM-judgment domain only).
    Deterministic tools (stage/verify/evals) accept no steering — gates are instruction-immune."""
    steering = (steering or "").strip()
    return prompt + f"\nUSER SPECIAL INSTRUCTIONS (must follow): {steering}" if steering else prompt


_PICKER = _DRAFTER = None


def _workers():
    global _PICKER, _DRAFTER
    if _PICKER is None:
        pick_cfg = agent_config("picker")
        draft_cfg = agent_config("drafter")
        pick_model = pick_cfg.get("model_key", "worker_model")
        draft_model = draft_cfg.get("model_key", "worker_model")
        temps = CFG["llm"].get("temperature", {})
        _PICKER = Agent(
            name=pick_cfg["name"], model=make_llm(pick_model),
            model_settings=ModelSettings(
                temperature=temps.get(pick_cfg.get("temperature_key", "pick"), 0.2),
                max_tokens=CFG["llm"].get("max_tokens")),
            instructions=render_agent_prompt(
                "picker",
                picker_priorities="; ".join(pick_cfg.get("priorities", [])),
                picks_per_req=CFG["people"]["picks_per_req"],
                name_rule=pick_cfg.get("name_rule", "")),
        )
        _DRAFTER = Agent(
            name=draft_cfg["name"], model=make_llm(draft_model),
            model_settings=ModelSettings(
                temperature=temps.get(draft_cfg.get("temperature_key", "draft"), 0.4),
                max_tokens=CFG["llm"].get("max_tokens")),
            instructions=render_agent_prompt(
                "drafter", min_chars=CFG["note"]["min_chars"], max_chars=CFG["note"]["max_chars"],
                proof_points=PROOF, recruiter_facts=CFG["note"].get("recruiter_facts", ""),
                portfolio=CFG["note"]["portfolio"]),
        )
    return _PICKER, _DRAFTER


# ------------------------------------------------------------------ tools ---
@function_tool
def get_job_details(job_url: str) -> str:
    """Fetch job title, company, location, liveness and an LLM fit verdict (reads the full
    description, not just the title) from a LinkedIn job URL."""
    try:
        d = fetch_job(job_url)
        desc = d.pop("description", "")
        v = assess(d.get("title", ""), desc, d.get("company", ""), d.get("location", ""))
        return json.dumps({**d, "fit_ok": v["fit"],
                           "fit_drop": None if v["fit"] else v["reason"], "fit": v})
    except Exception as e:
        return json.dumps({"error": str(e)})


@function_tool
def get_job_description(job_url: str) -> str:
    """Description text (first 3500 chars) of a LinkedIn job URL."""
    try:
        return json.dumps({"description": fetch_job(job_url).get("description", "")})
    except Exception as e:
        return json.dumps({"error": str(e)})


@function_tool
def find_candidates(company: str, company_slug: str = "") -> str:
    """Search LinkedIn people at a company (android/mobile), JSON candidates, deduped vs ledger.
    company_slug: the /company/<slug> from get_job_details — pass it, it finds the right
    people when the posting name differs from the company page name."""
    try:
        cands = search_people(company, company_slug)
        ledger, state = Ledger(CFG["paths"]["ledger"]), State(CFG["paths"]["state_dir"])
        used = ledger.handles() | state.handles()
        fresh = [c for c in cands if c["url"].rstrip("/").split("/in/")[-1] not in used]
        return json.dumps({"candidates": fresh, "skipped_known": len(cands) - len(fresh)})
    except Exception as e:
        return json.dumps({"error": str(e)})


@function_tool
async def pick_people(candidates_json: str, req_title: str, req_company: str,
                      req_location: str, steering: str = "") -> str:
    """LLM-pick the best 1-2 referral contacts. Candidate URLs validated in code (no invention).
    steering: optional user special instructions (e.g. 'exclude Pooja', 'prefer Bengaluru')."""
    picker, _ = _workers()
    cands = json.loads(candidates_json)["candidates"] if isinstance(candidates_json, str) else candidates_json
    # steering guard: hard-drop names the user excluded, before the LLM sees them
    excluded = _excluded_names(steering, cands)
    if excluded:
        cands = [c for c in cands if c["name"] not in excluded]
        valid_hint = f"\n(EXCLUDED per user: {', '.join(excluded)})"
    else:
        valid_hint = ""
    valid = {c["url"] for c in cands}
    prompt = steer((f"REQ: {req_title} @ {req_company} ({req_location})\nCANDIDATES:\n"
              + "\n".join(f"- {c['name']} | {c['headline']} | {c['degree']} | "
                          f"[{c.get('category', 'engineer')}] | {c['url']}" for c in cands)
              + valid_hint), steering)
    if not cands:
        return json.dumps({"error": "no candidates left after user exclusions"})
    for _attempt in range(2):
        res = await Runner.run(picker, prompt, max_turns=agent_config("picker").get("max_turns", 4))
        try:
            raw = (res.final_output or "").strip().strip("`")
            data = extract_json(raw)
        except Exception as e:
            return json.dumps({"error": f"picker parse failed: {e}"})
        picks = [p for p in data.get("picks", []) if p.get("url") in valid][:CFG["people"]["picks_per_req"]]
        if picks:
            return json.dumps({"picks": picks})
    return json.dumps({"error": "picker returned no valid candidates after retry"})


@function_tool
async def draft_note(person_name: str, headline: str, req_title: str,
                     req_company: str, req_location: str, short_link: str, steering: str = "") -> str:
    """Draft a house-format note; code evals require da.gd + portfolio before staging."""
    _, drafter = _workers()
    portfolio = CFG["note"]["portfolio"]
    first = person_name.split(" ")[0]
    ptype = person_type(headline)
    prompt = steer((f"Recipient type: {ptype.upper()}\n"
              f"Person: {person_name} ({headline})\nReq: {req_title} @ {req_company} ({req_location})\n"
              f"Job link to include: {short_link}\nPortfolio to include: https://{portfolio}\n"
              f"Write the {ptype} variant. Draft the note now."), steering)
    errs: list[str] = []
    note = ""
    for _ in range(CFG["note"]["retries"] + 1):
        res = await Runner.run(drafter, prompt + (f"\nPrevious attempt failed evals: {errs}. Fix it." if errs else ""),
                               max_turns=agent_config("drafter").get("max_turns", 4))
        note = (res.final_output or "").strip().strip('"')
        errs = eval_note(note, person_first=first)
        if errs and short_link not in note:
            tail = f" {short_link} · https://{portfolio}"
            if len(note) + len(tail) <= CFG["note"]["max_chars"]:
                note += tail
                errs = eval_note(note, person_first=first)
        if not errs:
            return json.dumps({"note": note})
    return json.dumps({"errors": errs, "last": note})


@function_tool
def stage_note_rows(rows_json: str, req_json: str) -> str:
    """Stage validated rows [{name, headline, degree, url, note}] + req {title, company, location, id, posted}
    into the ledger as STAGED rows (manual send queue) + git commit. Ceiling — sending is human."""
    try:
        return stage_rows(json.loads(rows_json), json.loads(req_json))
    except Exception as e:
        return json.dumps({"error": str(e)})


@function_tool
def prepare_invites(limit: int = 5) -> str:
    """Open one Chrome tab per STAGED person with the connect note PRE-FILLED, leaving
    each at the Send button (the human clicks Send). Refuses rows whose note fails the
    house evals (listed as needs_redraft); skips already-prepared people."""
    try:
        import prepare as _prep
        return json.dumps(_prep.prepare(limit=limit))
    except Exception as e:
        return json.dumps({"error": str(e)[:200]})


@function_tool
def send_one_time_request(profile_url: str, note: str, confirm: bool = False) -> str:
    """Send exactly one explicitly confirmed request without staging or workflow state."""
    try:
        import prepare as _prep
        return json.dumps(_prep.send_one_time_request(profile_url, note, confirm))
    except Exception as e:
        return json.dumps({"error": str(e)[:200]})


@function_tool
def send_all_invites(confirm: bool = False, job_id: str = "") -> str:
    """Batch-send staged rows after ONE explicit user approval.
    confirm=false (default): returns every name + drafted note as a preview.
    confirm=true: clicks Send for ALL previewed rows in one pass (open pre-filled
    tabs, re-opening + re-filling where no live tab exists). Scope the batch to
    one run with job_id; omit it only when the user approved the whole backlog.
    NEVER call with confirm=true without the user's explicit single approval of
    that exact list."""
    try:
        import prepare as _prep
        return json.dumps(_prep.send_all(confirm=confirm, job_id=job_id))
    except Exception as e:
        return json.dumps({"error": str(e)[:200]})


# ---------------------------------------------------------- orchestrator ---
def build_orchestrator() -> Agent:
    cfg = agent_config("orchestrator")
    model_name = cfg.get("model_key", "orchestrator_model")
    return Agent(
        name=cfg["name"], model=make_llm(model_name),
        model_settings=ModelSettings(max_tokens=CFG["llm"].get("max_tokens")),
        instructions=render_agent_prompt(
            "orchestrator", profile_name=CFG["profile"]["name"],
            note_retries=CFG["note"]["retries"]),
        tools=[get_job_details, get_job_description, find_candidates, pick_people,
               draft_note, stage_note_rows, prepare_invites, send_one_time_request,
               send_all_invites],
    )
