import re


def parse(raw):
    """raw: {title: document.title, body: body text slice, desc: about-section text, closed: bool}
    -> {title, company, location, posted, description}"""
    parts = [p.strip() for p in (raw.get("title") or "").split("|")]
    title = parts[0] if len(parts) >= 2 else ""
    company = parts[1] if len(parts) >= 3 else ""
    m = re.search(r"([A-Za-z .,']+,\s*[A-Za-z .]+?)\s*·\s*(\d+\s*(?:days?|hours?|weeks?)\s*ago)",
                  raw.get("body") or "")
    return {"title": title[:100], "company": company[:60],
            "location": (m.group(1).strip() if m else ""),
            "posted": (m.group(2) if m else ""),
            "description": (raw.get("desc") or "").strip()[:3500]}
