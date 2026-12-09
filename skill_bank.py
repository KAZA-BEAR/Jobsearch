"""
skill_bank.py — the skill word bank: what job ads ask for, and your profile's words and synonyms.

One section per former module (merged on 2026-12-08):

[skill_bank.py]
    Word bank of the skills job ads ask for.

    Reads every job in the database, keeps only the ad's requirement sections ("Your
    profile", "What you bring", "Ihr Profil", "Anforderungen", ...; ads without one
    are skipped, never read whole), cuts them into list items, strips the lead-ins
    ("experience with", "sehr gute Kenntnisse in") and counts the skills left over.
    Every skill in profile.json is added too, with how many ads ask for it, so the bank
    shows both what the market wants and how much of what you have it wants.

        python skill_bank.py            -> skill_bank.csv and skill_bank.md in the data folder
        python skill_bank.py --min 3    -> only skills named in 3+ ads

    Offline, no model calls: about a second for 500 jobs.

[profile_words.py]
    Your profile's words and their synonyms, kept up to date as profile.json changes.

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

    Stored in word_bank.json (section "profile_words") in the data folder.
"""

from __future__ import annotations

import argparse
import csv
import html
import json
import re
import sqlite3
import threading
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

import ats_checks as checks
from linkedin_jobs import WORD_BANK_FILE, data_dir, data_file, data_section, save_data_section


# ==========================================================================
# was skill_bank.py until 2026-12-08
# ==========================================================================

# --------------------------------------------------------------- requirement text


# A section ends where the ad turns to equal-opportunity text, the company, the offer
# or how to apply - ads rarely put a heading there, and "sexual orientation",
# "Lebenslauf" and "smart factories" were counted as skills.
_SECTION_END = re.compile(
    r"(equal (employment )?opportunit|sexual orientation|gender identity|national origin|"
    r"marital status|veteran|without regard|discriminat|diversity|chancengleich|"
    r"wir freuen uns|freuen uns auf|about us|über uns|who we are|wer wir sind|our company|"
    r"we offer|wir bieten|what we offer|benefits|deine vorteile|ihre vorteile|"
    r"your application|deine bewerbung|ihre bewerbung|apply now|jetzt bewerben|bewirb dich|"
    r"bewerben sie sich|application documents|unterlagen|lebenslauf|anschreiben|zeugnisse|"
    r"transcript|cover letter|contact|kontakt|ansprechpartner|questions\?|fragen\?|"
    r"privacy|datenschutz|salary|vergütung|gehalt|kein grund zur sorge|"
    r"is a (leading|global|world)|ist ein (führend|global|weltweit))", re.I)


_INLINE_REQ = re.compile(
    r"\b(?:your profile|ihr profil|dein profil|what you bring|what we need to see|"
    r"what you need|minimum qualifications|hiermit bringst du dich ein|hiermit bringen sie sich ein|"
    r"das bringst du mit|das bringen sie mit|was du mitbringst|was sie mitbringen|"
    r"requirements|qualifications|anforderungen)\b\s*:?", re.I)
_INLINE_END = re.compile(r"\b(?:was wir für (?:dich|sie) bereithalten|what we offer|wir bieten|"
                         r"why (?:join|you'll love)|bonus points|nice to have)\b", re.I)


