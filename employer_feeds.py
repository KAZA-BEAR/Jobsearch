"""
employer_feeds.py — employers' own listings, new-company radar and open-ended discovery.

One section per former module (merged on 2026-12-08):

[employer_feeds.py]
    job sources that read an employer's or agency's own listings.

    Four keyless sources, one section each (each was its own module until 2026-11-09):

      Arbeitsagentur — Bundesagentur für Arbeit (Federal Employment Agency) job search.

      Germany's largest job database, including many employers that never post on
      LinkedIn or run their own ATS board. The API behind arbeitsagentur.de/jobsuche
      is public; its client id is the fixed string "jobboerse-jobsuche" (documented
      at https://github.com/bundesAPI/jobsuche-api, not a personal key).

      Useful filters the other providers don't have:
        * radius search around a town (umkreis, km)
        * offer type: Arbeit / Ausbildung-Duales Studium / Praktikum-Trainee
        * working time incl. part-time (Werkstudent jobs are usually "tz")
        * published within the last N days (veroeffentlichtseit, 0-100)

      The search endpoint returns no description, so the provider fetches the detail
      record for the first `details` hits: that text feeds the fit score and the
      German-language check.

      Personio — jobs from employers that recruit through Personio.

      Personio is the dominant HR system of German Mittelstand firms and startups,
      including many robotics companies with no Greenhouse/Lever board. Every
      Personio customer that enabled it publishes a keyless XML feed at
          https://{slug}.jobs.personio.de/xml   (or .personio.com)
      (https://support.personio.de/hc/en-us/articles/207576365).

      A 307 redirect to personio.com means the slug is wrong or the company does not
      use Personio. Find a company's slug from its careers page link
      ("xyz.jobs.personio.de") and add it to COMPANIES or pass it on the command line.

      Workday — jobs from employers whose careers site runs on Workday.

      Most large manufacturers (ZEISS, Airbus, ASML, NXP, ...) recruit on Workday,
      which none of the Greenhouse/Lever/SmartRecruiters pollers can reach. Every
      Workday careers site is backed by the same public, keyless JSON endpoint the
      site itself calls:

          POST https://{tenant}.{wd}.myworkdayjobs.com/wday/cxs/{tenant}/{site}/jobs
               {"appliedFacets": {}, "limit": 20, "offset": 0, "searchText": "..."}
          GET  https://{tenant}.{wd}.myworkdayjobs.com/wday/cxs/{tenant}/{site}{externalPath}

      The {site} part is case-sensitive and differs per company, so it can't be
      guessed reliably (a wrong one returns HTTP 422). Paste the careers URL instead:
      parse_url() reads tenant/wd/site from any myworkdayjobs.com link, e.g.
          https://zeissgroup.wd3.myworkdayjobs.com/en-US/External/job/...

      Research — research institutes and universities: HiWi, thesis, PhD.

      Public research employers rarely use commercial job boards. Each source here
      is the institute's own feed:

        fraunhofer  Fraunhofer-Gesellschaft (76 institutes). SAP SuccessFactors
                    RSS with server-side keyword search.
        dlr         German Aerospace Center, incl. the Institute of Robotics and
                    Mechatronics (Oberpfaffenhofen). Same RSS format.
        mpg         Max Planck Society. RSS of all openings; keyword-filtered here.
        thd         Technische Hochschule Deggendorf (your university). Parsed
                    from the public job listing page.

[company_radar.py]
    find new companies and startups hiring in each market.

    There is no single open registry covering EU + US + Asia, so this uses three
    complementary signals:

      1. FUNDING (US)     SEC EDGAR Form D. Every US company raising private capital
                          files one, with issuer name, amount and industry. Official,
                          keyless, indexed within 60s of filing.
                          https://efts.sec.gov/LATEST/search-index

      2. EMERGENCE (all)  New employers appearing in your own job database. Works for
                          every market with no extra dependency: a company that shows
                          up hiring for the first time is new *to you*, which is the
                          signal that actually matters.

      3. CONFIRMATION     Given a company name, probe the five ATS providers for a
                          public job board. A hit means they're actively hiring and
                          can be added to the monitored board list permanently.

[discover_jobs.py]
    open-ended discovery of employers you don't know yet.

    Fixed source lists only find the employers you already know about. This module
    finds new companies, startups and research groups, then reads their own job
    boards. Every source is public and keyless:

      crawl     Common Crawl's URL index (index.commoncrawl.org) lists every
                Personio, Greenhouse, Ashby, Recruitee and Workable board it has
                crawled: thousands of employers, most of them small. Each run reads
                a batch of boards it has not seen yet and keeps the ones hiring in
                your field; those are re-read on every later run. The same trick is
                used by open projects such as danki1337/startups-board and
                O-Marsters-1997/job-scraper. (Lever blocks Common Crawl, so it is
                only reached through the career-page detector.)
      yc        Y Combinator's company directory via the yc-oss open mirror:
                hardware / robotics / industrial startups in your region.
      wikidata  Wikidata (CC0): companies in engineering, automation, robotics,
                automotive and aerospace industries, plus research institutes,
                that list a website.
      sites     Your own list of URLs: company, startup or lab home pages.
      hn        Hacker News "Ask HN: Who is hiring?" for this month (Algolia API):
                mostly startups, often posted by the founders.

    yc, wikidata and sites go through a career-page detector: read the home page,
    follow a careers / Karriere link, then look for a job-board link (Personio,
    Greenhouse, Lever, Ashby, Recruitee, Workable, SmartRecruiters) or schema.org
    JobPosting data. robots.txt is honoured, and every lookup is cached in the data
    folder so later runs only look at what is new or stale.
"""

from __future__ import annotations

import base64
import html
import json
import random
import re
import sqlite3
import sys
import threading
import time
import urllib.robotparser
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, asdict, field
from datetime import datetime, timedelta, timezone
from hashlib import sha1
from pathlib import Path
from urllib.parse import quote, unquote, urljoin, urlparse

import requests

from job_sources import APPRENTICESHIP, EU_FIELD_MARKERS, EU_FIELD_STRONG
from linkedin_jobs import (
    DESC_LIMIT,
    Job,
    RateLimiter,
    request_with_retry,
    parse_posted,
    Store,
    data_dir,
)
from job_sources import ATS_ENDPOINTS, BOARDS


# ==========================================================================
# was employer_feeds.py until 2026-12-08
# ==========================================================================

# ==========================================================================
# Bundesagentur für Arbeit (Arbeitsagentur) job search
# ==========================================================================

BASE = "https://rest.arbeitsagentur.de/jobboerse/jobsuche-service"
SEARCH = BASE + "/pc/v6/jobs"
DETAIL = BASE + "/pc/v4/jobdetails/{b64}"
PUBLIC_URL = "https://www.arbeitsagentur.de/jobsuche/jobdetail/{refnr}"
CLIENT_ID = "jobboerse-jobsuche"

OFFER_TYPES = {          # angebotsart
    "arbeit": 1,         # regular employment (includes Werkstudent jobs)
    "ausbildung": 4,     # apprenticeship / duales Studium
    "praktikum": 34,     # internship / trainee
}
WORK_TIME = {            # arbeitszeit
    "vollzeit": "vz", "teilzeit": "tz", "schicht": "snw", "homeoffice": "ho", "minijob": "mj",
}


class BAJobsucheProvider:
    name = "ba"

    def __init__(self, rpm: int = 40):
        self.session = requests.Session()
        self.session.headers.update({
            "X-API-Key": CLIENT_ID,
            "Accept": "application/json",
            "User-Agent": "Jobsuche/2.9.2 (de.arbeitsagentur.jobboerse; build:1077; iOS 15.1.0) Alamofire/5.4.4",
        })
        self.limiter = RateLimiter(rpm)
        self.last_total = 0

    def search(self, query: str, where: str = "", radius: int = 50, offer: str = "",
               work_time: str = "", days: int = 0, pages: int = 2, per_page: int = 50,
               details: int = 40, on_log=None, cancelled=None, cached=None) -> list[Job]:
        """Raises on network failure; callers decide how to surface it.

        cached(job_id) -> str | None lets the caller supply a description it
        already stored, skipping that detail request.
        """
        out: list[Job] = []
        for page in range(1, pages + 1):
            if cancelled is not None and cancelled.is_set():
                break
            params: dict = {"was": query, "page": page, "size": per_page}
            if where:
                params["wo"] = where
                params["umkreis"] = radius
            if offer:
                params["angebotsart"] = OFFER_TYPES.get(offer, offer)
            if work_time:
                params["arbeitszeit"] = WORK_TIME.get(work_time, work_time)
            if days:
                params["veroeffentlichtseit"] = max(0, min(int(days), 100))
            self.limiter.wait()
            resp = request_with_retry(self.session, "GET", SEARCH, params=params)
            data = resp.json()
            rows = data.get("stellenangebote") or data.get("ergebnisliste") or []
            self.last_total = int(data.get("maxErgebnisse") or 0)
            msg = (f"[ba] '{query}'{' @ ' + where if where else ''} page {page}: "
                   f"{len(rows)} of {self.last_total}")
            print(msg, file=sys.stderr)
            if on_log:
                on_log(msg)
            out.extend(self._to_job(r) for r in rows)
            if len(rows) < per_page:
                break

        fetched = 0
        for job in out:
            if cancelled is not None and cancelled.is_set():
                break
            known = cached(job.job_id) if cached else None
            if known:
                job.description = known
            elif fetched < details:
                self._fill_description(job)
                fetched += 1
        return out

    def _fill_description(self, job: Job) -> None:
        refnr = job.job_id.removeprefix("ba-")
        b64 = base64.b64encode(refnr.encode()).decode()
        self.limiter.wait()
        try:
            resp = self.session.get(DETAIL.format(b64=b64), timeout=20)
            if resp.status_code != 200:
                return
            d = resp.json()
        except (requests.RequestException, ValueError):
            return
        job.description = (d.get("stellenangebotsBeschreibung") or job.description)[:DESC_LIMIT]

    @staticmethod
    def _to_job(r: dict) -> Job:
        refnr = r.get("refnr") or r.get("referenznummer") or ""
        locs = r.get("stellenlokationen") or []
        if locs:
            addr = (locs[0].get("adresse") or {})
        else:
            addr = r.get("arbeitsort") or {}
        loc = ", ".join(x for x in (addr.get("ort"), addr.get("region"), "DE") if x)
        if len(locs) > 1:
            loc += f" (+{len(locs) - 1} more)"
        kind = {"ARBEIT": "job", "AUSBILDUNG": "ausbildung",
                "PRAKTIKUM_TRAINEE": "internship"}.get(r.get("stellenangebotsart", ""), "")
        if r.get("arbeitszeitVollzeit") is False and any(
                r.get(k) for k in ("arbeitszeitTeilzeitFlexibel", "arbeitszeitTeilzeitVormittag",
                                   "arbeitszeitTeilzeitNachmittag", "arbeitszeitTeilzeitAbend")):
            kind = (kind + " · part-time").strip(" ·")
        berufe = ", ".join(r.get("alleBerufe") or [r.get("hauptberuf") or r.get("beruf") or ""])
        salary_min = r.get("gehaltsspanneVon")
        salary_max = r.get("gehaltsspanneBis")
        return Job(
            job_id=f"ba-{refnr}",
            title=r.get("stellenangebotsTitel") or r.get("titel") or "",
            company=r.get("firma") or r.get("arbeitgeber") or "",
            location=loc,
            url=r.get("externeURL") or PUBLIC_URL.format(refnr=quote(refnr, safe="")),
            posted_at=r.get("datumErsteVeroeffentlichung") or r.get("aktuelleVeroeffentlichungsdatum") or "",
            employment_type=kind,
            remote=bool(r.get("homeofficemoeglich")),
            salary_min=float(salary_min) if salary_min else None,
            salary_max=float(salary_max) if salary_max else None,
            salary_currency="EUR" if salary_min else "",
            description=f"Berufe: {berufe}" if berufe else "",
            source="ba",
        )


