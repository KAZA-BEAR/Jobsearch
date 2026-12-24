"""
ats_plan.py — read the job ad, plan the tailoring, and the prompts sent to the models.

One section per former module (merged on 2026-12-08):

[ats_plan.py]
    read the job ad and plan the tailoring (requirements, gaps, rewrite plan).

    Stages 1-4 of the tailoring pipeline: everything decided BEFORE any text is written.

    Modelled on ResumeAdapter's staged design (structured resume, structured job,
    deterministic gap analysis, rewrite plan, then small validated rewrites):

      1. validate_profile      profile.json is the only source of facts; check it is complete
      2. extract_requirements  the job ad as structured data: skill, required/preferred and an
                               exact quote. Items whose quote is not in the ad are dropped.
      3. analyse_gaps          which requirements the profile proves, and with which line.
                               Vocabulary matches in code; for the rest, profile lines are
                               ranked by meaning (embeddings, end of this file) and the model verifies the top
                               three. Without an embedding model, the model PROPOSES a line,
                               accepted when that line really shares the term.
      4. make_plan             which bullets get which of their OWN keywords brought forward.

    The rule throughout: nothing is added to the CV that profile.json does not contain.
    A requirement the profile does not meet is reported as a gap and never written in.

    The meaning-based matching that analyse_gaps uses (nomic embeddings via Ollama) is at
    the end (ats_embed.py until 2026-11-09).

[ats_prompts.py]
    all prompts and JSON schemas sent to the local models.

    Prompts for the tailoring pipeline.

    The CV is assembled from profile.json in code. The model is only asked for
    small, self-contained pieces of text, which keeps the context to ~2k tokens and
    makes a 7B local model reliable:

      * bullet_prompt      - rephrase one experience bullet in the job ad's
                             wording (the only model-written part of the CV)
      * cover_only_prompt  - optional cover letter body
      * recruiter_only_prompt - optional three-sentence recruiter message
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import urllib.request
from pathlib import Path

import ats_checks as checks
from fit_score import CEFR_ORDER, LEVEL_WORDS, FitScorer


# ==========================================================================
# was ats_plan.py until 2026-12-08
# ==========================================================================

_DATE = re.compile(r"^((Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)[a-z]*\.? )?\d{4}$|^present$",
                   re.IGNORECASE)


# ------------------------------------------------------------ 1. profile check

def validate_profile(profile: dict) -> tuple[list, list]:
    """(errors, warnings). Errors stop the pipeline; warnings are logged."""
    errors, warnings = [], []
    personal = profile.get("personal") or {}
    for key in ("name", "email", "phone", "location"):
        if not str(personal.get(key, "")).strip():
            errors.append(f"personal.{key} is empty")
    for sect, need in (("experience", ("title", "employer", "start", "end", "bullets")),
                       ("education", ("degree", "institution", "start", "end"))):
        entries = profile.get(sect)
        if not isinstance(entries, list) or not entries:
            errors.append(f"'{sect}' must be a non-empty list")
            continue
        for i, e in enumerate(entries, 1):
            for key in need:
                if not e.get(key):
                    errors.append(f"{sect} #{i} has no '{key}'")
            for key in ("start", "end"):
                v = str(e.get(key, "")).strip()
                if v and not _DATE.match(v):
                    warnings.append(f"{sect} #{i} {key} '{v}' is not like 'May 2025' or 'Present'")
            if sect == "experience" and not all(isinstance(b, str) and b.strip()
                                                for b in e.get("bullets") or []):
                errors.append(f"experience #{i} has an empty or non-text bullet")
    if not isinstance(profile.get("skills"), dict) or not profile["skills"]:
        errors.append("'skills' must be an object of category -> list of skills")
    for lang in profile.get("languages") or []:
        if not lang.get("language") or not lang.get("level"):
            errors.append("each language needs 'language' and 'level'")
    return errors, warnings


# ------------------------------------------------- 2. the job as structured data

def _norm(text: str) -> str:
    # markdown escapes: the ad has "Deutsch\- und Englischkenntnisse", the quote "Deutsch- und"
    text = re.sub(r"\\([-+#*_.&()/])", r"\1", text)
    return re.sub(r"[\s ]+", " ", text.lower()).strip(" .,;:\"'()")


def extract_requirements(job_description: str, call, log) -> list:
    """[{skill, priority, quote}] from the ad; each quote verified to be in the ad."""
    ad = checks.requirement_sections(job_description)[:3000]
    try:
        raw = call(requirements_prompt(ad), max_tokens=1500,
                   schema=REQUIREMENTS_SCHEMA, temperature=0)
        items = json.loads(raw).get("requirements", [])
    except (ValueError, AttributeError) as exc:
        log(f"Could not read the job requirements ({exc}); using keyword matching only.")
        return []
    hay = _norm(job_description)
    lines = [_norm(l) for l in ad.splitlines()]
    kept, dropped, degree, seen = [], [], [], set()
    for it in items:
        skill = str(it.get("skill", "")).strip()
        quote = str(it.get("quote", "")).strip()
        if not skill or skill.lower() in seen:
            continue
        # a company is not a skill: "Magazino GmbH" came back as a preferred
        # requirement from the equal-opportunity text (2026-11-29)
        if re.search(r"\b(gmbh|ag|se|inc|ltd|llc|kg|co\.?)\s*$", skill, re.I):
            continue
        if not quote or not _quoted(quote, hay):
            dropped.append(skill)
        # its own line first: read across line breaks, "Master's degree in Robotics" on the
        # line above dropped Franka's "Vision-Language-Action models" (2026-12-16)
        elif _DEGREE_LINE.search(_sentence_of(
                quote, next((l for l in lines if _quoted(quote, l)), hay))):
            degree.append(skill)    # the prompt forbids these; Bonsai listed them anyway
        else:
            kept.append({"skill": skill, "quote": quote,
                         "priority": "preferred" if it.get("priority") == "preferred" else "required"})
            seen.add(skill.lower())
    _preferred_by_wording(kept, job_description)
    _same_priority_per_group(kept, job_description)
    _english_names(kept, call, log)
    log(f"Job requirements: {len(kept)} found"
        + (f", {len(dropped)} discarded because their quote is not in the ad" if dropped else "")
        + (f", {len(degree)} fields of study left out" if degree else ""))
    return kept


# A German skill name: umlauts, a language name, or a typical German ending
# ("Kartierungsalgorithmen", "Robotik", "Bildverarbeitung", "Regelungstechnik").
_GERMAN_SKILL = re.compile(r"[äöüß]|\b(deutsch|englisch|französisch)\b|"
                           r"\w(ung|ungen|keit|heit|technik|algorithmen|kenntnisse|systeme|"
                           r"verfahren|entwicklung)\b|\w{3}ik\b", re.I)


def _english_names(reqs: list, call, log) -> None:
    """Skill names in English: the profile is matched in English, and a German name
    reached the letter ("I am keen to learn Kartierungsalgorithmen", Qwen3.5-4B,
    2026-11-05). The quote stays as the ad wrote it."""
    german = [r for r in reqs if _GERMAN_SKILL.search(r["skill"])]
    if not german:
        return
    try:
        raw = call(translate_skills_prompt([r["skill"] for r in german]),
                   max_tokens=60 * len(german) + 60, schema=TRANSLATE_SKILLS_SCHEMA,
                   temperature=0)
        names = [str(n).strip() for n in json.loads(raw).get("names", [])]
    except (ValueError, AttributeError):
        return
    if len(names) != len(german):
        return                       # a shifted list would rename the wrong skills
    done = [f"{r['skill']} -> {n}" for r, n in zip(german, names)
            if n and n.lower() != r["skill"].lower() and not _GERMAN_SKILL.search(n)]
    for r, n in zip(german, names):
        if n and not _GERMAN_SKILL.search(n):
            r["skill"] = n
    if done:
        log("Skill names put in English: " + ", ".join(done))


# Where a model may have left words out of a quote: "..." or, without saying so,
# after a colon or semicolon (Qwen3-4B: "basic knowledge in at least one area:
# electronics and wiring", the ad lists CAD and mechanics first).
_QUOTE_GAP = re.compile(r"\.{3}|…|[:;]")


def _quoted(quote: str, hay: str) -> bool:
    """The quote is in the (normalised) ad; a quote shortened with "..." (or cut at a
    colon) counts when every part is there, in order. Bonsai wrote "basic knowledge
    in at least one area: ... Python/Linux", and the strict check threw away 7 of 9
    requirements. A part that is not in the ad still fails the quote."""
    pos = 0
    for part in (p for p in (_norm(x) for x in _QUOTE_GAP.split(quote)) if p):
        pos = hay.find(part, pos)
        if pos < 0:
            return False
        pos += len(part)
    return pos > 0


def _sentence_of(quote: str, hay: str) -> str:
    """The ad line or sentence the quote comes from."""
    first = next((p for p in (_norm(x) for x in _QUOTE_GAP.split(quote)) if p), "")
    i = hay.find(first)
    if i < 0:
        return ""
    start = max(hay.rfind(c, 0, i) for c in ".*•;") + 1
    ends = [e for e in (hay.find(c, i + len(first)) for c in ".*•;") if e >= 0]
    end = min(ends) if ends else len(hay)
    # At most 80 characters either side: Fraunhofer's list has no full stops, so the
    # "sentence" was the whole list, its first item "Hochschulstudium (Master ...)"
    # made every skill look like a field of study, and all 11 were dropped (2026-10-03).
    return hay[max(start, i - 80):min(end, i + len(first) + 80)]


# "You are studying mechanical engineering, mechatronics or computer science":
# fields of study are not skills ("computer science" was once proven by a Python line).
_DEGREE_LINE = re.compile(r"\b(stud(y|ying|ies|ent of)|degree|bachelor|master'?s?|diploma|"
                          r"major(ing)? in|studium|studiengang|studierst|studierende|abschluss)\b")


def _preferred_by_wording(reqs: list, job_description: str) -> None:
    """An item whose ad line (or heading) says "Advantage:", "a plus", "beneficial" ...
    is preferred, whatever the model said: Qwen3.5-4B marked Fraunhofer's
    "Advantage: Experience with ROS/ROS 2" required (2026-12-09)."""
    pref = [_norm(l) for l in checks.preferred_lines(job_description)]
    for r in reqs:
        if any(_quoted(r["quote"], line) for line in pref):
            r["priority"] = "preferred"


def _same_priority_per_group(reqs: list, job_description: str) -> None:
    """Items from one "at least one of" / either-or line share one priority, the
    stronger one: the same line came out "required" from the LinkedIn text and
    "preferred" from the company website."""
    for g in (_norm(x) for x in checks.or_groups(job_description)):
        members = [r for r in reqs if _quoted(r["quote"], g)]
        if len(members) > 1 and any(r["priority"] == "required" for r in members):
            for r in members:
                r["priority"] = "required"


# "(m/f/d)", "(m/w/d)", "(f/m/x)", "(all genders)": in German ads this marks the title.
_GENDER_NOTE = re.compile(r"\((?:[mwfdx]\s*/\s*){2,3}[mwfdx]\)|\((?:all genders|gn\*?)\)", re.I)


def _title_line(job_description: str) -> str:
    """The first short line carrying a gender note - the job title in German-style
    ads. Qwen3-4B returned no title for "Working Student Ground Robotics (m/f/d)"."""
    for line in job_description.splitlines()[:80]:
        text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", line).strip(" *#-•\t")
        text = re.sub(r"^(position|title|job title|stelle|role)\s*:\s*", "", text, flags=re.I)
        if _GENDER_NOTE.search(text) and 2 <= len(text.split()) <= 14:
            return text
    return ""


def job_identity(job_description: str, call) -> dict:
    """{"role", "company"} for an ad without the app's "Position: / Company:" header
    (pasted by hand). The title is found in code where the ad marks it; the model
    reads the rest. Each value is kept only if it is written in the ad."""
    role = _title_line(job_description)
    body = checks.jd_excerpt(job_description, limit=20_000)
    ad = body[:1500] + ("\n...\n" + body[-1200:] if len(body) > 2700 else body[1500:])
    try:
        found = json.loads(call(identity_prompt(ad), max_tokens=150,
                                schema=IDENTITY_SCHEMA, temperature=0))
    except (ValueError, AttributeError):
        found = {}
    hay = _norm(job_description)
    out = {k: str(found.get(k, "")).strip() if _norm(str(found.get(k, ""))) and
           _norm(str(found.get(k, ""))) in hay else "" for k in ("role", "company")}
    if role:
        out["role"] = role
    if _NOT_EMPLOYER.search(out["company"]):
        out["company"] = ""
    if not out["company"]:
        out["company"] = _employer_line(job_description)
    return out


# A programme the role is part of, not who employs the person: "TUM Graduate School"
# was taken as the employer of a professorship's PhD post (2026-11-13).
_NOT_EMPLOYER = re.compile(r"graduate school|graduiertenschule|doctoral (?:programme|program|school)|"
                           r"promotionsprogramm", re.I)
# A university unit named on its own line: "Professorship for Autonomous Vehicle Systems"
_UNIT_LINE = re.compile(r"^(?:professorship|professur|chair|lehrstuhl|institute|institut|"
                        r"laboratory|lab|research group|forschungsgruppe)\b", re.I)


def _employer_line(job_description: str) -> str:
    """The first short ad line that names a chair, professorship, lab or institute, or ""."""
    for line in job_description.splitlines():
        text = line.strip(" *#-•\t")
        if _UNIT_LINE.match(text) and 2 <= len(text.split()) <= 10 and not _NOT_EMPLOYER.search(text):
            return text
    return ""


# ----------------------------------------------------------- 3. gap analysis

def evidence_units(profile: dict) -> list:
    """Every line of the profile that can prove a skill, with a readable label."""
    units = []
    for e in profile.get("experience") or []:
        units += [(f"{e['title']} @ {e['employer']}", b) for b in e.get("bullets") or []]
    for p in profile.get("projects") or []:
        units += [(f"Project: {p['name']}", b) for b in p.get("bullets") or []]
    for cat, items in (profile.get("skills") or {}).items():
        units.append((f"Skills: {cat}", ", ".join(items)))
    for ed in profile.get("education") or []:
        # Courses only, as in the embedding section below: a research interest is not proof. On this
        # line it made SLAM a "have", and the letter built from the profile said
        # "My M.Eng coursework included ... SLAM ... Computer Vision ... Digital
        # Twin" - all four only research interests (NVIDIA, 2026-10-03).
        courses = ed.get("coursework") or []
        if courses:
            units.append((f"Education: {ed['degree']}", ", ".join(courses)))
        if ed.get("thesis"):
            units.append((f"Thesis: {ed['degree']}", ed["thesis"]))
    return units


# A language requirement is judged from the profile's languages, not by words:
# "German" and "English" are stop words, so "German language" came down to
# "language" and was "proven" by the Programming Languages line.
_LANGUAGES = {"german": "german", "deutsch": "german", "english": "english",
              "englisch": "english", "french": "french", "dutch": "dutch", "spanish": "spanish",
              "italian": "italian", "polish": "polish", "swedish": "swedish", "danish": "danish",
              "norwegian": "norwegian", "finnish": "finnish", "czech": "czech",
              "portuguese": "portuguese", "chinese": "chinese", "mandarin": "chinese",
              "japanese": "japanese", "korean": "korean", "urdu": "urdu", "hindi": "hindi",
              "arabic": "arabic", "russian": "russian", "turkish": "turkish"}
_LANGUAGE_SKILL = re.compile(r"^\s*(?:(?:fluent|good|very good|excellent|business)\s+)?(" +
                             "|".join(_LANGUAGES) + r")(?:\s+(?:language|proficiency|skills|"
                             r"fluency|knowledge|communication))?\s*(?:\(.*\))?\s*$", re.I)


def _language_status(skill: str, profile: dict, job_description: str):
    """(status, evidence) for "German language", "English", ...; None for other skills.
    German needs the level the ad asks for (B2 if it names none), others B2."""
    m = _LANGUAGE_SKILL.match(skill)
    if not m:
        return None
    lang = _LANGUAGES[m.group(1).lower()]
    need = 4
    if lang == "german":
        need = checks.german_requirement(job_description)[0] or 4
    for entry in profile.get("languages") or []:
        if _LANGUAGES.get(str(entry.get("language", "")).lower().strip()) == lang:
            level_text = str(entry.get("level", "")).strip()
            lvl = level_text.lower()
            have = CEFR_ORDER.get(lvl) or next(
                (n for w, n in sorted(LEVEL_WORDS.items(), key=lambda x: -len(x[0])) if w in lvl), 1)
            proof = f"Languages: {entry.get('language')} ({level_text or 'level not stated'})"
            return ("have" if have >= need else "gap"), proof
    return "gap", ""


def _word_rx(word: str):
    """A skill word and its forms: "PCB" -> PCBs, "design" -> designed. The end is
    bounded: "contr..." (control) matched "Contributed" and made a UAV bullet the
    proof of "control systems" (2026-10-11)."""
    return re.compile(rf"\b{re.escape(word[:max(5, len(word) - 2)])}[a-z]{{0,5}}\b", re.I)


def _near(line: str, patterns: list, slack: int = 3) -> bool:
    """Every pattern matches within one short stretch of the line: at most `slack`
    other words between them. Words scattered over a bullet are not the skill:
    "Automated workflows in ANSYS ... reducing test downtime" proved "automated
    testing" (Fraunhofer IPA, 2026-12-09)."""
    if len(patterns) < 2:
        return True
    tokens = list(re.finditer(r"\S+", line))
    hits = [{i for i, t in enumerate(tokens) if p.search(t.group(0))} for p in patterns]
    if not all(hits):
        return False
    width = len(patterns) + slack
    return any(all(any(abs(j - i) < width for j in h) for h in hits) for i in hits[0])


