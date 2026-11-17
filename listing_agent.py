"""Listing scan agent — dedicated-browser edition.

Opens a LinkedIn job-search link (profile-specific URLs included) in a
DEDICATED persistent Playwright session (cookies live in
state/linkedin-profile/ — you log in once with `login`), extracts the FIRST
page of job cards, then processes each job WITHOUT the browser: the job
description comes from LinkedIn's guest API (jobs-guest/jobs/api/jobPosting/<id>
via plain urllib — no login needed, proven live). Fit judgment reuses the
existing FitAssessor (fit.assess — untouched), processed ids are tracked in
state/seen-reqs.txt (same ledger the scan utility uses), and a digest is
written to state/runs/<run_id>.log + state/scan-reports/<ts>.json.

Self-contained: this module only READS existing pieces (fit.assess,
scrape.fetch_job, parsers.load, core.State/RunLog) and modifies no existing
agent, parser, or pipeline file. Outreach stays a separate explicit flow.

CLI:
  python -m listing_agent login              # dedicated browser → log in once
  python -m listing_agent probe <search-url> # DOM probe for card structure
  python -m listing_agent run <search-url>   # blocking scan, live progress lines
  python -m listing_agent start <search-url> # background run; prints {run_id,...}
  python -m listing_agent poll <run_id> [n]  # new log lines + JSON tail
  python -m listing_agent check-guest        # re-test latest guest-JD fixture
"""
import json
import re
import sys
import time
import html as ihtml
import urllib.error
import urllib.request
from datetime import datetime

from core import CFG, State, RunLog, git_commit, state_dir
from posts import _HTTP_UA

GUEST_API = "https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/{jid}"
GUEST_LISTING = ("https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search?"
                 "{qs}&start={start}")
GUEST_SEARCH_PAGE = "https://www.linkedin.com/jobs/search/?{qs}"
GUEST_ATTEMPTS = 3
GUEST_BACKOFF = [3, 6, 12]
PACING_S = 0.6        # politeness gap between guest API calls
PAGE_CAP = 25         # first page only
LOGIN_TIMEOUT_S = 1800
TIME_AGO_RE = re.compile(r"^\d+\s*(min(?:ute)?|hour|day|week|month)s?\s+ago", re.I)


def profile_dir():
    d = state_dir() / "linkedin-profile"
    d.mkdir(parents=True, exist_ok=True)
    return d


# ---------------------------------------------------------------------------
# Dedicated persistent browser session
# ---------------------------------------------------------------------------
class Session:
    """Persistent context whose storage lives in state/linkedin-profile/.

    Headed for login; scans default to headless (the profile already carries
    the cookies). Every run can re-attach — no manual cookie exports.
    """

    def __init__(self, headless: bool = True):
        from playwright.sync_api import sync_playwright
        self._pw = sync_playwright().start()
        self.ctx = self._pw.chromium.launch_persistent_context(
            str(profile_dir()), headless=headless, channel="chrome",
            viewport={"width": 1600, "height": 1000})
        self.page = self.ctx.pages[0] if self.ctx.pages else self.ctx.new_page()

    def goto(self, url: str, timeout_ms: int = 45000) -> None:
        for _ in range(3):
            try:
                self.page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
                return
            except Exception:
                self.page.wait_for_timeout(2000)
        raise RuntimeError(f"goto failed: {url[:100]}")

    def settle(self, ms: int = 4500) -> None:
        self.page.wait_for_timeout(ms)

    def logged_in(self) -> bool:
        """Check the CURRENT page only — no navigation (would interrupt typing)."""
        this_url = self.page.url or ""
        if "/feed" not in this_url:
            return False
        body = (self.page.evaluate("() => document.body.innerText.slice(0, 600)") or "")
        return "Sign in" not in body and len(body) > 200

    def close(self) -> None:
        try:
            self.ctx.close()
        finally:
            self._pw.stop()


def _wait_login(session: Session) -> bool:
    """Poll until the dedicated session sees a logged-in LinkedIn feed."""
    session.goto("https://www.linkedin.com/login")
    session.settle(2500)
    end = time.time() + LOGIN_TIMEOUT_S
    while time.time() < end:
        try:
            if session.logged_in():
                return True
        except Exception:
            pass
        session.settle(4000)
    return False


