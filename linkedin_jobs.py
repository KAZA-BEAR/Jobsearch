#!/usr/bin/env python3
"""
linkedin_jobs.py — the shared job model, SQLite store and HTTP helpers that
every source module builds on, plus export and stats for the stored jobs.

LinkedIn and Indeed themselves are searched through JobSpy (job_sources.py);
the paid LinkedIn APIs this module used to wrap have been removed.

Usage:
    python linkedin_jobs.py export jobs.csv
    python linkedin_jobs.py stats

Requires: pip install requests
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import re
import sqlite3
import sys
import threading
import time
from dataclasses import dataclass, asdict, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterator

import requests

DB_PATH = os.environ.get("JOBS_DB", "jobs.db")


# --------------------------------------------------------------------------
# Model
# --------------------------------------------------------------------------

# Capitalised words; "der"/"of"/"&" may join them.
_NAME = r"[A-ZÄÖÜ][\w&.\-]*(?: (?:(?:& |of |for )?[A-ZÄÖÜ][\w&.\-]*)){0,4}"
_EMPLOYER_SAYS = (
    # "Muster Robotics GmbH"
    re.compile(rf"\b({_NAME} (?:GmbH(?: & Co\. KG)?|AG|SE|KG|UG|e\. ?V\.|Ltd|Inc|B\.V\.))(?!\w)"),
    # "Aeon Robotics entwickelt Roboterhände", "Acme Robots is a ..."
    re.compile(rf"(?:^|[.!?]\s+)({_NAME}) (?:entwickelt|baut|fertigt|produziert|develops|builds|"
               r"designs|manufactures|ist ein|ist eine|is an?)\b", re.M),
    # "Bei Eisbach Systems bauen wir", "At Acme Robots, we build"
    re.compile(rf"\b(?:[Bb]ei(?: der)?|At) ({_NAME}),? (?:\w+ wir|\w+st [Dd]u|we|you)\b"),
    # "Institut für Smarte Entwicklung ... der TU Hamburg"
    re.compile(r"\b(?:Institut|Lehrstuhl|Fachgebiet)\b[^.\n]{0,90}?\b(?:der|an der) "
               r"((?:TU|TH|FH|HS|RWTH|Universität|Hochschule|Technischen? Universität|"
               r"Technischen? Hochschule) [A-ZÄÖÜ][\w\-]+)"),
)
# A name made only of these is a topic, not an employer ("Robotik ist ein ...").
_TOPIC_WORDS = set("ki ai robotik robotics automatisierung automation software it engineering "
                   "systems systeme technik technology digitalisierung maschinenbau das die der "
                   "dies diese dieser unser unsere wir du the this our we it deine your".split())


def employer_from_text(description: str) -> str:
    """The employer as the opening of an ad names it, or "" when unsure. Indeed sends
    no employer for some ads (3 of 11 on 2026-12-16), though the text names it."""
    opening = re.sub(r"[*_#\\]+", "", description or "")[:700]
    for pattern in _EMPLOYER_SAYS:
        for m in pattern.finditer(opening):
            name = m.group(1).strip(" .,-")
            words = [w.lower() for w in re.findall(r"\w+", name)]
            # one plain word before "ist ein" is as often a noun ("Teamarbeit ist ein")
            if len(words) >= 2 and words[0] not in _TOPIC_WORDS - {"ki", "ai"} \
                    and not set(words) <= _TOPIC_WORDS \
                    and not re.match(r"(?:[DdMmSs]ein|[Uu]nser|[Ii]hr)|\w*[a-zäöü](?:e|er|en|es)\b", name):
                return name
    return ""


@dataclass
class Job:
    job_id: str
    title: str
    company: str
    location: str = ""
    url: str = ""
    posted_at: str = ""
    employment_type: str = ""
    remote: bool = False
    salary_min: float | None = None
    salary_max: float | None = None
    salary_currency: str = ""
    description: str = ""
    source: str = ""
    fetched_at: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat(timespec="seconds")
    )
    fit_score: int | None = None
    # Set once on first insert and never overwritten by later sweeps, so
    # "new since X" and the 24h filter survive re-fetching the same posting.
    first_seen: str = ""
    # Application tracker. Owned by the user, never touched by a sweep.
    status: str = ""          # "" | saved | applied | interview | offer | rejected | withdrawn
    notes: str = ""
    applied_at: str = ""
    follow_up: str = ""

    @staticmethod
    def make_id(company: str, title: str, location: str) -> str:
        raw = f"{company}|{title}|{location}".lower().strip()
        return hashlib.sha1(raw.encode()).hexdigest()[:16]

    @classmethod
    def from_row(cls, r: sqlite3.Row) -> "Job":
        keys = r.keys()
        kw = {k: r[k] for k in cls.__dataclass_fields__ if k in keys}
        for k, v in list(kw.items()):
            if v is None and k not in ("salary_min", "salary_max", "fit_score"):
                kw[k] = ""
        kw["remote"] = bool(kw.get("remote"))
        if not kw.get("company") and str(kw.get("source", "")).startswith("jobspy"):
            kw["company"] = employer_from_text(kw.get("description", ""))
        return cls(**kw)


# --------------------------------------------------------------------------
# Storage
# --------------------------------------------------------------------------

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    job_id           TEXT PRIMARY KEY,
    title            TEXT NOT NULL,
    company          TEXT NOT NULL,
    location         TEXT,
    url              TEXT,
    posted_at        TEXT,
    employment_type  TEXT,
    remote           INTEGER,
    salary_min       REAL,
    salary_max       REAL,
    salary_currency  TEXT,
    description      TEXT,
    source           TEXT,
    fetched_at       TEXT
);
CREATE INDEX IF NOT EXISTS idx_company ON jobs(company);
CREATE INDEX IF NOT EXISTS idx_posted  ON jobs(posted_at);
"""