def _stems(text: str) -> set:
    return {w.lower()[:5] for w in checks._WORD.findall(text)
            if w.lower() not in checks._STOP and w.lower() not in checks._HR_WORDS and len(w) >= 4}


def analyse_gaps(profile: dict, requirements: list, call, log,
                 job_description: str = "", embed_url: str = None) -> list:
    """Add status/evidence to each requirement.

    have   - every specific word of the skill is backed by the profile: a profile
             term (fit_score vocabulary) or the word itself appears in a profile
             line (bullets, skills, coursework, job titles, project names), or the
             model verified a line found by meaning ("yes")
    likely - only part of it is backed ("drone swarms": drones yes, swarms no), the
             model judged a line found by meaning "partly", or (without
             embeddings) proposed a line that shares a real word; shown for you
             to judge, never used in the CV
    gap    - nothing in the profile supports it
    """
    scorer = FitScorer(profile)
    units = evidence_units(profile)
    out, unresolved = [], []
    for r in requirements:
        lang = _language_status(r["skill"], profile, job_description)
        if lang:
            status, proof = lang
            out.append(dict(r, terms=[], evidence=[proof] if proof else [], status=status,
                            source="languages"))
            continue
        # Match the skill NAME only. Matching the ad's quote too marked "LiDAR sensing"
        # as proven because its quote ("Experience with ROS, LiDAR, or simulation")
        # also names ROS, which the profile has.
        skill = r["skill"]
        terms = [(key, pats) for key, pats, _w in scorer.terms
                 if any(p.search(skill) for p in pats)]
        lines = [f"{label}: {line}" for label, line in units
                 if any(p.search(line) for _k, pats in terms for p in pats)]
        # Words of the skill the vocabulary match did not cover, e.g. "swarms".
        rest = skill
        for _k, pats in terms:
            for p in pats:
                rest = p.sub(" ", rest)
        leftover = [w.lower() for w in checks._WORD.findall(rest)
                    if w.lower() not in checks._STOP and w.lower() not in _GENERIC]
        # every part of the skill: its vocabulary terms and its other words
        parts = [pats for _k, pats in terms] + [[_word_rx(w)] for w in leftover]
        # A skill named literally in a project name / degree / line counts too. A job
        # title alone does not: "Artificial Intelligence Engineer @ SOCO" proved
        # "artificial intelligence" with an ANSYS-workflow bullet (TUM, 2026-11-13).
        # Such a title match is kept below as "likely", for the candidate to judge.
        def says(label, line, w):
            return _word_rx(w).search(line if " @ " in label else f"{label} {line}")
        # ... close together in a work or project bullet (skills, coursework and
        # other list lines name each item apart, so there the words may be anywhere)
        # In a bullet the skill's generic words count too: with "testing" set aside as
        # generic, "automated" alone matched "Automated workflows in ANSYS ..." and
        # proved "automated testing" (Fraunhofer IPA, 2026-12-09).
        generic = [w.lower() for w in checks._WORD.findall(rest)
                   if w.lower() in _GENERIC and w.lower() not in checks._STOP]

        def close(label, line, pats):
            prose = " @ " in label or label.startswith("Project")
            return not prose or _near(line, pats + [_word_rx(w) for w in generic])
        literal = [f"{label}: {line}" for label, line in units
                   if leftover and all(says(label, line, w) for w in leftover)
                   and close(label, line, [_word_rx(w) for w in leftover])]
        title_only = [f"{label}: {line}" for label, line in units if leftover and " @ " in label
                      and all(_word_rx(w).search(label.split(" @ ")[0]) for w in leftover)]
        if literal:
            lines, leftover = literal + lines, []
        elif title_only and not lines:
            lines = title_only[:1]           # words still unmatched -> "likely" below
        # A job or project bullet naming every word of the skill is better proof than
        # a skills list: "PCB design" was proven by "Skills: PCB troubleshooting ..."
        # while "designed and manufactured 2-layer PCBs" went unused, and the letter
        # for a PCB job never mentioned it (Fraunhofer, 2026-10-04).
        if lines:
            # short words too ("PCB"), which checks._WORD skips; generic words count
            # here: without "systems", "control systems" promoted "traffic control"
            # (the UAV project) over the Control Systems course (2026-10-11)
            words = [w.lower() for w in re.findall(r"[A-Za-z][A-Za-z0-9+#]+", skill)
                     if w.lower() not in checks._STOP]
            done = [f"{label}: {line}" for label, line in units
                    if words and not label.startswith(("Skills:", "Education:"))
                    and all(_word_rx(w).search(line) for w in words)]
            lines = done + [l for l in lines if l not in done]
        # Every part of a compound skill in ONE line: "UAV navigation" was "have" from
        # "a robot platform for path planning and navigation" - a ground robot, the
        # UAV came from no line at all (DLR LiDAR, 2026-10-11). A skill listing
        # alternatives ("C++ or Python", "C/C++") needs any one of them.
        alternatives = re.search(r"\bor\b|\boder\b|/|,", skill, re.I)
        partial = False
        if len(parts) >= 2 and not alternatives and lines:
            def near_parts(l):
                label, _, line = l.partition(": ")
                if not (" @ " in label or label.startswith("Project")):
                    return True
                # each part by its first pattern that the line contains
                pats = [next((p for p in group if p.search(line)), group[0]) for group in parts]
                return _near(line, pats)
            full = [l for l in lines if all(any(p.search(l) for p in group) for group in parts)
                    and near_parts(l)]
            partial = not full
            lines = full + [l for l in lines if l not in full]
        if not parts:
            # (parts, not the leftover words: those are emptied once a line names them,
            # and "traffic observation", named by the UAV project, was then taken for
            # generic words and shown as "likely", 2026-10-11)
            # Only generic words ("programming knowledge"): too vague to call a gap -
            # calling it one once made a letter say "I do not have programming
            # knowledge" for a candidate who knows Python and C++.
            words = [w.lower() for w in checks._WORD.findall(skill) if w.lower() not in checks._STOP]
            lines = [f"{label}: {line}" for label, line in units
                     if any(re.search(rf"\b{re.escape(w[:max(5, len(w) - 3)])}", f"{label} {line}", re.I)
                            for w in words)]
            status = "likely"
        elif lines and not leftover and not partial:
            status = "have"
        elif lines:
            status = "likely"          # partly backed: shown, never used in the CV
        else:
            status = "gap"
        item = dict(r, terms=[k for k, _ in terms] if status == "have" else [],
                    evidence=lines[:2], status=status,
                    source="vocabulary" if lines else "")
        out.append(item)
        if item["status"] == "gap":
            unresolved.append(item)

    # Meaning-based matching for what the vocabulary missed ("control engineering"
    # vs the course "Control Systems"). Falls back to the model proposing a line.
    # Gaps only: "likely" marks a partial vocabulary match ("drone swarms": drones
    # yes, swarms no), and a high similarity would wrongly prove the missing part.
    open_reqs = [r for r in out if r["status"] == "gap"]
    if open_reqs and embed_url:
        try:
            verdicts = _match_by_meaning(open_reqs, profile, call, embed_url)
        except EmbedError as exc:
            log(f"Meaning-based matching unavailable ({exc}); using the model instead.")
        else:
            proven = 0
            for req, (status, line) in zip(open_reqs, verdicts):
                if status == "have" and not _backs(req["skill"], line):
                    status = "likely"      # shown for you to judge, never used in the CV
                if status != "gap":
                    req.update(status=status, source="meaning", evidence=[line])
                    proven += status == "have"
            if proven:
                log(f"Meaning-based matching proved {proven} more requirement(s).")
            unresolved = []          # replaces the model's line proposal below
    if unresolved:
        try:
            raw = call(evidence_prompt(unresolved, units), max_tokens=600,
                       schema=EVIDENCE_SCHEMA, temperature=0)
            links = json.loads(raw).get("links", [])
        except (ValueError, AttributeError):
            links = []
        for link in links:
            try:
                req = unresolved[int(link.get("requirement")) - 1]
                idx = int(link.get("line"))
            except (TypeError, ValueError, IndexError):
                continue
            if not 1 <= idx <= len(units):
                continue            # the model pointed at a line that does not exist
            label, line = units[idx - 1]
            shared = _stems(f"{req['skill']} {req['quote']}") & _stems(line)
            if shared:
                req.update(status="likely", source="model", evidence=[f"{label}: {line}"])
    _mark_alternatives(out, job_description or "")
    have = sum(r["status"] == "have" for r in out)
    alt = sum(r["status"] == "alternative" for r in out)
    likely = sum(r["status"] == "likely" for r in out)
    log(f"Gap analysis: {have} proven by your profile, "
        + (f"{alt} met through an alternative you have, " if alt else "")
        + f"{likely} possibly, {len(out) - have - alt - likely} not in your profile")
    return out


