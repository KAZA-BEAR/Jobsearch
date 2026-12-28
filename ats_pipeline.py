"""
ats_pipeline.py — build the CV and cover-letter files for one job, and the report.

The words come from Claude (ats_claude) or a /apply draft (apply_render). Here the
CV is assembled from profile.json, ordered for the job, rendered through ats_latex,
compiled, and described in report.md. Also the little that is left of the local
model: finding Ollama for Screen documents' deep check and the health checks.
"""


import json
import os
import re
import shutil
import subprocess
import urllib.error
import urllib.request
from pathlib import Path

import ats_checks as checks
import ats_latex as latex
from ats_latex import get_region

DEFAULT_BASE_URL = os.environ.get("ATS_BASE_URL", "http://localhost:11434")
ROOT = Path(__file__).resolve().parent   # flat layout: all files in one folder


class PipelineError(RuntimeError):
    pass


# ----------------------------------------------------------------------- API


def _root(base_url: str) -> str:
    """Ollama's address without a trailing /v1 (its own API sits at the root)."""
    base = (base_url or DEFAULT_BASE_URL).rstrip("/")
    return base[:-3] if base.endswith("/v1") else base


def _get_json(url: str, timeout: int = 15) -> dict:
    with urllib.request.urlopen(url, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def list_local_models(base_url: str = None, timeout: int = 15):
    """Chat models Ollama has downloaded (embedding models, which cannot write text,
    are left out)."""
    try:
        ids = list(_downloaded_models(base_url, timeout, strict=True))
    except Exception as e:  # noqa: BLE001
        raise PipelineError(f"Could not reach the model server at {base_url or DEFAULT_BASE_URL}: {e}\n"
                            "Start Ollama (the Ollama app, or `ollama serve` in a terminal).")
    return [i for i in ids if "embed" not in i.lower()]


# The judge: requirements, gap check, CV bullet edits and every fact-check. Override
# with ATS_MODELS. (Until 2026-10-03 the default was the pair Qwen3-4B + Llama 3.2
# 3B, both also drafting letters; until 2026-11-05 Qwen3-4B-Instruct-2507, which gave
# garbled requirement names - "3D-LiDing localization", a lone "c".) Names are
# Ollama's: `ollama pull <name>`.
DEFAULT_LOCAL_MODELS = os.environ.get("ATS_MODELS", "qwen3.5:4b")


def _ollama_path() -> str:
    """Ollama's command-line program, or "" when it is not installed."""
    found = shutil.which("ollama")
    if found:
        return found
    local = Path(os.environ.get("LOCALAPPDATA", ""))
    for p in (local / "Programs" / "Ollama" / "ollama.exe", Path("/usr/local/bin/ollama"),
              Path("/usr/bin/ollama"), Path("/Applications/Ollama.app")):
        if p.exists():
            return str(p)
    return ""


def _downloaded_models(base_url: str, timeout: int = 15, strict: bool = False) -> dict:
    """{model name: size in bytes} of the models Ollama has downloaded; {} when
    the server does not answer (an exception instead with strict=True)."""
    try:
        data = _get_json(f"{_root(base_url)}/api/tags", timeout)
    except Exception:  # noqa: BLE001 - not running, or not Ollama
        if strict:
            raise
        return {}
    return {m.get("name", ""): m.get("size", 0) for m in data.get("models", [])}


def _same_model(a: str, b: str) -> bool:
    """Ollama adds ":latest" to names given without a tag."""
    tag = lambda n: n if ":" in n.rsplit("/", 1)[-1] else n + ":latest"
    return tag(a) == tag(b)


# -------------------------------------------------------------- CV assembly
# Everything except the experience bullets comes straight from profile.json,
# in the "@ header | fields" + "- bullet" format ats_latex renders.

def _entry(head: list, bullets: list) -> str:
    return "\n".join(["@ " + " | ".join(str(h or "") for h in head)]
                     + [f"- {b}" for b in bullets if b])


# "Currently looking for internship or ... full-time role." is for a profile page, not a
# CV sent to one job (it went under a master thesis application, 2026-12-23).
_JOB_SEEKING = re.compile(r"\b(?:looking|searching|seeking)\s+(?:for\b|an?\b|opportunit)", re.I)


def _in_ad(term: str, job_text: str) -> bool:
    """A skill the ad names: "ROS2", "C++" and "Nav2", as whole words."""
    return bool(re.search(rf"(?<![\w+]){re.escape(term)}(?![\w+])", job_text, re.I))


def _cv_order(role: str, requirements: list):
    """Sort key for CV lines: how many requirements the line was found to prove, then
    how many words it shares with the job title and requirement names. Ties keep the
    profile's order. Ranked by every word of the ad, as the letter's facts are,
    teaching went above the 4-DOF manipulator and safety paperwork above flight
    testing (BMW embodied-AI internship, 2026-12-23)."""
    generic = _relevance_stems("intern internship thesis master student working system "
                               "support development design engineer team teams learning "
                               "research data application long term operating operation")
    wanted = _relevance_stems(" ".join(
        [role or ""] + [str(r.get("skill", "")) for r in requirements])) - generic
    proof = [_relevance_stems(e.partition(": ")[2]) for r in requirements
             if r.get("status") in ("have", "likely") for e in r.get("evidence") or []]

    def key(text: str) -> tuple:
        own = _relevance_stems(text)
        proves = sum(5 * len(own & p) >= 4 * len(own) for p in proof) if own else 0
        return (-proves, -len(own & wanted))
    return key


def _for_job(profile: dict, job_text: str, role: str, requirements: list) -> dict:
    """The profile in this job's order. Nothing is added or reworded: skills the ad
    names come first, bullets, projects and courses are sorted by how close they are
    to the job (ties keep the profile's order, and jobs stay newest first), and a
    "looking for a job" sentence leaves the summary. Every CV had the same order,
    whatever the ad asked for (Fraunhofer mapping thesis, 2026-12-23)."""
    if not job_text:
        return profile
    order = _cv_order(role, requirements)
    named = lambda item: _in_ad(item, job_text)
    groups = [(cat, sorted(items, key=lambda i: not named(i)))
              for cat, items in (profile.get("skills") or {}).items()]
    groups.sort(key=lambda g: -sum(map(named, g[1])))

    def best(lines):
        return sorted(lines or [], key=order)

    def project_order(p):
        lines = [p.get("name", "")] + list(p.get("bullets") or [])
        return min(map(order, lines))

    sentences = re.split(r"(?<=[.!?])\s+", profile.get("profile_summary", ""))
    return dict(
        profile,
        profile_summary=" ".join(s for s in sentences if not _JOB_SEEKING.search(s)),
        skills=dict(groups),
        # a project's bullets tell one story ("Created ...", then what came of it):
        # only the projects move
        projects=sorted(profile.get("projects") or [], key=project_order),
        education=[dict(ed, coursework=[] if ed.get("status") == "discontinued"
                        else best(ed.get("coursework")),
                        research_interests=[] if ed.get("status") == "completed"
                        else ed.get("research_interests"))
                   for ed in profile.get("education") or []])


def build_resume(profile: dict, experience_bullets: dict[int, list[str]], job_text: str = "",
                 role: str = "", requirements=()) -> dict:
    if job_text:
        order = _cv_order(role, list(requirements))
        experience_bullets = {
            i: sorted(experience_bullets.get(i) or e.get("bullets") or [], key=order)
            for i, e in enumerate(profile.get("experience") or [], 1)}
        profile = _for_job(profile, job_text, role, list(requirements))
    exp = []
    for i, e in enumerate(profile.get("experience") or [], 1):
        exp.append(_entry([e.get("title"), e.get("employer"), e.get("location"),
                           f"{e.get('start')} - {e.get('end')}"],
                          experience_bullets.get(i) or e.get("bullets") or []))
    # newest first, like the jobs and degrees ("2019, 2020" counts as 2020)
    newest = sorted(profile.get("projects") or [], reverse=True,
                    key=lambda p: max(re.findall(r"\d{4}", str(p.get("year", ""))), default=""))
    projects = [_entry([p.get("name"), p.get("context"), "", p.get("year")], p.get("bullets") or [])
                for p in newest]
    education = []
    for ed in profile.get("education") or []:
        bullets = []
        if ed.get("coursework"):
            bullets.append("Relevant coursework: " + ", ".join(ed["coursework"]))
        if ed.get("research_interests"):
            bullets.append("Research interests: " + ", ".join(ed["research_interests"]))
        if ed.get("thesis"):
            bullets.append("Thesis: " + ed["thesis"])
        education.append(_entry([ed.get("degree"), ed.get("institution"), ed.get("location"),
                                 f"{ed.get('start')} - {ed.get('end')}"], bullets))
    certs = [c if isinstance(c, str) else ", ".join(str(v) for v in c.values() if v)
             for c in profile.get("certifications") or []]
    return {
        "summary": profile.get("profile_summary", ""),
        "skills": "\n".join(f"{cat}: {', '.join(items)}"
                            for cat, items in (profile.get("skills") or {}).items()),
        "experience": "\n\n".join(exp),
        "projects": "\n\n".join(projects),
        "education": "\n\n".join(education),
        "certifications": "\n".join(certs),
        "languages": "",           # rendered from profile.json by ats_latex
    }




# Words that name the same kind of thing in job ads and profiles: an ad's "drone" is
# the profile's "UAV", and MAVLink / PX4 / ArduPilot are drone software (a MAVLink
# bullet lost a drone job's last slot to ANSYS on a tie, DLR 2026-10-11).
_SAME_THING = (("uav", ("drone", "quadco", "multic", "multir", "unmann", "uas", "mavlin",
                        "px4", "ardupi")),)


def _relevance_stems(text: str) -> set:
    """Content stems for ranking, with "drone"/"quadcopter"/... also counted as "uav"."""
    stems = checks._content_stems(text or "")
    # short acronyms too (UAV, ROS, PCB, CAD), which content stems leave out
    stems |= {m.lower() for m in re.findall(r"\b([A-Z][A-Z0-9]{1,3})s?\b", text or "")}
    for name, starts in _SAME_THING:
        if any(s.startswith(starts) for s in stems):
            stems = stems | {name}
    return stems


# ---------------------------------------------------------------------- report


def coverage(requirements: list) -> dict:
    req = [r for r in requirements if r["priority"] == "required"]
    pref = [r for r in requirements if r["priority"] == "preferred"]
    met = ("have", "alternative")
    return {"required": len(req), "required_have": sum(r["status"] in met for r in req),
            "required_likely": sum(r["status"] == "likely" for r in req),
            "preferred": len(pref), "preferred_have": sum(r["status"] in met for r in pref)}


LANGUAGE_NAMES = {"en": "English", "de": "German"}

def build_report(pkg: dict, region) -> str:
    m, kw = pkg["meta"], pkg["keywords"]
    L = [f"# Application report - {m['role'] or 'Target role'}"
         f"{' @ ' + m['company'] if m['company'] else ''}",
         "",
         f"**Candidate:** {m['candidate']}  ",
         f"**Region profile:** {region.label} ({region.code})  ",
         f"**Document language:** {LANGUAGE_NAMES.get(pkg['lang'], 'English')}  ",
         f"**Generated:** {m['date']}",
         "",
         "## Keyword fit",
         f"**Score:** {kw['score']}/100 (profile vs job ad, computed without the model)",
         ""]
    if kw.get("hard"):
        # Above the skill table: either one can rule the application out on its own.
        L += [f"**⚠ Hard requirements you do not meet ({len(kw['hard'])}):**",
              *[f"- {w}" for w in kw["hard"]], ""]
    reqs = pkg.get("requirements") or []
    if reqs:
        cov = coverage(reqs)
        L += [f"**Requirements met:** {cov['required_have']}/{cov['required']} required"
              + (f" (+{cov['required_likely']} possibly)" if cov["required_likely"] else "")
              + f", {cov['preferred_have']}/{cov['preferred']} preferred", "",
              "| Requirement | Priority | Status | Proof in your profile |", "|---|---|---|---|"]
        for r in sorted(reqs, key=lambda r: (r["priority"] != "required", r["status"] != "gap")):
            status = {"have": "✓ have", "alternative": "✓ either/or", "likely": "? check",
                      "gap": "✗ gap"}[r["status"]]
            proof = (r["evidence"][0][:90] if r["evidence"] else "—").replace("|", "/")
            L.append(f"| {r['skill']} | {r['priority']} | {status} | {proof} |")
        L += ["", "Gaps are never added to your CV or letter. \"? check\" means met only partly: "
              "judge it yourself.", ""]
    L += [
         "**Job keywords you have:**",
         ", ".join(kw["matched"]) or "none found",
         "",
         "**Job-ad terms not in your profile** (do not claim these; learn them or skip the role):",
         ", ".join(kw["missing"]) or "none",
         ""]
    if kw["reasons"]:
        L += ["**Watch out:** " + "; ".join(kw["reasons"]), ""]
    if pkg.get("issues"):
        L += ["## Checks that still fail", *[f"- ⚠ {i}" for i in pkg["issues"]], ""]
    if pkg.get("recruiter_message"):
        L += ["## Recruiter message", pkg["recruiter_message"], ""]
    return "\n".join(L)


# ----------------------------------------------------------------------- output

def slugify(*parts, keep_last: bool = False) -> str:
    """File-name-safe name, at most 60 characters. With keep_last the final part
    (the date) is never cut: "..._ground_robotics_m_f_d_2026_0" lost its date, so
    every run for a job wrote into - and replaced - the same folder."""
    clean = lambda s: re.sub(r"[^A-Za-z0-9]+", "_", s or "").strip("_").lower()
    parts = [re.sub(r"\((?:[mwfdx]\s*/\s*){2,3}[mwfdx]\)", "", p or "") for p in parts]
    if keep_last and len(parts) > 1:
        tail = clean(parts[-1])
        head = clean("_".join(p for p in parts[:-1] if p))[:60 - len(tail) - 1].strip("_")
        return "_".join(x for x in (head, tail) if x) or "application"
    return (clean("_".join(p for p in parts if p))[:60] or "application")


def write_outputs(pkg, region, profile, outputs_root: Path, style: str = "both",
                  compile_pdf: bool = False) -> Path:
    m = pkg["meta"]
    out = Path(outputs_root) / slugify(m.get("company"), m.get("role"), m["date"], keep_last=True)
    out.mkdir(parents=True, exist_ok=True)

    (out / "report.md").write_text(build_report(pkg, region), encoding="utf-8")
    (out / "tailored_experience.json").write_text(json.dumps(
        {"experience": pkg["resume"]["experience"], "notes": pkg["experience_notes"],
         "keywords": pkg["keywords"]}, indent=2, ensure_ascii=False), encoding="utf-8")
    if pkg.get("recruiter_message"):
        (out / "recruiter_message.txt").write_text(pkg["recruiter_message"], encoding="utf-8")

    lang = pkg["lang"]
    letter = bool(pkg.get("cover_letter"))
    written = []
    if style in ("ats", "both"):
        (out / "cv_ats.tex").write_text(
            latex.render_cv_ats(pkg, region, profile, lang), encoding="utf-8")
        written.append("cv_ats.tex")
        if letter:
            (out / "cover_letter_ats.tex").write_text(
                latex.render_cover_letter_ats(pkg, profile, m["date"], lang), encoding="utf-8")
            written.append("cover_letter_ats.tex")
    if style in ("styled", "both"):
        # Copy first, so the .tex only references a photo/signature that exists.
        found = latex.copy_assets(assets_dir(), out, want_photo=region.photo)
        (out / "cv_styled.tex").write_text(
            latex.render_cv_styled(pkg, region, profile, lang, has_photo=found["photo"]),
            encoding="utf-8")
        written.append("cv_styled.tex")
        if letter:
            main, info, body = latex.render_cover_letter_styled(
                pkg, profile, lang, has_signature=found["signature"])
            (out / "cover_letter_styled.tex").write_text(main, encoding="utf-8")
            (out / "info.tex").write_text(info, encoding="utf-8")
            (out / "body.tex").write_text(body, encoding="utf-8")
            written.append("cover_letter_styled.tex")

    if compile_pdf:
        # while the CV is being cut to one page, the letter need not be rebuilt
        compile_all(out, [w for w in written if w.startswith("cv_") or not pkg.get("fitting")])
    return out


def assets_dir() -> Path:
    """Where profile_pic.png / sig.png live: the user's data folder first
    (%APPDATA%\\JobsearchAssistant\\assets for the .exe), then next to the code."""
    from linkedin_jobs import data_dir
    for d in (data_dir() / "assets", ROOT / "assets"):
        if d.is_dir():
            return d
    return ROOT / "assets"


def compile_all(out: Path, tex_files):
    engine = shutil.which("pdflatex")
    if not engine:
        print("  pdflatex not found on PATH - skipping PDF compilation.")
        return
    for name in tex_files:
        if not (out / name).exists():
            continue
        try:
            subprocess.run([engine, "-interaction=nonstopmode", "-halt-on-error", name],
                           cwd=out, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           timeout=180, check=True,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            print(f"  compiled {name[:-4]}.pdf")
            # LaTeX's helper files only clutter the folder once the PDF exists
            # (the .log is kept when compiling fails, to show why)
            for ext in (".aux", ".out", ".log"):
                (out / (name[:-4] + ext)).unlink(missing_ok=True)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
            print(f"  could not compile {name} - see the .log file in the output folder")


# ------------------------------------------------------------------------- run

def load_profile(path: Path) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))

