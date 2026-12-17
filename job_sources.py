"""
job_sources.py — EU student, PhD/graduate, US/Asia and LinkedIn/Indeed (JobSpy) job sources.

One section per former module (merged on 2026-12-08):

[eu_student_jobs.py]
    European student / entry-level job targeting.

    Extends linkedin_jobs.py with:
      * localised student search terms per country (Werkstudent, alternance, stage...)
      * a free EURES provider (European Commission, no API key needed)
      * a classifier that tags roles as internship / working-student / graduate / thesis
      * filters that drop senior roles that leak into student queries

[robotics_track.py]
    recent-graduate mechatronics roles + robotics PhD positions in Europe.

    Two pipelines:
      1. PhD  — EURAXESS (free, official EU) + academic terminology per country.
      2. Grad — direct ATS board polling (Greenhouse / Lever / SmartRecruiters /
                Ashby / Workday) for European robotics & automation employers.

[us_asia_jobs.py]
    US and Asia-Pacific robotics / mechatronics job search.

    Providers, in order of how much I trust them:

      ats        Employer ATS boards (Greenhouse/Lever/Ashby/SmartRecruiters).
                 Documented, keyless, stable. Start here.
      usajobs    US federal jobs. Official OPM API, documented, free key.
                 https://developer.usajobs.gov/apirequest
      adzuna     US + IN + SG + AU + NZ aggregator. Free tier, documented.
                 https://developer.adzuna.com/
      mcf        Singapore MyCareersFuture. Official public JSON, no key.
                 Endpoint is undocumented, so this one probes two known paths.
"""

from __future__ import annotations

import argparse
import html
import math
import os
import re
import subprocess
import sys
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Iterator
from urllib.parse import quote

import requests

from linkedin_jobs import (
    DESC_LIMIT,
    Job,
    Provider,
    PROVIDERS,
    RateLimiter,
    Store,
    employer_from_text,
    request_with_retry,
)


# ==========================================================================
# was eu_student_jobs.py until 2026-12-08
# ==========================================================================

# --------------------------------------------------------------------------
# Country configuration
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class Market:
    code: str
    name: str
    cities: tuple[str, ...]
    internship: tuple[str, ...]
    working_student: tuple[str, ...]
    graduate: tuple[str, ...]
    thesis: tuple[str, ...] = ()
    note: str = ""


MARKETS: dict[str, Market] = {
    "DE": Market(
        "DE", "Germany",
        ("Berlin", "Munich", "Hamburg", "Frankfurt", "Cologne", "Stuttgart"),
        ("Praktikum", "Pflichtpraktikum", "internship", "Praktikant"),
        ("Werkstudent", "Werkstudentin", "working student"),
        ("Absolvent", "Berufseinsteiger", "graduate", "Trainee", "Junior"),
        ("Abschlussarbeit", "Masterarbeit", "Bachelorarbeit", "thesis"),
        "Werkstudent roles are the volume play: ~20h/week, capped at 20h during term.",
    ),
    "AT": Market(
        "AT", "Austria", ("Vienna", "Graz", "Linz", "Salzburg"),
        ("Praktikum", "Praktikant", "internship"),
        ("Werkstudent", "geringfügig"),
        ("Trainee", "Junior", "Berufseinsteiger"),
        ("Diplomarbeit", "Masterarbeit"),
    ),
    "CH": Market(
        "CH", "Switzerland", ("Zurich", "Geneva", "Lausanne", "Basel", "Bern"),
        ("Praktikum", "stage", "internship"),
        ("Werkstudent", "Studentenjob"),
        ("Trainee", "Junior", "graduate programme"),
        ("Masterarbeit", "travail de master"),
        "Not EU — needs a residence permit; students may work 15h/week during term.",
    ),
    "NL": Market(
        "NL", "Netherlands", ("Amsterdam", "Rotterdam", "Utrecht", "Eindhoven", "Delft"),
        ("stage", "stagiair", "internship"),
        ("bijbaan", "werkstudent", "part-time student"),
        ("traineeship", "starter", "junior", "graduate"),
        ("afstudeerstage", "afstudeeropdracht", "graduation internship"),
        "Most tech roles are advertised in English; search both languages.",
    ),
    "FR": Market(
        "FR", "France", ("Paris", "Lyon", "Toulouse", "Nantes", "Bordeaux", "Lille"),
        ("stage", "stagiaire", "internship"),
        ("alternance", "apprentissage", "contrat de professionnalisation"),
        ("jeune diplômé", "junior", "VIE", "graduate programme"),
        ("stage de fin d'études", "PFE"),
        "Alternance is the big one — paid, structured, and employers get subsidies for it.",
    ),
    "ES": Market(
        "ES", "Spain", ("Madrid", "Barcelona", "Valencia", "Seville", "Malaga"),
        ("prácticas", "becario", "internship"),
        ("estudiante", "media jornada"),
        ("junior", "recién graduado", "programa de graduados"),
        ("trabajo fin de grado", "TFM"),
    ),
    "IT": Market(
        "IT", "Italy", ("Milan", "Rome", "Turin", "Bologna", "Florence"),
        ("tirocinio", "stage", "internship"),
        ("studente", "part-time"),
        ("junior", "neolaureato", "graduate program"),
        ("tesi", "tesi di laurea"),
    ),
    "PL": Market(
        "PL", "Poland", ("Warsaw", "Krakow", "Wroclaw", "Gdansk", "Poznan"),
        ("staż", "praktyki", "internship"),
        ("praca dla studenta", "student"),
        ("junior", "absolwent", "trainee"),
        ("praca dyplomowa",),
        "Huge shared-services and R&D hub market; most postings accept English CVs.",
    ),
    "SE": Market(
        "SE", "Sweden", ("Stockholm", "Gothenburg", "Malmö", "Lund", "Uppsala"),
        ("praktik", "praktikant", "internship"),
        ("studentmedarbetare", "extrajobb"),
        ("junior", "traineeprogram", "nyexaminerad"),
        ("exjobb", "examensarbete"),
        "Exjobb (paid thesis projects) are a standard route into Swedish employers.",
    ),
    "DK": Market(
        "DK", "Denmark", ("Copenhagen", "Aarhus", "Odense", "Aalborg"),
        ("praktik", "praktikant", "internship"),
        ("studiejob", "studentermedhjælper"),
        ("junior", "graduate", "nyuddannet"),
        ("speciale", "bachelorprojekt"),
    ),
    "IE": Market(
        "IE", "Ireland", ("Dublin", "Cork", "Galway", "Limerick"),
        ("internship", "intern", "work placement"),
        ("part-time student", "student assistant"),
        ("graduate programme", "graduate", "junior"),
    ),
    "PT": Market(
        "PT", "Portugal", ("Lisbon", "Porto", "Braga", "Coimbra"),
        ("estágio", "estagiário", "internship"),
        ("part-time", "estudante"),
        ("junior", "recém-licenciado", "trainee"),
        ("tese", "dissertação"),
    ),
    "BE": Market(
        "BE", "Belgium", ("Brussels", "Antwerp", "Ghent", "Leuven"),
        ("stage", "stagiair", "internship"),
        ("studentenjob", "jobstudent", "job étudiant"),
        ("junior", "starter", "graduate programme"),
        ("masterproef", "mémoire"),
        "Jobstudent contracts carry reduced social-security rates up to 600h/year.",
    ),
    "CZ": Market(
        "CZ", "Czechia", ("Prague", "Brno", "Ostrava"),
        ("stáž", "praxe", "internship"),
        ("brigáda", "práce pro studenty"),
        ("junior", "absolvent", "trainee"),
        ("diplomová práce",),
    ),
    "FI": Market(
        "FI", "Finland", ("Helsinki", "Espoo", "Tampere", "Oulu"),
        ("harjoittelu", "harjoittelija", "internship"),
        ("osa-aikainen", "opiskelija"),
        ("junior", "trainee", "graduate"),
        ("diplomityö", "opinnäytetyö"),
    ),
}

KINDS = ("internship", "werkstudent", "graduate", "thesis")

# Terms that signal the role is NOT student-appropriate despite matching the query.
SENIOR_MARKERS = re.compile(
    r"\b(senior|sr\.?|lead|principal|staff|head of|director|manager|architect|"
    r"chef de projet|teamleiter|expert|vp|chief)\b",
    re.IGNORECASE,
)
EXPERIENCE_DEMAND = re.compile(
    r"\b([5-9]|1\d)\+?\s*(years?|jahre|ans|años|jaar|lat)\b", re.IGNORECASE
)

