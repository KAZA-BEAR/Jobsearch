"""One button: search for graduate jobs, pick the best ones, write the applications.

Nothing is sent anywhere. The CVs and letters wait in ats_outputs for you to read
and send; a summary file lists them and why other ads were left out.
"""

from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path

import ats_claude
import ats_pipeline as pipe
import daily_sweep
from linkedin_jobs import load_settings, outputs_dir, update_settings

DEFAULTS = {"available_from": "April 2027", "count": 3, "min_fit": 50,
            "skip_german": True, "search": True, "on_start": False, "last_run": "", "done": {}}

SEARCH_TERMS = ("Junior Robotik", "Junior Mechatronik", "Absolvent Robotik",
                "Absolvent Mechatronik", "Berufseinsteiger Robotik",
                "Berufseinsteiger Automatisierungstechnik", "Trainee Robotik", "Junior ROS",
                "Junior Computer Vision", "Junior Embedded Software", "Junior Regelungstechnik",
                "Robotics Engineer")

_STUDENT = re.compile(r"werkstudent|working student|praktik|\bintern\b|internship|thesis|arbeit\b"
                      r"|studienarbeit|student|hiwi|ausbildung|duales|\bphd\b|doktorand",
                      re.I)
_SENIOR = re.compile(r"senior|\blead\b|principal|head of|leiter|manager|teamlead|\bstaff\b", re.I)
_GERMANY = re.compile(r"\bDE\b|\bDE\d\w\w\b|(?i:germany|deutschland)")
_LEVEL = (r"(?:sehr gute|gute|fließende\w*|verhandlungssichere\w*|ausgezeichnete|exzellente"
          r"|fluent|excellent|very good|good|business.fluent|native)")
_GERMAN_DEMAND = re.compile(
    rf"{_LEVEL}[^.\n;]{{0,40}}?\b(?:deutsch\w*|german\b)(?![^.\n;]{{0,40}}\b(?:oder|or|plus|advantage|beneficial|vorteil)\b)"
    r"|\b(?:deutsch\w*|german\b)[^.\n;]{0,30}?\b(?:B2|C1|C2|fließend|verhandlungssicher|fluent)\b"
    r"|\b(?:B2|C1|C2)\b[^.\n;]{0,20}?\b(?:deutsch|german)", re.I)
_YEARS = re.compile(r"(?:mindestens|min\.|at least|minimum(?: of)?)\s*(\d+)\s*(?:\+\s*)?"
                    r"(?:jahr|year)|\b(\d+)\s*\+\s*(?:years|jahre)", re.I)


def settings() -> dict:
    return {**DEFAULTS, **(load_settings().get("autopilot") or {})}


def save_settings(**values) -> None:
    update_settings(autopilot={**settings(), **values})


def is_student_title(title: str) -> bool:
    return bool(_STUDENT.search(title or ""))


def availability_note(job_text: str, available_from: str) -> str:
    """The start date as a note for the writer; nothing for student positions."""
    head = job_text.strip().splitlines()[0] if job_text.strip() else ""
    if not available_from.strip() or is_student_title(head):
        return ""
    return (f"I can start a full-time job from {available_from.strip()}, when my degree is "
            "finished. Say so in the letter.")


def why_not(job: dict, min_fit: int, skip_german: bool) -> str:
    """Why this ad gets no application; "" when it gets one."""
    title, text = job["title"] or "", job["description"] or ""
    if (job["fit_score"] or 0) < min_fit:
        return "fit below the minimum"
    if job["status"]:
        return "already tracked"
    if _STUDENT.search(title):
        return "student position"
    if _SENIOR.search(title):
        return "senior role"
    if not _GERMANY.search(job["location"] or ""):
        return "outside Germany"
    if len(text) < 300:
        return "no full description stored"
    years = [int(a or b) for a, b in _YEARS.findall(text)]
    if years and max(years) >= 3:
        return f"asks for {max(years)} years of experience"
    if skip_german and _GERMAN_DEMAND.search(text):
        return "asks for good German"
    return ""


def _key(job: dict) -> str:
    """The same vacancy from two job boards."""
    title = re.sub(r"\(.*?\)", " ", job["title"] or "")
    return re.sub(r"\W+", "", f"{title}{job['company'] or ''}").lower()


def pick(rows, count: int, min_fit: int, skip_german: bool, done) -> tuple[list, list]:
    """(jobs to write for, [(job, reason)] left out although the fit is high enough)."""
    chosen, left, seen = [], [], set()
    for job in sorted((dict(r) for r in rows), key=lambda j: -(j["fit_score"] or 0)):
        key = _key(job)
        if (job["fit_score"] or 0) < min_fit or key in seen:
            continue
        seen.add(key)
        reason = "written before" if key in done else why_not(job, min_fit, skip_german)
        if reason:
            left.append((job, reason))
        elif len(chosen) < count:
            chosen.append(job)
    return chosen, left


