#!/usr/bin/env python3
"""ctl — the TUI for evidence-mcp.

Top:    nav menus — Log ((b)ottom, (t)op, (c)lear), Admin ((u)pdate, (q)uit); host badge
        Space pauses the view / jumps back to the end; scrolling back pauses too
        Drag to select text: it is copied on release (OSC 52); URLs are hyperlinks (OSC 8)
        Double-click selects (and copies) that one line, not the whole pane
Middle: <library>/logs/evidence.log, followed live (tail -F), coloured per field;
        (m)ark appends "==== mark <time> ====" between blank lines, (e)rase
        (pressed twice) truncates the file
        (verify lines: verdict green / red / yellow for supported / not_supported / unverifiable,
        basis coloured like a level, score in blue, "verdict=" / "basis=" / "score=" dropped);
        the date and the word "tier" are not shown; the client column (who made the
        call: FH_CLIENT_NAME, else the server's host name) is shown with FH_CLIENT_SHOW=true
        FH_TUI_PULL=1 (default 0 = off): the same pull at the start of every rescan,
        quiet unless something changed or failed; one pull at a time per checkout (a lock
        in .git), a second TUI on the same checkout skips its cycle — for a TUI that
        runs unattended from a clone (e.g. in a container)
        FH_TUI_PORT (default 0 = none): GET /status on 0.0.0.0:PORT answers the JSON
        snapshot the last scan built (status ok/degraded, problems, counts, log activity over
        the last hour, the verify model's health), for a dashboard or a monitor; the
        log's "!!" alerts are problems too, one per host and kind, until that kind has
        worked again on that host or FH_TUI_ALERT_HOURS (default 24) passed
Bottom: status bar — the library path; library counts (entries by level,
        retracted), rescanned every STATUS_SECS (default 60; a scan reads every
        meta file, so keep it rare once the library is in the thousands)

The TUI never writes to the library; only (m)ark and (e)rase write the log. Settings and the
library are resolved from the caller's working directory, as the server does
(src/env.ts, src/layout.ts): .env is FH_ENV, else ./.env, else
<library>/.env; the library is FH_EVIDENCE_DIR, else /evidence when it exists,
else ./evidence. The environment wins over the file. Started from a project's
root (`npm run --prefix <this repo> tui`), the TUI shows that project's library.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

os.environ.setdefault("ESCDELAY", "2000")  # arrow keys arrive as escape sequences; a short ESCDELAY splits them under load

from rich.highlighter import Highlighter  # noqa: E402
from rich.style import Style  # noqa: E402
from rich.text import Text  # noqa: E402
from textual import events  # noqa: E402
from textual.app import App, ComposeResult  # noqa: E402
from textual.binding import Binding  # noqa: E402
from textual.containers import Horizontal, Vertical  # noqa: E402
from textual.geometry import Offset  # noqa: E402
from textual.selection import Selection  # noqa: E402
from textual.widgets import Input, Log, Select, Static  # noqa: E402

NULL = getattr(Select, "NULL", getattr(Select, "BLANK", None))  # the "no selection" sentinel

TUI_VERSION = 254   # plain counter: bump on every change to tui/
REPO_ROOT = Path(__file__).resolve().parents[1]   # this checkout: git pull, the TUI's own version and files
CTL_PATH = Path(__file__).resolve()
CWD = Path.cwd()                                   # the caller's project: its .env and its library (run.sh keeps it)
TAIL_LINES = 1000        # how much history is shown at start
POLL_SECS = 2.0          # how often the log file is checked: each new batch scrolls and repaints the whole log pane
                         # (~28 KB of terminal output at 200x60), so lines are gathered, not shown one by one —
                         # over a slow or relayed SSH link, per-line repaints showed as visible drawing (2026-11-13)
DISK_FULL_PCT = 90       # the volume's fill level turns red from here
RESCAN_MIN_SECS = 30     # a rescan triggered by the log at most this often (the timer still runs every STATUS_SECS)
MAX_LINES = 5000         # Log widget scrollback
HELD_MAX_LINES = 50000   # scrolled back or paused, nothing is dropped up to this many


def _dotenv_file(f: Path, key: str) -> str | None:
    """One key from a .env file (KEY=value, quotes and comments allowed)."""
    if not f.is_file():
        return None
    for raw in f.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:]
        k, _, v = line.partition("=")
        if k.strip() != key:
            continue
        v = v.strip()
        if v[:1] in "\"'" and v[-1:] == v[:1]:
            v = v[1:-1]
        else:
            v = re.sub(r"\s+#.*$", "", v)   # an inline comment, as the server drops it (src/env-load.ts)
        return v or None
    return None


def _evid_enabled() -> bool:
    """The server offers EVIDs (FH_EVID_ENABLED)."""
    return bool(re.match(r"^(true|1|yes|on)$", (_dotenv("FH_EVID_ENABLED") or "").strip(), re.I))


def _default_library() -> Path:
    """Without FH_EVIDENCE_DIR: /evidence when it exists (the Docker volume), else ./evidence — as src/layout.ts."""
    return Path("/evidence") if Path("/evidence").is_dir() else CWD / "evidence"


def _env_file() -> Path:
    """The .env the server would load from this working directory — as src/env.ts:
    FH_ENV, else ./.env, else <library>/.env with the library from the environment."""
    named = os.environ.get("FH_ENV", "").strip()
    if named:
        return Path(named).expanduser()
    if (CWD / ".env").is_file():
        return CWD / ".env"
    lib = os.environ.get("FH_EVIDENCE_DIR", "").strip()
    return (Path(lib).expanduser() if lib else _default_library()) / ".env"


ENV_FILE = _env_file()


def _dotenv(key: str) -> str | None:
    """A setting: the environment, then ENV_FILE."""
    return os.environ.get(key) or _dotenv_file(ENV_FILE, key)


FH_EVIDENCE_DIR = Path(_dotenv("FH_EVIDENCE_DIR") or _default_library()).expanduser().resolve()
# <library>/logs/evidence.log since 2026-11-13; before, <library>/evidence.log —
# read from there while a server of an older version still writes it (_poll moves
# over once the new file appears).
LOG_FILE_NEW = FH_EVIDENCE_DIR / "logs" / "evidence.log"
LOG_FILE_OLD = FH_EVIDENCE_DIR / "evidence.log"
LOG_FILE = LOG_FILE_NEW if LOG_FILE_NEW.is_file() or not LOG_FILE_OLD.is_file() else LOG_FILE_OLD
STATUS_SECS = max(5, int(_dotenv("FH_TUI_STATUS_SECS") or 60))
STATUS_PORT = int(_dotenv("FH_TUI_PORT") or 0)       # /status endpoint on 0.0.0.0; 0 = none
PULL = (_dotenv("FH_TUI_PULL") or "").lower() in ("1", "true", "yes", "on")   # git pull at the start of each rescan
# The client column: who made the call (FH_CLIENT_NAME of the server's project, else its host
# name). Shown with FH_CLIENT_SHOW=true only — no looking into the log: what it holds at start
# is chance (a cleared log has no client at all).
SHOW_CLIENT = (_dotenv("FH_CLIENT_SHOW") or "").strip().lower() in ("1", "true", "yes", "on")


# The client column is as wide as the longest client name: of the log at start, then of any longer one that comes.
def _client_width(path: Path, tail_bytes: int = 2_000_000) -> int:
    try:
        with path.open("rb") as f:
            f.seek(max(0, path.stat().st_size - tail_bytes))
            text = f.read().decode("utf-8", "replace")
    except OSError:
        return 0
    return max((len(m.group(1)) for m in re.finditer(r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d (\S+) ", text, re.M)), default=0)


CLIENT_WIDTH = _client_width(LOG_FILE) if SHOW_CLIENT else 0
PULL_BUSY = "another TUI is pulling this checkout — skipped"
BIND_RETRY_SECS = 300    # a port that could not be bound is tried again this often
LOG_TAIL_BYTES = 4 << 20  # how much of evidence.log the last-hour counts read
ALERT_HOURS = max(1, float(_dotenv("FH_TUI_ALERT_HOURS") or 24))   # a "!!" alert not seen again, nor cleared, for this long leaves /status
try:
    _pkg = json.loads((REPO_ROOT / "package.json").read_text(encoding="utf-8"))
    PACKAGE_VERSION = _pkg.get("version")
    PLAYWRIGHT_VERSION = (_pkg.get("dependencies") or {}).get("playwright-core")   # exact pin: the ws:// browser servers must run it (#19)
except Exception:
    PACKAGE_VERSION = None
    PLAYWRIGHT_VERSION = None
ERASE_SECS = 3.0         # e twice within this many seconds erases evidence.log

# Colours: one per field, kept apart from each other and from the outcomes.
C_TIME = "#98e024"       # green
# One colour per client, in order of first appearance (several servers may log
# into one library): blue first, then hues clear of the outcome colours.
C_CLIENTS = ("#5fa8ff", "#ff8700", "#00d7af", "#d75fff", "#afd700", "#ff875f", "#87d7ff", "#d7af5f")
C_TOOL = "#56d4dd"       # cyan
C_ID = ("#c397d8", "#ff5fff")   # violet / magenta, alternating per run of one ID
C_TIER = "#fea62b"       # amber: an action refused with an error
C_SOURCE = "#5f87d7"     # steel blue: a source name — pubmed, pmc, unpaywall, crossref, a browser stage
C_OK = "#98e024"         # green
C_FAIL = "#ff5f5f"       # red
C_WARN = "#ffd75f"       # yellow: abstract-only outcomes
C_MUTE = "#6c6c6c"       # dim grey: skipped / exists / non-events
C_URL = "#5fa8ff"
C_NUM = C_URL            # blue: the numbers of an evidence map step
C_REMOTE = "default"     # the terminal's own text colour, the light grey of the counts rows (articles, trials, drug labels): an answer from outside just now ("remote"), beside the steel-blue "cached"

DATE = re.compile(r"^\d{4}-\d\d-\d\d (?=\d\d:\d\d:\d\d )")
LINE = re.compile(r"^(?P<ts>(?:\d{4}-\d\d-\d\d )?\d\d:\d\d:\d\d) (?P<client>\S+) +(?P<tool>\S+) +(?P<id>\S+) +(?P<msg>.*)$")
# A line as shown with the client column hidden (FH_CLIENT_SHOW off).
LINE_NO_CLIENT = re.compile(r"^(?P<ts>(?:\d{4}-\d\d-\d\d )?\d\d:\d\d:\d\d) (?P<client>)(?P<tool>\S+) +(?P<id>\S+) +(?P<msg>.*)$")
# Columns padded for display: time client tool id word … — tool to 7 ("version"),
# the ID to 13 ("pmid:" + 8 digits, so 7-digit IDs align), the first word of the message (tier name, done, exists) to 9 ("unpaywall").
COLS = re.compile(r"^(\S+ \S+ )(\S+) (\S+) +(\S+)(?: (?=\S)|$)")   # " +": the verify line right-aligns its time after the ID
TOOL_WIDTH, ID_WIDTH, WORD_WIDTH = 7, 13, 19   # word 19: "done", "exists" line up with a verify line's "not_supported 00.7s" so full_text / abstract share a column
# "tier <name> …" lines are shown without the word "tier" (see LibLog): the
# amber name carries it. So a tier line is <name> followed by a tier outcome.
TIER = re.compile(r"^(?P<name>[a-z][a-z0-9_-]*) +(?P<rest>(?:ok\b|failed\b|skipped\b|located\b|fetched\b|try\b|aborted\b|abandoned\b|redirect\b|pdf link\b|http upgraded\b|https?://|(?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,}/|\d+ text-mining).*)$")   # a URL with or without its scheme
TIER_WORD = re.compile(r"^(\S+ \S+ \S+ \S+ +(?:(?:\d+\.\ds|cached) +)?)(?:tier |verdict=)(?=\S)")   # "cached" in the time's place (1.0.3)
# A URL in a log line: with its scheme, or — as the server writes them since
# 2026-11-13 — without "https://": a host name with a dot, then a path.
URL = re.compile(r"https?://\S+|(?<![\w@/.:-])(?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,}/\S*")


def href(u: str) -> str:
    """A URL as a link: https:// put back when the log left it out."""
    return u if u.startswith(("http://", "https://")) else "https://" + u
URL_MAX = 40   # on screen a longer URL keeps its first 39 characters and "…": "https://figshare.com/articles/journal_c…"


def short_url(u: str) -> str:
    """A long URL shortened for the screen, still starting as it did (so it is
    still found as a URL) and without spaces; the file keeps it whole."""
    if len(u) <= URL_MAX:
        return u
    return u[:URL_MAX - 1] + "…"
HTTP = re.compile(r"HTTP [45]\d\d(?: [A-Z_]+\b)?")
LEVEL = re.compile(r"(?<![-\w])(full_text|abstract|title|missing)\b")   # "level=" is dropped on screen; the word is coloured
RETRIEVED = re.compile(r"retrieved_by=\S+")
# Both line formats: the current one, time first, and the earlier one that
# starts with the verdict (lines written before 2026-11-05 stay in the log).
VERDICT = re.compile(r"^(?:(?P<secs>\d+\.\ds|cached) +)?(?:verdict=)?(?P<verdict>supported|not_supported|pass|fail|na|backed|not_backed|unverifiable|error)\b(?: +(?P<secs2>\d+\.\ds))?")
VERDICT_COLOUR = {"supported": C_OK, "not_supported": C_FAIL, "pass": C_OK, "fail": C_FAIL, "na": C_WARN, "backed": C_OK, "not_backed": C_FAIL, "unverifiable": C_WARN}   # old words: pass/fail before 2026-11-19, backed/not_backed before 2026-11-05


# First words of a successful message (the colour convention): done, fetched, searched … — green.
OK_WORDS = {"library", "added", "done", "exists", "fetched", "refreshed", "searched", "cached", "articles", "record", "results", "section", "query", "outline", "ok"}


STAGE_STEP = re.compile(r"(?:^| )(ok|failed) +(fetch-proxy \S+|fetch|(?:playwright|chrome|browser) \S+|brightdata|firecrawl|zenrows|zyte)\b")


# The model called the MCP wrongly: a malformed ID, a URL as ID, a claim the
# input checks refuse. "Errors only" shows these; any other failed call is a fail.
MISUSE = re.compile(r"invalid id|type not supported|claim (?:empty|too short|is a fragment|names a source)|compound claim")


def misuse(line: str) -> bool:
    """An error, for "Errors only": a failed call the model got wrong (MISUSE)."""
    return failed_call(line) and bool(MISUSE.search(line))


def hard_fail(line: str) -> bool:
    """A fail, for "Fails": a correct call that failed in the end — a 404, a
    403, a timeout, a service down, a record not in the library — or a claim
    the paper does not back (verify's verdict fail, red like the others)."""
    return (failed_call(line) and not MISUSE.search(line)) or verdict_fail(line)


def verdict_fail(line: str) -> bool:
    """A verification that ran and found the claim not backed: "verdict=fail …"
    ("not_backed" before 2026-11-05). Not unverifiable (amber: only the abstract was read)."""
    m = LINE.match(line)
    if not m or m.group("tool") != "verify":
        return False
    v = VERDICT.match(m.group("msg"))
    return bool(v) and v.group("verdict") in ("not_supported", "fail", "not_backed")


