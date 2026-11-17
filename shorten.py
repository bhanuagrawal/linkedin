"""Short links per the house workflow (CLAUDE.md step 2):
- Target: career-site/ATS URL if the posting applies off-LinkedIn, else the LinkedIn URL.
- Service: da.gd (instant 301, no interstitial). Fallback: is.gd. Never tinyurl.
"""
import re
import urllib.parse
import urllib.request

from core import CFG

ATS_MARKS = ("rippling", "greenhouse", "lever", "workday", "myworkdayjobs",
             "ashbyhq", "smartrecruiters", "jobvite", "breezy", "recruitee",
             "successfactors", "taleo", "icims", "g.co", "boards.greenhouse",
             "zohorecruit", "clanx")


def _unwrap_linkedin_redir(url: str) -> str:
    """Decode LinkedIn's external-apply wrapper: /redir/redirect?url=<encoded>."""
    m = re.search(r"[?&]url=([^&]+)", url or "")
    if m:
        try:
            inner = urllib.parse.unquote(m.group(1))
            if inner.startswith("http"):
                return inner
        except Exception:
            pass
    return url


def apply_target(apply_href: str, linkedin_url: str) -> str:
    """Workflow step 1: career-site URL if it applies off-LinkedIn, else LinkedIn URL.

    Unwraps LinkedIn's /redir/redirect so we get the real company career-site URL
    (the short link must point there, not at LinkedIn).
    """
    if apply_href:
        href = _unwrap_linkedin_redir(apply_href)
        low = href.lower()
        if "linkedin.com" not in low or any(a in low for a in ATS_MARKS):
            return href
    return linkedin_url


def resolve_redirect(url: str, browser) -> str:
    """Follow one hop to the final career-site URL (workflow: 'grab the final direct job URL')."""
    try:
        browser.goto(url)
        browser.page.wait_for_timeout(2500)
        final = browser.page.url
        return final if final and "linkedin.com" not in final else url
    except Exception:
        return url


def follow_redirect(url: str) -> str:
    """Follow HTTP redirects with urllib (no browser) to the canonical URL."""
    if not (url or "").startswith("http"):
        return url
    try:
        req = urllib.request.Request(
            url, headers={"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)"})
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.geturl() or url
    except Exception:
        return url


def shorten(url: str) -> str:
    """da.gd first (instant 301), is.gd fallback. Returns the short URL."""
    urls = [CFG["shortener"]["primary"] + urllib.parse.quote(url, safe=""),
            CFG["shortener"]["fallback"] + urllib.parse.quote(url, safe="")]
    last = ""
    for endpoint in urls:
        try:
            with urllib.request.urlopen(endpoint, timeout=15) as r:
                out = r.read().decode().strip()
            if out.startswith("http") and len(out) < 100 and "error" not in out.lower():
                return out
            last = out[:80]
        except Exception as e:
            last = str(e)[:80]
    raise RuntimeError(f"both shorteners failed for {url}: {last}")
