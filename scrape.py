"""Browser-over-CDP + LinkedIn scraping tools (proven recipes).

Attaches to the Browser Control relay so the pipeline reuses the user's current
Chrome session. Python playwright uses snake_case kwargs.
"""
import re as _re
import urllib.parse

from playwright.sync_api import sync_playwright

from core import CFG, parse_job_url, greenhouse_job, zoho_job, clanx_job
import parsers

# Ancestor-walk card extractor. Accepts a card if its container text is within a
# configurable width; prefers a container that carries a degree marker but falls
# back to the first in-range container when none does (sparse/new LinkedIn layouts).
CARD_JS = r"""
(opts) => {
  const min = (opts && opts.min) || 30;
  const max = (opts && opts.max) || 700;
  const deg = /(?:^|[\s·•|])(1st|2nd|3rd\+?)(?:$|[\s·•|])/;
  const seen = new Set(); const out = [];
  for (const a of document.querySelectorAll('a[href*="/in/"]')) {
    let el = a, withDeg = null, anyText = null;
    for (let i = 0; i < 8 && el; i++) {
      el = el.parentElement; if (!el) break;
      const t = (el.innerText || '').replace(/\n+/g, ' | ').trim();
      if (t.length < min || t.length > max) continue;
      if (!anyText) anyText = t;
      if (deg.test(t)) { withDeg = t; break; }
    }
    const t = withDeg || anyText;
    const url = a.href.split('?')[0];
    if (t && !seen.has(url)) { seen.add(url); out.push({ url: url, text: t.slice(0, 300) }); }
  }
  return out;
}
"""

class Browser:
    """Attach once per session; goto with retry; reuse blank tabs."""

    def __init__(self):
        from browser_host import HostBrowserRequired, host_request_text, uses_browser_control

        cdp_url = CFG["browser"]["cdp_url"]
        if cdp_url.endswith(":19989") and not uses_browser_control():
            raise HostBrowserRequired(host_request_text(
                "browser_cdp_session",
                summary="Web action needs the active agent host's native browser control (OpenCode CDP :19989 is inactive).",
                instructions=[
                    "Use the active host's built-in browser tool (Antigravity `browser` subagent or Claude browser control), "
                    "or set JOB_BROWSER_BACKEND=browser-control if OpenCode's relay is running.",
                ],
            ))
        self._pw = sync_playwright().start()
        self._browser = self._pw.chromium.connect_over_cdp(cdp_url)
        ctx = self._browser.contexts[0]
        self.page = next((p for p in ctx.pages if p.url in ("", "about:blank")), None)
        if self.page is None:
            self.page = ctx.new_page()
            self._owns = True
        else:
            self._owns = False
        self.timeouts = CFG["browser"]
        self.last_href = ""

    def close(self):
        try:
            if self._owns:
                self.page.close()
        finally:
            # Browser Control owns the real browser; closing a CDP browser here
            # can tear down the user's tabs. Disconnect the client only.
            if not CFG["browser"].get("cdp_url", "").endswith(":19989"):
                self._browser.close()
            self._pw.stop()

    def goto(self, url: str) -> None:
        err = None
        for _ in range(self.timeouts["goto_retries"]):
            try:
                self.page.goto(url, wait_until="domcontentloaded",
                               timeout=self.timeouts["goto_timeout_ms"])
                return
            except Exception as e:    # frame detached / aborted — retry
                err = e
                self.page.wait_for_timeout(2000)
        raise RuntimeError(f"goto failed: {url} → {err}")

    def settle(self):
        self.page.wait_for_timeout(self.timeouts["settle_ms"])

    def new_tab(self):
        """Open a NEW tab and keep it (for the invite-prepare flow)."""
        return self._browser.contexts[0].new_page()

    def detach(self):
        """Disconnect Playwright but LEAVE all tabs open in Chrome."""
        self._owns = False
        self.close()


