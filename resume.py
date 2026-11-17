"""Resume pipeline — the code-based version of the career-ops resume workflow.

One link/JD in, two final PDFs out (Gmail + Outlook), filed to Google Drive.

    python -m cli resume build --company <slug> [--variant generic|kmp|all-roles|reduced]
                              [--city noida|bangalore] [--jd-file f | --jd "text"]
                              [--no-llm] [--json]
    python -m cli resume check <file.tex|file.pdf> [--variant generic]
    python -m cli resume variants
    python -m cli resume cv

What is code (and therefore can never drift, unlike a hand-written .tex):
  - content lives in resume_cv.json (bullets, tags, variant gating, dates)
  - the LaTeX is rendered from the frozen template (geometry can't move)
  - single-page fit trims TEXT only, lowest-priority oldest-first, never geometry
  - gates block em dashes, tildes, "POS", "full revamp", wrong dates, city headers
  - the two email twins and the Drive folder/name convention are automatic
The LLM only proposes an ordering plan (resume_tailor), and code validates it.
"""
from __future__ import annotations

import json
import re
import shutil
import sys
from datetime import date
from pathlib import Path

from core import CFG, ROOT
import resume_cv
import resume_render
import resume_tailor
from resume_evals import eval_resume_tex, eval_resume_pdf


def _emit_fn(quiet: bool):
    def emit(msg: str) -> None:
        if quiet:
            return
        from datetime import datetime
        print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)
    return emit


# ---------------------------------------------------------------------------
# Destination convention (mirrors career-ops resumes/ + resume-careerops/)
# ---------------------------------------------------------------------------
VAR_FAMILIES = ("generic", "kmp", "all-roles", "reduced")


def destination(slug: str, variant: str, city: str) -> tuple[str, str, str]:
    """Return (content_variant, relative_drive_path, filename)."""
    names = CFG["resume"].get("file_names", {})
    head = slug.split(":", 1)[0]
    if head in VAR_FAMILIES:
        return head, f"{head}/{city}", names.get("variant", "resume.pdf")
    return variant, f"by-company/{slug}", names.get("company", "resume.pdf")


def drive_root() -> Path | None:
    """Configured Drive folder, or None when the user has not set one."""
    raw = (CFG["resume"].get("drive") or "").strip()
    return Path(raw).expanduser() if raw else None


def finalize_to_drive(gmail_pdf: Path, outlook_pdf: Path, rel: str, name: str,
                      emit) -> list[str]:
    root = drive_root()
    written = []
    if root is None:
        emit("ℹ️  no resume.drive configured, keeping PDFs local")
        return written
    if not root.exists():
        emit(f"⚠️  Drive folder not found, skipping Drive sync: {root}")
        return written
    dest = root / rel
    (dest / "outlook").mkdir(parents=True, exist_ok=True)
    d1, d2 = dest / name, dest / "outlook" / name
    shutil.copy2(gmail_pdf, d1)
    shutil.copy2(outlook_pdf, d2)
    written += [str(d1), str(d2)]
    emit(f"→ Drive: {rel}/{name} (+outlook/)")
    return written


# ---------------------------------------------------------------------------
# Single-page fit — trim TEXT only, lowest-priority tail first
# ---------------------------------------------------------------------------
def _drop_one(doc: dict, min_per_role: int) -> bool:
    """Drop the lowest-priority tail bullet (or, as a last resort, the lowest
    keep project). Returns True if something was dropped."""
    # Balance-aware trimming: the two experience roles carrying the most
    # bullets are the CV's main narrative, so keep them at equal counts. When
    # both have spare bullets and equal counts, drop one from each; otherwise
    # drop from whichever has more. Every other role falls back to the
    # lowest-keep-priority rule below.
    order = sorted(range(len(doc["experience"])),
                   key=lambda i: (-len(doc["experience"][i]["bullets"]), i))
    li, pi = (order[0], order[1]) if len(order) >= 2 else (None, None)
    dropped = False
    if li is not None and pi is not None:
        lb, pb = doc["experience"][li], doc["experience"][pi]
        if len(lb["bullets"]) > min_per_role and len(pb["bullets"]) > min_per_role \
           and len(lb["bullets"]) == len(pb["bullets"]):
            # drop one from each to keep them equal
            for r in (lb, pb):
                r["bullets"].pop()
                r["keep"].pop()
                r["bullet_ids"].pop()
            dropped = True
        elif len(lb["bullets"]) > len(pb["bullets"]) and len(lb["bullets"]) > min_per_role:
            lb["bullets"].pop(); lb["keep"].pop(); lb["bullet_ids"].pop()
            dropped = True
        elif len(pb["bullets"]) > len(lb["bullets"]) and len(pb["bullets"]) > min_per_role:
            pb["bullets"].pop(); pb["keep"].pop(); pb["bullet_ids"].pop()
            dropped = True
    if not dropped:
        cands = []
        for ri, role in enumerate(doc["experience"]):
            if len(role["bullets"]) > min_per_role:
                cands.append((role["keep"][-1], -ri, ri))
        if cands:
            _, _, ri = min(cands)
            doc["experience"][ri]["bullets"].pop()
            doc["experience"][ri]["keep"].pop()
            doc["experience"][ri]["bullet_ids"].pop()
            dropped = True
    return dropped
    if len(doc["projects"]) > 1:
        projs = sorted(doc["projects"], key=lambda p: p.get("keep", 50))
        doc["projects"].remove(projs[0])
        return True
    return False