# ==========================================================================
# Personio career feeds
# ==========================================================================

@dataclass(frozen=True)
class PersonioCompany:
    company: str
    slug: str
    country: str = "DE"
    tier: str = "robotics"


# Verified to serve a live Personio feed (Sep 2026). A feed with 0 open roles
# is still valid: the company can post again at any time.
COMPANIES: tuple[PersonioCompany, ...] = (
    PersonioCompany("Magazino", "magazino", "DE", "robotics"),
    PersonioCompany("Franka Robotics", "franka-robotics", "DE", "robotics"),
    PersonioCompany("NEURA Robotics", "neura-robotics", "DE", "robotics"),
    PersonioCompany("sewts", "sewts", "DE", "robotics"),
    PersonioCompany("Wandelbots", "wandelbots", "DE", "robotics"),
    PersonioCompany("Blickfeld", "blickfeld", "DE", "mobility"),
    PersonioCompany("Micropsi Industries", "micropsi-industries", "DE", "robotics"),
    PersonioCompany("Quantum Systems", "quantum-systems", "DE", "mobility"),
    PersonioCompany("KONUX", "konux", "DE", "automation"),
    PersonioCompany("tado", "tado", "DE", "automation"),
)

HOSTS = ("https://{slug}.jobs.personio.de", "https://{slug}.jobs.personio.com")


class PersonioFeeds:
    name = "personio"

    def __init__(self, rpm: int = 60, language: str = "en"):
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": "Mozilla/5.0 (compatible; jobsearch/1.0)"})
        self.limiter = RateLimiter(rpm)
        self.language = language

    def fetch(self, c: PersonioCompany) -> list[Job] | None:
        """Jobs for one company, or None if it has no Personio feed."""
        for host in HOSTS:
            base = host.format(slug=c.slug)
            self.limiter.wait()
            try:
                resp = self.session.get(f"{base}/xml", params={"language": self.language},
                                        timeout=20, allow_redirects=False)
            except requests.RequestException as exc:
                print(f"  ! {c.company}: {exc}", file=sys.stderr)
                continue
            if resp.status_code != 200 or b"<workzag-jobs" not in resp.content[:400]:
                continue
            jobs = self._parse(c, base, resp.content)
            if any(not j.description for j in jobs):
                self._fill_descriptions(c, base, jobs)
            return jobs
        return None

    def _fill_descriptions(self, c: PersonioCompany, base: str, jobs: list[Job]) -> None:
        """An ad written only in German is in the English feed with its title but no
        text (16 Personio jobs had empty descriptions, 2026-10-21); the feed in the
        company's own language has it."""
        self.limiter.wait()
        try:
            resp = self.session.get(f"{base}/xml", timeout=20, allow_redirects=False)
        except requests.RequestException:
            return
        if resp.status_code != 200 or b"<workzag-jobs" not in resp.content[:400]:
            return
        own = {j.job_id: j.description for j in self._parse(c, base, resp.content)}
        for j in jobs:
            if not j.description:
                j.description = own.get(j.job_id, "")

    @staticmethod
    def _parse(c: PersonioCompany, base: str, xml_bytes: bytes) -> list[Job]:
        root = ET.fromstring(xml_bytes)
        out = []
        for pos in root.findall("position"):
            def t(tag: str) -> str:
                el = pos.find(tag)
                return (el.text or "").strip() if el is not None and el.text else ""

            pid = t("id")
            parts = []
            for jd in pos.findall("jobDescriptions/jobDescription"):
                name = (jd.findtext("name") or "").strip()
                val = jd.findtext("value") or ""
                val = html.unescape(re.sub(r"<[^>]+>", " ", val))
                parts.append(f"{name}: {val}")
            desc = re.sub(r"\s+", " ", " ".join(parts)).strip()
            offices = [o.text.strip() for o in pos.findall("additionalOffices/office") if o.text]
            loc = ", ".join([x for x in [t("office"), *offices] if x]) or c.country
            seniority = t("seniority")
            etype = " · ".join(x for x in (t("employmentType"), seniority, t("schedule")) if x)
            out.append(Job(
                job_id=f"personio-{c.slug}-{pid}",
                title=t("name"),
                company=c.company,
                location=f"{loc}, {c.country}" if c.country not in loc else loc,
                url=f"{base}/job/{pid}",
                posted_at=t("createdAt"),
                employment_type=etype,
                description=desc[:DESC_LIMIT],
                source="personio",
            ))
        return out


def slug_candidates(name: str) -> list[str]:
    base = re.sub(r"[^a-z0-9 -]+", "", name.lower())
    base = re.sub(r"\b(gmbh|ag|se|inc|ltd|co|kg)\b", "", base).strip()
    words = base.split()
    out = ["-".join(words), "".join(words), words[0] if words else ""]
    return [s for i, s in enumerate(out) if s and s not in out[:i]]


# ==========================================================================
# Workday career sites
# ==========================================================================

@dataclass(frozen=True)
class WorkdaySite:
    company: str
    tenant: str
    wd: str          # wd1 / wd3 / wd5 ... (data-centre shard)
    site: str

    @property
    def host(self) -> str:
        return f"https://{self.tenant}.{self.wd}.myworkdayjobs.com"

    @property
    def api(self) -> str:
        return f"{self.host}/wday/cxs/{self.tenant}/{self.site}"


# Verified against the live endpoint (Sep 2026).
SITES: tuple[WorkdaySite, ...] = (
    WorkdaySite("ZEISS", "zeissgroup", "wd3", "External"),
    WorkdaySite("Airbus", "ag", "wd3", "Airbus"),
    WorkdaySite("ASML", "asml", "wd3", "asmlext1"),
    WorkdaySite("NXP Semiconductors", "nxp", "wd3", "Careers"),
    WorkdaySite("Thales", "thales", "wd3", "Careers"),
    WorkdaySite("NVIDIA", "nvidia", "wd5", "NVIDIAExternalCareerSite"),
    WorkdaySite("Analog Devices", "analogdevices", "wd1", "External"),
    WorkdaySite("KLA", "kla", "wd1", "Search"),
)

_URL = re.compile(
    r"https?://(?P<tenant>[\w-]+)\.(?P<wd>wd\d+)\.myworkdayjobs\.com/"
    r"(?:wday/cxs/[\w-]+/)?(?:[a-z]{2}-[A-Z]{2}/)?(?P<site>[\w-]+)", re.IGNORECASE)


def parse_url(url: str, company: str = "") -> WorkdaySite:
    m = _URL.match(url.strip())
    if not m:
        raise ValueError(f"not a myworkdayjobs.com URL: {url}")
    if not company:
        known = {x.tenant: x.company for x in SITES}
        company = known.get(m["tenant"].lower(), m["tenant"])
    return WorkdaySite(company, m["tenant"].lower(), m["wd"].lower(), m["site"])


class WorkdayBoards:
    name = "workday"

    def __init__(self, rpm: int = 50):
        self.session = requests.Session()
        self.session.headers.update({
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "Mozilla/5.0 (compatible; jobsearch/1.0)",
        })
        self.limiter = RateLimiter(rpm)

    def _post(self, site: WorkdaySite, body: dict) -> dict:
        self.limiter.wait()
        resp = self.session.post(f"{site.api}/jobs", json=body, timeout=30)
        if resp.status_code == 422:
            raise ValueError(f"{site.company}: site name '{site.site}' is wrong (HTTP 422)")
        resp.raise_for_status()
        return resp.json()

    def _country_facet(self, site: WorkdaySite, country: str, search: str) -> dict:
        """Find the facet id for `country` (e.g. Germany) on this site, if any."""
        data = self._post(site, {"appliedFacets": {}, "limit": 1, "offset": 0,
                                 "searchText": search})
        want = country.lower()

        def walk(facets):
            for f in facets or []:
                param = f.get("facetParameter", "")
                for v in f.get("values") or []:
                    if "values" in v:          # nested group (locationMainGroup)
                        hit = walk([v])
                        if hit:
                            return hit
                    elif (v.get("descriptor") or "").lower() == want and "ountry" in param:
                        return {param: [v["id"]]}
            return None

        return walk(data.get("facets")) or {}

    def search(self, site: WorkdaySite, text: str = "", country: str = "",
               max_jobs: int = 100, details: int = 30, on_log=None, cancelled=None,
               cached=None) -> list[Job]:
        """cached(job_id) -> str | None supplies an already-stored description."""
        facets = self._country_facet(site, country, text) if country else {}
        if country and not facets and on_log:
            on_log(f"[workday] {site.company}: no '{country}' location filter; searching all")
        out: list[Job] = []
        offset, total = 0, None
        while offset < max_jobs:
            if cancelled is not None and cancelled.is_set():
                break
            data = self._post(site, {"appliedFacets": facets, "limit": 20,
                                     "offset": offset, "searchText": text})
            if total is None:
                total = int(data.get("total") or 0)
            rows = data.get("jobPostings") or []
            out.extend(self._to_job(site, r) for r in rows if r.get("externalPath"))
            offset += 20
            if len(rows) < 20 or offset >= total:
                break
        msg = f"[workday] {site.company} '{text}'{' · ' + country if country else ''}: {len(out)} of {total or 0}"
        print(msg, file=sys.stderr)
        if on_log:
            on_log(msg)
        fetched = 0
        for job in out:
            if cancelled is not None and cancelled.is_set():
                break
            known = cached(job.job_id) if cached else None
            # Only a real description: a job past the detail limit is stored with the
            # list's bullet fields, its requisition ID ("JR10443551"), which then
            # counted as known and was never fetched (8 jobs, 2026-10-21).
            if known and len(known) >= 200:
                job.description = known
            elif fetched < details:
                self._fill_detail(site, job)
                fetched += 1
        return out

    def _fill_detail(self, site: WorkdaySite, job: Job) -> None:
        path = job.url.split(f"/{site.site}", 1)[-1]
        self.limiter.wait()
        try:
            resp = self.session.get(f"{site.api}{path}", timeout=20)
            if resp.status_code != 200:
                return
            info = resp.json().get("jobPostingInfo") or {}
        except (requests.RequestException, ValueError):
            return
        text = html.unescape(re.sub(r"<[^>]+>", " ", info.get("jobDescription") or ""))
        job.description = re.sub(r"\s+", " ", text).strip()[:DESC_LIMIT]
        if info.get("startDate"):
            job.posted_at = info["startDate"]
        if info.get("location"):
            country = (info.get("country") or {}).get("descriptor", "")
            job.location = ", ".join(x for x in (info["location"], country) if x)
        if info.get("timeType"):
            job.employment_type = info["timeType"]

    @staticmethod
    def _to_job(site: WorkdaySite, r: dict) -> Job:
        path = r["externalPath"]
        posted = parse_posted(r.get("postedOn") or "")
        bullets = r.get("bulletFields") or []
        return Job(
            job_id=f"workday-{site.tenant}-{path.rsplit('_', 1)[-1]}",
            title=r.get("title") or "",
            company=site.company,
            location=r.get("locationsText") or "",
            url=f"{site.host}/{site.site}{path}",
            posted_at=posted.date().isoformat() if posted else "",
            employment_type=r.get("timeType") or "",
            description=" · ".join(str(b) for b in bullets),
            source="workday",
        )


# ==========================================================================
# Research institutes and universities
# ==========================================================================

SUCCESSFACTORS = {
    "fraunhofer": ("Fraunhofer", "https://jobs.fraunhofer.de/services/rss/job/"),
    "dlr": ("DLR", "https://jobs.dlr.de/services/rss/job/"),
}
MPG_RSS = "https://www.mpg.de/feeds/stellenangebote.rss"
THD_LIST = "https://www.th-deg.de/stellenanzeigen"
THD_BASE = "https://www.th-deg.de"

