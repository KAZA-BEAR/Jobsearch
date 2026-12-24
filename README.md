# Jobsearch Assistant

A Windows desktop app for finding robotics, mechatronics and engineering jobs across
Europe, the US and Asia-Pacific, ranking them against your own profile,
tracking applications, and generating a tailored CV and cover letter for a single
job with a **local** language model.

The CV and letter generator is built around one rule: **nothing is ever added that
your `profile.json` does not say.** Requirements you do not meet are reported as
gaps, never written in. Every model-written sentence is fact-checked by the model
and by deterministic code checks before it reaches a document.

---

## Contents

- [Features](#features)
- [Requirements](#requirements)
- [Installation](#installation)
- [Local models (Ollama)](#local-models-ollama)
- [Your profile (`profile.json`)](#your-profile-profilejson)
- [Using the app](#using-the-app)
- [Command line](#command-line)
- [How CV and letter generation works](#how-cv-and-letter-generation-works)
- [Output files](#output-files)
- [Configuration](#configuration)
- [Project structure](#project-structure)
- [Troubleshooting](#troubleshooting)
- [Privacy](#privacy)
- [Recent changes](#recent-changes)
- [License](#license)

---

## Features

**Job search** (keyless sources unless noted)

| Source | What it covers |
|---|---|
| Bundesagentur für Arbeit | Germany's largest job database (public API) |
| Adzuna Europe | job aggregator for DE, AT, CH, NL, UK, FR, BE, IT, ES, PL (free key) |
| EURES | EU-wide jobs from the European Commission |
| EURES (doctoral filter) | PhD positions across Europe |
| Employer ATS boards | Greenhouse, Lever, SmartRecruiters, Ashby, Recruitee, Workday, Personio |
| Research & new employers | Fraunhofer, DLR, Max Planck, TH Deggendorf feeds, plus open-ended discovery: thousands of startup and company job boards from Common Crawl's public index, career pages of research institutes and engineering companies (Wikidata), Y Combinator startups and Hacker News "Who is hiring?" (`employer_feeds.py`) |
| New companies | Funding signals and new employers per market (`employer_feeds.py`) |
| LinkedIn / Indeed (optional) | via `python-jobspy` (free, no key), with each LinkedIn posting's full description |
| US / Asia | USAJOBS and Adzuna (free keys), MyCareersFuture (Singapore), employer ATS boards |

**Ranking and tracking**
- **Fit score 0–100** for every job against `profile.json` — instant, no model call.
- **Daily sweep** of your saved searches (Europe, and optionally the US and Asia-Pacific),
  limited to **one run per calendar day**, optionally scheduled as a Windows task.
- **Application tracker** with status, applied date and follow-up reminders.
- **Weekly clean-up**: once a week, jobs first seen more than 7 days ago are removed from
  the database, unless you track them or their ad names an application deadline with a
  date ("Bewerbungsfrist: 15.12.2026", "apply by 15 December"). "befristet bis
  30.06.2027" is a contract end, not a deadline, and does not count.

**CV and cover-letter tailoring**
- CV built from `profile.json` in code; the model only rewords bullets around keywords
  they already contain.
- Optional cover letter and three-sentence recruiter message, written by a separate,
  larger "writer" model and checked by a small "judge" model plus code.
- **Cited letters:** every sentence the writer puts in a letter names the profile fact it is
  based on, and is checked against that fact alone. A sentence that says more is
  replaced with your profile's own wording.
- At most four work or project examples per letter, the ones that best match the job,
  each saying where it happened (employer or project).
- Requirement extraction, meaning-based matching and a gap report, with warnings for hard
  requirements you do not meet (language level, finished degree, years of experience).
- Two LaTeX styles (plain ATS version and a styled version) for CV and letter.
- Writing-style check with a predictability score ("does this read machine-written?"), and
  a list of model-worded sentences for you to double-check before sending.

**Screen documents** (the PDFs you send, offline; an output folder's PDFs are compiled
from its .tex files first when the run made none)
- **ATS view:** the text as parsers see it (pdftotext, as OpenCATS uses, or pypdf), with
  checks for an empty text layer, name / e-mail / phone, standard headings, parseable
  dates, ligature and icon glyphs, words hyphenated across lines, two-column layouts, and
  how many key terms of a job ad appear.
- **AI-likeness:** a low / medium / high chance of being flagged, from the style checks
  (sentence-length variation, stock words, Wikipedia's "signs of AI writing", lexical
  diversity, concreteness, readability) and an optional **deep check**: the judge model
  reads the text token by token and measures how often each word was its own top guess
  (GLTR method). Model-written letters measured perplexity 4–8; human text and this
  app's letters, built from your own profile wording, 13–28.
- Detectors are unreliable, especially on short texts and for non-native English writers;
  the tab says so and gives notes for clearer writing, not a way to "beat" a detector.

---

## Requirements

- **Windows 10/11** (the app also runs from source on Linux/macOS; the scheduled
  daily task is Windows-only)
- **Python 3.10+** with Tkinter (only to run from source or build the `.exe`)
- **[Ollama](https://ollama.com/download)** for the local models (CV/letter generation only)
- **A LaTeX distribution** such as [MiKTeX](https://miktex.org) if you want PDFs
  generated automatically (otherwise you get `.tex` files)
- For the default models: a GPU with **6 GB VRAM** (tested on an RTX 3050 6 GB; LM
  Studio keeps part of the models in system RAM) and **16 GB RAM** (8 GB minimum).
  About 7 GB of disk for the three models.

---

## Installation

### Option A — build the `.exe`

```bat
build.bat
```

`build.bat` creates a `.venv`, installs the dependencies, compiles and import-checks
every module, and builds `dist\JobsearchAssistant.exe` with PyInstaller. Flags:

| Flag | Effect |
|---|---|
| `/nopause` | no prompts (for scripts) |
| `/nojobspy` | skip the optional LinkedIn/Indeed engine (smaller `.exe`) |
| `/fresh` | delete and recreate `.venv` first |

The `.exe` runs on any Windows PC without Python.

### Option B — run from source

```bash
pip install -r requirements.txt
python job_gui.py
```

Optional LinkedIn/Indeed search (`python-jobspy` pins an old numpy that often fails to
build, so it has its own installer):

```bash
python job_sources.py install-jobspy
```

---

## Local models (Ollama)

Install Ollama and download these models with `ollama pull <model>`:

| Role | Model | File |
|---|---|---|
| **Judge**: requirements, gap check, CV bullet edits, fact-check | `qwen3.5:4b` (Qwen3.5-4B) | ~3.3 GB |
| **Letter writer**: cover letter and recruiter message | `gemma4:e4b` (Gemma 4 E4B) | ~6.6 GB |
| **Embeddings**: meaning-based requirement matching | `nomic-embed-text` (v1.5) | ~0.3 GB |

The two jobs are split on purpose: the small judge models invented several letter
sentences per job for the fact-check to delete, so a larger model writes and the small one
checks. The writer runs at a low temperature (0.1) so it sticks to the facts.

```bash
ollama pull qwen3.5:4b
ollama pull gemma4:e4b
ollama pull nomic-embed-text
```

Ollama runs its server in the background once installed (default
`http://localhost:11434`; otherwise start the Ollama app or run `ollama serve`).
**You do not need to load the models yourself:** every request tells Ollama the context
to use (6144 tokens per model, `MODEL_CONTEXT` in `ats_pipeline.py`), and before each
run the app checks that both models are downloaded (it stops with the `ollama pull`
command if not), unloads other chat models to make room on the GPU and loads the judge;
the writer loads on its first call. Thinking is switched off (`think: false`). The
embedding model loads on first use.
To use other models, change **Judge model** and
**Letter writer** under Settings for the session, or set `ATS_MODELS` / `ATS_WRITER`
(see [Configuration](#configuration)) to change the defaults; on the command line use
`--model` / `--writer`.

Notes from testing on an RTX 3050 (6 GB, 32 GB RAM), Ollama 0.40:
- One job takes about **3–4½ minutes** (175–270 s over ten jobs on 2026-11-08), most
  of it the writer's two drafts (about 110 s together) and the judge's checks. The first
  run after Ollama starts takes several minutes longer while both models load from
  disk. Each run's `run_log.txt` shows where the time went.
- The writer (6.6 GB) does not fit on a 6 GB GPU, so part of it runs from system
  memory; Ollama swaps it with the judge between steps (already included above).
- `gemma4:e4b` became the writer on 2026-12-09 after one job (Agile Robots, senior
  robotics) run with each writer, judge `qwen3.5:4b`: 40 s of writing instead of
  129 s (whole run 166 s vs 269 s), the same fact-check result (2 sentences removed
  from each letter) and a smoother letter (1 same-word sentence start vs 5). Only one
  job was compared, so set **Letter writer** back to `gemma4:12b-it-qat` if letters
  get thinner.
- Writers compared on the same ten jobs (2026-11-08), judge `qwen3.5:4b`:
  - `gemma4:12b-it-qat` (default until 2026-12-09): no sentence cut by the fact-check, no letter padded
    from your profile, and it keeps the experience that fits each job; about 112 s of
    writing per job. Watch for small grammar slips ("building and tested").
  - `qwen3.5:9b`: about 40 s faster per job and smoother, but the fact-check cut 4 of
    its sentences, 3 letters needed padding with languages and coursework, and it
    shortened facts ("a ROS2 package for simulation"). Its "Earlier," / "Previously,"
    are removed when your profile's dates say otherwise.
- Judges compared on the same ten jobs: `granite4.2:8b` proved half as many
  requirements as `qwen3.5:4b` (23 vs 46), found almost none on two ads, and took
  about 50% longer - `qwen3.5:4b` stays the judge.
- Compared on the same three jobs (2026-11-05), against the previous pair (Qwen3-4B
  judge + 1-bit Bonsai-27B writer, about 2–2½ minutes per job):
  - Gemma 4 writer (then the default): no letter needed padding from your profile (Bonsai: 2 of 3), fewer
    fact-check deletions, and the letters name more of what the job asks for (Docker,
    Git, Linux for a test role; SLAM for a mapping thesis). Recruiter questions became
    specific.
  - Qwen3.5 judge: clean requirement names (Qwen3 gave "3D-LiDing localization" and a
    lone "c"), and it points the letter at the right experience (ROS2 for a robotics
    internship). It once marked required skills as nice-to-have in an ad stored as one
    long line. For German ads it gave German skill names until the prompt repeated the
    rule after the ad; any that still come back German are translated.
- To go back to the faster pair, set **Judge model** to `qwen3:4b-instruct-2507-q4_K_M`
  and **Letter writer** to `hf.co/prism-ml/Bonsai-27B-gguf:Q1_0` (Ollama **0.30.2 or
  newer** for Bonsai's 1-bit weights).
- A small writer such as `llama3.2:3b` is much faster, but more of its letter
  sentences are cut by the fact-check, so letters more often fall back to the plain
  version built from your profile.
- Not yet tested in this app: `ministral-3:8b` (6.0 GB, German supported) and, with
  32 GB RAM, `gemma4:26b-a4b-it-qat` (14.4 GB, only 4B parameters active per token).
  **Ternary-Bonsai-2-27B** does not load in Ollama (its 2-bit format is not supported).

---

## Your profile (`profile.json`)

`profile.json` is the **only source of facts** for your CV and letters. Keep it
accurate and complete — anything missing here cannot appear in a document.

```json
{
  "personal": {
    "name": "Jane Doe",
    "title": "Mechatronics Student",
    "email": "jane.doe@example.com",
    "phone": "+49 123 456 7890",
    "location": "Munich, Germany",
    "linkedin": "janedoe",
    "date_of_birth": "01/01/2000",
    "nationality": "",
    "work_authorisation": "EU citizen"
  },
  "profile_summary": "Aspiring Mechatronics Engineer focused on robotics. Bachelor's degree in electrical engineering. Currently pursuing an M.Sc in Robotics at TU Example.",
  "education": [
    {"degree": "M.Sc Robotics", "institution": "TU Example", "location": "Germany",
     "start": "Oct 2025", "end": "Present", "status": "in progress",
     "coursework": ["Control Systems", "Computer Vision"],
     "research_interests": ["SLAM"],
     "thesis": ""}
  ],
  "experience": [
    {"title": "Student Assistant", "employer": "Robotics Lab, TU Example",
     "location": "Germany", "start": "Jan 2026", "end": "Present",
     "bullets": ["Built and tested a 6-DOF arm in ROS2 and Gazebo."], "tools": ["ROS2"]}
  ],
  "projects": [
    {"name": "Line-following robot", "context": "University project", "year": "2024",
     "bullets": ["Designed the PCB and PID controller."]}
  ],
  "skills": {"Programming Languages": ["Python", "C++"], "Software Tools": ["ROS2", "Gazebo"]},
  "languages": [{"language": "English", "level": "Fluent"}, {"language": "German", "level": "B1"}],
  "certifications": [],
  "publications": []
}
```

Tips:
- Dates like `May 2025` or `Present`. An unfinished degree: add `(unfinished)` to the
  degree name or `"status": "unfinished"` — letters then say so.
- **Research interests are never presented as experience or coursework.**
- Write the summary as short résumé fragments with varied sentence length; letters turn
  them into first-person sentences ("I am an aspiring…", "My bachelor's degree is in…").

**Where the app looks for it**, in this order: the file you last picked with
**Browse…** (remembered) → `%APPDATA%\JobsearchAssistant\profile.json` → next to the `.exe` or
one folder above it → the copy bundled into the `.exe` (last resort; the log warns).

---

## Using the app

A sidebar on the left has seven pages, in a dark theme that is easy on the eyes over long
sessions. Searches run in the background; the status bar at the bottom shows progress
and the latest message, and **Activity log** opens the full log.

| Page | Purpose |
|---|---|
| **Jobs** | every job found so far, best fit first: search, filter (All / New / Last 24h / Tracked, Fit ≥), tailor a CV, track |
| **Find jobs** | one source at a time, grouped: Germany (Arbeitsagentur, Personio, Workday), Europe (EURES internships, Adzuna, LinkedIn/Indeed), PhD & research (PhD positions via EURES, research institutes and new employers, graduate employer boards), US & Asia (USAJOBS, Adzuna, MyCareersFuture, market notes). Each source shows only its search fields; its checkboxes (countries, sites, sources, "only graduate titles"…) are under **Advanced filters ▸**, which shows what is ticked while closed. Starting a search switches to Jobs, where new rows appear in green |
| **Applications** | application tracker and the CV & cover-letter generator |
| **Skills** | for the jobs at or above a fit score (default 60): the skills you have, the ones you lack, and what to learn next (asked by 2+ of those jobs or 5+ of all ads), plus a per-job list. **Write word bank** saves the full `skill_bank.md`/`.csv` to the data folder |
| **Screen documents** | pick a CV or letter PDF, or an output folder (**Latest output** = the newest run), optionally a job ad (**Use selected job**), and **Screen**: ATS view, AI-flag chance and style notes for each PDF. A folder without PDFs ("Compile PDF" is off by default) is compiled with pdflatex first; picking `body.tex` or another file in a folder screens that folder's PDFs. The deep AI check runs once per document type (the ATS and styled PDFs have the same text): about 30 s for a letter and 50 s for a CV with `qwen3.5:4b` |
| **New companies** | companies and startups newly hiring, and their job boards |
| **Settings** | CV models and server, profile, API keys, daily sweep, SEC email, health checks |

The **daily sweep** runs every enabled source in one go: **Run sweep now** at the bottom
of the sidebar, or schedule it under Settings → **Daily sweep…**.

**Generating a CV and cover letter**
1. Double-click a job under **Jobs** (or select it and press **Tailor CV**). Applications
   opens with the job description filled in; you can also paste one.
2. **Options ▸** holds *Region* (photo / date of birth / nationality conventions),
   *CV style* (`ats`, `styled` or `both`), *Cover letter*, *Review plan first*,
   *Compile PDF*, the recruiter's name and extra context for the letter.
3. The judge and letter-writer models are under **Settings** (*Judge model*,
   *Letter writer*, as Ollama model names) — leave the defaults unless you use other
   models. **Detect local models** lists what Ollama has downloaded and names any judge
   or writer that is missing, with the `ollama pull` command for it.
4. Press **Generate**. With *Review plan first* ticked, a window shows which
   requirements you meet and which bullets may be reworded; untick bullets to keep them
   word for word, then **Write CV**.
5. The line under the buttons shows the fit and any warnings; **More ▾ → Open outputs
   folder** opens the files. Read `report.md` before sending anything — see
   [Output files](#output-files) for what each section means.

If the job's required skills are all missing from your profile, the app writes the CV
and the report but **no cover letter** ("no cover letter: none of the required skills are
in your profile"): a letter could only list unrelated experience.

**EURES searches** (internships/Werkstudent and PhD positions) keep only jobs that mention
your field term, in any of the ads' languages (Mechatronik, mechatronica and mekatronik
all count for "mechatronics"). EURES itself matches *any* word of a query, so without
this "Werkstudent mechatronics" returned every Werkstudent ad.

**Full job descriptions.** The generator works from the job description, so sources whose
search results carry only a title or a teaser fetch each job's own page:
LinkedIn (through JobSpy), MyCareersFuture and SmartRecruiters (for relevant titles),
Max Planck (the full ad and the exact city), Personio ads written only in German (from
the company's own-language feed), Lever (the task and requirement lists, not just the
intro) and Workday (a job past the 30-details-per-search limit is fetched on a later
search). A job found again keeps the longer description and its fit is rescored.
TH Deggendorf's job pages were offline in October 2026 (the site was moving to
hochschule-deggendorf.de), so that source reports an error until they are back.

**New companies** finds employers three ways: **Scan funding** (US SEC Form D filings;
investment vehicles such as "… Fund LP" or "a Series of …" are skipped), **Find employers**
(employers in your collected jobs that no list monitors yet), and **Probe**, which looks
for a public job board on Greenhouse, Lever, SmartRecruiters, Ashby, Recruitee and
Personio. A typed name updates a company already listed ("AMP Robotics" → "AMP Robotics
Corp"). **More ▾ → Copy board entries** copies ready-to-paste lines for monitoring them
permanently: `Board(…)` lines for `job_sources.py` and `PersonioCompany(…)` lines for
`employer_feeds.py`. Each company's market code comes from its job locations (DE, CH,
NL, GB…).

To track a job, select it under **Jobs** and use **Track ▾** (or right-click it). In the
tracker on **Applications**, setting a job to *applied* stamps today's date and a
follow-up 7 days later unless you type your own dates; a due follow-up turns the row red
and shows "1 due" in the sidebar.
**More ▾** on the Jobs page exports the visible jobs, logs a summary by source, type,
market and company, re-scores against your profile, and deletes untracked jobs.
**Fit score** (Applications) scores pasted text without adding it to the list.

**Settings → API keys…** stores the free keys for USAJOBS and Adzuna in `settings.json`.
A key saved there overrides an environment variable of the same name. The US and Asia
employer boards are under Find jobs → Graduate employer boards → *Region*.

Everything the command-line scripts below can do is also in the app.

**Suggested keywords** (Settings → Daily sweep… → **Suggested keywords ▸**): whenever the
skills in `profile.json` change, the app looks up, in the background, other words job ads
use for them. Each skill is searched in [ESCO](https://esco.ec.europa.eu/), the EU's free
skills database (names in English and German, alternative names, linked skills), and your
local judge model keeps only real matches (ESCO matched "SLAM" to "Islam") and adds up to
three common job-ad terms of its own, e.g. KiCAD → "PCB design", "schematic capture";
SPI → "Serial Peripheral Interface". Select suggestions and add them to a search list
(research keywords, Workday, Arbeitsagentur, Adzuna or US & Asia), then **Save**. They only
widen the searches: the fit score, CV and letters never use them. The check runs at start,
when you pick a profile and every two minutes while the app is open; only new skills are
looked up (about 5 s each; about 3 minutes for a whole profile). Results are kept in
`word_bank.json` in the data folder; **Look up again** redoes them all.

**Daily sweep** (Settings → Daily sweep…) shows only the fit alert and the Windows schedule; the sources, startup/notification options, search terms and suggested keywords are in sections you open one at a time (**Sources ▸**, **Startup & notifications ▸**, **Search terms ▸**, **Suggested keywords ▸**), each showing a summary while closed. It can also cover Adzuna Europe and the US and
Asia-Pacific: US & Asia employer boards, USAJOBS, Adzuna and MyCareersFuture. They are
off by default. Set their search terms, countries and posting age in the same window.
Adzuna Europe searches by role (e.g. `Werkstudent`) plus any of a list of field words
(e.g. `Mechatronik Robotik Automatisierung`), because Adzuna matches whole words and a
two-word search like `Werkstudent Mechatronik` misses most postings. Leave the roles
and field words empty to use each country's defaults in its own language. The scheduled
Windows task reads the keys saved under **API keys** too, and skips a keyed source whose
key is missing.

**Settings → Health checks** reports pass, warn, fail or skip for each check, and
selecting a row shows the full reason. **Copy report** puts the results on the clipboard.
- *APIs*: each job source answers a small real search. Keyed sources are skipped
  without a key. JobSpy is
  only checked as installed, because a test scrape of LinkedIn risks a temporary block.
- *Ollama*: the program is installed, the local server answers (with a warning below
  version 0.30.2, which Bonsai needs), and every model the CV generator uses is
  downloaded (listed only while the server runs).
- *Hardware*: 64-bit Python, AVX2, RAM, GPU memory compared with the largest CV model
  (Ollama runs the judge and the writer one at a time), free disk space, and `pdflatex`
  for *Compile PDF*.
- *Pipeline*: the models set above really work. The embedding model ranks a related
  text above an unrelated one, the writer writes a sentence, the judge returns valid
  JSON, and a full CV + cover letter run on a built-in sample job (a fictional ROS2
  working-student ad) writes every file. Takes a few minutes; skipped when Ollama is
  not running.

The checks store nothing: no jobs are saved, and the sample run writes to a temporary
folder that is deleted afterwards. Only *Pipeline* loads models in Ollama.

---

## Command line

```bash
# CV + letter for one job, headless (same pipeline and defaults as the Generate button)
JobsearchAssistant.exe --ats job.txt --region DE
# other models: --model is the judge, --writer writes the letter
JobsearchAssistant.exe --ats job.txt --model "qwen3:4b-instruct-2507-q4_K_M" --writer "llama3.2:3b"

# Daily sweep (what the scheduled Windows task runs)
JobsearchAssistant.exe --sweep
```

From source, the same with `python job_gui.py --ats job.txt`. `--ats` writes its log to
`%APPDATA%\JobsearchAssistant\ats_headless.log`.

```bash
python daily_sweep.py --force              # ignore the once-per-day limit
python daily_sweep.py --install 08:00      # register a daily Windows task
python daily_sweep.py --uninstall

python job_sources.py search-jobspy "robotics engineer" --location Berlin --pages 2
python linkedin_jobs.py export jobs.csv
python skill_bank.py --out .               # skill word bank from the ads' requirement sections
```

**Skill word bank** (`skill_bank.py`): reads only the requirement sections of the ads in
your database ("Your profile", "What you bring", "Ihr Profil", "Anforderungen"; ads
without one are skipped), cuts them into list items, strips lead-ins such as "experience
with" or "sehr gute Kenntnisse in", and counts the skills left. German and English names
of one skill are merged (Mechatronik = Mechatronics, Teamfähigkeit = Teamwork), and a
skill must appear in ads of at least two employers, so one company's repeated blurb does
not count. It writes `skill_bank.csv` and `skill_bank.md`: skill, category (technical,
soft, field of study, language), number of ads, share, and whether your `profile.json`
already has it. Every skill in your profile (skills lists, job tools, coursework, research
interests, degree fields, languages) is in the bank too, with how many ads ask for it
under any of its spellings ("ROS2" also counts "ROS 2" and "robot operating system",
"Control Systems" also "Regelungstechnik"), so skills no ad mentions show up with 0.
A third section goes through `ats_outputs/`: for each of your skills, how many of your
past cover letters and recruiter messages named it, how often a bullet with it was moved
to the top of its job in the CV, how many of those jobs asked for it and counted it as
met, and which requirements were missing most often (a job run more than once counts
once, its latest run).
Offline, about a second for 500 ads.

---

## How CV and letter generation works

```
job ad ──► 1  requirements (quote-verified, skill names in English even for a
              German ad) + job title/company
           2  gap analysis: vocabulary → meaning-based matching (embeddings)
              → judge verifies the top-3 profile lines ("yes / partly / no");
              a job or project bullet naming the skill beats a skills-list line
           3  rewrite plan (you can review it)
           4  CV bullets reworded one at a time by the judge, each checked
           5  recruiter message (3 sentences) by the writer: intro, one real job
              or project example, one question; fact-checked, missing parts
              completed in code
           6  cover letter by the writer, from numbered facts (F1, F2, …), your
              profile lines ranked by relevance to the job, with only the
              courses and research interests that match it; the job brief also
              names up to two more of your work examples that fit
              → every sentence cites the fact(s) it uses and is checked against
                them (judge + code); one that says more is replaced with the
                profile's own line, or dropped when the letter already says it
              → at most 4 work/project examples, ranked by relevance to the job
                (its requirements, and the job title's words counted double);
                each says where it happened
              → short but true? free repairs in code first: opening and closing,
                paragraphs, then courses that match the job, your languages only
                when the ad asks about German or English, and your best-fitting
                unused bullets. Only if that is not enough does the writer
                draft or rewrite again
              → whole-letter fact-check (judge + code) → clean-up (padding,
                repeats, job-ad talk, any "keen to learn" sentence)
              → style revision by the writer only when the letter reads as
                machine-like (predictability above 50), kept only if nothing new
                is claimed
              → final pass in code: stiff phrasing said plainly, a bullet split
                into two short sentences joined back in your words, "In that
                role," / "There," pointed at the right place, and "Earlier," /
                "Previously," kept only when your dates agree
              → still too little? letter built from profile.json instead
           7  LaTeX → PDF, report.md, run_log.txt
```

The recruiter message is written before the letter on purpose: both prompts start with
the same rules, style guide, job brief and facts, so Ollama's prompt cache lets the
letter skip re-reading about 1,700 tokens. Every step that needs no model (the repairs,
clean-up, ordering) runs before any extra call to the writer, the slowest model.

**What the checks guard against** (deterministic code in `ats_checks.py` and
`ats_pipeline.py`, on top of the judge model):
- claiming a requirement you do not meet, or a skill/tool not in your profile
- adding a tool to a fact that does not mention it ("…ANSYS workflows using Python"),
  also via a follow-up sentence that cites only your skills list ("This work used
  Solidworks and FreeCAD for modeling.")
- tying a tool from your skills list to a job or project whose bullets and tools do not
  name it ("I used Solidworks for these tasks", "I used ROS2 and Gazebo during my time
  as a Student Assistant"); naming it on its own ("My skills include Docker and Git")
  is fine
- inflation ("led", "expertise", "extensive", "hands-on", "in-depth", "proven"), made-up
  numbers, "1 feature" → "features"
- merging two bullets into one claim, or attaching work to the wrong employer/project
  (words of the job title itself, like "Embedded" or "bipedal robots", never count as a
  claim)
- "This reduced downtime…" placed after a different example than the one it belongs to
- research interests presented as experience, coursework, skills or "focus"
- an unfinished degree mentioned without saying so; schools renamed or translated, also
  half-translated ("Technical Hochschule Deggendorf")
- any "keen to learn X" / "want to learn X" sentence: a letter says what you have done,
  not which requirement you miss
- "Earlier," / "Previously," that contradicts your profile's dates ("Earlier, as a
  Student Assistant …" after a 2023 job, though that job started in 2026), and "In that
  role," pointing at the wrong employer
- stiff or repeated lines: "<place> was my workplace as <role>", "… is my current
  school", a second "I am an aspiring …" or degree sentence under the opening
- text copied from the job ad or addressed to the reader ("you will…"), restating
  the job's requirements, and tool lists longer than three items
- the same place named in every sentence ("As a … at …, I …" → "There, I also …"), or
  twice in one sentence; your courses mentioned twice
- recruiter messages with a run-on question, a missing comma, or a title noun where a
  verb belongs ("approach Integration LiDAR data" → "approach integrating …"), and two
  sentences in a row opening with "I" ("I wrote … at SOCO …" → "At SOCO …, I wrote …")
- the job title with no noun after it or with its gender tag ("applying for the
  Werkstudent - Lebensdauertest (all genders) at …" → "… Lebensdauertest position at …")
- a short letter topped up with courses unrelated to the job: only courses whose field
  appears in the ad are added (B.Sc *Power Electronics* for a power-electronics job,
  never *Additive Manufacturing* for a computer-vision role), your language levels
  only when the ad asks about German or English
- your job title read as a place ("… at Student Assistant (SHK) at Robotics Lab" → "… as a
  Student Assistant (SHK) at the Robotics Lab"); titles that already say what they are
  ("Masterarbeit: …", "Internships: …") get no extra "position"; project names that are
  not plain titles are quoted
- CV bullets that drop a number, tool or action verb, add buzzwords, or repeat words

Job titles and company names with abbreviations ("Stud. Assistant", "H. & W. … GmbH",
"o.ä.") are kept whole, so their dots are not read as sentence ends.

**Writing style.** Prompts follow a "write like a person" style guide (plain words,
varied sentence length, no stock AI phrases, no lists of three). `report.md` includes a
**predictability score** (0–100) from sentence rhythm, repeated openings, stock phrases
and — for model-written sentences — their real perplexity from Ollama. It is an
estimate, not an AI-detector result.

---

## Output files

Each run writes to `ats_outputs\<company>_<role>_<date>\` in the **project folder** (the
folder above `dist\` for the `.exe`; an `.exe` copied elsewhere uses its own folder). The
folder is in `.gitignore`.

| File | Content |
|---|---|
| `cv_ats.tex/.pdf` | plain one-column CV for upload to job portals |
| `cv_styled.tex/.pdf` | styled CV for email / people |
| `cover_letter_ats.tex/.pdf` | plain cover letter |
| `cover_letter_styled.tex/.pdf` (+ `info.tex`, `body.tex`) | styled cover letter |
| `recruiter_message.txt` | short message for LinkedIn / email |
| `report.md` | what was generated and everything you should check (below) |
| `run_log.txt` | the run's timed log: every model call by step (requirements, letter draft, sentence check, style revision…) with seconds and token counts, then the activity log. Time spent reviewing the plan is not counted |
| `tailored_experience.json` | the reworded experience section and notes |

**`report.md` sections** (a section appears only when it has something to say):

| Section | Meaning |
|---|---|
| Keyword fit | score, requirements met / missed with the proof line for each, hard requirements you do not meet |
| What was generated | per job: bullets reworded, reordered or kept |
| Writing style | predictability score for the letter and the recruiter message |
| Removed by the fact-check | sentences cut as unsupported by your profile, and why; repaired ones show the replacement |
| Left out to keep the letter to 4 examples | true facts dropped as less relevant to this job |
| The model's draft that was replaced | when the letter fell back to the plain profile version: the reason and the draft |
| Removed by the clean-up | padding, repeats and job-ad talk taken out (sentences only reworded or shortened are not listed) |
| Checks that still fail | warnings to act on (e.g. German level, unfinished degree, letter built from the profile) |
| Sentences to double-check | sentences the model worded itself; they passed every check, but only you know if each is exactly right |
| Notes | e.g. how many sentences the fact-check changed |

For a signature and photo, put `sig.png` and `profile_pic.png` in
`%APPDATA%\JobsearchAssistant\assets\` (the photo is used only where the region expects one).

---

## Configuration

**Data folder:** `%APPDATA%\JobsearchAssistant` for the `.exe`; the project folder when run from
source. (The app was called *EU Job Search* until October 2026; on its first start the
new version moves an existing `%APPDATA%\EUJobSearch` folder here.) Contains the job database (`robotics_jobs.db`), `company_radar.db`,
`settings.json` (remembered profile path, API keys, SEC contact email, discovery options,
and the daily sweep's searches and last run), `word_bank.json` (suggested search keywords
and your profile's words with their synonyms), `profile_backups\` (the last 30 versions
of profile.json saved from the Profile page), `embed_cache.json`, `discovery_cache.json`
and `crash.log` (each start and normal close, and the traceback of any error, since the
`.exe` has no console). Until December 2026 the sweep settings, its last-run record, the
suggested keywords and the profile words were four files of their own; the first start of
a newer version moves them into `settings.json` and `word_bank.json` and keeps the
originals in `old_data_files\`.
Generated CVs and letters go to `ats_outputs\` in the project folder instead (see
[Output files](#output-files)).

**Environment variables** (all optional; the API keys can also be set in the app):

| Variable | Purpose |
|---|---|
| `ATS_MODELS` | judge model, default `qwen3.5:4b` |
| `ATS_WRITER` | letter-writer model(s), default `gemma4:e4b`; comma-separate several to draft in parallel |
| `ATS_BACKEND` | `ollama` (default), or `openai` for another OpenAI-compatible server (vLLM, llama.cpp, LM Studio) |
| `ATS_BASE_URL` | model server, default `http://localhost:11434` (Ollama); with `openai`, the address ending in `/v1` |
| `ATS_MODEL` | judge for scripts that name no model (default: `ATS_MODELS`'s judge); an empty **Judge model** field in Settings uses the first model Ollama has loaded |
| `ATS_EMBED_MODEL` | embedding model, default `nomic-embed-text` |
| `JOBSEARCH_DATA_DIR` | override the data folder |
| `JOBS_DB` | override the job database path |
| `USAJOBS_API_KEY`, `USAJOBS_EMAIL`, `ADZUNA_APP_ID`, `ADZUNA_APP_KEY` | US / Asia sources |

---

## Project structure

| File | Role |
|---|---|
| `job_gui.py` | desktop app (Tkinter); `--ats` and `--sweep` headless modes |
| `ats_pipeline.py` | CV/letter pipeline: model calls, drafting, merging, fact-check, outputs |
| `ats_plan.py` | profile check, requirement extraction, gap analysis (incl. meaning-based matching via Ollama embeddings), rewrite plan, and the prompts and JSON schemas sent to the models |
| `ats_checks.py` | all deterministic checks, keyword and style analysis, and Screen documents (text extraction, ATS checks, style and token-rank (GLTR) AI-likeness) |
| `ats_latex.py` | LaTeX templates for CVs and letters, and per-market conventions (photo, date of birth, nationality) |
| `fit_score.py` | 0–100 fit score, profile lookup, and suggested search keywords for your skills (ESCO + local model) |
| `daily_sweep.py` | once-a-day sweep and Windows task |
| `skill_bank.py` | skill word bank from the requirement sections of the saved ads, and your profile's words with their synonyms (Profile page) |
| `system_checks.py` | the health checks (Settings): API, Ollama, hardware and pipeline |
| `linkedin_jobs.py` | job model, SQLite store, shared HTTP helpers, LinkedIn APIs |
| `job_sources.py` | EURES and student-job classification, PhD positions (EURES doctoral filter), employer ATS boards, US / Asia-Pacific sources, optional LinkedIn/Indeed engine (`python job_sources.py install-jobspy` installs it) |
| `employer_feeds.py` | Arbeitsagentur, Personio, Workday, research institutes; newly hiring companies; open-ended discovery (Common Crawl job boards, career-page detector, Wikidata, YC, HN) |
| `build.bat`, `jobsearch.spec` | Windows build |

---

## Troubleshooting

| Problem | Fix |
|---|---|
| "Could not reach http://localhost:11434" | start Ollama (the Ollama app, or `ollama serve`) |
| "Could not reach http://localhost:1234/v1" | an old LM Studio setting: remove the `ATS_BASE_URL` and `ATS_BACKEND` environment variables, or set the Settings → *Server* field to `http://localhost:11434` |
| "Not downloaded in Ollama: …" | run the `ollama pull …` command it names |
| A model loads but is extremely slow | it is probably a Qwen3.5-architecture model at a normal quantisation — use the defaults |
| A job takes several minutes | 3–4½ minutes is normal with the Gemma 4 12B writer on a 6 GB GPU (the first job after Ollama starts takes longer while the models load); `run_log.txt` in the output folder lists every model call with its time. A smaller writer is faster but its letters lose more to the fact-check |
| "answer ran past its … token limit" | raise the model's context in `MODEL_CONTEXT` (`ats_pipeline.py`) to 8k+ |
| Cover letter "assembled from profile.json" | the writer's draft lost too much to the fact-check; `report.md` shows the draft and the reason. The letter is true but plain — personalise it |
| "no cover letter: none of the required skills are in your profile" | intentional: the CV is still written; a letter would have nothing relevant to say |
| No PDFs | install MiKTeX/TeX Live and tick *Compile PDF*; missing packages install on first use |
| "JobsearchAssistant.exe is running" during build | close the app first |
| The app closed by itself | read `crash.log` in the data folder: a traceback means an error (report it); "started" with no "closed normally" means the process was ended from outside |
| "database disk image is malformed" | close the app and restore `robotics_jobs.db` from a backup copy. Run only one copy of the app at a time: two copies writing the same database can damage it |

---

## Privacy

Everything runs locally: job searches call public job APIs, and the CV/letter models run
in Ollama on your machine. Nothing from your profile is sent to an online AI service.
The suggested-keywords lookup sends only your skill names (e.g. "ROS2", "KiCAD") to the
public ESCO API, nothing else from the profile.

**Before pushing this project to GitHub**, keep your personal data out of the repository.
The included `.gitignore` already excludes `profile.json` and its backups, generated
PDFs and outputs, the local databases and caches, and the build folders. Share a
placeholder profile such as the example above instead of your real one.

---

## Recent changes

**December 2026**
- **The CV tab now uses Claude** to write and review (`ats_claude.py`): draft, review by a second
  Claude as the hiring manager, revision. It needs Claude Code installed and signed in
  (`irm https://claude.ai/install.ps1 | iex`, then `claude` and `/login`), runs on your Claude
  plan, and sends your profile and the ad to Anthropic. Models: Settings (`opus` writes,
  `sonnet` reviews). "Review plan first" and the example drop-downs are gone from the tab.
  `--ats` on the command line uses Claude too (`--writer`, `--reviewer`).
- **Also with Claude:** the requirements table and recruiter message in each output, and the
  "Pipeline" health checks. Keyword lookups send several words per question.
- **Related search keywords and profile-word synonyms also come from Claude** (`haiku`). The
  local model is left for Screen documents' deep AI check, which needs token probabilities that
  Claude does not give out.
- **`/apply` in Claude Code**: `/apply <ad, file or link>` has Claude check eligibility, write the
  CV and letter from `profile.json`, have a second agent review them as a hiring manager, and
  render PDFs with the app's layout (`apply_render.py`). It sends your profile to Anthropic and
  uses your Claude plan. Workflow adapted from ai-job-search (MIT, (c) 2026 Mads Lorentzen and
  contributors).
- **English letter and CV summary composed in a fixed plan** (`ats_compose.py`): the code
  picks the work closest to the job; the models only word single pieces, each checked
  against its fact. The letter names the problem in the ad that fits, says which named
  tools or sensors you have not worked with, and ends with when you finish, relocation
  and languages. If fewer than two work lines exist, the older writer is used.
  The motivation names the problem and your closest research interest. The CV summary
  gives your finishing date and the ad's own words for what your profile shows.
  Work sentences are linked by place, date and kind of work, all read from the profile.
  A last step has the writer rewrite each paragraph in a less scripted voice (up to three
  rounds, a few minutes). A rewrite is used only if it keeps every fact, adds none, and
  scores better on set phrases, style notes and how guessable the wording is.
- **One reading of each ad, no keyword lists per field**: the writer model reads the ad beside
  your whole work history and names the posting, its subject in English, the hard part, what
  you have not done yet and a first step, and scores each line of work on its own. Each
  sentence is checked before use; your tools the ad names count as requirements you meet.
- **You choose the letter's examples**: with "Review plan first" ticked, the review window
  shows the four pieces of work picked for the English letter; change or leave out any.
- **CV ordered for the job**: skills the ad names come first, and experience bullets,
  projects and courses are sorted by closeness to the ad. A "looking for ..." sentence
  in the profile summary is left out. Nothing is added or reworded by this.
- **Cover letter**: sentences starting "Furthermore," or "Also" are no longer cut as
  pointing at the wrong example. A motivation sentence that only repeats the job title is
  rewritten from the ad (or removed), the "glad to talk in an interview" closing is kept,
  and "applying for Master Thesis: X" reads "applying for the master thesis on X".
- **Contact and address**: a contact named in the middle of a long line is found
  ("Mrs. Lisa Schäfer Recruiting +49 ..."), "Stuttgart, DE, 70569" prints as
  "70569 Stuttgart", and a long contact line in the styled letter is shrunk to fit.

**November 2026**
- **Screen documents** page: ATS view and AI-likeness of any CV or letter (see
  [Features](#features)). Sources: GLTR (Gehrmann et al. 2019), GPTZero's burstiness,
  Wikipedia's "Signs of AI writing", MTLD (McCarthy & Jarvis 2010), Liang et al. 2023 on
  detector bias, OpenCATS and OpenResume for how parsers read files.
- **Styled CV and letter read cleanly by parsers**: the contact icons map to spaces in
  the PDF text layer (pypdf read "♂phone +49 ..." and "/linkedin-in" before), and the
  styled CV no longer hyphenates words across lines ("observa- tion").
- **Skill word bank** (`python skill_bank.py`): the skills your saved ads ask for, counted
  from their requirement sections only, with what your profile already covers.
- **Weekly clean-up** of jobs older than a week that you do not track and whose ad
  names no application deadline.
- Letters drop a bare "I have experience with Python." when the body already shows that
  work, and job titles in prose lose their gender tag ("Werkstudent (m/w/d)") and ad
  decoration ("... Padawan Wanted -- Robotics Internship | Munich position").
- Letter phrasing from the five-job test of 29 November: a project named after its result
  ("Runner-up, NEO & NERC robotics competitions") reads "At the NEO & NERC robotics
  competitions, ..." instead of repeating itself; a paragraph that opens with a bullet
  names its job or project; "This involved ..." across a paragraph break, "I am seeking
  the ...", "X employed me as ..." and an empty "I am interested in the work at X." are
  said plainly or dropped.
- One-line Personio ads with "Requirements:" written inline are read correctly (the
  equal-opportunity text after "Not sure if you meet every single requirement?" was read
  as the requirements), "a bachelor's or master's degree" no longer warns that a
  master's is required, a company name is never a requirement, and the VLSI course no
  longer counts as proof of VHDL, Verilog or FPGA.
- **New default models**: `qwen3.5:4b` as judge and `gemma4:12b-it-qat` as letter writer,
  after side-by-side runs on the same ten jobs against the old pair (Qwen3-4B + Bonsai
  27B), `granite4.2:8b` as judge and `qwen3.5:9b` as writer (see
  [Local models (Ollama)](#local-models-ollama)). Scripts that name no model now use
  these defaults instead of whichever model Ollama has loaded.
- **Truer, better-targeted letters**: no skill from your skills list tied to a job that
  does not mention it, no "keen to learn" sentences, coursework and research interests
  only where they match the job, your most relevant experience chosen per job, no
  repeated opening or degree line, plain wording in place of stiff turns, split bullets
  joined back, and "In that role" / "Earlier" checked against your profile. Short
  letters are topped up only with job-relevant lines.
- **German-language requirements**: "Deutsch- oder Englischkenntnisse" (German *or*
  English) and "Deutschkenntnisse runden Dein Profil ab" (rounds off your profile) are no
  longer reported as hard German requirements. Skill names from German ads are given in
  English.
- **Suggested keywords** for the daily sweep, looked up in ESCO and checked by your local
  model whenever your profile's skills change (see [Using the app](#using-the-app)).
  The Daily sweep window opens one section at a time so it always fits on screen.
- **Pipeline health checks**: Settings → Health checks → *Pipeline* tests embeddings,
  the judge, the writer and a full CV + letter on a sample job.
- **Report wording**: "bullet(s) reworded" only counts bullets that actually changed.
- **Leaner code**: the standalone command-line tools of seven provider modules were
  removed, and small modules were combined (24 scripts → 12): the Arbeitsagentur,
  Personio, Workday and research feeds are in `employer_feeds.py`, the JobSpy installer
  is `python job_sources.py install-jobspy`, the per-market CV rules are in `ats_latex.py`,
  the embedding matcher in `ats_plan.py` and the suggested keywords in `fit_score.py`.
  The app and the documented commands are unchanged.

**October 2026**
- **Renamed** from *EU Job Search* to **Jobsearch Assistant** (it covers Europe, the US and
  Asia-Pacific): `JobsearchAssistant.exe`, data in `%APPDATA%\JobsearchAssistant` (the old
  `%APPDATA%\EUJobSearch` folder was merged in by hand; it is no longer moved
  automatically).
- **Ollama instead of LM Studio** for the local models: its own API with the context set
  per request, thinking switched off, a clear stop when a model is not downloaded, and
  health checks for the Ollama program, server version and models. See
  [Local models (Ollama)](#local-models-ollama).
- **Full job descriptions** from LinkedIn, MyCareersFuture, SmartRecruiters, Max Planck,
  German-only Personio ads, Lever and Workday, where search results carried only a title
  or a teaser (see [Using the app](#using-the-app)).
- **Letter wording checks**: the job title gets "position" only when it does not already
  say what it is, without its gender tag; courses come from the degree that matches the
  job; "at <your job title> at …" becomes "as a <job title> at the …"; recruiter messages
  do not open two sentences in a row with "I".
- **`crash.log`** in the data folder records each start, normal close and any error, since
  the `.exe` has no console.

---

## License

This project is licensed under the [PolyForm Noncommercial License 1.0.0](LICENSE).
You may use, modify and share it for personal, research, educational and other
**noncommercial** purposes. **Commercial use is not permitted.** For a commercial
license, contact the author.

The third-party libraries it uses keep their own licenses (Apache-2.0, MIT, BSD,
MPL-2.0 and others). They are listed in [THIRD_PARTY_LICENSES.md](THIRD_PARTY_LICENSES.md).
