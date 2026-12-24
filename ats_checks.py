"""
ats_checks.py — rule-based checks for generated CVs and letters, and the document screen.

One section per former module (merged on 2026-12-08):

[ats_checks.py]
    rule-based truth, grammar and style checks for generated CVs and letters.

    Deterministic checks and keyword analysis for the tailoring pipeline.

    Everything here runs in code, not in the model: which keywords the candidate
    can honestly use, whether a rewritten bullet kept its facts, and whether the
    cover letter and recruiter message have the requested shape. Small local
    models follow rules loosely, so nothing they write reaches the CV unchecked.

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

_CLAIM = re.compile(
    r"((close|personal|long-standing|existing|strong|direct)\s+(relationship|connection|ties|contact)"
    r"|\b(relationship|connection|ties)\s+(with|to)\b|following your|followed your"
    r"|(enge|persönliche|bestehende)\s+(beziehung|verbindung)"
    r"|beziehung\s+zu(m|r)?\b|referred by|empfohlen von|worked with your|zusammengearbeitet)",
    re.IGNORECASE,
)
_NUM = re.compile(r"(?<![\w.])\d+(?:[.,]\d+)?")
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


# A requirement that is wanted, not required: on its own line ("Advantage: Experience
# with ROS/ROS 2", Fraunhofer IPA) or under such a heading ("Beneficial Skills",
# "Nice to have"). The model marked "Advantage:" lines "required" (2026-12-09).
_PREFERRED_CUE = re.compile(r"\b(advantage\w*|a plus|beneficial|desirable|ideally|nice.to.have|"
                            r"preferred|preferably|bonus|an asset|optional|von vorteil|"
                            r"wünschenswert|idealerweise|wäre schön)\b", re.I)
_REQUIRED_CUE = re.compile(r"\b(mandatory|must|required|zwingend|erforderlich|voraussetzung)\b",
                           re.I)


# "2+ years in product design, ideally in robotics": only what follows is a plus.
_FOLLOWING_CUE = re.compile(r"ideally|preferabl|idealerweise", re.I)
_SENTENCE_END = re.compile(r"(?<=[;!?])\s+|(?<=[a-zäöüß)]{2}\.)\s+(?=[A-ZÄÖÜ])")


def _preferred_parts(line: str) -> list:
    """The parts of one ad line that its own "a plus" / "ideally" wording covers. Some
    boards send the whole section as one line, where a single "ideally" made every
    requirement preferred: ROS and Python at Magazino, CAD at sewts (2026-12-16). A
    part over 250 characters is such unsplit text, so there the model's answer stands."""
    cue = _PREFERRED_CUE.search(line)
    if cue and not line[:cue.start()].strip(" -*•") and len(line) <= 250:
        return [line]                        # "Advantage: ROS; force control"
    out = []
    for part in _SENTENCE_END.split(line):
        cue = _PREFERRED_CUE.search(part)
        if cue and len(part) <= 250:
            out.append(part[cue.start():] if _FOLLOWING_CUE.match(cue.group()) else part)
    return out


def preferred_lines(job_description: str) -> list:
    """The parts of the ad's requirement sections that ask for something as a plus:
    the sentence says so itself, or the heading above its line does (and the line does
    not say "mandatory" / "must")."""
    out, heading_pref = [], False
    lines = requirement_sections(job_description).splitlines()
    for i, line in enumerate(lines):
        nxt = next((l for l in lines[i + 1:] if l.strip()), "")
        if _is_heading(line, nxt):
            heading_pref = bool(_PREFERRED_CUE.search(line))
            continue
        if not line.strip() or _REQUIRED_CUE.search(line):
            continue
        out += [line] if heading_pref else _preferred_parts(line)
    return out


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


def or_groups(job_description: str) -> list[str]:
    """Ad lines that list alternatives ('Python, C++ and/or Matlab', 'ROS oder ROS2'):
    meeting any one item of such a line meets the line."""
    # a line that continues in lower case was wrapped ("... testing or data\n\nevaluation.")
    text = re.sub(r"\s*\n\s*(?=[a-zäöü])", " ", unflatten(job_description))
    # Over 250 characters it is not one list item but unsplit text: the DLR ad's
    # whole profile section, read as one "A or B" line, made "Linux kernel
    # development" count as met "via Python programming".
    return [l.strip() for l in re.split(r"[\n•;]|(?<=[.!?])\s+|\bas well as\b|\bsowie\b", text)
            if len(l.strip()) <= 250
            and re.search(r"\band/or\b|\bor\b|\boder\b|\bbzw\.?|at least one|one of the following|"
                          r"mindestens (ein|eine|einem|einer)\b", l, re.I)]


_MASTER_REQ = re.compile(
    r"(\bm\.?\s?sc\b|\bm\.?\s?eng\b|master'?s?\s+(degree|or equivalent)|qualifying degree|"
    r"completed (university |master'?s? )?degree|abgeschlossene[snm]?\s+(master|hochschul|universitäts|"
    r"wissenschaftliche)|masterabschluss|diplom\b)", re.I)
_DOCTORAL = re.compile(r"(doctoral|\bph\.?\s?d\b|promotion|doktorand|dissertation)", re.I)
# "Erfolgreich abgeschlossenes Studium der Elektrotechnik" (BMW PhD ad) names no
# degree level. For a doctoral position a finished study means a finished master's;
# for other roles a bachelor's may do, so this only counts in doctoral ads.
_STUDIES_DONE = re.compile(
    r"((erfolgreich\s+)?abgeschlossene[snm]?\s+(studium|studiums|hochschulstudium)|"
    r"(successfully\s+)?completed\s+(studies|university studies|degree)|"
    r"studium\s+erfolgreich\s+abgeschlossen)", re.I)


_STILL_STUDYING = re.compile(r"\s*(studies\b|student\b|programme?\b)", re.I)


def degree_warning(job_description: str, profile: dict) -> str:
    """A warning when the ad requires a (completed) master's degree and the
    profile's master's is still in progress - the one requirement that can
    disqualify an application outright, which the skill list never covers."""
    body = jd_excerpt(job_description, limit=20_000)
    m = next((x for x in _MASTER_REQ.finditer(body)
              if not _STILL_STUDYING.match(body[x.end():])
              and not re.search(r"\b(pursuing|enrolled in|studying)\b[^.\n]{0,20}$",
                                body[:x.start()], re.I)), None) or (_DOCTORAL.search(body) and _STUDIES_DONE.search(body))
    if not m:
        return ""
    # "A completed university degree (Master's / Bachelor's)" (DLR ad): a finished
    # bachelor's is enough, so no warning for a candidate who has one.
    # ... and "a bachelor's or master's degree in robotics" (Magazino, 2026-11-29),
    # where "bachelor's" stands before the match
    if re.search(r"bachelor|\bb\.?\s?(sc|eng|a)\b", body[max(0, m.start() - 40):m.end() + 150], re.I):
        bachelors = [e for e in profile.get("education") or []
                     if re.match(r"\s*(b\.?\s?(sc|eng|a)\b|bachelor)", e.get("degree", ""), re.I)]
        if any(str(e.get("status", "")).lower() == "completed" for e in bachelors):
            return ""
    masters = [e for e in profile.get("education") or []
               if re.match(r"\s*(m\.?\s?(sc|eng|a)\b|master)", e.get("degree", ""), re.I)]
    if any(str(e.get("status", "")).lower() == "completed" for e in masters):
        return ""
    current = [e for e in masters if str(e.get("end", "")).lower() == "present"
               or "progress" in str(e.get("status", "")).lower()]
    if not current:
        return ""
    e = current[0]
    # Named from the job title: Fraunhofer's research-associate job mentions "Möglichkeit
    # zur Promotion" in its text and was called "a doctoral position" (2026-10-03).
    title = parse_header(job_description)["role"] or next(
        (l for l in body.splitlines() if l.strip()), "")
    what = "a doctoral position" if _DOCTORAL.search(title) else "this role"
    # the letter states the date from "expected_end" (ats_pipeline._graduation_line)
    finish = (f"the letter says you expect to finish in {e['expected_end']}"
              if e.get("expected_end") else
              "add your expected end date (Profile page, Education, \"Expected end\") so "
              "the letter can say when you finish")
    return (f"{what} requires a master's degree (\"{m.group(0).strip()}\"), and your "
            f"{e['degree']} is still in progress - check whether they accept candidates "
            f"who graduate before the start date; {finish}")


# What German level an ad demands. The BMW PhD ad asked for "Sehr gute Deutsch-
# und Englischkenntnisse"; with German at beginner level the only note was
# "German-language posting", and the report counted 0 requirements not met.
_CEFR = {"a1": 1, "a2": 2, "b1": 3, "b2": 4, "c1": 5, "c2": 6}
_DE_STRONG = r"(sehr gute\w*|exzellente\w*|hervorragende\w*|verhandlungssichere\w*|fließende\w*)"
_DE_GOOD = r"(gute\w*|solide\w*|fundierte\w*)"
_LANG_CONTEXT = (r"(?=\s*(?:language|skills|proficiency|knowledge|\(|,|\.|;|\band\b|\bis\b|"
                 r"\brequired\b|\bessential\b|$))")
