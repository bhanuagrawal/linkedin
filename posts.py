"""Post-link handling — a LinkedIn POST is not a job page; it's a hiring
announcement whose text embeds one or more job links (usually lnkd.in shares)
and often @mentions the hiring chain.

Detection surfaces:
  linkedin.com/posts/<slug>          — share/permalink page
  linkedin.com/feed/update/urn:li:activity:<id> — feed permalink
  lnkd.in/p/<id>                     — share short link (redirects to either)

Flow: fetch the post with the shared CDP browser → collect lnkd.in /
linkedin-jobs anchors + @mention profile links from the DOM → pair each link
with the title text that precedes it → resolve short links to their final URL
one hop at a time → keep only LinkedIn JOB targets. The pipeline then runs its
normal JD → fit → people flow on the single chosen job.
"""
import re

from core import CFG
from scrape import Browser

POST_URL_RE = re.compile(
    r"linkedin\.com/posts/|linkedin\.com/feed/update/|lnkd\.in/p/", re.I)

_ANCHOR_JS = r"""() => {
  const links = Array.from(document.querySelectorAll('a[href]'))
    .map(a => ({ href: a.href, text: (a.innerText || '').trim() }))
    .filter(x => /lnkd\.in|linkedin\.com\/(jobs\/view|redir\/redirect)|\/jobs\/view\//.test(x.href));
  const people = Array.from(document.querySelectorAll('a[href*="/in/"]'))
    .map(a => {
      let el = a, ctx = '';
      for (let i = 0; i < 8 && el; i++) {
        el = el.parentElement;
        const t = (el.innerText || '').replace(/\n+/g, ' | ').trim();
        if (t.length > 40) { ctx = t.slice(0, 300); break; }
      }
      return { name: (a.innerText || '').trim(), url: a.href.split('?')[0], ctx: ctx };
    })
    .filter(x => x.name && x.name.length < 80 && x.url.includes('/in/'));
  const main = document.querySelector('main') || document.body;
  return {
    title: document.title || '',
    text: (main.innerText || '').slice(0, 6000),
    links: links.slice(0, 40),
    people: people.slice(0, 60),
  };
}"""


def is_post_url(url: str) -> bool:
    return bool(POST_URL_RE.search(url or ""))


def _author_from_title(page_title: str) -> str:
    return (page_title or "").replace("'s Post", "’s Post").split("’s Post")[0].strip()


# Separators that terminate a title right before its link, longest first.
_TITLE_SPLIT_RE = re.compile(r"\s*[-–—:|·]\s*")


def _pair_titles(text: str, urls: list[str]) -> dict[str, str]:
    """For each link needle found in the post text, the job title is the chunk
    between the END of the previous link and the START of this one, trailing
    separators stripped ("Role - Team - Stack - <link>")."""
    out: dict[str, str] = {u: "" for u in urls}
    if not text:
        return out
    hits = []
    for u in urls:
        needle = u.replace("https://", "").replace("http://", "").rstrip("/.")
        pos = text.find(needle)
        if pos >= 0:
            hits.append((pos, needle, u))
    hits.sort()
    start = 0
    for pos, needle, u in hits:
        chunk = text[start:pos].strip()
        start = pos + len(needle)
        title = re.sub(r"(?:https?://)?$", "", chunk)             # current link's scheme prefix
        title = re.sub(r"[\s]*[-–—:|·]\s*$", "", title)          # trailing " - "
        title = re.sub(r"^(?:beginning|📌)?\s*", "", title)
        title = re.sub(r"^(?:.*?(?:we'?re hiring|open positions?|apply now)\s*[:：]\s*)",
                       "", title, flags=re.I | re.S)             # leading post header
        title = re.sub(r"^[|·]\s*", "", title).strip(" -–—:|·\t")
        if 4 <= len(title) <= 90 and "http" not in title.lower() and "#hiring" not in title.lower():
            out[u] = title
    return out


