#!/usr/bin/env python3
"""Re-judge the jobs of a finished scan report with the LLM FitAssessor.

Use when a scan ran while the evaluator model was down (LLM failures silently
fall back to the keyword filter, so every score is 0 and every family is
"other"). The report keeps the job ids; this re-fetches each JD from the
LinkedIn guest API, re-runs fit.assess, and rewrites the tracker rows
(score/role/company) through tracker.update — statuses are never touched.

  ./.venv/bin/python scripts/rejudge.py state/scan-reports/<ts>.json [--dry]
"""
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import tracker
from fit import assess
from listing_agent import _guest_get, parse_guest_jd

GUEST_API = "https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/{jid}"


def main() -> int:
    args = [a for a in sys.argv[1:]]
    dry = "--dry" in args
    args = [a for a in args if a != "--dry"]
    if not args:
        print(__doc__)
        return 1
    report = json.loads(Path(args[0]).read_text())
    rows = report.get("interested", []) + report.get("not_interested", [])
    out, upserts = [], []
    for r in rows:
        jid = r["id"]
        try:
            jd = parse_guest_jd(_guest_get(GUEST_API.format(jid=jid)))
            title = jd.get("title") or r.get("title", "")
            company = jd.get("company") or r.get("company", "")
            location = jd.get("location") or r.get("location", "")
            v = assess(title, jd.get("description", ""), company, location)
            out.append({"id": jid, "title": title, "company": company,
                        "location": location, "fit": v["fit"], "score": v.get("score", 0),
                        "family": v.get("family", ""), "reason": v.get("reason", ""),
                        "signals": v.get("signals", [])[:3], "source": v.get("source", ""),
                        "url": f"https://www.linkedin.com/jobs/view/{jid}/"})
            print(f"{jid} {title[:40]:42} {company[:20]:22} fit={v['fit']} "
                  f"score={v.get('score', 0):3} [{v.get('source', '')}] {v.get('reason', '')[:70]}")
            if v["fit"]:
                upserts.append({"job_id": jid, "company": company, "role": title,
                                "score": v.get("score", 0),
                                "link": f"https://www.linkedin.com/jobs/view/{jid}/"})
        except Exception as e:
            print(f"{jid} ERROR {str(e)[:120]}")
        time.sleep(1.0)

    if not dry:
        res = tracker.update(upserts)
        print("tracker:", res)
    Path("state/scan-reports/rejudge-latest.json").write_text(
        json.dumps({"rejudged": out}, ensure_ascii=False, indent=1))
    print("wrote state/scan-reports/rejudge-latest.json")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