# ---------------------------------------------------------------------------
# S0 — JD fetch + liveness (given a job link)
# ---------------------------------------------------------------------------
def parse_greenhouse_job(data: dict, board: str, jid: str) -> dict:
    """Pure: Greenhouse boards-api JSON -> the same req shape fetch_job returns.

    {id, title, company, company_slug, location, posted, description, active,
     apply_href}. Company from the API pays for itself: board names like
    'getyourguide' don't title-case into real brand names.
    """
    import html as _html
    import json as _json
    from datetime import datetime, timezone
    company = str(data.get("company_name") or "").strip() or \
        (board.replace("-", " ").replace("_", " ").title())
    # Greenhouse ships the content as escaped HTML (&lt;p&gt;…): decode first,
    # strip the tags, then decode the entities that were inside the text.
    text = _html.unescape(data.get("content") or "")
    text = _re.sub(r"<[^>]+>", " ", text)
    text = _html.unescape(text)
    text = _re.sub(r"\s+", " ", text).strip()[:3500]
    posted = ""
    try:
        pub = datetime.fromisoformat(str(data["first_published"]).replace("Z", "+00:00"))
        days = (datetime.now(timezone.utc) - pub).days
        posted = f"{days} days ago" if days >= 0 else "just posted"
    except Exception:
        pass
    apply_href = f"https://job-boards.greenhouse.io/{board}/jobs/{jid}"
    return {"id": jid, "title": str(data.get("title") or "")[:100],
            "company": company[:60], "company_slug": board,
            "location": (data.get("location") or {}).get("name", ""),
            "posted": posted, "description": text,
            "active": not data.get("closed_at"),
            "apply_href": apply_href}