def _fit(doc: dict, email: str, variant: str, workdir: Path, name: str, emit) -> dict:
    """Render + compile, trimming lowest-priority text until the resume fits one
    page. Never touches geometry."""
    dropped: list[str] = []
    res = resume_render.render_and_compile(doc, email, workdir, name)
    if not res["ok"]:
        return {"ok": False, "error": res["error"], "doc": doc, "dropped": dropped,
                "pages": 0, "pdf": None, "tex": res.get("tex")}
    guard = 0
    while res["pages"] > 1 and guard < 40:
        guard += 1
        before = (sum(len(r["bullets"]) for r in doc["experience"]), len(doc["projects"]))
        if not _drop_one(doc, CFG["resume"].get("min_bullets_per_role", 1)):
            break
        after = (sum(len(r["bullets"]) for r in doc["experience"]), len(doc["projects"]))
        if after[0] < before[0]:
            dropped.append("bullet")
        elif after[1] < before[1]:
            dropped.append("project")
        emit(f"  overflow → trimmed ({sum(len(r['bullets']) for r in doc['experience'])} bullets left), recompiling")
        res = resume_render.render_and_compile(doc, email, workdir, name)
        if not res["ok"]:
            break
    return {"ok": res["ok"], "error": res["error"], "doc": doc, "dropped": dropped,
            "pages": res["pages"], "pdf": res["pdf"], "tex": res.get("tex"),
            "whitespace_in": res.get("whitespace_in")}


def _build_one(doc_plan: dict, email: str, variant: str, workdir: Path, name: str,
               city: str, emit) -> dict:
    from resume_cv import resolve
    doc = resolve(variant, city, doc_plan)
    emit(f"render {name} ({variant}, {city}) for {email}")
    fit = _fit(doc, email, variant, workdir, name, emit)
    if not fit["ok"]:
        return {"ok": False, "error": f"compile failed: {fit['error']}", "tex": fit.get("tex")}
    tex = fit["tex"]
    errs, warns = eval_resume_tex(tex.read_text(), variant)
    for w in warns:
        emit(f"  ⚠ {w}")
    if errs:
        return {"ok": False, "error": "gate failed: " + "; ".join(errs), "tex": tex, "pdf": fit["pdf"]}
    perrs = eval_resume_pdf(fit["pdf"], variant)
    if perrs:
        return {"ok": False, "error": "pdf gate failed: " + "; ".join(perrs),
                "tex": tex, "pdf": fit["pdf"]}
    ws = fit.get("whitespace_in")
    emit(f"  ✓ {name}: {fit['pages']} page, bottom whitespace {ws}in" if ws is not None
         else f"  ✓ {name}: {fit['pages']} page")
    return {"ok": True, "pdf": fit["pdf"], "tex": tex, "pages": fit["pages"],
            "whitespace_in": ws, "dropped": fit["dropped"], "doc": fit["doc"]}


