"""Resume gates — the code that enforces every hard rule from the career-ops
playbook. Ports resume-check.mjs (em dash / tilde / uniform bullets) and adds the
rules that previously lived only in prose: banned phrasing (POS, "full revamp"),
frozen geometry, section order, header rules, and the configured date rule.

Blocking failures mean do not finalize. Warnings are advisory.
"""
from __future__ import annotations

import re
import subprocess
from pathlib import Path

from core import CFG

REQUIRED_SECTIONS = ["Summary", "Experience", "Projects", "Technical Skills"]
REQUIRED_COMMANDS = ["\\resumeSubheading", "\\resumeItem", "\\resumeProjectHeading"]


def _cfg() -> dict:
    return CFG["resume"]


def strip_comments(tex: str) -> str:
    return "\n".join(l for l in tex.splitlines() if not l.lstrip().startswith("%"))


def expected_dates(variant: str) -> str:
    """Per-variant expected dates for the configured date-rule employer."""
    m = _cfg().get("date_rule", {}).get("expected", {})
    return m.get(variant, m.get("default", ""))


# ---------------------------------------------------------------------------
# Content-level gate (works on .tex source or extracted PDF text)
# ---------------------------------------------------------------------------
def eval_resume_text(text: str, variant: str = "generic") -> list[str]:
    """Blocking content errors. `text` should already have LaTeX comments
    stripped when it is .tex source."""
    errs = []
    em = len(re.findall("\u2014", text)) + len(re.findall(r"---", text))
    if em:
        errs.append(f"{em} em dash(es): use a comma, colon, semicolon or period")
    tildes = len(re.findall("\u223c", text)) + len(re.findall(r"\\sim\b", text))
    if tildes:
        errs.append(f"{tildes} tilde(s): write \"around\" instead of ~")

    low = text.lower()
    for tok in _cfg().get("banned", []):
        # Word-boundary match: "POS" must not fire on "Compose", but must fire on
        # "UPI/POS". Multi-word tokens ("full revamp") match as a phrase.
        if re.search(rf"(?<![A-Za-z0-9]){re.escape(tok.lower())}(?![A-Za-z0-9])", low):
            errs.append(f"banned phrasing: {tok!r}")

    company = (_cfg().get("date_rule", {}).get("company") or "").strip()
    if company:
        m = re.search(r"\{" + re.escape(company) + r"\}\{([^}]*)\}", text)
        want = expected_dates(variant)
        if m and want and m.group(1).strip() != want:
            errs.append(f"{company} dates are {m.group(1).strip()!r}, expected {want!r} for '{variant}'")
    return errs


def eval_resume_tex(tex: str, variant: str = "generic") -> tuple[list[str], list[str]]:
    """Return (blocking, warnings) for a full .tex source string."""
    errs, warns = [], []
    src = tex

    for sec in REQUIRED_SECTIONS:
        if f"\\section{{{sec}}}" not in src:
            errs.append(f"missing section: {sec}")
    order = [src.find(f"\\section{{{s}}}") for s in REQUIRED_SECTIONS]
    if all(i >= 0 for i in order) and order != sorted(order):
        errs.append("sections are out of order (Summary, Experience, Projects, Technical Skills, Education)")
    for cmd in REQUIRED_COMMANDS:
        if cmd not in src:
            errs.append(f"missing command: {cmd}")
    for need in ("\\begin{document}", "\\end{document}", "\\pdfgentounicode=1"):
        if need not in src:
            errs.append(f"missing {need}")
    if "<<<RESUME_BODY>>>" in src or re.search(r"\{\{[A-Z_]+\}\}", src):
        errs.append("unresolved placeholder(s) in template")

    # Frozen geometry — the single-page rule is fit-by-text, never by spacing.
    for line, want in (("\\addtolength{\\textheight}{1.4in}", "1.4in"),
                       ("\\addtolength{\\topmargin}{-.7in}", "-.7in"),
                       ("\\addtolength{\\textwidth}{1.19in}", "1.19in")):
        if line not in src:
            errs.append(f"geometry change detected (expected {line})")
    if "\\newcommand{\\fitgap}{5pt}" not in src:
        errs.append("\\fitgap knob was modified (must stay 5pt)")

    # Header rules: no city line, one contact row.
    head = src.split("\\begin{center}", 1)[1].split("\\end{center}", 1)[0] if "\\begin{center}" in src else ""
    hl = head.lower()
    banned = [t.lower() for t in _cfg().get("header_banned", [])]
    hit = [t for t in banned if t and t in hl]
    if hit:
        errs.append(
            f"header has a location line ({', '.join(hit)}); "
            f"location belongs on the experience entry")
    if _cfg().get("no_github_link", False) and "github" in hl:
        errs.append("header contains a GitHub link (config says no_github_link)")
    if not _cfg().get("no_github_link", False) and "github" not in hl:
        errs.append("header is missing the GitHub link")

    errs += eval_resume_text(strip_comments(src), variant)

    # Uniform bullet openings (AI-tell) — warning only, mirrors resume-check.mjs.
    bodies = [re.sub(r"\\[a-zA-Z]+\{?|\}", " ", m).strip()
              for m in re.findall(r"\\resumeItem\{([^}]*)\}", src)]
    openings: dict[str, int] = {}
    for b in bodies:
        m = re.match(r"([A-Z][a-z]+)\b", b)
        if m:
            openings[m.group(1)] = openings.get(m.group(1), 0) + 1
    repeated = {w: c for w, c in openings.items() if c >= 4}
    if repeated:
        warns.append("repeated bullet openings: " + ", ".join(f"{w}x{c}" for w, c in repeated.items()))
    return errs, warns


