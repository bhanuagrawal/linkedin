"""Hard evals for connect notes — ports the note-format gate (CLAUDE.md step 3 /
note-check.mjs) into code. Gate before staging; fail = loud."""
import re

from core import CFG


def eval_note(note: str, person_first: str = "") -> list[str]:
    rules = CFG["note"]
    errs = []
    n = len(note)
    if n > rules["max_chars"]:
        errs.append(f"too long: {n}>{rules['max_chars']}")
    if n < rules["min_chars"]:
        errs.append(f"too short: {n}<{rules['min_chars']}")
    low = note.lower()

    # opening: "Hi {FirstName}," with a realistic (>=3 char) name
    if person_first:
        want = f"hi {person_first.lower()},"
        if not low.startswith(want):
            errs.append(f"must open '{want.title()}'")

    # The selected job URL must be shortened via da.gd, plus the portfolio.
    if rules.get("require_links"):
        job_ok = rules["link_domain"] in low
        if not job_ok:
            errs.append(f"missing job link ({rules['link_domain']})")
        if rules["portfolio"] not in low:
            errs.append(f"missing portfolio ({rules['portfolio']})")
        # any non-allowlisted URL is a violation (tinyurl, random links, etc.)
        for u in re.findall(r"https?://[^\s)]+", note):
            if rules["link_domain"] in u or rules["portfolio"] in u:
                continue
            errs.append(f"foreign link: {u[:40]}")

    # years must not lead
    if rules.get("ban_leading_years") and re.search(r"\b\d+\s*(yrs|years)\b", note[:70]):
        errs.append("leads with years — lead with the stack they want")

    # no self-labelling
    for lab in rules.get("ban_self_label", []):
        if lab in low:
            errs.append(f"self-label: {lab!r}")

    if not any(k in low for k in rules["must_contain_any"]):
        errs.append("missing referral/consideration ask")
    for b in rules["banned"]:
        if b.lower() in low:
            errs.append(f"banned token: {b!r}")
    if "\n" in note:
        errs.append("multiline")
    return errs


def fit_title(title: str) -> str | None:
    """Return drop reason or None if title passes the fit filter."""
    t = title.lower()
    for neg in CFG["fit"]["title_negative"]:
        if neg in t:
            return f"negative: {neg}"
    if not any(pos in t for pos in CFG["fit"]["title_positive"]):
        return "no android/mobile/kotlin keyword"
    return None


# ---------------------------------------------------------------------------
# Company gate — the note asks for a referral OR consideration at ONE company,
# so the recipient must currently work there (or the headline must simply not
# name any employer). Hard, deterministic, candidate-level.
# ---------------------------------------------------------------------------
_SEG_SPLIT_RE = re.compile(r"\s*(?:\||,|;|·|•|\(|\)|[—–])\s*")
_AT_SPLIT_RE = re.compile(r"\s*(?:@|\bat\b)\s*", re.I)
_EX_RE = re.compile(r"^ex[\s-]+", re.I)
# phrases after "at" that are NOT employers ("building X at scale")
_AT_NOISE = {"scale", "speed", "work", "heart", "least", "large", "one", "the",
             "a", "an", "our", "any", "home", "air", "first"}
_EMP_TOKEN_RE = re.compile(r"[a-z0-9&'’]+")


_EXCLUDE_SEG = {
    "android", "ios", "java", "kotlin", "compose", "flutter", "swift",
    "react", "native", "mobile", "app", "apps", "sdk", "sde", "sdet",
    "full", "stack", "backend", "frontend", "freelancer", "consultant",
    "manager", "director", "engineer", "developer", "tech", "lead",
    # ALL-CAPS tech jargon that must never read as an employer token
    "mvvm", "mvi", "mvp", "kmp", "api", "ui", "ux", "pmp", "sql", "nosql",
    "aws", "gcp", "ci", "cd", "ai", "ml", "dba", "devops",
}
_EXCLUDE_LOC = {
    "greater", "bengaluru", "bangalore", "india", "karnataka", "mumbai",
    "pune", "chennai", "hyderabad", "remote", "delhi", "gurgaon", "noida",
    "telangana", "maharashtra", "tamil", "nadu", "region", "area",
}


def _trailing_employer(headline: str) -> str:
    """A trailing '| Employer' segment names the employer without an at/@
    marker ('… | ANSR'). Accept ≤2-word segments whose tokens are proper-noun
    shaped and are neither skills nor locations. Returns '' when unsure —
    this must not over-capture tech stacks ('Android - Kotlin Expert')."""
    segs = [s.strip() for s in _SEG_SPLIT_RE.split(headline or "") if s.strip()]
    if len(segs) < 2:
        return ""
    last = segs[-1]
    if "," in last or "@" in last.lower() or " at " in last.lower():
        return ""
    words = [w for w in _EMP_TOKEN_RE.findall(last.lower()) if w]
    if not 1 <= len(words) <= 2:
        return ""
    if any(w in _EXCLUDE_SEG or w in _EXCLUDE_LOC for w in words):
        return ""
    raw = [w for w in last.split() if w and w not in {"|", "·", "-", "•"}]
    proper = all(w[:1].isupper() or (w.isupper() and 2 <= len(w) <= 6) for w in raw)
    return last if proper and len(raw) == len(words) else ""


