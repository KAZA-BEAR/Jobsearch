"""
The English cover letter and CV summary, composed in a fixed plan.

A 7B writer asked for a whole letter picked weak examples, listed them one after
another and never said what the candidate lacks (compared with a hand-written
application for two ads, 2026-12-23). Here code makes the choices and the models
only word single pieces, each checked against the fact it came from:

  1. the role, and the one problem in the ad that drew the candidate to it
  2. the two pieces of work closest to the job, under a plain lead sentence
  3. the next two, and the matching courses
  4. what the candidate has not done yet, from the gap report
  5. enrolment, finishing date, relocation, languages

Whatever a model gets wrong falls back to the profile's own words.
"""

from __future__ import annotations

import json
import re

import ats_checks as checks
import ats_pipeline as pipe
import ats_plan as planning

_WRITE_WORK = """Rewrite each numbered fact about a job candidate as ONE natural first-person
sentence for a cover letter.

Rules:
- Say only what the fact says. No added tool, purpose, result, praise or comparison.
- Name where it happened, using the words in [brackets] without the brackets.
- Start every sentence with "I", "At ...", "In ..." or "For ...". Move nothing else
  to the front. Vary it: put the place first in one and at the end in the next.
- Plain past tense: "I built ...", "I coordinated ...". Never "I was a Student
  Assistant, coordinating ...", never "involved", never "showcasing".
- Do not begin two sentences the same way.

Answer with JSON: {{"sentences": ["sentence for fact 1", ...]}}

FACTS:
{facts}"""

_WORK_SCHEMA = {
    "type": "object", "required": ["sentences"],
    "properties": {"sentences": {"type": "array", "maxItems": 4,
                                 "items": {"type": "string", "maxLength": 320}}},
}

# One reading of the whole ad beside the whole work history, by the writer model. Lists of
# keywords per field (vision, control, testing ...) had to grow with every new kind of ad.
_BRIEF = """You are helping a candidate apply for the job below. Read the job's tasks and
requirements, then the candidate's numbered work. Answer in English with JSON:
- "kind": what is offered, as the job title says it ("Praktikum" is "internship", "Werkstudent"
  is "working student position", "Abschlussarbeit" is "thesis", "Master Thesis" is "master thesis")
- "topic": its subject as a noun phrase of at most 12 words, so that "the <kind> on <topic>"
  reads well. No "support in", no job title words.
- "challenge": one sentence, at most 30 words, on what is hard about this job's main task.
  Start "The hard part". Say only what the advertisement says; nothing about the candidate.
- "tasks": the 3 main things the person will do each day, a few words each
- "best": the 4 pieces of work a recruiter for THIS job would care about most, most relevant
  first. For each give its number "n" and "shows": the task or requirement it is evidence for.
  Choose work where the candidate did the same kind of thing with their own hands.
- "missing": at most 3 concrete skills, methods or tools the job clearly needs that neither the
  work nor the skills below show; most important first; 1-4 words each

JOB:
{job}

CANDIDATE'S WORK:
{work}

CANDIDATE'S SKILLS AND COURSES:
{skills}"""

_BRIEF_SCHEMA = {
    "type": "object", "required": ["kind", "topic", "challenge", "tasks", "best", "missing"],
    "properties": {
        "kind": {"type": "string", "maxLength": 40},
        "topic": {"type": "string", "maxLength": 130},
        "challenge": {"type": "string", "maxLength": 240},
        "tasks": {"type": "array", "maxItems": 3, "items": {"type": "string", "maxLength": 80}},
        "best": {"type": "array", "maxItems": 4, "items": {
            "type": "object", "required": ["n", "shows"],
            "properties": {"n": {"type": "integer"}, "shows": {"type": "string", "maxLength": 90}}}},
        "missing": {"type": "array", "maxItems": 3, "items": {"type": "string", "maxLength": 50}},
    },
}
# each line of work judged alone: asked to pick from the whole list, the model leaned to
# whatever came first in the profile
_SCORE = """A job's main tasks:
{tasks}

Something a candidate did:
"{did}"

As evidence that the candidate can do these tasks, score it:
0 = unrelated, 1 = only general engineering, 2 = a skill or tool these tasks use,
3 = the same kind of work.
Answer with JSON: {{"score": n}}"""