RESEARCH_SOURCES = {
    "fraunhofer": "Fraunhofer institutes",
    "dlr": "DLR (German Aerospace Center)",
    "mpg": "Max Planck institutes",
    "thd": "TH Deggendorf",
}

# SuccessFactors titles end with "(City, DE, 12345)" or "(City)".
_TITLE_LOC = re.compile(r"\s*\(([^()]*)\)\s*$")

KIND_MARKERS = (
    ("thesis", re.compile(r"(abschlussarbeit|masterarbeit|bachelorarbeit|thesis)", re.I)),
    ("hiwi", re.compile(r"(studentische|hilfskraft|hiwi|werkstudent|working student)", re.I)),
    ("internship", re.compile(r"(praktik|intern)", re.I)),
    ("phd", re.compile(r"(doktorand|promotion|phd|doctoral)", re.I)),
)


def _kind(title: str) -> str:
    for label, pat in KIND_MARKERS:
        if pat.search(title):
            return label
    return "research"


def _iso(rfc822: str) -> str:
    dt = parse_posted(rfc822)
    return dt.isoformat(timespec="seconds") if dt else ""


def _clean(text: str) -> str:
    text = html.unescape(re.sub(r"<[^>]+>", " ", text or ""))
    return re.sub(r"\s+", " ", text).strip()


def _job_posting(page: str) -> dict:
    """The schema.org JobPosting a job page embeds as JSON-LD, or {}."""
    for m in re.finditer(r'<script[^>]+application/ld\+json[^>]*>(.*?)</script>', page, re.S):
        try:
            data = json.loads(m.group(1))
        except ValueError:
            continue
        for d in data if isinstance(data, list) else [data]:
            if isinstance(d, dict) and d.get("@type") == "JobPosting":
                return d
    return {}


def _text(raw: str) -> str:
    """HTML to plain text, one line per paragraph or list item."""
    text = re.sub(r"(?i)<\s*(br|/p|/li|/h\d|/div)\b[^>]*>", "\n", html.unescape(raw or ""))
    text = html.unescape(re.sub(r"<[^>]+>", " ", text))
    return "\n".join(" ".join(l.split()) for l in text.splitlines() if l.strip())


class ResearchFeeds:
    name = "research"

    def __init__(self, rpm: int = 30):
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": "Mozilla/5.0 (compatible; jobsearch/1.0)"})
        self.limiter = RateLimiter(rpm)

    def search(self, source: str, keywords: str = "", on_log=None) -> list[Job]:
        if source in SUCCESSFACTORS:
            jobs = self._successfactors(source, keywords)
        elif source == "mpg":
            jobs = self._mpg(keywords)
        elif source == "thd":
            jobs = self._thd(keywords)
        else:
            raise ValueError(f"unknown source '{source}'. Choose from {', '.join(RESEARCH_SOURCES)}")
        msg = f"[research] {RESEARCH_SOURCES[source]} '{keywords}': {len(jobs)} roles"
        print(msg, file=sys.stderr)
        if on_log:
            on_log(msg)
        return jobs

    # ---- feeds ----

    def _get(self, url: str, **params) -> requests.Response:
        self.limiter.wait()
        resp = self.session.get(url, params=params or None, timeout=30)
        resp.raise_for_status()
        return resp

    def _posting(self, url: str) -> dict:
        """The JobPosting on a job's own page; {} when the page cannot be read."""
        if not url:
            return {}
        try:
            return _job_posting(self._get(url).text)
        except (requests.RequestException, ValueError):
            return {}

    def _successfactors(self, source: str, keywords: str) -> list[Job]:
        company, url = SUCCESSFACTORS[source]
        resp = self._get(url, locale="de_DE", keywords=keywords)
        out = []
        for item in ET.fromstring(resp.content).iter("item"):
            raw_title = (item.findtext("title") or "").strip()
            m = _TITLE_LOC.search(raw_title)
            loc = m.group(1) if m else "DE"
            title = _TITLE_LOC.sub("", raw_title) if m else raw_title
            link = (item.findtext("link") or "").strip()
            out.append(Job(
                job_id=f"{source}-{sha1(link.encode()).hexdigest()[:14]}",
                title=title,
                company=company,
                location=loc if "DE" in loc else f"{loc}, DE",
                url=link,
                posted_at=_iso(item.findtext("pubDate") or ""),
                employment_type=_kind(title),
                description=_clean(item.findtext("description") or "")[:DESC_LIMIT],
                source=source,
            ))
        return out

    def _mpg(self, keywords: str) -> list[Job]:
        resp = self._get(MPG_RSS)
        words = [w.lower() for w in keywords.split() if w]
        out = []
        for item in ET.fromstring(resp.content).iter("item"):
            # "Finanzen &amp; Einkauf": the feed escapes its titles twice
            title = html.unescape((item.findtext("title") or "").strip())
            desc = _clean(item.findtext("description") or "")
            blob = f"{title} {desc}".lower()
            if words and not any(w in blob for w in words):
                continue
            link = (item.findtext("link") or "").strip()
            m = re.search(r"\bin ([A-ZÄÖÜ][\wäöüß-]+(?: [A-ZÄÖÜ][\wäöüß-]+)?)", desc)
            city = f"{m.group(1)}, DE" if m else "DE"
            # The feed has a two-line teaser (22 of 24 jobs under 500 characters,
            # 2026-10-21); the job's page embeds the full ad and its city.
            posting = self._posting(link)
            if posting.get("description"):
                desc = _text(posting["description"])
                town = ((posting.get("jobLocation") or {}).get("address") or {}) \
                    if isinstance(posting.get("jobLocation"), dict) else {}
                if town.get("addressLocality"):
                    city = f"{town['addressLocality']}, {town.get('addressCountry') or 'DE'}"
            out.append(Job(
                job_id=f"mpg-{link.rstrip('/').split('/')[-2] if '/' in link else sha1(link.encode()).hexdigest()[:12]}",
                title=title,
                company="Max Planck Society",
                location=city,
                url=link,
                posted_at=_iso(item.findtext("pubDate") or ""),
                employment_type=_kind(title),
                description=desc[:DESC_LIMIT],
                source="mpg",
            ))
        return out

    def _thd(self, keywords: str) -> list[Job]:
        page = self._get(THD_LIST).text
        words = [w.lower() for w in keywords.split() if w]
        out = []
        for block in page.split("flex-stellenanzeige-container stellenanzeige-entry")[1:]:
            m = re.search(r"name=\"stellenanzeigeValues\" value='([^']*)'", block)
            link = re.search(r'href="(/de/Stellenanzeige\?id=(\d+))"', block)
            if not m or not link:
                continue
            try:
                meta = json.loads(html.unescape(m.group(1)))
            except ValueError:
                continue
            title = meta.get("title") or ""
            extra = " · ".join(
                x for x in [meta.get("untertitel") or "",
                            ", ".join(meta.get("fakultaeten") or []),
                            ", ".join(meta.get("kategorien") or []),
                            meta.get("arbeitsumfang") or ""] if x)
            if words and not any(w in f"{title} {extra}".lower() for w in words):
                continue
            out.append(Job(
                job_id=f"thd-{link.group(2)}",
                title=title,
                company="TH Deggendorf",
                location=", ".join(meta.get("locations") or ["Deggendorf"]) + ", DE",
                url=THD_BASE + link.group(1),
                employment_type=_kind(title),
                description=extra,
                source="thd",
            ))
        return out


# ==========================================================================
# was company_radar.py until 2026-12-08
# ==========================================================================

#!/usr/bin/env python3





RADAR_DB = "company_radar.db"

# SIC codes that map to robotics / mechatronics / industrial automation.
ROBOTICS_SIC = {
    "3559": "Special industry machinery",
    "3560": "General industrial machinery",
    "3561": "Pumps and pumping equipment",
    "3569": "General industrial machinery NEC",
    "3577": "Computer peripheral equipment",
    "3585": "Refrigeration & service machinery",
    "3612": "Power distribution & specialty transformers",
    "3621": "Motors and generators",
    "3625": "Relays and industrial controls",
    "3674": "Semiconductors",
    "3679": "Electronic components NEC",
    "3690": "Electrical machinery & equipment",
    "3711": "Motor vehicles",
    "3721": "Aircraft",
    "3724": "Aircraft engines",
    "3728": "Aircraft parts",
    "3761": "Guided missiles and space vehicles",
    "3812": "Search, detection, navigation, guidance",
    "3823": "Industrial instruments for measurement",
    "3826": "Laboratory analytical instruments",
    "3827": "Laboratory apparatus",
    "3829": "Measuring & controlling devices NEC",
    "3841": "Surgical & medical instruments",
    "3845": "Electromedical apparatus",
    "7372": "Prepackaged software",
    "8731": "Commercial physical & biological research",
}

FUNDING_KEYWORDS = (
    "robotics", "robotic", "autonomous", "mechatronic", "automation",
    "drone", "unmanned", "actuator", "lidar", "perception", "manipulator",
)


# --------------------------------------------------------------------------
# Storage
# --------------------------------------------------------------------------

RADAR_SCHEMA = """
CREATE TABLE IF NOT EXISTS companies (
    key          TEXT PRIMARY KEY,
    name         TEXT NOT NULL,
    market       TEXT,
    signal       TEXT,
    detail       TEXT,
    source_url   TEXT,
    first_seen   TEXT,
    ats          TEXT,
    ats_slug     TEXT,
    board_url    TEXT,
    open_roles   INTEGER DEFAULT 0,
    status       TEXT DEFAULT 'new'
);
CREATE INDEX IF NOT EXISTS idx_radar_signal ON companies(signal);
"""


@dataclass
class Company:
    name: str
    market: str = ""
    signal: str = ""          # funding | emerging | probe
    detail: str = ""
    source_url: str = ""
    ats: str = ""
    ats_slug: str = ""
    board_url: str = ""
    open_roles: int = 0
    status: str = "new"
    first_seen: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat(timespec="seconds"))

    @property
    def key(self) -> str:
        return re.sub(r"[^a-z0-9]+", "", self.name.lower())[:60]


class RadarStore:
    def __init__(self, path: str = RADAR_DB):
        import threading
        self.conn = sqlite3.connect(path, check_same_thread=False, timeout=30)
        self.conn.row_factory = sqlite3.Row
        self.lock = threading.Lock()
        with self.lock:
            self.conn.executescript(RADAR_SCHEMA)

    def upsert(self, c: Company) -> bool:
        d = asdict(c)
        d["key"] = c.key
        with self.lock:
            existing = self.conn.execute(
                "SELECT 1 FROM companies WHERE key = ?", (c.key,)).fetchone()
            if existing:
                # Don't clobber first_seen or an already-found board.
                self.conn.execute(
                    "UPDATE companies SET detail=:detail, open_roles=:open_roles, "
                    "ats=COALESCE(NULLIF(:ats,''), ats), "
                    "ats_slug=COALESCE(NULLIF(:ats_slug,''), ats_slug), "
                    "board_url=COALESCE(NULLIF(:board_url,''), board_url) "
                    "WHERE key=:key", d)
            else:
                cols = ", ".join(d)
                ph = ", ".join(f":{k}" for k in d)
                self.conn.execute(f"INSERT INTO companies ({cols}) VALUES ({ph})", d)
            self.conn.commit()
        return not existing

    def all(self, signal: str = "") -> list[sqlite3.Row]:
        q = "SELECT * FROM companies"
        args: tuple = ()
        if signal:
            q += " WHERE signal = ?"
            args = (signal,)
        q += " ORDER BY first_seen DESC"
        with self.lock:
            return self.conn.execute(q, args).fetchall()

    def set_status(self, key: str, status: str) -> None:
        with self.lock:
            self.conn.execute("UPDATE companies SET status=? WHERE key=?", (status, key))
            self.conn.commit()


