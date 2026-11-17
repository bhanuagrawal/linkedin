"""Resume content model — loads resume_cv.json and resolves it into one
render-ready document for a (variant, city, plan) triple.

This is the code-based replacement for hand-editing cv.md + hand-writing .tex:
content is data here, and every rule about WHICH text appears (variant gating,
location flip, date rule, plan ordering) is deterministic Python.
Nothing in this module calls an LLM.
"""
from __future__ import annotations

import json
from functools import lru_cache

from core import CFG, ROOT

VARIANTS = ("generic", "kmp", "all-roles", "reduced")
CITIES = ("noida", "bangalore")


@lru_cache(maxsize=1)
def load() -> dict:
    path = ROOT / CFG["resume"].get("cv_file", "resume_cv.json")
    return json.loads(path.read_text())


def profile() -> dict:
    return load()["profile"]


def variants() -> list[str]:
    return list(CFG["resume"].get("variants", VARIANTS))


def cities() -> list[str]:
    return list(CFG["resume"].get("city_variants", CITIES))


def _in_variant(node: dict, variant: str) -> bool:
    """Apply only/unless gating for a bullet."""
    only = node.get("only")
    if only and variant not in only:
        return False
    unless = node.get("unless")
    if unless and variant in unless:
        return False
    return True


def bullet_pool(role: dict, variant: str) -> list[dict]:
    return [b for b in role.get("bullets", []) if _in_variant(b, variant)]


def bullet_by_id() -> dict[str, dict]:
    out = {}
    for role in load()["experience"]:
        for b in role.get("bullets", []):
            out[b["id"]] = b
    return out


def _order_by_plan(items: list[dict], wanted: list[str] | None) -> list[dict]:
    """Plan ids first (only ones that exist), then the remaining items in data
    order. A partial plan never loses content; the tail-trim only ever drops
    from the END, so plan order === keep priority."""
    if not wanted:
        return list(items)
    by_id = {i["id"]: i for i in items}
    seen, ordered = set(), []
    for wid in wanted:
        if wid in by_id and wid not in seen:
            ordered.append(by_id[wid])
            seen.add(wid)
    ordered += [i for i in items if i["id"] not in seen]
    return ordered


def resolve(variant: str, city: str, plan: dict | None = None) -> dict:
    """Build one ready-to-render document. `plan` may be None (full curated
    content in data order)."""
    data = load()
    plan = plan or {}
    cfg = CFG["resume"]

    if variant not in variants():
        raise ValueError(f"unknown variant {variant!r} (use one of {variants()})")

    summary = (plan.get("summary") or "").strip()
    if not summary:
        key = variant if variant in data["summaries"] else "generic"
        summary = data["summaries"][key]

    exp_out = []
    for role in data["experience"]:
        pool = bullet_pool(role, variant)
        wanted = (plan.get("experience") or {}).get(role["id"])
        bullets = _order_by_plan(pool, wanted)
        if not bullets:
            continue
        loc = role["location"]
        flip = role.get("location_flip")
        if flip and city and city.lower() in flip.lower():
            loc = flip
        dates = role.get("dates_variants", {}).get(variant, role["dates"])
        title = role.get("title_variants", {}).get(variant, role["title"])
        exp_out.append({
            "id": role["id"], "company": role["company"], "title": title,
            "location": loc, "dates": dates,
            "bullets": [b["text"] for b in bullets],
            "bullet_ids": [b["id"] for b in bullets],
            "keep": [b.get("keep", 50) for b in bullets],
        })

    proj_ids = data.get("project_orders", {}).get(variant) or [p["id"] for p in data["projects"]]
    proj_pool = {p["id"]: p for p in data["projects"]}
    proj_pool = [proj_pool[i] for i in proj_ids if i in proj_pool]
    proj_pool = _order_by_plan(proj_pool, plan.get("projects"))

    skill_ids = data.get("skill_orders", {}).get(variant) or [s["id"] for s in data["skills"]]
    skill_pool = {s["id"]: s for s in data["skills"]}
    skill_pool = [skill_pool[i] for i in skill_ids if i in skill_pool]
    skill_pool = _order_by_plan(skill_pool, plan.get("skills"))

    edu = data.get("education")
    return {
        "variant": variant,
        "city": city,
        "summary": summary,
        "header": dict(data["profile"]),
        "experience": exp_out,
        "projects": proj_pool,
        "skills": skill_pool,
        "education": edu,
    }


def catalog(variant: str) -> dict:
    """The id/short-text catalog handed to the LLM tailor so it can only ever
    reference real, variant-legal ids."""
    data = load()
    cats = {
        "summary_variants": [k for k in data["summaries"]],
        "experience": [],
        "projects": [{"id": p["id"], "name": p["name"], "stack": p["stack"]} for p in data["projects"]],
        "skills": [{"id": s["id"], "label": s["label"]}
                   for s in data["skills"]
                   if s["id"] in (data.get("skill_orders", {}).get(variant) or [s["id"] for s in data["skills"]])],
    }
    for role in data["experience"]:
        pool = bullet_pool(role, variant)
        if not pool:
            continue
        cats["experience"].append({
            "id": role["id"], "company": role["company"], "title": role["title"],
            "bullets": [{"id": b["id"], "text": b["text"]} for b in pool],
        })
    return cats
