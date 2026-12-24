"""Remove the marks of machine writing from a draft's letter, summary and message.

Three steps: `scrub` takes out characters nobody types (dashes as punctuation,
invisible characters); a separate Claude call edits formulaic sentences; `stock`
names any set phrase still left, so it reaches the report.
"""

from __future__ import annotations

import re
import unicodedata

FIELDS = ("cover_letter", "summary", "recruiter_message")

# Set phrases and sentence shapes, English and German.
PATTERNS = (
    r"passionate", r"passion for", r"leverag\w*", r"excited to", r"thrilled", r"\bkeen to\b",
    r"eager to", r"aligns? (?:well |perfectly |closely )?with", r"perfect (?:fit|match)",
    r"delv\w+", r"seamless\w*", r"spearhead\w*", r"testament to", r"in today's",
    r"furthermore", r"moreover", r"not only\b[^.]{0,80}\bbut also", r"what draws me",
    r"that draws me", r"brings? together", r"two kinds of", r"side comes from",
    r"comes from (?:two|three|my)", r"which is the kind of", r"that matters here",
    r"i would start small", r"is among my research interests", r"bridg\w+ the gap",
    r"my (?:cv|profile) does not", r"mit großem interesse", r"hiermit bewerbe", r"leidenschaft\w*", r"genau das richtige",
    r"perfekt\w* (?:zu|passt)", r"darüber hinaus",
)
_STOCK = re.compile("|".join(PATTERNS), re.I)

SYSTEM = """You are a copy editor. You get the cover letter, CV summary and recruiter message of
one job application, written by an AI. Make them read as the applicant typed them.

Rewrite only sentences that sound machine written:
- framing sentences that announce what comes next ("The testing side comes from two jobs");
- neat pairings and contrasts ("two kinds of work", "not only ... but also", "both sides");
- a clause tacked on to explain why the fact before it matters to the employer;
- stock phrases, inflated words, three-item lists used for rhythm;
- several sentences in a row built the same way.

Say the fact plainly instead, or delete the sentence if it holds no fact. Keep every fact,
number, name, admitted gap, date and the paragraph breaks. Add no claim, motivation or plan.
No dashes as punctuation. Keep the language (English or German) and do not get longer.
Return a sentence that already sounds human unchanged."""


def scrub(text: str) -> str:
    """Characters only: invisible ones out, odd spaces and punctuation dashes replaced."""
    text = "".join(c for c in text if unicodedata.category(c) != "Cf")
    text = re.sub(r"[^\S\n]*(?:—|--|(?<=\s)(?<!\d\s)–(?=\s)(?!\s\d))[^\S\n]*", ", ", text)
    text = text.replace("\u00a0", " ").replace("\u202f", " ").replace("…", "...")
    return re.sub(r"[^\S\n]{2,}", " ", text)


def stock(draft: dict) -> list:
    """Set phrases still in the draft."""
    found = []
    for field in FIELDS:
        for match in _STOCK.finditer(draft.get(field) or ""):
            found.append(f"'{match.group(0)}' in the {field.replace('_', ' ')}")
    return found


def clean(draft: dict, edit) -> tuple[dict, int]:
    """The draft with its three texts edited. `edit(system, prompt, fields)` asks
    Claude and returns those fields. Also returns how many sentences changed."""
    draft = dict(draft)
    texts = {f: scrub(draft.get(f) or "") for f in FIELDS}
    present = [f for f in FIELDS if texts[f].strip()]
    changed = 0
    if present:
        prompt = "\n\n".join(f"<{f}>\n{texts[f]}\n</{f}>" for f in present)
        phrases = stock(texts)
        if phrases:
            prompt += "\n\nThese must go: " + "; ".join(phrases)
        answer = edit(SYSTEM, prompt, present)
        for field in present:
            new = scrub(str(answer.get(field) or "")).strip()
            # an empty or much longer answer is not an edit
            if not new or len(new) > len(texts[field]) * 1.15 + 40:
                continue
            before = set(re.split(r"(?<=[.!?])\s+", texts[field].strip()))
            changed += sum(s not in before for s in re.split(r"(?<=[.!?])\s+", new))
            texts[field] = new
    draft.update(texts)
    return draft, changed
