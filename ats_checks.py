"""
ats_checks.py — keyword, language and ad parsing, and the document screen.

One section per former module (merged on 2026-12-08):

[ats_checks.py]
    Run in code, not by a model: which keywords the profile and the ad share, which
    language to write in, the ad's header and contact person, and writing-style signals.

[doc_screen.py]
    Screen a CV or cover letter before sending it.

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
       - token ranks (GLTR, Gehrmann et al. 2019): a local model reads the text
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

import json
import math
import re
import shutil
import subprocess
import unicodedata
import zipfile
from collections import Counter
from pathlib import Path

import requests

from fit_score import FitScorer
from linkedin_jobs import Job


# ==========================================================================
# was ats_checks.py until 2026-12-08
# ==========================================================================

# Function words that identify a text's language.
_DE = re.compile(r"\b(und|der|die|das|mit|für|wir|sie|ihre|ich|bei|von|eine|einen|sich|nicht)\b", re.I)
_EN = re.compile(r"\b(and|the|with|for|we|you|your|our|of|to|is|are|this|that|in)\b", re.I)

# Generic words that appear in any posting and prove nothing about a skill.
_STOP = set("""
about above after again against allow along already also although always among
another anyone apply applying based become before being below between beyond
candidate candidates career careers change company could daily detail details
during either english every excellent experience experiences first following
friendly future general german germany great having however ideal including
information interest interested international looking making means months
opportunity other others people please position possible practical preferred
provide provides qualification qualifications related relevant required similar
requirements research responsibilities should skills strong student students
support their there these thing things those through together topics under
understanding university using various where which while within without working
would years yourself
aufgaben bereich bewerbung bieten deine diese dieser eines einer erfahrung erste
gerne haben ihnen ihrer kenntnisse leben lernen machen mitarbeit möglich sehr
sowie studium team teams unser unsere unseren unserer weitere werden wichtig
zusammen arbeiten arbeit bereichen jederzeit freuen
""".split())

# Recruiting boilerplate, not skills - kept out of the "missing terms" list.
_HR_WORDS = set("""
employment remuneration salary starting particular opportunities opportunity
applications application changes developing multiple investigate communications
contract duration benefits flexible office location offer offers diversity equal
disabled disabilities welcome encourage colleagues department institute institutes
successful motivated motivation independent independently reliable enjoy exciting
attractive working hours part-time full-time permanent temporary limited semester
current currently completed enrolled studies studying degree master bachelor thesis
apply online documents deadline contact questions please vacancy reference number
""".split())

_WORD = re.compile(r"[a-zäöüß][a-zäöüß0-9+\-]{3,}", re.IGNORECASE)
_HEADER = re.compile(r"^(position|company|location|type|apply)\s*:", re.I)


# ------------------------------------------------------------------- language

def text_language(text: str) -> str:
    """'de' or 'en', by counting common function words."""
    de, en = len(_DE.findall(text or "")), len(_EN.findall(text or ""))
    return "de" if de > en else "en"


def choose_language(job_description: str, profile: dict) -> tuple[str, str]:
    """(document language, job-ad language).

    German documents only when the ad is German AND the candidate's German is
    at least B2; otherwise a German CV claims a fluency the interview will
    disprove.
    """
    jd_lang = text_language(job_description)
    level = FitScorer(profile).german_level      # CEFR: 4 == B2
    return ("de" if jd_lang == "de" and level >= 4 else "en"), jd_lang


# ------------------------------------------------------------ job-ad analysis

def parse_header(job_description: str) -> dict:
    """Role/company/city from the 'Position: / Company: / Location:' lines the
    app puts at the top of a job description (empty when pasted by hand)."""
    meta = {"role": "", "company": "", "city": ""}
    lines = job_description.splitlines()
    # Header lines only: the ad text's own "Location: DITZINGEN ... We Say HI* ..."
    # (Workday) would otherwise replace the city with 2,000 characters.
    for i in sorted(_header_rows(job_description)):
        line = lines[i]
        m = re.match(r"\s*(position|company|location)\s*:\s*(.+)", line, re.I)
        if m:
            key = {"position": "role", "company": "company", "location": "city"}[m.group(1).lower()]
            meta[key] = m.group(2).strip()
    # feed form "Stuttgart, DE, 70569" -> the address form "70569 Stuttgart"
    meta["city"] = re.sub(r"^([^,]+),\s*[A-Z]{2},\s*(\d{4,5})$", r"\2 \1", meta["city"])
    meta["city"] = re.sub(r"^([^,]+),(?:\s*[^,\d]+,)*\s*(?:DE|Germany|Deutschland)$", r"\1",
                          meta["city"])
    return meta


# EURES and some feeds deliver the whole ad as one line: "... Was bringst du mit?
# - Studium der Elektrotechnik. - Umfangreiche Erfahrung mit Matlab Simulink. ...".
# With no line breaks no heading was found, the whole ad went to the model, and the
# PhD's tasks ("direct flux control") came back as requirements while "Matlab
# Simulink" was missed (BMW ad, 2026-09-30).
_INLINE_HEADING = re.compile(r"(?<=[.!?:])\s+([A-ZÄÖÜ][^.!?:\n]{2,45}[?:]"
                             # a question sentence ends a section too: "Bringst du eine hohe
                             # Einsatzbereitschaft mit ...? Dann bewirb dich jetzt!"
                             r"|[A-ZÄÖÜ][^.!?\n]{2,150}\?)(?=\s|$)")
_INLINE_BULLET = re.compile(r"\s+[-•*]\s+(?=[A-ZÄÖÜ0-9])")
# DLR's feed has headings with no ":" or "?" at all: "... What to expect The Embedded
# ... Your tasks Developing ... Your profil A completed university degree ..."
# (DLR real-time systems ad, 2026-09-30). Matched only with a capital letter
# after them, so "about your tasks in the team" stays prose.
_KNOWN_HEADING = re.compile(
    r"(?<=\S)\s+(What to expect|What you can expect|Your tasks|Your responsibilities|"
    r"Your role|Your profile|Your profil|Your qualifications|What you bring|"
    r"What we expect|What we offer|We offer|Our offer|Nice to have|Requirements|"
    r"Qualifications|"
    r"Deine Aufgaben|Ihre Aufgaben|Dein Profil|Ihr Profil|Wir bieten|Das bieten wir|"
    r"Was dich erwartet|Was Sie erwartet|What we have to offer)"
    # "... in the head or home office Requirements: You have a bachelor's ..." (Magazino,
    # Personio, 2026-11-29): the colon came first and the heading was not found
    r":?(?=\s+[A-ZÄÖÜ(])"
    # Fraunhofer's fixed headings, followed by a lower-case word as often as not:
    # "... Hier sorgen Sie für Veränderung Mitarbeit in Forschungsprojekten ...
    # Hiermit bringen Sie sich ein abgeschlossenes wissenschaftliches Hochschulstudium
    # ... Was wir für Sie bereithalten Möglichkeit zur Promotion ..." (2026-10-03)
    r"|(?<=\S)\s+(Hier sorgen Sie für Veränderung|Hiermit bringen Sie sich ein|"
    r"Was wir für Sie bereithalten|Was Sie bei uns tun|Was Sie mitbringen|"
    r"Was Sie erwarten können|Das bringen Sie mit|Das erwartet Sie|Was wir Ihnen bieten|"
    # Thales on Workday: "... Your mission as “Werkstudent ...”: Analyze ... document
    # findings We are looking forward to: Student in Computer Science ..." (2026-10-03)
    r"Your mission|We are looking forward to)"
    r":?(?=\s)")     # "We are looking forward to: Student in ..." has the colon attached
# Where the pay and contact text starts: "... spoken English Remuneration is based
# on qualifications ...". A heading is put before it so the requirements end there.
_OFFER_START = re.compile(
    r"(?<=\S)\s+(?=(?:Remuneration|Salary|We look forward|If you have any questions|"
    r"Die Vergütung|Wir freuen uns|Bei Fragen|"
    # Thales' company text after the requirements: "... problem solving The Group
    # invests more than €4,5 billion ... Say HI* - Your journey to us ..."
    r"The Group invests|Say HI\* – Your journey)\b)")
# Items of an unbulleted list: "... other relevant fields Several years' professional
# experience ... Linux Experience working with the Linux kernel ... Python Very good
# written and spoken English". A new item starts with a capitalised gerund
# ("Developing", "Integrating") or a word that typically opens a requirement,
# right after a lower-case word (so "under Linux" is not split).
_ITEM_START = re.compile(
    # -ing nouns are not item starts: "Radar Systems Engineering" was split in two (Thales)
    r"(?<=[a-zäöüß0-9)’'])\s+(?=(?:(?!(?:Engineering|Training|Marketing|Manufacturing|Computing|"
    r"Building|Housing|Banking|Accounting|Consulting|Shipping|Packaging|Printing|Recycling|"
    r"Learning|Planning|Processing|Modeling|Modelling|Sensing|Machining|Welding|Engineering|"
    r"Mapping|Tracking|Imaging|Rendering|Networking)\b)[A-Z][a-z]+ing|Several|Experience|"
    r"In-depth|Programming|Very|"
    r"Good|Excellent|Fluent|Strong|Solid|Sound|Knowledge|Familiarity|Proficiency|Ability|"
    r"Basic|Hands-on|Participation|Completed|Initiative|Enthusiasm|Interest)\b)")


def unflatten(text: str) -> str:
    """Put inline headings and " - " bullets of a one-line ad on lines of their
    own. Lines shorter than 400 characters are left alone: a normal ad already
    has its line breaks, and " - " inside a title ("Ingenieur/in - Elektrotechnik")
    must stay."""
    out = []
    for line in text.splitlines():
        if len(line) >= 400:
            line = _KNOWN_HEADING.sub(lambda m: "\n" + (m.group(1) or m.group(2)) + ":\n", line)
            line = _OFFER_START.sub("\nTerms and contact:\n", line, count=1)
            line = _INLINE_HEADING.sub(lambda m: "\n" + m.group(1) + "\n", line)
            line = _INLINE_BULLET.sub("\n- ", line)
            if "\n- " not in line:          # no bullets at all: split the bare items
                line = _ITEM_START.sub("\n- ", line)
        out.append(line)
    return "\n".join(out)


def _header_rows(job_description: str) -> set:
    """Line numbers of the app's own header ("Position: / Company: / Location: /
    Type: / Apply:"): short lines in the block before the first blank line. Workday
    ad text starts "Location: DITZINGEN SRA OME, Germany We Say HI* Werkstudent ..."
    as one 2,000-character line, and stripping every "Location:" line threw away the
    whole Thales ad (2026-10-03)."""
    rows = set()
    for i, line in enumerate(job_description.splitlines()):
        if not line.strip():
            break
        if _HEADER.match(line.strip()) and len(line) <= 200:
            rows.add(i)
    return rows


def jd_excerpt(job_description: str, limit: int = 1800) -> str:
    """The ad's text without the app's header lines, trimmed to `limit` chars."""
    header = _header_rows(job_description)
    body = "\n".join(l for i, l in enumerate(job_description.splitlines()) if i not in header)
    body = re.sub(r"\n{3,}", "\n\n", body).strip()
    return body[:limit] + (" ..." if len(body) > limit else "")


# Section headings that introduce what the candidate must / should bring.
_REQ_HEADING = re.compile(
    r"(qualific|requirement|your profil|profile:|you bring|you have|you should|we expect|"
    r"what we('re| are) looking for|what you need|skills|a plus|nice.to.have|preferred|desirable|"
    r"bonus|experience in any|must.have|ihr profil|dein profil|anforderung|qualifikation|"
    r"mitbringst|mitbringen|bringst du mit|bringen sie mit|bringen sie sich ein|von vorteil|"
    r"we are looking forward to|"
    r"wünschenswert|"
    # bare headings found from 2026-12-09: "Who You Are", "Essential", "We're looking
    # for someone who has:", "Was dich auszeichnet"
    r"who you are|essential|looking for someone|auszeichnet|"
    r"kenntnisse)", re.I)
# "If your profile matches the requirements, please upload ..." is about applying.
# "Not sure if you meet every single requirement?" introduces encouragement and the
# equal-opportunity text (Magazino, 2026-11-29).
_NOT_REQ_HEADING = re.compile(r"(upload|documents|how to apply|send us|submit|unterlagen|"
                              r"bewerben|we offer|wir bieten|benefits|not sure|every single|"
                              r"tick every|don't meet|do not meet|nicht alle)", re.I)


_BULLET_START = re.compile(r"^\s*(?:[-*•–·]|\d{1,2}[.)])\s")


def _is_heading(line: str, next_line: str = "") -> bool:
    s = line.strip()
    if not s or s.startswith(("-", "*", "•")):
        return False
    # A question may be longer ("Bringst du eine hohe Einsatzbereitschaft mit und
    # möchtest ... mitgestalten?" ends the BMW requirements); a long line ending in
    # ":" is more often part of a list ("... at least one of the following tools:").
    limit = 150 if s.endswith("?") else 110
    if len(s) <= limit and (s.endswith(":") or s.endswith("?")):
        return True
    # A bare heading with no colon, right before a bulleted list: "What you do with
    # us" / "What you bring" (Fraunhofer IPA, English) and "Essential Skills" /
    # "Beneficial Skills" (Agile Robots). Not seen as headings, both ads fell back to
    # the block guesser, which kept the duties as requirements (2026-12-09).
    # Only lines that read as a section name: "Onsite", "Hamburg (on-site)" and
    # "Experience with Human-Machine Interfaces (HMI)" also stand before bullets.
    return (len(s) <= 60 and len(s.split()) <= 8 and not re.search(r"[.,;!]$", s)
            and bool(_BARE_HEADING.search(s)) and bool(_BULLET_START.match(next_line)))


_BARE_HEADING = re.compile(
    r"^\W*(what (you|we)|who (you|we)|why |about |your |our |the role|the job|we offer|"
    r"benefits|perks|responsib|tasks|duties|requirement|qualific|essential|desirable|"
    r"beneficial|nice.to.have|bonus|must.have|skills|profile|you (bring|have|should)|"
    r"deine |ihre |dein |ihr |das (bringst|bringen|bieten|erwartet)|was (dich|sie|wir|du)|"
    r"wir bieten|aufgaben|anforderung|qualifikation|benefits)", re.I)


def requirement_sections(job_description: str) -> str:
    """Only the ad's qualification sections (headings kept, so 'a plus' still marks
    items as preferred). The research-area blurb ('drawing from probabilistic
    inference, foundation models, ...') describes the field, not the candidate; read
    as requirements it once turned background prose into 'required' gaps. Returns
    the whole ad when it has no recognisable qualification headings."""
    body = unflatten(jd_excerpt(job_description, limit=20_000))
    keep, on = [], False
    lines = body.splitlines()
    for i, line in enumerate(lines):
        nxt = next((l for l in lines[i + 1:] if l.strip()), "")
        if _is_heading(line, nxt):
            on = bool(_REQ_HEADING.search(line)) and not _NOT_REQ_HEADING.search(line)
        if on:
            keep.append(line)
    text = "\n".join(keep).strip()
    if len(text) >= 80:
        return text
    blocks = _requirement_blocks(body)
    return blocks if len(blocks) >= 80 else body


# What a block of the ad is about, by its lines. The Arbeitsagentur sends headings
# as bare "# " lines, so the BSH ad's "- Studium: ...", "- Sprachkenntnisse: ..."
# block could not be told from its tasks and benefits by heading (2026-10-03).
_REQ_CUE = re.compile(
    r"\b(studium|studiengang|studierende\w*|student|abschluss|degree|bachelor|master|kenntnis\w*|"
    r"knowledge|erfahrung\w*|experience[ds]?|sprach\w*|deutsch\w*|englisch\w*|english|german|"
    r"fließend|fluent|skills?|fähigkeit\w*|arbeitsweise|qualifi\w*|vorteil|wünschenswert|plus|"
    r"proficien\w*|familiar|vertraut|verfügst|verfügen|mitbringst|you have|you bring|"
    r"ability to|background in)\b", re.I)
_TASK_CUE = re.compile(
    r"\b(durchführung|unterstützung|mitwirkung|mitarbeit|aufbereitung|betreuung|aufgaben|"
    r"you will|your tasks|responsib\w*|in this role)\b", re.I)
_OFFER_CUE = re.compile(
    r"\b(vergütung|gehalt|arbeitszeit\w*|urlaub|benefits?|mobile[ns]? arbeiten|homeoffice|"
    r"flexib\w*|atmosphäre|wir bieten|we offer|salary|tarif\w*|zeitkonto|weiterbildung\w*|"
    r"altersvorsorge|jobticket)\b", re.I)


def _requirement_blocks(body: str) -> str:
    """The blocks (split at "#" headings and blank lines) whose lines mostly read as
    requirements, for ads without a recognisable qualifications heading."""
    picked = []
    for block in re.split(r"\n(?=#)|\n\s*\n", body):
        lines = [l for l in block.splitlines() if l.strip(" #-")]
        req = sum(bool(_REQ_CUE.search(l)) for l in lines)
        task = sum(bool(_TASK_CUE.search(l)) for l in lines)
        offer = sum(bool(_OFFER_CUE.search(l)) for l in lines)
        if req >= 2 and req > task and req > offer:
            picked.append(block.strip())
    return "\n\n".join(picked)


def _profile_blob(profile: dict, notes: str = "") -> str:
    return (json.dumps(profile, ensure_ascii=False) + " " + (notes or "")).lower()


# Ordinary prose in research / job ads ("push the frontiers", "anchored in",
# "expanding toward"). Not skills: flagging them as "not in your profile" made the
# fact-check delete true sentences that happened to use "toward" or "models".
_PROSE = set("""
learning learn toward towards anchored anchor frontier frontiers expanding expand
expands statement statements academic academia methodologies methodology frameworks
framework thorough theory theories drawing bring brings bringing together reliably
reliable settings setting ranging range across different embodiments dynamic talented
autonomous highly ambition ambitious curriculum perspectives perspective activities
activity contribute contributes contribution benefit benefits disseminate findings
publications publication conferences conference present presentation mentoring
teaching participate stimulating interdisciplinary environment cutting-edge
resources discoveries groundbreaking exciting currently seeking offering offers
positions advised co-advised established network collaborations collaboration visits
internships encouraged practice project projects guidance quality beautiful compensation
starting internationally highlights selected unique individually tailored career
development excited closely proficiency written spoken communication manage
simultaneously style motivated highly fundamental interest interests areas
certificates certificate transcript transcripts records supplements overview
chronological tabular complete original version translation translator official
seal combined document documents issued require appears generated assisted chances
advancing evaluated rolling basis encourage early shortlisted invited interview
travel expenses reimbursed costs process admission guide payscale scale
next-generation understand naturally around adapt interact problem problems
funded individuals whereas whether indicate prefer conduct comparable equivalent
qualifying discipline disciplines groups group doctorate ability knowledge methods
implementation real-world hands-on expertise extensive access diverse
computational technology world-leading internally constraints reporting
""".split())


def _person_names(text: str) -> set:
    """Lower-case words of names that follow an academic title ('Prof. Dr. Simone
    Kager') - a professor's name is not a skill the candidate lacks."""
    names = set()
    for m in re.finditer(r"\b(?:Prof|Dr|Professor)\.?(?:\s+Dr\.?(?:-Ing\.?)?)?\s+"
                         r"((?:[A-ZÄÖÜ][\w-]+\s?){1,3})", text):
        names |= {w.lower() for w in m.group(1).split()}
    return names


def _noise(word: str, names: set) -> bool:
    w = word.lower()
    return w in _PROSE or w in names or bool(re.match(r"tv-?l|tv[oö]d|e\d", w))


# Irregular past forms the profile uses for verbs an ad writes in -ing / base form.
_IRREGULAR_PAST = {"build": "built", "write": "wrote", "make": "made", "lead": "led",
                   "run": "ran", "teach": "taught", "bring": "brought", "grow": "grew",
                   "hold": "held", "draw": "drew", "take": "took", "give": "gave"}


def _known(word: str, blob: str) -> bool:
    """A word, or another form of it, already used by the profile: plural, -ing,
    -ed, or an irregular past. "building" in an ad ("building next-generation
    UAS") was treated as a skill the profile lacks because the profile says
    "Built", and a true sentence about building the manipulator was deleted."""
    w = word.lower()
    if w in blob or (w.endswith("s") and w[:-1] in blob) or (w.endswith("es") and w[:-2] in blob):
        return True
    base = re.sub(r"(ing|ed|es|s)$", "", w)
    if len(base) < 4:
        return False
    return (base in blob or base + "e" in blob                       # develop, create
            or (len(base) > 4 and base[-1] == base[-2] and base[:-1] in blob)   # planning
            or _IRREGULAR_PAST.get(base, "\0") in blob
            or _IRREGULAR_PAST.get(base + "e", "\0") in blob)


# Everyday words an ad uses that are not skills. As "terms the profile lacks" they
# made "my technical background" or "during my internship" count as an unproven claim.
_COMMON = set("""believe believes homepage on-site onsite shuttle canteen discounts wellpass
detailsapply jobdetails
lunch-card corporate employees employee benefits visionary pioneers ambitious
technical technological professional professionals industry industrial
internship internships evaluate evaluated evaluating improve improved improving results
result solution solutions supported supporting needed essential helpful carefully clearly
actively active individual individually necessary suitable depending something options
option compare comparing concept concepts clarify success successes efforts growth
potential mission ownership strengths strength subject subjects preparation prepare
powerful innovative innovation creative curious measurable early-stage turning return
events event service services reviews review generate differences balance practical
together interests interested learning experience experiences projects project
knowledge ability abilities skills skill quality qualities challenges challenge
responsible responsibility ideas modern exciting excellent passionate motivated
reliable reliably independently independent structured analytical thinking
specialising specializing specialised specialized fields several in-depth
forward personally enthuse approach
""".split())


_LOCATION_LINE = re.compile(
    r"\b(germany|deutschland|austria|österreich|switzerland|schweiz|netherlands|france|"
    r"bayern|bavaria|baden-württemberg|berlin|hamburg|hessen|sachsen|nordrhein-westfalen|"
    r"niedersachsen|on-site|remote|hybrid)\b", re.I)


# German ad words that are not skills. The BMW ad's "terms not in your profile"
# were "deinen, definierst, bringst, bewirb, e-mail, Stellenreferenz, Marken":
# matched by prefix, so every inflection ("umfangreiche", "umfangreichen") goes.
_DE_FILLER = ("erfolgreich", "abgeschlossen", "vergleichbar", "umfangreich", "sicher", "sehr",
              "gute", "guten", "hohe", "hohen", "fundiert", "einschlägig", "ausgeprägt",
              "selbstständig", "selbständig", "eigenständig", "strukturiert", "zuverlässig",
              "idealerweise", "wünschenswert", "vorteil", "umgang", "mindestens", "verhandlungs",
              "fließend", "deutsch", "englisch", "kenntniss", "erfahrung", "bereich", "studium",
              "abschluss", "sprachkenntnis", "teamfähig", "kommunikation", "motivation",
              "begeisterung", "interesse", "freude", "bewerb", "dein", "unser", "ihre", "eure",
              "stellenreferenz", "karriere", "e-mail", "marken", "weiterhin", "außerdem", "zudem",
              "insbesondere", "jeweilig", "aktuell", "zukünftig", "innovativ", "neue", "neuen",
              "notwendig", "vergleichend", "definierst", "entwickelst", "bringst", "führst",
              "bewirb", "möchte", "mitgestalt", "einsatzbereit", "laufend",
              # from the requirement sections of the Fraunhofer and BSH ads (2026-10-03)
              "hiermit", "bringen", "ausrichtung", "vorliegt", "beifüg", "notenübersicht",
              "abschlusszeugnis", "hochschulstudium", "wissenschaftlich", "neugier", "tatendrang",
              "eigeninitiative", "fachwissen", "arbeitsweise", "verfüg", "bereits", "theoretisch",
              "dieses", "praktisch", "dynamisch", "unternehmen", "ergänz", "fortlaufend",
              "fachrichtung", "ingenieurwesen", "wirtschaftsingenieur", "wort und", "schrift",
              "interesse", "erste", "ideal", "insbesondere", "perspektivisch", "anleitung")
# Ad word -> English word that means the same in the profile. A German ad against
# an English profile listed "Regelung" as missing although the profile says
# "control systems".
_DE_EN = {"elektrotechnik": "electrical", "mechatronik": "mechatronic", "regelung": "control",
          "regelungstechnik": "control", "steuerung": "control", "steuerungstechnik": "control",
          "robotik": "robot", "informatik": "computer science", "maschinenbau": "mechanical",
          "programmierung": "programming", "entwicklung": "develop", "bildverarbeitung": "vision",
          "simulation": "simulation", "konstruktion": "cad", "sensorik": "sensor",
          "elektronik": "electronic", "automatisierung": "automation", "leistungselektronik":
          "power electronics", "softwareentwicklung": "software"}


def _german_noise(word: str) -> bool:
    return word.lower().startswith(_DE_FILLER)


def keyword_report(profile: dict, job_description: str, title: str = "") -> dict:
    """Which job keywords the candidate has, which are missing, and a 0-100 fit."""
    scorer = FitScorer(profile)
    res = scorer.explain(Job(job_id="ats", title=title, company="", description=job_description))
    blob = _profile_blob(profile)
    german = text_language(job_description) == "de"
    # The qualification section when the ad has one: company blurbs, benefits and
    # "how to apply" text gave "Marken", "Stellenreferenz" and "bewirb".
    body = requirement_sections(job_description)
    # Not job skills: link text and web addresses ("homepage",
    # "working-student-ground-robotics-mfd") and short location lines ("Gilching,
    # Bayern, Germany") came out as "terms not in your profile".
    body = re.sub(r"\[([^\]]*)\]\([^)]*\)|https?://\S+|www\.\S+", " ", body)
    body = "\n".join(l for l in body.splitlines()
                     if not (len(l.split()) <= 6 and _LOCATION_LINE.search(l)))
    counts = Counter(w.lower() for w in _WORD.findall(body) if len(w) >= 6)
    counts.update(re.findall(r"\b[A-Z][A-Z0-9]{1,6}\b", body))
    own_name = {w.lower() for w in _WORD.findall(" ".join(parse_header(job_description).values()))}
    names = _person_names(job_description)
    missing = [t for t, _ in counts.most_common()
               if t.lower() not in _STOP and t.lower() not in _HR_WORDS and t.lower() not in _COMMON
               and not _noise(t, names) and not _known(t, blob) and t.lower() not in own_name
               and not t.lower().startswith("vacancy")
               and not (german and (_german_noise(t) or _DE_EN.get(t.lower(), "\0") in blob))][:15]
    return {"score": res.score, "matched": res.matched, "reasons": res.reasons,
            "missing": missing}


# -------------------------------------------------------------- bullet checks

_VERBS = set("""built build building developed develop designed design created create
implemented implement wrote write written tested test coordinated coordinating led
managed engineered integrated performed conducted prepared automated contributed
collaborated collaborating teaching taught mentored achieved reduced added included
demonstrated using used enhanced improved delivered supported worked
writing""".split())   # "writing" and "wrote" share no stem; the others do


# ------------------------------------------------ writing style / predictability
# Signs of AI-written text (after Dr Kriukow's "write like a human" prompt, adapted
# to application letters): stock vocabulary, "not X but Y", lists of three, many
# "..., doing" clauses, sweeping openings, summary endings, contractions, and
# sentences and paragraphs that all have the same length.

AI_WORDS = re.compile(
    r"\b(enhanc\w*|boost\w*|elevat\w*|ensur\w*|crucial|leverag\w*|delv\w*|foster\w*|pivotal|"
    r"seamless\w*|showcas\w*|underscor\w*|robust|cutting-edge|dynamic|passionate|passion|"
    r"thrilled|journey|testament|tapestry|realm|landscape|synerg\w*|spearhead\w*|"
    r"navigat\w* the|in today's|ever-evolving|game-chang\w*|unwavering|meticulous\w*|"
    r"aligns? perfectly|perfectly aligns?|resonat\w*|invaluable|holistic|strong fit|"
    r"solid foundation|strong foundation|hands-on exposure|make me a strong)\b", re.I)
_NOT_BUT = re.compile(r"\b(not (just|only|merely|about)\b[^.]*\bbut\b|rather than|it is not about|"
                      r"it's not about|more than just)\b", re.I)
_BEYOND = re.compile(r"\bextends? beyond\b", re.I)
_SWEEPING = re.compile(r"^\s*(in today's|in an era|in the (modern|current|fast)|as technology|"
                       r"\w+(\s\w+)? (has|have) long been|throughout history|now more than ever)", re.I)
_SUMMARY_END = re.compile(r"^\s*(overall|in summary|in short|ultimately|to sum up|in conclusion|"
                          r"this (demonstrates|shows|highlights|reflects|underscores))\b", re.I)
_CONTRACTION = re.compile(r"\b\w+(n't|'re|'ve|'ll|'m|'d)\b|\b(it's|that's|there's|what's|here's|"
                          r"let's|i'm)\b", re.I)
_PARTICIPLE = re.compile(r",\s+(?!including\b|according\b)[a-z]+ing\b")
_STOCK_PARA = re.compile(r"(?:As an? [^,.]{3,80}\bat\b|During my (?:time|work|studies)\b|"
                         r"In (?:a|my|the) project\b|While (?:working|studying) )", re.I)
_STOCK_OPENING = re.compile(r"I am writing to (?:apply|express)\b|"
                            r"Please consider my application\b", re.I)
# A list: "A, B and C" / "A, B, and C", items of 1-3 words. Counted as a list of
# three only with exactly three items ("UART, I2C, SPI and MAVLink" has four).
_LIST = re.compile(r"(?<![\w,] )((?:[\w/+&.-]+(?: [\w/+&.-]+){0,2}, )+)"
                   r"[\w/+&.-]+(?: [\w/+&.-]+){0,2},? and [\w/+&.-]+")


def _triads(text: str) -> int:
    """Lists of exactly three items (items = ", " before the last two + 2)."""
    return sum(m.group(1).count(", ") == 1 for m in _LIST.finditer(text or ""))
_SENT = re.compile(r"(?<=[.!?])\s+")


def _cv(values: list) -> float:
    """Coefficient of variation: 0 = all the same."""
    if len(values) < 2:
        return 0.0
    mean = sum(values) / len(values)
    var = sum((v - mean) ** 2 for v in values) / len(values)
    return (var ** 0.5) / mean if mean else 0.0


def style_problems(text: str) -> list[str]:
    """Readable notes on what makes the text sound machine-written."""
    text = (text or "").strip()
    if not text:
        return []
    paras = [p for p in re.split(r"\n\s*\n", text) if p.strip()]
    sentences = [s for s in _SENT.split(text) if s.strip()]
    words = max(1, len(text.split()))
    out = []
    ai = sorted({m.group(0).lower() for m in AI_WORDS.finditer(text)})
    if ai:
        out.append("stock AI words: " + ", ".join(ai))
    if _NOT_BUT.search(text):
        out.append(f'says what something is not ("{_NOT_BUT.search(text).group(0)}")')
    if _BEYOND.search(text):
        out.append('uses "extends beyond"')
    if sentences and _SWEEPING.search(sentences[0]):
        out.append("opens with a sweeping general statement")
    ends = [p for p in paras if _SUMMARY_END.search(_SENT.split(p.strip())[-1])]
    if ends:
        out.append(f"{len(ends)} paragraph(s) end with a summary sentence")
    if _CONTRACTION.search(text):
        out.append(f'uses a contraction ("{_CONTRACTION.search(text).group(0)}")')
    parts = len(_PARTICIPLE.findall(text))
    if parts > max(1, words // 500):
        out.append(f'{parts} ", doing ..." clauses (at most one per 500 words)')
    triads = _triads(text)
    if triads > 1:
        out.append(f"{triads} lists of three")
    starts = [s.split()[0].lower().strip(",") for s in sentences if s.split()]
    repeats = sum(a == b for a, b in zip(starts, starts[1:]))
    if repeats:
        out.append(f"{repeats} sentence(s) start with the same word as the one before")
    # A CV retold paragraph by paragraph: "As an AI Engineer at ..., I", "During my time
    # as ...", "In a project for ..." read as a template however varied the words are.
    stock = sum(bool(_STOCK_PARA.match(p.strip())) for p in paras)
    if stock >= 2:
        out.append(f'{stock} paragraphs open with a job title or "During my time" / "In a project"')
    if paras and _STOCK_OPENING.match(paras[0].strip()):
        out.append(f'opens with a stock phrase ("{_STOCK_OPENING.match(paras[0].strip()).group(0)}")')
    if len(sentences) >= 5 and _cv([len(s.split()) for s in sentences]) < 0.3:
        out.append("sentences are all about the same length")
    if len(paras) >= 3 and _cv([len(p.split()) for p in paras]) < 0.15:
        out.append("paragraphs are all about the same length")
    return out


def predictability(text: str, sentence_logprobs: dict = None) -> dict:
    """How predictable (machine-like) the text reads, 0-100, higher = more AI-like.

    An estimate, not a detector: rhythm (sentence-length variation, the
    "burstiness" AI detectors measure), repeated sentence openings, stock AI
    words, and formula patterns. When the model's own token log-probabilities are
    known for a sentence (Ollama returns them for text it generates), their
    perplexity is included too: low perplexity = each word was the obvious
    choice."""
    text = (text or "").strip()
    sentences = [s for s in _SENT.split(text) if s.strip()]
    words = max(1, len(text.split()))
    parts, notes = {}, []
    cv = _cv([len(s.split()) for s in sentences])
    parts["rhythm"] = round(max(0.0, min(1.0, (0.5 - cv) / 0.3)) * 30)
    starts = [s.split()[0].lower() for s in sentences if s.split()]
    same = sum(a == b for a, b in zip(starts, starts[1:])) / max(1, len(starts) - 1)
    parts["openings"] = round(min(1.0, same * 2) * 10)
    ai_rate = len(AI_WORDS.findall(text)) * 100 / words
    parts["stock words"] = round(min(1.0, ai_rate / 2) * 25)
    formula = (_triads(text) + len(_PARTICIPLE.findall(text)) * 0.5
               + bool(_NOT_BUT.search(text)) + bool(_BEYOND.search(text))
               + bool(sentences and _SWEEPING.search(sentences[0]))
               + bool(_STOCK_OPENING.match(text))
               + 0.5 * sum(bool(_STOCK_PARA.match(p.strip()))
                           for p in re.split(r"\n\s*\n", text) if p.strip()))
    parts["formula"] = round(min(1.0, formula / 4) * 15)
    ppl = None
    if sentence_logprobs:
        scored = [(s, lp) for s, lp in sentence_logprobs.items() if lp]
        if scored:
            mean_lp = sum(sum(lp) for _s, lp in scored) / sum(len(lp) for _s, lp in scored)
            ppl = round(2.718281828 ** (-mean_lp), 2)
            # most sampled text sits between 1.5 (very predictable) and 6
            parts["perplexity"] = round(max(0.0, min(1.0, (4.0 - ppl) / 2.5)) * 20)
            lows = sorted(scored, key=lambda x: -sum(x[1]) / len(x[1]))[:2]
            notes = [f'most predictable: "{s[:70]}..." (perplexity '
                     f'{2.718281828 ** (-sum(lp) / len(lp)):.2f})' for s, lp in lows]
    total = sum(parts.values())
    scale = 100 / (100 if ppl is not None else 80)
    score = round(total * scale)
    return {"score": score, "label": "low" if score < 30 else "medium" if score < 55 else "high",
            "parts": parts, "perplexity": ppl, "notes": notes,
            "sentence_length_variation": round(cv, 2)}


# ------------------------------------------------------------ attribution check


# Words that describe any work and prove nothing by themselves.
_PLAIN = set("""systems system skills skill projects project tools tool experience exposure
foundation background coding ability abilities knowledge understanding field fields areas area
technical practical hands-on insight insights challenges challenge environment environments
solutions solution tasks task methods approach approaches complex various different multiple
teams team roles role studies program programme master's bachelor's degree
involved involving involves include includes included including allowed enabled provided
gave given focused focusing helped required requires gained learned learnt worked
including alongside during toward towards capacity
covers cover covered covering connect connects connected connecting span spans spanned
spanning comprise comprises comprised comprising consist consists consisted handled
handling working""".split())
# ^ Framing verbs a paraphrase adds: "My coursework covers Autonomous Systems, ..." and
#   "... protocols to connect systems" restate the profile but were cut as "adds covers",
#   "adds connect" (DLR, 2026-10-03).
# Evaluative and connecting words: they judge or link a fact but add no skill, tool
# or result. Flagging them deleted true sentences over "further", "solid",
# "supports", "enthusiasm", "listed" (a qwen3-8b letter went from 3 paragraphs to 59
# words). Words ending in -ly are skipped for the same reason.
_SOFT = set("""further furthermore additionally solidified solidify solid strong confident
confidence enthusiasm enthusiastic passion passionate innovative dynamic meaningful
valuable effective successful professional academic applied applying focus focuses
familiar listed support supports supported supporting prepared equipped needed required
essential robust ready make makes making believe allow allows will yours ours ongoing
efforts responsibility responsibilities contributions contribute contributing
independently independent collaborative combined""".split())


def _stem6(word: str) -> str:
    """First 6 letters of the singular: 'models' and 'model' must match
    (a true sentence about 'CAD models' was deleted because the profile says 'model')."""
    w = word.lower()
    if len(w) > 4 and w.endswith("s") and not w.endswith("ss"):
        w = w[:-1]
    return w[:6]


_FILLER = set("""into onto from with that this than then them they were been their your
have has had like along well also such both many much more most very
strong solid good great deep extensive broad wide ability able""".split())


_NUMBER_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7}
_SPELLED_DOF = re.compile(r"\b(one|two|three|four|five|six|seven|\d)[- ]degrees?[- ]of[- ]freedom\b",
                          re.I)


def _aliases(text: str) -> str:
    """Spellings the profile writes differently: 'four-degree-of-freedom' is the
    profile's '4-DOF' (a true manipulator sentence was deleted as 'adds
    four-degree-of-freedom', Ubica 2026-10-03)."""
    return _SPELLED_DOF.sub(lambda m: f"{_NUMBER_WORDS.get(m.group(1).lower(), m.group(1))}-DOF",
                            text or "")


def _content_stems(text: str) -> set:
    text = _aliases(text)
    return {_stem6(w) for w in _WORD.findall(text)
            if w.lower() not in _STOP and w.lower() not in _VERBS and w.lower() not in _PLAIN
            and w.lower() not in _FILLER and w.lower() not in _SOFT
            and not w.lower().endswith("ly") and len(w) >= 4}


# ------------------------------------------------ interest / detail / inflation


# Who the ad names as its contact. Fraunhofer IPA ended with "Anwar Al Assadi /
# Department of Expertise / 0711 ..." and "Gianna Nitzsche / Recruiting / 0711 ...",
# and the letter still said "Dear Hiring Manager" (2026-12-09).
_NAME_PART = r"(?:[A-ZÄÖÜ][a-zäöüßéèáàíóúçñ'’]+(?:-[A-ZÄÖÜ][a-zäöüßéèáàíóúçñ'’]+)?)"
_PARTICLE = r"(?:von|van|de|der|den|du|da|di|al|el|bin|ibn|ten|zu|Al|El)"
_TITLE_PART = r"(?:Prof\.|Dr\.(?:-Ing\.)?|Dipl\.-Ing\.|Frau|Herr|Mr\.?|Ms\.?|Mrs\.?)"
_PERSON = re.compile(rf"^(?:{_TITLE_PART}\s+){{0,3}}{_NAME_PART}(?:\s+(?:{_PARTICLE}\s+)?"
                     rf"{_NAME_PART}){{1,3}}$")
_HR_ROLE = re.compile(r"\b(recruit\w*|talent|human resources|HR|people|personal\w*|"
                      r"personalabteilung|personalreferent\w*|hiring)\b", re.I)
_CONTACT_CUE = re.compile(r"\b(contact\w*|ansprechpartner\w*|kontakt|questions|fragen|"
                          r"get in touch|reach out)\b", re.I)
# a short line that names a company, place or section, not a person
_NOT_PERSON = re.compile(r"\b(institute?|institut|gmbh|ag|se|inc|ltd|university|universität|"
                         r"hochschule|department|abteilung|recruiting|team|group|center|centre|"
                         r"society|gesellschaft|robotics|engineering|research|apply|bewerb\w*|"
                         r"location|standort|germany|deutschland|munich|münchen|stuttgart|"
                         r"berlin|hamburg|what|your|our|why|about|bonus|points|skills|benefits|"
                         r"requirements|tasks|profile|plus|offer|nice|must|have|apply|join|"
                         r"aufgaben|profil|vorteil|wir|bieten)\b", re.I)
_PHONE_OR_MAIL = re.compile(r"(?:\+|\b0)\d[\d\s/()-]{6,}\d|\b[\w.+-]+@[\w-]+\.\w+")


# a question cue, a name without a form of address, then a phone number or address
_ASK_NAME = re.compile(rf"(?i:fragen|questions|contact|ansprechpartner(?:in)?)[^:.!?]{{0,60}}:\s*"
                       rf"({_NAME_PART}(?:\s+(?:{_PARTICLE}\s+)?{_NAME_PART}){{1,2}})"
                       rf"(?=\s*\|?\s*(?:\+|0\d|[\w.+-]+@))")


def contact_person(job_description: str) -> str:
    """The person the ad names as its contact, recruiting/HR first; "" when it names
    none. A name counts when it stands on a line of its own next to a role line
    ("Recruiting", "HR Business Partner") or after a contact cue ("Your contact:",
    "Ansprechpartnerin"), or follows such a cue on the same line."""
    lines = [l.strip(" *-•\t") for l in (job_description or "").splitlines()]
    found = []                      # (rank, order, name) - lower rank is better
    for i, line in enumerate(lines):
        # "Your contact: Jane Doe (HR)" / "Ansprechpartnerin: Frau Dr. Maria Muster"
        m = re.search(r"(?:contact(?:\s+person)?|ansprechpartner(?:in)?|kontakt)\s*:\s*"
                      r"([^,;()|\n]{4,60})", line, re.I)
        if m:
            name = re.split(r"\s+[-–]\s+|\s{2,}", m.group(1).strip())[0].strip(" .")
            if _PERSON.match(name) and not _NOT_PERSON.search(name):
                found.append((0 if _HR_ROLE.search(line) else 1, i, name))
                continue
        if not _PERSON.match(line) or _NOT_PERSON.search(line):
            continue
        after = " ".join(l for l in lines[i + 1:i + 3] if l)
        before = " ".join(l for l in lines[max(0, i - 2):i] if l)
        if _HR_ROLE.search(after):
            found.append((0, i, line))
        elif _CONTACT_CUE.search(before) or _PHONE_OR_MAIL.search(after):
            found.append((1, i, line))
    if not found:
        # A pasted ad can be one long line: "... what happens next. Mrs. Lisa Schäfer
        # Recruiting +49 711 ... lisa.schaefer@..." (Fraunhofer, 2026-12-23). The
        # form of address is required here: without it any two capitalised words
        # before a phone number would pass for a name.
        for i, line in enumerate(lines):
            for m in _INLINE_CONTACT.finditer(line):
                name = m.group(1)
                after = line[m.end():m.end() + 80]
                if _NOT_PERSON.search(name):
                    continue
                if _HR_ROLE.match(after.lstrip(" ,|-–(")):
                    found.append((0, i, name))
                elif _PHONE_OR_MAIL.search(after):
                    found.append((1, i, name))
    if not found:
        for i, line in enumerate(lines):
            m = _ASK_NAME.search(line)
            if m and not _NOT_PERSON.search(m.group(1)):
                found.append((1, i, m.group(1)))
    return min(found)[2] if found else ""


_INLINE_CONTACT = re.compile(
    rf"(?<!\w)((?:(?:Frau|Herr|Mrs\.?|Ms\.?|Mr\.?)\s+)(?:(?:Prof\.|Dr\.(?:-Ing\.)?)\s+)?"
    rf"{_NAME_PART}(?:\s+(?:{_PARTICLE}\s+)?{_NAME_PART}){{1,2}}?)"
    rf"(?=\s*(?:[,|(–-]|\+|\d|[\w.+-]+@|(?:Recruit|Talent|Human|HR|People|Personal|Hiring)))")


# ==========================================================================
# was doc_screen.py until 2026-12-08
# ==========================================================================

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
    body = requirement_sections(job_text or "")
    body = re.sub(r"https?://\S+|www\.\S+", " ", body)
    terms: dict[str, int] = {}
    for t in re.findall(r"\b[A-Z][A-Za-z0-9+#]*[0-9+#][A-Za-z0-9+#]*|\b[A-Z]{2,6}\b|C\+\+|C#", body):
        terms[t] = terms.get(t, 0) + 2
    for w in _WORD.findall(body):
        lw = w.lower()
        if len(lw) >= 6 and lw not in _STOP and lw not in _HR_WORDS \
                and lw not in _COMMON:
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
    if text_language(text) == "de":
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
    pred = predictability(prose)
    notes = style_problems(prose)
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
                max_chars: int = 4000, num_ctx: int = 2048) -> dict:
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
                                  "options": {"num_predict": 1, "temperature": 0, "num_ctx": num_ctx},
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
