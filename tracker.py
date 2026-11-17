"""Job tracker — ONE clean CSV the user (and every agent) reads and updates.

File: config `paths.tracker` (default `jobs.csv`), columns:
    job_id,company,role,score,link,status,updated

Statuses (exactly three):
    "no action yet"  — discovered (by the daily scan) but no outreach run yet
    "reached out"    — a tab with a pre-filled note was opened for this job
                       (prepare), and/or an invite was batch-sent (send_all)
    "to ignore"      — user (or a steering decision) marked it as not-wanted

Writers:
- listing_agent  scan  → upsert interested jobs ("no action yet")
- stage.py      stage  → ensure the job exists ("no action yet", score filled if known)
- prepare.py   prepare → set_status("reached out") when tabs are opened / sent
The CSV keeps ONE row per job id; an existing status is never overwritten by a
rewrite — only set_status can change it.
"""
import csv
import os
from datetime import datetime

from core import CFG, ROOT

STATUS_DEFAULT = "no action yet"
STATUSES = (STATUS_DEFAULT, "reached out", "to ignore")
FIELDS = ["job_id", "company", "role", "score", "link", "status", "updated"]


def path():
    return ROOT / CFG["paths"].get("tracker", "jobs.csv")


def _read() -> list[dict]:
    p = path()
    if not p.exists():
        return []
    with open(p, newline="") as f:
        return [r for r in csv.DictReader(f) if r.get("job_id")]


def _write(rows: list[dict]) -> None:
    p = path()
    with open(p, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        w.writeheader()
        for r in rows:
            w.writerow({k: r.get(k, "") for k in FIELDS})


def update(fields: list[dict] | dict) -> dict:
    """Batch upsert. Each item needs job_id; company/role/score/link refresh
    non-empty values; status is only set on NEW rows. A single dict is accepted."""
    if isinstance(fields, dict):
        fields = [fields]
    rows = _read()
    by_id = {r["job_id"]: r for r in rows}
    added = updated = 0
    now = datetime.now().isoformat(timespec="seconds")
    for inc in fields:
        jid = str(inc.get("job_id", "")).strip()
        if not jid:
            continue
        if jid not in by_id:
            by_id[jid] = {"job_id": jid, "company": inc.get("company", ""),
                          "role": inc.get("role", ""), "score": inc.get("score", ""),
                          "link": inc.get("link", ""), "status": STATUS_DEFAULT,
                          "updated": now}
            added += 1
            continue
        row = by_id[jid]
        changed = False
        for k in ("company", "role", "score", "link"):
            v = str(inc.get(k, "") or "").strip()
            if v and v != row.get(k, ""):
                row[k] = v
                changed = True
        if changed:
            row["updated"] = now
            updated += 1
    ordered = sorted(by_id.values(), key=lambda r: (-_score_int(r.get("score", "")),
                                                    r["job_id"]))
    if added or updated:
        _write(ordered)
    return {"added": added, "updated": updated, "total": len(ordered)}


def ensure(job: dict) -> None:
    """stage_rows hook: make sure the job being staged exists (no action yet)."""
    update({**job, "job_id": job.get("id", job.get("job_id", ""))})


def set_status(job_id: str, status: str) -> bool:
    assert status in STATUSES, f"status must be one of {STATUSES}"
    rows = _read()
    hit = False
    for r in rows:
        if r["job_id"] == job_id and r.get("status") != status:
            r["status"] = status
            r["updated"] = datetime.now().isoformat(timespec="seconds")
            hit = True
    if hit:
        _write(rows)
    return hit


def ids(status: str = "") -> list[str]:
    return [r["job_id"] for r in _read() if not status or r.get("status") == status]


def remove(job_ids: list[str]) -> dict:
    """Drop rows by job id. Only for cleanup of rows that were never a real
    match (e.g. a scan that upserted jobs before a re-judge rejected them) —
    never for a job that carries outreach history."""
    drop = {str(j) for j in job_ids}
    rows = _read()
    kept = [r for r in rows if r["job_id"] not in drop]
    removed = len(rows) - len(kept)
    if removed:
        _write(kept)
    return {"removed": removed, "total": len(kept)}


def _score_int(v: str) -> int:
    try:
        return int(v)
    except (TypeError, ValueError):
        return -1


def summary() -> str:
    rows = _read()
    counts = {s: sum(1 for r in rows if r.get("status") == s) for s in STATUSES}
    return f"jobs.csv: {counts}"
