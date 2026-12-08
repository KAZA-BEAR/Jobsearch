"""Your profile's words and their synonyms, kept up to date as profile.json changes.

Every time the profile is saved (the Profile page, or an edit to the file the app
notices), the words it names are compared with the last saved set: degrees, fields
of study, skills, tools, coursework, research interests, languages and certificates.
New ones are added to the word bank with the other ways a job ad may write them:

  built-in   degree abbreviations ("M.Eng" -> Master of Engineering, MEng, Master's
             degree, Masterstudium), English <-> German names ("Mechatronics" ->
             Mechatronik), fit_score's aliases ("ROS2" -> ROS 2) and spelling variants
             ("Cyber-Physical" -> "Cyber Physical", "&" -> "and")
  model      the local judge model's synonyms, looked up in the background; skipped
             (and retried next time) when no model is running

The word bank (skill_bank.py) counts a profile skill in an ad under all of these
names, and lists them in skill_bank.md. Synonyms only help find your skills in ads;
they never go into a CV or letter (those use profile.json alone).

Stored in profile_words.json in the data folder.
"""
from __future__ import annotations

import json
import re
import threading
from datetime import datetime
from pathlib import Path

from linkedin_jobs import data_dir

_LOCK = threading.Lock()


def store_path() -> Path:
    return data_dir() / "profile_words.json"


def load() -> dict:
    try:
        return json.loads(store_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save(data: dict) -> None:
    path = store_path()
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)
    _cache.clear()


# --------------------------------------------------------------- the profile's words

# "M.Eng Mechatronics ...", "Master of Science in ...", "Ph.D. in ...", "B.Sc. ..."
_DEGREE = re.compile(
    r"^\s*(?P<level>(?:[MB]\.?\s?(?:Sc|Eng|A|S|E|Tech|Ed)|MBA|Ph\.?\s?D|D\.?\s?Phil|Dr\.?(?:-Ing\.?)?|"
    r"Master(?:'s)?|Bachelor(?:'s)?|Doctor(?:ate)?|Diplom(?:-Ing\.?)?|"
    r"Post-?\s?graduate\s+(?:Diploma|Certificate))(?![a-z])\.?"
    r"(?:\s+of\s+(?:Science|Engineering|Arts|Technology|Philosophy|Business\s+Administration)\b)?)"
    r"(?:\s+(?:of|in)\b)?\s*",
    re.I)


def degree_level(degree: str) -> str:
    m = _DEGREE.match(degree or "")
    return m.group("level").strip() if m else ""


def extract(profile: dict) -> dict[str, tuple[str, str]]:
    """{word: (type, where in profile.json)} for everything the profile names."""
    from skill_bank import profile_skills
    out: dict[str, tuple[str, str]] = {}
    for ed in profile.get("education") or []:
        degree = str(ed.get("degree") or "").strip()
        level = degree_level(degree)
        if level:
            out.setdefault(level, ("degree", f"Degree: {degree}"))
    kinds = (("Skills:", "skill"), ("Tools:", "tool"), ("Coursework:", "coursework"),
             ("Research", "research interest"), ("Languages", "language"), ("Degree:", "field of study"))
    for name, cat, where in profile_skills(profile):
        kind = next((k for prefix, k in kinds if where.startswith(prefix)), cat)
        out.setdefault(name, (kind, where))
    for c in profile.get("certifications") or []:
        name = c if isinstance(c, str) else str(c.get("name") or c.get("title") or "")
        if name.strip():
            out.setdefault(name.strip(), ("certification", "Certifications"))
    return out


def _education_keys(profile: dict) -> list[str]:
    return [f"{ed.get('degree', '')} | {ed.get('institution', '')}".strip(" |")
            for ed in profile.get("education") or []]


# --------------------------------------------------------------- built-in synonyms