# ---------------------------------------------------------------------------
# First-page card extraction on the rendered search-results page
# ---------------------------------------------------------------------------
# Proven live (2026-10-21 layout drift): cards are role="button" divs under
# [data-testid="lazy-column"], carrying componentkey="job-card-component-ref-<id>".
# The older [data-view-name="job-search-job-card"] wrappers and [data-job-id]
# vanished from the October 2026 AI-search UI; /jobs/view/ anchors now appear
# only in the detail pane, not on result cards. Componentkey is the primary
# source; legacy selectors stay as fallbacks for old layouts. Card innerText
# pipes the lines: Title | Title | Company | Location | status | Posted X ago.
LISTING_CARDS_JS = r"""
async () => {
  const sleep = (ms) => new Promise(r => setTimeout(r, ms));
  const seen = new Set();
  const out = [];
  const push = (id, el) => {
    if (!/^\d{8,}$/.test(id || '') || seen.has(id)) return;
    seen.add(id);
    let text = (el.innerText || '').replace(/\n+/g, ' | ').trim();
    out.push({ id: id, title: '', text: text.slice(0, 300) });
  };
  const collect = () => {
    // primary (2026-10-21 layout): componentkey ends in the job id
    for (const e of document.querySelectorAll('[componentkey]')) {
      const id = (e.getAttribute('componentkey').match(/job-card-component-ref-(\d{8,})$/) || [])[1] || '';
      if (id) push(id, e);
    }
    // legacy fallbacks (old search layouts)
    for (const c of document.querySelectorAll('[data-view-name="job-search-job-card"]')) {
      const key = c.querySelector('[componentkey]');
      const id = key ? ((key.getAttribute('componentkey').match(/(\d{8,})$/) || [])[1] || '') : '';
      if (id) push(id, c);
    }
    for (const e of document.querySelectorAll('[data-job-id], [data-occludable-job-id]')) {
      const id = e.getAttribute('data-job-id') || e.getAttribute('data-occludable-job-id');
      push(id, e.matches('a') ? e : (e.querySelector('a') || e));
    }
    for (const a of document.querySelectorAll('a')) {
      const m = (a.getAttribute('href') || '').match(/\/jobs\/view\/(\d+)/);
      if (m) push(m[1], a);
    }
  };
  collect();
  return out;
}
"""


def _card_metas(card: dict) -> dict:
    """Card-text heuristics for fallback info (guest JD overwrites them).

    Search-results card text comes pipe-separated as
    Title | Title | Company | Location | status | … | Posted X ago
    — parse positionally: strip the leading variant, take company at line 2,
    location at line 3 (skipping noise tokens).
    """
    lines = [l.strip() for l in card.get("text", "").split(" | ") if l.strip()]
    out = {"title": (lines[0].removeprefix("Selected, ") if lines else "")}
    noise = ("connections work", "connection works", "connections work here", "company alumni",
             "school alumni", "alumni works", "inr/", "/yr", "inr -", "saved", "viewed",
             "applied", "promoted", "be an early applicant", "easy apply", "·")

    def clean(i: int) -> str:
        if i >= len(lines):
            return ""
        return lines[i] if not any(n in lines[i].lower() for n in ("connections", "alumni")) else ""

    company = clean(2)                          # Title | Title | COMPANY
    location = clean(3)                         # …| LOCATION unless it's a noise line
    for tok in ("posted", "ago", "inr", "connections", "alumni", "easy apply", "viewed",
                "saved", "applied", "early applicant", "remote -"):
        if location and tok in location.lower():
            location = ""
            break
    return {"title": out["title"], "company": company[:60], "location": location[:70]}