def fetch_post(url: str, stats: dict | None = None) -> dict:
    """Open the post page and return structured pieces BEFORE any resolution.

    {author: {name, url}, text, links: [{href,text}], mentions: [{name,url}]}
    """
    b = Browser()
    try:
        b.goto(url)
        b.settle()
        raw = b.page.evaluate(_ANCHOR_JS)
        # LOGGED-IN share pages render job links as TEXT (no anchors) — mirror
        # the text into synthetic links so resolution still gets them.
        text = raw.get("text", "") or ""
        have = {l["href"] for l in raw.get("links", [])}
        for m in re.finditer(r"(?:https?://)?(?:lnkd\.in/\S+|linkedin\.com/(?:jobs/view/\d+|redir/redirect\?url=\S+))",
                             text):
            synth = m.group(0) if m.group(0).startswith("http") else "https://" + m.group(0)
            if synth not in have:
                raw.setdefault("links", []).append({"href": synth, "text": ""})
                have.add(synth)
        people = raw.get("people", [])
        # author: the /in/ card that carries a degree marker (• 1st/2nd/3rd);
        # title fallback is unreliable on logged-in share pages ("Post | LinkedIn")
        author, author_url = {}, ""
        for p in people:
            t = (p.get("name") or "")
            if ("•" in t or re.search(r"\b[13]st|2nd\b", t)) and "Premium" not in t:
                # headline = the card line after the name/degree lines
                card_lines = [l.strip() for l in p.get("ctx", "").replace(" | ", "\n").split("\n") if l.strip()]
                name_line = t.split("\n")[0].strip(" •")
                hl = ""
                skip = re.compile(r"^[•·\s]*(1st|2nd|3rd\+?|\d+d).*$")
                if name_line in card_lines:
                    idx = card_lines.index(name_line)
                    for cand in card_lines[idx + 1:]:
                        lc = cand.lower()
                        if lc in ("follow", "edited") or skip.match(cand):
                            continue
                        hl = cand[:100]
                        break
                author = {"name": name_line, "url": p["url"], "headline": hl}
                author_url = p["url"]
                break
        if not author:
            author = {"name": _author_from_title(raw.get("title", "")), "url": "", "headline": ""}
        mentions, seen = [], set()
        for p in people:
            u = p["url"].rstrip("/")
            nm = p["name"].split("\n")[0].strip()
            if u in seen or u == author_url.rstrip("/") or not nm or nm.lower() == "premium":
                continue
            seen.add(u)
            mentions.append({"name": nm, "url": u})
        stats["anchors"] = len(raw.get("links", []))
        return {"author": author, "text": text, "links": raw.get("links", []),
                "mentions": mentions}
    finally:
        b.close()


def _unwrap(href: str) -> str:
    """LinkedIn /redir/redirect wrapper → inner URL (reuses shorten's rule)."""
    import urllib.parse
    m = re.search(r"[?&]url=([^&]+)", href or "")
    if m:
        try:
            inner = urllib.parse.unquote(m.group(1))
            if inner.startswith("http"):
                return inner
        except Exception:
            pass
    return href


_HTTP_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/126.0 Safari/537.36")
_STRIP_RE = re.compile(r"<(script|style)[^>]*>.*?</\1>", re.S)
_NOISE_HOSTS = re.compile(r"static\.licdn|linkedin\.com/help|linkedin\.com/legal|static-exp")
_JOB_ID_RE = re.compile(r"/jobs/view/(\d+)")

JOBS_PAGE_JS = r"""() => {
  const out = [];
  for (const a of document.querySelectorAll('a[href*="/jobs/view/"]')) {
    let el = a, title = '';
    for (let i = 0; i < 6; i++) {
      if (!el) break; el = el.parentElement;
      const first = ((el.innerText || '').split('\n')[0] || '').trim();
      if (first.length > 10) { title = first; break; }
    }
    const id = a.href.split('/jobs/view/')[1].split('?')[0].replace(/\/$/, '');
    if (id) out.push({ id: id, title: title, url: a.href.split('?')[0] });
  }
  return out;
}"""


def _interstitial_target(url: str) -> tuple[str, str]:
    """Resolve an lnkd.in short link via its JS-redirect interstitial page.

    The interstitial body prints the final target in plain text. Returns
    (target_url, job_id|'') — job_id set only for /jobs/view/<id> targets.
    """
    import urllib.request
    try:
        req = urllib.request.Request(url, headers={"User-Agent": _HTTP_UA})
        html = urllib.request.urlopen(req, timeout=15).read().decode("utf-8", "ignore")
    except Exception:
        return "", ""
    text = _STRIP_RE.sub(" ", html)
    cands = [c.replace("&amp;", "&") for c in re.findall(r"https?://[^\s\"'<>]+", text)
             if not _NOISE_HOSTS.search(c)]
    for c in cands:
        m = _JOB_ID_RE.search(c)
        if m:
            return c, m.group(1)
    externals = [c for c in cands if "linkedin.com" not in c]
    return (externals[0] if externals else cands[0]), ""


def _norm_title(t: str) -> list[str]:
    return re.findall(r"[a-z0-9#+]+", (t or "").lower().replace("–", "-"))


def _title_overlap(a: str, b: str) -> float:
    ta, tb = _norm_title(a), _norm_title(b)
    if not ta or not tb:
        return 0.0
    return len(set(ta) & set(tb)) / max(len(set(ta)), len(set(tb)))


def match_job_on_li(title: str, company: str) -> tuple[str, str]:
    """Find the LinkedIn twin of an ATS req: jobs-search title+company, first
    card whose normalized title overlaps ≥0.8. Returns (job_id, li_title)."""
    import urllib.parse
    from scrape import Browser
    q = urllib.parse.quote(f"{company} {title}" if company else title)
    b = Browser()
    try:
        b.goto(f"https://www.linkedin.com/jobs/search/?keywords={q}")
        b.settle()
        cards = b.page.evaluate(JOBS_PAGE_JS)
    except Exception:
        return "", ""
    finally:
        b.close()
    best_id, best_title, best_score = "", "", 0.0
    for c in cards:
        li_title = c.get("title", "")
        if not li_title:
            continue
        score = _title_overlap(title, li_title)
        if score > best_score:
            best_id, best_title, best_score = c.get("id", ""), li_title, score
    if best_id and best_score >= 0.8:
        return best_id, best_title
    return "", ""


