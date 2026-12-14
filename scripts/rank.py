#!/usr/bin/env python3
"""Rebuild rankings and site/data JSON from collected snapshots.

Reads data/snapshots/*.json, groups by Beijing (Asia/Shanghai) calendar day
(last run of the day = "close"), computes the 11 boards per docs/03-ranking.md,
and writes:

  site/data/index.json
  site/data/days/YYYY-MM-DD.json
  site/data/months/YYYY-MM.json
  site/data/years/YYYY.json
  site/data/langs/<slug>.json    — latest-day boards re-ranked per language
  site/langs/<slug>.html         — static per-language board pages (day view)
  site/index.html                — latest landing board SSR'd into #listWrap
  site/feed.xml                  — Atom: latest day's debut + daily tops
  site/sitemap.xml, site/robots.txt

Usage:
  python scripts/rank.py [--site-base URL]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sys
import time
import urllib.parse
import urllib.request
from bisect import bisect_left, bisect_right
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
SNAP_DIR = DATA_DIR / "snapshots"
REPOS_DIR = DATA_DIR / "repos"
SITE_DIR = ROOT / "site"
SITE_DATA = SITE_DIR / "data"
SHARDS_DIR = ROOT / "site-shards"
SHARDS_FILE = DATA_DIR / "repo_shards.json"

BEIJING = timezone(timedelta(hours=8))
UTC = timezone.utc

# snapshot tuple indexes (data/snapshots format; 11-column rows predate the
# 16-column format — use _col() for indexes >10)
I_NAME, I_STARS, I_FORKS, I_WATCHERS, I_ISSUES, I_PRS, I_RELEASES = range(7)
I_CREATED, I_LANG, I_IS_FORK, I_IS_ARCH = 7, 8, 9, 10
I_ISSUES_OPEN, I_ISSUES_CLOSED, I_PRS_OPEN, I_PRS_CLOSED, I_PRS_MERGED = 11, 12, 13, 14, 15


def _col(row, i: int):
    """Safe column access for rows written before trailing fields existed."""
    return row[i] if len(row) > i else None

TOPN = 200          # precomputed per board; frontend filters then shows top 100
SERIES_DAYS = 30    # sparkline points
STALE_GRACE_DAYS = 14
NOMINAL = {"daily": 1, "weekly": 7, "monthly": 30}
GROWTH_BOARDS = ["daily", "weekly", "monthly"]
RATE_BOARDS = ["daily_rate", "weekly_rate", "monthly_rate"]
# metric dimension boards: daily growth on non-star counters (data since day 1)
METRIC_BOARDS = {"daily_forks": I_FORKS, "daily_watchers": I_WATCHERS}
ALL_BOARDS = ["new", "debut", "daily", "daily_rate", "weekly", "weekly_rate",
              "monthly", "monthly_rate", "total",
              "daily_forks", "daily_watchers"]
NEW_WINDOW_DAYS = 90
NEW_MIN_STARS = 20
GROWTH_MIN_STARS = 100
RATE_MIN_BASE = 50

DEFAULT_SITE_BASE = "https://zhuikan.com"

# ---------------- sharded deployment (docs/08) ----------------
# www = shell only; repo pages live on {lang}{shard}.zhuikan.com, tag pages on
# tag{shard}.zhuikan.com. Repo→shard assignment is sticky in data/repo_shards.json
# (committed to git by the workflow — reduce is the single writer).
HOST_DOMAIN = "zhuikan.com"
SHARD_CAP = 19000            # Pages ~20k-file cap minus headroom
TAG_SHARD = "tag1"
TEMPLATE_VER = 1             # bump when SSR/template structure changes → re-render all
REPO_LANGS = ("zh", "en")


def write_if_changed(path: Path, content: str) -> bool:
    """Write only when bytes differ — unchanged output stays byte-identical so
    wrangler's content-hash diff and git both see no churn."""
    try:
        if path.read_bytes() == content.encode("utf-8"):
            return False
    except OSError:
        pass
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return True


def compute_asset_v() -> str:
    """Version ?v= by asset *content* hash — unchanged assets keep a stable
    stamp so pages stay byte-identical between builds (was: fresh time.time()
    every run, which broke all content-diff caching)."""
    h = hashlib.sha256()
    assets = SITE_DIR / "assets"
    for f in sorted(assets.glob("*.*")) if assets.is_dir() else []:
        if f.suffix in (".js", ".css"):
            h.update(f.read_bytes())
    return h.hexdigest()[:8]


def load_shard_state() -> dict:
    """data/repo_shards.json — {active, shards:{id:{count,cap}}, repos:{name:rec}}."""
    try:
        j = json.loads(SHARDS_FILE.read_text(encoding="utf-8"))
        j.setdefault("active", "1")
        j.setdefault("shards", {})
        j.setdefault("repos", {})
        return j
    except Exception:
        return {"active": "1", "shards": {"1": {"count": 0, "cap": SHARD_CAP}},
                "repos": {}}


def shard_for(state: dict, name: str) -> str:
    """Sticky shard assignment — once a repo is placed it never migrates.
    New repos go to `active`; rolling over `cap` advances `active`."""
    rec = state["repos"].get(name)
    if rec is None:
        rec = {"shard": state["active"]}
        state["repos"][name] = rec
        cur = state["shards"].setdefault(
            state["active"], {"count": 0, "cap": SHARD_CAP})
        cur["count"] += 1
        if cur["count"] >= cur["cap"]:
            state["active"] = str(int(state["active"]) + 1)
            state["shards"].setdefault(
                state["active"], {"count": 0, "cap": SHARD_CAP})
    return rec["shard"]


def repo_url(name: str, shard: str, lang: str) -> str:
    return (f"https://{lang}{shard}.{HOST_DOMAIN}/repos/"
            f"{name.replace('/', '__')}")


def tag_url(slug: str) -> str:
    return f"https://{TAG_SHARD}.{HOST_DOMAIN}/tags/{slug}"


def log(msg: str) -> None:
    print(f"[rank {datetime.now(UTC).strftime('%H:%M:%S')}] {msg}", flush=True)


def parse_run_at(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def d(s: str) -> date:
    return date.fromisoformat(s)


# ------------------------------------------------------------------ loading --
def load_day_closes() -> tuple[dict[str, dict], dict[str, datetime]]:
    """Group snapshots by Beijing day; keep the latest run per day.

    Returns (day_close, run_at) where day_close[bdate] = {repo: tuple}.
    """
    by_day: dict[str, dict] = {}
    run_at: dict[str, datetime] = {}
    files = sorted(SNAP_DIR.glob("*.json")) if SNAP_DIR.exists() else []
    for f in files:
        try:
            j = json.loads(f.read_text(encoding="utf-8"))
        except Exception as e:
            log(f"[warn] skip unreadable snapshot {f.name}: {e}")
            continue
        try:
            rt = parse_run_at(j["run_at"])
        except Exception:
            continue
        bdate = rt.astimezone(BEIJING).date().isoformat()
        cur = by_day.get(bdate)
        if cur is None or rt > run_at[bdate]:
            by_day[bdate] = {t[0]: tuple(t) for t in j.get("repos", []) if isinstance(t, list)}
            run_at[bdate] = rt
    return by_day, run_at


def build_repo_index(day_close: dict[str, dict]) -> dict[str, tuple[list, list]]:
    """repo -> (sorted beijing days, [metric tuples]) — tuples shared, low memory."""
    idx: dict[str, tuple[list, list]] = {}
    for day in sorted(day_close):
        for name, tup in day_close[day].items():
            ent = idx.get(name)
            if ent is None:
                ent = idx[name] = ([], [])
            ent[0].append(day)
            ent[1].append(tup)
    return idx


def load_repo_meta() -> dict[str, dict]:
    meta: dict[str, dict] = {}
    if REPOS_DIR.exists():
        for f in REPOS_DIR.glob("*.json"):
            try:
                j = json.loads(f.read_text(encoding="utf-8"))
            except Exception:
                continue
            owner_name = f.stem
            owner, _, name = owner_name.partition("__")
            if owner and name:
                meta[f"{owner}/{name}"] = j
    return meta


# ------------------------------------------------------------------ helpers --
def closest_day(days: list[str], target: str, before: str | None = None) -> str | None:
    """Valid day closest to `target`; ties → earlier. Optionally require < before."""
    i = bisect_left(days, target)
    cands = []
    if i < len(days) and (before is None or days[i] < before):
        cands.append(days[i])
    if i - 1 >= 0 and (before is None or days[i - 1] < before):
        cands.append(days[i - 1])
    if not cands:
        return None
    td = d(target)
    return min(cands, key=lambda x: (abs((d(x) - td).days), x))


def board_base_day(days: list[str], day: str, nominal: int) -> tuple[str, int, bool]:
    """Return (base_day, window_days, approx_board)."""
    target = (d(day) - timedelta(days=nominal)).isoformat()
    base = closest_day(days, target, before=day)
    if base is None:
        base = days[0]
    window_days = (d(day) - d(base)).days
    return base, window_days, window_days < nominal


def repo_value_at(ridx: dict, name: str, day: str):
    """Latest (day, tuple) for repo with repo-day <= `day`."""
    ds, vs = ridx[name]
    end = bisect_right(ds, day) - 1
    if end < 0:
        return None
    return ds[end], vs[end]


def repo_base_near(ridx: dict, name: str, base_day: str, day: str):
    """Repo day closest to base_day, restricted to days < `day`.

    Returns (repo_base_day, tuple) or None if repo has no usable base.
    """
    ds, vs = ridx[name]
    i = bisect_left(ds, base_day)
    cands = []
    if i < len(ds) and ds[i] < day:
        cands.append(i)
    if i - 1 >= 0 and ds[i - 1] < day:
        cands.append(i - 1)
    if not cands:
        return None
    bd = d(base_day)
    j = min(cands, key=lambda k: (abs((d(ds[k]) - bd).days), ds[k]))
    return ds[j], vs[j]


def series_for(ridx: dict, name: str, day: str, n: int = SERIES_DAYS) -> list[int]:
    ds, vs = ridx[name]
    end = bisect_right(ds, day)
    start = max(0, end - n)
    return [int(v[I_STARS] or 0) for v in vs[start:end]]


# populated in main() once shard state is loaded — lets make_entry/_ssr_row
# stamp every board/search entry with its target shard host
SHARD_MAP: dict[str, str] = {}


def make_entry(name: str, rank: int, cur, meta: dict, *,
               growth=None, rate=None, approx=False, stale=False,
               series=None, tag_pages=None) -> dict:
    owner, _, repo = name.partition("/")
    m = meta.get(name) or {}
    det = m.get("detail") or {}
    topics = (m.get("topics") or [])[:6]
    tp = tag_pages or ()
    return {
        "rank": rank,
        "owner": owner,
        "name": repo,
        "full_name": name,
        "shard": SHARD_MAP.get(name, "1"),
        "description": m.get("description"),
        "avatar": det.get("avatar"),
        "homepage": m.get("homepage"),
        "topics": topics,
        "tag_pages": [s for s in (tag_slug(t) for t in topics) if s and s in tp],
        "language": cur[I_LANG],
        "stars": cur[I_STARS],
        "forks": cur[I_FORKS],
        "watchers": cur[I_WATCHERS],
        "issues": cur[I_ISSUES],
        "prs": cur[I_PRS],
        "releases": cur[I_RELEASES],
        "created_at": cur[I_CREATED],
        "growth": growth,
        "rate": rate,
        "approx": approx,
        "stale": stale,
        "series": series if series is not None else [],
    }


# ------------------------------------------------------------- repo pages --
def _esc(s) -> str:
    import html as _h
    return _h.escape(str(s or ""), quote=True)


def _plain(text: str, limit: int) -> str:
    text = re.sub(r"\[!\[[^\]]*\]\([^)]*\)\]\([^)]*\)", "", text or "")
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"<[^>]+>", "", text)
    return _esc(re.sub(r"[#*`>]", "", text).strip()[:limit])


# per-language SSR copy for repo detail pages — zh strings keep the existing
# mixed zh/en wording; en is a fresh translation (review before ship)
SSR_REPO_LABELS = {
    "zh": {"boards": "Boards", "dl": "下载：", "same": "TA的项目",
           "growth": {"day": "日增长", "week": "周增长", "month": "月增长"},
           "latest_release": "Latest release", "top_issues": "Top issues",
           "discussions": "Discussions", "comments_h": "评论",
           "comments": "comments", "pre": "Pre-release",
           "snapshot": "Snapshot", "license": "Data license",
           "created": "Created"},
    "en": {"boards": "Boards", "dl": "Download: ",
           "same": "More from this author",
           "growth": {"day": "Daily", "week": "Weekly", "month": "Monthly"},
           "latest_release": "Latest release", "top_issues": "Top issues",
           "discussions": "Discussions", "comments_h": "Comments",
           "comments": "comments", "pre": "Pre-release",
           "snapshot": "Snapshot", "license": "Data license",
           "created": "Created"},
}