def failed_call(line: str) -> bool:
    """A call that failed in the end ("failed …", "error …"). Not an alert
    ("!!": the deployment itself, "!! Alerts only" shows those), not a failed
    step (one source in the cascade, one stage of a fetch: amber), and not a
    "cached failure" (a stored failure served again, already shown)."""
    m = LINE.match(line)
    if not m:
        return False
    msg, tool = m.group("msg"), m.group("tool")
    if msg.startswith("!! ") or msg.startswith("cached"):
        return False
    if TIER.match(msg) or (tool == "fetch" and STAGE_STEP.search(msg)):
        return False
    # A verification that could not run: "00.0s error claim too short …" ("verdict=error" before 0.2.30) — a refused claim, about the content.
    if tool == "verify" and re.match(r"\d+\.\ds +(?:verdict=)?error\b", msg):
        return True
    return msg.startswith("error") or msg.startswith("failed")


def alert(line: str) -> bool:
    """An alert ("!!"): a service refused the deployment itself (a rejected
    token, a Playwright version mismatch, the verify model failing) or a note
    of the TUI's own. The Alerts only filter shows these."""
    m = LINE.match(line)
    return m.group("msg").startswith("!! ") if m else line.startswith("!!")


# The first words of an evidence map step: what it did (query performance, failed query, …).
EVMAP_STEP = re.compile(r"^([a-z]+)(?: +(failed))?:?(?: +(\d+\.\ds|cached)\b)?")   # spaces: on screen the word is padded to its column   # one step word (a column), "failed" after it, then its time (or "cached")


class LogHighlighter(Highlighter):
    """Field colours for evidence.log lines; anything else is left alone."""

    def __init__(self) -> None:
        super().__init__()
        # ID -> 0/1, set by LibLog as lines come in: consecutive lines of one ID
        # share a colour, the next ID gets the other one, so one add reads as a block.
        self.parity: dict[str, int] = {}
        self.client_colour: dict[str, str] = {}   # client -> colour, assigned by LibLog
        self.full_url: dict[str, str] = {}      # shortened URL on screen -> the whole one, for the link and the click (LibLog)

    def highlight(self, text) -> None:
        plain = text.plain
        m = (LINE if SHOW_CLIENT else LINE_NO_CLIENT).match(plain)
        if not m:
            if plain.startswith("!!"):
                text.stylize(C_FAIL)
            elif plain.startswith("==== mark "):
                text.stylize(Style(color=C_URL, bold=True))
            return
        text.stylize(C_TIME, m.start("ts"), m.end("ts"))
        text.stylize(self.client_colour.get(m.group("client"), C_CLIENTS[0]), m.start("client"), m.end("client"))
        text.stylize(Style(color=C_TOOL, bold=True), m.start("tool"), m.end("tool"))
        if m.group("id") != "-":
            text.stylize(C_ID[self.parity.get(m.group("id"), 0)], m.start("id"), m.end("id"))
        base = m.start("msg")
        msg = m.group("msg")
        final_fail = False   # red is for outcomes: a call that failed in the end; a failed step (a source, a stage) is amber
        if msg.startswith("!! "):               # an alert: a service refused the deployment itself
            text.stylize(C_FAIL, base, base + len(msg))
            return
        if msg.startswith("backoff "):          # a rate limit: a screening key or PubMed slowed down; the word amber, the rest grey
            text.stylize(C_TIER, base, base + 7); text.stylize(C_MUTE, base + 8, base + len(msg))
            return
        if m.group("tool") == "evmap":            # evidence map: a screening answer's relevance in colour
            rv = re.match(r"screened(?:\s+(\d+\.\ds))?\s+(direct|indirect|background|off-topic)\b", msg)   # one abstract's answer: its time, its relevance
            if rv:
                if rv.group(1):
                    text.stylize(C_MUTE, base + rv.start(1), base + rv.end(1))
                text.stylize({"direct": C_OK, "indirect": C_TIER, "background": C_MUTE, "off-topic": C_FAIL}[rv.group(2)], base + rv.start(2), base + rv.end(2))
            elif (sf := re.match(r"(screen failed|refused) (\d+\.\ds)", msg)):   # an abstract not screened
                text.stylize(C_TIER, base, base + sf.end(1)); text.stylize(C_MUTE, base + sf.start(2), base + sf.end(2))
            elif m.group("id").startswith("evid:"):   # a step of the map: its word green (done) or amber/red (failed), its numbers blue
                head = msg.split(" · ", 1)[0] if msg.startswith("query ") else msg   # a query line: not the query's own numbers
                st = EVMAP_STEP.match(msg)
                start = st.end() if st else 0
                if st:
                    word = st.group(1)
                    colour = C_FAIL if word == "error" else C_TIER if st.group(2) else None if word in ("searching", "screening", "fetching") else C_OK
                    if colour:
                        text.stylize(colour, base, base + (st.end(2) if st.group(2) else st.end(1)))
                    if st.group(3):   # its time grey, "cached" green — as on a verify line
                        text.stylize(C_OK if st.group(3) == "cached" else C_MUTE, base + st.start(3), base + st.end(3))
                for c in re.finditer(r"\bcached\b", head[start:]):   # "17 cached", "6239 cached": the cache hits green, as everywhere
                    text.stylize(C_OK, base + start + c.start(), base + start + c.end())
                for n in re.finditer(r"(?<![\w-])\d[\d/.]*(?![\w-])", head[start:]):   # whole numbers, not the 5 in claude-opus-5-5
                    text.stylize(C_NUM, base + start + n.start(), base + start + n.end())
                return   # a step line is done: the fetch and tier rules below are for other tools
        if m.group("tool") == "fetch":         # fetch: grey by default; the outcome words below take their colours over it
            text.stylize(C_MUTE, base, base + len(msg))
        if m.group("tool") == "search" and m.group("id") == "web":   # web search: a provider's try/ok/failed as a fetch stage's; the query in blue
            q = msg.find(" | ")
            if (st := re.match(r"(try|ok|failed) +(exa|serper|brave)\b", msg)):
                text.stylize(C_MUTE, base, base + len(msg))
                if st.group(1) != "try":
                    text.stylize(C_OK if st.group(1) == "ok" else C_TIER, base, base + st.end(2))
                if q >= 0:
                    text.stylize(C_URL, base + q + 3, base + len(msg))
                return
            if q >= 0:
                text.stylize(C_URL, base + q + 3, base + len(msg))
        t = TIER.match(msg)
        if t:
            text.stylize(C_SOURCE, base + t.start("name"), base + t.end("name"))
            rest = t.group("rest")
            off = base + t.start("rest")
            if rest.startswith("ok") or rest.endswith(" ok") or re.search(r" ok (fetch-proxy [\w.@-]+|fetch|(?:playwright|chrome|browser) [\w.@-]+|brightdata|firecrawl|zenrows|zyte)$", rest):
                text.stylize(C_OK, off, base + len(msg))
            elif rest.startswith("failed") or " failed" in rest:   # one source or stage failed: a step, amber — the add's outcome is its "done" line
                i = rest.find("failed")
                text.stylize(C_TIER, off + i, base + len(msg))
            elif rest.startswith("skipped") or re.search(r" skipped ((?:fetch-proxy|playwright|chrome|browser) \S+|brightdata|firecrawl|zenrows|zyte):", rest):   # a stage skipped for a host's wall: a non-event, grey
                text.stylize(C_MUTE, off, base + len(msg))
            elif rest.startswith("located") or "text-mining links" in rest:
                text.stylize(C_MUTE, off, base + len(msg))
            elif rest.startswith("fetched"):          # pubmed fetched level=abstract [retracted] [no-abstract] entry=…
                text.stylize(C_MUTE, off, base + len(msg))   # the word green, the level coloured, the rest (doi, pmcid, entry) grey
                text.stylize(C_OK, off, off + len("fetched"))
                lv = LEVEL.search(rest)
                if lv:
                    text.stylize(C_WARN if lv.group(1) == "abstract" else C_FAIL if lv.group(1) == "title" else C_OK, off + lv.start(), off + lv.end())
                for flag in ("retracted", "no-abstract"):
                    i = rest.find(" " + flag + " ")
                    if i >= 0:
                        text.stylize(C_FAIL, off + i + 1, off + i + 1 + len(flag))
                e = rest.find("entry=")
                if e >= 0:
                    text.stylize(C_MUTE, off + e, base + len(msg))
        elif msg.startswith("done"):
            dt = re.match(r"done +(\d+\.\ds)", msg)
            if dt:
                text.stylize(C_MUTE, base + dt.start(1), base + dt.end(1))
            lv = LEVEL.search(msg)
            if lv:
                text.stylize(C_OK if lv.group(1) == "full_text" else C_FAIL if lv.group(1) == "title" else C_WARN, base + lv.start(), base + lv.end())
            rb = RETRIEVED.search(msg)
            if rb:
                text.stylize(C_SOURCE, base + rb.start(), base + rb.end())
        elif VERDICT.match(msg):                       # verify: 2.1s pass basis=… score=… | claim ("verdict=" dropped, like "tier")
            v = VERDICT.match(msg)
            if (pv := re.search(r" (perplexity|google)(?= )", msg.split(" | ")[0] + " ")):   # the provider, grey
                text.stylize(C_MUTE, base + pv.start() + 1, base + pv.end())
            for nt in re.finditer(r"\b(?:glyphs|windows)=\d+", msg.split(" | ")[0]):   # side notes (unresolved glyphs, model requests), grey like the rest of the line
                text.stylize(C_MUTE, base + nt.start(), base + nt.end())
            if v:
                for g in ("secs", "secs2"):
                    if v.group(g):
                        text.stylize(C_MUTE, base + v.start(g), base + v.end(g))
                text.stylize(VERDICT_COLOUR.get(v.group("verdict"), C_FAIL), base + v.start("verdict"), base + v.end("verdict"))
            b = re.search(r"\b(full_text|abstract) +(\d\.\d+)", msg)   # basis, then the score in blue
            if b:
                text.stylize(C_OK if b.group(1) == "full_text" else C_WARN, base + b.start(1), base + b.end(1))
                text.stylize(C_URL, base + b.start(2), base + b.end(2))
            c = msg.find(" | ")
            if c >= 0:
                text.stylize(C_MUTE, base + c, base + len(msg))
        elif msg.startswith("exists") or msg.startswith("missing") or msg.startswith("untried"):
            text.stylize(C_MUTE, base, base + len(msg))
            if msg.startswith("exists"):          # the entry is there: the word in green, the rest grey
                text.stylize(C_OK, base, base + len("exists"))
            elif " adding" in msg:               # read/verify "missing adding first", "missing adding abstract only", "untried adding first" (full text never tried): a step, amber
                text.stylize(C_TIER, base, base + len(msg.split(" ", 1)[0]))
            else:                                 # missing (status): the answer, red
                text.stylize(C_FAIL, base, base + len("missing"))
            lv = LEVEL.search(msg)
            if lv and msg.startswith("exists"):
                text.stylize(C_OK if lv.group(1) == "full_text" else C_FAIL if lv.group(1) == "title" else C_WARN, base + lv.start(), base + lv.end())
        elif m.group("tool") in ("search", "pubmed") and re.match(r"(searched|ok|cached|articles)\b", msg):   # search / batch: the keyword green, not bold, the rest grey — time included
            text.stylize(C_MUTE, base, base + len(msg))
            w = re.match(r"\S+", msg).group(0)
            text.stylize(C_OK, base, base + len(w))
            if m.group("id") == "web" and (q := msg.find(" | ")) >= 0:   # web search: the query in blue
                text.stylize(C_URL, base + q + 3, base + len(msg))
        elif msg.startswith("cached failure"):      # fetch: a stored failure, served again — an outcome, red
            text.stylize(C_FAIL, base, base + len(msg))
            final_fail = True
        elif msg.startswith("cached"):              # fetch: the page came from disk — the cache hit in green, the rest grey
            text.stylize(C_MUTE, base, base + len(msg))
            text.stylize(C_OK, base, base + len("cached"))
        elif m.group("tool") == "fetch" and (o := STAGE_STEP.search(msg)):   # one stage's outcome: a step — failed amber, the fetch's outcome is its last line
            text.stylize(C_OK if o.group(1) == "ok" else C_TIER, base + o.start(1), base + o.end(2))
        elif msg.startswith("error") or msg.startswith("failed"):   # the call's outcome: red
            text.stylize(C_FAIL, base, base + len(msg))
            final_fail = True
        elif m.group("tool") == "fetch" and msg.startswith("shell"):   # fetch: no stage rendered a script shell — served as is, a degraded answer: amber, the rest grey
            text.stylize(C_MUTE, base, base + len(msg))
            text.stylize(C_TIER, base, base + len("shell"))
        elif m.group("tool") == "fetch" and msg.startswith("skipped"):   # fetch: a stage skipped for the host's wall — grey
            text.stylize(C_MUTE, base, base + len(msg))
        elif m.group("tool") == "fetch" and msg.startswith("fetched"):   # fetch: the page was downloaded this time — the word green, the rest grey, as cached
            text.stylize(C_MUTE, base, base + len(msg))
            text.stylize(C_OK, base, base + len("fetched"))
        elif msg.startswith("fetched"):
            lv = LEVEL.search(msg)
            if lv:
                text.stylize(C_WARN if lv.group(1) == "abstract" else C_FAIL if lv.group(1) == "title" else C_OK, base + lv.start(), base + lv.end())
        # One convention for the message's first word: green when the call returned
        # something and the line reports no failure; red / yellow stay with the
        # branches above (errors, failures, abstract-only levels, verdicts).
        first = re.match(r"\S+", msg)
        said = re.sub(r'"[^"]*"|\(missing: [^)]*\)', '""', msg.split(" | ")[0])   # quoted terms, a query's unused terms "(missing: …)" and the claim after " | " are the caller's words, not an outcome
        if first and not re.search(r"\b(error|failed|failure|not found|missing)\b", said) and (
                first.group(0) in OK_WORDS):
            if m.group("tool") in ("read", "trials"):   # read / trial lines: like fetch and search — the rest grey
                text.stylize(C_MUTE, base + first.end(), base + len(msg))
            text.stylize(C_OK, base, base + first.end())
        elif first and first.group(0) in OK_WORDS and re.search(r"\b(error|not found)\b", said):
            # "record error: not a trial ID", 'section "Corrected" not found': the call was refused, not broken —
            # the word amber; on read / trial lines the rest grey
            if m.group("tool") in ("read", "trials"):
                text.stylize(C_MUTE, base + first.end(), base + len(msg))
            text.stylize(C_TIER, base, base + first.end())
        # verify, search, a fetch's outcome: where the answer came from — "cached" (steel blue) or "remote"
        # (light grey, the terminal's text colour) after the result and its time; green stays for results
        if m.group("tool") in ("verify", "search", "fetch") and (c := re.match(r"\S+ +(?:\d+\.\ds +)?(cached|remote)\b", msg)):
            text.stylize(C_SOURCE if c.group(1) == "cached" else C_REMOTE, base + c.start(1), base + c.end(1))
        for u in URL.finditer(msg):
            # link= makes it an OSC 8 hyperlink: clickable in terminals that support it
            text.stylize(Style(color=C_URL, bold=False, link=href(self.full_url.get(u.group(0), u.group(0)))), base + u.start(), base + u.end())
        skipped = re.search(r"(?:^| )skipped\b", msg)   # a stage skipped for a wall: the reason it repeats stays grey
        for h in ([] if skipped else HTTP.finditer(msg)):   # red only on an outcome line; in a step amber like the step
            text.stylize(C_FAIL if final_fail else C_TIER, base + h.start(), base + h.end())


