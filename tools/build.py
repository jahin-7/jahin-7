#!/usr/bin/env python3
"""Draws the stats on my GitHub profile and fills in the activity list.

It reads my public activity from the GitHub API (contribution calendar, commit
times, languages, recent events), draws light and dark SVGs into assets/ and
fills the marked blocks in README.md. A GitHub Action runs it every six hours.
Text is shaped with HarfBuzz and written out as outlines, so GitHub never has
to load a font. Only public repos are read, so private work shows up as a
single total and nothing else.

    pip install fonttools uharfbuzz
    python tools/build.py              # fetch, then draw (uses GITHUB_TOKEN or `gh auth token`)
    python tools/build.py --offline    # redraw from data/stats.json
"""

import json
import math
import os
import subprocess
import sys
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import uharfbuzz as hb
from fontTools.pens.svgPathPen import SVGPathPen
from fontTools.ttLib import TTFont
from fontTools.varLib import instancer

USER = "jahin-7"
ROOT = Path(__file__).resolve().parent.parent
FONT_DIR = ROOT / "tools" / "fonts"
DATA = ROOT / "data" / "stats.json"
OUT = ROOT / "assets"
API = "https://api.github.com"
GOOGLE_FONTS = "https://raw.githubusercontent.com/google/fonts/main/ofl/"

# role: (file in google/fonts, axes to pin)
FONTS = {
    "display": ("hubotsans/HubotSans[wdth,wght].ttf", {"wght": 700, "wdth": 100}),
    "title": ("hubotsans/HubotSans[wdth,wght].ttf", {"wght": 600, "wdth": 100}),
    "sans": ("monasans/MonaSans[wdth,wght].ttf", {"wght": 400, "wdth": 100}),
    "sans_b": ("monasans/MonaSans[wdth,wght].ttf", {"wght": 600, "wdth": 100}),
    "num": ("monasans/MonaSans[wdth,wght].ttf", {"wght": 700, "wdth": 100}),
    "mono": ("geistmono/GeistMono[wght].ttf", {"wght": 400}),
    "mono_m": ("geistmono/GeistMono[wght].ttf", {"wght": 500}),
}

# Primer neutrals, GitHub's contribution greens, and the validated categorical order
LIGHT = dict(
    name="light", page="#ffffff", ink="#1f2328", ink2="#59636e", muted="#6e7781", hair="#d1d9e0",
    grid="#eaeef2", base="#c8d1da", fill="#f6f8fa", accent="#1f883d", other="#8c959f",
    levels=["#eff2f5", "#aceebb", "#4ac26b", "#2da44e", "#116329"],
    series=["#2a78d6", "#eb6834", "#1baf7a", "#eda100", "#e87ba4"],
    merged="#8250df", open="#1a7f37", closed="#d1242f",
)
DARK = dict(
    name="dark", page="#0d1117", ink="#f0f6fc", ink2="#9198a1", muted="#848d97", hair="#3d444d",
    grid="#21262d", base="#3d444d", fill="#151b23", accent="#3fb950", other="#6e7781",
    levels=["#151b23", "#033a16", "#196c2e", "#2ea043", "#56d364"],
    series=["#3987e5", "#d95926", "#199e70", "#c98500", "#d55181"],
    merged="#a371f7", open="#3fb950", closed="#f85149",
)

EASE = "cubic-bezier(.2,.75,.2,1)"
LEVELS = ["NONE", "FIRST_QUARTILE", "SECOND_QUARTILE", "THIRD_QUARTILE", "FOURTH_QUARTILE"]
WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]


# ---------------------------------------------------------------- data


def token():
    if os.environ.get("GITHUB_TOKEN"):
        return os.environ["GITHUB_TOKEN"]
    return subprocess.run(["gh", "auth", "token"], capture_output=True, text=True, check=True).stdout.strip()


def request(url, tok, body=None):
    headers = {"Authorization": f"Bearer {tok}", "Accept": "application/vnd.github+json",
               "X-GitHub-Api-Version": "2022-11-28", "User-Agent": USER}
    req = urllib.request.Request(url, data=json.dumps(body).encode() if body else None, headers=headers)
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def get(path, tok, **params):
    return request(f"{API}{path}" + (f"?{urllib.parse.urlencode(params)}" if params else ""), tok)


CALENDAR = """
query($login: String!) {
  user(login: $login) {
    contributionsCollection {
      contributionCalendar { totalContributions weeks { contributionDays { date contributionCount contributionLevel } } }
      totalCommitContributions totalPullRequestContributions totalIssueContributions
      totalPullRequestReviewContributions totalRepositoryContributions restrictedContributionsCount
    }
  }
}"""


MONTH = """
query($login: String!, $from: DateTime!, $to: DateTime!) {
  user(login: $login) {
    contributionsCollection(from: $from, to: $to) {
      restrictedContributionsCount
      commitContributionsByRepository(maxRepositories: 100) { repository { nameWithOwner isPrivate } contributions { totalCount } }
      pullRequestContributionsByRepository(maxRepositories: 100) {
        repository { nameWithOwner isPrivate } contributions(first: 100) { totalCount nodes { pullRequest { state } } } }
      issueContributionsByRepository(maxRepositories: 100) {
        repository { nameWithOwner isPrivate } contributions(first: 100) { totalCount nodes { issue { state } } } }
      pullRequestReviewContributionsByRepository(maxRepositories: 100) { repository { nameWithOwner isPrivate } contributions { totalCount } }
      repositoryContributions(first: 100) { nodes { repository { nameWithOwner isPrivate } } }
    }
  }
}"""


def fetch_month(tok, start, end):
    """What GitHub's "Contribution activity" timeline shows for one month. Private repo names are dropped."""
    out = request(f"{API}/graphql", tok, {"query": MONTH, "variables": {
        "login": USER, "from": start.isoformat(), "to": end.isoformat()}})
    if "errors" in out:
        raise RuntimeError(out["errors"])
    c = out["data"]["user"]["contributionsCollection"]

    def rows(items, kind=None):
        found = []
        for item in items:
            repo = item["repository"]
            row = {"repo": None if repo["isPrivate"] else repo["nameWithOwner"], "count": item["contributions"]["totalCount"]}
            if kind:
                row["states"] = dict(Counter(n[kind]["state"] for n in item["contributions"]["nodes"]))
            found.append(row)
        return found

    return {
        "start": start.date().isoformat(), "private": c["restrictedContributionsCount"],
        "commits": rows(c["commitContributionsByRepository"]),
        "prs": rows(c["pullRequestContributionsByRepository"], "pullRequest"),
        "issues": rows(c["issueContributionsByRepository"], "issue"),
        "reviews": rows(c["pullRequestReviewContributionsByRepository"]),
        "created": [None if n["repository"]["isPrivate"] else n["repository"]["nameWithOwner"]
                    for n in c["repositoryContributions"]["nodes"]],
    }