_SCORE_SCHEMA = {"type": "object", "required": ["score"],
                 "properties": {"score": {"type": "integer", "minimum": 0, "maximum": 3}}}


def _scores(work: list, got: dict, write) -> dict:
    tasks = "\n".join(f"- {t}" for t in [got.get("topic", ""), *(got.get("tasks") or [])] if t)
    out = {}
    for line in work:
        try:
            out[line] = json.loads(write(_SCORE.format(
                tasks=tasks, did=pipe._FACT_LINE.match(line).group("bullet")),
                max_tokens=20, schema=_SCORE_SCHEMA, temperature=0))["score"]
        except (pipe.PipelineError, ValueError, KeyError, TypeError):
            pass
    return out


# asked without the candidate's work in front of it: with it, a reinforcement-learning job
# was to be started "by designing a walkable factory model"
_FIRST = """Someone is about to start the job below. In one sentence of at most 30 words starting
"I would start by", name the first small, concrete thing to set up, measure, build or try for
its main task, smaller than the task itself. Never just "research approaches" or "look at the
process". Mention only things the advertisement mentions. Return only the sentence.

JOB:
{job}"""

_briefs: dict = {}      # the letter and the CV summary ask about the same ad


def _work_lines(profile: dict) -> list:
    lines = [f"{label}: {line}" for label, line in planning.evidence_units(profile)]
    return [l for l in lines if pipe._FACT_LINE.match(l)]


def brief(profile: dict, job_text: str, write) -> dict:
    """The model's reading of this ad for this candidate; {} when it gave none."""
    key = (job_text, json.dumps(profile, sort_keys=True))
    if key not in _briefs:
        work = _work_lines(profile)
        skills = "; ".join(i for v in (profile.get("skills") or {}).values() for i in v)
        courses = ", ".join(c for e in profile.get("education") or []
                            for c in e.get("coursework") or [])
        try:
            got = json.loads(pipe._preclean(write(_BRIEF.format(
                job=checks.jd_excerpt(job_text, limit=3500),
                work="\n".join(f"{i}. {w}" for i, w in enumerate(work, 1)),
                skills=f"{skills}; courses: {courses}"),
                max_tokens=900, schema=_BRIEF_SCHEMA, temperature=0)))
            got["best"] = [work[b["n"] - 1] for b in got.get("best") or []
                           if 0 < b["n"] <= len(work)]
            got["scores"] = _scores(work, got, write)
        except (pipe.PipelineError, ValueError, TypeError, AttributeError, KeyError):
            got = {}
        _briefs[key] = got
    return _briefs[key]


def _one_place_together(chosen: list) -> list:
    """Two lines from one employer stand in one paragraph, not named twice."""
    where = [_place(l) for l in chosen]
    pair = next((p for p in where if where.count(p) == 2), None)
    if not pair:
        return chosen
    both = [l for l, w in zip(chosen, where) if w == pair]
    rest = [l for l, w in zip(chosen, where) if w != pair]
    return both + rest if where.index(pair) <= 1 else rest + both


def work_options(profile: dict) -> list:
    """Every work and project line a letter can be told from."""
    return [l for l in _work_lines(profile)
            if pipe._fact_sentence(l, profile) or ": Coordinating " in l]


def option_label(line: str) -> str:
    """"SOCO Engineers GmbH: Wrote and debugged ..." for the review window."""
    m = pipe._FACT_LINE.match(line)
    return f"{m.group('org') or m.group('proj')}: {_past(m.group('bullet'))}"


def pick_facts(profile: dict, job_text: str, role: str, requirements: list, n: int = 4,
               plan: dict = None) -> list:
    """The work and project lines for the letter, closest first: the model's score and
    shortlist for this ad plus the requirements each line proves, then words shared. One line per project or employer, two
    for the newest job: the same UAV project told twice read as padding."""
    order = pipe._cv_order(role, requirements)
    wide = pipe._job_relevance(job_text, role, requirements)
    lines = work_options(profile)

    scores, best = (plan or {}).get("scores") or {}, (plan or {}).get("best") or []

    def key(line):
        bullet = pipe._FACT_LINE.match(line).group("bullet")
        # paperwork is the weakest thing a letter can spend a sentence on
        paper = bool(re.search(r"\bdocumentation\b", bullet, re.I))
        worth = scores.get(line, 0) - order(bullet)[0]
        if line in best:
            worth += 1.5 - 0.3 * best.index(line)
        return (paper, -worth, -wide(line))

    newest = ((profile.get("experience") or [{}])[0]).get("employer")
    chosen, per = [], {}
    for line in sorted(lines, key=key):
        m = pipe._FACT_LINE.match(line)
        where = m.group("org") or m.group("proj")
        if line not in chosen and per.get(where, 0) < (2 if where == newest else 1):
            chosen.append(line)
            per[where] = per.get(where, 0) + 1
        if len(chosen) == n:
            break
    return _one_place_together(chosen)


