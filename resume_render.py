"""Deterministic LaTeX renderer + compiler for the single-page Jake-format resume.

Input: one resolved document from resume_cv.resolve(). Output: a .tex string that
is byte-identical in geometry to templates/cv-jake.tex (the frozen
preamble). The renderer escapes all content, so it is structurally impossible for
it to emit a raw em dash or a tilde — that is the whole point of moving this out
of a hand-written .tex.
"""
from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from core import CFG, ROOT

_SPECIAL = {"\\": "\\textbackslash{}", "&": "\\&", "%": "\\%", "$": "\\$",
            "#": "\\#", "_": "\\_", "{": "\\{", "}": "\\}"}


def _esc_plain(s: str) -> str:
    # Safety net first: collapse any AI-tell character that slipped into data.
    s = (s or "").replace("\u2014", ", ").replace("\u223c", "around ")
    s = re.sub(r"[\\&%$#_{}]", lambda m: _SPECIAL[m.group(0)], s)
    s = s.replace("\u00b7", "$\\cdot$")          # middle dot -> LaTeX \cdot
    return s


def esc(s: str) -> str:
    """Escape text for LaTeX, honouring **bold** markup only."""
    parts = re.split(r"(\*\*.+?\*\*)", s or "")
    out = []
    for p in parts:
        if len(p) > 4 and p.startswith("**") and p.endswith("**"):
            out.append("\\textbf{" + _esc_plain(p[2:-2]) + "}")
        else:
            out.append(_esc_plain(p))
    return "".join(out)


BEGIN_MARK = "\\begin{document}"
BODY_MARK = "<<<RESUME_BODY>>>"


def template() -> str:
    path = ROOT / CFG["resume"].get("template", "templates/cv-jake.tex")
    return path.read_text()


def preamble() -> str:
    return template().split(BODY_MARK)[0]


def render_tex(doc: dict, email: str) -> str:
    cfg = CFG["resume"]
    h = doc["header"]

    contact = []
    if cfg.get("header_include_phone", True):
        contact.append(_esc_plain(h["phone"]))
    contact.append(
        f"\\href{{mailto:{email}}}{{\\raisebox{{-0.2\\height}}\\faEnvelope\\ "
        f"\\underline{{{_esc_plain(email)}}}}}")
    contact.append(
        f"\\href{{{h['linkedin_url']}}}{{\\raisebox{{-0.2\\height}}\\faLinkedin\\ "
        f"\\underline{{{_esc_plain(h['linkedin_label'])}}}}}")
    if not cfg.get("no_github_link", False):
        contact.append(
            f"\\href{{{h['github_url']}}}{{\\raisebox{{-0.2\\height}}\\faGithub\\ "
            f"\\underline{{{_esc_plain(h['github_label'])}}}}}")

    body = []
    body.append(
        "\\begin{center}\n"
        f"    {{\\Huge\\scshape {_esc_plain(h['name'])}}} \\\\ \\vspace{{2pt}}\n"
        "    \\small " + " ~ \\textbar ~\n    ".join(contact) + "\n"
        "\\end{center}"
    )

    body.append("%----------- SUMMARY -----------\n"
                "\\section{Summary}\n"
                f"\\small{{{esc(doc['summary'])}}}\n"
                "\\vspace{-4pt}\\vspace{\\fitgap}")

    exp = ["%----------- EXPERIENCE -----------", "\\section{Experience}",
           "  \\resumeSubHeadingListStart"]
    for role in doc["experience"]:
        exp.append("\n    \\resumeSubheading\n"
                   f"      {{{esc(role['company'])}}}{{{esc(role['dates'])}}}\n"
                   f"      {{{esc(role['title'])}}}{{{esc(role['location'])}}}\n"
                   "      \\resumeItemListStart")
        exp += [f"        \\resumeItem{{{esc(b)}}}" for b in role["bullets"]]
        exp.append("      \\resumeItemListEnd\\vspace{\\fitgap}")
    exp.append("  \\resumeSubHeadingListEnd")
    body.append("\n".join(exp))

    proj = ["%----------- PROJECTS -----------", "\\section{Projects}",
            "    \\resumeSubHeadingListStart"]
    for p in doc["projects"]:
        proj.append("      \\resumeProjectHeading\n"
                    f"          {{\\textbf{{{esc(p['name'])}}} $|$ \\emph{{{esc(p['stack'])}}}}}{{{esc(p['dates'])}}}\n"
                    "          \\resumeItemListStart")
        proj.append(f"                \\resumeItem{{{esc(p['bullet'])}}}")
        proj.append("          \\resumeItemListEnd\\vspace{\\fitgap}")
    proj.append("    \\resumeSubHeadingListEnd")
    body.append("\n".join(proj))

    sk = ["%----------- SKILLS -----------", "\\section{Technical Skills}",
          " \\begin{itemize}[leftmargin=0.15in, label={}]", "    \\small{\\item{"]
    lines = [f"     \\textbf{{{esc(s['label'])}}}{{: {esc(s['text'])}}}" for s in doc["skills"]]
    sk.append(" \\\\\n".join(lines))
    sk += ["    }}", " \\end{itemize}"]
    body.append("\n".join(sk))

    e = doc.get("education")
    if e:
        body.append("%----------- EDUCATION -----------\n"
                    "\\section{Education}\n"
                    "  \\resumeSubHeadingListStart\n"
                    "    \\resumeSubheading\n"
                    f"      {{{esc(e['institution'])}}}{{{esc(e['dates'])}}}\n"
                    f"      {{{esc(e['degree'])}}}{{{esc(e['location'])}}}\n"
                    "  \\resumeSubHeadingListEnd")

    return template().replace(BODY_MARK, "\n\n".join(body))