def fetch():
    tok = token()
    now = datetime.now(timezone.utc)
    out = request(f"{API}/graphql", tok, {"query": CALENDAR, "variables": {"login": USER}})
    if "errors" in out:
        raise RuntimeError(out["errors"])
    cc = out["data"]["user"]["contributionsCollection"]

    # STATS_TOKEN is optional. If it can read private repos, their commit times count
    # towards the punch card, but the repo names are dropped right here.
    private_ok = bool(os.environ.get("STATS_TOKEN"))
    commits = []
    since = (now - timedelta(days=365)).date().isoformat()
    for page in range(1, 11):
        res = get("/search/commits", os.environ.get("STATS_TOKEN") or tok, q=f"author:{USER} author-date:>={since}",
                  sort="author-date", order="desc", per_page=100, page=page)
        for i in res["items"]:
            private = i["repository"]["private"]
            if private and not private_ok:
                continue
            commits.append({"at": i["commit"]["author"]["date"], "repo": None if private else i["repository"]["full_name"]})
        if len(res["items"]) < 100:
            break

    repos = [r for r in get(f"/users/{USER}/repos", tok, type="owner", per_page=100)
             if not r["fork"] and not r["private"] and r["name"] != USER]
    languages = Counter()
    for r in repos:
        languages.update(get(f"/repos/{r['full_name']}/languages", tok))

    events, titles = [], {}
    for e in get(f"/users/{USER}/events/public", tok, per_page=100):
        p = e["payload"]
        item = {"type": e["type"], "at": e["created_at"], "repo": e["repo"]["name"], "action": p.get("action"),
                "ref_type": p.get("ref_type")}
        if p.get("issue"):
            item.update(number=p["issue"]["number"], title=p["issue"]["title"], url=p["issue"]["html_url"])
        elif p.get("pull_request"):
            api_url = p["pull_request"]["url"]
            if api_url not in titles and len(titles) < 25:
                pr = request(api_url, tok)
                titles[api_url] = (pr["title"], pr["html_url"])
            if api_url in titles:
                item.update(number=p["pull_request"]["number"], title=titles[api_url][0], url=titles[api_url][1])
        if e["type"] == "ReleaseEvent":
            item.update(title=p["release"]["tag_name"], url=p["release"]["html_url"])
        events.append(item)

    this_month = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    last_month = (this_month - timedelta(days=1)).replace(day=1)
    months = [fetch_month(tok, this_month, now), fetch_month(tok, last_month, this_month)]

    return {
        "fetched": now.isoformat(timespec="seconds"),
        "months": months,
        "calendar": [{"date": d["date"], "count": d["contributionCount"], "level": LEVELS.index(d["contributionLevel"])}
                     for w in cc["contributionCalendar"]["weeks"] for d in w["contributionDays"]],
        "totals": {
            "all": cc["contributionCalendar"]["totalContributions"],
            "commits": cc["totalCommitContributions"], "prs": cc["totalPullRequestContributions"],
            "issues": cc["totalIssueContributions"], "reviews": cc["totalPullRequestReviewContributions"],
            "repos": cc["totalRepositoryContributions"], "private": cc["restrictedContributionsCount"],
        },
        "commits": commits,
        "languages": dict(languages.most_common()),
        "repo_count": len(repos),
        "events": events,
    }


