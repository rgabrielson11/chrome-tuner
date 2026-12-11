"""Gap filler for chrome-tuner: records episodes that Sonarr is missing from
YouTube TV (on-demand first, DVR recording otherwise) and imports them.

Enabled with RECORDER=1. Meant for a dedicated tuner instance, so it never
competes with someone watching through Emby.

Every RECORDER_INTERVAL seconds:
  1. ask Sonarr for monitored episodes (series monitored too) that aired more
     than RECORDER_GRACE_HOURS ago and still have no file;
  2. find each series on YouTube TV (search, cached), optionally add it to the
     library so future airings get recorded, and match episodes by title
     (standard series) or air date (daily series);
  3. play each match in the tuner browser and capture it in real time. During
     on-demand ad breaks writing pauses, so on-demand captures are ad-free
     (DVR recordings keep their broadcast commercials);
  4. join the segments into an .mkv in RECORDER_DIR and tell Sonarr to import
     it as that exact episode (ManualImport, move).
"""
import asyncio
import difflib
import json
import logging
import os
import re
import shutil
import time
import unicodedata
from collections import deque
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import aiohttp

log = logging.getLogger("tuner")

ENABLED = os.environ.get("RECORDER", "").lower() in ("1", "true", "yes", "on")
SONARR_URL = os.environ.get("SONARR_URL", "").rstrip("/")
SONARR_API_KEY = os.environ.get("SONARR_API_KEY", "")
CONFIG_DIR = Path(os.environ.get("CONFIG_DIR", "/config"))
OUT_DIR = Path(os.environ.get("RECORDER_DIR", "/recordings"))
SONARR_DIR = (os.environ.get("RECORDER_SONARR_DIR") or str(OUT_DIR)).rstrip("/")
GRACE_HOURS = float(os.environ.get("RECORDER_GRACE_HOURS", "24"))
INTERVAL = float(os.environ.get("RECORDER_INTERVAL", "1800"))
AUTO_ADD = os.environ.get("RECORDER_AUTO_ADD", "1").lower() in ("1", "true", "yes", "on")
PREFER = os.environ.get("RECORDER_PREFER", "vod").lower()          # vod | dvr
QUALITY_NAME = os.environ.get("RECORDER_QUALITY", "WEBRip-720p")
MAX_ATTEMPTS = int(os.environ.get("RECORDER_MAX_ATTEMPTS", "3"))
DAILY_HOURS = float(os.environ.get("RECORDER_DAILY_HOURS", "0") or 0)   # 0 = no daily cap
RETRY_HOURS = float(os.environ.get("RECORDER_RETRY_HOURS", "24"))  # after MAX_ATTEMPTS failures
UNMATCHED_HOURS = float(os.environ.get("RECORDER_UNMATCHED_HOURS", "24"))  # re-search a show not on YTTV
STATE_FILE = CONFIG_DIR / "recorder.json"
INDEX_TTL = 6 * 3600
MAX_SEASON_FETCHES = 400

# capture timing (seconds): chunks are judged DELAY after they arrive, so an ad
# detected a moment late can still be cut from what was already received
DELAY = 2.5
LEAD = 1.5      # skip this long after content (re)starts
TRAIL = 0.3     # and cut this long before it stops
POLL = 0.5
TS = 188

YTTV = "https://tv.youtube.com"


# ---------------------------------------------------------------- helpers
def txt(n):
    if isinstance(n, str):
        return n
    if not isinstance(n, dict):
        return ""
    return n.get("simpleText") or "".join(r.get("text", "") for r in n.get("runs", []))


def find_all(obj, key):
    """Every value stored under `key` anywhere in a JSON tree."""
    out = []
    stack = [obj]
    while stack:
        o = stack.pop()
        if isinstance(o, dict):
            for k, v in o.items():
                if k == key:
                    out.append(v)
                if isinstance(v, (dict, list)):
                    stack.append(v)
        elif isinstance(o, list):
            stack.extend(v for v in o if isinstance(v, (dict, list)))
    return out


def find_ordered(obj, key):
    """Like find_all, in document order (needed to pair season labels with sections)."""
    out = []

    def walk(o):
        if isinstance(o, dict):
            for k, v in o.items():
                if k == key:
                    out.append(v)
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)
    walk(obj)
    return out