_DEGREE_NAMES = (
    (r"m\.?\s?eng|master(?:'s)?ofengineering", ("Master of Engineering", "M.Eng.", "MEng", "Master's degree", "Master",
                     "Masterstudium", "Masterabschluss")),
    (r"m\.?\s?sc|m\.?\s?s$|master(?:'s)?ofscience", ("Master of Science", "M.Sc.", "MSc", "Master's degree", "Master",
                              "Masterstudium", "Masterabschluss")),
    (r"m\.?\s?a$|master(?:'s)?ofarts", ("Master of Arts", "M.A.", "Master's degree", "Master", "Masterabschluss")),
    (r"m\.?\s?tech", ("Master of Technology", "M.Tech", "Master's degree", "Master")),
    (r"mba|masterofbusiness", ("Master of Business Administration", "MBA", "Master's degree")),
    (r"master", ("Master's degree", "Master", "M.Sc.", "M.Eng.", "Masterstudium", "Masterabschluss")),
    (r"b\.?\s?eng|bachelor(?:'s)?ofengineering", ("Bachelor of Engineering", "B.Eng.", "BEng", "Bachelor's degree", "Bachelor",
                     "Bachelorabschluss")),
    (r"b\.?\s?sc|b\.?\s?s$|bachelor(?:'s)?ofscience", ("Bachelor of Science", "B.Sc.", "BSc", "Bachelor's degree", "Bachelor",
                              "Bachelorabschluss")),
    (r"b\.?\s?a$|bachelor(?:'s)?ofarts", ("Bachelor of Arts", "B.A.", "Bachelor's degree", "Bachelor")),
    (r"b\.?\s?tech", ("Bachelor of Technology", "B.Tech", "Bachelor's degree", "Bachelor")),
    (r"b\.?\s?e$", ("Bachelor of Engineering", "B.E.", "Bachelor's degree", "Bachelor")),
    (r"bachelor", ("Bachelor's degree", "Bachelor", "B.Sc.", "B.Eng.", "Bachelorabschluss")),
    (r"ph\.?\s?d|d\.?\s?phil|doctor|dr", ("PhD", "Ph.D.", "Doctorate", "doctoral degree", "Promotion",
                                          "Doktor", "Dr.")),
    (r"diplom", ("Diplom", "Dipl.-Ing.", "Diploma degree", "Master's degree")),
    (r"post-?\s?graduate", ("Postgraduate", "Post-graduate", "Postgraduate diploma")),
)

# English <-> German names a job ad may use (lower case; both directions are added).
_TRANSLATIONS = {
    "mechatronics": ("mechatronik",), "electrical engineering": ("elektrotechnik",),
    "mechanical engineering": ("maschinenbau",), "computer science": ("informatik",),
    "cyber-physical systems": ("cyber-physische systeme", "cps"),
    "integrated chip design": ("ic design", "chip design", "chipdesign", "integrated circuit design"),
    "chip design": ("chipdesign", "ic design"), "physics": ("physik",), "mathematics": ("mathematik",),
    "robotics": ("robotik",), "automation": ("automatisierung", "automatisierungstechnik"),
    "control engineering": ("regelungstechnik",), "control systems": ("regelungstechnik", "control engineering"),
    "industrial engineering": ("wirtschaftsingenieurwesen",), "electronics": ("elektronik",),
    "aerospace engineering": ("luft- und raumfahrttechnik",),
    "embedded systems": ("eingebettete systeme",), "artificial intelligence": ("künstliche intelligenz", "ai", "ki"),
    "machine learning": ("maschinelles lernen", "ml"), "deep learning": ("tiefes lernen",),
    "computer vision": ("bildverarbeitung", "machine vision"), "image processing": ("bildverarbeitung",),
    "signal processing": ("signalverarbeitung",), "power electronics": ("leistungselektronik",),
    "circuit design": ("schaltungsentwicklung", "schaltungsdesign"),
    "path planning": ("bahnplanung", "pfadplanung"), "motion planning": ("bewegungsplanung",),
    "digital twin": ("digitaler zwilling",), "additive manufacturing": ("additive fertigung", "3d printing", "3d-druck"),
    "autonomous systems": ("autonome systeme",), "mobile manipulation": ("mobile manipulation",),
    "human machine interface": ("mensch-maschine-schnittstelle", "hmi"),
    "software engineering": ("softwaretechnik",), "data science": ("datenwissenschaft",),
    "renewable energy": ("erneuerbare energien",), "energy engineering": ("energietechnik",),
    "measurement technology": ("messtechnik",), "sensor technology": ("sensorik",),
    "production engineering": ("produktionstechnik",), "materials science": ("werkstoffwissenschaft",),
    "biomedical engineering": ("medizintechnik",), "telecommunications": ("nachrichtentechnik",),
    "project management": ("projektmanagement",), "simulation": ("simulation",),
    "german": ("deutsch",), "english": ("englisch",), "french": ("französisch",), "spanish": ("spanisch",),
    "italian": ("italienisch",), "chinese": ("chinesisch",), "arabic": ("arabisch",),
    "urdu": ("urdu",), "hindi": ("hindi",), "turkish": ("türkisch",), "russian": ("russisch",),
}
_REVERSE: dict[str, set[str]] = {}
for _en, _others in _TRANSLATIONS.items():
    for _o in _others:
        _REVERSE.setdefault(_o, set()).add(_en)