def _match_by_meaning(reqs: list, profile: dict, call, embed_url: str) -> list:
    """[(status, evidence line)] per requirement: expand it into concrete terms
    (one call for all), rank profile lines by meaning, and have the model judge
    the top three. "yes" -> have, "partly" -> likely, otherwise gap. The verdict
    decides, not the similarity: nomic scored "serial communication buses" vs
    the UART/I2C/SPI bullet 0.58, below unrelated pairs."""
    try:
        raw = call(expand_prompt(reqs), max_tokens=min(4000, 150 * len(reqs) + 200),
                   schema=EXPAND_SCHEMA, temperature=0)
        found = {int(e["requirement"]): [str(t) for t in e.get("terms") or []][:8]
                 for e in json.loads(raw).get("expansions", [])}
    except (ValueError, AttributeError, KeyError, TypeError):
        found = {}
    terms = [found.get(i, []) for i in range(1, len(reqs) + 1)]
    out = []
    for req, top, extra in zip(reqs, rank(reqs, profile, embed_url, terms=terms), terms):
        try:
            raw = call(verify_prompt(req, [item for _s, _l, item in top]),
                       max_tokens=300, schema=VERIFY_SCHEMA, temperature=0)
            said = {int(v["line"]): v["verdict"] for v in json.loads(raw).get("verdicts", [])}
        except (ValueError, AttributeError, KeyError, TypeError):
            said = {}
        best = ("gap", "")
        for i, (_s, line, _item) in enumerate(top, 1):
            if said.get(i) == "yes":
                best = ("have", line)
                break
            if said.get(i) == "partly" and best[0] == "gap":
                best = ("likely", line)
        if best[0] != "gap" and not _shares(f"{req['skill']} {' '.join(extra)}", best[1]):
            best = ("gap", "")
        if best[0] == "have" and _scattered(req["skill"], best[1]):
            best = ("likely", best[1])
        out.append(best)
    return out