def search_config() -> dict:
    """The saved sweep settings with graduate search terms; nothing is saved."""
    cfg = json.loads(json.dumps(daily_sweep.load_config()))
    cfg["notify"] = False
    cfg["sources"]["eures"] = False         # its filter keeps student ads only
    cfg["ba"] = {"searches": [{"query": w, "where": "", "radius": 0} for w in SEARCH_TERMS],
                 "days": 30}
    cfg["workday"]["queries"] = ["junior engineer", "graduate robotics", "robotics engineer"]
    cfg["adzuna_eu"].update(countries=["de"], days=30, where="",
                            roles=["Junior", "Absolvent", "Berufseinsteiger"],
                            fields="Robotik Mechatronik Automatisierung ROS")
    return cfg


def job_text(job: dict) -> str:
    head = [f"{label} {job[key]}" for label, key in
            (("Position:", "title"), ("Company: ", "company"), ("Location:", "location"),
             ("Apply:   ", "url")) if job[key]]
    return "\n".join(head) + "\n\n" + job["description"].strip()


def run(store, profile_path, log=print, cancelled=None, on_job=None,
        writer: str = ats_claude.WRITER_MODEL, reviewer: str = ats_claude.REVIEWER_MODEL,
        out_root=None) -> Path:
    """Search, pick, write. Returns the summary file."""
    opts = settings()
    stopped = (lambda: cancelled.is_set()) if cancelled else (lambda: False)
    if not ats_claude.find_claude():
        raise pipe.PipelineError(ats_claude.INSTALL_HELP)
    out_root = Path(out_root or outputs_dir())
    out_root.mkdir(parents=True, exist_ok=True)

    if opts["search"]:
        log("[auto] Searching for graduate jobs…")
        daily_sweep.run_sweep(force=True, log=log, cancelled=cancelled, on_job=on_job,
                              store=store, config=search_config(), record=False)
    done = dict(opts["done"])
    chosen, left = pick(store.all(), int(opts["count"]), int(opts["min_fit"]),
                        bool(opts["skip_german"]), done)
    log(f"[auto] {len(chosen)} job(s) to write for")

    written, failed = [], []
    for n, job in enumerate(chosen, 1):
        if stopped():
            break
        log(f"[auto] {n}/{len(chosen)}: {job['title']} — {job['company']}")
        text = job_text(job)
        try:
            pkg, out = ats_claude.generate(
                text, "DE", profile_path, out_root, compile_pdf=True,
                notes=availability_note(text, opts["available_from"]), writer=writer,
                reviewer=reviewer, log=lambda m: log(f"[auto] {m}"), cancelled=stopped)
        except pipe.PipelineError as exc:
            log(f"[auto] FAILED: {exc}")
            failed.append((job, str(exc)))
            if "sign" in str(exc).lower() or "limit" in str(exc).lower():
                break                       # every further job would fail the same way
            continue
        written.append((job, out, pkg))
        done[_key(job)] = str(out)
        save_settings(done=done)
        store.set_status(job["job_id"], "saved")    # shown under Applications

    save_settings(last_run=datetime.now().date().isoformat())
    lines = [f"# Applications, {datetime.now():%Y-%m-%d %H:%M}", "",
             "Nothing has been sent. Read each one, then apply through its link.", ""]
    for job, out, pkg in written:
        lines += [f"## {job['title']} — {job['company']} (fit {job['fit_score']})",
                  f"- Ad: {job['url']}", f"- Files: {out}"]
        lines += [f"- Check before sending: {c}" for c in pkg.get("eligibility") or []]
        lines += [f"- Failed check: {p}" for p in pkg.get("issues") or []]
        lines.append("")
    if not written:
        lines += ["No new application was written.", ""]
    for job, error in failed:
        lines.append(f"- Failed: {job['title']} — {error}")
    if left:
        lines += ["", "## Left out", ""]
        lines += [f"- {j['title']} — {j['company']} (fit {j['fit_score']}): {r}. {j['url']}"
                  for j, r in left[:25]]
    report = out_root / f"autopilot_{datetime.now():%Y-%m-%d_%H%M}.md"
    report.write_text("\n".join(lines) + "\n", encoding="utf-8")
    log(f"[auto] {len(written)} application(s) written. Summary: {report}")
    return report
