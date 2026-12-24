#!/usr/bin/env python3
"""
daily_sweep.py — run your saved searches once a day and report what's new.

Applying in the first 24-48 hours after a posting goes live measurably raises
response rates, so the sweep is built around "what appeared since yesterday":

  * runs the sources and queries in settings.json, section "sweep" (created with
    sensible defaults on first run; edit it, or use the Daily sweep tab in the app)
  * limited to ONE run per calendar day. A second call the same day is a
    no-op unless --force is given, so the scheduled task, the app's
    run-on-start option and a manual click can never hammer the job sites
  * every job is fit-scored against profile.json; the summary lists new jobs
    at or above min_fit, and a Windows notification is shown when any are found

Run it:
    python daily_sweep.py                 # respects the once-per-day limit
    python daily_sweep.py --force         # run again today anyway
    python daily_sweep.py --install 09:00 # register a daily Windows task
    python daily_sweep.py --uninstall
    JobsearchAssistant.exe --sweep               # same thing from the built .exe
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

from linkedin_jobs import (SETTINGS_FILE, Job, Store, apply_saved_api_keys, cached_description,
                           data_dir, data_section, save_data_section, settings_path, weekly_prune)

# The searches and the last-run record are the "sweep" and "sweep_state" sections of
# settings.json (sweep_config.json and sweep_state.json until 2026-12-08).
CONFIG_PATH = settings_path()
LOG_PATH = data_dir() / "sweep.log"
DB_PATH = data_dir() / "robotics_jobs.db"
TASK_NAME = "Jobsearch Assistant Daily Sweep"

DEFAULT_CONFIG = {
    "min_fit": 50,
    "notify": True,
    "run_on_app_start": True,
    "sources": {
        "ba": True,
        "personio": True,
        "workday": True,
        "research": True,
        "boards": True,
        "eures": False,
        "adzuna_eu": False,     # needs the free Adzuna key
        # US / Asia-Pacific: off by default; USAJOBS and Adzuna need free keys
        "us_asia_boards": False,
        "usajobs": False,
        "adzuna": False,
        "mcf": False,
    },
    "ba": {
        # where "" = nationwide
        "searches": [
            {"query": "Werkstudent Robotik", "where": "Straubing", "radius": 150},
            {"query": "Werkstudent Mechatronik", "where": "Straubing", "radius": 150},
            {"query": "Praktikum Robotik", "where": "Straubing", "radius": 150},
            {"query": "Masterarbeit Robotik", "where": "", "radius": 0},
            {"query": "Werkstudent ROS", "where": "", "radius": 0},
            {"query": "Junior Robotik Ingenieur", "where": "München", "radius": 50},
        ],
        "days": 2,
    },
    "workday": {"queries": ["Werkstudent", "working student robotics", "Praktikum"],
                "country": "Germany"},
    "research": {"sources": ["fraunhofer", "dlr", "mpg", "thd"],
                 "keywords": ["robotik", "mechatronik", "autonom"]},
    "eures": {"countries": ["DE"], "field": "robotics"},
    # Adzuna in Europe, filtered by keep_adzuna_europe. Empty roles / fields =
    # each country's defaults in its own language (job_sources.ADZUNA_EU_DEFAULTS).
    "adzuna_eu": {"countries": ["de"], "roles": [], "fields": "",
                  "where": "", "radius": 100, "days": 3},
    # searches shared by USAJOBS, Adzuna and MyCareersFuture
    "us_asia": {"fields": ["robotics", "mechatronics"],
                "adzuna_countries": ["us", "sg"],
                "usajobs_location": "",
                "days": 3},
}


# --------------------------------------------------------------------------
# Config + once-per-day gate
# --------------------------------------------------------------------------

def load_config() -> dict:
    cfg = data_section(SETTINGS_FILE, "sweep")
    if not cfg:
        save_config(DEFAULT_CONFIG)
        return json.loads(json.dumps(DEFAULT_CONFIG))
    merged = json.loads(json.dumps(DEFAULT_CONFIG))
    for k, v in cfg.items():
        if isinstance(v, dict) and isinstance(merged.get(k), dict):
            merged[k].update(v)
        else:
            merged[k] = v
    return merged


def save_config(cfg: dict) -> None:
    save_data_section(SETTINGS_FILE, "sweep", cfg)


def load_state() -> dict:
    return data_section(SETTINGS_FILE, "sweep_state")


def _save_state(state: dict) -> None:
    save_data_section(SETTINGS_FILE, "sweep_state", state)


def ran_today(state: dict | None = None) -> bool:
    state = load_state() if state is None else state
    return state.get("last_run_date") == datetime.now().date().isoformat()


def _claim_run(force: bool) -> tuple[bool, str]:
    """Take the once-per-day slot. Returns (ok, reason_if_not)."""
    state = load_state()
    if state.get("running_since"):
        started = datetime.fromisoformat(state["running_since"])
        if datetime.now() - started < timedelta(hours=2):
            return False, f"a sweep is already running (started {started:%H:%M})"
    if ran_today(state) and not force:
        return False, f"already ran today at {state.get('last_run_at', '?')[11:16]}"
    state["running_since"] = datetime.now().isoformat(timespec="seconds")
    _save_state(state)
    return True, ""


# --------------------------------------------------------------------------
# The sweep
# --------------------------------------------------------------------------

def run_sweep(force: bool = False, log=print, cancelled: threading.Event | None = None,
              on_job=None, store: Store | None = None, config: dict | None = None,
              record: bool = True) -> dict | None:
    """Run every enabled source once. Returns a summary, or None if gated."""
    ok, why = _claim_run(force)
    if not ok:
        log(f"[sweep] skipped: {why}. Use force to run again.")
        return None

    cfg = config or load_config()
    apply_saved_api_keys()      # the scheduled task runs without the app
    if store is None:
        from fit_score import load_default_scorer
        scorer = load_default_scorer()
        store = Store(str(DB_PATH), scorer=scorer.score if scorer else None)
    weekly_prune(store, log)        # the scheduled task runs without the app
    started_utc = datetime.now(timezone.utc).isoformat(timespec="seconds")
    counts: dict[str, dict] = {}
    stop = cancelled or threading.Event()

    def cached(job_id: str) -> str | None:
        return cached_description(store, job_id)

    def keep(source: str, jobs: list[Job]) -> None:
        c = counts.setdefault(source, {"seen": 0, "new": 0, "errors": 0})
        for j in jobs:
            c["seen"] += 1
            if store.upsert(j):
                c["new"] += 1
                if on_job:
                    on_job(j)

    def fail(source: str, what: str, exc: Exception) -> None:
        counts.setdefault(source, {"seen": 0, "new": 0, "errors": 0})["errors"] += 1
        log(f"[sweep] {source} {what}: FAILED {exc}")

    src = cfg["sources"]
    try:
        if src.get("ba") and not stop.is_set():
            from employer_feeds import BAJobsucheProvider
            ba = BAJobsucheProvider()
            for s in cfg["ba"]["searches"]:
                if stop.is_set():
                    break
                try:
                    keep("ba", ba.search(s["query"], s.get("where", ""), s.get("radius", 50),
                                         days=cfg["ba"].get("days", 2), pages=2,
                                         on_log=log, cancelled=stop, cached=cached))
                except Exception as exc:
                    fail("ba", s["query"], exc)

        if src.get("personio") and not stop.is_set():
            from employer_feeds import COMPANIES, PersonioFeeds
            feeds = PersonioFeeds()
            for c in COMPANIES + tuple(_custom_personio(cfg)):
                if stop.is_set():
                    break
                try:
                    keep("personio", feeds.fetch(c) or [])
                except Exception as exc:
                    fail("personio", c.company, exc)
            log(f"[sweep] personio: {counts.get('personio', {}).get('seen', 0)} roles")

        if src.get("workday") and not stop.is_set():
            from employer_feeds import SITES, WorkdayBoards, parse_url
            wb = WorkdayBoards()
            sites = list(SITES) + [parse_url(u) for u in cfg["workday"].get("extra_sites", [])]
            for site in sites:
                for q in cfg["workday"]["queries"]:
                    if stop.is_set():
                        break
                    try:
                        keep("workday", wb.search(site, q, cfg["workday"].get("country", ""),
                                                  max_jobs=60, details=20, on_log=log,
                                                  cancelled=stop, cached=cached))
                    except Exception as exc:
                        fail("workday", f"{site.company} '{q}'", exc)

        if src.get("research") and not stop.is_set():
            from employer_feeds import ResearchFeeds
            rf = ResearchFeeds()
            for source in cfg["research"]["sources"]:
                # MPG and THD feeds aren't keyword-searchable server-side; fetch once.
                kws = cfg["research"]["keywords"] if source in ("fraunhofer", "dlr") else [
                    " ".join(cfg["research"]["keywords"])]
                for kw in kws:
                    if stop.is_set():
                        break
                    try:
                        keep("research", rf.search(source, kw, on_log=log))
                    except Exception as exc:
                        fail("research", f"{source} '{kw}'", exc)

        if src.get("boards") and not stop.is_set():
            from job_sources import BOARDS, ATSBoards, _grad_keep
            fetcher = ATSBoards()
            kept: list[Job] = []
            for b in BOARDS:
                if stop.is_set():
                    break
                try:
                    for job in fetcher.fetch(b):
                        ok_, is_grad = _grad_keep(job, False)
                        if ok_:
                            job.employment_type = "graduate" if is_grad else "entry-candidate"
                            kept.append(job)
                except Exception as exc:
                    fail("boards", b.company, exc)
            keep("boards", kept)
            log(f"[sweep] employer boards: {len(kept)} relevant roles")

        if src.get("eures") and not stop.is_set():
            from job_sources import EuresProvider, is_student_suitable, matches_field
            ep = EuresProvider()
            field = cfg["eures"]["field"]
            for code in cfg["eures"]["countries"]:
                try:
                    jobs = ep.search(field, "", 1, False, country=code, on_log=log)
                    # EURES matches ANY word of a multi-word field (2026-10-12)
                    keep("eures", [j for j in jobs if is_student_suitable(j)[0]
                                   and matches_field(j, field)])
                except Exception as exc:
                    fail("eures", code, exc)

        _sweep_adzuna_eu(cfg, stop, log, keep, fail)
        _sweep_us_asia(cfg, stop, log, keep, fail)
    finally:
        new_rows = store.seen_since(started_utc)
        min_fit = int(cfg.get("min_fit", 50))
        top = [dict(title=r["title"], company=r["company"], location=r["location"],
                    fit=r["fit_score"], url=r["url"])
               for r in new_rows if (r["fit_score"] or 0) >= min_fit][:25]
        state = load_state()
        state.pop("running_since", None)
        summary = {
            "started_utc": started_utc,
            "finished": datetime.now().isoformat(timespec="seconds"),
            "cancelled": stop.is_set(),
            "by_source": counts,
            "new_total": len(new_rows),
            "new_good_fit": len(top),
            "top": top,
        }
        if record:          # a one-off search leaves today's daily sweep due
            state.update(last_run_date=datetime.now().date().isoformat(),
                         last_run_at=summary["finished"], last_summary=summary)
        _save_state(state)

    log(f"[sweep] done: {summary['new_total']} new jobs, "
        f"{summary['new_good_fit']} with fit >= {min_fit}")
    for t in top[:10]:
        log(f"   [{t['fit']:>3}] {t['title']} — {t['company']}")
    if cfg.get("notify") and top:
        notify("New job matches",
               f"{len(top)} new jobs with fit ≥ {min_fit}. Top: {top[0]['title'][:60]}")
    return summary


def _sweep_adzuna_eu(cfg: dict, stop: threading.Event, log, keep, fail) -> None:
    if not cfg["sources"].get("adzuna_eu") or stop.is_set():
        return
    from job_sources import ADZUNA_EU_DEFAULTS, keep_adzuna_europe
    from job_sources import AdzunaProvider
    try:
        p = AdzunaProvider()
    except SystemExit:
        log("[sweep] adzuna_eu skipped: no API key. Add it under API keys in the app.")
        return
    ae = cfg["adzuna_eu"]
    for country in ae.get("countries") or ["de"]:
        roles, fields = ADZUNA_EU_DEFAULTS.get(country, (("",), ""))
        roles = ae.get("roles") or roles
        fields = ae.get("fields") or fields
        for role in roles:
            if stop.is_set():
                return
            try:
                jobs = p.search(role, country, 1, max_days_old=int(ae.get("days", 3)),
                                on_log=log, where=ae.get("where", ""),
                                distance_km=int(ae.get("radius", 0)), any_of=fields)
                keep("adzuna_eu", [j for j in jobs if keep_adzuna_europe(j, False)])
            except Exception as exc:
                fail("adzuna_eu", f"{country} '{role}'", exc)


def _sweep_us_asia(cfg: dict, stop: threading.Event, log, keep, fail) -> None:
    """The US / Asia-Pacific sources, filtered like job_sources._keep: robotics
    and mechatronics roles without senior titles."""
    src = cfg["sources"]
    ua = cfg["us_asia"]
    fields = ua.get("fields") or ["robotics"]
    if not any(src.get(k) for k in ("us_asia_boards", "usajobs", "adzuna", "mcf")):
        return
    from job_sources import (US_ASIA_BOARDS, AdzunaProvider, MyCareersFutureProvider,
                              USAJobsProvider, _keep)
    relevant = lambda jobs: [j for j in jobs if _keep(j, False)[0]]

    if src.get("us_asia_boards") and not stop.is_set():
        from job_sources import GRAD_MARKERS, ATSBoards
        fetcher = ATSBoards()
        kept: list[Job] = []
        for b in US_ASIA_BOARDS:
            if stop.is_set():
                break
            if b.ats == "none":         # no public board; the app searches these by name
                continue
            try:
                for job in relevant(fetcher.fetch(b)):
                    # labelled like the app's Graduate employer boards search
                    grad = GRAD_MARKERS.search(f"{job.title} {job.description[:800]}")
                    job.employment_type = "graduate" if grad else "entry-candidate"
                    kept.append(job)
            except Exception as exc:
                fail("us_asia_boards", b.company, exc)
        keep("us_asia_boards", kept)
        log(f"[sweep] US & Asia employer boards: {len(kept)} relevant roles")

    # The keyed providers raise SystemExit (not an Exception) when a key is missing.
    def provider(name: str, cls):
        try:
            return cls()
        except SystemExit:
            log(f"[sweep] {name} skipped: no API key. Add it under API keys in the app.")
            return None

    if src.get("usajobs") and not stop.is_set() and (p := provider("usajobs", USAJobsProvider)):
        for f in fields:
            if stop.is_set():
                break
            try:
                keep("usajobs", relevant(p.search(f, 1, ua.get("usajobs_location", ""),
                                                  on_log=log)))
            except Exception as exc:
                fail("usajobs", f, exc)

    if src.get("adzuna") and not stop.is_set() and (p := provider("adzuna", AdzunaProvider)):
        for country in ua.get("adzuna_countries") or ["us"]:
            for f in fields:
                if stop.is_set():
                    break
                try:
                    keep("adzuna", relevant(p.search(f, country, 1,
                                                     max_days_old=int(ua.get("days", 3)),
                                                     on_log=log)))
                except Exception as exc:
                    fail("adzuna", f"{country} '{f}'", exc)

    if src.get("mcf") and not stop.is_set():
        p = MyCareersFutureProvider()
        for f in fields:
            if stop.is_set():
                break
            try:
                keep("mcf", relevant(p.search(f, 1, on_log=log)))
            except Exception as exc:
                fail("mcf", f, exc)


def _custom_personio(cfg: dict):
    from employer_feeds import PersonioCompany
    for slug in cfg.get("personio", {}).get("extra_slugs", []) if isinstance(cfg.get("personio"), dict) else []:
        yield PersonioCompany(slug, slug)


# --------------------------------------------------------------------------
# Windows integration
# --------------------------------------------------------------------------

def notify(title: str, body: str) -> None:
    """Best-effort Windows toast via PowerShell; silently does nothing elsewhere."""
    if os.name != "nt":
        return
    esc = lambda s: s.replace("'", "''").replace("<", "").replace(">", "").replace("&", "and")
    ps = (
        "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType=WindowsRuntime] > $null;"
        "$t=[Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent("
        "[Windows.UI.Notifications.ToastTemplateType]::ToastText02);"
        f"$x=$t.GetElementsByTagName('text');$x[0].AppendChild($t.CreateTextNode('{esc(title)}'))>$null;"
        f"$x[1].AppendChild($t.CreateTextNode('{esc(body)}'))>$null;"
        "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier("
        "'{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\\WindowsPowerShell\\v1.0\\powershell.exe')"
        ".Show([Windows.UI.Notifications.ToastNotification]::new($t))"
    )
    try:
        subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                       timeout=20, capture_output=True,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.SubprocessError):
        pass


def _task_command() -> str:
    if getattr(sys, "frozen", False):
        return f'"{sys.executable}" --sweep'
    exe = Path(sys.executable)
    pyw = exe.with_name("pythonw.exe")
    return f'"{pyw if pyw.exists() else exe}" "{Path(__file__).resolve()}"'


def install_task(at: str = "09:00") -> str:
    """Register a per-user daily task. Returns schtasks output. No admin needed."""
    res = subprocess.run(
        ["schtasks", "/Create", "/F", "/SC", "DAILY", "/ST", at,
         "/TN", TASK_NAME, "/TR", _task_command()],
        capture_output=True, text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if res.returncode != 0:
        raise RuntimeError(res.stderr.strip() or res.stdout.strip())
    return res.stdout.strip()


def uninstall_task() -> str:
    res = subprocess.run(["schtasks", "/Delete", "/F", "/TN", TASK_NAME],
                         capture_output=True, text=True,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if res.returncode != 0:
        raise RuntimeError(res.stderr.strip() or res.stdout.strip())
    return res.stdout.strip()


def task_installed() -> str:
    """Next run time if the task exists, else ''."""
    if os.name != "nt":
        return ""
    res = subprocess.run(["schtasks", "/Query", "/TN", TASK_NAME, "/FO", "LIST"],
                         capture_output=True, text=True,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if res.returncode != 0:
        return ""
    for line in res.stdout.splitlines():
        if line.lower().startswith(("next run time", "nächste laufzeit")):
            return line.split(":", 1)[1].strip()
    return "installed"


# --------------------------------------------------------------------------
# CLI / headless entry point
# --------------------------------------------------------------------------

def headless(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--sweep", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--force", action="store_true", help="ignore the once-per-day limit")
    p.add_argument("--install", metavar="HH:MM", help="register a daily Windows task")
    p.add_argument("--uninstall", action="store_true")
    args = p.parse_args(argv)

    if args.install:
        print(install_task(args.install))
        return 0
    if args.uninstall:
        print(uninstall_task())
        return 0

    fh = open(LOG_PATH, "a", encoding="utf-8")

    def log(msg: str) -> None:
        line = f"{datetime.now():%Y-%m-%d %H:%M:%S}  {msg}"
        fh.write(line + "\n")
        fh.flush()
        if sys.stdout is not None:
            try:
                print(line)
            except (OSError, UnicodeEncodeError):
                pass

    # A windowed .exe has no stderr; providers print progress there.
    if sys.stderr is None:
        sys.stderr = fh
    try:
        run_sweep(force=args.force, log=log)
    finally:
        fh.close()
    return 0


if __name__ == "__main__":
    sys.exit(headless())