class LibLog(Log):
    """The log pane: field colours; the date, the word "tier" and "verdict="
    dropped from each line (display only — the file keeps its bytes)."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._cap = self.max_lines   # the normal scrollback; raised while held (write_lines)
        self.highlighter = LogHighlighter()
        self._last_id = None
        self._parity = 0

    def _display(self, line: str) -> str:
        if not DATE.match(line):              # a mark, pull output, a note: not a log record, shown as written
            return line
        line = DATE.sub("", line)
        # A cached verdict carries no time (1.0.2): a placeholder in its place, shown blank, so the
        # verdict, basis and score keep the columns of a timed verify line.
        line = re.sub(r"^(\S+ \S+ verify +\S+ +)(?=verdict=)", r"\1~ ", line)
        line = TIER_WORD.sub(r"\1", line)
        m = COLS.match(line)
        if m:
            ts, client = m.group(1).split()[:2]
            cc = self.highlighter.client_colour
            if client not in cc:
                cc[client] = C_CLIENTS[len(cc) % len(C_CLIENTS)]
            global CLIENT_WIDTH
            CLIENT_WIDTH = max(CLIENT_WIDTH, len(client))
            tool, ident, word = m.group(2), m.group(3), m.group(4)
            # A set ID is 36 characters: shown as its first 3 with an ellipsis, so
            # label lines fit the ID column ("dailymed:bcd…" is 13, the column's width).
            full_ident = ident
            if (ident.startswith("dailymed:") or ident.startswith("doi:")) and len(ident) > 13:
                ident = ident[:12] + "…"
            elif len(ident) > ID_WIDTH:          # anything else too wide (a url: ID): cut to the column, scheme and www. dropped
                ident = re.sub(r"^(url:)?(?:https?://)?(?:www\.)?", r"\1", ident)
                ident = ident if len(ident) <= ID_WIDTH else ident[:ID_WIDTH - 1] + "…"
            if full_ident != self._last_id:
                self._parity ^= 1
                self._last_id = full_ident
            self.highlighter.parity[ident] = self._parity
            rest = line[m.end():]
            # A verify line's first word is its time: right-aligned to "13.7s", one space
            # after; "basis=" and "score=" are dropped on screen — the colours carry them.
            # "level=" goes the same way on every line: full_text green, abstract yellow.
            rest = rest.replace("level=", "")
            if word == "failed:":                      # a fetch's failure from the cache: "failed: HTTP 404 … cached" (1.0.3), no time before the colon
                word = "failed"
            word = word.replace("level=", "")          # "status … level=missing": the word is the whole message
            if word in ("articles", "record") and not re.match(r"\d+\.\ds", rest):
                # PubMed rows all from disk, a stored trial record: no time (1.0.2); the column kept blank
                col = f"{word:<13} {'':>5}"
            elif word in ("~", "cached") or re.fullmatch(r"\d+\.\ds", word):
                # On screen the verdict comes first, then the time: "pass  02.8s full_text 0.999"
                # (the file keeps the time first). 13 + 1 + 5 + 1 = 20, the same column for the basis.
                rest = rest.replace("basis=", "").replace("score=", "", 1).replace("provider=", "", 1)
                vm = re.match(r"(?:verdict=)?(supported|not_supported|pass|fail|na|error|backed|not_backed|unverifiable) *", rest)
                head, sep, tail = rest.partition(" | ")
                if word not in ("~", "cached") and re.search(r" cached(?= |$)", head):   # a cached verdict before 1.0.3: "00.0s … cached [glyphs=3] | claim"
                    word, rest = "cached", re.sub(r" cached(?= |$)", "", head, count=1) + sep + tail
                    vm = re.match(r"(?:verdict=)?(supported|not_supported|pass|fail|na|error|backed|not_backed|unverifiable) *", rest)
                if vm:
                    col = f"{vm.group(1):<13} {'' if word in ('~', 'cached') else word:>5}"
                    rest = ("cached " if word == "cached" else "remote ") + rest[vm.end():]   # where the verdict came from: the cache (time blank) or the model just now
                else:
                    col = f"{word:>5}"
            elif (tm := re.match(r"(\d+\.\ds|cached):?(?= |$)", rest)):   # "failed 64.6s: …" (fetch) carries a colon; a cached search: "ok cached rows=…"
                # "done 08.3s level=…", "ok 00.6s rows=…" (a search; "searched" before 1.0.3), "fetched 00.1s html …", "articles 00.6s …":
                # the duration in one column beside the word, the rest keeps its place
                cached = tm.group(1) == "cached"   # from disk: the time column blank, "cached" opens the details
                col = f"{word:<13} {'' if cached else tm.group(1):>5}"
                # A line that can be cached (a search, a fetch's outcome) says where it came from: cached, or remote just now
                rest = ("cached " if cached else "remote " if tool in ("search", "fetch") and word != "failed" else "") + rest[tm.end():].lstrip()   # a failure says its reason, not where an answer came from
            elif tool in ("startup", "version", "info", "get_version"):
                col = f"{'':<{WORD_WIDTH}} {word}"   # a one-line message, not an action: no word of its own, the text in the details column
            else:
                col = f"{word:<{WORD_WIDTH}}"
            line = f"{f'{ts} {client:<{CLIENT_WIDTH}} ' if SHOW_CLIENT else ts + ' '}{tool:<{TOOL_WIDTH}} {ident:<{ID_WIDTH}} " + (f"{col} {rest}" if rest else col if tool in ("startup", "version", "info", "get_version") else word)   # a one-word message (a switch name) in the details column too
        return line   # URLs whole (2026-11-13): they end the line, the window cuts them off

    def _short(self, m: re.Match) -> str:
        u = m.group(0)
        s = short_url(u)
        if s != u:
            full = self.highlighter.full_url
            if len(full) > HELD_MAX_LINES:   # bounded: the oldest half goes
                for k in list(full)[: len(full) // 2]:
                    del full[k]
            full[s] = u
        return s

    def write_lines(self, lines, *args, **kwargs):
        shown = [self._display(ln) for ln in lines]
        # Scrolled back, the view must hold still. Past max_lines Textual drops
        # the oldest lines but keeps scroll_y, so every new line shifted the
        # text under a fixed position: the view crept on as if it followed.
        # Move scroll_y up by what was dropped, so the same lines stay in view.
        # Near the top of the scrollback that is not enough: the line in view is
        # the one dropped, the view cannot move further up and slides forward.
        # So while held, nothing is dropped (up to HELD_MAX_LINES); following
        # again, the next write trims back to the normal cap.
        held = not self.auto_scroll or self._anchor_released
        y = self.scroll_y
        new = sum(len(ln.splitlines()) for ln in shown)
        if self._cap:
            self.max_lines = min(HELD_MAX_LINES, max(self._cap, len(self._lines) + new)) if held else self._cap
        dropped = max(0, len(self._lines) + new - self.max_lines) if self.max_lines else 0
        super().write_lines(shown, *args, **kwargs)
        if held and dropped:
            self.scroll_to(y=max(0, y - dropped), animate=False, immediate=True)
        # Textual's Log, once max_lines is reached, prunes the oldest lines but
        # repaints neither the visible rows (their content shifted) nor via
        # scroll_end (already at the end, the virtual height unchanged): the pane
        # froze until a mouse move or resize. A full repaint of the visible rows.
        self.refresh()
        return self

    def _row_col(self, event: events.Click) -> tuple[int, int] | None:
        offset = event.get_content_offset(self)
        if offset is None:
            return None
        row = offset.y + int(self.scroll_offset.y)
        col = offset.x + int(self.scroll_offset.x)
        return (row, col) if 0 <= row < len(self.lines) else None

    async def _on_click(self, event: events.Click) -> None:
        """One handler for both (Textual dispatches `_on_click` OR `on_click`
        per class, not both). Single click on a URL opens it (xdg-open / the OS
        browser) — done here, not left to OSC 8: with mouse reporting on, most
        terminals do not act on hyperlinks themselves; a drag (selection) is not
        a click. Double- or triple-click selects the one line under the pointer
        (copied on mouse-up like a drag) instead of Textual's whole widget."""
        if event.button != 1:
            await super()._on_click(event)
            return
        rc = self._row_col(event)
        if event.chain in (2, 3):
            if rc is not None:
                row = rc[0]
                self.screen.selections = {self: Selection.from_offsets(Offset(0, row), Offset(len(self.lines[row]), row))}
            event.prevent_default()   # Widget._on_click (select-all) would still run otherwise: dispatch walks the whole MRO
            event.stop()
            return
        if event.chain == 1 and rc is not None:
            row, col = rc
            for u in URL.finditer(self.lines[row]):
                if u.start() <= col < u.end():
                    self.app.open_url(href(self.highlighter.full_url.get(u.group(0), u.group(0)).rstrip(".,;)")))
                    event.stop()
                    return
        await super()._on_click(event)

    def write_line(self, line, *args, **kwargs):
        return super().write_line(self._display(line), *args, **kwargs)


BUILTIN_TIERS = ["pmc", "europepmc", "tdm", "unpaywall", "openalex", "core"]


def active_tiers() -> list[str]:
    """The source sequence as the server resolves it (src/config.ts): FH_SOURCES
    verbatim, else the built-in order plus proxy when its URL is set."""
    listed = _dotenv("FH_SOURCES")
    if listed:
        return [t.strip() for t in listed.split(",") if t.strip()]
    return BUILTIN_TIERS + (["proxy"] if _dotenv("FH_PROXY_URL") else [])


# The decision-model providers (src/verify/perplexity.ts, google.ts, openai.ts, liquid.ts).
# In the server's order: perplexity last, it takes any URL the others do not claim.
VERIFY_PROVIDERS = {
    "google": {"url": "https://generativelanguage.googleapis.com", "host": "generativelanguage.googleapis.com", "key": ("AIza", "AQ."), "model": "gemini-decision-1", "model_prefix": "gemini-"},
    "openai": {"url": "https://api.openai.com", "host": "api.openai.com", "key": ("sk-",), "model": "gpt-6-luna", "model_prefix": "gpt-"},
    "liquid": {"url": "https://api.liquid.ai", "host": "api.liquid.ai", "key": ("liquid_",), "model": "d1-ultra", "model_prefix": "d1"},
    "perplexity": {"url": "https://api.perplexity.ai", "host": "api.perplexity.ai", "key": ("pplx-",), "model": "pplx-decider-flash-v1.2", "model_prefix": "pplx-"},
}


UNLOCKERS = (("firecrawl", "FH_FIRECRAWL_API_KEY"), ("zenrows", "FH_ZENROWS_API_KEY"), ("zyte", "FH_ZYTE_API_KEY"), ("brightdata", "FH_BRIGHTDATA_API_KEY"))   # src/unlock.ts order


def unlocker_order() -> list[str]:
    """The unlockers that take part, as the server resolves them (src/unlock.ts):
    every one with a key."""
    return [n for n, k in UNLOCKERS if _dotenv(k)]


SEARCHERS = (("exa", "FH_WEB_SEARCH_EXA_API_KEY"), ("serper", "FH_WEB_SEARCH_SERPER_API_KEY"), ("brave", "FH_WEB_SEARCH_BRAVE_API_KEY"))   # src/websearch.ts order


def searcher_order() -> list[str]:
    """The web search providers that take part (src/websearch.ts): every one with a key."""
    return [n for n, k in SEARCHERS if _dotenv(k)]


SEARCH_RESULT = re.compile(r"^(?:ok (\w+) ([\d.]+)s |failed (\w+): (.*?)(?: \| |$))")
UNLOCK_RESULT = re.compile(r"\b(ok|failed) (firecrawl|zenrows|zyte|brightdata)\b(?:: (.*))?")
UNLOCK_INFO = re.compile(r" unlocker (\w+) (?:ok (\d+) ms|down: (.*?))(?= unlocker | stage |$)")   # fh_info's own check; "ok cached" is a reused one: no news
ACCOUNT = re.compile(r"^unlocker (HTTP 4\d\d|refused)")   # the service refused us, not the page (src/unlock.ts accountProblem)
PROVIDER_FRESH = 3600   # a failure older than this no longer makes the server degraded: nothing was asked of the provider since
TIMEOUTS_IN_A_ROW, TIMEOUT_HOSTS = 5, 3   # an unlocker "not answering": this many timeouts without a success, on this many sites


def _log_tail() -> list[tuple[float, str, str, str]]:
    """The tail of evidence.log as (time, tool, id, message)."""
    try:
        size = LOG_FILE.stat().st_size
        with LOG_FILE.open("rb") as f:
            f.seek(max(0, size - LOG_TAIL_BYTES))
            tail = f.read().decode("utf-8", errors="replace")
    except OSError:
        return []
    out = []
    for line in tail.splitlines():
        m = STAMP.match(line)
        if not m:
            continue
        try:
            out.append((time.mktime(time.strptime(m.group(1), "%Y-%m-%d %H:%M:%S")), m.group(3), m.group(4), m.group(5)))
        except ValueError:
            continue
    return out


def _states(names: list[str], last: dict, now: float) -> list[dict]:
    out = []
    for n in names:
        l = last.get(n)
        if not l:
            out.append({"provider": n, "ok": None, "error": None, "secs": None, "at": None, "age": None, "problem": False})
            continue
        age = max(0, now - l["at"])
        out.append({"provider": n, **l, "age": age, "problem": not l["ok"] and age < PROVIDER_FRESH})
    return out


def check_searchers(now: float | None = None, lines: list | None = None) -> list[dict]:
    """How each web search provider last answered, read from evidence.log — the server logs every
    search per provider ("search web ok exa 3.9s rows=10", "search web failed exa: HTTP 402"). No
    request of our own: a check search is billed like any other (Exa $0.007; four TUIs asking
    every 15 minutes were a quarter of the bill, 2026-11-27). A provider nobody searched with
    in the log's tail has no state: "no search yet". A refused query (HTTP 400: the caller's
    words, e.g. site:gov) says nothing about the provider and is passed over."""
    names = searcher_order()
    if not names:
        return []
    last: dict = {}
    for ts, tool, ident, msg in (_log_tail() if lines is None else lines):
        if tool != "search" or ident != "web":
            continue
        r = SEARCH_RESULT.match(msg)
        if not r or (r.group(4) or "").startswith("HTTP 400"):
            continue
        last[r.group(1) or r.group(3)] = {"ok": bool(r.group(1)), "error": r.group(4), "secs": float(r.group(2)) if r.group(2) else None, "at": ts}
    return _states(names, last, now or time.time())