def parse_time(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def summarize_month(m):
    skip = f"{USER}/{USER}"

    def public(rows):
        return sorted((r for r in rows if r["repo"] and r["repo"] != skip), key=lambda r: -r["count"])

    kinds = ("commits", "prs", "issues", "reviews")
    out = {k: public(m[k]) for k in kinds}
    out["start"] = date.fromisoformat(m["start"])
    out["created"] = [r for r in m["created"] if r and r != skip]
    out["private"] = (m["private"] + sum(r["count"] for k in kinds for r in m[k] if r["repo"] is None)
                      + sum(1 for r in m["created"] if r is None))
    out["public"] = sum(r["count"] for k in kinds for r in out[k]) + len(out["created"])
    return out


class Stats:
    """Everything the graphics need, worked out once from the raw data."""

    def __init__(self, raw):
        self.raw = raw
        self.fetched = parse_time(raw["fetched"])
        self.all_commits = [(parse_time(c["at"]), c["repo"]) for c in raw["commits"]]
        # public commits, minus the ones to this profile repo
        self.commits = [(t, repo) for t, repo in self.all_commits if repo and repo != f"{USER}/{USER}"]
        offsets = Counter(t.utcoffset() for t, _ in self.all_commits)
        self.tz = timezone(offsets.most_common(1)[0][0] if offsets else timedelta(0))
        self.now = self.fetched.astimezone(self.tz)
        self.today = self.now.date()

        cal = raw["calendar"]
        self.calendar = cal
        counts = [d["count"] for d in cal]
        run = longest = 0
        for c in counts:
            run = run + 1 if c else 0
            longest = max(longest, run)
        self.longest = longest
        i = len(counts) - 1
        if i >= 0 and counts[i] == 0:  # today isn't over yet
            i -= 1
        streak = 0
        while i >= 0 and counts[i]:
            streak += 1
            i -= 1
        self.streak = streak
        best = max(cal, key=lambda d: d["count"]) if cal else {"date": "", "count": 0}
        self.best_day = (date.fromisoformat(best["date"]), best["count"]) if best["date"] else None

        # commits by weekday and hour, in the time zone each commit was made in
        self.punch = [[0] * 24 for _ in range(7)]
        for t, _ in self.all_commits:
            self.punch[t.weekday()][t.hour] += 1
        by_hour = [sum(self.punch[d][h] for d in range(7)) for h in range(24)]
        self.window = max(range(24), key=lambda h: sum(by_hour[(h + k) % 24] for k in range(4)))
        self.busiest_weekday = max(range(7), key=lambda d: sum(self.punch[d]))

        start = self.today - timedelta(days=29)
        self.days30 = [start + timedelta(days=k) for k in range(30)]
        recent = [(t.astimezone(self.tz).date(), repo) for t, repo in self.commits]
        per_day = Counter(d for d, _ in recent if d >= start)
        self.daily = [per_day[d] for d in self.days30]
        self.top_repos = Counter(repo for d, repo in recent if d >= start).most_common(3)

        langs = [(k, v) for k, v in raw["languages"].items() if k != "Jupyter Notebook"]
        total = sum(v for _, v in langs) or 1
        top = langs[:5]
        rest = sum(v for _, v in langs[5:])
        self.languages = [(k, v / total) for k, v in top] + ([("Other", rest / total)] if rest else [])

        last = max(self.commits, default=None)
        self.last_push = (last[0].astimezone(self.tz), last[1]) if last else None
        times = [parse_time(e["at"]) for e in raw["events"]] + [t for t, _ in self.commits]
        self.last_active = max(times).astimezone(self.tz) if times else None

        per_month = Counter()
        for day in cal:
            per_month[day["date"][:7]] += day["count"]
        self.per_month = [(date.fromisoformat(k + "-01"), per_month[k]) for k in sorted(per_month)[-12:]]
        months = [summarize_month(m) for m in raw.get("months", [])]
        # early in a month there's little to show, so fall back to the month before
        self.month = months[0] if months and (months[0]["public"] >= 5 or len(months) == 1) else (months[1] if months else None)

    def hour_label(self, h):
        h %= 24
        return "12 am" if h == 0 else "12 pm" if h == 12 else f"{h % 12} {'am' if h < 12 else 'pm'}"

    def day_label(self, d):
        return f"{d.strftime('%b')} {d.day}"

    def offset_label(self):
        minutes = int(self.tz.utcoffset(None).total_seconds() // 60)
        sign = "+" if minutes >= 0 else "-"
        h, m = divmod(abs(minutes), 60)
        return f"UTC{sign}{h}" + (f":{m:02d}" if m else "")

    def status(self):
        parts = []
        if self.last_active and self.last_active.date() == self.today:
            parts.append("active today")
        elif self.last_active:
            parts.append(f"last active {self.day_label(self.last_active.date())}")
        if self.streak > 1:
            parts.append(f"{self.streak}-day streak")
        if self.last_push:
            parts.append(f"last push: {self.last_push[1].split('/')[-1]}")
        return "  ·  ".join(parts)


# ---------------------------------------------------------------- drawing kit


def num(v, places=2):
    s = f"{v:.{places}f}".rstrip("0").rstrip(".")
    return "0" if s in ("", "-0") else s


def esc(s):
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


def anim(*items):
    """style attribute for CSS animations given as (name, duration, delay[, timing and fill])."""
    parts = []
    for name, dur, delay, *extra in items:
        parts.append(f"{name} {num(dur)}s {num(delay)}s {extra[0] if extra else 'both ' + EASE}")
    return f' style="animation:{", ".join(parts)}"'


class Font:
    def __init__(self, src, axes):
        name = Path(src).stem.split("[")[0] + "".join(f"-{k}{v}" for k, v in sorted(axes.items()))
        path = FONT_DIR / f"{name}.ttf"
        if not path.exists():
            FONT_DIR.mkdir(parents=True, exist_ok=True)
            raw = FONT_DIR / Path(src).name
            if not raw.exists():
                urllib.request.urlretrieve(GOOGLE_FONTS + urllib.parse.quote(src), raw)
            instancer.instantiateVariableFont(TTFont(raw), axes).save(path)
        self.key = name
        self.tt = TTFont(path)
        self.upem = self.tt["head"].unitsPerEm
        self.glyph_set = self.tt.getGlyphSet()
        self.order = self.tt.getGlyphOrder()
        self.hb = hb.Font(hb.Face(path.read_bytes()))
        self.hb.scale = (self.upem, self.upem)
        self.outlines = {}

    def shape(self, text, tracking=0.0, features=None):
        buf = hb.Buffer()
        buf.add_str(text)
        buf.guess_segment_properties()
        hb.shape(self.hb, buf, {"kern": True, "liga": True, **(features or {})})
        glyphs, x = [], 0.0
        for info, pos in zip(buf.glyph_infos, buf.glyph_positions):
            if info.codepoint == 0:
                raise ValueError(f"{self.key} has no glyph for {text[info.cluster]!r} in {text!r}")
            glyphs.append((info.codepoint, x + pos.x_offset, pos.y_offset))
            x += pos.x_advance + tracking
        return glyphs, (x - tracking if glyphs else 0.0)

    def outline(self, gid):
        if gid not in self.outlines:
            pen = SVGPathPen(self.glyph_set, ntos=lambda v: str(round(v)))
            self.glyph_set[self.order[gid]].draw(pen)
            self.outlines[gid] = pen.getCommands()
        return self.outlines[gid]


_fonts = {}


def font(role):
    if role not in _fonts:
        _fonts[role] = Font(*FONTS[role])
    return _fonts[role]


def measure(role, text, size, tracking=0.0):
    f = font(role)
    return f.shape(text, tracking * f.upem / size)[1] * size / f.upem


def wrap(role, text, size, width):
    lines, line = [], ""
    for word in text.split(" "):
        trial = f"{line} {word}".strip()
        if line and measure(role, trial, size) > width:
            lines.append(line)
            line = word
        else:
            line = trial
    return lines + [line]


class Doc:
    def __init__(self, w, h, title, desc):
        self.w, self.h, self.title, self.desc = w, h, title, desc
        self.ids, self.defs, self.parts, self.css = {}, [], [], []

    def add(self, s):
        self.parts.append(s)

    def glyph(self, role, gid):
        k = (font(role).key, gid)
        if k not in self.ids:
            d = font(role).outline(gid)
            self.ids[k] = f"g{len(self.ids)}" if d else None
            if d:
                self.defs.append(f'<path id="{self.ids[k]}" d="{d}"/>')
        return self.ids[k]

    def text(self, role, s, x, y, size, fill, anchor="start", tracking=0.0, attrs="", limit=None, features=None):
        """Draws a run of text and returns its width."""
        f = font(role)
        glyphs, width = f.shape(s, tracking * f.upem / size, features)
        k = size / f.upem
        w = width * k
        x -= {"start": 0, "middle": w / 2, "end": w}[anchor]
        if limit is not None and x + w > limit + 0.01:
            raise ValueError(f"text runs past {limit} ({x:.1f}+{w:.1f}): {s!r}")
        uses = "".join(
            f'<use href="#{ref}" x="{round(gx)}"' + (f' y="{gy}"' if gy else "") + "/>"
            for gid, gx, gy in glyphs if (ref := self.glyph(role, gid))
        )
        self.add(f'<g{attrs}><g transform="translate({num(x)} {num(y)}) scale({num(k, 5)} {num(-k, 5)})" '
                 f'fill="{fill}">{uses}</g></g>')
        return w

    def letters(self, role, s, x, y, size, fill, delay, step):
        """Text with one group per glyph, so each letter can rise on its own."""
        f = font(role)
        glyphs, width = f.shape(s)
        k = size / f.upem
        for i, (gid, gx, gy) in enumerate(glyphs):
            ref = self.glyph(role, gid)
            if ref:
                self.add(f'<g{anim(("riseL", 0.9, delay + i * step))}><g transform="translate({num(x + gx * k)} '
                         f'{num(y - gy * k)}) scale({num(k, 5)} {num(-k, 5)})" fill="{fill}"><use href="#{ref}"/></g></g>')
        return width * k

    def svg(self):
        return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {self.w} {self.h}" width="{self.w}" '
                f'height="{self.h}" role="img" aria-labelledby="title desc" fill="none">'
                f'<title id="title">{esc(self.title)}</title><desc id="desc">{esc(self.desc)}</desc>'
                f"<style>{BASE_CSS}{''.join(self.css)}</style><defs>{''.join(self.defs)}</defs>{''.join(self.parts)}</svg>")


BASE_CSS = (
    "@keyframes fade{from{opacity:0}}"
    "@keyframes rise{from{opacity:0;transform:translateY(8px)}}"
    "@keyframes riseL{from{opacity:0;transform:translateY(22px)}}"
    "@keyframes grow{from{transform:scaleY(0)}}"
    "@keyframes growx{from{transform:scaleX(0)}}"
    "@keyframes pop{0%{opacity:0;transform:scale(0)}55%{opacity:1;transform:scale(1.35)}100%{transform:scale(1)}}"
    "@keyframes draw{from{stroke-dashoffset:1.02}}"
    "@keyframes ping{0%{opacity:.7;transform:scale(1)}70%,100%{opacity:0;transform:scale(2.8)}}"
    "@keyframes blip{0%,100%{transform:none}5%{transform:scale(1.45)}12%{transform:none}}"
    ".fb,.fbb,.fbl{transform-box:fill-box}"
    ".fb{transform-origin:50% 50%}.fbb{transform-origin:50% 100%}.fbl{transform-origin:0 50%}"
    ".d{stroke-dasharray:1 1.05}"
    "@media (prefers-reduced-motion:reduce){*{animation:none!important}.loop{display:none}}"
)


def rounded_rect(x, y, w, h, r):
    r = min(r, w / 2, h / 2)
    return (f"M{num(x + r)} {num(y)}H{num(x + w - r)}A{num(r)} {num(r)} 0 0 1 {num(x + w)} {num(y + r)}"
            f"V{num(y + h - r)}A{num(r)} {num(r)} 0 0 1 {num(x + w - r)} {num(y + h)}H{num(x + r)}"
            f"A{num(r)} {num(r)} 0 0 1 {num(x)} {num(y + h - r)}V{num(y + r)}A{num(r)} {num(r)} 0 0 1 {num(x + r)} {num(y)}Z")


def bar(x, top, w, base, r=4):
    """A column with a rounded data end and a square baseline."""
    r = min(r, base - top, w / 2)
    return (f"M{num(x)} {num(base)}V{num(top + r)}A{num(r)} {num(r)} 0 0 1 {num(x + r)} {num(top)}"
            f"H{num(x + w - r)}A{num(r)} {num(r)} 0 0 1 {num(x + w)} {num(top + r)}V{num(base)}Z")


def wave(x, y, width, period, amp, step=2):
    return "".join(f"{'M' if j == 0 else 'L'}{num(x + j * step, 1)} {num(y + amp * math.sin(j * step * math.tau / period), 2)}"
                   for j in range(int(width / step) + 1))


def odometer(d, t, value, x, base, size, delay, key):
    """Digits that roll up to the value, like a counter."""
    f = font("num")
    s = f"{value:,}"
    glyphs, width = f.shape(s, features={"tnum": True})
    k = size / f.upem
    lh = size * 1.15
    d.defs.append(f'<clipPath id="{key}"><rect x="{num(x - 2)}" y="{num(base - size * 0.8)}" '
                  f'width="{num(width * k + 4)}" height="{num(size * 1.02)}"/></clipPath>')
    cols = []
    digit_index = 0
    for (gid, gx, _), ch in zip(glyphs, s):
        gxp = x + gx * k
        if not ch.isdigit():
            cols.append(f'<g transform="translate({num(gxp)} {num(base)}) scale({num(k, 5)} {num(-k, 5)})">'
                        f'<use href="#{d.glyph("num", gid)}"/></g>')
            continue
        target = int(ch)
        seq = list(range(10)) * digit_index + list(range(target + 1))
        n = len(seq) - 1
        d.css.append(f"@keyframes {key}{digit_index}{{from{{transform:translateY({num(-n * lh)}px)}}}}")
        strip = "".join(
            f'<g transform="translate({num(gxp)} {num(base + (n - j) * lh)}) scale({num(k, 5)} {num(-k, 5)})">'
            f'<use href="#{d.glyph("num", f.shape(str(v), features={"tnum": True})[0][0][0])}"/></g>'
            for j, v in enumerate(seq)
        )
        cols.append(f'<g{anim((f"{key}{digit_index}", 1.3 + 0.35 * digit_index, delay, "both cubic-bezier(.2,.8,.1,1)"))}>{strip}</g>')
        digit_index += 1
    d.add(f'<g clip-path="url(#{key})" fill="{t["ink"]}">{"".join(cols)}</g>')
    return width * k


# ---------------------------------------------------------------- header


def header(t, st):
    W, H = 840, 228
    d = Doc(W, H, "Rashid Azraf",
            f"Rashid Azraf (@{USER}). I build apps and small ML models for everyday problems, mostly in Bangladesh. "
            f"{st.status().replace('  ·  ', ', ').capitalize()}.")
    d.text("mono_m", f"@{USER}", 2, 48, 13, t["muted"], tracking=0.4, attrs=anim(("rise", 0.7, 0.05)))
    x = d.letters("display", "Rashid", 0, 104, 58, t["ink"], 0.15, 0.05)
    x += measure("display", " ", 58)
    d.letters("display", "Azraf", x, 104, 58, t["ink"], 0.45, 0.05)
    tagline = "I build apps and small ML models for everyday problems, mostly in Bangladesh."
    for i, line in enumerate(wrap("sans", tagline, 16.5, 420)):
        d.text("sans", line, 2, 140 + i * 23, 16.5, t["ink2"], attrs=anim(("rise", 0.8, 0.7 + i * 0.1)), limit=440)

    # live status
    sy = 202
    d.add(f'<circle cx="7" cy="{sy - 4.5}" r="4" fill="{t["accent"]}"{anim(("pop", 0.5, 1.1))}/>'
          f'<circle class="fb loop" cx="7" cy="{sy - 4.5}" r="4" fill="{t["accent"]}"'
          f'{anim(("ping", 2.2, 1.6, "infinite ease-out"))}/>')
    d.text("mono", st.status(), 20, sy, 12.5, t["ink2"], attrs=anim(("fade", 0.8, 1.15)), limit=470)

    # the last 26 weeks of the contribution calendar, as dots
    weeks = [st.calendar[i:i + 7] for i in range(0, len(st.calendar), 7)][-26:]
    gap, r0 = 13.6, 4.6
    gx = W - 4 - r0 - (len(weeks) - 1) * gap
    gy = 74
    d.css.append("@keyframes sweep{0%{opacity:0;transform:none}6%{opacity:1}"
                 f"28%{{opacity:1;transform:translateX({num(len(weeks) * gap)}px)}}32%,100%{{opacity:0;"
                 f"transform:translateX({num(len(weeks) * gap)}px)}}}}")
    shown_month = None
    dots = []
    for c, week in enumerate(weeks):
        first = date.fromisoformat(week[0]["date"])
        if first.month != shown_month and first.day <= 7 and c < len(weeks) - 2:
            d.text("mono", first.strftime("%b"), gx + c * gap - r0, gy - 14, 10, t["muted"],
                   attrs=anim(("fade", 0.6, 0.4 + c * 0.03)))
            shown_month = first.month
        for row, day in enumerate(week):
            lvl = day["level"]
            r = [1.7, 3.4, 4.0, 4.4, 4.8][lvl]
            cx, cy = gx + c * gap, gy + row * gap
            style = [("pop", 0.45, 0.35 + c * 0.035 + row * 0.01)]
            if lvl:
                style.append(("blip", 8, 2.5 + 8 * 0.28 * (c + 0.5) / len(weeks), "infinite ease-out"))
            dots.append(f'<circle class="fb" cx="{num(cx)}" cy="{num(cy)}" r="{r}" fill="{t["levels"][lvl]}"'
                        f'{anim(*style)}/>')
    d.add("".join(dots))
    lx, ly = gx + (len(weeks) - 1) * gap, gy + (len(weeks[-1]) - 1) * gap
    d.add(f'<circle class="fb loop" cx="{num(lx)}" cy="{num(ly)}" r="4.8" stroke="{t["accent"]}" stroke-width="1.2"'
          f'{anim(("ping", 2.2, 2, "infinite ease-out"))}/>')
    d.text("mono", f"{st.raw['totals']['all']:,} contributions in the last year", W - 4, gy + 6 * gap + 26, 10.5,
           t["muted"], anchor="end", attrs=anim(("fade", 0.8, 1.3)))
    return d


# ---------------------------------------------------------------- cards

CW, CH, PAD = 420, 270, 22


def card(t, title, note, alt):
    d = Doc(CW, CH, title, alt)
    d.add(f'<path class="d" d="{rounded_rect(0.5, 0.5, CW - 1, CH - 1, 14)}" pathLength="1" stroke="{t["hair"]}"'
          f'{anim(("draw", 1.2, 0))}/>')
    d.text("title", title, PAD, 42, 19, t["ink"], attrs=anim(("rise", 0.7, 0.1)))
    if note:
        d.text("mono_m", note, CW - PAD, 41, 9.5, t["muted"], anchor="end", tracking=0.8, attrs=anim(("fade", 0.7, 0.3)))
    return d


def swatch(d, x, y, color, delay, shape="square"):
    mark = (f'<rect x="{num(x)}" y="{num(y - 9)}" width="10" height="10" rx="2.5" fill="{color}"/>' if shape == "square"
            else f'<circle cx="{num(x + 5)}" cy="{num(y - 4)}" r="4.5" fill="{color}"/>')
    d.add(f'<g{anim(("fade", 0.6, delay))}>{mark}</g>')


def contributions(t, st):
    tot = st.raw["totals"]
    parts = [("Private repos", tot["private"], t["other"]), ("Commits", tot["commits"], t["series"][0]),
             ("Pull requests", tot["prs"], t["series"][1]), ("Issues", tot["issues"], t["series"][2]),
             ("Reviews and new repos", tot["reviews"] + tot["repos"], t["series"][3])]
    parts = [p for p in parts if p[1]]
    d = card(t, "Contributions", "LAST 12 MONTHS",
             f"{tot['all']:,} contributions in the last 12 months. Current streak {st.streak} days, longest "
             f"{st.longest} days. " + ", ".join(f"{name}: {v}" for name, v, _ in parts) + ".")
    odometer(d, t, tot["all"], PAD, 112, 54, 0.5, "odo")
    d.text("sans", "contributions", PAD + 1, 136, 13, t["ink2"], attrs=anim(("fade", 0.7, 0.9)))
    for i, (label, value) in enumerate((("Current streak", f"{st.streak} day{'s' * (st.streak != 1)}"),
                                        ("Longest streak", f"{st.longest} days"))):
        x = 206 + i * 100
        d.text("sans", label, x, 78, 11.5, t["muted"], attrs=anim(("fade", 0.6, 0.6 + i * 0.1)), limit=CW - PAD)
        d.text("sans_b", value, x, 102, 19, t["ink"], attrs=anim(("rise", 0.6, 0.7 + i * 0.1)), limit=CW - PAD + 2)
    if st.best_day:
        bd, bc = st.best_day
        d.text("sans", f"Best day: {st.day_label(bd)}, {bc} contributions", 206, 130, 11.5, t["muted"],
               attrs=anim(("fade", 0.6, 0.9)), limit=CW - PAD)

    # where they came from
    y, h = 160, 12
    total = sum(v for _, v, _ in parts)
    x0, span = PAD, CW - 2 * PAD - 2 * (len(parts) - 1)
    x = x0
    for i, (name, v, color) in enumerate(parts):
        w = max(2.5, span * v / total)
        rl = 4 if i == 0 else 0
        rr = 4 if i == len(parts) - 1 else 0
        path = (f"M{num(x + rl)} {y}H{num(x + w - rr)}" + (f"A{rr} {rr} 0 0 1 {num(x + w)} {y + rr}V{y + h - rr}A{rr} {rr} 0 0 1 {num(x + w - rr)} {y + h}" if rr else f"V{y + h}")
                + f"H{num(x + rl)}" + (f"A{rl} {rl} 0 0 1 {num(x)} {y + h - rl}V{y + rl}A{rl} {rl} 0 0 1 {num(x + rl)} {y}" if rl else f"H{num(x)}V{y}") + "Z")
        d.add(f'<path class="fbl" d="{path}" fill="{color}"{anim(("growx", 0.6, 1.0 + i * 0.15))}/>')
        x += w + 2
    for i, (name, v, color) in enumerate(parts):
        col, row = i % 2, i // 2
        lx, ly = PAD + col * 192, 200 + row * 22
        swatch(d, lx, ly, color, 1.2 + i * 0.08)
        w = d.text("sans", name, lx + 16, ly, 12, t["ink2"], attrs=anim(("fade", 0.6, 1.2 + i * 0.08)))
        d.text("sans_b", f"{v:,}", lx + 16 + w + 6, ly, 12, t["ink"], attrs=anim(("fade", 0.6, 1.25 + i * 0.08)),
               limit=lx + 188)
    return d


def punchcard(t, st):
    n = len(st.commits)
    w0 = st.window
    headline = (f"Mostly {st.hour_label(w0)} to {st.hour_label(w0 + 4)}, busiest on "
                f"{['Mondays', 'Tuesdays', 'Wednesdays', 'Thursdays', 'Fridays', 'Saturdays', 'Sundays'][st.busiest_weekday]}")
    d = card(t, "When I'm active", f"LOCAL TIME, {st.offset_label()}",
             f"When I commit: {headline.lower()}, from {len(st.all_commits)} commits in the last 12 months (local time).")
    d.text("sans_b", headline, PAD, 70, 13, t["ink"], attrs=anim(("rise", 0.7, 0.3)), limit=CW - PAD)
    x0, x1, y0, rg = 58, CW - PAD - 5, 96, 18.5
    step = (x1 - x0) / 23
    peak = max(max(row) for row in st.punch) or 1
    nonzero = sorted(c for row in st.punch for c in row if c)
    cuts = [nonzero[int(len(nonzero) * q)] for q in (0.25, 0.5, 0.75)] if nonzero else [1, 2, 3]
    # the busiest four hours, shaded behind the dots
    for seg_start, seg_len in ([(w0, 4)] if w0 + 4 <= 24 else [(w0, 24 - w0), (0, w0 + 4 - 24)]):
        bx = x0 + seg_start * step - step / 2
        d.add(f'<path d="{rounded_rect(bx, y0 - 10, seg_len * step, 6 * rg + 20, 7)}" fill="{t["fill"]}"'
              f'{anim(("fade", 0.8, 1.4))}/>')
    d.css.append("@keyframes scan{0%{opacity:0;transform:none}5%{opacity:1}"
                 f"30%{{opacity:1;transform:translateX({num(24 * step)}px)}}34%,100%{{opacity:0;transform:translateX({num(24 * step)}px)}}}}")
    d.add(f'<path class="loop" d="M{num(x0 - step / 2)} {y0 - 12}V{num(y0 + 6 * rg + 12)}" stroke="{t["accent"]}" '
          f'stroke-width="1.5" opacity="0"{anim(("scan", 7, 3, "infinite linear"))}/>')
    for row in range(7):
        d.text("mono", WEEKDAYS[row], PAD, y0 + row * rg + 3.5, 10, t["muted"], attrs=anim(("fade", 0.6, 0.4)))
        for h in range(24):
            c = st.punch[row][h]
            cx, cy = x0 + h * step, y0 + row * rg
            if not c:
                d.add(f'<circle cx="{num(cx)}" cy="{num(cy)}" r="1.3" fill="{t["base"]}"{anim(("fade", 0.6, 0.5))}/>')
                continue
            lvl = 1 + sum(c > k for k in cuts)
            r = 2.2 + 4.6 * math.sqrt(c / peak)
            delay = 0.5 + h * 0.035 + row * 0.01
            d.add(f'<circle class="fb" cx="{num(cx)}" cy="{num(cy)}" r="{num(r)}" fill="{t["levels"][lvl]}"'
                  f'{anim(("pop", 0.45, delay), ("blip", 7, 3 + 7 * 0.3 * (h + 0.5) / 24, "infinite ease-out"))}/>')
    for h in (0, 6, 12, 18):
        d.text("sans", st.hour_label(h), x0 + h * step, y0 + 6 * rg + 26, 10.5, t["muted"],
               anchor="start" if h == 0 else "middle", attrs=anim(("fade", 0.6, 0.5)))
    hidden = len(st.all_commits) - n
    d.text("mono", f"from {n + hidden} commits in the last 12 months" + (f", {hidden} private" if hidden else ", public repos"),
           PAD, 254, 10.5, t["muted"],
           attrs=anim(("fade", 0.6, 1.2)), limit=CW - PAD)
    return d


def languages(t, st):
    langs = st.languages
    d = card(t, "Languages", "PUBLIC REPOS, BY SIZE",
             "Languages across my public repos by code size: "
             + ", ".join(f"{k} {v * 100:.1f}%" for k, v in langs) + ". Notebooks are left out.")
    colors = [t["series"][i] if name != "Other" else t["other"] for i, (name, _) in enumerate(langs)]
    y, h = 70, 14
    span = CW - 2 * PAD - 2 * (len(langs) - 1)
    x = PAD
    for i, ((name, share), color) in enumerate(zip(langs, colors)):
        w = max(3, span * share)
        d.add(f'<path class="fbl" d="{rounded_rect(x, y, w, h, 3)}" fill="{color}"{anim(("growx", 0.6, 0.45 + i * 0.12))}/>')
        x += w + 2
    for i, ((name, share), color) in enumerate(zip(langs, colors)):
        col, row = i % 2, i // 2
        lx, ly = PAD + col * 196, 136 + row * 36
        delay = 0.8 + i * 0.08
        swatch(d, lx, ly, color, delay, "dot")
        d.text("sans", name, lx + 16, ly, 13.5, t["ink"], attrs=anim(("rise", 0.6, delay)))
        d.text("sans_b", f"{share * 100:.1f}%", lx + 180, ly, 13.5, t["ink2"], anchor="end",
               attrs=anim(("rise", 0.6, delay)), features={"tnum": True})
    d.text("mono", f"from {st.raw['repo_count']} public repos · notebooks left out", PAD, 254, 10.5, t["muted"],
           attrs=anim(("fade", 0.6, 1.3)), limit=CW - PAD)
    return d


def lately(t, st):
    total = sum(st.daily)
    top = st.top_repos
    d = card(t, "Lately", "LAST 30 DAYS, PUBLIC COMMITS",
             f"{total} public commits in the last 30 days"
             + (", mostly in " + ", ".join(f"{r.split('/')[-1]} ({c})" for r, c in top) if top else "") + ".")
    w = odometer(d, t, total, PAD, 98, 40, 0.45, "odo30")
    d.text("sans", "commits", PAD + w + 8, 98, 13, t["ink2"], attrs=anim(("fade", 0.6, 0.9)))
    peak = max(st.daily) or 1
    base, top_y = 168, 112
    span = CW - 2 * PAD
    bw = span / 30 - 2
    for i, c in enumerate(st.daily):
        x = PAD + i * (bw + 2) + 1
        if c:
            color = t["accent"] if i == 29 else t["levels"][3]
            d.add(f'<path class="fbb" d="{bar(x, base - (base - top_y) * c / peak, bw, base, 3)}" fill="{color}"'
                  f'{anim(("grow", 0.6, 0.5 + i * 0.025))}/>')
    d.add(f'<path d="M{PAD} {base + 0.5}H{CW - PAD}" stroke="{t["base"]}"/>')
    d.text("mono", str(peak), CW - PAD, top_y - 5, 10, t["muted"], anchor="end", attrs=anim(("fade", 0.6, 1)))
    d.text("mono", st.day_label(st.days30[0]), PAD, base + 15, 10, t["muted"], attrs=anim(("fade", 0.6, 0.6)))
    d.text("mono", "today", CW - PAD, base + 15, 10, t["muted"], anchor="end", attrs=anim(("fade", 0.6, 0.6)))
    if top:
        most = top[0][1]
        for i, (repo, c) in enumerate(top):
            y = 206 + i * 20
            name = repo.split("/")[-1] if repo.startswith(f"{USER}/") else repo
            d.text("mono", name, PAD, y, 11, t["ink2"], attrs=anim(("fade", 0.6, 1.2 + i * 0.1)), limit=200)
            bx = 214
            bwid = (CW - PAD - 34 - bx) * c / most
            d.add(f'<path class="fbl" d="{rounded_rect(bx, y - 8, max(bwid, 3), 8, 2)}" fill="{t["levels"][3]}"'
                  f'{anim(("growx", 0.6, 1.3 + i * 0.1))}/>')
            d.text("sans_b", str(c), CW - PAD, y, 11.5, t["ink"], anchor="end", attrs=anim(("fade", 0.6, 1.5 + i * 0.1)))
    return d


def short(repo):
    return repo.split("/")[-1] if repo.startswith(f"{USER}/") else repo


def plural(n, word, many=None):
    return f"{n} {word if n == 1 else many or word + 's'}"


def icon(kind, cx, cy, color):
    s = f'stroke="{color}" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" fill="none"'
    c = lambda x, y, r, extra=s: f'<circle cx="{num(x)}" cy="{num(y)}" r="{r}" {extra}/>'
    if kind == "commit":
        return c(cx, cy, 3) + f'<path d="M{num(cx - 7)} {num(cy)}H{num(cx - 3)}M{num(cx + 3)} {num(cy)}H{num(cx + 7)}" {s}/>'
    if kind == "pr":
        return (c(cx - 3.5, cy - 4.5, 1.8) + c(cx - 3.5, cy + 4.5, 1.8) + c(cx + 3.5, cy + 4.5, 1.8)
                + f'<path d="M{num(cx - 3.5)} {num(cy - 2.7)}V{num(cy + 2.7)}M{num(cx + 3.5)} {num(cy + 2.7)}V{num(cy - 1.5)}'
                  f'Q{num(cx + 3.5)} {num(cy - 4.5)} {num(cx + 0.5)} {num(cy - 4.5)}" {s}/>')
    if kind == "issue":
        return c(cx, cy, 5.5) + c(cx, cy, 1.3, f'fill="{color}"')
    if kind == "review":
        return (f'<path d="M{num(cx - 6.5)} {num(cy)}Q{num(cx)} {num(cy - 6.5)} {num(cx + 6.5)} {num(cy)}'
                f'Q{num(cx)} {num(cy + 6.5)} {num(cx - 6.5)} {num(cy)}Z" {s}/>' + c(cx, cy, 1.8, f'fill="{color}"'))
    return (f'<rect x="{num(cx - 4.5)}" y="{num(cy - 1)}" width="9" height="7" rx="1.5" {s}/>'
            f'<path d="M{num(cx - 2.5)} {num(cy - 1)}V{num(cy - 3.5)}A2.5 2.5 0 0 1 {num(cx + 2.5)} {num(cy - 3.5)}V{num(cy - 1)}" {s}/>')


def chip(d, t, x, y, color, label, delay):
    w = measure("sans", label, 11.5) + 24
    d.add(f'<g class="fb"{anim(("pop", 0.45, delay))}><path d="{rounded_rect(x, y - 13.5, w, 19, 9.5)}" fill="{color}" '
          f'fill-opacity=".14"/><circle cx="{num(x + 10)}" cy="{num(y - 4)}" r="3.2" fill="{color}"/></g>')
    d.text("sans", label, x + 17, y, 11.5, t["ink"], attrs=anim(("fade", 0.4, delay + 0.1)))
    return w


def repo_line(rows, width):
    parts = [f"{short(r['repo'])} {r['count']}" for r in rows]
    line = ""
    for i, part in enumerate(parts):
        trial = f"{line} · {part}" if line else part
        rest = len(parts) - i - 1
        if measure("mono", trial + (f" · +{rest} more" if rest else ""), 11) > width:
            return f"{line} · +{len(parts) - i} more" if line else f"+{len(parts)} repos"
        line = trial
    return line


def activity(t, st):
    m = st.month
    W, H = 840, 352
    when = m["start"].strftime("%B %Y")
    n_commits = sum(r["count"] for r in m["commits"])
    n_prs = sum(r["count"] for r in m["prs"])
    n_issues = sum(r["count"] for r in m["issues"])
    n_reviews = sum(r["count"] for r in m["reviews"])
    alt = (f"Contribution activity, {when}: {plural(n_commits, 'commit')} in {plural(len(m['commits']), 'repository', 'repositories')}, "
           f"{plural(n_prs, 'pull request')}, {plural(n_issues, 'issue')}, {plural(n_reviews, 'review')}"
           + (f", plus {m['private']} contributions in private repositories" if m["private"] else "") + ". "
           + "Contributions per month: " + ", ".join(f"{k.strftime('%b')} {v}" for k, v in st.per_month) + ".")
    d = Doc(W, H, "Contribution activity", alt)
    d.add(f'<path class="d" d="{rounded_rect(0.5, 0.5, W - 1, H - 1, 14)}" pathLength="1" stroke="{t["hair"]}"'
          f'{anim(("draw", 1.4, 0))}/>')
    d.text("title", "Contribution activity", PAD, 42, 19, t["ink"], attrs=anim(("rise", 0.7, 0.1)))
    d.text("mono_m", when.upper(), W - PAD, 41, 9.5, t["muted"], anchor="end", tracking=0.8, attrs=anim(("fade", 0.7, 0.3)))

    # left: every contribution, per month, for the last year
    x0, x1, top, base = PAD, 262, 124, 300
    d.text("mono_m", "PER MONTH, ALL CONTRIBUTIONS", x0, 84, 9.5, t["muted"], tracking=0.8, attrs=anim(("fade", 0.6, 0.3)),
           limit=x1)
    months = st.per_month
    peak = max((v for _, v in months), default=0) or 1
    step = (x1 - x0) / max(len(months), 1)
    bw = min(14, step - 4)
    d.css.append("@keyframes glow{0%,100%{opacity:1}50%{opacity:.55}}")
    for i, (start, v) in enumerate(months):
        cx = x0 + step * (i + 0.5)
        current = i == len(months) - 1
        if v:
            h = (base - top) * v / peak
            extra = [("glow", 2.4, 2.5, "infinite ease-in-out")] if current else []
            d.add(f'<path class="fbb" d="{bar(cx - bw / 2, base - h, bw, base, 3)}" '
                  f'fill="{t["accent"] if current else t["levels"][2]}"{anim(("grow", 0.7, 0.4 + i * 0.05), *extra)}/>')
            if v == peak or current:
                d.text("sans_b", str(v), cx, base - h - 6, 10.5, t["ink"], anchor="middle",
                       attrs=anim(("fade", 0.5, 1 + i * 0.05)))
        d.text("mono", start.strftime("%b")[0], cx, base + 16, 9.5, t["muted"] if not current else t["ink"], anchor="middle",
               attrs=anim(("fade", 0.5, 0.4)))
    d.add(f'<path d="M{x0} {base + 0.5}H{x1}" stroke="{t["base"]}"/>')
    d.add(f'<path d="M290 72V{H - 24}" stroke="{t["hair"]}"{anim(("fade", 0.8, 0.3))}/>')

    # right: the month as a timeline, like GitHub's own, with the same facts
    ix, tx, right = 330, 352, W - PAD
    rows = []  # (kind, headline y)
    y = 100
    rows.append(("commit", y))
    d.text("sans_b", f"{plural(n_commits, 'commit')} in {plural(len(m['commits']), 'repository', 'repositories')}",
           tx, y, 14, t["ink"], attrs=anim(("rise", 0.6, 0.75)), limit=right)
    shown = m["commits"][:6]
    col_w = (right - tx - 24) / 2
    most = max((r["count"] for r in shown), default=1)
    # one name column width and one bar scale for both columns, so bar lengths compare
    name_w = max((measure("mono", short(r["repo"]), 11) for r in shown), default=0) + 10
    bar_max = max(col_w - name_w - 26, 16)
    for col in range(2):
        items = shown[col * 3:col * 3 + 3]
        if not items:
            continue
        cx0 = tx + col * (col_w + 24)
        for j, r in enumerate(items):
            ry = y + 25 + j * 19
            delay = 0.95 + (col * 3 + j) * 0.06
            d.text("mono", short(r["repo"]), cx0, ry, 11, t["ink2"], attrs=anim(("fade", 0.5, delay)))
            d.add(f'<path class="fbl" d="{rounded_rect(cx0 + name_w, ry - 8, max(bar_max * r["count"] / most, 3), 8, 2)}" '
                  f'fill="{t["levels"][3]}"{anim(("growx", 0.6, delay + 0.1))}/>')
            d.text("sans_b", str(r["count"]), cx0 + col_w, ry, 11.5, t["ink"], anchor="end", attrs=anim(("fade", 0.5, delay + 0.2)))
    y += 25 + 19 * min(3, max(len(shown[:3]), len(shown[3:6]))) + 20

    for kind, key, noun, states in (("pr", "prs", "pull request", (("MERGED", "merged"), ("OPEN", "open"), ("CLOSED", "closed"))),
                                    ("issue", "issues", "issue", (("OPEN", "open"), ("CLOSED", "closed")))):
        items = m[key]
        if not items:
            continue
        total = sum(r["count"] for r in items)
        rows.append((kind, y))
        delay = 1.2 + 0.25 * (len(rows) - 2)
        w = d.text("sans_b", f"{plural(total, noun)} in {plural(len(items), 'repository', 'repositories')}", tx, y, 14,
                   t["ink"], attrs=anim(("rise", 0.6, delay)), limit=right)
        cx = tx + w + 12
        counts = Counter()
        for r in items:
            counts.update(r.get("states", {}))
        for state, label in states:
            if counts[state]:
                cx += chip(d, t, cx, y, t[label], f"{counts[state]} {label}", delay + 0.2) + 6
        d.text("mono", repo_line(items, right - tx), tx, y + 21, 11, t["muted"], attrs=anim(("fade", 0.5, delay + 0.2)),
               limit=right)
        y += 52

    extra = []
    if n_reviews:
        extra.append(f"Reviewed {plural(n_reviews, 'pull request')} in " + ", ".join(short(r["repo"]) for r in m["reviews"][:3]))
    if m["created"]:
        extra.append(f"Created {plural(len(m['created']), 'repository', 'repositories')}: " + ", ".join(short(r) for r in m["created"][:3]))
    if extra:
        rows.append(("review", y))
        d.text("sans", "  ·  ".join(extra), tx, y, 12.5, t["ink2"], attrs=anim(("rise", 0.6, 1.7)), limit=right)
        y += 30
    if m["private"]:
        rows.append(("lock", y))
        d.text("sans", f"{m['private']} more contributions in private repositories", tx, y, 12.5, t["muted"],
               attrs=anim(("rise", 0.6, 1.9)), limit=right)

    # the timeline: a line, a dot that walks down it, and an icon per row
    y0, y1 = rows[0][1] - 4.5, rows[-1][1] - 4.5
    d.add(f'<path class="d" d="M{ix} {num(y0)}V{num(y1)}" pathLength="1" stroke="{t["hair"]}" stroke-width="1.5"'
          f'{anim(("draw", 1.4, 0.6, "both linear"))}/>')
    d.css.append(f"@keyframes walk{{0%{{opacity:0;transform:none}}8%{{opacity:1}}45%{{opacity:1;transform:translateY({num(y1 - y0)}px)}}"
                 f"52%,100%{{opacity:0;transform:translateY({num(y1 - y0)}px)}}}}")
    d.add(f'<circle class="loop" cx="{ix}" cy="{num(y0)}" r="2.6" fill="{t["accent"]}" opacity="0"'
          f'{anim(("walk", 6, 3, "infinite ease-in-out"))}/>')
    for i, (kind, ry) in enumerate(rows):
        cy = ry - 4.5
        d.add(f'<g class="fb"{anim(("pop", 0.5, 0.65 + i * 0.25))}><circle cx="{ix}" cy="{num(cy)}" r="12" fill="{t["page"]}" '
              f'stroke="{t["hair"]}"/>{icon(kind, ix, cy, t["ink2"])}</g>')
    return d


# ---------------------------------------------------------------- phone versions
# A phone shows each card at ~160px wide, which is too small for the charts, so
# phones get one big number per card instead.


def compact(t, title, hero, caption, alt):
    d = Doc(CW, CH, title, alt)
    d.add(f'<path class="d" d="{rounded_rect(0.5, 0.5, CW - 1, CH - 1, 14)}" pathLength="1" stroke="{t["hair"]}"'
          f'{anim(("draw", 1.2, 0))}/>')
    d.text("title", title, 26, 62, 36, t["ink"], attrs=anim(("rise", 0.7, 0.1)), limit=CW - 24)
    size = min(62, (CW - 50) / measure("num", hero, 1))
    d.text("num", hero, 24, 150, size, t["ink"], attrs=anim(("rise", 0.8, 0.3)), limit=CW - 24)
    d.add(f'<path class="d" d="{wave(28, 176, 64, 16, 3)}" pathLength="1" stroke="{t["accent"]}" stroke-width="3" '
          f'stroke-linecap="round" stroke-linejoin="round"{anim(("draw", 0.7, 0.8))}/>')
    lines = wrap("sans", caption, 25, CW - 50)
    if len(lines) > 2:
        raise ValueError(f"phone caption needs {len(lines)} lines: {caption!r}")
    for i, line in enumerate(lines):
        d.text("sans", line, 24, 220 + i * 31, 25, t["ink2"], attrs=anim(("rise", 0.7, 0.5 + i * 0.1)), limit=CW - 24)
    return d


def compact_cards(st):
    tot = st.raw["totals"]
    w0 = st.window
    top_lang = st.languages[0] if st.languages else ("-", 0)
    second = f", then {st.languages[1][0]}" if len(st.languages) > 1 else ""
    top_repo = st.top_repos[0][0].split("/")[-1] if st.top_repos else None
    return {
        "contributions": ("Contributions", f"{tot['all']:,}", f"in the last year, {st.streak}-day streak"),
        "punchcard": ("When I'm active", f"{st.hour_label(w0)}-{st.hour_label(w0 + 4)}".replace(" ", ""),
                      f"is when most commits land. Busiest day: {WEEKDAYS[st.busiest_weekday]}"),
        "languages": ("Languages", f"{top_lang[1] * 100:.0f}% {top_lang[0]}", f"of my public code{second}"),
        "activity": ("Contribution activity", plural(sum(r["count"] for r in st.month["commits"]), "commit"),
                     f"in {st.month['start'].strftime('%B')}, plus {plural(sum(r['count'] for r in st.month['prs']), 'PR')} "
                     f"and {plural(sum(r['count'] for r in st.month['issues']), 'issue')}"),
        "lately": ("Lately", f"{sum(st.daily)} commits",
                   f"in the last 30 days, mostly in {top_repo}" if top_repo else "in the last 30 days"),
    }


def compact_header(t, st):
    W, H = 840, 400
    d = Doc(W, H, "Rashid Azraf", f"Rashid Azraf (@{USER}). {st.status()}")
    d.text("mono_m", f"@{USER}", 4, 70, 28, t["muted"], tracking=0.8, attrs=anim(("rise", 0.7, 0.05)))
    x = d.letters("display", "Rashid", 0, 182, 118, t["ink"], 0.15, 0.05)
    x += measure("display", " ", 118)
    x += d.letters("display", "Azraf", x, 182, 118, t["ink"], 0.45, 0.05)
    if x > W:
        raise ValueError("name too wide for the phone header")
    for i, line in enumerate(wrap("sans", "I build apps and small ML models for everyday problems, mostly in Bangladesh.", 34, W - 10)):
        d.text("sans", line, 4, 254 + i * 46, 34, t["ink2"], attrs=anim(("rise", 0.8, 0.7 + i * 0.1)), limit=W)
    sy = 370
    d.add(f'<circle cx="14" cy="{sy - 9}" r="8" fill="{t["accent"]}"{anim(("pop", 0.5, 1.1))}/>'
          f'<circle class="fb loop" cx="14" cy="{sy - 9}" r="8" fill="{t["accent"]}"{anim(("ping", 2.2, 1.6, "infinite ease-out"))}/>')
    status = st.status()
    size = 26 if measure("mono", status, 26) <= W - 44 else 22
    d.text("mono", status, 36, sy, size, t["ink2"], attrs=anim(("fade", 0.8, 1.15)), limit=W)
    return d


# ---------------------------------------------------------------- section headings

SECTIONS = {"recent": ("Recent activity", "UPDATED EVERY 6 HOURS"), "tools": ("Tools I use", None)}


def section(t, title, note=None, phone=False):
    W = 840
    H, size, base, y, sw, amp = (84, 56, 62, 44, 3.5, 4) if phone else (46, 26, 33, 25, 2, 2.4)
    d = Doc(W, H, title, title)
    w = d.text("title", title, 1, base, size, t["ink"], attrs=anim(("rise", 0.7, 0.1)))
    x0, x1 = w + 18 * (2 if phone else 1), W - 1
    if note and not phone:
        x1 -= 16 + d.text("mono_m", note, W - 1, y + 3.5, 10, t["muted"], anchor="end", tracking=0.9,
                          attrs=anim(("fade", 0.7, 0.6)))
    ww = 60 if phone else 44
    d.add(f'<path class="d" d="{wave(x0, y, ww, ww / 2, amp, 3 if phone else 2)}" pathLength="1" stroke="{t["accent"]}" '
          f'stroke-width="{sw}" stroke-linecap="round" stroke-linejoin="round"{anim(("draw", 0.7, 0.35))}/>')
    d.add(f'<path class="fbl" d="M{num(x0 + ww + 12)} {y}H{num(x1)}" stroke="{t["hair"]}" stroke-width="{2 if phone else 1}"'
          f'{anim(("growx", 1.1, 0.6))}/>')
    return d


# ---------------------------------------------------------------- README


def recent_activity(st, limit=8):
    """Markdown list of what I did lately, newest first."""
    items, seen = [], set()
    for e in st.raw["events"]:
        when = parse_time(e["at"]).astimezone(st.tz)
        repo = e["repo"]
        if repo == f"{USER}/{USER}":
            continue
        short = repo.split("/")[-1] if repo.startswith(f"{USER}/") else repo
        link = f"https://github.com/{repo}"
        key = (e["type"], repo, e.get("number"))
        text = None
        if e["type"] == "PullRequestEvent" and e.get("title") and e["action"] in ("opened", "merged", "closed"):
            if key in seen:
                continue
            verb = {"merged": "Merged", "opened": "Opened", "closed": "Closed"}[e["action"]]
            text = f"**{verb}** [{e['title']}]({e['url']}) in {short}#{e['number']}"
        elif e["type"] == "PullRequestReviewEvent" and e.get("title"):
            text = f"**Reviewed** [{e['title']}]({e['url']}) in {short}#{e['number']}"
        elif e["type"] == "IssuesEvent" and e["action"] in ("opened", "closed"):
            if key in seen:
                continue
            text = f"**{e['action'].capitalize()} issue** [{e['title']}]({e['url']}) in {short}#{e['number']}"
        elif e["type"] == "CreateEvent" and e.get("ref_type") == "repository":
            text = f"**Created** [{short}]({link})"
        elif e["type"] == "ReleaseEvent":
            text = f"**Released** [{e['title']}]({e['url']}) of {short}"
        if text:
            seen.add(key)
            items.append((when, text))
    # commits, one line per repo per day
    pushes = defaultdict(int)
    for t, repo in st.commits:
        pushes[(t.astimezone(st.tz).date(), repo)] += 1
    latest = {}
    for t, repo in st.commits:
        k = (t.astimezone(st.tz).date(), repo)
        latest[k] = max(latest.get(k, t), t)
    for (day, repo), n in pushes.items():
        short = repo.split("/")[-1] if repo.startswith(f"{USER}/") else repo
        items.append((latest[(day, repo)].astimezone(st.tz),
                      f"**Pushed** {n} commit{'s' * (n != 1)} to [{short}](https://github.com/{repo})"))
    items.sort(key=lambda x: x[0], reverse=True)
    return "\n".join(f"- `{st.day_label(when.date())}` {text}" for when, text in items[:limit])


PHONE = "(max-width: 700px)"


def picture(name, alt, width):
    # the colour-scheme test goes first so the query still parses if GitHub swaps it for "all" / "not all"
    return (f'<picture><source media="(prefers-color-scheme: dark) and {PHONE}" srcset="assets/{name}-compact-dark.svg">'
            f'<source media="{PHONE}" srcset="assets/{name}-compact-light.svg">'
            f'<source media="(prefers-color-scheme: dark)" srcset="assets/{name}-dark.svg">'
            f'<img alt="{esc(alt)}" src="assets/{name}-light.svg" width="{width}"></picture>')


CARDS = ["contributions", "punchcard", "languages", "lately"]


def fill_readme(alts, st):
    path = ROOT / "README.md"
    text = path.read_text()
    blocks = {
        "header": picture("header", alts["header"], "100%"),
        "cards": "\n".join(picture(n, alts[n], "49%") for n in CARDS),
        "activity": picture("activity", alts["activity"], "100%"),
        "recent": recent_activity(st),
        "updated": (f"<sub>Updated {st.day_label(st.today)}, {st.now.strftime('%H:%M')} ({st.offset_label()}) "
                    f'by a GitHub Action. Drawn by <a href="https://github.com/{USER}/{USER}/blob/main/tools/build.py">'
                    "tools/build.py</a> from my public activity.</sub>"),
    }
    for key, (title, _) in SECTIONS.items():
        blocks[f"section-{key}"] = f'<h3>{picture(f"section-{key}", title, "100%")}</h3>'
    for key, block in blocks.items():
        start, end = f"<!-- {key}:start -->", f"<!-- {key}:end -->"
        head, rest = text.split(start)
        _, tail = rest.split(end)
        text = f"{head}{start}\n{block}\n{end}{tail}"
    path.write_text(text)


def main():
    if "--offline" in sys.argv:
        raw = json.loads(DATA.read_text())
    else:
        raw = fetch()
        DATA.parent.mkdir(exist_ok=True)
        DATA.write_text(json.dumps(raw, indent=1) + "\n")
    st = Stats(raw)
    builders = {"header": lambda t: header(t, st), "header-compact": lambda t: compact_header(t, st)}
    for name, fn in zip(CARDS, (contributions, punchcard, languages, lately)):
        builders[name] = lambda t, fn=fn: fn(t, st)
    builders["activity"] = lambda t: activity(t, st)
    for name, (title, hero, caption) in compact_cards(st).items():
        builders[f"{name}-compact"] = lambda t, a=(title, hero, caption): compact(t, *a, f"{a[0]}: {a[1]} {a[2]}")
    for key, (title, note) in SECTIONS.items():
        builders[f"section-{key}"] = lambda t, a=(title, note): section(t, *a)
        builders[f"section-{key}-compact"] = lambda t, a=(title, note): section(t, *a, phone=True)
    OUT.mkdir(exist_ok=True)
    alts = {}
    for name, build in builders.items():
        for theme in (LIGHT, DARK):
            doc = build(theme)
            alts[name] = doc.desc
            (OUT / f"{name}-{theme['name']}.svg").write_text(doc.svg())
    fill_readme(alts, st)
    print(f"drew {len(builders) * 2} SVGs from {len(st.commits)} commits, {len(raw['events'])} events")


if __name__ == "__main__":
    main()