def _scattered(skill: str, line: str) -> bool:
    """Every word of a multi-word skill is in a work or project line, but far apart:
    the judge read the words, not the work. It said "yes" to "Automated workflows in
    ANSYS ... reducing test downtime" for "automated testing" (Fraunhofer IPA,
    2026-12-09), so such a match is shown as "? check" instead of proven."""
    label = line.partition(": ")[0]
    if not (" @ " in label or label.startswith("Project")):
        return False
    words = [w for w in checks._WORD.findall(skill) if w.lower() not in checks._STOP]
    # a shorter stem than _word_rx: "testing" must find "test downtime"
    pats = [re.compile(rf"\b{re.escape(w[:max(4, len(w) - 3)])}[a-z]*", re.I) for w in words]
    return len(pats) >= 2 and all(p.search(line) for p in pats) and not _near(line, pats)


def _shares(words_text: str, line: str) -> bool:
    """The line names at least one specific word of the requirement or of the terms
    the model expanded it into ("serial buses" -> UART, I2C, SPI). The model linked
    "Microsoft Office" to "Developed software for avionics" and "electric drive
    control" to a path-planning bullet (BMW ad), sharing no word at all."""
    words = {w for w in checks._WORD.findall(words_text)
             if w.lower() not in checks._STOP and w.lower() not in _GENERIC}
    words |= set(re.findall(r"\b[A-Z0-9]{2,}\b", words_text))       # UART, I2C, CAN
    return any(re.search(rf"(?<![a-z0-9]){re.escape(w.lower()[:max(5, len(w) - 2)])}", line.lower())
               for w in words)


def _mark_alternatives(reqs: list, job_description: str) -> None:
    """'Python, C++ and/or Matlab': when the profile proves one item of an
    either/or line, the others on that line are not gaps. They become
    'alternative' - met for coverage, but still never claimed (gap_terms keeps
    them off-limits in the letter)."""
    groups = [_norm(g) for g in checks.or_groups(job_description)]
    for r in reqs:
        if r["status"] == "have":
            continue
        for g in groups:
            if not _quoted(r["quote"], g):
                continue
            met = [o for o in reqs if o["status"] == "have" and _quoted(o["quote"], g)]
            if met:
                r.update(status="alternative", evidence=[f"met via {met[0]['skill']} "
                                                         f"(the ad accepts either)"])
                break
    # "C/C++", "Python/MATLAB": a slash pair is either/or too. "C" from "C/C++" stood as
    # "? check" with no proof beside a proven C++ (TUM, 2026-11-13).
    pairs = [[t.strip().lower() for t in re.split(r"\s*/\s*", m)]
             for m in re.findall(r"[A-Za-z][\w+#.]*(?:\s*/\s*[A-Za-z][\w+#.]*)+", job_description or "")]
    # ... and so is a list of examples in brackets: "Very good programming skills (e.g.
    # Matlab, Python, C, C++)" - any one of them meets the line (AVS ad, 2026-11-15)
    for intro, items in re.findall(r"\(\s*(e\.\s?g\.|z\.\s?b\.|such as|for example|wie)?\s*([^()]{2,120})\)",
                                   job_description or "", re.I):
        tokens = [t.strip(" .").lower() for t in re.split(r",|\bor\b|\boder\b|\band\b|\bund\b", items) if t.strip(" .")]
        if len(tokens) >= 2 and (intro or len(tokens) >= 3) and all(len(t.split()) <= 3 for t in tokens):
            pairs.append(tokens)
    have = {o["skill"].strip().lower(): o["skill"] for o in reqs if o["status"] == "have"}
    for r in reqs:
        if r["status"] in ("have", "alternative"):
            continue
        for tokens in pairs:
            if r["skill"].strip().lower() in tokens:
                other = next((have[t] for t in tokens if t in have and t != r["skill"].strip().lower()), "")
                if other:
                    r.update(status="alternative",
                             evidence=[f"met via {other} (the ad accepts either)"])
                    break


def coverage(requirements: list) -> dict:
    req = [r for r in requirements if r["priority"] == "required"]
    pref = [r for r in requirements if r["priority"] == "preferred"]
    met = ("have", "alternative")
    return {"required": len(req), "required_have": sum(r["status"] in met for r in req),
            "required_likely": sum(r["status"] == "likely" for r in req),
            "preferred": len(pref), "preferred_have": sum(r["status"] in met for r in pref)}


# Words too common to count as a claimed skill on their own ("global", "analysis").
# Packaging words too: "Nav2 framework" stayed "possibly" though Skills names Nav2, and
# with no required skill proven the cover letter was skipped (Fraunhofer, 2026-11-04).
_GENERIC = set("""global local general analysis analyse analyze testing support development
knowledge programming systems system design research methods method technical technology
technologies management maintenance strategies strategy efficiency scalability performance
assessment environment environments application applications data field
real world time multiple sensor sensors engineering engineer
framework frameworks stack stacks library libraries toolkit toolkits toolchain""".split())


def _backs(skill: str, line: str) -> bool:
    """The profile line names more than half of the skill's specific words. Used on
    a model's "yes" from meaning-based matching: Qwen3-4B said yes to "motor machine
    design" for a 4-DOF manipulator bullet and to "test procedures" for "added one
    test case" (BMW ad, 2026-09-30), and both were reported as proven."""
    words = [w for w in checks._WORD.findall(skill)
             if w.lower() not in checks._STOP and w.lower() not in _GENERIC]
    if not words:
        return True
    hits = sum(bool(re.search(rf"\b{re.escape(w.lower()[:max(5, len(w) - 2)])}", line, re.I))
               for w in words)
    return hits * 2 > len(words)