_GERMAN_REQ = (
    # "Sehr gute Deutschkenntnisse", "sehr gute Englisch- und Deutschkenntnisse"
    (re.compile(_DE_STRONG + r"\s+(?:[a-zäöü]+-\s+(?:und|oder|sowie)\s+)?deutsch", re.I), 5),
    (re.compile(_DE_GOOD + r"\s+(?:[a-zäöü]+-\s+(?:und|oder|sowie)\s+)?deutsch", re.I), 4),
    # "Deutsch fließend", "Deutsch verhandlungssicher"
    (re.compile(r"\bdeutsch\w*\s+(fließend|verhandlungssicher)", re.I), 5),
    # "fluent in German", "excellent German and English", "very good command of German".
    # German must be followed by language context, so "a strong German brand" is not one.
    (re.compile(r"\b(fluent|fluency|excellent|very good|business[- ]fluent|native)\b"
                # same clause only: "Excellent command of English; German skills are an
                # asset" paired "Excellent" with German (ZEISS, 2026-10-03)
                r"[^.;,\n]{0,25}\bgerman\b" + _LANG_CONTEXT, re.I), 5),
    (re.compile(r"\b(good|solid|strong)\b[^.;,\n]{0,25}\bgerman\b" + _LANG_CONTEXT, re.I), 4),
    (re.compile(r"\bgerman\b[^.\n]{0,15}\b(fluent|fluency)\b", re.I), 5),
)
# "Deutsch auf C1-Niveau", "German (min. B2)"
_GERMAN_CEFR = re.compile(r"\b(?:deutsch\w*|german)\b[^.\n]{0,25}?\b([abc][12])\b", re.I)


def _or_english(body: str, m) -> bool:
    """German OR English, in either order: "Sehr gute Deutsch- oder Englischkenntnisse"
    was a C1 German requirement, though English alone meets it (Rheinmetall, 2026-11-05)."""
    return bool(re.search(r"\b(?:englisch|english)\w*-?\s+(?:oder|or)\b", m.group(0), re.I)
                or re.match(r"\w*-?\s+(?:oder|or)\s+(?:englisch|english)", body[m.end():m.end() + 40], re.I))


def german_requirement(job_description: str) -> tuple[int, str]:
    """(CEFR level the ad asks for, the phrase that says so), or (0, "")."""
    body = jd_excerpt(job_description, limit=20_000)
    best = (0, "")
    m = _GERMAN_CEFR.search(body)
    if m and not _OPTIONAL.search(body[m.end():m.end() + 60]) and not _or_english(body, m):
        best = (_CEFR[m.group(1).lower()], m.group(0))
    for pattern, level in _GERMAN_REQ:
        for m in pattern.finditer(body):
            if (level > best[0] and not _OPTIONAL.search(body[m.end():m.end() + 60])
                    and not _or_english(body, m)):
                best = (level, m.group(0))
    return best


# "German skills are an asset but not required", "Deutschkenntnisse von Vorteil":
# wanted, not required, so no hard requirement.
_OPTIONAL = re.compile(r"^[^.;]{0,40}?\b(not required|not necessary|not a must|optional|an asset|"
                       r"a plus|an advantage|advantageous|nice to have|preferred|von vorteil|"
                       r"wünschenswert|keine voraussetzung|nicht erforderlich|"
                       # "Gute Deutschkenntnisse runden Dein Profil ab" - rounds off,
                       # not required (Siemens, 2026-11-08)
                       r"runde[nt]?\s+(?:dein|ihr|das)\s+profil\s+ab)\b", re.I)


def language_warning(job_description: str, profile: dict) -> str:
    """A warning when the ad asks for more German than the profile states - like a
    missing degree, a hard requirement the skill list never covers."""
    need, phrase = german_requirement(job_description)
    have = FitScorer(profile).german_level
    if not need or have >= need:
        return ""
    names = {1: "A1", 2: "A2", 3: "B1", 4: "B2", 5: "C1", 6: "C2"}
    stated = next((str(l.get("level", "")) for l in profile.get("languages") or []
                   if str(l.get("language", "")).lower() in ("german", "deutsch")), "")
    return (f"the ad asks for German at about {names[need]} (\"{phrase.strip()}\"), and your "
            f"profile gives your German as {stated or 'not stated'} - "
            "a hard requirement you do not meet yet")


# "Several years' professional experience in software development for embedded
# real-time systems" (DLR ad) never became a requirement: the prompt asks for skills.
_YEARS_REQ = (
    (re.compile(r"\b(\d{1,2})\s*\+?\s*(?:or more\s+)?years?[’']?\s+(?:of\s+)?"
                r"(?:relevant\s+|professional\s+|industry\s+|industrial\s+|work\s+|practical\s+)*"
                r"experience", re.I), None),
    (re.compile(r"\b(several|multiple)\s+years?[’']?\s+(?:of\s+)?(?:relevant\s+|professional\s+|"
                r"industry\s+|work\s+|practical\s+)*experience", re.I), 3),
    (re.compile(r"\b(many|extensive)\s+years?[’']?\s+(?:of\s+)?(?:relevant\s+|professional\s+|"
                r"industry\s+|work\s+)*experience", re.I), 5),
    (re.compile(r"\b(\d{1,2})\s*\+?\s*jahre\w*\s+(?:\w+\s+)?(?:berufs|praxis|projekt)?erfahrung", re.I), None),
    (re.compile(r"\bmehrjährige\w*\s+(?:\w+\s+)?(?:berufs|praxis|projekt)?erfahrung", re.I), 3),
    (re.compile(r"\blangjährige\w*\s+(?:\w+\s+)?(?:berufs|praxis|projekt)?erfahrung", re.I), 5),
)
_MONTHS = {m: i for i, m in enumerate(
    "jan feb mar apr may jun jul aug sep oct nov dec".split(), 1)}


def _month_index(text: str, today) -> int | None:
    """'Nov 2022' / 'July 2023' / '2021' / 'Present' as a month count."""
    t = str(text or "").strip().lower()
    if t in ("present", "now", "current", "heute", "aktuell"):
        return today.year * 12 + today.month
    m = re.search(r"(\d{4})", t)
    if not m:
        return None
    month = next((n for k, n in _MONTHS.items() if t.startswith(k)), 1)
    return int(m.group(1)) * 12 + month


def experience_months(profile: dict) -> int:
    """Months of work in the profile's experience entries, overlaps not merged."""
    from datetime import date
    today, total = date.today(), 0
    for e in profile.get("experience") or []:
        start, end = _month_index(e.get("start"), today), _month_index(e.get("end"), today)
        if start and end and end >= start:
            total += end - start + 1
    return total


def experience_warning(job_description: str, profile: dict) -> str:
    """A warning when the ad asks for more years of experience than the profile has."""
    body = jd_excerpt(job_description, limit=20_000)
    for pattern, years in _YEARS_REQ:
        m = pattern.search(body)
        if not m:
            continue
        need = years or int(m.group(1))
        have = experience_months(profile)
        if need and have < need * 12:
            return (f"the ad asks for about {need} years of experience (\"{m.group(0).strip()}\"), "
                    f"and your profile shows about {have / 12:.1f} years of work in total - "
                    "check whether the role is open to graduates")
        return ""
    return ""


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


def _foreign_terms(job_description: str, blob: str) -> set[str]:
    """Distinctive job-ad terms the profile does not contain."""
    # all-caps (PVD, ROS) and mixed-case (LiDAR, MATLAB-like) acronyms
    acronyms = {a for a in re.findall(r"\b[A-Z][A-Za-z0-9]{0,6}[A-Z][A-Za-z0-9]*\b|\b[A-Z]{2,7}\b",
                                      job_description) if a.lower() not in blob}
    own_name = {w.lower() for w in _WORD.findall(" ".join(parse_header(job_description).values()))}
    words = {w.lower() for w in _WORD.findall(job_description) if len(w) >= 6}
    names = _person_names(job_description)
    return {a.lower() for a in acronyms if not _noise(a, names) and a.lower() not in own_name} | {
        w for w in words if w not in _STOP and w not in _HR_WORDS and w not in _COMMON
        and not _noise(w, names) and w not in own_name and not _known(w, blob)}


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

_NUM_WORDS = {"1": ("one", "a", "an", "single"), "2": ("two",), "3": ("three",),
              "4": ("four",), "5": ("five",), "10": ("ten",)}
_VERBS = set("""built build building developed develop designed design created create
implemented implement wrote write written tested test coordinated coordinating led
managed engineered integrated performed conducted prepared automated contributed
collaborated collaborating teaching taught mentored achieved reduced added included
demonstrated using used enhanced improved delivered supported worked
writing""".split())   # "writing" and "wrote" share no stem; the others do
_IRREGULAR = set("""built wrote taught led ran made set drew held kept gave took won
began brought found grew sought undertook oversaw""".split())
_MODEST = re.compile(r"\b(contribut\w*|assist\w*|support\w*|help\w*|participat\w*)\b", re.I)
_UPGRADE = re.compile(r"\b(improv\w*|streamlin\w*|optimi[sz]\w*|enhanc\w*|boost\w*)\b", re.I)
_INFLATE = re.compile(r"\b(led|lead|leading|managed|headed|spearheaded|directed|supervised|"
                      r"oversaw|owned|drove)\b", re.I)


def _stems(text: str, skip: set = frozenset()) -> set:
    """5-letter stems of content words, ignoring verbs (which a rephrase may
    legitimately change) and the mapped terms themselves."""
    words = {w.lower() for w in _WORD.findall(text)} - _STOP - _VERBS
    return {w[:5] for w in words if not any(w in s for s in skip)}


def term_mapping(profile: dict, job_description: str) -> list:
    """(profile term key, compiled patterns, the job ad's own spelling) for every
    profile skill the ad mentions."""
    out = []
    for key, pats, _w in FitScorer(profile).terms:
        for pat in pats:
            m = pat.search(job_description)
            if m:
                out.append((key, pats, m.group(0)))
                break
    return out