# ---------------------------------------------------------------------------
# No-login fetches (guest API) — primary for job DETAILS, fallback for listing
# ---------------------------------------------------------------------------
def _guest_get(url: str) -> str:
    """Plain urllib GET, no LinkedIn login. 429 → spaced retries; then raise."""
    last = ""
    waits = [0] + GUEST_BACKOFF
    for i, wait in enumerate(waits):
        if wait:
            time.sleep(wait)
        try:
            req = urllib.request.Request(url, headers={
                "User-Agent": _HTTP_UA,
                "Accept-Language": "en-US,en;q=0.9",
                "Accept": "text/html,application/xhtml+xml"})
            with urllib.request.urlopen(req, timeout=25) as r:
                if r.status == 200:
                    return r.read().decode("utf-8", "ignore")
                last = f"HTTP {r.status}"
        except urllib.error.HTTPError as e:
            last = f"HTTP {e.code}"
            if e.code != 429:
                raise
        except Exception as e:
            last = str(e)[:100] + f" (attempt {i + 1})"
    raise RuntimeError(f"guest API failed after {len(waits)} attempts: {last}")


def parse_guest_jd(html: str) -> dict:
    """Pure: guest jobPosting HTML → the SAME shape scrape.fetch_job returns."""
    if not html or len(html) < 400:
        raise ValueError("empty guest page")
    m = re.search(r'<h2[^>]*class="[^"]*top-card-layout__title[^"]*"[^>]*>([\s\S]{2,200}?)</h2>', html)
    title = ihtml.unescape(m.group(1)).strip() if m else ""
    if not title:
        m = re.search(r'<meta property="og:title" content="([^"]{2,190})"', html)
        if m:
            title = ihtml.unescape(m.group(1)).split(" | ")[0].strip()
    if not title:
        raise ValueError("no title in guest page (shape drift?)")
    m = re.search(r'topcard__org-name-link[\s\S]{0,500}?>([\s\S]{1,80}?)</a>', html)
    company = ihtml.unescape(re.sub(r"<[^>]+>", "", m.group(1))).strip(" \n\t-·") if m else ""
    m = re.search(r'posted-time-ago__text[^>]*>([\s\S]{1,60}?)<', html)
    posted = ihtml.unescape(m.group(1)).strip() if m else ""
    loc = ""
    for sm in re.finditer(r'topcard__flavor[^"]*"[^>]*>([\s\S]{1,80}?)</span>', html):
        txt = ihtml.unescape(re.sub(r"<[^>]+>", "", sm.group(1))).strip()
        if txt and txt != company and not TIME_AGO_RE.match(txt):
            loc = txt[:70]
            break
    m = re.search(r'show-more-less-html__markup[^>]*>([\s\S]{100,}?)</div>', html)
    desc = re.sub(r"<[^>]+>", " ", m.group(1)) if m else ""
    desc = ihtml.unescape(re.sub(r"\s+", " ", desc)).strip()[:3500]
    return {"title": title[:100], "company": company[:60], "location": loc,
            "posted": posted, "description": desc,
            "active": not re.search(r"No longer accepting applications", html, re.I)}


def _save_guest_fixture(job_id: str, html: str, err: str) -> str:
    d = state_dir() / "fixtures"
    d.mkdir(parents=True, exist_ok=True)
    p = d / f"listing-jd-{datetime.now().strftime('%Y%m%d-%H%M%S')}.json"
    p.write_text(json.dumps({"job_id": job_id, "input": html[:20000],
                             "error": "parse_guest_jd failed"}, indent=1))
    return str(p)


def _jd_for(card: dict, emit) -> tuple[dict, str]:
    """Fresh JD for one card: guest API (no login) → dedicated session fallback."""
    jid = card["id"]
    html_ = ""
    try:
        html_ = _guest_get(GUEST_API.format(jid=jid))
        jd = parse_guest_jd(html_)
        if not jd["title"] and card.get("title"):
            jd["title"] = card["title"]
        return jd, "guest-api"
    except Exception as e:
        fixture = _save_guest_fixture(jid, html_, str(e))
        emit(f"jd {jid}: guest API failed ({str(e)[:90]}) — fixture {fixture} — Chrome fallback")
        from scrape import fetch_job
        req = fetch_job(f"https://www.linkedin.com/jobs/view/{jid}/")
        if not req.get("title") and card.get("title"):
            req["title"] = card["title"]
        return req, "chrome"