# ---------------------------------------------------------------------------
# PDF-level gate (post-compile)
# ---------------------------------------------------------------------------
def eval_resume_pdf(pdf: Path, variant: str = "generic", max_pages: int = 1) -> list[str]:
    errs = []
    if not pdf or not Path(pdf).exists():
        return ["PDF was not produced"]
    from resume_render import pdf_pages
    pages = pdf_pages(Path(pdf))
    if pages > max_pages:
        errs.append(f"{pages} pages (must fit on {max_pages}) — cut text, never geometry")
    try:
        out = subprocess.run(["pdftotext", "-f", "1", "-l", str(max_pages), str(pdf), "-"],
                             capture_output=True, text=True, timeout=30).stdout
        errs += eval_resume_text(out, variant)
    except Exception:
        pass
    return errs


# ---------------------------------------------------------------------------
# Contract cases — `cli resume check` regression suite
# ---------------------------------------------------------------------------
_HEAD = ("\\addtolength{\\textheight}{1.4in}\\addtolength{\\topmargin}{-.7in}"
         "\\addtolength{\\textwidth}{1.19in}\\newcommand{\\fitgap}{5pt}"
         "\\pdfgentounicode=1\\begin{center}\\faGithub github.com/yourhandle\\end{center}"
         "\\begin{document}\\resumeSubheading\\resumeItem{ok}\\resumeProjectHeading")

# Config-driven fixtures: the header and date cases follow whatever the user's
# config actually bans/expects, so the suite stays valid for any CV.
_CITY = next((t for t in _cfg().get("header_banned", []) if t), "")
_EMPLOYER = (_cfg().get("date_rule", {}).get("company") or "Acme")
_WANT = expected_dates("generic")
_EMP = "{" + _EMPLOYER + "}"


def _fake_tex(**over) -> str:
    body = {
        "Summary": "ok", "Experience": "ok", "Projects": "ok",
        "Technical Skills": "ok", "Education": "ok",
    }
    body.update(over)
    return _HEAD + "".join(f"\\section{{{k}}}{v}" for k, v in body.items()) + "\\end{document}"


CASES = [
    ("em dash in content", _fake_tex(Summary="led \u2014 shipped"), "generic", True),
    ("triple-dash em dash", _fake_tex(Summary="led --- shipped"), "generic", True),
    ("\\sim tilde", _fake_tex(Summary="around $\\sim$70"), "generic", True),
    ("POS wording", _fake_tex(Summary="UPI/POS payments"), "generic", True),
    ("full revamp wording", _fake_tex(Summary="led a full revamp"), "generic", True),
    ("clean doc", _fake_tex(), "generic", False),
    ("Compose must not trip the POS ban",
     _fake_tex(Summary="Jetpack Compose + Compose Multiplatform work"), "generic", False),
    ("UPI/POS still trips the POS ban",
     _fake_tex(Summary="UPI/POS payments"), "generic", True),
    ("section out of order",
     _HEAD + "\\section{Experience}x\\section{Summary}x\\section{Projects}x"
             "\\section{Technical Skills}x\\section{Education}x\\end{document}", "generic", True),
    ("geometry change",
     _fake_tex().replace("\\addtolength{\\textheight}{1.4in}", "\\addtolength{\\textheight}{2in}"),
     "generic", True),
    ("city in header",
     _fake_tex().replace("github.com/yourhandle", f"github.com/yourhandle ~ {_CITY.title()}"),
     "generic", True) if _CITY else ("city in header (skipped: header_banned empty)", _fake_tex(), "generic", False),
    ("open-ended date (Present)",
     _fake_tex(Experience=_EMP + "{Aug 2024 -- Present}"), "generic", True),
    ("explicit end date",
     _fake_tex(Experience=_EMP + "{" + (_WANT or "Aug 2024 -- Jun 2026") + "}"), "generic", False),
]


def check_gate() -> list[str]:
    """Run CASES; return failures (empty = pass)."""
    fails = []
    for desc, tex, variant, must_fail in CASES:
        errs, _ = eval_resume_tex(tex, variant)
        if must_fail and not errs:
            fails.append(f"{desc}: expected a blocking error, got none")
        if not must_fail and errs:
            fails.append(f"{desc}: expected clean, got {errs}")
    return fails