# Columns added after the first release. Added with ALTER TABLE so existing
# databases upgrade in place instead of needing to be deleted.
MIGRATIONS = (
    ("fit_score", "INTEGER"),
    ("first_seen", "TEXT"),
    ("status", "TEXT DEFAULT ''"),
    ("notes", "TEXT DEFAULT ''"),
    ("applied_at", "TEXT DEFAULT ''"),
    ("follow_up", "TEXT DEFAULT ''"),
)

# Fields a sweep may overwrite on a posting it has already stored. Anything not
# listed here (first_seen and the tracker fields) is preserved.
SCRAPED_FIELDS = (
    "title", "company", "location", "url", "posted_at", "employment_type",
    "remote", "salary_min", "salary_max", "salary_currency", "description",
    "source", "fetched_at", "fit_score",
)

STATUSES = ("saved", "applied", "interview", "offer", "rejected", "withdrawn")


# A posting that names an application deadline is kept past the weekly clean-up. A
# deadline word counts only with a date right beside it: "Bewerbungsfrist:" with no date
# (a Fraunhofer template), "befristet bis zum 30.06.2027" (contract end) and "vom 1.
# August bis zum 30. September" (a period) are no deadlines (real ads, 2026-11-29).
_DEADLINE_WORD = re.compile(
    r"\b(?:application\s+)?deadline\b|\bapply\s+(?:by|before|until|no\s+later\s+than)\b|"
    r"\bclosing\s+date\b|\bapplications?\s+(?:close|closes|are\s+accepted\s+until|until)\b|"
    r"\bbewerbungs(?:frist|schluss|ende)\b|\bausschreibungsfrist\b|\beinsendeschluss\b|"
    r"\bbewerb\w*[^.\n]{0,60}?\bbis\b|\bbis\b[^.\n]{0,40}?\beingereicht\b", re.I)