def _clean(description: str) -> str:
    text = html.unescape(html.unescape(description or ""))
    text = re.sub(r"<\s*(?:br|/p|/li|li|/ul|ul|p|/div|div|h\d|/h\d)[^>]*>", "\n", text, flags=re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    return text.replace("\xa0", " ")


# Inside a requirement section, only a heading that starts something else ends it. Any
# other heading is a label within the section: Airbus lists "Programmierung: Python",
# "Tools: Linux, Docker", "Sprachen: ..." under "Was bringst du mit?", and those labels
# ended the section, so Python, Linux and Docker were never read (2026-12-08).
_LEAVE_HEADING = re.compile(
    r"(aufgaben|tasks|responsibilit|what you('ll| will) do|your role|deine rolle|ihre rolle|"
    r"your mission|deine mission|about (us|the)|über uns|why |warum|interested|interessiert|"
    r"offer|bieten|benefits|perks|vorteile|apply|bewerb|contact|kontakt|ansprechpartner|"
    r"location|standort|who we are|wer wir sind|salary|gehalt|vergütung|freuen)", re.I)


def requirement_text(description: str) -> str:
    """The ad's requirement sections only; '' when it has none."""
    body = checks.unflatten(checks.jd_excerpt(_clean(description), limit=20_000))
    keep, on = [], False
    for line in body.splitlines():
        if checks._is_heading(line):
            if checks._REQ_HEADING.search(line) and not checks._NOT_REQ_HEADING.search(line):
                on = True
            elif not on or checks._NOT_REQ_HEADING.search(line) or _LEAVE_HEADING.search(line) \
                    or _SECTION_END.search(line):
                on = False
            continue                        # the heading itself is not a skill
        if on and _SECTION_END.search(line):
            on = False
        if on:
            keep.append(line)
    text = "\n".join(keep).strip()
    if len(text) >= 80:
        return text
    # A heading inside a line, without a colon: Fraunhofer's "Hiermit bringst Du Dich
    # ein Studium der ...", NVIDIA's "What we need to see: Pursuing a Ph.D. ..." - six
    # of 30 good-fit ads had no section found (2026-11-29)
    flat = " ".join(body.split())
    m = _INLINE_REQ.search(flat)
    if m:
        rest = flat[m.end():m.end() + 2500]
        end = _SECTION_END.search(rest) or _INLINE_END.search(rest)
        text = rest[:end.start()] if end else rest
        if len(text) >= 80:
            return text
    blocks = checks._requirement_blocks(body)
    blocks = "\n".join(l for l in blocks.splitlines() if not _SECTION_END.search(l))
    return blocks if len(blocks) >= 80 else ""


# --------------------------------------------------------------- items and lead-ins

# What comes before the skill in a requirement line.
_LEAD = re.compile(
    r"^(?:(?:you|we|ideally|preferably|also|and|or|plus|optional(?:ly)?|idealerweise|"
    r"zudem|außerdem|sowie|und|oder|du|sie|ihr)\b[\s,]*)*"
    r"(?:(?:have|has|bring|show|possess|hast|haben|bringst|bringen|verfügst|verfügen|besitzt)\s+)?"
    r"(?:(?:a|an|the|some|first|initial|basic|good|solid|strong|sound|deep|excellent|very good|"
    r"proven|practical|hands-on|relevant|profound|extensive|in-depth|working|fundamental|"
    r"advanced|ideally|erste[nr]?|gute[nr]?|sehr gute[nr]?|fundierte[nr]?|tiefe[nr]?|"
    r"praktische[nr]?|grundlegende[nr]?|ausgeprägte[nr]?|idealerweise)\s+)*"
    r"(?:(?:knowledge|experience|expertise|understanding|skills?|proficiency|familiarity|"
    r"background|interest|know-how|competence|kenntnisse|erfahrung(?:en)?|grundkenntnisse|"
    r"verständnis|interesse|know-how|fähigkeit(?:en)?|affinität)"
    r"\s+(?:of|in|with|on|for|using|im|in der|in den|mit|von|zu|zur|zum|bei)?\s*)?"
    r"(?:(?:the|a|an|der|die|das|dem|den|des)\s+)?"
    r"(?:(?:field|area|areas|topics?|bereich|umfeld|gebiet|themen)\s+(?:of\s+)?)?",
    re.I)
_TAIL = re.compile(r"\s*(?:is|are|would be|wäre|ist|sind)?\s*(?:a plus|an advantage|beneficial|"
                   r"desirable|preferred|von vorteil|wünschenswert|erwünscht|is a must|required|"
                   r"mandatory|knowledge|kenntnisse|skills|experience|erfahrung|"
                   r"(?:programming|scripting) languages?|tools?|is helpful|"
                   r"would be great|wäre super)\s*[.!]*$", re.I)
_SPLIT = re.compile(r",|;|\s+/\s+|\band/or\b|\bund/oder\b|\s+(?:and|or|und|oder|sowie|bzw\.?|as well as|"
                    r"such as|like|e\.\s?g\.|z\.\s?b\.|including|insbesondere|especially|"
                    r"vor allem|particularly)\s+|[()]|:")


def items(text: str) -> list[str]:
    """Requirement lines cut into short fragments, lead-ins and tails removed."""
    out = []
    for line in re.split(r"\n|•|·|(?<=[.!?])\s+", text):
        line = line.strip(" -*–\t#>")
        if not line:
            continue
        for frag in _SPLIT.split(line):
            frag = (frag or "").strip(" .!?-–\"'“”")
            prev = None
            while frag and frag != prev:        # "very good knowledge of ..." needs two passes
                prev = frag
                frag = _LEAD.sub("", frag).strip(" .!?-–")
                frag = _TAIL.sub("", frag).strip(" .!?-–")
            if frag:
                out.append(frag)
    return out


# --------------------------------------------------------------- what counts as a skill

_TECH = re.compile(r"^(?:[A-Za-z][A-Za-z0-9]*[0-9+#][A-Za-z0-9+#.]*|[A-Z]{2,7}s?|C\+\+|C#|\.NET|"
                   r"[A-Z][a-z]+[A-Z]\w*)$")
_NOT_SKILL = re.compile(
    r"\b(you|your|we|our|us|team members|candidate|degree|bachelor|master|diploma|studies|study|"
    r"student|enrolled|semester|university|hochschule|studium|studiengang|abschluss|immatrikul\w*|"
    r"years?|jahre?|months?|monate?|position|job|role|internship|praktikum|thesis|arbeit|"
    r"application|bewerbung|cv|salary|benefits?|apply|location|start|beginn|hours|stunden|"
    r"working student|werkstudent|ideal|motivation|motivated|motiviert|interested|willingness|"
    r"bereitschaft|wish|wunsch|opportunity|chance|this|that|these|which|who|what|how|"
    r"etc|similar|comparable|vergleichbar\w*|related|relevant|equivalent|a plus|von vorteil|"
    r"following|folgende\w*|other|weitere|first|erste|plus|is|are|ist|sind|will|can|should|"
    r"must|need|needs|would|möchtest|willst|kannst|solltest|hast|bist)\b", re.I)
_LANGUAGE = re.compile(r"^(?:(?:business[- ])?fluent |fließende\w* |verhandlungssichere\w* )?"
                       r"(german|english|french|spanish|italian|chinese|japanese|deutsch|englisch|"
                       r"französisch|spanisch)(?:\s+(?:language|sprache|skills|kenntnisse|"
                       r"\(?[abc][12]\)?))*$", re.I)
_SOFT = re.compile(r"\b(team\w*|communicat\w*|kommunikat\w*|independen\w*|selbstständig\w*|"
                   r"selbständig\w*|eigenverantwort\w*|reliab\w*|zuverlässig\w*|structured|"
                   r"strukturiert\w*|analytical|analytisch\w*|problem[- ]solving|proactiv\w*|"
                   r"creativ\w*|kreativ\w*|curio\w*|neugier\w*|flexib\w*|organi[sz]\w*|"
                   r"engagement|commitment|initiative|hands-on mentality|sorgfalt\w*|"
                   r"präzis\w*|detail|lernbereit\w*|eager|leadership|ownership|"
                   r"interpersonal|presentation|präsentation\w*)\b", re.I)
_LANG_NAMES = {"deutsch": "German", "englisch": "English", "französisch": "French",
               "spanisch": "Spanish"}
# "Englischkenntnisse in Wort und Schrift", "Deutschkenntnisse (C1)"
_LANG_COMPOUND = re.compile(r"^(deutsch|englisch|französisch|spanisch)(?:kenntnisse|sprachkenntnisse)\b",
                            re.I)
# What you studied, not a skill: kept apart as "field of study".
_FIELD = re.compile(
    r"^(?:(?:the|a|an)\s+)?(mechatronik|mechatronics|elektrotechnik|electrical engineering|"
    r"informatik|computer science|maschinenbau|mechanical engineering|physik|physics|mathematik|"
    r"mathematics|wirtschaftsingenieurwesen|industrial engineering|computer engineering|"
    r"robotik|technische informatik|electronics engineering|elektronik|luft- und raumfahrt\w*|"
    r"aerospace engineering|automation engineering|automatisierungstechnik|"
    r"control engineering|regelungstechnik|naturwissenschaften|natural sciences|"
    r"ingenieurwissenschaften|engineering sciences|data science|"
    r"wirtschaftsinformatik|medizintechnik|biomedical engineering|verfahrenstechnik|"
    r"ingenieurinformatik|(?:technische )?kybernetik(?: und systemtheorie)?|fahrzeugtechnik|"
    r"vehicle engineering|medientechnologie|media technology|ingenieurswissenschaften|"
    # whole families: "Raumfahrttechnik", "Energietechnik", "Wirtschaftswissenschaften",
    # "Ingenieurwesen", "Wirtschaftspsychologie", "Informationssystemtechnik"
    r"(?:luft- und )?raumfahrt\w*|energietechnik|nachrichtentechnik|elektro- und \w+|"
    r"\w*wissenschaft(?:en)?|\w*informatik|\w*wesen|\w*psychologie|\w*systemtechnik|"
    r"technischer? informatik|bwl|economics|finance|engineering science|optik|optics|"
    r"wirtschafts\w*|business administration|materials science)"
    r"(?:\s+or\s+(?:a\s+)?(?:related|similar|comparable)\s+\w+)?$", re.I)
# Single lowercase words that are subjects or methods ("robotics", "programming",
# "simulation") and not prose ("create", "prior", "written", "endeavors").
_DOMAIN_WORD = re.compile(r"^[a-zäöü][a-zäöü-]{5,}(?:ics|ing|tion|ology|ware|ronik|matik|technik|"
                          r"ung|ik|ics)$")
_NOT_DOMAIN = {"education", "information", "application", "position", "foundation", "motivation",
               "generation", "organization", "organisation", "something", "everything", "nothing",
               "working", "thinking", "learning", "understanding", "training", "planning",
               "according", "including", "following", "starting", "exciting", "existing",
               "outstanding", "upcoming", "willing", "leading", "growing", "during", "anything",
               "erfahrung", "bewerbung", "ausbildung", "unterstützung", "möglichkeit", "leistung",
               "entwicklung", "umsetzung", "durchführung", "begeisterung", "einarbeitung",
               "vergütung", "mitarbeit", "praxis", "politik", "logik", "musik", "technik",
               "description", "communication", "combination", "contribution", "situation",
               "collaboration", "documentation", "attention", "expectation", "condition"}


# One name per skill, English first: German and English ads, and the many ways of
# saying "works in a structured way", count as one entry.
_ALIASES = [(re.compile(p, re.I), name, cat) for p, name, cat in (
    (r"^(?:gutes?|sehr gutes?|fließendes?|verhandlungssicheres?|sprichst (?:fließend|sehr gut|gut)|"
     r"(?:professional|business|full) proficiency in|communication skills in|fluency in)\s+"
     r"(?:deutsch|german)\b.*", "German", "language"),
    (r"^(?:gutes?|sehr gutes?|fließendes?|verhandlungssicheres?|sprichst (?:fließend|sehr gut|gut)|"
     r"(?:professional|business|full) proficiency in|communication skills in|fluency in|"
     r"(?:business )?fluent in|fluent)\s+(?:englisch|english)\b.*", "English", "language"),
    (r"^(?:studierst|studium der|studium im bereich|degree in|studying)\s+(.+)$", r"\1", "field of study"),
    (r"^(?:mechatronik|mechatronics)$", "Mechatronics", "field of study"),
    (r"^(?:elektrotechnik|electrical engineering)$", "Electrical engineering", "field of study"),
    (r"^(?:maschinenbau|mechanical engineering)$", "Mechanical engineering", "field of study"),
    (r"^(?:informatik|computer science)$", "Computer science", "field of study"),
    (r"^(?:physik|physics)$", "Physics", "field of study"),
    (r"^(?:mathematik|mathematics)$", "Mathematics", "field of study"),
    (r"^(?:naturwissenschaften|natural sciences)$", "Natural sciences", "field of study"),
    (r"^(?:regelungstechnik|control engineering)$", "Control engineering", "field of study"),
    (r"^(?:elektronik|electronics)$", "Electronics", "technical"),
    (r"^(?:wirtschaftsingenieurwesen|industrial engineering)$", "Industrial engineering", "field of study"),
    (r"^(?:robotik|robotics)$", "Robotics", "technical"),
    (r"^(?:programmierung|programming)$", "Programming", "technical"),
    (r"^(?:softwareentwicklung|software development)$", "Software development", "technical"),
    (r"^(?:bildverarbeitung|image processing)$", "Image processing", "technical"),
    (r"^(?:automatisierung|automation)$", "Automation", "technical"),
    (r"^(?:inbetriebnahme|commissioning)$", "Commissioning", "technical"),
    (r"^(?:konstruktion)$", "Mechanical design (Konstruktion)", "technical"),
    (r"^(?:künstliche[rn]? intelligenz|artificial intelligence|ki)$", "AI", "technical"),
    (r"^(?:datenanalyse|data analysis)$", "Data analysis", "technical"),
    (r"^(?:sensorik|sensor technology)$", "Sensor technology", "technical"),
    (r"^(?:software engineering)$", "Software engineering", "field of study"),
    (r"^(?:löten|soldering)$", "Soldering", "technical"),
    (r"^(?:messtechnik|measurement technology)$", "Measurement technology", "technical"),
    (r"^(?:leistungselektronik|power electronics)$", "Power electronics", "technical"),
    (r"^(?:projektmanagement|project management)$", "Project management", "technical"),
    (r"^(?:digitalisierung|digitali[sz]ation)$", "Digitalisation", "technical"),
    (r"^(?:produktentwicklung|product development)$", "Product development", "technical"),
    (r"^(?:produktionstechnik|production engineering)$", "Production engineering", "technical"),
    (r"^(?:ms |microsoft )?(?:office|word|excel|powerpoint)(?: skills)?$", None, "technical"),
    (r"^(?:technisches verständnis|technischen zusammenhängen|technical understanding|"
     r"verständnis für technische zusammenhänge)$", "Technical understanding", "soft"),
    (r"^(?:strukturiert\w*|structured)(?:\s+(?:arbeitsweise|way of working|work\w*|approach|"
     r"denk\w*|vorgehen\w*))?$", "Structured way of working", "soft"),
    (r"^(?:selbstständig\w*|selbständig\w*|eigenständig\w*|eigenverantwortlich\w*|independen\w*|"
     r"arbeitest selbstständig|ability to work independently)(?:\s+(?:arbeitsweise|way of working|"
     r"work\w*|arbeiten))?$", "Independent work", "soft"),
    (r"^(?:analytisch\w*|analytical)(?:\s+(?:denkvermögen|denkweise|thinking|skills|fähigkeiten|mind\w*))?$",
     "Analytical thinking", "soft"),
    (r"^(?:kommunikation\w*|communicat\w*)(?:\s+(?:skills|clearly))?$", "Communication", "soft"),
    (r"^(?:neugier\w*|curio\w*)$", "Curiosity", "soft"),
    (r"^(?:eigeninitiative|initiative|proaktiv\w*|proactiv\w*)$", "Initiative", "soft"),
    (r"^(?:flexib\w*)$", "Flexibility", "soft"),
    (r"^(?:zuverlässig\w*|reliab\w*)$", "Reliability", "soft"),
    (r"^(?:team(?:fähigkeit|work|player|geist)?|teamplayer|team spirit)$", "Teamwork", "soft"),
    (r"^(?:organisations\w*|organi[sz]ation\w*|highly organi[sz]ed|organisationstalent)$",
     "Organisation", "soft"),
    (r"^(?:problem[- ]solving|lösungsorientiert\w*)(?:\s+(?:skills|arbeitsweise|denken))?$",
     "Problem-solving", "soft"),
    (r"^(?:verantwortungsbewusst\w*)(?:\s+arbeitsweise)?$", "Sense of responsibility", "soft"),
)]
# "programming skills in Python", "Programmierkenntnisse in C++" -> the language
_PROG_LEAD = re.compile(r"^(?:(?:solid|good|strong|sehr gute|gute)\s+)?(?:programming (?:skills|"
                        r"experience|knowledge)|programmierkenntnisse|programmiererfahrung|"
                        r"kenntnisse)\s+(?:in|with|mit|von)\s+", re.I)
_NOISE = {"schrift", "fähigkeit", "fähigkeiten", "profil", "instead", "identify", "ongoing",
          "france", "nice to have", "erweiterung", "aufbau", "operations", "marketing",
          "controlling", "packaging", "business administration", "design", "development",
          "software", "engineering", "production", "planning", "planung", "designing",
          "documenting", "it", "maintenance", "monitoring", "auswertung", "analyse",
          "manufacturing environment", "kenntnisse", "skills", "experience", "knowledge",
          # German filler and leftovers of split phrases (good-fit ads, 2026-11-29)
          "interesse", "erfahrungen", "erfahrung", "arbeitsweise", "terms and", "terms",
          "entwicklung", "durchführung", "mess", "mobility", "layout", "logistics",
          "mechanical", "electrical", "freude", "begeisterung", "spaß",
          "luft", "c1", "b2", "education", "programmier", "sprach", "wort", "texte", "language",
          "plan", "maintain", "build", "innovationen", "dokumentation", "low-level", "evaluation",
          "hr", "corl", "icra", "iros", "rss", "neurips", "industriemechaniker", "wirtschafts",
          "completed vocational training", "procurement", "kpis"}
# German nouns that are words, not skills ("Entwicklung", "Umsetzung", "Vergütung")
_GERMAN_NOUN = re.compile(r"^[A-ZÄÖÜ][a-zäöüß]+(?:ung|ungen|heit|keit|nisse|schaft|weise|ssen)$")


def classify(frag: str) -> tuple[str, str] | None:
    """(category, display form) of a fragment, or None when it is not a skill."""
    frag = _PROG_LEAD.sub("", frag).strip()
    # "Eine strukturierte ...", "beispielsweise in Python", "z. B. MATLAB"
    frag = re.sub(r"^(?:eine?[rnms]?|beispielsweise(?:\s+in)?|etwa|z\.\s?b\.|e\.\s?g\.)\s+", "", frag,
                  flags=re.I).strip()
    if re.search(r"\b(freude|über gute|gute deutsch|spaß|lust|verwandt\w*|fachgebiet\w*)\b", frag, re.I):
        return None
    words = frag.split()
    if not words or len(words) > 4 or len(frag) > 45 or frag.lower() in _NOISE:
        return None
    for rx, name, cat in _ALIASES:
        m = rx.match(frag)
        if m:
            if name is None:
                return cat, re.sub(r"\s+skills$", "", frag, flags=re.I)
            if "\\1" in name:
                inner = classify(m.group(1))
                return ("field of study", inner[1]) if inner else None
            return cat, name
    m = _LANGUAGE.match(frag) or _LANG_COMPOUND.match(frag)
    if m:
        name = m.group(1).lower()
        return "language", _LANG_NAMES.get(name, name.capitalize())
    m = _FIELD.match(frag)
    if m:
        return "field of study", m.group(1)[:1].upper() + m.group(1)[1:]
    if _NOT_SKILL.search(frag) or re.search(r"[&;<>’']|^\W|\.\w*\.", frag):
        return None
    if len(words) == 1 and _TECH.match(frag):
        if len(frag) == 1 and frag != "C":
            return None
        return "technical", frag
    if _SOFT.search(frag):
        return "soft", frag[:1].upper() + frag[1:]
    low = [w.lower() for w in words]
    if all(w in checks._STOP or w in checks._HR_WORDS or w in checks._COMMON for w in low):
        return None
    if len(words) == 1:
        # a capitalised product or method name (Python, Linux, MATLAB, SolidWorks), or a
        # subject word ("robotics"); German nouns are capitalised too, so a capitalised
        # German word counts only through the company filter in build()
        if frag[:1].isupper():
            if _GERMAN_NOUN.match(frag):
                return None
            return ("technical", frag) if len(frag) >= 3 else None
        return ("technical", frag) if _DOMAIN_WORD.match(frag) and frag not in _NOT_DOMAIN else None
    # multi-word: lowercase prose is out ("more powerful", "grow both professionally");
    # a skill phrase has a capitalised or technical word, or is a known subject phrase
    if re.search(r"\b(\w+ing|\w+en)\s+(the|a|an|die|der|das|den)\b", frag, re.I):
        return None
    if words[0].lower() in ("more", "most", "very", "increasingly", "both", "for", "with", "to",
                            "in", "of", "on", "by", "from", "at", "mit", "für", "von", "zu",
                            "dich", "dir", "uns", "wir", "ihr", "sich", "kein", "keine",
                            "ein", "eine", "einem", "einer", "eines", "einen", "aber", "neues",
                            "sehr", "auch", "bei", "im", "am", "zum", "zur", "the", "a", "an"):
        return None
    has_tech = any(_TECH.match(w) or w[:1].isupper() for w in words)
    if not has_tech and not any(_DOMAIN_WORD.match(w.lower()) and w.lower() not in _NOT_DOMAIN
                                for w in words):
        return None
    return "technical", frag


def _key(display: str) -> str:
    k = display.lower().strip()
    k = re.sub(r"\bros\s*2\b", "ros2", k)
    k = re.sub(r"\s+", " ", k)
    return k


# --------------------------------------------------------------- your profile's skills


def profile_skills(profile: dict) -> list[tuple[str, str, str]]:
    """(skill, category, where in profile.json) for everything the profile names as a
    skill: the skills lists, each job's tools, coursework, research interests,
    languages and the fields of the degrees."""
    out, seen = [], set()

    def add(name, cat, where):
        name = re.sub(r"\s+", " ", str(name or "")).strip()
        if name and name.lower() not in seen:
            seen.add(name.lower())
            out.append((name, cat, where))
    for group, vals in (profile.get("skills") or {}).items():
        for v in vals:
            add(v, "technical", f"Skills: {group}")
    for e in profile.get("experience") or []:
        for t in e.get("tools") or []:
            add(t, "technical", f"Tools: {e.get('title', '')}")
    for ed in profile.get("education") or []:
        degree = ed.get("degree", "")
        pass  # (merged into skill_bank.py)
        field = _DEGREE.sub("", degree, count=1)
        for f in re.split(r"\s*&\s*|\s+and\s+", re.sub(r"\s*\(.*?\)", "", field)):
            add(f, "field of study", f"Degree: {degree}")
        for c in ed.get("coursework") or []:
            add(c, "technical", f"Coursework: {degree}")
        for r in ed.get("research_interests") or []:
            add(r, "technical", "Research interests")
    for lang in profile.get("languages") or []:
        add(lang.get("language"), "language", f"Languages ({lang.get('level', '')})")
    return out


def _spellings(skill: str) -> list[str]:
    """How an ad may write a profile skill: fit_score's aliases ("ROS2" -> ROS, ROS 2,
    robot operating system), the name without its brackets, and each half of a
    paired name ("PCB troubleshooting & re-soldering" -> PCB troubleshooting,
    re-soldering)."""
    try:
        from fit_score import ALIASES
    except ImportError:
        ALIASES = {}
    low = skill.lower()
    names = list(ALIASES.get(low, ()))
    base = re.sub(r"\s*\(.*?\)", "", skill).strip()
    names.append(base)
    parts = [p.strip() for p in re.split(r"\s*&\s*|\s*/\s*|\s+and\s+", base) if p.strip()]
    if len(parts) == 2:
        left, right = parts[0].split(), parts[1].split()
        # a half of one word shares the other half's noun: "Chip Synthesis & Design" is
        # Chip Synthesis and Chip Design, "Signal & Image Processing" is Signal
        # Processing and Image Processing - a bare "Design" matched 35 ads
        if len(left) == 1 and len(right) > 1 and not _TECH.match(parts[0]):
            parts[0] = f"{parts[0]} {' '.join(right[1:])}"
        elif len(right) == 1 and len(left) > 1 and not _TECH.match(parts[1]):
            parts[1] = f"{' '.join(left[:-1])} {parts[1]}"
    names += [p for p in parts if len(p) >= 2]
    de = {"robotics": "robotik", "mechatronics": "mechatronik", "electrical engineering": "elektrotechnik",
          "control systems": "regelungstechnik", "computer vision": "bildverarbeitung",
          "power electronics": "leistungselektronik", "circuit design": "schaltungsentwicklung",
          "signal processing": "signalverarbeitung", "image processing": "bildverarbeitung",
          "path planning": "bahnplanung", "digital twin": "digitaler zwilling",
          "additive manufacturing": "additive fertigung", "german": "deutsch", "english": "englisch",
          "autonomous systems": "autonome systeme", "simulation": "simulation"}
    names += [de[n.lower()] for n in list(names) if n.lower() in de]
    # synonyms the Profile page added when this word first appeared (py)
    try:
        pass  # (merged into skill_bank.py)
        names += [s for s in word_spellings(skill) if len(s) >= 2]
    except Exception:            # a damaged json must not stop the bank
        pass
    return sorted({n for n in names if n}, key=len, reverse=True)


def count_profile_skills(profile: dict, texts: dict) -> list[dict]:
    """How many ads (requirement sections only) name each profile skill.
    texts: job_id -> (title @ company, requirement text)."""
    rows = []
    for skill, cat, where in profile_skills(profile):
        pats = [re.compile(r"(?<![\w+#])" + re.escape(s) + r"(?![\w+#])", re.I) for s in _spellings(skill)]
        hits = [label for label, text in texts.values() if any(p.search(text) for p in pats)]
        rows.append({"skill": skill, "category": cat, "where": where, "jobs": len(hits),
                     "share": round(100 * len(hits) / max(1, len(texts)), 1), "examples": hits[:3]})
    rows.sort(key=lambda r: (-r["jobs"], r["skill"].lower()))
    return rows


# --------------------------------------------------------------- your past applications

_REQ_ROW = re.compile(r"^\|\s*(.+?)\s*\|\s*(required|preferred)\s*\|\s*([^|]+?)\s*\|", re.M)


def _letter_text(tex: str) -> str:
    tex = re.sub(r"(?<!\\)%.*", "", tex or "")
    tex = re.sub(r"\\allowbreak\{\}|\\\\", " ", tex).replace("\\&", "&").replace("\\%", "%")
    return re.sub(r"\\[a-zA-Z]+\*?(?:\{[^}]*\})?", " ", tex)


_SAME = {"deutsch": "german", "englisch": "english", "autodesk inventor": "inventor",
         "large language models": "llms", "llm": "llms", "deep neural networks": "deep learning",
         "neural networks": "deep learning", "ml": "machine learning", "ros 2": "ros2",
         "matlab simulink": "simulink", "point cloud processing": "pointcloud processing"}


def _canonical(skill: str) -> str:
    k = _key(skill)
    k = re.sub(r"^(?:the\s+)?|\s+(?:language|skills?|knowledge|experience|proficiency|programming)$", "", k)
    k = re.sub(r"\bpoint[- ]cloud", "pointcloud", k)
    return _SAME.get(k, k).strip()


def usage_in_outputs(outputs: Path, profile: dict) -> dict:
    """What the CV tailor's past runs (ats_outputs/*) did with your skills:
    letters      - letters (body.tex) that name the skill
    recruiter    - recruiter messages that name it
    lead_bullet  - CVs where a bullet naming it was moved to the top of its job
    asked        - jobs whose requirements named it (report.md table), and how often
                   it counted as met
    and the requirements most often missing across all runs."""
    runs = sorted(p for p in Path(outputs).glob("*") if (p / "report.md").is_file())
    # each job once, its latest run: test runs repeated the same ads on several days
    latest = {}
    for p in runs:
        latest[re.sub(r"_\d{4}_\d\d_\d\d(?:_\d+)?$", "", p.name)] = p     # sorted: last wins
    folders = sorted(latest.values())
    skills = profile_skills(profile) if profile else []
    pats = {s: [re.compile(r"(?<![\w+#])" + re.escape(x) + r"(?![\w+#])", re.I) for x in _spellings(s)]
            for s, _c, _w in skills}
    first_bullets = {}
    for e in profile.get("experience") or []:
        if e.get("bullets"):
            first_bullets[str(e.get("employer", "")).split(",")[0]] = e["bullets"][0]
    use = {s: Counter() for s in pats}
    missing, met = Counter(), Counter()
    missing_jobs = defaultdict(list)
    for d in folders:
        letter = _letter_text((d / "body.tex").read_text(encoding="utf-8", errors="replace")) \
            if (d / "body.tex").is_file() else ""
        recruiter = (d / "recruiter_message.txt").read_text(encoding="utf-8", errors="replace") \
            if (d / "recruiter_message.txt").is_file() else ""
        report = (d / "report.md").read_text(encoding="utf-8", errors="replace")
        lead = ""
        tj = d / "tailored_experience.json"
        if tj.is_file():
            try:
                exp = json.loads(tj.read_text(encoding="utf-8")).get("experience", "")
            except ValueError:
                exp = ""
            # a job's first bullet, when it is not the profile's own first bullet,
            # was moved up for this job
            for block in exp.split("\n@ ")[0:]:
                lines = [l for l in block.splitlines() if l.startswith("- ")]
                head = block.split("|")[1].strip() if "|" in block else ""
                if lines and first_bullets.get(head.split(",")[0]) not in (None, lines[0][2:]):
                    lead += " " + lines[0]
        rows = _REQ_ROW.findall(report)
        for s, ps in pats.items():
            if letter and any(p.search(letter) for p in ps):
                use[s]["letters"] += 1
            if recruiter and any(p.search(recruiter) for p in ps):
                use[s]["recruiter"] += 1
            if lead and any(p.search(lead) for p in ps):
                use[s]["lead_bullet"] += 1
            asked = [st for sk, _pr, st in rows if any(p.search(sk) for p in ps)]
            if asked:
                use[s]["asked"] += 1
                use[s]["asked_met"] += any(("have" in st or "either" in st or "✓" in st) for st in asked)
        for sk, pr, st in rows:
            # one name per skill: "MATLAB/Simulink" counts for MATLAB and Simulink,
            # "Autodesk Inventor" is Inventor, "deutsch language" is German
            for part in (re.split(r"\s*/\s*", sk) if "/" in sk and not re.search(r"\b(?:AR|C|CI|I/O|TCP)/", sk)
                         else [sk]):
                k = _canonical(part)
                if not k:
                    continue
                if "gap" in st:
                    missing[k] += 1
                    if len(missing_jobs[k]) < 3:
                        missing_jobs[k].append(d.name)
                    shown = part.strip() if _key(part) == k else \
                        {"llms": "LLMs", "ros2": "ROS2"}.get(k, k[:1].upper() + k[1:])
                    missing_jobs.setdefault(("form", k), [shown])
                elif "✓" in st:
                    met[k] += 1
    return {"runs": len(folders), "all_runs": len(runs),
            "letters": sum((d / "body.tex").is_file() for d in folders),
            "skills": [{"skill": s, **use[s]} for s in pats],
            "missing": [(missing_jobs[("form", k)][0], n, missing_jobs[k]) for k, n in missing.most_common()],
            "met": met}


# --------------------------------------------------------------- the bank


def _in_profile(skill: str, blob: str) -> bool:
    """'C/C++' is in a profile with C++; 'Problem-solving' in one with 'problem solving'."""
    parts = [p for p in re.split(r"/", skill) if p.strip()] or [skill]
    return any(checks._known(p.strip(), blob) or checks._known(p.strip().replace("-", " "), blob)
               for p in parts if len(p.strip()) > 1 or p.strip() == "C")


def build(rows, profile: dict | None = None, min_jobs: int = 2) -> list[dict]:
    """rows: (job_id, title, company, description). Returns skills sorted by how
    many ads name them, each with category, share, examples and whether
    profile.json has it."""
    jobs_per = defaultdict(set)
    firms = defaultdict(set)
    forms = defaultdict(Counter)
    cats = defaultdict(Counter)
    titles = defaultdict(list)
    texts = {}
    used = 0
    for job_id, title, company, desc in rows:
        text = requirement_text(desc)
        if not text:
            continue
        used += 1
        texts[job_id] = (f"{title} @ {company}", text)
        for frag in items(text):
            c = classify(frag)
            if not c:
                continue
            cat, display = c
            k = _key(display)
            if job_id not in jobs_per[k] and len(titles[k]) < 3:
                titles[k].append(f"{title} @ {company}")
            jobs_per[k].add(job_id)
            firms[k].add((company or "").strip().lower())
            forms[k][display] += 1
            cats[k][cat] += 1
    blob = checks._profile_blob(profile) if profile else ""
    bank = []
    for k, ids in jobs_per.items():
        # two different employers at least: one company's boilerplate repeated over
        # its 13 ads ("photomask systems", "smart homes") is not a market skill
        if len(ids) < min_jobs or len(firms[k]) < 2:
            continue
        display = forms[k].most_common(1)[0][0]
        bank.append({"skill": display, "category": cats[k].most_common(1)[0][0],
                     "jobs": len(ids), "companies": len(firms[k]),
                     "share": round(100 * len(ids) / max(1, used), 1),
                     "in_profile": bool(blob) and _in_profile(display, blob),
                     "examples": titles[k]})
    bank.sort(key=lambda r: (-r["jobs"], r["skill"].lower()))
    mine = count_profile_skills(profile, texts) if profile else []
    # one entry per skill: a profile skill the ads also name is marked "both"
    keys = {_key(r["skill"]): r for r in bank}
    for m in mine:
        hit = keys.get(_key(m["skill"])) or keys.get(_key(re.sub(r"\s*\(.*?\)", "", m["skill"])))
        m["source"] = "both" if hit else "profile"
        if hit:
            hit["source"], hit["in_profile"] = "both", True
    for r in bank:
        r.setdefault("source", "ads")
    return bank, used, mine


# --------------------------------------------------------------- your skill gaps

# A model-checked requirement that is a situation, not a skill ("real-world conditions",
# "customer-facing technical role", "deep-tech startup")
_NOT_A_SKILL_REQ = re.compile(r"\b(conditions|environment|role|startup|company|team|position|"
                              r"applications|candidates?|gmbh|ag|se)\b", re.I)


def _report_for(outputs: Path | None) -> dict:
    """(company, title without brackets) -> the latest CV run's report.md."""
    found = {}
    if not outputs or not Path(outputs).is_dir():
        return found
    for f in sorted(Path(outputs).glob("*/report.md")):
        head = f.read_text(encoding="utf-8", errors="replace").split("\n", 1)[0]
        m = re.match(r"# Application report - (.+) @ (.+)", head.strip())
        if m:
            found[(m.group(2).strip().lower(),
                   re.sub(r"\s*\(.*?\)", "", m.group(1)).strip().lower())] = f
    return found


def skill_gaps(rows, profile: dict, min_fit: int = 60, outputs: Path | None = None,
               bank: list[dict] | None = None) -> dict:
    """For the jobs with fit >= min_fit: which skills they ask for that you have,
    which you lack, and what to learn first.

    rows: (job_id, title, company, fit_score, description). Skills are looked up in
    each ad's requirement section: your profile skills under all their spellings,
    and the word bank's skills (named by ads of 2+ employers, so names and
    one-company jargon are out). A job with a CV run adds that run's model-checked
    requirement table. Fields of study are left out; German counts as lacking while
    your level is Beginner and the ad asks for German."""
    profile = profile or {}
    blob = checks._profile_blob(profile)
    if bank is None:
        bank = build([r[:3] + (r[4],) for r in rows], profile)[0]
    reports = _report_for(outputs)
    levels = {str(l.get("language", "")).lower(): str(l.get("level", "")) for l in profile.get("languages") or []}
    mine = [(s, c) for s, c, _w in profile_skills(profile) if c != "field of study"]
    mine_pats = {s: [re.compile(r"(?<![\w+#])" + re.escape(x) + r"(?![\w+#])", re.I)
                     for x in _spellings(s)] for s, _c in mine}
    vocab = [(r["skill"], r["category"]) for r in bank if r["category"] != "field of study"]
    vocab_pats = {s: [re.compile(r"(?<![\w+#])" + re.escape(x) + r"(?![\w+#])", re.I)
                      for x in {s} | set(_spellings(s))] for s, _c in vocab}
    cat_of = dict(vocab) | dict(mine)
    demand = {_canonical(r["skill"]): r["jobs"] for r in bank}

    jobs, have, lack, where = [], Counter(), Counter(), defaultdict(list)
    shown = {}
    for job_id, title, company, fit, desc in rows:
        if (fit or 0) < min_fit:
            continue
        text = requirement_text(desc)
        j_have, j_lack = set(), set()
        for s, ps in mine_pats.items():
            if text and any(p.search(text) for p in ps):
                if cat_of.get(s) == "language" and levels.get(s.lower()) in ("Beginner", "A1", "A2", ""):
                    # "English and/or German", "Englisch- oder Deutschkenntnisse": either
                    # language will do, and you have the other
                    either = re.search(r"(english|englisch)\S*\s+(?:and/or|or|oder|und/oder)\s+"
                                       r"(german|deutsch)|(german|deutsch)\S*\s+(?:and/or|or|oder|"
                                       r"und/oder)\s+(english|englisch)", text, re.I)
                    if not either:
                        j_lack.add(f"{s} (you: {levels.get(s.lower()) or 'none'})")
                else:
                    j_have.add(s)
        for s, ps in vocab_pats.items():
            if text and any(p.search(text) for p in ps) and not _in_profile(s, blob):
                if not any(_canonical(s) == _canonical(h) for h in j_have):
                    j_lack.add(s)
        rep = reports.get(((company or "").strip().lower(),
                           re.sub(r"\s*\(.*?\)", "", title or "").strip().lower()))
        source = "requirement section"
        if rep:
            source = "CV run + requirement section"
            for sk, _pr, st in _REQ_ROW.findall(rep.read_text(encoding="utf-8", errors="replace")):
                if "gap" in st and not _NOT_A_SKILL_REQ.search(sk) and not _FIELD.match(sk) \
                        and not _in_profile(sk, blob):
                    j_lack.add(sk)
        # "MATLAB/Simulink" is MATLAB and Simulink; a German name gets its English one
        split = set()
        for s in j_lack:
            parts = re.split(r"\s*/\s*", s) if "/" in s and not re.search(r"\b(?:AR|C|CI|I/O|TCP)/", s) \
                else [s]
            for part in parts:
                c = classify(part) if "(you:" not in part else None
                split.add(c[1] if c and c[0] != "field of study" and len(part.split()) <= 2 else part)
        j_lack = {s for s in split if not _in_profile(re.sub(r"\s*\(you:.*\)$", "", s), blob)
                  or "(you:" in s}
        # one entry per skill and job, and nothing both had and lacked
        j_lack = {s for s in j_lack if not any(_canonical(s) == _canonical(h) for h in j_have)}
        jobs.append({"job_id": job_id, "title": title, "company": company, "fit": fit,
                     "have": sorted(j_have, key=str.lower), "lack": sorted(j_lack, key=str.lower),
                     "source": source if text or rep else "no requirement section"})
        # sorted: a set's order changes between runs, and the first spelling seen is shown
        for s in sorted(j_have, key=str.lower):
            have[_canonical(s)] += 1
            shown.setdefault(_canonical(s), s)
        for s in sorted(j_lack, key=str.lower):
            k = _canonical(re.sub(r"\s*\(you:.*\)$", "", s))
            lack[k] += 1
            shown.setdefault(k, s)
            if company and company not in where[k]:
                where[k].append(company)
    n = max(1, len(jobs))

    def cat(k):
        return cat_of.get(shown[k], "language" if "(you:" in shown[k] else "technical")
    learn = sorted(lack, key=lambda k: (-lack[k], -demand.get(k, 0), shown[k].lower()))
    return {"min_fit": min_fit, "jobs": jobs,
            "have": [{"skill": shown[k], "category": cat(k), "jobs": c, "share": round(100 * c / n)}
                     for k, c in have.most_common()],
            "lack": [{"skill": shown[k], "category": cat(k), "jobs": c, "share": round(100 * c / n),
                      "all_ads": demand.get(k, 0), "companies": where[k][:4]}
                     for k, c in lack.most_common()],
            # what to learn first: asked by 2+ of these jobs, or by 5+ ads overall
            "learn": [{"skill": shown[k], "category": cat(k), "jobs": lack[k],
                       "all_ads": demand.get(k, 0), "companies": where[k][:4]}
                      for k in learn if lack[k] >= 2 or demand.get(k, 0) >= 5]}


def load_rows(db_path: Path, with_fit: bool = False):
    """(job_id, title, company, description) per job - with fit_score before the
    description when with_fit is set. Read-only: the app may have the DB open."""
    con = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    cols = "job_id, title, company, fit_score, description" if with_fit else \
        "job_id, title, company, description"
    try:
        return con.execute(f"SELECT {cols} FROM jobs "
                           "WHERE description IS NOT NULL AND description != ''").fetchall()
    finally:
        con.close()


def write(bank: list[dict], used: int, total: int, out_dir: Path,
          mine: list[dict] = (), usage: dict | None = None,
          gaps: dict | None = None) -> tuple[Path, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    csv_path, md_path = out_dir / "skill_bank.csv", out_dir / "skill_bank.md"
    with csv_path.open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["skill", "category", "jobs", "share_%", "in_profile", "source",
                    "where_in_profile", "example_jobs"])
        where = {_key(m["skill"]): m["where"] for m in mine}
        for r in bank:
            w.writerow([r["skill"], r["category"], r["jobs"], r["share"],
                        "yes" if r["in_profile"] else "no", r.get("source", "ads"),
                        where.get(_key(r["skill"]), ""), " | ".join(r["examples"])])
        # profile skills the ads' word list does not hold (counted by name instead)
        for m in mine:
            if m["source"] == "profile":
                w.writerow([m["skill"], m["category"], m["jobs"], m["share"], "yes", "profile",
                            m["where"], " | ".join(m["examples"])])
    lines = [f"# Skill word bank", "",
             f"From the requirement sections of {used} of {total} job ads "
             f"({total - used} had no recognisable requirement section and were skipped).", ""]
    if gaps and gaps.get("jobs"):
        n = len(gaps["jobs"])
        lines += [f"## Your skills vs the {n} jobs with fit ≥ {gaps['min_fit']}", "",
                  "Looked up in each ad's requirement section (and, for jobs you ran the CV "
                  "tailor on, its model-checked requirement table). Fields of study are left out.", "",
                  "### Learn next", "",
                  "Skills you lack, most asked first: asked by 2+ of these jobs, or by 5+ of all ads.", "",
                  "| Skill | Type | These jobs | All ads | e.g. |", "|---|---|---|---|---|"]
        lines += [f"| {r['skill']} | {r['category']} | {r['jobs']} | {r['all_ads']} | "
                  f"{', '.join(r['companies'])} |" for r in gaps["learn"]]
        lines += ["", "### You have", "", "| Skill | Type | These jobs | Share |", "|---|---|---|---|"]
        lines += [f"| {r['skill']} | {r['category']} | {r['jobs']} | {r['share']}% |" for r in gaps["have"]]
        lines += ["", "### You lack", "", "| Skill | Type | These jobs | All ads | e.g. |",
                  "|---|---|---|---|---|"]
        lines += [f"| {r['skill']} | {r['category']} | {r['jobs']} | {r['all_ads']} | "
                  f"{', '.join(r['companies'])} |" for r in gaps["lack"]]
        lines += ["", "### Per job", ""]
        for j in sorted(gaps["jobs"], key=lambda j: -(j["fit"] or 0)):
            lines += [f"- **[{j['fit']}] {j['title']}** @ {j['company']}",
                      f"  - have: {', '.join(j['have']) or '-'}",
                      f"  - lack: {', '.join(j['lack']) or '-'}"]
        lines += [""]
    if mine:
        asked = [m for m in mine if m["jobs"]]
        lines += ["## Your profile's skills", "",
                  f"Every skill in profile.json and how many of the {used} ads ask for it "
                  f"({len(asked)} of {len(mine)} are asked for at least once).", "",
                  "| Skill | From your profile | Ads | Share |", "|---|---|---|---|"]
        lines += [f"| {m['skill']} | {m['where']} | {m['jobs']} | {m['share']}% |" for m in mine]
        lines += [""]
    if usage and usage.get("runs"):
        rows = sorted(usage["skills"], key=lambda r: (-r.get("letters", 0), -r.get("asked", 0),
                                                     r["skill"].lower()))
        lines += ["## Your skills in past applications", "",
                  f"From the {usage['runs']} different jobs in ats_outputs ({usage['all_runs']} runs; "
                  f"a job run more than once counts once, its latest run; {usage['letters']} with "
                  "a cover letter). **Letters / Recruiter**: texts naming the skill. **Moved up**: "
                  "CVs where a bullet naming it was put first in its job. **Asked / Met**: jobs "
                  "whose requirements named it, and how many counted it as met.", "",
                  "| Skill | Letters | Recruiter | Moved up | Asked | Met |", "|---|---|---|---|---|---|"]
        lines += [f"| {r['skill']} | {r.get('letters', 0)} | {r.get('recruiter', 0)} | "
                  f"{r.get('lead_bullet', 0)} | {r.get('asked', 0)} | {r.get('asked_met', 0)} |"
                  for r in rows]
        lines += ["", "### Requirements most often missing in those jobs", "",
                  "| Requirement | Jobs | e.g. |", "|---|---|---|"]
        lines += [f"| {s} | {n} | {jobs[0]} |" for s, n, jobs in usage["missing"] if n >= 2]
        lines += [""]
    if mine or usage:
        lines += ["# Skills the ads ask for", ""]
    for cat, title in (("technical", "Technical skills"), ("soft", "Soft skills"),
                       ("field of study", "Fields of study"), ("language", "Languages")):
        rows = [r for r in bank if r["category"] == cat]
        if not rows:
            continue
        lines += [f"## {title}", "", "| Skill | Ads | Share | In your profile |", "|---|---|---|---|"]
        lines += [f"| {r['skill']} | {r['jobs']} | {r['share']}% | {'yes' if r['in_profile'] else '**no**'} |"
                  for r in rows]
        lines.append("")
    try:
        pass  # (merged into skill_bank.py)
        words = word_rows()
    except Exception:
        words = []
    if words:
        lines += ["# Your profile's words and synonyms", "",
                  "Added from profile.json each time it changes (Profile page). An ad naming any of "
                  "these names counts as naming the word. Built-in = fixed abbreviation and "
                  "English/German tables; model = the local judge model.", "",
                  "| Word | Type | Added | Synonyms (built-in) | Synonyms (model) |", "|---|---|---|---|---|"]
        lines += [f"| {r['word']} | {r['type']} | {r['added'] or '-'} | {', '.join(r['builtin']) or '-'} | "
                  f"{', '.join(r['model']) or ('-' if r['model_done'] else 'pending')} |" for r in words]
        lines.append("")
    md_path.write_text("\n".join(lines), encoding="utf-8")
    return csv_path, md_path


def default_db() -> Path:
    """The app's jobs database. Run from source, data_dir() is the project folder,
    whose robotics_jobs.db is an old copy from source runs (453 jobs, last written
    2026-11-04) - the word bank was first built from it by mistake."""
    import os
    app = Path(os.environ.get("APPDATA", "")) / "JobsearchAssistant" / "robotics_jobs.db"
    if not os.environ.get("JOBSEARCH_DATA_DIR") and os.environ.get("APPDATA") and app.is_file():
        return app
    return data_dir() / "robotics_jobs.db"


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    ap.add_argument("--db", default=str(default_db()))
    ap.add_argument("--profile", default="")
    ap.add_argument("--min", type=int, default=2, help="minimum number of ads (default 2)")
    ap.add_argument("--fit", type=int, default=60,
                    help="skill gaps for the jobs with at least this fit score (default 60)")
    ap.add_argument("--out", default=str(data_dir()))
    ap.add_argument("--outputs", default=str(Path(__file__).resolve().parent / "ats_outputs"),
                    help="the CV tailor's output folder, for how your skills were used")
    a = ap.parse_args()
    profile = None
    try:
        from fit_score import default_profile_path
        path = Path(a.profile) if a.profile else default_profile_path()
        profile = json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:
        pass
    rows = load_rows(Path(a.db))
    bank, used, mine = build(rows, profile, a.min)
    usage = gaps = None
    if profile and Path(a.outputs).is_dir():
        usage = usage_in_outputs(Path(a.outputs), profile)
    if profile:
        gaps = skill_gaps(load_rows(Path(a.db), with_fit=True), profile, a.fit,
                          Path(a.outputs), bank)
    csv_path, md_path = write(bank, used, len(rows), Path(a.out), mine, usage, gaps)
    print(f"{len(bank)} skills from {used}/{len(rows)} ads, {len(mine)} from your profile "
          f"-> {csv_path} , {md_path}")


if __name__ == "__main__":
    main()


# ==========================================================================
# was profile_words.py until 2026-12-08
# ==========================================================================

_WORDS_LOCK = threading.Lock()


def words_path() -> Path:
    """word_bank.json; the profile's words are its section "profile_words"
    (profile_words.json until 2026-12-08)."""
    return data_file(WORD_BANK_FILE)


def load_words() -> dict:
    return data_section(WORD_BANK_FILE, "profile_words")


def _save_words(data: dict) -> None:
    save_data_section(WORD_BANK_FILE, "profile_words", data)
    _words_cache.clear()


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


def profile_terms(profile: dict) -> dict[str, tuple[str, str]]:
    """{word: (type, where in profile.json)} for everything the profile names."""
    pass  # (merged into skill_bank.py)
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
    for v in sorted(variants):
        if "-" in v:
            variants.add(v.replace("-", " "))
        if "&" in v:
            variants.add(v.replace("&", "and"))
        if re.search(r"[a-z]\d$", v):            # ROS2 -> ROS 2
            variants.add(re.sub(r"([a-z])(\d)$", r"\1 \2", v))
    for v in sorted(variants):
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
    with _WORDS_LOCK:
        data = load_words()
        first_run = not data.get("terms")
        old_terms: dict = data.get("terms") or {}
        old_lower = {k.lower(): k for k in old_terms}
        old_edu = set(data.get("education") or [])
        now = profile_terms(profile)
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
        _save_words(data)
    return {"first_run": first_run, "new_education": [e for e in edu if e not in old_edu],
            "new": new, "removed": removed}


def pending_model_words() -> list[tuple[str, str]]:
    return [(w, t.get("type", "")) for w, t in (load_words().get("terms") or {}).items()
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
        with _WORDS_LOCK:
            data = load_words()
            terms = data.get("terms") or {}
            for word, syns in results.items():
                t = terms.get(word)
                if t is None:                 # removed from the profile meanwhile
                    continue
                own = {s.lower() for s in t.get("synonyms", {}).get("builtin", [])}
                t.setdefault("synonyms", {})["model"] = [s for s in syns if s.lower() not in own]
                t["model_done"] = True
            data["model"] = judge
            _save_words(data)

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

_words_cache: dict = {}


def word_spellings(word: str) -> list[str]:
    """All synonyms of a profile word in the bank ([] when it is not there)."""
    if not words_path().exists():
        load_words()                       # moves an old profile_words.json in, if any
    try:
        mtime = words_path().stat().st_mtime
    except OSError:
        return []
    if _words_cache.get("mtime") != mtime:
        idx = {}
        for w, t in (load_words().get("terms") or {}).items():
            s = t.get("synonyms") or {}
            idx[w.lower()] = list(s.get("builtin") or []) + list(s.get("model") or [])
        _words_cache.clear()
        _words_cache.update(mtime=mtime, idx=idx)
    return list(_words_cache["idx"].get(word.lower(), []))


def word_rows() -> list[dict]:
    """The bank as display rows, newest first."""
    out = []
    for w, t in (load_words().get("terms") or {}).items():
        s = t.get("synonyms") or {}
        out.append({"word": w, "type": t.get("type", ""), "where": t.get("where", ""),
                    "added": t.get("added", ""), "builtin": s.get("builtin") or [],
                    "model": s.get("model") or [], "model_done": bool(t.get("model_done"))})
    out.sort(key=lambda r: (r["added"], r["type"], r["word"].lower()), reverse=True)
    return out


def describe_word_changes(report: dict) -> str:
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