def _dedicated_cards(listing_url: str, emit) -> list[dict]:
    """First-page cards from the DEDICATED session (your URL, your filters)."""
    s = Session(headless=False)
    try:
        s.goto(listing_url)
        s.settle()
        if "Sign in" in (s.page.evaluate("() => document.body.innerText.slice(0, 400)") or ""):
            raise RuntimeError("not logged in — run: python -m listing_agent login")
        cards = s.page.evaluate(LISTING_CARDS_JS) or []
        emit(f"listing: {len(cards)} first-page cards from the dedicated browser")
        for c in cards:
            c.update(_card_metas(c))
        return cards
    finally:
        s.close()


def _guest_cards(listing_url: str, emit) -> list[dict]:
    """Fallback: guest jobs search page via the EXISTING jobs parser (reused)."""
    from urllib.parse import urlencode, quote
    keep = {k: v for k, v in urlparse_qs(listing_url).items()
            if k not in ("currentJobId", "referralSearchId", "start")}
    qs = urlencode(keep, quote_via=quote)
    htmls = []
    try:
        htmls.append(_guest_get(GUEST_SEARCH_PAGE.format(qs=qs)))
        emit("listing: guest jobs-search page fetched (no login)")
    except Exception as e:
        emit(f"listing: guest page failed ({str(e)[:80]}) — seeMore API")
        try:
            htmls.append(_guest_get(GUEST_LISTING.format(qs=qs, start=0)))
        except Exception as e2:
            emit(f"listing: guest API also failed — {str(e2)[:80]}")
            return []
    if not any(htmls):
        return []
    import parsers
    jobs = parsers.load("jobs")(htmls)
    for j in jobs:
        j.setdefault("text", "")
    return jobs[:PAGE_CAP]


def urlparse_qs(url: str) -> dict:
    from urllib.parse import parse_qsl, urlsplit
    return dict(parse_qsl(urlsplit(url).query, keep_blank_values=True))


# ---------------------------------------------------------------------------
# The run
# ---------------------------------------------------------------------------
def run_scan(listing_url: str, emit, run_id: str | None = None) -> dict:
    run_id = run_id or f"listing-{datetime.now().strftime('%Y%m%d-%H%M%S')}"
    runlog = RunLog(CFG["paths"]["state_dir"], run_id)

    def emit2(msg: str) -> None:
        runlog.append(msg)
        try:
            emit(msg)
        except Exception:
            pass

    try:
        result = _scan(listing_url, emit2)
    except Exception as e:
        emit2(f"error: {str(e)[:200]}")
        result = {"status": "error", "detail": str(e)[:300]}
    result["run_id"] = run_id
    emit2(f"done: {result.get('status')}")
    try:
        (runlog.path.parent / f"{run_id}.json").write_text(
            json.dumps(result, ensure_ascii=False, indent=1))
    except Exception:
        pass
    return result