_MONTH = r"(?:jan|feb|m(?:a|ä)r|apr|ma[iy]|jun|jul|aug|sep|o[ck]t|nov|de[cz])\w*"
_DATE = re.compile(rf"\b\d{{1,2}}\s*[./]\s*\d{{1,2}}\b|\b\d{{1,2}}\.?\s*{_MONTH}|\b{_MONTH}\s+\d{{1,2}}\b|"
                   r"\b20\d\d-\d\d-\d\d\b", re.I)


def names_deadline(text: str) -> bool:
    """The posting names an application deadline with a date (English or German)."""
    for m in _DEADLINE_WORD.finditer(text or ""):
        if _DATE.search(text[m.start():m.end() + 60]):
            return True
    return False


# How much of an ad's text is stored. It was 4000 until 2026-12-08, which cut off 210 of
# 440 stored ads, most often in or before the requirement section the fit score and the
# Skills page read. A description of exactly OLD_DESC_LIMIT characters is such a cut.
DESC_LIMIT = 20_000
OLD_DESC_LIMIT = 4000


_JD_HEADER = re.compile(r"\A(?:(?:Position|Company|Location|Type|Apply):[^\n]*\n)+\s*")


def is_cut_description(text: str | None) -> bool:
    """Stored before the limit was raised and cut off at 4000 characters. Also true for
    the CV tailor's text, which puts a Position/Company/... header above the stored
    description and strips its outer whitespace."""
    text = text or ""
    if len(text) == OLD_DESC_LIMIT:
        return True
    m = _JD_HEADER.match(text)
    return bool(m) and OLD_DESC_LIMIT - 10 <= len(text[m.end():]) <= OLD_DESC_LIMIT


def cached_description(store: "Store", job_id: str) -> str | None:
    """The stored description, so a provider can skip fetching the ad page again; None
    when there is none worth keeping or it was cut off by the old limit."""
    r = store.get(job_id)
    d = r["description"] if r is not None else ""
    return d if len(d or "") > 200 and not is_cut_description(d) else None


# A posting dated more than MAX_POST_AGE_DAYS ago is not entered, unless it was
# reposted or is a Masters / postgraduate / PhD / trainee position (those stay open
# for months). The exemption reads the title and employment type only: almost every
# engineering ad asks for "a Master's degree" in its description.
MAX_POST_AGE_DAYS = 14
_LONG_OPEN_ROLE = re.compile(
    r"(?<!scrum )(?<!web)\bmaster(?:s|'s|’s|arbeit|and(?:in)?|student\w*)?\b(?![ -]data)|"
    r"\bpost-?\s?grad\w*|\bph\.?\s?d\b|\bdoctora[lt]\w*|\bdoktorand\w*|\bpromotionsstelle\b|"
    r"\btrainee\w*", re.I)
_REPOSTED = re.compile(
    r"\bre-?posted\b|\bre-?advertis\w*|\bre-?listed\b|\bneuausschreibung\b|"
    r"\bwiederausschreibung\b|\b(?:erneut|wieder)\s+ausgeschrieben\b", re.I)


def too_old_to_enter(job: "Job") -> bool:
    """The posting is dated more than MAX_POST_AGE_DAYS ago and is neither a repost
    nor a Masters / postgraduate / PhD / trainee role. An undated posting is kept,
    since its age can't be judged."""
    dt = parse_posted(job.posted_at)
    if dt is None:
        return False
    if len(str(job.posted_at).strip()) == 10:      # date only: count it as end of day
        dt += timedelta(hours=23, minutes=59)
    if datetime.now(timezone.utc) - dt <= timedelta(days=MAX_POST_AGE_DAYS):
        return False
    if _LONG_OPEN_ROLE.search(f"{job.title or ''}\n{job.employment_type or ''}"):
        return False
    if _REPOSTED.search(f"{job.title or ''}\n{job.description or ''}"):
        return False
    return True


