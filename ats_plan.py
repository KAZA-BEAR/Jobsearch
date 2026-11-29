"""
ats_plan.py — read the job ad and plan the tailoring (requirements, gaps, rewrite plan).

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
import ats_prompts as prompts
from fit_score import CEFR_ORDER, LEVEL_WORDS, FitScorer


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
    return re.sub(r"[\s ]+", " ", text.lower()).strip(" .,;:\"'()")


def extract_requirements(job_description: str, call, log) -> list:
    """[{skill, priority, quote}] from the ad; each quote verified to be in the ad."""
    ad = checks.requirement_sections(job_description)[:3000]
    try:
        raw = call(prompts.requirements_prompt(ad), max_tokens=1200,
                   schema=prompts.REQUIREMENTS_SCHEMA, temperature=0)
        items = json.loads(raw).get("requirements", [])
    except (ValueError, AttributeError) as exc:
        log(f"Could not read the job requirements ({exc}); using keyword matching only.")
        return []
    hay = _norm(job_description)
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
        elif _DEGREE_LINE.search(_sentence_of(quote, hay)):
            degree.append(skill)    # the prompt forbids these; Bonsai listed them anyway
        else:
            kept.append({"skill": skill, "quote": quote,
                         "priority": "preferred" if it.get("priority") == "preferred" else "required"})
            seen.add(skill.lower())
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
        raw = call(prompts.translate_skills_prompt([r["skill"] for r in german]),
                   max_tokens=60 * len(german) + 60, schema=prompts.TRANSLATE_SKILLS_SCHEMA,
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
        found = json.loads(call(prompts.identity_prompt(ad), max_tokens=150,
                                schema=prompts.IDENTITY_SCHEMA, temperature=0))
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
        literal = [f"{label}: {line}" for label, line in units
                   if leftover and all(says(label, line, w) for w in leftover)]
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
            full = [l for l in lines if all(any(p.search(l) for p in group) for group in parts)]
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
            raw = call(prompts.evidence_prompt(unresolved, units), max_tokens=600,
                       schema=prompts.EVIDENCE_SCHEMA, temperature=0)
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
        raw = call(prompts.expand_prompt(reqs), max_tokens=min(4000, 150 * len(reqs) + 200),
                   schema=prompts.EXPAND_SCHEMA, temperature=0)
        found = {int(e["requirement"]): [str(t) for t in e.get("terms") or []][:8]
                 for e in json.loads(raw).get("expansions", [])}
    except (ValueError, AttributeError, KeyError, TypeError):
        found = {}
    terms = [found.get(i, []) for i in range(1, len(reqs) + 1)]
    out = []
    for req, top, extra in zip(reqs, rank(reqs, profile, embed_url, terms=terms), terms):
        try:
            raw = call(prompts.verify_prompt(req, [item for _s, _l, item in top]),
                       max_tokens=300, schema=prompts.VERIFY_SCHEMA, temperature=0)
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
        out.append(best)
    return out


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