def _scan(listing_url: str, emit) -> dict:
    emit(f"listing: {listing_url[:110]}")
    cards = _dedicated_cards(listing_url, emit)
    if not cards:
        emit("listing: dedicated session yielded 0 — guest listing fallback")
        cards = _guest_cards(listing_url, emit)

    uniq: dict[str, dict] = {}
    for c in cards:
        if c.get("id") and c["id"].isdigit():
            uniq.setdefault(c["id"], c)
    page = list(uniq.items())[:PAGE_CAP]
    emit(f"listing: {len(page)} unique jobs on the first page (cap {PAGE_CAP})")

    state = State(CFG["paths"]["state_dir"])
    seen = state.ids()
    fresh = [c for jid, c in page if jid not in seen]
    skipped = len(page) - len(fresh)
    emit(f"tracking: {len(fresh)} fresh, {skipped} already processed (state/seen-reqs.txt)")

    from fit import assess
    interested, not_interested, errors = [], [], []
    for card in fresh:
        jid = card["id"]
        try:
            req, src = _jd_for(card, emit)
            title = req.get("title", "") or card.get("title", "")
            company = req.get("company", "") or card.get("company", "")
            emit(f"jd {jid}: '{title[:52]}' @ {company or '?'} ({req.get('location', '')})"
                 f" [{src}, {req.get('posted', '') or 'just posted'}]")
            if not req.get("active", True):
                emit(f"fit {jid}: inactive posting — skipped")
                errors.append({"id": jid, "error": "inactive posting"})
                continue
            verdict = assess(title, req.get("description", ""), company,
                             req.get("location", ""))
            row = {"id": jid, "title": title, "company": company,
                   "location": req.get("location", ""), "posted": req.get("posted", ""),
                   "family": verdict.get("family", "other"),
                   "score": verdict.get("score", 0), "reason": verdict.get("reason", ""),
                   "signals": verdict.get("signals", [])[:3],
                   "source": verdict.get("source", ""),
                   "url": f"https://www.linkedin.com/jobs/view/{jid}/"}
            if verdict["fit"]:
                interested.append(row)
                emit(f"fit {jid}: INTERESTED — {verdict['reason']} (score {verdict['score']}, {verdict.get('source', '')})")
            else:
                not_interested.append(row)
                emit(f"fit {jid}: not interested — {verdict['reason']}")
        except Exception as e:
            emit(f"error: job {jid} — {str(e)[:140]}")
            errors.append({"id": jid, "error": str(e)[:140]})
        time.sleep(PACING_S)

    judged = [r["id"] for r in interested + not_interested]
    if judged:
        state.mark(state.seen_reqs, judged)

    # Job tracker: every judged INTERESTED job lands in jobs.csv as
    # "no action yet"; not-interested rows are NOT tracked (digest only).
    if interested:
        from tracker import update as tracker_update
        t = tracker_update([
            {"job_id": r["id"], "company": r.get("company", ""),
             "role": r.get("title", ""), "score": r.get("score", ""),
             "link": r.get("url", "")} for r in interested])
        emit(f"tracker: {t['added']} added / {t['updated']} refreshed → jobs.csv "
             f"({t['total']} tracked)")

    interested.sort(key=lambda r: -r["score"])
    result = {"status": "reported",
              "listing": listing_url[:200],
              "first_page_jobs": len(page),
              "fresh": len(fresh), "skipped_seen": skipped,
              "interested": interested,
              "not_interested": [{"id": r["id"], "title": r["title"], "company": r["company"],
                                  "reason": r["reason"]} for r in not_interested],
              "errors": errors[:10]}
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    rep_dir = state_dir() / "scan-reports"
    rep_dir.mkdir(parents=True, exist_ok=True)
    rep = rep_dir / f"{stamp}.json"
    rep.write_text(json.dumps(result, ensure_ascii=False, indent=1))
    result["report_file"] = str(rep)
    git_commit(f"listing scan: {len(fresh)} fresh, {len(interested)} interested, "
               f"{len(not_interested)} not — first page of {listing_url[:60]}")
    return result


# ---------------------------------------------------------------------------
# start/poll mirror of cli.py (self-contained; cli.py untouched)
# ---------------------------------------------------------------------------
def _stream(msg: str) -> None:
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


def _start(url: str) -> None:
    import subprocess
    run_id = f"listing-{datetime.now().strftime('%Y%m%d-%H%M%S')}"
    runs = state_dir() / "runs"
    runs.mkdir(parents=True, exist_ok=True)
    args = [sys.executable, "-m", "listing_agent", "_work", url, "--run-id", run_id]
    with open(runs / f"{run_id}.out", "ab") as fh:
        subprocess.Popen(args, stdout=fh, stderr=subprocess.STDOUT,
                         stdin=subprocess.DEVNULL, start_new_session=True)
    print(json.dumps({"run_id": run_id, "log": str(runs / f"{run_id}.log"),
                      "poll": f"{sys.executable} -m listing_agent poll {run_id} 0"}), flush=True)


def _work(url: str, run_id: str) -> None:
    try:
        run_scan(url, _stream, run_id=run_id)
    except Exception as e:
        runs = state_dir() / "runs"
        runs.mkdir(parents=True, exist_ok=True)
        (runs / f"{run_id}.log").open("a").write(f"[error] {str(e)[:200]}\n")
        (runs / f"{run_id}.json").write_text(
            json.dumps({"status": "error", "detail": str(e)[:300]}))