class Store:
    """SQLite-backed job store.

    The GUI creates this on the main thread but searches run on worker
    threads, so the connection is opened with check_same_thread=False and
    every statement is serialised through a lock.

    If `scorer` is set (a callable Job -> int), every upserted job gets a
    fit_score, so all providers are ranked without each one knowing about it.
    """

    def __init__(self, path: str = DB_PATH, scorer=None):
        self.conn = sqlite3.connect(path, check_same_thread=False, timeout=30)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.lock = threading.Lock()
        self.scorer = scorer
        with self.lock:
            self.conn.executescript(SCHEMA)
            have = {r["name"] for r in self.conn.execute("PRAGMA table_info(jobs)")}
            for col, decl in MIGRATIONS:
                if col not in have:
                    self.conn.execute(f"ALTER TABLE jobs ADD COLUMN {col} {decl}")
            self.conn.execute(
                "UPDATE jobs SET first_seen = fetched_at WHERE first_seen IS NULL OR first_seen = ''")
            self.conn.execute("CREATE INDEX IF NOT EXISTS idx_status ON jobs(status)")
            self.conn.commit()

    def upsert(self, job: Job) -> bool:
        """Insert, or refresh the scraped fields of a known posting.

        Returns True if the row was new. first_seen and the tracker fields
        (status, notes, applied_at, follow_up) are never overwritten here.

        A new posting older than MAX_POST_AGE_DAYS is not entered (see
        too_old_to_enter) and returns False; one already stored is still refreshed.
        """
        if too_old_to_enter(job):
            with self.lock:
                known = self.conn.execute(
                    "SELECT 1 FROM jobs WHERE job_id = ?", (job.job_id,)).fetchone()
            if known is None:
                return False
        if self.scorer is not None:
            try:
                job.fit_score = self.scorer(job)
            except Exception as exc:  # a scoring bug must never lose a job
                print(f"  fit score failed for {job.job_id}: {exc}", file=sys.stderr)
        if not job.first_seen:
            job.first_seen = job.fetched_at
        d = asdict(job)
        d["remote"] = int(d["remote"])
        cols = ", ".join(d)
        placeholders = ", ".join(f":{k}" for k in d)
        # A search-listing refetch often carries only a snippet; keep the full
        # description (and the score computed from it) if we already have one.
        keep_longer = ("CASE WHEN length(coalesce(excluded.description, '')) >= "
                       "length(coalesce(jobs.description, '')) THEN excluded.{k} ELSE jobs.{k} END")
        updates = ", ".join(
            f"{k}={keep_longer.format(k=k)}" if k in ("description", "fit_score")
            else f"{k}=excluded.{k}" for k in SCRAPED_FIELDS)
        with self.lock:
            cur = self.conn.execute("SELECT 1 FROM jobs WHERE job_id = ?", (job.job_id,))
            is_new = cur.fetchone() is None
            self.conn.execute(
                f"INSERT INTO jobs ({cols}) VALUES ({placeholders}) "
                f"ON CONFLICT(job_id) DO UPDATE SET {updates}", d
            )
            self.conn.commit()
        return is_new

    def all(self) -> list[sqlite3.Row]:
        with self.lock:
            return self.conn.execute(
                "SELECT * FROM jobs ORDER BY posted_at DESC"
            ).fetchall()

    def get(self, job_id: str) -> sqlite3.Row | None:
        with self.lock:
            return self.conn.execute(
                "SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()

    # ---- application tracker ----

    def set_status(self, job_id: str, status: str) -> None:
        """Set a tracker status. Marking 'applied' stamps today's date and a
        7-day follow-up reminder unless those were already set."""
        today = datetime.now().date()
        with self.lock:
            self.conn.execute("UPDATE jobs SET status = ? WHERE job_id = ?", (status, job_id))
            if status == "applied":
                self.conn.execute(
                    "UPDATE jobs SET applied_at = ? WHERE job_id = ? "
                    "AND (applied_at IS NULL OR applied_at = '')",
                    (today.isoformat(), job_id))
                self.conn.execute(
                    "UPDATE jobs SET follow_up = ? WHERE job_id = ? "
                    "AND (follow_up IS NULL OR follow_up = '')",
                    ((today + timedelta(days=7)).isoformat(), job_id))
            elif status in ("offer", "rejected", "withdrawn"):
                self.conn.execute("UPDATE jobs SET follow_up = '' WHERE job_id = ?", (job_id,))
            self.conn.commit()

    def set_tracking(self, job_id: str, *, notes: str | None = None,
                     follow_up: str | None = None, applied_at: str | None = None) -> None:
        sets, args = [], []
        for col, val in (("notes", notes), ("follow_up", follow_up), ("applied_at", applied_at)):
            if val is not None:
                sets.append(f"{col} = ?")
                args.append(val)
        if not sets:
            return
        with self.lock:
            self.conn.execute(f"UPDATE jobs SET {', '.join(sets)} WHERE job_id = ?",
                              (*args, job_id))
            self.conn.commit()

    def tracked(self) -> list[sqlite3.Row]:
        with self.lock:
            return self.conn.execute(
                "SELECT * FROM jobs WHERE status IS NOT NULL AND status != '' "
                "ORDER BY CASE WHEN follow_up IS NULL OR follow_up = '' THEN 1 ELSE 0 END, "
                "follow_up, applied_at DESC"
            ).fetchall()

    def seen_since(self, iso_ts: str) -> list[sqlite3.Row]:
        with self.lock:
            return self.conn.execute(
                "SELECT * FROM jobs WHERE first_seen >= ? ORDER BY fit_score DESC",
                (iso_ts,)).fetchall()

    def clear(self) -> int:
        """Delete untracked jobs. Jobs with a tracker status are kept, so
        clearing search results never loses your application history."""
        with self.lock:
            n = self.conn.execute(
                "DELETE FROM jobs WHERE status IS NULL OR status = ''").rowcount
            self.conn.commit()
        return n

    def prune_stale(self, days: int = 7) -> int:
        """Delete untracked jobs first seen more than `days` ago whose posting names no
        application deadline. A posting with a deadline stays until you remove it, and a
        tracked job (applied, interview, ...) is never touched."""
        cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
        with self.lock:
            rows = self.conn.execute(
                "SELECT job_id, title, description FROM jobs WHERE (status IS NULL OR status = '') "
                "AND first_seen < ?", (cutoff,)).fetchall()
            stale = [r["job_id"] for r in rows
                     if not names_deadline(f"{r['title'] or ''}\n{r['description'] or ''}")]
            self.conn.executemany("DELETE FROM jobs WHERE job_id = ?", [(j,) for j in stale])
            self.conn.commit()
        return len(stale)

    def stats(self) -> dict:
        with self.lock:
            total = self.conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
            companies = self.conn.execute(
                "SELECT company, COUNT(*) c FROM jobs GROUP BY company ORDER BY c DESC LIMIT 10"
            ).fetchall()
            remote = self.conn.execute(
                "SELECT COUNT(*) FROM jobs WHERE remote = 1"
            ).fetchone()[0]
        return {
            "total": total,
            "remote": remote,
            "top_companies": [(r["company"], r["c"]) for r in companies],
        }


# --------------------------------------------------------------------------
# Dates + paths
# --------------------------------------------------------------------------

_RELATIVE_DAYS = re.compile(r"(\d+)\+?\s*(day|tag)", re.IGNORECASE)


def parse_posted(value) -> datetime | None:
    """Best-effort parse of the many posted-date formats providers return.

    Handles ISO timestamps, bare dates, epoch seconds/milliseconds (Lever),
    RFC 822 (RSS feeds) and Workday's relative "Posted 3 Days Ago".
    Returns an aware UTC datetime, or None if the value is unusable.
    """
    if value is None or value == "":
        return None
    now = datetime.now(timezone.utc)
    if isinstance(value, (int, float)) or (isinstance(value, str) and value.isdigit()):
        n = float(value)
        if n > 1e11:          # milliseconds
            n /= 1000
        try:
            return datetime.fromtimestamp(n, tz=timezone.utc)
        except (ValueError, OSError):
            return None
    s = str(value).strip()
    low = s.lower()
    if "today" in low or "heute" in low or "just posted" in low:
        return now
    if "yesterday" in low or "gestern" in low:
        return now - timedelta(days=1)
    m = _RELATIVE_DAYS.search(low)
    if m and ("ago" in low or "vor" in low or "posted" in low):
        return now - timedelta(days=int(m.group(1)))
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        pass
    try:
        from email.utils import parsedate_to_datetime
        dt = parsedate_to_datetime(s)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError, IndexError):
        return None