def _ssr_repo(p: dict, lang: str, base: str) -> str:
    """Server-rendered repo detail HTML — readable by crawlers and no-JS
    clients, mirroring the layout repo.js produces (side card + info column,
    then all content sections; tabs aren't needed for crawlers).
    `lang` picks the SSR copy + link targets; `base` is the www origin."""
    L = SSR_REPO_LABELS[lang]
    m = p.get("metrics") or {}
    def num(v): return f"{int(v):,}" if isinstance(v, (int, float)) else "–"
    stat_icons = {"stars": "★", "forks": "⑂", "watchers": "👁", "prs": "⑃",
                  "issues": "●", "releases": "▤", "discussions": "◈"}
    stats = "".join(
        f'<span class="rp-stat" title="{k}">{stat_icons[k]} <b>{num(m[k])}</b></span>'
        for k in ("stars", "forks", "watchers", "prs", "issues", "releases")
        if m.get(k) is not None)
    _tag_pages = p.get("tag_pages") or frozenset()
    topics = "".join(
        (f'<a class="rp-topic" href="{tag_url(tag_slug(t))}">{_esc(t)}</a>'
         if tag_slug(t) in _tag_pages
         else f'<a class="rp-topic" href="https://github.com/topics/{_esc(t)}">{_esc(t)}</a>')
        for t in (p.get("topics") or [])[:8])
    bits = [x for x in [
        f'<span class="rp-meta-bit">{_esc(p["language"])}</span>' if p.get("language") else "",
        f'<span class="rp-meta-bit">{_esc(p["license"])}</span>' if p.get("license") else "",
        f'<span class="rp-meta-bit">{L["created"]} {_esc((p.get("created_at") or "")[:10])}</span>'
        if p.get("created_at") else "",
        (f'<a class="rp-meta-bit rp-home" href="{_esc(p["homepage"])}" rel="noopener">'
         f'{_esc(re.sub(r"^https?://", "", p["homepage"])[:60])}</a>'
         if re.match(r"^https?://", str(p.get("homepage") or ""), re.I) else ""),
    ] if x]
    order = ["new", "daily", "daily_rate", "weekly", "weekly_rate",
             "monthly", "monthly_rate", "total", "cumulative"]
    chips = "".join(
        f'<a class="rp-board-chip" href="{base}/?board={b}">{b} <b>#{(p["boards"] or {})[b]}</b></a>'
        for b in order if (p.get("boards") or {}).get(b) is not None)
    growth = p.get("growth") or {}
    def gcell(k):
        g = growth.get(k)
        if not g or g.get("stars") is None:
            return ""
        up = g["stars"] >= 0
        return (f'<div class="rp-metric"><div class="rp-metric-num '
                f'{"up" if up else "down"}">{"+" if up else ""}{num(g["stars"])}</div>'
                f'<div class="rp-metric-label">{L["growth"][k]}</div></div>')
    growth_mets = gcell("day") + gcell("week") + gcell("month")
    met_keys = ["stars", "forks", "watchers", "prs", "issues", "releases"]
    mets = "".join(
        f'<div class="rp-metric"><div class="rp-metric-num">{num(m[k])}</div>'
        f'<div class="rp-metric-label">{k}</div>'
        + '</div>' for k in met_keys if k in m)

    def lst(items, url_base):
        return "".join(
            f'<a class="rp-item" href="{url_base}/{i.get("number", "")}">'
            f'<span class="rp-item-num">#{i.get("number", "")}</span>'
            f'<span class="rp-item-title">{_esc(i.get("title"))}</span>'
            f'<span class="rp-item-extra">{i.get("comments", 0)} {L["comments"]} · '
            f'{_esc((i.get("created_at") or "")[:10])}</span></a>'
            for i in (items or [])[:8])

    rel = p.get("latest_release")
    rel_html = ""
    if rel:
        body = _plain(rel.get("body") or "", 600)
        pre = (f'<span class="rp-rel-pre">{L["pre"]}</span> '
               if rel.get("is_prerelease") else "")
        rel_html = (f'<h3 class="rp-ph">{L["latest_release"]}</h3>'
                    f'<a class="rp-rel" href="{_esc(p["url"])}/releases">'
                    f'<b>{_esc(rel.get("name") or rel.get("tag") or "")}</b> '
                    f'<span class="rp-rel-tag">{_esc(rel.get("tag") or "")}</span> '
                    f'{pre}'
                    f'<span class="rp-item-extra">{_esc((rel.get("published_at") or "")[:10])}</span></a>'
                    + (f'<pre class="rp-pre">{body}</pre>' if body else ""))
    dl_html = ""
    if rel and rel.get("tag"):
        tag = str(rel["tag"])
        vm = re.search(r"(\d[\d.]*)$", tag)
        ver = vm.group(1) if vm else tag
        base_name = (re.split(r"[:：\s]+", str(rel.get("name") or p["name"]))[0]
                     or p["name"])
        file = (tag if not re.match(r"^v?\d[\d.]*$", tag, re.I)
                else (base_name if ver.lower() in base_name.lower() else f"{base_name}-{ver}"))
        dl_html = (f'<div class="rp-dl">'
                   f'<span class="rp-dl-label">{L["dl"]}</span>'
                   f'<span class="rp-dl-t">{_esc(rel.get("name") or tag)}</span>'
                   f'<a class="rp-dl-a" href="{_esc(p["url"])}/releases/tag/'
                   f'{urllib.parse.quote(tag, safe="")}">{_esc(file)} ↓</a>'
                   f'<span class="rp-dl-ver">{_esc(ver)}</span>'
                   f'<span class="rp-dl-date">'
                   f'{_esc((rel.get("published_at") or "")[:10])}</span></div>')
    readme = p.get("readme_excerpt")
    readme_html = (f'<h3 class="rp-ph">README</h3>'
                   f'<pre class="rp-pre rp-readme">{_plain(readme, 3000)}</pre>'
                   if readme else "")
    sec_i = (f'<h3 class="rp-ph">{L["top_issues"]}</h3>'
             f'<div class="rp-list">{lst(p.get("issues"), p["url"] + "/issues")}</div>'
             if p.get("issues") else "")
    sec_d = (f'<h3 class="rp-ph">{L["discussions"]}</h3>'
             f'<div class="rp-list">{lst(p.get("discussions"), p["url"] + "/discussions")}</div>'
             if p.get("discussions") else "")
    av_url = _esc(p.get("avatar") or "")
    same_links = "".join(
        f'<a class="rp-same-link" href="{repo_url(x["full_name"], x.get("shard") or "1", lang)}">'
        f'<img class="rp-same-av" src="{av_url}" alt="" loading="lazy">{_esc(x["name"])}</a>'
        for x in (p.get("same_owner") or [])[:20])
    if same_links:
        same_links = (f'<div class="rp-same-label">{L["same"]}</div>'
                      f'<div class="rp-same-row">{same_links}</div>')
    page_fn = _esc(p["full_name"]).replace("/", "__")
    news_html = _ssr_news(p.get("news") or [], lang)
    av_img = (f'<img class="rp-side-av" src="{_esc(p["avatar"])}&s=300" width="300" '
              f'height="300" alt="{_esc(p["owner"])} avatar">' if p.get("avatar")
              else f'<img class="rp-side-av" src="https://github.com/{_esc(p["owner"])}.png?size=300" '
                   f'width="300" height="300" alt="">')
    av = f'<a href="{page_fn}">{av_img}</a>'
    return f"""
<nav class="rp-crumb"><a href="{base}/">{L['boards']}</a><span class="rp-crumb-sep">/</span>
<span class="rp-crumb-cur">{_esc(p['full_name'])}</span></nav>
<div class="rp-top">
  <aside class="rp-side">
    {av}
    <div class="rp-side-body card">
      <div class="rp-side-name">{_esc(p['name'])}</div>
      <a class="rp-side-owner" href="https://github.com/{_esc(p['owner'])}">{_esc(p['owner'])}</a>
    </div>
  </aside>
  <div class="rp-main">
    <div class="rp-main-head">
      <h1 class="rp-htitle">
        <a class="rp-owner" href="https://github.com/{_esc(p['owner'])}">{_esc(p['owner'])}</a>
        <span class="rp-sep">/</span><span class="rp-name">{_esc(p['name'])}</span>
      </h1>
      <div class="rp-head-chips">{chips}</div>
    </div>
    <p class="rp-desc">{_esc(p.get('description') or '')}</p>
    <div class="rp-statrow">{stats}</div>
    <div class="rp-topics">{topics}</div>
    <div class="rp-meta">{''.join(bits)}</div>
    <div class="rp-foot-row"><div class="rp-same">{same_links}</div>
      <div class="rp-actions"><a class="rp-btn" href="{_esc(p['url'])}">GitHub ↗</a></div></div>
  </div>
</div>
<section class="rp-panel card">{dl_html}<div class="rp-metric-grid">{growth_mets}{mets}</div>
{readme_html}{sec_i}{sec_d}{rel_html}</section>
{news_html}
{_ssr_comments(p.get('cm_items'), lang)}
<p class="rp-meta">{L['snapshot']}: {_esc(p.get('snapshot_at'))} · {L['license']} Apache-2.0 ·
<a href="https://api-site.{HOST_DOMAIN}/data/repos/{_esc(p['owner'])}__{_esc(p['name'])}.json">JSON</a></p>"""


def _fetch_comments() -> dict[str, list]:
    """Approved-comment snapshot for SSR, one bulk call to zhuikan-api.
    Crawlers/no-JS clients get the build-time snapshot; repo.js hydration
    overwrites it with live API data on load. Failure → empty map (comments
    are additive content, never worth failing the whole build over)."""
    api = os.environ.get("ZK_API_BASE", "https://api-site.zhuikan.com")
    try:
        req = urllib.request.Request(
            f"{api.rstrip('/')}/comments/all_approved?site=github",
            headers={"User-Agent": "trending-rank-radar-build"})
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read()).get("items") or {}
    except Exception as e:
        log(f"comments fetch failed ({e}) — pages render without SSR comments")
        return {}


def _ssr_comments(items: list, lang: str = "zh") -> str:
    """Static comment tree mirroring repo.js loadComments(): newest top-level
    first, replies nested under .cm-kids (indent capped at two levels).
    Interactive bits (buttons, pending badges, translations) are omitted —
    hydration replaces this whole block with the live rendering anyway."""
    if not items:
        return ""
    by_id = {c["id"]: c for c in items}
    kids: dict[int, list] = {}
    tops = []
    for c in items:
        pid = c.get("parent_id")
        if pid and pid in by_id:
            kids.setdefault(pid, []).append(c)
        else:
            tops.append(c)
    tops.sort(key=lambda c: c["id"], reverse=True)

    def row(c: dict) -> str:
        av = (f'<img class="cm-av" src="{_esc(c["avatar_url"])}" width="24" '
              f'height="24" alt="" loading="lazy">'
              if c.get("avatar_url") else '<span class="cm-av cm-av-ph"></span>')
        pid = c.get("parent_id")
        p = by_id.get(pid) if pid else None
        rt = (f'<span class="cm-rt">↳ '
              f'{_esc(p.get("display_name") or p.get("username") or "")}</span>'
              if p else "")
        ts = c.get("created_at")
        try:
            when = datetime.fromtimestamp(int(ts), UTC).strftime("%Y-%m-%d")
        except (TypeError, ValueError):
            when = ""
        return (f'<div class="cm-item" data-id="{_esc(str(c["id"]))}">{av}'
                f'<div class="cm-main"><div class="cm-head">'
                f'<b>{_esc(c.get("display_name") or c.get("username") or "")}</b>'
                f'<span class="cm-time">{when}</span>{rt}</div>'
                f'<div class="cm-body">{_esc(c.get("body") or "")}</div>'
                f'</div></div>')

    def tree(c: dict, depth: int) -> str:
        cs = sorted(kids.get(c["id"], []), key=lambda k: k["id"])
        ind = min(depth + 1, 2)
        inner = "".join(tree(k, ind) for k in cs)
        return (row(c) + f'<div class="cm-kids"'
                + (' data-flat' if ind >= 2 else '')
                + f'>{inner}</div>' if inner else row(c))

    body = "".join(tree(c, 0) for c in tops)
    head = "评论" if lang == "zh" else "Comments"
    return (f'<section class="rp-panel card rp-cm-ssr">'
            f'<h3 class="rp-ph">{head} ({len(items)})</h3>'
            f'<div class="rp-cm-list">{body}</div></section>')