# --------------------------------------------------------------------------
# Adzuna in Europe (the provider itself is AdzunaProvider, further down)
# --------------------------------------------------------------------------

# Countries Adzuna serves in Europe; each answered a live search on 2026-09-30.
ADZUNA_EUROPE = {
    "de": "Germany", "at": "Austria", "ch": "Switzerland", "nl": "Netherlands",
    "gb": "United Kingdom", "fr": "France", "be": "Belgium", "it": "Italy",
    "es": "Spain", "pl": "Poland",
}

# Adzuna needs every word of `what` in a posting and matches whole words, so
# "Werkstudent Mechatronik" found 6 jobs in Germany while "Werkstudent" plus any
# of the field words (what_or) found 1,160 (2026-09-30). Defaults per country:
# (role words, one search each; field words in the local language). With no role
# the UK returned 100,306 matches, 3 of the first 50 student-level; "internship" 10.
_DE_FIELD = "Mechatronik Robotik Automatisierung Regelungstechnik Embedded Elektrotechnik Maschinenbau"
_EN_FIELD = "mechatronics robotics automation controls embedded robotic mechatronic"
ADZUNA_EU_DEFAULTS = {
    "de": (("Werkstudent", "Praktikum", "Masterarbeit"), _DE_FIELD),
    "at": (("Praktikum", "Werkstudent", "Masterarbeit"), _DE_FIELD),
    "ch": (("Praktikum", "Werkstudent", "Masterarbeit"), _DE_FIELD),
    "nl": (("stage", "afstudeerstage"),
           "mechatronica robotica automatisering besturingstechniek embedded werktuigbouwkunde"),
    "gb": (("internship", "graduate", "placement"), _EN_FIELD),
    "fr": (("stage",), "mécatronique robotique automatisme embarqué automatique"),
    "be": (("internship",), _EN_FIELD + " mechatronica robotique"),
    "it": (("tirocinio",), "meccatronica robotica automazione embedded"),
    "es": (("prácticas",), "mecatrónica robótica automatización embebido"),
    "pl": (("staż",), "mechatronika robotyka automatyka embedded"),
}

# The robotics filter elsewhere is English-only ("mechatronic" misses
# "Mechatronik"), so Europe gets word stems in the local languages too.
EU_FIELD_MARKERS = re.compile(
    r"\b(?:mechatroni|mecatr[oó]ni|mécatroni|meccatroni|robot|rob[oó]tic|automati|"
    r"automatyk|regelungstechn|steuerungstechn|embedded|firmware|elektrotechn|"
    r"electrical engineer|mechanical engineer|maschinenbau|control (?:engineer|system)|"
    r"motion control|kinemat|actuator|aktor|servo|perception|computer vision)"
    r"|\b(?:sps|plc|ros2?)\b",
    re.IGNORECASE,
)
# Broad words ("Automatisierung", "Maschinenbau") turn up in the descriptions of
# IT and HR jobs too, so a description alone must use one of these narrower ones.
EU_FIELD_STRONG = re.compile(
    r"\b(?:mechatroni|mecatr[oó]ni|mécatroni|meccatroni|robot|rob[oó]tic|"
    r"regelungstechn|steuerungstechn|embedded|kinemat|motion control)"
    r"|\b(?:sps|plc|ros2?)\b",
    re.IGNORECASE,
)
# Apprenticeships are for school leavers, not university students.
APPRENTICESHIP = re.compile(
    r"\b(?:ausbildung|azubi|auszubildende|lehrstelle|lehrling|apprentice|"
    r"apprenti|leerling|apprendista|aprendiz)", re.IGNORECASE)
STUDENT_OR_GRAD = re.compile(
    r"\b(?:werkstudent|praktik|internship|intern\b|thesis|abschlussarbeit|masterarbeit|"
    r"bachelorarbeit|stagiair|stagiaire|stage\b|afstudeer|tirocin|pr[aá]cticas|becari|"
    r"sta[żz]|trainee|graduate|junior|absolvent|einsteiger|entry[- ]level)",
    re.IGNORECASE,
)


def keep_adzuna_europe(job: Job, strict: bool) -> bool:
    """Robotics/mechatronics roles a student can apply for; with strict, only
    student, internship, thesis, trainee or graduate titles."""
    if not (EU_FIELD_MARKERS.search(job.title)
            or EU_FIELD_STRONG.search(job.description[:800])):
        return False
    if APPRENTICESHIP.search(job.title) or not is_student_suitable(job)[0]:
        return False
    return not strict or bool(STUDENT_OR_GRAD.search(job.title))


# --------------------------------------------------------------------------
# EURES provider — free, official, no key
# --------------------------------------------------------------------------

