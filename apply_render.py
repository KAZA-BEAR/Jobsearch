"""Turn a CV and letter drafted by the /apply command into PDFs with the app's layout.

    python apply_render.py job.txt draft.json [--profile profile.json] [--out ats_outputs]

job.txt is the advertisement (the app's "Position:/Company:/Location:" header if it
has one). draft.json:

    {"role": "", "company": "", "city": "", "recipient": "", "lang": "en",
     "cover_letter": "paragraph\\n\\nparagraph",
     "summary": "",
     "skills": {"Group": ["item"]},            optional, default: from profile.json
     "experience": [["bullet"], [], []],       optional, one list per job, profile order;
                                               an empty list leaves that unrelated job out
     "projects": [{"name": "", "bullets": []}] optional, chosen and ordered by name
     "coursework": ["course"]                  optional, for the running degree
    }

The CV is the master CV's layout, cut to one page when there is an advertisement.
After compiling it reads the PDFs back and reports what a sender would want to know.
Exit code 1 means a check failed.
"""

from __future__ import annotations

import argparse
import copy
import json
import re
import sys
from datetime import date
from pathlib import Path

import ats_checks as checks
import ats_pipeline as pipe

ROOT = Path(__file__).resolve().parent


def tailored(profile: dict, draft: dict) -> dict:
    """The profile with the draft's choice and order; titles, employers and dates
    always stay the profile's own."""
    out = copy.deepcopy(profile)
    if draft.get("summary"):
        out["profile_summary"] = draft["summary"]
    if draft.get("skills"):
        out["skills"] = draft["skills"]
    chosen = draft.get("experience") or []
    if any(chosen):
        jobs = out.get("experience") or []
        chosen = chosen + [None] * (len(jobs) - len(chosen))    # not mentioned: kept
        out["experience"] = [dict(job, bullets=bullets or job.get("bullets") or [])
                             for job, bullets in zip(jobs, chosen) if bullets != []]
    if draft.get("projects"):
        by_name = {p["name"]: p for p in out.get("projects") or []}
        unknown = [p["name"] for p in draft["projects"] if p["name"] not in by_name]
        if unknown:
            raise SystemExit(f"Not a project in profile.json: {', '.join(unknown)}")
        out["projects"] = [dict(by_name[p["name"]],
                                bullets=p.get("bullets") or by_name[p["name"]]["bullets"])
                           for p in draft["projects"]]
    for degree in out.get("education") or []:
        status = str(degree.get("status", "")).lower()
        if draft.get("coursework") and status == "in progress":
            degree["coursework"] = draft["coursework"]
        # concise: a finished or dropped degree needs no course or interest lists
        if status == "discontinued":
            degree["coursework"] = []
        if status in ("completed", "discontinued"):
            degree["research_interests"] = []
    return out


def shorter(profile: dict):
    """Ever shorter versions of a tailored CV, least useful content first. Bullets and
    projects arrive most relevant first, so the end of each list goes."""
    cv = copy.deepcopy(profile)

    def bullets(section, most, first=None):
        for n, entry in enumerate(cv.get(section) or []):
            entry["bullets"] = (entry.get("bullets") or [])[:first if first and not n else most]

    def projects(most):
        cv["projects"] = (cv.get("projects") or [])[:most]

    def degrees(key):
        for degree in cv.get("education") or []:
            degree[key] = []

    def dropped_degrees():
        cv["education"] = [d for d in cv.get("education") or []
                           if str(d.get("status", "")).lower() != "discontinued"]

    # work bullets go before whole projects; the most relevant project keeps two lines
    for cut in (lambda: degrees("research_interests"), lambda: degrees("coursework"),
                dropped_degrees, lambda: bullets("projects", 2),
                lambda: bullets("experience", 2), lambda: bullets("projects", 1, first=2),
                lambda: projects(3), lambda: bullets("projects", 1),
                lambda: bullets("experience", 1), lambda: projects(2), lambda: projects(1),
                lambda: projects(0)):
        cut()
        yield copy.deepcopy(cv)


def longer(fitted: dict, full: dict):
    """What `shorter` cut and could come back, most useful first. Each item is a
    function giving `cv` with one more line or project; cuts come in whole steps,
    so room is often left on the page."""
    def bullet(section, n, depth):
        def add(cv):
            cv = copy.deepcopy(cv)
            whole = full[section][n]
            for entry in cv.get(section) or []:
                same = all(entry.get(k) == whole.get(k) for k in ("name", "title", "employer"))
                have = len(entry.get("bullets") or [])
                if same and have == depth and len(whole.get("bullets") or []) > depth:
                    entry["bullets"] = whole["bullets"][:depth + 1]
                    return cv
            return None
        return add

    def project(n):
        def add(cv):
            names = [p["name"] for p in cv.get("projects") or []]
            whole = full["projects"][n]
            if whole["name"] in names:
                return None
            cv = copy.deepcopy(cv)
            entry = dict(whole, bullets=(whole.get("bullets") or [])[:1])
            keep = {p["name"]: p for p in (cv.get("projects") or []) + [entry]}
            cv["projects"] = [keep[p["name"]] for p in full["projects"] if p["name"] in keep]
            return cv
        return add

    jobs = range(len(fitted.get("experience") or []))
    projects = range(len(full.get("projects") or []))
    for depth in (1, 2):
        yield from (bullet("experience", n, depth) for n in jobs)
        if depth == 1:
            yield from (project(n) for n in projects)
        yield from (bullet("projects", n, depth) for n in projects)