def _load_news(owner: str, repo: str) -> list:
    p = DATA_DIR / "news" / f"{owner}__{repo}.json"
    try:
        return json.loads(p.read_text(encoding="utf-8")).get("items") or []
    except Exception:
        return []


def _ssr_news(items: list, lang: str = "zh") -> str:
    """Bilingual press block for repo pages. Both languages render into the
    HTML (crawlable); the non-default one carries `hidden`, and repo.js
    flips visibility on language switch / re-render. `lang` picks which
    block is visible by default on this page."""
    if not items:
        return ""
    zh = [i for i in items if i.get("lang") == "zh"]
    en = [i for i in items if i.get("lang") != "zh"]

    def row(i: dict) -> str:
        extra = _esc(i.get("date") or "")
        if i.get("source") == "Hacker News" and isinstance(i.get("points"), int):
            c = i.get("comments")
            extra = (f"▲ {i['points']:,}"
                     + (f" · {c:,} comments" if isinstance(c, int) else "")
                     + f" · {_esc(i.get('date') or '')}")
        return (f'<a class="rp-item" '
                f'href="{_esc(i.get("hn") or i.get("url") or "")}" '
                f'target="_blank" rel="noopener">'
                f'<span class="rp-news-src">{_esc(i.get("source") or "")}</span>'
                f'<span class="rp-item-title">{_esc(i.get("title") or "")}</span>'
                f'<span class="rp-item-extra">{extra}</span></a>')

    def block(lst: list, lang: str, title: str, hidden: bool) -> str:
        lattr = ' lang="zh-CN"' if lang == "zh" else ' lang="en"'
        h = " hidden" if hidden else ""
        more = ""
        if len(lst) > 10:
            label = f"展开其余 {len(lst) - 10} 条" if lang == "zh" \
                else f"{len(lst) - 10} more"
            more = (f'<details class="rp-news-more"><summary>{label}</summary>'
                    f'{"".join(row(i) for i in lst[10:])}</details>')
        return (f'<div class="rp-news-block"{lattr}{h}>'
                f'<h3 class="rp-ph">{title} ({len(lst)})</h3>'
                f'<div class="rp-list">{"".join(row(i) for i in lst[:10])}'
                f'{more}</div></div>')

    # SSR default: prefer the page's language when that list exists
    pool = {"zh": zh, "en": en}
    visible = lang if pool.get(lang) else ("zh" if zh else "en")
    return ('<section class="rp-news card">'
            + (block(zh, "zh", "相关报道", visible != "zh") if zh else "")
            + (block(en, "en", "News &amp; coverage", visible != "en") if en else "")
            + "</section>")


# ------------------------------------------------------------ index SSR --
SSR_BEGIN, SSR_END = "<!--SSR-->", "<!--/SSR-->"
# landing-order fallback mirrors app.js (default board = 'daily')
SSR_BOARDS = ("daily", "new", "total", "weekly", "monthly")
SSR_LABELS = {"new": ("新星榜", "New Repos"), "debut": ("首登榜", "Debut"),
              "daily": ("日飙升榜", "Daily Growth"),
              "daily_rate": ("日增速榜", "Daily Rate"),
              "weekly": ("周飙升榜", "Weekly Growth"),
              "weekly_rate": ("周增速榜", "Weekly Rate"),
              "monthly": ("月飙升榜", "Monthly Growth"),
              "monthly_rate": ("月增速榜", "Monthly Rate"),
              "total": ("总榜", "All-Time"),
              "daily_forks": ("日Fork榜", "Daily Forks"),
              "daily_watchers": ("日Watch榜", "Daily Watchers")}
SSR_TOP = 50


def _bi(zh: str, en: str) -> str:
    """Bilingual inline: both languages baked, CSS shows the active one
    (html[lang] driven by common.js). Crawlers see and index both."""
    return (f'<span class="i18n-zh">{_esc(zh)}</span>'
            f'<span class="i18n-en">{_esc(en)}</span>')


_I18N_CACHE: dict[str, dict] = {}


def _js_i18n(lang: str) -> dict:
    """Pull the {lang} dictionary out of assets/common.js so data-i18n chrome
    can be baked per-language at build time — the JS stays the single source
    of truth for translations."""
    if lang in _I18N_CACHE:
        return _I18N_CACHE[lang]
    src = (SITE_DIR / "assets" / "common.js").read_text(encoding="utf-8")
    m = re.search(rf"^\s*{lang}:\s*{{\n(.*?)\n\s*}}", src, re.S | re.M)
    d = {k: v.replace("\\'", "'").replace("\\n", "\n")
         for k, v in re.findall(r"'([^']+)':\s*'((?:[^'\\]|\\.)*)'",
                                m.group(1) if m else "")}
    _I18N_CACHE[lang] = d
    return d


def _bake_i18n(html: str, lang: str) -> str:
    """Translate data-i18n chrome for a monolingual page — template defaults
    are zh, so this only rewrites text/attrs for en."""
    if lang == "zh":
        return html
    d = _js_i18n(lang)
    if not d:
        return html
    html = re.sub(r'(data-i18n="([^"]+)"[^>]*>)([^<]*)',
                  lambda m: m.group(1) + _esc(d.get(m.group(2), m.group(3))),
                  html)
    html = re.sub(r'(data-i18n-aria="([^"]+)"[^>]*?aria-label=")([^"]*)(")',
                  lambda m: m.group(1) + _esc(d.get(m.group(2), m.group(3)))
                  + '"', html)
    # some elements put aria-label before the data-i18n-aria marker
    html = re.sub(r'(aria-label=")([^"]*)("[^>]*?data-i18n-aria="([^"]+)")',
                  lambda m: m.group(1) + _esc(d.get(m.group(4), m.group(2)))
                  + m.group(3), html)
    html = re.sub(r'(data-i18n-title="([^"]+)"[^>]*?title=")([^"]*)(")',
                  lambda m: m.group(1) + _esc(d.get(m.group(2), m.group(3)))
                  + '"', html)
    html = re.sub(r'(data-i18n-ph="([^"]+)"[^>]*?placeholder=")([^"]*)(")',
                  lambda m: m.group(1) + _esc(d.get(m.group(2), m.group(3)))
                  + '"', html)
    # placeholder attr may be absent in markup — inject one after the marker
    html = re.sub(r'data-i18n-ph="([^"]+)"(?![^>]*placeholder=)',
                  lambda m: m.group(0)
                  + f' placeholder="{_esc(d.get(m.group(1), ""))}"',
                  html)
    # lang-toggle label mirrors applyStaticI18n: 'EN' on zh / '中' on en
    html = re.sub(r'(id="langToggle"[^>]*>)[^<]*', r"\1中", html)
    return html


def _mono(html: str, lang: str) -> str:
    """Reduce a _bi() bilingual DOM to a single language — shell pages emit
    a bare-path (en) + /zh/ (zh) pair so each URL carries one clean language.
    For en, zh1 repo links flip to en1 (same filename on the other shard)."""
    other = "en" if lang == "zh" else "zh"
    html = re.sub(r'<span class="i18n-' + other + r'"[^>]*>.*?</span>',
                  "", html, flags=re.S)
    html = re.sub(r'<span class="i18n-' + lang + r'"[^>]*>(.*?)</span>',
                  r"\1", html, flags=re.S)
    html = re.sub(r'<html lang="[^"]*"',
                  f'<html lang="{"zh-CN" if lang == "zh" else "en"}"',
                  html, count=1)
    if lang == "en":
        html = html.replace("https://zh1.", "https://en1.")
    return _bake_i18n(html, lang)


def write_shell_pair(en_html: str, zh_html: str, url_path: str,
                     base: str, en_out: Path) -> None:
    """Emit a bare-path (en) + /zh/ (zh) pair of the same shell page.
    `url_path` is the canonical en path ("/", "/b/daily", …); the zh copy
    mirrors it under site/zh/. Relative links stay inside each language
    tree automatically — only canonical/og:url and hreflang differ."""
    en_url = f"{base}{url_path}"
    zh_url = f"{base}/zh{url_path}"
    alts = (f'\n    <link rel="alternate" hreflang="en" href="{_esc(en_url)}">'
            f'\n    <link rel="alternate" hreflang="zh-CN" href="{_esc(zh_url)}">'
            f'\n    <link rel="alternate" hreflang="x-default" href="{_esc(en_url)}">')
    zh_html = zh_html.replace(f'"{en_url}"', f'"{zh_url}"')
    zh_out = (SITE_DIR / "zh" / "index.html") if url_path == "/" \
        else SITE_DIR / "zh" / (url_path.lstrip("/") + ".html")
    write_if_changed(en_out, _mono(en_html, "en").replace(
        "</head>", alts + "\n</head>", 1))
    zh_out.parent.mkdir(parents=True, exist_ok=True)
    write_if_changed(zh_out, _mono(zh_html, "zh").replace(
        "</head>", alts + "\n</head>", 1))


def _board_label(board: str) -> tuple[str, str]:
    return SSR_LABELS.get(board, (board, board))


def _ssr_row(e: dict) -> str:
    """Crawler/first-paint row — mirrors app.js .rank-row markup. Repo links
    are absolute zh-shard URLs (www shell is zh-context; hydration swaps to
    the visitor's language); tag pills point at the tag shard."""
    owner, name = e["owner"], e["name"]
    href = repo_url(e.get("full_name") or f"{owner}/{name}",
                    e.get("shard") or "1", "zh")
    rank = e.get("rank") or 0
    stars = e.get("stars")
    meta = []
    if e.get("language"):
        meta.append(f'<span class="lang-tag">{_esc(e["language"])}</span>')
    for glyph, val, key in (("★", stars, "stars"), ("⑂", e.get("forks"), "forks"),
                            ("👁", e.get("watchers"), "watchers"), ("●", e.get("issues"), "issues"),
                            ("⑃", e.get("prs"), "prs"), ("▤", e.get("releases"), "releases")):
        if isinstance(val, int):
            meta.append(f'<span class="m" title="{key}">{glyph} {val:,}</span>')
    desc = (e.get("description") or "").strip()
    if e.get("growth") is not None:
        side = f'<div class="row-growth"><span class="up-tri">▲</span>+{e["growth"]:,}</div>'
    else:
        side = (f'<div class="row-stars-big">★ {stars:,}</div>'
                if isinstance(stars, int) else "")
    tp = set(e.get("tag_pages") or [])
    pills = "".join(
        (f'<a class="row-tag" href="{tag_url(tag_slug(t))}">{_esc(t)}</a>'
         if tag_slug(t) in tp else
         f'<a class="row-tag" href="https://github.com/topics/{_esc(t)}">{_esc(t)}</a>')
        for t in (e.get("topics") or [])[:4])
    foot = ('<div class="row-foot"><div class="row-soc"></div>'
            + (f'<div class="row-tags">{pills}</div>' if pills else "") + "</div>")
    return (f'<div class="rank-row" data-fn="{_esc(e.get("full_name") or "")}"><span class="row-rank{" top" if rank <= 3 else ""}">{rank}</span>'
            f'<a class="row-avatar" href="{href}"><img src="{_esc(e.get("avatar") or f"https://github.com/{owner}.png?size=96")}" alt="" loading="lazy" width="48" height="48"></a>'
            f'<div class="row-body"><div class="row-name"><a class="row-link" href="{href}">'
            f'<span class="row-owner">{_esc(owner)}</span><span class="row-sep">/</span>'
            f'<span class="row-repo">{_esc(name)}</span></a></div>'
            f'<div class="row-meta">{"".join(meta)}</div>'
            + (f'<div class="row-desc">{_esc(desc)}</div>' if desc else "")
            + foot
            + f'</div><div class="row-side">{side}</div></div>')


def _inject(html: str, marker: str, block: str) -> tuple[str, int]:
    """Replace the <!--MARK-->...<!--/MARK--> span with marker+block (idempotent)."""
    begin, end = f"<!--{marker}-->", f"<!--/{marker}-->"
    return re.subn(re.escape(begin) + ".*?" + re.escape(end),
                   lambda _: begin + block + end, html, count=1, flags=re.S)