class EuresProvider(Provider):
    """European Commission EURES portal — official public search API.

    Endpoint and payload follow the documented contract at
    https://github.com/rorar/EURES-API-Documentation

    Notes that cost real debugging time:
      * locationCodes are LOWERCASE NUTS codes ("de", not "DE").
      * The request body must carry every filter array, even when empty;
        omitting them yields an error, not an empty result set.
      * creationDate is epoch MILLISECONDS, not a string.
      * description is HTML.
    """

    name = "eures"
    URL = "https://europa.eu/eures/api/jv-searchengine/public/jv-search/search"
    DETAIL = "https://europa.eu/eures/portal/jv-se/jv-details/{id}"

    def __init__(self, rpm: int = 30, request_language: str = "en"):
        self.session = requests.Session()
        self.session.headers.update({
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "Mozilla/5.0 (compatible; eu-student-jobs/1.1)",
            "Origin": "https://europa.eu",
            "Referer": "https://europa.eu/eures/portal/jv-se/search",
        })
        self.limiter = RateLimiter(rpm)
        self.lang = request_language
        self.session_id = f"jobsearch-{uuid.uuid4().hex[:12]}"
        self.last_total = 0

    def build_body(self, query: str, page: int, country: str = "",
                   per_page: int = 50, **filters) -> dict:
        """Exactly the fields in the documented working request, defaulted.

        Field order and names match the EURES public API contract. Adding
        undocumented fields (e.g. userPreferredLanguage) or an invalid
        sortSearch value causes the backend to return zero rows rather than
        an error, so we keep this list tight. filters overrides any of them.
        """
        body = {
            "resultsPerPage": per_page,
            "page": page,
            "sortSearch": "BEST_MATCH",
            "keywords": ([{"keyword": query, "specificSearchCode": "EVERYWHERE"}]
                         if query else []),
            "publicationPeriod": None,
            "occupationUris": [],
            "skillUris": [],
            "requiredExperienceCodes": [],
            "positionScheduleCodes": [],
            "sectorCodes": [],
            "educationAndQualificationLevelCodes": [],
            "positionOfferingCodes": [],
            "locationCodes": [country.lower()] if country else [],
            "euresFlagCodes": [],
            "otherBenefitsCodes": [],
            "requiredLanguages": [],
            "minNumberPost": None,
            "sessionId": self.session_id,
            "requestLanguage": self.lang,
        }
        body.update(filters)
        return body

    # The response has been observed to use several different key names for the
    # records array and the total, depending on portal version. Read all of them.
    _RECORD_KEYS = ("jvs", "jvItems", "items", "results", "data", "content", "vacancies")
    _TOTAL_KEYS = ("numberRecords", "totalRecords", "totalResults", "total",
                   "numberOfResults", "count", "numFound")

    @classmethod
    def _extract_records(cls, payload):
        """Find the records array and total no matter which key the API used."""
        if not isinstance(payload, dict):
            return [], 0
        records = []
        for k in cls._RECORD_KEYS:
            v = payload.get(k)
            if isinstance(v, list) and v:
                records = v
                break
        # Total may be nested (e.g. {"hits": {"total": {"value": N}}})
        total = 0
        for k in cls._TOTAL_KEYS:
            v = payload.get(k)
            if isinstance(v, int):
                total = v
                break
            if isinstance(v, dict) and isinstance(v.get("value"), int):
                total = v["value"]
                break
        # Elasticsearch-style: {"hits": {"hits": [...], "total": {...}}}
        if not records and isinstance(payload.get("hits"), dict):
            inner = payload["hits"]
            if isinstance(inner.get("hits"), list):
                records = inner["hits"]
            t = inner.get("total")
            if isinstance(t, dict) and isinstance(t.get("value"), int):
                total = t["value"]
            elif isinstance(t, int):
                total = t
        if not total and records:
            total = len(records)
        return records, total

    def ping(self, on_log=None) -> int:
        """Hit the statistics endpoint to prove the API is reachable.

        Returns the total number of active EURES vacancies, or -1 if the call
        failed. This is independent of any search query, so it separates
        'the API is down / blocked' from 'my query matched nothing'.
        """
        url = "https://europa.eu/eures/api/jv-searchengine/public/statistics/getNumberOfJobs"
        try:
            resp = request_with_retry(self.session, "GET", url, tries=2)
            data = resp.json()
            n = data if isinstance(data, int) else data.get("value", data.get("count", 0))
            msg = f"[eures] connection OK — {n:,} active vacancies portal-wide"
            print(msg, file=sys.stderr)
            if on_log:
                on_log(msg)
            return int(n)
        except Exception as exc:
            msg = (f"[eures] CONNECTION FAILED: {exc}. The portal may be blocking "
                   "automated access from your network, or is temporarily down.")
            print(msg, file=sys.stderr)
            if on_log:
                on_log(msg)
            return -1

    def search(self, query, location, pages, remote, country: str = "",
               on_log=None, **filters) -> "list[Job]":
        """Raises on failure. Callers decide how to surface the error."""
        out: list[Job] = []
        for page in range(1, pages + 1):
            self.limiter.wait()
            body = self.build_body(query, page, country, **filters)
            resp = request_with_retry(self.session, "POST", self.URL, json=body)
            try:
                payload = resp.json()
            except ValueError:
                msg = f"[eures] {country or 'EEA'}: response was not JSON (HTTP {resp.status_code})"
                print(msg, file=sys.stderr)
                if on_log:
                    on_log(msg)
                break

            records, total = self._extract_records(payload)
            self.last_total = total

            # Diagnostic: if the API returned a dict we didn't understand, show its keys
            # once so the failure is debuggable instead of a silent "0 of 0".
            if not records and isinstance(payload, dict) and page == 1:
                keys = ", ".join(list(payload.keys())[:12]) or "(empty object)"
                diag = f"[eures] {country or 'EEA'} · {query or '(any)'}: 0 results. Response keys: {keys}"
                print(diag, file=sys.stderr)
                if on_log:
                    on_log(diag)
            else:
                msg = (f"[eures] {country or 'EEA'} · {query or '(any)'} · "
                       f"page {page}: {len(records)} of {total}")
                print(msg, file=sys.stderr)
                if on_log:
                    on_log(msg)

            for r in records:
                # ES-style hits wrap the doc in _source
                src = r.get("_source") if isinstance(r, dict) and "_source" in r else r
                out.append(self._to_job(src, country))
            if len(records) < body["resultsPerPage"]:
                break
        return out

    @classmethod
    def _to_job(cls, r: dict, country: str) -> Job:
        employer = r.get("employer") or {}
        # Some records carry the employer as a bare string instead of an object.
        if isinstance(employer, dict):
            company = employer.get("name") or ""
        else:
            company = str(employer)
        title = r.get("title") or ""

        # locationMap: {"DE": ["DE12B"]} — country code to NUTS regions
        loc = country.upper()
        lm = r.get("locationMap")
        if isinstance(lm, dict) and lm:
            parts = []
            for cc, regions in lm.items():
                regs = [x for x in (regions or []) if x]
                parts.append(f"{cc} ({', '.join(regs)})" if regs else cc)
            loc = "; ".join(parts)

        # creationDate is epoch milliseconds
        posted = ""
        raw = r.get("creationDate") or r.get("lastModificationDate")
        if isinstance(raw, (int, float)) and raw > 0:
            try:
                posted = datetime.fromtimestamp(raw / 1000, tz=timezone.utc).isoformat(
                    timespec="seconds")
            except (ValueError, OSError):
                posted = ""

        desc = re.sub(r"<[^>]+>", " ", r.get("description") or "")
        desc = re.sub(r"\s+", " ", desc).strip()

        jid = str(r.get("id") or Job.make_id(company, title, loc))
        schedules = r.get("positionScheduleCodes") or []
        offering = r.get("positionOfferingCode") or ""

        return Job(
            job_id=f"eures-{jid}",
            title=title,
            company=company,
            location=loc,
            url=cls.DETAIL.format(id=quote(jid, safe="")),
            posted_at=posted,
            employment_type=offering or (schedules[0] if schedules else ""),
            remote=False,
            description=desc[:DESC_LIMIT],
            source="eures",
        )


PROVIDERS["eures"] = EuresProvider


# --------------------------------------------------------------------------
# Classification + filtering
# --------------------------------------------------------------------------

def classify(job: Job, market: Market) -> str | None:
    blob = f"{job.title} {job.description[:600]}".lower()
    buckets = (
        ("thesis", market.thesis),
        ("werkstudent", market.working_student),
        ("internship", market.internship),
        ("graduate", market.graduate),
    )
    for label, terms in buckets:
        if any(t.lower() in blob for t in terms):
            return label
    return None


# Words of a field term that say nothing on their own ("electrical engineering": only
# "electrical" decides).
_FIELD_GENERIC = {"engineering", "engineer", "engineers", "technology", "technologies",
                  "technik", "systems", "system", "science", "sciences", "development",
                  "and", "und", "of", "for", "in"}


def field_pattern(field: str):
    """A regex for a field term in any of the ads' languages, or None for no field.
    Each specific word must appear, by its stem: "mechatronics" -> mechatron / mekatron
    (Mechatronik, mechatronica, mekatronik), "robotics" -> robot (Robotik, robotica)."""
    words = [w for w in re.findall(r"[a-zäöüß]+", (field or "").lower())
             if len(w) >= 4 and w not in _FIELD_GENERIC]
    if not words:
        return None
    parts = []
    for w in words:
        stem = w[:max(5, len(w) - 5)]       # electrical -> elect(ro), robotics -> robot
        variants = {stem, stem.replace("ch", "k"), stem.replace("c", "k"), stem.replace("k", "c")}
        parts.append("(?=.*(?:" + "|".join(sorted(map(re.escape, variants))) + "))")
    return re.compile("".join(parts), re.I | re.S)


def matches_field(job: Job, field: str) -> bool:
    """Does the job mention the field? EURES matches ANY word of a query, so
    "Werkstudent mechatronics" returned every Werkstudent ad - retail, cleaning,
    accounting - and 6 of 609 kept jobs were about the field (2026-10-12)."""
    rx = field_pattern(field)
    return rx is None or bool(rx.search(f"{job.title} {job.description or ''}"))


def is_student_suitable(job: Job) -> tuple[bool, str]:
    title = job.title
    if SENIOR_MARKERS.search(title):
        return False, "senior-level title"
    m = EXPERIENCE_DEMAND.search(job.description[:1500])
    if m:
        return False, f"requires {m.group(0)}"
    return True, ""


# ==========================================================================
# was robotics_track.py until 2026-12-08
# ==========================================================================

# --------------------------------------------------------------------------
# PhD search vocabulary
# --------------------------------------------------------------------------

PHD_TERMS: dict[str, tuple[str, ...]] = {
    "DE": ("Wissenschaftlicher Mitarbeiter", "Doktorand", "PhD student",
           "Promotionsstelle", "Research Associate"),
    "AT": ("Universitätsassistent", "Doktorand", "prae doc", "PhD"),
    "CH": ("Doctoral Assistant", "PhD student", "Doktorand", "assistant doctorant"),
    "NL": ("PhD candidate", "promovendus", "PhD position"),
    "SE": ("doktorand", "PhD student", "doctoral student"),
    "DK": ("PhD fellow", "PhD stipend", "ph.d.-stipendiat"),
    "FI": ("doctoral researcher", "PhD student", "tohtorikoulutettava"),
    "FR": ("doctorant", "thèse", "PhD position", "contrat doctoral"),
    "IT": ("dottorato", "PhD position", "assegno di ricerca"),
    "ES": ("doctorado", "PhD position", "contrato predoctoral", "FPI"),
    "PT": ("doutoramento", "PhD position", "bolsa de doutoramento"),
    "BE": ("PhD student", "doctoraatsbursaal", "aspirant FNRS"),
    "PL": ("doktorant", "PhD student", "szkoła doktorska"),
    "IE": ("PhD scholarship", "structured PhD", "PhD researcher"),
    "CZ": ("PhD student", "doktorand"),
}

ROBOTICS_FIELDS = (
    "robotics", "mechatronics", "autonomous systems", "control engineering",
    "motion planning", "robot learning", "manipulation", "SLAM",
    "computer vision robotics", "human-robot interaction", "soft robotics",
    "medical robotics", "field robotics", "legged locomotion", "embodied AI",
)