def builtin_synonyms(word: str, kind: str = "") -> list[str]:
    """Other spellings of `word` from fixed tables: no network, no model."""
    out: list[str] = []
    low = word.lower().strip()

    def add(x: str) -> None:
        x = " ".join(str(x).split()).strip(" ,")
        if x and x.lower() != low and x.lower() not in (o.lower() for o in out):
            out.append(x)

    if kind == "degree":
        key = low.replace(" ", "").rstrip(".")
        for pat, names in _DEGREE_NAMES:
            if re.match(pat, key):
                for n in names:
                    add(n)
                break
        return out
    try:
        from fit_score import ALIASES
    except ImportError:
        ALIASES = {}
    for a in ALIASES.get(low, ()):
        add(a)
    variants = {low}
    base = re.sub(r"\s*\(.*?\)", "", word).strip()
    inner = [x.strip() for grp in re.findall(r"\((.*?)\)", word) for x in re.split(r"[,;]", grp) if x.strip()]
    for v in [base] + inner:
        add(v)
        variants.add(v.lower())
    for v in list(variants):
        if "-" in v:
            variants.add(v.replace("-", " "))
        if "&" in v:
            variants.add(v.replace("&", "and"))
        if re.search(r"[a-z]\d$", v):            # ROS2 -> ROS 2
            variants.add(re.sub(r"([a-z])(\d)$", r"\1 \2", v))
    for v in variants:
        if v != low:
            add(v)
        for t in _TRANSLATIONS.get(v, ()):
            add(t)
        for t in _REVERSE.get(v, ()):
            add(t)
    return out


# --------------------------------------------------------------- model synonyms

# One word per call: asked for 10 at once, both local models (qwen3.5:4b, gemma4:12b)
# dropped or renamed items, and the first loose prompt gave neighbours, not synonyms
# ("M.Sc" -> "B.Sc", "MATLAB" -> "Octave", "Linux" -> "Fedora", 2026-12-08).
SYN_PROMPT = """You are building a synonym list for matching a CV against job adverts.
For the item below, give only names that refer to EXACTLY the same thing, so that an
advert using that name is asking for this exact item:
- the full form of an abbreviation, or the abbreviation of a full name
- the German name (or English name, if the item is German)
- a common alternative spelling or a renamed version of the same product

NOT allowed (these are different things, even if related):
- a broader category: "OpenCV" is not "computer vision"; "SolidWorks" is not "CAD software"; "Git" is not "version control"
- a competitor, alternative or neighbouring tool: "MATLAB" is not "Octave" or "Simulink"; "Linux" is not "Fedora"
- a sub-part, version or add-on: "Python" is not "Python 2"; "ROS2" is not "ROS2 Humble"
- the item plus a generic word: not "ANSYS software", "SPI protocol", "Python code"
- descriptions of the activity: not "board repair" for "PCB troubleshooting"

Most items have 0-2 valid synonyms. An empty list is the right answer when unsure.

Examples:
- "SLAM" -> ["Simultaneous Localization and Mapping"]
- "I2C" -> ["Inter-Integrated Circuit", "IIC"]
- "Control Systems" -> ["Regelungstechnik", "control engineering"]
- "SolidWorks" -> []
- "MATLAB" -> []

Item: "{item}" ({kind})

Answer as JSON."""