def _ssr_month_top10(days_entries: list) -> str:
    """Latest month's daily Top-10 chips — mirrors app.js .top10-day markup."""
    out = []
    for day in days_entries:
        chips = []
        for e in day.get("items") or []:
            fn_ = f"{e['owner']}/{e['name']}"
            href = repo_url(fn_, e.get("shard") or SHARD_MAP.get(fn_, "1"), "zh")
            g = e.get("growth")
            num = f"+{g:,}" if isinstance(g, int) else (
                f"★{e['stars']:,}" if isinstance(e.get("stars"), int) else "")
            chips.append(f'<span class="top10-chip"><a href="{href}">'
                         f'<span class="row-owner">{_esc(e["owner"])}</span>/{_esc(e["name"])}</a>'
                         + (f" <b>{num}</b>" if num else "") + "</span>")
        out.append(f'<div class="top10-day"><div class="top10-date">{_esc(day["date"])}</div>'
                   f'<div class="top10-items">{"".join(chips)}</div></div>')
    return "".join(out)


def _ssr_month_cards(months: list) -> str:
    """Month-index cards — mirrors app.js .month-card markup."""
    out = []
    for i, m in enumerate(months):
        y, mo = m.split("-")
        partial = (i == len(months) - 1)   # latest month is always in progress
        sub = "本月进行中 / in progress" if partial else "完整月 / full month"
        out.append(f'<div class="month-card{" partial" if partial else ""}">'
                   f'<div class="m-name">{_esc(y)}年{int(mo)}月</div>'
                   f'<div class="m-sub">{sub}</div></div>')
    return "".join(out)


def inject_index_ssr(board: str, items: list, day: str,
                     months: list, daily_top10: dict, asset_v: str,
                     mlang: str = "zh", rel: str = "") -> str | None:
    """Bake current-data fallbacks into index.html so crawlers (Baidu doesn't
    run JS) and first paint on slow links see real content; app.js overwrites
    each block on hydrate. Returns the html (None when markers are missing).
    mlang picks the title/description language; rel prefixes root-relative
    refs for the /zh/ mirror copy."""
    path = SITE_DIR / "index.html"
    html = path.read_text(encoding="utf-8")
    html = re.sub(r'\.(js|css)\?v=[0-9A-Za-z]+', rf'.\1?v={asset_v}', html)

    zh, en = _board_label(board)
    note = (f'<p style="color:var(--muted,#8b949e);font-size:13px;margin:0 4px 10px">'
            f'{_esc(day)} · {_bi(zh, en)} Top {len(items)} · '
            f'{_bi("每日快照", "daily snapshot")}</p>')
    # same static board nav as the /b/* pages — the JS-rendered tab bar
    # leaves #boardTabs empty for crawlers that don't execute scripts
    nav = ('<p style="color:var(--muted,#8b949e);font-size:12px;margin:0 4px 8px">'
           + " · ".join(f'<a href="b/{b}">{_esc(e2)}</a>'
                        for b, (_, e2) in SSR_LABELS.items())
           + "</p>")
    rows = (note + nav + '<div class="rank-list">'
            + "".join(_ssr_row(e) for e in items) + "</div>")
    html, n1 = _inject(html, "SSR", rows)

    n2 = n3 = 0
    if months and daily_top10.get(months[-1]):
        html, n2 = _inject(html, "SSRMT",
                           _ssr_month_top10(daily_top10[months[-1]]))
    if months:
        html, n3 = _inject(html, "SSRMG", _ssr_month_cards(months))

    if not (n1 + n2 + n3):
        log("[warn] index.html missing SSR markers; skipped")
        return None
    log(f"index SSR[{mlang}]: board={board} rows={len(items)} "
        f"top10_days={bool(n2)} month_cards={bool(n3)}")
    if mlang == "en":
        html = re.sub(r"<title>.*?</title>",
                      "<title>GitHub Trending Rank Radar · "
                      "open-source trending boards, twice-daily snapshots</title>",
                      html, count=1, flags=re.S)
        html = re.sub(r'<meta name="description" content="[^"]*">',
                      '<meta name="description" content="Independent open-source '
                      'GitHub trend radar — twice-daily snapshots, eleven boards, '
                      'day/month/year replay, per-language and per-topic views.">',
                      html, count=1)
    if rel:
        html = html.replace('"assets/', f'"{rel}assets/')
        html = html.replace('href="./"', f'href="{rel}"')
        html = html.replace('href="data/', f'href="{rel}data/')
        html = html.replace('href="b/', f'href="{rel}b/')
        for leaf in ("manifest.webmanifest", "feed.xml",
                     "llms.txt", "sitemap.xml"):
            html = html.replace(f'href="{leaf}"', f'href="{rel}{leaf}"')
    return html


# ---------------- per-language static pages ----------------
# docs/06 phase-4 `?lang=python`, realized as static pages: the candidate pool
# is filtered by language BEFORE ranking (full-fidelity per-language rank, not
# a clipped view of the global top-200). Latest-day boards only — day view.
LANG_TOP = 15             # static pages for at most this many languages
LANG_MIN_REPOS = 50       # a language page needs this many tracked repos
LANG_SLUGS = {"C++": "cpp", "C#": "csharp", "F#": "fsharp",
              "Objective-C": "objc", "Jupyter Notebook": "jupyter-notebook",
              "Vim Script": "vimscript", "Common Lisp": "common-lisp"}


def lang_slug(lang: str) -> str:
    return LANG_SLUGS.get(lang) or re.sub(
        r"[^a-z0-9]+", "-", lang.lower()).strip("-")


# ---------------- per-tag static pages ----------------
# /tags/<slug> — repos grouped by GitHub topic. Same skeleton trick as langs:
# index.html + data-tag attrs, app.js hydrates a single star-sorted list.
TAG_MIN_REPOS = 3         # a tag page needs at least this many tracked repos
TAG_TOP = 100             # list cap per tag page
TAG_MAX_PAGES = 10000     # tags live on the tag shard (~19k headroom) — cap
                          # stays only as a runaway-growth safety valve


def tag_slug(tag: str) -> str:
    """GitHub topics are already lowercase-slug format; sanitize anyway so a
    stray 'C++'/'Machine Learning' topic still maps to a stable page name."""
    return re.sub(r"[^a-z0-9-]+", "-", tag.lower()).strip("-")


def render_tag_page(tag: str, slug: str, items: list, day: str,
                    template: str, base: str) -> str:
    """Static tags/<slug>.html on the tag shard — single star-sorted repo
    list. `base` is only used for non-canonical absolute refs."""
    url = tag_url(slug)
    html = template.replace(
        "<body>",
        f'<body data-base="../" data-tag="{_esc(slug)}" '
        f'data-tag-name="{_esc(tag)}">', 1)
    html = re.sub(r"<title>.*?</title>",
                  lambda _: f"<title>#{_esc(tag)} · GitHub Trending Rank Radar</title>",
                  html, count=1, flags=re.S)
    desc = (f"GitHub 标签 {tag} 下的开源项目趋势榜 · "
            f"{len(items)} repos tagged {tag} on GitHub · "
            "独立采集 GitHub 仓库数据的开源趋势榜单")
    html = re.sub(r'<meta name="description" content="[^"]*">',
                  f'<meta name="description" content="{_esc(desc)}">',
                  html, count=1)
    html = html.replace(
        '<link rel="canonical" href="https://zhuikan.com/">',
        f'<link rel="canonical" href="{_esc(url)}">')
    html = html.replace(
        '<meta property="og:url" content="https://zhuikan.com/">',
        f'<meta property="og:url" content="{_esc(url)}">')
    note = (f'<p style="color:var(--muted,#8b949e);font-size:13px;margin:0 4px 10px">'
            f'{_esc(day)} · #{_esc(tag)} · {len(items)} '
            f'{_bi("个仓库 · 按 star 排序", "repos · by stars")}</p>')
    html, _ = _inject(html, "SSR",
                      note + '<div class="rank-list">'
                      + "".join(_ssr_row(e) for e in items[:SSR_TOP]) + "</div>")
    html, _ = _inject(html, "SSRMT", "")
    html, _ = _inject(html, "SSRMG", "")
    # tag-shard page — repo/tag links already absolute from _ssr_row; the
    # remaining relative refs point at shard-local assets or www/API hosts
    html = html.replace('"assets/', '"../assets/')
    html = html.replace('href="./"', f'href="{base}/"')
    html = html.replace('href="data/', 'href="https://api-site.zhuikan.com/data/')
    html = html.replace('href="manifest.webmanifest"',
                        'href="../manifest.webmanifest"')
    html = html.replace('href="feed.xml"', f'href="{base}/feed.xml"')
    html = html.replace('href="llms.txt"', f'href="{base}/llms.txt"')
    html = html.replace('href="sitemap.xml"', 'href="../sitemap.xml"')
    return html


def render_lang_page(lang: str, slug: str, boards: dict, day: str,
                     template: str, base: str, rel: str = "../",
                     mlang: str = "zh") -> str:
    """Static /langs/<slug>.html — reuses the index.html skeleton so tabs,
    podium, rows, theme and i18n all work via app.js `data-lang` mode.
    rel prefixes root-relative refs (zh mirror sits one level deeper)."""
    url = f"{base}/langs/{slug}"
    html = template.replace(
        "<body>",
        f'<body data-base="{rel}" data-lang="{_esc(slug)}" '
        f'data-lang-name="{_esc(lang)}">', 1)
    html = re.sub(r"<title>.*?</title>",
                  lambda _: f"<title>{_esc(lang)} · GitHub Trending Rank Radar</title>",
                  html, count=1, flags=re.S)
    desc_pfx = (f'{_esc(lang)} trending GitHub repos · ' if mlang == "en"
                else f'{_esc(lang)} GitHub 开源项目趋势榜单 · '
                     f'{_esc(lang)} trending GitHub repos · ')
    html = html.replace(
        '<meta name="description" content="',
        f'<meta name="description" content="{desc_pfx}', 1)
    html = html.replace(
        '<link rel="canonical" href="https://zhuikan.com/">',
        f'<link rel="canonical" href="{_esc(url)}">')
    html = html.replace(
        '<meta property="og:url" content="https://zhuikan.com/">',
        f'<meta property="og:url" content="{_esc(url)}">')
    # SSR the language's daily board; month/year widgets don't apply here
    items = ((boards.get("daily") or {}).get("items") or [])[:SSR_TOP]
    zh, en = _board_label("daily")
    note = (f'<p style="color:var(--muted,#8b949e);font-size:13px;margin:0 4px 10px">'
            f'{_esc(day)} · {_esc(lang)} · {_bi(zh, en)} Top '
            f'{len(items)} · {_bi("每日快照", "daily snapshot")}</p>')
    html, _ = _inject(html, "SSR",
                      note + '<div class="rank-list">'
                      + "".join(_ssr_row(e) for e in items) + "</div>")
    html, _ = _inject(html, "SSRMT", "")
    html, _ = _inject(html, "SSRMG", "")
    # subdirectory page — every root-relative ref needs the rel prefix
    # (repo/tag links from _ssr_row are already absolute and unaffected)
    html = html.replace('"assets/', f'"{rel}assets/')
    html = html.replace('href="./"', f'href="{rel}"')
    html = html.replace('href="data/', f'href="{rel}data/')
    html = html.replace('href="manifest.webmanifest"',
                        f'href="{rel}manifest.webmanifest"')
    for leaf in ("feed.xml", "llms.txt", "sitemap.xml"):
        html = html.replace(f'href="{leaf}"', f'href="{rel}{leaf}"')
    return html


# ---------------- per-board static pages ----------------
# /b/<board> (latest day) and /b/<board>/<date> — gives every board state a
# real URL for search engines. Same index.html skeleton + SSR'd rows +
# data-board/data-sel attrs so app.js hydrates into the exact same view.