PHD_MARKERS = re.compile(
    r"(doktorand|promotion|promovend|ph\.?\s?d\b|doctoral|doctorant|dottorato|"
    r"doctorado|doutoramento|doktorant|wissenschaftliche[rn]?\s+mitarbeiter|"
    r"research associate|research assistant|prae.?doc)", re.IGNORECASE,
)

FUNDING_MARKERS = re.compile(
    r"\b(fully funded|funded position|salary|stipend|TV-?L|E13|EG\s?13|"
    r"MSCA|Marie\s*(Skłodowska-)?Curie|ERC|salaried|employment contract|"
    r"doktorandanställning|contrat doctoral)\b",
    re.IGNORECASE,
)

# --------------------------------------------------------------------------
# EURAXESS — free EU research jobs portal
# --------------------------------------------------------------------------

class PhdProvider(EuresProvider):
    """Doctoral positions via the EURES API's native education-level filter.

    Replaces the earlier EURAXESS client, whose endpoint I could not verify.
    EURES exposes educationAndQualificationLevelCodes=["doctoral"], which is a
    structured filter rather than keyword guessing, so it catches posts titled
    "Wissenschaftlicher Mitarbeiter" or "doktorand" that never say "PhD".
    """

    name = "phd"

    def search_phd(self, field: str, country: str, pages: int,
                   on_log=None, use_level_filter: bool = True) -> list[Job]:
        filters = {"educationAndQualificationLevelCodes": ["doctoral"]} if use_level_filter else {}
        jobs = self.search(field, "", pages, False, country=country,
                           on_log=on_log, **filters)
        if not jobs and use_level_filter:
            # Many countries (Germany especially) leave the education level
            # "not specified" on nearly every posting, so the structured filter
            # returns nothing. Fall back to the keyword search and keep only
            # postings that are recognisably doctoral positions.
            if on_log:
                on_log(f"[phd] {country}: no postings tagged doctoral; "
                       "falling back to keyword search")
            jobs = [j for j in self.search(field, "", pages, False, country=country,
                                           on_log=on_log)
                    if PHD_MARKERS.search(f"{j.title} {j.description[:1500]}")]
        for j in jobs:
            j.employment_type = "phd"
        return jobs


class InternshipProvider(EuresProvider):
    """Internships and apprenticeships via the position-offering filter."""

    name = "eures-intern"

    def search_intern(self, field: str, country: str, pages: int, on_log=None) -> list[Job]:
        return self.search(
            field, "", pages, False, country=country, on_log=on_log,
            positionOfferingCodes=["internship", "apprenticeship"],
        )


PROVIDERS["phd"] = PhdProvider
PROVIDERS["euraxess"] = PhdProvider


# --------------------------------------------------------------------------
# ATS boards — European robotics / mechatronics employers
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class Board:
    company: str
    ats: str          # greenhouse | lever | smartrecruiters | ashby | recruitee
    slug: str
    country: str
    tier: str = "robotics"   # robotics | automation | mobility | semiconductor


# Checked live 2026-09-23. Employers whose old board had gone dead were moved:
# Magazino, Franka Robotics, NEURA Robotics, Wandelbots -> employer_feeds.py;
# ZEISS, ASML -> employer_feeds.py. ats="none" means no public API was found:
# the board is not polled, but the LinkedIn/Indeed fallback still searches the
# company by name, and most German ones post on the Arbeitsagentur anyway.
BOARDS: tuple[Board, ...] = (
    # Pure-play robotics
    Board("Dexory", "greenhouse", "dexory", "GB", "robotics"),
    # moved from Greenhouse (404 since) to Ashby - checked 2026-10-12
    Board("Wayve", "ashby", "wayve", "GB", "mobility"),
    Board("Ocado Technology", "greenhouse", "ocadogroup", "GB", "robotics"),
    Board("ANYbotics", "lever", "anybotics", "CH", "robotics"),
    Board("Robco", "ashby", "robco", "DE", "robotics"),
    Board("Agile Robots", "none", "", "DE", "robotics"),
    Board("Universal Robots", "none", "", "DK", "robotics"),
    Board("Mobile Industrial Robots", "none", "", "DK", "robotics"),
    Board("Verity", "none", "", "CH", "robotics"),
    Board("Flexiv Europe", "none", "", "DE", "robotics"),
    Board("Avular", "none", "", "NL", "robotics"),
    Board("Lely", "none", "", "NL", "automation"),
    Board("Cognibotics", "none", "", "SE", "robotics"),
    # Automation / industrial (own career portals; covered by the Arbeitsagentur)
    Board("Festo", "none", "", "DE", "automation"),
    Board("Beckhoff", "none", "", "DE", "automation"),
    Board("Trumpf", "none", "", "DE", "automation"),
    Board("Sick AG", "none", "", "DE", "automation"),
    Board("Schunk", "none", "", "DE", "automation"),
    # Semiconductor / precision
    Board("VDL ETG", "none", "", "NL", "semiconductor"),
    # Mobility / aerospace
    Board("Einride", "none", "", "SE", "mobility"),
    Board("Zeitview", "none", "", "DE", "mobility"),
)

ATS_ENDPOINTS = {
    "greenhouse": "https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true",
    "lever": "https://api.lever.co/v0/postings/{slug}?mode=json",
    "smartrecruiters": "https://api.smartrecruiters.com/v1/companies/{slug}/postings?limit=100",
    "ashby": "https://api.ashbyhq.com/posting-api/job-board/{slug}?includeCompensation=true",
    "recruitee": "https://{slug}.recruitee.com/api/offers/",
    "workday": None,
    "none": None,     # no public board found: skipped, searched by name via fallback
}

# Fallback URL templates to try when the primary API endpoint returns a non-JSON
# response or a 4xx/5xx status. The first reachable JSON response will be parsed
# by the existing _parse() helpers; if a web page (HTML) is reached we log it so
# it can be scraped later without failing the whole run.
ATS_FALLBACKS = {
    "greenhouse": [
        "https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true",
        "https://boards.greenhouse.io/{slug}",
    ],
    "lever": [
        "https://api.lever.co/v0/postings/{slug}?mode=json",
        "https://jobs.lever.co/{slug}",
    ],
    "smartrecruiters": [
        "https://api.smartrecruiters.com/v1/companies/{slug}/postings?limit=100",
        "https://www.smartrecruiters.com/{slug}/jobs",
    ],
    "ashby": [
        "https://api.ashbyhq.com/posting-api/job-board/{slug}?includeCompensation=true",
        "https://{slug}.ashbyhq.com/",
    ],
    "recruitee": [
        "https://{slug}.recruitee.com/api/offers/",
        "https://{slug}.recruitee.com/",
    ],
}

EU_COUNTRY_NAMES = {
    "DE": "Germany", "NL": "Netherlands", "CH": "Switzerland", "GB": "UK",
    "DK": "Denmark", "SE": "Sweden", "FR": "France", "IT": "Italy",
    "ES": "Spain", "PT": "Portugal", "BE": "Belgium", "PL": "Poland",
    "IE": "Ireland", "CZ": "Czech Republic", "AT": "Austria",
}

GRAD_MARKERS = re.compile(
    r"\b(graduate|junior|entry[- ]level|new grad|einsteiger|absolvent|"
    r"trainee|starter|nyexaminerad|jeune diplômé|associate engineer|"
    r"engineer\s*(i|1)\b)", re.IGNORECASE,
)
MECHATRONICS_MARKERS = re.compile(
    r"\b(mechatronic|robotic|control (engineer|system)|motion control|"
    r"automation engineer|embedded|mechanical engineer|electrical engineer|"
    r"systems engineer|firmware|PLC|kinematic|actuator|servo|perception|"
    r"motion planning|ROS\b)", re.IGNORECASE,
)


_STUDENT_TITLE = re.compile(r"(werkstudent|working student|intern|praktik|thesis|abschlussarbeit|"
                            r"masterarbeit|bachelorarbeit|student)", re.IGNORECASE)


def _html_lines(raw: str) -> str:
    """HTML to plain text, one line per paragraph or list item."""
    text = re.sub(r"(?i)<\s*(br|/p|/li|/h\d|/div)\b[^>]*>", "\n", raw or "")
    text = html.unescape(re.sub(r"<[^>]+>", " ", text))
    return "\n".join(" ".join(l.split()) for l in text.splitlines() if l.strip())