def bullet_mapping(bullet: str, mapping: list) -> list:
    """[(bullet's spelling, ad's spelling)] where the two differ."""
    pairs = []
    for _key, pats, ad in mapping:
        for pat in pats:
            m = pat.search(bullet)
            if not m:
                continue
            own = m.group(0)
            # "ROS2" already covers an ad's "ROS"; only map real wording differences.
            # Never trade a phrase for a shorter one ("path planning" -> "trajectory"
            # lost its meaning); the ad's wording must be at least as specific.
            if (ad.lower() not in own.lower() and own.lower() not in ad.lower()
                    and len(ad.split()) >= len(own.split())):
                pairs.append((own, ad))
            break
    return pairs


def present_terms(bullet: str, mapping: list) -> list:
    """The bullet's own spelling of every job keyword it contains."""
    out = []
    for _k, pats, _ad in mapping:
        for pat in pats:
            m = pat.search(bullet)
            if m:
                out.append(m.group(0))
                break
    return out


def relevance(bullet: str, mapping: list) -> int:
    return sum(1 for _k, pats, _ad in mapping if any(p.search(bullet) for p in pats))


def swap_terms(bullet: str, pairs: list) -> str:
    """Deterministic fallback: replace each own spelling with the ad's."""
    for own, ad in pairs:
        bullet = re.sub(re.escape(own), ad, bullet, count=1, flags=re.I)
    return bullet


def edit_problems(old: str, new: str, pairs: list, foreign: set, lang: str,
                  keep: list = ()) -> list:
    """Why an edited bullet can't be used; empty list = safe to use."""
    problems = []
    if not new or "\n" in new.strip():
        return ["return exactly one line"]
    old_nums, new_nums = set(_NUM.findall(old)), set(_NUM.findall(new))
    dropped = {n for n in old_nums - new_nums
               if not any(re.search(rf"\b{w}\b", new, re.I) for w in _NUM_WORDS.get(n, ()))}
    if dropped:
        problems.append(f"it dropped the number(s) {', '.join(sorted(dropped))}")
    if new_nums - old_nums:
        problems.append(f"it added the number(s) {', '.join(sorted(new_nums - old_nums))}")
    # Tools and acronyms must survive: "Automated workflows in ANSYS CAD design" lost
    # "ANSYS" and passed every other check.
    swapped_own = {w.lower() for own, _ad in pairs for w in own.split()}
    # "C++/Python" is two tools: "Python and C++" keeps both
    lost = [w for w in re.findall(r"\b[A-Z][A-Za-z0-9+/-]*[A-Z0-9][A-Za-z0-9+/-]*\b", old)
            if any(part and part.lower() not in new.lower() for part in w.split("/"))
            and w.lower() not in swapped_own]
    if lost:
        problems.append(f"it dropped {', '.join(lost)}")
    # Actions must survive too: "Wrote and debugged C++/Python code" became "Wrote
    # C++/Python code" (another form of the verb, "debugging", is fine).
    new_stems = {_stem6(w) for w in _WORD.findall(new)} | {w.lower() for w in re.findall(r"\w+", new)}
    verbs = [w for w in re.findall(r"[A-Za-z]+", old)
             if (w.lower() in _VERBS or w.lower() in _IRREGULAR or re.fullmatch(r"[a-z]{3,}ed", w.lower()))
             and _stem6(w) not in new_stems and w.lower() not in new_stems
             and w.lower() not in swapped_own]
    if verbs:
        problems.append(f"it dropped what was done ({', '.join(verbs)})")
    swapped = {own.lower() for own, _ad in pairs}
    missing = [ad for _own, ad in pairs if ad.lower() not in new.lower()]
    missing += [k for k in keep if k.lower() not in swapped and k.lower() not in new.lower()]
    if missing:
        problems.append("it did not use: " + ", ".join(f'"{m}"' for m in missing))
    skip = {w.lower() for pair in pairs for w in pair}
    old_s, new_s = _stems(old, skip), _stems(new, skip)
    if old_s and len(old_s & new_s) < 0.6 * len(old_s):
        problems.append("it changed what the bullet describes")
    if _INFLATE.search(new) and not _INFLATE.search(old):
        problems.append(f'it overstated the role ("{_INFLATE.search(new).group(0)}")')
    # "Contributed to X" must not become "Developed X"; "Automated X" must not
    # become "Improved automated X" (claims a before/after that isn't stated).
    modest = _MODEST.search(old)
    if modest and not re.search(rf"\b{modest.group(1)[:6]}", new, re.I):
        problems.append(f'it dropped "{modest.group(0)}", overstating the contribution')
    upgrade = _UPGRADE.search(new)
    if upgrade and not _UPGRADE.search(old):
        problems.append(f'it claimed an improvement ("{upgrade.group(0)}") the original does not state')
    # A CV bullet opens with what was done: "UAV Prepared ..." (keyword glued on) and
    # "Simulation and ANSYS ... reduced ..." (noun first) were produced by Qwen3.
    first = (new.split() or [""])[0].strip(",.;:").lower()
    if first and not (first in _VERBS or first.endswith(("ed", "ing")) or first in _IRREGULAR):
        problems.append(f'it does not start with a verb ("{first}")')
    # A word the edit repeats more often than the original: "Wrote Python code,
    # debugging C++/Python code" and "Developed embedded software for avionics and
    # embedded hardware" read as broken English on a CV.
    count = lambda s: Counter(w.lower() for w in re.findall(r"[A-Za-z][A-Za-z0-9+#-]{2,}", s)
                              if w.lower() not in _STOP and w.lower() not in ("and", "the", "for", "with"))
    before, after = count(old), count(new)
    repeated = sorted(w for w, n in after.items() if n > 1 and n > before.get(w, 0))
    if repeated:
        problems.append(f"it repeats {', '.join(repeated)}")
    # CV buzzwords the original did not use ("Enhanced ...", "leveraging ...")
    added = sorted({m.group(0).lower() for m in AI_WORDS.finditer(new)}
                   - {m.group(0).lower() for m in AI_WORDS.finditer(old)})
    if added:
        problems.append(f"it added the buzzword(s) {', '.join(added)}")
    # "Embedded software developer: Developed ..." - a label glued to the front.
    if re.match(r"^[^.:;]{2,40}:\s", new) and not re.match(r"^[^.:;]{2,40}:\s", old):
        problems.append("it put a label before the bullet")
    # At most one new idea: content stems in the edit that the original lacks.
    extra = new_s - old_s - _stems(" ".join(keep))
    if len(extra) > 1:
        problems.append("it added content that is not in the original")
    added = sorted(t for t in foreign
                   if re.search(rf"(?<![\w-]){re.escape(t)}(?![\w-])", new, re.I)
                   and not re.search(rf"(?<![\w-]){re.escape(t)}(?![\w-])", old, re.I)
                   and not any(t.lower() in ad.lower() for _o, ad in pairs))
    if added:
        problems.append(f"it added job-ad terms the candidate lacks: {', '.join(added)}")
    if len(new.split()) > 40:
        problems.append(f"it is too long ({len(new.split())} words)")
    if len(new.split()) >= 12 and text_language(new) != lang:
        problems.append("it is in the wrong language")
    return problems


# ----------------------------------------------------------- letter checks

def letter_problems(text: str) -> list[str]:
    paras = [p for p in re.split(r"\n\s*\n", (text or "").strip()) if p.strip()]
    words = len((text or "").split())
    out = []
    # 150, not 200: after unsupported sentences are deleted a letter may be short,
    # and a short true letter is better than a padded one.
    if words < 150 or len(paras) < 3:
        out.append(f"cover letter has {len(paras)} paragraph(s) and {words} words "
                   "(needs 3-4 paragraphs, 150-350 words)")
    elif words > 400:
        out.append(f"cover letter has {words} words (keep under 350)")
    m = _CLAIM.search(text or "")
    if m:
        out.append(f'cover letter claims a connection with the employer ("{m.group(0)}")')
    return out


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


def recruiter_problems(text: str) -> list[str]:
    sentences = [s for s in re.split(r"(?<=[.!?])\s+", (text or "").strip()) if s.strip()]
    out = []
    if len(sentences) != 3:
        out.append(f"recruiter message has {len(sentences)} sentence(s) (needs exactly 3)")
    elif not sentences[2].rstrip().endswith("?"):
        out.append("recruiter message does not end with a question")
    if re.match(r"\s*(dear|hello|hi|sehr geehrte)\b", text or "", re.I):
        out.append("recruiter message starts with a greeting")
    m = _CLAIM.search(text or "")
    if m:
        out.append(f'recruiter message claims a connection with the employer ("{m.group(0)}")')
    if sentences and not re.search(r"\b(i|i'm|i am|my)\b", sentences[0], re.I):
        out.append("recruiter message intro is not in the first person")
    if sentences and _WRONG_ASK.search(sentences[-1]):
        out.append("recruiter message asks the recipient a question meant for the candidate")
    return out


# The recipient is asked about THEIR preferences or plans to apply: the model copied
# the ad's "please indicate whether you would prefer MI or ARR" as its question.
_WRONG_ASK = re.compile(r"\b(would you (prefer|like to (start|join|apply))|do you (prefer|want to "
                        r"(start|join|apply))|are you (interested in|planning to|considering) "
                        r"(starting|joining|applying|the position)|which (group|position|team) "
                        r"would you)\b", re.I)