def render_board_page(board: str, day: str, items: list, days: list,
                      template: str, base: str, rel: str,
                      dated: bool = True, mlang: str = "zh") -> str:
    """day = content date; dated=False → canonical /b/<board> (latest-day entry).
    mlang picks the title/description language for the zh/en shell pair."""
    zh, en = _board_label(board)
    url = f"{base}/b/{board}" + (f"/{day}" if dated else "")
    html = template.replace(
        "<body>",
        f'<body data-base="{rel}" data-board="{_esc(board)}"'
        f' data-sel="{_esc(day)}">', 1)
    if mlang == "en":
        title = f"{en} · {day} · GitHub Trending Rank Radar"
        desc = (f"{day} {en} top {len(items)} trending GitHub repos · "
                "Independent open-source GitHub trend radar.")
    else:
        title = f"{zh} · {day} · GitHub 开源项目趋势榜单 · GitHub Trending Rank Radar"
        desc = (f"{day} {zh} GitHub 开源项目 Top {len(items)} · "
                f"{en} top {len(items)} trending GitHub repos · "
                "独立采集 GitHub 仓库数据的开源趋势榜单 · "
                "Independent open-source GitHub trend radar.")
    html = re.sub(r"<title>.*?</title>",
                  lambda _: f"<title>{_esc(title)}</title>",
                  html, count=1, flags=re.S)
    html = re.sub(r'<meta name="description" content="[^"]*">',
                  f'<meta name="description" content="{_esc(desc)}">',
                  html, count=1)
    html = html.replace(
        '<link rel="canonical" href="https://zhuikan.com/">',
        f'<link rel="canonical" href="{_esc(url)}">')
    html = html.replace(
        '<meta property="og:url" content="https://zhuikan.com/">',
        f'<meta property="og:url" content="{_esc(url)}">')

    # static nav so crawlers can traverse the whole board/date graph;
    # app.js replaces the block on hydrate anyway
    nav_boards = " · ".join(
        f'<a href="{rel}b/{b}">{_esc(e2)}</a>'
        for b, (_, e2) in SSR_LABELS.items())
    i = days.index(day) if day in days else -1
    prev_next = []
    if i > 0:
        prev_next.append(f'<a href="{rel}b/{board}/{days[i - 1]}">← {days[i - 1]}</a>')
    if 0 <= i < len(days) - 1:
        prev_next.append(f'<a href="{rel}b/{board}/{days[i + 1]}">{days[i + 1]} →</a>')
    nav = (f'<p style="color:var(--muted,#8b949e);font-size:12px;margin:0 4px 8px">'
           + (" | ".join(prev_next) + " · " if prev_next else "")
           + nav_boards + "</p>")

    note = (f'<p style="color:var(--muted,#8b949e);font-size:13px;margin:0 4px 10px">'
            f'{_esc(day)} · {_bi(zh, en)} Top {len(items)} · '
            f'{_bi("每日快照", "daily snapshot")}</p>')
    html, _ = _inject(html, "SSR",
                      nav + note + '<div class="rank-list">'
                      + "".join(_ssr_row(e) for e in items) + "</div>")
    html, _ = _inject(html, "SSRMT", "")
    html, _ = _inject(html, "SSRMG", "")
    # prefix every root-relative ref for this page's depth (repo/tag links
    # from _ssr_row are already absolute and unaffected)
    html = html.replace('"assets/', f'"{rel}assets/')
    html = html.replace('href="./"', f'href="{rel}"')
    html = html.replace('href="data/', f'href="{rel}data/')
    html = html.replace('href="manifest.webmanifest"',
                        f'href="{rel}manifest.webmanifest"')
    html = html.replace('href="b/', f'href="{rel}b/')
    for leaf in ("feed.xml", "llms.txt", "sitemap.xml"):
        html = html.replace(f'href="{leaf}"', f'href="{rel}{leaf}"')
    return html


def write_feed(latest_day: str, boards: dict, stamp: str, base: str) -> None:
    """Atom feed — debut board first ('what just appeared'), then daily top.
    One entry per repo, deduped."""
    entries = []
    seen = set()
    for kind, zh in (("debut", "首登"), ("daily", "日增")):
        for e in (boards.get(kind) or {}).get("items", [])[:15]:
            fn = e["full_name"]
            if fn in seen:
                continue
            seen.add(fn)
            g = e.get("growth")
            title = f"[{zh}] {fn}" + (f" +{g:,}★" if isinstance(g, int) else "")
            link = repo_url(fn, e.get("shard") or "1", "zh")
            entries.append(
                "  <entry>\n"
                f"    <title>{_esc(title)}</title>\n"
                f'    <link href="{_esc(link)}"/>\n'
                f"    <id>{_esc(link)}</id>\n"
                f"    <updated>{stamp}</updated>\n"
                + (f"    <summary>{_esc((e.get('description') or '')[:300])}</summary>\n"
                   if e.get("description") else "")
                + "  </entry>")
    feed = ('<?xml version="1.0" encoding="UTF-8"?>\n'
            '<feed xmlns="http://www.w3.org/2005/Atom" xml:lang="zh-CN">\n'
            "  <title>GitHub Trending Rank Radar</title>\n"
            f'  <link href="{_esc(base)}/feed.xml" rel="self"/>\n'
            f'  <link href="{_esc(base)}/"/>\n'
            f"  <id>{_esc(base)}/feed.xml</id>\n"
            f"  <updated>{stamp}</updated>\n"
            + "\n".join(entries) + "\n</feed>\n")
    (SITE_DIR / "feed.xml").write_text(feed, encoding="utf-8")


def render_repo_page(p: dict, template: str, base: str, lang: str) -> str:
    """Patch site/repo.html into a per-repo static page: unique title/meta/
    canonical + hreflang pair, SSR content, and data-base so repo.js fixes
    relative paths. `lang` picks SSR copy + canonical host ({lang}{shard})."""
    fn = p["full_name"]
    shard = p.get("shard") or "1"
    canon = repo_url(fn, shard, lang)
    alt_lang = "en" if lang == "zh" else "zh"
    # hreflang uses zh-CN (matches shell pages + common.js toggle selector)
    alt_hl = "en" if alt_lang == "en" else "zh-CN"
    self_hl = "zh-CN" if lang == "zh" else "en"
    alternates = (
        f'<link rel="alternate" hreflang="{alt_hl}" '
        f'href="{repo_url(fn, shard, alt_lang)}">\n'
        f'<link rel="alternate" hreflang="{self_hl}" href="{canon}">\n'
        f'<link rel="alternate" hreflang="x-default" '
        f'href="{repo_url(fn, shard, "zh")}">')
    desc = ((p.get("description") or "").replace("\n", " ")[:200]
            or f"{fn} — GitHub stars trend, board ranks, issues and releases")
    title = f"{fn} · GitHub Trending Rank Radar"
    ld = {
        "@context": "https://schema.org",
        "@type": "SoftwareSourceCode",
        "name": fn,
        "codeRepository": p["url"],
        "url": canon,
        "description": desc,
        "author": {"@type": "Organization", "name": p["owner"],
                   "url": f"https://github.com/{p['owner']}"},
        "isAccessibleForFree": True,
        "license": "https://www.apache.org/licenses/LICENSE-2.0",
    }
    if p.get("language"):
        ld["programmingLanguage"] = p["language"]
    if p.get("created_at"):
        ld["dateCreated"] = str(p["created_at"])[:10]
    if p.get("license") and re.match(r"^[A-Za-z0-9.\-+]+$", str(p["license"])):
        ld["license"] = f"https://spdx.org/licenses/{p['license']}.html"
    if p.get("topics"):
        ld["keywords"] = ",".join(p["topics"][:10])
    ld_block = ('<script type="application/ld+json">'
                + json.dumps(ld, ensure_ascii=False).replace("</", "<\\/")
                + "</script>")
    keywords = ", ".join(
        [p["name"], p["owner"], fn, "github stars", "github trending",
         "star growth", "star history", "开源项目", "星标增长"]
        + [t for t in (p.get("topics") or [])[:6]])
    out = template
    out = re.sub(r"<title>.*?</title>", lambda m: f"<title>{_esc(title)}</title>", out, count=1)
    out = re.sub(r'<meta name="description" content="[^"]*">',
                 lambda m: f'<meta name="description" content="{_esc(desc)}">', out, count=1)
    out = out.replace('<meta name="robots" content="noindex,follow">',
                      f'<meta name="robots" content="index,follow,max-image-preview:large,max-snippet:-1">\n'
                      f'<meta name="keywords" content="{_esc(keywords)}">')
    if lang == "en":
        out = out.replace('<html lang="zh-CN">', '<html lang="en">', 1)
    out = re.sub(r'<link rel="canonical" href="[^"]*">',
                 lambda m: (f'<link rel="canonical" href="{_esc(canon)}">\n'
                            + alternates), out, count=1)
    out = re.sub(r'<meta property="og:title" content="[^"]*">',
                 lambda m: f'<meta property="og:title" content="{_esc(title)}">', out, count=1)
    out = re.sub(r'<meta property="og:description" content="[^"]*">',
                 lambda m: f'<meta property="og:description" content="{_esc(desc)}">', out, count=1)
    out = re.sub(r'<meta property="og:url" content="[^"]*">',
                 lambda m: f'<meta property="og:url" content="{_esc(canon)}">', out, count=1)
    out = out.replace('<meta property="og:type" content="website">',
                      '<meta property="og:type" content="article">', 1)
    out = out.replace("</head>", f"{ld_block}\n</head>", 1)
    out = out.replace('href="assets/', 'href="../assets/')
    out = out.replace('src="assets/', 'src="../assets/')
    out = out.replace('href="manifest.webmanifest"', 'href="../manifest.webmanifest"')
    out = out.replace('href="./"', f'href="{base}/"')
    # home/back links in the shell must reach www — shard hosts have no index
    out = out.replace('href="../"', f'href="{base}/"')
    out = out.replace("<body>", f'<body data-repo="{_esc(fn)}" data-base="../">', 1)
    out = out.replace('<div id="repoContent" class="repo-page"></div>',
                      f'<div id="repoContent" class="repo-page">'
                      f'{_ssr_repo(p, lang, base)}</div>')
    return _bake_i18n(out, lang)


# ------------------------------------------------------------------ boards --
def eligible(cur) -> bool:
    return not cur[I_IS_FORK] and not cur[I_IS_ARCH]


