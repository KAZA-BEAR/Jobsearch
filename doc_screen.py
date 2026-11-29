"""Screen a CV or cover letter before sending it.

Two questions, answered offline:

1. How does an applicant tracking system read it?  The text is pulled out the way
   ATS software does (OpenCATS runs pdftotext/antiword; OpenResume reads the PDF
   text layer line by line), then checked for what breaks parsing: no text layer,
   contact details missing, non-standard headings, ligature and icon glyphs, words
   hyphenated across lines, columns or tables, and job-ad keywords.

2. Will it read as AI-written?  Two kinds of signal, never a verdict on their own:
   - style: sentence-length variation ("burstiness"), repeated openings, stock AI
     words and formula patterns (ats_checks.predictability), the tells Wikipedia
     editors list (WP:Signs of AI writing), lexical diversity (MTLD, McCarthy &
     Jarvis 2010), concreteness and readability;
   - token ranks (GLTR, Gehrmann et al. 2019): the local judge model reads the text
     one token at a time and we count how often the actual next word was its top
     guess. Machine text picks the likely word far more often than people do.
     Ollama returns log-probabilities only for tokens it generates, so each
     position is one 1-token call on the raw prefix (about 60 ms on an RTX 3050
     with qwen3.5:4b once the model is loaded; the prefix stays in its cache).

AI detectors are unreliable: 14 tools all scored under 80 % accuracy
(Weber-Wulff et al. 2023), and seven detectors flagged 61 % of essays by
non-native English writers as AI (Liang et al. 2023). CVs and letters are short
and formulaic, which makes it worse. CAVEATS says so in the GUI.
"""
from __future__ import annotations

import math
import re
import shutil
import subprocess
import unicodedata
import zipfile
from pathlib import Path

import requests

import ats_checks as checks

CAVEATS = (
    "Estimates, not proof. AI detectors are unreliable: in one study 14 tools all scored under "
    "80% accuracy, and detectors flagged 61% of essays by non-native English writers as AI "
    "(Liang et al. 2023). Short, formulaic texts such as CVs are the hardest case. The ATS view "
    "copies how open-source parsers (OpenCATS, OpenResume) read a file; commercial ones differ. "
    "Use the notes to make the text clearer and more specific, not to 'beat' a detector."
)

# ------------------------------------------------------------------ text extraction


def _detex(src: str) -> str:
    """LaTeX source to roughly the text it prints."""
    src = re.sub(r"(?<!\\)%.*", "", src)
    body = re.search(r"\\begin\{document\}(.*)\\end\{document\}", src, re.S)
    src = body.group(1) if body else src
    src = re.sub(r"\\(?:href|url)\{[^}]*\}\{([^}]*)\}", r"\1", src)
    src = re.sub(r"\\(?:vspace|hspace|setlength|addtolength|label|ref)\*?\{[^}]*\}(?:\{[^}]*\})?", " ", src)
    src = re.sub(r"\\(?:begin|end)\{[^}]*\}(?:\[[^\]]*\])?(?:\{[^}]*\})*", "\n", src)
    src = re.sub(r"\\item\b", "\n- ", src)
    src = re.sub(r"\\\\(?:\[[^\]]*\])?|\\newline|\\par\b", "\n", src)
    src = src.replace("\\&", "&").replace("\\%", "%").replace("\\_", "_").replace("\\#", "#")
    src = src.replace("~", " ").replace("--", "-")
    src = re.sub(r"\\allowbreak\{\}|\\[a-zA-Z@]+\*?(?:\[[^\]]*\])?", " ", src)
    src = re.sub(r"[{}]", "", src)
    return re.sub(r"[ \t]+", " ", re.sub(r"\n\s*\n+", "\n\n", src)).strip()


def _docx_text(path: Path) -> str:
    with zipfile.ZipFile(path) as z:
        xml = z.read("word/document.xml").decode("utf-8", "replace")
    paras = []
    for p in re.findall(r"<w:p[ >].*?</w:p>", xml, re.S):
        paras.append("".join(re.findall(r"<w:t(?: [^>]*)?>([^<]*)</w:t>", p)))
    return "\n".join(paras)