def gap_terms(requirements: list, profile: dict) -> set:
    """Words of requirements the profile does not PROVE (gaps and "? check" ones)
    that the profile never uses - they must not appear in anything written on the
    candidate's behalf. ("LiDAR sensing" was only "possibly" met via "sensors",
    and a recruiter message then claimed LiDAR experience.)"""
    blob = checks._profile_blob(profile)
    terms = set()
    for r in requirements:
        if r["status"] == "have":
            continue
        skill = r["skill"].lower().strip()
        if skill and skill not in blob:
            terms.add(skill)
        # 4+ letters: "LiDAR" (5) slipped through a 6-letter minimum and was then
        # claimed in a recruiter message. Acronyms like "PVD" count at any length.
        terms |= {w.lower() for w in checks._WORD.findall(r["skill"])
                  if len(w) >= 4 and w.lower() not in blob and w.lower() not in checks._STOP
                  and w.lower() not in _GENERIC}
        terms |= {a.lower() for a in re.findall(r"\b[A-Z][A-Za-z]*[A-Z]\w*\b", r["skill"])
                  if a.lower() not in blob}
    return terms


# -------------------------------------------------------------- 4. rewrite plan

def make_plan(profile: dict, job_description: str, requirements: list, lang: str,
              jd_lang: str) -> list:
    """One entry per experience bullet: which of its own keywords to bring forward.

    Only terms the bullet already contains are ever planned, so the plan cannot
    add a skill. Without extracted requirements, falls back to profile terms the
    ad mentions.
    """
    mapping = checks.term_mapping(profile, job_description)
    wanted = {k for r in requirements if r["status"] == "have" for k in r["terms"]}
    if requirements:
        mapping = [m for m in mapping if m[0] in wanted]
    align = jd_lang == lang
    plan = []
    for i, job in enumerate(profile.get("experience") or [], 1):
        for j, bullet in enumerate(job.get("bullets") or [], 1):
            keep = checks.present_terms(bullet, mapping)
            pairs = checks.bullet_mapping(bullet, mapping) if align else []
            plan.append({"job": i, "bullet": j, "employer": job.get("employer"),
                         "title": job.get("title"), "end": job.get("end"), "text": bullet,
                         "keep": keep, "pairs": pairs, "edit": bool(keep or pairs),
                         "relevance": checks.relevance(bullet, mapping)})
    return plan


# ==========================================================================
# Meaning-based matching with embeddings (was ats_embed.py)
# ==========================================================================

EMBED_MODEL = os.environ.get("ATS_EMBED_MODEL", "nomic-embed-text")
_cache: dict | None = None


def _cache_file() -> Path:
    """In the app's data folder: next to the code is a temporary folder in the .exe."""
    try:
        from linkedin_jobs import data_dir
        return data_dir() / "embed_cache.json"
    except Exception:  # noqa: BLE001
        return Path(__file__).resolve().parent / "embed_cache.json"


class EmbedError(RuntimeError):
    pass


