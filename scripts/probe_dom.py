"""One-off DOM probe: what does the job-search card markup look like today?"""
import json
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from listing_agent import Session, state_dir

URL = (state_dir() / "daily-scan" / "search-url.txt").read_text().strip()

JS = r"""
async () => {
  const sleep = (ms) => new Promise(r => setTimeout(r, ms));
  await sleep(2000);
  const counts = {};
  for (const e of document.querySelectorAll('[data-view-name]')) {
    const v = e.getAttribute('data-view-name');
    counts[v] = (counts[v] || 0) + 1;
  }
  const compkeys = [];
  for (const e of document.querySelectorAll('[componentkey]')) {
    const v = e.getAttribute('componentkey');
    if (/\d{6,}/.test(v)) compkeys.push(v);
  }
  const anchors = [];
  for (const a of document.querySelectorAll('a[href*="/jobs/view/"], a[href*="/jobs/"]')) {
    anchors.push(a.getAttribute('href').slice(0, 90));
  }
  // find the element that contains the visible title text of a result card
  let cardSample = '';
  const el = [...document.querySelectorAll('li, div')].find(e =>
    e.innerText && e.innerText.includes('Senior Android Video Player Engineer')
    && e.querySelectorAll('*').length < 400);
  if (el) {
    cardSample = '<' + el.tagName.toLowerCase() + ' ' +
      [...el.attributes].map(a => `${a.name}="${a.value.slice(0, 80)}"`).join(' ') + '>';
  }
  // dump ancestors + attrs of an element with a /jobs/view anchor OR search-card-ish node
  let inner = '';
  const listEl = el && el.parentElement;
  if (listEl) inner = listEl.outerHTML.slice(0, 2500);
  return { counts, compkeys: compkeys.slice(0, 10), anchors: anchors.slice(0, 8),
           anchorCount: anchors.length, cardSample, inner };
}
"""

s = Session(headless=True)
try:
    s.goto(URL)
    s.settle(6000)
    print(json.dumps(s.page.evaluate(JS), indent=1))
finally:
    s.close()