def norm(s):
    s = unicodedata.normalize("NFKD", s or "")
    s = "".join(c for c in s if not unicodedata.combining(c)).lower()
    s = s.replace("&", " and ")
    s = re.sub(r"[^a-z0-9]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def strip_year(title):
    return re.sub(r"\s*\(\d{4}\)\s*$", "", title or "").strip()


GENERIC = re.compile(r"^(episode|chapter|part|show|program|tba|tbd)( \d+)?$")


def safe_name(s):
    s = re.sub(r'[\\/:*?"<>|]+', " ", s or "")
    return re.sub(r"\s+", " ", s).strip(" .")[:150] or "episode"


def mmss(s):
    """'21:45' or '1:02:03' -> seconds."""
    try:
        parts = [int(x) for x in s.split(":")]
    except (ValueError, AttributeError):
        return None
    sec = 0
    for p in parts:
        sec = sec * 60 + p
    return sec


# ---------------------------------------------------------------- YouTube TV parsing
LABEL_SE = re.compile(r"^S(\d+)\s*E(\d+)\s*[•·|-]\s*(.+)$")
LABEL_DATE = re.compile(r"^([A-Z][a-z]{2})\s+(\d{1,2})(?:,\s*(\d{4}))?\s*[•·]\s*(.*)$")
MONTHS = {m: i for i, m in enumerate(
    ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"], 1)}


def label_date(mon, day, year, today=None):
    """Month/day from a YouTube TV label -> date, picking the year that isn't in the future."""
    today = today or date.today()
    m = MONTHS.get(mon)
    if not m:
        return None
    try:
        if year:
            return date(int(year), m, int(day))
        d = date(today.year, m, int(day))
        if d > today + timedelta(days=1):
            d = date(today.year - 1, m, int(day))
        return d
    except ValueError:
        return None


def parse_versions(cv):
    out = []
    contents = ((cv.get("videoVersionList") or {}).get("unpluggedVideoVersionListRenderer") or {}).get("contents") or []
    for it in contents:
        r = it.get("unpluggedCompactVideoVersionRenderer")
        if not r or r.get("available") is False:
            continue
        we = ((r.get("navigationEndpoint") or {}).get("watchEndpoint")) or None
        if not we or not we.get("videoId"):
            continue
        badge = " ".join(txt((b.get("unpluggedTextBadgeRenderer") or {}).get("label"))
                         for b in r.get("versionBadges") or []).upper()
        out.append(_version(we, badge, txt(r.get("primaryText")), txt(r.get("secondaryText"))))
    if not out:
        we = ((cv.get("navigationEndpoint") or {}).get("watchEndpoint")) or None
        if we and we.get("videoId"):
            badge = txt(((cv.get("versionBadge") or {}).get("unpluggedTextBadgeRenderer") or {}).get("label")).upper()
            out.append(_version(we, badge, "", ""))
    return out


def _version(we, badge, primary, secondary):
    kind = "vod" if "VOD" in badge else "dvr" if "DVR" in badge else "live" if "LIVE" in badge else "other"
    m = re.search(r"(\d+)\s*min", secondary or "")
    return {"kind": kind, "videoId": we["videoId"], "params": we.get("params") or "",
            "playerParams": we.get("playerParams") or "", "minutes": int(m.group(1)) if m else None,
            "info": " | ".join(x for x in (primary, secondary) if x)}


def parse_episode(cv, today=None):
    label = txt(cv.get("primaryText") or cv.get("title"))
    ep = {"label": label, "title": label, "season": None, "episode": None, "date": None,
          "start": None, "length": None, "versions": parse_versions(cv)}
    if cv.get("startTimeSeconds"):
        try:
            ep["start"] = int(cv["startTimeSeconds"])
        except ValueError:
            pass
    badge = (cv.get("badge") or {}).get("unpluggedTextBadgeRenderer") or {}
    if badge.get("type") == "COUNTER":
        ep["length"] = mmss(txt(badge.get("label")))
    m = LABEL_SE.match(label)
    if m:
        ep["season"], ep["episode"], ep["title"] = int(m.group(1)), int(m.group(2)), m.group(3).strip()
    else:
        m = LABEL_DATE.match(label)
        if m:
            d = label_date(m.group(1), m.group(2), m.group(3), today)
            ep["date"] = d.isoformat() if d else None
            ep["title"] = m.group(4).strip()
    if ep["date"] is None and ep["start"]:
        ep["date"] = datetime.fromtimestamp(ep["start"]).date().isoformat()
    return ep


def parse_episodes(data, today=None):
    eps = []
    seen = set()
    for cv in find_ordered(data, "unpluggedCompactVideoRenderer"):
        ep = parse_episode(cv, today)
        if not ep["versions"]:
            continue
        key = tuple(v["videoId"] + v["params"] for v in ep["versions"])
        if key in seen:
            continue
        seen.add(key)
        eps.append(ep)
    return eps


def parse_show(data, today=None):
    """Show page browse response -> library state, episodes on the page, season continuations."""
    dvr = find_all(data, "dvrButtonRenderer")
    in_library = bool(dvr and dvr[0].get("dvrOn"))
    labels = [txt(d.get("label")) for d in find_ordered(data, "dropdownItemRenderer")]
    sections = find_ordered(data, "unpluggedSelectableSectionContentsRenderer")
    seasons = []
    if len(labels) == len(sections):
        for lab, sec in zip(labels, sections):
            conts = [c.get("continuation") for c in find_all(sec, "nextContinuationData") if c.get("continuation")]
            m = re.match(r"Season (\d+)$", lab)
            seasons.append({"label": lab, "number": int(m.group(1)) if m else None,
                            "continuation": conts[0] if conts else None,
                            "episodes": parse_episodes(sec, today)})
    title = ""
    hdr = find_all(data, "unpluggedContentDetailsHeaderRenderer")
    if hdr:
        title = txt(hdr[0].get("title"))
    return {"title": title, "in_library": in_library, "episodes": parse_episodes(data, today), "seasons": seasons}


def parse_search(data):
    """Search response -> [(title, browseId, is_onebox)] for shows."""
    out = []
    for r in find_all(data, "unpluggedSearchOneboxRenderer"):
        bid = _browse_id(r)
        if bid:
            out.append((txt(r.get("title") or r.get("primaryText")), bid, True))
    for r in find_all(data, "unpluggedBrowseItemRenderer"):
        if r.get("contentType") not in (None, "SHOW"):
            continue
        bid = _browse_id(r)
        if bid:
            out.append((txt(r.get("primaryText")), bid, False))
    return out


def _browse_id(r):
    for be in find_all(r, "browseEndpoint"):
        bid = be.get("browseId") or ""
        if bid.startswith("UC"):
            return bid
    return None


# ---------------------------------------------------------------- matching
def series_titles(series):
    names = {series.get("title") or "", strip_year(series.get("title")), series.get("sortTitle") or ""}
    for a in series.get("alternateTitles") or []:
        names.add(a.get("title") or "")
        names.add(strip_year(a.get("title")))
    return {norm(n) for n in names if norm(n)}


def pick_show(series, results):
    want = series_titles(series)
    for title, bid, _ in sorted(results, key=lambda r: not r[2]):
        if norm(title) in want or norm(strip_year(title)) in want:
            return bid
    return None


def match_episode(ep, series, entries):
    """Best YouTube TV entry for a Sonarr episode, or None."""
    if series.get("seriesType") == "daily":
        want = ep.get("airDate")
        hits = [e for e in entries if want and e.get("date") == want]
        return hits[0] if hits else None
    title = norm(ep.get("title"))
    if not title or GENERIC.match(title):
        hits = [e for e in entries
                if e.get("season") == ep.get("seasonNumber") and e.get("episode") == ep.get("episodeNumber")]
        return hits[0] if len(hits) == 1 else None
    best, score = None, 0.0
    for e in entries:
        t = norm(e.get("title"))
        if not t:
            continue
        s = 1.0 if t == title else difflib.SequenceMatcher(None, t, title).ratio()
        if s > score:
            best, score = e, s
    if best and (score == 1.0 or (score >= 0.92 and len(title) >= 10)):
        return best
    return None


def pick_version(entry, prefer=PREFER):
    order = ["vod", "dvr"] if prefer != "dvr" else ["dvr", "vod"]
    for kind in order:
        for v in entry["versions"]:
            if v["kind"] == kind:
                return v
    return None


def watch_url(v):
    q = []
    if v.get("playerParams"):
        q.append(f"vpp={v['playerParams']}")
    if v.get("params"):
        q.append(f"vp={v['params']}")
    return f"{YTTV}/watch/{v['videoId']}" + ("?" + "&".join(q) if q else "")


def ep_code(series, ep):
    if series.get("seriesType") == "daily":
        return ep.get("airDate") or f"S{ep['seasonNumber']:02d}E{ep['episodeNumber']:02d}"
    return f"S{ep['seasonNumber']:02d}E{ep['episodeNumber']:02d}"


def estimate_seconds(entry, version):
    """Expected tuner time for a capture: runtime, plus ad breaks for on-demand."""
    length = (entry or {}).get("length") or ((version.get("minutes") or 30) * 60)
    return length * (1.3 if version.get("kind") == "vod" else 1.0)


def cap_allows(used, estimate, cap_hours=None):
    """True if a capture of `estimate` seconds fits in today's cap (cap 0 = unlimited)."""
    cap = DAILY_HOURS if cap_hours is None else cap_hours
    return cap <= 0 or used + estimate <= cap * 3600


# ---------------------------------------------------------------- capture timeline
class Timeline:
    """Intervals (monotonic time) during which the page showed the wanted content.
    A chunk that arrived at time t is kept if it falls inside one of them, trimmed
    by LEAD at the start and TRAIL at the end."""

    def __init__(self):
        self.spans = []           # [start, end|None]

    def mark(self, ok, now):
        open_ = self.spans and self.spans[-1][1] is None
        if ok and not open_:
            self.spans.append([now, None])
        elif not ok and open_:
            self.spans[-1][1] = now

    def keep(self, t):
        for s, e in reversed(self.spans):
            if t < s + LEAD:
                continue
            if e is None or t <= e - TRAIL:
                return True
        return False

    def content_seconds(self, now):
        return sum(max(0.0, (e if e is not None else now) - TRAIL - s - LEAD) for s, e in self.spans)


class SegmentWriter:
    """Writes kept TS packets to numbered segment files, starting a new segment
    after every gap (ad break, stall)."""

    def __init__(self, workdir):
        self.dir = workdir
        self.files = []
        self.fh = None
        self.carry = b""
        self.bytes = 0
        self.synced = False

    def feed(self, data, keep):
        data = self.carry + data
        if not self.synced:                 # joined mid-stream: find the TS packet boundary
            for i in range(min(len(data) - 2 * TS, TS)):
                if data[i] == 0x47 and data[i + TS] == 0x47 and data[i + 2 * TS] == 0x47:
                    data = data[i:]
                    self.synced = True
                    break
            else:
                self.carry = data[-3 * TS:]
                return
        n = len(data) // TS * TS
        self.carry = data[n:]
        data = data[:n]
        if not data:
            return
        if keep:
            if self.fh is None:
                p = self.dir / f"seg{len(self.files):03d}.ts"
                self.fh = open(p, "wb")
                self.files.append(p)
            self.fh.write(data)
            self.bytes += len(data)
        elif self.fh is not None:
            self.fh.close()
            self.fh = None

    def close(self):
        if self.fh:
            self.fh.close()
            self.fh = None


JS_STATE = r"""
() => {
  const p = document.getElementById('movie_player');
  if (!p || !p.getProgressState) return null;
  const s = p.getProgressState(), v = (p.getVideoData && p.getVideoData()) || {};
  return {vid: v.video_id || null, title: v.title || '', isLive: !!v.isLive,
          pt: p.getPresentingPlayerType ? p.getPresentingPlayerType() : 1,
          ad: p.classList.contains('ad-showing') || p.classList.contains('ad-interrupting'),
          state: p.getPlayerState(), cur: s.current, dur: p.getDuration(),
          sS: s.seekableStart, sE: s.seekableEnd,
          fs: !!document.fullscreenElement || !!document.querySelector('[data-tuner-fill]')};
}
"""

JS_INNERTUBE = r"""
async ([endpoint, body]) => {
  const cfg = (k) => (window.ytcfg && ytcfg.get(k));
  const ctx = cfg('INNERTUBE_CONTEXT');
  if (!ctx) return {status: 0, error: 'no ytcfg'};
  const sapisid = (document.cookie.match(/(?:^|; )(?:__Secure-3PAPISID|SAPISID)=([^;]+)/) || [])[1];
  if (!sapisid) return {status: 0, error: 'not signed in'};
  const ts = Math.floor(Date.now() / 1000);
  const buf = await crypto.subtle.digest('SHA-1', new TextEncoder().encode(`${ts} ${sapisid} ${location.origin}`));
  const hash = [...new Uint8Array(buf)].map(b => b.toString(16).padStart(2, '0')).join('');
  const r = await fetch(`/youtubei/v1/${endpoint}?alt=json&key=${cfg('INNERTUBE_API_KEY')}`, {
    method: 'POST', credentials: 'include',
    headers: {'Content-Type': 'application/json', 'Authorization': `SAPISIDHASH ${ts}_${hash}`,
              'X-Origin': location.origin, 'X-Goog-AuthUser': '0',
              'X-YouTube-Client-Name': String(cfg('INNERTUBE_CONTEXT_CLIENT_NAME') || 41),
              'X-YouTube-Client-Version': cfg('INNERTUBE_CONTEXT_CLIENT_VERSION') || ''},
    body: JSON.stringify(Object.assign({context: ctx}, body))});
  let data = null;
  try { data = await r.json(); } catch (e) {}
  return {status: r.status, data};
}
"""


# ---------------------------------------------------------------- Sonarr
class Sonarr:
    def __init__(self):
        self.headers = {"X-Api-Key": SONARR_API_KEY}
        self._quality = None

    async def _req(self, method, path, **kw):
        async with aiohttp.ClientSession(headers=self.headers, timeout=aiohttp.ClientTimeout(total=60)) as s:
            async with s.request(method, f"{SONARR_URL}/api/v3{path}", **kw) as r:
                if r.status >= 400:
                    raise RuntimeError(f"Sonarr {method} {path}: HTTP {r.status} {(await r.text())[:200]}")
                return await r.json()

    async def missing(self):
        out, page = [], 1
        while True:
            d = await self._req("GET", "/wanted/missing", params={
                "page": page, "pageSize": 500, "monitored": "true", "includeSeries": "true",
                "sortKey": "episodes.airDateUtc", "sortDirection": "descending"})
            out += d.get("records") or []
            if page * 500 >= d.get("totalRecords", 0):
                break
            page += 1
        cutoff = datetime.now(timezone.utc) - timedelta(hours=GRACE_HOURS)
        res = []
        for e in out:
            s = e.get("series") or {}
            if not (e.get("monitored") and s.get("monitored")) or e.get("hasFile"):
                continue
            try:
                aired = datetime.fromisoformat(e["airDateUtc"].replace("Z", "+00:00"))
            except (KeyError, ValueError):
                continue
            if aired <= cutoff:
                res.append(e)
        return res

    async def episode(self, eid):
        return await self._req("GET", f"/episode/{eid}")

    async def quality(self):
        if self._quality is None:
            defs = await self._req("GET", "/qualitydefinition")
            q = next((d["quality"] for d in defs if d["quality"]["name"].lower() == QUALITY_NAME.lower()), None)
            self._quality = q or next(d["quality"] for d in defs if d["quality"]["name"] == "WEBRip-720p")
        return self._quality

    async def import_file(self, path, series_id, episode_id):
        q = await self.quality()
        cmd = await self._req("POST", "/command", json={
            "name": "ManualImport", "importMode": "move",
            "files": [{"path": path, "seriesId": series_id, "episodeIds": [episode_id],
                       "quality": {"quality": q, "revision": {"version": 1, "real": 0, "isRepack": False}},
                       "languages": [{"id": 1, "name": "English"}], "releaseGroup": "YTTV",
                       "indexerFlags": 0, "releaseType": "singleEpisode"}]})
        for _ in range(120):
            await asyncio.sleep(2)
            st = await self._req("GET", f"/command/{cmd['id']}")
            if st.get("status") in ("completed", "failed", "aborted", "cancelled", "orphaned"):
                break
        ep = await self.episode(episode_id)
        if not ep.get("hasFile"):
            raise RuntimeError(f"Sonarr did not import it (command {st.get('status')}: "
                               f"{st.get('message') or st.get('exception') or 'no message'})")
        return True


# ---------------------------------------------------------------- recorder
class Recorder:
    def __init__(self, tuner, browser, notifier):
        self.tuner = tuner
        self.browser = browser
        self.notifier = notifier
        self.sonarr = Sonarr()
        self.page = None
        self.index_cache = {}
        self.state = self._load()
        self.current = None
        self.last_scan = None
        self.last_error = None
        self.queue_len = 0
        self.capped = False
        self.task = None
        self.wake = asyncio.Event()

    # ------------------------------------------------ state
    def _load(self):
        try:
            d = json.loads(STATE_FILE.read_text())
        except Exception:  # noqa: BLE001
            d = {}
        d.setdefault("shows", {})
        d.setdefault("episodes", {})
        d.setdefault("history", [])
        d.setdefault("usage", {})
        return d

    def used_today(self):
        return self.state["usage"].get(date.today().isoformat(), 0.0)

    def _add_usage(self, secs):
        today = date.today().isoformat()
        u = self.state["usage"]
        u[today] = u.get(today, 0.0) + secs
        keep = sorted(u)[-14:]
        self.state["usage"] = {k: u[k] for k in keep}

    def _save(self):
        try:
            tmp = STATE_FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.state, indent=1))
            tmp.replace(STATE_FILE)
        except Exception as e:  # noqa: BLE001
            log.warning("recorder: could not save state: %s", e)

    def _history(self, **kw):
        kw["time"] = datetime.now().isoformat(timespec="seconds")
        self.state["history"] = ([kw] + self.state["history"])[:100]
        self._save()

    def status(self):
        eps = self.state["episodes"]
        return {
            "enabled": True,
            "current": self.current,
            "queue": self.queue_len,
            "last_scan": self.last_scan,
            "last_error": self.last_error,
            "recorded": sum(1 for e in eps.values() if e.get("result") == "imported"),
            "failed": sum(1 for e in eps.values() if e.get("result") == "failed"),
            "today_hours": round(self.used_today() / 3600, 2),
            "daily_cap_hours": DAILY_HOURS,
            "capped": self.capped,
            "shows": {k: {"title": v.get("title"), "found": bool(v.get("browseId")), "added": v.get("added")}
                      for k, v in self.state["shows"].items()},
            "history": self.state["history"][:20],
        }

    def start(self):
        if not (SONARR_URL and SONARR_API_KEY):
            log.error("recorder: SONARR_URL and SONARR_API_KEY are required - recorder disabled")
            return
        OUT_DIR.mkdir(parents=True, exist_ok=True)
        log.info("recorder: on (grace %gh, scan every %gs, prefer %s, auto-add %s, daily cap %s, output %s -> Sonarr %s)",
                 GRACE_HOURS, INTERVAL, PREFER, AUTO_ADD, f"{DAILY_HOURS:g}h" if DAILY_HOURS > 0 else "none",
                 OUT_DIR, SONARR_DIR)
        self.task = asyncio.create_task(self._loop())

    def trigger(self):
        self.wake.set()

    # ------------------------------------------------ YouTube TV access
    async def _api_page(self):
        if self.page is not None and not self.page.is_closed():
            return self.page
        await self.browser.ensure()
        if not self.tuner.clients:
            self.browser.auto_close_popups = False   # else the new tab is closed as a popup
        ctx = self.browser.browser.contexts[0]
        before = set(ctx.pages)
        cdp = await self.browser.browser.new_browser_cdp_session()
        await cdp.send("Target.createTarget", {"url": "about:blank", "background": True})
        page = None
        for _ in range(25):
            new = [p for p in ctx.pages if p not in before]
            if new:
                page = new[0]
                break
            await asyncio.sleep(0.2)
        if page is None:
            raise RuntimeError("could not open a background tab")
        self.browser.guide_pages.add(page)       # keeps it out of capture and popup closing
        await page.goto(f"{YTTV}/library", wait_until="domcontentloaded", timeout=45000)
        for _ in range(40):
            if await page.evaluate("() => !!(window.ytcfg && ytcfg.get('INNERTUBE_CONTEXT'))"):
                break
            await asyncio.sleep(0.5)
        self.page = page
        return page

    async def _close_page(self):
        if self.page is not None:
            self.browser.guide_pages.discard(self.page)
            try:
                await self.page.close()
            except Exception:  # noqa: BLE001
                pass
        self.page = None

    async def call(self, endpoint, body):
        for attempt in range(2):
            try:
                page = await self._api_page()
                r = await asyncio.wait_for(page.evaluate(JS_INNERTUBE, [endpoint, body]), 45)
            except Exception as e:  # noqa: BLE001
                await self._close_page()
                if attempt:
                    raise RuntimeError(f"YouTube TV {endpoint}: {str(e).splitlines()[0]}") from None
                continue
            if r.get("status") == 200 and r.get("data") is not None:
                return r["data"]
            if r.get("error") == "not signed in":
                raise RuntimeError("YouTube TV: not signed in in the tuner browser")
            await self._close_page()
            if attempt:
                raise RuntimeError(f"YouTube TV {endpoint}: HTTP {r.get('status')} {r.get('error') or ''}")
        return None

    async def find_show(self, series):
        sid = str(series["id"])
        st = self.state["shows"].get(sid)
        if st and st.get("browseId"):
            return st["browseId"]
        if st and time.time() - st.get("checked", 0) < UNMATCHED_HOURS * 3600:
            return None
        bid = None
        for q in dict.fromkeys([strip_year(series["title"]), series["title"]]):
            data = await self.call("search", {"query": q})
            bid = pick_show(series, parse_search(data))
            if bid:
                break
        self.state["shows"][sid] = {"title": series["title"], "browseId": bid, "checked": time.time(),
                                    "added": (st or {}).get("added", False)}
        self._save()
        log.info("recorder: %s -> %s", series["title"], bid or "not on YouTube TV")
        return bid

    async def show_index(self, bid, wanted_seasons, need_all):
        """Episodes of a show: the show page plus season lists (cached)."""
        now = time.time()
        c = self.index_cache.get(bid)
        if not c or now - c["t"] > INDEX_TTL:
            show = parse_show(await self.call("browse", {"browseId": bid}))
            c = {"t": now, "show": show, "episodes": list(show["episodes"]), "loaded": set()}
            for s in show["seasons"]:
                if s["episodes"]:
                    c["episodes"] += s["episodes"]
                    c["loaded"].add(s["label"])
            self.index_cache[bid] = c
        seasons = [s for s in c["show"]["seasons"] if s["label"] not in c["loaded"] and s["continuation"]]
        first = [s for s in seasons if s["number"] in wanted_seasons]
        rest = [s for s in reversed(seasons) if s not in first] if need_all else []
        for s in (first + rest)[:MAX_SEASON_FETCHES]:
            if s["label"] in c["loaded"]:
                continue
            cont, pages = s["continuation"], 0
            while cont and pages < 10:
                data = await self.call("browse", {"continuation": cont})
                c["episodes"] += parse_episodes(data)
                nxt = [x.get("continuation") for x in find_all(data, "nextContinuationData") if x.get("continuation")]
                cont = nxt[0] if nxt and nxt[0] != cont else None
                pages += 1
            c["loaded"].add(s["label"])
        return c

    async def add_to_library(self, bid, title):
        page = await self._api_page()
        try:
            await page.goto(f"{YTTV}/browse/{bid}", wait_until="domcontentloaded", timeout=45000)
            btn = page.locator('[aria-label="Add to library"]').first
            for _ in range(20):
                if await btn.count() or await page.locator('[aria-label^="Added to library"]').count():
                    break
                await asyncio.sleep(0.5)
            if await btn.count():
                await btn.click(timeout=10000)
                await asyncio.sleep(3)
            ok = await page.locator('[aria-label^="Added to library"]').count() > 0
        finally:
            await self._close_page()
        if ok:
            log.info("recorder: added %s to the YouTube TV library", title)
            self.index_cache.pop(bid, None)
        else:
            log.warning("recorder: could not add %s to the YouTube TV library", title)
        return ok

    # ------------------------------------------------ scanning
    async def scan(self):
        missing = await self.sonarr.missing()
        by_series = {}
        for e in missing:
            by_series.setdefault(e["seriesId"], []).append(e)
        jobs = []
        now = time.time()
        for sid, eps in by_series.items():
            series = eps[0]["series"]
            series.setdefault("id", sid)
            todo = []
            for e in eps:
                st = self.state["episodes"].get(str(e["id"]), {})
                if st.get("attempts", 0) >= MAX_ATTEMPTS and now - st.get("last", 0) < RETRY_HOURS * 3600:
                    continue
                todo.append(e)
            if not todo:
                continue
            try:
                bid = await self.find_show(series)
                if not bid:
                    continue
                idx = await self.show_index(bid, {e["seasonNumber"] for e in todo}, need_all=False)
                matches = {e["id"]: match_episode(e, series, idx["episodes"]) for e in todo}
                if not all(matches.values()) and idx["show"]["seasons"]:
                    idx = await self.show_index(bid, set(), need_all=True)
                    matches = {e["id"]: matches[e["id"]] or match_episode(e, series, idx["episodes"]) for e in todo}
                show_st = self.state["shows"][str(sid)]
                if AUTO_ADD and not idx["show"]["in_library"] and not show_st.get("added") \
                        and series.get("status") == "continuing":
                    show_st["added"] = await self.add_to_library(bid, series["title"])
                    show_st["added_at"] = datetime.now().isoformat(timespec="seconds")
                    self._save()
                elif idx["show"]["in_library"] and not show_st.get("added"):
                    show_st["added"] = True
                    self._save()
                for e in todo:
                    m = matches.get(e["id"])
                    v = pick_version(m) if m else None
                    if v:
                        jobs.append((e, series, m, v))
            except Exception as ex:  # noqa: BLE001
                log.warning("recorder: %s: %s", series.get("title"), ex)
                self.last_error = f"{series.get('title')}: {ex}"
        jobs.sort(key=lambda j: j[0].get("airDateUtc") or "", reverse=True)
        return jobs

    async def _loop(self):
        await asyncio.sleep(30)
        while True:
            try:
                jobs = await self.scan()
                self.last_scan = datetime.now().isoformat(timespec="seconds")
                self.queue_len = len(jobs)
                log.info("recorder: scan done, %d episode(s) to record", len(jobs))
                self.capped = False
                for i, job in enumerate(jobs):
                    self.queue_len = len(jobs) - i
                    est = estimate_seconds(job[2], job[3])
                    if not cap_allows(self.used_today(), est):
                        self.capped = True
                        log.info("recorder: daily cap reached (%.1f of %g h used) - %d episode(s) wait for tomorrow",
                                 self.used_today() / 3600, DAILY_HOURS, len(jobs) - i)
                        break
                    await self.record(*job)
                else:
                    self.queue_len = 0
            except Exception as e:  # noqa: BLE001
                self.last_error = str(e)
                log.warning("recorder: %s", e)
                await self.notifier.send(f"Recorder: {e}"[:300], key="recorder-scan", priority=0)
            finally:
                await self._close_page()
            self.wake.clear()
            try:
                await asyncio.wait_for(self.wake.wait(), INTERVAL)
            except asyncio.TimeoutError:
                pass

    # ------------------------------------------------ recording
    async def record(self, ep, series, entry, version):
        eid = str(ep["id"])
        name = f"{series['title']} {ep_code(series, ep)} - {ep.get('title') or ''}".strip(" -")
        try:
            fresh = await self.sonarr.episode(ep["id"])
            if fresh.get("hasFile") or not fresh.get("monitored"):
                return
        except Exception as e:  # noqa: BLE001
            log.warning("recorder: Sonarr check for %s: %s", name, e)
            return
        if self.tuner.clients:
            log.info("recorder: tuner in use - skipping %s for now", name)
            return
        st = self.state["episodes"].setdefault(eid, {"attempts": 0})
        st.update(attempts=st.get("attempts", 0) + 1, last=time.time(), name=name, kind=version["kind"])
        self._save()
        self.current = {"episode": name, "version": version["kind"], "started": datetime.now().isoformat(timespec="seconds")}
        log.info("recorder: recording %s (%s, %s)", name, version["kind"], watch_url(version))
        work = OUT_DIR / ".work" / eid
        shutil.rmtree(work, ignore_errors=True)
        work.mkdir(parents=True, exist_ok=True)
        started = time.monotonic()
        try:
            try:
                secs, expected = await self.capture(version, work, name)
            finally:
                self._add_usage(time.monotonic() - started)     # tuner time counts, success or not
            final = OUT_DIR / (safe_name(f"{series['title']} - {ep_code(series, ep)} - {ep.get('title') or ''}")
                               + f" [YTTV {version['kind'].upper()}].mkv")
            await self.join(work, final)
            await self.sonarr.import_file(f"{SONARR_DIR}/{final.name}", ep["seriesId"], ep["id"])
            st.update(result="imported", note=f"{int(secs // 60)} min from {version['kind']}")
            self._history(episode=name, result="imported", version=version["kind"], minutes=round(secs / 60, 1))
            log.info("recorder: imported %s (%.1f of %.1f min)", name, secs / 60, expected / 60)
            if final.exists():
                final.unlink()
        except Exception as e:  # noqa: BLE001
            msg = str(e).splitlines()[0] if str(e) else type(e).__name__
            st.update(result="failed", note=msg)
            self._history(episode=name, result="failed", version=version["kind"], error=msg)
            log.warning("recorder: %s failed: %s", name, msg)
            if st["attempts"] >= MAX_ATTEMPTS:
                await self.notifier.send(f"Recorder gave up on {name} after {st['attempts']} tries: {msg}"[:300],
                                         key=f"rec-{eid}")
        finally:
            self.current = None
            self._save()
            shutil.rmtree(work, ignore_errors=True)

    async def capture(self, version, work, name):
        """Play the recording in the tuner browser and write its content to segments.
        Returns (content seconds captured, expected seconds)."""
        url = watch_url(version)
        ch = {"number": f"rec{version['videoId']}{int(time.time())}", "name": f"Recording {name}",
              "url": url, "click": []}
        q = await self.tuner.attach(ch)
        timeline = Timeline()
        writer = SegmentWriter(work)
        pending = deque()
        done = asyncio.Event()
        reason = {"err": None}

        async def pump():
            while not done.is_set():
                try:
                    chunk = await asyncio.wait_for(q.get(), 1.0)
                except asyncio.TimeoutError:
                    chunk = b""
                if chunk is None:
                    reason["err"] = reason["err"] or "encoder stopped"
                    done.set()
                    break
                now = time.monotonic()
                if chunk:
                    pending.append((now, chunk))
                while pending and pending[0][0] < now - DELAY:
                    t, data = pending.popleft()
                    writer.feed(data, timeline.keep(t))

        pumper = asyncio.create_task(pump())
        started = time.monotonic()
        expected = None
        begun = False
        last_pos, last_move, nudges = None, time.monotonic(), 0
        not_ok_since = time.monotonic()
        is_dvr = version["kind"] == "dvr"
        limit = 4 * 3600
        try:
            while not done.is_set():
                await asyncio.sleep(POLL)
                now = time.monotonic()
                if now - started > limit:
                    raise RuntimeError("took too long")
                try:
                    page = await self.browser.ensure()
                    s = await asyncio.wait_for(page.evaluate(JS_STATE), 4)
                except Exception:  # noqa: BLE001
                    s = None
                if s is None:
                    timeline.mark(False, now)
                    if now - not_ok_since > 300:
                        raise RuntimeError("player never appeared")
                    continue
                same = s["vid"] == version["videoId"]
                if begun and not same and not s["ad"]:
                    break                                # autoplay moved on: the recording ended
                content = same and s["pt"] == 1 and not s["ad"]
                if content and not begun:
                    start = s["sS"] if is_dvr else 0.0
                    if s["cur"] - start > 3:
                        await page.evaluate(f"() => document.getElementById('movie_player').seekTo({start}, true)")
                        await asyncio.sleep(2)
                        continue
                    expected = (s["sE"] - s["sS"]) if is_dvr else s["dur"]
                    if not expected or expected < 60:
                        continue
                    limit = (now - started) + expected * 1.6 + 900
                    begun = True
                    log.info("recorder: content started (%.1f min expected)", expected / 60)
                if not begun:
                    if now - not_ok_since > 300:
                        raise RuntimeError("content never started")
                    continue
                pos = (s["cur"] - s["sS"]) if is_dvr else s["cur"]
                ended = s["state"] == 0 or (content and pos >= expected - 0.7)
                ok = content and s["state"] == 1 and s["fs"] and not ended
                if content and last_pos is not None and pos < last_pos - 5:
                    # went backwards (page reloaded / player restarted): resume where we were
                    ok = False
                    target = (s["sS"] if is_dvr else 0.0) + last_pos
                    await page.evaluate(f"() => document.getElementById('movie_player').seekTo({target}, true)")
                    log.info("recorder: resuming at %ds", int(last_pos))
                timeline.mark(ok, now)
                if ok:
                    not_ok_since = now
                    if last_pos is None or abs(pos - last_pos) > 0.2:
                        last_pos, last_move, nudges = pos, now, 0
                    else:
                        frozen = now - last_move
                        if frozen > 20 and nudges == 0:
                            nudges = 1
                            await page.evaluate("() => document.getElementById('movie_player').playVideo()")
                        elif frozen > 40 and nudges == 1:
                            nudges = 2                   # e.g. an ad break that never loaded
                            log.info("recorder: stuck at %ds - seeking past it", int(pos))
                            await page.evaluate(
                                f"() => document.getElementById('movie_player').seekTo({s['cur'] + 1.5}, true)")
                        elif frozen > 70 and nudges == 2:
                            nudges = 3
                            log.info("recorder: still stuck at %ds - reloading the page", int(pos))
                            timeline.mark(False, now)
                            await page.goto(url, wait_until="domcontentloaded", timeout=45000)
                        elif frozen > 240:
                            raise RuntimeError(f"playback stalled at {int(pos)}s")
                else:
                    if content and s["state"] == 2:          # paused (e.g. still-watching prompt)
                        await page.evaluate("() => document.getElementById('movie_player').playVideo()")
                    if now - not_ok_since > 300:
                        raise RuntimeError("no content for 5 minutes")
                if ended:
                    break
            timeline.mark(False, time.monotonic())
            await asyncio.sleep(DELAY + 0.5)             # let the last kept chunks drain
        finally:
            done.set()
            await asyncio.gather(pumper, return_exceptions=True)
            writer.close()
            self.tuner.detach(q)
        if reason["err"]:
            raise RuntimeError(reason["err"])
        secs = timeline.content_seconds(time.monotonic())
        if not expected:
            raise RuntimeError("content never started")
        if secs < expected * 0.93:
            raise RuntimeError(f"only {secs / 60:.1f} of {expected / 60:.1f} min captured")
        if not writer.files:
            raise RuntimeError("nothing written")
        return secs, expected

    async def join(self, work, final):
        segs = sorted(work.glob("seg*.ts"))
        lst = work / "list.txt"
        lst.write_text("".join(f"file '{p.name}'\n" for p in segs))
        cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
               "-fflags", "+genpts+discardcorrupt", "-f", "concat", "-safe", "0", "-i", str(lst),
               "-map", "0:v:0", "-map", "0:a:0", "-c", "copy", "-avoid_negative_ts", "make_zero",
               "-metadata", "comment=Captured from YouTube TV by chrome-tuner", str(final)]
        proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.DEVNULL,
                                                    stderr=asyncio.subprocess.PIPE, cwd=str(work))
        _, err = await proc.communicate()
        if proc.returncode != 0 or not final.exists() or final.stat().st_size < 1_000_000:
            raise RuntimeError(f"joining segments failed: {err.decode(errors='replace')[-200:].strip()}")
        os.chmod(final, 0o666)