_SAFE_QUESTION = {"en": "Could you tell me more about the research topics planned for this position?",
                  "de": "Könnten Sie mir mehr über die geplanten Themen dieser Stelle erzählen?"}


# Real last words of one or two letters ("... work on?", "... involve me in it?").
_SHORT_WORDS = set("it us me in on at do be up to of so go we he no by as is am an or if my "
                   "zu an ab um er es da wo ob so du im am".split())


def _mend_cut_word(question: str, job_text: str) -> str:
    """Complete a last word the writer broke off: "... the research group Navigation
    Mobile Ro?" -> "... Mobile Robots?" (Fraunhofer, 2026-12-16). The ad must have the
    same word before it. A broken word of one or two letters that the ad cannot
    complete gets the neutral question instead."""
    m = re.search(r"([^\W\d_]+)\s+([^\W\d_]{1,4})\?$", question)
    if not m or re.search(rf"\b{re.escape(m.group(2))}\b", job_text):
        return question
    before, cut = m.groups()
    whole = re.search(rf"\b{re.escape(before)}\s+({re.escape(cut)}[^\W\d_]{{2,}})", job_text)
    if whole and cut.lower() not in _SHORT_WORDS:
        return question[:m.start(2)] + whole.group(1) + "?"
    if len(cut) <= 2 and not cut.isupper() and cut.lower() not in _SHORT_WORDS:
        return _SAFE_QUESTION[text_language(question)]
    return question


def fix_recruiter_question(text: str, job_text: str = "") -> str:
    """Replace a question aimed the wrong way with a neutral one about the role, and
    mend a broken-off last word or a noun copied from the job title where a verb
    belongs. `job_text`: the ad, needed to complete the broken-off word."""
    parts = [x for x in re.split(r"(?<=[.!?])\s+", (text or "").strip()) if x.strip()]
    if parts and job_text:
        mended = _mend_cut_word(parts[-1], job_text)
        if mended != parts[-1]:
            parts[-1] = mended
            text = " ".join(parts)
    if parts and _WRONG_ASK.search(parts[-1]):
        parts[-1] = _SAFE_QUESTION[text_language(text)]
        return " ".join(parts)
    if parts:
        fixed = _APPROACH_NOUN.sub(_as_gerund, parts[-1])
        if fixed != parts[-1]:
            parts[-1] = fixed
            return " ".join(parts)
    return text


# "How does the team approach Integration LiDAR data ...?" - the title's "Integration"
# copied where a verb belongs (DLR LiDAR, 2026-10-11, twice). Only after "approach",
# where "-ing" is always right ("integration of" stays: that is a correct noun).
_APPROACH_NOUN = re.compile(r"\b(approach(?:es)?)\s+(?:the\s+)?([A-Z]?[a-z]+?)(ation|ction)\s+"
                            r"(?!of\b|for\b|with\b|and\b|in\b|on\b|to\b|at\b|by\b)(?=[A-Za-z])")


def _as_gerund(m) -> str:
    stem = m.group(2).lower()
    return f"{m.group(1)} {stem}{'ating' if m.group(3) == 'ation' else 'cting'} "


_LEARNING = re.compile(r"\b(learn\w*|eager|keen|looking forward|interested in|curious|"
                       r"new to|to gain|to deepen|to build (up|on)|would like to|excited to|"
                       r"lernen|einarbeiten|kennenlernen)\b", re.I)


# First-person phrases that present what follows as the candidate's own.
_OWN = re.compile(
    r"\b(my (experience|expertise|background|skills?|knowledge|work|proficiency|projects?|"
    r"coursework|studies|research)|i (have|'ve|had|built|developed|worked|used|implemented|"
    r"designed|gained|applied|integrated|created|programmed|tested)|i am (experienced|"
    r"proficient|skilled|familiar)|experience (with|in)|proficient (in|with)|skilled in|"
    r"expertise in|familiar with|hands-on|knowledge of)\b", re.I)
_CLAIM_WINDOW = 10      # words after the phrase that count as "claimed"
_JOB_LINK = re.compile(r"\b(which|that|align\w*|relevant|relates?|match\w*|fits?|suits?|"
                       r"for (this|the|your)|to (this|the|your)|in (this|the|your)|"
                       r"of (this|the|your)|such as the)\b", re.I)


def gap_claims(text: str, forbidden) -> list:
    """Human-readable version of claimed_gaps()."""
    return [f"claims a skill that is not in your profile ({why}): \"{sent[:90]}\""
            for sent, why in claimed_gaps(text, forbidden)]


def claimed_gaps(text: str, forbidden) -> list:
    """Sentences that present an unproven skill as the candidate's own.

    A forbidden term counts as claimed when it follows a first-person phrase
    ("My experience with ROS, LiDAR ...", "I have used PVD ...") within a few
    words. Describing the job ("aligns with developing a robust mapping
    framework"), wanting to learn it, and questions are fine.
    """
    out = []
    for sentence in re.split(r"(?<=[.!?])\s+", text or ""):
        if _LEARNING.search(sentence) or sentence.rstrip().endswith("?"):
            continue
        hits = set()
        for m in _OWN.finditer(sentence):
            window = " ".join(sentence[m.end():].split()[:_CLAIM_WINDOW])
            # "..., which aligns with developing a mapping framework" describes the
            # job, not the candidate: the claim ends where the link to the job starts.
            window = _JOB_LINK.split(window, maxsplit=1)[0]
            hits |= {t for t in forbidden
                     if re.search(rf"(?<![\w-]){re.escape(t)}(?![\w-])", window, re.I)}
        if hits:
            out.append((sentence.strip(), ", ".join(sorted(hits))))
    return out


# ------------------------------------------------------------ attribution check

_LEGAL_FORMS = set("gmbh ag se kg ug inc ltd llc plc bv nv sa sas srl spa ab oy as co corp".split())
_ORG_NOISE = set("""robotics engineers engineer engineering gmbh club team study case institute
university national technische hochschule sciences technologies technology school college lab""".split())
# Words too common across jobs to prove which organisation a sentence is about.
_COMMON_WORK = set("""software hardware systems system design development documentation
performance communication electrical engineer engineering different across country national positions
heavy ground create future teams domains problem processes technologies interface
interfaces variables maintaining identify""".split())


def _signature(text: str) -> set:
    """Distinctive nouns of a piece of work: 6+ letters, not verbs or common words."""
    return {w.lower() for w in _WORD.findall(text) if len(w) >= 6} \
        - _STOP - _VERBS - _COMMON_WORK - {w for w in _WORD.findall(text.lower())
                                           if w.endswith(("ed", "ing"))}


def _org_tokens(org: str) -> set:
    toks = {w.lower() for w in _WORD.findall(org)} - _STOP - _ORG_NOISE
    toks |= {a.lower() for a in re.findall(r"\b[A-Z]{3,}\b", org)}     # GIK, FAST, SOCO
    return toks


def _org_groups(profile: dict) -> list:
    """[(org tokens, words of that organisation's own work)] - one group per
    organisation (a job and a degree at the same school share a group)."""
    raw = []
    for e in profile.get("experience") or []:
        raw.append((e.get("employer", ""), " ".join([e.get("title", "")] + (e.get("bullets") or []))))
    for p in profile.get("projects") or []:
        raw.append((p.get("context", ""), " ".join([p.get("name", "")] + (p.get("bullets") or []))))
    for ed in profile.get("education") or []:
        # Research interests are this school's topics too: without them "digital
        # twins" at TH Deggendorf counted as FAST's work ("Digital Integrated
        # Circuits") and a true sentence was cut as misattributed (2026-10-03).
        raw.append((ed.get("institution", ""), " ".join((ed.get("coursework") or []) +
                                                       (ed.get("research_interests") or []) +
                                                       [ed.get("thesis", "")])))
    groups = []
    for org, work in raw:
        toks = _org_tokens(org)
        if not toks:
            continue
        # the organisation's own name counts as its work ("Robotics Lab" -> robotics)
        # legal forms are nobody's work: "GmbH" made "... at Robert Bosch GmbH" read
        # as SOCO Engineers GmbH's work (2026-10-04)
        words = _signature(work) | ({w.lower() for w in _WORD.findall(org)}
                                    - _COMMON_WORK - _STOP - _LEGAL_FORMS)
        for g in groups:
            if g[0] & toks:
                g[0].update(toks)
                g[1].update(words)
                break
        else:
            groups.append((set(toks), set(words)))
    # keep only the words that belong to exactly one organisation (compared against
    # the original sets, so the order of removal cannot matter)
    original = [set(w) for _t, w in groups]
    for i, (_t, words) in enumerate(groups):
        others = set().union(*(w for j, w in enumerate(original) if j != i))
        words.difference_update(others)
    return groups


def _degree_orgs(profile: dict, sentence: str) -> set:
    """Organisation tokens of the degrees a sentence names: "my B.Sc in Electrical
    Engineering" names GIK even without the school's name. Without this, "I completed
    a B.Sc ... Signal & Image Processing, and I currently pursue an M.Eng ... at
    Technische Hochschule Deggendorf" was cut for putting GIK's courses under THD
    (Ubica, 2026-10-03). "Master's" names every master's degree in the profile."""
    toks: set = set()
    for ed in profile.get("education") or []:
        m = re.match(r"\s*([BM])\.?\s?(Sc|Eng|A|Tech)\b", ed.get("degree", ""), re.I)
        if not m:
            continue
        level, kind = m.group(1).upper(), m.group(2)
        pats = [rf"\b{level}\.?\s?{re.escape(kind)}\b",
                # whole words only: "Masterarbeit" in a Bosch job title named both
                # master's schools and the opening sentence was cut (2026-10-04)
                r"\bbachelor(?:'?s)?\b" if level == "B" else r"\bmaster(?:'?s)?\b"]
        if any(re.search(p, sentence, re.I) for p in pats):
            toks |= _org_tokens(ed.get("institution", ""))
    return toks