def _past(bullet: str) -> str:
    """"Coordinating with teams ..." (a job still described as running) as past tense."""
    return re.sub(r"^Coordinating\b", "Coordinated", bullet)


def _plain_sentence(line: str, profile: dict) -> str:
    head, _, bullet = line.partition(": ")
    if head == "Project":
        head, bullet = "Project: " + bullet.partition(": ")[0], bullet.partition(": ")[2]
    return pipe._fact_sentence(f"{head}: {_past(bullet)}", profile)


def _place(line: str) -> str:
    m = pipe._FACT_LINE.match(line)
    if m.group("org"):
        return m.group("org")
    won = pipe._ACHIEVEMENT.match(m.group("proj"))      # a result, not a project title
    return f"the {won.group(2)}" if won else f"my {m.group('proj')} project"


_STIFF = re.compile(r"\b(involved|showcas\w*|leverag\w*|I was an? [\w ()]+, \w+ing)\b", re.I)


def work_sentences(facts: list, profile: dict, write, call, log) -> list:
    """One sentence per fact, the writer's where it is true, else the profile's."""
    listed = "\n".join(f"{i}. [{_place(l)}] {_past(pipe._FACT_LINE.match(l).group('bullet'))}"
                       for i, l in enumerate(facts, 1))
    try:
        data = json.loads(pipe._preclean(write(_WRITE_WORK.format(facts=listed),
                                               max_tokens=600, schema=_WORK_SCHEMA)))
    except (pipe.PipelineError, ValueError):
        data = {}
    drafts = data.get("sentences") or []
    out, kept = [], 0
    for i, line in enumerate(facts):
        draft = " ".join(str(drafts[i]).split()) if i < len(drafts) else ""
        draft = re.sub(r"[\[\]]", "", draft)          # the fact list's place brackets
        org = pipe._FACT_LINE.match(line).group("org")
        if org:                                          # one is "at" an employer, not "in" it
            draft = re.sub(rf"\bIn (?=(?:the )?{re.escape(org)})", "At ", draft)
            draft = re.sub(rf"\bin (?=(?:the )?{re.escape(org)})", "at ", draft)
        ok = (draft.startswith(("I ", "At ", "In ", "For ", "As ", "On ", "While ", "During "))
              and re.search(r"\bI\b", draft) is not None and not _STIFF.search(draft)
              and not pipe._added_tools(draft, [line], profile)
              and not checks.invented_details(draft, profile, "")
              and pipe._entails(draft, [line], call))
        kept += ok
        out.append(draft if ok else _plain_sentence(line, profile))
    log(f"Work examples: {kept} of {len(facts)} worded by the writer, the rest in your own words.")
    return out


def _there(sentence: str, place: str) -> str:
    """The second sentence about one place says "There", not the whole name again."""
    at = rf"(?:at|At|in|In) (?:the )?{re.escape(place)}"
    short = re.sub(rf"^{at}, |,? {at}(?=[.,])", "", sentence)
    if short == sentence or not short.startswith("I "):
        return sentence
    return "There, I also " + short[2:]


def _year(line: str, profile: dict) -> int:
    """The year the work ended, 0 when the profile does not say."""
    m = pipe._FACT_LINE.match(line)
    if m.group("org"):
        dates = [e.get("end", "") for e in profile.get("experience") or []
                 if e.get("employer") == m.group("org")]
    else:
        dates = [str(e.get("year", "")) for e in profile.get("projects") or []
                 if e.get("name") == m.group("proj")]
    years = re.findall(r"(?:19|20)\d\d", " ".join(dates))
    return int(max(years)) if years else 0


