#!/usr/bin/env python3
"""
eu_student_jobs.py — European student / entry-level job targeting.

Extends linkedin_jobs.py with:
  * localised student search terms per country (Werkstudent, alternance, stage...)
  * a free EURES provider (European Commission, no API key needed)
  * a classifier that tags roles as internship / working-student / graduate / thesis
  * filters that drop senior roles that leak into student queries
"""

from __future__ import annotations

import re
import sys
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from urllib.parse import quote

import requests

from linkedin_jobs import (
    DESC_LIMIT,
    Job,
    Provider,
    PROVIDERS,
    RateLimiter,
    request_with_retry,
)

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
# Adzuna in Europe (the provider itself is AdzunaProvider in us_asia_jobs.py)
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