_JOB_TITLE_CLAUSE = re.compile(
    r"\b(applying|apply|application|writing|interest(?:ed)?)\s+(for|about|in)\s+.*?"
    r"(?=\s+at\s+[A-Z]|\s+(?:role|position|opening|vacancy)\b|[.!?]?$)", re.I)


def _without_job_title(sentence: str) -> str:
    """"I am applying for the <job title> at Fraunhofer." -> "I am applying for at
    Fraunhofer." (a run-on sentence keeps everything after the employer)."""
    return _JOB_TITLE_CLAUSE.sub(r"\1 \2", sentence, count=1)


def misattributions(text: str, profile: dict) -> list:
    """Sentences that name one organisation but describe another's work, e.g.
    'At TH Deggendorf I built a UAV for traffic observation' (that project was
    at Pakistan Ordnance Factories)."""
    groups = _org_groups(profile)
    out = []
    for sentence in re.split(r"(?<=[.!?])\s+", text or ""):
        # The job title is the employer's words, not a claim: "applying for the
        # Master Thesis - Reinforcement Learning for wheeled, bipedal robots at
        # Fraunhofer" was cut as the robotics club's work (Fraunhofer, Magazino
        # 2026-10-04).
        own = _without_job_title(sentence)
        words = {w.lower() for w in _WORD.findall(own)}
        words |= {a.lower() for a in re.findall(r"\b[A-Z]{3,}\b", own)}
        words |= _degree_orgs(profile, own)
        named = [i for i, (toks, _w) in enumerate(groups) if toks & words]
        if not named:
            continue
        for j, (toks, own) in enumerate(groups):
            if j in named:
                continue
            borrowed = sorted(words & own)
            if borrowed:
                out.append((sentence.strip(), f"describes work from {' '.join(sorted(toks))} "
                                              f"({', '.join(borrowed[:3])}) under another organisation"))
                break
    return out


# "coursework in X", or "my master's program gave me a foundation in X"
# Present tense too: "My current program at Technische Hochschule Deggendorf covers
# autonomous systems, computer vision, and digital twins" passed (DLR and ZEISS,
# 2026-10-03) - the last two are research interests.
_TAUGHT = re.compile(r"\b(coursework|courses?|modules?|lectures?)\b|\b(program(me)?|studies|degree|"
                     r"m\.?\s?eng|m\.?\s?sc|b\.?\s?sc|master'?s|bachelor'?s)\b"
                     r".{0,60}\b(foundation|taught|teaches|covered|covers|covering|trained|"
                     r"training|provided|includes?|included|spans?)\b", re.I)


def _names_interest(interest: str, sentence: str) -> bool:
    """The sentence names the interest, also in part: "Motion Planning" names
    "Motion and Trajectory Planning" (the exact-name match let "my coursework in
    Autonomous Systems and Motion Planning" through)."""
    words = [w for w in re.findall(r"[A-Za-z0-9+-]+", interest)
             if len(w) >= 3 and w.lower() != "and"]
    # plural too: "coursework covers autonomous systems and digital twins" passed for
    # the interest "Digital Twin" (NVIDIA, 2026-10-04)
    said = [w for w in words if re.search(rf"\b{re.escape(w)}(?:s|es)?\b", sentence, re.I)]
    return len(said) >= min(2, len(words))


def coursework_mixups(text: str, profile: dict) -> list:
    """Sentences that call a research interest 'coursework' (e.g. "my coursework
    in SLAM" when SLAM is only listed as a research interest)."""
    only_interest = set()
    for ed in profile.get("education") or []:
        courses = " ".join(ed.get("coursework") or []).lower()
        only_interest |= {r for r in ed.get("research_interests") or [] if r.lower() not in courses}
    out = []
    for sentence in re.split(r"(?<=[.!?])\s+", text or ""):
        taught = _TAUGHT.search(sentence)
        if not taught or re.search(r"\binterests?\b", sentence, re.I):
            continue
        hits = [r for r in only_interest if _names_interest(r, sentence)]
        if hits:
            out.append((sentence.strip(), f"lists {', '.join(hits)} as coursework; "
                                          "in your profile it is a research interest"))
    return out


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
_IMPACT = re.compile(r"\b(enhanc|improv|increas|boost|optimi[sz]|streamlin|strengthen)\w*\s+"
                     r"((?:the |its |their |our |my |your |a |an |this |system |overall )*)"
                     r"([a-z][\w-]+)", re.I)
# "... equipped me with the skills to develop X", "... needed for X", "a key part of
# your team": what follows describes the JOB, not the candidate's past work.
_TO_JOB = re.compile(r"\b((skills?|abilit(y|ies)|prepared|equipped( me)?|ready|allows?( me)?) "
                     # "needed for X" links to the job; "which required understanding
                     # of mechanical-electrical integration" is a claim and stays checked
                     r"(to|for)|(needed|required) (for|by|in)\b|essential|key|central to|yours|"
                     r"(strong|good) (fit|candidate)|this (role|position))\b", re.I)
# "This project involved developing navigation algorithms" describes the
# candidate's own work without "I" or "my" and slipped past every check.
_OWN_WIDE = re.compile(_OWN.pattern[:-3] + r"|exposure to|equipped me with|insight into|"
                       r"(this|that|the) (project|role|work|position|internship|job) "
                       r"(involved|included|required|consisted of|focused on)|"
                       # "This involved working with Linux environments" (no noun)
                       r"(this|that|it|these|which) (also )?(involved|included|required|meant))\b",
                       re.I)


def _profile_stems(profile: dict) -> set:
    return {_stem6(w) for w in _WORD.findall(json.dumps(profile, ensure_ascii=False))}


def _stem6(word: str) -> str:
    """First 6 letters of the singular: 'models' and 'model' must match
    (a true sentence about 'CAD models' was deleted because the profile says 'model')."""
    w = word.lower()
    if len(w) > 4 and w.endswith("s") and not w.endswith("ss"):
        w = w[:-1]
    return w[:6]


_AREA_CLAIM = re.compile(
    r"^\s*(?P<topic>[^.,;]{3,80}?)\s+(?:is|are|was|were)\s+(?:also\s+)?(?:another|an?|one)?\s*"
    r"(?:\w+\s+){0,2}(?:area|field|topic|domain|skill|discipline)s?\s+(?:where|in which)\s+I\b",
    re.I)


def _known_form(word: str, stems: set) -> bool:
    """The word, or its base form, is in the profile: "creating" for "create",
    "studied" for "study" ("adds creating" cut a true robot-platform sentence,
    ZEISS 2026-10-03; _stem6 keeps 6 letters, so "creati" never met "create")."""
    w = word.lower()
    forms = {w}
    for suffix, repl in (("ing", ""), ("ing", "e"), ("ied", "y"), ("ed", ""), ("ed", "e"),
                         ("ies", "y")):
        if w.endswith(suffix) and len(w) - len(suffix) >= 3:
            forms.add(w[:-len(suffix)] + repl)
    return any(_stem6(f) in stems for f in forms)


def invented_details(text: str, profile: dict, allowed: str = "") -> list:
    """(sentence, why) for sentences that attach something to the candidate's own
    work that the profile never mentions: 'exposure to ... real-time data
    processing', 'test cases that enhanced system reliability'."""
    # `allowed`: the employer and role being applied to - "Ubica Robotics' scan robot
    # features" was cut as "adds ubica" (2026-10-03).
    stems = _profile_stems(profile) | {_stem6(w) for w in _WORD.findall(allowed or "")}
    out = []
    for original in re.split(r"(?<=[.!?])\s+", text or ""):
        sentence = _aliases(original)
        if _LEARNING.search(sentence) or sentence.rstrip().endswith("?"):
            continue
        unknown = set()
        for m in _OWN_WIDE.finditer(sentence):
            # "I do not have experience with intralogistics" denies, it does not claim.
            if _DENIAL.search(" ".join(sentence[:m.start()].split()[-4:])):
                continue
            window = _JOB_LINK.split(" ".join(sentence[m.end():].split()[:_CLAIM_WINDOW]), 1)[0]
            window = _TO_JOB.split(window, maxsplit=1)[0]
            window = _SELF_ASSESS.split(window, maxsplit=1)[0]
            unknown |= {w.lower() for w in _WORD.findall(window)
                        if len(w) >= 5 and not _known_form(w, stems)
                        and w.lower() not in _STOP and w.lower() not in _VERBS
                        and w.lower() not in _PLAIN and w.lower() not in _SOFT
                        and not w.lower().endswith("ly")}
        # The claim before the "I": "Physics simulation is another critical area where
        # I have gained hands-on experience" (NVIDIA, 2026-10-03) - the claim window
        # after "experience" was empty, so nothing was checked.
        area = _AREA_CLAIM.search(sentence)
        if area:
            unknown |= {w.lower() for w in _WORD.findall(area.group("topic"))
                        if len(w) >= 5 and not _known_form(w, stems)
                        and w.lower() not in _STOP and w.lower() not in _VERBS
                        and w.lower() not in _PLAIN and w.lower() not in _SOFT
                        and not w.lower().endswith("ly")}
        for m in _IMPACT.finditer(sentence):
            obj = m.group(3).lower()
            if _stem6(obj) not in stems and obj not in _PLAIN and obj not in _SOFT:
                unknown.add(f"{m.group(1)}… {obj}")
        if unknown:
            # the original sentence: the caller finds it in the letter by exact text
            out.append((original.strip(), "adds " + ", ".join(sorted(unknown))
                        + " - not in your profile"))
    return out


