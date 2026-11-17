"""Resume tailoring — LLM proposes an ordering/emphasis plan, code validates it.

House pattern (see fit.py): the model may only reference ids that exist in
resume_cv.json, and only within the gated variant. Anything unknown is dropped,
any illegal summary is rejected, and any LLM failure falls back to a deterministic
JD-keyword scorer — so a resume can always be produced, offline if needed.

The plan is never free text for the bullet body: bullets are chosen by id. Only
the summary is prose, and it is gated (length, banned phrasing, no invented
numbers).
"""
from __future__ import annotations

import asyncio
import re

from core import CFG, agent_config, make_llm, render_agent_prompt
import resume_cv
from resume_evals import eval_resume_text


def _jd_tokens(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9+#.]+", (text or "").lower()) if len(w) >= 3}


def _score(tags: list[str], text: str, jd: set[str]) -> float:
    s = sum(3.0 for t in tags if t in jd)
    s += sum(1.0 for w in _jd_tokens(text) if w in jd)
    return s


def deterministic_plan(jd_text: str, variant: str, steering: str = "") -> dict:
    """Offline fallback: rank bullets/projects/skills by JD keyword overlap."""
    data = resume_cv.load()
    jd = _jd_tokens(jd_text) | _jd_tokens(steering)
    exp: dict[str, list[str]] = {}
    for role in data["experience"]:
        pool = resume_cv.bullet_pool(role, variant)
        if not pool:
            continue
        ranked = sorted(pool, key=lambda b: (_score(b.get("tags", []), b["text"], jd),
                                             b.get("keep", 50)), reverse=True)
        exp[role["id"]] = [b["id"] for b in ranked]

    proj_ids = data.get("project_orders", {}).get(variant) or [p["id"] for p in data["projects"]]
    by_id = {p["id"]: p for p in data["projects"]}
    projs = sorted((by_id[i] for i in proj_ids if i in by_id),
                   key=lambda p: _score(p.get("tags", []), p["name"] + p["stack"], jd), reverse=True)

    skills = [s for s in data["skills"]]
    sk_ids = data.get("skill_orders", {}).get(variant) or [s["id"] for s in skills]
    s_by_id = {s["id"]: s for s in skills}
    sk = sorted((s_by_id[i] for i in sk_ids if i in s_by_id),
                key=lambda s: _score(s.get("tags", []), s["text"], jd), reverse=True)

    return {"summary_variant": variant,
            "experience": exp,
            "projects": [p["id"] for p in projs],
            "skills": [s["id"] for s in sk]}


def validate_plan(plan: dict | None, variant: str) -> tuple[dict, list[str]]:
    """Drop anything illegal; guarantee >=1 bullet per variant-legal role and a
    legal summary. Returns (clean_plan, notes)."""
    notes: list[str] = []
    data = resume_cv.load()
    clean: dict = {"experience": {}, "projects": [], "skills": []}
    plan = plan if isinstance(plan, dict) else {}

    # --- summary: prose, so gate it and reject invented numbers ---
    summary = (plan.get("summary") or "").strip()
    if summary:
        bad = eval_resume_text(summary, variant)
        lo, hi = (CFG["resume"].get("summary_min_chars", 180), CFG["resume"].get("summary_max_chars", 560))
        if not (lo <= len(summary) <= hi):
            bad.append(f"summary length {len(summary)} outside {lo}..{hi}")
        corpus = " ".join(_all_text(data))
        for num in set(re.findall(r"\d[\d+]*", summary)):
            if num not in corpus:
                bad.append(f"summary cites a number not in the CV: {num}")
        if bad:
            notes.append("LLM summary rejected: " + "; ".join(bad[:4]))
            summary = ""
    if summary:
        clean["summary"] = summary
    else:
        sv = plan.get("summary_variant")
        clean["summary_variant"] = sv if sv in data["summaries"] else variant

    # --- experience: only real, variant-legal ids ---
    plan_exp = plan.get("experience") if isinstance(plan.get("experience"), dict) else {}
    for role in data["experience"]:
        pool = resume_cv.bullet_pool(role, variant)
        if not pool:
            continue
        legal = [b["id"] for b in pool]
        wanted = [i for i in (plan_exp.get(role["id"]) or []) if i in legal]
        unknown = [i for i in (plan_exp.get(role["id"]) or []) if i not in legal]
        if unknown:
            notes.append(f"{role['id']}: dropped unknown/ineligible bullet ids {unknown}")
        for i in legal:                                   # never lose content silently
            if i not in wanted:
                wanted.append(i)
        clean["experience"][role["id"]] = wanted

    # --- projects / skills: real ids only ---
    proj_legal = data.get("project_orders", {}).get(variant) or [p["id"] for p in data["projects"]]
    for i in (plan.get("projects") or []):
        if i in proj_legal and i not in clean["projects"]:
            clean["projects"].append(i)
    for i in proj_legal:
        if i not in clean["projects"]:
            clean["projects"].append(i)

    skill_legal = data.get("skill_orders", {}).get(variant) or [s["id"] for s in data["skills"]]
    for i in (plan.get("skills") or []):
        if i in skill_legal and i not in clean["skills"]:
            clean["skills"].append(i)
    for i in skill_legal:
        if i not in clean["skills"]:
            clean["skills"].append(i)
    return clean, notes


def _all_text(data: dict) -> list[str]:
    out = list(data.get("summaries", {}).values())
    for role in data["experience"]:
        out.append(role["company"])
        out.append(role["title"])
        out += [b["text"] for b in role["bullets"]]
    for p in data["projects"]:
        out += [p["name"], p["stack"], p["bullet"]]
    out += [s["text"] for s in data["skills"]]
    edu = data.get("education")
    if edu:
        out.append(edu["dates"])
        out.append(edu["degree"])
    return out


# ---------------------------------------------------------------------------
# LLM proposal
# ---------------------------------------------------------------------------
def _agent():
    from agents import Agent, ModelSettings
    cfg = agent_config("resume_tailor")
    llm = make_llm(cfg.get("model_key", "worker_model"))
    return Agent(
        name=cfg["name"],
        model=llm,
        model_settings=ModelSettings(
            temperature=CFG["llm"].get("temperature", {}).get(cfg.get("temperature_key", "draft"), 0.2),
            max_tokens=CFG["llm"].get("max_tokens")),
        instructions=render_agent_prompt("resume_tailor"),
    )


async def _plan_llm_async(jd_text: str, variant: str, steering: str) -> dict | None:
    import json
    cat = resume_cv.catalog(variant)
    prompt = (
        f"TARGET VARIANT: {variant}\n"
        f"STEERING: {steering or '(none)'}\n\n"
        f"ALLOWED CONTENT (use ONLY these ids; never invent text or ids):\n"
        f"{json.dumps(cat, ensure_ascii=False, indent=1)}\n\n"
        f"JOB DESCRIPTION:\n{(jd_text or '(no JD captured)')[:4000]}\n\n"
        'Return ONLY JSON: {"summary": "<=90 word summary mirroring the JD, using ONLY facts '
        'above", "experience": {"<role_id>": ["<bullet_id>", ...]}, "projects": ["<id>", ...], '
        '"skills": ["<id>", ...]}'
    )
    from agents import Runner
    res = await Runner.run(_agent(), prompt, max_turns=agent_config("resume_tailor").get("max_turns", 3))
    raw = (res.final_output or "").strip()
    fence = re.search(r"```(?:json)?\s*(.*?)```", raw, re.S)
    if fence:
        raw = fence.group(1).strip()
    if not raw.startswith("{"):
        i, j = raw.find("{"), raw.rfind("}")
        if i < 0 or j <= i:
            return None
        raw = raw[i:j + 1]
    return json.loads(raw)


def tailor(jd_text: str, variant: str, steering: str = "", use_llm: bool = True) -> dict:
    """Return {plan, source, notes}. `source` in llm|llm-validated|fallback."""
    notes: list[str] = []
    if use_llm:
        try:
            raw = asyncio.run(_plan_llm_async(jd_text, variant, steering))
        except Exception as e:
            raw = None
            notes.append(f"LLM tailor failed: {str(e)[:120]}")
        if raw:
            clean, notes2 = validate_plan(raw, variant)
            notes += notes2
            src = "llm-validated" if notes2 else "llm"
            if clean.get("summary") == raw.get("summary") and not notes2:
                src = "llm"
            return {"plan": clean, "source": src, "notes": notes}
    clean, notes2 = validate_plan(deterministic_plan(jd_text, variant, steering), variant)
    notes += notes2
    return {"plan": clean, "source": "fallback", "notes": notes}