class ATSBoards:
    """Fetch postings straight from employers' applicant-tracking systems."""

    def __init__(self, rpm: int = 40):
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": "robotics-track/1.0"})
        self.limiter = RateLimiter(rpm)

    def fetch(self, board: Board) -> list[Job]:
        """Fetch postings for a single board, with fallbacks.

        Try the primary API template first; if it returns JSON we parse it as
        before. If that fails, attempt known fallback URL patterns for the ATS
        vendor. If a fallback returns JSON we parse it; if it returns HTML we
        log that the vendor web page is reachable so scraping can be added later
        without failing the whole job.
        """
        if board.ats == "none":
            return []
        tmpl = ATS_ENDPOINTS.get(board.ats)
        self.limiter.wait()

        # Try primary template first (if present)
        if tmpl:
            url = tmpl.format(slug=board.slug)
            try:
                resp = request_with_retry(self.session, "GET", url)
                # Prefer parsing JSON responses
                try:
                    data = resp.json()
                    return list(self._parse(board, data))
                except ValueError:
                    # Not JSON — fall through to fallbacks
                    pass
                if resp.status_code >= 400:
                    # Fall through to fallbacks
                    pass
            except Exception as exc:
                print(f"  ! {board.company}: {exc}", file=sys.stderr)

        # Try fallback patterns (may be a web page or alternate API)
        fallbacks = ATS_FALLBACKS.get(board.ats, [])
        for tpl in fallbacks:
            if not tpl:
                continue
            url = tpl.format(slug=board.slug)
            try:
                resp = request_with_retry(self.session, "GET", url)
            except Exception:
                continue
            ctype = resp.headers.get("Content-Type", "")
            # If we got JSON, try to parse and feed it to the existing parser
            if "application/json" in ctype or resp.text.strip().startswith(("{",
                                                                                 "[")):
                try:
                    data = resp.json()
                    return list(self._parse(board, data))
                except Exception:
                    # If parsing fails, continue to next fallback
                    continue
            # If the fallback is an HTML page, attempt rudimentary parsing for
            # common ATS vendors (greenhouse, recruitee, lever). This uses a
            # lightweight regex-based extractor to find job links/titles; it's
            # intentionally conservative and can be replaced with a proper
            # HTML parser (BeautifulSoup) if needed.
            if resp.status_code == 200 and "text/html" in ctype:
                try:
                    return list(self._parse_html(board, resp.text))
                except Exception as e:
                    print(f"  * {board.company}: fallback page reachable but parsing failed: {e}", file=sys.stderr)
                    return []

        # Nothing worked for this board
        return []

    def _sr_details(self, ref: str) -> str:
        """A SmartRecruiters posting's text: company, job, qualifications, extras."""
        if not ref:
            return ""
        self.limiter.wait()
        try:
            sections = (request_with_retry(self.session, "GET", ref).json()
                        .get("jobAd") or {}).get("sections") or {}
        except Exception:  # noqa: BLE001 - the job is kept without it
            return ""
        return "\n".join(_html_lines((sections.get(k) or {}).get("text") or "")
                         for k in ("jobDescription", "qualifications", "additionalInformation",
                                   "companyDescription") if (sections.get(k) or {}).get("text"))

    def _parse(self, board: Board, data):
        if board.ats == "greenhouse":
            rows = data.get("jobs", [])
            for r in rows:
                yield self._job(board, r.get("id"), r.get("title"),
                                (r.get("location") or {}).get("name"),
                                r.get("absolute_url"), r.get("updated_at"),
                                r.get("content", ""))
        elif board.ats == "lever":
            for r in data if isinstance(data, list) else []:
                cats = r.get("categories") or {}
                # descriptionPlain is only the opening (ANYbotics: its two-line
                # company intro, 2026-10-21); the tasks and requirements are in
                # "lists", the closing in additionalPlain
                parts = [r.get("descriptionPlain") or ""]
                for l in r.get("lists") or []:
                    parts += [l.get("text") or "", _html_lines(l.get("content") or "")]
                parts.append(r.get("additionalPlain") or "")
                yield self._job(board, r.get("id"), r.get("text"),
                                cats.get("location"), r.get("hostedUrl"),
                                r.get("createdAt"), "\n".join(p.strip() for p in parts if p.strip()))
        elif board.ats == "smartrecruiters":
            for r in data.get("content", []):
                loc = r.get("location") or {}
                # the list has no text at all; each posting's own record has it.
                # Fetched for relevant titles only: a board lists up to 100.
                desc = (self._sr_details(r.get("ref")) if MECHATRONICS_MARKERS.search(r.get("name") or "")
                        or _STUDENT_TITLE.search(r.get("name") or "") else "")
                yield self._job(board, r.get("id"), r.get("name"),
                                loc.get("city"),
                                f"https://jobs.smartrecruiters.com/{board.slug}/{r.get('id')}",
                                r.get("releasedDate"), desc)
        elif board.ats == "ashby":
            for r in data.get("jobs", []):
                yield self._job(board, r.get("id"), r.get("title"),
                                r.get("location"), r.get("jobUrl"),
                                r.get("publishedAt"), r.get("descriptionPlain", ""))
        elif board.ats == "recruitee":
            for r in data.get("offers", []):
                yield self._job(board, r.get("id"), r.get("title"),
                                r.get("location"), r.get("careers_url"),
                                r.get("published_at"), r.get("description", ""))

    def _parse_html(self, board: Board, html_text: str):
        import re
        # Find anchors and attempt to heuristically extract job links and titles.
        anchors = re.findall(r'<a[^>]+href=["\']([^"\']+)["\'][^>]*>(.*?)</a>', html_text, flags=re.I|re.S)
        for href, text in anchors:
            # Strip inner tags from link text
            title = re.sub(r'<[^>]+>', '', text).strip()
            if board.ats == "greenhouse":
                if '/jobs/' in href or '/job/' in href:
                    url = href if href.startswith('http') else f'https://boards.greenhouse.io{href}'
                    jid = href.rstrip('/').split('/')[-1]
                    yield self._job(board, jid, title, board.country, url, "", "")
            elif board.ats == "recruitee":
                if '/offer/' in href or '/jobs/' in href or '/offers/' in href:
                    url = href if href.startswith('http') else f'https://{board.slug}.recruitee.com{href}'
                    jid = href.rstrip('/').split('/')[-1]
                    yield self._job(board, jid, title, board.country, url, "", "")
            elif board.ats == "lever":
                if '/jobs/' in href or href.startswith('/') or 'jobs.lever.co' in href:
                    url = href if href.startswith('http') else f'https://jobs.lever.co{href}'
                    jid = href.rstrip('/').split('/')[-1]
                    yield self._job(board, jid, title, board.country, url, "", "")
        return

    @staticmethod
    def _job(board: Board, jid, title, loc, url, posted, desc) -> Job:
        title = title or ""
        loc = loc or board.country
        return Job(
            job_id=f"{board.ats}-{board.slug}-{jid}",
            title=title,
            company=board.company,
            location=str(loc),
            url=url or "",
            posted_at=str(posted or ""),
            employment_type="graduate",
            description=re.sub(r"<[^>]+>", " ", str(desc))[:DESC_LIMIT],
            source=f"ats:{board.ats}",
        )


# --------------------------------------------------------------------------
# Relevance filters (used by the daily sweep and the app)
# --------------------------------------------------------------------------


def _grad_keep(job: Job, strict: bool) -> tuple[bool, bool]:
    """Returns (keep, is_grad) applying the mechatronics/grad/senior filters."""
    blob = f"{job.title} {job.description[:800]}"
    if not MECHATRONICS_MARKERS.search(blob):
        return False, False
    if SENIOR_MARKERS.search(job.title):
        return False, False
    is_grad = bool(GRAD_MARKERS.search(blob))
    if strict and not is_grad:
        return False, is_grad
    return True, is_grad


# ==========================================================================
# was us_asia_jobs.py until 2026-12-08
# ==========================================================================

# --------------------------------------------------------------------------
# Market notes
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class Region:
    code: str
    name: str
    grad_terms: tuple[str, ...]
    note: str = ""