# ", demonstrating my ability to translate theory into practice" judges the fact
# before it; only the fact is checked (the judgement deleted a true manipulator sentence).
_SELF_ASSESS = re.compile(r",?\s*\b(demonstrat\w*|showing|showcasing|highlighting|reflecting|"
                          r"proving|underscoring|illustrating|which (shows|demonstrates|highlights|"
                          r"reflects|proves))\b", re.I)
_FILLER = set("""into onto from with that this than then them they were been their your
have has had like along well also such both many much more most very
strong solid good great deep extensive broad wide ability able""".split())
# Stronger than _JOB_LINK: a bare "that" often continues the candidate's own claim
# ("systems that require real-time data processing"), so it must not end it here.
_JOB_LINK_STRONG = re.compile(
    r"\b(which (is|are|was|align\w*|make\w*|relate\w*|mirror\w*)|align\w*|relevant|essential|"
    r"critical|key to|directly applicable|applicable to|mirrors?|for (this|the|your) "
    r"(role|position|project|team|thesis|job)|to (this|the|your) (role|position|project|team))\b", re.I)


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


def ungrounded_claims(text: str, fact_lines: list, min_cover: float = 0.6) -> list:
    """(sentence, why) for first-person experience claims that no one or two
    profile lines back up. Real words can be strung into false statements
    ('my work on SLAM and motion planning projects' when SLAM is only a research
    interest), which word-level checks miss; this needs most of the claim's
    specific words to come from actual profile lines."""
    lines = [_content_stems(l) for l in fact_lines]
    out = []
    for sentence in re.split(r"(?<=[.!?])\s+", text or ""):
        m = _OWN_WIDE.search(sentence)
        if not m or _LEARNING.search(sentence) or sentence.rstrip().endswith("?"):
            continue
        claim = _JOB_LINK_STRONG.split(sentence[m.start():], maxsplit=1)[0]
        claim = _TO_JOB.split(claim, maxsplit=1)[0]
        claim = _SELF_ASSESS.split(claim, maxsplit=1)[0]
        stems = _content_stems(claim)
        if len(stems) < 3:
            continue
        best = 0.0
        for i, a in enumerate(lines):
            for b in lines[i:]:
                best = max(best, len(stems & (a | b)) / len(stems))
        if best < min_cover:
            missing = sorted(stems - set().union(*lines)) if lines else sorted(stems)
            out.append((sentence.strip(), "no profile line backs this claim"
                                          + (f" ({', '.join(missing[:4])})" if missing else "")))
    return out


_DENIAL = re.compile(r"\b(do not|don't|does not|doesn't|have not|haven't|lack\w*|no (prior |direct )?"
                     r"(experience|knowledge|background)|not (yet |currently )?(have|familiar|experienced)|"
                     r"without (any )?(experience|knowledge))\b", re.I)


_CLAUSE_END = re.compile(r",\s*(?=(i|but|however|so|yet|which|while|although)\b)|"
                         r"\b(but|however|although|though|whereas)\b|[;:]", re.I)


def false_denials(text: str, profile: dict) -> list:
    """(sentence, why) for sentences that deny a skill the profile HAS, e.g.
    'I do not currently have programming knowledge' for a Python/C++ candidate."""
    scorer = FitScorer(profile)
    categories = [c.lower() for c in (profile.get("skills") or {})]
    out = []
    for sentence in re.split(r"(?<=[.!?])\s+", text or ""):
        m = _DENIAL.search(sentence)
        if not m:
            continue
        # Only the denied clause: in "While I do not have intralogistics experience,
        # I am keen to learn how autonomous systems ..." the second clause was read
        # as denying autonomous systems.
        tail = _CLAUSE_END.split(sentence[m.end():], maxsplit=1)[0]
        denied =[k for k, pats, _w in scorer.terms if any(p.search(tail) for p in pats)]
        denied += [c for c in categories
                   if any(re.search(rf"\b{re.escape(w[:6])}", tail, re.I)
                          for w in _WORD.findall(c) if len(w) >= 6)]
        if denied:
            out.append((sentence.strip(), f"denies {', '.join(sorted(set(denied))[:3])}, "
                                          "which IS in your profile"))
    return out


# ------------------------------------------------ interest / detail / inflation

# Wanting to learn something is not a claim. Narrower than _LEARNING, whose bare
# "learn\w*" also exempted "perception and learning for HRI" sentences.
_WANTS = re.compile(r"\b(eager|keen|looking forward|would like to|excited to|hope to|want to|"
                    r"to (learn|gain|deepen|explore)|interested in (learning|gaining|exploring))\b", re.I)

_EXPERTISE = re.compile(r"\b(expertise|expert|experience[ds]?|proficien\w*|skilled|background|"
                        r"track record|hands-on|strong (foundation|knowledge)|worked (on|with)|"
                        r"my work (on|in|with)|i (have|'ve) (built|developed|worked|used|applied)|"
                        # "where I focus on autonomous systems and trajectory planning"
                        r"focus(es|ed|ing)? on|speciali[sz]\w* in|concentrat\w* on|"
                        # "where I work on topics like SLAM" (present tense)
                        r"i (work|am working|currently work) on)\b",
                        re.I)


def _claim_part(sentence: str) -> str:
    """The sentence without its wanting-to-learn clauses: in "While I am keen to
    learn more about pHRI, I believe my current expertise in perception ..."
    only the second clause is a claim (the whole sentence used to be exempt)."""
    return ", ".join(c for c in re.split(r",\s*", sentence) if not _WANTS.search(c))


_UNFINISHED = re.compile(r"\b(unfinished|incomplete|not completed?|did not (complete|finish)|"
                         r"didn't (complete|finish)|discontinued|partial(ly)?|left)\b", re.I)


# The letter is the candidate speaking. A 3B draft copied the job ad into it:
# "As a Working Student ..., you will support our predevelopment team", "You are
# studying mechanical engineering ...".
_READER = re.compile(r"^\s*you\b|\byou(?:'re|'ll)?\s+(?:will|are|have|had|work|bring|ask|enjoy|"
                     r"can|should|must|take|need|gain|get|join|support|study|studying)\b|"
                     r"\b(?:our|we|us)\b", re.I)
_READER_OK = re.compile(r"\b(thank you|your (team|company|group|lab|work|projects?|"
                        r"organisation|organization))\b", re.I)


# The model talking about its instructions: "The three requirements that I think are
# most relevant to me are ..." (Llama 3.2 3B echoed the prompt's structure).
_PROMPT_ECHO = re.compile(r"\b(the|these|those)\s+(\w+\s+)?requirements?\s+(that|which)\s+i\b|"
                          r"\bmost relevant to me\b|\bnumbered requirements?\b|\bproof line\b|"
                          r"\b(listed only|work done)\b", re.I)


def reader_or_ad_copy(text: str, ad: str) -> list:
    """(sentence, why) for sentences that address the reader, speak as the company,
    or repeat a sentence of the job ad instead of saying something about the
    candidate."""
    ad_sents = [_content_stems(s) for s in re.split(r"(?<=[.!?:])\s+|\n+", ad or "")]
    ad_sents = [s for s in ad_sents if len(s) >= 4]
    out = []
    for sentence in re.split(r"(?<=[.!?])\s+", text or ""):
        if not sentence.strip() or sentence.rstrip().endswith("?"):
            continue
        if _READER.search(_READER_OK.sub("", sentence)):
            out.append((sentence.strip(), "addresses the reader or speaks as the company "
                                          "(copied from the job ad)"))
            continue
        if _PROMPT_ECHO.search(sentence):
            out.append((sentence.strip(), "talks about the instructions or the requirement "
                                          "list instead of the candidate"))
            continue
        own = _content_stems(sentence)
        first_person = re.search(r"\b(i|my|me)\b", sentence, re.I)
        if len(own) >= 4 and not first_person and any(len(own & a) >= 0.7 * len(own)
                                                       for a in ad_sents):
            out.append((sentence.strip(), "repeats the job ad instead of saying something "
                                          "about you"))
    return out


_LEARN_OBJ = re.compile(r"\b(?:keen|eager|excited|looking forward|want|hope|like)\s+to\s+"
                        # not "deepen": that says the knowledge is already there
                        r"(?:learn|explore|gain experience (?:in|with)|study|pick up)"
                        r"(?:\s+more)?(?:\s+about)?\s+([^.;:?!]+)", re.I)


def learning_known(text: str, profile: dict) -> list:
    """(sentence, why) for "keen to learn X" when X is already in the profile: a
    letter said "I am keen to learn ROS2" one sentence before the ROS2 package
    the candidate built. Only technical terms count (skill vocabulary, tool names,
    acronyms), so "keen to learn about your team" is fine."""
    blob = _profile_blob(profile)
    scorer = FitScorer(profile)
    out = []
    for sentence in re.split(r"(?<=[.!?])\s+", text or ""):
        m = _LEARN_OBJ.search(sentence)
        if not m:
            continue
        # only the thing to learn: in "learn about sensor fusion in autonomous systems"
        # it is sensor fusion - "autonomous systems" is context, not the object
        obj = re.split(r",\s*(?:which|as|because|while|and I)\b|\s+(?:at|in|with) your\b|"
                       r"\s+(?:in|within|for|as part of|through|during)\s+", m.group(1), maxsplit=1)[0]
        known = {key for key, pats, _w in scorer.terms
                 if any(p.search(obj) for p in pats) and any(p.search(blob) for p in pats)}
        known |= {w for w in re.findall(r"\b[A-Za-z]*[A-Z][A-Za-z]*\d*[A-Z0-9][A-Za-z0-9]*\b", obj)
                  if len(w) >= 3 and w.lower() in blob}
        # one entry per term, keeping the capitalised spelling ("ROS2", not "ros2")
        known = sorted({k.lower(): k for k in sorted(known, reverse=True)}.values(), key=str.lower)
        if known:
            out.append((sentence.strip(), f"says you want to learn {', '.join(known)}, "
                                          "which your profile already shows"))
    return out