def age_hours(job: Job) -> float | None:
    """Hours since the job was posted, falling back to when we first saw it.

    A date-only posted_at ("2026-09-22") is treated as the end of that day,
    so a posting dated yesterday still counts as under 24h old.
    """
    dt = parse_posted(job.posted_at)
    if dt is not None and len(str(job.posted_at).strip()) == 10:
        dt = dt + timedelta(hours=23, minutes=59)
    if dt is None:
        dt = parse_posted(job.first_seen or job.fetched_at)
    if dt is None:
        return None
    return max((datetime.now(timezone.utc) - dt).total_seconds() / 3600, 0.0)


def data_dir() -> Path:
    """Writable location for the database, sweep config and logs.

    A frozen .exe may sit in Program Files, which is read-only for normal
    users, so store data under %APPDATA% (or the XDG equivalent) instead.
    JOBSEARCH_DATA_DIR overrides both (handy for testing on a scratch copy).
    """
    if os.environ.get("JOBSEARCH_DATA_DIR"):
        path = Path(os.environ["JOBSEARCH_DATA_DIR"])
    elif getattr(sys, "frozen", False):
        base = os.environ.get("APPDATA") or os.environ.get("XDG_DATA_HOME")
        if not base:
            base = str(Path.home() / ".local" / "share")
        path = Path(base) / "JobsearchAssistant"
    else:
        path = Path(__file__).resolve().parent
    path.mkdir(parents=True, exist_ok=True)
    return path


