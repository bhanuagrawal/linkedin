import re

DEG_RE = re.compile(r"^•?\s*(1st|2nd|3rd\+?)$")
# degree marker appended to the name on one line ("Gaurav Tiwari • 1st")
TRAILING_DEG_RE = re.compile(r"\s*[•·]?\s*(1st|2nd|3rd\+?)\s*$")


def parse(inp):
    """inp: {cards: [{url, text}], company: str} -> list of candidate dicts.

    Pure text shaping: extracts name/headline/degree/url from each card. Company
    relevance and degree policy are NOT applied here (they live in
    scrape.search_people) so a long/legal company name can't silently drop every
    card.
    """
    out, seen = [], set()
    for card in inp.get("cards", []):
        text = card.get("text", "")
        parts = [p.strip() for p in text.split("|")]
        if not parts:
            continue
        name = parts[0].strip(" •")
        deg, headline = "3rd+", ""
        tm = TRAILING_DEG_RE.search(name)
        if tm:  # name and degree share one segment
            deg = tm.group(1)
            name = name[:tm.start()].strip(" •")
        for i, p in enumerate(parts[1:], start=1):
            m = DEG_RE.match(p)
            if m:
                deg = m.group(1)
                rest = [x for x in parts[i + 1:] if x and not x.startswith("View") and "mutual" not in x]
                headline = rest[0] if rest else ""
                break
        else:
            # no degree marker on the card — still a person; grab the best segment
            rest = [x for x in parts[1:] if x and not x.startswith("View") and "mutual" not in x]
            headline = rest[0] if rest else ""
        if deg.startswith("3rd"):
            deg = "3rd+"
        url = card.get("url", "")
        if not name or not url or url in seen:
            continue
        out.append({"name": name, "headline": headline[:100], "degree": deg, "url": url})
        seen.add(url)
    return out