def unfinished_degrees(text: str, profile: dict) -> list:
    """(sentence, why) for a sentence naming a degree the profile marks unfinished
    without saying so: "My education includes an M.Sc in Integrated Chip Design"
    reads as a completed degree."""
    degrees = []
    for e in profile.get("education") or []:
        label = f"{e.get('degree', '')} {e.get('status', '')}"
        if _UNFINISHED.search(label):
            # "M.Sc Integrated Chip Design (unfinished)" -> "Integrated Chip Design"
            field = re.sub(r"\(.*?\)", "", e.get("degree", ""))
            field = re.sub(r"^\s*(b|m)\.?\s?(sc|eng|a|s)\.?\s*(in\s+)?|^\s*(bachelor|master)'?s?\s*(of|in)?\s*",
                           "", field, flags=re.I).strip()
            if field:
                degrees.append((e.get("degree", ""), field, e.get("coursework") or []))
    out = []
    for sentence in re.split(r"(?<=[.!?])\s+", text or ""):
        if _UNFINISHED.search(sentence):
            continue
        for degree, field, courses in degrees:
            if re.search(re.escape(field), sentence, re.I):
                out.append((sentence.strip(), f"names the {field} degree without saying it is "
                                              "unfinished"))
                break
            # "My coursework included Analog and Discrete Electronics, Digital
            # Integrated Circuits ..." - that degree's courses, degree unnamed
            named = [c for c in courses if re.search(re.escape(c), sentence, re.I)]
            if len(named) >= 2:
                out.append((sentence.strip(), f"lists courses from the unfinished {field} "
                                              "degree without saying it is unfinished"))
                break
    return out


def interest_claims(text: str, profile: dict) -> list:
    """(sentence, why) for sentences that present a research interest as expertise
    or experience: 'bridges my expertise in computer vision and motion planning'
    when both are only listed as research interests. An interest counts as backed
    only when the same words appear in a bullet, project, skill or course."""
    backed = json.dumps({k: v for k, v in profile.items() if k != "education"},
                        ensure_ascii=False).lower()
    backed += " " + " ".join(" ".join(e.get("coursework") or []) + " " + e.get("thesis", "")
                             for e in profile.get("education") or []).lower()
    interests = []
    for e in profile.get("education") or []:
        for r in e.get("research_interests") or []:
            # "Motion and Trajectory Planning" is also written "motion planning"
            forms = {r.lower()} | ({f"{r.split()[0]} {r.split()[-1]}".lower()}
                                   if len(r.split()) > 2 else set())
            if not any(f in backed for f in forms):
                interests.append((r, forms))
    out = []
    for sentence in re.split(r"(?<=[.!?])\s+", text or ""):
        part = _claim_part(sentence)
        if re.search(r"\binterest", part, re.I) or sentence.rstrip().endswith("?"):
            continue
        # The interest before the claim word: "I can demonstrate strong motion planning
        # skills through my work ..." (ZEISS, 2026-10-04); _EXPERTISE reads only
        # what follows "expertise in", "experience with".
        before = [r for r, forms in interests
                  if any(re.search(rf"\b{re.escape(f)}s?\s+(skills?|knowledge|abilit\w*|competenc\w*|"
                                   rf"expertise|experience|capabilit\w*)\b", part, re.I)
                         for f in forms)]
        if before:
            out.append((sentence.strip(), f"presents {', '.join(before)} as a skill; in your "
                                          "profile it is only a research interest"))
            continue
        m = _EXPERTISE.search(part)
        if not m:
            continue
        claim = part[m.start():]
        # also named in part: "trajectory planning" for "Motion and Trajectory Planning"
        hits = [r for r, forms in interests if any(re.search(rf"\b{re.escape(f)}\b", claim, re.I)
                                                    for f in forms) or _names_interest(r, claim)]
        if hits:
            out.append((sentence.strip(), f"presents {', '.join(hits)} as {m.group(1).lower()}; "
                                          "in your profile it is only a research interest"))
    return out


def _work_units(profile: dict) -> list:
    """[(label, text)] - each job, project and thesis as one piece of work."""
    units = [(f"{e.get('title')} @ {e.get('employer')}",
              " ".join([e.get("title", ""), e.get("employer", "")] + (e.get("bullets") or [])))
             for e in profile.get("experience") or []]
    units += [(f"project '{p.get('name')}'", " ".join([p.get("name", "")] + (p.get("bullets") or [])))
              for p in profile.get("projects") or []]
    units += [(f"thesis '{e['thesis']}'", e["thesis"]) for e in profile.get("education") or []
              if e.get("thesis")]
    return units


# "This project required ...", ", which involved ...": what follows is presented as
# part of what came before.
_PART_OF_NEXT = re.compile(r"^\s*(this|that|the|these|those) (project|work|role|position|"
                           r"manipulator|platform|system|task|experience)s? [^.]*?\b(required|"
                           r"involved|included|meant|needed|consisted of|combined)\b", re.I)
_PART_OF_INLINE = re.compile(r",?\s*\b(which|where it|that) (also )?(required|involved|included|"
                             r"meant|needed|consisted of)\b", re.I)


def merged_claims(text: str, profile: dict) -> list:
    """(sentence, why) for a sentence presenting one bullet as part of another:
    "I built a 4-DOF manipulator ... This project required coordination across
    different domains to create a robot platform" - the robot platform is a
    separate bullet, not part of the manipulator project."""
    bullets = [(e.get("title", ""), b) for e in profile.get("experience") or []
               for b in e.get("bullets") or []]
    bullets += [(p.get("name", ""), b) for p in profile.get("projects") or []
                for b in p.get("bullets") or []]
    stems = [_content_stems(b) for _l, b in bullets]

    def match(part: str):
        own = _content_stems(part)
        scored = [(len(own & s) / len(s), i) for i, s in enumerate(stems) if s]
        cov, i = max(scored, default=(0, -1))
        return i if cov >= 0.5 else None

    out, previous = [], ""
    for sentence in re.split(r"(?<=[.!?])\s+", text or ""):
        m = _PART_OF_NEXT.search(sentence)
        if m:
            head, tail = previous, sentence[m.end():]
        else:
            m = _PART_OF_INLINE.search(sentence)
            head, tail = (sentence[:m.start()], sentence[m.end():]) if m else ("", "")
        a, b = (match(head), match(tail)) if m else (None, None)
        if a is not None and b is not None and a != b:
            out.append((sentence.strip(), f"presents \"{bullets[b][1][:60]}\" as part of "
                                          f"\"{bullets[a][1][:60]}\" - separate items in your profile"))
        previous = sentence
    return out


# _CLAUSES plus "and" before an irregular past tense: "I automated workflows in ANSYS
# and wrote C++/Python code" states two bullets as two facts.
def _fact_clauses() -> re.Pattern:
    # Built on first use: _CLAUSES is defined further down this module.
    global _FACT_CLAUSES_RX
    if _FACT_CLAUSES_RX is None:
        _FACT_CLAUSES_RX = re.compile(_CLAUSES.pattern + r"|,?\s+and\s+(?=(?:"
                                      + "|".join(sorted(_IRREGULAR)) + r")\b)", re.I)
    return _FACT_CLAUSES_RX


_FACT_CLAUSES_RX = None