def _load_cache() -> dict:
    global _cache
    if _cache is None:
        try:
            _cache = json.loads(_cache_file().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            _cache = {}
    return _cache


def _save_cache() -> None:
    try:
        _cache_file().write_text(json.dumps(_cache), encoding="utf-8")
    except OSError:
        pass                    # a read-only install just re-embeds next time


def embed(texts: list, base_url: str, model: str = EMBED_MODEL, timeout: int = 300) -> list:
    """One unit-length vector per text (texts carry their nomic prefix)."""
    cache = _load_cache()
    key = lambda t: hashlib.sha1(f"{model}\n{t}".encode("utf-8")).hexdigest()
    todo = [t for t in dict.fromkeys(texts) if key(t) not in cache]
    base = base_url.rstrip("/")
    # Ollama's own endpoint, or the OpenAI-style one when the address ends in /v1
    openai = base.endswith("/v1")
    for i in range(0, len(todo), 64):
        batch = todo[i:i + 64]
        req = urllib.request.Request(
            f"{base}/embeddings" if openai else f"{base}/api/embed",
            data=json.dumps({"model": model, "input": batch}).encode("utf-8"),
            headers={"content-type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            vectors = ([d["embedding"] for d in sorted(data["data"], key=lambda d: d["index"])]
                       if openai else data["embeddings"])
        except Exception as e:  # noqa: BLE001 - any failure means "no embeddings"
            raise EmbedError(f"embedding model '{model}' not available at {base_url}: {e}")
        for text, v in zip(batch, vectors):
            n = math.sqrt(sum(x * x for x in v)) or 1.0
            cache[key(text)] = [x / n for x in v]
    if todo:
        _save_cache()
    return [cache[key(t)] for t in texts]


def cosine(a: list, b: list) -> float:
    return sum(x * y for x, y in zip(a, b))       # vectors are unit length


# ------------------------------------------------------------ profile items

def profile_items(profile: dict) -> list:
    """(text to embed, evidence line as ats_plan labels it) for every piece
    of the profile that can prove a skill. List lines (skills, coursework) are
    split into single items: "Gazebo" compared against a 13-tool line scored
    low because the other 12 tools dilute it."""
    items = []
    for e in profile.get("experience") or []:
        for b in e.get("bullets") or []:
            items.append((b, f"{e['title']} @ {e['employer']}: {b}"))
    for p in profile.get("projects") or []:
        # the bullet alone: with the project name in front, "XR Simulation of
        # Factory" pulled unrelated requirements ("robot simulation") to its bullets
        for b in p.get("bullets") or []:
            items.append((b, f"Project: {p['name']}: {b}"))
    for cat, values in (profile.get("skills") or {}).items():
        line = f"Skills: {cat}: {', '.join(values)}"
        items += [(f"{v} ({cat})", line) for v in values]
    for ed in profile.get("education") or []:
        # Courses only: a research interest is not proof, and on this line it
        # would read as coursework in the letter built from the profile.
        courses = ed.get("coursework") or []
        line = f"Education: {ed['degree']}: {', '.join(courses)}"
        items += [(f"{c} (course, {ed['degree']})", line) for c in courses]
        if ed.get("thesis"):
            items.append((ed["thesis"], f"Thesis: {ed['degree']}: {ed['thesis']}"))
    return items


def rank(requirements: list, profile: dict, base_url: str, top: int = 3,
         terms: list = None) -> list:
    """For each requirement, the `top` best profile items as
    [(score, evidence line, item text)], best first, one entry per line.
    `terms[i]` are concrete terms for requirement i ("serial communication
    buses" -> UART, I2C, SPI); they pull in lines that name an instance of the
    skill rather than the skill itself. Each item scores the higher of the skill
    name alone and the name with its terms: with the terms only, "motor control"
    pushed a PCB bullet above the course "Control Systems" for "control
    engineering". (The ad's quote, "Good knowledge of ...", only added noise.)"""
    items = profile_items(profile)
    terms = terms or [[] for _ in requirements]
    plain = [f"search_query: {r['skill']}" for r in requirements]
    wide = [f"search_query: {r['skill']}: {', '.join(t)}" for r, t in zip(requirements, terms) if t]
    vecs = embed(plain + wide + [f"search_document: {t}" for t, _l in items], base_url)
    iv = vecs[len(plain) + len(wide):]
    wide_vecs = iter(vecs[len(plain):len(plain) + len(wide)])
    out = []
    for q, t in zip(vecs[:len(plain)], terms):
        qs = [q, next(wide_vecs)] if t else [q]
        best = {}
        for (text, line), v in zip(items, iv):
            s = max(cosine(x, v) for x in qs)
            if line not in best or s > best[line][0]:
                best[line] = (s, line, text)
        out.append(sorted(best.values(), reverse=True)[:top])
    return out


# ==========================================================================
# was ats_prompts.py until 2026-12-08
# ==========================================================================

LANGUAGE_NAMES = {"en": "English", "de": "German"}

# Sent with every call - extraction, CV bullets, the letter writer and the judge.
SYSTEM = ("You write and check job-application text for one candidate. Follow the output "
          "format exactly. Never state anything about the candidate that the facts you are "
          "given do not say, and never translate names of schools, companies or job titles.")


# ------------------------------------------------------------ experience bullets
# One bullet per request, and the model is only told which of the bullet's own
# terms to rephrase in the job ad's wording. In testing, qwen2.5-7b given the ad
# (or even just the role title, or a free keyword list) rewrote bullets into the
# ad's tasks - "Integrated LiDAR sensors into a drone swarm" for a manipulator
# project - and upgraded "coordinated with teams" to "led teams".

# Fixed rules first, the bullet's own details last (prompt cache, 2026-10-11).
BULLET = """Lightly edit the CV bullet at the end.

Rules:
- Keep its exact meaning and every number, tool and fact. Add nothing new.
- Do not make the role sound bigger ("coordinated" must not become "led").
- Plain verbs. Never use enhance, boost, elevate, ensure, leverage, showcase,
  spearhead or similar CV buzzwords.
- Start with a verb in the tense given below, ideally the original one. Put the job
  keywords listed below, which the bullet already contains, right after that verb so
  they stand out.
- At most 30 words, in the language given below.

Answer as JSON: "text" = the edited bullet, "keywords_used" = the keywords from
the list below that the edited bullet contains.

Tense: {tense}. Language: {language}.
Job keywords: {keep}
{mapping}{extra}
Bullet: {bullet}"""


def bullet_prompt(bullet: str, mapping: list, keep: list, tense: str, lang: str,
                  problems: list = None) -> str:
    extra = ""
    if problems:
        extra = "\n- Your previous edit was rejected: " + "; ".join(problems) + "."
    wording = ""
    if mapping:
        wording = ("- Use the job ad's wording for these terms the bullet already mentions:\n"
                   + "\n".join(f'  "{own}" -> "{ad}"' for own, ad in mapping) + "\n")
    return BULLET.format(
        mapping=wording, keep=", ".join(keep),
        tense=tense, language=LANGUAGE_NAMES.get(lang, "English"), extra=extra,
        bullet=bullet)


# ------------------------------------------------------------------ writing style
# Adapted from Dr Kriukow's "write like a human" prompt: the points that make an
# application read as written by a person. Left out: its academic tone, passive
# voice and meta-discourse ("as mentioned earlier"), which do not suit a one-page
# letter, and its goal of beating AI detectors - the aim here is clear, specific text.

STYLE = """Writing style (sound like a careful person, not a template):
- Mix short, direct sentences with longer ones. Do not start two sentences in a row
  with the same word, and do not repeat a phrase close to itself.
- Plain, everyday words. Never use: enhance, boost, elevate, ensure, crucial,
  leverage, delve, foster, pivotal, seamless, showcase, underscore, robust,
  cutting-edge, dynamic, passionate, thrilled, journey, testament, "aligns perfectly".
- No inflated or dramatic statements, no metaphors, no suspense, no sweeping opening
  about the field; start with the role and a fact.
- Say what something is. Never "not X but Y", "rather than", or "extends beyond".
- Avoid lists of three: use two items, or split them over two sentences.
- At most one ", doing something" clause in the whole text.
- Do not end a paragraph with a summary sentence; let paragraphs differ in length.
- No contractions, no slang. Professional and first person, not academic."""


# ------------------------------------------------------------------ cover letter

def compact_profile(profile: dict) -> str:
    """The profile without contact details - the letter's header comes from code."""
    keep = {k: v for k, v in profile.items() if k not in ("personal", "_comment")}
    keep["title"] = (profile.get("personal") or {}).get("title", "")
    return json.dumps(keep, ensure_ascii=False, separators=(",", ":"))


# The rules every model-written sentence about the candidate is held to. The writer,
# the style pass, the recruiter message and both checkers state the same ones, so
# no step asks for what a later step deletes (2026-10-04: the letter prompt asked
# for "transferable skills" and "listed only" requirements, which the clean-up
# then cut as inference and tool lists).
CLAIM_RULES = """- State only what the facts say. Never add a skill, tool, task, purpose, result,
  benefit, number, place or responsibility - not even a likely one ("to improve
  reliability", "strong skills in", "hands-on experience building").
- Keep each fact's own verbs and scope: "coordinating with teams" stays "with teams"
  (not "coordinated teams" or "led"), "1 new feature" stays one, an unfinished degree
  stays unfinished.
- One fact per claim: never join two separate facts into one claim (code from one task
  "for" another task, work at one employer placed at another).
- RESEARCH INTERESTS are interests only. The candidate may say they are interested in
  them - never that they studied, used, focus on, or have skills or experience in them.
- Write school, company and job titles exactly as the facts write them; never translate.
- Do not say how a fact matches, prepares for or aligns with the job; state the fact."""


# The opening every writer prompt shares, word for word: rules, style, job and facts.
# Ollama keeps the last prompt it read per model and re-reads only what changed,
# so the recruiter message, a rewrite and the style revision skip the ~2,000 tokens
# the letter prompt already read - with the task at the END, not the start
# (2026-10-11; the 27B writer reads a prompt slowly, partly from system memory).
WRITER_CONTEXT = """Rules for every sentence about the candidate:
{claims}

{style}

JOB:
{jd}

CANDIDATE FACTS (the only things you may state about the candidate; each has an ID):
{profile}

"""

COVER = WRITER_CONTEXT + """TASK: Write the BODY of a cover letter in {language} for the job above, as the
candidate.

Content:
- Choose at most FOUR work or project facts - the ones that best match the numbered
  requirements under JOB (a "proof (work done)" line is such a fact). Say what the
  candidate did in each, joining related facts into flowing sentences.
- Say where each fact happened: the job and employer, lab or project written before
  the colon in the fact. Vary how: put the place first in one paragraph and at the end
  of the sentence in another ("I wrote C++/Python code for the computation engine at
  SOCO Engineers GmbH"). Never begin two paragraphs the same way, and never begin one
  with "As a", "As an", "During my time" or "In a project". Do not paste the facts one
  after another as a list.
- Write ONE sentence on what drew the candidate to this role: name one specific thing
  the ad says the team builds or works on (a product, method or problem, not just the
  field), in your own words ("What drew me to the role is the team's work on ...").
  Take it from the description of the tasks: the job title, the employer's name and
  the team's name are not such a thing, and repeating them says nothing.
  Say only what the ad says about it - no praise of the company - and nothing about
  the candidate's own skills, work or experience in that sentence. End it with [J].
- A requirement whose proof is "listed only" (a skill or course) may be named in one
  short sentence. Never list tools or skills in bulk: name at most three tools in
  the whole letter, each inside a sentence about what the candidate did.
- The candidate does NOT have: {gaps}. Do not claim them and do not mention them - no
  "keen to learn" sentence.
- Research interests and coursework only where they match this job; never list
  them all.
- Never write a sentence that only restates a job requirement ("C++ is required for
  this role"), and never claim contact or collaboration with the employer.
- Follow the rules and the writing style above for every sentence.

Form: 3 or 4 paragraphs separated by one blank line, 180-280 words. (1) one plain
sentence naming the role and the company, the sentence on what drew the candidate, and
their current studies; (2) and (3) the chosen facts; (4) optional: one more matching fact. First person ("I"); never address the reader as "you" or
write "we"/"our" as the company; never copy sentences from the job ad. No salutation,
sign-off, date, address or markdown.

Citations - required:
- Every fact above has an ID (F1, F2, ... and I1 for research interests). End EVERY
  sentence with the IDs of the facts it uses, in square brackets: "... computation
  engine [F9]." or "... [F3, F9]." The "proof" lines under JOB are copies of these
  facts: cite the matching ID.
- A sentence about the job, the company or the candidate's motivation that states
  nothing the candidate did or has ends with [J].
- A sentence may say only what its cited facts say.

Output only the cover letter body, with the citations."""

# "exact title ... never translated": Qwen3-4B translated the BMW title's
# "Flussregelung" (flux control) as "river regulation".
RECRUITER_ONLY = WRITER_CONTEXT + """TASK: Write a short message in {language} from the candidate to
a recruiter about the job above, as JSON with three fields, each ONE sentence:
- "intro": in the first person ("I am ..."), who the candidate is and which role they
  are writing about - the role's exact title from the job, copied as written,
- "evidence": ONE piece of work that fits the role - a job or project fact (a line
  with a job title and employer, or "Project:"), never an education, coursework,
  skills or language line - said in the fact's own words with "I" and naming where
  it happened. Only the fact - do not add that it matches, demonstrates or relates
  to a requirement,
- "question": a low-pressure question about the role, team or research, ending with
  a question mark. Never ask the recipient about their own preferences or whether
  THEY want to apply - they are hiring, not applying.
Never claim a relationship, prior contact or interest in the employer's past work. No
greeting ("Dear ..."), no thanks or signature.{recruiter_line} Follow the rules and the
writing style above. Do not write the fact IDs (F1, F2, ...) in the message.

Output only the JSON."""

# Structured output: Ollama constrains decoding to this shape, so the message
# always has exactly three parts. (In testing the free-text prompt produced two
# sentences as often as three.)
RECRUITER_SCHEMA = {
    "type": "object",
    "properties": {"intro": {"type": "string"}, "evidence": {"type": "string"},
                   "question": {"type": "string"}},
    "required": ["intro", "evidence", "question"],
}


_SENTENCE = re.compile(r"(?<=[.!?])\s+")
# The recruiter prompt shares the letter's numbered facts (for the prompt cache);
# an "[F3]" the writer copies anyway is removed here.
_CITE_TAG = re.compile(r"\s*\[(?:[FIJ]\d*\s*,?\s*)+\]")


def _uncite(text: str) -> str:
    return _CITE_TAG.sub("", text or "")


def join_recruiter(raw: str) -> str:
    """The three JSON parts as one three-sentence message.

    The schema guarantees three parts but not one sentence per part, so each
    part is trimmed: the first sentence of intro and evidence, and the sentence
    that asks the question. Falls back to the raw text if the backend ignored
    the schema.
    """
    try:
        d = json.loads(raw)
    except ValueError:
        return _uncite(raw).strip()
    if not isinstance(d, dict):
        return _uncite(raw).strip()

    def sentences(key):
        return [s.strip() for s in _SENTENCE.split(_uncite(d.get(key) or "").strip()) if s.strip()]

    intro, evidence, question = sentences("intro"), sentences("evidence"), sentences("question")
    ask = _just_question(next((s for s in question if s.endswith("?")),
                              question[-1] if question else ""))
    # Each part ends a sentence: an evidence part without its full stop ran into the
    # question ("... Technische Hochschule Deggendorf What does the team ...?",
    # Fraunhofer 2026-10-11).
    ended = lambda s: s if not s or s[-1] in ".!?" else s + "."
    return " ".join(ended(x) for x in (intro[:1] + evidence[:1] + [ask]) if x).strip()


# A question word starting a new sentence that has no full stop before it.
_RUN_ON_QUESTION = re.compile(r"(?<=\w)\s+(?=(?:What|How|Which|Who|Could|Would|Can|Is|Are|Do|Does|"
                              r"Did|When|Where|Why|Will|Should|May)\b[^?]*\?\s*$)")


def _just_question(text: str) -> str:
    """Only the question: "I wrote and debugged C++/Python code ... at SOCO Engineers
    GmbH What does the team expect ...?" -> "What does the team expect ...?". The
    writer put a second example in the question field without a full stop, and the
    message passed as three sentences while reading as four (Fraunhofer, 2026-10-11)."""
    m = _RUN_ON_QUESTION.search(text or "")
    # only when what comes before is a statement, not the question's own start
    # ("Could you tell me ... and What tools ...?" stays whole)
    if not m or _QUESTION_START.match(text):
        return text
    return text[m.end():]


_QUESTION_START = re.compile(r"\s*(?:What|How|Which|Who|Could|Would|Can|Is|Are|Do|Does|Did|When|"
                             r"Where|Why|Will|Should|May|I would like to know|I wonder)\b", re.I)


def cover_only_prompt(profile: dict, job: str, lang: str, gaps: str,
                      facts: str = "") -> str:
    """The letter prompt. `facts`: the numbered fact list ("F7: ...", "I1: ...") from
    the pipeline; every sentence must cite the IDs it uses, so it can be checked
    against those facts alone. The pipeline strips the citations before anything is
    shown."""
    return COVER.format(language=LANGUAGE_NAMES.get(lang, "English"),
                        gaps=gaps or "none listed", jd=job, style=STYLE,
                        claims=CLAIM_RULES, profile=facts or compact_profile(profile))


# One rewrite for style only, applied to a letter that already passed the checks;
# the result is checked again and dropped if anything in it is unsupported.
# Starts like WRITER_CONTEXT (rules, then style), so the prompt cache covers that part.
STYLE_FIX = """Rules for every sentence about the candidate:
{claims}

{style}

TASK: Revise the cover letter body below. Fix ONLY these writing problems:
{problems}{predictable}

Change wording, sentence length and sentence order only. Keep every fact exactly as it
is stated and keep the same paragraphs. Do not add a sentence, a claim, a tool list or
a sentence that restates a job requirement, and do not remove a fact. The rules above
still apply to every sentence about the candidate.

LETTER:
{text}

Output only the revised letter body."""


def style_fix_prompt(text: str, problems: list, predictable: list = ()) -> str:
    pred = ""
    if predictable:
        pred = ("\n- rephrase these sentences, which read as too predictable:\n"
                + "\n".join(f"  {s}" for s in predictable))
    return STYLE_FIX.format(problems="\n".join(f"- {p}" for p in problems), predictable=pred,
                            claims=CLAIM_RULES, style=STYLE, text=text)


# ------------------------------------------------------- fact-check (judge)

FACTCHECK = """Below are the ONLY true facts about a candidate, and a text written for them.
List every sentence of the text that states something about the candidate which the
facts do NOT support. Copy each such sentence exactly. List a sentence when it:
- adds a skill, tool, task, purpose, result, benefit, number, place or responsibility
  the facts do not state - also when the rest of the sentence is true
  ("I built the manipulator, which involved navigation algorithms");
- presents a research interest as coursework, a focus of study, a skill or experience;
- joins two separate facts into one claim (work from one task or employer described as
  part of another);
- makes a fact bigger: "led" or "coordinated teams" for "coordinating with teams",
  plural for one item, a finished degree for an unfinished one.
Do NOT list: enthusiasm, questions, "keen to learn" sentences, sentences naming the role
applied for, or sentences that only describe the job; and do not list a sentence that
says the same as a fact in other words.
"reason": at most 15 words, naming the unsupported part.

FACTS:
{facts}

TEXT:
{text}"""

FACTCHECK_SCHEMA = {
    "type": "object", "required": ["unsupported"],
    # Bounded: an unbounded list ran past max_tokens in the .exe run (at temperature 0
    # a model can repeat an entry until it runs out), and Bonsai 27B wrote
    # paragraph-long reasons. A letter has fewer than 15 sentences anyway.
    "properties": {"unsupported": {"type": "array", "maxItems": 15, "items": {
        "type": "object", "required": ["sentence", "reason"],
        "properties": {"sentence": {"type": "string", "maxLength": 600},
                       "reason": {"type": "string", "maxLength": 160}}}}},
}


def factcheck_prompt(facts: str, text: str) -> str:
    return FACTCHECK.format(facts=facts, text=text)


# One sentence against the few facts it cites or draws on: a decomposed entailment
# check (claim-level, as grounding checkers like MiniCheck do) instead of judging the
# whole letter against the whole profile, where the 4B judge cut true sentences.
# Rules first, the facts and the sentence last: the judge asks this 10-30 times a run,
# and the prompt cache then re-reads only the part that changes (2026-10-11).
ENTAIL = """Decide whether the facts about a job candidate (below) support the sentence (below).

SUPPORTED: the sentence says what the facts say, in any wording, word order or tense,
or names the same thing more generally ("the computation engine" for "a computation
engine"). Opinions about the job and enthusiasm ("I am eager to ...") are supported.

NOT supported - answer false - if the sentence:
- adds anything the facts do not state: a tool, skill, task, purpose ("to improve
  ..."), result, benefit, number, place or responsibility ("led", "coordinated teams"
  for "coordinating with teams");
- calls a research interest coursework, a focus, a skill or experience;
- joins two separate facts into one claim that neither fact states (one task done
  "for", "while" or "as part of" another).

Answer with JSON: "supported" true or false, and "added": the words the facts do not
back (empty when supported).

Facts:
{facts}

Sentence: {sentence}"""

ENTAIL_SCHEMA = {
    "type": "object", "required": ["supported", "added"],
    "properties": {"supported": {"type": "boolean"},
                   "added": {"type": "string", "maxLength": 160}},
}


def entail_prompt(facts: list, sentence: str) -> str:
    return ENTAIL.format(facts="\n".join(f"- {f}" for f in facts), sentence=sentence)


# A sentence about the job (not the candidate) against the ad's own lines.
AD_ENTAIL = """Decide whether lines from a job advertisement (below) support what the
sentence (below) says about the job, the team or the employer.

SUPPORTED: the ad says it, in any wording or more generally. Saying that something in
the ad interests or drew the writer is fine.

NOT supported - answer false - if the sentence adds anything about the job, team or
employer that these lines do not state (a product, customer, method, place, size,
reputation or praise), or says anything about the writer's own skills or experience.

Answer with JSON: "supported" true or false, and "added": the words the lines do not
back (empty when supported).

Ad lines:
{facts}

Sentence: {sentence}"""


def ad_entail_prompt(lines: list, sentence: str) -> str:
    return AD_ENTAIL.format(facts="\n".join(f"- {l}" for l in lines), sentence=sentence)


def recruiter_only_prompt(profile: dict, job: str, lang: str,
                          recruiter: str = "", facts: str = "") -> str:
    """`facts`: the same fact list the letter gets (research interests on their own
    line). Without it, the whole profile as JSON, as before."""
    return RECRUITER_ONLY.format(
        language=LANGUAGE_NAMES.get(lang, "English"),
        recruiter_line=f" Address it to {recruiter}." if recruiter else "",
        claims=CLAIM_RULES, jd=job, style=STYLE, profile=facts or compact_profile(profile))


# ----------------------------------------------------- stage 2: job requirements

# At most 18, not 14, since 2026-12-09: Fraunhofer IPA's "Advantage: ROS/ROS 2,
# force-controlled manipulation" came last and was cut off once Java and C# had
# filled the list.
REQUIREMENTS = """From this job ad, list the technical skills, tools and knowledge the
candidate needs (at most 18).
For each item:
- "skill": short standard name IN ENGLISH, 1-4 words, even if the ad is German
  (e.g. "motion planning", "PVD coating", "tribology")
- "priority": "required", or "preferred" if the ad says nice-to-have / an advantage /
  beneficial / desirable / von Vorteil / a plus (on the item or its heading)
- "quote": the shortest exact phrase from the ad that names it (2-8 words), copied
  character for character in the ad's own language, never shortened with "..."
One item per named tool or language: "Python, C++ and/or Matlab" is three items
("Python", "C++", "Matlab"), never "programming". No umbrella words on their own
("robotics", "AI", "programming", "hardware") - name the specific area the ad gives,
e.g. "physical human-robot interaction", "robot hardware".
When the ad asks for knowledge in "at least one" of several areas, give each area as
an item, all with the same priority.
No soft skills, benefits or company descriptions, and no degree or field of study:
"You are studying mechanical engineering, mechatronics or computer science" and
"a student with roots in computer science or informatics" give NO items.

JOB AD:
{ad}

Reminder: every "skill" is an ENGLISH name ("mapping algorithms", not
"Kartierungsalgorithmen"); only "quote" stays in the ad's language. Leave out soft skills
(independent work, teamwork, negotiation), travel and fields of study."""
# (Qwen3.5-4B gave German names for German ads when the rule stood only above the
# ad - "Kartierungsalgorithmen", "Robotik" - and the letter then said "I am keen to
# learn Kartierungsalgorithmen", 2026-11-05.)

REQUIREMENTS_SCHEMA = {
    "type": "object", "required": ["requirements"],
    "properties": {"requirements": {"type": "array", "maxItems": 18, "items": {
        "type": "object", "required": ["skill", "priority", "quote"],
        "properties": {"skill": {"type": "string"},
                       "priority": {"type": "string", "enum": ["required", "preferred"]},
                       "quote": {"type": "string"}}}}},
}


def requirements_prompt(ad: str) -> str:
    return REQUIREMENTS.format(ad=ad)


# Safety net for skill names that still come back German.
TRANSLATE_SKILLS = """Translate each numbered skill or language name from a German job ad into
its short standard ENGLISH name (1-4 words), keeping the order. Names that are
already English or are product names stay as they are.
Examples: "Kartierungsalgorithmen" -> "mapping algorithms", "Robotik" -> "robotics",
"Deutsch" -> "German", "Bildverarbeitung" -> "image processing".

{names}"""

TRANSLATE_SKILLS_SCHEMA = {
    "type": "object", "required": ["names"],
    "properties": {"names": {"type": "array", "items": {"type": "string"}}},
}


def translate_skills_prompt(names: list) -> str:
    return TRANSLATE_SKILLS.format(names="\n".join(f"{i}. {n}" for i, n in enumerate(names, 1)))


# A pasted ad has no "Position: / Company:" header, so the letter had no addressee.
IDENTITY = """From this job ad, copy the job title and the name of the hiring organisation
exactly as they are written in the ad. Use "" for anything the ad does not state.
- "company": who employs the person - the company, or at a university the chair,
  professorship, lab or institute (e.g. "Professorship for Autonomous Vehicle Systems").
  Not a graduate school, doctoral programme, partner company, funder or team the role
  is part of.

JOB AD:
{ad}"""
# ("TUM Graduate School" came back as the employer of a TUM professorship's PhD post:
# the ad offers "integration into the TUM Graduate School", 2026-11-13.)

IDENTITY_SCHEMA = {
    "type": "object", "required": ["role", "company"],
    "properties": {"role": {"type": "string"}, "company": {"type": "string"}},
}


def identity_prompt(ad: str) -> str:
    return IDENTITY.format(ad=ad)


# ------------------------------------------------ stage 3: proposed evidence

EVIDENCE = """For each numbered job requirement, give the number of the ONE candidate
profile line that directly shows the candidate has it, or 0 if no line does.
Be strict: related is not enough - the line must show that exact skill.

REQUIREMENTS:
{requirements}

PROFILE LINES:
{lines}"""

EVIDENCE_SCHEMA = {
    "type": "object", "required": ["links"],
    "properties": {"links": {"type": "array", "items": {
        "type": "object", "required": ["requirement", "line"],
        "properties": {"requirement": {"type": "integer"}, "line": {"type": "integer"}}}}},
}


# ------------------------------------- stage 3 with embeddings: expand, verify

EXPAND = """For each numbered job requirement, list 3-8 concrete terms a CV could use for
the SAME skill: specific tools, protocols, methods, synonyms, and the English or German
equivalent (e.g. "serial communication buses" -> UART, I2C, SPI, CAN, RS-232, serial
protocols). Only the skill itself or specific instances of it, never neighbouring fields.

REQUIREMENTS:
{requirements}"""

EXPAND_SCHEMA = {
    "type": "object", "required": ["expansions"],
    "properties": {"expansions": {"type": "array", "items": {
        "type": "object", "required": ["requirement", "terms"],
        "properties": {"requirement": {"type": "integer"},
                       "terms": {"type": "array", "maxItems": 8, "items": {"type": "string"}}}}}},
}


def expand_prompt(requirements: list) -> str:
    return EXPAND.format(requirements="\n".join(f"{i}. {r['skill']}"
                                                 for i, r in enumerate(requirements, 1)))


# The requirement and lines last (prompt cache, 2026-10-11).
VERIFY = """For each numbered line from a candidate's profile (below), answer whether that line
ALONE shows the candidate has the job requirement (below):
- "yes": the line names the skill itself or a specific instance of it
  (e.g. "UART, I2C and SPI protocols" shows "serial communication buses").
  A course or a listed skill is "yes" when the ad asks for knowledge or
  understanding of it ("Control Systems (course)" for "basic understanding of
  control engineering"), and "partly" when the ad asks for hands-on experience.
- "partly": the line shows only part of the requirement, or a closely related skill.
- "no": anything else. Working in the same field is not enough.

Job requirement: "{skill}" (the job ad says: "{quote}")

LINES:
{lines}"""

VERIFY_SCHEMA = {
    "type": "object", "required": ["verdicts"],
    "properties": {"verdicts": {"type": "array", "items": {
        "type": "object", "required": ["line", "verdict"],
        "properties": {"line": {"type": "integer"},
                       "verdict": {"type": "string", "enum": ["yes", "partly", "no"]}}}}},
}


def verify_prompt(requirement: dict, lines: list) -> str:
    return VERIFY.format(skill=requirement["skill"], quote=requirement.get("quote", ""),
                         lines="\n".join(f"{i}. {t}" for i, t in enumerate(lines, 1)))


def evidence_prompt(requirements: list, units: list) -> str:
    return EVIDENCE.format(
        requirements="\n".join(f"{i}. {r['skill']}" for i, r in enumerate(requirements, 1)),
        lines="\n".join(f"{i}. {line}" for i, (_label, line) in enumerate(units, 1)))


# ------------------------------------------------ stage 5: one bullet, as JSON

BULLET_SCHEMA = {
    "type": "object", "required": ["text", "keywords_used"],
    "properties": {"text": {"type": "string"},
                   "keywords_used": {"type": "array", "items": {"type": "string"}}},
}


def parse_bullet(raw: str) -> tuple[str, list]:
    """(text, keywords_used) from the JSON answer; plain text if the backend
    ignored the schema."""
    try:
        d = json.loads(raw)
        if isinstance(d, dict):
            return str(d.get("text", "")).strip(), [str(k) for k in d.get("keywords_used") or []]
    except ValueError:
        pass
    line = raw.strip().splitlines()[0] if raw.strip() else ""
    return line.lstrip("-•* ").strip('"'), []