SYN_SCHEMA = {"type": "object", "required": ["synonyms"],
              "properties": {"synonyms": {"type": "array", "items": {"type": "string"}}}}

# Types the fixed tables cover better than the model: asked anyway, the 4B model gave
# "B.Sc" and "Ph.D" for M.Sc and the single letter "E" for English.
NO_MODEL_TYPES = ("degree", "language")

_TOO_BROAD = {"programming", "software", "engineering", "technology", "design", "development",
              "skills", "degree", "computer", "science", "tools", "hardware", "robotics",
              "automation", "coding", "university", "studies", "language"}


def _initials(word: str) -> str:
    return "".join(w[0] for w in re.findall(r"[A-Za-z]+", word)).lower()


def clean_synonyms(word: str, found) -> list[str]:
    """The model's answers that are worth keeping as synonyms of `word`."""
    low = word.lower()
    base = re.sub(r"\s*\(.*?\)", "", low).strip()
    out: list[str] = []
    for s in found or []:
        s = " ".join(str(s).split()).strip(" .,;\"'")
        sl = s.lower()
        if not s or len(s.split()) > 4 or len(s) > 40 or sl in (low, base) or sl in _TOO_BROAD:
            continue
        # "CAD-Software", "ANSYS software": an ad naming them already names the word
        if re.search(r"(?<![a-z0-9])" + re.escape(base) + r"(?![a-z0-9])", sl):
            continue
        # one or two letters only when they are the word's initials ("RL", not "E")
        short = sl.replace(".", "")
        if len(short) <= 2 and (len(_initials(word)) < 2 or short != _initials(word)):
            continue
        if sl not in (x.lower() for x in out):
            out.append(s)
    return out[:5]


def model_synonyms(word: str, kind: str, call) -> list[str]:
    """Synonyms of one word from the local model. `call` is ats_pipeline.call_model
    bound to a model."""
    raw = call(SYN_PROMPT.format(item=word, kind=kind or "skill"), max_tokens=300,
               schema=SYN_SCHEMA, temperature=0)
    return clean_synonyms(word, json.loads(raw).get("synonyms"))


# --------------------------------------------------------------- updating the bank


def apply_profile(profile: dict) -> dict:
    """Compare the profile with the last saved word set, add new words with their
    built-in synonyms, drop words no longer in the profile, save. Fast and offline.

    Returns {"first_run", "new_education": [...], "new": [(word, type, synonyms)],
    "removed": [word, ...]}.
    """
    with _LOCK:
        data = load()
        first_run = not data.get("terms")
        old_terms: dict = data.get("terms") or {}
        old_lower = {k.lower(): k for k in old_terms}
        old_edu = set(data.get("education") or [])
        now = extract(profile)
        today = datetime.now().date().isoformat()
        terms, new = {}, []
        for word, (kind, where) in now.items():
            prev = old_terms.get(old_lower.get(word.lower(), ""), None)
            if prev is not None:
                prev.update({"type": kind, "where": where})
                prev.setdefault("synonyms", {})["builtin"] = builtin_synonyms(word, kind)
                terms[word] = prev
                continue
            syns = builtin_synonyms(word, kind)
            terms[word] = {"type": kind, "where": where, "added": today,
                           "synonyms": {"builtin": syns, "model": []}, "model_done": False}
            new.append((word, kind, syns))
        removed = [k for k in old_terms if k.lower() not in {w.lower() for w in now}]
        edu = _education_keys(profile)
        data = {"updated": datetime.now().isoformat(timespec="seconds"),
                "education": edu, "terms": terms, "model": data.get("model", "")}
        _save(data)
    return {"first_run": first_run, "new_education": [e for e in edu if e not in old_edu],
            "new": new, "removed": removed}