def outputs_dir() -> Path:
    """Where generated CVs and letters go: ats_outputs in the project folder, not in
    %APPDATA% with the database. The .exe is built into dist\\, so its project
    folder is the one above; an .exe copied elsewhere uses its own folder."""
    if getattr(sys, "frozen", False):
        exe_dir = Path(sys.executable).resolve().parent
        base = exe_dir.parent if exe_dir.name.lower() == "dist" else exe_dir
    else:
        base = Path(__file__).resolve().parent
    path = base / "ats_outputs"
    path.mkdir(parents=True, exist_ok=True)
    return path


# --------------------------------------------------------------------------
# Data files: settings.json and word_bank.json
#
# settings.json   remembered profile, API keys, SEC email, last clean-up, and the
#                 sections "sweep" (the daily sweep's searches) and "sweep_state"
#                 (when it last ran)
# word_bank.json  sections "related" (suggested search keywords per profile skill) and
#                 "profile_words" (your profile's words and their synonyms)
#
# Four files of their own until 2026-12-08 (below, LEGACY_FILES); each is moved into
# its section the first time it is read, then into one backup folder. The app and the
# scheduled sweep run as separate processes and both write settings.json, so a write
# re-reads the file under a lock file, changes only its own keys and replaces the file
# in one step.
# --------------------------------------------------------------------------

SETTINGS_FILE = "settings.json"
WORD_BANK_FILE = "word_bank.json"
LEGACY_FILES = {"sweep_config.json": (SETTINGS_FILE, "sweep"),
                "sweep_state.json": (SETTINGS_FILE, "sweep_state"),
                "related_skills.json": (WORD_BANK_FILE, "related"),
                "profile_words.json": (WORD_BANK_FILE, "profile_words")}
