#!/usr/bin/env python3
"""
job_gui.py — desktop front-end for the EU robotics / mechatronics job search.

Run:  python job_gui.py

Needs the other job modules in the same folder. Tkinter ships with Python;
nothing else to install beyond `requests`. Everything the command-line tools
can search or report is also reachable here.
"""

from __future__ import annotations

import copy
import csv
import json
import os
import queue
import re
import shutil
import sys
import threading
import traceback
import webbrowser
from datetime import date, datetime
from pathlib import Path

import tkinter as tk
from tkinter import ttk, filedialog, messagebox
from tkinter import font as tkfont

from linkedin_jobs import (Store, Job, STATUSES, age_hours, data_dir, parse_posted,
                           apply_saved_api_keys, cached_description, outputs_dir,
                           load_settings, settings_path, update_settings, weekly_prune)
from job_sources import (MARKETS, KINDS, EuresProvider, classify, is_student_suitable,
                             matches_field,
                             ADZUNA_EUROPE, ADZUNA_EU_DEFAULTS, keep_adzuna_europe)
import ats_claude
import autopilot
from ats_pipeline import (
    DEFAULT_BASE_URL, DEFAULT_LOCAL_MODELS, PipelineError, _same_model, list_local_models,
)
from ats_latex import DEFAULT_REGION, REGIONS as ATS_REGIONS
from employer_feeds import (
    FormDScanner,
    BoardProber,
    company_base_key,
    RadarStore,
    emerging_employers,
    FUNDING_KEYWORDS,
)
from job_sources import (
    US_ASIA_BOARDS,
    US_ASIA_COUNTRY_NAMES,
    REGIONS as US_ASIA_REGIONS,
    USAJobsProvider,
    AdzunaProvider,
    MyCareersFutureProvider,
    _keep as us_asia_keep,
)
from job_sources import (
    BOARDS,
    ATSBoards,
    PhdProvider,
    InternshipProvider,
    PHD_TERMS,
    ROBOTICS_FIELDS,
    FUNDING_MARKERS,
    GRAD_MARKERS,
    MECHATRONICS_MARKERS,
    SENIOR_MARKERS,
    EU_COUNTRY_NAMES,
)
from job_sources import JobSpyProvider, DEFAULT_SITES, INDEED_COUNTRIES
from employer_feeds import BAJobsucheProvider, OFFER_TYPES as BA_OFFER_TYPES
from employer_feeds import (COMPANIES as PERSONIO_COMPANIES, PersonioCompany, PersonioFeeds,
                           slug_candidates as personio_slug_candidates)
from employer_feeds import SITES as WORKDAY_SITES, WorkdayBoards, parse_url as parse_workday_url
from employer_feeds import RESEARCH_SOURCES, ResearchFeeds
from employer_feeds import REGIONS as DISCOVERY_REGIONS, DISCOVERY_SOURCES, Discovery
from fit_score import (FitScorer, default_profile_path, is_bundled_copy, load_default_scorer,
                       remember_profile_path, rescore)
import daily_sweep
import fit_score
import system_checks
import ats_checks
import skill_bank
# board.country ("DE", "US", "JP", ...) -> jobspy's expected country_indeed spelling
JOBSPY_COUNTRY_NAMES = {**EU_COUNTRY_NAMES, **US_ASIA_COUNTRY_NAMES}


def _jobspy_fallback_for(store: Store, boards, w: "Worker", strict: bool) -> None:
    """Search LinkedIn/Indeed by company name for boards that returned nothing.

    Shared by the Graduate roles, US and Asia-Pacific tabs, so an employer
    whose own ATS board is dead or empty still turns up results the same way
    the CLI's --jobspy-fallback does.
    """
    if not boards:
        return
    try:
        provider = JobSpyProvider(site_name=["indeed", "linkedin"])
    except SystemExit as exc:
        w.log(f"JobSpy fallback unavailable: {exc}")
        return
    w.log(f"{len(boards)} employer board(s) returned nothing directly; "
          "falling back to LinkedIn/Indeed search for those companies…")
    fb_seen = fb_new = 0
    for board in boards:
        if w.cancelled.is_set():
            return
        location = JOBSPY_COUNTRY_NAMES.get(board.country, board.country)
        try:
            jobs = list(provider.search(
                f'"{board.company}" graduate OR junior OR entry level', location, 1, False,
            ))
        except Exception as exc:
            w.log(f"  {board.company}: {exc}")
            continue
        wanted_name = re.sub(r"[^a-z0-9]", "", board.company.lower())
        for job in jobs:
            fb_seen += 1
            got_name = re.sub(r"[^a-z0-9]", "", job.company.lower())
            if not got_name or (wanted_name not in got_name and got_name not in wanted_name):
                continue
            blob = f"{job.title} {job.description[:800]}"
            if not MECHATRONICS_MARKERS.search(blob) or SENIOR_MARKERS.search(job.title):
                continue
            is_grad = bool(GRAD_MARKERS.search(blob))
            if strict and not is_grad:
                continue
            job.employment_type = "graduate" if is_grad else "entry-candidate"
            if store.upsert(job):
                fb_new += 1
                w.found(job)
    w.log(f"fallback: {fb_seen} scanned · {fb_new} new")

DB = str(data_dir() / "robotics_jobs.db")

# Keys the providers read from the environment. The API keys dialog saves them
# in settings.json and copies them into os.environ, so the providers need no
# changes. The daily sweep loads them too (apply_saved_api_keys); the other
# command-line tools keep reading real environment variables.
API_KEYS = (
    ("USAJOBS_API_KEY", "USAJOBS key", "https://developer.usajobs.gov/apirequest"),
    ("USAJOBS_EMAIL", "USAJOBS email (the one you registered)", ""),
    ("ADZUNA_APP_ID", "Adzuna app ID", "https://developer.adzuna.com/"),
    ("ADZUNA_APP_KEY", "Adzuna app key", ""),
)


def save_api_keys(keys: dict[str, str]) -> None:
    update_settings(api_keys={k: v for k, v in keys.items() if v})
    for name, value in keys.items():
        if value:
            os.environ[name] = value
        else:
            os.environ.pop(name, None)


# --------------------------------------------------------------------------
# Background worker
# --------------------------------------------------------------------------

class Worker(threading.Thread):
    """Runs a search off the UI thread and reports back through a queue."""

    def __init__(self, fn, outbox: queue.Queue):
        super().__init__(daemon=True)
        self.fn = fn
        self.outbox = outbox
        self.cancelled = threading.Event()

    def log(self, msg: str) -> None:
        self.outbox.put(("log", msg))

    def found(self, job: Job, tag: str = "") -> None:
        self.outbox.put(("job", (job, tag)))

    def run(self) -> None:
        try:
            self.fn(self)
        except Exception:
            self.outbox.put(("log", "ERROR:\n" + traceback.format_exc()))
        finally:
            self.outbox.put(("done", None))


# --------------------------------------------------------------------------
# Main window
# --------------------------------------------------------------------------

def _split_list(text: str) -> list[str]:
    """'ROS2, Linux (Ubuntu, Debian), Git' -> ['ROS2', 'Linux (Ubuntu, Debian)', 'Git']:
    commas inside brackets do not split."""
    out, cur, depth = [], "", 0
    for ch in text:
        if ch in "([":
            depth += 1
        elif ch in ")]":
            depth -= 1
        if ch in ",;\n" and depth <= 0:
            out.append(cur)
            cur = ""
        else:
            cur += ch
    out.append(cur)
    return [" ".join(x.split()) for x in out if x.strip()]


class RecordList(ttk.Frame):
    """A list of profile records (degrees, jobs, projects, ...) and a form for the
    selected one. Keys the form does not show are kept as they are, so editing here
    never drops a field profile.json has and the form doesn't know."""

    STATUS = ("completed", "in progress", "discontinued")

    def __init__(self, parent, fields, label_keys, new_label="(new entry)"):
        super().__init__(parent)
        self.fields, self.label_keys, self.new_label = fields, label_keys, new_label
        self.items: list[dict] = []
        self.cur: int | None = None
        left = ttk.Frame(self)
        left.pack(side="left", fill="y")
        # wide enough for "M.Eng Mechatronics & Cyber-Physical Systems"; the label is
        # the entry's main field only (degree, job title, project), see PROFILE_LISTS
        self.lb = tk.Listbox(left, width=42, exportselection=False, activestyle="none",
                             relief="flat", highlightthickness=1)
        self.lb.pack(fill="both", expand=True)
        self.lb.bind("<<ListboxSelect>>", lambda _e: self._select())
        btns = ttk.Frame(left)
        btns.pack(fill="x", pady=(6, 0))
        for text, cmd in (("Add", self.add), ("Remove", self.remove),
                          ("Up", lambda: self.move(-1)), ("Down", lambda: self.move(1))):
            ttk.Button(btns, text=text, command=cmd).pack(side="left", padx=(0, 4))
        form = ttk.Frame(self)
        form.pack(side="left", fill="both", expand=True, padx=(16, 0))
        form.columnconfigure(1, weight=1)
        self.widgets: dict[str, tuple] = {}
        for r, (key, label, kind) in enumerate(fields):
            ttk.Label(form, text=label).grid(row=r, column=0, sticky="nw", pady=4, padx=(0, 10))
            if kind in ("lines", "text", "list"):
                # a comma list wraps over two lines: a one-line entry hid most of the
                # coursework and research interests
                w = tk.Text(form, height={"lines": 6, "text": 3, "list": 2}[kind], wrap="word",
                            relief="flat", undo=True, highlightthickness=1, font=("Segoe UI", 10))
                w.grid(row=r, column=1, sticky="nsew", pady=4)
                form.rowconfigure(r, weight=1 if kind == "lines" else 0)
            elif kind == "status":
                w = ttk.Combobox(form, values=self.STATUS)
                w.grid(row=r, column=1, sticky="ew", pady=4)
            else:
                w = ttk.Entry(form)
                w.grid(row=r, column=1, sticky="ew", pady=4)
            self.widgets[key] = (w, kind)
        hints = []
        if any(k == "list" for _a, _b, k in fields):
            hints.append("Lists: separate with commas or new lines.")
        if any(k == "lines" for _a, _b, k in fields):
            hints.append("Bullets: one per line.")
        if hints:
            ttk.Label(form, text="  ".join(hints), style="Muted.TLabel").grid(
                row=len(fields), column=1, sticky="w", pady=(2, 0))
        self._enable(False)

    # ---- values in and out of the form ----

    def _read(self, key):
        w, kind = self.widgets[key]
        if kind in ("lines", "text", "list"):
            raw = w.get("1.0", "end").strip()
            if kind == "lines":
                return [l.strip(" •-\t") for l in raw.splitlines() if l.strip(" •-\t")]
            return _split_list(raw) if kind == "list" else raw
        return w.get().strip()

    def _write(self, key, value):
        w, kind = self.widgets[key]
        if kind in ("lines", "text", "list"):
            w.delete("1.0", "end")
            if isinstance(value, list):
                value = ("\n" if kind == "lines" else ", ").join(str(v) for v in value)
            w.insert("1.0", str(value or ""))
            w.edit_reset()
        else:
            w.delete(0, "end")
            w.insert(0, "" if value is None else str(value))

    def _enable(self, on: bool) -> None:
        for w, kind in self.widgets.values():
            w.configure(state="normal" if on else "disabled")

    def _label(self, item: dict) -> str:
        parts = [str(item.get(k) or "").strip() for k in self.label_keys]
        return "  ·  ".join(p for p in parts if p) or self.new_label

    def _commit(self) -> None:
        if self.cur is None or self.cur >= len(self.items):
            return
        item = self.items[self.cur]
        for key in self.widgets:
            val = self._read(key)
            if val in ("", []) and key not in item:
                continue                    # don't add empty keys the entry never had
            item[key] = val
        self.lb.delete(self.cur)
        self.lb.insert(self.cur, self._label(item))

    def _show(self, i: int | None) -> None:
        self.cur = i
        self.lb.selection_clear(0, "end")
        if i is None:
            for key in self.widgets:
                self._write(key, "")
            self._enable(False)
            return
        self._enable(True)
        self.lb.selection_set(i)
        self.lb.see(i)
        for key in self.widgets:
            self._write(key, self.items[i].get(key, ""))

    def _select(self) -> None:
        sel = self.lb.curselection()
        if not sel or sel[0] == self.cur:
            return
        self._commit()
        self._show(sel[0])

    # ---- list actions ----

    def set_items(self, items) -> None:
        self.items = [copy.deepcopy(i) if isinstance(i, dict) else {} for i in items or []]
        self.cur = None
        self.lb.delete(0, "end")
        for it in self.items:
            self.lb.insert("end", self._label(it))
        self._show(0 if self.items else None)

    def get_items(self) -> list[dict]:
        self._commit()
        return copy.deepcopy(self.items)

    def add(self) -> None:
        self._commit()
        self.items.append({})
        self.lb.insert("end", self.new_label)
        self._show(len(self.items) - 1)
        first = next(iter(self.widgets.values()))[0]
        first.focus_set()

    def remove(self) -> None:
        if self.cur is None:
            return
        if not messagebox.askyesno("Remove entry", f"Remove “{self._label(self.items[self.cur])}”?\n\n"
                                   "Nothing is saved until you press Save profile."):
            return
        i = self.cur
        del self.items[i]
        self.lb.delete(i)
        self.cur = None
        self._show(min(i, len(self.items) - 1) if self.items else None)

    def move(self, step: int) -> None:
        if self.cur is None:
            return
        self._commit()
        i, j = self.cur, self.cur + step
        if not 0 <= j < len(self.items):
            return
        self.items[i], self.items[j] = self.items[j], self.items[i]
        for k in (i, j):
            self.lb.delete(k)
            self.lb.insert(k, self._label(self.items[k]))
        self._show(j)