REGIONS: dict[str, Region] = {
    "us": Region(
        "us", "United States",
        ("new grad", "entry level", "university graduate", "early career",
         "associate engineer", "Engineer I", "rotational program"),
        "New-grad reqs open Aug-Oct for the following summer; many close within days. "
        "Visa status is usually asked up front — 'requires sponsorship' filters you out "
        "of most defense and space work, which is ITAR-restricted to US persons.",
    ),
    "jp": Region(
        "jp", "Japan",
        ("新卒", "shinsotsu", "graduate", "entry level", "第二新卒"),
        "Shinsotsu (new-grad) hiring is a rigid annual cycle: apply ~1 year before an "
        "April start. Foreign-friendly robotics employers increasingly hire off-cycle "
        "in English — those are the ones worth targeting.",
    ),
    "kr": Region(
        "kr", "South Korea",
        ("신입", "graduate", "entry level", "junior"),
        "Samsung/LG/Hyundai run fixed semi-annual open recruitment windows.",
    ),
    "sg": Region(
        "sg", "Singapore",
        ("graduate", "entry level", "junior", "management associate", "fresh graduate"),
        "Salary ranges are legally required on MyCareersFuture, so SG listings are the "
        "most transparent in Asia. Strong robotics cluster around A*STAR and NUS spinoffs.",
    ),
    "in": Region(
        "in", "India",
        ("fresher", "graduate engineer trainee", "GET", "entry level", "junior", "campus"),
        "'GET' (Graduate Engineer Trainee) is the standard entry title in manufacturing.",
    ),
    "tw": Region(
        "tw", "Taiwan",
        ("新鮮人", "graduate", "entry level", "junior"),
        "Dense precision-machinery and semiconductor-equipment cluster around Taichung.",
    ),
    "cn": Region(
        "cn", "China",
        ("应届生", "campus recruitment", "graduate", "junior"),
        "Campus recruitment (校招) runs Sep-Nov. Most postings are on domestic platforms.",
    ),
}

# Checked live 2026-09-23; ats="none" = no public board found (name search only).
US_ASIA_BOARDS: tuple[Board, ...] = (
    # --- United States: robotics ---
    Board("Boston Dynamics", "none", "", "US", "robotics"),
    Board("Agility Robotics", "greenhouse", "agilityrobotics", "US", "robotics"),
    Board("Figure AI", "greenhouse", "figureai", "US", "robotics"),
    Board("Skydio", "ashby", "skydio", "US", "robotics"),
    Board("Zipline", "greenhouse", "flyzipline", "US", "robotics"),
    Board("Diligent Robotics", "greenhouse", "diligentrobotics", "US", "robotics"),
    Board("Dexterity", "lever", "dexterity", "US", "robotics"),
    Board("Path Robotics", "greenhouse", "pathrobotics", "US", "robotics"),
    Board("Bright Machines", "lever", "brightmachines", "US", "robotics"),
    Board("Carbon Robotics", "ashby", "carbon-robotics", "US", "robotics"),
    Board("Gecko Robotics", "ashby", "gecko-robotics", "US", "robotics"),
    Board("Symbotic", "none", "", "US", "automation"),
    Board("Berkshire Grey", "none", "", "US", "automation"),
    # --- United States: mobility / aerospace / space ---
    Board("Zoox", "lever", "zoox", "US", "mobility"),
    Board("Nuro", "greenhouse", "nuro", "US", "mobility"),
    Board("Rivian", "none", "", "US", "mobility"),
    Board("Anduril", "greenhouse", "andurilindustries", "US", "mobility"),
    Board("Relativity Space", "greenhouse", "relativity", "US", "mobility"),
    Board("Astrobotic", "none", "", "US", "mobility"),
    # --- Asia-Pacific ---
    Board("Dyson", "none", "", "SG", "automation"),
    Board("Grab", "smartrecruiters", "grab", "SG", "automation"),
    Board("Sea / Garena", "none", "", "SG", "automation"),
    Board("Woven by Toyota", "lever", "woven-by-toyota", "JP", "mobility"),
    Board("Rapyuta Robotics", "none", "", "JP", "robotics"),
    Board("Preferred Networks", "none", "", "JP", "robotics"),
    Board("Mujin", "none", "", "JP", "robotics"),
    Board("Telexistence", "none", "", "JP", "robotics"),
    Board("GreyOrange", "none", "", "IN", "robotics"),
    Board("Ati Motors", "none", "", "IN", "robotics"),
    Board("Rebellions", "none", "", "KR", "robotics"),
)


# --------------------------------------------------------------------------
# USAJOBS — official US federal API
# --------------------------------------------------------------------------

class USAJobsProvider:
    """US Office of Personnel Management job search API.

    Free key from https://developer.usajobs.gov/apirequest — arrives by email.

    The single most common failure is the User-Agent header: USAJOBS expects
    your REGISTERED EMAIL ADDRESS there, not a browser string. A browser-style
    User-Agent returns 401 even with a valid key.
    """

    name = "usajobs"
    URL = "https://data.usajobs.gov/api/Search"

    def __init__(self, api_key: str | None = None, email: str | None = None, rpm: int = 30):
        self.api_key = api_key or os.environ.get("USAJOBS_API_KEY")
        self.email = email or os.environ.get("USAJOBS_EMAIL")
        if not self.api_key or not self.email:
            raise SystemExit(
                "USAJOBS needs two environment variables:\n"
                "  USAJOBS_API_KEY  — the key emailed to you\n"
                "  USAJOBS_EMAIL    — the address you registered with\n"
                "Request a free key at https://developer.usajobs.gov/apirequest"
            )
        self.session = requests.Session()
        self.session.headers.update({
            "Host": "data.usajobs.gov",
            "User-Agent": self.email,        # deliberately the email, see docstring
            "Authorization-Key": self.api_key,
        })
        self.limiter = RateLimiter(rpm)
        self.last_total = 0

    def search(self, field: str, pages: int = 2, location: str = "",
               entry_level: bool = True, on_log=None) -> list[Job]:
        out: list[Job] = []
        for page in range(1, pages + 1):
            self.limiter.wait()
            params = {
                "Keyword": field,
                "ResultsPerPage": "100",
                "Page": str(page),
                "Fields": "Full",
                "SortField": "OpenDate",
                "SortDirection": "Desc",
            }
            if location:
                params["LocationName"] = location
            if entry_level:
                # GS-05..GS-09 and equivalent cover most new-graduate federal roles.
                params["PayGradeLow"] = "05"
                params["PayGradeHigh"] = "12"
            resp = request_with_retry(self.session, "GET", self.URL, params=params)
            payload = resp.json()
            result = payload.get("SearchResult") or {}
            items = result.get("SearchResultItems") or []
            self.last_total = result.get("SearchResultCountAll", 0)
            msg = f"[usajobs] {field} page {page}: {len(items)} of {self.last_total}"
            print(msg, file=sys.stderr)
            if on_log:
                on_log(msg)
            for item in items:
                job = self._to_job(item)
                if job:
                    out.append(job)
            if len(items) < 100:
                break
        return out

    @staticmethod
    def _to_job(item: dict) -> Job | None:
        d = item.get("MatchedObjectDescriptor") or {}
        title = d.get("PositionTitle") or ""
        if not title:
            return None
        org = d.get("OrganizationName") or d.get("DepartmentName") or ""
        locs = d.get("PositionLocation") or []
        loc = "; ".join(
            x.get("LocationName", "") for x in locs[:3] if isinstance(x, dict)
        ) or (d.get("PositionLocationDisplay") or "")

        remuneration = (d.get("PositionRemuneration") or [{}])[0]
        try:
            smin = float(remuneration.get("MinimumRange") or 0) or None
            smax = float(remuneration.get("MaximumRange") or 0) or None
        except (TypeError, ValueError):
            smin = smax = None

        summary = ((d.get("UserArea") or {}).get("Details") or {}).get("JobSummary", "")
        sched = d.get("PositionSchedule") or []
        sched_name = sched[0].get("Name", "") if sched and isinstance(sched[0], dict) else ""

        return Job(
            job_id=f"usajobs-{item.get('MatchedObjectId') or d.get('PositionID')}",
            title=title,
            company=org,
            location=loc,
            url=d.get("PositionURI") or "",
            posted_at=(d.get("PublicationStartDate") or "")[:19],
            employment_type=sched_name or "federal",
            salary_min=smin,
            salary_max=smax,
            salary_currency=remuneration.get("RateIntervalCode", "") and "USD",
            description=re.sub(r"<[^>]+>", " ", str(summary))[:DESC_LIMIT],
            source="usajobs",
        )


# --------------------------------------------------------------------------
# Adzuna — US + Asia-Pacific aggregator
# --------------------------------------------------------------------------