# --------------------------------------------------------------------------
# Signal 1: SEC EDGAR Form D (US funding rounds)
# --------------------------------------------------------------------------

class FormDScanner:
    """US private funding rounds from SEC EDGAR full-text search.

    The SEC permits scripted access at up to 10 requests/second provided a
    descriptive User-Agent carrying a contact address is sent. We stay well
    under that. sec.gov/robots.txt disallows /cgi-bin, which is never touched.
    """

    SEARCH = "https://efts.sec.gov/LATEST/search-index"
    FILING = "https://www.sec.gov/Archives/edgar/data/{cik}/{acc_nodash}/{acc}-index.htm"

    def __init__(self, contact_email: str = "", rpm: int = 120):
        email = contact_email or "jobsearch-tool@example.com"
        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": f"robotics-job-radar/1.0 ({email})",
            "Accept": "application/json",
            "Origin": "https://www.sec.gov",
            "Referer": "https://www.sec.gov/",
        })
        self.limiter = RateLimiter(rpm)
        self.last_total = 0

    def scan(self, field: str = "robotics", months: int = 6,
             max_pages: int = 4, on_log=None) -> list[Company]:
        end = datetime.now(timezone.utc).date()
        start = end - timedelta(days=30 * months)
        found: dict[str, Company] = {}

        for page in range(max_pages):
            self.limiter.wait()
            params = {
                "q": f'"{field}"',
                "forms": "D",
                "dateRange": "custom",
                "startdt": start.isoformat(),
                "enddt": end.isoformat(),
                "from": page * 10,
            }
            try:
                resp = request_with_retry(self.session, "GET", self.SEARCH, params=params)
                payload = resp.json()
            except Exception as exc:
                msg = f"[form-d] request failed: {exc}"
                print(msg, file=sys.stderr)
                if on_log:
                    on_log(msg)
                break

            hits = ((payload.get("hits") or {}).get("hits")) or []
            total = (((payload.get("hits") or {}).get("total")) or {}).get("value", 0)
            self.last_total = total
            msg = f"[form-d] '{field}' page {page + 1}: {len(hits)} of {total}"
            print(msg, file=sys.stderr)
            if on_log:
                on_log(msg)
            if not hits:
                break

            for h in hits:
                c = self._to_company(h, field)
                if c and c.key not in found:
                    found[c.key] = c
            if len(hits) < 10:
                break

        return list(found.values())

    @classmethod
    def _to_company(cls, hit: dict, field: str) -> Company | None:
        src = hit.get("_source") or {}
        names = src.get("display_names") or []
        if not names:
            return None
        # display_names look like "Acme Robotics Inc.  (CIK 0001234567)"
        raw = names[0]
        name = re.sub(r"\s*\(CIK\s*\d+\)\s*$", "", raw).strip()
        if _FUND_VEHICLE.search(name):
            return None
        ciks = src.get("ciks") or []
        cik = ciks[0].lstrip("0") if ciks else ""
        filed = src.get("file_date") or ""

        sics = src.get("sics") or []
        sic_desc = ""
        for s in sics:
            if str(s) in ROBOTICS_SIC:
                sic_desc = ROBOTICS_SIC[str(s)]
                break
        if not sic_desc and sics:
            sic_desc = f"SIC {sics[0]}"

        # _id is like "0001234567-25-000123:primary_doc.xml"
        acc = (hit.get("_id") or "").split(":")[0]
        url = ""
        if cik and acc:
            url = cls.FILING.format(cik=cik, acc_nodash=acc.replace("-", ""), acc=acc)

        detail = f"Form D filed {filed}"
        if sic_desc:
            detail += f" · {sic_desc}"

        return Company(
            name=name,
            market="US",
            signal="funding",
            detail=detail,
            source_url=url,
        )


# --------------------------------------------------------------------------
# Signal 2: new employers appearing in your own job data
# --------------------------------------------------------------------------

def _known_board_companies() -> set[str]:
    """Companies already on a monitored board list, across all regions.

    Imported lazily (job_sources is a large module), and a
    top-level import here would create a cycle.
    """
    known = {b.company.lower() for b in BOARDS}
    try:
        from job_sources import US_ASIA_BOARDS
        known |= {b.company.lower() for b in US_ASIA_BOARDS}
    except ImportError:
        pass
    return known


KNOWN_BOARD_COMPANIES = _known_board_companies()


def emerging_employers(job_db: str, days: int = 30,
                       min_roles: int = 1, on_log=None) -> list[Company]:
    """Employers that appear in the job DB but aren't on the monitored board list.

    Works for every market, because it reads whatever you've already collected —
    EURES, USAJOBS, Adzuna, MyCareersFuture, all of it.
    """
    store = Store(job_db)
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    tally: dict[str, dict] = {}

    for r in store.all():
        company = (r["company"] or "").strip()
        if not company or len(company) < 3:
            continue
        posted = r["posted_at"] or r["fetched_at"] or ""
        if posted and posted < cutoff:
            continue
        if company.lower() in KNOWN_BOARD_COMPANIES:
            continue
        slot = tally.setdefault(company, {"n": 0, "loc": r["location"] or "",
                                          "src": r["source"] or "", "title": r["title"]})
        slot["n"] += 1

    out = []
    for name, info in sorted(tally.items(), key=lambda kv: -kv[1]["n"]):
        if info["n"] < min_roles:
            continue
        market = _market_from(info["loc"], info["src"])
        out.append(Company(
            name=name,
            market=market,
            signal="emerging",
            detail=f"{info['n']} open role(s) · e.g. {info['title'][:50]}",
            open_roles=info["n"],
        ))
    msg = f"[emerging] {len(out)} employers not already on the board list"
    print(msg, file=sys.stderr)
    if on_log:
        on_log(msg)
    return out


def _market_from(location: str, source: str) -> str:
    s = f"{location} {source}".lower()
    for needle, code in (
        ("usajobs", "US"), ("adzuna-us", "US"), ("mcf", "SG"), ("adzuna-in", "IN"),
        ("eures", "EU"), ("germany", "DE"), ("munich", "DE"), ("berlin", "DE"),
        ("singapore", "SG"), ("tokyo", "JP"), ("bangalore", "IN"),
    ):
        if needle in s:
            return code
    m = re.match(r"^([A-Z]{2})\b", location or "")
    return m.group(1) if m else "?"


# --------------------------------------------------------------------------
# Signal 3: probe for a public ATS board
# --------------------------------------------------------------------------

def company_base_key(name: str) -> str:
    """A company name without its legal form, for matching: "AMP Robotics Corp" and
    "AMP Robotics" are the same company."""
    base = re.sub(r"[^a-z0-9 ]+", " ", (name or "").lower())
    base = re.sub(r"\b(inc|llc|ltd|gmbh|corp|corporation|co|kg|ag|se|bv|ab|limited|plc)\b",
                  " ", base)
    return re.sub(r"\s+", "", base)


# Investment vehicles that file Form D to raise money for someone else - they do not
# hire: "PALO ALTO CAPITAL ROBOTICS 2 L.P.", "1X Robotics Mar 2026 a Series of
# CGF2021 LLC", "Garuda Ventures Mind Robotics a Series of ..." (2026-10-11).
_FUND_VEHICLE = re.compile(
    r"\bL\.?\s?P\.?$|\ba series of\b|\bfund\b|\bspv\b|\bfeeder\b|\bventures?\b|\binvestors?\b|"
    # syndicate vehicles: "Gaingels Path Robotics 2026 LLC", "... Moonrock Cap Ltd"
    r"\bgaingels\b|\bcap\s+(?:ltd|llc|lp)\b|\b20\d\d\s+llc$|"
    r"\bcapital\b.*\b(?:l\.?l\.?c\.?|l\.?p\.?)$|\b(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)"
    r"\w* 20\d\d\b", re.I)


class BoardProber:
    """Given a company name, guess ATS slugs and see which return a live board.

    Confirms a discovered company is actually hiring, and yields the exact
    endpoint to add to the permanent monitored list.
    """

    def __init__(self, rpm: int = 60):
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": "robotics-job-radar/1.0"})
        self.limiter = RateLimiter(rpm)

    @staticmethod
    def slug_candidates(name: str) -> list[str]:
        base = re.sub(r"[^a-z0-9 ]+", "", name.lower())
        base = re.sub(r"\b(inc|llc|ltd|gmbh|corp|corporation|co|limited|ag|bv|ab|technologies|technology)\b",
                      "", base).strip()
        squashed = re.sub(r"\s+", "", base)
        hyphen = re.sub(r"\s+", "-", base)
        first = base.split(" ")[0] if base else ""
        out = [squashed, hyphen, first]
        seen, uniq = set(), []
        for s in out:
            if s and len(s) > 2 and s not in seen:
                seen.add(s)
                uniq.append(s)
        return uniq

    def probe(self, name: str, on_log=None) -> Company:
        c = Company(name=name, signal="probe")
        for slug in self.slug_candidates(name):
            for ats, tmpl in ATS_ENDPOINTS.items():
                if not tmpl:        # Workday has no slug-based endpoint to probe
                    continue
                self.limiter.wait()
                url = tmpl.format(slug=slug)
                try:
                    resp = self.session.get(url, timeout=12)
                except requests.RequestException:
                    continue
                if resp.status_code != 200:
                    continue
                try:
                    data = resp.json()
                except ValueError:
                    continue
                count = self._count(ats, data)
                # SmartRecruiters (and others) answer ANY slug with 200 and an
                # empty list, so an empty board is not evidence the company uses
                # that ATS. Only a board with open roles counts as a hit.
                if not count:
                    continue
                c.ats, c.ats_slug, c.open_roles = ats, slug, count
                c.board_url = url
                # A guessed slug can belong to a different company with the same
                # name (e.g. lever/zeiss is a San Francisco startup, not ZEISS),
                # so show sample roles to let the user judge before adding it.
                sample = self._sample(ats, data)
                c.detail = f"{count} open roles on {ats} — verify: {sample}"
                msg = f"  ? {name}: {ats}/{slug} — {count} roles, e.g. {sample}"
                print(msg, file=sys.stderr)
                if on_log:
                    on_log(msg)
                return c
        if self._probe_personio(c, on_log):
            return c
        c.detail = "no public ATS board found"
        if on_log:
            on_log(f"  – {name}: no public board")
        return c

    def _probe_personio(self, c: Company, on_log=None) -> bool:
        """Personio, the board most German employers use, which the JSON endpoints
        above do not cover: Wandelbots and Franka Robotics were reported "no public
        board" although both have one (2026-10-11). Personio answers 404 for a name
        it does not know, so a valid feed is evidence even with no open roles."""
        pass  # (merged into employer_feeds.py)
        pass  # (merged into employer_feeds.py)
        feeds = PersonioFeeds(rpm=60)
        for slug in personio_slugs(c.name):
            jobs = feeds.fetch(PersonioCompany(c.name, slug))
            if jobs is None:
                continue
            c.ats, c.ats_slug, c.open_roles = "personio", slug, len(jobs)
            c.board_url = (jobs[0].url.split("/job/")[0] if jobs
                           else HOSTS[0].format(slug=slug))
            sample = "; ".join(j.title for j in jobs[:2])
            c.detail = (f"{len(jobs)} open roles on personio — verify: {sample}" if jobs
                        else "personio board, no open roles right now")
            msg = f"  ? {c.name}: personio/{slug} — {len(jobs)} roles" + (
                f", e.g. {sample}" if sample else "")
            print(msg, file=sys.stderr)
            if on_log:
                on_log(msg)
            return True
        return False

    @staticmethod
    def _sample(ats: str, data, n: int = 2) -> str:
        """'Title (Location); Title (Location)' for the first n postings."""
        try:
            if ats == "lever":
                rows = [(r.get("text"), (r.get("categories") or {}).get("location")) for r in data]
            elif ats == "greenhouse":
                rows = [(r.get("title"), (r.get("location") or {}).get("name")) for r in data["jobs"]]
            elif ats == "smartrecruiters":
                rows = [(r.get("name"), (r.get("location") or {}).get("city")) for r in data["content"]]
            elif ats == "ashby":
                rows = [(r.get("title"), r.get("location")) for r in data["jobs"]]
            elif ats == "recruitee":
                rows = [(r.get("title"), r.get("location")) for r in data["offers"]]
            else:
                return ""
        except (KeyError, TypeError, AttributeError):
            return ""
        return "; ".join(f"{t} ({loc})" if loc else str(t) for t, loc in rows[:n])

    @staticmethod
    def _count(ats: str, data) -> int | None:
        try:
            if ats == "greenhouse":
                return len(data["jobs"])
            if ats == "lever":
                return len(data) if isinstance(data, list) else None
            if ats == "smartrecruiters":
                return len(data["content"])
            if ats == "ashby":
                return len(data["jobs"])
            if ats == "recruitee":
                return len(data["offers"])
        except (KeyError, TypeError):
            return None
        return None