def pending_model_words() -> list[tuple[str, str]]:
    return [(w, t.get("type", "")) for w, t in (load().get("terms") or {}).items()
            if not t.get("model_done")]


def add_model_synonyms(base_url: str = None, model: str = None, log=print,
                       stop: threading.Event | None = None) -> int:
    """Ask the local model for synonyms of the words that have none yet, one word per
    call, saving every few words. Degrees and languages are marked done without a call
    (NO_MODEL_TYPES). Returns how many words were looked up. A failure leaves the rest
    for next time."""
    import ats_pipeline
    todo = pending_model_words()
    if not todo:
        return 0
    judge = (model or ats_pipeline.DEFAULT_LOCAL_MODELS).split(",")[0].strip()

    def call(prompt, **kw):
        return ats_pipeline.call_model(prompt, model=judge, base_url=base_url, timeout=300, **kw)

    def store(results: dict) -> None:
        with _LOCK:
            data = load()
            terms = data.get("terms") or {}
            for word, syns in results.items():
                t = terms.get(word)
                if t is None:                 # removed from the profile meanwhile
                    continue
                own = {s.lower() for s in t.get("synonyms", {}).get("builtin", [])}
                t.setdefault("synonyms", {})["model"] = [s for s in syns if s.lower() not in own]
                t["model_done"] = True
            data["model"] = judge
            _save(data)

    store({w: [] for w, k in todo if k in NO_MODEL_TYPES})
    todo = [(w, k) for w, k in todo if k not in NO_MODEL_TYPES]
    if not todo:
        return 0
    log(f"[profile] Looking up synonyms for {len(todo)} profile word(s) with {judge}...")
    done, results = 0, {}
    for word, kind in todo:
        if stop is not None and stop.is_set():
            break
        try:
            results[word] = model_synonyms(word, kind, call)
        except Exception as exc:          # no server, model error, bad JSON: try next time
            log(f"[profile] Synonym lookup stopped at '{word}' ({str(exc)[:120]}); built-in "
                "synonyms are in place, the rest is retried next time.")
            break
        done += 1
        if len(results) >= 5:
            store(results)
            results = {}
    if results:
        store(results)
    if done:
        log(f"[profile] Model synonyms looked up for {done} word(s).")
    return done


# --------------------------------------------------------------- lookups

_cache: dict = {}


def spellings(word: str) -> list[str]:
    """All synonyms of a profile word in the bank ([] when it is not there)."""
    try:
        mtime = store_path().stat().st_mtime
    except OSError:
        return []
    if _cache.get("mtime") != mtime:
        idx = {}
        for w, t in (load().get("terms") or {}).items():
            s = t.get("synonyms") or {}
            idx[w.lower()] = list(s.get("builtin") or []) + list(s.get("model") or [])
        _cache.clear()
        _cache.update(mtime=mtime, idx=idx)
    return list(_cache["idx"].get(word.lower(), []))


def rows() -> list[dict]:
    """The bank as display rows, newest first."""
    out = []
    for w, t in (load().get("terms") or {}).items():
        s = t.get("synonyms") or {}
        out.append({"word": w, "type": t.get("type", ""), "where": t.get("where", ""),
                    "added": t.get("added", ""), "builtin": s.get("builtin") or [],
                    "model": s.get("model") or [], "model_done": bool(t.get("model_done"))})
    out.sort(key=lambda r: (r["added"], r["type"], r["word"].lower()), reverse=True)
    return out


def describe(report: dict) -> str:
    """One paragraph for the log / status line."""
    if report.get("first_run"):
        return f"Word bank started with {len(report['new'])} word(s) from your profile."
    parts = []
    if report["new_education"]:
        parts.append("new education: " + "; ".join(report["new_education"]))
    if report["new"]:
        parts.append("added: " + ", ".join(f"{w} ({k})" for w, k, _s in report["new"]))
    if report["removed"]:
        parts.append("removed: " + ", ".join(report["removed"]))
    return ("Profile changes - " + " · ".join(parts)) if parts else "No new words in the profile."