def _after(link: str, sentence: str) -> str:
    """`link` put in front of a work sentence, which keeps its "I" and its names."""
    if sentence.startswith("I "):
        return link + sentence
    if sentence.startswith(("At ", "In ", "For ", "On ", "As ", "During ", "While ")):
        return link + sentence[0].lower() + sentence[1:]
    return sentence


def join_up(sentences: list, facts: list, profile: dict) -> list:
    """Work sentences told as one account instead of a list: "There" for the same
    place, "Earlier" only when the dates say so, else what kind of work comes next.
    Every link is read off the profile, so none of them can claim anything new."""
    out = list(sentences)
    for i in range(1, len(out)):
        year, last = _year(facts[i], profile), _year(facts[i - 1], profile)
        if _place(facts[i]) == _place(facts[i - 1]):
            out[i] = _there(out[i], _place(facts[i]))
        elif year and year < last:
            out[i] = _after("Earlier, ", out[i])
    return out


def proven_by(facts: list, requirements: list, job_text: str) -> list:
    """The requirement names these lines were found to prove, as the ad writes them
    (an ATS looks for the ad's own words: "Robot Operating System (ROS)")."""
    bullets = [pipe._FACT_LINE.match(f).group("bullet") for f in facts]
    names = []
    for r in requirements:
        name = str(r.get("skill", "")).strip()
        if r.get("status") != "have" or not name or len(name.split()) > 4:
            continue
        if name.lower() in ("robotics", "artificial intelligence", "ai", "engineering"):
            continue
        if not any(e.endswith(b) for e in r.get("evidence") or [] for b in bullets) \
                and not (r.get("source") == "profile" and any(pipe._in_ad(name, b) for b in bullets)):
            continue
        short = re.search(rf"{re.escape(name)}\s*\(([A-Z][A-Z0-9]{{1,5}})\)", job_text, re.I)
        name = f"{name} ({short.group(1)})" if short else name
        if name.lower() not in (n.lower() for n in names):
            names.append(name)
    return names[:4]


def _listed_words(items: list) -> str:
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]


def gap_sentence(missing: list, profile: dict) -> str:
    """"I have not yet worked with radar, TensorFlow or PyTorch." - the model's list of
    what the job needs, minus anything the profile does show."""
    mine = checks._content_stems(checks._profile_blob(profile))
    common = checks._content_stems("system systems based data method methods tools "
                                   "skills experience management development")
    picked = []
    for item in missing:
        item = str(item).strip(" .")
        first, _, rest = item.partition(" ")        # "Fluid dynamics" inside a sentence
        if first[1:].islower() and rest and rest.islower():
            item = f"{first.lower()} {rest}"
        telling = checks._content_stems(item) - common
        if item and telling and not telling & mine \
                and not any(item.lower() in p.lower() or p.lower() in item.lower() for p in picked):
            picked.append(item)
    picked = picked[:3]
    if not picked:
        return ""
    named = picked[0] if len(picked) == 1 else ", ".join(picked[:-1]) + " or " + picked[-1]
    return (f"I want to be direct about what I would be learning: I have not yet worked with "
            f"{named}.")


def first_step(text: str, profile: dict, job_text: str) -> str:
    """The model's "I would start by ..." sentence, or "" when it claims more than a plan."""
    text = " ".join(str(text or "").split()).strip(' "')
    text = re.split(r"(?<=[.!?])\s+", text)[0] if text else ""
    if not text.startswith("I would start by ") or len(text.split()) > 40 \
            or re.search(r"\bmy\b|\bexperience\b|innovativ|cutting.edge", text, re.I) \
            or pipe._added_tools(text, [job_text], profile):
        return ""
    mine = " ".join(_work_lines(profile)).lower()
    words = re.findall(r"[a-z][a-z-]+", text.lower())[4:]
    for a, b in zip(words, words[1:]):
        if min(len(a), len(b)) > 3 and f"{a} {b}" in mine and f"{a} {b}" not in job_text.lower():
            return ""
    return text.rstrip(".") + "."


_PICK = """Which of these {what} are clearly about the same subject as the job below? Pick at
most {most}, copied exactly. Pick none if none is.

Answer with JSON: {{"picked": ["..."]}}

JOB:
{job}

LIST:
{items}"""

_PICK_SCHEMA = {
    "type": "object", "required": ["picked"],
    "properties": {"picked": {"type": "array", "maxItems": 2, "items": {"type": "string"}}},
}