def extract(path) -> dict:
    """{'text', 'layout' (column-preserving text or ''), 'kind', 'pages', 'notes'}."""
    path = Path(path)
    kind = path.suffix.lower().lstrip(".")
    out = {"text": "", "layout": "", "kind": kind, "pages": 0, "notes": []}
    if kind == "pdf":
        from pypdf import PdfReader
        reader = PdfReader(str(path))
        out["pages"] = len(reader.pages)
        out["text"] = "\n".join((p.extract_text() or "") for p in reader.pages)
        try:
            out["layout"] = "\n".join((p.extract_text(extraction_mode="layout") or "")
                                      for p in reader.pages)
        except Exception:
            out["layout"] = ""
        # pdftotext is what OpenCATS uses; prefer its reading order when installed
        exe = shutil.which("pdftotext")
        if exe:
            try:
                res = subprocess.run([exe, "-enc", "UTF-8", str(path), "-"], capture_output=True,
                                     timeout=60, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                if res.returncode == 0 and res.stdout.strip():
                    out["text"] = res.stdout.decode("utf-8", "replace")
                    out["notes"].append("text read with pdftotext, as OpenCATS does")
            except (OSError, subprocess.SubprocessError):
                pass
    elif kind == "docx":
        out["text"] = _docx_text(path)
    elif kind == "tex":
        src = path.read_text(encoding="utf-8", errors="replace")
        out["text"] = _detex(src)
        # body.tex is only the letter's paragraphs; name, contact and salutation are in
        # the template (info.tex + cover_letter_*.tex), so they cannot be checked here
        out["fragment"] = "\\documentclass" not in src
        out["notes"].append("LaTeX source: checked as the text it prints; screen the PDF for glyph "
                            "and column problems")
    else:
        out["text"] = path.read_text(encoding="utf-8", errors="replace")
    return out


# ------------------------------------------------------------------ the PDFs to screen

_MAIN_TEX = ("cv_ats.tex", "cv_styled.tex", "cover_letter_ats.tex", "cover_letter_styled.tex")


def doc_kind(path) -> str:
    name = Path(path).name.lower()
    return "letter" if re.search(r"letter|anschreiben|cover", name) else \
        "cv" if re.search(r"\bcv|curriculum|resume|lebenslauf", name) else "document"


def output_pdfs(path, log=print) -> list[Path]:
    """The PDFs to screen for what was picked: a PDF itself; for an output folder or
    any file in one (body.tex, cv_ats.tex, report.md ...), the folder's PDFs - compiled
    from its .tex files first when the run made none ("Compile PDF" is off by
    default). Recruiters and ATS software get the PDF, so that is what is screened."""
    path = Path(path)
    if path.suffix.lower() == ".pdf":
        return [path]
    folder = path if path.is_dir() else path.parent
    have = sorted(folder.glob("*.pdf"))
    if path.suffix.lower() == ".tex" and path.name in _MAIN_TEX:
        kinds, only = [doc_kind(path)], path.stem        # that document only
    else:
        kind = doc_kind(path) if path.is_file() and path.name != "report.md" else "document"
        if path.name in ("body.tex", "info.tex"):
            kind = "letter"
        kinds, only = (["cv", "letter"] if kind == "document" else [kind]), None
    # per kind: the PDFs already there (your own "curriculum_vitae.pdf" counts), or
    # the kind's .tex files to compile
    pdfs, want = [], []
    for k in kinds:
        there = [p for p in have if doc_kind(p) == k and (only is None or p.stem == only)]
        if there:
            pdfs += there
        else:
            want += [t for t in _MAIN_TEX if (folder / t).is_file() and doc_kind(t) == k
                     and (only is None or t[:-4] == only)]
    if not want:
        if pdfs:
            return pdfs
        raise RuntimeError(f"No PDF and no CV or letter .tex file in {folder}")
    if not shutil.which("pdflatex"):
        raise RuntimeError("These documents have no PDF yet and pdflatex is not installed to "
                           "make one - install MiKTeX or tick 'Compile PDF' with it installed")
    log(f"No PDF in {folder.name} yet - compiling {', '.join(want)} with pdflatex...")
    import ats_pipeline                       # heavy; only needed here
    ats_pipeline.compile_all(folder, want)
    made = [folder / (t[:-4] + ".pdf") for t in want if (folder / (t[:-4] + ".pdf")).is_file()]
    if not made and not pdfs:
        raise RuntimeError(f"pdflatex could not compile {', '.join(want)} - see the .log file in {folder}")
    return sorted(pdfs + made, key=lambda p: (doc_kind(p) != "cv", p.name))


# ------------------------------------------------------------------ ATS view

_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_PHONE = re.compile(r"(?:\+|00)\d[\d ()./-]{7,}\d|\b0\d{2,4}[ /-]?\d{3,}[\d -]{2,}\b")
_LINKEDIN = re.compile(r"linkedin\.com/in/[\w-]+|\blinkedin\b", re.I)
_HEADINGS = {
    "education": r"education|academic|ausbildung|studium|bildung",
    "experience": r"(?:work |professional )?experience|employment|berufserfahrung|"
                  r"praxiserfahrung|werdegang|t[äa]tigkeiten",
    "skills": r"skills|competenc|kenntnisse|f[äa]higkeiten|technical",
    "projects": r"projects?|projekte",
    "languages": r"languages|sprachen",
}
_LIGATURE = re.compile("[\ufb00-\ufb06]")
_PRIVATE = re.compile("[\ue000-\uf8ff]")
_DATE = re.compile(r"\b(?:0?[1-9]|1[0-2])\s*/\s*(?:19|20)\d\d\b|\b(?:jan|feb|m[aä]r|apr|ma[iy]|jun|jul|"
                   r"aug|sep|o[ck]t|nov|de[cz])\w*\.?\s+(?:19|20)\d\d\b|\b(?:19|20)\d\d\s*[-–]\s*"
                   r"(?:(?:19|20)\d\d|present|today|heute|now)\b", re.I)


def _is_cv(text: str, name: str) -> bool:
    if re.search(r"\b(cv|resume|lebenslauf|curriculum)\b", name, re.I):
        return True
    if re.search(r"\b(letter|anschreiben|cover)\b", name, re.I):
        return False
    hits = sum(bool(re.search(rf"^\s*(?:{p})\b", text, re.I | re.M)) for p in _HEADINGS.values())
    return hits >= 2


def _job_terms(job_text: str) -> list[str]:
    """Skill-like words of a job ad: tech tokens (C++, ROS2, PCB) and longer words
    from its requirement section, minus HR and filler words."""
    body = checks.requirement_sections(job_text or "")
    body = re.sub(r"https?://\S+|www\.\S+", " ", body)
    terms: dict[str, int] = {}
    for t in re.findall(r"\b[A-Z][A-Za-z0-9+#]*[0-9+#][A-Za-z0-9+#]*|\b[A-Z]{2,6}\b|C\+\+|C#", body):
        terms[t] = terms.get(t, 0) + 2
    for w in checks._WORD.findall(body):
        lw = w.lower()
        if len(lw) >= 6 and lw not in checks._STOP and lw not in checks._HR_WORDS \
                and lw not in checks._COMMON:
            terms[lw] = terms.get(lw, 0) + 1
    return [t for t, _n in sorted(terms.items(), key=lambda x: -x[1])][:30]


def ats_view(doc: dict, filename: str = "", profile: dict | None = None,
             job_text: str = "") -> dict:
    """Checks as (status, title, detail); status is 'ok', 'warn' or 'fail'."""
    text = doc.get("text") or ""
    flat = " ".join(text.split())
    cv = _is_cv(text, filename)
    rows = []

    def add(status, title, detail=""):
        rows.append((status, title, detail))

    if len(flat) < 200:
        add("fail", "Text layer", f"only {len(flat)} characters could be read - a scanned or image "
                                  "PDF is empty to an ATS")
        return {"rows": rows, "is_cv": cv, "keywords": None}
    add("ok", "Text layer", f"{len(flat.split())} words readable" +
        (f", {doc['pages']} page(s)" if doc.get("pages") else ""))

    if doc.get("fragment"):
        add("warn", "Contact details", "this file holds only the document's body; the name, contact "
            "details and salutation are in the template - screen the compiled PDF to check them")
        words = len(flat.split())
        if not cv:
            add("ok" if 200 <= words <= 450 else "warn", "Length",
                f"{words} words (a letter usually has 250-400)")
    else:
        personal = (profile or {}).get("personal") or {}
        head = " ".join(text.split("\n")[:15])
        name = personal.get("name", "")
        if name:
            last = name.split()[-1]
            add("ok" if re.search(re.escape(last), flat, re.I) else "fail", "Name",
                "found" if re.search(re.escape(last), flat, re.I) else f"'{name}' is not in the text")
        m = _EMAIL.search(flat)
        if m:
            add("ok" if _EMAIL.search(head) else "warn", "E-mail",
                m.group(0) + ("" if _EMAIL.search(head) else " - not near the top; parsers look there first"))
        else:
            add("fail", "E-mail", "no e-mail address in the text (an icon-only link is invisible)")
        m = _PHONE.search(flat)
        add("ok" if m else ("fail" if cv else "warn"), "Phone", m.group(0) if m else "no phone number found")
        if cv:
            add("ok" if _LINKEDIN.search(flat) else "warn", "LinkedIn",
                "found" if _LINKEDIN.search(flat) else "not found (optional)")
            found = [k for k, p in _HEADINGS.items() if re.search(rf"^\s*(?:{p})\b", text, re.I | re.M)]
            missing = [k for k in ("education", "experience", "skills") if k not in found]
            add("warn" if missing else "ok", "Section headings",
                ("found " + ", ".join(found) if found else "none found") +
                (f"; missing a standard '{', '.join(missing)}' heading" if missing else ""))
            dates = _DATE.findall(text)
            add("ok" if len(dates) >= 2 else "warn", "Dates",
                f"{len(dates)} date(s) in a parseable form (e.g. 'May 2025', '05/2025', '2018 - 2022')")
        else:
            add("ok" if re.search(r"^\s*(dear|sehr geehrte|hello|to whom)", text, re.I | re.M) else "warn",
                "Salutation", "found" if re.search(r"^\s*(dear|sehr geehrte|hello|to whom)", text,
                                                   re.I | re.M) else "no 'Dear ...' line found")
            words = len(flat.split())
            add("ok" if 200 <= words <= 450 else "warn", "Length",
                f"{words} words (a letter usually has 250-400)")

    lig, priv = _LIGATURE.findall(text), _PRIVATE.findall(text)
    cid = len(re.findall(r"\(cid:\d+\)", text))
    symbols = sorted({c for c in text if unicodedata.category(c) == "So"})
    bad = []
    if lig:
        bad.append(f"{len(lig)} ligature glyph(s) ('ﬁ' for 'fi' - 'ﬁrmware' will not match "
                   "'firmware'); add \\input{glyphtounicode}\\pdfgentounicode=1")
    if priv or cid:
        bad.append(f"{len(priv) + cid} icon or unmapped glyph(s) (icon fonts read as nothing or junk)")
    if symbols:
        bad.append("symbols " + " ".join(symbols[:12]))
    add("fail" if lig or priv or cid else "warn" if symbols else "ok", "Characters",
        "; ".join(bad) or "plain text, no ligature or icon glyphs")

    hyph = re.findall(r"\b\w{2,}-\n\s*[a-zäöü]\w+", text)
    add("warn" if hyph else "ok", "Hyphenation",
        f"{len(hyph)} word(s) split across lines, e.g. '{hyph[0].split()[0]}...'" if hyph
        else "no words split across lines")

    layout = doc.get("layout") or ""
    if layout:
        lines = [l for l in layout.splitlines() if l.strip()]
        split = [l for l in lines if re.search(r"\S {6,}\S", l.strip())]
        share = len(split) / max(1, len(lines))
        add("warn" if share > 0.25 else "ok", "Columns / tables",
            f"{share:.0%} of lines hold two blocks side by side - parsers may mix them up"
            if share > 0.25 else "single column reading order")

    kw = None
    if job_text.strip():
        terms = _job_terms(job_text)
        low = flat.lower()
        have = [t for t in terms if re.search(rf"(?<![\w+]){re.escape(t.lower())}(?![\w+])", low)]
        miss = [t for t in terms if t not in have]
        kw = {"have": have, "missing": miss,
              "share": round(100 * len(have) / max(1, len(terms)))}
        add("ok" if kw["share"] >= 40 else "warn", "Job-ad keywords",
            f"{len(have)} of {len(terms)} key terms of the ad appear in the document ({kw['share']}%)")
    return {"rows": rows, "is_cv": cv, "keywords": kw}


# ------------------------------------------------------------------ AI-likeness: style

# More tells from Wikipedia's "Signs of AI writing" list (editors' guide; none is proof).
_TELLS = (
    (re.compile(r"\b(?:serves|stands|acts) as\b", re.I), '"serves as / stands as" instead of "is"'),
    (re.compile(r"\bplays? an? (?:vital|key|crucial|pivotal|significant|important) role\b", re.I),
     "significance puffery (\"plays a key role\")"),
    (re.compile(r"\b(?:vibrant|renowned|nestled|in the heart of|rich (?:history|heritage)|"
                r"world-class|state-of-the-art)\b", re.I), "promotional wording"),
    (re.compile(r"\b(?:experts|observers|studies|industry reports|many) (?:say|argue|note|suggest|believe)\b",
                re.I), "vague attribution"),
    (re.compile(r"\b(?:additionally|furthermore|moreover)\b", re.I), "stacked connectives"),
    (re.compile(r"\b(?:I believe|I feel|I am confident|perhaps|somewhat|arguably)\b", re.I), "hedging"),
    (re.compile(r"\b(?:eager|excited|thrilled|delighted) to\b", re.I), "stock enthusiasm"),
    (re.compile(r"\b(?:valuable|unique) (?:opportunity|insights?|experience|perspective)\b", re.I),
     "stock phrase"),
)


def mtld(words: list[str], threshold: float = 0.72) -> float:
    """Measure of Textual Lexical Diversity (McCarthy & Jarvis 2010): mean length of
    runs that keep a type-token ratio above 0.72, forward and backward."""
    def one(seq):
        factors, types, count = 0.0, set(), 0
        for w in seq:
            count += 1
            types.add(w)
            if len(types) / count <= threshold:
                factors, types, count = factors + 1, set(), 0
        if count:
            ttr = len(types) / count
            factors += (1 - ttr) / (1 - threshold) if ttr < 1 else 0
        return len(seq) / factors if factors else float(len(seq))
    if len(words) < 50:
        return 0.0
    return round((one(words) + one(words[::-1])) / 2, 1)


def _syllables(word: str) -> int:
    groups = re.findall(r"[aeiouyäöü]+", word.lower())
    n = len(groups) - (word.lower().endswith("e") and len(groups) > 1)
    return max(1, n)


def readability(text: str) -> tuple[str, float]:
    sents = [s for s in re.split(r"(?<=[.!?])\s+", text) if s.strip()]
    words = re.findall(r"[A-Za-zÄÖÜäöüß]+", text)
    if not sents or not words:
        return "", 0.0
    asl = len(words) / len(sents)
    asw = sum(_syllables(w) for w in words) / len(words)
    if checks.text_language(text) == "de":
        return "Amstad (German Flesch)", round(180 - asl - 58.5 * asw, 1)
    return "Flesch reading ease", round(206.835 - 1.015 * asl - 84.6 * asw, 1)


def _prose(text: str) -> str:
    """Sentences only: CV headings, contact lines and short fragments say nothing about style."""
    keep = []
    for line in text.splitlines():
        line = line.strip(" -•\t")
        if len(line.split()) >= 6 and not _EMAIL.search(line):
            keep.append(line if line[-1:] in ".!?" else line + ".")
    return " ".join(keep)


def style_report(text: str) -> dict:
    prose = _prose(text)
    words = re.findall(r"[a-zäöüß][a-zäöüß'-]*", prose.lower())
    pred = checks.predictability(prose)
    notes = checks.style_problems(prose)
    for rx, label in _TELLS:
        hits = rx.findall(prose)
        if hits:
            notes.append(f"{label}: " + ", ".join(sorted({h.lower() if isinstance(h, str) else h[0]
                                                          for h in hits})[:4]))
    sents = [s for s in re.split(r"(?<=[.!?])\s+", prose) if len(s.split()) >= 4]
    concrete = [s for s in sents if re.search(r"\d|[A-Z]{2,}|\+\+|\b[A-Z][a-z]+[A-Z]\w*", s)
                or len(re.findall(r"(?<!^)(?<![.!?] )\b[A-Z][a-z]{2,}", s)) >= 2]
    share = len(concrete) / max(1, len(sents))
    if sents and share < 0.5:
        notes.append(f"only {share:.0%} of sentences name something concrete (a number, tool or "
                     "organisation) - generic sentences read as machine-made")
    lex = mtld(words)
    if lex and lex < 50:
        notes.append(f"low lexical diversity (MTLD {lex}; human prose is usually 70-100)")
    rname, rval = readability(prose)
    return {"score": pred["score"], "label": pred["label"], "parts": pred["parts"],
            "burstiness": pred["sentence_length_variation"], "mtld": lex,
            "concrete": round(share, 2), "readability": (rname, rval), "notes": notes,
            "words": len(words)}


# ------------------------------------------------------------------ AI-likeness: token ranks

def _root(base_url: str) -> str:
    return re.sub(r"/(?:v1|api)/?$", "", (base_url or "http://localhost:11434").rstrip("/"))


def token_ranks(text: str, model: str, base_url: str = "", progress=None, cancelled=None,
                max_chars: int = 4000) -> dict:
    """GLTR on Ollama: for each position, is the real next token the model's top
    guess, in its top 10, or outside its top 20? Returns shares and a perplexity
    estimate. Text past max_chars is skipped (about 40 s per 4000 characters)."""
    prose = _prose(text) or " ".join(text.split())
    prose = prose[:max_chars]
    url = _root(base_url) + "/api/generate"
    s = requests.Session()
    ranks, lps = [], []
    pos = min(len(prose), max(1, len(prose.split(" ")[0]) + 1))
    while pos < len(prose):
        if cancelled is not None and cancelled.is_set():
            raise RuntimeError("Cancelled")
        try:
            r = s.post(url, json={"model": model, "prompt": prose[:pos], "raw": True, "stream": False,
                                  "think": False, "logprobs": True, "top_logprobs": 20,
                                  "options": {"num_predict": 1, "temperature": 0, "num_ctx": 2048},
                                  "keep_alive": "10m"}, timeout=300)
        except requests.exceptions.ConnectionError:
            # the raw urllib3 retry message reached the screen (2026-11-29)
            raise RuntimeError(f"Ollama is not running at {_root(base_url)} - start Ollama "
                               "(or wait until it has started) and screen again") from None
        if r.status_code >= 400:
            raise RuntimeError(f"Ollama: {r.text[:200]}")
        lp = (r.json().get("logprobs") or [{}])[0]
        tops = [(c.get("token") or "", c.get("logprob", -30.0)) for c in lp.get("top_logprobs") or []]
        if not tops and not ranks:
            raise RuntimeError(f"{model} returned no log-probabilities (Ollama 0.12.11 or newer "
                               "is needed)")
        rest = prose[pos:]
        # no tokens at all = the model chose to stop here; that word counts as unexpected
        tops = tops or [("", -12.0)]
        match = [(i, t, l) for i, (t, l) in enumerate(tops) if t and rest.startswith(t)]
        if match:
            i, t, l = max(match, key=lambda x: len(x[1]))
            ranks.append(i)
            lps.append(l)
            pos += len(t)
        else:
            ranks.append(99)
            lps.append(min(l for _t, l in tops) - 1.0)     # below the 20th guess
            nxt = re.search(r"\s", rest[1:])
            pos += nxt.start() + 1 if nxt else len(rest)
        if progress:
            progress(pos, len(prose))
    n = max(1, len(ranks))
    return {"tokens": len(ranks), "chars": len(prose),
            "top1": round(sum(r == 0 for r in ranks) / n, 3),
            "top10": round(sum(r < 10 for r in ranks) / n, 3),
            "rare": round(sum(r == 99 for r in ranks) / n, 3),
            "perplexity": round(math.exp(-sum(lps) / n), 1), "model": model}


# Measured with qwen3.5:4b as the reader (2026-11-29): four free-form letters by
# gemma4 and qwen3.5 had perplexity 4-8 and 85-93 % of tokens in the top 10;
# the hand-written profile and three real job ads had perplexity 13-28 and 70-74 %.
# The top-1 share overlapped (0.31-0.45 human, 0.48-0.65 model), so perplexity
# decides. Pipeline letters, built from the profile's own words, scored 25-28,
# like the human texts. Another reader model shifts all of these numbers.
PPL_MACHINE, PPL_HUMAN = 10.0, 13.0


def verdict(style: dict, ranks: dict | None = None) -> tuple[str, list[str]]:
    """'low' / 'medium' / 'high' chance of being flagged, with the reasons."""
    why = []
    points = 0
    if style["score"] >= 55:
        points += 2
        why.append(f"style predictability {style['score']}/100 (high)")
    elif style["score"] >= 30:
        points += 1
        why.append(f"style predictability {style['score']}/100 (medium)")
    if ranks:
        said = (f"perplexity {ranks['perplexity']}, {ranks['top10']:.0%} of tokens among the "
                "model's 10 likeliest")
        if ranks["perplexity"] < PPL_MACHINE:
            points += 2
            why.append(said + " - machine-like (model text measured 4-8)")
        elif ranks["perplexity"] < PPL_HUMAN:
            points += 1
            why.append(said + " - in between")
        else:
            why.append(said + " - human-like (human text measured 13-28)")
    if style.get("concrete", 1) < 0.5:
        points += 1
        why.append("few concrete details")
    if style.get("words", 0) < 120:
        why.append("too little text for any reliable judgement")
    top = 5 if ranks else 3
    level = "high" if points >= top - 1 else "medium" if points >= 2 else "low"
    return level, why