# ---------------------------------------------------------------------------
# Build
# ---------------------------------------------------------------------------
def build(company: str, variant: str = "", city: str = "", jd_text: str = "",
          steering: str = "", use_llm: bool = True, quiet: bool = False,
          drive: bool = True) -> dict:
    emit = _emit_fn(quiet)
    cfg = CFG["resume"]
    city = city or cfg.get("default_city", "noida")
    if ":" in company and company.split(":", 1)[1] in resume_cv.cities():
        city = company.split(":", 1)[1]
    content_variant, rel, name = destination(company, variant or "generic", city)
    if company.split(":", 1)[0] in VAR_FAMILIES:
        content_variant = company.split(":", 1)[0]
    if variant:
        content_variant = variant

    emit(f"resume build: company={company} variant={content_variant} city={city}")
    t = resume_tailor.tailor(jd_text, content_variant, steering, use_llm=use_llm)
    emit(f"tailor source: {t['source']}" + (f" — {len(t['notes'])} note(s)" if t["notes"] else ""))
    for n in t["notes"]:
        emit(f"  • {n}")

    stamp = date.today().isoformat()
    # Use a temp directory for compilation — never write to local job/output/
    import tempfile
    with tempfile.TemporaryDirectory(prefix="resume-build-") as tmpdir:
        workdir = Path(tmpdir)
        slug = re.sub(r"[^a-z0-9-]+", "-", company.lower()) or "cv"
        base = f"cv-{slug}-{stamp}"

        gmail = cfg["emails"]["gmail"]
        outlook = cfg["emails"]["outlook"]
        g = _build_one(t["plan"], gmail, content_variant, workdir, f"{base}-gmail", city, emit)
        if not g["ok"]:
            return {"status": "error", "stage": "gmail", "detail": g["error"]}
        o = _build_one(t["plan"], outlook, content_variant, workdir, f"{base}-outlook", city, emit)
        if not o["ok"]:
            return {"status": "error", "stage": "outlook", "detail": o["error"]}

        written = finalize_to_drive(g["pdf"], o["pdf"], rel, name, emit) if drive else []
        return {
            "status": "ok",
            "company": company,
            "variant": content_variant,
            "city": city,
            "tailor_source": t["source"],
            "notes": t["notes"],
            "pages": g["pages"],
            "bottom_whitespace_in": g.get("whitespace_in"),
            "trimmed": g["dropped"],
            "gmail_pdf": str(g["pdf"]),
            "outlook_pdf": str(o["pdf"]),
            "drive": written,
        }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def _check(path: str, variant: str = "generic") -> int:
    p = Path(path)
    if not p.exists():
        print(f"not found: {path}")
        return 1
    if p.suffix.lower() == ".pdf":
        errs = eval_resume_pdf(p, variant)
        warns = []
    else:
        errs, warns = eval_resume_tex(p.read_text(), variant)
    print(f"\nresume-check — {path} (variant={variant})")
    for e in errs:
        print(f"  ✗ {e}")
    for w in warns:
        print(f"  ⚠ {w}")
    if not errs and not warns:
        print("  ✓ no AI-tells, rules satisfied")
    print(f"\n{'STOP — ' + str(len(errs)) + ' blocking issue(s)' if errs else 'OK'}\n")
    return 1 if errs else 0


def _opt(args: list[str], flag: str, default: str = "") -> str:
    return args[args.index(flag) + 1] if flag in args and args.index(flag) + 1 < len(args) else default


def main(argv: list[str]) -> None:
    cmd = argv[0] if argv else "help"
    args = argv[1:]

    if cmd == "build":
        company = args[0] if args and not args[0].startswith("-") else _opt(args, "--company")
        if not company:
            raise SystemExit("usage: cli resume build --company <slug> [--variant ...] [--city ...]")
        variant = _opt(args, "--variant")
        city = _opt(args, "--city")
        steering = _opt(args, "--steer")
        jd = _opt(args, "--jd")
        jd_file = _opt(args, "--jd-file")
        if jd_file:
            jd = Path(jd_file).read_text()
        result = build(company, variant=variant, city=city, jd_text=jd,
                       steering=steering, use_llm=("--no-llm" not in args),
                       drive=("--no-drive" not in args))
        print(json.dumps(result, ensure_ascii=False, indent=1))
        raise SystemExit(0 if result.get("status") == "ok" else 1)

    if cmd == "check":
        if not args:
            raise SystemExit("usage: cli resume check <file.tex|file.pdf> [--variant generic]")
        raise SystemExit(_check(args[0], _opt(args, "--variant", "generic")))

    if cmd == "gate":
        from resume_evals import check_gate
        fails = check_gate()
        for f in fails:
            print(f"FAIL {f}")
        print(f"resume gate contract: {'FAIL' if fails else 'PASS'} ({len(fails)} failures)")
        raise SystemExit(1 if fails else 0)

    if cmd == "variants":
        print("variants:", ", ".join(resume_cv.variants()))
        print("cities:  ", ", ".join(resume_cv.cities()))
        for v in resume_cv.variants():
            cat = resume_cv.catalog(v)
            print(f"  {v}: {sum(len(r['bullets']) for r in cat['experience'])} bullets, "
                  f"{len(cat['projects'])} projects, {len(cat['skills'])} skill lines")
        return

    if cmd == "cv":
        print(json.dumps(resume_cv.load(), ensure_ascii=False, indent=1))
        return

    if cmd == "plan":
        from resume_tailor import tailor
        variant = _opt(args, "--variant", "generic")
        jd = _opt(args, "--jd")
        if _opt(args, "--jd-file"):
            jd = Path(_opt(args, "--jd-file")).read_text()
        print(json.dumps(tailor(jd, variant, "", use_llm=("--no-llm" not in args)),
                         ensure_ascii=False, indent=1))
        return

    print(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])