def compute_boards(day: str, days: list[str], ridx: dict, meta: dict,
                   day_index: dict[str, int], lang: str | None = None,
                   tag_pages=None) -> dict:
    """Compute all boards for `day`. Returns {board: {window_start?, window_days?, items}}.
    `lang` restricts candidates to repos whose current language matches —
    powers the per-language static pages (full-fidelity re-rank, not a
    filtered view of the global top-200)."""
    i = day_index[day]
    prefix = days[: i + 1]
    cutoff_stale = (d(day) - timedelta(days=STALE_GRACE_DAYS)).isoformat()

    # base days per window (closest valid day to nominal target, < day)
    bases = {}
    for kind, nominal in NOMINAL.items():
        b, w, ap = board_base_day(prefix, day, nominal)
        bases[kind] = (b, w, ap)

    # gather per-repo current values once
    cur_map: dict[str, tuple] = {}       # name -> (cur_day, tuple)
    for name in ridx:
        got = repo_value_at(ridx, name, day)
        if got is None:
            continue
        cday, ctup = got
        if cday < cutoff_stale:
            continue  # dead repo — not tracked anymore at this point in time
        if lang is not None and (ctup[I_LANG] or "") != lang:
            continue
        cur_map[name] = (cday, ctup)

    boards: dict[str, dict] = {}

    # ---- growth boards (daily/weekly/monthly + rate variants) -------------
    growth_cands: dict[str, list] = {k: [] for k in GROWTH_BOARDS + RATE_BOARDS}
    for name, (cday, ctup) in cur_map.items():
        if cday != day or not eligible(ctup):
            continue  # stale or fork/arch → never in growth boards
        cur_stars = ctup[I_STARS] or 0
        if cur_stars < GROWTH_MIN_STARS:
            continue
        for kind in GROWTH_BOARDS:
            base_day, window_days, approx_board = bases[kind]
            got = repo_base_near(ridx, name, base_day, day)
            if got is None:
                continue
            repo_base_day, btup = got
            base_stars = btup[I_STARS] or 0
            incr = cur_stars - base_stars
            if incr <= 0:
                continue
            approx = approx_board or (repo_base_day != base_day)
            entry_growth = incr
            rate = None
            if base_stars >= RATE_MIN_BASE:
                rate = int(incr * 100 // base_stars)
            growth_cands[kind].append((incr, name, ctup, approx, entry_growth, rate))
            if rate is not None:
                rate_kind = kind + "_rate"
                growth_cands[rate_kind].append((rate, name, ctup, approx, incr, rate))

    for kind in GROWTH_BOARDS + RATE_BOARDS:
        base_day, window_days, _ = bases[kind.replace("_rate", "")] if kind.endswith("_rate") else bases[kind]
        cands = growth_cands[kind]
        # sort: primary metric desc, tiebreak stars desc
        cands.sort(key=lambda x: (-x[0], -(x[2][I_STARS] or 0), x[1]))
        items = []
        for rank, (metric, name, ctup, approx, growth, rate) in enumerate(cands[:TOPN], 1):
            items.append(make_entry(
                name, rank, ctup, meta,
                growth=growth, rate=rate, approx=approx, stale=False,
                series=series_for(ridx, name, day), tag_pages=tag_pages,
            ))
        boards[kind] = {
            "window_start": base_day,
            "window_days": window_days,
            "items": items,
        }

    # ---- metric boards (daily forks / watchers growth) --------------------
    for kind, col in METRIC_BOARDS.items():
        base_day, window_days, approx_board = board_base_day(prefix, day, 1)
        m_cands = []
        for name, (cday, ctup) in cur_map.items():
            if cday != day or not eligible(ctup):
                continue
            gb = repo_base_near(ridx, name, base_day, day)
            if gb is None:
                continue
            bd, btup = gb
            incr = (ctup[col] or 0) - (btup[col] or 0)
            if incr <= 0:
                continue
            m_cands.append((incr, name, ctup, approx_board or bd != base_day))
        m_cands.sort(key=lambda x: (-x[0], -(x[2][I_STARS] or 0), x[1]))
        boards[kind] = {
            "window_start": base_day, "window_days": window_days,
            "items": [make_entry(n, r, t, meta, growth=g,
                                 approx=ap, series=series_for(ridx, n, day),
                                 tag_pages=tag_pages)
                      for r, (g, n, t, ap) in enumerate(m_cands[:TOPN], 1)]}

    # ---- new board ---------------------------------------------------------
    new_cutoff = (d(day) - timedelta(days=NEW_WINDOW_DAYS)).isoformat()
    new_cands = []
    for name, (cday, ctup) in cur_map.items():
        if not eligible(ctup):
            continue
        created = (ctup[I_CREATED] or "")[:10]
        stars = ctup[I_STARS] or 0
        if created >= new_cutoff and stars >= NEW_MIN_STARS:
            new_cands.append((stars, name, ctup, cday != day))
    new_cands.sort(key=lambda x: (-x[0], x[1]))
    boards["new"] = {"items": [
        make_entry(n, r, t, meta, growth=None, rate=None,
                   approx=False, stale=st, series=series_for(ridx, n, day),
                   tag_pages=tag_pages)
        for r, (_, n, t, st) in enumerate(new_cands[:TOPN], 1)
    ]}

    # ---- total board ---------------------------------------------------------
    total_cands = [(ctup[I_STARS] or 0, name, ctup, cday != day)
                   for name, (cday, ctup) in cur_map.items() if eligible(ctup)]
    total_cands.sort(key=lambda x: (-x[0], x[1]))
    boards["total"] = {"items": [
        make_entry(n, r, t, meta, growth=None, rate=None,
                   approx=False, stale=st, series=series_for(ridx, n, day),
                   tag_pages=tag_pages)
        for r, (_, n, t, st) in enumerate(total_cands[:TOPN], 1)
    ]}

    return boards


# ------------------------------------------------------------- month / year ---
def compute_span_board(day: str, days: list[str], ridx: dict, meta: dict,
                       base_day: str, nominal_days: int, tag_pages=None) -> dict:
    """Growth board over an arbitrary span (month cumulative / year growth)."""
    day_index = {x: i for i, x in enumerate(days)}
    i = day_index[day]
    prefix = days[: i + 1]
    cutoff_stale = (d(day) - timedelta(days=STALE_GRACE_DAYS)).isoformat()
    window_days = (d(day) - d(base_day)).days
    approx_board = window_days < nominal_days

    cands = []
    for name in ridx:
        got = repo_value_at(ridx, name, day)
        if got is None:
            continue
        cday, ctup = got
        if cday != day or cday < cutoff_stale or not eligible(ctup):
            continue
        cur_stars = ctup[I_STARS] or 0
        if cur_stars < GROWTH_MIN_STARS:
            continue
        b = repo_base_near(ridx, name, base_day, day)
        if b is None:
            continue
        repo_base_day, btup = b
        base_stars = btup[I_STARS] or 0
        incr = cur_stars - base_stars
        if incr <= 0:
            continue
        approx = approx_board or (repo_base_day != base_day)
        rate = int(incr * 100 // base_stars) if base_stars >= RATE_MIN_BASE else None
        cands.append((incr, rate, name, ctup, approx))

    cands.sort(key=lambda x: (-x[0], -(x[3][I_STARS] or 0), x[2]))
    items = []
    for rank, (incr, rate, name, ctup, approx) in enumerate(cands[:TOPN], 1):
        items.append(make_entry(name, rank, ctup, meta, growth=incr, rate=rate,
                                approx=approx, stale=False,
                                series=series_for(ridx, name, day),
                                tag_pages=tag_pages))
    return {"window_start": base_day, "window_days": window_days, "items": items}


def compute_debut_board(names: set, day: str, days: list[str], ridx: dict,
                        meta: dict, day_index: dict[str, int],
                        tag_pages=None) -> dict:
    """'Debut' board — repos entering any board for the first time at `day`
    (their names weren't in any earlier day's board items). Ranked by
    daily-window star growth; repos without a usable base fall to the tail
    sorted by stars and display their star total instead of a delta."""
    i = day_index[day]
    base_day, _, _ = board_base_day(days[: i + 1], day, NOMINAL["daily"])
    rows = []
    for name in names:
        got = repo_value_at(ridx, name, day)
        if not got:
            continue
        cday, ctup = got
        growth, approx = 0, False
        gb = repo_base_near(ridx, name, base_day, day)
        if gb is not None:
            delta = (ctup[I_STARS] or 0) - (gb[1][I_STARS] or 0)
            if delta > 0:
                growth, approx = delta, gb[0] != base_day
        rows.append((growth, ctup, approx, cday != day, name))
    rows.sort(key=lambda r: (-r[0], -(r[1][I_STARS] or 0), r[4]))
    return {"items": [
        make_entry(name, rank, ctup, meta,
                   growth=g or None, rate=None, approx=approx, stale=st,
                   series=series_for(ridx, name, day),
                   tag_pages=tag_pages)
        for rank, (g, ctup, approx, st, name) in enumerate(rows[:TOPN], 1)]}


def material_sig(p: dict, asset_v: str) -> str:
    """Signature of everything visible in the SSR HTML — if it renders on the
    page, it's in here. Excluded on purpose: snapshot_at (changes every run),
    history (hydration-only), board rank numbers, derived growth, stale flags."""
    rel = p.get("latest_release") or {}
    h = {
        "m": {k: (p.get("metrics") or {}).get(k)
              for k in ("forks", "watchers", "prs", "issues", "releases")},
        "rel": [rel.get("tag"), rel.get("name"), rel.get("published_at")],
        # project only the fields SSR actually renders — hidden upstream
        # fields (reactions, labels, state) must not trigger re-renders
        "i": [(i.get("number"), i.get("title"), i.get("comments"),
               str(i.get("created_at"))[:10])
              for i in (p.get("issues") or [])],
        "d": [(i.get("number"), i.get("title"), i.get("comments"),
               str(i.get("created_at"))[:10])
              for i in (p.get("discussions") or [])],
        "nw": [(i.get("source"), i.get("title"), i.get("url"), i.get("hn"),
                i.get("date"), i.get("points"), i.get("comments"))
               for i in (p.get("news") or [])],
        "cm": [(c.get("id"), c.get("body"))
               for c in (p.get("cm_items") or [])],
        # sha of both readme variants (en page uses original, zh translation)
        "rm": p.get("readme_sig") or "",
        # SSR renders only sibling names — boards/rank of siblings must not
        # trigger re-renders (it churns daily)
        "so": sorted(x.get("full_name") for x in (p.get("same_owner") or [])),
        "tp": sorted(p.get("tag_pages") or []),
        "to": p.get("topics"), "de": p.get("description"),
        "la": p.get("language"), "li": p.get("license"),
        "hp": p.get("homepage"), "cr": p.get("created_at"),
        "av": p.get("avatar"), "tv": TEMPLATE_VER, "v": asset_v,
    }
    return hashlib.sha256(json.dumps(h, ensure_ascii=False, sort_keys=True,
                                     default=str).encode()).hexdigest()


def material(p: dict, rec: dict, asset_v: str) -> bool:
    """Long-tail gate: does this repo's SSR page contain a *material* change
    worth re-rendering? Board membership transitions are structural; star
    deltas use a scaled threshold; everything else is signature equality."""
    boards_now = sorted((p.get("boards") or {}).keys())
    if boards_now != sorted(rec.get("boards") or []):
        return True
    rel = p.get("latest_release") or {}
    rel_sig = [rel.get("tag"), rel.get("name"), rel.get("published_at")]
    if rel_sig != rec.get("release_sig"):
        return True
    if material_sig(p, asset_v) != rec.get("sig"):
        return True
    stars = int((p.get("metrics") or {}).get("stars") or 0)
    rs = int(rec.get("rendered_stars") or 0)
    return abs(stars - rs) >= max(50, rs * 0.005)


def month_bounds(month: str) -> tuple[str, str]:
    y, m = int(month[:4]), int(month[5:7])
    first = date(y, m, 1)
    last = date(y + (m == 12), m % 12 + 1, 1) - timedelta(days=1)
    return first.isoformat(), last.isoformat()


# -------------------------------------------------------------------- main ---
def main() -> int:
    ap = argparse.ArgumentParser(description="Rebuild rankings & site data")
    ap.add_argument("--site-base",
                    default=os.environ.get("SITE_BASE") or DEFAULT_SITE_BASE,
                    help="absolute site URL for sitemap/canonical (default: %(default)s)")
    args = ap.parse_args()
    args.site_base = (args.site_base or "").strip() or DEFAULT_SITE_BASE

    day_close, run_at = load_day_closes()
    days = sorted(day_close)
    if not days:
        log("no snapshots found — nothing to build")
        return 1
    day_index = {x: i for i, x in enumerate(days)}
    ridx = build_repo_index(day_close)
    meta = load_repo_meta()
    log(f"days={len(days)} ({days[0]}..{days[-1]}) repos_tracked={len(ridx)} meta={len(meta)}")

    SITE_DATA.mkdir(parents=True, exist_ok=True)
    for sub in ("days", "months", "years"):
        (SITE_DATA / sub).mkdir(parents=True, exist_ok=True)

    months_present = sorted({x[:7] for x in days})
    years_present = sorted({x[:4] for x in days})

    base_url = args.site_base.rstrip("/")
    tpl_index = (SITE_DIR / "index.html").read_text(encoding="utf-8")
    # version asset refs by content hash — stable stamp means unchanged
    # builds produce byte-identical pages (see compute_asset_v)
    asset_v = compute_asset_v()
    tpl_index = re.sub(r'\.(js|css)\?v=[0-9A-Za-z_-]+', rf'.\1?v={asset_v}', tpl_index)
    bdir = SITE_DIR / "b"
    # dated board pages only cover recent history — file count is a hard
    # Cloudflare Pages deploy limit and they grow ~11/day otherwise
    bcut = (d(days[-1]) - timedelta(days=45)).isoformat()
    # drop stale /b pages beyond current history (e.g. after data pruning)
    if bdir.is_dir():
        for stale_html in bdir.glob("*/*.html"):
            if stale_html.stem not in set(days) and stale_html.stem != "index":
                stale_html.unlink()

    # Repo detail pages: every repo whose latest data is within the stale
    # grace window gets a page — board entries link here, so a tracked repo
    # that merely missed today's run shouldn't 404. Computed before the day
    # loop because board items carry tag pills resolved against tag_pages.
    latest_day = days[-1]
    stale_cutoff = (d(latest_day) - timedelta(days=STALE_GRACE_DAYS)).isoformat()
    detail_repos = dict(day_close[latest_day])
    for name in ridx:
        if name in detail_repos:
            continue
        ds0, vs0 = ridx[name]
        if ds0 and ds0[-1] >= stale_cutoff:
            detail_repos[name] = vs0[-1]

    owner_map: dict[str, list[str]] = {}
    for name in detail_repos:
        owner_map.setdefault(name.split("/")[0], []).append(name)

    # shard assignment — sticky per repo (docs/08); populate SHARD_MAP before
    # board computation so every entry carries its target shard host
    shard_state = load_shard_state()
    for name in detail_repos:
        SHARD_MAP[name] = shard_for(shard_state, name)
    n_new = sum(1 for r in shard_state["repos"].values()
                if set(r.keys()) == {"shard"})
    if n_new:
        log(f"shards: {n_new} repos assigned to shard "
            f"{shard_state['active']}(s) this run")

    # Tag index — pre-pass counts repos per topic so repo pages know which
    # tags earn a static page (link) and which stay plain pills.
    tag_map: dict[str, dict] = {}
    for name in detail_repos:
        for t in ((meta.get(name) or {}).get("topics") or []):
            s = tag_slug(t)
            if s:
                tag_map.setdefault(s, {"tag": t, "names": [],
                                       "items": []})["names"].append(name)
    tag_pages = {s for s, e in tag_map.items()
                 if len(e["names"]) >= TAG_MIN_REPOS}
    if len(tag_pages) > TAG_MAX_PAGES:
        keep = sorted(tag_pages, key=lambda s: -len(tag_map[s]["names"]))
        tag_pages = set(keep[:TAG_MAX_PAGES])

    # ---------------- per-day boards ----------------
    daily_top10: dict[str, list] = {}   # month -> [{date, items}]
    month_end_day: dict[str, str] = {}
    for day in days:
        month_end_day[day[:7]] = day  # last write wins → month end

    seen_boards: set[str] = set()
    for day in days:
        boards = compute_boards(day, days, ridx, meta, day_index,
                                tag_pages=tag_pages)
        appearing = {e["full_name"] for blk in boards.values()
                     for e in blk.get("items", [])}
        # day-0 has no earlier boards to diff against — emit an empty debut
        # board rather than a copy of "total" (everything would "debut").
        boards["debut"] = ({"items": []} if day == days[0] else
                           compute_debut_board(appearing - seen_boards, day,
                                               days, ridx, meta, day_index,
                                               tag_pages=tag_pages))
        seen_boards |= appearing
        payload = {
            "date": day,
            "snapshot_at": run_at[day].astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "history_start": days[0],
            "repo_count": len(day_close[day]),
            "boards": boards,
        }
        (SITE_DATA / "days" / f"{day}.json").write_text(
            json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")

        # per-board static page: /b/<board>/<date> — recent history only;
        # older dates stay reachable via the day-picker + data/days/*.json
        for b in ALL_BOARDS:
            items = (boards.get(b) or {}).get("items") or []
            if items and day >= bcut:
                (bdir / b).mkdir(parents=True, exist_ok=True)
                write_shell_pair(
                    render_board_page(b, day, items, days, tpl_index,
                                      base_url, "../../", mlang="en"),
                    render_board_page(b, day, items, days, tpl_index,
                                      base_url, "../../../", mlang="zh"),
                    f"/b/{b}/{day}", base_url, bdir / b / f"{day}.html")

        # collect daily-board top10 for the month summary
        top10 = []
        for e in boards["daily"]["items"][:10]:
            top10.append({
                "owner": e["owner"], "name": e["name"],
                "stars": e["stars"], "growth": e["growth"], "rate": e["rate"],
                "approx": e["approx"], "language": e["language"],
                "shard": e["shard"],
            })
        daily_top10.setdefault(day[:7], []).append({"date": day, "items": top10})

    # ---------------- month files ----------------
    for month in months_present:
        end_day = month_end_day[month]
        first_cal, last_cal = month_bounds(month)
        month_days = [x for x in days if x.startswith(month)]
        first_data_day = month_days[0]
        nominal_days = (d(last_cal) - d(first_cal)).days
        partial = end_day < last_cal

        # month-end boards = reuse the day file we just wrote
        day_payload = json.loads((SITE_DATA / "days" / f"{end_day}.json").read_text(encoding="utf-8"))

        cumulative = compute_span_board(end_day, days, ridx, meta, tag_pages=tag_pages,
                                        base_day=first_data_day,
                                        nominal_days=nominal_days)
        payload = {
            "month": month,
            "month_end": end_day,
            "month_start": first_data_day,
            "days": len(month_days),
            "partial": partial,
            "boards": day_payload["boards"],
            "cumulative": cumulative,
            "daily_top10": daily_top10.get(month, []),
        }
        (SITE_DATA / "months" / f"{month}.json").write_text(
            json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")

    # ---------------- year files ----------------
    for year in years_present:
        year_days = [x for x in days if x.startswith(year)]
        end_day = year_days[-1]
        first_data_day = year_days[0]
        last_cal = f"{year}-12-31"
        nominal_days = (d(last_cal) - d(f"{year}-01-01")).days
        partial = end_day < last_cal

        growth = compute_span_board(end_day, days, ridx, meta, tag_pages=tag_pages,
                                    base_day=first_data_day,
                                    nominal_days=nominal_days)
        payload = {
            "year": year,
            "year_end": end_day,
            "year_start": first_data_day,
            "days": len(year_days),
            "partial": partial,
            "growth": growth,
            "months": [m for m in months_present if m.startswith(year)],
        }
        (SITE_DATA / "years" / f"{year}.json").write_text(
            json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")

    # ---------------- per-repo detail files ----------------
    latest_day = days[-1]
    latest_boards = boards   # last day-loop payload already includes "debut"

    # latest-day board entry pages: /b/<board> (canonical, undated)
    for b in ALL_BOARDS:
        items = (latest_boards.get(b) or {}).get("items") or []
        if items:
            write_shell_pair(
                render_board_page(b, latest_day, items, days, tpl_index,
                                  base_url, "../", dated=False, mlang="en"),
                render_board_page(b, latest_day, items, days, tpl_index,
                                  base_url, "../../", dated=False, mlang="zh"),
                f"/b/{b}", base_url, bdir / f"{b}.html")

    placements: dict[str, dict] = {}
    for b, blk in latest_boards.items():
        for e in blk.get("items", []):
            placements.setdefault(e["full_name"], {})[b] = e["rank"]

    repos_out = SITE_DATA / "repos"
    readme_out = SITE_DATA / "readme"
    repos_out.mkdir(parents=True, exist_ok=True)
    readme_out.mkdir(parents=True, exist_ok=True)
    # legacy single-host locations — repo/tag pages live on shard hosts now;
    # wipe stale copies so they can't be deployed (redirects cover the move)
    for legacy in (SITE_DIR / "repos", SITE_DIR / "tags"):
        if legacy.is_dir():
            shutil.rmtree(legacy)
            log(f"removed legacy {legacy.relative_to(ROOT)}/ (moved to shard)")
    repo_tpl = (SITE_DIR / "repo.html").read_text(encoding="utf-8")
    repo_tpl = re.sub(r'\.(js|css)\?v=[0-9A-Za-z_-]+', rf'.\1?v={asset_v}', repo_tpl)
    base = args.site_base.rstrip("/")
    cm_map = _fetch_comments()
    detail_count = 0
    rendered = skipped = 0
    search_idx: list[dict] = []
    news_idx: list[dict] = []
    for name, cur in detail_repos.items():
        owner, _, repo = name.partition("/")
        m = meta.get(name) or {}
        det = m.get("detail") or {}
        ds, vs = ridx.get(name, ([], []))
        cur_day = ds[-1] if ds else latest_day
        stale = cur_day < latest_day
        # full README texts live in standalone .md files fetched on demand —
        # keeps repo JSON small; fall back to the old 3000-char excerpt
        readme_txt = det.get("readme") or det.get("readme_excerpt")
        readme_zh_txt = det.get("readme_zh")

        growth: dict = {}
        for label, nominal in (("day", 1), ("week", 7), ("month", 30)):
            target = (d(latest_day) - timedelta(days=nominal)).isoformat()
            i = bisect_right(ds, target) - 1
            if i >= 0:
                growth[label] = {
                    "stars": int(cur[I_STARS] or 0) - int(vs[i][I_STARS] or 0),
                    "forks": int(cur[I_FORKS] or 0) - int(vs[i][I_FORKS] or 0),
                    "base_day": ds[i],
                }

        payload = {
            "full_name": name, "owner": owner, "name": repo,
            "shard": SHARD_MAP.get(name, "1"),
            "url": f"https://github.com/{name}",
            "description": m.get("description"),
            "homepage": m.get("homepage"),
            "topics": m.get("topics") or [],
            "tag_pages": sorted({sl for t in (m.get("topics") or [])
                                 if (sl := tag_slug(t)) and sl in tag_pages}),
            "language": cur[I_LANG],
            "license": det.get("license"),
            "avatar": det.get("avatar"),
            "created_at": cur[I_CREATED],
            "pushed_at": m.get("pushed_at"),
            "metrics": {
                "stars": cur[I_STARS], "forks": cur[I_FORKS],
                "watchers": cur[I_WATCHERS], "issues": cur[I_ISSUES],
                "prs": cur[I_PRS], "releases": cur[I_RELEASES],
                "issues_open": _col(cur, I_ISSUES_OPEN),
                "issues_closed": _col(cur, I_ISSUES_CLOSED),
                "prs_open": _col(cur, I_PRS_OPEN),
                "prs_closed": _col(cur, I_PRS_CLOSED),
                "prs_merged": _col(cur, I_PRS_MERGED),
                "discussions": det.get("discussions_total"),
            },
            "growth": growth,
            "history": {
                "dates": ds,
                "stars": [int(v[I_STARS] or 0) for v in vs],
                "forks": [int(v[I_FORKS] or 0) for v in vs],
                "watchers": [v[I_WATCHERS] for v in vs],
                "issues_open": [_col(v, I_ISSUES_OPEN) for v in vs],
                "prs_open": [_col(v, I_PRS_OPEN) for v in vs],
            },
            "boards": placements.get(name) or {},
            "same_owner": sorted(
                ({"full_name": n, "name": n.split("/")[1],
                  "shard": SHARD_MAP.get(n, "1"),
                  "boards": placements.get(n) or {}}
                 for n in owner_map.get(owner, []) if n != name),
                key=lambda x: (x["boards"].get("total") or 9999, x["name"]))[:20],
            "issues": det.get("hot_issues") or [],
            "discussions": det.get("discussions") or [],
            "latest_release": det.get("latest_release"),
            "readme": bool(readme_txt),
            "readme_zh": bool(readme_zh_txt),
            "news": _load_news(owner, repo),
            "stale": stale,
            "snapshot_at": run_at[cur_day].astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "history_start": days[0],
        }
        write_if_changed(
            repos_out / f"{owner}__{repo}.json",
            json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
        detail_count += 1
        for t in (m.get("topics") or []):
            s = tag_slug(t)
            if s in tag_pages:
                tag_map[s]["items"].append({
                    "full_name": name, "owner": owner, "name": repo,
                    "shard": SHARD_MAP.get(name, "1"),
                    "description": m.get("description"),
                    "homepage": m.get("homepage"),
                    "topics": (m.get("topics") or [])[:6],
                    "tag_pages": sorted({s2 for t in (m.get("topics") or [])
                                         if (s2 := tag_slug(t)) and s2 in tag_pages}),
                    "language": cur[I_LANG],
                    "avatar": det.get("avatar"),
                    "created_at": cur[I_CREATED],
                    "stars": cur[I_STARS], "forks": cur[I_FORKS],
                    "watchers": cur[I_WATCHERS], "issues": cur[I_ISSUES],
                    "prs": cur[I_PRS], "releases": cur[I_RELEASES],
                    "stale": stale,
                })
        search_idx.append({
            "n": name,
            "d": (m.get("description") or "")[:160],
            "l": cur[I_LANG],
            "s": int(cur[I_STARS] or 0),
            "f": int(cur[I_FORKS] or 0),
            "w": int(cur[I_WATCHERS] or 0),
            "sh": SHARD_MAP.get(name, "1"),
        })
        nws = [i["title"] for i in (payload["news"] or [])[:8] if i.get("title")]
        if nws:
            news_idx.append({"n": name, "s": int(cur[I_STARS] or 0), "nw": nws})
        if readme_txt:
            (readme_out / f"{owner}__{repo}.md").write_text(
                readme_txt, encoding="utf-8")
        if readme_zh_txt:
            (readme_out / f"{owner}__{repo}.zh.md").write_text(
                readme_zh_txt, encoding="utf-8")
        # SSR pages — one per language shard. Ranked repos re-render every
        # run (growth/rank churn is the content); long-tail repos only on
        # material change (docs/08 §5) — hydration still freshens numbers
        # from the JSON written unconditionally above.
        ssr_payload = dict(payload, readme_excerpt=readme_zh_txt or readme_txt,
                           readme_sig=hashlib.sha256(
                               f"{readme_txt}\x00{readme_zh_txt}".encode()
                           ).hexdigest() if (readme_txt or readme_zh_txt) else "",
                           cm_items=cm_map.get(name) or [],
                           tag_pages=tag_pages)
        rec = shard_state["repos"][name]
        if payload["boards"] or material(ssr_payload, rec, asset_v):
            en_payload = dict(ssr_payload,
                              readme_excerpt=readme_txt or readme_zh_txt)
            zh_changed = write_if_changed(
                SHARDS_DIR / f"zh{payload['shard']}" / "repos"
                / f"{owner}__{repo}.html",
                render_repo_page(ssr_payload, repo_tpl, base, "zh"))
            en_changed = write_if_changed(
                SHARDS_DIR / f"en{payload['shard']}" / "repos"
                / f"{owner}__{repo}.html",
                render_repo_page(en_payload, repo_tpl, base, "en"))
            rel = ssr_payload.get("latest_release") or {}
            rec.update({
                "sig": material_sig(ssr_payload, asset_v),
                "rendered_stars": int(payload["metrics"]["stars"] or 0),
                "boards": sorted(payload["boards"].keys()),
                "release_sig": [rel.get("tag"), rel.get("name"),
                                rel.get("published_at")],
            })
            # sitemap lastmod = last day the served bytes actually changed —
            # skipped long-tail pages keep their older date instead of
            # claiming "modified today" every run
            if zh_changed or en_changed:
                rec["lm"] = latest_day
            rendered += 1
        else:
            skipped += 1

    # Prune *data* artifacts of repos that fell out of detail_repos (dropped
    # from the watchlist long enough ago that snapshots stopped). Repo HTML
    # pages are NEVER pruned — shard URLs are permanent (docs/08); a stale
    # page still shows its last SSR snapshot.
    live = {n.replace("/", "__") for n in detail_repos}
    pruned = 0
    for d_, pat in ((repos_out, "*.json"), (readme_out, "*.md")):
        for f in d_.glob(pat):
            stem = f.stem[:-3] if f.stem.endswith(".zh") else f.stem
            if stem not in live:
                f.unlink(); pruned += 1
    if pruned:
        log(f"pruned {pruned} stale repo artifacts")
    log(f"repo pages: rendered={rendered} skipped={skipped}")

    # Drop dated board pages written by earlier builds beyond the 45-day
    # window (generation is gated on `bcut` above; this prunes the backlog).
    for f in bdir.glob("*/*.html"):
        if f.stem < bcut:
            f.unlink()

    # search indexes — published as open data (the header search box itself
    # queries api-site.zhuikan.com/search remotely). Compact {n,d,l,s} fields
    # cover repo name / owner / language / description for every tracked repo;
    # news titles live in a separate file. Documented in llms.txt.
    (SITE_DATA / "search-index.json").write_text(
        json.dumps(search_idx, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8")
    (SITE_DATA / "search-news.json").write_text(
        json.dumps(news_idx, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8")

    # ---------------- index / sitemap / robots ----------------
    # SSR the landing board into index.html — crawlers (Baidu doesn't run JS)
    # and first paint on slow links get real rows; app.js replaces on hydrate.
    try:
        for b in SSR_BOARDS:
            items = (latest_boards.get(b) or {}).get("items") or []
            if items:
                en_html = inject_index_ssr(b, items[:SSR_TOP], latest_day,
                                           months_present, daily_top10,
                                           asset_v, mlang="en")
                zh_html = inject_index_ssr(b, items[:SSR_TOP], latest_day,
                                           months_present, daily_top10,
                                           asset_v, mlang="zh", rel="../")
                if en_html and zh_html:
                    write_shell_pair(en_html, zh_html, "/", base_url,
                                     SITE_DIR / "index.html")
                break
    except Exception as e:
        log(f"[warn] index SSR failed: {e}")

    # ---------------- per-language static pages ----------------
    lang_count: Counter = Counter()
    for t in detail_repos.values():
        if t[I_LANG]:
            lang_count[t[I_LANG]] += 1
    top_langs = [l for l, n in lang_count.most_common()
                 if n >= LANG_MIN_REPOS][:LANG_TOP]
    langs_meta = []
    langs_dir = SITE_DIR / "langs"
    (SITE_DATA / "langs").mkdir(exist_ok=True)
    for lang in top_langs:
        slug = lang_slug(lang)
        try:
            lb = compute_boards(latest_day, days, ridx, meta, day_index,
                                lang=lang, tag_pages=tag_pages)
            (SITE_DATA / "langs" / f"{slug}.json").write_text(
                json.dumps({"lang": lang, "slug": slug, "date": latest_day,
                            "repo_count": lang_count[lang], "boards": lb},
                           ensure_ascii=False, separators=(",", ":")),
                encoding="utf-8")
            # index.html on disk is already the en-mono output — reuse the
            # pristine bilingual template captured at build start instead
            tpl = re.sub(r'\.(js|css)\?v=[0-9A-Za-z_-]+',
                         rf'.\1?v={asset_v}', tpl_index)
            langs_dir.mkdir(exist_ok=True)
            write_shell_pair(
                render_lang_page(lang, slug, lb, latest_day, tpl, base_url,
                                 rel="../", mlang="en"),
                render_lang_page(lang, slug, lb, latest_day, tpl, base_url,
                                 rel="../../", mlang="zh"),
                f"/langs/{slug}", base_url, langs_dir / f"{slug}.html")
            langs_meta.append({"lang": lang, "slug": slug,
                               "repos": lang_count[lang]})
        except Exception as e:
            log(f"[warn] lang page {lang} failed: {e}")
    if langs_meta:
        log(f"langs: {len(langs_meta)} pages — "
            + ", ".join(l["lang"] for l in langs_meta))

    # ---------------- per-tag static pages (tag shard) ----------------
    # tag{N}.zhuikan.com/tags/<slug> for every GitHub topic shared by
    # ≥TAG_MIN_REPOS tracked repos — repo-page topic pills link here.
    tags_dir = SHARDS_DIR / TAG_SHARD / "tags"
    tags_data_dir = SITE_DATA / "tags"
    tags_data_dir.mkdir(exist_ok=True)
    tags_meta = []
    for slug in sorted(tag_pages):
        e = tag_map[slug]
        items = sorted(e["items"],
                       key=lambda x: -(x.get("stars") or 0))[:TAG_TOP]
        for i, it in enumerate(items, 1):
            it["rank"] = i
        try:
            tags_data_dir.mkdir(exist_ok=True)
            write_if_changed(
                tags_data_dir / f"{slug}.json",
                json.dumps({"tag": e["tag"], "slug": slug,
                            "date": latest_day,
                            "repo_count": len(e["names"]),
                            "boards": {"daily": {"items": items}}},
                           ensure_ascii=False, separators=(",", ":")))
            tags_dir.mkdir(parents=True, exist_ok=True)
            tpl = re.sub(r'\.(js|css)\?v=[0-9A-Za-z_-]+',
                         rf'.\1?v={asset_v}', tpl_index)
            write_if_changed(
                tags_dir / f"{slug}.html",
                render_tag_page(e["tag"], slug, items, latest_day, tpl, base))
            tags_meta.append({"tag": e["tag"], "slug": slug,
                              "repos": len(e["names"])})
        except Exception as exc:
            log(f"[warn] tag page {slug} failed: {exc}")
    # prune pages whose tag dropped below the threshold since last build
    for f in (tags_dir.glob("*.html") if tags_dir.is_dir() else []):
        if f.stem not in tag_pages:
            f.unlink()
    for f in tags_data_dir.glob("*.json"):
        if f.stem not in tag_pages:
            f.unlink()
    # lookup for repo.js — which topic slugs got a static page this build
    (SITE_DATA / "tags-index.json").write_text(
        json.dumps({m["slug"]: {"tag": m["tag"], "repos": m["repos"]}
                    for m in tags_meta},
                   ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8")
    if tags_meta:
        log(f"tags: {len(tags_meta)} pages")

    # Atom feed — debut + daily top of the latest day
    try:
        write_feed(latest_day, latest_boards,
                   run_at[latest_day].astimezone(UTC)
                   .strftime("%Y-%m-%dT%H:%M:%SZ"), base_url)
    except Exception as e:
        log(f"[warn] feed.xml failed: {e}")

    index = {
        "generated_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "site_base": args.site_base,
        "repo_count": len(day_close[days[-1]]),
        "first_day": days[0],
        "latest_day": days[-1],
        "snapshot_days": len(days),
        "dates": days,
        "months": months_present,
        "years": years_present,
        "langs": langs_meta,
        "tags": tags_meta,
    }
    (SITE_DATA / "index.json").write_text(
        json.dumps(index, ensure_ascii=False, indent=1), encoding="utf-8")

    base = args.site_base.rstrip("/")
    # sitemap split per host — www carries only shell pages; each shard dir
    # gets its own sitemap.xml + robots.txt (docs/08)
    def sm_url(loc: str, lastmod: str) -> str:
        return f"  <url><loc>{_esc(loc)}</loc><lastmod>{lastmod}</lastmod></url>"

    sitemap = ['<?xml version="1.0" encoding="UTF-8"?>',
               '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">',
               sm_url(f"{base}/", latest_day), sm_url(f"{base}/zh/", latest_day)]
    # board entry points — latest-day page only, both languages. Dated
    # /b/<board>/<date> archives stay live + interlinked but are kept OUT of
    # the sitemap: they expire after ~45d (bcut) and were ~95% of this
    # sitemap, diluting crawl budget on ephemeral near-duplicate pages.
    for b in ALL_BOARDS:
        if (bdir / f"{b}.html").exists():
            sitemap.append(sm_url(f"{base}/b/{b}", latest_day))
            sitemap.append(sm_url(f"{base}/zh/b/{b}", latest_day))
    # per-language static pages
    for lm in langs_meta:
        sitemap.append(sm_url(f"{base}/langs/{lm['slug']}", latest_day))
        sitemap.append(sm_url(f"{base}/zh/langs/{lm['slug']}", latest_day))
    sitemap.append("</urlset>")
    write_if_changed(SITE_DIR / "sitemap.xml",
                     "\n".join(sitemap) + "\n")

    # robots.txt: open-data site — welcome all crawlers incl. AI/LLM ones (GEO)
    ai_bots = ["GPTBot", "OAI-SearchBot", "ChatGPT-User", "ClaudeBot",
               "Claude-User", "Claude-SearchBot", "PerplexityBot",
               "Perplexity-User", "Google-Extended", "Applebot-Extended",
               "meta-externalagent", "Bytespider", "CCBot"]

    def write_robots(host_dir: Path, host: str) -> None:
        robots = ["# GitHub Trending Rank Radar — open-data project, all crawlers welcome.",
                  "User-agent: *", "Allow: /", ""]
        robots += [f"User-agent: {b}\nAllow: /\n" for b in ai_bots]
        robots.append(f"Sitemap: {host}/sitemap.xml")
        write_if_changed(host_dir / "robots.txt", "\n".join(robots) + "\n")

    write_robots(SITE_DIR, base)

    # repo lastmod backfill — pages rendered before rec["lm"] existed get
    # stamped once with latest_day, then only real byte changes bump it
    # (incl. repos that fell out of detail_repos and keep frozen pages)
    for rec in shard_state["repos"].values():
        rec.setdefault("lm", latest_day)

    # per-shard sitemap + robots — one repo page per line, lastmod = the
    # day its SSR bytes last changed (rec["lm"]); tag pages embed the build
    # date so they legitimately stay on latest_day
    for host_dir in sorted(SHARDS_DIR.iterdir()) if SHARDS_DIR.is_dir() else []:
        if not host_dir.is_dir():
            continue
        host = f"https://{host_dir.name}.{HOST_DOMAIN}"
        sm = ['<?xml version="1.0" encoding="UTF-8"?>',
              '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">']
        rdir = host_dir / "repos"
        if rdir.is_dir():
            for f in sorted(rdir.glob("*.html")):
                rec = shard_state["repos"].get(
                    f.stem.replace("__", "/", 1)) or {}
                sm.append(sm_url(f"{host}/repos/{f.stem}",
                                 rec.get("lm") or latest_day))
        tdir = host_dir / "tags"
        if tdir.is_dir():
            for f in sorted(tdir.glob("*.html")):
                sm.append(sm_url(f"{host}/tags/{f.stem}", latest_day))
        sm.append("</urlset>")
        write_if_changed(host_dir / "sitemap.xml", "\n".join(sm) + "\n")
        write_robots(host_dir, host)

    # sticky shard state — committed by the workflow's `git add -A`
    write_if_changed(
        SHARDS_FILE,
        json.dumps(shard_state, ensure_ascii=False, indent=1,
                   sort_keys=True) + "\n")

    log(f"site/data written: {len(days)} days, {len(months_present)} months, "
        f"{len(years_present)} years, {detail_count} repo details")
    return 0


if __name__ == "__main__":
    sys.exit(main())