class AdzunaProvider:
    """Adzuna public API. Free tier at https://developer.adzuna.com/

    US / Asia-Pacific countries here: us, in, sg, au, nz (Adzuna has no Japan
    service: /jobs/jp/ returns 404, checked 2026-09-30), plus the European
    countries in ADZUNA_EUROPE, which the app shows under
    Job boards.
    """

    name = "adzuna"
    URL = "https://api.adzuna.com/v1/api/jobs/{country}/search/{page}"
    US_ASIA = {"us": "United States", "in": "India", "sg": "Singapore",
               "au": "Australia", "nz": "New Zealand"}
    COUNTRIES = tuple(US_ASIA) + tuple(ADZUNA_EUROPE)

    def __init__(self, app_id: str | None = None, app_key: str | None = None, rpm: int = 25):
        self.app_id = app_id or os.environ.get("ADZUNA_APP_ID")
        self.app_key = app_key or os.environ.get("ADZUNA_APP_KEY")
        if not self.app_id or not self.app_key:
            raise SystemExit(
                "Adzuna needs ADZUNA_APP_ID and ADZUNA_APP_KEY.\n"
                "Free registration: https://developer.adzuna.com/"
            )
        self.session = requests.Session()
        self.limiter = RateLimiter(rpm)
        self.last_total = 0

    def search(self, field: str, country: str = "us", pages: int = 2,
               max_days_old: int = 30, on_log=None, where: str = "",
               distance_km: int = 0, any_of: str = "") -> list[Job]:
        """`field`: every word must appear. `any_of`: at least one of these
        words must (Adzuna's what_or), e.g. field "Werkstudent" and any_of
        "Mechatronik Robotik"."""
        country = country.lower()
        if country not in self.COUNTRIES:
            raise ValueError(f"Adzuna does not serve '{country}'. "
                             f"Available: {', '.join(self.COUNTRIES)}")
        out: list[Job] = []
        for page in range(1, pages + 1):
            self.limiter.wait()
            params = {
                "app_id": self.app_id,
                "app_key": self.app_key,
                "results_per_page": 50,
                "what": field,
                "max_days_old": max_days_old,
                "content-type": "application/json",
            }
            if any_of:
                params["what_or"] = any_of
            if not field:
                params.pop("what")
            if where:
                params["where"] = where
                if distance_km:
                    params["distance"] = distance_km
            url = self.URL.format(country=country, page=page)
            payload = request_with_retry(self.session, "GET", url, params=params).json()
            results = payload.get("results") or []
            self.last_total = payload.get("count", 0)
            label = " + any of ".join(x for x in (field, any_of) if x)
            msg = f"[adzuna:{country}] {label} page {page}: {len(results)} of {self.last_total}"
            print(msg, file=sys.stderr)
            if on_log:
                on_log(msg)
            for r in results:
                out.append(self._to_job(r, country))
            if len(results) < 50:
                break
        return out

    @staticmethod
    def _to_job(r: dict, country: str) -> Job:
        company = (r.get("company") or {}).get("display_name", "")
        loc = (r.get("location") or {}).get("display_name", "") or country.upper()
        return Job(
            job_id=f"adzuna-{country}-{r.get('id')}",
            title=r.get("title") or "",
            company=company,
            location=loc,
            url=r.get("redirect_url") or "",
            posted_at=(r.get("created") or "")[:19],
            employment_type=r.get("contract_time") or "",
            salary_min=r.get("salary_min"),
            salary_max=r.get("salary_max"),
            description=re.sub(r"<[^>]+>", " ", r.get("description") or "")[:DESC_LIMIT],
            source=f"adzuna:{country}",
        )


# --------------------------------------------------------------------------
# MyCareersFuture — Singapore, keyless
# --------------------------------------------------------------------------

class MyCareersFutureProvider:
    """Singapore's national job portal.

    The JSON service is public and needs no key, but it is not formally
    documented, and the host has moved at least once (api1.mycareersfuture.sg
    -> api.mycareersfuture.gov.sg). So this probes known shapes in order and
    reports exactly which one worked, rather than failing silently.
    """

    name = "mcf"
    ATTEMPTS = (
        ("POST", "https://api.mycareersfuture.gov.sg/v2/search"),
        ("GET", "https://api.mycareersfuture.gov.sg/v2/jobs"),
        ("GET", "https://api1.mycareersfuture.sg/v2/jobs"),
    )

    def __init__(self, rpm: int = 30):
        self.session = requests.Session()
        self.session.headers.update({
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "Mozilla/5.0 (compatible; us-asia-jobs/1.0)",
            "Origin": "https://www.mycareersfuture.gov.sg",
            "Referer": "https://www.mycareersfuture.gov.sg/",
        })
        self.limiter = RateLimiter(rpm)
        self.session_id = uuid.uuid4().hex
        self.working: tuple[str, str] | None = None
        self.last_total = 0

    def search(self, field: str, pages: int = 2, on_log=None) -> list[Job]:
        out: list[Job] = []
        attempts = (self.working,) if self.working else self.ATTEMPTS
        for page in range(pages):
            self.limiter.wait()
            payload = None
            for method, url in attempts:
                try:
                    if method == "POST":
                        body = {
                            "search": field,
                            "sessionId": self.session_id,
                            "sortBy": ["new_posting_date"],
                        }
                        resp = request_with_retry(
                            self.session, "POST", url, json=body,
                            params={"limit": 100, "page": page}, tries=2)
                    else:
                        resp = request_with_retry(
                            self.session, "GET", url, tries=2,
                            params={"search": field, "limit": 100, "page": page})
                    payload = resp.json()
                    if self.working is None:
                        self.working = (method, url)
                        msg = f"[mcf] using {method} {url}"
                        print(msg, file=sys.stderr)
                        if on_log:
                            on_log(msg)
                    break
                except Exception as exc:
                    if on_log:
                        on_log(f"[mcf] {method} {url} failed: {exc}")
                    continue
            if payload is None:
                raise RuntimeError(
                    "No MyCareersFuture endpoint responded. The service may have moved — "
                    "open mycareersfuture.gov.sg, check the Network tab for the search "
                    "request, and add its URL to MyCareersFutureProvider.ATTEMPTS."
                )
            results = payload.get("results") or payload.get("jobs") or []
            self.last_total = payload.get("total", len(results))
            msg = f"[mcf] {field} page {page + 1}: {len(results)} of {self.last_total}"
            print(msg, file=sys.stderr)
            if on_log:
                on_log(msg)
            for r in results:
                job = self._to_job(r)
                # Search results carry no description (all 83 Singapore jobs in the
                # database had none, 2026-10-21); the job's own page has it. Only for
                # titles the filters would keep, so a search costs a few requests more.
                if not job.description and MECHATRONICS_MARKERS.search(job.title) \
                        and not SENIOR_MARKERS.search(job.title):
                    job.description = self._details(r.get("uuid") or "", on_log)
                out.append(job)
            if len(results) < 100:
                break
        return out

    DETAIL_URL = "https://api.mycareersfuture.gov.sg/v2/jobs/{}"

    def _details(self, uuid_: str, on_log=None) -> str:
        """The job's full description from its own page, as plain text."""
        if not uuid_:
            return ""
        self.limiter.wait()
        try:
            resp = request_with_retry(self.session, "GET", self.DETAIL_URL.format(uuid_), tries=2)
            return _html_lines(resp.json().get("description") or "")[:DESC_LIMIT]
        except Exception as exc:  # noqa: BLE001 - the job is kept without it
            if on_log:
                on_log(f"[mcf] description for {uuid_} failed: {exc}")
            return ""

    @staticmethod
    def _to_job(r: dict) -> Job:
        posting = r.get("metadata") or {}
        company = (r.get("postedCompany") or r.get("hiringCompany") or {})
        cname = company.get("name", "") if isinstance(company, dict) else ""
        salary = r.get("salary") or {}
        addr = (r.get("address") or {})
        loc = addr.get("district") or addr.get("region") or "Singapore"
        if isinstance(loc, dict):
            loc = loc.get("region") or loc.get("name") or "Singapore"
        uuid_ = r.get("uuid") or r.get("id") or ""
        emp = r.get("employmentTypes") or []
        emp_name = emp[0].get("employmentType", "") if emp and isinstance(emp[0], dict) else ""
        return Job(
            job_id=f"mcf-{uuid_}",
            title=r.get("title") or "",
            company=cname,
            location=str(loc),
            url=f"https://www.mycareersfuture.gov.sg/job/{uuid_}",
            posted_at=(posting.get("newPostingDate") or posting.get("originalPostingDate") or "")[:19],
            employment_type=emp_name,
            salary_min=salary.get("minimum"),
            salary_max=salary.get("maximum"),
            salary_currency="SGD",
            description=re.sub(r"<[^>]+>", " ", r.get("description") or "")[:DESC_LIMIT],
            source="mcf",
        )