def check_unlockers(now: float | None = None, lines: list | None = None) -> list[dict]:
    """How each unlocker last did, read from evidence.log — no request of our own (each is billed,
    and four TUIs asked every 15 minutes). The server's lines say what is the unlocker's and what
    the page's (src/unlock.ts):
      up              its last "ok <unlocker>" (a download), or fh_info's own check that answered
      account         "failed <unlocker>: unlocker HTTP 4xx …" / "unlocker refused …" since then:
                      key, credit, plan limit, IP not allowed — ours to fix
      not answering   TIMEOUTS_IN_A_ROW timeouts without a success, on TIMEOUT_HOSTS sites or more
      down            fh_info's check (a tiny page) failed
    Anything else is the page's — a 403, a script shell, robots.txt, a website ban, "aborted:
    another won" — and passed over. No line in the log's tail: no state, "not used yet"."""
    names = unlocker_order()
    if not names:
        return []
    last: dict = {}
    timeouts: dict = {n: [] for n in names}
    for ts, tool, ident, msg in (_log_tail() if lines is None else lines):
        if tool == "info":
            for r in UNLOCK_INFO.finditer(msg):
                last[r.group(1)] = {"ok": r.group(3) is None, "error": r.group(3), "secs": int(r.group(2)) / 1000 if r.group(2) else None, "at": ts}
                timeouts.get(r.group(1), []).clear()
            continue
        if tool == "search":
            continue
        for r in UNLOCK_RESULT.finditer(msg):
            n, why = r.group(2), (r.group(3) or "").strip()
            if r.group(1) == "ok":
                last[n] = {"ok": True, "error": None, "secs": None, "at": ts}
                timeouts.get(n, []).clear()
            elif ACCOUNT.match(why):
                last[n] = {"ok": False, "error": re.sub(r"^unlocker ", "", why.split(" http")[0])[:70], "secs": None, "at": ts}
            elif why.startswith("timeout") and n in timeouts:
                host = re.sub(r"^https?://", "", msg.rsplit(" ", 1)[-1]).split("/")[0]
                timeouts[n].append(host)
                if len(timeouts[n]) >= TIMEOUTS_IN_A_ROW and len(set(timeouts[n])) >= TIMEOUT_HOSTS:
                    last[n] = {"ok": False, "error": f"not answering: {len(timeouts[n])} timeouts in a row", "secs": None, "at": ts}
    return _states(names, last, now or time.time())


def own_stages() -> list[tuple[str, str, int]]:
    """Our own stage hosts, as the server reads them (src/fetchproxy.ts, src/browser.ts):
    (name, host, port) — the fetch proxy, the Playwright servers, the Chromes."""
    out = []
    def hp(v: str, port: int) -> tuple[str, int]:
        v = re.sub(r"^[a-z]+://", "", v.strip()).split("/")[0]
        h, _, p = v.rpartition(":") if v.count(":") == 1 else (v, "", "")
        return (h or v), int(p) if p.isdigit() else port
    if (v := _dotenv("FH_FETCH_PROXY")):
        h, p = hp(v, 8888); out.append((f"fetch-proxy {h}", h, p))
    for kind, var, port in (("playwright", "FH_PLAYWRIGHT_", 8932), ("chrome", "FH_CHROME_", 9222)):
        for i in range(1, 10):
            if (v := _dotenv(f"{var}{i}")):
                h, p = hp(v, port); out.append((f"{kind} {h}", h, p))
    return out


def _check_stage(stage: tuple[str, str, int]) -> dict:
    import socket
    name, host, port = stage
    t0 = time.time()
    try:
        with socket.create_connection((host, port), timeout=3):
            return {"name": name, "up": True, "secs": time.time() - t0, "error": None}
    except Exception as e:
        return {"name": name, "up": False, "secs": time.time() - t0, "error": "no answer within 3 s" if isinstance(e, socket.timeout) else (getattr(e, "strerror", None) or str(e))[:40]}


def check_stages() -> list[dict]:
    """Whether each of our own stage hosts answers: one TCP connect each (src/hosts.ts),
    free, so on every scan — all at once, so a host that is down costs its 3 s once."""
    from concurrent.futures import ThreadPoolExecutor
    stages = own_stages()
    if not stages:
        return []
    with ThreadPoolExecutor(max_workers=len(stages)) as ex:
        return list(ex.map(_check_stage, stages))



def check_verify() -> dict:
    """The decision model behind fh_verify_claim, as FH_VERIFY_* name
    it, and whether it answers: one tiny Decisions API request (a one-line
    state, one yes/no question — a hundred tokens hosted), timed. Runs with
    the library scan, so once a minute."""
    import urllib.request, urllib.error
    # As the server resolves it (src/verify/config.ts): FH_VERIFY_PROVIDER picks a
    # section (FH_VERIFY_<PROVIDER>_MODEL/_URL/_API_KEY, the plain FH_VERIFY_* for
    # what it leaves empty); no switch: the one filled section, else the key's
    # prefix, the URL's host, perplexity. Empty URL and model: the provider's own.
    def field(prov: str, f: str) -> str:
        return (_dotenv(f"FH_VERIFY_{prov.upper()}_{f}") or "") if prov else ""
    name = (_dotenv("FH_VERIFY_PROVIDER") or "").strip().lower()
    if not name:
        filled = [n for n in VERIFY_PROVIDERS if field(n, "URL") or field(n, "API_KEY")]
        if len(filled) > 1:
            return {"configured": True, "provider": name, "model": "?", "host": "?", "ok": False, "secs": 0.0, "error": "set FH_VERIFY_PROVIDER: several sections"}
        name = filled[0] if filled else ""
    key = field(name, "API_KEY") or _dotenv("FH_VERIFY_API_KEY") or ""
    base = re.sub(r"/(v1beta|v1)(/decisions)?$|/decisions$", "", (field(name, "URL") or _dotenv("FH_VERIFY_URL") or "").rstrip("/"))
    if not base and not key:
        return {"configured": False}
    if not name:
        name = next((n for n, p in VERIFY_PROVIDERS.items() if key and key.startswith(p["key"])), "")
    if not name:
        name = next((n for n, p in VERIFY_PROVIDERS.items() if base and re.sub(r"^https?://", "", base).split(":")[0].split("/")[0] == p["host"]), "perplexity")
    prov = VERIFY_PROVIDERS.get(name)
    if not prov:
        return {"configured": True, "provider": name, "model": "?", "host": name, "ok": False, "secs": 0.0, "error": f"unknown provider {name}"}
    base = base or prov["url"]
    model = field(name, "MODEL") or _dotenv("FH_VERIFY_MODEL") or ""
    if not model.startswith(prov["model_prefix"]):
        model = prov["model"]
    host = re.sub(r"^https?://", "", base)
    q = {"q": {"type": "noul", "instructions": "Is the sky blue?"}}
    headers = {"Content-Type": "application/json", "User-Agent": "evidence-mcp-tui"}
    if name == "google":
        body = json.dumps({"model": model, "input": "The sky is blue.", "questions": q}).encode()
        path = "/v1beta/decisions"
        if key:
            headers["x-goog-api-key"] = key
    elif name == "openai":
        body = json.dumps({"model": model, "input": "The sky is blue.", "questions": [{"type": "predicate", "name": "q", "instructions": "Is the sky blue?"}]}).encode()
        path = "/v1/decisions"
    elif name == "liquid":   # Perplexity's request at another path (src/verify/liquid.ts): the Liquid API under /decisions, llama.cpp (d1-2B) at the root
        body = json.dumps({"model": model, "state": "The sky is blue.", "questions": q}).encode()
        path = ("/decisions" if "api.liquid.ai" in base else "") + "/v1/systemone"
    else:
        body = json.dumps({"model": model, "state": "The sky is blue.", "questions": q}).encode()
        path = "/v1/decisions"
    if key and name != "google":
        headers["Authorization"] = f"Bearer {key}"
    t0 = time.time()
    try:
        with urllib.request.urlopen(urllib.request.Request(f"{base}{path}", data=body, headers=headers), timeout=15) as r:
            ok = "answers" in json.loads(r.read().decode("utf-8", "replace"))
        return {"configured": True, "provider": name, "model": model, "host": host, "ok": ok, "secs": time.time() - t0, "error": None if ok else "no answer"}
    except urllib.error.HTTPError as e:
        return {"configured": True, "provider": name, "model": model, "host": host, "ok": False, "secs": time.time() - t0, "error": f"HTTP {e.code}"}
    except Exception as e:
        return {"configured": True, "provider": name, "model": model, "host": host, "ok": False, "secs": time.time() - t0, "error": "timeout" if "timed out" in str(e) else str(e)[:60]}


def ago(secs: float) -> str:
    """"4 min ago", "3 h ago", "2 d ago"."""
    return "just now" if secs < 60 else f"{secs / 60:.0f} min ago" if secs < 3600 else f"{secs / 3600:.0f} h ago" if secs < 86400 else f"{secs / 86400:.0f} d ago"


def human(n: int) -> str:
    """1.9 GB, 312.4 MB, 48.0 KB — decimal units, as a disk or a file manager states them."""
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1000 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1000
    return f"{n:.1f} TB"


STAMP = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) (\S+) (\S+) +(\S+) +(.*)$")


class Alerts:
    """The log's "!!" alerts as /status problems (#44): one per host and kind,
    with its newest message verbatim, a count and the last time. An alert
    clears when the same kind has worked since on that host (the stage's "ok",
    a verify with a verdict, a restart without it), or after ALERT_HOURS
    without a repeat. Fed every log line, from the start-up read and each poll."""

    STAGE = re.compile(r"^((?:fetch-proxy|playwright|chrome|browser) \S+|brightdata|firecrawl|zenrows|zyte): ")
    OK = re.compile(r"(?:^| )ok ((?:fetch-proxy|playwright|chrome|browser) \S+|brightdata|firecrawl|zenrows|zyte)\b")
    VERIFY_ERR = re.compile(r"^\d+\.\d+s (?:verdict=)?error +(.*?)(?: \| .*)?$")   # "error …" since 0.2.30, "verdict=error …" before

    def __init__(self) -> None:
        self.open: dict[tuple[str, str], dict] = {}   # (host, kind) → {message, count, first, last}

    @classmethod
    def kind(cls, tool: str, msg: str) -> tuple[str, str]:
        """The alert's kind (what clears it) and its message without what varies per call."""
        if tool == "verify":
            v = cls.VERIFY_ERR.match(msg)
            return "verify", f"verify model: {v.group(1) if v else msg}"
        r = cls.STAGE.match(msg)
        if r:
            return r.group(1).replace("browser ", "playwright ", 1), msg
        return f"{tool}:{msg}", msg

    def feed(self, line: str) -> None:
        m = STAMP.match(line)
        if not m:
            return
        host, tool, msg = m.group(2), m.group(3), m.group(5)
        if msg.startswith("!! "):
            try:
                ts = time.mktime(time.strptime(m.group(1), "%Y-%m-%d %H:%M:%S"))
            except ValueError:
                return
            kind, text = self.kind(tool, msg[3:])
            a = self.open.setdefault((host, kind), {"message": text, "count": 0, "first": ts, "last": ts})
            a.update(message=text, last=ts); a["count"] += 1
            return
        if not self.open:
            return
        if tool == "startup":   # a restart: what it does not say again is fixed
            for k in [k for k in self.open if k[0] == host and k[1].startswith("startup:")]:
                del self.open[k]
            return
        cleared = None
        if tool == "verify" and " verdict=" in msg and " verdict=error" not in msg:
            cleared = "verify"
        else:
            o = self.OK.search(msg)
            if o:
                cleared = o.group(1).replace("browser ", "playwright ", 1)
        if cleared:
            self.open.pop((host, cleared), None)

    def problems(self, now: float) -> list[str]:
        for k in [k for k, a in self.open.items() if now - a["last"] > ALERT_HOURS * 3600]:
            del self.open[k]
        out = []
        for (host, _), a in sorted(self.open.items(), key=lambda kv: -kv[1]["last"]):
            n = f" ×{a['count']}" if a["count"] > 1 else ""
            out.append(f"{host}: !! {a['message']} ({time.strftime('%Y-%m-%d %H:%M', time.localtime(a['last']))}{n})")
        return out


def log_stats(now: float) -> dict:
    """evidence.log for /status: when the last line was written, and over the
    last hour the adds that ran a cascade (done), the adds that ended in an
    error line, the verify calls, and the "!!" alerts. Reads the file's tail only."""
    out = {"last_line_at": None, "age_secs": None, "adds": 0, "failed": 0, "verify": 0, "fetches": 0, "cached": 0, "alerts": 0}
    if not LOG_FILE.is_file():
        return out
    try:
        size = LOG_FILE.stat().st_size
        with LOG_FILE.open("rb") as f:
            f.seek(max(0, size - LOG_TAIL_BYTES))
            tail = f.read().decode("utf-8", errors="replace")
    except OSError:
        return out
    since = now - 3600
    for line in tail.splitlines():
        m = STAMP.match(line)
        if not m:
            continue
        try:
            ts = time.mktime(time.strptime(m.group(1), "%Y-%m-%d %H:%M:%S"))
        except ValueError:
            continue
        out["last_line_at"] = int(ts)
        tool, msg = m.group(3), m.group(5)
        if ts < since:
            continue
        if msg.startswith("!! "):
            out["alerts"] += 1
        if tool == "add" and msg.startswith("done"):
            out["adds"] += 1
        elif tool == "add" and msg.startswith("error"):
            out["failed"] += 1
        elif tool == "verify":
            out["verify"] += 1
        elif tool == "fetch" and re.match(r"(ok|failed|fetched|cached)\b", msg) and not STAGE_STEP.match(msg):
            # one line per fh_fetch_url call — "ok …" / "failed …", "cached" at its end (1.0.3;
            # "fetched …" / "cached …" before); a stage's "ok playwright …" / "failed fetch: …" is a step, not counted
            out["fetches"] += 1
            out["cached"] += msg.startswith("cached") or bool(re.search(r"\bcached\b", msg))
    if out["last_line_at"] is not None:
        out["age_secs"] = max(0, int(now - out["last_line_at"]))
    return out


class _StatusHandler(BaseHTTPRequestHandler):
    """GET /status (or /): the JSON snapshot the scan last built. The scan
    swaps the snapshot in as one bytes object; this thread only reads it."""
    app: "Ctl | None" = None

    def do_GET(self) -> None:
        if self.path.split("?", 1)[0] not in ("/", "/status"):
            self.send_error(404)
            return
        body = getattr(self.app, "_status_json", b"{}")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", "*")   # a dashboard reading /status is usually a page on another origin
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args) -> None:
        pass   # stderr is the TUI's terminal


# The last scan's reading of each entry, by its directory: (mtime_ns, record). An entry's
# files are written atomically (a rename), so a changed file changes the directory's mtime:
# an unchanged directory is not read again. On live (8,884 entries, 2026-11-15) reading
# every meta file and every file's size took 5.7 s a scan, ~200,000 stat calls.
_ENTRIES: dict[str, tuple[int, dict]] = {}