def _pick(items: list, what: str, job_text: str, call, most: int = 2) -> list:
    """Up to `most` of `items`, chosen by the judge; never anything outside the list."""
    if not items:
        return []
    try:
        picked = json.loads(call(_PICK.format(
            what=what, most="one, the closest" if most == 1 else "two", job=checks.jd_excerpt(job_text, limit=1800),
            items="\n".join(f"- {i}" for i in items)),
            max_tokens=120, schema=_PICK_SCHEMA, temperature=0))["picked"]
    except (pipe.PipelineError, ValueError, KeyError, TypeError):
        return []
    return [i for i in items if i in picked][:most]


def closing_paragraph(profile: dict, meta: dict, lang_sentences: list) -> str:
    degree = pipe._current_degree(profile)
    school = (degree or {}).get("institution", "")
    parts = []
    if school:
        parts.append(f"I am enrolled at {school}")
        if degree.get("expected_end"):
            parts.append(f"expect to finish in {degree['expected_end']}")
    city = re.sub(r"^\d{4,5}\s+", "", meta.get("city") or "")
    if city and "relocat" in str(profile["personal"].get("location", "")).lower():
        parts.append(f"am willing to move to {city}")
    first = ""
    if parts:
        first = parts[0] + "." if len(parts) == 1 else \
            ", ".join(parts[:-1]) + (", and " if len(parts) > 2 else " and ") + parts[-1] + "."
    return " ".join(filter(None, [first, *lang_sentences,
                                  "I would welcome the chance to talk about it in an interview."]))


# ------------------------------------------------------------ the natural rewrite

_NATURAL = """Below is one paragraph of my cover letter. Its facts are right but it sounds like
a machine filling in a form. Say the same things the way I would say them to a person:
- mix short and long sentences; do not start two sentences the same way
- no set phrases such as "I also bring X experience", "On the X side", "The role asks
  for", "which is why", "aligns well", "I want to be direct"
- plain words; no praise, no feelings I did not state, no new fact, tool, result, reason
  or link between one piece of work and another
- keep every name, number and tool, and keep "I have not" statements as "not"
- keep the tenses; a research interest stays an interest, it is not research done
- write as "I": never "an interview would be welcome" or "this work connects to"
{feedback}Return only the paragraph.

{p}"""

# phrases the composed letter repeats from job to job
_SET_PHRASES = re.compile(r"\b(i also bring|on the [\w-]+(?: [\w-]+)? side|the role asks for|"
                          r"which is why|aligns? (?:well )?with|i want to be direct|"
                          r"drew me to (?:the|this) role|closest experience|"
                          r"would be welcome|furthermore|moreover|additionally|in terms of)\b", re.I)
# the stock wording a rewrite is meant to drop: losing it is not losing a fact
_FRAMING = ("direct role asks own work bring experience side drew problem closest "
            "research interest want learning chance talk about")
# what a rewrite adds when it starts to sell: none of it is in the profile
_OVERSELL = re.compile(r"\b(passionate|expert(?:ise)?|extensive|deep(?:ly)?|strong|eager|thrill\w*|"
                       r"excit\w*|perfect(?:ly)?|seamless\w*|honed|adept|proven track|"
                       r"caught my eye|fascinat\w*|cutting.edge|innovative|"
                       r"(?:that|this) (?:work|project) (?:also )?(?:involved|included))\b", re.I)
# what the candidate did: a rewrite turned "built" into "designed"
_DEEDS = re.compile(r"\b(designed|built|developed|created|implemented|led|managed|engineered|"
                    r"automated|integrated|coordinated|taught|invented|optimi[sz]ed|improved|"
                    r"deployed|launched|owned)\b", re.I)
_NATURAL_ROUNDS = 3