def _employer_names(headline: str) -> list[str]:
    """CURRENT employer-name phrases implied by a headline: '… at Acme',
    '@Procore', and a trailing '| Employer'. 'Ex-X' is a PAST employer —
    never a current-employer signal; the segment is still parsed for later
    at/@ markers ('Ex-Adobe · Android @Flipkart' → ['Flipkart']). Returns
    the captured employer text (≤4 words each)."""
    out = []
    for seg in _SEG_SPLIT_RE.split(headline or ""):
        seg = seg.strip()
        if not seg:
            continue
        if _EX_RE.match(seg):
            seg = _EX_RE.sub("", seg)          # drop the past-employer name
        parts = _AT_SPLIT_RE.split(seg)
        if len(parts) >= 2 and parts[0]:
            for chunk in parts[1:]:
                words = chunk.split()[:4]
                if words and words[0].lower() not in _AT_NOISE:
                    out.append(" ".join(words))
    trail = _trailing_employer(headline)
    if trail:
        out.append(trail)
    return out


def competes_company(headline: str, company: str) -> bool:
    """True when the headline names current employer(s) and NONE matches the
    target company. One matching employer keeps the person even if OTHER
    segments name different employers (current job + past contract history).
    Headlines without any employer signal stay in the pool (unknown — the
    picker judges them)."""
    target = set(_EMP_TOKEN_RE.findall((company or "").lower()))
    if not target:
        return False
    employers = _employer_names(headline)
    if not employers:
        return False
    return not any(set(_EMP_TOKEN_RE.findall(e.lower())) & target for e in employers)


# Regression cases for `cli check gate` — rooted in the M365Consult incident
# (2026-10-13): three invites sent and withdrawn because one LIVE profile
# naming a different employer (or none) slipped past the card-headline gate.
GATE_CASES = [
    # (headline, company, expected) — card vs profile drift + agency contractors
    ("Software Engineer | Android @Phonepe", "M365Consult", True),
    ("Senior Software Android Engineer", "M365Consult", False),   # no marker → picker layer
    ("Mobile Engineer | iOS | Swift, MVVM", "M365Consult", False),  # no marker → picker layer
    ("Consultant at M365Consult", "M365Consult", False),
    ("Android @Zomato", "M365Consult", True),
    ("SDE 3 @ Google", "M365Consult", True),
    ("Engineering Manager @ Procore", "M365Consult", True),
    ("Senior Software Engineer (Android - Kotlin Expert)", "M365Consult", False),
    ("Android @Acme", "Acme", False),
    ("ex-Acme Tech Lead, freelancer", "Adyen", False),          # ex- counts, non-employer
    ("Ex-Adobe · Android @Flipkart", "Adobe", True),
    # Delta Technology Hub run (2026-10-13): live-profile gate verdicts
    ("Senior SDET @ Delta Technology Hub (Delta Air Lines) | SDET Tester/Writer at Infosys", "Delta Technology Hub", False),  # current employer NAMES target
    ("Associate Director - Talent Acquisition | ANSR", "Delta Technology Hub", True),   # trailing bare employer
    ("Lead Developer at Delta Airlines Technology Hub | 1x AWS", "Delta Technology Hub", False),
    ("Senior Product Owner @ ✈️ Delta Airlines GTH", "Delta Technology Hub", False),
    ("SDE @ Delta Airlines || Ex - LJI, Thrilleasy", "Delta Technology Hub", False),
]


def check_gate() -> list[str]:
    """Run GATE_CASES; return failure list (empty = pass)."""
    fails = []
    for h, c, want in GATE_CASES:
        got = competes_company(h, c)
        if got != want:
            fails.append(f"{h!r} vs {c!r}: expected {want}, got {got}")
    return fails


def eval_email(subject: str, body: str, require_job_link: bool = True) -> list[str]:
    """Email-draft evals (parallel to eval_note): subject+body gates before staging."""
    rules = CFG.get("email", {})
    errs = []
    subject = (subject or "").strip()
    body = (body or "").strip()
    if not (5 <= len(subject) <= rules.get("max_subject", 70)):
        errs.append(f"subject: {len(subject)} chars (allowed 5..{rules.get('max_subject', 70)})")
    if len(body) < rules.get("min_body_chars", 200):
        errs.append(f"body too short: {len(body)}<{rules.get('min_body_chars', 200)}")
    if len(body) > rules.get("max_body_chars", 1200):
        errs.append(f"body too long: {len(body)}>{rules.get('max_body_chars', 1200)}")
    low = body.lower()
    if rules.get("require_portfolio", True) and rules.get("portfolio", "") not in low:
        errs.append("missing portfolio link")
    if require_job_link and rules.get("require_job_link", True) and rules.get("link_domain", "da.gd") not in low:
        errs.append("missing job link (da.gd)")
    if not re.match(r"^hi\b", low):
        errs.append("must open 'Hi …'")
    for tok in ("attached", "attachment", "cv attached", "```", "tinyurl"):
        if tok in low:
            errs.append(f"banned token: {tok!r}")
    for lab in CFG["note"].get("ban_self_label", []):
        if lab in low:
            errs.append(f"self-label: {lab!r}")
    if re.search(r"\b\d+\s*(yrs|years)\b", low[:80]):
        errs.append("leads with years — weave experience, never open with it")
    return errs
