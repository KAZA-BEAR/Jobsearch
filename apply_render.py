"""Turn a CV and letter drafted by the /apply command into PDFs with the app's layout.

    python apply_render.py job.txt draft.json [--profile profile.json] [--out ats_outputs]

job.txt is the advertisement (the app's "Position:/Company:/Location:" header if it
has one). draft.json:

    {"role": "", "company": "", "city": "", "recipient": "", "lang": "en",
     "cover_letter": "paragraph\\n\\nparagraph",
     "summary": "",
     "skills": {"Group": ["item"]},            optional, default: from profile.json
     "experience": [["bullet"], [], []],       optional, one list per job, profile order
     "projects": [{"name": "", "bullets": []}] optional, chosen and ordered by name
     "coursework": ["course"]                  optional, for the running degree
    }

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
    for job, bullets in zip(out.get("experience") or [], draft.get("experience") or []):
        if bullets:
            job["bullets"] = bullets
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
    return out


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


def check_pdfs(out: Path, profile: dict, style: str) -> list:
    problems = []
    who = profile.get("personal") or {}
    limits = {"cv": 2, "cover_letter": 1}
    for kind, limit in limits.items():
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
    pkg = {
        "meta": {"candidate": profile["personal"]["name"], **meta,
                 "recipient": draft.get("recipient") or checks.contact_person(job_text)
                 or "Hiring Manager",
                 "date": date.today().isoformat()},
        "resume": pipe.build_resume(tailored(profile, draft), {}),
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
    out = pipe.write_outputs(pkg, pipe.get_region(region), profile, Path(outputs_root),
                             style=style, compile_pdf=compile_pdf)
    problems = unbacked(profile, draft, job_text)
    if compile_pdf and pkg["cover_letter"]:
        for one in (("ats", "styled") if style == "both" else (style,)):
            problems += check_pdfs(out, profile, one)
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