def unbacked(profile: dict, draft: dict, job_text: str) -> list:
    """Numbers and listed skills in the draft that the profile does not hold. A
    number may also come from the ad (a reference number, a start date)."""
    have = json.dumps(profile, ensure_ascii=False)
    written = json.dumps({k: draft.get(k) for k in
                          ("cover_letter", "summary", "experience", "projects", "recruiter_message")},
                         ensure_ascii=False).replace("\\n", " ")
    number = r"(?<![A-Za-z0-9])\d+(?:[.,]\d+)?%?"
    known = set(re.findall(number, have + " " + job_text))
    problems = [f"number {n} is in neither profile.json nor the ad"
                for n in sorted(set(re.findall(number, written)) - known)]
    skills = {i.lower() for v in (profile.get("skills") or {}).values() for i in v}
    problems += [f"skill '{i}' is not in profile.json's skills"
                 for v in (draft.get("skills") or {}).values() for i in v
                 if i.lower() not in skills]
    return problems


def check_pdfs(out: Path, profile: dict, style: str, cv_pages: int = 2) -> list:
    problems = []
    who = profile.get("personal") or {}
    limits = {"cv": cv_pages, "cover_letter": 1}
    for kind, limit in limits.items():
        if kind == "cover_letter" and not (out / f"cover_letter_{style}.tex").exists():
            continue
        pdf = out / f"{kind}_{style}.pdf"
        if not pdf.exists():
            problems.append(f"{pdf.name} was not produced (see the .log file)")
            continue
        read = checks.extract(pdf)
        if read["pages"] > limit:
            problems.append(f"{pdf.name} has {read['pages']} pages (at most {limit})")
        flat = re.sub(r"\s+", "", read["text"]).lower()
        for label in ("name", "email"):
            value = re.sub(r"\s+", "", str(who.get(label, ""))).lower()
            if value and value not in flat:
                problems.append(f"{pdf.name}: your {label} cannot be read from the text layer")
        if "(cid:" in read["text"]:
            problems.append(f"{pdf.name}: some characters are unreadable to software")
    return problems


def build(job_text: str, draft: dict, profile: dict, outputs_root, region: str = "DE",
          style: str = "both", compile_pdf: bool = True) -> tuple[dict, Path, list]:
    """Write the CV and letter files for one draft. Returns (pkg, folder, problems)."""
    header = checks.parse_header(job_text)
    meta = {k: draft.get(k) or header.get(k, "") for k in ("role", "company", "city")}
    lang = draft.get("lang") or "en"
    cv = tailored(profile, draft)
    pkg = {
        "meta": {"candidate": profile["personal"]["name"], **meta,
                 "recipient": draft.get("recipient") or checks.contact_person(job_text)
                 or "Hiring Manager",
                 "date": date.today().isoformat()},
        "resume": pipe.build_resume(cv, {}),
        "keywords": checks.keyword_report(profile, job_text, meta["role"]),
        "requirements": [
            {"skill": r["skill"], "priority": r["priority"],
             "status": {"met": "have", "partly": "likely", "missing": "gap"}[r["status"]],
             "evidence": [r["evidence"]] if r.get("evidence") else []}
            for r in draft.get("requirements") or []],
        "experience_notes": [], "lang": lang, "issues": [],
        "cover_letter": draft.get("cover_letter", ""),
        "recruiter_message": draft.get("recruiter_message", ""),
    }
    cv_pages = 1 if job_text.strip() else 2         # the general (master) CV keeps both
    pkg["one_page"] = cv_pages == 1
    write = lambda: pipe.write_outputs(pkg, pipe.get_region(region), profile, Path(outputs_root),
                                       style=style, compile_pdf=compile_pdf)
    out = write()
    styles = ("ats", "styled") if style == "both" else (style,)
    if compile_pdf and cv_pages == 1:
        def too_long():
            return any((out / f"cv_{one}.pdf").exists()
                       and checks.extract(out / f"cv_{one}.pdf")["pages"] > 1 for one in styles)

        steps, fitted = shorter(cv), None
        pkg["fitting"] = True
        while too_long():
            fitted = next(steps, None)
            if fitted is None:
                break
            pkg["resume"] = pipe.build_resume(fitted, {})
            out = write()
        if fitted is not None and not too_long():
            for add in longer(fitted, cv):
                more = add(fitted)
                if more is None:
                    continue
                pkg["resume"] = pipe.build_resume(more, {})
                out = write()
                if not too_long():
                    fitted = more
            pkg["resume"] = pipe.build_resume(fitted, {})
            out = write()
    problems = unbacked(profile, draft, job_text)
    if compile_pdf:
        for one in styles:
            problems += check_pdfs(out, profile, one, cv_pages)
    return pkg, out, problems


def main(argv=None) -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("job")
    ap.add_argument("draft")
    ap.add_argument("--profile", default=ROOT / "profile.json")
    ap.add_argument("--out", default=ROOT / "ats_outputs")
    ap.add_argument("--region", default="DE")
    args = ap.parse_args(argv)

    job_text = Path(args.job).read_text(encoding="utf-8")
    draft = json.loads(Path(args.draft).read_text(encoding="utf-8"))
    _, out, problems = build(job_text, draft, pipe.load_profile(args.profile), args.out,
                             args.region, "both", True)
    print(f"Written to: {out}")
    for p in problems:
        print(f"CHECK: {p}")
    print("All checks passed." if not problems else f"{len(problems)} check(s) failed.")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
