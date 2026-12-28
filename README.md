# Jobsearch Assistant

A Windows desktop app for finding robotics, mechatronics and engineering jobs across
Europe, the US and Asia-Pacific, ranking them against your own profile,
tracking applications, and generating a tailored CV and cover letter for a single
job with **Claude**, through Claude Code.

The CV and letter generator is built around one rule: **nothing is ever added that
your `profile.json` does not say.** Requirements you do not meet are reported as
gaps, never written in. A second Claude call reviews every draft for unsupported
claims; read the letter before you send it all the same.

---

## Contents

- [Features](#features)
- [Requirements](#requirements)
- [Installation](#installation)
- [Claude Code](#claude-code)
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

**Autopilot** (the app's first page): one button searches for graduate jobs in Germany,
picks the best matches, and writes a CV and letter for each, from the start date you give.
Every letter is edited to remove machine-sounding wording. Nothing is sent: read the
files and apply yourself.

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
- Claude writes the CV by following the `resume-guide` skill (`.claude/skills/resume-guide/`):
  it picks and orders skills, bullets, projects and courses and writes the summary. Titles,
  employers and dates stay as your profile has them. A job's CV is one page; the general CV
  (no ad) is the two-page master.
- Claude writes the cover letter and a short recruiter message, reviews them as the hiring
  manager, then revises them.
- A requirements table (met, partly, missing) with the profile line behind each, and
  **⚠ Check** lines for what could rule you out (language level, enrolment, permit, dates).
- Two LaTeX styles (plain ATS version and a styled version) for CV and letter, one page for
  the letter.
- `/apply` in Claude Code does the same for one ad, without the app.

**Screen documents** (the PDFs you send, offline; an output folder's PDFs are compiled
from its .tex files first when the run made none)
- **ATS view:** the text as parsers see it (pdftotext, as OpenCATS uses, or pypdf), with
  checks for an empty text layer, name / e-mail / phone, standard headings, parseable
  dates, ligature and icon glyphs, words hyphenated across lines, two-column layouts, and
  how many key terms of a job ad appear.
- **AI-likeness:** a low / medium / high chance of being flagged, from the style checks
  (sentence-length variation, stock words, Wikipedia's "signs of AI writing", lexical
  diversity, concreteness, readability) and an optional **deep check**: a local model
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
- **[Claude Code](https://claude.com/claude-code)**, signed in, on a Claude plan (CV/letter
  generation and keyword lookups)
- Optional: **[Ollama](https://ollama.com/download)** with `qwen3.5:4b` (~3.3 GB), only for
  Screen documents' deep check
- **A LaTeX distribution** such as [MiKTeX](https://miktex.org) if you want PDFs
  generated automatically (otherwise you get `.tex` files)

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

## Claude Code

Install it once in PowerShell, open a new window, run `claude` and type `/login`:

```powershell
irm https://claude.ai/install.ps1 | iex
```

The app runs the `claude` command for each request, with no tools, so a job ad can make it
do nothing but answer. It uses your Claude plan and its limits.

| Used for | Model (Settings) | Cost per use |
|---|---|---|
| CV, then letter: write, revise, remove AI wording | `opus` | with the review: up to 5 requests, about 45,000 tokens |
| Reviewing it as the hiring manager | `sonnet` | included above |
| Search keywords and word synonyms | `haiku` (fixed) | a few requests, only for new words |

If you reach your plan's limits, set **Claude writer** to `sonnet`.

**Ollama is optional.** Only Screen documents' *deep check* needs it (`ollama pull
qwen3.5:4b`): it measures how predictable each word is, which Claude does not report.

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

The sidebar has five entries: **Autopilot**, **Jobs** (Found jobs, Search, New companies),
**Applications** (Write and track, Check documents), **Profile** (My profile, Skill gaps)
and **Settings**. Where an entry holds several pages, a bar above the page switches them.

| Page | Purpose |
|---|---|
| **Jobs** | every job found so far, best fit first: search, filter (All / New / Last 24h / Tracked, Fit ≥), tailor a CV, track |
| **Find jobs** | one source at a time, grouped: Germany (Arbeitsagentur, Personio, Workday), Europe (EURES internships, Adzuna, LinkedIn/Indeed), PhD & research (PhD positions via EURES, research institutes and new employers, graduate employer boards), US & Asia (USAJOBS, Adzuna, MyCareersFuture, market notes). Each source shows only its search fields; its checkboxes (countries, sites, sources, "only graduate titles"…) are under **Advanced filters ▸**, which shows what is ticked while closed. Starting a search switches to Jobs, where new rows appear in green |
| **Applications** | application tracker and the CV & cover-letter generator |
| **Skills** | for the jobs at or above a fit score (default 60): the skills you have, the ones you lack, and what to learn next (asked by 2+ of those jobs or 5+ of all ads), plus a per-job list. **Write word bank** saves the full `skill_bank.md`/`.csv` to the data folder |
| **Screen documents** | pick a CV or letter PDF, or an output folder (**Latest output** = the newest run), optionally a job ad (**Use selected job**), and **Screen**: ATS view, AI-flag chance and style notes for each PDF. A folder without PDFs ("Compile PDF" is off by default) is compiled with pdflatex first; picking `body.tex` or another file in a folder screens that folder's PDFs. The deep AI check runs once per document type (the ATS and styled PDFs have the same text): about 30 s for a letter and 50 s for a CV with `qwen3.5:4b` |
| **New companies** | companies and startups newly hiring, and their job boards |
| **Settings** | Claude models, deep-check model, profile, API keys, daily sweep, SEC email, health checks |

The **daily sweep** runs every enabled source in one go: **Run sweep now** at the bottom
of the sidebar, or schedule it under Settings → **Daily sweep…**.

**Generating a CV and cover letter**
1. Double-click a job under **Jobs** (or select it and press **Tailor CV**). Applications
   opens with the job description filled in; you can also paste one.
2. **Options ▸** holds *Region* (photo / date of birth / nationality conventions),
   *CV style* (`ats`, `styled` or `both`), *Cover letter*, *Compile PDF*, the recruiter's
   name and extra context for the letter. Anything true that Claude should know (for example
   when you can start) goes in that last box.
3. The models are under **Settings** (*Claude writer*, *Claude reviewer*).
4. Press **Generate**. It takes about a minute; the activity log shows the review points and
   the **⚠ Check** lines.
5. The line under the buttons shows the fit and any warnings; **More ▾ → Open outputs
   folder** opens the files. Read `report.md` and the letter before sending anything.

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
Claude keeps only real matches (ESCO matched "SLAM" to "Islam") and adds up to
three common job-ad terms of its own, e.g. KiCAD → "PCB design", "schematic capture";
SPI → "Serial Peripheral Interface". Select suggestions and add them to a search list
(research keywords, Workday, Arbeitsagentur, Adzuna or US & Asia), then **Save**. They only
widen the searches: the fit score, CV and letters never use them. The check runs at start,
when you pick a profile and every two minutes while the app is open; only new skills are
looked up (several per request; about two minutes for a whole profile). Results are kept in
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
- *Ollama*: only for the deep check: the program is installed, the local server answers and
  its model is downloaded.
- *Hardware*: 64-bit Python, AVX2, RAM, GPU memory compared with the local model, free disk
  space, and `pdflatex` for *Compile PDF*.
- *Pipeline*: Claude Code is found and signed in, and writes a CV and cover letter for a
  built-in sample job (a fictional ROS2 working-student ad). Takes a minute or two and uses
  your Claude plan.

The checks store nothing: no jobs are saved, and the sample run writes to a temporary
folder that is deleted afterwards.

---

## Command line

```bash
# CV + letter for one job, headless (the same as the Generate button)
JobsearchAssistant.exe --ats job.txt --region DE
JobsearchAssistant.exe --ats job.txt --writer sonnet --reviewer haiku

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

1. **CV** (writer): one request whose instructions are the `resume-guide` skill. Edit
   `SKILL.md` to change how CVs are written (rebuild the .exe afterwards).
2. **Letter** (writer): from `profile.json` and the ad, the cover letter and recruiter message,
   the ad's requirements against your profile, and what you must check.
3. **Review** (reviewer, with no memory of the writing): as the hiring manager it lists
   unsupported claims and at most five improvements to the letter; the writer revises, and an
   editor removes AI wording.
4. **Render** (code): titles, employers and dates come from the profile, projects must exist in
   it, then LaTeX to PDF.
5. **Check** (code): numbers and listed skills that are not in the profile, page counts, and
   name and email readable in the PDF. A letter that runs to a second page is shortened.

The code checks numbers, skills and layout; it cannot tell whether a sentence says exactly
what you did. The review catches much of that, you catch the rest.

The letter is in English unless the ad is German **and** your profile's German is B2 or higher.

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
| `report.md` | keyword fit, the requirements table, hard requirements you miss, failed checks, the recruiter message, Claude's review and what to check before sending |
| `tailored_experience.json` | the experience section as written, and keywords |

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
| `JOBSEARCH_CLAUDE` | path to the `claude` program, if it is not found on its own |
| `ATS_MODELS` | the deep check's local model, default `qwen3.5:4b` |
| `ATS_BASE_URL` | Ollama's address, default `http://localhost:11434` |
| `JOBSEARCH_DATA_DIR` | override the data folder |
| `JOBS_DB` | override the job database path |
| `USAJOBS_API_KEY`, `USAJOBS_EMAIL`, `ADZUNA_APP_ID`, `ADZUNA_APP_KEY` | US / Asia sources |

---

## Project structure

| File | Role |
|---|---|
| `job_gui.py` | desktop app (Tkinter); `--ats` and `--sweep` headless modes |
| `ats_claude.py` | the writer, reviewer and small lookups, through Claude Code |
| `apply_render.py` | one draft to CV and letter files, with the checks; used by the app and `/apply` |
| `ai_clean.py` | removes invisible characters, punctuation dashes and formulaic sentences from each letter |
| `autopilot.py` | the Autopilot page: graduate search, job choice, applications, summary file |
| `ats_pipeline.py` | CV assembly, `report.md`, LaTeX compiling, finding Ollama |
| `ats_checks.py` | keyword fit, language and ad parsing, style signals, and Screen documents (text extraction, ATS checks, AI-likeness) |
| `ats_latex.py` | LaTeX templates for CVs and letters, and per-market conventions (photo, date of birth, nationality) |
| `fit_score.py` | 0–100 fit score, profile lookup, and suggested search keywords for your skills (ESCO + Claude) |
| `daily_sweep.py` | once-a-day sweep and Windows task |
| `skill_bank.py` | skill word bank from the requirement sections of the saved ads, and your profile's words with their synonyms (Profile page) |
| `system_checks.py` | the health checks (Settings): APIs, Ollama, hardware and Claude Code |
| `linkedin_jobs.py` | job model, SQLite store, shared HTTP helpers, LinkedIn APIs |
| `job_sources.py` | EURES and student-job classification, PhD positions (EURES doctoral filter), employer ATS boards, US / Asia-Pacific sources, optional LinkedIn/Indeed engine (`python job_sources.py install-jobspy` installs it) |
| `employer_feeds.py` | Arbeitsagentur, Personio, Workday, research institutes; newly hiring companies; open-ended discovery (Common Crawl job boards, career-page detector, Wikidata, YC, HN) |
| `.claude/commands/apply.md` | the `/apply` command |
| `build.bat`, `jobsearch.spec` | Windows build |

---

## Troubleshooting

| Problem | Fix |
|---|---|
| "Claude Code is not set up on this PC" | install it (see [Claude Code](#claude-code)), then restart the app |
| "Claude Code is not signed in" | run `claude` in PowerShell and type `/login` |
| A Claude error about usage or rate limits | wait for your plan's limit to reset, or set the writer to `sonnet` |
| Screen documents' deep check cannot reach Ollama | start the Ollama app, then `ollama pull qwen3.5:4b` |
| No PDFs | install MiKTeX/TeX Live and tick *Compile PDF*; missing packages install on first use |
| "JobsearchAssistant.exe is running" during build | close the app first |
| The app closed by itself | read `crash.log` in the data folder: a traceback means an error (report it); "started" with no "closed normally" means the process was ended from outside |
| "database disk image is malformed" | close the app and restore `robotics_jobs.db` from a backup copy. Run only one copy of the app at a time: two copies writing the same database can damage it |

---

## Privacy

Job searches call public job APIs. **Generating a CV or letter sends your whole
`profile.json` and the job ad to Anthropic** through Claude Code, as does `/apply`. The
keyword lookups send your skill and profile words to Anthropic, and skill names (e.g.
"ROS2") to the public ESCO API. Screen documents, including its deep check, stays on your
machine.

**Before pushing this project to GitHub**, keep your personal data out of the repository.
The included `.gitignore` already excludes `profile.json` and its backups, generated
PDFs and outputs, the local databases and caches, and the build folders. Share a
placeholder profile such as the example above instead of your real one.

---

## Recent changes

**December 2026**
- **Claude Code replaces the local models** for applications (write, review, revise), the
  keyword and synonym lookups and the *Pipeline* health checks. The local writing pipeline,
  its plan-review window and the embedding model are gone.
- **`/apply` in Claude Code** for one application outside the app. Workflow adapted from
  ai-job-search (MIT, (c) 2026 Mads Lorentzen and contributors).
- **CV ordered for the job**: skills the ad names, and the closest bullets, projects and
  courses, come first.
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