LEGACY_BACKUP_DIR = "old_data_files"
_DATA_LOCK = threading.RLock()            # threads of this process
_migrated: set[str] = set()


class _FileLock:
    """A lock file beside the data file, for the other process (app vs. scheduled
    sweep). Waits up to `timeout` s; a lock older than a minute is a crashed writer's."""

    def __init__(self, path: Path, timeout: float = 10.0):
        self.path, self.timeout, self.fd = path.with_name(path.name + ".lock"), timeout, None

    def __enter__(self):
        end = time.monotonic() + self.timeout
        while True:
            try:
                self.fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                return self
            except FileExistsError:
                try:
                    if time.time() - self.path.stat().st_mtime > 60:
                        self.path.unlink(missing_ok=True)
                        continue
                except OSError:
                    pass
                if time.monotonic() > end:
                    return self               # give up waiting rather than hang the app
                time.sleep(0.05)

    def __exit__(self, *exc):
        if self.fd is not None:
            os.close(self.fd)
            self.path.unlink(missing_ok=True)


def data_file(name: str) -> Path:
    return data_dir() / name


def _read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_json(path: Path, data: dict) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    for attempt in range(20):             # Windows: a reader may hold the file a moment
        try:
            tmp.replace(path)
            return
        except PermissionError:
            if attempt == 19:
                raise
            time.sleep(0.05)


def _migrate(name: str) -> None:
    """Move the legacy files that belong in `name` into their sections (once per run)."""
    if name in _migrated:
        return
    _migrated.add(name)
    base = data_dir()
    for old, (target, key) in LEGACY_FILES.items():
        src = base / old
        if target != name or not src.exists():
            continue
        value = _read_json(src)
        path = base / target
        with _DATA_LOCK, _FileLock(path):
            data = _read_json(path)
            if key not in data:           # a section already there is newer than the file
                data[key] = value
                _write_json(path, data)
            if _read_json(path).get(key) is None:
                continue                  # not written: keep the old file
        backup = base / LEGACY_BACKUP_DIR
        backup.mkdir(exist_ok=True)
        try:
            src.replace(backup / old)
        except OSError:
            pass


def read_data(name: str) -> dict:
    """The whole data file (settings.json or word_bank.json); {} when missing or unreadable."""
    _migrate(name)
    return _read_json(data_file(name))


def data_section(name: str, key: str) -> dict:
    value = read_data(name).get(key)
    return value if isinstance(value, dict) else {}


def update_data(name: str, change) -> dict:
    """Re-read the file, let `change(data)` edit it in place, write it back. Returns it."""
    _migrate(name)
    path = data_file(name)
    with _DATA_LOCK, _FileLock(path):
        data = _read_json(path)
        change(data)
        _write_json(path, data)
    return data


def save_data_section(name: str, key: str, value: dict) -> None:
    update_data(name, lambda d: d.__setitem__(key, value))


def settings_path() -> Path:
    """settings.json in the data folder: remembered profile, API keys, SEC email, sweep."""
    return data_file(SETTINGS_FILE)


def load_settings() -> dict:
    return read_data(SETTINGS_FILE)


def update_settings(**values) -> None:
    """Set top-level keys in settings.json, leaving every other key as it is."""
    update_data(SETTINGS_FILE, lambda d: d.update(values))


def weekly_prune(store: "Store", log=print, days: int = 7) -> int | None:
    """Once a week (at app start or in the daily sweep, whichever comes first): remove
    untracked jobs seen more than `days` ago that name no application deadline.
    Returns how many were removed, or None when the last clean-up is under a week old."""
    settings = load_settings()
    last = settings.get("last_prune", "")
    now = datetime.now(timezone.utc)
    try:
        if last and now - datetime.fromisoformat(last) < timedelta(days=7):
            return None
    except ValueError:
        pass
    n = store.prune_stale(days)
    update_settings(last_prune=now.isoformat(timespec="seconds"))
    log(f"[clean-up] Weekly check: removed {n} job(s) older than {days} days without an "
        "application deadline (tracked jobs and jobs with a deadline are kept).")
    return n