class App(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title("Jobsearch Assistant")
        # 1320x800, but never taller or wider than the screen less the taskbar and title
        # bar: at 125% scaling 800 px reached under the taskbar and hid "Run sweep now"
        w = min(1320, self.winfo_screenwidth() - 40)
        h = min(800, self.winfo_screenheight() - 110)
        self.geometry(f"{w}x{h}+{max(0, (self.winfo_screenwidth() - w) // 2)}+10")
        self.minsize(1000, min(640, h))

        apply_saved_api_keys()
        self.scorer: FitScorer | None = load_default_scorer()
        self.store = Store(DB, scorer=self.scorer.score if self.scorer else None)
        if self.scorer:
            rescore(self.store, self.scorer, only_missing=True)
        self.events: queue.Queue = queue.Queue()
        self.worker: Worker | None = None
        self.rows: dict[str, Job] = {}

        self._build_style()
        self._build_layout()
        # weekly: old jobs without an application deadline go (tracked ones stay)
        weekly_prune(self.store, log=self.log)
        self.after(120, self._drain)
        self.load_saved()
        self.after(1500, self._maybe_auto_sweep)
        self.after(3000, self._maybe_autopilot)
        self._profile_mtime = 0.0
        self.after(4000, self._watch_profile)

    # ---------------- styling ----------------

    # One dark palette for the whole window (the light one was too bright for long
    # sessions, 2026-10-04). Soft greys rather than black, text off-white.
    BG, CARD, LINE = "#1b1e23", "#23272e", "#363c46"
    TEXT, MUTED, ACCENT = "#e3e6ea", "#9aa3ae", "#4c8dff"
    SIDE, SIDE_FG, SIDE_DIM, SIDE_ON = "#14161a", "#c9d1db", "#7d8796", "#2b313b"
    FIELD, HEAD, SELECT, HOVER = "#2a2f37", "#2b3038", "#2f4a78", "#323946"
    ROW_NEW, ROW_TRACKED, MENU_ON = "#1f3327", "#24314a", "#283a5e"
    GOOD, WARN, BAD, LINK = "#5fd08a", "#f0b84a", "#f17b7b", "#7fa8ff"

    def _build_style(self) -> None:
        s = ttk.Style(self)
        try:
            s.theme_use("clam")
        except tk.TclError:
            pass
        self.configure(bg=self.BG)
        base = ("Segoe UI", 10)
        # The named default fonts, not option_add("*Font"): that sets every ttk widget's
        # own -font, which overrides the heading styles below.
        for name in ("TkDefaultFont", "TkTextFont", "TkMenuFont", "TkHeadingFont"):
            tkfont.nametofont(name).configure(family="Segoe UI", size=10)
        # clam draws frame edges in light/dark bevel colours; keep them all on the line
        # colour or every list and group box gets a white border
        s.configure(".", background=self.BG, foreground=self.TEXT, font=base,
                    bordercolor=self.LINE, lightcolor=self.LINE, darkcolor=self.LINE,
                    troughcolor=self.BG, selectbackground=self.SELECT, selectforeground="white")
        s.configure("TFrame", background=self.BG)
        s.configure("TLabel", background=self.BG, foreground=self.TEXT)
        s.configure("TCheckbutton", background=self.BG)
        s.configure("TRadiobutton", background=self.BG)
        s.configure("TLabelframe", background=self.BG, bordercolor=self.LINE,
                    lightcolor=self.LINE, darkcolor=self.LINE)
        s.configure("TLabelframe.Label", background=self.BG, foreground=self.MUTED)
        s.configure("Card.TFrame", background=self.CARD, relief="solid", borderwidth=1)
        s.configure("Card.TLabel", background=self.CARD)
        s.configure("Card.TCheckbutton", background=self.CARD)
        s.configure("Muted.TLabel", foreground=self.MUTED)
        s.configure("H1.TLabel", font=("Segoe UI Semibold", 16))
        s.configure("H2.TLabel", font=("Segoe UI Semibold", 11))
        s.configure("Treeview", rowheight=28, background=self.CARD, fieldbackground=self.CARD,
                    foreground=self.TEXT, bordercolor=self.LINE, lightcolor=self.LINE,
                    darkcolor=self.LINE)
        s.configure("Treeview.Heading", font=("Segoe UI Semibold", 10), background=self.HEAD,
                    foreground=self.TEXT, relief="flat", bordercolor=self.LINE)
        s.map("Treeview.Heading", background=[("active", self.HOVER)])
        s.map("Treeview", background=[("selected", self.SELECT)], foreground=[("selected", "white")])
        # clam draws buttons, fields and scrollbars light unless told otherwise
        edge = dict(bordercolor=self.LINE, lightcolor=self.FIELD, darkcolor=self.FIELD)
        # clam gives every button an 11-character minimum width; size to the label instead.
        s.configure("TButton", padding=(10, 4), width=-4, background=self.FIELD,
                    foreground=self.TEXT, **edge)
        s.map("TButton", background=[("disabled", self.BG), ("pressed", self.SELECT),
                                     ("active", self.HOVER)],
              foreground=[("disabled", "#5d6570")])
        s.configure("Run.TButton", font=("Segoe UI Semibold", 10), padding=(14, 6),
                    background=self.ACCENT, foreground="white", bordercolor=self.ACCENT,
                    lightcolor=self.ACCENT, darkcolor=self.ACCENT)
        s.map("Run.TButton", background=[("disabled", "#2f4166"), ("active", "#3a78e6")],
              foreground=[("disabled", "#8a97ab")])
        s.configure("Link.TButton", relief="flat", background=self.BG, foreground=self.LINK,
                    padding=(4, 2), borderwidth=0, lightcolor=self.BG, darkcolor=self.BG)
        s.map("Link.TButton", background=[("active", self.BG)])
        s.configure("Seg.Toolbutton", padding=(10, 4), relief="flat", background=self.FIELD,
                    foreground=self.TEXT)
        s.map("Seg.Toolbutton",
              background=[("selected", self.ACCENT), ("active", self.HOVER)],
              foreground=[("selected", "white")])
        for w in ("TEntry", "TCombobox", "TSpinbox"):
            s.configure(w, fieldbackground=self.FIELD, foreground=self.TEXT, background=self.FIELD,
                        insertcolor=self.TEXT, arrowcolor=self.TEXT, **edge)
            s.map(w, fieldbackground=[("readonly", self.FIELD), ("disabled", self.BG)],
                  foreground=[("disabled", self.MUTED)], bordercolor=[("focus", self.ACCENT)])
        for w in ("TCheckbutton", "TRadiobutton"):
            s.configure(w, foreground=self.TEXT, indicatorbackground=self.FIELD,
                        indicatorforeground=self.TEXT, upperbordercolor=self.LINE,
                        lowerbordercolor=self.LINE)
            s.map(w, background=[("active", self.BG)],
                  indicatorbackground=[("selected", self.ACCENT), ("active", self.HOVER)])
        s.map("Card.TCheckbutton", background=[("active", self.CARD)])
        for w in ("Vertical.TScrollbar", "Horizontal.TScrollbar"):
            s.configure(w, background=self.FIELD, troughcolor=self.BG, arrowcolor=self.MUTED,
                        **edge)
            s.map(w, background=[("active", self.HOVER)])
        s.configure("Horizontal.TProgressbar", background=self.ACCENT, troughcolor=self.FIELD,
                    bordercolor=self.LINE, lightcolor=self.ACCENT, darkcolor=self.ACCENT)
        s.configure("TNotebook", background=self.BG, bordercolor=self.LINE)
        s.configure("TNotebook.Tab", background=self.FIELD, foreground=self.TEXT, bordercolor=self.LINE)
        s.map("TNotebook.Tab", background=[("selected", self.CARD)])
        s.configure("TPanedwindow", background=self.BG)
        s.configure("Sash", sashthickness=6, gripcount=0, background=self.BG)
        s.configure("TSeparator", background=self.LINE)
        # plain tk widgets (text boxes, lists, menus, the combobox drop-down)
        for pat, val in (("*Text.background", self.FIELD), ("*Text.foreground", self.TEXT),
                         ("*Text.insertBackground", self.TEXT),
                         ("*Text.selectBackground", self.SELECT),
                         ("*Text.highlightBackground", self.LINE),
                         ("*Listbox.background", self.FIELD), ("*Listbox.foreground", self.TEXT),
                         ("*Listbox.selectBackground", self.SELECT),
                         ("*Listbox.highlightBackground", self.LINE),
                         ("*Canvas.background", self.BG), ("*Canvas.highlightThickness", 0),
                         ("*Menu.background", self.CARD), ("*Menu.foreground", self.TEXT),
                         ("*Menu.activeBackground", self.SELECT),
                         ("*Menu.activeForeground", "white"),
                         ("*TCombobox*Listbox.background", self.FIELD),
                         ("*TCombobox*Listbox.foreground", self.TEXT),
                         ("*TCombobox*Listbox.selectBackground", self.SELECT),
                         ("*Toplevel.background", self.BG)):
            self.option_add(pat, val)
        self.after(50, lambda: self._dark_title_bar(self))

    @staticmethod
    def _dark_title_bar(win) -> None:
        """Windows 10/11 dark title bar (DWMWA_USE_IMMERSIVE_DARK_MODE); ignored
        elsewhere."""
        try:
            import ctypes
            win.update_idletasks()
            hwnd = ctypes.windll.user32.GetParent(win.winfo_id())
            on = ctypes.c_int(1)
            for attr in (20, 19):
                if ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, attr, ctypes.byref(on),
                                                              ctypes.sizeof(on)) == 0:
                    break
        except Exception:
            pass

    # ---------------- layout ----------------

    NAV = (("auto", "Autopilot"), ("jobs", "Jobs"), ("apps", "Applications"),
           ("profile", "Profile"), ("settings", "Settings"))
    # sidebar entries that hold several pages, switched by a bar above the page
    SUBPAGES = {
        "jobs": (("jobs", "Found jobs"), ("find", "Search"), ("companies", "New companies")),
        "apps": (("apps", "Write and track"), ("screen", "Check documents")),
        "profile": (("profile", "My profile"), ("skills", "Skill gaps")),
    }
    PAGES = ("auto", "jobs", "find", "companies", "apps", "screen", "profile", "skills",
             "settings")

    def _build_layout(self) -> None:
        self._page = self._group = ""
        root = tk.Frame(self, bg=self.BG)
        root.pack(fill="both", expand=True)
        self._sidebar(root)

        main = ttk.Frame(root)
        main.pack(side="left", fill="both", expand=True)
        # Status bar and the (hidden) activity log are packed first, at the bottom:
        # packed last, a short window pushed them out of view.
        self._statusbar(main)
        self._console(main)

        self.content = ttk.Frame(main, padding=(18, 14, 18, 6))
        self.content.pack(fill="both", expand=True)
        self.pages: dict[str, ttk.Frame] = {k: ttk.Frame(self.content) for k in self.PAGES}
        self._subbar = ttk.Frame(self.content)
        self._sub = tk.StringVar()
        self._page_jobs(self.pages["jobs"])
        self._page_auto(self.pages["auto"])
        self._page_find(self.pages["find"])
        # Settings before the pages that read its fields (models, server, SEC email).
        self._page_settings(self.pages["settings"])
        self._tab_apps(self.pages["apps"])
        self._tab_radar(self.pages["companies"])
        self._page_screen(self.pages["screen"])
        self._page_skills(self.pages["skills"])
        self._page_profile(self.pages["profile"])
        self.show_page("auto")
        self._sweep_refresh_status()

    def _sidebar(self, root) -> None:
        side = tk.Frame(root, bg=self.SIDE, width=200)
        side.pack(side="left", fill="y")
        side.pack_propagate(False)
        # 13 pt: "Jobsearch Assistant" at 14 pt is 167 px, wider than the 164 px the
        # 200 px sidebar leaves after its padding
        tk.Label(side, text="Jobsearch Assistant", bg=self.SIDE, fg="white", anchor="w",
                 font=("Segoe UI Semibold", 13)).pack(fill="x", padx=(18, 8), pady=(20, 0))
        tk.Label(side, text="Robotics · Mechatronics", bg=self.SIDE, fg=self.SIDE_DIM,
                 anchor="w").pack(fill="x", padx=(18, 8), pady=(0, 22))
        self._nav: dict[str, tk.Label] = {}
        for key, label in self.NAV:
            b = tk.Label(side, text=label, bg=self.SIDE, fg=self.SIDE_FG, anchor="w",
                         padx=18, pady=9, cursor="hand2", font=("Segoe UI", 11))
            b.pack(fill="x")
            b.bind("<Button-1>", lambda _e, k=key: self.show_page(k))
            b.bind("<Enter>", lambda _e, k=key: self._nav_paint(k, hover=True))
            b.bind("<Leave>", lambda _e, k=key: self._nav_paint(k))
            self._nav[key] = b
        self._nav_badge: dict[str, str] = {}

        sweep = tk.Frame(side, bg=self.SIDE)
        sweep.pack(side="bottom", fill="x", padx=16, pady=16)
        tk.Label(sweep, text="Daily sweep", bg=self.SIDE, fg="white", anchor="w",
                 font=("Segoe UI Semibold", 10)).pack(fill="x")
        self.sw_status = tk.StringVar(value="")
        tk.Label(sweep, textvariable=self.sw_status, bg=self.SIDE, fg=self.SIDE_DIM, anchor="w",
                 justify="left", wraplength=165).pack(fill="x", pady=(2, 8))
        ttk.Button(sweep, text="Run sweep now", style="Run.TButton",
                   command=self.run_sweep_now).pack(fill="x")

    def _nav_paint(self, key: str, hover: bool = False) -> None:
        b = self._nav[key]
        on = key == self._group
        b.configure(bg=self.SIDE_ON if on or hover else self.SIDE,
                    fg="white" if on else self.SIDE_FG,
                    font=("Segoe UI Semibold" if on else "Segoe UI", 11))
        label = dict(self.NAV)[key]
        badge = self._nav_badge.get(key, "")
        b.configure(text=f"{label}   {badge}" if badge else label)

    def set_badge(self, key: str, text: str) -> None:
        self._nav_badge[key] = text
        if hasattr(self, "_nav"):
            self._nav_paint(key)

    def show_page(self, key: str) -> None:
        if key == self._page:
            return
        if self._page:
            self.pages[self._page].pack_forget()
        self._page = key
        self._group = next((g for g, subs in self.SUBPAGES.items() if key in dict(subs)), key)
        self._subbar.pack_forget()
        for child in self._subbar.winfo_children():
            child.destroy()
        for value, text in self.SUBPAGES.get(self._group, ()):
            ttk.Radiobutton(self._subbar, text=text, value=value, variable=self._sub,
                            style="Seg.Toolbutton",
                            command=lambda k=value: self.show_page(k)).pack(side="left")
        if self._group in self.SUBPAGES:
            self._sub.set(key)
            self._subbar.pack(fill="x", pady=(0, 10))
        self.pages[key].pack(fill="both", expand=True)
        for k in self._nav:
            self._nav_paint(k)
        if key == "apps":
            self.refresh_tracker()
        if key == "skills" and not getattr(self, "_skills_loaded", False):
            self.refresh_skills()
        if key == "profile":
            self._pf_reload_if_changed()

    def _header(self, parent, title: str, subtitle: str = "") -> ttk.Frame:
        """Page title on the left; returns the right-hand slot for page actions."""
        head = ttk.Frame(parent)
        head.pack(fill="x", pady=(0, 10))
        ttk.Label(head, text=title, style="H1.TLabel").pack(side="left")
        if subtitle:
            ttk.Label(head, text=subtitle, style="Muted.TLabel").pack(side="left", padx=(12, 0),
                                                                      pady=(6, 0))
        slot = ttk.Frame(head)
        slot.pack(side="right")
        return slot

    # ---------------- page: jobs ----------------

    def _page_jobs(self, page) -> None:
        self._header(page, "Jobs", "everything found so far, best fit first")
        self._results(page)

    # ---------------- page: autopilot ----------------

    def _page_auto(self, page) -> None:
        self._header(page, "Autopilot", "one button: search, pick, write. Nothing is sent")
        opts = autopilot.settings()
        box = ttk.LabelFrame(page, text=" What to write ", padding=12)
        box.pack(fill="x")
        pad = dict(sticky="w", pady=3, padx=(0, 10))
        self.au_from = tk.StringVar(value=opts["available_from"])
        self.au_count = tk.StringVar(value=str(opts["count"]))
        self.au_fit = tk.StringVar(value=str(opts["min_fit"]))
        self.au_search = tk.BooleanVar(value=opts["search"])
        self.au_german = tk.BooleanVar(value=opts["skip_german"])
        self.au_start = tk.BooleanVar(value=opts["on_start"])
        ttk.Label(box, text="I can start from").grid(row=0, column=0, **pad)
        ttk.Entry(box, textvariable=self.au_from, width=18).grid(row=0, column=1, **pad)
        ttk.Label(box, text="Applications per run").grid(row=1, column=0, **pad)
        ttk.Spinbox(box, from_=1, to=10, textvariable=self.au_count, width=5).grid(row=1, column=1, **pad)
        ttk.Label(box, text="Lowest fit score").grid(row=2, column=0, **pad)
        ttk.Spinbox(box, from_=0, to=100, increment=5, textvariable=self.au_fit, width=5).grid(
            row=2, column=1, **pad)
        for i, (var, text) in enumerate((
                (self.au_search, "Search for new graduate jobs first"),
                (self.au_german, "Skip ads that ask for good German"),
                (self.au_start, "Do this by itself when the app opens (once a day)")), start=3):
            ttk.Checkbutton(box, text=text, variable=var, command=self._auto_save).grid(
                row=i, column=0, columnspan=2, **pad)

        bar = ttk.Frame(page, padding=(0, 12, 0, 8))
        bar.pack(fill="x")
        ttk.Button(bar, text="Find jobs and write applications", style="Run.TButton",
                   command=self.run_autopilot).pack(side="left")
        ttk.Button(bar, text="Open the files",
                   command=lambda: os.startfile(str(outputs_dir()))).pack(side="left", padx=8)
        ttk.Label(page, text="Stop with the Stop button below. Each application takes about a "
                             "minute and uses your Claude plan.", style="Muted.TLabel").pack(anchor="w")
        self.au_report = tk.Text(page, wrap="word", height=12, relief="flat", bg=self.CARD,
                                 fg=self.TEXT, padx=10, pady=8, font=("Segoe UI", 10))
        self.au_report.pack(fill="both", expand=True, pady=(8, 0))
        reports = sorted(Path(outputs_dir()).glob("autopilot_*.md"))
        self._auto_show(reports[-1].read_text(encoding="utf-8") if reports else
                        "The list of written applications appears here.")

    def _auto_show(self, text: str) -> None:
        self.au_report.configure(state="normal")
        self.au_report.delete("1.0", "end")
        self.au_report.insert("1.0", text)
        self.au_report.configure(state="disabled")

    def _auto_save(self) -> None:
        def number(var, default):
            return int(var.get()) if var.get().strip().isdigit() else default
        autopilot.save_settings(
            available_from=self.au_from.get().strip(),
            count=max(1, number(self.au_count, 3)), min_fit=number(self.au_fit, 50),
            search=self.au_search.get(), skip_german=self.au_german.get(),
            on_start=self.au_start.get())

    def run_autopilot(self) -> None:
        if self.worker and self.worker.is_alive():
            messagebox.showinfo("Busy", "Something is already running. Wait for it to finish.")
            return
        self._auto_save()
        profile = self.ats_profile_path.get().strip()
        if not Path(profile).exists():
            messagebox.showerror("Profile not found", f"Cannot find profile.json at:\n{profile}")
            return
        writer = self.ats_writer.get().strip() or ats_claude.WRITER_MODEL
        reviewer = self.ats_reviewer.get().strip() or ats_claude.REVIEWER_MODEL

        def task(w: Worker) -> None:
            try:
                report = autopilot.run(self.store, Path(profile), log=w.log, cancelled=w.cancelled,
                                       on_job=w.found, writer=writer, reviewer=reviewer)
            except PipelineError as e:
                err = str(e)
                w.log(f"[auto] ERROR: {err}")
                self._ui(lambda: messagebox.showerror("Autopilot failed", err))
                return
            text = report.read_text(encoding="utf-8")
            self._ui(lambda: self._auto_show(text))
            self._ui(self.load_saved)

        self._auto_show("Working… progress is in the Activity log below.")
        if not self._log_box.winfo_ismapped():
            self.toggle_log()
        self.start("Autopilot", task)

    def _maybe_autopilot(self) -> None:
        opts = autopilot.settings()
        if opts["on_start"] and opts["last_run"] != date.today().isoformat():
            if self.worker and self.worker.is_alive():
                self.after(60_000, self._maybe_autopilot)     # after the daily sweep
            else:
                self.run_autopilot()

    # ---------------- page: find jobs ----------------

    # Where each search lives. One source is shown at a time, picked from this list.
    SOURCE_GROUPS = (
        ("Germany", (("Arbeitsagentur", "_panel_ba"), ("Personio companies", "_panel_personio"),
                     ("Workday companies", "_panel_workday"))),
        ("Europe", (("Internships & Werkstudent (EURES)", "_panel_student"),
                    ("Adzuna Europe", "_panel_adzuna_eu"), ("LinkedIn / Indeed", "_panel_jobspy"))),
        ("PhD & research", (("PhD positions (EURES)", "_panel_phd"),
                            ("Research & new employers", "_panel_research"),
                            ("Graduate employer boards", "_panel_grad"))),
        ("US & Asia", (("USAJOBS", "_panel_usajobs"), ("Adzuna US / Asia", "_panel_adzuna"),
                       ("MyCareersFuture (SG)", "_panel_mcf"), ("Market notes", "_panel_markets"))),
    )

    def _page_find(self, page) -> None:
        self._header(page, "Find jobs", "pick a source; results appear under Jobs")
        body = ttk.Frame(page)
        body.pack(fill="both", expand=True)

        menu = tk.Frame(body, bg=self.CARD, highlightthickness=1, highlightbackground=self.LINE)
        menu.pack(side="left", fill="y")
        card = tk.Frame(body, bg=self.BG)
        card.pack(side="left", fill="both", expand=True, padx=(14, 0))
        self._source_title = tk.StringVar()
        ttk.Label(card, textvariable=self._source_title, style="H2.TLabel").pack(anchor="w")
        holder = ttk.Frame(card, padding=(0, 8, 0, 0))
        holder.pack(fill="both", expand=True)

        self._sources: dict[str, tuple[tk.Label, ttk.Frame]] = {}
        for group, items in self.SOURCE_GROUPS:
            tk.Label(menu, text=group.upper(), bg=self.CARD, fg=self.MUTED, anchor="w",
                     font=("Segoe UI Semibold", 8)).pack(fill="x", padx=14, pady=(12, 2))
            for label, builder in items:
                item = tk.Label(menu, text=label, bg=self.CARD, fg=self.TEXT, anchor="w",
                                padx=14, pady=4, cursor="hand2")
                item.pack(fill="x")
                frame = ttk.Frame(holder)
                getattr(self, builder)(frame)
                self._fold_checkboxes(frame)
                item.bind("<Button-1>", lambda _e, l=label: self.show_source(l))
                self._sources[label] = (item, frame)
        tk.Frame(menu, bg=self.CARD, height=10).pack()
        # Help text was wrapped for the old full-width tabs; wrap it to the space there is.
        holder.bind("<Configure>", lambda e: self._rewrap(holder, e.width - 24))
        self._source = ""
        self.show_source(self.SOURCE_GROUPS[0][1][0][0])

    @staticmethod
    def _checkbuttons(widget) -> list:
        found = [widget] if isinstance(widget, ttk.Checkbutton) else []
        for child in widget.winfo_children():
            found += App._checkbuttons(child)
        return found

    def _fold_checkboxes(self, f) -> None:
        """Move a source panel's checkboxes (and their row labels) into a collapsed
        'Advanced filters' section, so a panel shows only what you type in.

        The widgets keep their parent and variables; they are only re-gridded inside
        a frame that is itself a child of the panel (Tk allows grid in_= a sibling)."""
        kids = [c for c in f.winfo_children() if c.winfo_manager() == "grid"]
        movers = [c for c in kids if self._checkbuttons(c)]
        if not movers:
            return
        run = [c for c in kids if isinstance(c, ttk.Button)
               and str(c.cget("style")) == "Run.TButton"]
        adv = ttk.Frame(f, padding=(14, 4, 0, 6))
        for r, widget in enumerate(sorted(movers, key=lambda c: int(c.grid_info()["row"]))):
            row = int(widget.grid_info()["row"])
            same_row = [c for c in kids if int(c.grid_info()["row"]) == row and c is not widget]
            label = next((c for c in same_row if isinstance(c, ttk.Label)
                          and int(c.grid_info()["column"]) == 0), None)
            # The row label goes along only when the checkboxes are all the row holds:
            # "Keywords" labels the box beside it, not "Skip senior roles" further right.
            if label is not None and all(c is label or c in movers for c in same_row):
                label.grid(in_=adv, row=r, column=0, sticky="nw", padx=(0, 12), pady=3)
                label.lift(adv)
            widget.grid(in_=adv, row=r, column=1, columnspan=1, sticky="w", padx=0, pady=3)
            # adv was made after these widgets, so it would be drawn over them.
            widget.lift(adv)
        boxes = self._checkbuttons(adv.master)

        def summary() -> str:
            """What is ticked, by name when it is short ('DE, NL, SE · Funded positions
            only'), else a count."""
            on = []
            for cb in boxes:
                try:
                    if self.getboolean(self.getvar(str(cb.cget("variable")))):
                        text = str(cb.cget("text")).split(" (")[0].rstrip(":")
                        code = text.split()[0] if text else ""
                        on.append(code if re.fullmatch(r"[A-Z]{2}", code) else text)
                except (tk.TclError, ValueError):
                    pass
            codes = [t for t in on if re.fullmatch(r"[A-Z]{2}", t)]
            names = [t for t in on if t not in codes] + ([", ".join(codes)] if codes else [])
            text = " · ".join(names)
            if not on:
                return "none ticked"
            return text if len(text) <= 70 else f"{len(on)} of {len(boxes)} ticked"

        btn = ttk.Button(f, style="Link.TButton")
        state = {"open": False}

        def paint() -> None:
            arrow = "▾" if state["open"] else "▸"
            btn.configure(text=f"Advanced filters {arrow}   ({summary()})")

        def toggle() -> None:
            state["open"] = not state["open"]
            if state["open"]:
                adv.grid()
            else:
                adv.grid_remove()
            paint()

        last = max(int(c.grid_info()["row"]) for c in kids)
        btn.configure(command=toggle)
        btn.grid(row=last + 1, column=0, columnspan=6, sticky="w", pady=(10, 0))
        adv.grid(row=last + 2, column=0, columnspan=6, sticky="w")
        adv.grid_remove()           # remembers its place for toggle()
        for b in run:
            b.grid(row=last + 3)
        for cb in boxes:
            cb.bind("<ButtonRelease-1>", lambda _e: self.after(10, paint), add="+")
        paint()

    def _rewrap(self, widget, width: int) -> None:
        if width < 200:
            return
        for child in widget.winfo_children():
            if isinstance(child, (ttk.Label, tk.Label)):
                try:
                    if int(str(child.cget("wraplength")) or 0) > 0:
                        child.configure(wraplength=width)
                except (tk.TclError, ValueError):
                    pass
            self._rewrap(child, width)

    def show_source(self, label: str) -> None:
        if self._source:
            item, frame = self._sources[self._source]
            frame.pack_forget()
            item.configure(bg=self.CARD, fg=self.TEXT, font=("Segoe UI", 10))
        self._source = label
        item, frame = self._sources[label]
        frame.pack(fill="both", expand=True, anchor="nw")
        item.configure(bg=self.MENU_ON, fg=self.LINK, font=("Segoe UI Semibold", 10))
        self._source_title.set(label)

    # ---------------- panel: PhD ----------------

    def _panel_phd(self, f) -> None:

        ttk.Label(f, text="Research field").grid(row=0, column=0, sticky="w", pady=3)
        self.phd_field = ttk.Combobox(f, values=list(ROBOTICS_FIELDS), width=32)
        self.phd_field.set("robotics")
        self.phd_field.grid(row=0, column=1, sticky="w", padx=6)

        ttk.Label(f, text="Pages per query").grid(row=0, column=2, sticky="w", padx=(18, 0))
        self.phd_pages = tk.IntVar(value=2)
        ttk.Spinbox(f, from_=1, to=10, textvariable=self.phd_pages, width=5).grid(
            row=0, column=3, sticky="w", padx=6)
        ttk.Label(f, text="Terms per country").grid(row=0, column=4, sticky="w", padx=(18, 0))
        self.phd_max_terms = tk.IntVar(value=3)
        ttk.Spinbox(f, from_=1, to=10, textvariable=self.phd_max_terms, width=5).grid(
            row=0, column=5, sticky="w", padx=6)

        self.phd_funded = tk.BooleanVar(value=True)
        ttk.Checkbutton(f, text="Funded positions only (salary / TV-L E13 / MSCA)",
                        variable=self.phd_funded).grid(row=1, column=1, columnspan=3,
                                                       sticky="w", pady=4)

        ttk.Label(f, text="Countries").grid(row=2, column=0, sticky="nw", pady=(8, 0))
        self.phd_countries = self._country_grid(f, row=2, col=1,
                                                codes=list(PHD_TERMS),
                                                preset={"DE", "NL", "SE", "CH"})

        ttk.Button(f, text="Search PhD positions", style="Run.TButton",
                   command=self.run_phd).grid(row=3, column=1, sticky="w", pady=(12, 0))

    # ---------------- tab: graduate ----------------

    def _panel_grad(self, f) -> None:

        ttk.Label(f, text="Employer group").grid(row=0, column=0, sticky="w", pady=3)
        self.grad_tier = ttk.Combobox(
            f, width=20, state="readonly",
            values=["all", "robotics", "automation", "mobility", "semiconductor"])
        self.grad_tier.set("all")
        self.grad_tier.grid(row=0, column=1, sticky="w", padx=6)
        self.grad_tier.bind("<<ComboboxSelected>>", lambda _e: self._refresh_companies())

        ttk.Label(f, text="Region").grid(row=0, column=2, sticky="w", padx=(18, 0))
        self.grad_region = ttk.Combobox(f, width=16, state="readonly",
                                        values=list(self.GRAD_REGIONS))
        self.grad_region.set("Europe")
        self.grad_region.grid(row=0, column=3, sticky="w", padx=6)
        self.grad_region.bind("<<ComboboxSelected>>", lambda _e: self._refresh_companies())

        self.grad_strict = tk.BooleanVar(value=True)
        ttk.Checkbutton(f, text="Only explicit graduate / junior / entry-level titles",
                        variable=self.grad_strict).grid(row=2, column=1, columnspan=3,
                                                        sticky="w", pady=(4, 0))

        ttk.Label(f, text="Employers").grid(row=1, column=0, sticky="nw", pady=(8, 0))
        box = ttk.Frame(f)
        box.grid(row=1, column=1, columnspan=3, sticky="w", pady=(8, 0))
        self.company_list = tk.Listbox(box, selectmode="extended", height=6, width=52,
                                       exportselection=False)
        sb = ttk.Scrollbar(box, orient="vertical", command=self.company_list.yview)
        self.company_list.configure(yscrollcommand=sb.set)
        self.company_list.pack(side="left")
        sb.pack(side="left", fill="y")
        self._refresh_companies()

        self.grad_jobspy_fallback = tk.BooleanVar(value=True)
        ttk.Checkbutton(f, text="If a board is dead/empty, search LinkedIn/Indeed for that company",
                        variable=self.grad_jobspy_fallback).grid(
            row=3, column=1, columnspan=3, sticky="w", pady=(2, 0))
        ttk.Label(f, foreground=self.MUTED,
                  text="Nothing selected = search every employer shown.").grid(
            row=1, column=4, sticky="nw", padx=12, pady=(8, 0))

        ttk.Button(f, text="Poll employer boards", style="Run.TButton",
                   command=self.run_grad).grid(row=4, column=1, sticky="w", pady=(12, 0))

    GRAD_REGIONS = {
        "Europe": lambda b: b in BOARDS,
        "United States": lambda b: b.country == "US",
        "Asia-Pacific": lambda b: b in US_ASIA_BOARDS and b.country != "US",
        "All regions": lambda b: True,
    }

    def _refresh_companies(self) -> None:
        tier = self.grad_tier.get()
        in_region = self.GRAD_REGIONS[self.grad_region.get()]
        self.company_list.delete(0, "end")
        self._companies = [b for b in BOARDS + US_ASIA_BOARDS
                           if in_region(b) and (tier == "all" or b.tier == tier)]
        for b in self._companies:
            src = b.ats if b.ats != "none" else "no public board (name search)"
            self.company_list.insert("end", f"{b.company}  ·  {b.country}  ·  {src}")

    # ---------------- tab: student roles ----------------

    def _panel_student(self, f) -> None:

        ttk.Label(f, text="Field").grid(row=0, column=0, sticky="w", pady=3)
        self.stu_field = ttk.Entry(f, width=34)
        self.stu_field.insert(0, "mechatronics")
        self.stu_field.grid(row=0, column=1, sticky="w", padx=6)

        ttk.Label(f, text="Role type").grid(row=0, column=2, sticky="w", padx=(18, 0))
        self.stu_kind = ttk.Combobox(f, values=["(all)"] + list(KINDS),
                                     state="readonly", width=16)
        self.stu_kind.set("(all)")
        self.stu_kind.grid(row=0, column=3, sticky="w", padx=6)

        ttk.Label(f, text="Countries").grid(row=1, column=0, sticky="nw", pady=(8, 0))
        self.stu_countries = self._country_grid(f, row=1, col=1,
                                                codes=list(MARKETS),
                                                preset={"DE", "NL", "SE"})

        opts = ttk.Frame(f)
        opts.grid(row=2, column=0, columnspan=4, sticky="w", pady=(8, 0))
        ttk.Label(opts, text="Pages").pack(side="left")
        self.stu_pages = tk.IntVar(value=1)
        ttk.Spinbox(opts, from_=1, to=10, textvariable=self.stu_pages, width=4).pack(
            side="left", padx=(4, 14))
        ttk.Label(opts, text="Search terms per country").pack(side="left")
        self.stu_max_terms = tk.IntVar(value=6)
        ttk.Spinbox(opts, from_=1, to=20, textvariable=self.stu_max_terms, width=4).pack(
            side="left", padx=(4, 14))
        self.stu_strict = tk.BooleanVar(value=False)
        ttk.Checkbutton(opts, text="Only clearly student-level roles",
                        variable=self.stu_strict).pack(side="left")

        ttk.Button(f, text="Search EURES", style="Run.TButton",
                   command=self.run_student).grid(row=3, column=1, sticky="w", pady=(12, 0))

    # ---------------- tab: Bundesagentur für Arbeit ----------------

    def _panel_ba(self, f) -> None:

        ttk.Label(f, text="Search").grid(row=0, column=0, sticky="w", pady=3)
        self.ba_query = ttk.Combobox(f, width=32, values=[
            "Werkstudent Robotik", "Werkstudent Mechatronik", "Praktikum Robotik",
            "Masterarbeit Robotik", "Werkstudent ROS", "Junior Robotik Ingenieur",
            "Robotik", "Mechatronik Ingenieur", "Embedded Werkstudent"])
        self.ba_query.set("Werkstudent Robotik")
        self.ba_query.grid(row=0, column=1, sticky="w", padx=6)

        ttk.Label(f, text="Near").grid(row=0, column=2, sticky="w", padx=(18, 0))
        self.ba_where = ttk.Entry(f, width=18)
        self.ba_where.insert(0, "Straubing")
        self.ba_where.grid(row=0, column=3, sticky="w", padx=6)
        ttk.Label(f, text="Radius km").grid(row=0, column=4, sticky="w")
        self.ba_radius = tk.IntVar(value=150)
        ttk.Spinbox(f, from_=0, to=200, increment=25, textvariable=self.ba_radius,
                    width=5).grid(row=0, column=5, sticky="w", padx=6)

        ttk.Label(f, text="Offer type").grid(row=1, column=0, sticky="w", pady=3)
        self.ba_offer = ttk.Combobox(f, state="readonly", width=20,
                                     values=["(any)"] + list(BA_OFFER_TYPES))
        self.ba_offer.set("(any)")
        self.ba_offer.grid(row=1, column=1, sticky="w", padx=6)

        ttk.Label(f, text="Posted within days").grid(row=1, column=2, sticky="w", padx=(18, 0))
        self.ba_days = tk.IntVar(value=7)
        ttk.Spinbox(f, from_=0, to=100, textvariable=self.ba_days, width=5).grid(
            row=1, column=3, sticky="w", padx=6)
        ttk.Label(f, text="Pages (50 each)").grid(row=1, column=4, sticky="w")
        self.ba_pages = tk.IntVar(value=3)
        ttk.Spinbox(f, from_=1, to=10, textvariable=self.ba_pages, width=5).grid(
            row=1, column=5, sticky="w", padx=6)
        ttk.Label(f, text="Full descriptions").grid(row=2, column=4, sticky="w")
        self.ba_details = tk.IntVar(value=40)
        ttk.Spinbox(f, from_=0, to=200, increment=10, textvariable=self.ba_details,
                    width=5).grid(row=2, column=5, sticky="w", padx=6)

        self.ba_part_time = tk.BooleanVar(value=False)
        ttk.Checkbutton(f, text="Part-time only (typical for Werkstudent)",
                        variable=self.ba_part_time).grid(row=2, column=1, columnspan=3,
                                                         sticky="w", pady=4)
        ttk.Label(f, foreground=self.MUTED, wraplength=720, justify="left",
                  text="Germany's largest job database (Bundesagentur für Arbeit). Leave 'Near' "
                       "empty for nationwide. 'Posted within days' = 1 gives the last 24 hours. "
                       "Full descriptions are fetched for the first hits (40 by default) so the "
                       "fit score and German-language check work.").grid(
            row=3, column=0, columnspan=6, sticky="w", pady=(6, 0))
        ttk.Button(f, text="Search Arbeitsagentur", style="Run.TButton",
                   command=self.run_ba).grid(row=4, column=1, sticky="w", pady=(12, 0))

    def run_ba(self) -> None:
        query = self.ba_query.get().strip()
        if not query:
            messagebox.showwarning("No search term", "Type something to search for.")
            return
        where = self.ba_where.get().strip()
        radius = self.ba_radius.get()
        offer = "" if self.ba_offer.get() == "(any)" else self.ba_offer.get()
        days = self.ba_days.get()
        work_time = "teilzeit" if self.ba_part_time.get() else ""
        pages = self.ba_pages.get()
        details = self.ba_details.get()

        def task(w: Worker) -> None:
            jobs = BAJobsucheProvider().search(query, where, radius, offer, work_time, days,
                                               pages=pages, details=details,
                                               on_log=w.log, cancelled=w.cancelled,
                                               cached=self._cached_description)
            new = 0
            for job in jobs:
                if self.store.upsert(job):
                    new += 1
                    w.found(job)
            w.log(f"{len(jobs)} returned, {new} new")

        self.start(f"Arbeitsagentur · {query}", task)

    def _cached_description(self, job_id: str) -> str | None:
        return cached_description(self.store, job_id)

    # ---------------- tab: Personio ----------------

    def _panel_personio(self, f) -> None:

        ttk.Label(f, text="Employers").grid(row=0, column=0, sticky="nw", pady=3)
        box = ttk.Frame(f)
        box.grid(row=0, column=1, sticky="w")
        self.personio_list = tk.Listbox(box, selectmode="extended", height=7, width=40,
                                        exportselection=False)
        for c in PERSONIO_COMPANIES:
            self.personio_list.insert("end", f"{c.company}  ·  {c.slug}")
        sb = ttk.Scrollbar(box, orient="vertical", command=self.personio_list.yview)
        self.personio_list.configure(yscrollcommand=sb.set)
        self.personio_list.pack(side="left")
        sb.pack(side="left", fill="y")

        ttk.Label(f, text="Extra slugs").grid(row=1, column=0, sticky="w", pady=(8, 0))
        self.personio_extra = ttk.Entry(f, width=42)
        self.personio_extra.grid(row=1, column=1, sticky="w", pady=(8, 0))
        ttk.Label(f, text="Find by name").grid(row=2, column=0, sticky="w", pady=(4, 0))
        self.personio_names = ttk.Entry(f, width=42)
        self.personio_names.grid(row=2, column=1, sticky="w", pady=(4, 0))
        ttk.Button(f, text="Find slugs", command=self.run_personio_probe).grid(
            row=2, column=2, sticky="w", padx=6, pady=(4, 0))
        ttk.Label(f, foreground=self.MUTED, wraplength=720, justify="left",
                  text="Many German startups and Mittelstand firms recruit via Personio. Find the "
                       "slug in a company's careers link (xyz.jobs.personio.de → xyz) and add it, "
                       "comma-separated, or type company names under 'Find by name' and the app "
                       "tries likely slugs, adding the ones that work. Nothing selected = all "
                       "listed employers.").grid(
            row=3, column=0, columnspan=3, sticky="w", pady=(6, 0))
        ttk.Button(f, text="Fetch Personio jobs", style="Run.TButton",
                   command=self.run_personio).grid(row=4, column=1, sticky="w", pady=(12, 0))

    def run_personio_probe(self) -> None:
        names = [n.strip() for n in self.personio_names.get().split(",") if n.strip()]
        if not names:
            messagebox.showwarning("No names", "Type one or more company names, comma-separated.")
            return

        def add_slug(slug: str) -> None:
            have = [s.strip() for s in self.personio_extra.get().split(",") if s.strip()]
            if slug not in have:
                self.personio_extra.delete(0, "end")
                self.personio_extra.insert(0, ", ".join(have + [slug]))

        def task(w: Worker) -> None:
            feeds = PersonioFeeds()
            for name in names:
                if w.cancelled.is_set():
                    return
                hit = None
                for slug in personio_slug_candidates(name):
                    jobs = feeds.fetch(PersonioCompany(name, slug))
                    if jobs is not None:
                        hit = (slug, len(jobs))
                        break
                if hit:
                    w.log(f"{name}: Personio slug '{hit[0]}' ({hit[1]} roles) — added to Extra slugs")
                    self._ui(lambda s=hit[0]: add_slug(s))
                else:
                    w.log(f"{name}: no Personio feed found")

        self.start(f"Personio · finding {len(names)} slug(s)", task)

    def run_personio(self) -> None:
        picked = self.personio_list.curselection()
        companies = ([PERSONIO_COMPANIES[i] for i in picked] if picked
                     else list(PERSONIO_COMPANIES))
        extra = [s.strip() for s in self.personio_extra.get().split(",") if s.strip()]
        companies += [PersonioCompany(s, s) for s in extra]

        def task(w: Worker) -> None:
            feeds = PersonioFeeds()
            for c in companies:
                if w.cancelled.is_set():
                    return
                jobs = feeds.fetch(c)
                if jobs is None:
                    w.log(f"{c.company}: no Personio feed at '{c.slug}'")
                    continue
                new = 0
                for job in jobs:
                    if self.store.upsert(job):
                        new += 1
                        w.found(job)
                w.log(f"{c.company}: {len(jobs)} roles, {new} new")

        self.start(f"Personio · {len(companies)} employers", task)

    # ---------------- tab: Workday ----------------

    # ---------------- tab: Adzuna Europe ----------------

    def _panel_adzuna_eu(self, f) -> None:
        ttk.Label(f, text="Country").grid(row=0, column=0, sticky="w", pady=3)
        self.adzeu_country = ttk.Combobox(
            f, width=18, state="readonly",
            values=[f"{c} · {n}" for c, n in ADZUNA_EUROPE.items()])
        self.adzeu_country.set("de · Germany")
        self.adzeu_country.grid(row=0, column=1, sticky="w", padx=6)
        self.adzeu_country.bind("<<ComboboxSelected>>", lambda _e: self._adzeu_defaults())
        ttk.Label(f, text="Role (all words)").grid(row=0, column=2, sticky="w", padx=(18, 0))
        self.adzeu_role = ttk.Combobox(f, width=20, values=[
            "Werkstudent", "Praktikum", "Masterarbeit", "Bachelorarbeit", "Abschlussarbeit",
            "Trainee", "Junior", "internship", "graduate", "placement", "stage", "afstudeerstage",
            "tirocinio", "prácticas", "staż", ""])
        self.adzeu_role.grid(row=0, column=3, sticky="w", padx=6)

        ttk.Label(f, text="Field (any of)").grid(row=1, column=0, sticky="w", pady=3)
        self.adzeu_field = ttk.Entry(f, width=72)
        self.adzeu_field.grid(row=1, column=1, columnspan=3, sticky="w", padx=6)
        self._adzeu_defaults()

        ttk.Label(f, text="Near").grid(row=2, column=0, sticky="w", pady=3)
        self.adzeu_where = ttk.Entry(f, width=18)
        self.adzeu_where.grid(row=2, column=1, sticky="w", padx=6)
        ttk.Label(f, text="Radius km").grid(row=2, column=2, sticky="w", padx=(18, 0))
        self.adzeu_radius = tk.IntVar(value=100)
        ttk.Spinbox(f, from_=0, to=300, increment=25, textvariable=self.adzeu_radius,
                    width=5).grid(row=2, column=3, sticky="w", padx=6)

        ttk.Label(f, text="Pages (50 each)").grid(row=3, column=0, sticky="w", pady=3)
        self.adzeu_pages = tk.IntVar(value=2)
        ttk.Spinbox(f, from_=1, to=10, textvariable=self.adzeu_pages, width=5).grid(
            row=3, column=1, sticky="w", padx=6)
        ttk.Label(f, text="Posted within days").grid(row=3, column=2, sticky="w", padx=(18, 0))
        self.adzeu_days = tk.IntVar(value=14)
        ttk.Spinbox(f, from_=1, to=90, textvariable=self.adzeu_days, width=5).grid(
            row=3, column=3, sticky="w", padx=6)
        self.adzeu_strict = tk.BooleanVar(value=False)
        ttk.Checkbutton(f, text="Only student / internship / thesis / graduate titles",
                        variable=self.adzeu_strict).grid(row=4, column=1, columnspan=3,
                                                         sticky="w", pady=4)
        ttk.Label(f, foreground=self.MUTED, wraplength=720, justify="left",
                  text="Adzuna collects jobs from many sites across Europe. It matches whole "
                       "words: a job must contain the role word and at least one field word. "
                       "Picking a country fills both in that country's language. Leave 'Near' "
                       "empty for the whole country. Needs the free Adzuna app ID and key "
                       "(Settings → API keys), the same ones as Adzuna US / Asia.").grid(
            row=5, column=0, columnspan=4, sticky="w", pady=(6, 0))
        ttk.Button(f, text="Search Adzuna", style="Run.TButton",
                   command=self.run_adzuna_eu).grid(row=6, column=1, sticky="w", pady=(12, 0))

    def _adzeu_defaults(self) -> None:
        roles, field = ADZUNA_EU_DEFAULTS[self.adzeu_country.get().split(" ", 1)[0]]
        self.adzeu_role.set(roles[0])
        self.adzeu_field.delete(0, "end")
        self.adzeu_field.insert(0, field)

    def run_adzuna_eu(self) -> None:
        if not self._need_keys("Adzuna", ("ADZUNA_APP_ID", "ADZUNA_APP_KEY")):
            return
        role = self.adzeu_role.get().strip()
        field = self.adzeu_field.get().strip()
        if not role and not field:
            messagebox.showwarning("No search term", "Fill in a role or some field words.")
            return
        country = self.adzeu_country.get().split(" ", 1)[0]
        where = self.adzeu_where.get().strip()
        radius = self.adzeu_radius.get()
        pages = self.adzeu_pages.get()
        days = self.adzeu_days.get()
        strict = self.adzeu_strict.get()

        def task(w: Worker) -> None:
            try:
                jobs = AdzunaProvider().search(role, country, pages, max_days_old=days,
                                               on_log=w.log, where=where, distance_km=radius,
                                               any_of=field)
            except SystemExit as exc:
                w.log(str(exc))
                return
            except Exception as exc:
                w.log(f"Adzuna FAILED: {exc}")
                return
            new = kept = 0
            for job in jobs:
                if not keep_adzuna_europe(job, strict):
                    continue
                kept += 1
                if self.store.upsert(job):
                    new += 1
                    w.found(job)
            w.log(f"{len(jobs)} returned · {kept} passed the robotics filter · {new} new")

        self.start(f"Adzuna {country.upper()} · {role or 'any role'}", task)

    def _panel_workday(self, f) -> None:

        ttk.Label(f, text="Search").grid(row=0, column=0, sticky="w", pady=3)
        self.wd_query = ttk.Combobox(f, width=28, values=[
            "Werkstudent", "working student robotics", "Praktikum", "internship",
            "thesis", "robotics", "mechatronics", "graduate"])
        self.wd_query.set("Werkstudent")
        self.wd_query.grid(row=0, column=1, sticky="w", padx=6)
        ttk.Label(f, text="Country").grid(row=0, column=2, sticky="w", padx=(18, 0))
        self.wd_country = ttk.Entry(f, width=16)
        self.wd_country.insert(0, "Germany")
        self.wd_country.grid(row=0, column=3, sticky="w", padx=6)
        # Under the "Employers" label, in the first column: a fifth column ran off the
        # panel's right edge at the default window width (2026-10-12).
        cap = ttk.Frame(f)
        cap.grid(row=1, column=0, sticky="sw", pady=(8, 4))
        ttk.Label(cap, text="Max per employer").pack(anchor="w")
        self.wd_max = tk.IntVar(value=100)
        ttk.Spinbox(cap, from_=10, to=500, increment=10, textvariable=self.wd_max,
                    width=5).pack(anchor="w", pady=(2, 0))

        ttk.Label(f, text="Employers").grid(row=1, column=0, sticky="nw", pady=(8, 0))
        box = ttk.Frame(f)
        box.grid(row=1, column=1, columnspan=3, sticky="w", pady=(8, 0))
        self.wd_list = tk.Listbox(box, selectmode="extended", height=6, width=40,
                                  exportselection=False)
        for s in WORKDAY_SITES:
            self.wd_list.insert("end", s.company)
        sb = ttk.Scrollbar(box, orient="vertical", command=self.wd_list.yview)
        self.wd_list.configure(yscrollcommand=sb.set)
        self.wd_list.pack(side="left")
        sb.pack(side="left", fill="y")

        ttk.Label(f, text="Add careers URL").grid(row=2, column=0, sticky="w", pady=(8, 0))
        self.wd_url = ttk.Entry(f, width=60)
        self.wd_url.grid(row=2, column=1, columnspan=3, sticky="w", padx=6, pady=(8, 0))
        ttk.Label(f, foreground=self.MUTED, wraplength=720, justify="left",
                  text="Big manufacturers (ZEISS, Airbus, ASML, NXP…) recruit on Workday. To add "
                       "another, open its careers page and paste any link containing "
                       "'myworkdayjobs.com'. Nothing selected = all employers.").grid(
            row=3, column=0, columnspan=4, sticky="w", pady=(6, 0))
        ttk.Button(f, text="Search Workday", style="Run.TButton",
                   command=self.run_workday).grid(row=4, column=1, sticky="w", pady=(12, 0))

    def run_workday(self) -> None:
        picked = self.wd_list.curselection()
        sites = [WORKDAY_SITES[i] for i in picked] if picked else list(WORKDAY_SITES)
        url = self.wd_url.get().strip()
        if url:
            try:
                sites.append(parse_workday_url(url))
            except ValueError as exc:
                messagebox.showerror("Not a Workday link", str(exc))
                return
        text = self.wd_query.get().strip()
        country = self.wd_country.get().strip()
        max_jobs = self.wd_max.get()

        def task(w: Worker) -> None:
            wb = WorkdayBoards()
            for site in sites:
                if w.cancelled.is_set():
                    return
                try:
                    jobs = wb.search(site, text, country, max_jobs=max_jobs, details=30,
                                     on_log=w.log, cancelled=w.cancelled,
                                     cached=self._cached_description)
                except Exception as exc:
                    w.log(f"{site.company}: FAILED — {exc}")
                    continue
                new = 0
                for job in jobs:
                    if self.store.upsert(job):
                        new += 1
                        w.found(job)
                w.log(f"{site.company}: {len(jobs)} roles, {new} new")

        self.start(f"Workday · {text or 'all'} · {len(sites)} employers", task)

    # ---------------- tab: research & discovery ----------------

    def _panel_research(self, f) -> None:
        saved = load_settings().get("discovery", {})

        ttk.Label(f, text="Keywords").grid(row=0, column=0, sticky="w", pady=3)
        self.res_query = ttk.Combobox(f, width=28, values=[
            "robotik", "mechatronik", "autonom", "robotics", "Hilfskraft", "Masterarbeit",
            "Doktorand", ""])
        self.res_query.set(saved.get("keywords", ""))
        self.res_query.grid(row=0, column=1, sticky="w", padx=6)
        ttk.Label(f, text="Region").grid(row=0, column=2, sticky="w", padx=(18, 0))
        self.disc_region = ttk.Combobox(f, width=10, state="readonly", values=list(DISCOVERY_REGIONS))
        self.disc_region.set(saved.get("region", "germany"))
        self.disc_region.grid(row=0, column=3, sticky="w", padx=6)
        self.disc_entry = tk.BooleanVar(value=saved.get("entry_only", True))
        ttk.Checkbutton(f, text="Skip senior / lead roles", variable=self.disc_entry).grid(
            row=0, column=4, sticky="w", padx=(12, 0))
        f.columnconfigure(5, weight=1)

        ttk.Label(f, text="Known institutes").grid(row=1, column=0, sticky="nw", pady=(8, 0))
        box = ttk.Frame(f)
        box.grid(row=1, column=1, columnspan=4, sticky="w", pady=(8, 0))
        self.res_sources: dict[str, tk.BooleanVar] = {}
        on = saved.get("institutes", list(RESEARCH_SOURCES))
        for i, (code, label) in enumerate(RESEARCH_SOURCES.items()):
            v = tk.BooleanVar(value=code in on)
            ttk.Checkbutton(box, text=label.replace(" (German Aerospace Center)", ""),
                            variable=v).grid(row=0, column=i, sticky="w", padx=(0, 14))
            self.res_sources[code] = v

        ttk.Label(f, text="Find new employers").grid(row=2, column=0, sticky="nw", pady=(8, 0))
        disc = ttk.Frame(f)
        disc.grid(row=2, column=1, columnspan=4, sticky="w", pady=(8, 0))
        on = saved.get("sources", ["crawl", "wikidata", "yc", "hn"])
        labels = {
            "crawl": "Company & startup job boards (Common Crawl)",
            "wikidata": "Institutes & engineering firms (Wikidata)",
            "yc": "Y Combinator startups",
            "hn": "Hacker News 'Who is hiring?'",
            "sites": "My own websites:",
        }
        self.disc_sources: dict[str, tk.BooleanVar] = {}
        for i, (code, label) in enumerate(labels.items()):
            v = tk.BooleanVar(value=code in on)
            ttk.Checkbutton(disc, text=label, variable=v).grid(row=i, column=0, sticky="w")
            self.disc_sources[code] = v
        self.disc_budget = tk.IntVar(value=saved.get("budget", 300))
        self.disc_site_budget = tk.IntVar(value=saved.get("site_budget", 80))
        for row, var, unit in ((0, self.disc_budget, "boards per run"),
                               (1, self.disc_site_budget, "sites per run")):
            cell = ttk.Frame(disc)
            cell.grid(row=row, column=1, sticky="w", padx=(10, 0))
            ttk.Spinbox(cell, from_=0, to=5000, increment=50, textvariable=var, width=6).pack(side="left")
            ttk.Label(cell, text=unit).pack(side="left", padx=4)
        self.disc_urls = ttk.Entry(disc, width=34)
        self.disc_urls.insert(0, saved.get("urls", ""))
        self.disc_urls.grid(row=4, column=1, sticky="w", padx=(10, 0))

        ttk.Label(f, style="Muted.TLabel", wraplength=600, justify="left",
                  text="Known institutes: HiWi, thesis, internship and PhD roles (empty keywords = "
                       "everything). New employers: Personio, Greenhouse, Ashby, Recruitee and "
                       "Workable boards from Common Crawl's index, plus career pages of institutes, "
                       "firms and startups — a batch per run, remembered between runs (the first "
                       "run downloads the index, a few minutes). Finds also appear under New "
                       "companies. Separate several websites with spaces.").grid(
            row=3, column=0, columnspan=5, sticky="w", pady=(6, 0))
        ttk.Button(f, text="Search", style="Run.TButton",
                   command=self.run_research).grid(row=4, column=1, sticky="w", pady=(10, 0))

    def run_research(self) -> None:
        sources = [c for c, v in self.res_sources.items() if v.get()]
        discover = [c for c, v in self.disc_sources.items() if v.get()]
        urls = self.disc_urls.get().split()
        if "sites" in discover and not urls:
            messagebox.showwarning("No websites", "Type at least one website, or untick "
                                                  "'My own websites'.")
            return
        if not sources and not discover:
            messagebox.showwarning("No sources", "Pick at least one institute or discovery source.")
            return
        kw = self.res_query.get().strip()
        region = self.disc_region.get()
        entry_only = self.disc_entry.get()
        budget, site_budget = self.disc_budget.get(), self.disc_site_budget.get()
        try:
            update_settings(discovery={"keywords": kw, "region": region, "entry_only": entry_only,
                                       "institutes": sources, "sources": discover, "budget": budget,
                                       "site_budget": site_budget, "urls": " ".join(urls)})
        except OSError:
            pass

        def keep(w: Worker, label: str, jobs: list[Job]) -> None:
            new = 0
            for job in jobs:
                if self.store.upsert(job):
                    new += 1
                    w.found(job)
            w.log(f"{label}: {len(jobs)} roles, {new} new")

        def task(w: Worker) -> None:
            feeds = ResearchFeeds()
            for src in sources:
                if w.cancelled.is_set():
                    return
                try:
                    keep(w, RESEARCH_SOURCES[src], feeds.search(src, kw, on_log=w.log))
                except Exception as exc:
                    w.log(f"{RESEARCH_SOURCES[src]}: FAILED — {exc}")
            if not discover or w.cancelled.is_set():
                return
            d = Discovery(region=region, keywords=kw, entry_only=entry_only,
                          on_log=w.log, cancelled=w.cancelled)
            for src in discover:
                if w.cancelled.is_set():
                    break
                keep(w, DISCOVERY_SOURCES[src], d.run([src], budget=budget,
                                                      site_budget=site_budget, urls=urls))
            for company in d.companies.values():
                self.radar.upsert(company)
            if d.companies:
                w.log(f"{len(d.companies)} employers added to New companies (signal: discovered)")
                self._ui(self.load_radar)

        self.start(f"Research & discovery · {kw or 'all'} · {region}", task)

    # ---------------- tab: application tracker ----------------

    TRACK_COLS = ("status", "fit", "title", "company", "applied", "follow_up", "notes")

    def _tab_apps(self, page) -> None:
        """Tracker and CV tailor side by side."""
        self._header(page, "Applications", "track what you applied to, tailor a CV for a job")
        panes = ttk.PanedWindow(page, orient="horizontal")
        panes.pack(fill="both", expand=True)
        left = ttk.Frame(panes, padding=(0, 0, 10, 0))
        right = ttk.Frame(panes, padding=(10, 0, 0, 0))
        panes.add(left, weight=1)
        panes.add(right, weight=1)
        ttk.Label(left, text="My applications", style="H2.TLabel").pack(anchor="w")
        ttk.Label(right, text="Tailor CV & cover letter", style="H2.TLabel").pack(anchor="w")
        self._panel_tracker(left)
        self._panel_ats(right)

    def _panel_tracker(self, f) -> None:

        self.tracker_summary = tk.StringVar(value="")
        ttk.Label(f, textvariable=self.tracker_summary, style="Muted.TLabel",
                  wraplength=480, justify="left").pack(anchor="w", pady=(2, 0))

        wrap = ttk.Frame(f)
        wrap.pack(fill="both", expand=True, pady=(4, 6))
        self.track_tree = ttk.Treeview(wrap, columns=self.TRACK_COLS, show="headings",
                                       height=10, selectmode="browse")
        widths = {"status": 74, "fit": 36, "title": 200, "company": 120,
                  "applied": 80, "follow_up": 84, "notes": 120}
        for c in self.TRACK_COLS:
            self.track_tree.heading(c, text=c.replace("_", "-").title())
            self.track_tree.column(c, width=widths[c], anchor="w",
                                   stretch=c in ("title", "company"))
        # Applied date and notes are in the editor below; the table keeps what you scan.
        self.track_tree.configure(displaycolumns=("status", "fit", "title", "company", "follow_up"))
        vs = ttk.Scrollbar(wrap, orient="vertical", command=self.track_tree.yview)
        self.track_tree.configure(yscrollcommand=vs.set)
        self.track_tree.pack(side="left", fill="both", expand=True)
        vs.pack(side="left", fill="y")
        self.track_tree.tag_configure("due", foreground=self.BAD)
        self.track_tree.bind("<<TreeviewSelect>>", self._on_track_select)
        self.track_tree.bind("<Double-1>", lambda _e: self._track_open())

        # The editor appears once an application is selected: empty fields with
        # nothing to edit were just clutter.
        self._track_ed = ed = ttk.Frame(f)
        ttk.Label(ed, text="Status").grid(row=0, column=0, sticky="w")
        self.tr_status = ttk.Combobox(ed, values=list(STATUSES), state="readonly", width=11)
        self.tr_status.grid(row=0, column=1, sticky="w", padx=(4, 12))
        ttk.Label(ed, text="Applied").grid(row=0, column=2, sticky="w")
        self.tr_applied = ttk.Entry(ed, width=11)
        self.tr_applied.grid(row=0, column=3, sticky="w", padx=(4, 12))
        ttk.Label(ed, text="Follow up").grid(row=0, column=4, sticky="w")
        self.tr_follow = ttk.Entry(ed, width=11)
        self.tr_follow.grid(row=0, column=5, sticky="w", padx=(4, 12))
        ttk.Label(ed, text="Notes").grid(row=1, column=0, sticky="w", pady=(4, 0))
        self.tr_notes = ttk.Entry(ed)
        self.tr_notes.grid(row=1, column=1, columnspan=5, sticky="we", padx=(4, 0), pady=(4, 0))
        ed.columnconfigure(5, weight=1)

        bar = ttk.Frame(ed)
        bar.grid(row=2, column=0, columnspan=6, sticky="w", pady=(8, 0))
        ttk.Button(bar, text="Save", style="Run.TButton",
                   command=self._track_save).pack(side="left")
        ttk.Button(bar, text="Open posting", command=self._track_open).pack(side="left", padx=6)
        ttk.Button(bar, text="Tailor CV →", command=self._track_tailor).pack(side="left")
        ttk.Label(ed, style="Muted.TLabel", text="Dates as 2026-09-30 · 'applied' sets a "
                  "follow-up 7 days out · red = follow-up due").grid(
            row=3, column=0, columnspan=6, sticky="w", pady=(6, 0))
        self.refresh_tracker()

    def refresh_tracker(self) -> None:
        if not hasattr(self, "track_tree"):
            return
        self.track_tree.delete(*self.track_tree.get_children())
        today = datetime.now().date().isoformat()
        counts: dict[str, int] = {}
        due = 0
        for r in self.store.tracked():
            job = Job.from_row(r)
            counts[job.status] = counts.get(job.status, 0) + 1
            is_due = bool(job.follow_up) and job.follow_up <= today
            due += is_due
            self.track_tree.insert("", "end", iid=job.job_id, tags=("due",) if is_due else (),
                                   values=(job.status, job.fit_score or "", job.title, job.company,
                                           job.applied_at, job.follow_up, job.notes))
        parts = [f"{counts[s]} {s}" for s in STATUSES if counts.get(s)]
        self.tracker_summary.set(
            (" · ".join(parts) or "Nothing tracked yet. Under Jobs, select a job and use Track ▾.")
            + (f"   ⚠ {due} follow-up(s) due" if due else ""))
        self.set_badge("apps", f"{due} due" if due else "")

    def _track_current(self) -> Job | None:
        sel = self.track_tree.selection()
        if not sel:
            return None
        r = self.store.get(sel[0])
        return Job.from_row(r) if r else None

    def _on_track_select(self, _e=None) -> None:
        job = self._track_current()
        if not job:
            self._track_ed.pack_forget()
            return
        if not self._track_ed.winfo_ismapped():
            self._track_ed.pack(fill="x")
        self.tr_status.set(job.status)
        for entry, val in ((self.tr_applied, job.applied_at), (self.tr_follow, job.follow_up),
                           (self.tr_notes, job.notes)):
            entry.delete(0, "end")
            entry.insert(0, val or "")

    def _track_save(self) -> None:
        job = self._track_current()
        if not job:
            messagebox.showinfo("Nothing selected", "Select an application first.")
            return
        for label, val in (("Applied", self.tr_applied.get().strip()),
                           ("Follow up", self.tr_follow.get().strip())):
            if val and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", val):
                messagebox.showerror("Bad date", f"{label} must look like 2026-09-30.")
                return
        new_status = self.tr_status.get()
        stamped = new_status == "applied" and new_status != job.status
        if new_status and new_status != job.status:
            self.store.set_status(job.job_id, new_status)
        applied, follow = self.tr_applied.get().strip(), self.tr_follow.get().strip()
        # Changing the status to "applied" stamps today and a follow-up 7 days out;
        # empty date fields then mean "use those", not "clear them" - they overwrote
        # the stamped dates with "" (2026-10-12). Otherwise an empty field clears.
        self.store.set_tracking(job.job_id, notes=self.tr_notes.get().strip(),
                                applied_at=None if stamped and not applied else applied,
                                follow_up=None if stamped and not follow else follow)
        r = self.store.get(job.job_id)
        if r is not None and job.job_id in self.rows:
            self.rows[job.job_id] = Job.from_row(r)
            if self.tree.exists(job.job_id):
                self.tree.item(job.job_id, values=self._values(self.rows[job.job_id]))
        self.refresh_tracker()
        if self.track_tree.exists(job.job_id):
            self.track_tree.selection_set(job.job_id)
        self.log(f"saved: {job.title}")

    def _track_open(self) -> None:
        job = self._track_current()
        if job and job.url:
            webbrowser.open(job.url)

    def _track_tailor(self) -> None:
        job = self._track_current()
        if job:
            self.prefill_ats(job)

    # ---------------- tab: daily sweep ----------------

    SWEEP_SOURCES = (("ba", "Arbeitsagentur"), ("personio", "Personio"),
                     ("workday", "Workday"), ("research", "Research institutes"),
                     ("boards", "Graduate employer boards"), ("eures", "EURES"),
                     ("adzuna_eu", "Adzuna Europe (needs key)"),
                     ("us_asia_boards", "US & Asia employer boards"),
                     ("usajobs", "USAJOBS (needs key)"), ("adzuna", "Adzuna (needs key)"),
                     ("mcf", "MyCareersFuture (SG)"))

    def _section(self, parent, title: str, summary) -> ttk.Frame:
        """A closed section: a link line 'Title ▸  (summary)' that opens a body frame
        below it. `summary()` returns the short text shown while it is closed.
        Sections in one parent open one at a time: with "Search terms" and "Suggested
        keywords" both open the Daily sweep window grew past the screen and hid its
        Save button (2026-11-09)."""
        head = ttk.Button(parent, style="Link.TButton")
        head.pack(anchor="w", pady=(8, 0))
        body = ttk.Frame(parent, padding=(16, 2, 0, 4))
        state = {"open": False}
        siblings = parent.__dict__.setdefault("_sections", [])

        def paint() -> None:
            text = summary() if callable(summary) else summary
            arrow = "▾" if state["open"] else "▸"
            head.configure(text=f"{title} {arrow}" + (f"   ({text})" if text else ""))

        def close() -> None:
            if state["open"]:
                state["open"] = False
                body.pack_forget()
                paint()

        def toggle() -> None:
            if not state["open"]:
                for other in siblings:
                    if other is not close:
                        other()
            state["open"] = not state["open"]
            if state["open"]:
                body.pack(fill="x", after=head)
            else:
                body.pack_forget()
            paint()

        siblings.append(close)
        head.configure(command=toggle)
        body.repaint = paint
        self.after_idle(paint)
        return body

    def _open_sweep_settings(self) -> None:
        dlg = getattr(self, "_sweep_dlg", None)
        if dlg is not None and dlg.winfo_exists():
            dlg.lift()
            return
        dlg = tk.Toplevel(self)
        dlg.after(20, lambda d=dlg: self._dark_title_bar(d))
        dlg.title("Daily sweep settings")
        dlg.transient(self)
        dlg.configure(bg=self.BG)
        self._sweep_dlg = dlg
        f = ttk.Frame(dlg, padding=16)
        f.pack(fill="both", expand=True)
        cfg = daily_sweep.load_config()

        ttk.Label(f, text="Daily sweep", style="H2.TLabel").pack(anchor="w")
        ttk.Label(f, style="Muted.TLabel", wraplength=520, justify="left",
                  text="Runs every ticked source once a day and flags new jobs that fit you. "
                       "Open a section below to change what it searches.").pack(
            anchor="w", pady=(2, 10))

        # ── what most people change: the alert threshold and the schedule ──
        essentials = ttk.Frame(f)
        essentials.pack(fill="x")
        ttk.Label(essentials, text="Alert when fit ≥").grid(row=0, column=0, sticky="w", pady=3)
        self.sw_min_fit = tk.IntVar(value=int(cfg.get("min_fit", 50)))
        ttk.Spinbox(essentials, from_=0, to=100, increment=5, textvariable=self.sw_min_fit,
                    width=4).grid(row=0, column=1, sticky="w", padx=6)
        ttk.Label(essentials, text="Windows task: run daily at").grid(row=1, column=0, sticky="w",
                                                                     pady=3)
        task = ttk.Frame(essentials)
        task.grid(row=1, column=1, sticky="w", padx=6)
        self.sw_time = ttk.Entry(task, width=6)
        self.sw_time.insert(0, "09:00")
        self.sw_time.pack(side="left")
        ttk.Button(task, text="Install", command=self._sweep_install).pack(side="left", padx=6)
        ttk.Button(task, text="Remove", command=self._sweep_uninstall).pack(side="left")

        # ── sources ──
        self.sw_sources: dict[str, tk.BooleanVar] = {}

        def sources_summary() -> str:
            on = [label.split(" (")[0] for code, label in self.SWEEP_SOURCES
                  if self.sw_sources[code].get()]
            if not on:
                return "none ticked"
            text = ", ".join(on)
            return text if len(text) <= 60 else f"{len(on)} of {len(self.SWEEP_SOURCES)} ticked"

        src = self._section(f, "Sources", sources_summary)
        for i, (code, label) in enumerate(self.SWEEP_SOURCES):
            v = tk.BooleanVar(value=bool(cfg["sources"].get(code)))
            ttk.Checkbutton(src, text=label, variable=v, command=lambda: src.repaint()).grid(
                row=i // 2, column=i % 2, sticky="w", padx=(0, 18))
            self.sw_sources[code] = v

        # ── startup & notifications ──
        self.sw_notify = tk.BooleanVar(value=bool(cfg.get("notify", True)))
        self.sw_on_start = tk.BooleanVar(value=bool(cfg.get("run_on_app_start", True)))

        def notes_summary() -> str:
            parts = [t for t, v in (("notification", self.sw_notify),
                                    ("runs when the app opens", self.sw_on_start)) if v.get()]
            return ", ".join(parts) or "both off"

        notes = self._section(f, "Startup & notifications", notes_summary)
        ttk.Checkbutton(notes, text="Windows notification", variable=self.sw_notify,
                        command=lambda: notes.repaint()).pack(anchor="w")
        ttk.Checkbutton(notes, text="Run when the app opens (if not run today)",
                        variable=self.sw_on_start, command=lambda: notes.repaint()).pack(anchor="w")

        # ── search terms per source ──
        terms = self._section(f, "Search terms", "Arbeitsagentur, Workday, research, Adzuna, "
                                                 "US & Asia")
        ttk.Label(terms, text="Arbeitsagentur searches  (one per line:  query | near | radius km)").pack(anchor="w")
        self.sw_ba = tk.Text(terms, height=5, width=56, wrap="none", font=("Consolas", 9),
                             relief="solid", borderwidth=1)
        self.sw_ba.pack(fill="x")
        self.sw_ba.insert("1.0", "\n".join(
            f"{s['query']} | {s.get('where', '')} | {s.get('radius', 0)}"
            for s in cfg["ba"]["searches"]))
        grid = ttk.Frame(terms)
        grid.pack(fill="x", pady=(6, 0))
        pad = dict(sticky="w", pady=2)

        def entry(row: int, label: str, value: str, width: int = 40) -> ttk.Entry:
            ttk.Label(grid, text=label).grid(row=row, column=0, **pad)
            e = ttk.Entry(grid, width=width)
            e.insert(0, value)
            e.grid(row=row, column=1, columnspan=3, padx=6, **pad)
            return e

        self.sw_wd = entry(0, "Workday searches", ", ".join(cfg["workday"]["queries"]))
        self.sw_res = entry(1, "Research keywords", ", ".join(cfg["research"]["keywords"]))
        ae = cfg["adzuna_eu"]
        self.sw_ae_roles = entry(2, "Adzuna Europe roles", ", ".join(ae.get("roles", [])))
        self.sw_ae_fields = entry(3, "Adzuna field words", ae.get("fields", ""))
        ttk.Label(grid, text="Adzuna countries").grid(row=4, column=0, **pad)
        place = ttk.Frame(grid)
        place.grid(row=4, column=1, columnspan=3, padx=6, **pad)
        self.sw_ae_countries = ttk.Entry(place, width=12)
        self.sw_ae_countries.insert(0, ", ".join(ae.get("countries", [])))
        self.sw_ae_countries.pack(side="left")
        ttk.Label(place, text="near").pack(side="left", padx=(8, 4))
        self.sw_ae_where = ttk.Entry(place, width=12)
        self.sw_ae_where.insert(0, ae.get("where", ""))
        self.sw_ae_where.pack(side="left")
        self.sw_ae_radius = tk.IntVar(value=int(ae.get("radius", 100)))
        ttk.Spinbox(place, from_=0, to=300, increment=25, textvariable=self.sw_ae_radius,
                    width=5).pack(side="left", padx=(8, 4))
        ttk.Label(place, text="km").pack(side="left")
        ttk.Label(grid, style="Muted.TLabel", wraplength=480, justify="left",
                  text="Adzuna Europe countries: " + ", ".join(ADZUNA_EUROPE) + ". Leave roles or "
                       "field words empty to use each country's own-language defaults.").grid(
            row=5, column=1, columnspan=3, padx=6, sticky="w")
        ua = cfg["us_asia"]
        self.sw_ua_fields = entry(6, "US & Asia searches", ", ".join(ua.get("fields", [])))
        ttk.Label(grid, text="US & Asia Adzuna").grid(row=7, column=0, **pad)
        row4 = ttk.Frame(grid)
        row4.grid(row=7, column=1, columnspan=3, padx=6, **pad)
        self.sw_ua_countries = ttk.Entry(row4, width=14)
        self.sw_ua_countries.insert(0, ", ".join(ua.get("adzuna_countries", [])))
        self.sw_ua_countries.pack(side="left")
        ttk.Label(row4, text="(us, in, sg, au, nz)   posted within").pack(side="left", padx=4)
        self.sw_ua_days = tk.IntVar(value=int(ua.get("days", 3)))
        ttk.Spinbox(row4, from_=1, to=30, textvariable=self.sw_ua_days, width=4).pack(side="left")
        ttk.Label(row4, text="days").pack(side="left", padx=4)

        # ── search keywords related to the profile's skills (fit_score.py) ──
        try:
            prof = json.loads(Path(self.ats_profile_path.get().strip()).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            prof = None
        current = (cfg["workday"]["queries"] + cfg["research"]["keywords"]
                   + [b["query"] for b in cfg["ba"]["searches"]]
                   + cfg["adzuna_eu"].get("roles", []) + cfg["us_asia"].get("fields", []))
        stored = fit_score.load_related()
        sugg = fit_score.related_keywords(stored, prof, exclude=current)
        sk = self._section(f, "Suggested keywords",
                           lambda: f"{len(sugg)} related to your profile's skills" if sugg
                           else "none yet")
        ttk.Label(sk, style="Muted.TLabel", wraplength=480, justify="left",
                  text="Other words job ads use for the skills in your profile, from the EU skills "
                       "database (ESCO) and your local model. They are looked up after each "
                       "profile change. Adding one only widens the searches - your CV and "
                       "letters never claim it.").pack(anchor="w")
        when = stored.get("updated", "").replace("T", " ")[:16]
        ttk.Label(sk, style="Muted.TLabel",
                  text=f"Last looked up: {when}" if when else "Not looked up yet.").pack(anchor="w")
        lb = tk.Listbox(sk, selectmode="extended", height=8, width=64, font=("Consolas", 9),
                        relief="solid", borderwidth=1, bg=self.BG, fg=self.TEXT,
                        selectbackground=self.SELECT, selectforeground="white")
        lb.pack(fill="x", pady=(4, 0))
        for kw, skill, src in sugg:
            lb.insert("end", f"{kw:<34} for {skill} ({src})")
        row5 = ttk.Frame(sk)
        row5.pack(fill="x", pady=(4, 0))
        ttk.Label(row5, text="Add to").pack(side="left")
        targets = {"Research keywords": self.sw_res, "Workday searches": self.sw_wd,
                   "US & Asia searches": self.sw_ua_fields, "Adzuna Europe roles": self.sw_ae_roles,
                   "Arbeitsagentur searches": None}
        target = ttk.Combobox(row5, values=list(targets), state="readonly", width=24)
        target.set("Research keywords")
        target.pack(side="left", padx=6)

        def add_selected() -> None:
            picked = [sugg[i][0] for i in lb.curselection()]
            box = targets[target.get()]
            for kw in picked:
                if box is None:          # Arbeitsagentur: one search per line
                    self.sw_ba.insert("end", ("" if self.sw_ba.get("end-2c") == "\n" else "\n")
                                      + f"{kw} |  | 0")
                    continue
                have = [x.strip().lower() for x in box.get().split(",") if x.strip()]
                if kw.lower() not in have:
                    box.insert("end", (", " if box.get().strip() else "") + kw)
            for i in reversed(lb.curselection()):
                lb.delete(i)
                sugg.pop(i)
            sk.repaint()                  # "N related ..." counts what is left
            if picked:
                self.log(f"[skills] Added {', '.join(picked)} to {target.get()} - press Save to keep.")

        ttk.Button(row5, text="Add selected", command=add_selected).pack(side="left")
        ttk.Button(row5, text="Look up again",
                   command=lambda: (self._related_skills(force=True),
                                    self.log("[skills] Looking up again in the background; reopen "
                                             "this window when it says it is done."))
                   ).pack(side="left", padx=6)

        btns = ttk.Frame(f)
        btns.pack(side="bottom", fill="x", pady=(16, 0))
        ttk.Button(btns, text="Close", command=dlg.destroy).pack(side="right")
        ttk.Button(btns, text="Save", style="Run.TButton",
                   command=lambda: (self._sweep_save(), dlg.destroy())).pack(side="right", padx=6)

    def _sweep_dialog_open(self) -> bool:
        dlg = getattr(self, "_sweep_dlg", None)
        return dlg is not None and dlg.winfo_exists()

    def _sweep_collect(self) -> dict:
        cfg = daily_sweep.load_config()
        if not self._sweep_dialog_open():
            return cfg
        cfg["sources"] = {k: v.get() for k, v in self.sw_sources.items()}
        cfg["min_fit"] = int(self.sw_min_fit.get())
        cfg["notify"] = self.sw_notify.get()
        cfg["run_on_app_start"] = self.sw_on_start.get()
        searches = []
        for line in self.sw_ba.get("1.0", "end").splitlines():
            parts = [p.strip() for p in line.split("|")]
            if not parts or not parts[0]:
                continue
            radius = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 50
            searches.append({"query": parts[0], "where": parts[1] if len(parts) > 1 else "",
                             "radius": radius})
        cfg["ba"]["searches"] = searches
        cfg["workday"]["queries"] = [q.strip() for q in self.sw_wd.get().split(",") if q.strip()]
        cfg["research"]["keywords"] = [q.strip() for q in self.sw_res.get().split(",") if q.strip()]
        cfg["us_asia"]["fields"] = [q.strip() for q in self.sw_ua_fields.get().split(",")
                                    if q.strip()]
        cfg["us_asia"]["adzuna_countries"] = [
            c.strip().lower() for c in self.sw_ua_countries.get().split(",")
            if c.strip().lower() in AdzunaProvider.US_ASIA]
        cfg["us_asia"]["days"] = int(self.sw_ua_days.get())
        cfg["adzuna_eu"]["roles"] = [q.strip() for q in self.sw_ae_roles.get().split(",")
                                     if q.strip()]
        cfg["adzuna_eu"]["fields"] = self.sw_ae_fields.get().strip()
        cfg["adzuna_eu"].pop("queries", None)
        cfg["adzuna_eu"]["countries"] = [
            c.strip().lower() for c in self.sw_ae_countries.get().split(",")
            if c.strip().lower() in ADZUNA_EUROPE]
        cfg["adzuna_eu"]["where"] = self.sw_ae_where.get().strip()
        cfg["adzuna_eu"]["radius"] = int(self.sw_ae_radius.get())
        return cfg

    def _sweep_save(self) -> None:
        daily_sweep.save_config(self._sweep_collect())
        self.log(f"sweep settings saved → {daily_sweep.CONFIG_PATH} (section \"sweep\")")
        self._sweep_refresh_status()

    def _sweep_refresh_status(self) -> None:
        state = daily_sweep.load_state()
        parts = []
        if state.get("last_run_at"):
            s = state.get("last_summary") or {}
            parts.append(f"last run {state['last_run_at'].replace('T', ' ')[:16]}: "
                         f"{s.get('new_total', 0)} new, {s.get('new_good_fit', 0)} good fit")
        else:
            parts.append("never run")
        parts.append("done for today" if daily_sweep.ran_today(state) else "not run today")
        try:
            nxt = daily_sweep.task_installed()
        except OSError:
            nxt = ""
        parts.append(f"Windows task next {nxt}" if nxt else "no Windows task")
        self.sw_status.set("\n".join(parts))

    def _sweep_task(self, force: bool):
        def task(w: Worker) -> None:
            daily_sweep.run_sweep(force=force, log=w.log, cancelled=w.cancelled,
                                  on_job=w.found, store=self.store)
            self._ui(self._sweep_refresh_status)
        return task

    def run_sweep_now(self) -> None:
        if self._sweep_dialog_open():
            daily_sweep.save_config(self._sweep_collect())
        force = False
        if daily_sweep.ran_today():
            if not messagebox.askyesno(
                    "Already ran today",
                    "The daily sweep already ran today. It's limited to once per day to "
                    "stay polite to the job sites.\n\nRun it again anyway?"):
                return
            force = True
        self.start("Daily sweep", self._sweep_task(force))

    def _maybe_auto_sweep(self) -> None:
        cfg = daily_sweep.load_config()
        if not cfg.get("run_on_app_start") or daily_sweep.ran_today():
            return
        if self.worker and self.worker.is_alive():
            return
        self.log("Daily sweep hasn't run today — starting it now (turn off under Settings → Daily sweep).")
        self.start("Daily sweep", self._sweep_task(False))

    def _sweep_install(self) -> None:
        at = self.sw_time.get().strip()
        if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", at):
            messagebox.showerror("Bad time", "Use 24h HH:MM, e.g. 09:00.")
            return
        if not messagebox.askyesno(
                "Install daily task", parent=self._sweep_dlg, message=
                f"Create a Windows Task Scheduler entry '{daily_sweep.TASK_NAME}' that runs "
                f"the sweep every day at {at} for your user account?\n\n"
                f"Command: {daily_sweep._task_command()}"):
            return
        try:
            self.log(daily_sweep.install_task(at))
        except (RuntimeError, OSError) as exc:
            messagebox.showerror("Could not create task", str(exc))
        self._sweep_refresh_status()

    def _sweep_uninstall(self) -> None:
        try:
            self.log(daily_sweep.uninstall_task())
        except (RuntimeError, OSError) as exc:
            messagebox.showerror("Could not remove task", str(exc))
        self._sweep_refresh_status()

    # ---------------- tab: web search (JobSpy) ----------------

    def _panel_jobspy(self, f) -> None:

        ttk.Label(f, text="Search term").grid(row=0, column=0, sticky="w", pady=3)
        self.jobspy_query = ttk.Entry(f, width=34)
        self.jobspy_query.insert(0, "robotics graduate engineer")
        self.jobspy_query.grid(row=0, column=1, sticky="w", padx=6)

        ttk.Label(f, text="Location").grid(row=0, column=2, sticky="w", padx=(18, 0))
        self.jobspy_location = ttk.Entry(f, width=24)
        self.jobspy_location.insert(0, "Germany")
        self.jobspy_location.grid(row=0, column=3, sticky="w", padx=6)

        ttk.Label(f, text="Country (Indeed / Glassdoor)").grid(row=1, column=0, sticky="w", pady=3)
        self.jobspy_country = ttk.Combobox(f, width=22,
                                           values=sorted(c.title() for c in INDEED_COUNTRIES))
        self.jobspy_country.set("Germany")
        self.jobspy_country.grid(row=1, column=1, sticky="w", padx=6)

        ttk.Label(f, text="Pages (~20 results each)").grid(row=1, column=2, sticky="w", padx=(18, 0))
        self.jobspy_pages = tk.IntVar(value=1)
        ttk.Spinbox(f, from_=1, to=10, textvariable=self.jobspy_pages, width=5).grid(
            row=1, column=3, sticky="w", padx=6)

        sites_box = ttk.Frame(f)
        sites_box.grid(row=2, column=0, columnspan=4, sticky="w", pady=(10, 0))
        ttk.Label(sites_box, text="Sites:").pack(side="left", padx=(0, 8))
        self.jobspy_sites: dict[str, tk.BooleanVar] = {}
        for site in DEFAULT_SITES:
            var = tk.BooleanVar(value=site in ("indeed", "linkedin"))
            self.jobspy_sites[site] = var
            ttk.Checkbutton(sites_box, text=site, variable=var).pack(side="left", padx=6)

        self.jobspy_remote = tk.BooleanVar(value=False)
        ttk.Checkbutton(f, text="Remote only", variable=self.jobspy_remote).grid(
            row=3, column=1, sticky="w", pady=(8, 0))
        ttk.Label(f, text="Posted within hours (0 = any)").grid(
            row=3, column=2, sticky="w", padx=(18, 0), pady=(8, 0))
        self.jobspy_hours = tk.IntVar(value=0)
        ttk.Spinbox(f, from_=0, to=720, increment=24, textvariable=self.jobspy_hours,
                    width=5).grid(row=3, column=3, sticky="w", padx=6, pady=(8, 0))

        hint = ttk.Label(f, foreground=self.MUTED, wraplength=680, justify="left",
                         text="Searches LinkedIn / Indeed / Glassdoor / ZipRecruiter by keyword "
                              "and location, in any country. Use it when an employer has no public "
                              "board of its own. Needs python-jobspy installed (see the install "
                              "note in requirements.txt).")
        hint.grid(row=4, column=0, columnspan=4, sticky="w", pady=(10, 0))

        ttk.Button(f, text="Search", style="Run.TButton",
                   command=self.run_jobspy).grid(row=5, column=1, sticky="w", pady=(12, 0))

    def run_jobspy(self) -> None:
        query = self.jobspy_query.get().strip()
        if not query:
            messagebox.showwarning("No search term", "Type something to search for.")
            return
        location = self.jobspy_location.get().strip()
        country = self.jobspy_country.get().strip()
        sites = [site for site, var in self.jobspy_sites.items() if var.get()]
        if not sites:
            messagebox.showwarning("No sites", "Pick at least one job board to search.")
            return
        pages = self.jobspy_pages.get()
        remote = self.jobspy_remote.get()
        hours = self.jobspy_hours.get()

        def task(w: Worker) -> None:
            try:
                provider = JobSpyProvider(site_name=sites, country_indeed=country,
                                          hours_old=hours or None)
            except SystemExit as exc:
                w.log(str(exc))
                return
            try:
                jobs = list(provider.search(query, location, pages, remote))
            except Exception as exc:
                w.log(f"FAILED: {exc}")
                return
            new = 0
            for job in jobs:
                if self.store.upsert(job):
                    new += 1
                    w.found(job)
            w.log(f"{len(jobs)} returned, {new} new")

        self.start(f"JobSpy · {query}", task)

    # ---------------- tab: US & Asia ----------------

    def _need_keys(self, source: str, names: tuple[str, ...]) -> bool:
        """True if every key is set; otherwise offer to open the API keys dialog."""
        missing = [n for n in names if not os.environ.get(n)]
        if not missing:
            return True
        if messagebox.askyesno(
                "API key needed",
                f"{source} needs {', '.join(missing)}.\n\nOpen the API keys window to add it?"):
            self._open_api_keys()
        return False

    def _store_us_asia(self, jobs: list[Job], w: Worker, strict: bool) -> None:
        """Same filter as job_sources._keep: robotics/mechatronics
        roles, no senior titles, and with strict only explicit entry level."""
        new = kept = 0
        for job in jobs:
            ok, _ = us_asia_keep(job, strict)
            if not ok:
                continue
            kept += 1
            if self.store.upsert(job):
                new += 1
                w.found(job)
        w.log(f"{len(jobs)} returned · {kept} passed the robotics filter · {new} new")

    def _panel_usajobs(self, f) -> None:
        ttk.Label(f, text="Field").grid(row=0, column=0, sticky="w", pady=3)
        self.usa_field = ttk.Combobox(f, width=28, values=[
            "robotics", "mechatronics", "mechanical engineer", "electrical engineer",
            "controls engineer", "computer engineer"])
        self.usa_field.set("robotics")
        self.usa_field.grid(row=0, column=1, sticky="w", padx=6)
        ttk.Label(f, text="Location").grid(row=0, column=2, sticky="w", padx=(18, 0))
        self.usa_location = ttk.Entry(f, width=20)
        self.usa_location.grid(row=0, column=3, sticky="w", padx=6)

        ttk.Label(f, text="Pages (100 each)").grid(row=1, column=0, sticky="w", pady=3)
        self.usa_pages = tk.IntVar(value=2)
        ttk.Spinbox(f, from_=1, to=10, textvariable=self.usa_pages, width=5).grid(
            row=1, column=1, sticky="w", padx=6)
        self.usa_all_grades = tk.BooleanVar(value=False)
        ttk.Checkbutton(f, text="All pay grades (default: GS 05-12, where graduate roles sit)",
                        variable=self.usa_all_grades).grid(row=1, column=2, columnspan=2,
                                                           sticky="w", padx=(18, 0))
        ttk.Label(f, foreground=self.MUTED, wraplength=720, justify="left",
                  text="US federal jobs from the official USAJOBS API. Needs a free key and the "
                       "email you registered it with (Settings → API keys). Most federal "
                       "robotics work (NASA, Navy labs, DoE) is ITAR-restricted to US citizens "
                       "or permanent residents.").grid(
            row=2, column=0, columnspan=4, sticky="w", pady=(6, 0))
        ttk.Button(f, text="Search USAJOBS", style="Run.TButton",
                   command=self.run_usajobs).grid(row=3, column=1, sticky="w", pady=(12, 0))

    def run_usajobs(self) -> None:
        if not self._need_keys("USAJOBS", ("USAJOBS_API_KEY", "USAJOBS_EMAIL")):
            return
        field = self.usa_field.get().strip() or "robotics"
        location = self.usa_location.get().strip()
        pages = self.usa_pages.get()
        entry_level = not self.usa_all_grades.get()

        def task(w: Worker) -> None:
            try:
                jobs = USAJobsProvider().search(field, pages, location, entry_level, on_log=w.log)
            except SystemExit as exc:
                w.log(str(exc))
                return
            except Exception as exc:
                w.log(f"USAJOBS FAILED: {exc}")
                return
            self._store_us_asia(jobs, w, strict=False)

        self.start(f"USAJOBS · {field}", task)

    ADZUNA_COUNTRIES = AdzunaProvider.US_ASIA

    def _panel_adzuna(self, f) -> None:
        ttk.Label(f, text="Search").grid(row=0, column=0, sticky="w", pady=3)
        self.adz_field = ttk.Combobox(f, width=28, values=[
            "mechatronics engineer", "robotics engineer", "graduate engineer trainee",
            "automation engineer", "controls engineer"])
        self.adz_field.set("mechatronics engineer")
        self.adz_field.grid(row=0, column=1, sticky="w", padx=6)
        ttk.Label(f, text="Country").grid(row=0, column=2, sticky="w", padx=(18, 0))
        self.adz_country = ttk.Combobox(
            f, width=18, state="readonly",
            values=[f"{c} · {n}" for c, n in self.ADZUNA_COUNTRIES.items()])
        self.adz_country.set("us · United States")
        self.adz_country.grid(row=0, column=3, sticky="w", padx=6)

        ttk.Label(f, text="Pages (50 each)").grid(row=1, column=0, sticky="w", pady=3)
        self.adz_pages = tk.IntVar(value=2)
        ttk.Spinbox(f, from_=1, to=10, textvariable=self.adz_pages, width=5).grid(
            row=1, column=1, sticky="w", padx=6)
        ttk.Label(f, text="Posted within days").grid(row=1, column=2, sticky="w", padx=(18, 0))
        self.adz_days = tk.IntVar(value=30)
        ttk.Spinbox(f, from_=1, to=90, textvariable=self.adz_days, width=5).grid(
            row=1, column=3, sticky="w", padx=6)
        self.adz_strict = tk.BooleanVar(value=False)
        ttk.Checkbutton(f, text="Only explicit graduate / junior / entry-level roles",
                        variable=self.adz_strict).grid(row=2, column=1, columnspan=3,
                                                       sticky="w", pady=4)
        ttk.Label(f, foreground=self.MUTED, wraplength=720, justify="left",
                  text="Job aggregator covering the US, India, Singapore, Australia and New "
                       "Zealand. Needs a free app ID and key (Settings → API keys).").grid(
            row=3, column=0, columnspan=4, sticky="w", pady=(6, 0))
        ttk.Button(f, text="Search Adzuna", style="Run.TButton",
                   command=self.run_adzuna).grid(row=4, column=1, sticky="w", pady=(12, 0))

    def run_adzuna(self) -> None:
        if not self._need_keys("Adzuna", ("ADZUNA_APP_ID", "ADZUNA_APP_KEY")):
            return
        field = self.adz_field.get().strip() or "mechatronics engineer"
        country = self.adz_country.get().split(" ", 1)[0]
        pages = self.adz_pages.get()
        days = self.adz_days.get()
        strict = self.adz_strict.get()

        def task(w: Worker) -> None:
            try:
                jobs = AdzunaProvider().search(field, country, pages, max_days_old=days,
                                               on_log=w.log)
            except SystemExit as exc:
                w.log(str(exc))
                return
            except Exception as exc:
                w.log(f"Adzuna FAILED: {exc}")
                return
            self._store_us_asia(jobs, w, strict)

        self.start(f"Adzuna {country.upper()} · {field}", task)

    def _panel_mcf(self, f) -> None:
        ttk.Label(f, text="Search").grid(row=0, column=0, sticky="w", pady=3)
        self.mcf_field = ttk.Combobox(f, width=28, values=[
            "robotics", "mechatronics", "automation engineer", "graduate engineer"])
        self.mcf_field.set("robotics")
        self.mcf_field.grid(row=0, column=1, sticky="w", padx=6)
        ttk.Label(f, text="Pages (100 each)").grid(row=0, column=2, sticky="w", padx=(18, 0))
        self.mcf_pages = tk.IntVar(value=2)
        ttk.Spinbox(f, from_=1, to=10, textvariable=self.mcf_pages, width=5).grid(
            row=0, column=3, sticky="w", padx=6)
        self.mcf_strict = tk.BooleanVar(value=False)
        ttk.Checkbutton(f, text="Only explicit graduate / junior / entry-level roles",
                        variable=self.mcf_strict).grid(row=1, column=1, columnspan=3,
                                                       sticky="w", pady=4)
        ttk.Label(f, foreground=self.MUTED, wraplength=720, justify="left",
                  text="Singapore's national job portal. No key needed, and every listing "
                       "shows a salary range. Its search service is unofficial and has moved "
                       "before, so if it stops answering, the activity log says which "
                       "addresses were tried.").grid(
            row=2, column=0, columnspan=4, sticky="w", pady=(6, 0))
        ttk.Button(f, text="Search MyCareersFuture", style="Run.TButton",
                   command=self.run_mcf).grid(row=3, column=1, sticky="w", pady=(12, 0))

    def run_mcf(self) -> None:
        field = self.mcf_field.get().strip() or "robotics"
        pages = self.mcf_pages.get()
        strict = self.mcf_strict.get()

        def task(w: Worker) -> None:
            try:
                jobs = MyCareersFutureProvider().search(field, pages, on_log=w.log)
            except Exception as exc:
                w.log(f"MyCareersFuture FAILED: {exc}")
                return
            self._store_us_asia(jobs, w, strict)

        self.start(f"MyCareersFuture · {field}", task)

    def _panel_markets(self, f) -> None:
        text = tk.Text(f, height=12, wrap="word", font=("TkDefaultFont", 9),
                       relief="flat", background=self.cget("background"))
        sb = ttk.Scrollbar(f, orient="vertical", command=text.yview)
        text.configure(yscrollcommand=sb.set)
        text.pack(side="left", fill="both", expand=True)
        sb.pack(side="left", fill="y")
        text.tag_configure("h", font=("TkDefaultFont", 10, "bold"))
        text.insert("end", "US and Asia-Pacific employer boards: Find jobs → PhD & research → Graduate "
                           "employer boards → Region.\n\n")
        for r in US_ASIA_REGIONS.values():
            text.insert("end", f"{r.name}\n", "h")
            text.insert("end", f"Entry-level terms: {', '.join(r.grad_terms[:5])}\n")
            if r.note:
                text.insert("end", f"{r.note}\n")
            text.insert("end", "\n")
        text.insert("end", "European markets (EURES)\n", "h")
        for code, m in sorted(MARKETS.items()):
            text.insert("end", f"{code} {m.name}: {', '.join(m.cities[:4])}"
                               + (f". {m.note}" if m.note else "") + "\n")
        text.configure(state="disabled")

    # ---------------- health checks (Settings) ----------------

    # ---------------- page: settings ----------------

    def _page_settings(self, page) -> None:
        self._header(page, "Settings", "set once; the other pages use these")
        top = ttk.Frame(page)
        top.pack(fill="x")

        cv = ttk.LabelFrame(top, text=" CV generator and lookups (Claude) ",
                            padding=10)
        cv.pack(side="left", fill="both", expand=True, padx=(0, 10))
        pad = dict(sticky="w", pady=3)
        # Claude does the writing, reviewing and keyword lookups (ats_claude). The local
        # model is only for Screen documents' deep check, which needs token probabilities.
        rows = (("Local model (deep check)", "ats_model", DEFAULT_LOCAL_MODELS),
                ("Claude writer", "ats_writer", ats_claude.WRITER_MODEL),
                ("Claude reviewer", "ats_reviewer", ats_claude.REVIEWER_MODEL),
                ("Ollama server", "ats_base_url", DEFAULT_BASE_URL))
        for i, (label, attr, default) in enumerate(rows):
            ttk.Label(cv, text=label).grid(row=i, column=0, **pad)
            var = tk.StringVar(value=default)
            setattr(self, attr, var)
            # wide enough for "hf.co/prism-ml/Bonsai-27B-gguf:Q1_0"
            ttk.Entry(cv, textvariable=var, width=38).grid(row=i, column=1, padx=8, **pad)
        ttk.Button(cv, text="Detect local models", command=self._ats_detect).grid(
            row=0, column=2, **pad)
        ttk.Label(cv, text="Claude: opus, sonnet or haiku; needs Claude Code, signed in",
                  style="Muted.TLabel").grid(row=5, column=1, columnspan=2, padx=8, sticky="w")
        ttk.Label(cv, text="Profile").grid(row=4, column=0, **pad)
        # The shared lookup: the file picked last time, then the data dir and the
        # .exe's folder. "Next to __file__" inside the .exe is the temporary bundle,
        # which only ever holds the profile as it was at build time.
        self.ats_profile_path = tk.StringVar(value=str(default_profile_path()))
        ttk.Entry(cv, textvariable=self.ats_profile_path, width=38).grid(
            row=4, column=1, padx=8, **pad)
        ttk.Button(cv, text="Browse…", command=self._ats_browse_profile).grid(row=4, column=2, **pad)

        other = ttk.LabelFrame(top, text=" Sources & sweep ", padding=10)
        other.pack(side="left", fill="both", expand=True)
        ttk.Button(other, text="API keys…", command=self._open_api_keys).grid(row=0, column=0, **pad)
        ttk.Label(other, text="Adzuna, USAJOBS", style="Muted.TLabel").grid(
            row=0, column=1, padx=8, **pad)
        ttk.Button(other, text="Daily sweep…", command=self._open_sweep_settings).grid(
            row=1, column=0, **pad)
        ttk.Label(other, text="sources, schedule, Windows task", style="Muted.TLabel").grid(
            row=1, column=1, padx=8, **pad)
        ttk.Label(other, text="SEC contact email").grid(row=2, column=0, **pad)
        self.radar_email = ttk.Entry(other, width=28)
        self.radar_email.insert(0, load_settings().get("sec_email", ""))
        self.radar_email.grid(row=2, column=1, padx=8, **pad)
        ttk.Label(other, text="asked for by the SEC funding search (New companies)",
                  style="Muted.TLabel").grid(row=3, column=1, padx=8, sticky="w")

        tests = ttk.Frame(page, padding=(0, 14, 0, 0))
        tests.pack(fill="both", expand=True)
        ttk.Label(tests, text="Health checks", style="H2.TLabel").pack(anchor="w")
        self._tab_tests(tests)

    def _tab_tests(self, tab) -> None:
        bar = ttk.Frame(tab)
        bar.pack(fill="x")
        ttk.Button(bar, text="Run all checks", style="Run.TButton",
                   command=lambda: self.run_checks(system_checks.GROUPS)).pack(side="left")
        for group in system_checks.GROUPS:
            ttk.Button(bar, text=f"{group} only",
                       command=lambda g=group: self.run_checks((g,))).pack(side="left", padx=(6, 0))
        ttk.Button(bar, text="Copy report", command=self._copy_checks).pack(side="right")
        self.tests_summary = tk.StringVar(
            value="Checks that every job source answers, this PC, the local model for the deep "
                  "check, and that Claude Code writes a CV + letter for a sample job (Pipeline "
                  "uses your Claude plan). Nothing is stored.")
        ttk.Label(tab, textvariable=self.tests_summary, foreground=self.MUTED).pack(
            anchor="w", pady=(6, 4))

        wrap = ttk.Frame(tab)
        wrap.pack(fill="both", expand=True)
        cols = ("group", "check", "result", "detail", "time")
        self.tests_tree = ttk.Treeview(wrap, columns=cols, show="headings", height=10,
                                       selectmode="browse")
        for c, wd in zip(cols, (80, 250, 60, 560, 50)):
            self.tests_tree.heading(c, text=c.title())
            self.tests_tree.column(c, width=wd, anchor="w", stretch=c == "detail")
        sb = ttk.Scrollbar(wrap, orient="vertical", command=self.tests_tree.yview)
        self.tests_tree.configure(yscrollcommand=sb.set)
        self.tests_tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="left", fill="y")
        for status, colour in (("pass", self.GOOD), ("warn", self.WARN),
                               ("fail", self.BAD), ("skip", self.MUTED)):
            self.tests_tree.tag_configure(status, foreground=colour)
        self.tests_detail = tk.StringVar(value="")
        ttk.Label(tab, textvariable=self.tests_detail, foreground=self.TEXT, wraplength=1000,
                  justify="left").pack(anchor="w", pady=(4, 0))
        self.tests_tree.bind("<<TreeviewSelect>>", self._on_check_select)
        self._check_results: dict[str, system_checks.Result] = {}

    def _on_check_select(self, _e=None) -> None:
        sel = self.tests_tree.selection()
        r = self._check_results.get(sel[0]) if sel else None
        if r:
            self.tests_detail.set(f"{r.name}: {r.detail}")

    def _add_check_result(self, r: "system_checks.Result") -> None:
        iid = f"{r.group}/{r.name}"
        self._check_results[iid] = r
        mark = {"pass": "✓ pass", "warn": "! warn", "fail": "✗ fail", "skip": "– skip"}[r.status]
        self.tests_tree.insert("", "end", iid=iid, tags=(r.status,),
                               values=(r.group, r.name, mark, r.detail, f"{r.seconds:.1f}s"))
        counts: dict[str, int] = {}
        for x in self._check_results.values():
            counts[x.status] = counts.get(x.status, 0) + 1
        self.tests_summary.set("   ".join(f"{counts[s]} {s}" for s in
                                          ("pass", "warn", "fail", "skip") if counts.get(s)))

    def run_checks(self, groups) -> None:
        if self.worker and self.worker.is_alive():
            messagebox.showinfo("Busy", "Something is already running. Wait for it to finish.")
            return
        self.tests_tree.delete(*self.tests_tree.get_children())
        self._check_results.clear()
        self.tests_detail.set("")
        self.tests_summary.set("Running… API checks take up to a minute"
                               + (", the Pipeline group a minute or two." if "Pipeline" in groups
                                  else "."))
        base_url = self.ats_base_url.get().strip() or DEFAULT_BASE_URL
        sec_email = self.radar_email.get().strip()
        judge = self.ats_model.get().strip()
        writer, reviewer = self.ats_writer.get().strip(), self.ats_reviewer.get().strip()
        profile = self.ats_profile_path.get().strip()

        def task(w: Worker) -> None:
            results = system_checks.run(
                groups, cancelled=w.cancelled, base_url=base_url, sec_email=sec_email,
                judge=judge, writer=writer, reviewer=reviewer, profile_path=profile,
                on_result=lambda r: self._ui(lambda r=r: self._add_check_result(r)))
            bad = [r for r in results if r.status in ("fail", "warn")]
            w.log(f"checks: {len(results)} run, "
                  f"{sum(r.status == 'fail' for r in results)} failed, "
                  f"{sum(r.status == 'warn' for r in results)} warnings")
            for r in bad:
                w.log(f"  {r.status.upper()} {r.group} · {r.name}: {r.detail}")

        self.start(f"Checks · {', '.join(groups)}", task)

    def _copy_checks(self) -> None:
        if not self._check_results:
            messagebox.showinfo("Nothing to copy", "Run the checks first.")
            return
        lines = [f"Jobsearch Assistant checks, {datetime.now():%Y-%m-%d %H:%M}"]
        lines += [f"{r.status.upper():4}  {r.group:9}  {r.name}: {r.detail}"
                  for r in self._check_results.values()]
        self.clipboard_clear()
        self.clipboard_append("\n".join(lines))
        self.log(f"copied {len(self._check_results)} check results to the clipboard")

    # ---------------- API keys ----------------

    def _open_api_keys(self) -> None:
        dlg = getattr(self, "_keys_dlg", None)
        if dlg is not None and dlg.winfo_exists():
            dlg.lift()
            return
        dlg = tk.Toplevel(self)
        dlg.after(20, lambda d=dlg: self._dark_title_bar(d))
        dlg.title("API keys")
        dlg.transient(self)
        self._keys_dlg = dlg
        f = ttk.Frame(dlg, padding=12)
        f.pack(fill="both", expand=True)
        entries: dict[str, ttk.Entry] = {}
        for i, (name, label, url) in enumerate(API_KEYS):
            ttk.Label(f, text=label).grid(row=i, column=0, sticky="w", pady=2)
            e = ttk.Entry(f, width=44, show="" if name == "USAJOBS_EMAIL" else "•")
            e.insert(0, os.environ.get(name, ""))
            e.grid(row=i, column=1, sticky="w", padx=6, pady=2)
            entries[name] = e
            if url:
                link = ttk.Label(f, text="get one", foreground=self.LINK, cursor="hand2")
                link.grid(row=i, column=2, sticky="w")
                link.bind("<Button-1>", lambda _e, u=url: webbrowser.open(u))
        ttk.Label(f, foreground=self.MUTED, wraplength=460, justify="left",
                  text=f"Saved unencrypted in {settings_path()}. Keys typed here override "
                       "environment variables of the same name. Leave a field empty to "
                       "remove the key.").grid(
            row=len(API_KEYS), column=0, columnspan=3, sticky="w", pady=(8, 0))

        def save() -> None:
            try:
                save_api_keys({n: e.get().strip() for n, e in entries.items()})
            except OSError as exc:
                messagebox.showerror("Could not save", str(exc), parent=dlg)
                return
            self.log(f"API keys saved → {settings_path()}")
            dlg.destroy()

        btns = ttk.Frame(f)
        btns.grid(row=len(API_KEYS) + 1, column=0, columnspan=3, sticky="e", pady=(12, 0))
        ttk.Button(btns, text="Save", style="Run.TButton", command=save).pack(side="right")
        ttk.Button(btns, text="Cancel", command=dlg.destroy).pack(side="right", padx=6)

    # ---------------- tab: company radar ----------------

    # ---------------- page: skills ----------------

    def _page_skills(self, page) -> None:
        slot = self._header(page, "Skills",
                            "what your good-fit jobs ask for: what you have, lack and should learn")
        ttk.Button(slot, text="Write word bank", command=self.write_skill_bank).pack(side="right")
        top = ttk.Frame(page)
        top.pack(fill="x")
        ttk.Label(top, text="Jobs with fit ≥").pack(side="left")
        self.sk_fit = tk.IntVar(value=60)
        ttk.Spinbox(top, from_=0, to=100, increment=5, textvariable=self.sk_fit,
                    width=5).pack(side="left", padx=6)
        self.sk_go = ttk.Button(top, text="Refresh", style="Run.TButton", command=self.refresh_skills)
        self.sk_go.pack(side="left", padx=(4, 12))
        self.sk_status = tk.StringVar(value="")
        ttk.Label(top, textvariable=self.sk_status, style="Muted.TLabel").pack(side="left")

        cols = ttk.Frame(page)
        cols.pack(fill="both", expand=True, pady=(10, 0))
        self.sk_trees = {}
        for i, (key, title, heads) in enumerate((
                # narrow minimum widths: a column wider than its box was cut off ("All
                # ads", "Share" at 1600 px, 2026-11-29); the Skill column takes the rest
                ("learn", " Learn next ", (("skill", "Skill", 150), ("jobs", "Jobs", 45),
                                           ("ads", "All ads", 55), ("where", "e.g.", 130))),
                ("lack", " You lack ", (("skill", "Skill", 120), ("jobs", "Jobs", 45),
                                        ("ads", "All ads", 55))),
                ("have", " You have ", (("skill", "Skill", 120), ("jobs", "Jobs", 45),
                                        ("share", "Share", 50))))):
            box = ttk.LabelFrame(cols, text=title, padding=6)
            box.grid(row=0, column=i, sticky="nsew", padx=(0 if i == 0 else 8, 0))
            cols.columnconfigure(i, weight=3 if key == "learn" else 2)
            tree = ttk.Treeview(box, columns=[h[0] for h in heads], show="headings", height=8)
            for name, label, width in heads:
                tree.heading(name, text=label)
                tree.column(name, width=width, anchor="w" if name in ("skill", "where") else "center",
                            stretch=name in ("skill", "where"))
            sb = ttk.Scrollbar(box, orient="vertical", command=tree.yview)
            tree.configure(yscrollcommand=sb.set)
            tree.pack(side="left", fill="both", expand=True)
            sb.pack(side="right", fill="y")
            tree.tag_configure("language", foreground=self.WARN)
            tree.tag_configure("soft", foreground=self.MUTED)
            self.sk_trees[key] = tree
        cols.rowconfigure(0, weight=1)

        jobs = ttk.LabelFrame(page, text=" Per job ", padding=6)
        jobs.pack(fill="both", expand=True, pady=(10, 0))
        heads = (("fit", "Fit", 45), ("job", "Job", 300), ("have", "You have", 260), ("lack", "You lack", 360))
        self.sk_jobs = ttk.Treeview(jobs, columns=[h[0] for h in heads], show="headings", height=6)
        for name, label, width in heads:
            self.sk_jobs.heading(name, text=label)
            self.sk_jobs.column(name, width=width, anchor="center" if name == "fit" else "w",
                                stretch=name != "fit")
        sb = ttk.Scrollbar(jobs, orient="vertical", command=self.sk_jobs.yview)
        self.sk_jobs.configure(yscrollcommand=sb.set)
        self.sk_jobs.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        ttk.Label(page, text="Skills are looked up in each ad's requirement section; jobs you ran the CV "
                             "tailor on add its model-checked requirement table. Grey = soft skill, "
                             "amber = language. Only add a skill to profile.json once it is true.",
                  style="Muted.TLabel", wraplength=1000, justify="left").pack(fill="x", pady=(6, 0))

    def _skill_inputs(self):
        try:
            min_fit = int(self.sk_fit.get())
        except (tk.TclError, ValueError):
            min_fit = 60
        path = self.ats_profile_path.get().strip() or str(default_profile_path())
        return min_fit, Path(path)

    def refresh_skills(self) -> None:
        self._skills_loaded = True
        min_fit, profile_path = self._skill_inputs()
        self.sk_go.configure(state="disabled")
        self.sk_status.set("Reading the job ads…")

        def work():
            try:
                profile = json.loads(profile_path.read_text(encoding="utf-8"))
                rows = skill_bank.load_rows(skill_bank.default_db(), with_fit=True)
                gaps = skill_bank.skill_gaps(rows, profile, min_fit, outputs_dir())
                self._ui(lambda: self._show_skills(gaps))
            except Exception as exc:
                err = f"Could not build the skill lists: {exc}"
                self._ui(lambda: self.sk_status.set(err))
            finally:
                self._ui(lambda: self.sk_go.configure(state="normal"))
        threading.Thread(target=work, daemon=True, name="skill-gaps").start()

    def _show_skills(self, gaps: dict) -> None:
        for tree in list(self.sk_trees.values()) + [self.sk_jobs]:
            tree.delete(*tree.get_children())
        for r in gaps["learn"]:
            self.sk_trees["learn"].insert("", "end", tags=(r["category"],), values=(
                r["skill"], r["jobs"], r["all_ads"], ", ".join(r["companies"])))
        for r in gaps["lack"]:
            self.sk_trees["lack"].insert("", "end", tags=(r["category"],),
                                         values=(r["skill"], r["jobs"], r["all_ads"]))
        for r in gaps["have"]:
            self.sk_trees["have"].insert("", "end", tags=(r["category"],),
                                         values=(r["skill"], r["jobs"], f"{r['share']}%"))
        for j in sorted(gaps["jobs"], key=lambda j: -(j["fit"] or 0)):
            self.sk_jobs.insert("", "end", values=(
                j["fit"], f"{j['title']} @ {j['company']}", ", ".join(j["have"]) or "-",
                ", ".join(j["lack"]) or "-"))
        n = len(gaps["jobs"])
        self.sk_status.set(f"{n} job(s) with fit ≥ {gaps['min_fit']} · {len(gaps['have'])} of your "
                           f"skills asked for · {len(gaps['lack'])} missing · "
                           f"{len(gaps['learn'])} worth learning")

    def write_skill_bank(self) -> None:
        """The full word bank (all ads, your profile, past applications, gaps) as
        skill_bank.md and .csv in the data folder, then opens the .md."""
        min_fit, profile_path = self._skill_inputs()
        self.sk_status.set("Writing the word bank…")

        def work():
            try:
                profile = json.loads(profile_path.read_text(encoding="utf-8"))
                db = skill_bank.default_db()
                bank, used, mine = skill_bank.build(skill_bank.load_rows(db), profile)
                rows = skill_bank.load_rows(db, with_fit=True)
                usage = skill_bank.usage_in_outputs(outputs_dir(), profile)
                gaps = skill_bank.skill_gaps(rows, profile, min_fit, outputs_dir(), bank)
                _csv, md = skill_bank.write(bank, used, len(rows), data_dir(), mine, usage, gaps)
                self._ui(lambda: self.sk_status.set(f"Word bank written: {md}"))
                self._ui(lambda: self.log(f"[skills] Word bank written to {md}"))
                try:
                    os.startfile(str(md))         # Windows: opens in the default app
                except (AttributeError, OSError):
                    pass
            except Exception as exc:
                err = f"Could not write the word bank: {exc}"
                self._ui(lambda: self.sk_status.set(err))
        threading.Thread(target=work, daemon=True, name="skill-bank").start()

    # ---------------- page: profile ----------------

    # Editable list sections of profile.json: (key, title, fields, list label keys).
    # Field kinds: "str" one line, "list" comma separated, "lines" one per line,
    # "status" a degree's status (fit_score weighs "discontinued" coursework less).
    PROFILE_LISTS = (
        ("education", "Education", (
            ("degree", "Degree", "str"), ("institution", "Institution", "str"),
            ("location", "Location", "str"), ("start", "Start", "str"), ("end", "End", "str"),
            # "Sep 2026": letters for jobs that need a finished degree say it
            ("expected_end", "Expected end", "str"),
            ("status", "Status", "status"), ("coursework", "Coursework", "list"),
            ("research_interests", "Research interests", "list"), ("thesis", "Thesis", "str")),
         ("degree",)),
        ("experience", "Experience", (
            ("title", "Job title", "str"), ("employer", "Employer", "str"),
            ("location", "Location", "str"), ("start", "Start", "str"), ("end", "End", "str"),
            ("bullets", "Bullets", "lines"), ("tools", "Tools", "list")),
         ("title",)),
        ("projects", "Projects", (
            ("name", "Name", "str"), ("context", "Context", "str"), ("year", "Year", "str"),
            ("bullets", "Bullets", "lines")),
         ("name",)),
        ("skills", "Skills", (("group", "Group", "str"), ("items", "Skills", "list")), ("group",)),
        ("languages", "Languages", (("language", "Language", "str"),
                                    ("level", "Level (e.g. B1, Fluent, Native)", "str")),
         ("language", "level")),
    )
    PERSONAL_FIELDS = (("name", "Name"), ("title", "Headline"), ("email", "Email"), ("phone", "Phone"),
                       ("phone_dotted", "Phone (dotted)"), ("location", "Location"),
                       ("linkedin", "LinkedIn"), ("date_of_birth", "Date of birth"),
                       ("nationality", "Nationality"), ("work_authorisation", "Work authorisation"))

    def _page_profile(self, page) -> None:
        slot = self._header(page, "Profile",
                            "edit profile.json; new degrees and skills go into the word bank")
        ttk.Button(slot, text="Save profile", style="Run.TButton",
                   command=self._pf_save).pack(side="right")
        ttk.Button(slot, text="Reload", command=lambda: self._pf_load(ask=True)).pack(side="right", padx=6)
        top = ttk.Frame(page)
        top.pack(fill="x")
        self.pf_path_var = tk.StringVar(value="")
        ttk.Label(top, textvariable=self.pf_path_var, style="Muted.TLabel").pack(side="left")
        body = ttk.Frame(page)
        body.pack(fill="both", expand=True, pady=(10, 0))
        # The status line takes room only while it has something to say: empty, it left
        # a blank band above the editor.
        self.pf_status = tk.StringVar(value="")
        status = ttk.Label(page, textvariable=self.pf_status, foreground=self.GOOD, wraplength=1000,
                           justify="left")

        def show_status(*_):
            if self.pf_status.get():
                status.pack(fill="x", pady=(4, 0), before=body)
            else:
                status.pack_forget()
        self.pf_status.trace_add("write", show_status)
        # as tall as its entries (height is set once they are added), not the whole page
        menu = tk.Listbox(body, width=18, exportselection=False, activestyle="none", relief="flat",
                          highlightthickness=1, font=("Segoe UI", 11))
        menu.pack(side="left", anchor="n")
        self.pf_menu = menu
        stack = ttk.Frame(body)
        stack.pack(side="left", fill="both", expand=True, padx=(16, 0))
        self.pf_frames: dict[str, ttk.Frame] = {}
        self.pf_order: list[str] = []

        def section(key, title):
            f = ttk.Frame(stack)
            self.pf_frames[key] = f
            self.pf_order.append(key)
            menu.insert("end", f"  {title}")
            return f

        f = section("personal", "Personal")
        f.columnconfigure(1, weight=1)
        self.pf_personal: dict[str, ttk.Entry] = {}
        for r, (key, label) in enumerate(self.PERSONAL_FIELDS):
            ttk.Label(f, text=label).grid(row=r, column=0, sticky="w", pady=4, padx=(0, 10))
            e = ttk.Entry(f)
            e.grid(row=r, column=1, sticky="ew", pady=4)
            self.pf_personal[key] = e

        f = section("summary", "Summary")
        ttk.Label(f, text="Profile summary (the CV's opening paragraph)", style="Muted.TLabel").pack(anchor="w")
        self.pf_summary = tk.Text(f, height=8, wrap="word", relief="flat", undo=True,
                                  highlightthickness=1, font=("Segoe UI", 10))
        self.pf_summary.pack(fill="both", expand=True, pady=(4, 0))

        self.pf_lists: dict[str, RecordList] = {}
        for key, title, fields, label_keys in self.PROFILE_LISTS:
            f = section(key, title)
            rl = RecordList(f, fields, label_keys)
            rl.pack(fill="both", expand=True)
            self.pf_lists[key] = rl

        self.pf_lines: dict[str, tk.Text] = {}
        for key, title in (("certifications", "Certifications"), ("publications", "Publications")):
            f = section(key, title)
            ttk.Label(f, text="One per line.", style="Muted.TLabel").pack(anchor="w")
            t = tk.Text(f, height=10, wrap="word", relief="flat", undo=True, highlightthickness=1,
                        font=("Segoe UI", 10))
            t.pack(fill="both", expand=True, pady=(4, 0))
            self.pf_lines[key] = t

        f = section("words", "Word bank")
        # buttons on their own row and the note under them: on one row with the note, the
        # buttons were pushed out of a 1320 px window
        bar = ttk.Frame(f)
        bar.pack(fill="x")
        ttk.Button(bar, text="Look up model synonyms", command=self._pf_model_synonyms).pack(side="left")
        ttk.Button(bar, text="Write word bank", command=self.write_skill_bank).pack(side="left", padx=6)
        self.pf_words_note = tk.StringVar(value="")
        ttk.Label(f, textvariable=self.pf_words_note, style="Muted.TLabel", wraplength=900,
                  justify="left").pack(fill="x", pady=(6, 0))
        # narrow starting widths: only Synonyms stretches, so Added is never cut off
        heads = (("word", "Word", 170), ("type", "Type", 110), ("syn", "Synonyms", 260), ("added", "Added", 100))
        box = ttk.Frame(f)
        box.pack(fill="both", expand=True, pady=(6, 0))
        self.pf_words = ttk.Treeview(box, columns=[h[0] for h in heads], show="headings")
        for name, label, width in heads:
            self.pf_words.heading(name, text=label)
            self.pf_words.column(name, width=width, minwidth=60, anchor="w", stretch=name == "syn")
        sb = ttk.Scrollbar(box, orient="vertical", command=self.pf_words.yview)
        self.pf_words.configure(yscrollcommand=sb.set)
        self.pf_words.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.pf_words.tag_configure("new", foreground=self.GOOD)
        self.pf_words.tag_configure("pending", foreground=self.MUTED)

        menu.configure(height=len(self.pf_order))
        menu.bind("<<ListboxSelect>>", lambda _e: self._pf_show_section())
        self._pf_section = ""
        self._pf_new_words: set[str] = set()
        self._pf_syn_running = False
        self._pf_loaded: dict = {}
        self._pf_baseline: dict = {}
        self._pf_mtime = 0.0
        menu.selection_set(0)
        self._pf_show_section()
        self._pf_load()
        # first start: fill the word bank from the profile as it is, so the first save
        # reports only what that save adds
        if self._pf_loaded and not (skill_bank.load_words().get("terms")):
            try:
                skill_bank.apply_profile(self._pf_loaded)
            except Exception as exc:
                print(f"[profile] word bank start failed: {exc}", file=sys.stderr)

    def _pf_show_section(self, key: str | None = None) -> None:
        if key is None:
            sel = self.pf_menu.curselection()
            key = self.pf_order[sel[0]] if sel else "personal"
        else:
            self.pf_menu.selection_clear(0, "end")
            self.pf_menu.selection_set(self.pf_order.index(key))
        if self._pf_section:
            self.pf_frames[self._pf_section].pack_forget()
        self._pf_section = key
        self.pf_frames[key].pack(fill="both", expand=True)
        if key == "words":
            self._pf_show_words()

    def _pf_file(self) -> Path:
        return Path(self.ats_profile_path.get().strip() or default_profile_path())

    def _pf_load(self, ask: bool = False) -> None:
        """Fill the editor from profile.json."""
        if ask and self._pf_dirty() and not messagebox.askyesno(
                "Reload profile", "Discard the changes you have not saved?"):
            return
        path = self._pf_file()
        try:
            prof = json.loads(path.read_text(encoding="utf-8"))
            self._pf_mtime = path.stat().st_mtime
        except (OSError, ValueError) as exc:
            self.pf_path_var.set(f"Cannot read {path}: {exc}")
            prof = {}
        self._pf_loaded = prof
        note = "  (the copy inside the .exe; saving writes your own copy to the data folder)" \
            if is_bundled_copy(path) else ""
        self.pf_path_var.set(f"File: {path}{note}")
        personal = prof.get("personal") or {}
        for key, e in self.pf_personal.items():
            e.delete(0, "end")
            e.insert(0, str(personal.get(key) or ""))
        self.pf_summary.delete("1.0", "end")
        self.pf_summary.insert("1.0", str(prof.get("profile_summary") or ""))
        self.pf_summary.edit_reset()
        for key, rl in self.pf_lists.items():
            if key == "skills":
                rl.set_items([{"group": g, "items": list(v or [])}
                              for g, v in (prof.get("skills") or {}).items()])
            else:
                rl.set_items(prof.get(key) or [])
        for key, t in self.pf_lines.items():
            t.delete("1.0", "end")
            t.insert("1.0", "\n".join(x if isinstance(x, str) else json.dumps(x, ensure_ascii=False)
                                      for x in prof.get(key) or []))
            t.edit_reset()
        # what "no edits" looks like once the form has tidied the file's values
        self._pf_baseline = self._pf_collect() if prof else {}

    def _pf_reload_if_changed(self) -> None:
        """Opening the page after profile.json was edited elsewhere shows the new file,
        unless there are unsaved edits here."""
        try:
            mtime = self._pf_file().stat().st_mtime
        except OSError:
            return
        if mtime != self._pf_mtime and not self._pf_dirty():
            self._pf_load()

    def _pf_collect(self) -> dict:
        """The edited profile: the loaded one with the edited sections replaced, so any
        key the editor doesn't show (_comment, extra fields) is kept."""
        prof = copy.deepcopy(self._pf_loaded) or {}
        personal = dict(prof.get("personal") or {})
        for key, e in self.pf_personal.items():
            val = e.get().strip()
            if val or key in personal:
                personal[key] = val
        prof["personal"] = personal
        prof["profile_summary"] = self.pf_summary.get("1.0", "end").strip()
        for key, rl in self.pf_lists.items():
            items = rl.get_items()
            if key == "skills":
                skills = {}
                for it in items:
                    group = str(it.get("group") or "").strip() or "Other"
                    skills.setdefault(group, []).extend(it.get("items") or [])
                prof["skills"] = skills
            else:
                prof[key] = [it for it in items if any(v not in ("", [], None) for v in it.values())]
        for key, t in self.pf_lines.items():
            out = []
            for line in t.get("1.0", "end").splitlines():
                line = line.strip()
                if not line:
                    continue
                if line.startswith("{"):
                    try:
                        out.append(json.loads(line))
                        continue
                    except ValueError:
                        pass
                out.append(line)
            prof[key] = out
        return prof

    def _pf_dirty(self) -> bool:
        try:
            return bool(self._pf_loaded) and self._pf_collect() != self._pf_baseline
        except Exception:
            return False

    def _pf_save(self) -> None:
        prof = self._pf_collect()
        if not str((prof.get("personal") or {}).get("name") or "").strip():
            messagebox.showerror("Profile", "The name is empty.")
            self._pf_show_section("personal")
            return
        bad = [ed.get("degree") or "(no degree)" for ed in prof.get("education") or []
               if not str(ed.get("degree") or "").strip() or not str(ed.get("institution") or "").strip()]
        if bad:
            messagebox.showerror("Profile", "Every education entry needs a degree and an institution.")
            self._pf_show_section("education")
            return
        path = self._pf_file()
        if is_bundled_copy(path):
            path = data_dir() / "profile.json"
        try:
            backups = data_dir() / "profile_backups"
            if path.exists():
                backups.mkdir(parents=True, exist_ok=True)
                shutil.copy2(path, backups / f"profile-{datetime.now():%Y%m%d-%H%M%S}.json")
                for old in sorted(backups.glob("profile-*.json"))[:-30]:   # keep the last 30
                    old.unlink(missing_ok=True)
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_text(json.dumps(prof, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            tmp.replace(path)
        except OSError as exc:
            messagebox.showerror("Profile", f"Could not save {path}:\n{exc}")
            return
        self._pf_loaded = self._pf_baseline = prof
        self._pf_mtime = self._profile_mtime = path.stat().st_mtime   # the watcher skips this save
        self.pf_path_var.set(f"File: {path}")
        self.log(f"[profile] Saved {path} (previous version in profile_backups)")
        if self.ats_profile_path.get().strip() != str(path):
            self.ats_profile_path.set(str(path))
        self._use_profile(str(path))          # fit scorer + related search keywords
        self._profile_changed(prof, announce=True)

        def rescore_jobs():
            if self.scorer is not None:
                n = rescore(self.store, self.scorer)
                self._ui(lambda: (self.log(f"[profile] Re-scored {n} jobs against the new profile"),
                                  self.load_saved()))
        threading.Thread(target=rescore_jobs, daemon=True, name="rescore").start()

    def _profile_changed(self, prof: dict, announce: bool = False) -> None:
        """Check the profile against the word bank: new degrees, education, skills ...
        are added with built-in synonyms now, model synonyms in the background."""
        try:
            report = skill_bank.apply_profile(prof)
        except Exception as exc:
            self.log(f"[profile] Word bank update failed: {exc}")
            return
        msg = skill_bank.describe_word_changes(report)
        self.log(f"[profile] {msg}")
        self._pf_new_words = set() if report["first_run"] else {w for w, _k, _s in report["new"]}
        if announce:
            self.pf_status.set(f"Saved. {msg}")
            if self._pf_new_words or report["removed"]:
                self._pf_show_section("words")
        if self._pf_section == "words":
            self._pf_show_words()
        if report["new"] or report["removed"]:
            self._skills_loaded = False       # the Skills page rebuilds with the new words
        if skill_bank.pending_model_words():
            self._pf_model_synonyms(quiet=True)

    def _pf_model_synonyms(self, quiet: bool = False) -> None:
        if self._pf_syn_running:
            return
        if not skill_bank.pending_model_words():
            if not quiet:
                self.pf_status.set("Every word already has model synonyms.")
            return
        self._pf_syn_running = True
        if self._pf_section == "words":
            self._pf_show_words()             # the note says the lookup is running
        log = lambda m: self._ui(lambda m=m: self.log(m))

        def work():
            try:
                skill_bank.add_model_synonyms(log)
            finally:
                def done():
                    self._pf_syn_running = False
                    if self._pf_section == "words":
                        self._pf_show_words()
                self._ui(done)
        threading.Thread(target=work, daemon=True, name="profile-synonyms").start()

    def _pf_show_words(self) -> None:
        tree = self.pf_words
        tree.delete(*tree.get_children())
        rows = skill_bank.word_rows()
        for r in rows:
            syns = r["builtin"] + [s for s in r["model"] if s not in r["builtin"]]
            tag = "new" if r["word"] in self._pf_new_words else ("pending" if not r["model_done"] else "")
            tree.insert("", "end", tags=(tag,), values=(r["word"], r["type"], ", ".join(syns) or "-", r["added"]))
        # one note for words still waiting for model synonyms, not a suffix on every row
        pending = sum(not r["model_done"] for r in rows)
        note = "Words from your profile and the other names job ads use for them. Green = added by the last save."
        if pending:
            note += (f" Grey = model synonyms not looked up yet ({pending} word(s)"
                     + ("; looking them up now)." if self._pf_syn_running else "; needs the local model running)."))
        self.pf_words_note.set(note)

    # ---------------- page: screen documents ----------------

    def _page_screen(self, page) -> None:
        self._header(page, "Screen documents",
                     "how an ATS reads a CV or letter, and whether it reads as AI-written")
        top = ttk.Frame(page)
        top.pack(fill="x")
        ttk.Label(top, text="PDF or output folder").pack(side="left")
        self.scr_path = tk.StringVar()
        ttk.Entry(top, textvariable=self.scr_path).pack(side="left", fill="x", expand=True, padx=8)
        ttk.Button(top, text="Browse…", command=self._screen_browse).pack(side="left")
        ttk.Button(top, text="Latest output", command=self._screen_latest).pack(side="left", padx=(6, 0))

        opts = ttk.Frame(page)
        opts.pack(fill="x", pady=(8, 0))
        self.scr_deep = tk.BooleanVar(value=True)
        ttk.Checkbutton(opts, variable=self.scr_deep,
                        text="Deep AI check: the judge model reads the text token by token "
                             "(about 30-60 s)").pack(side="left")
        self.scr_go = ttk.Button(opts, text="Screen", style="Run.TButton", command=self.run_screen)
        self.scr_go.pack(side="right")

        jd = ttk.LabelFrame(page, text=" Job ad (optional, for the keyword check) ", padding=6)
        jd.pack(fill="x", pady=(8, 0))
        row = ttk.Frame(jd)
        row.pack(fill="x")
        ttk.Button(row, text="Use selected job", command=self._screen_from_job).pack(side="right")
        self.scr_job_label = tk.StringVar(value="Paste an ad, or pick a job under Jobs first.")
        ttk.Label(row, textvariable=self.scr_job_label, style="Muted.TLabel").pack(side="left")
        self.scr_job = tk.Text(jd, height=4, wrap="word", relief="flat", bg=self.FIELD, fg=self.TEXT,
                               insertbackground=self.TEXT, font=("Segoe UI", 9))
        self.scr_job.pack(fill="x", pady=(4, 0))

        out = ttk.Frame(page)
        out.pack(fill="both", expand=True, pady=(10, 0))
        self.scr_out = tk.Text(out, wrap="word", relief="flat", bg=self.CARD, fg=self.TEXT,
                               font=("Segoe UI", 10), padx=12, pady=10, state="disabled")
        sb = ttk.Scrollbar(out, orient="vertical", command=self.scr_out.yview)
        self.scr_out.configure(yscrollcommand=sb.set)
        self.scr_out.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        for tag, colour in (("ok", self.GOOD), ("warn", self.WARN), ("fail", self.BAD),
                            ("low", self.GOOD), ("medium", self.WARN), ("high", self.BAD),
                            ("muted", self.MUTED)):
            self.scr_out.tag_configure(tag, foreground=colour)
        self.scr_out.tag_configure("h", font=("Segoe UI Semibold", 12), spacing1=8, spacing3=4)
        self.scr_out.tag_configure("big", font=("Segoe UI Semibold", 14))
        ttk.Label(page, text=ats_checks.CAVEATS, style="Muted.TLabel", wraplength=900,
                  justify="left").pack(fill="x", pady=(6, 0))

    def _screen_browse(self) -> None:
        path = filedialog.askopenfilename(
            title="CV or letter PDF to screen (or any file in an output folder)",
            initialdir=str(outputs_dir()),
            filetypes=[("PDF", "*.pdf"), ("Output files", "*.tex *.md *.txt"), ("All files", "*.*")])
        if path:
            self.scr_path.set(path)

    def _screen_latest(self) -> None:
        """The newest CV run's output folder: its CV and letter PDFs are screened
        (compiled first if the run made none)."""
        runs = sorted(Path(outputs_dir()).glob("*/report.md"), key=lambda p: p.stat().st_mtime,
                      reverse=True)
        if not runs:
            messagebox.showinfo("Screen documents", "No CV run in the ATS output folder yet.")
            return
        self.scr_path.set(str(runs[0].parent))

    def _screen_from_job(self) -> None:
        jobs = self._selected_jobs()
        if not jobs:
            messagebox.showinfo("Screen documents", "Select a job on the Jobs page first.")
            return
        job = jobs[0]
        self.scr_job.delete("1.0", "end")
        self.scr_job.insert("1.0", job.description or "")
        self.scr_job_label.set(f"{job.title} · {job.company}")

    def _screen_write(self, parts) -> None:
        self.scr_out.configure(state="normal")
        self.scr_out.delete("1.0", "end")
        for text, tag in parts:
            self.scr_out.insert("end", text, tag or ())
        self.scr_out.configure(state="disabled")

    def _screen_one(self, path, profile, job_text, ranks, rank_error) -> tuple[list, str, int]:
        """The report for one PDF, and its AI-flag level."""
        doc = ats_checks.extract(path)
        view = ats_checks.ats_view(doc, Path(path).name, profile, job_text)
        style = ats_checks.style_report(doc["text"])
        level, why = ats_checks.verdict(style, ranks)
        parts = [(f"{Path(path).name}\n", "h")]
        parts += [("Chance of being flagged as AI-written: ", "big"),
                  (f"{level.upper()}\n", ("big", level))]
        parts += [(f"  • {r}\n", None) for r in why]
        if rank_error:
            parts.append((f"  • deep check skipped: {rank_error}\n", "warn"))
        parts.append(("\nHow an ATS reads it\n", "h"))
        mark = {"ok": "✓", "warn": "!", "fail": "✗"}
        for status, title, detail in view["rows"]:
            parts += [(f"  {mark[status]} {title}: ", status), (f"{detail}\n", None)]
        kw = view.get("keywords")
        if kw and kw["missing"]:
            parts.append((f"     not in the document: {', '.join(kw['missing'][:15])}\n", "muted"))
        parts.append(("\nWriting style\n", "h"))
        rname, rval = style["readability"]
        parts.append((f"  predictability {style['score']}/100 · sentence-length variation "
                      f"{style['burstiness']} · lexical diversity (MTLD) {style['mtld'] or 'n/a'}"
                      f" · concrete sentences {style['concrete']:.0%}"
                      + (f" · {rname} {rval}" if rname else "") + "\n", None))
        if ranks:
            parts.append((f"  token ranks ({ranks['model']}, {ranks['tokens']} tokens): "
                          f"{ranks['top1']:.0%} first guess, {ranks['top10']:.0%} top 10, "
                          f"{ranks['rare']:.0%} outside top 20, perplexity "
                          f"{ranks['perplexity']}\n", None))
        parts += [(f"  • {n}\n", "warn") for n in style["notes"]] or [("  no style notes\n", "ok")]
        for n in doc.get("notes") or []:
            parts.append((f"  {n}\n", "muted"))
        parts.append(("\n", None))
        return parts, level, sum(r[0] != "ok" for r in view["rows"])

    def run_screen(self) -> None:
        path = self.scr_path.get().strip().strip('"')
        if not path or not Path(path).exists():
            messagebox.showinfo("Screen documents", "Pick a CV or letter PDF, or an output folder "
                                                    "(Latest output), first.")
            return
        job_text = self.scr_job.get("1.0", "end")
        deep = self.scr_deep.get()
        base_url = self.ats_base_url.get().strip() or DEFAULT_BASE_URL
        judge = (self.ats_model.get().strip() or DEFAULT_LOCAL_MODELS).split(",")[0].strip()
        profile_path = self.ats_profile_path.get().strip() or str(default_profile_path())
        self.scr_go.configure(state="disabled")
        self._screen_write([("Finding the PDFs…\n", "muted")])

        def task(w: Worker) -> None:
            try:
                try:
                    profile = json.loads(Path(profile_path).read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    profile = None
                pdfs = ats_checks.output_pdfs(path, log=lambda m: w.log(f"[screen] {m}"))
                self._ui(lambda: self._screen_write(
                    [(f"Screening {', '.join(p.name for p in pdfs)}…\n", "muted")]))
                # one deep check per kind: the ATS and styled PDFs carry the same text
                ranks_by_kind, out = {}, []
                for pdf in pdfs:
                    kind = ats_checks.doc_kind(pdf)
                    ranks, rank_error = ranks_by_kind.get(kind, (None, ""))
                    text = ats_checks.extract(pdf)["text"]
                    if deep and kind not in ranks_by_kind and len(text.split()) >= 40:
                        last = [0]

                        def progress(done, total, name=pdf.name):
                            pct = int(100 * done / max(1, total))
                            if pct >= last[0] + 5:
                                last[0] = pct
                                self._ui(lambda p=pct: self.status.set(f"Deep AI check, {name}… {p}%"))
                        try:
                            w.log(f"[screen] Deep AI check of {pdf.name} with {judge}…")
                            ranks = ats_checks.token_ranks(text, judge, base_url, progress, w.cancelled)
                        except Exception as exc:      # server down, model missing, cancelled
                            rank_error = str(exc)
                        ranks_by_kind[kind] = (ranks, rank_error)
                    parts, level, warnings = self._screen_one(pdf, profile, job_text, ranks, rank_error)
                    out += parts
                    w.log(f"[screen] {pdf.name}: AI-flag chance {level}, {warnings} ATS warning(s)")
                    self._ui(lambda o=list(out): self._screen_write(o))
            except Exception as exc:
                err = f"Could not screen {path}: {exc}"
                self._ui(lambda: self._screen_write([(err + "\n", "fail")]))
            finally:
                self._ui(lambda: self.scr_go.configure(state="normal"))

        self.worker = Worker(task, self.events)
        self.worker.start()
        self.progress.start(12)
        self.cancel_btn.configure(state="normal")
        self.status.set("Screening document…")

    def _tab_radar(self, f) -> None:
        self._header(f, "New companies", "employers that are new to you, and their job boards")
        # In the data folder like the jobs DB: a bare "company_radar.db" landed
        # wherever the .exe was started from (e.g. next to it in dist\).
        self.radar = RadarStore(str(data_dir() / "company_radar.db"))

        # Three ways to find companies, one small card each.
        cards = ttk.Frame(f)
        cards.pack(fill="x")

        def card(title: str, hint: str) -> ttk.Frame:
            c = ttk.LabelFrame(cards, text=f" {title} ", padding=10)
            c.pack(side="left", fill="both", expand=True, padx=(0, 10))
            ttk.Label(c, text=hint, style="Muted.TLabel", wraplength=250,
                      justify="left").pack(anchor="w", pady=(0, 8))
            return c

        c1 = card("US funding", "Companies that just raised money (SEC Form D, official and "
                                "keyless). Empty field = all robotics terms.")
        row = ttk.Frame(c1)
        row.pack(anchor="w")
        self.radar_field = ttk.Combobox(row, values=list(FUNDING_KEYWORDS), width=14)
        self.radar_field.set("robotics")
        self.radar_field.pack(side="left")
        ttk.Label(row, text="last").pack(side="left", padx=(8, 4))
        self.radar_months = tk.IntVar(value=6)
        ttk.Spinbox(row, from_=1, to=24, textvariable=self.radar_months, width=4).pack(side="left")
        ttk.Label(row, text="months").pack(side="left", padx=4)
        ttk.Button(c1, text="Scan funding", style="Run.TButton",
                   command=self.run_funding).pack(anchor="w", pady=(8, 0))

        c2 = card("New in my jobs", "Employers in the jobs you've collected that aren't on a "
                                    "monitored list. Works for every market.")
        row = ttk.Frame(c2)
        row.pack(anchor="w")
        ttk.Label(row, text="last").pack(side="left")
        self.radar_days = tk.IntVar(value=90)
        ttk.Spinbox(row, from_=1, to=365, textvariable=self.radar_days, width=5).pack(
            side="left", padx=4)
        ttk.Label(row, text="days, ≥").pack(side="left")
        self.radar_min_roles = tk.IntVar(value=1)
        ttk.Spinbox(row, from_=1, to=20, textvariable=self.radar_min_roles, width=4).pack(
            side="left", padx=4)
        ttk.Label(row, text="roles").pack(side="left")
        ttk.Button(c2, text="Find employers", command=self.run_emerging).pack(anchor="w", pady=(8, 0))

        c3 = card("Find their job boards", "Checks these names (or, if empty, every company "
                                           "below without a board) for a public job board.")
        self.radar_probe_names = ttk.Entry(c3, width=30)
        self.radar_probe_names.pack(anchor="w", fill="x")
        ttk.Button(c3, text="Probe", command=self.run_probe).pack(anchor="w", pady=(8, 0))

        bar = ttk.Frame(f)
        bar.pack(fill="x", pady=(14, 6))
        ttk.Label(bar, text="Show").pack(side="left")
        self.radar_signal = ttk.Combobox(bar, width=11, state="readonly",
                                         values=["all", "funding", "emerging", "probe", "discovered"])
        self.radar_signal.set("all")
        self.radar_signal.pack(side="left", padx=6)
        self.radar_signal.bind("<<ComboboxSelected>>", lambda _e: self.load_radar())
        self.radar_summary = tk.StringVar(value="")
        ttk.Label(bar, textvariable=self.radar_summary, style="Muted.TLabel").pack(side="left", padx=8)
        m = tk.Menu(bar, tearoff=False)
        m.add_command(label="Export watchlist CSV…", command=self.export_radar)
        m.add_command(label="Copy board entries (for job_sources.py)",
                      command=self.copy_radar_boards)
        self._menu_button(bar, "More ▾", m).pack(side="right")

        wrap = ttk.Frame(f)
        wrap.pack(fill="both", expand=True)
        cols = ("name", "market", "signal", "detail", "board")
        self.radar_tree = ttk.Treeview(wrap, columns=cols, show="headings", height=9)
        for c, wd in zip(cols, (220, 60, 80, 380, 140)):
            self.radar_tree.heading(c, text=c.title())
            self.radar_tree.column(c, width=wd, anchor="w", stretch=c in ("name", "detail"))
        sb = ttk.Scrollbar(wrap, orient="vertical", command=self.radar_tree.yview)
        self.radar_tree.configure(yscrollcommand=sb.set)
        self.radar_tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="left", fill="y")
        self.radar_tree.bind("<Double-1>", lambda _e: self.open_radar_row())
        self.radar_tree.tag_configure("hiring", background=self.ROW_NEW)
        ttk.Label(f, text="Double-click a company to open its job board or source.",
                  style="Muted.TLabel").pack(anchor="w", pady=(4, 0))
        self.load_radar()

    def copy_radar_boards(self) -> None:
        """What the command-line watchlist prints: Board(...) lines for companies
        with a live board, ready to paste into BOARDS in job_sources.py."""
        rows = [r for r in self.radar_rows.values() if r["ats"]]
        if not rows:
            messagebox.showinfo("No boards yet",
                                "No tracked company has a known job board. Run 'Probe' first.")
            return
        # Personio boards are read by employer_feeds.py, not job_sources.py's ATSBoards (whose
        # ATS list has no Personio): as Board(...) lines they could not be fetched.
        boards = [r for r in rows if r["ats"] != "personio"]
        personio = [r for r in rows if r["ats"] == "personio"]
        market = lambda r: r["market"] if len(r["market"] or "") == 2 else "DE"
        parts = []
        if boards:
            parts.append("# job_sources.py, BOARDS:\n" + "\n".join(
                f'    Board("{r["name"]}", "{r["ats"]}", "{r["ats_slug"]}", '
                f'"{r["market"]}", "robotics"),' for r in boards))
        if personio:
            parts.append("# employer_feeds.py, COMPANIES:\n" + "\n".join(
                f'    PersonioCompany("{r["name"]}", "{r["ats_slug"]}", "{market(r)}", "robotics"),'
                for r in personio))
        self.clipboard_clear()
        self.clipboard_append("\n\n".join(parts))
        self.log(f"copied {len(boards)} Board(...) entries for job_sources.py and "
                 f"{len(personio)} PersonioCompany(...) entries for employer_feeds.py - paste "
                 "them there to monitor these companies permanently")

    def load_radar(self) -> None:
        self.radar_tree.delete(*self.radar_tree.get_children())
        self.radar_rows = {}
        signal = self.radar_signal.get() if hasattr(self, "radar_signal") else "all"
        rows = self.radar.all("" if signal == "all" else signal)
        if hasattr(self, "radar_summary"):
            boards = sum(1 for r in rows if r["ats"])
            self.radar_summary.set(f"{len(rows)} companies · {boards} with a live job board")
        for r in rows:
            board = f"{r['ats']}:{r['ats_slug']}" if r["ats"] else ""
            self.radar_rows[r["key"]] = dict(r)
            self.radar_tree.insert("", "end", iid=r["key"],
                                   tags=("hiring",) if r["ats"] else (),
                                   values=(r["name"], r["market"], r["signal"],
                                           r["detail"], board))

    def open_radar_row(self) -> None:
        for iid in self.radar_tree.selection():
            row = self.radar_rows.get(iid) or {}
            url = row.get("board_url") or row.get("source_url")
            if url:
                webbrowser.open(url)

    def export_radar(self) -> None:
        path = filedialog.asksaveasfilename(defaultextension=".csv",
                                            filetypes=[("CSV", "*.csv")])
        if not path:
            return
        rows = list(self.radar_rows.values())
        with open(path, "w", newline="", encoding="utf-8") as fh:
            wr = csv.writer(fh)
            wr.writerow(["name", "market", "signal", "detail", "ats", "slug",
                         "open_roles", "url"])
            for r in rows:
                wr.writerow([r["name"], r["market"], r["signal"], r["detail"],
                             r["ats"], r["ats_slug"], r["open_roles"],
                             r["board_url"] or r["source_url"]])
        self.log(f"exported {len(rows)} companies -> {path}")

    def run_funding(self) -> None:
        field = self.radar_field.get().strip()
        # Empty field: the same standard terms the command line scans
        fields = [field] if field else list(FUNDING_KEYWORDS[:6])
        months = self.radar_months.get()
        email = self.radar_email.get().strip()
        if email != load_settings().get("sec_email", ""):
            try:
                update_settings(sec_email=email)
            except OSError:
                pass

        def task(w: Worker) -> None:
            scanner = FormDScanner(email)
            found = []
            for fld in fields:
                if w.cancelled.is_set():
                    break
                try:
                    found += scanner.scan(fld, months, on_log=w.log)
                except Exception as exc:
                    w.log(f"SEC scan '{fld}' FAILED: {exc}")
            new = sum(1 for c in found if self.radar.upsert(c))
            w.log(f"{len(found)} filings matched, {new} companies new to the radar")
            if not found:
                w.log("Nothing matched. Try a broader term or a longer look-back.")
            self._ui(self.load_radar)

        self.start(f"SEC Form D · {field or 'all standard terms'}", task)

    def run_emerging(self) -> None:
        days = self.radar_days.get()
        min_roles = self.radar_min_roles.get()

        def task(w: Worker) -> None:
            try:
                found = emerging_employers(DB, days=days, min_roles=min_roles, on_log=w.log)
            except Exception as exc:
                w.log(f"FAILED: {exc}")
                return
            new = sum(1 for c in found if self.radar.upsert(c))
            w.log(f"{len(found)} employers seen, {new} new to the radar")
            if not found:
                w.log("No unrecognised employers yet — collect some jobs first.")
            self._ui(self.load_radar)

        self.start("New employers in collected jobs", task)

    def run_probe(self) -> None:
        typed = [n.strip() for n in self.radar_probe_names.get().split(",") if n.strip()]
        # a typed name that is a company already listed updates that row: "AMP Robotics"
        # was added beside "AMP Robotics Corp" (2026-10-11)
        listed = {company_base_key(r["name"]): r["name"] for r in self.radar.all()}
        typed = [listed.get(company_base_key(n), n) for n in typed]
        pending = typed or [r["name"] for r in self.radar.all() if not r["ats"]][:30]
        if not pending:
            messagebox.showinfo("Nothing to probe",
                                "Every tracked company already has a board, or the "
                                "radar is empty. Run step 1 or 2 first, or type company "
                                "names under 'Probe these names'.")
            return

        def task(w: Worker) -> None:
            prober = BoardProber()
            hits = 0
            for name in pending:
                if w.cancelled.is_set():
                    return
                c = prober.probe(name, on_log=w.log)
                if c.ats:
                    hits += 1
                self.radar.upsert(c)
            w.log(f"{hits} of {len(pending)} have a public job board")
            self._ui(self.load_radar)

        self.start(f"Probing {len(pending)} companies", task)

    # ------------------------------------- CV & cover-letter generator (Applications page)

    # Region auto-map: job source / country code → ATS region code
    _ATS_REGION_MAP = {
        "DE": "DE", "AT": "DE", "CH": "DE",
        "NL": "EU", "FR": "EU", "BE": "EU", "SE": "EU", "DK": "EU",
        "FI": "EU", "IT": "EU", "ES": "EU", "PT": "EU", "PL": "EU",
        "IE": "EU", "CZ": "EU", "NO": "EU",
        "GB": "UK", "UK": "UK",
        "US": "US", "CA": "US",
        "SG": "ASIA", "IN": "ASIA", "MY": "ASIA", "PH": "ASIA",
        "JP": "JP", "KR": "JP",
        "CN": "ASIA", "TW": "ASIA", "AU": "ASIA",
        # LinkedIn writes names, not codes ("Greater Munich Metropolitan Area")
        "GERMANY": "DE", "DEUTSCHLAND": "DE", "AUSTRIA": "DE", "SWITZERLAND": "DE",
        "MUNICH": "DE", "BERLIN": "DE", "HAMBURG": "DE", "STUTTGART": "DE",
        "FRANKFURT": "DE", "COLOGNE": "DE", "VIENNA": "DE", "ZURICH": "DE",
        "NETHERLANDS": "EU", "FRANCE": "EU", "BELGIUM": "EU", "SWEDEN": "EU",
        "DENMARK": "EU", "FINLAND": "EU", "ITALY": "EU", "SPAIN": "EU",
        "PORTUGAL": "EU", "POLAND": "EU", "IRELAND": "EU", "NORWAY": "EU",
        "PARIS": "EU", "AMSTERDAM": "EU", "EINDHOVEN": "EU", "MILAN": "EU", "ROME": "EU",
        "MADRID": "EU", "BARCELONA": "EU", "STOCKHOLM": "EU", "COPENHAGEN": "EU",
        "UNITED KINGDOM": "UK", "ENGLAND": "UK", "LONDON": "UK",
        "UNITED STATES": "US", "CANADA": "US",
        "SINGAPORE": "ASIA", "INDIA": "ASIA", "JAPAN": "JP",
    }

    def _panel_ats(self, f) -> None:
        # Models and profile are set once under Settings; here only
        # what changes from job to job.
        # ── job description ───────────────────────────────────────────────
        ttk.Label(f, text="Paste the job description, or double-click a job under Jobs.",
                  style="Muted.TLabel").pack(anchor="w", pady=(2, 4))
        self.ats_jd = tk.Text(f, height=10, wrap="word", undo=True, relief="solid",
                              borderwidth=1, highlightthickness=0, font=("Segoe UI", 10))
        self.ats_jd.pack(fill="both", expand=True)

        # ── action bar ────────────────────────────────────────────────────
        self._ats_bar = bar = ttk.Frame(f)
        bar.pack(fill="x", pady=(8, 0))
        self.ats_go = ttk.Button(bar, text="Generate", style="Run.TButton",
                                 command=self._ats_generate)
        self.ats_go.pack(side="right")
        ttk.Button(bar, text="Fit score", command=self._ats_fit_score).pack(side="right", padx=6)
        m = tk.Menu(bar, tearoff=False)
        m.add_command(label="Load job description from file…", command=self._ats_load_jd)
        m.add_command(label="Clear job description",
                      command=lambda: self.ats_jd.delete("1.0", "end"))
        m.add_separator()
        m.add_command(label="Open outputs folder", command=self._ats_open_outputs)
        self._menu_button(bar, "More ▾", m).pack(side="left")
        self._ats_opts_btn = ttk.Button(bar, text="Options ▸", style="Link.TButton",
                                        command=self._toggle_ats_options)
        self._ats_opts_btn.pack(side="left", padx=8)

        # ── options, folded away ──────────────────────────────────────────
        self._ats_opts = opts = ttk.Frame(f, padding=(0, 8, 0, 0))
        pad = dict(sticky="w", pady=3)
        ttk.Label(opts, text="Region").grid(row=0, column=0, **pad)
        self.ats_region = tk.StringVar(value=DEFAULT_REGION)
        ttk.Combobox(opts, textvariable=self.ats_region, values=sorted(ATS_REGIONS), width=7,
                     state="readonly").grid(row=0, column=1, padx=(6, 16), **pad)
        ttk.Label(opts, text="CV style").grid(row=0, column=2, **pad)
        self.ats_style = tk.StringVar(value="both")
        ttk.Combobox(opts, textvariable=self.ats_style, values=["ats", "styled", "both"],
                     width=7, state="readonly").grid(row=0, column=3, padx=(6, 16), **pad)
        self.ats_cover = tk.BooleanVar(value=True)
        self.ats_compile = tk.BooleanVar(value=True)
        checks_row = ttk.Frame(opts)
        checks_row.grid(row=1, column=0, columnspan=4, **pad)
        for text, var in (("Cover letter", self.ats_cover), ("Compile PDF", self.ats_compile)):
            ttk.Checkbutton(checks_row, text=text, variable=var).pack(side="left", padx=(0, 14))
        ttk.Label(opts, text="Recruiter name").grid(row=2, column=0, **pad)
        self.ats_recruiter = tk.StringVar()
        ttk.Entry(opts, textvariable=self.ats_recruiter, width=26).grid(
            row=2, column=1, columnspan=3, padx=6, **pad)
        ttk.Label(opts, text="Extra truthful context for the cover letter").grid(
            row=3, column=0, columnspan=4, **pad)
        self.ats_notes = tk.Text(opts, height=2, wrap="word", relief="solid", borderwidth=1)
        self.ats_notes.grid(row=4, column=0, columnspan=4, sticky="we")
        opts.columnconfigure(3, weight=1)

        # ── last result summary ───────────────────────────────────────────
        self.ats_result_var = tk.StringVar(value="")
        # A fixed-height slot: a 3-line result used to push Generate up and the job
        # description box down, so the buttons moved after every run.
        slot = ttk.Frame(f, height=64)
        slot.pack(side="bottom", fill="x", pady=(6, 0))
        slot.pack_propagate(False)
        ttk.Label(slot, textvariable=self.ats_result_var, foreground=self.GOOD,
                  wraplength=520, justify="left").pack(anchor="nw")

    def _toggle_ats_options(self) -> None:
        if self._ats_opts.winfo_ismapped():
            self._ats_opts.pack_forget()
            self._ats_opts_btn.configure(text="Options ▸")
        else:
            self._ats_opts.pack(fill="x", after=self._ats_bar)
            self._ats_opts_btn.configure(text="Options ▾")

    # ── ATS helpers ──────────────────────────────────────────────────────────

    def _ats_detect(self) -> None:
        try:
            base = self.ats_base_url.get().strip() or DEFAULT_BASE_URL
            models = list_local_models(base)
        except PipelineError as e:
            messagebox.showerror("No local server", str(e))
            return
        if models:
            if not self.ats_model.get().strip():     # keep a model list already entered
                self.ats_model.set(models[0])
            self.log(f"[ATS] Ollama models: {', '.join(models)}")
        else:
            self.log("[ATS] Ollama is running but has no models; run `ollama pull <model>`.")
        # the judge as entered, against what is downloaded
        wanted = [m.strip() for m in self.ats_model.get().split(",") if m.strip()]
        missing = [m for m in dict.fromkeys(wanted) if not any(_same_model(m, h) for h in models)]
        if missing:
            messagebox.showwarning(
                "Models not downloaded",
                "Ollama does not have:\n\n" + "\n".join(missing)
                + "\n\nDownload them in a terminal:\n\n"
                + "\n".join(f"ollama pull {m}" for m in missing))
        else:
            self.log("[ATS] The local judge model is downloaded.")

    def _ats_browse_profile(self) -> None:
        path = filedialog.askopenfilename(
            title="Select profile.json",
            filetypes=[("JSON", "*.json"), ("All files", "*.*")])
        if path:
            self.ats_profile_path.set(path)
            self._use_profile(path)

    def _use_profile(self, path: str) -> None:
        """Remember the profile for the next start and score jobs against it too."""
        remember_profile_path(path)
        scorer = load_default_scorer()
        if scorer is not None:
            self.scorer = scorer
            self.store.scorer = scorer.score
        self.log(f"[ATS] Profile set to {path} (remembered for next time)")
        self._related_skills()

    # ---------------- related search keywords ----------------

    def _related_skills(self, force: bool = False) -> None:
        """Look up search keywords related to the profile's skills in the background
        (ESCO + Claude) when the skills changed since the last lookup; see
        fit_score.py. Shown under Daily sweep -> Suggested keywords."""
        path = self.ats_profile_path.get().strip() or str(default_profile_path())
        log = lambda m: self._ui(lambda m=m: self.log(m))
        if force:
            try:
                profile = json.loads(Path(path).read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                self.log(f"[skills] Cannot read {path}: {exc}")
                return
            threading.Thread(target=fit_score.refresh_related, daemon=True, name="related-skills",
                             args=(profile, log, True)).start()
        else:
            fit_score.refresh_related_in_background(path, log)

    def _watch_profile(self) -> None:
        """Every 2 minutes: if profile.json was saved since the last look, refresh the
        related keywords (a no-op when only non-skill parts changed)."""
        try:
            path = Path(self.ats_profile_path.get().strip() or default_profile_path())
            mtime = path.stat().st_mtime
        except (OSError, AttributeError):
            mtime = 0.0
        if mtime and mtime != self._profile_mtime:
            self._profile_mtime = mtime
            self._related_skills()
            # new degrees / skills edited into the file by hand go into the word bank too
            try:
                self._profile_changed(json.loads(path.read_text(encoding="utf-8")))
            except (OSError, ValueError) as exc:
                self.log(f"[profile] Cannot read {path}: {exc}")
            if self._page == "profile":
                self._pf_reload_if_changed()
        self.after(120_000, self._watch_profile)

    def _ats_load_jd(self) -> None:
        path = filedialog.askopenfilename(
            filetypes=[("Text / Markdown", "*.txt *.md"), ("All files", "*.*")])
        if path:
            text = Path(path).read_text(encoding="utf-8", errors="replace")
            self.ats_jd.delete("1.0", "end")
            self.ats_jd.insert("1.0", text)

    def _ats_fit_score(self) -> None:
        """Score the pasted job description against the profile (FitScorer.explain),
        without adding anything to the job list."""
        jd = self.ats_jd.get("1.0", "end").strip()
        if not jd:
            messagebox.showwarning("Missing input", "Paste a job description first.")
            return
        scorer = self.scorer or load_default_scorer()
        if scorer is None:
            messagebox.showerror("No profile", f"Could not read {default_profile_path()}")
            return
        fields = dict(re.findall(r"^(Position|Location):\s*(.+)$", jd, re.MULTILINE))
        title = fields.get("Position") or next(l.strip() for l in jd.splitlines() if l.strip())
        job = Job(job_id="fit-check", title=title, company="",
                  location=fields.get("Location", ""), description=jd)
        summary = scorer.explain(job).summary()
        self.ats_result_var.set(f"Fit {summary}")
        self.log(f"[fit] {title[:60]}: {summary}")

    def _ats_open_outputs(self) -> None:
        folder = getattr(self, "_ats_last_out", None) or outputs_dir()
        Path(folder).mkdir(parents=True, exist_ok=True)
        if os.name == "nt":
            os.startfile(str(folder))
        else:
            os.system(f'xdg-open "{folder}" >/dev/null 2>&1 &')

    def prefill_ats(self, job: Job) -> None:
        """Called when the user double-clicks a job row.

        Switches to the Applications page, fills the job description box with whatever
        description we have, and auto-selects the best region.
        """
        # Build a JD text from what we have stored
        parts = []
        if job.title:
            parts.append(f"Position: {job.title}")
        if job.company:
            parts.append(f"Company:  {job.company}")
        if job.location:
            parts.append(f"Location: {job.location}")
        if job.employment_type:
            parts.append(f"Type:     {job.employment_type}")
        if job.url:
            parts.append(f"Apply:    {job.url}")
        if job.description and len(job.description.strip()) > 20:
            parts.append("")
            parts.append(job.description.strip())
        else:
            parts.append("")
            parts.append(
                "[No full description stored - open the link above, copy the full"
                " job description and paste it here before generating.]")
        jd_text = "\n".join(parts)

        self.ats_jd.delete("1.0", "end")
        self.ats_jd.insert("1.0", jd_text)

        # Auto-select region from job country / source
        region = self._infer_ats_region(job)
        self.ats_region.set(region)

        self.show_page("apps")
        self.log(f"[ATS] Pre-filled from: {job.title} @ {job.company} → region {region}")

    def _infer_ats_region(self, job: Job) -> str:
        """Best-guess region from job location and source."""
        loc = (job.location or "").upper()
        src = (job.source or "").lower()
        # source-based shortcut
        # Adzuna stores "adzuna:us"; accept "adzuna-us" too
        adzuna = re.match(r"adzuna[:-](\w+)", src)
        if "usajobs" in src or (adzuna and adzuna.group(1) == "us"):
            return "US"
        if "mcf" in src or (adzuna and adzuna.group(1) in ("sg", "in", "au", "nz")):
            return "ASIA"
        if adzuna and adzuna.group(1) in ADZUNA_EUROPE:
            return {"de": "DE", "at": "DE", "ch": "DE", "gb": "UK"}.get(adzuna.group(1), "EU")
        # location-based, whole words only: "AT" once matched inside "GREATER" and
        # "IT" inside "METROPOLITAN" ("Greater Munich Metropolitan Area")
        for token, code in self._ATS_REGION_MAP.items():
            if re.search(rf"\b{re.escape(token)}\b", loc):
                return code
        # fall back to stored region if available
        return DEFAULT_REGION

    # ── ATS generation ───────────────────────────────────────────────────────

    def _ats_generate(self) -> None:
        jd = self.ats_jd.get("1.0", "end").strip()
        if not jd:
            messagebox.showwarning("Missing input", "Paste a job description first.")
            return
        profile_path = self.ats_profile_path.get().strip()
        if not Path(profile_path).exists():
            messagebox.showerror(
                "Profile not found",
                f"Cannot find profile.json at:\n{profile_path}\n\n"
                "Browse to your profile.json file above.")
            return
        if self.worker and self.worker.is_alive():
            messagebox.showinfo("Busy", "A search is already running. Wait for it to finish.")
            return
        if is_bundled_copy(profile_path):
            self.log("[ATS] WARNING: using the profile.json packed into the .exe at build time - "
                     "your edits to your own file are not in it. Use Browse… to pick your file.")
        else:
            if Path(profile_path).resolve() != default_profile_path().resolve():
                self._use_profile(profile_path)        # typed in by hand: keep it too
            self.log(f"[ATS] Profile: {profile_path}")

        self.ats_go.configure(state="disabled")
        self.ats_result_var.set("Generating…")

        region    = self.ats_region.get()
        style     = self.ats_style.get()
        writer    = self.ats_writer.get().strip() or ats_claude.WRITER_MODEL
        reviewer  = self.ats_reviewer.get().strip() or ats_claude.REVIEWER_MODEL
        recruiter = self.ats_recruiter.get().strip()
        notes     = self.ats_notes.get("1.0", "end").strip()
        start = autopilot.availability_note(jd, autopilot.settings()["available_from"])
        notes = "\n".join(n for n in (notes, start) if n)
        compile_  = self.ats_compile.get()
        cover     = self.ats_cover.get()
        out_root  = outputs_dir()

        def task(w: Worker) -> None:
            try:
                w.log(f"[ATS] Region={region}  Style={style}")
                pkg, out = ats_claude.generate(
                    jd, region, Path(profile_path), out_root, style=style, cover=cover,
                    compile_pdf=compile_, recruiter=recruiter, notes=notes, writer=writer,
                    reviewer=reviewer, log=lambda m: w.log(f"[ATS] {m}"),
                    cancelled=w.cancelled.is_set)
                score = pkg["keywords"]["score"]
                reqs = pkg.get("requirements") or []
                if reqs:
                    req = [r for r in reqs if r["priority"] == "required"]
                    score = (f"{sum(r['status'] in ('have', 'alternative') for r in req)}/{len(req)} required met, "
                             f"keyword {score}")
                n_issues = len(pkg.get("issues") or [])
                checks_s = ("all checks passed" if not n_issues else
                            f"⚠ {n_issues} check(s) failed, see report.md")
                self._ui(lambda: self.ats_result_var.set(
                    f"Fit: {score}/100 · {checks_s} · {out}"))
                self._ui(lambda: setattr(self, "_ats_last_out", out))
            except PipelineError as e:
                w.log(f"[ATS] ERROR: {e}")
                # Bind the text now: Python unbinds `e` when the except block ends,
                # so a lambda reading it later would raise NameError.
                err = str(e)
                if err.startswith("Cancelled"):     # you pressed Cancel: not a failure
                    self._ui(lambda: self.ats_result_var.set("Cancelled - nothing was written."))
                else:
                    self._ui(lambda: self.ats_result_var.set("Failed — see activity log"))
                    self._ui(lambda: messagebox.showerror("ATS pipeline failed", err))
            finally:
                self._ui(lambda: self.ats_go.configure(state="normal"))

        # Reuse the existing Worker / thread infrastructure
        self.worker = Worker(task, self.events)
        self.worker.start()
        self.progress.start(12)
        self.cancel_btn.configure(state="normal")
        self.status.set("ATS Tailor running…")
        self.log("[ATS] Generation started: Claude writes, reviews and revises. Your profile "
                 "and this ad are sent to Anthropic. The window will not freeze.")

    def _country_grid(self, parent, row: int, col: int, codes, preset) -> dict:
        frame = ttk.Frame(parent)
        frame.grid(row=row, column=col, columnspan=3, sticky="w", pady=(8, 0))
        vars_: dict[str, tk.BooleanVar] = {}
        for i, code in enumerate(sorted(codes)):
            v = tk.BooleanVar(value=code in preset)
            name = MARKETS[code].name if code in MARKETS else code
            ttk.Checkbutton(frame, text=f"{code} {name}", variable=v).grid(
                row=i // 4, column=i % 4, sticky="w", padx=(0, 14))
            vars_[code] = v
        return vars_

    @staticmethod
    def _selected(vars_: dict) -> list[str]:
        return [c for c, v in vars_.items() if v.get()]

    # ---------------- results table ----------------

    COLS = ("fit", "title", "company", "location", "type", "posted", "status")

    def _results(self, parent) -> None:
        bar = ttk.Frame(parent)
        bar.pack(fill="x", pady=(0, 8))
        self.filter_var = tk.StringVar()
        e = ttk.Entry(bar, textvariable=self.filter_var, width=24)
        e.pack(side="left")
        e.bind("<KeyRelease>", lambda _e: self.apply_filter())
        self.bind_all("<Control-f>", lambda _e: (self.show_page("jobs"), e.focus_set()))
        self._placeholder(e, "Search jobs…")

        # Show: one choice instead of separate checkboxes and spinboxes.
        self.show_var = tk.StringVar(value="all")
        seg = ttk.Frame(bar)
        seg.pack(side="left", padx=(12, 0))
        for value, text in (("all", "All"), ("new", "New"), ("24h", "Last 24h"),
                            ("tracked", "Tracked")):
            ttk.Radiobutton(seg, text=text, value=value, variable=self.show_var,
                            style="Seg.Toolbutton", command=self.apply_filter).pack(side="left")
        ttk.Label(bar, text="Fit ≥").pack(side="left", padx=(14, 4))
        self.min_fit = tk.IntVar(value=0)
        fit = ttk.Combobox(bar, textvariable=self.min_fit, values=[0, 40, 50, 60, 70], width=4,
                           state="readonly")
        fit.pack(side="left")
        fit.bind("<<ComboboxSelected>>", lambda _e: self.apply_filter())

        menu = tk.Menu(bar, tearoff=False)
        menu.add_command(label="Export visible jobs…", command=self.export)
        menu.add_command(label="Summary (in the activity log)", command=self.show_summary)
        menu.add_command(label="Re-score against my profile", command=self.rescore_all)
        menu.add_command(label="Reload", command=self.load_saved)
        menu.add_separator()
        menu.add_command(label="Delete untracked jobs…", command=self.clear_db)
        self._menu_button(bar, "More ▾", menu).pack(side="right")
        tmenu = tk.Menu(bar, tearoff=False)
        for st in STATUSES:
            tmenu.add_command(label=st.title(), command=lambda s=st: self.set_selected_status(s))
        tmenu.add_separator()
        tmenu.add_command(label="Stop tracking", command=lambda: self.set_selected_status(""))
        self._menu_button(bar, "Track ▾", tmenu).pack(side="right", padx=6)
        ttk.Button(bar, text="Open", command=self.open_selected).pack(side="right")
        ttk.Button(bar, text="Tailor CV", style="Run.TButton",
                   command=self._ctx_tailor).pack(side="right", padx=6)

        wrap = ttk.Frame(parent)
        wrap.pack(fill="both", expand=True)
        self.tree = ttk.Treeview(wrap, columns=self.COLS, show="headings", selectmode="extended")
        widths = {"fit": 44, "title": 300, "company": 150, "location": 140,
                  "type": 90, "posted": 84, "status": 70}
        for c in self.COLS:
            self.tree.heading(c, text=c.title(), command=lambda cc=c: self.sort_by(cc))
            self.tree.column(c, width=widths[c], anchor="center" if c == "fit" else "w",
                             stretch=c in ("title", "company", "location"))
        vs = ttk.Scrollbar(wrap, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=vs.set)
        self.tree.pack(side="left", fill="both", expand=True)
        vs.pack(side="left", fill="y")
        self.tree.bind("<Double-1>", self._on_result_double_click)
        self.tree.bind("<Button-3>", self._on_result_right_click)
        self.tree.bind("<<TreeviewSelect>>", self._on_result_select)
        self.tree.tag_configure("new", background=self.ROW_NEW)
        self.tree.tag_configure("fresh", foreground=self.GOOD)
        self.tree.tag_configure("tracked", background=self.ROW_TRACKED)

        self.fit_detail = tk.StringVar(
            value="Double-click a job to tailor a CV for it · Ctrl+double-click opens the posting "
                  "· right-click to track it")
        ttk.Label(parent, textvariable=self.fit_detail, style="Muted.TLabel",
                  wraplength=1000, justify="left").pack(anchor="w", pady=(6, 0))
        self._new_ids: set[str] = set()

        self.ctx_menu = tk.Menu(self, tearoff=False)
        self.ctx_menu.add_command(label="Open in browser", command=self.open_selected)
        self.ctx_menu.add_command(label="Tailor CV for this job", command=self._ctx_tailor)
        self.ctx_menu.add_separator()
        for st in STATUSES:
            self.ctx_menu.add_command(label=f"Mark {st}", command=lambda s=st: self.set_selected_status(s))
        self.ctx_menu.add_command(label="Stop tracking", command=lambda: self.set_selected_status(""))

    def _menu_button(self, parent, text: str, menu: tk.Menu) -> ttk.Button:
        """A normal button that drops a menu: ttk's Menubutton draws a wide combobox-like
        arrow box in this theme."""
        btn = ttk.Button(parent, text=text)
        btn.configure(command=lambda: menu.tk_popup(btn.winfo_rootx(),
                                                    btn.winfo_rooty() + btn.winfo_height()))
        return btn

    def _placeholder(self, entry: ttk.Entry, text: str) -> None:
        """Grey hint text in an empty entry, instead of a label beside it."""
        var = entry.cget("textvariable")

        def show(_e=None) -> None:
            if not entry.get():
                entry.insert(0, text)
                entry.configure(foreground=self.MUTED)

        def hide(_e=None) -> None:
            if str(entry.cget("foreground")) == self.MUTED:
                entry.delete(0, "end")
                entry.configure(foreground=self.TEXT)

        entry.bind("<FocusIn>", hide, add="+")
        entry.bind("<FocusOut>", show, add="+")
        self._hints = getattr(self, "_hints", {})
        self._hints[str(var)] = text
        show()

    def _filter_text(self) -> str:
        text = self.filter_var.get()
        return "" if text == getattr(self, "_hints", {}).get(str(self.filter_var), None) else text

    # ---------------- results helpers ----------------

    @staticmethod
    def _posted_label(job: Job) -> str:
        dt = parse_posted(job.posted_at)
        return dt.astimezone().strftime("%Y-%m-%d") if dt else ""

    def _values(self, job: Job) -> tuple:
        fit = "" if job.fit_score is None else job.fit_score
        return (fit, job.title, job.company, job.location, job.employment_type,
                self._posted_label(job), job.status)

    def _tags(self, job: Job, new: bool) -> tuple:
        tags = []
        if new:
            tags.append("new")
        elif job.status:
            tags.append("tracked")
        a = age_hours(job)
        if a is not None and a <= 24:
            tags.append("fresh")
        return tuple(tags)

    def _passes(self, job: Job) -> bool:
        needle = self._filter_text().lower().strip()
        if needle:
            hay = f"{job.title} {job.company} {job.location} {job.employment_type} {job.status}".lower()
            if needle not in hay:
                return False
        show = self.show_var.get()
        if show == "new" and job.job_id not in self._new_ids:
            return False
        if show == "tracked" and not job.status:
            return False
        if show == "24h":
            a = age_hours(job)
            if a is None or a > 24:
                return False
        try:
            floor = int(self.min_fit.get())
        except (tk.TclError, ValueError):
            floor = 0
        if floor and (job.fit_score or 0) < floor:
            return False
        return True

    # ---------------- activity log & status bar ----------------

    def _console(self, parent) -> None:
        """The activity log, hidden until asked for: the status bar shows its last line."""
        self._log_box = box = ttk.Frame(parent, padding=(18, 0, 18, 0))
        self.console = tk.Text(box, height=9, wrap="word", font=("Consolas", 9), relief="flat",
                               bg="#121418", fg="#c9d1db", insertbackground="white",
                               padx=8, pady=6)
        cs = ttk.Scrollbar(box, orient="vertical", command=self.console.yview)
        self.console.configure(yscrollcommand=cs.set, state="disabled")
        self.console.pack(side="left", fill="both", expand=True)
        cs.pack(side="left", fill="y")

    def toggle_log(self) -> None:
        if self._log_box.winfo_ismapped():
            self._log_box.pack_forget()
            self._log_btn.configure(text="Activity log ▴")
        else:
            self._log_box.pack(side="bottom", fill="x", pady=(0, 4))
            self._log_btn.configure(text="Activity log ▾")

    def _statusbar(self, parent) -> None:
        line = tk.Frame(parent, bg=self.LINE, height=1)
        bar = ttk.Frame(parent, padding=(18, 6, 18, 8))
        bar.pack(side="bottom", fill="x")
        line.pack(side="bottom", fill="x")
        # Right-hand controls first: pack gives space in order, and a long message
        # packed before them squeezed the Stop button down to "S" (2026-10-04).
        self._log_btn = ttk.Button(bar, text="Activity log ▴", style="Link.TButton",
                                   command=self.toggle_log)
        self._log_btn.pack(side="right")
        self.progress = ttk.Progressbar(bar, mode="indeterminate", length=140)
        self.progress.pack(side="right", padx=10)
        self.cancel_btn = ttk.Button(bar, text="Stop", command=self.cancel, state="disabled")
        self.cancel_btn.pack(side="right")
        self.status = tk.StringVar(value="Ready")
        ttk.Label(bar, textvariable=self.status, style="H2.TLabel").pack(side="left")
        self.last_msg = tk.StringVar(value="")
        ttk.Label(bar, textvariable=self.last_msg, style="Muted.TLabel").pack(
            side="left", padx=(14, 0))

    # ---------------- plumbing ----------------

    def log(self, msg: str) -> None:
        self.console.configure(state="normal")
        self.console.insert("end", f"{datetime.now():%H:%M:%S}  {msg}\n")
        self.console.see("end")
        self.console.configure(state="disabled")
        first = msg.strip().splitlines()[0] if msg.strip() else ""
        self.last_msg.set(first if len(first) <= 110 else first[:107] + "…")
        if msg.startswith("ERROR") and not self._log_box.winfo_ismapped():
            self.toggle_log()

    def _drain(self) -> None:
        try:
            while True:
                kind, payload = self.events.get_nowait()
                if kind == "log":
                    self.log(payload)
                elif kind == "job":
                    job, tag = payload
                    self._insert(job, new=True)
                elif kind == "call":
                    payload()
                elif kind == "done":
                    self._finish()
        except queue.Empty:
            pass
        self.after(120, self._drain)

    def _ui(self, fn) -> None:
        """Run fn on the Tk main thread. Safe to call from a worker thread,
        where touching Tk directly (even self.after) is not."""
        self.events.put(("call", fn))

    def _insert(self, job: Job, new: bool = False) -> None:
        iid = job.job_id
        if iid in self.rows:
            return
        self.rows[iid] = job
        if new:
            self._new_ids.add(iid)
        if self._passes(job):
            self.tree.insert("", "end", iid=iid, tags=self._tags(job, new),
                             values=self._values(job))
            if new:
                self._place(iid)
        self._count_badges()

    def _count_badges(self) -> None:
        new = len(self._new_ids)
        self.set_badge("jobs", f"{len(self.rows)}" + (f"  +{new}" if new else ""))
        if not (self.worker and self.worker.is_alive()):
            self.status.set(f"{len(self.rows)} jobs")

    def start(self, label: str, fn) -> None:
        if self.worker and self.worker.is_alive():
            messagebox.showinfo("Busy", "A search is already running.")
            return
        self.log(f"--- {label} ---")
        self.status.set(label)
        self.progress.start(12)
        self.cancel_btn.configure(state="normal")
        # A job search started from Find jobs: watch the results come in.
        if self._page == "find":
            self.show_page("jobs")
        self.worker = Worker(fn, self.events)
        self.worker.start()

    def _finish(self) -> None:
        self.progress.stop()
        self.cancel_btn.configure(state="disabled")
        new = len(self._new_ids)
        self.status.set(f"Done — {len(self.rows)} jobs" + (f", {new} new" if new else ""))
        self.log("finished")

    def cancel(self) -> None:
        if self.worker:
            self.worker.cancelled.set()
            self.log("stopping after current request…")

    # ---------------- searches ----------------

    def run_phd(self) -> None:
        codes = self._selected(self.phd_countries)
        if not codes:
            messagebox.showwarning("No countries", "Pick at least one country.")
            return
        field = self.phd_field.get().strip() or "robotics"
        pages = self.phd_pages.get()
        funded = self.phd_funded.get()
        max_terms = self.phd_max_terms.get()

        def task(w: Worker) -> None:
            provider = PhdProvider()
            if provider.ping(on_log=w.log) == 0:
                w.log("EURES reports 0 vacancies portal-wide — likely a temporary portal issue.")
            grand_total = kept = off_field = 0
            for code in codes:
                if w.cancelled.is_set():
                    return
                for term in PHD_TERMS.get(code, ("PhD position",))[:max_terms]:
                    if w.cancelled.is_set():
                        return
                    query = f"{term} {field}"
                    try:
                        jobs = provider.search_phd(query, code, pages, on_log=w.log)
                    except Exception as exc:
                        w.log(f"  {code} '{query}' FAILED: {exc}")
                        continue
                    grand_total += len(jobs)
                    for job in jobs:
                        if funded and not FUNDING_MARKERS.search(job.title + job.description):
                            continue
                        if SENIOR_MARKERS.search(job.title):
                            continue
                        if not matches_field(job, field):     # EURES matches ANY query word
                            off_field += 1
                            continue
                        kept += 1
                        if self.store.upsert(job):
                            w.found(job)
            w.log(f"{grand_total} returned by EURES, {kept} passed filters"
                  + (f" ({off_field} not about {field!r} left out)" if off_field else ""))
            if grand_total and not kept:
                w.log("Everything was filtered out — try unticking 'Funded positions only'.")
            elif not grand_total:
                w.log("EURES returned nothing. Try a broader field, or more countries.")

        self.start(f"PhD · {field}", task)

    def run_grad(self) -> None:
        picked = self.company_list.curselection()
        boards = [self._companies[i] for i in picked] if picked else list(self._companies)
        strict = self.grad_strict.get()
        jobspy_fallback = self.grad_jobspy_fallback.get()

        def task(w: Worker) -> None:
            fetcher = ATSBoards()
            total = 0
            dead_boards = []
            for b in boards:
                if w.cancelled.is_set():
                    return
                try:
                    postings = fetcher.fetch(b)
                except Exception as exc:
                    w.log(f"{b.company}: FAILED — {exc}")
                    dead_boards.append(b)
                    continue
                if not postings:
                    dead_boards.append(b)
                w.log(f"{b.company} ({b.ats}): {len(postings)} postings")
                total += len(postings)
                for job in postings:
                    blob = f"{job.title} {job.description[:800]}"
                    if not MECHATRONICS_MARKERS.search(blob):
                        continue
                    if SENIOR_MARKERS.search(job.title):
                        continue
                    grad = bool(GRAD_MARKERS.search(blob))
                    if strict and not grad:
                        continue
                    job.employment_type = "graduate" if grad else "entry-candidate"
                    if self.store.upsert(job):
                        w.found(job)
            w.log(f"{total} postings scanned across {len(boards)} employers")
            if jobspy_fallback and not w.cancelled.is_set():
                _jobspy_fallback_for(self.store, dead_boards, w, strict)

        self.start(f"Employer boards · {len(boards)} companies", task)

    def run_student(self) -> None:
        codes = self._selected(self.stu_countries)
        if not codes:
            messagebox.showwarning("No countries", "Pick at least one country.")
            return
        field = self.stu_field.get().strip()
        kind = self.stu_kind.get()
        kinds = list(KINDS) if kind == "(all)" else [kind]
        pages = self.stu_pages.get()
        max_terms = self.stu_max_terms.get()
        strict = self.stu_strict.get()

        def task(w: Worker) -> None:
            provider = EuresProvider()
            provider.ping(on_log=w.log)
            intern = InternshipProvider()
            attr = {"internship": "internship", "working_student": "working_student",
                    "werkstudent": "working_student",
                    "graduate": "graduate", "thesis": "thesis"}
            grand_total = kept = off_field = 0
            for code in codes:
                if w.cancelled.is_set():
                    return
                market = MARKETS[code]
                terms: list[str] = []
                for k in kinds:
                    terms.extend(getattr(market, attr[k]))
                for term in terms[:max_terms]:
                    if w.cancelled.is_set():
                        return
                    query = f"{term} {field}".strip()
                    try:
                        if "internship" in kinds and len(kinds) == 1:
                            # Internships also get the structured offering-code filter.
                            jobs = intern.search_intern(query, code, pages, on_log=w.log)
                        else:
                            jobs = provider.search(query, "", pages, False, country=code,
                                                   on_log=w.log)
                    except Exception as exc:
                        w.log(f"  {code} '{query}' FAILED: {exc}")
                        continue
                    grand_total += len(jobs)
                    for job in jobs:
                        ok, _ = is_student_suitable(job)
                        if not ok:
                            continue
                        if not matches_field(job, field):     # EURES matches ANY query word
                            off_field += 1
                            continue
                        label = classify(job, market)
                        if strict and label is None:
                            continue
                        job.employment_type = label or job.employment_type
                        kept += 1
                        if self.store.upsert(job):
                            w.found(job)
            w.log(f"{grand_total} returned by EURES, {kept} passed filters"
                  + (f" ({off_field} not about {field!r} left out)" if off_field else ""))
            if grand_total and not kept:
                w.log("Everything was filtered out — try a broader field term.")
            elif not grand_total:
                w.log("EURES returned nothing for these terms.")

        self.start(f"Student roles · {field}", task)

    # ---------------- table actions ----------------

    def load_saved(self) -> None:
        self.tree.delete(*self.tree.get_children())
        self.rows.clear()
        for r in self.store.all():
            self._insert(Job.from_row(r))
        # counted here too: with no rows nothing is inserted, and the sidebar kept
        # "Jobs 221" after every job was deleted (2026-10-11)
        self._new_ids &= set(self.rows)
        self._count_badges()
        self._sort("fit", reverse=True)
        fresh = sum(1 for j in self.rows.values() if (a := age_hours(j)) is not None and a <= 24)
        self.log(f"loaded {len(self.rows)} saved roles · {fresh} posted in the last 24h")

    def apply_filter(self) -> None:
        self.tree.delete(*self.tree.get_children())
        for iid, job in self.rows.items():
            if self._passes(job):
                self.tree.insert("", "end", iid=iid, values=self._values(job),
                                 tags=self._tags(job, iid in self._new_ids))
        self._sort(*getattr(self, "_last_sort", ("fit", True)))
        self.status.set(f"{len(self.tree.get_children(''))} of {len(self.rows)} jobs shown")

    def _sort_key(self, iid: str, col: str):
        v = self.tree.set(iid, col)
        if col == "fit":
            return int(v) if str(v).isdigit() else -1
        return str(v).lower()

    def _place(self, iid: str) -> None:
        """Move a row just added to where the current sorting puts it: new results
        stayed at the bottom, a 73 below the 62s (2026-12-16)."""
        col, reverse = getattr(self, "_last_sort", ("fit", True))
        own = self._sort_key(iid, col)
        for pos, other in enumerate(self.tree.get_children("")):
            if other != iid:
                theirs = self._sort_key(other, col)
                if (theirs < own) if reverse else (theirs > own):
                    self.tree.move(iid, "", pos)
                    return

    def _sort(self, col: str, reverse: bool) -> None:
        items = sorted(self.tree.get_children(""), key=lambda k: self._sort_key(k, col),
                       reverse=reverse)
        for pos, k in enumerate(items):
            self.tree.move(k, "", pos)
        self._last_sort = (col, reverse)

    def sort_by(self, col: str) -> None:
        # Numbers and dates read best largest/newest first on the first click.
        default = col in ("fit", "posted")
        last_col, last_rev = getattr(self, "_last_sort", (None, False))
        reverse = (not last_rev) if col == last_col else default
        self._sort(col, reverse)

    def _selected_jobs(self) -> list[Job]:
        return [self.rows[i] for i in self.tree.selection() if i in self.rows]

    def _on_result_select(self, _event=None) -> None:
        jobs = self._selected_jobs()
        if len(jobs) != 1 or self.scorer is None:
            return
        job = jobs[0]
        res = self.scorer.explain(job)
        age = age_hours(job)
        age_s = "" if age is None else (f" · posted {age:.0f}h ago" if age < 48 else f" · posted {age / 24:.0f}d ago")
        self.fit_detail.set(f"Fit {res.summary()}{age_s} · source: {job.source}")

    def _on_result_right_click(self, event) -> None:
        iid = self.tree.identify_row(event.y)
        if not iid:
            return
        if iid not in self.tree.selection():
            self.tree.selection_set(iid)
        self.ctx_menu.tk_popup(event.x_root, event.y_root)

    def _ctx_tailor(self) -> None:
        jobs = self._selected_jobs()
        if jobs:
            self.prefill_ats(jobs[0])

    def set_selected_status(self, status: str) -> None:
        jobs = self._selected_jobs()
        if not jobs:
            messagebox.showinfo("Nothing selected", "Select one or more jobs first.")
            return
        for job in jobs:
            self.store.set_status(job.job_id, status)
            r = self.store.get(job.job_id)
            if r is not None:
                fresh = Job.from_row(r)
                self.rows[job.job_id] = fresh
                if self.tree.exists(job.job_id):
                    self.tree.item(job.job_id, values=self._values(fresh),
                                   tags=self._tags(fresh, False))
        self.log(f"{len(jobs)} job(s) → {status or 'untracked'}")
        self.refresh_tracker()

    def rescore_all(self) -> None:
        self.scorer = load_default_scorer()
        if self.scorer is None:
            messagebox.showerror("No profile", f"Could not read {default_profile_path()}")
            return
        self.store.scorer = self.scorer.score
        n = rescore(self.store, self.scorer)
        self.log(f"re-scored {n} jobs against {default_profile_path()}")
        self.load_saved()

    def show_summary(self) -> None:
        """The app's version of the command-line report / stats commands."""
        rows = self.store.all()
        if not rows:
            self.log("summary: nothing stored yet")
            return

        def top(counts: dict[str, int], n: int = 10) -> str:
            return ", ".join(f"{k} {v}" for k, v in
                             sorted(counts.items(), key=lambda x: -x[1])[:n])

        by_source: dict[str, int] = {}
        by_type: dict[str, int] = {}
        by_market: dict[str, int] = {}
        by_company: dict[str, int] = {}
        remote = 0
        for r in rows:
            src = (r["source"] or "?").split(":")[0]
            by_source[src] = by_source.get(src, 0) + 1
            kind = r["employment_type"] or "other"
            by_type[kind] = by_type.get(kind, 0) + 1
            if r["company"]:
                by_company[r["company"]] = by_company.get(r["company"], 0) + 1
            remote += bool(r["remote"])
            loc = (r["location"] or "").lower()
            for code, m in MARKETS.items():
                if m.name.lower() in loc or any(c.lower() in loc for c in m.cities):
                    by_market[m.name] = by_market.get(m.name, 0) + 1
                    break
        tracked = sum(1 for r in rows if r["status"])
        self.log(f"summary: {len(rows)} roles stored · {tracked} tracked · {remote} remote")
        self.log(f"  by source:  {top(by_source)}")
        self.log(f"  by type:    {top(by_type)}")
        if by_market:
            self.log(f"  by market:  {top(by_market)}")
        self.log(f"  top companies: {top(by_company)}")

    def _on_result_double_click(self, event) -> None:
        """First double-click: pre-fill the CV tailor (Applications). Ctrl+double-click: open URL."""
        iid = self.tree.identify_row(event.y)
        if not iid:
            return
        job = self.rows.get(iid)
        if not job:
            return
        # Ctrl held → open URL in browser (power-user shortcut)
        if event.state & 0x4:
            if job.url:
                webbrowser.open(job.url)
        else:
            self.prefill_ats(job)

    def open_selected(self) -> None:
        for job in self._selected_jobs():
            if job.url:
                webbrowser.open(job.url)

    def export(self) -> None:
        path = filedialog.asksaveasfilename(
            defaultextension=".csv",
            filetypes=[("CSV", "*.csv"), ("JSON", "*.json")])
        if not path:
            return
        visible = [self.rows[i] for i in self.tree.get_children("")]
        if path.endswith(".json"):
            with open(path, "w", encoding="utf-8") as fh:
                json.dump([vars(j) for j in visible], fh, indent=2, ensure_ascii=False)
        else:
            with open(path, "w", newline="", encoding="utf-8") as fh:
                wr = csv.writer(fh)
                wr.writerow(["fit", "title", "company", "location", "type", "posted",
                             "status", "applied", "follow_up", "notes", "url"])
                for j in visible:
                    wr.writerow([j.fit_score, j.title, j.company, j.location, j.employment_type,
                                 j.posted_at, j.status, j.applied_at, j.follow_up, j.notes, j.url])
        self.log(f"exported {len(visible)} rows → {path}")

    def clear_db(self) -> None:
        if messagebox.askyesno("Clear untracked jobs",
                               "Delete all saved roles you are NOT tracking?\n\n"
                               "Jobs with a status (saved, applied, interview…) are kept."):
            n = self.store.clear()
            self.log(f"deleted {n} untracked roles")
            self.load_saved()


def ats_headless(argv: list) -> int:
    """`JobsearchAssistant.exe --ats JOB.txt [--region DE]`: the CV tab's Generate
    without the window, with the tab's defaults (both CV styles, cover letter,
    compiled PDFs) and the tab's profile lookup.
    The .exe has no console, so the log also goes to ats_headless.log in the
    data folder."""
    import argparse
    p = argparse.ArgumentParser(prog="JobsearchAssistant.exe --ats")
    p.add_argument("--ats", required=True, metavar="JOB_TEXT_FILE")
    p.add_argument("--region", default=DEFAULT_REGION)
    p.add_argument("--profile", default=None)
    p.add_argument("--writer", default=ats_claude.WRITER_MODEL)
    p.add_argument("--reviewer", default=ats_claude.REVIEWER_MODEL)
    args, _ = p.parse_known_args(argv)
    log_file = data_dir() / "ats_headless.log"
    with open(log_file, "w", encoding="utf-8") as fh:
        def log(m: str) -> None:
            fh.write(m + "\n")
            fh.flush()
        try:
            profile = Path(args.profile) if args.profile else default_profile_path()
            log(f"[ATS] Profile: {profile}" + ("  (WARNING: the copy packed into the .exe)"
                                               if is_bundled_copy(profile) else ""))
            jd = Path(args.ats).read_text(encoding="utf-8")
            pkg, out = ats_claude.generate(jd, args.region, profile, outputs_dir(),
                                           compile_pdf=True, writer=args.writer,
                                           reviewer=args.reviewer,
                                           log=lambda m: log(f"[ATS] {m}"))
            log(f"[ATS] Done: {out}")
            return 0
        except Exception:  # noqa: BLE001 - report everything in the log file
            log(traceback.format_exc())
            return 1


def _install_crash_log():
    """The windowed .exe has no console, so whatever ended the app left no trace (it
    closed on the New companies page, 2026-10-21, and could not be reproduced).
    Python errors, errors in worker threads and window callbacks, and hard crashes
    (faulthandler) go to crash.log in the data folder. A clean exit writes "closed
    normally", so a run with no closing line was killed from outside."""
    import atexit
    import faulthandler
    import time
    path = data_dir() / "crash.log"
    try:
        big = path.exists() and path.stat().st_size > 1_000_000
        fh = open(path, "w" if big else "a", encoding="utf-8", buffering=1)
    except OSError:
        return None
    stamp = lambda: time.strftime("%Y-%m-%d %H:%M:%S")
    fh.write(f"\n=== started {stamp()} (pid {os.getpid()})\n")
    faulthandler.enable(file=fh, all_threads=True)

    def hook(kind, exc_type, exc, tb):
        fh.write(f"--- {kind}, {stamp()}\n" + "".join(traceback.format_exception(exc_type, exc, tb)))
    sys.excepthook = lambda t, e, tb: hook("unhandled error", t, e, tb)
    threading.excepthook = lambda a: hook(f"error in thread {getattr(a.thread, 'name', '')}",
                                          a.exc_type, a.exc_value, a.exc_traceback)
    atexit.register(lambda: fh.write(f"=== closed normally {stamp()}\n"))
    return hook


if __name__ == "__main__":
    # The Windows scheduled task runs "JobsearchAssistant.exe --sweep": do the daily
    # sweep headless (no window) and exit.
    if "--sweep" in sys.argv:
        sys.exit(daily_sweep.headless(sys.argv[1:]))
    if "--ats" in sys.argv:
        sys.exit(ats_headless(sys.argv[1:]))
    crash_hook = _install_crash_log()
    app = App()
    if crash_hook:
        # Tk reports callback errors to stderr, which the .exe does not have
        def report(exc_type, exc, tb):
            crash_hook("error in a window callback", exc_type, exc, tb)
            tk.Tk.report_callback_exception(app, exc_type, exc, tb)
        app.report_callback_exception = report
    app.mainloop()