# ==========================================================================
# was discover_jobs.py until 2026-12-08
# ==========================================================================

#!/usr/bin/env python3





DISCOVERY_SOURCES = {
    "crawl": "Job boards found by Common Crawl (Personio, Greenhouse, Ashby, Recruitee, Workable)",
    "yc": "Y Combinator startups",
    "wikidata": "Wikidata companies and research institutes",
    "hn": "Hacker News 'Who is hiring?'",
    "sites": "My own websites",
}
REGIONS = ("germany", "dach", "europe", "anywhere")

UA = "Mozilla/5.0 (compatible; jobsearch-discovery/1.0; personal job search)"
# Wikimedia rejects browser-like agents; its policy asks for a bot name and a link.
WIKI_UA = "JobsearchAssistant-discovery/1.0 (https://github.com/KAZA-BEAR/Jobsearch) python-requests"
CACHE_NAME = "discovery_cache.json"

# Roles worth keeping: the app's robotics / mechatronics words plus the
# startup vocabulary those markers don't cover.
FIELD_EXTRA = re.compile(
    r"\b(?:autonom|slam\b|lidar|drone|uav\b|uas\b|motion planning|sensor fusion|"
    r"mechanical design|hardware engineer|controls? engineer|simulation engineer|"
    r"mechatron|cyber-physical|manipulat|humanoid|exoskelet|teleoperat|"
    r"embedded|fpga|pcb\b|electronics engineer|test engineer|systems engineer)",
    re.IGNORECASE)
# A description that mentions robots only counts for a technical title: a
# robotics startup's finance and sales roles carry the same company blurb.
TECH_TITLE = re.compile(
    r"engineer|ingenieur|developer|entwickl|software|hardware|scientist|research|forsch|"
    r"technolog|\bphd\b|doktorand|thesis|abschlussarbeit|masterarbeit|bachelorarbeit|"
    r"programm|informatik|robot", re.IGNORECASE)
NON_TECH = re.compile(
    r"\b(?:sales|vertrieb|account(?:ant|ing)?|finance|finanz|buchhalt|marketing|hr|"
    r"human resources|recruit|personal(?:referent|sachbearbeit)|legal|jurist|office|"
    r"assistant|assistenz|customer success|business development|procurement|einkauf|"
    r"kfz|kraftfahrzeug|fahrer|driver|lager|warehouse|reinigung|kaufm|"
    # skilled trades (Ausbildung level), not roles for a degree
    r"mechatroniker|schlosser|fachkraft|monteur|elektriker|elektroniker|"
    r"industriemechaniker|zerspan|schweiß|schweiss|"
    # construction / installation trade and site management (electrical contractors)
    r"bauleit|obermonteur|servicetechnik|servicekoordinat|kalkulat|einkäuf|einkaeuf|"
    r"planer|projektleit|projektmanag|schülerprakt|schuelerprakt|manager)", re.IGNORECASE)
SENIOR = re.compile(r"\b(?:senior|sr\.?|lead|principal|staff|head of|director|vp|chief|"
                    r"leiter|leitung|teamlead|expert)\b|teamleit|gruppenleit|abteilungsleit",
                    re.IGNORECASE)

_DE_CITIES = (
    "germany|deutschland|munich|münchen|muenchen|berlin|hamburg|stuttgart|frankfurt|"
    "cologne|köln|koeln|düsseldorf|dusseldorf|dresden|leipzig|hannover|hanover|"
    "nuremberg|nürnberg|nuernberg|karlsruhe|darmstadt|aachen|bremen|bonn|mannheim|"
    "heidelberg|augsburg|regensburg|ingolstadt|ulm|freiburg|erlangen|wolfsburg|"
    "braunschweig|jena|potsdam|kiel|dortmund|essen|münster|muenster|bochum|garching|"
    "oberpfaffenhofen|deggendorf|passau|würzburg|wuerzburg|chemnitz|magdeburg|rostock|"
    "saarbrücken|saarbruecken|kaiserslautern|paderborn|bielefeld|göttingen|goettingen|"
    "tübingen|tuebingen|konstanz|friedrichshafen|ottobrunn|unterschleißheim|"
    "unterschleissheim|weßling|wessling|sindelfingen|böblingen|boeblingen|"
    "herzogenaurach|bavaria|bayern|baden-württemberg|nrw|hessen|sachsen")
_DACH = ("austria|österreich|oesterreich|vienna|wien|graz|linz|salzburg|innsbruck|"
         "switzerland|schweiz|suisse|svizzera|zurich|zürich|zuerich|basel|bern|"
         "geneva|genève|lausanne|lucerne|luzern|zug")
_EUROPE = ("europe|emea|european union|netherlands|nederland|amsterdam|rotterdam|"
           "eindhoven|delft|utrecht|belgium|belgique|brussels|leuven|ghent|france|paris|"
           "lyon|toulouse|grenoble|denmark|copenhagen|aarhus|odense|sweden|stockholm|"
           "gothenburg|göteborg|lund|norway|oslo|trondheim|finland|helsinki|espoo|tampere|"
           "italy|italia|milan|milano|turin|torino|rome|roma|bologna|spain|españa|madrid|"
           "barcelona|valencia|portugal|lisbon|lisboa|porto|poland|polska|warsaw|warszawa|"
           "krakow|kraków|wroclaw|wrocław|czech|prague|praha|brno|ireland|dublin|"
           "united kingdom|\\buk\\b|england|london|cambridge|oxford|edinburgh|manchester|"
           "bristol|luxembourg|estonia|tallinn|latvia|riga|lithuania|vilnius|hungary|"
           "budapest|slovakia|bratislava|slovenia|ljubljana|croatia|zagreb|romania|"
           "bucharest|greece|athens|bulgaria|sofia")
_ISO = {"germany": {"DE"}, "dach": {"DE", "AT", "CH"},
        "europe": {"DE", "AT", "CH", "NL", "BE", "FR", "DK", "SE", "NO", "FI", "IT", "ES",
                   "PT", "PL", "CZ", "IE", "GB", "UK", "LU", "EE", "LV", "LT", "HU", "SK",
                   "SI", "HR", "RO", "GR", "BG"}}
_REGION_RX = {
    "germany": re.compile(rf"\b(?:{_DE_CITIES})\b", re.IGNORECASE),
    "dach": re.compile(rf"\b(?:{_DE_CITIES}|{_DACH})\b", re.IGNORECASE),
    "europe": re.compile(rf"\b(?:{_DE_CITIES}|{_DACH}|{_EUROPE})\b", re.IGNORECASE),
}
def _market_of(jobs: list, region: str) -> str:
    """A company's country code from its jobs' locations ("Munich, DE" -> "DE"; a
    German city -> "DE"), else the region's own: the first two letters of the region
    name made "germany" "GE" and "dach" "DA" (2026-10-11)."""
    known = set().union(*_ISO.values())
    for j in jobs:
        loc = getattr(j, "location", "") or ""
        codes = [c for c in _ISO_TOKEN.findall(loc) if c in known]
        if codes:
            return "GB" if codes[0] == "UK" else codes[0]
        if _REGION_RX["germany"].search(loc):
            return "DE"
    return {"germany": "DE", "dach": "DE", "europe": "EU"}.get(region, "?")


_ISO_TOKEN = re.compile(r"(?:^|[\s,(/|-])([A-Z]{2})(?=$|[\s,)/|-])")
_REMOTE = re.compile(r"\bremote\b|\bhome ?office\b|\banywhere\b", re.IGNORECASE)

# Wikidata industries (P452) of the employers worth reading.
WIKIDATA_INDUSTRIES = (
    "Q170978",     # robotics
    "Q184199",     # automation
    "Q787422",     # automation technology
    "Q5086032",    # industrial automation
    "Q101333",     # mechanical engineering
    "Q107597925",  # machinery industry and plant construction
    "Q1957908",    # manufacture of machinery and equipment
    "Q190117",     # automotive industry
    "Q3477381",    # automotive supplier
    "Q124192",     # automotive engineering
    "Q3477363",    # aerospace industry
    "Q3798668",    # aerospace engineering
    "Q5358497",    # electronics industry
    "Q11650",      # electronics
    "Q43035",      # electrical engineering
    "Q2986369",    # semiconductor industry
    "Q107598010",  # precision engineering and optical industry
    "Q327092",     # biomedical engineering
    "Q6554101",    # medical device
)
WIKIDATA_COUNTRIES = {
    "germany": ("Q183",),
    "dach": ("Q183", "Q40", "Q39"),
    "europe": ("Q183", "Q40", "Q39", "Q55", "Q31", "Q142", "Q35", "Q34", "Q20", "Q33",
               "Q38", "Q29", "Q45", "Q36", "Q213", "Q27", "Q145", "Q32", "Q191"),
}
YC_TOPICS = {"Robotics", "Hardware", "Industrials", "Manufacturing", "Drones",
             "Autonomous Delivery", "Industrial Workplace", "Automotive",
             "Aviation and Space", "Computer Vision", "Hard Tech", "Machine Learning",
             "Climate", "Energy", "Healthcare IT", "Medical Devices", "Space Exploration",
             "Defense", "Aerospace", "Construction", "Agriculture", "Supply Chain and Logistics"}

# --------------------------------------------------------------------------
# Job-board platforms
# --------------------------------------------------------------------------

# Common Crawl URL patterns → slug regex.
CRAWL_PATTERNS = (
    ("personio", "*.jobs.personio.de", r"https?://([a-z0-9-]+)\.jobs\.personio\.de"),
    ("personio", "*.jobs.personio.com", r"https?://([a-z0-9-]+)\.jobs\.personio\.com"),
    ("greenhouse", "job-boards.greenhouse.io/*", r"greenhouse\.io/([a-z0-9_-]+)"),
    ("greenhouse", "job-boards.eu.greenhouse.io/*", r"greenhouse\.io/([a-z0-9_-]+)"),
    ("ashby", "jobs.ashbyhq.com/*", r"jobs\.ashbyhq\.com/([^/?#\"]+)"),
    ("recruitee", "*.recruitee.com", r"https?://([a-z0-9-]+)\.recruitee\.com"),
    ("workable", "apply.workable.com/*", r"apply\.workable\.com/([a-z0-9_-]+)"),
)
# Links that give a board away on a company's own site.
ATS_LINKS = (
    ("personio", re.compile(r"([a-z0-9-]+)\.jobs\.personio\.(?:de|com)", re.I)),
    ("greenhouse", re.compile(
        r"(?:boards|job-boards)(?:\.eu)?\.greenhouse\.io/(?:embed/job_board(?:/js)?\?for=)?"
        r"([a-z0-9_-]+)", re.I)),
    ("lever", re.compile(r"jobs\.(?:eu\.)?lever\.co/([a-z0-9_.-]+)", re.I)),
    ("ashby", re.compile(r"jobs\.ashbyhq\.com/([A-Za-z0-9._%-]+)", re.I)),
    ("recruitee", re.compile(r"([a-z0-9-]+)\.recruitee\.com", re.I)),
    ("workable", re.compile(r"apply\.workable\.com/([a-z0-9_-]+)", re.I)),
    ("smartrecruiters", re.compile(
        r"(?:careers|jobs)\.smartrecruiters\.com/([A-Za-z0-9_-]+)", re.I)),
)
# Portals the detector recognises but cannot read: reported for a manual look.
OTHER_PORTALS = re.compile(
    r"myworkdayjobs\.com|softgarden\.io|join\.com/companies|b-ite\.com|onlyfy\.jobs|"
    r"prescreen\.io|rexx-systems\.com|umantis\.com|dvinci|successfactors|interamt\.de|"
    r"jobbase\.io|concludis|heyrecruit|hr4you|talention|kenjo|teamtailor\.com", re.I)