def resolve_links(links: list[dict], stats: dict | None = None) -> tuple[list[dict], dict]:
    """Resolve every candidate link to its FINAL url and keep job targets.

    Primary: urllib interstitial parse (fast, no browser churn). Fallback:
    one Browser.goto per unresolved candidate. Returns (resolved_list, {id: item}).
    """
    stats = stats if stats is not None else {}
    candidates: dict[str, str] = {}
    for l in links:
        u = (_unwrap(l["href"]) if "/redir/redirect" in l["href"] else l["href"]).split("?")[0]
        if u.startswith("http") and u not in candidates:
            candidates[u] = (l.get("text") or "").strip()
    stats["unique_links"] = len(candidates)

    jobs: dict[str, dict] = {}
    resolved: list[dict] = []
    browser_or_none: Browser | None = None
    try:
        for u, label in candidates.items():
            final, jid = _interstitial_target(u)
            if not final:
                # browser fallback (some codes redirect via HTTP only)
                browser_or_none = browser_or_none or Browser()
                try:
                    browser_or_none.goto(u)
                    browser_or_none.settle()
                    final = (browser_or_none.page.url or u).split("?")[0]
                    m = _JOB_ID_RE.search(final)
                    jid = m.group(1) if m else ""
                except Exception as e:
                    stats.setdefault("resolve_errors", []).append(f"{u} → {str(e)[:60]}")
                    final, jid = u, ""
            item = {"link": u, "final": final, "job_id": jid, "title": label}
            if jid:
                jobs[jid] = item
            resolved.append(item)
    finally:
        if browser_or_none:
            browser_or_none.close()
    stats["resolved_links"] = len(resolved)
    return resolved, jobs


def _company_from_text(text: str) -> str:
    m = re.search(r"\bwe'?re hiring at ([A-Z][\w&.'-]*(?:\s+[A-Z][\w&.'-]*){0,2})", text or "")
    if m:
        return m.group(1).strip()
    m = re.search(r"#([A-Za-z][\w]{2,})", text or "")
    return m.group(1).strip() if m else ""


def extract(url: str, stats: dict | None = None) -> dict:
    """Full post→jobs extraction. Run from pipeline `_run` when is_post_url.

    Returns {author, text, mentions, jobs: {id: item}, external: [...],
             chosen: {id, title}, titles: {link: title}, company}
    """
    stats = stats if stats is not None else {}
    post = fetch_post(url, stats)
    resolved, jobs = resolve_links(post["links"], stats)

    # pair titles: post text contains the SHORT (or plain) needle exactly as
    # scraped; match against every resolved form
    needles = sorted({i["link"] for i in resolved}
                     | {i["final"].split("?")[0] for i in resolved},
                     key=len, reverse=True)
    titles = _pair_titles(post["text"], needles)
    for item in resolved:
        item["title"] = (titles.get(item["link"], "")
                         or titles.get(item["final"].split("?")[0], "") or item["title"]).strip()

    external = [i for i in resolved if not i["job_id"]]
    if not jobs and external:
        company = _company_from_text(post["text"])
        stats["company"] = company
        for e in external:
            if not e["title"]:
                continue
            print(f"[posts] external ATS link '{e['title'][:60]}' — searching LinkedIn twin (company: {company})")
            jid, li_title = match_job_on_li(e["title"], company)
            if jid:
                e["job_id"] = jid
                e["li_title"] = li_title
                jobs[jid] = e

    chosen_id, chosen_title = choose_target(jobs, {i["link"]: i["title"] for i in resolved})
    return {"author": post["author"], "text": post["text"][:1200],
            "mentions": post["mentions"], "jobs": jobs,
            "external": [i for i in resolved if not i["job_id"]],
            "chosen": {"id": chosen_id, "title": chosen_title} if chosen_id else {},
            "titles": {i["link"]: i["title"] for i in resolved},
            "company": _company_from_text(post["text"])}


def choose_target(jobs: dict, titles: dict[str, str]) -> tuple[str, str]:
    """FIRST fitting target by title; else first stable job id (sorted = oldest
    posted first, deterministic). Full LLM fit gate decides after promotion."""
    if not jobs:
        return "", ""
    from evals import fit_title
    for jid, item in sorted(jobs.items()):
        t = titles.get(item.get("link", ""), "") or item.get("title", "")
        if t and fit_title(t) is None:
            return jid, t
    jid = sorted(jobs)[0]
    item = jobs[jid]
    return jid, (item.get("title", "") if isinstance(item, dict) else "")