# ---------------------------------------------------------------------------
# Compile + measure
# ---------------------------------------------------------------------------
def _engine_exe() -> str:
    cfg = CFG["resume"]
    exe = cfg.get("pdflatex") or "pdflatex"
    if Path(exe).exists() or shutil.which(exe):
        return exe
    return shutil.which("pdflatex") or exe


def _which(name: str) -> str | None:
    return shutil.which(name)


def pdf_pages(pdf: Path) -> int:
    if _which("pdfinfo"):
        try:
            out = subprocess.run(["pdfinfo", str(pdf)], capture_output=True, text=True, timeout=30).stdout
            m = re.search(r"^Pages:\s+(\d+)", out, re.M)
            if m:
                return int(m.group(1))
        except Exception:
            pass
    data = pdf.read_bytes().decode("latin1", "ignore")
    return len(re.findall(r"/Type\s*/Page[^s]", data))


def bottom_whitespace_in(pdf: Path) -> float | None:
    """Bottom whitespace in inches (150 dpi Letter = 1650 px tall). None on failure."""
    if not (_which("pdftoppm") and _which("magick")):
        return None
    with tempfile.TemporaryDirectory() as td:
        try:
            subprocess.run(["pdftoppm", "-png", "-r", "150", "-f", "1", "-l", "1",
                            str(pdf), str(Path(td) / "m")],
                           capture_output=True, timeout=60)
            imgs = sorted(Path(td).glob("m-*.png"))
            if not imgs:
                return None
            geo = subprocess.run(["magick", str(imgs[0]), "-fuzz", "8%", "-format", "%@", "info:"],
                                 capture_output=True, text=True, timeout=60).stdout.strip()
            m = re.match(r"(\d+)x(\d+)\+(\d+)\+(\d+)", geo)     # WxH+X+Y
            if not m:
                return None
            _, h_, _, y = (int(g) for g in m.groups())
            return round((1650 - (y + h_)) / 150.0, 3)
        except Exception:
            return None


def compile_tex(tex_path: Path, workdir: Path) -> dict:
    """Compile a .tex to PDF with pdflatex (house engine). Returns
    {ok, pdf, pages, whitespace_in, error}."""
    workdir = Path(workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    tex_path = Path(tex_path)
    exe = _engine_exe()
    base = tex_path.stem
    pdf = workdir / f"{base}.pdf"
    if pdf.exists():
        pdf.unlink()

    args = [exe, "-no-shell-escape", "-interaction=nonstopmode",
            f"-output-directory={workdir}", str(tex_path)]
    last = ""
    for _ in range(2):                                   # two passes (refs/layout)
        p = subprocess.run(args, capture_output=True, text=True, timeout=180)
        last = (p.stdout or "") + (p.stderr or "")
    if not pdf.exists():
        errs = [l for l in last.splitlines() if l.startswith("!")]
        return {"ok": False, "pdf": None, "pages": 0, "whitespace_in": None,
                "error": "\n".join(errs[-6:]) or last[-400:]}

    pages = pdf_pages(pdf)
    for ext in (".aux", ".log", ".out", ".fls", ".synctex.gz"):
        (workdir / f"{base}{ext}").unlink(missing_ok=True)
    return {"ok": True, "pdf": pdf, "pages": pages,
            "whitespace_in": bottom_whitespace_in(pdf), "error": ""}


def render_and_compile(doc: dict, email: str, workdir: Path, name: str) -> dict:
    """Render one document to `name`.tex and compile it. Returns the compile dict
    plus the .tex path (so gates can inspect source before/after compiling)."""
    workdir = Path(workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    tex = workdir / f"{name}.tex"
    tex.write_text(render_tex(doc, email))
    res = compile_tex(tex, workdir)
    res["tex"] = tex
    return res
