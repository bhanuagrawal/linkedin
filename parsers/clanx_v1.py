"""ClanX job-board parser — pure parse(input) -> the req shape fetch_job returns.

ClanX career pages (`jobs.clanx.ai/o/<slug>`) are Recruitee-backed and ship a
schema.org ``JobPosting`` JSON-LD block: one GET carries title, description,
location and the numeric posting id — no browser needed.

ClanX is a recruitment *partner*: ``hiringOrganization`` is always "CLANX", so
the real employer is read from the JD instead ("ClanX is a recruitment partner,
helping <Company> hire …", or the ``Website:`` line) — the people search and the
company gate must target the hiring company, not the agency.
"""
import html as _html
import json as _json
import re

PARTNER_RE = re.compile(r"helping\s+([A-Za-z0-9&.'\u2019\- ]{2,40}?)\s+hire", re.I)
SITE_RE = re.compile(r"Website:\s*(?:<a[^>]*href=\"([^\"]+)\"|(https?://\S+))", re.I)
LDJSON_RE = re.compile(
    r'<script[^>]*type="application/ld\+json"[^>]*>(.*?)</script>', re.S)


def _clean_tags(desc_html: str, limit: int = 3500) -> str:
    """HTML → collapsed plain text (same cleanup as the Greenhouse/Zoho parsers)."""
    text = _html.unescape(desc_html or "")
    text = re.sub(r"<[^>]+>", " ", text)
    text = _html.unescape(text)
    return re.sub(r"\s+", " ", text).strip()[:limit]


def _posted(date_posted: str) -> str:
    from datetime import datetime, timezone
    try:
        pub = datetime.fromisoformat(str(date_posted).replace("Z", "+00:00"))
        if pub.tzinfo is None:               # "2026-10-21" has no zone — read as UTC
            pub = pub.replace(tzinfo=timezone.utc)
        days = (datetime.now(timezone.utc) - pub).days
        return f"{days} days ago" if days >= 0 else "just posted"
    except Exception:
        return ""


def _employer(data: dict, desc_html: str, desc_text: str) -> str:
    """Hiring company, preferring the partner-named employer over the ClanX brand."""
    org = str((data.get("hiringOrganization") or {}).get("name") or "").strip()
    if org and not org.lower().startswith("clanx"):
        return org
    m = PARTNER_RE.search(desc_text)
    if m:
        return m.group(1).strip()
    w = SITE_RE.search(desc_html or "")
    if w:
        host = re.sub(r"^https?://", "", (w.group(1) or w.group(2) or "")).split("/")[0]
        host = host.split(".")[0]
        if host:
            return host[:1].upper() + host[1:]
    return org


def _job_posting(raw: str) -> dict:
    """First JobPosting object among the page's JSON-LD blocks ({} when absent)."""
    for m in LDJSON_RE.finditer(raw or ""):
        try:
            data = _json.loads(m.group(1))
        except Exception:
            continue
        items = data if isinstance(data, list) else [data]
        for d in items:
            if isinstance(d, dict) and str(d.get("@type", "")).endswith("JobPosting"):
                return d
    return {}


def parse(inp):
    """input: {"html": <page>, "url": <canonical link>, "slug": <clanx slug>}."""
    raw = (inp or {}).get("html") or ""
    url = (inp or {}).get("url") or ""
    data = _job_posting(raw)
    desc_html = data.get("description") or ""
    text = _clean_tags(desc_html)
    jl = data.get("jobLocation")
    if isinstance(jl, list):
        jl = jl[0] if jl else {}
    loc = ""
    if isinstance(jl, dict):
        addr = jl.get("address") or {}
        loc = str(addr.get("addressLocality") or addr.get("addressRegion") or "")
    # Numeric posting id drives the tracker + `send-all --job-id` scoping
    # (JOB_ID_RE wants 6–10 digits); the slug is the fallback.
    jid = str((data.get("identifier") or {}).get("value") or "").strip()
    if not jid.isdigit():
        jid = (inp or {}).get("slug") or ""
    return {"id": jid, "title": str(data.get("title") or "")[:100],
            "company": _employer(data, desc_html, text)[:60], "company_slug": "",
            "location": loc, "posted": _posted(data.get("datePosted")),
            "description": text, "active": bool(data.get("title")) and bool(text),
            "apply_href": (url or "").split("?")[0]}