def apply_saved_api_keys() -> None:
    """Copy API keys saved in the app into the environment, where the providers
    read them. Called by the app and by the daily sweep, which the scheduled
    task runs without the app. A key saved in the app wins over an environment
    variable of the same name, being the more recent choice."""
    for name, value in (load_settings().get("api_keys") or {}).items():
        if value:
            os.environ[name] = value


# --------------------------------------------------------------------------
# Rate limiting + retries
# --------------------------------------------------------------------------

class RateLimiter:
    """Spaces calls at least `interval` apart, safely across threads.

    Each caller reserves the next free slot under the lock, then sleeps
    outside it, so concurrent workers queue up instead of all firing at once.
    """

    def __init__(self, calls_per_minute: int = 20):
        self.interval = 60.0 / max(calls_per_minute, 1)
        self._next = 0.0
        self._lock = threading.Lock()

    def wait(self) -> None:
        with self._lock:
            now = time.monotonic()
            slot = max(self._next, now)
            self._next = slot + self.interval
        if slot > now:
            time.sleep(slot - now)


def request_with_retry(
    session: requests.Session, method: str, url: str, *, tries: int = 4, **kwargs
) -> requests.Response:
    backoff = 1.5
    for attempt in range(1, tries + 1):
        try:
            resp = session.request(method, url, timeout=30, **kwargs)
        except requests.RequestException as exc:
            if attempt == tries:
                raise
            print(f"  network error ({exc}); retrying in {backoff:.0f}s", file=sys.stderr)
        else:
            if resp.status_code == 429:
                wait = float(resp.headers.get("Retry-After", backoff))
                print(f"  rate limited; sleeping {wait:.0f}s", file=sys.stderr)
                time.sleep(wait)
            elif 500 <= resp.status_code < 600:
                print(f"  server error {resp.status_code}; retrying", file=sys.stderr)
            else:
                resp.raise_for_status()
                return resp
        time.sleep(backoff)
        backoff *= 2
    raise RuntimeError(f"giving up on {url} after {tries} attempts")


# --------------------------------------------------------------------------
# Providers
# --------------------------------------------------------------------------

class Provider:
    name = "base"

    def search(self, query: str, location: str, pages: int, remote: bool) -> Iterator[Job]:
        raise NotImplementedError


# Source modules register their providers here (eures, phd, jobspy, …).
PROVIDERS: dict[str, type[Provider]] = {}


# --------------------------------------------------------------------------
# Commands
# --------------------------------------------------------------------------

def cmd_export(args) -> None:
    rows = Store(args.db).all()
    if not rows:
        print("nothing to export")
        return
    if args.path.endswith(".json"):
        with open(args.path, "w", encoding="utf-8") as fh:
            json.dump([dict(r) for r in rows], fh, indent=2, ensure_ascii=False)
    else:
        with open(args.path, "w", newline="", encoding="utf-8") as fh:
            writer = csv.DictWriter(fh, fieldnames=rows[0].keys())
            writer.writeheader()
            writer.writerows(dict(r) for r in rows)
    print(f"wrote {len(rows)} rows to {args.path}")


def cmd_stats(args) -> None:
    s = Store(args.db).stats()
    print(f"total jobs : {s['total']}")
    print(f"remote     : {s['remote']}")
    print("top companies:")
    for company, count in s["top_companies"]:
        print(f"  {count:>4}  {company}")


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--db", default=DB_PATH)
    sub = p.add_subparsers(dest="cmd", required=True)

    e = sub.add_parser("export", help="dump to .csv or .json")
    e.add_argument("path")
    e.set_defaults(func=cmd_export)

    t = sub.add_parser("stats", help="summarise stored jobs")
    t.set_defaults(func=cmd_stats)

    args = p.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