# --------------------------------------------------------------------------
# Relevance filters (used by the daily sweep and the app)
# --------------------------------------------------------------------------

def _keep(job: Job, strict: bool) -> tuple[bool, str]:
    blob = f"{job.title} {job.description[:800]}"
    if not MECHATRONICS_MARKERS.search(blob):
        return False, "not mechatronics/robotics"
    if SENIOR_MARKERS.search(job.title):
        return False, "senior title"
    if strict and not GRAD_MARKERS.search(blob):
        return False, "not explicitly entry-level"
    return True, ""


US_ASIA_COUNTRY_NAMES = {
    "US": "USA", "JP": "Japan", "SG": "Singapore", "IN": "India",
    "KR": "South Korea", "TW": "Taiwan", "CN": "China",
}


# ==========================================================================
# LinkedIn / Indeed / Glassdoor / ZipRecruiter through python-jobspy
# (was jobspy_provider.py until 2026-12-16)
#
# Keyword + location search across public job boards, for employers whose own
# board has no public API or has moved. Optional:
#     python job_sources.py install-jobspy
#     python job_sources.py search-jobspy "mechatronics" --location "Munich, Germany" --country-indeed Germany
# ==========================================================================

# Countries jobspy's Indeed/Glassdoor scraper recognizes (exact spelling it
# expects for `country_indeed`). Kept here so a plain location string like
# "Germany" can double as both `location` and `country_indeed` without the
# caller having to know the distinction.
INDEED_COUNTRIES = {
    "argentina", "australia", "austria", "bahrain", "belgium", "brazil",
    "canada", "chile", "china", "colombia", "costa rica", "czech republic",
    "denmark", "ecuador", "egypt", "finland", "france", "germany", "greece",
    "hong kong", "hungary", "india", "indonesia", "ireland", "israel",
    "italy", "japan", "kuwait", "luxembourg", "malaysia", "mexico",
    "morocco", "netherlands", "new zealand", "nigeria", "norway", "oman",
    "pakistan", "panama", "peru", "philippines", "poland", "portugal",
    "qatar", "romania", "saudi arabia", "singapore", "south africa",
    "south korea", "spain", "sweden", "switzerland", "taiwan", "thailand",
    "turkey", "ukraine", "united arab emirates", "uk", "usa", "uruguay",
    "venezuela", "vietnam",
}

DEFAULT_SITES = ("indeed", "linkedin", "zip_recruiter", "glassdoor")


class JobSpyProvider(Provider):
    """Adapts python-jobspy's scrape_jobs() to the Job/Provider interface."""

    name = "jobspy"

    def __init__(self, site_name=DEFAULT_SITES, country_indeed: str = "",
                 hours_old: int | None = None):
        try:
            # here, not at the top: jobspy brings pandas and took half the app's
            # import time, for a search that is rarely used (2026-12-16)
            from jobspy import scrape_jobs
        except ImportError:
            raise SystemExit(
                "python-jobspy is not installed. Run: python job_sources.py install-jobspy"
            ) from None
        self._scrape = scrape_jobs
        self.site_name = list(site_name)
        self.country_indeed = country_indeed
        self.hours_old = hours_old

    def search(self, query: str, location: str, pages: int, remote: bool) -> Iterator[Job]:
        country = self.country_indeed or (
            location if location.strip().lower() in INDEED_COUNTRIES else ""
        )
        sites = list(self.site_name)
        if not country and any(s in ("indeed", "glassdoor") for s in sites):
            print(
                f"[jobspy] no country_indeed given for location='{location}'; "
                "dropping indeed/glassdoor from this search (they require it)",
                file=sys.stderr,
            )
            sites = [s for s in sites if s not in ("indeed", "glassdoor")]
        if not sites:
            return
        kwargs = dict(
            site_name=sites,
            search_term=query,
            location=location,
            results_wanted=max(pages, 1) * 20,
        )
        if remote:
            kwargs["is_remote"] = True
        if country:
            kwargs["country_indeed"] = country
        if self.hours_old:
            kwargs["hours_old"] = self.hours_old
        if "linkedin" in sites:
            # LinkedIn search results carry no description; without this, all 22
            # LinkedIn jobs in the database had an empty one, so the CV generator
            # had only the title to go on (2026-10-21). One extra request per job.
            kwargs["linkedin_fetch_description"] = True
        print(f"[jobspy] {sites} '{query}' in '{location}'…", file=sys.stderr)
        df = self._scrape(**kwargs)
        for _, row in df.iterrows():
            yield self._to_job(row)

    @staticmethod
    def _to_job(row) -> Job:
        def s(key: str, default: str = "") -> str:
            v = row.get(key)
            if v is None or (isinstance(v, float) and math.isnan(v)):
                return default
            return str(v)

        def num(key: str):
            v = row.get(key)
            if v is None or (isinstance(v, float) and math.isnan(v)):
                return None
            return v

        title = s("title")
        company = s("company") or employer_from_text(s("description"))
        loc = s("location")
        site = s("site", "jobspy")
        posted = row.get("date_posted")
        posted_s = posted.isoformat() if hasattr(posted, "isoformat") else s("date_posted")
        return Job(
            job_id=f"jobspy-{site}-{s('id') or Job.make_id(company, title, loc)}",
            title=title,
            company=company,
            location=loc,
            url=s("job_url_direct") or s("job_url"),
            posted_at=posted_s,
            employment_type=s("job_type"),
            remote=bool(row.get("is_remote")),
            salary_min=num("min_amount"),
            salary_max=num("max_amount"),
            salary_currency=s("currency"),
            description=s("description")[:DESC_LIMIT],
            source=f"jobspy:{site}",
        )


PROVIDERS["jobspy"] = JobSpyProvider


# python-jobspy pins numpy==1.26.3, which has no prebuilt wheel for Python 3.13+, so a
# plain pip install compiles numpy and fails without a C compiler. Its other
# dependencies are installed first, then jobspy itself with --no-deps.
JOBSPY_DEPS = [
    "numpy", "pandas", "requests", "beautifulsoup4", "pydantic",
    "tls-client", "markdownify", "regex",
]


def pip(*args: str) -> None:
    cmd = [sys.executable, "-m", "pip", *args]
    print(f"$ {' '.join(cmd)}")
    subprocess.run(cmd, check=True)


def install_jobspy() -> None:
    pip("install", "-U", *JOBSPY_DEPS)
    pip("install", "--no-deps", "-U", "python-jobspy")
    try:
        import jobspy  # noqa: F401
    except ImportError as exc:
        print(f"\ninstalled, but 'import jobspy' still fails: {exc}", file=sys.stderr)
        sys.exit(1)
    print("\npython-jobspy installed and importable.")


def cmd_search(args) -> None:
    provider = JobSpyProvider(
        site_name=[s.strip() for s in args.sites.split(",") if s.strip()],
        country_indeed=args.country_indeed,
        hours_old=args.hours_old,
    )
    store = Store(args.db)
    new = seen = 0
    for job in provider.search(args.query, args.location, args.pages, args.remote):
        seen += 1
        if store.upsert(job):
            new += 1
            print(f"  + [{job.source}] {job.title} — {job.company} ({job.location})")
    print(f"\n{seen} results · {new} new · saved to {args.db}")


def main() -> None:
    p = argparse.ArgumentParser(description="LinkedIn / Indeed search through python-jobspy")
    p.add_argument("--db", default="jobs.db")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("search-jobspy", help="keyword+location search across job boards")
    s.add_argument("query")
    s.add_argument("--location", default="")
    s.add_argument("--country-indeed", default="",
                   help="required for indeed/glassdoor, e.g. Germany, USA, Japan")
    s.add_argument("--sites", default=",".join(DEFAULT_SITES),
                   help="comma-separated: indeed,linkedin,zip_recruiter,glassdoor,google,bayt,naukri")
    s.add_argument("--pages", type=int, default=1, help="each page ≈ 20 results_wanted")
    s.add_argument("--hours-old", type=int, default=0)
    s.add_argument("--remote", action="store_true")
    s.set_defaults(func=cmd_search)

    i = sub.add_parser("install-jobspy", help="install python-jobspy without building numpy")
    i.set_defaults(func=lambda _args: install_jobspy())

    args = p.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