def blended_bullets(text: str, profile: dict) -> list:
    """(sentence, why) for a clause that fuses two separate bullets into one claim:
    "I have written C++ and Python code for automation workflows" - the code was for
    the computation engine, the workflows were ANSYS (two SOCO bullets; NVIDIA,
    2026-10-03). mixed_details compares whole jobs and projects, and merged_claims
    needs a "this project required" link, so same-employer blends went through.

    A word counts for a bullet only when no other bullet has it and it is not a
    listed skill ("Python" is in the skills, so it proves nothing on its own).
    Two facts in two clauses ("..., and I also wrote ...") are fine."""
    # Same employer or project only: across employers, misattributions and
    # mixed_details already apply, and comparing every bullet with every other
    # flagged 47 of 200 sentences in today's letters, nearly all true.
    # Jobs only: a job's bullets are separate tasks, a project's bullets one piece of
    # work - "an autonomous UAV ..., which reduced delays by 30%" joins the UAV and
    # its own result, and was cut (NVIDIA, 2026-10-03).
    groups = [e.get("bullets") or [] for e in profile.get("experience") or []]
    # Single-word skills only: "VS Code" made "code" a skill and hid the code bullet.
    skills = {_stem6(v) for vs in (profile.get("skills") or {}).values() for v in vs
              if len(v.split()) == 1 and len(v) >= 4}

    def stems(t: str) -> set:
        # Verbs kept, unlike _content_stems: "Automated workflows" is the ANSYS bullet's
        # own word, and "automation workflows" must be matched to it.
        return {_stem6(w) for w in _WORD.findall(_aliases(t))
                if len(w) >= 4 and w.lower() not in _STOP and w.lower() not in _PLAIN
                and w.lower() not in _FILLER and w.lower() not in _SOFT
                and not w.lower().endswith("ly")}

    # Not _COMMON_WORK: it was made to tell employers apart and holds "documentation"
    # and "variables", which left the XML bullet with no words of its own (the
    # XML-documentation + ANSYS blend passed, Fraunhofer 2026-10-04).
    generic = {_stem6(w) for w in _PLAIN} | {
        _stem6(w) for w in """autonomous development developed testing tested validation
        design designed different across teams team robot robots robotics engineering
        create created creating performance software hardware built build building
        wrote write written writing used using worked working""".split()}
    units = []                      # (bullet, its words no sibling bullet has)
    for bullets in groups:
        sets = [stems(b) - skills - generic for b in bullets]
        for i, b in enumerate(bullets):
            others = set().union(*(o for j, o in enumerate(sets) if j != i))
            units.append((b, sets[i] - others))
    out = []
    for sentence in re.split(r"(?<=[.!?])\s+", text or ""):
        if _LEARNING.search(sentence) or sentence.rstrip().endswith("?"):
            continue
        # "while working with ANSYS ..." is the setting of the claim, not a second fact:
        # "I created XML documentation ... while working with ANSYS CAD design and
        # simulation" fused two SOCO bullets (Fraunhofer, 2026-10-04). "while I ..."
        # still separates.
        joined = re.sub(r",?\s+while\s+(?=[a-z]+ing\b)", " ", _aliases(sentence), flags=re.I)
        for clause in _fact_clauses().split(joined):
            own = stems(clause or "")
            hits = sorted(((len(own & u), b) for b, u in units if own & u), reverse=True)
            # one bullet clearly (2+ of its own words), and some of a sibling's
            if len(hits) >= 2 and hits[0][0] >= 2 and _siblings(groups, hits[0][1], hits[1][1]):
                out.append((sentence.strip(),
                            f"fuses two separate items into one claim: \"{hits[0][1][:55]}\" "
                            f"and \"{hits[1][1][:55]}\""))
                break
    return out


def _siblings(groups: list, a: str, b: str) -> bool:
    return any(a in g and b in g for g in groups)


def mixed_details(text: str, profile: dict) -> list:
    """(sentence, why) for sentences about one piece of work that borrow a skill
    from another: 'an autonomous UAV for traffic observation, where I integrated
    object detection and path planning' - path planning was the competition
    robots, not the UAV. Skills listed only under 'skills' (in no bullet) are free."""
    units = _work_units(profile)
    sigs = [_signature(t) for _l, t in units]
    unique = [s - set().union(*(o for j, o in enumerate(sigs) if j != i)) for i, s in enumerate(sigs)]
    terms = FitScorer(profile).terms
    out = []
    for sentence in re.split(r"(?<=[.!?])\s+", text or ""):
        # Clause by clause: "I coordinated ... a robot platform for path planning, and
        # I prepared ... documentation for UAV operations" states two separate facts;
        # read as one, path planning was "attached" to the UAV job.
        # A clause that alone fits no single piece of work ("I implemented path
        # planning for the UAV" - two UAV entries) is read with the sentence's work.
        # The job title is not a claim: "applying for the Werkstudent/in - Embedded-
        # Softwareentwicklung position ... at Technische Hochschule Deggendorf" was
        # cut for attaching "embedded" to the lab job (DLR, 2026-10-11).
        own = _without_job_title(sentence)
        whole, at = _borrowed(own, units, unique, terms)
        for clause in _CLAUSES.split(own):
            borrowed, a = _borrowed(clause, units, unique, terms)
            if a < 0 and at >= 0:
                borrowed, a = [b for b in whole if re.search(re.escape(b), clause, re.I)], at
            if borrowed:
                out.append((sentence.strip(), f"attaches {', '.join(borrowed)} to {units[a][0]}, "
                                              "but that comes from other work in your profile"))
                break
    return out


# Where one fact ends and the next begins: "and I", "while (I) ...", ", <verb>ing"
# ("..., contributing to UAV development"), "as well as", "and <verb>ed". A true
# sentence joining two bullets this way ("wrote C++/Python code ... while automating
# ANSYS CAD workflows") was deleted because it was read as one unmatched clause.
_CLAUSES = re.compile(r",?\s+and I\b|;\s*|,?\s+and also\b|,?\s+while\s+|,?\s+whilst\s+|"
                      r",\s+(?=[a-z]+ing\b)|,?\s+as well as\s+|,?\s+along with\s+|"
                      r",?\s+and\s+(?=[a-z]+ed\b)")


def _borrowed(clause: str, units: list, unique: list, terms: list) -> tuple:
    """(skills the clause borrows from other work, index of the work it is about)."""
    words = {w.lower() for w in _WORD.findall(clause)}
    hits = [len(words & u) for u in unique]
    best = max(hits, default=0)
    if best < 2 or hits.count(best) > 1:
        return [], -1                   # not clearly about one piece of work
    a = hits.index(best)
    others = [t for j, (_l, t) in enumerate(units) if j != a and hits[j] == 0]
    borrowed = []
    for key, pats, _w in terms:
        said = next((p for p in pats if p.search(clause)), None)
        if said and not any(p.search(units[a][1]) for p in pats) \
                and any(said.search(t) for t in others):
            borrowed.append(said.pattern.replace("(?<![a-z0-9])", "").replace("(?![a-z0-9])", "")
                            .replace("\\", ""))
    return borrowed, a


# "hands-on" etc. too: "My background includes hands-on work with C++ and Python" for
# "Wrote and debugged C++/Python code" passed every check (ZEISS, 2026-10-12)
_INFLATE_WIDE = re.compile(r"\b(led|headed|spearheaded|directed|supervised|oversaw|"
                           r"cross-functional|expertise|expert|extensive|mastered|"
                           r"hands-on|in-depth|proven|seasoned)(?![\w-])", re.I)


_PRESUPPOSED = re.compile(r"\b(?:deepen|further|expand|broaden|strengthen|grow|build on|"
                          r"build upon)\s+(?:my|existing|current|the)\s+(?:\w+\s+)?"
                          r"(expertise|mastery|proficiency)\b", re.I)


def count_inflation(text: str, profile: dict) -> list:
    """(sentence, why) for sentences that turn a counted-once result plural:
    "adding 1 new feature and test case" became "to add features and test cases".
    Only sentences clearly about that bullet (3+ of its content words) count."""
    out, singles = [], []
    for e in profile.get("experience") or []:
        for b in e.get("bullets") or []:
            for m in re.finditer(r"\b(?:1|one|a single)\s+(?:new\s+)?([a-z][a-z -]+?)(?=\s+(?:to|in|for|on)\b|[,.;])",
                                 b, re.I):
                nouns = [part.split()[-1] for part in re.split(r"\s+and\s+", m.group(1)) if part.split()]
                singles.append((b, m.group(0), nouns))
    for sentence in re.split(r"(?<=[.!?])\s+", text or ""):
        own = _content_stems(sentence)
        for bullet, said, nouns in singles:
            plural = [n for n in nouns if re.search(rf"\b{re.escape(n)}s\b", sentence, re.I)]
            if plural and len(own & _content_stems(bullet)) >= 3:
                out.append((sentence.strip(), f'makes "{said}" plural ({", ".join(n + "s" for n in plural)})'))
                break
    return out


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


# "There, I was with teams across different domains to create a robot platform": the
# action ("coordinated") was lost and only "was with" is left. Neither the fact-check
# (it is true) nor the 4B judge asked about grammar caught it (Fraunhofer IPA,
# 2026-12-09).
_VERBLESS = re.compile(r"\b(?:I|we)\s+(?:was|were|am|are|have been|had been)\s+"
                       r"(?:with|among|alongside|amid|together with)\b", re.I)


def verbless_actions(text: str) -> list:
    """(sentence, why) for sentences whose action verb went missing ("I was with
    teams ... to create ...")."""
    return [(s, "has no action verb (\"was with ...\") - it does not say what you did")
            for s in (x.strip() for x in re.split(r"(?<=[.!?])\s+", text or ""))
            if s and _VERBLESS.search(s)]


def inflated_claims(text: str, profile: dict) -> list:
    """(sentence, why) for first-person sentences that upgrade the candidate's role
    with a word the profile never uses: 'I coordinated cross-functional teams'
    for 'Coordinating with teams across different domains'."""
    blob = _profile_blob(profile)
    out = []
    for sentence in re.split(r"(?<=[.!?])\s+", text or ""):
        part = _claim_part(sentence)
        if not re.search(r"\b(i|my|me)\b", part, re.I) or sentence.rstrip().endswith("?"):
            continue
        # whole words: "led" is inside "controlled", "detailed" ..., so a substring
        # test let "I led a team" pass (2026-10-12)
        in_profile = lambda w: re.search(rf"(?<![\w-]){re.escape(w)}(?![\w-])", blob)
        hits = {m.group(1).lower() for m in _INFLATE_WIDE.finditer(part)
                if not in_profile(m.group(1).lower())}
        # "keen to deepen my expertise" is exempt as wanting to learn, but it says
        # the expertise already exists
        hits |= {m.group(1).lower() for m in _PRESUPPOSED.finditer(sentence)
                 if not in_profile(m.group(1).lower())}
        hits = sorted(hits)
        if hits:
            out.append((sentence.strip(), f"uses {', '.join(hits)} - your profile never says that"))
    return out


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