def _keeps_facts(new: str, old: str) -> str:
    """Why the rewrite cannot replace the paragraph, or "". Checked without a model:
    the judge let through anything that sounded close enough."""
    words = new.lower()
    # names, tools and numbers: every capitalised or numbered word inside a sentence
    keep = set()
    for sentence in re.split(r"(?<=[.!?;:])\s+", old):
        keep |= {w.strip(".,;:()\"'") for w in sentence.split()[1:]
                 if re.search(r"[A-Z0-9+]", w)}
    keep -= {"I", "On", "At", "For", "There", "Earlier", "My", "In", ""}
    lost = [w for w in sorted(keep) if w.lower().rstrip("s") not in words]
    if lost:
        return "it lost " + ", ".join(lost[:4])
    if re.search(r"\bmy research (?:in|on)\b", words) and "my research in" not in old.lower():
        return "it turned a research interest into research done"
    changed = {w.lower() for w in _DEEDS.findall(new)} - {w.lower() for w in _DEEDS.findall(old)}
    if changed:
        return f'it says I "{sorted(changed)[0]}" something the paragraph does not'
    if "applying" in old and not re.search(r"\bi (?:am applying|apply|would like to apply|want to apply)\b",
                                           words):
        return "it no longer says that I am applying"
    if "i would start" in old.lower() and not re.search(r"\bi (?:would|will|plan to)\b", words):
        return "it dropped how I would start"
    if "interview" in old and "interview" not in words:
        return "it dropped the interview sentence"
    for place in re.findall(r"\b(?:at|At) (?:the )?([A-Z][\w-]+(?: [A-Z][\w-]+)+)", old):
        if new.count(place) > old.count(place):
            return f"it named {place} twice"
    if re.search(r"\bnot\b", old) and not re.search(r"\bnot\b|n't\b", new):
        return "it dropped the 'not'"
    have = checks._content_stems(old)
    extra = checks._content_stems(new) - have
    if len(extra) > max(5, len(have) // 4):
        return "it added new material"
    told = have - checks._content_stems(_FRAMING)
    if len(told - checks._content_stems(new)) > len(told) // 3:
        return "it left things out"
    found = _OVERSELL.search(new)
    if found and found.group(0).lower() not in old.lower():
        return f'it added "{found.group(0)}"'
    return ""


def _tidy(text: str) -> str:
    """No contractions and no long dashes in a letter."""
    text = " ".join(pipe._preclean(text).split()).strip(' "')
    for short, full in (("I'm", "I am"), ("I've", "I have"), ("I'd", "I would"),
                        ("haven't", "have not"), ("don't", "do not"), ("I'll", "I will"),
                        ("it's", "it is"), ("It's", "It is")):
        text = text.replace(short, full).replace(short.replace("'", "’"), full)
    return re.sub(r"\s*[—–]\s+|\s*—\s*", ", ", text)


def _guessability(paragraphs: list) -> list:
    """The judge's perplexity per paragraph (higher = less like a machine), or None
    where it cannot be measured (no Ollama)."""
    out = []
    for p in paragraphs:
        try:
            # the judge's usual context: another size makes Ollama reload it
            out.append(checks.token_ranks(
                p, pipe.DEFAULT_MODEL,
                num_ctx=pipe.MODEL_CONTEXT.get(pipe.DEFAULT_MODEL, pipe.DEFAULT_CONTEXT))["perplexity"])
        except (RuntimeError, OSError, ValueError, KeyError):
            out.append(None)
    return out


def _robotic(texts: list) -> list:
    """Per text: 0 = nothing left to fix; higher = more machine-like. Guessability is
    measured only for texts that pass the cheap tests: it is the slow one."""
    scores = [3 * len(_SET_PHRASES.findall(t)) + len(checks.style_problems(t))
              + (checks.predictability(t)["score"] >= 30) for t in texts]
    clean = [i for i, s in enumerate(scores) if not s]
    for i, ppl in zip(clean, _guessability([texts[i] for i in clean])):
        if ppl is not None and ppl < checks.PPL_HUMAN:
            scores[i] = 1
    return scores


def naturalise(paragraphs: list, profile: dict, write, call, log) -> list:
    """Each paragraph rewritten by the writer until it no longer reads as a template,
    for at most a few rounds. A rewrite is used only if it keeps every fact, adds
    none, and scores better than what it replaces. All writing, then all checking,
    then all scoring: switching models for every try took ten minutes."""
    best = list(paragraphs)
    score = _robotic(best)
    feedback = [""] * len(best)
    used = 0
    for round_no in range(_NATURAL_ROUNDS):
        todo = [i for i, s in enumerate(score) if s]
        if not todo:
            break
        log(f"Making the letter sound less scripted (round {round_no + 1}, "
            f"{len(todo)} paragraph(s))...")
        drafts = {}
        for i in todo:
            try:
                drafts[i] = _tidy(write(_NATURAL.format(p=paragraphs[i], feedback=feedback[i]),
                                        max_tokens=350, temperature=0.8 + 0.15 * round_no))
            except pipe.PipelineError:
                pass
        passed = []
        for i, draft in drafts.items():
            why = _keeps_facts(draft, paragraphs[i])
            why = why or ("it added a tool" if pipe._added_tools(draft, [paragraphs[i]], profile)
                          else "")
            if not why and not all(pipe._entails(s, [paragraphs[i]], call)
                                   for s in re.split(r"(?<=[.!?])\s+", draft)):
                why = "it claimed something the paragraph does not say"
            if why:
                log(f"   (a rewrite was rejected: {why})")
                feedback[i] = f"Your last try was rejected because {why}.\n"
            else:
                passed.append(i)
        for i, new in zip(passed, _robotic([drafts[i] for i in passed])):
            if new < score[i]:
                used += score[i] > 0 and best[i] == paragraphs[i]
                best[i], score[i] = drafts[i], new
            if score[i]:
                left = _SET_PHRASES.search(drafts[i])
                feedback[i] = (f'Your last try still said "{left.group(0)}".\n' if left
                               else "Your last try still sounded scripted.\n")
    left = sum(bool(s) for s in score)
    log(f"Rewrote {used} of {len(best)} paragraphs in a more natural voice"
        + (f"; {left} still read a bit scripted." if left else "."))
    return best


_KINDS = [(r"werkstudent|working student", "working student position"),
          (r"praktik|\bintern(?:ship)?\b", "internship"),
          (r"master.?thesis|masterarbeit", "master thesis"),
          (r"abschlussarbeit|studienarbeit|bachelorarbeit|\bthesis\b", "thesis")]


def _ad_says(sentence: str, job_text: str, call) -> bool:
    """A sentence about the job that the ad supports. The word-matching check finds no
    English word in a German ad, so there the judge reads it by meaning."""
    if checks.text_language(job_text) == "de":
        return pipe._entails(sentence, [checks.jd_excerpt(job_text, limit=3000)], call)
    return pipe._backed_by_ad(sentence, job_text, call)


def _ask_first_step(profile: dict, job_text: str, write) -> str:
    for temperature in (0, 0.5, 0.8):
        try:
            text = pipe._preclean(write(_FIRST.format(job=checks.jd_excerpt(job_text, limit=3500)),
                                        max_tokens=100, temperature=temperature))
        except pipe.PipelineError:
            return ""
        step = first_step(text, profile, job_text)
        if step:
            return step
    return ""


def letter(profile: dict, job_text: str, meta: dict, requirements: list, write, call, log,
           chosen: list = None) -> str:
    """The letter body, or "" when the profile has too little work to write one."""
    role = re.sub(pipe._GENDER_TAG, "", meta.get("role") or "").strip()
    plan = brief(profile, job_text, write)
    facts = (_one_place_together(list(chosen)) if chosen
             else pick_facts(profile, job_text, role, requirements, plan=plan))
    if len(facts) < 2:
        return ""
    company = meta.get("company") or ""
    # what the title itself calls the posting beats the model's word for it
    kind = next((name for pattern, name in _KINDS if re.search(pattern, role, re.I)),
                str(plan.get("kind") or "").strip().lower())
    topic = str(plan.get("topic") or "").strip(" .")
    opening = (f"I am applying for the {kind} on {topic[0].lower() + topic[1:] if topic[1:2].islower() else topic}"
               if kind and topic else f"I am applying for the {role} position") \
        + (f" at {company}." if company else ".")
    plain = opening
    hard = " ".join(str(plan.get("challenge") or "").split())
    if hard.startswith("The hard part") and len(hard.split()) <= 40 \
            and _ad_says(hard, job_text, call):
        opening += f" {hard.rstrip('.')}."
    else:
        opening = pipe._real_motive(opening, job_text, meta, write, call, log)
    interests = [i for e in profile.get("education") or []
                 if str(e.get("status", "")).lower() == "in progress"
                 for i in e.get("research_interests") or []]
    close = _pick(interests, "research interests of the candidate", job_text, call, most=1)
    if close and opening != plain:
        opening += (f" It is close to my research interest in {_listed_words(close)}, "
                    "which is why I want to work on it.")

    sentences = work_sentences(facts, profile, write, call, log)
    sentences = join_up(sentences, facts, profile)
    names = proven_by(facts[:2], requirements, job_text)
    lead = (f"The role asks for {_listed_words(names)}, and I have used "
            f"{'it' if len(names) == 1 else 'them'} in my own work."
            if names else "These are the pieces of my work closest to this role.")
    first = " ".join([lead, *sentences[:2]])
    degree = pipe._current_degree(profile) or {}
    courses = _pick([c for e in profile.get("education") or []
                     if str(e.get("status", "")).lower() != "discontinued"
                     for c in e.get("coursework") or []], "university courses", job_text, call)
    course = ""
    if courses:
        named = courses[0] if len(courses) == 1 else ", ".join(courses[:-1]) + " and " + courses[-1]
        course = f"My degree coursework covers {named}."
    second = " ".join(filter(None, [*sentences[2:], course]))

    langs = pipe._languages_sentences([l for l in profile.get("languages") or []
                                       if l.get("language") in ("English", "German")])
    ahead = " ".join(filter(None, [gap_sentence(plan.get("missing") or [], profile),
                                   _ask_first_step(profile, job_text, write)]))
    paragraphs = [opening, first, second, ahead,
                  closing_paragraph(profile, meta, langs)]
    text = pipe._with_article(pipe._plain_phrasing("\n\n".join(p for p in paragraphs if p), profile),
                              profile)
    for e in profile.get("experience") or []:
        org = e.get("employer") or ""
        if org and org.split()[0].lower() in pipe._PLACE_ARTICLE:
            text = re.sub(rf"\b([Aa]t) (?={re.escape(org)})", r"\1 the ", text)
    done = [pipe._polish_prose(p) for p in text.split("\n\n")]
    return "\n\n".join(naturalise(done, profile, write, call, log))


def summary(profile: dict, job_text: str, role: str, requirements: list, write, call,
            chosen: list = None) -> str:
    """The CV summary for this job: degree and finishing date, the requirements the
    profile proves (in the ad's own words), and the closest hands-on work."""
    degree = pipe._current_degree(profile)
    done = next((e for e in profile.get("education") or []
                 if str(e.get("status", "")).lower() == "completed"), None)
    if not degree:
        return ""
    school = degree["institution"].replace("Technische Hochschule", "TH")
    first = f"{degree['degree']} student at {school}"
    if degree.get("expected_end"):
        first += f" (finishing {degree['expected_end']})"
    if done:
        kind, _, field = done["degree"].partition(" ")
        first += f" with a {kind.rstrip('.')}. in {field}" if field else f" with a {kind}"
    out = [first.rstrip(".") + "."]
    work = [f"{label}: {line}" for label, line in planning.evidence_units(profile)]
    work = [w for w in work if pipe._FACT_LINE.match(w)]
    names = proven_by(work, requirements, job_text)
    if names:
        out.append(f"Project and work experience in {_listed_words(names)}.")
    tools = [i for items in (profile.get("skills") or {}).values() for i in items]
    listed_only = [r["skill"] for r in requirements
                   if r.get("status") == "have" and len(r["skill"].split()) <= 3
                   and any(pipe._in_ad(t, r["skill"]) for t in tools)
                   and not any(r["skill"].lower() in n.lower() for n in names)][:3]
    if listed_only:
        out.append(f"Skills also include {_listed_words(listed_only)}.")
    facts = list(chosen[:2]) if chosen else pick_facts(
        profile, job_text, role, requirements, 2, plan=brief(profile, job_text, write))
    if facts:
        listed = "\n".join(f"- {_past(pipe._FACT_LINE.match(f).group('bullet'))}" for f in facts)
        try:
            text = write("Write ONE sentence of at most 25 words for a CV summary, starting with "
                         "\"Built\", \"Developed\", \"Designed\" or \"Integrated\", that names these two "
                         "pieces of work briefly. Add nothing they do not say.\n\n" + listed,
                         max_tokens=120)
            text = " ".join(pipe._preclean(text).split()).strip(' "')
        except pipe.PipelineError:
            text = ""
        if text.split(" ")[0] in ("Built", "Developed", "Designed", "Integrated", "Wrote") \
                and len(text.split()) <= 30 and not pipe._added_tools(text, facts, profile) \
                and pipe._entails(text, facts, call):
            out.append(text)
    return " ".join(out)