def _read_entry(ent: str, typ: str, name: str) -> dict | None:
    meta = os.path.join(ent, f"{typ}-{name}-meta.md")
    try:
        # The whole frontmatter: a long coi or funding line can push
        # level: past any fixed byte count (67 entries past 4000).
        with open(meta, encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    except OSError:
        return None
    end = text.find("\n---", 4)
    head = text[: end if end > 0 else len(text)]
    lv = re.search(r"^level: (\S+)", head, re.M)
    try:                                   # the entry's files on disk
        size = sum(e.stat(follow_symlinks=False).st_size for e in os.scandir(ent) if e.is_file(follow_symlinks=False))
    except OSError:
        size = 0
    return {"level": lv.group(1) if lv else "unknown", "size": size,
            "retracted": bool(re.search(r"^retracted: (yes|true)", head, re.M)),
            "no_abstract": bool(re.search(r"^has_abstract: (no|false)", head, re.M)),   # absent = has one
            # stored from PubMed alone (a batch, the evidence map): no full-text source tried yet
            "not_tried": bool(lv and lv.group(1) == "abstract" and re.search(r"^attempts:[ \t]*$", head, re.M))}


def _dirs(path: str):
    try:
        return [e for e in os.scandir(path) if e.is_dir(follow_symlinks=False)]
    except OSError:
        return []


_COUNTS: dict[str, tuple[int, int]] = {}   # <top>/<2>/<4> directory → (mtime_ns, its .json files), as _ENTRIES


def _count_json(top: str) -> int:
    """Files <top>/<2>/<4>/<key>.json (cached verdicts, searches): a directory listed
    again only when its mtime changed (live: 61,000 verdicts)."""
    n = 0
    for a in _dirs(top):
        for b in _dirs(a.path):
            try:
                mt = b.stat(follow_symlinks=False).st_mtime_ns
                hit = _COUNTS.get(b.path)
                if not hit or hit[0] != mt:
                    hit = (mt, sum(1 for e in os.scandir(b.path) if e.name.endswith(".json")))
                    _COUNTS[b.path] = hit
                n += hit[1]
            except OSError:
                pass
    return n


def scan_library(lib: Path) -> dict:
    """Entry counts from the meta files: <type>/<L1>/<L2>/<n>/<type>-<n>-meta.md.
    Called on a timer, not per log line; an entry whose directory is unchanged since
    the last scan is taken from _ENTRIES, not read again."""
    out = {"entries": 0, "by_level": {}, "by_type": {}, "retracted": 0, "no_abstract": 0, "types": {}, "bytes": 0}
    if not lib.is_dir():
        return out
    seen: set[str] = set()
    for typ in _dirs(str(lib)):
        if typ.name.startswith(".") or typ.name in ("verify", "search", "logs", "evid", "evmap"):   # bookkeeping and the EVID store, no entries
            continue
        for l1 in _dirs(typ.path):
            for l2 in _dirs(l1.path):
                for ent in _dirs(l2.path):
                    try:
                        mt = ent.stat(follow_symlinks=False).st_mtime_ns
                    except OSError:
                        continue
                    seen.add(ent.path)
                    hit = _ENTRIES.get(ent.path)
                    if hit and hit[0] == mt:
                        rec = hit[1]
                    else:
                        rec = _read_entry(ent.path, typ.name, ent.name)
                        if rec is None:
                            _ENTRIES.pop(ent.path, None)
                            continue
                        _ENTRIES[ent.path] = (mt, rec)
                    level = rec["level"]
                    out["entries"] += 1
                    out["by_level"][level] = out["by_level"].get(level, 0) + 1
                    out["by_type"][typ.name] = out["by_type"].get(typ.name, 0) + 1
                    t = out["types"].setdefault(typ.name, {"entries": 0, "full_text": 0, "abstract": 0, "no_abstract": 0, "not_tried": 0, "retracted": 0, "bytes": 0})
                    t["entries"] += 1
                    t["bytes"] += rec["size"]
                    out["bytes"] += rec["size"]
                    if level in ("full_text", "abstract"):
                        t[level] += 1
                    out["retracted"] += rec["retracted"]
                    out["no_abstract"] += rec["no_abstract"]
                    t["retracted"] += rec["retracted"]
                    t["no_abstract"] += rec["no_abstract"]
                    t["not_tried"] += rec.get("not_tried", False)
    for gone in [k for k in _ENTRIES if k not in seen]:   # deleted entries
        del _ENTRIES[gone]
    # verify/<2>/<4>/<key>.json: one file per cached verdict (fh_verify_claim)
    out["verdicts"] = _count_json(str(lib / "verify"))
    # EVIDs (evid/<2>/<4>/<16 hex>/), and how many hold an evidence map (evmap/evmap.db)
    evids = [d for l1 in _dirs(str(lib / "evid")) for l2 in _dirs(l1) for d in _dirs(l2)]
    out["evids"] = len(evids)
    out["evmaps"] = sum(1 for d in evids if os.path.exists(os.path.join(d, "evmap", "evmap.db")))
    # search/<2>/<4>/<key>.json: one file per cached registry search (fh_clinicaltrials_search_studies)
    out["searches"] = _count_json(str(lib / "search"))
    out["servers"] = read_servers(lib)
    return out


def read_servers(lib: Path, stale_secs: int = 20 * 60) -> list[dict]:
    """The servers alive on this library: <library>/.servers/<host>-<pid>.json, one per
    process, rewritten on every cache hit or miss and every 5 min as a heartbeat,
    removed on exit (src/stats.ts). A file older than stale_secs is a server that is
    gone; servers delete those when they start, the TUI only skips them (read-only)."""
    out: list[dict] = []
    d = lib / ".servers"
    if not d.is_dir():
        return out
    for f in d.glob("*.json"):
        try:
            if time.time() - f.stat().st_mtime > stale_secs:
                continue
            out.append(json.loads(f.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            continue
    return out


def _local_hhmm(iso: str) -> str:
    """An ISO-8601 UTC time (src/stats.ts writes new Date().toISOString()) as local HH:MM."""
    try:
        from datetime import datetime, timezone
        return datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone().strftime("%H:%M")
    except ValueError:
        return "?"


class FilterClear(Static):
    """The ✕ after the filter field: a click clears the filter."""

    def on_click(self, event: events.Click) -> None:
        event.stop()
        self.app.action_filter_clear()


class FailsToggle(Static):
    """"Fails only" after the filter: a click shows only the hard failures (red outcomes), again all."""

    def on_click(self, event: events.Click) -> None:
        event.stop()
        self.app.action_fails_toggle()


class ErrorsToggle(Static):
    """"Errors only": a click shows only the calls the model got wrong, again all."""

    def on_click(self, event: events.Click) -> None:
        event.stop()
        self.app.action_errors_toggle()


class AlertsToggle(Static):
    """"Alerts only": a click shows only the "!!" alerts, again all."""

    def on_click(self, event: events.Click) -> None:
        event.stop()
        self.app.action_alerts_toggle()


def _background(fn) -> None:
    """Run fn on a daemon thread, not a Textual thread worker: Textual's exit
    waits for its workers, so a quit hung until the scan's slowest check (an
    unlocker's 120 s timeout) or the status endpoint's bind retry ended. Each
    caller guards against a second run itself (_scanning, _updating,
    _status_server)."""
    threading.Thread(target=fn, daemon=True).start()


class Ctl(App):
    CSS = """
    Screen  { background: ansi_default; }
    #nav    { height: 1; background: transparent; padding: 0; }
    #nav-spacer { width: 1fr; }
    #log-select   { width: 7;  height: 1; margin: 0 1 0 1; }
    #client-select { width: 10; height: 1; margin: 0 1 0 0; }
    #client-select > SelectCurrent { height: 1; border: none; padding: 0 1; background: transparent; }
    #client-select #label { color: #6c6c6c; }
    #client-select:focus > SelectCurrent { background: $accent; color: black; text-style: bold; }
    #client-select:focus #label, #client-select:focus .arrow { color: black; }
    #client-select SelectOverlay { width: 24; }
    #admin-select { width: 9;  height: 1; margin: 0 1 0 1; }
    #log-select > SelectCurrent, #admin-select > SelectCurrent {
        height: 1; border: none; padding: 0 1; background: transparent;
    }
    #log-select #label, #admin-select #label { text-style: bold; color: $text; }
    #log-select:focus > SelectCurrent, #admin-select:focus > SelectCurrent {
        background: $accent; color: black; text-style: bold;
    }
    #log-select:focus #label, #log-select:focus .arrow,
    #admin-select:focus #label, #admin-select:focus .arrow { color: black; }
    /* longest entry + 2 border + 2 padding + slack, else entries wrap */
    #log-select SelectOverlay, #admin-select SelectOverlay { width: 16; }
    #filter { width: 19; height: 1; border: none; padding: 0 1; margin: 0 0 0 1; background: $boost; }
    #filter:focus { background: $accent 30%; }
    #filter-clear { width: 3; height: 1; content-align: center middle; color: #6c6c6c; }
    #filter-clear:hover { color: $text; text-style: bold; }
    #errors { width: auto; height: 1; padding: 0 1; margin: 0; color: #6c6c6c; }
    #errors:hover { color: $text; }
    #errors.on { background: #ff5f5f; color: black; text-style: bold; }
    #fails { width: auto; height: 1; padding: 0 1; margin: 0; color: #6c6c6c; }
    #fails:hover { color: $text; }
    #fails.on { background: #ff5f5f; color: black; text-style: bold; }
    #alerts { width: auto; height: 1; padding: 0 1; margin: 0; color: #6c6c6c; }
    #alerts:hover { color: $text; }
    #alerts.on { background: #ff5f5f; color: black; text-style: bold; }
    #host   { width: auto; height: 1; padding: 0 1; margin-right: 1; background: #5fa8ff; color: black; text-style: bold; }
    #output {
        height: 1fr;
        background: transparent;
        border: solid $primary;
        overflow-x: hidden;
        scrollbar-background: transparent;
        scrollbar-color: $primary;
        scrollbar-size: 1 1;
    }
    #status-bar { height: 16; background: transparent; }
    #status-divider { width: 1fr; height: 1; padding: 0 1; color: #4e4e4e; background: transparent; text-wrap: nowrap; text-overflow: clip; }
    #status-row-problem, #status-row-server, #status-row-fh_verify_claim, #status-row-websearch, #status-row-1, #status-row-verify, #status-row-unlocker, #status-row-fetch, #status-row-playwright, #status-row-chrome, #status-row-2, #status-row-3, #status-row-doi, #status-row-4, #status-row-5, #status-row-url, #status-row-verdicts, #status-row-evid, #status-row-search { height: 1; background: transparent; }
    #row-problem, #row-verify, #row-unlock, #row-websearch, #row-fetch, #row-playwright, #row-chrome { width: 1fr; height: 1; padding: 0 1; background: transparent; text-wrap: nowrap; text-overflow: ellipsis; }
    #row-doi { width: 1fr; height: 1; padding: 0 1; background: transparent; text-wrap: nowrap; text-overflow: ellipsis; }
    #row-pmid, #row-dailymed { width: 1fr; height: 1; padding: 0 1; background: transparent; text-wrap: nowrap; text-overflow: ellipsis; }
    #row-nct, #row-url, #row-verdicts, #row-evid, #row-search { width: 1fr; height: 1; padding: 0 1; background: transparent; text-wrap: nowrap; text-overflow: ellipsis; }
    #status  { width: 1fr;  height: 1; padding: 0 1; background: transparent; text-wrap: nowrap; text-overflow: ellipsis; }
    #scan    { width: auto; height: 1; padding: 0 2 0 0; color: #6c6c6c; background: transparent; text-wrap: nowrap; }
    #endpoint { width: auto; height: 1; padding: 0; color: #6c6c6c; background: transparent; text-wrap: nowrap; }
    #endpoint.alert { color: #ff5f5f; }
    #row2-spacer { width: 1fr; height: 1; background: transparent; }
    #ver     { width: auto; height: 1; padding: 0 1 0 0; color: #5fa8ff; background: transparent; text-wrap: nowrap; }
    .sep     { width: auto; height: 1; color: #6c6c6c; background: transparent; text-wrap: nowrap; }
    #sep-endpoint, #sep-note, #sep-health, #sep-items, #items { display: none; }
    #items   { width: auto; height: 1; padding: 0; color: #6c6c6c; background: transparent; text-wrap: nowrap; }
    #health  { width: auto; height: 1; padding: 0; background: transparent; text-wrap: nowrap; }
    #note    { width: auto; height: 1; padding: 0; color: #6c6c6c; background: transparent; text-wrap: nowrap; }
    #note.alert { color: #ff5f5f; }
    #server-label { width: auto; height: 1; padding: 0 0 0 1; background: transparent; text-wrap: nowrap; }
    #server-spacer { width: 1fr; height: 1; background: transparent; }
    #mcps    { width: auto; height: 1; padding: 0; color: #6c6c6c; background: transparent; text-wrap: nowrap; }
    """

    BINDINGS = [
        Binding("left", "nav(-1)", "prev menu", priority=True, show=False),
        Binding("right", "nav(1)", "next menu", priority=True, show=False),
        Binding("space", "pause", "pause/follow", priority=True),
        Binding("b", "log_bottom", "bottom", priority=True),
        Binding("end", "log_bottom", "bottom", priority=True, show=False),
        Binding("t", "log_top", "top", priority=True),
        Binding("home", "log_top", "top", priority=True, show=False),
        Binding("pageup", "log_page(-1)", "page up", priority=True, show=False),
        Binding("pagedown", "log_page(1)", "page down", priority=True, show=False),
        Binding("c", "clear", "clear", priority=True),
        Binding("m", "mark", "mark", priority=True),      # a marker line into evidence.log, to find a test run later
        Binding("e", "erase", "erase", priority=True),    # truncate evidence.log (press twice)
        Binding("r", "rotate", "rotate", priority=True),  # evidence.log → a dated file, a fresh log, its alerts cleared
        Binding("s", "refresh", "rescan", priority=True),  # rescan now (Admin menu), else every STATUS_SECS
        Binding("x", "details", "details", priority=True),   # the status lines under the log: all of them, or the first alone — the log gets the room
        Binding("u", "update", "update", priority=True),
        Binding("q", "quit", "quit", priority=True),
        Binding("ctrl+c", "copy", "copy", priority=True, show=False),   # copy the selection (auto-copied on mouse-up anyway)
        Binding("slash", "filter_focus", "filter", priority=True),     # / : into the filter field
        Binding("f", "filter_focus", "filter", priority=True, show=False),
        Binding("escape", "filter_clear", "clear filter", show=False),
        Binding("question_mark", "errors_toggle", "errors only", priority=True),    # ? : only the calls the model got wrong
        Binding("exclamation_mark", "fails_toggle", "fails only", priority=True),   # ! : only the hard failures
        Binding("a", "alerts_toggle", "alerts only", priority=True),                # a : only the "!!" alerts
    ]

    # While the filter field has focus, the one-key commands are typing.
    TYPING_OFF = {"nav", "pause", "log_bottom", "log_top", "clear", "mark", "erase", "rotate", "refresh", "update", "quit", "filter_focus", "fails_toggle", "alerts_toggle", "errors_toggle"}

    def check_action(self, action: str, parameters: tuple) -> bool | None:
        if action in self.TYPING_OFF and isinstance(self.focused, Input):
            return False
        return True

    def __init__(self) -> None:
        super().__init__(ansi_color=True)
        self._pos = 0            # bytes of the log consumed
        self._fh = None          # evidence.log, held open: a rename leaves it on the old file (_open_log)
        self._ino: int | None = None
        self._lines = 0          # lines shown since start
        self._last_ts = ""       # timestamp of the last log line
        self._scanning = False
        self._last_scan_start = 0.0   # when the last scan began (log-triggered rescans wait RESCAN_MIN_SECS)
        self._lib_size = ""          # the library's size, shown on the usage row
        self._disk: tuple[int, int] | None = None   # the volume's fill level (percent, total bytes), shown there too
        self._status_note = ""       # a note shown on the server line
        self._updating = False
        self._paused = False     # Space: hold the view even when it is at the end
        self._erase_armed = 0.0  # e pressed once: the second press within ERASE_SECS erases
        self.restart = False     # set when the TUI's own files changed (restart in __main__)
        self._loaded_hash = self._self_hash()   # tui/ as this process loaded it
        self._last_scan: dict | None = None     # the last scan's result, for /status
        self._alerts = Alerts()                 # the log's "!!" lines, for /status problems
        self._status_json = b'{"status":"degraded","problems":["no scan yet"]}'
        self._status_server: ThreadingHTTPServer | None = None
        self._status_err: str | None = None
        self._pull: dict = {"enabled": PULL, "last_at": None, "result": None}   # for /status: unchanged | changed | failed | skipped
        self._raw: deque[str] = deque(maxlen=HELD_MAX_LINES)   # every line read, as in the file: what the filter searches
        self._filter = ""        # the filter field, lower-cased; "" = every line
        self._matches = 0        # lines shown under the filter
        self._errors = False     # the Errors only toggle: only the calls the model got wrong
        self._fails = False      # the Fails only toggle: only correct calls that failed
        self._alerts_only = False  # the !! Alerts only toggle: only "!!" lines; takes turns with Fails only
        self._clients: list[str] = []   # the Client menu's entries
        self._client_seen: set[str] = set()

    def compose(self) -> ComposeResult:
        with Horizontal(id="nav"):
            yield Select([("(b)ottom", "log_bottom"), ("(t)op", "log_top"), ("(c)lear", "clear"), ("(m)ark", "mark"), ("(r)otate", "rotate"), ("(e)rase", "erase")],
                         id="log-select", prompt="Log", allow_blank=True)
            yield Select([("re(s)can", "refresh"), ("(u)pdate", "update"), ("(q)uit", "quit")],
                         id="admin-select", prompt="Admin", allow_blank=True)
            yield Input(placeholder="Filter", id="filter")
            yield FilterClear("✕", id="filter-clear")
            if SHOW_CLIENT:   # the clients seen in the log; a pick puts its name in the filter
                yield Select([], id="client-select", prompt="Client", allow_blank=True)
            yield FailsToggle("Fails", id="fails")
            yield ErrorsToggle("Errors", id="errors")
            yield AlertsToggle("Alerts", id="alerts")
            yield Static(id="nav-spacer")
            yield Static(socket.gethostname().split(".")[0], id="host")
        yield LibLog(id="output", highlight=True, max_lines=MAX_LINES, auto_scroll=True)
        with Vertical(id="status-bar"):
            # What is wrong, on a line of its own above the server line — only while the server is degraded;
            # on the server line it pushed the MCP count, the port and the version out of view.
            with Horizontal(id="status-row-problem"):
                yield Static("", id="row-problem")
            with Horizontal(id="status-row-server"):
                # The first line under the log: this library's servers — how many MCP servers
                # run on it, then the TUI's /status port when it serves one — and, at the right
                # end, the countdown to the next rescan and the TUI's version in blue.
                yield Static(Text(f"{'server':<10} ", style=C_TOOL), id="server-label")
                yield Static("", id="health")   # the /status verdict: healthy, or degraded and what is wrong
                yield Static("  ·  ", id="sep-health", classes="sep")
                yield Static("", id="mcps")
                yield Static("  ·  ", id="sep-items", classes="sep")   # the library's entry count: shown when the other lines are folded away
                yield Static("", id="items")
                yield Static("  ·  ", id="sep-endpoint", classes="sep")   # shown with the port
                yield Static("", id="endpoint")
                yield Static("", id="server-spacer")
                # At the right end, before the rescan: the view's state — "Space to pause log",
                # paused, scrolled back, the filter's count — or something off, red.
                yield Static("", id="note")
                yield Static("  ·  ", id="sep-note", classes="sep")   # shown with a note
                yield Static("", id="scan")
                yield Static(f"v{TUI_VERSION}", id="ver")
            with Horizontal(id="status-row-fh_verify_claim"):   # the decision model behind fh_verify_claim, and whether it answers
                yield Static("decider  …", id="row-verify")
            with Horizontal(id="status-row-fetch"):   # our own stage hosts, one line per kind, and whether each answers
                yield Static("fetch     …", id="row-fetch")
            with Horizontal(id="status-row-playwright"):
                yield Static("playwright …", id="row-playwright")
            with Horizontal(id="status-row-chrome"):
                yield Static("chrome    …", id="row-chrome")
            with Horizontal(id="status-row-unlocker"):   # stage 3, after the three own-stage lines: the unlockers, and whether each answers
                yield Static("unlocker …", id="row-unlock")
            with Horizontal(id="status-row-websearch"):   # fh_web_search's providers, and whether each answers
                yield Static("web search …", id="row-websearch")
            with Horizontal(id="status-row-1"):   # where the library is and its size — with the health lines, above the divider
                yield Static(f"location {FH_EVIDENCE_DIR}", id="status")
            # A divider: the health lines and usage above, the library's counts below.
            yield Static("─" * 500, id="status-divider")
            with Horizontal(id="status-row-3"):   # one row per entry type
                yield Static("", id="row-pmid")
            with Horizontal(id="status-row-doi"):
                yield Static("", id="row-doi")
            with Horizontal(id="status-row-4"):
                yield Static("", id="row-nct")
            with Horizontal(id="status-row-5"):
                yield Static("", id="row-dailymed")
            with Horizontal(id="status-row-url"):
                yield Static("", id="row-url")
            with Horizontal(id="status-row-verdicts"):
                yield Static("", id="row-verdicts")
            with Horizontal(id="status-row-search"):
                yield Static("", id="row-search")
            with Horizontal(id="status-row-evid"):   # the last line (hidden when the server offers no EVIDs)
                yield Static("", id="row-evid")

    def _layout_status(self) -> None:
        """The status lines under the log. Unfolded: every line this setup uses. Folded (key x): the
        first line alone — the servers' health, how many MCPs, the library's entry count, and at the
        right the view's state, the rescan and the version — so the log gets the room."""
        bar = self.query_one("#status-bar")
        shown = 0
        for child in bar.children:
            row = f"#{child.id}"
            child.display = bool(getattr(self, "_problems", None)) if row == "#status-row-problem" else row == "#status-row-server" or (not self._folded and row not in self._off_rows)
            shown += 1 if child.display else 0
        bar.styles.height = shown
        for w in ("#sep-items", "#items"):
            self.query_one(w).display = self._folded
        # folded, the one line holds more: its dots get one space each side, so the version at the right stays in view
        for sep in self.query("#status-row-server .sep"):
            sep.update(" · " if self._folded else "  ·  ")

    def action_details(self) -> None:
        self._folded = not self._folded
        self._layout_status()
        if not self._status_note:   # the hint at the right names the other state now
            self._set_status()

    def _ensure_log(self) -> None:
        """At startup, no log yet (a new or emptied library, no server started on it): an
        empty logs/evidence.log, so the view follows from the first line and /status has no
        "evidence.log missing". Only in a library directory that exists — a wrong
        FH_EVIDENCE_DIR stays visible."""
        global LOG_FILE
        if LOG_FILE_NEW.is_file() or LOG_FILE_OLD.is_file() or not FH_EVIDENCE_DIR.is_dir():
            return
        try:
            LOG_FILE_NEW.parent.mkdir(exist_ok=True)
            LOG_FILE_NEW.touch()
            LOG_FILE, self._pos = LOG_FILE_NEW, 0
        except OSError:
            pass   # read-only: the note says it is missing

    def on_mount(self) -> None:
        self.title = "evidence-mcp"
        self.query_one("#log-select", Select).focus()
        # the status lines this setup has no use for: no web search provider — no web search line; no EVIDs — no EVID line
        self._off_rows = {r for r, off in (("#status-row-websearch", not searcher_order()), ("#status-row-evid", not _evid_enabled())) if off}
        self._folded = True   # the first line alone at startup; x unfolds
        self._layout_status()
        self._ensure_log()
        self._load_tail()
        self._refresh_clients(list(self._raw))
        self._log().anchor()   # pinned to the end through new lines, a resize (tmux attach) and a scrollbar appearing — until the user scrolls up
        self.set_interval(POLL_SECS, self._poll)
        self._next_scan = time.monotonic() + STATUS_SECS
        self.set_interval(1.0, self._tick)
        self.set_interval(10.0, self._check_self)   # a changed tui/ restarts the TUI
        self._start_scan()
        if STATUS_PORT:
            self._start_status_server()
            self.set_interval(BIND_RETRY_SECS, self._start_status_server)

    # ---- log following ---------------------------------------------------

    def _log(self) -> Log:
        return self.query_one("#output", Log)

    def _set_status(self, note: str | Text = "", alert: bool = False) -> None:
        """A note at the right end of the server line, before the rescan — the view not following the log (paused,
        scrolled back, filtered: grey) or something off (red) — and the storage row (above
        the counts): the library's size, how full its volume is, and where it is."""
        self._status_note = note
        n = self.query_one("#note", Static)
        # Following the log: the key that pauses it, in grey.
        view = "e(x)pand" if getattr(self, "_folded", False) else "x to collapse"   # folded: short, the key inside the word
        dot = " · " if getattr(self, "_folded", False) else "  ·  "
        shown = note or (Text(f"Space to pause{dot}{view}", style=C_MUTE) if LOG_FILE.is_file() else Text(view, style=C_MUTE))
        n.update(shown)
        n.set_class(alert, "alert")
        self.query_one("#sep-note", Static).display = bool(shown)
        w = self.query_one("#status", Static)
        # "storage    23.4 MB · 8% of 500 GB · <path>": labelled like the health lines
        # above it; the library's size in green, the volume it is on (how full, green —
        # red from DISK_FULL_PCT on), then where it is, in grey.
        t = Text(); t.append(f"{'storage':<10} ", style=C_TOOL)
        parts = 0
        if self._lib_size:
            num, _, unit = self._lib_size.partition(" ")
            t.append(num, style=C_OK).append(f" {unit}", style=C_MUTE); parts += 1
        if self._disk:
            pct, total = self._disk
            if parts: t.append(" · ", style=C_MUTE)
            t.append(f"{pct}%", style=C_FAIL if pct >= DISK_FULL_PCT else C_OK).append(f" of {human(total)}", style=C_MUTE); parts += 1
        if parts: t.append(" · ", style=C_MUTE)
        t.append(str(FH_EVIDENCE_DIR), style=C_MUTE)
        w.update(t)

    def _refresh_follow(self) -> None:
        """Status note from the follow state: paused (Space), scrolled back (mouse/PageUp
        released the anchor; scrolling to the end restores it), or following."""
        if not LOG_FILE.is_file():
            return
        if self._filtering():
            kinds = "errors" if self._errors else "fails" if self._fails else "alerts" if self._alerts_only else ""
            what = " and ".join(([f"“{self._filter}”"] if self._filter else []) + ([kinds] if kinds else []))
            self._set_status(f"filter {what} — {self._matches} of {len(self._raw)} lines" + (", paused" if self._paused else ", scrolled back" if not self._following() else ""))
        elif self._paused:
            self._set_status(Text("log paused", style=C_TIER).append(" — Space to follow", style=C_MUTE))
        elif not self._following():
            self._set_status(Text("log scrolled back", style=C_TIER).append(" — Space to follow", style=C_MUTE))
        else:
            self._set_status()

    def _load_tail(self) -> None:
        if not LOG_FILE.is_file():
            self._set_status("no evidence.log yet, waiting", alert=True)
            return
        self._open_log()
        data = self._fh.read() if self._fh else b""
        self._pos = len(data)
        lines = data.decode("utf-8", errors="replace").splitlines()
        for ln in lines:
            self._alerts.feed(ln)
        self._raw.extend(lines[-HELD_MAX_LINES:])
        shown = lines[-TAIL_LINES:]
        if shown:
            self._log().write_lines(shown)
            self._lines += len(shown)
            self._last_ts = shown[-1][:19]
        self._set_status()

    def _open_log(self) -> None:
        """Hold evidence.log open: a rename (a server's rotation at 5 MB, r here) leaves this
        handle on the old file, so its last lines are still read, and the inode says it moved."""
        try:
            if self._fh:
                self._fh.close()
        except OSError:
            pass
        try:
            self._fh = LOG_FILE.open("rb")
            self._ino = os.fstat(self._fh.fileno()).st_ino
        except OSError:
            self._fh, self._ino = None, None

    def _read_new(self) -> list[str]:
        """The complete lines written since the last read, from the held handle."""
        if not self._fh:
            return []
        try:
            size = os.fstat(self._fh.fileno()).st_size
        except OSError:
            return []
        if size < self._pos:            # truncated in place (not by e here): start over
            self._pos = 0
            self._log().write_line("─── evidence.log was truncated — reading from the start ───")
            self._set_status()
        if size == self._pos:
            return []
        self._fh.seek(self._pos)
        chunk = self._fh.read(size - self._pos)
        nl = chunk.rfind(b"\n")          # keep a partial trailing line for the next poll
        if nl < 0:
            return []
        self._pos += nl + 1
        return chunk[: nl].decode("utf-8", errors="replace").splitlines()

    def _poll(self) -> None:
        global LOG_FILE
        if LOG_FILE == LOG_FILE_OLD and LOG_FILE_NEW.is_file():   # a newer server moved the log into logs/
            LOG_FILE = LOG_FILE_NEW
            self._pos = 0
            self._open_log()
        try:
            ino = LOG_FILE.stat().st_ino
        except OSError:
            ino = None                  # renamed, the next line not written yet: drain the old one
        if not self._fh:
            if ino is None:
                return
            self._pos = 0               # the log appeared (or the handle was lost): from its start
            self._open_log()
        self._show(self._read_new())
        if ino is not None and ino != self._ino:
            # Rotated: the old file is read to its end above; the new one from its start.
            self._pos = 0
            self._open_log()
            self._log().write_line("─── evidence.log rotated ───")
            self._show(self._read_new())

    def _show(self, lines: list[str]) -> None:
        if not lines:
            return
        for ln in lines:
            self._alerts.feed(ln)
        self._raw.extend(lines)
        shown = [ln for ln in lines if self._match(ln)]
        self._matches += len(shown) if self._filtering() else 0
        if shown:
            self._log().write_lines(shown)
        self._refresh_clients(lines)
        if self._following():
            self._log().scroll_end(animate=False, immediate=True)
        self._lines += len(lines)
        self._last_ts = lines[-1][:19]
        # An add that finished changes the counts: rescan soon — but at most every
        # RESCAN_MIN_SECS: on a busy library a "done" or "fetched" line comes every
        # second, and each rescan reads every meta file and asks the decider (#67).
        if any(" done level=" in ln or " fetched " in ln for ln in lines) and time.monotonic() - self._last_scan_start >= RESCAN_MIN_SECS:
            self.set_timer(2.0, self._start_scan)

    # ---- library counts --------------------------------------------------

    def _tick(self) -> None:
        """Once a second: the countdown, and the rescan when it reaches zero."""
        self._refresh_follow()
        left = int(round(self._next_scan - time.monotonic()))
        if left <= 0 and not self._scanning:
            self._start_scan()
            left = STATUS_SECS
        self.query_one("#scan", Static).update(
            "scanning…" if self._scanning else f"rescan {max(left, 0)}s")

    def _start_scan(self) -> None:
        if self._scanning:
            return
        self._next_scan = time.monotonic() + STATUS_SECS
        self._last_scan_start = time.monotonic()
        self._scanning = True
        _background(self._scan)

    def _scan(self) -> None:
        if PULL and not self._updating:
            self._pull_in_cycle()
        # The library read and every check at once — the decider, the unlockers, our stage
        # hosts: the scan takes as long as the slowest, not the sum.
        from concurrent.futures import ThreadPoolExecutor
        def guard(fn, fallback):
            def run():
                try:
                    return fn()
                except Exception as e:  # pragma: no cover
                    return fallback(str(e)[:60])
            return run
        def disk():
            du = shutil.disk_usage(FH_EVIDENCE_DIR)   # the volume the library is on: one statvfs, free
            return {"pct": round(100 * du.used / du.total) if du.total else 0, "total": du.total, "free": du.free}
        t0 = time.time()
        with ThreadPoolExecutor(max_workers=6) as ex:
            f_lib = ex.submit(guard(lambda: scan_library(FH_EVIDENCE_DIR), lambda e: {"error": e}))
            f_disk = ex.submit(guard(disk, lambda e: None))
            f_ver = ex.submit(guard(check_verify, lambda e: {"configured": True, "ok": False, "error": e}))
            lines = _log_tail()   # one read for the unlockers and the search providers: their state comes from the log, not from a paid request
            f_unl = ex.submit(guard(lambda: check_unlockers(lines=lines), lambda e: [{"provider": "?", "ok": False, "error": e, "problem": True}]))
            f_stg = ex.submit(guard(check_stages, lambda e: [{"name": "?", "up": False, "error": e}]))
            f_web = ex.submit(guard(lambda: check_searchers(lines=lines), lambda e: [{"provider": "?", "ok": False, "error": e, "problem": True}]))
            res = f_lib.result()
            res["took"] = time.time() - t0
            res["disk"], res["verify"], res["unlockers"], res["stages"] = f_disk.result(), f_ver.result(), f_unl.result(), f_stg.result()
            res["searchers"] = f_web.result()
        res["log"] = log_stats(time.time())
        self.call_from_thread(self._show_scan, res)

    def _show_scan(self, res: dict) -> None:
        self._scanning = False
        self._last_scan = res
        self._publish_status()
        if "error" in res:
            self._set_status(f"scan failed: {res['error']}", alert=True)
            return
        vr = res.get("verify") or {}
        w = Text(); w.append(f"{'decider':<10} ", style=C_TOOL)
        if not vr.get("configured"):
            w.append("not configured", style=C_MUTE)
            if vr.get("error"):
                w.append(f" · {vr['error']}", style=C_FAIL)
        else:
            # "perplexity healthy 258 ms": the provider, its state, the time (the model is in fh_info).
            w.append(vr.get("provider") or "?").append(" ")
            if vr.get("ok"):
                w.append("up", style=C_OK)
            else:
                w.append(vr.get("error") or "down", style=C_FAIL)
            if vr.get("secs") is not None:
                w.append(f" {vr['secs'] * 1000:.0f} ms", style=C_MUTE)
        self.query_one("#row-verify", Static).update(w)
        # The unlocker below the decider: how each last did, from the log (check_unlockers) — and
        # an open alert from the log wins, e.g. an HTTP 407 when a download hit an IP Bright
        # Data does not allow.
        urs = res.get("unlockers") or []
        # A download or check that worked clears an older alert of that unlocker: the
        # refusal (an IP not allowed, a used-up quota) was fixed since (2026-11-13:
        # a cleared denylist still showed the morning's 407 for hours).
        for ur in urs:
            if ur.get("ok") and ur.get("at"):
                for key in [k for k, a in self._alerts.open.items() if k[1] == ur.get("provider") and a["last"] < ur["at"]]:
                    self._alerts.open.pop(key, None)
        u = Text(); u.append(f"{'unlocker':<10} ", style=C_TOOL)
        if not urs:
            u.append("not configured", style=C_MUTE)
        for i, ur in enumerate(urs):
            if i:
                u.append("  ·  ", style=C_MUTE)
            name = ur.get("provider", "?")
            u.append(name).append(" ")
            alert = next((a for (h, k), a in self._alerts.open.items() if k == name), None)
            if alert:
                u.append(alert["message"].replace(f"{name}: ", "", 1)[:60], style=C_FAIL)
            elif ur.get("ok") is None:      # no line of it in the log's tail: no state, and no paid check to get one
                u.append("not used yet", style=C_MUTE)
                continue
            elif ur.get("ok"):
                u.append("up", style=C_OK)
            else:
                u.append((ur.get("error") or "down")[:60], style=C_FAIL if ur.get("problem") else C_MUTE)
            if ur.get("secs") is not None:
                u.append(f" {ur['secs'] * 1000:.0f} ms", style=C_MUTE)
            if ur.get("age") is not None:
                u.append(f" · {ago(ur['age'])}", style=C_MUTE)
        self.query_one("#row-unlock", Static).update(u)
        # fh_web_search's providers: how each last answered a real search (from the log), and how long ago
        w = Text(); w.append(f"{'web search':<10} ", style=C_TOOL)
        ws = res.get("searchers") or []
        if not ws:
            w.append("not configured", style=C_MUTE)
        for i, sr in enumerate(ws):
            if i:
                w.append("  ·  ", style=C_MUTE)
            w.append(sr.get("provider", "?")).append(" ")
            if sr.get("ok") is None:      # nobody searched with it in the log's tail: no state, and no paid check to get one
                w.append("no search yet", style=C_MUTE)
                continue
            w.append("up", style=C_OK) if sr.get("ok") else w.append((sr.get("error") or "failed")[:60], style=C_FAIL if sr.get("problem") else C_MUTE)
            if sr.get("secs") is not None:
                w.append(f" {sr['secs'] * 1000:.0f} ms", style=C_MUTE)
            if sr.get("age") is not None:
                w.append(f" · {ago(sr['age'])}", style=C_MUTE)
        self.query_one("#row-websearch", Static).update(w)
        # Our own stage hosts below, one line per kind: up or down, checked on every scan (free).
        sts = res.get("stages") or []
        for kind, label, row in (("fetch-proxy", "fetch", "#row-fetch"), ("playwright", "playwright", "#row-playwright"), ("chrome", "chrome", "#row-chrome")):
            g = Text(); g.append(f"{label:<10} ", style=C_TOOL)
            mine = [st for st in sts if st.get("name", "").startswith(kind + " ")]
            if not mine:
                g.append("not configured", style=C_MUTE)
            for i, st in enumerate(mine):
                if i:
                    g.append("  ·  ", style=C_MUTE)
                g.append(st["name"][len(kind) + 1:]).append(" ")
                if st.get("up"):
                    g.append("up", style=C_OK)
                else:
                    g.append((st.get("error") or "down")[:40], style=C_FAIL)
                if st.get("secs") is not None:
                    g.append(f" {st['secs'] * 1000:.0f} ms", style=C_MUTE)
            self.query_one(row, Static).update(g)
        # One grid for every row below the decider line, no separators: label (9),
        # count (5, blue), unit (14), then segments of a 5-wide number and a word
        # padded to 10 — so abstracts, hits, the size all start in the same column.
        BLUE = Style(color=C_URL, bold=True)
        def row(label: str, count: int, unit: str) -> Text:
            # label and count share 14 columns: a count past 5 digits takes the label's padding (pmid: room for 10 digits), the units stay aligned
            r = Text(); r.append(label, style=C_TOOL); r.append(str(count).rjust(14 - len(label)), style=BLUE); r.append(f" {unit:<14}")
            return r
        def seg(r: Text, n: object, word: str, style: object = None) -> Text:
            r.append("  ").append(str(n).rjust(5), style=style if word != "" else BLUE).append(f" {word:<10}", style=style)
            return r
        types = res.get("types", {})
        # the whole library in one figure, for the folded status line (key x)
        total = sum(int(t.get("entries", 0)) for t in types.values() if isinstance(t, dict))
        self.query_one("#items", Static).update(Text(f"{total:,}", style=BLUE).append(" items", style=C_MUTE))
        # The size on the location row (no total line: the rows below count per type).
        self._lib_size = human(res.get("bytes", 0))
        d = res.get("disk")
        self._disk = (d["pct"], d["total"]) if d else None
        if not self._status_note:
            self._set_status()
        # articles, by pmid: and by doi: (PubMed does not index them): abstracts (entries that have
        # one — title-only records don't), full texts, title-only, full text not tried, retracted
        def articles(label: str, key: str) -> Text:
            p = types.get(key, {"entries": 0, "full_text": 0, "abstract": 0, "no_abstract": 0, "not_tried": 0, "retracted": 0})
            r = row(label, p["entries"], "articles")
            seg(r, p["entries"] - p["no_abstract"], "abstracts", C_WARN)
            seg(r, p["full_text"], "full texts", C_OK)
            seg(r, p.get("not_tried", 0), "not tried", C_SOURCE)   # full text not tried yet; always shown, in a fixed column; the next read or verification fetches it
            if p["no_abstract"]:
                seg(r, p["no_abstract"], "title-only", C_MUTE)
            if p["retracted"]:
                seg(r, p["retracted"], "retracted", C_FAIL)
            return r
        self.query_one("#row-pmid", Static).update(articles("pmid", "pmid"))
        self.query_one("#row-doi", Static).update(articles("doi", "doi"))
        self.query_one("#row-dailymed", Static).update(row("dailymed", types.get("dailymed", {"entries": 0})["entries"], "drug labels"))
        self.query_one("#row-nct", Static).update(row("nct", types.get("nct", {"entries": 0})["entries"], "trials"))
        # the cache rows: hits and misses summed over the servers alive on this library (src/stats.ts)
        sv = res.get("servers") or []
        def cache_row(label: str, count: int, unit: str, kind: str) -> Text:
            r = row(label, count, unit)
            # no server alive: the counters are nobody's — grey, like the "no server running" note
            seg(r, sum(x.get(kind, {}).get("hits", 0) for x in sv), "hits", C_OK if sv else C_MUTE)
            seg(r, sum(x.get(kind, {}).get("misses", 0) for x in sv), "misses", C_WARN if sv else C_MUTE)
            return r
        u = types.get("url", {"entries": 0, "full_text": 0})   # web pages (fh_fetch_url); fetches that failed are level title
        r = cache_row("url", u["entries"], "web pages", "fetch")
        if u["entries"] - u["full_text"]:
            seg(r, u["entries"] - u["full_text"], "failed", C_FAIL)
        self.query_one("#row-url", Static).update(r)
        r = cache_row("verify", res.get("verdicts", 0), "claims cached", "verify")
        self.query_one("#row-verdicts", Static).update(r)
        # EVIDs, only when the server offers them (FH_EVID_ENABLED); how many hold an evidence map
        if _evid_enabled():
            self.query_one("#row-evid", Static).update(seg(row("evid", res.get("evids", 0), "EVIDs"), res.get("evmaps", 0), "evmaps", C_OK))
        # How many MCP servers run on this library (their .servers/ files): the hits and misses above are summed over them.
        m = Text()
        if sv:
            m.append(str(len(sv)), style=C_OK).append(f" MCP{'s' if len(sv) != 1 else ''}")
        else:
            m.append("no MCP running")
        self.query_one("#mcps", Static).update(m)
        self.query_one("#row-search", Static).update(cache_row("search", res.get("searches", 0), "queries cached", "search"))

    # ---- actions -----------------------------------------------------------

    async def on_select_changed(self, event: Select.Changed) -> None:
        # Menus, not fields: run the entry and clear the selection again.
        # Select.NULL (Textual >= 1), Select.BLANK before that.
        value = event.value
        if value is None or isinstance(value, type(NULL)):
            return
        event.select.clear()
        if event.select.id == "client-select":   # a client: its name into the filter (the filter searches whole lines)
            self.query_one("#filter", Input).value = str(value)
            return
        await self.run_action(str(value))

    def _refresh_clients(self, lines: list[str]) -> None:
        """The Client menu: every client seen in the log so far, sorted; refilled when a new one appears."""
        if not SHOW_CLIENT:
            return
        for ln in lines:
            if (m := LINE.match(ln)):
                self._client_seen.add(m.group("client"))
        names = sorted(self._client_seen)
        if names != self._clients:
            self._clients = names
            self.query_one("#client-select", Select).set_options([(n, n) for n in names])

    def action_nav(self, direction: int) -> None:
        """Left/right: move focus between the nav menus (wraps)."""
        menus = list(self.query("#nav Select"))
        if not menus:
            return
        try:
            i = menus.index(self.focused)
        except ValueError:
            i = -1 if direction > 0 else 0
        menus[(i + direction) % len(menus)].focus()

    def _following(self) -> bool:
        """The view follows the log: anchored and not released by a scroll up, not paused."""
        log = self._log()
        return not self._paused and log.is_anchored and not log._anchor_released

    def action_log_bottom(self) -> None:
        self._paused = False
        log = self._log()
        log.auto_scroll = True
        log.anchor()
        self._refresh_follow()

    def action_pause(self) -> None:
        """Space: pause the view where it is; again (or b) to jump to the end and follow."""
        if self._paused or not self._following():
            self.action_log_bottom()
        else:
            self._paused = True
            self._log().auto_scroll = False
            self._log().release_anchor()
            self._refresh_follow()

    def action_log_top(self) -> None:
        log = self._log()
        log.auto_scroll = False
        log.release_anchor()
        log.scroll_home(animate=False)
        self._refresh_follow()

    def action_log_page(self, direction: int) -> None:
        log = self._log()
        if direction < 0:
            log.auto_scroll = False
            log.release_anchor()
            log.scroll_page_up(animate=False)
        else:
            log.scroll_page_down(animate=False)
            if log.scroll_y >= log.max_scroll_y and not self._paused:
                log.auto_scroll = True
                log.anchor()
        self._refresh_follow()

    def action_clear(self) -> None:
        self._log().clear()
        self._raw.clear()
        self._matches = 0
        self._lines = 0

    # ---- filter ---------------------------------------------------------------

    def _filtering(self) -> bool:
        return bool(self._filter) or self._errors or self._fails or self._alerts_only

    def _match(self, line: str) -> bool:
        if self._filter and self._filter not in line.lower():
            return False
        if self._errors:
            return misuse(line)
        if self._fails:
            return hard_fail(line)
        if self._alerts_only:
            return alert(line)
        return True

    def _apply_filter(self) -> None:
        """Rebuild the pane from the lines read: those that hold the filter text
        (case-insensitive, the whole line as in the file — the full URL, the
        date), or the last TAIL_LINES without a filter; then follow the end."""
        log = self._log()
        log.clear()
        log._last_id, log._parity = None, 0
        if self._filtering():
            shown = [ln for ln in self._raw if self._match(ln)]
            self._matches = len(shown)
        else:
            shown = list(self._raw)[-TAIL_LINES:]
            self._matches = 0
        if shown:
            log.write_lines(shown)
        self.action_log_bottom()

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id == "filter":
            self._filter = event.value.strip().lower()
            self._apply_filter()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "filter":   # Enter: back to the menus, the filter stays
            self.query_one("#log-select", Select).focus()

    def _set_only(self, errors: bool = False, fails: bool = False, alerts: bool = False) -> None:
        """The three kinds take turns: at most one toggle on."""
        self._errors, self._fails, self._alerts_only = errors, fails, alerts
        self.query_one("#errors", Static).set_class(errors, "on")
        self.query_one("#fails", Static).set_class(fails, "on")
        self.query_one("#alerts", Static).set_class(alerts, "on")

    def action_errors_toggle(self) -> None:
        self._set_only(errors=not self._errors)
        self._apply_filter()

    def action_fails_toggle(self) -> None:
        self._set_only(fails=not self._fails)
        self._apply_filter()

    def action_alerts_toggle(self) -> None:
        self._set_only(alerts=not self._alerts_only)
        self._apply_filter()

    def action_filter_focus(self) -> None:
        self.query_one("#filter", Input).focus()

    def action_filter_clear(self) -> None:
        """✕ / Esc: the text and both toggles off."""
        f = self.query_one("#filter", Input)
        toggled = self._errors or self._fails or self._alerts_only
        self._set_only()
        if toggled and not f.value:
            self._apply_filter()
        if f.value:
            f.value = ""   # Input.Changed rebuilds the pane
        # Off the filter field and the Client menu (which put its name there): neither stays highlighted
        if isinstance(self.focused, Input) or (self.focused is not None and self.focused.id == "client-select"):
            self.query_one("#log-select", Select).focus()

    def action_mark(self) -> None:
        """Append a marker to evidence.log: blank line, "==== mark <time> ====", blank
        line — so a test run can be found in the file and seen in the pane."""
        try:
            with LOG_FILE.open("a", encoding="utf-8") as f:
                f.write(f"\n==== mark {time.strftime('%Y-%m-%d %H:%M:%S')} ====\n\n")
        except OSError as e:
            self.notify(f"mark failed: {e}", severity="error")

    def action_erase(self) -> None:
        """Truncate evidence.log. Two presses within ERASE_SECS: the first arms, the
        second erases — one stray key must not wipe the file."""
        now = time.monotonic()
        if now - self._erase_armed > ERASE_SECS:
            self._erase_armed = now
            self.notify(f"erase evidence.log: press e again within {ERASE_SECS:.0f} s", timeout=ERASE_SECS)
            return
        self._erase_armed = 0.0
        try:
            LOG_FILE.write_bytes(b"")
        except OSError as e:
            self.notify(f"erase failed: {e}", severity="error")
            return
        self._pos = 0
        self._alerts = Alerts()   # erased by hand: its alerts with it (a rotation keeps them)
        self._log().clear()
        self._raw.clear()
        self._matches = 0
        self._lines = 0
        self.notify("evidence.log erased", timeout=2.0)

    def action_rotate(self) -> None:
        """evidence.log → evidence-<date>-<time>.log beside it, as the servers rotate it at
        5 MB (src/log.ts): the history is kept, the next line starts a fresh log (the
        servers append by path). Its "!!" alerts go with it — an alert that is fixed but
        was never cleared by an "ok" (a refusal in an older wording) stops degrading /status."""
        if not LOG_FILE.is_file():
            self.notify("no evidence.log to rotate", severity="warning", timeout=2.0)
            return
        stamp = time.strftime("%Y-%m-%d-%H%M%S")
        dest = LOG_FILE.with_name(f"evidence-{stamp}.log")
        n = 2
        while dest.exists():
            dest = LOG_FILE.with_name(f"evidence-{stamp}-{n}.log"); n += 1
        try:
            os.rename(LOG_FILE, dest)
            LOG_FILE.touch()
        except OSError as e:
            self.notify(f"rotate failed: {e}", severity="error")
            return
        self._pos = 0
        self._open_log()
        self._alerts = Alerts()
        self._log().clear()
        self._raw.clear()
        self._matches = 0
        self._lines = 0
        self._log().write_line(f"─── evidence.log rotated to {dest.name} ───")
        self._publish_status()

    def action_refresh(self) -> None:
        self._start_scan()

    # ---- clipboard: drag to select, released = copied ------------------------

    def _copy_selection(self) -> bool:
        text = self.screen.get_selected_text()
        if not text:
            return False
        self.copy_to_clipboard(text)          # OSC 52: the terminal puts it on the system clipboard
        n = text.count("\n") + 1
        self.notify(f"copied {n} line{'s' if n != 1 else ''}", timeout=1.5)
        return True

    def on_mouse_up(self, event: events.MouseUp) -> None:
        # Textual's own selection (drag in the log) is final by now; copy it
        # without a key, like a terminal's primary selection.
        self.call_after_refresh(self._copy_selection)

    def action_copy(self) -> None:
        self._copy_selection()

    # ---- /status endpoint (FH_TUI_PORT) ----------------------------

    def _start_status_server(self) -> None:
        if STATUS_PORT and self._status_server is None:
            _background(self._ensure_status_server)

    def _ensure_status_server(self) -> None:
        """Bind 0.0.0.0:PORT (the container publishes the port, the host's
        firewall decides who reaches it), serve on a daemon thread; a failed
        bind is noted in red and tried again every BIND_RETRY_SECS."""
        try:
            _StatusHandler.app = self
            srv = ThreadingHTTPServer(("0.0.0.0", STATUS_PORT), _StatusHandler)
            srv.daemon_threads = True
        except OSError as e:
            err = f"cannot bind :{STATUS_PORT}: {e.strerror or e}"
            if err != self._status_err:
                self._status_err = err
                self.call_from_thread(self._show_endpoint, f":{STATUS_PORT} off — {e.strerror or e}", True)
                self.call_from_thread(self._log().write_line, f"!! status endpoint off: {err} — retrying every {BIND_RETRY_SECS // 60} min")
            return
        threading.Thread(target=srv.serve_forever, name="status-http", daemon=True).start()
        self._status_server, self._status_err = srv, None
        self.call_from_thread(self._show_endpoint, f":{STATUS_PORT}", False)
        self.call_from_thread(self._log().write_line, f"─── status endpoint: http://0.0.0.0:{STATUS_PORT}/status ───")

    def _show_endpoint(self, text: str, alert: bool) -> None:
        w = self.query_one("#endpoint", Static)
        # the port: its colon grey, the number amber; an alert stays one colour (red, by its class)
        port = re.fullmatch(r":(\d+)", text)
        w.update(Text(":", style=C_MUTE).append(port.group(1), style=C_TIER) if port and not alert else text)
        w.set_class(alert, "alert")
        self.query_one("#sep-endpoint", Static).display = bool(text)

    def _publish_status(self) -> None:
        """Rebuild the JSON snapshot (event loop; the HTTP thread only reads it)."""
        try:
            snap = self._status_snapshot()
        except Exception as e:  # pragma: no cover
            snap = {"status": "degraded", "problems": [f"snapshot failed: {e}"]}
        self._status_json = json.dumps(snap, separators=(",", ":")).encode()
        # The same verdict first on the server line, one word: "healthy" green or "degraded" red. What is
        # wrong stands on its own line above (all of it in /status too), shown only while degraded, folded or not.
        pr = [] if snap.get("status") == "ok" else (snap.get("problems") or ["?"])
        h = Text("healthy", style=C_OK) if not pr else Text("degraded", style=C_FAIL)
        line = Text(f"{'problem':<10} ", style=C_FAIL)
        for i, x in enumerate(pr):
            line.append("  ·  " if i else "", style=C_MUTE).append(str(x))
        try:
            self.query_one("#health", Static).update(h)
            self.query_one("#sep-health", Static).display = True
            self.query_one("#row-problem", Static).update(line)
            if bool(pr) != bool(getattr(self, "_problems", None)):
                self._problems = pr
                self._layout_status()
            self._problems = pr
        except Exception:
            pass   # before compose

    def _status_snapshot(self) -> dict:
        now = time.time()
        res = self._last_scan or {}
        problems: list[str] = []
        if not res:
            problems.append("no scan yet")
        if not LOG_FILE.is_file():
            problems.append("evidence.log missing")
        if "error" in res:
            problems.append(f"scan failed: {res['error']}")
        vr = res.get("verify") or {}
        urs = res.get("unlockers") or []
        if vr.get("configured") and not vr.get("ok"):
            problems.append(f"verify model: {vr.get('error') or 'no answer'}")
        problems += [f"unlocker {ur.get('provider')}: {ur.get('error') or 'no answer'}" for ur in urs if ur.get("problem")]
        problems += [f"web search {sr.get('provider')}: {sr.get('error') or 'no answer'}" for sr in (res.get("searchers") or []) if sr.get("problem")]
        sts = res.get("stages") or []
        problems += [f"stage {st.get('name')}: {st.get('error') or 'down'}" for st in sts if not st.get("up")]
        dk = res.get("disk")
        if dk and dk["pct"] >= DISK_FULL_PCT:
            problems.append(f"disk {dk['pct']}% full ({human(dk['free'])} free)")
        problems += self._alerts.problems(now)
        types, levels = res.get("types", {}), res.get("by_level", {})
        entries = {"total": res.get("entries", 0)}
        entries.update({t: types.get(t, {}).get("entries", 0) for t in ("pmid", "doi", "dailymed", "nct", "url")})
        # title-only entries carry level "abstract" with has_abstract false (as fh_info counts them)
        entries.update({"abstract": levels.get("abstract", 0) - res.get("no_abstract", 0), "full_text": levels.get("full_text", 0),
                        "title": res.get("no_abstract", 0), "retracted": res.get("retracted", 0)})
        return {
            "status": "degraded" if problems else "ok",
            "problems": problems,
            "generated_at": int(now),
            "stale_after": STATUS_SECS * 2,
            "host": socket.gethostname().split(".")[0],
            "tui_version": TUI_VERSION,
            "package_version": PACKAGE_VERSION,
            "playwright": PLAYWRIGHT_VERSION,
            "library": {"dir": str(FH_EVIDENCE_DIR), "size_bytes": res.get("bytes", 0), "entries": entries,
                        "disk": {"used_pct": dk["pct"], "total_bytes": dk["total"], "free_bytes": dk["free"]} if dk else None},
            "tiers": active_tiers(),
            "pull": dict(self._pull),
            "log": res.get("log") or log_stats(now),
            "fetches": {"stored": types.get("url", {}).get("entries", 0),
                        "hits": sum(s.get("fetch", {}).get("hits", 0) for s in res.get("servers") or []),
                        "misses": sum(s.get("fetch", {}).get("misses", 0) for s in res.get("servers") or [])},
            "searches": {"stored": res.get("searches", 0),
                         "hits": sum(s.get("search", {}).get("hits", 0) for s in res.get("servers") or []),
                         "misses": sum(s.get("search", {}).get("misses", 0) for s in res.get("servers") or [])},
            "verdicts": {"stored": res.get("verdicts", 0),
                         "hits": sum(s.get("verify", {}).get("hits", 0) for s in res.get("servers") or []),
                         "misses": sum(s.get("verify", {}).get("misses", 0) for s in res.get("servers") or []),
                         "servers": len(res.get("servers") or []),
                         "since": min((s.get("started", "") for s in res.get("servers") or []), default=None)},
            "verify": {"configured": bool(vr.get("configured")), "ok": bool(vr.get("ok")), "model": vr.get("model"), "host": vr.get("host"),
                       "ms": round(vr["secs"] * 1000) if vr.get("secs") is not None else None, "error": vr.get("error")},
            "unlockers": [{"provider": ur.get("provider"), "ok": not ur.get("problem"), "state": "up" if ur.get("ok") else "unused" if ur.get("ok") is None else "failed", "ms": round(ur["secs"] * 1000) if ur.get("secs") is not None else None,
                           "error": ur.get("error"), "checked": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(ur["at"])) if ur.get("at") else None} for ur in urs],
            "stages": [{"name": st.get("name"), "up": bool(st.get("up")), "ms": round(st["secs"] * 1000) if st.get("secs") is not None else None, "error": st.get("error")} for st in sts],
        }

    # ---- pull with the rescan (FH_TUI_PULL) ---------------------------

    def _pull_in_cycle(self) -> None:
        """On the scan thread, before the scan: the same pull as (u)pdate. The
        log pane hears of it only when something changed or failed; another
        container's lock on a shared checkout skips this cycle. A changed tui/
        then restarts the TUI (_after_update)."""
        out, ok = self._git_pull()
        text = "\n".join(out)
        if not ok and (PULL_BUSY in text or "multiple branches" in text or (".lock" in text and ("File exists" in text or "Unable to create" in text))):
            result = "skipped"   # another pull on this checkout; the next cycle pulls
        elif not ok:
            result = "failed"
        elif all(ln.startswith("Already up to date") or ln.startswith("Current branch") for ln in out):
            result = "unchanged"
        else:
            result = "changed"
        self._pull = {"enabled": True, "last_at": int(time.time()), "result": result}
        if result in ("changed", "failed"):
            self.call_from_thread(self._after_update, out, ok, True)

    # ---- (u)pdate: git pull, restart when the TUI itself changed ------------

    @staticmethod
    def _self_hash() -> str:
        h = hashlib.sha256()
        for f in (CTL_PATH, CTL_PATH.with_name("run.sh"), CTL_PATH.with_name("requirements.txt")):
            h.update(f.read_bytes() if f.is_file() else b"")
        return h.hexdigest()

    def action_update(self) -> None:
        if self._updating:
            return
        self._updating = True
        self._log().write_line("─── update: git pull ───")
        _background(self._update)

    def _check_self(self) -> None:
        """tui/ changed on disk (a pull, or a commit in this checkout): restart."""
        if not self.restart and not self._updating and self._self_hash() != self._loaded_hash:
            self._restart("TUI files changed — restarting")

    def _restart(self, why: str) -> None:
        self.restart = True
        self._log().write_line(f"    {why}")
        self.set_timer(0.8, self.exit)

    @staticmethod
    def _git_pull() -> tuple[list[str], bool]:
        """One pull at a time per checkout: two TUIs (e.g. two containers) may share one
        clone, and two pulls at once leave two merge lines in FETCH_HEAD ("Cannot
        rebase onto multiple branches"). The lock is a file in .git, so it works
        across containers on one host; the loser reports PULL_BUSY and skips."""
        try:
            with open(REPO_ROOT / ".git" / "fh-tui-pull.lock", "w") as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError:
                    return [PULL_BUSY], False
                r = subprocess.run(["git", "pull", "--rebase", "--autostash"], cwd=REPO_ROOT,
                                   capture_output=True, text=True, timeout=120, env={**os.environ, "LC_ALL": "C"})
                return (r.stdout + r.stderr).strip().splitlines() or ["(no output)"], r.returncode == 0
        except Exception as e:
            return [f"git pull failed: {e}"], False

    def _update(self) -> None:
        out, ok = self._git_pull()
        self.call_from_thread(self._after_update, out, ok, False)

    def _after_update(self, out: list[str], ok: bool, quiet: bool = False) -> None:
        """quiet: the pull came with the rescan, and something changed or failed."""
        self._updating = False
        log = self._log()
        if quiet:
            log.write_line("─── pull ───" if ok else "!! pull failed")
        log.write_lines([("    " if ok else "!! ") + ln for ln in out])
        if not ok:
            return
        # Against the files as LOADED, not as they were before the pull: in the
        # dev checkout the change arrives by commit, and the pull says "up to date".
        if self._self_hash() != self._loaded_hash:
            self._restart("TUI files changed — restarting")
        elif not quiet:
            log.write_line("    TUI unchanged (a changed server needs `npm run build` and an MCP reload)")
        if not quiet:
            self._start_scan()      # (u)pdate also refreshes the counts: a wiped or filled library shows at once, not at the next timer tick


if __name__ == "__main__":
    app = Ctl()
    app.run()
    if app.restart:
        # Same interpreter (the venv's), fresh process: Textual has restored the
        # terminal by now. run.sh is not re-run, so a changed requirements.txt
        # needs a manual restart.
        os.execv(sys.executable, [sys.executable, str(CTL_PATH)] + sys.argv[1:])
    # A quit: don't let Python's exit join the scan's check threads still in
    # flight (its ThreadPoolExecutor) -- the terminal is restored already.
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(0)
