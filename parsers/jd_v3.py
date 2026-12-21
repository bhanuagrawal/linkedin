import re

NAV = {
    "skip to main content", "linkedin", "jobs", "clear text", "join now", "sign in",
    "apply", "easy apply", "save", "back", "share", "show more", "show less",
}

POSTED_RE = re.compile(
    r"(just now|\b\d+\s*(?:minutes?|hours?|days?|weeks?|months?)\s*ago)", re.I)

# LinkedIn's line under the title: "Gurugram, Haryana, India · 2 days ago · …"
META_RE = re.compile(
    r"^[ \t]*([^\n\u00b7]{2,100}?)[ \t]*\u00b7[ \t]*(?:Reposted[ \t]+)?"
    r"(?:just now|\d+[ \t]*(?:minutes?|hours?|days?|weeks?|months?)[ \t]*ago)",
    re.I | re.M)

# "Title at Company — Location" (new) and "Title — Company — Location" shapes
TITLE_AT_RE = re.compile(
    r"^(?P<t>.+?)\s+(?:at|@)\s+(?P<c>.+?)\s+[\u2014\u2013-]\s+(?P<l>.+)$", re.S)
DASH_RE = re.compile(r"^(?P<a>.+?)\s+[\u2014\u2013]\s+(?P<b>.+)$", re.S)


def _clean_lines(text):
    return [l.strip() for l in (text or "").splitlines() if l.strip()]


def _split_title(title, body_lines, hint_title=""):
    """-> (title, company, location) from document.title, body as fallback."""
    parts = [p.strip() for p in (title or "").split("|") if p.strip()]
    parts = [p for p in parts if not p.lower().startswith("linkedin")]
    t = c = loc = ""
    if parts:
        main = parts[0]
        if len(parts) > 1:
            c = parts[1]
        m = TITLE_AT_RE.match(main)
        if m:
            t, c, loc = m.group("t"), m.group("c"), m.group("l")
        else:
            m = DASH_RE.match(main)
            if m and not c:
                t, c = m.group("a"), m.group("b")
            else:
                t = main
        if c and not loc:
            mc = DASH_RE.match(c)
            if mc:
                c, loc = mc.group("a"), mc.group("b")

    # body fallback: title line, then "Company  Location" line under it
    if not t or not c or not loc:
        lines = body_lines
        idx = None
        if t:
            idx = next((i for i, l in enumerate(lines[:40]) if l.startswith(t[:40])), None)
        if idx is None:
            idx = next((i for i, l in enumerate(lines[:40])
                        if l.lower() not in NAV and len(l) > 3
                        and not POSTED_RE.search(l) and not l.lower().startswith("see who")), None)
        if idx is not None:
            cand = lines[idx]
            m = TITLE_AT_RE.match(cand)
            if m and not t:
                t = m.group("t")
            elif not t:
                t = cand
            info = lines[idx + 1] if idx + 1 < len(lines) else ""
            if info:
                if re.search(r"\s{2,}", info):
                    cc, ll = re.split(r"\s{2,}", info, maxsplit=1)
                    c = c or cc.strip()
                    loc = loc or ll.strip()
                elif c and info.lower().startswith(c.lower()):
                    loc = loc or info[len(c):].strip(" ,\u00b7-\u2013\u2014")
                elif not c:
                    c = info
    return t.strip(), c.strip(), loc.strip()


def _describe(raw):
    """About-the-job text: the captured desc section, else the body after the
    apply/save block (new LinkedIn layout has no 'About the job' heading)."""
    desc = (raw.get("desc") or "").strip()
    if desc:
        return desc[:3500]
    lines = _clean_lines(raw.get("body") or "")
    start = None
    for i, l in enumerate(lines[:40]):
        if l.lower() in ("apply", "easy apply"):
            start = i
    if start is not None:
        lines = lines[start + 1:]
    else:
        for i, l in enumerate(lines[:40]):
            if re.search(r"applicant", l, re.I) or l.lower() == "about the job":
                lines = lines[i + 1:]
                break
    while lines and lines[0].lower() in NAV:
        lines.pop(0)
    text = "\n".join(lines).strip()
    text = re.sub(r"(?im)^see who .*$\n?", "", text)
    return text.strip()[:3500]


def parse(raw):
    """raw: {title: document.title, body: body text slice, desc: about-section text, closed: bool}
    -> {title, company, location, posted, description}"""
    lines = _clean_lines(raw.get("body") or "")
    title, company, location = _split_title(raw.get("title") or "", lines)
    m = POSTED_RE.search(raw.get("body") or "")
    if not location:
        meta = META_RE.search(raw.get("body") or "")
        if meta:
            location = meta.group(1).strip()
    if not location:
        ml = re.search(r"Location[^:\n]*:\s*([A-Za-z .,'()-]+?)\s*(?:\n|$)", raw.get("body") or "")
        if ml:
            location = ml.group(1).strip()
    return {"title": title[:100], "company": company[:60],
            "location": location[:120],
            "posted": (m.group(1) if m else ""),
            "description": _describe(raw)}