def fetch_job_greenhouse(url: str) -> dict:
    """Fetch a Greenhouse job posting via its boards API — no browser needed."""
    board, jid = greenhouse_job(url)
    import json as _json
    import urllib.request
    api = f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs/{jid}"
    req = urllib.request.Request(api, headers={
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)",
        "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as r:
        if r.status != 200:
            raise RuntimeError(f"greenhouse api {r.status} for {api}")
        data = _json.loads(r.read().decode())
    return parse_greenhouse_job(data, board, jid)


def parse_zoho_job(raw: str, portal: str, jid: str, url: str) -> dict:
    """Pure: Zoho Recruit careers page HTML -> the req shape fetch_job returns.

    Zoho embeds the job record inside a JS blob: ``JSON.parse('[{"Field":…}]')``
    where the JS string escapes JSON quotes as ``\\x22`` and the description
    value is HTML (escaped quotes become ``\\\x22``). Decode order:
    JS-string layer (unicode_escape) → JSON layer (json.loads) → strip HTML.
    """
    import codecs
    import html as _html
    import json as _json
    E = "\\x22"

    def _field(name: str, until: str = E):
        start = raw.find(E + name + E + ":" + E)
        if start == -1:
            return None
        vstart = start + len(E + name + E + ":" + E)
        end_m = raw.find(until, vstart)
        if end_m == -1:
            return None
        blob = raw[vstart:end_m]
        try:
            s = codecs.decode(blob, "unicode_escape")      # JS-string layer
            s = _re.sub(r"[\x80-\xff]+",                   # UTF-8 byte mojibake repair
                        lambda m: m.group().encode("latin-1").decode("utf-8", "replace"), s)
            s = s.replace("\\-", "-")                      # Zoho soft-hyphen escapes
            return _json.loads('"' + s + '"')              # JSON layer
        except Exception:
            return None

    org = _re.search(r'"company_name":"([^"]+)"', raw)
    slug = _re.search(r'linkedin\.com\\?/company\\?/([A-Za-z0-9\-\\]+)', raw)
    company = org.group(1) if org else ""
    company = _re.sub((r"\s*(Private|Public)?[\t ]*(Limited|Ltd|Pvt|LLC)?\.?$"),
                      "", company, flags=_re.I).strip()
    # Brand-crop: drop trailing generic/legal tokens ("CheQ Digital" -> "CheQ")
    # so quoted people searches match how employees write their headlines.
    from core import CFG as _CFG
    generic = set(_re.findall(r"[a-z0-9]+",
                  " ".join(_CFG.get("people", {}).get("generic_tokens", [])))) | \
        {"digital", "industries", "engineering", "systems"}
    words = company.split()
    while len(words) > 1 and words[-1].lower() in generic:
        words.pop()
    company = " ".join(words)
    desc = _field("Job_Description", E + "," + E + "Work_Experience") or ""
    title = _field("Posting_Title") or ""
    city = _field("City") or ""
    # Greenhouse-style text cleanup: strip tags, decode entities, collapse.
    text = _html.unescape(desc)
    text = _re.sub(r"<[^>]+>", " ", text)
    text = _html.unescape(text)
    text = _re.sub(r"\s+", " ", text).strip()[:3500]
    active = bool(title) and bool(text) and "position has been filled" not in text.lower()
    return {"id": jid, "title": title[:100], "company": company[:60],
            "company_slug": (slug.group(1).replace("\\", "").strip("-") if slug else ""),
            "location": city, "posted": "", "description": text,
            "active": active, "apply_href": url}


def fetch_job_zoho(url: str) -> dict:
    """Fetch a Zoho Recruit careers posting via plain HTTP — no browser needed.

    The record is server-rendered inside the page, so one GET carries the full JD.
    """
    import urllib.request
    portal, jid = zoho_job(url)
    req = urllib.request.Request(
        url, headers={"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)",
                      "Accept-Encoding": "identity"})
    with urllib.request.urlopen(req, timeout=30) as r:
        if r.status != 200:
            raise RuntimeError(f"zoho fetch {r.status} for {url}")
        raw = r.read().decode("utf-8", "replace")
    out = parse_zoho_job(raw, portal, jid, url)
    if not out.get("title"):
        raise RuntimeError(f"zoho parse: no Posting_Title found in {url}")
    return out


def fetch_job_clanx(url: str) -> dict:
    """Fetch a ClanX posting (jobs.clanx.ai) via plain HTTP — no browser needed.

    The page carries a JSON-LD JobPosting block, so one GET holds the full JD;
    parsing/self-heal goes through the versioned 'clanx' parser.
    """
    import urllib.request
    slug = clanx_job(url)
    req = urllib.request.Request(
        url, headers={"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)",
                      "Accept-Encoding": "identity"})
    with urllib.request.urlopen(req, timeout=30) as r:
        if r.status != 200:
            raise RuntimeError(f"clanx fetch {r.status} for {url}")
        raw = r.read().decode("utf-8", "replace")
    out, heal = parsers.run("clanx", {"html": raw, "url": url, "slug": slug})
    if heal:
        print(f"[self-heal] clanx parser: {heal['error']} → promoted {heal['promoted']}")
    if not out.get("title"):
        raise RuntimeError(f"clanx parse: no JobPosting found in {url}")
    return out


def fetch_job(url_or_id: str) -> dict:
    """Open the job page, return {id, title, company, location, posted, description, active}.

    Greenhouse job-board links are fetched from the boards API (JSON, no
    browser). Zoho Recruit and ClanX career links are fetched as HTML over plain
    HTTP (their job records are embedded in the page). LinkedIn links parse
    document.title ("Title | Company | LinkedIn") and body text via the
    versioned 'jd' parser (self-healing — see parsers/).
    """
    if greenhouse_job(url_or_id):
        return fetch_job_greenhouse(url_or_id)
    if zoho_job(url_or_id):
        return fetch_job_zoho(url_or_id)
    if clanx_job(url_or_id):
        return fetch_job_clanx(url_or_id)
    jid = parse_job_url(url_or_id)
    b = Browser()
    try:
        b.goto(f"https://www.linkedin.com/jobs/view/{jid}/")
        b.settle()
        raw = b.page.evaluate(r"""() => {
            const title = document.title || '';
            const body = document.body.innerText || '';
            const about = body.split('About the job');
            const desc = about.length > 1 ? about[1].slice(0, 3500) : '';
            // External apply: prefer LinkedIn's /redir/redirect (wraps the company
            // career-site URL); else an apply anchor href. Easy Apply is a button
            // (no href) -> both empty.
            const redir = document.querySelector('a[href*="/redir/redirect"]')?.href || '';
            const applyBtn = document.querySelector('a.jobs-apply-button, a[aria-label*="Apply"]')?.href || '';
            const applyHref = redir || applyBtn;
            const companyHref = document.querySelector('a[href*="/company/"]')?.href || '';
            return { title, body: body.slice(0, 1200), desc, apply_href: applyHref.slice(0, 300),
                     company_href: companyHref.slice(0, 200),
                     closed: /No longer accepting applications/i.test(body) };
        }""")
        parsed, heal = parsers.run("jd", raw)
        if heal:
            print(f"[self-heal] jd parser: {heal['error']} → promoted {heal['promoted']}")
        import re as _re
        slug_m = _re.search(r"/company/([^/?#]+)", raw.get("company_href", ""))
        out = {"id": jid, **parsed, "apply_href": raw.get("apply_href", ""),
               "company_slug": (slug_m.group(1) if slug_m else ""),
               "active": bool(parsed["title"]) and not raw["closed"]}
        # Partner-hosted posting: a LinkedIn job posted through a recruitment
        # agency (ClanX) carries the AGENCY as the page company, but the people
        # search + company gate must target the real employer. When the apply
        # link resolves to a ClanX posting, read the employer from there (same
        # rule as fetch_job_clanx) and keep the LinkedIn id/title.
        try:
            target = raw.get("apply_href", "")
            m = _re.search(r"[?&]url=([^&]+)", target or "")
            if m:
                import urllib.parse as _up
                target = _up.unquote(m.group(1)) or target
            partner = clanx_job(target)
            if partner and out["company"].lower().startswith("clanx"):
                real = fetch_job_clanx(target)
                if real.get("company") and not real["company"].lower().startswith("clanx"):
                    out["company"] = real["company"]
                    out["description"] = real.get("description") or out["description"]
                    out["apply_href"] = real.get("apply_href") or out["apply_href"]
                    if real.get("location") and not out.get("location"):
                        out["location"] = real["location"]
        except Exception:
            pass
        return out
    finally:
        b.close()


# ---------------------------------------------------------------------------
# S1 — past-week scan (used by `scan` command; also feeds JD-less flows)
# ---------------------------------------------------------------------------
def scan_jobs() -> list[dict]:
    sc, htmls = CFG["scan"], []
    b = Browser()
    try:
        b.goto(f"https://www.linkedin.com/jobs/search/?keywords={sc['keywords']}"
               f"&location={sc['location']}&f_TPR={sc['freshness']}")
        b.settle()
        for start in sc["pages"]:
            try:
                htmls.append(b.page.evaluate(
                    """async (start) => {
                        const r = await fetch(`/jobs-guest/jobs/api/seeMoreJobPostings/search?`
                          + `keywords=Android&location=India&f_TPR=r604800&start=${start}`,
                          { credentials: 'include' });
                        return r.ok ? await r.text() : '';
                    }""", start) or "")
            except Exception:
                htmls.append("")
    finally:
        b.close()
    jobs, heal = parsers.run("jobs", htmls)
    if heal:
        print(f"[self-heal] jobs parser: {heal['error']} → promoted {heal['promoted']}")
    return jobs


# ---------------------------------------------------------------------------
# S2 — people search (company-token keywords, ancestor-walk cards)
# ---------------------------------------------------------------------------
# Generic words that make poor relevance needles even though they appear in a
# posting's company name ("… Global Tech …", "… Solutions Ltd").
_GENERIC_TOKENS = {
    "the", "and", "for", "with", "inc", "llc", "ltd", "limited", "company",
    "corp", "corporation", "pvt", "private", "group", "global", "tech",
    "technologies", "technology", "solutions", "services", "systems", "labs",
    "india", "remote",
}

# Category classifiers — decided by the HEADLINE, not by which query found the
# person (a "founder" query can rank a staff engineer; classify to the truth).
_LEADERSHIP_RE = _re.compile(
    r"founder|co-?founder|\bcto\b|chief|\bowner\b|vp[ ,]?(of )?engineering|"
    r"vice president|head of (mobile|engineering|android|product)")
_RECRUITER_RE = _re.compile(
    r"recruit|talent|staffing|human resources|\bhr\b|\bta\b|sourcer|people partner|hiring")
_MANAGER_RE = _re.compile(r"manager|\blead\b|head of|director|\bem\b|engineering lead")
_CATEGORY_ORDER = ["hiring_manager", "engineer", "recruiter", "leadership"]


def _classify(headline: str) -> str:
    """Map a headline to hiring_manager | engineer | recruiter | leadership."""
    h = (headline or "").lower()
    if _LEADERSHIP_RE.search(h):
        return "leadership"
    if _RECRUITER_RE.search(h):
        return "recruiter"
    if _MANAGER_RE.search(h):
        return "hiring_manager"
    return "engineer"


def _short_company(company: str) -> str:
    """Most-specific leading segment of a posting company name.

    'BCE Global Tech - A Bell Canada Company' -> 'BCE Global Tech'.
    """
    parts = _re.split(r"\s*[-\u2013\u2014|,]\s*|\s+at\s+", company.strip(), maxsplit=1)
    return (parts[0] if parts else company).strip() or company.strip()


def _company_terms(company: str, slug_name: str = "") -> list[str]:
    """Ordered, deduped search terms, most precise first."""
    short = _short_company(company)
    out: list[str] = []
    for t in (slug_name.strip(), short, company.strip()):
        if t and t.lower() not in [o.lower() for o in out]:
            out.append(t)
    return out


def _company_tokens(company: str, slug_name: str = "") -> list[str]:
    """Distinctive lowercase words used for relevance checks.

    'BCE Global Tech - A Bell Canada Company' -> ['bce', 'bell', 'canada'].
    Falls back to the generic words if nothing distinctive remains.
    """
    words: list[str] = []
    for term in _company_terms(company, slug_name):
        words += _re.findall(r"[a-z0-9]+", term.lower())
    seen, specific, generic = set(), [], []
    for w in words:
        if len(w) < 3 or w in seen:
            continue
        seen.add(w)
        (generic if w in _GENERIC_TOKENS else specific).append(w)
    return specific or generic


def company_size(slug: str) -> int | None:
    """Employee count from the company About page (None if unknown).

    Drives the small-vs-large sourcing rule: at small companies the founders/CTO/
    VP-Eng ARE the hiring chain, so we add leadership queries; at large ones we
    stay on the Android hiring line.
    """
    if not slug:
        return None
    b = Browser()
    try:
        b.goto(f"https://www.linkedin.com/company/{slug}/about/")
        b.settle()
        text = b.page.evaluate("() => document.body.innerText || ''")
        # LinkedIn renders big companies as ranges / "+": "1,001-5,000 employees",
        # "10,001+ employees". Take the LARGEST employee number mentioned.
        nums = [int(x.replace(",", "")) for x in
                _re.findall(r"([\d,]+)(?=\s*(?:[-\u2013\u2014]\s*[\d,]+\s*)?\+?\s*employees)",
                            text, _re.I)]
        nums = [n for n in nums if n > 0]
        return max(nums) if nums else None
    except Exception:
        return None
    finally:
        b.close()


def _people_queries(company: str, slug_name: str, small: bool) -> list[tuple[str, str]]:
    """Ordered (category, query) plan for one req. Category = hiring_manager |
    engineer | recruiter | leadership. Company is quoted so LinkedIn keeps it."""
    c = _short_company(company) or company.strip()
    cats = CFG["people"]["categories"]
    plan: list[tuple[str, str]] = []
    for cat in ("hiring_manager", "engineer", "recruiter"):
        for suffix in cats.get(cat, []):
            plan.append((cat, f'"{c}" {suffix}'))
    if small:
        for suffix in cats.get("leadership", []):
            plan.append(("leadership", f'"{c}" {suffix}'))
    if slug_name and slug_name.lower() != c.lower():
        for suffix in cats.get("engineer", ["android"]):
            plan.append(("engineer", f'"{slug_name}" {suffix}'))
    return plan


def search_people(company: str, slug: str = "", stats: dict | None = None,
                  size: int | None = None) -> list[dict]:
    """Category-aware people search for one req.

    Runs a mix of quoted queries (hiring-manager / engineer / recruiter, plus
    founders+CTO for small companies), tags each candidate with its category,
    merges + dedupes, enforces the degree policy, and returns up to
    people.candidates_per_req. Per-category queries stop early once there are
    enough cards for that category (bounds browser time).

    stats (optional out-param) is filled with company_size / raw_cards / parsed /
    company_filtered / degree_filtered / by_category for caller reporting.
    """
    stats = stats if stats is not None else {}
    slug_name = slug.replace("-", " ").replace("_", " ").strip() if slug else ""
    if size is None:
        size = company_size(slug)
    stats["company_size"] = size
    small = size is not None and size < CFG["people"].get("small_company_threshold", 200)

    tokens = _company_tokens(company, slug_name)
    targets = CFG["people"].get("category_targets", {})
    card_opts = {"min": CFG["people"].get("card_min_chars", 30),
                 "max": CFG["people"].get("card_max_chars", 700)}

    by_url: dict[str, dict] = {}
    per_cat: dict[str, int] = {}
    b = Browser()
    # LinkedIn's own Current-company filter (verified live 2026-10-14: the
    # `company="<name>"` param restricts results to people LinkedIn marks as
    # currently AT the company — catches past employees whose headline names
    # no employer, which the card/profile gates cannot). Falls back to the
    # unfiltered search when a company token matches nothing.
    use_cc = bool(CFG["people"].get("search_current_company", True))
    cc = f"&company=%22{urllib.parse.quote(company)}%22" if use_cc else ""

    def _collect(cc_run: str) -> None:
        for cat, term in _people_queries(company, slug_name, small):
            cap = int(targets.get(cat, 3)) * 2 + 2
            if per_cat.get(cat, 0) >= cap:
                continue
            q = term.replace(" ", "%20")
            b.goto(f"https://www.linkedin.com/search/results/people/?keywords={q}"
                   f"{cc_run}&origin=GLOBAL_SEARCH_HEADER")
            b.settle()
            got = 0
            for card in b.page.evaluate(CARD_JS, card_opts):
                if card["url"] not in by_url:
                    by_url[card["url"]] = {"url": card["url"], "text": card["text"], "category": cat}
                    got += 1
            per_cat[cat] = per_cat.get(cat, 0) + got

    try:
        _collect(cc)
        if use_cc and not by_url:
            stats["current_company_fallback"] = True
            _collect("")
    finally:
        b.close()

    stats["raw_cards"] = len(by_url)
    stats["by_category"] = dict(per_cat)
    cands, heal = parsers.run("people", {"cards": list(by_url.values()), "company": company})
    if heal:
        print(f"[self-heal] people parser: {heal['error']} → promoted {heal['promoted']}")
    stats["parsed"] = len(cands)

    # carry the search category onto each parsed candidate (parser drops it)
    cat_by_url = {u: v["category"] for u, v in by_url.items()}
    for c in cands:
        c["category"] = cat_by_url.get(c["url"], "engineer")

    # dedupe by handle AND by (name, headline): LinkedIn can surface the same
    # person under more than one url form across the category queries.
    seen_h, seen_nh, uniq = set(), set(), []
    for c in cands:
        h = c["url"].rstrip("/").split("/in/")[-1].lower()
        nh = (c["name"].lower(), (c.get("headline") or "").lower())
        if h in seen_h or nh in seen_nh:
            continue
        seen_h.add(h)
        seen_nh.add(nh)
        uniq.append(c)
    if len(uniq) != len(cands):
        stats["deduped"] = len(cands) - len(uniq)
    cands = uniq

    # Company relevance is soft by default: enforce a token only when some card
    # actually shows one (deck rarely displays the full legal name). Modes:
    #   soft (default) | strict (always) | off (never). Default OFF now: the
    # category queries already quote the company, and the soft filter was
    # dropping legitimate recruiters (their headline often omits the company).
    mode = CFG["people"].get("company_token_mode", "off")
    if tokens and mode != "off" and cands:
        text_by_url = {c["url"]: (c.get("text") or "").lower() for c in by_url.values()}

        def hit(c: dict) -> bool:
            return any(tok in text_by_url.get(c["url"], "") for tok in tokens)

        if mode == "strict" or any(hit(c) for c in cands):
            before = len(cands)
            cands = [c for c in cands if hit(c)]
            stats["company_filtered"] = before - len(cands)

    # degree policy stays in code
    before = len(cands)
    cands = [c for c in cands if c.get("degree") in CFG["fit"]["allowed_degrees"]]
    stats["degree_filtered"] = before - len(cands)

    # Re-classify by headline (truth), then build a balanced pool for the picker:
    # cap each category, interleave so the list is a MIX rather than whichever
    # query ran first. Category targets are for PICKS; the pool gives headroom.
    buckets: dict[str, list] = {}
    for c in cands:
        c["category"] = _classify(c.get("headline", ""))
        buckets.setdefault(c["category"], []).append(c)
    order = _CATEGORY_ORDER
    pool: list = []
    for cat in order:
        pool += buckets.get(cat, [])[:int(targets.get(cat, 3)) * 2 + 2]
    pool_cap = CFG["people"]["candidates_per_req"]
    # interleave the pool (round-robin) then truncate
    queues = {cat: [c for c in pool if c.get("category") == cat] for cat in order}
    final: list = []
    while len(final) < pool_cap and any(queues.values()):
        for cat in order:
            if queues.get(cat):
                final.append(queues[cat].pop(0))
                if len(final) >= pool_cap:
                    break
    stats["final"] = len(final)
    stats["by_category_final"] = {cat: sum(1 for c in final if c.get("category") == cat) for cat in order}
    return final


# ---------------------------------------------------------------------------
# S6 — read-only sent reconciliation
# ---------------------------------------------------------------------------
def sent_page_text(rounds: int = 10) -> str:
    """Full text of the sent-invitations page.

    The list is LAZY: the first render holds only the newest ~10 invites, so a
    single read reports every earlier send as 'not yet' (and verify then clears
    its sent-guard, which risks a duplicate re-send). Scroll every scrollable
    container to the bottom until the text stops growing (bounded) before
    reading, so reconcile sees the whole list.
    """
    def _len(page) -> int:
        return len(page.evaluate("() => document.body.innerText"))

    b = Browser()
    try:
        b.goto(CFG["human_gate"]["verify_url"])
        b.settle()
        prev = 0
        for _ in range(rounds):
            b.page.evaluate("""
                () => {
                  const scrollers = [...document.querySelectorAll('*')].filter(
                    e => e.scrollHeight > e.clientHeight + 40 &&
                         /(auto|scroll)/.test(getComputedStyle(e).overflowY));
                  for (const e of scrollers) e.scrollTop = e.scrollHeight;
                  window.scrollTo(0, document.body.scrollHeight);
                }""")
            b.page.wait_for_timeout(1200)
            n = _len(b.page)
            if n <= prev:      # list stopped loading → whole list is in the DOM
                break
            prev = n
        return b.page.evaluate("() => document.body.innerText")
    finally:
        b.close()


def profile_headline(url: str) -> str:
    """Live profile headline text for a /in/ URL.

    Search-card headlines are often stale or employer-free (e.g. a contractor
    listed under the agency) — the real profile headline is the authoritative
    employer signal for the company gate. Returns '' on any failure so callers
    treat the profile as unverifiable rather than killing the run.
    """
    if not (url or "").strip().startswith("https://www.linkedin.com/in/"):
        return ""
    b = Browser()
    try:
        b.goto(url.rstrip("/") + "/")
        b.settle()
        h = b.page.evaluate("""
            () => {
              // LinkedIn rotates obfuscated top-card classes AND no longer has
              // an <h1> — read the top-card text lines by position instead:
              // name, headline, tagline come first in 'Primary content'.
              const main = document.querySelector('main');
              if (!main) return '';
              const sec = main.querySelector('section[aria-label*="Primary"]') || main;
              const lines = (sec.innerText || '').split('\\n')
                .map(s => s.trim()).filter(Boolean);
              const stop = new Set(['Message', 'Connect', 'Follow', 'More']);
              const out = [];
              for (const l of lines) {
                if (stop.has(l)) break;
                out.push(l);
                if (out.length >= 4) break;
              }
              return out.join(' | ').slice(0, 300);
            }
        """)
        return h or ""
    except Exception:
        return ""
    finally:
        b.close()