JUNK_SLUGS = {"www", "api", "app", "apps", "embed", "robots.txt", "j", "jobs", "job", "careers",
              "static", "assets", "favicon.ico", "sitemap.xml", "login", "signup", "about",
              "help", "support", "blog", "status", "cdn", "images", "img", "js", "css",
              "public", "search", "en", "de", "v1", "v2", "v3", "candidate", "careers-page",
              "privacy", "terms", "legal", "imprint", "impressum", "admin", "auth", "oauth",
              "demo", "demorecruiting", "test", "example", "sandbox"}
CAREER_LINK = re.compile(
    r"karriere|career|/jobs?\b|stellen|vacanc|join[- ]?us|work[- ]with[- ]us|"
    r"arbeiten[- ]bei|offene[- ]positionen|jobangebote|stellenangebote|stellenausschreibung|"
    r"jobs?[- ]and[- ]careers|opportunit", re.I)

# Link text that reads like a vacancy on a plain HTML career page.
JOB_LINK = re.compile(
    r"\((?:[mwfdxi]\s*/\s*){2,3}[mwfdxi]\)|all genders|werkstudent|working student|\bhiwi\b|"
    r"hilfskraft|praktik|internship|\bintern\b|thesis|masterarbeit|bachelorarbeit|"
    r"abschlussarbeit|doktorand|\bphd\b|postdoc|wissenschaftliche[rs]?\s+mitarbeiter|"
    r"research (?:assistant|associate|engineer|scientist)|stellenangebot|"
    r"ingenieur(?:in)?\b|engineer\b",          # not "Engineering": that's a menu entry
    re.IGNORECASE)
_LINK_NOISE = re.compile(r"\b(?:view job|mehr erfahren|jetzt bewerben|details|read more)\b|-->",
                         re.IGNORECASE)

_TAG = re.compile(r"<[^>]+>")


def _flat_text(raw: str) -> str:
    raw = re.sub(r"<(?:br|p|/p|/li|/h\d)\b[^>]*>", "\n", raw or "", flags=re.I)
    return re.sub(r"[ \t\r\f\v]+", " ", html.unescape(_TAG.sub(" ", raw))).strip()


def _pretty(slug: str) -> str:
    words = re.split(r"[-_ ]+", unquote(slug))
    fixed = {"gmbh": "GmbH", "ag": "AG", "se": "SE", "kg": "KG", "ug": "UG", "bv": "BV",
             "ab": "AB", "sa": "SA", "ltd": "Ltd", "inc": "Inc", "co": "Co"}
    return " ".join(fixed.get(w.lower(), w[:1].upper() + w[1:]) for w in words if w)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso_dt(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")


def _older_than(stamp: str, days: int) -> bool:
    if not stamp:
        return True
    try:
        return datetime.fromisoformat(stamp) < _now() - timedelta(days=days)
    except ValueError:
        return True


def in_region(location: str, region: str, remote: bool = False) -> bool:
    """Does a job's location fall in the chosen region?

    Fully remote roles count when the posting names the region or the region
    is 'anywhere'; 'Remote (US)' does not count for Germany.
    """
    if region == "anywhere":
        return True
    loc = location or ""
    if _REGION_RX[region].search(loc):
        return True
    if any(code in _ISO[region] for code in _ISO_TOKEN.findall(loc)):
        return True
    if (remote or _REMOTE.search(loc)) and re.search(r"\b(?:EU|EMEA|Europe)\b", loc, re.I):
        return region == "europe" or region in ("dach", "germany") and "germany" in loc.lower()
    return False


# --------------------------------------------------------------------------
# Cache
# --------------------------------------------------------------------------

class DiscoveryCache:
    """JSON file next to the jobs DB: harvested slugs, board and site status."""

    def __init__(self, path: Path | None = None):
        self.path = Path(path or data_dir() / CACHE_NAME)
        self.lock = threading.Lock()
        try:
            self.data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.data = {}
        for key in ("harvest", "boards", "sites", "lists"):
            self.data.setdefault(key, {})

    @property
    def boards(self) -> dict:
        return self.data["boards"]

    @property
    def sites(self) -> dict:
        return self.data["sites"]

    def add_board(self, ats: str, slug: str, company: str = "", origin: str = "crawl") -> str:
        key = f"{ats}:{slug}"
        with self.lock:
            b = self.boards.get(key)
            if b is None:
                self.boards[key] = {"ats": ats, "slug": slug, "company": company,
                                    "origin": origin, "status": "new", "checked": "",
                                    "roles": 0, "kept": 0}
            elif company and not b.get("company"):
                b["company"] = company
        return key

    def save(self) -> None:
        with self.lock:
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.data, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self.path)


# --------------------------------------------------------------------------
# Discovery
# --------------------------------------------------------------------------

