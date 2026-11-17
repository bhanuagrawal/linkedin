import re

JOB_RE = re.compile(
    r'data-entity-urn="urn:li:jobPosting:(\d+)"[\s\S]*?<h3[^>]*>\s*([^<]+?)\s*</h3>'
    r'[\s\S]*?<h4[^>]*>[\s\S]*?<a[^>]*>\s*([^<]+?)\s*</a>'
    r'[\s\S]*?job-search-card__location">\s*([^<]+?)\s*<'
    r'[\s\S]*?datetime="([^"]+)"')


def parse(html_pages):
    """html_pages: list[str] of guest-API HTML. -> list of job dicts."""
    jobs = {}
    for html in html_pages:
        for m in JOB_RE.finditer(html):
            jid, title, company, loc, dt = m.groups()
            jobs[jid] = {"id": jid, "title": title.strip()[:90], "company": company.strip()[:50],
                         "location": loc.strip()[:60], "posted": dt[:10]}
    return list(jobs.values())