def _poll(run_id: str, since: int) -> None:
    runs = state_dir() / "runs"
    log, res = runs / f"{run_id}.log", runs / f"{run_id}.json"
    lines = log.read_text().splitlines() if log.exists() else []
    for line in lines[since:]:
        print(line, flush=True)
    done = res.exists()
    tail: dict = {"next_line": len(lines), "done": done}
    if done:
        try:
            tail["result"] = json.loads(res.read_text())
            tail["status"] = tail["result"].get("status")
        except Exception:
            pass
    print(json.dumps(tail, ensure_ascii=False), flush=True)


def _login() -> None:
    """Open the dedicated browser headed; wait for a manual LinkedIn login."""
    print("dedicated browser opening — log in to LinkedIn in that window.", flush=True)
    print(f"(profile: {profile_dir()}; auto-closes within {LOGIN_TIMEOUT_S // 60} minutes "
          "after the feed loads)", flush=True)
    s = Session(headless=False)
    try:
        ok = _wait_login(s)
        print("logged in — profile saved. This window can be closed." if ok
              else "login not detected in time — profile kept; try again.", flush=True)
    finally:
        s.close()


def _probe(url: str) -> None:
    """DOM structure dump for card-extraction tuning (no scan side effects)."""
    import json as _json
    s = Session(headless=False)
    try:
        s.goto(url)
        s.settle()
        info = s.page.evaluate("""() => ({
            url: location.href.slice(0, 120),
            dataJobId: [...new Set([...document.querySelectorAll('[data-job-id],[data-occludable-job-id]')]
                      .map(e => e.getAttribute('data-job-id') || e.getAttribute('data-occludable-job-id')))].slice(0, 30),
            jobViewAnchors: [...new Set([...document.querySelectorAll('a[href*="/jobs/view/"]')]
                      .map(a => a.href.split('?')[0]))].slice(0, 30),
            bodyHead: (document.body.innerText || '').slice(0, 500).replace(/\\n+/g, ' | ')
        })""")
        print(_json.dumps(info, ensure_ascii=False, indent=1))
        cards = s.page.evaluate(LISTING_CARDS_JS)
        print(f"LISTING_CARDS_JS: {len(cards)} cards")
        print(_json.dumps(cards[:12], ensure_ascii=False, indent=1))
    finally:
        s.close()


def _check_guest() -> None:
    fx = sorted((state_dir() / "fixtures").glob("listing-jd-*.json"),
                key=lambda p: p.stat().st_mtime, reverse=True)
    if not fx:
        print("no fixture for listing-jd — nothing to check")
        return
    data = json.loads(fx[0].read_text())
    try:
        out = parse_guest_jd(data["input"])
        err = None
    except Exception as e:
        out, err = {}, str(e)
    print(f"fixture: {fx[0].name}\noutput : {json.dumps(out)[:200]}\n"
          + ("PASS" if err is None else f"FAIL: {err}"))
    raise SystemExit(0 if err is None else 1)


def main() -> None:
    args = sys.argv[1:]
    if not args:
        print(__doc__)
        return
    cmd = args[0]
    if cmd == "login":
        _login()
    elif cmd == "probe" and len(args) > 1:
        _probe(args[1])
    elif cmd == "run" and len(args) > 1:
        print(json.dumps(run_scan(args[1], _stream), ensure_ascii=False, indent=1))
    elif cmd == "start" and len(args) > 1:
        _start(args[1])
    elif cmd == "_work" and len(args) > 1:
        url, run_id, i = args[1], "", 2
        while i < len(args):
            if args[i] == "--run-id":
                run_id, i = args[i + 1], i + 2
            else:
                i += 1
        _work(url, run_id)
    elif cmd == "poll":
        _poll(args[1], int(args[2]) if len(args) > 2 else 0)
    elif cmd == "check-guest":
        _check_guest()
    else:
        print(__doc__)


if __name__ == "__main__":
    main()