class Discovery:
    def __init__(self, region: str = "germany", keywords: str = "", entry_only: bool = True,
                 cache: DiscoveryCache | None = None, on_log=None, cancelled=None,
                 workers: int = 8):
        if region not in REGIONS:
            raise ValueError(f"region must be one of {', '.join(REGIONS)}")
        self.region = region
        self.words = [w.lower() for w in keywords.split() if w]
        self.entry_only = entry_only
        self.cache = cache or DiscoveryCache()
        self.on_log = on_log
        self.cancelled = cancelled or threading.Event()
        self.workers = workers
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": UA, "Accept-Language": "en,de;q=0.8"})
        # Each board is its own company subdomain; the default 60/min limiter
        # would make the parallel workers queue one request per second.
        self.personio = PersonioFeeds(rpm=600)
        self.personio.session = self.session
        self._robots: dict[str, urllib.robotparser.RobotFileParser | None] = {}
        self._robots_lock = threading.Lock()
        # Employers worth showing in the 'New companies' list.
        self.companies: dict[str, Company] = {}

    def log(self, msg: str) -> None:
        print(msg, file=sys.stderr)
        if self.on_log:
            self.on_log(msg)

    # ---- filtering ----

    def keep(self, job: Job) -> bool:
        # A link on a site the user named has no location; trust the user's choice.
        unplaced = job.source == "discover-site" and not job.location
        if not unplaced and not in_region(job.location, self.region, job.remote):
            return False
        # Link jobs inherit the employer's country; a title naming another place wins.
        if job.source == "discover-site" and self.region != "anywhere" and \
                _REGION_RX["europe"].search(job.title) and not _REGION_RX[self.region].search(job.title):
            return False
        title = job.title
        if NON_TECH.search(title) or APPRENTICESHIP.search(title):
            return False
        if not (EU_FIELD_MARKERS.search(title) or FIELD_EXTRA.search(title)
                or TECH_TITLE.search(title) and EU_FIELD_STRONG.search(job.description[:1500])):
            return False
        if self.entry_only and SENIOR.search(job.title):
            return False
        if self.words:
            blob = f"{job.title} {job.description}".lower()
            if not any(w in blob for w in self.words):
                return False
        return True

    # ---- Common Crawl harvest ----

    def harvest(self, max_pages: int = 6, refresh_days: int = 30) -> int:
        """Collect board slugs from the newest Common Crawl index. Returns new boards."""
        info = self.session.get("https://index.commoncrawl.org/collinfo.json", timeout=60).json()
        index_id, api = info[0]["id"], info[0]["cdx-api"]
        added = 0
        for ats, pattern, rx in CRAWL_PATTERNS:
            if self.cancelled.is_set():
                break
            done = self.cache.data["harvest"].get(pattern, {})
            if done.get("index") == index_id or not _older_than(done.get("at", ""), refresh_days):
                continue
            slug_rx = re.compile(rx, re.I)
            slugs: set[str] = set()
            pages = self._cdx(api, {"url": pattern, "output": "json", "showNumPages": "true"})
            try:
                n_pages = min(int(json.loads(pages)["pages"]), max_pages)
            except (ValueError, KeyError, TypeError):
                n_pages = 1
            for page in range(n_pages):
                if self.cancelled.is_set():
                    break
                text = self._cdx(api, {"url": pattern, "output": "json", "fl": "url",
                                       "page": page})
                for line in text.splitlines():
                    m = slug_rx.search(line)
                    if m:
                        slug = unquote(m.group(1)).strip().strip('"')
                        if ats != "ashby":
                            slug = slug.lower()
                        if slug.lower() not in JUNK_SLUGS and len(slug) > 1:
                            slugs.add(slug)
            before = len(self.cache.boards)
            for slug in slugs:
                self.cache.add_board(ats, slug, origin="crawl")
            added += len(self.cache.boards) - before
            self.cache.data["harvest"][pattern] = {"index": index_id, "at": _iso_dt(_now()),
                                                    "slugs": len(slugs)}
            self.log(f"[crawl] {pattern}: {len(slugs)} boards in {index_id}")
        self.cache.save()
        return added

    def _cdx(self, api: str, params: dict) -> str:
        """The CDX server answers 503/504 under load; back off and retry."""
        for attempt in range(5):
            try:
                r = self.session.get(api, params=params, timeout=180)
                if r.status_code == 200:
                    return r.text
                if r.status_code == 404:      # pattern not in this crawl
                    return ""
            except requests.RequestException:
                pass
            time.sleep(5 * (attempt + 1))
        raise RuntimeError(f"Common Crawl index not answering for {params.get('url')}")

    # ---- reading boards ----

    def fetch_board(self, ats: str, slug: str, company: str = "") -> tuple[str, list[Job]] | None:
        """(company name, jobs) for one board, or None if the board does not exist."""
        # A bare domain (from 'My own websites') is a worse name than the board's own.
        if "." in company:
            company = ""
        name = company or _pretty(slug)
        get = lambda url, **kw: self.session.get(url, timeout=25, **kw)
        if ats == "personio":
            jobs = self.personio.fetch(PersonioCompany(name, slug, ""))
            if jobs is None:
                return None
            for j in jobs:
                j.source = "discover-personio"
            return name, jobs
        if ats == "greenhouse":
            r = get(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs", params={"content": "true"})
            if r.status_code != 200:
                return None
            rows = r.json().get("jobs", [])
            if rows and rows[0].get("company_name"):
                name = company or rows[0]["company_name"]
            return name, [Job(
                job_id=f"gh-{slug}-{x['id']}", title=x.get("title", ""), company=name,
                location=(x.get("location") or {}).get("name", ""), url=x.get("absolute_url", ""),
                posted_at=x.get("first_published") or x.get("updated_at", ""),
                description=_flat_text(html.unescape(x.get("content", "")))[:DESC_LIMIT],
                source="discover-greenhouse") for x in rows]
        if ats == "ashby":
            r = get(f"https://api.ashbyhq.com/posting-api/job-board/{slug}")
            if r.status_code != 200:
                return None
            out = []
            for x in r.json().get("jobs", []):
                if x.get("isListed") is False:
                    continue
                locs = [x.get("location") or ""] + [s.get("location", "") for s in
                                                    x.get("secondaryLocations") or []]
                out.append(Job(
                    job_id=f"ashby-{slug}-{x['id']}", title=x.get("title", ""), company=name,
                    location=", ".join(l for l in locs if l), url=x.get("jobUrl", ""),
                    posted_at=x.get("publishedAt", ""), employment_type=x.get("employmentType", ""),
                    remote=bool(x.get("isRemote")),
                    description=(x.get("descriptionPlain") or "")[:DESC_LIMIT], source="discover-ashby"))
            return name, out
        if ats == "recruitee":
            r = get(f"https://{slug}.recruitee.com/api/offers/")
            if r.status_code != 200:
                return None
            rows = r.json().get("offers", [])
            if rows and rows[0].get("company_name"):
                name = company or rows[0]["company_name"]
            return name, [Job(
                job_id=f"recruitee-{slug}-{x['id']}", title=x.get("title", ""), company=name,
                location=", ".join(v for v in (x.get("city"), x.get("country")) if v)
                or x.get("location", ""),
                url=x.get("careers_url", ""), posted_at=x.get("published_at", ""),
                employment_type=x.get("employment_type_code", ""), remote=bool(x.get("remote")),
                description=_flat_text(x.get("description", ""))[:DESC_LIMIT],
                source="discover-recruitee") for x in rows]
        if ats == "workable":
            r = get(f"https://apply.workable.com/api/v1/widget/accounts/{slug}", params={"details": "true"})
            if r.status_code != 200:
                return None
            data = r.json()
            name = company or data.get("name") or name
            return name, [Job(
                job_id=f"workable-{slug}-{x.get('shortcode')}", title=x.get("title", ""),
                company=name,
                location=", ".join(v for v in (x.get("city"), x.get("state"), x.get("country")) if v),
                url=x.get("url", ""), posted_at=x.get("published_on", ""),
                employment_type=x.get("employment_type", ""), remote=bool(x.get("telecommuting")),
                description=_flat_text(x.get("description", ""))[:DESC_LIMIT],
                source="discover-workable") for x in data.get("jobs", [])]
        if ats == "lever":
            r = get(f"https://api.lever.co/v0/postings/{slug}", params={"mode": "json"})
            if r.status_code != 200 or not isinstance(r.json(), list):
                return None
            return name, [Job(
                job_id=f"lever-{slug}-{x['id']}", title=x.get("text", ""), company=name,
                location=(x.get("categories") or {}).get("location", ""), url=x.get("hostedUrl", ""),
                posted_at=_iso_dt(datetime.fromtimestamp(x["createdAt"] / 1000, timezone.utc))
                if x.get("createdAt") else "",
                employment_type=(x.get("categories") or {}).get("commitment", ""),
                remote=(x.get("workplaceType") == "remote"),
                description=(x.get("descriptionPlain") or "")[:DESC_LIMIT],
                source="discover-lever") for x in r.json()]
        if ats == "smartrecruiters":
            r = get(f"https://api.smartrecruiters.com/v1/companies/{slug}/postings", params={"limit": 100})
            if r.status_code != 200:
                return None
            rows = r.json().get("content", [])
            if not rows:          # answers any slug with an empty list
                return None
            name = company or (rows[0].get("company") or {}).get("name") or name
            return name, [Job(
                job_id=f"sr-{slug}-{x['id']}", title=x.get("name", ""), company=name,
                location=", ".join(v for v in ((x.get("location") or {}).get("city"),
                                               (x.get("location") or {}).get("country")) if v),
                url=f"https://jobs.smartrecruiters.com/{slug}/{x['id']}",
                posted_at=x.get("releasedDate", ""), remote=bool((x.get("location") or {}).get("remote")),
                source="discover-smartrecruiters") for x in rows]
        return None

    def _scan_one(self, key: str) -> list[Job]:
        b = self.cache.boards[key]
        try:
            res = self.fetch_board(b["ats"], b["slug"], b.get("company", ""))
        except (requests.RequestException, ValueError, KeyError, TypeError) as exc:
            with self.cache.lock:
                b["checked"], b["status"] = _iso_dt(_now()), "error"
            self.log(f"  ! {key}: {type(exc).__name__}")
            return []
        with self.cache.lock:
            b["checked"] = _iso_dt(_now())
            if res is None:
                b["status"] = "dead"
                return []
            name, jobs = res
            kept = [j for j in jobs if j.title and self.keep(j)]
            b["company"] = b.get("company") or name
            b["roles"], b["kept"] = len(jobs), len(kept)
            b["status"] = "hiring" if kept else ("off-field" if jobs else "empty")
        if kept:
            self._note_company(name, b, kept)
        return kept

    def _note_company(self, name: str, b: dict, kept: list[Job]) -> None:
        board_url = kept[0].url.split("/job")[0] if kept[0].url else ""
        self.companies[name.lower()] = Company(
            name=name, market=_market_of(kept, self.region),
            signal="discovered", detail=f"{len(kept)} matching of {b['roles']} open · "
                                        f"e.g. {kept[0].title[:60]} · via {b.get('origin', 'crawl')}",
            ats=b["ats"], ats_slug=b["slug"], board_url=board_url, open_roles=b["roles"])

    def scan(self, keys: list[str], label: str) -> list[Job]:
        """Read the given boards in parallel; return the jobs worth keeping."""
        out: list[Job] = []
        if not keys:
            return out
        done = 0
        with ThreadPoolExecutor(max_workers=self.workers) as pool:
            futs = {pool.submit(self._scan_one, k): k for k in keys}
            for fut in as_completed(futs):
                if self.cancelled.is_set():
                    for f in futs:
                        f.cancel()
                    break
                jobs = fut.result()
                done += 1
                if jobs:
                    b = self.cache.boards[futs[fut]]
                    self.log(f"  + {b.get('company') or b['slug']} ({b['ats']}): "
                             f"{len(jobs)} of {b['roles']} roles match")
                    out += jobs
                if done % 50 == 0:
                    self.log(f"[{label}] {done}/{len(keys)} boards read")
                    self.cache.save()
        self.cache.save()
        return out

    def crawl(self, budget: int = 300) -> list[Job]:
        """Harvest if due, then read hiring boards again plus `budget` unseen/stale ones."""
        try:
            self.harvest()
        except Exception as exc:          # a slow index must not stop the board reads
            self.log(f"[crawl] Common Crawl harvest skipped: {exc}")
        boards = self.cache.boards
        hiring = [k for k, b in boards.items() if b["status"] == "hiring"]
        fresh = [k for k, b in boards.items() if b["status"] == "new"]
        stale = [k for k, b in boards.items()
                 if b["status"] in ("off-field", "empty", "error") and _older_than(b["checked"], 30)
                 or b["status"] == "dead" and _older_than(b["checked"], 120)]
        # Personio is almost entirely DACH, so read it first for a DACH search.
        first = {"personio"} if self.region in ("germany", "dach") else set()
        random.shuffle(fresh)
        fresh.sort(key=lambda k: boards[k]["ats"] not in first)
        random.shuffle(stale)
        batch = (fresh + stale)[:max(budget, 0)]
        unseen = sum(1 for b in boards.values() if b["status"] == "new")
        self.log(f"[crawl] {len(boards)} known boards · re-reading {len(hiring)} hiring · "
                 f"reading {len(batch)} more ({unseen} never read)")
        return self.scan(hiring + batch, "crawl")

    # ---- career-page detector ----

    def _allowed(self, url: str) -> bool:
        parts = urlparse(url)
        host = f"{parts.scheme}://{parts.netloc}"
        with self._robots_lock:
            if host not in self._robots:
                rp = urllib.robotparser.RobotFileParser()
                try:
                    r = self.session.get(f"{host}/robots.txt", timeout=10)
                    rp.parse(r.text.splitlines() if r.status_code == 200 else [])
                except requests.RequestException:
                    rp.parse([])
                self._robots[host] = rp
        return self._robots[host].can_fetch(UA, url)

    def _page(self, url: str) -> tuple[str, str] | None:
        if not self._allowed(url):
            return None
        try:
            r = self.session.get(url, timeout=15, allow_redirects=True)
        except requests.RequestException:
            return None
        if r.status_code != 200 or "html" not in r.headers.get("Content-Type", "html"):
            return None
        return r.url, r.text[:1_500_000]

    @staticmethod
    def _boards_in(page: str) -> list[tuple[str, str]]:
        found = []
        for ats, rx in ATS_LINKS:
            for m in rx.finditer(page):
                slug = unquote(m.group(1)).strip("./")
                if ats != "ashby":
                    slug = slug.lower()
                if slug.lower() not in JUNK_SLUGS and (ats, slug) not in found:
                    found.append((ats, slug))
        return found

    def _jsonld_jobs(self, page: str, url: str, company: str) -> list[Job]:
        out = []
        for block in re.findall(r'<script[^>]+application/ld\+json[^>]*>(.*?)</script>',
                                page, re.S | re.I):
            try:
                data = json.loads(block.strip())
            except ValueError:
                continue
            stack = [data]
            while stack:
                d = stack.pop()
                if isinstance(d, list):
                    stack += d
                    continue
                if not isinstance(d, dict):
                    continue
                stack += [v for k, v in d.items() if k in ("@graph", "itemListElement", "item")]
                kind = d.get("@type")
                if kind != "JobPosting" and not (isinstance(kind, list) and "JobPosting" in kind):
                    continue
                org = d.get("hiringOrganization") or {}
                locs = d.get("jobLocation") or []
                locs = locs if isinstance(locs, list) else [locs]
                places = []
                for loc in locs:
                    addr = (loc or {}).get("address") or {} if isinstance(loc, dict) else {}
                    if isinstance(addr, dict):
                        country = addr.get("addressCountry")
                        if isinstance(country, dict):
                            country = country.get("name", "")
                        places.append(", ".join(str(v) for v in (addr.get("addressLocality"),
                                                                 country) if v))
                title = _flat_text(str(d.get("title", "")))
                link = d.get("url") or url
                out.append(Job(
                    job_id=Job.make_id(org.get("name", company) if isinstance(org, dict) else company,
                                       title, link),
                    title=title,
                    company=(org.get("name") if isinstance(org, dict) else "") or company,
                    location="; ".join(p for p in places if p),
                    url=link, posted_at=str(d.get("datePosted", "")),
                    employment_type=str(d.get("employmentType", "")),
                    remote=d.get("jobLocationType") == "TELECOMMUTE",
                    description=_flat_text(str(d.get("description", "")))[:DESC_LIMIT],
                    source="discover-site"))
        return out

    @staticmethod
    def _link_jobs(page: str, url: str, company: str, loc: str) -> list[Job]:
        """Job-like links on a plain HTML career page (most institutes and labs)."""
        out, seen = [], set()
        for href, label in re.findall(r'<a[^>]+href="([^"#]+)"[^>]*>(.*?)</a>', page, re.S | re.I):
            title = re.sub(r"\s+", " ", _LINK_NOISE.sub(" ", _flat_text(label)))
            title = re.sub(r"^[\W_]+|[\W_]+$", "", title).strip()
            if title.endswith("(m/w/d") or title.endswith("(w/m/d"):
                title += ")"
            if not 12 <= len(title) <= 180 or not JOB_LINK.search(title):
                continue
            full = urljoin(url, html.unescape(href))
            if not full.startswith("http") or full in seen:
                continue
            seen.add(full)
            out.append(Job(job_id="site-" + sha1(full.encode()).hexdigest()[:16], title=title,
                           company=company, location=loc, url=full, source="discover-site"))
        return out[:80]

    def _reread(self, url: str) -> list[Job]:
        """Read a known career page again for new job links."""
        rec = self.cache.sites[url]
        got = self._page(rec["career"])
        if not got:
            return []
        return self._link_jobs(got[1], got[0], rec["company"], rec.get("loc", ""))

    def detect(self, url: str, company: str, origin: str,
               loc: str = "") -> tuple[list[str], list[Job], str]:
        """(board keys, jobs found on the pages, career page URL) for one home page."""
        if not url.startswith("http"):
            url = "https://" + url
        first = self._page(url)
        if not first:
            return [], [], ""
        base, page = first
        boards, jobs, career, portal = self._boards_in(page), self._jsonld_jobs(page, base, company), "", ""
        if not boards and not jobs:
            home = urlparse(base).netloc.split(":")[0].removeprefix("www.")
            links = []
            for href, label in re.findall(r'<a[^>]+href="([^"#]+)"[^>]*>(.*?)</a>', page, re.S | re.I):
                full = urljoin(base, html.unescape(href))
                host = urlparse(full).netloc.removeprefix("www.")
                if full.startswith("http") and (host.endswith(home) or OTHER_PORTALS.search(full)
                                                or any(rx.search(full) for _, rx in ATS_LINKS)) \
                        and (CAREER_LINK.search(href) or CAREER_LINK.search(_flat_text(label)[:60])):
                    if full not in links:
                        links.append(full)
            if not links:       # JavaScript-built menus hide the link; try the usual paths
                links = [urljoin(base, p) for p in ("/careers", "/karriere", "/jobs")]
            for link in links[:3]:
                if any(rx.search(link) for _, rx in ATS_LINKS):
                    boards += [b for b in self._boards_in(link) if b not in boards]
                    break
                if OTHER_PORTALS.search(link):
                    career, portal = link, OTHER_PORTALS.search(link).group(0)
                    break
                got = self._page(link)
                if not got:
                    continue
                career, sub = got
                boards += [b for b in self._boards_in(sub) if b not in boards]
                jobs += self._jsonld_jobs(sub, career, company)
                m = OTHER_PORTALS.search(sub)
                portal = m.group(0) if m else ""
                if boards or jobs:
                    break
                links_found = self._link_jobs(sub, career, company, loc)
                if links_found:
                    jobs += links_found
                    break
        keys = [self.cache.add_board(ats, slug, company, origin) for ats, slug in boards[:3]]
        n_links = sum(1 for j in jobs if j.job_id.startswith("site-"))
        with self.cache.lock:
            self.cache.sites[url] = {"checked": _iso_dt(_now()), "company": company, "origin": origin,
                                     "boards": keys, "career": career, "portal": portal,
                                     "jsonld": len(jobs) - n_links, "links": n_links, "loc": loc}
        if not keys and not jobs and career:
            self.companies.setdefault(company.lower(), Company(
                name=company, signal="discovered", source_url=career,
                detail=f"career page{' on ' + portal if portal else ''} — no machine-readable "
                       f"jobs, open it to look · via {origin}"))
        return keys, jobs, career

    def check_sites(self, sites: list[tuple], origin: str, budget: int) -> list[Job]:
        """Run the detector on (name, url[, location]) not checked in 30 days, then read
        the boards it found. Career pages that listed job links are read again every run."""
        sites = [(s[0], s[1] if s[1].startswith("http") else "https://" + s[1],
                  s[2] if len(s) > 2 else "") for s in sites]
        todo = [s for s in sites if _older_than(self.cache.sites.get(s[1], {}).get("checked", ""), 30)]
        fresh = {s[1] for s in todo[:max(budget, 0)]}
        known = [k for _, u, _ in sites if u not in fresh for k in self.cache.sites.get(u, {}).get("boards", [])]
        again = [u for _, u, _ in sites if u not in fresh and self.cache.sites.get(u, {}).get("links")]
        todo = todo[:max(budget, 0)]
        self.log(f"[{origin}] {len(sites)} sites · checking {len(todo)} for a job board · "
                 f"re-reading {len(again)} career pages")
        keys, jobs = list(dict.fromkeys(known)), []
        with ThreadPoolExecutor(max_workers=self.workers) as pool:
            futs = [pool.submit(self.detect, u, n, origin, loc) for n, u, loc in todo]
            futs += [pool.submit(lambda u: ([], self._reread(u), ""), u) for u in again]
            for fut in as_completed(futs):
                if self.cancelled.is_set():
                    for f in futs:
                        f.cancel()
                    break
                try:
                    k, j, _career = fut.result()
                except Exception as exc:
                    self.log(f"  ! detector: {type(exc).__name__}: {exc}")
                    continue
                keys += [x for x in k if x not in keys]
                jobs += j
        self.cache.save()
        kept = [j for j in jobs if j.title and self.keep(j)]
        if jobs:
            self.log(f"[{origin}] {len(jobs)} postings read straight off career pages, {len(kept)} match")
        for j in kept:
            if j.company.lower() not in self.companies:
                rec = next((r for r in self.cache.sites.values() if r.get("company") == j.company), {})
                self.companies[j.company.lower()] = Company(
                    name=j.company, signal="discovered", source_url=rec.get("career", j.url),
                    detail=f"career page lists e.g. {j.title[:70]} · via {origin}")
        self.log(f"[{origin}] {len(keys)} job boards to read")
        return kept + self.scan(keys, origin)

    # ---- company lists ----

    def yc(self, budget: int = 80) -> list[Job]:
        companies = self._cached_list("yc", lambda: self.session.get(
            "https://yc-oss.github.io/api/companies/all.json", timeout=90).json())
        sites = []
        for c in companies:
            if c.get("status") not in ("Active", None) or not c.get("website"):
                continue
            topics = set(c.get("tags") or []) | set(c.get("industries") or [])
            if not topics & YC_TOPICS:
                continue
            if self.region != "anywhere" and not in_region(c.get("all_locations") or "", self.region):
                continue
            sites.append((c.get("isHiring", False), c["name"], c["website"],
                          c.get("all_locations") or ""))
        sites.sort(key=lambda s: not s[0])     # hiring first
        return self.check_sites([s[1:] for s in sites], "yc", budget)

    def wikidata(self, budget: int = 80, kinds=("company", "research")) -> list[Job]:
        region = self.region if self.region in WIKIDATA_COUNTRIES else "europe"
        countries = " ".join(f"wd:{q}" for q in WIKIDATA_COUNTRIES[region])
        sites: list[tuple[str, str]] = []
        for kind in kinds:
            if kind == "company":
                inds = " ".join(f"wd:{q}" for q in WIKIDATA_INDUSTRIES)
                where = f"VALUES ?ind {{ {inds} }} ?item wdt:P452 ?ind."
            else:
                where = "?item wdt:P31/wdt:P279* wd:Q31855."
            query = (f"SELECT DISTINCT ?item ?itemLabel ?site ?countryLabel WHERE {{ "
                     f"VALUES ?country {{ {countries} }} "
                     f"{where} ?item wdt:P17 ?country; wdt:P856 ?site. "
                     f"FILTER NOT EXISTS {{ ?item wdt:P576 [] }} "
                     f"SERVICE wikibase:label {{ bd:serviceParam wikibase:language \"en,de\". }} }}")
            rows = self._cached_list(f"wikidata-{kind}-{region}", lambda: self.session.get(
                "https://query.wikidata.org/sparql", params={"query": query, "format": "json"},
                headers={"User-Agent": WIKI_UA}, timeout=120).json()["results"]["bindings"])
            seen = set()
            for r in rows:
                site = r["site"]["value"]
                if r["item"]["value"] in seen:
                    continue
                seen.add(r["item"]["value"])
                name = r.get("itemLabel", {}).get("value", "")
                if not name or re.fullmatch(r"Q\d+", name):
                    name = urlparse(site).netloc.removeprefix("www.")
                country = r.get("countryLabel", {}).get("value") or \
                    {"germany": "Germany"}.get(region, "")
                sites.append((name, site, country))
            self.log(f"[wikidata] {len(seen)} {kind} websites in {region}")
        random.shuffle(sites)    # spread the budget across both lists over several runs
        return self.check_sites(sites, "wikidata", budget)

    def sites(self, urls: list[str]) -> list[Job]:
        pairs = [(urlparse(u if u.startswith("http") else "https://" + u).netloc.removeprefix("www."), u)
                 for u in urls if u.strip()]
        for _, u in pairs:      # the user asked for these now, so never skip them as fresh
            self.cache.sites.pop(u if u.startswith("http") else "https://" + u, None)
        return self.check_sites(pairs, "sites", len(pairs))

    def _cached_list(self, name: str, fetch, days: int = 14) -> list:
        slot = self.cache.data["lists"].get(name)
        if slot and not _older_than(slot.get("at", ""), days):
            return slot["rows"]
        rows = fetch()
        self.cache.data["lists"][name] = {"at": _iso_dt(_now()), "rows": rows}
        return rows

    # ---- Hacker News ----

    def hn(self) -> list[Job]:
        hits = self.session.get("https://hn.algolia.com/api/v1/search_by_date",
                                params={"tags": "story,author_whoishiring", "hitsPerPage": 6},
                                timeout=30).json()["hits"]
        story = next((h for h in hits if h["title"].startswith("Ask HN: Who is hiring")), None)
        if not story:
            return []
        item = self.session.get(f"https://hn.algolia.com/api/v1/items/{story['objectID']}",
                                timeout=90).json()
        out = []
        for c in item.get("children") or []:
            text = _flat_text(c.get("text") or "")
            if not text:
                continue
            head = text.split("\n", 1)[0]
            # Header fields only: a long part is already the description.
            parts = [p.strip() for p in head.split("|") if p.strip()]
            parts = parts[:1] + [p for p in parts[1:] if len(p) <= 90 and "://" not in p]
            if len(parts) < 2:
                continue
            company = re.sub(r"\s*\(.*?\)\s*$", "", parts[0])[:80]
            loc = next((p for p in parts[1:] if in_region(p, self.region)), "")
            if not loc and self.region != "anywhere":
                continue
            role = next((p for p in parts[1:] if EU_FIELD_MARKERS.search(p) or FIELD_EXTRA.search(p)), "")
            if not role and not EU_FIELD_STRONG.search(text):
                continue
            if not role:
                role = next((p for p in parts[1:] if re.search(r"engineer|developer|intern|scientist",
                                                               p, re.I)), "Open roles (see post)")
            job = Job(job_id=f"hn-{c['id']}", title=role[:120], company=company,
                      location=loc or parts[1][:80], url=f"https://news.ycombinator.com/item?id={c['id']}",
                      posted_at=c.get("created_at", ""), remote=bool(_REMOTE.search(head)),
                      description=text[:DESC_LIMIT], source="discover-hn")
            if self.entry_only and SENIOR.search(job.title):
                continue
            if self.words and not any(w in text.lower() for w in self.words):
                continue
            out.append(job)
        self.log(f"[hn] {story['title']}: {len(item.get('children') or [])} posts, {len(out)} match")
        return out

    # ---- everything ----

    def run(self, sources: list[str], budget: int = 300, site_budget: int = 80,
            urls: list[str] | None = None) -> list[Job]:
        jobs: list[Job] = []
        for src in sources:
            if self.cancelled.is_set():
                break
            try:
                if src == "crawl":
                    got = self.crawl(budget)
                elif src == "yc":
                    got = self.yc(site_budget)
                elif src == "wikidata":
                    got = self.wikidata(site_budget)
                elif src == "hn":
                    got = self.hn()
                elif src == "sites":
                    got = self.sites(urls or [])
                else:
                    raise ValueError(f"unknown source '{src}'")
            except Exception as exc:
                self.log(f"[{src}] FAILED — {type(exc).__name__}: {exc}")
                continue
            self.log(f"[{src}] {len(got)} matching roles")
            jobs += got
        uniq = {j.job_id: j for j in jobs}
        return list(uniq.values())


personio_slugs = slug_candidates
