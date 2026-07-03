#!/usr/bin/env python3
"""token-limit-tracker: see and optimize your Claude Code token usage, locally.

Parses the transcripts Claude Code already keeps on your machine
(~/.claude/projects/**/*.jsonl), builds a persistent hourly by-model token
ledger, and renders a single self-contained dashboard.html with:

  - burn gauges for your plan's rate-limit windows (5h session + weekly),
    against budgets YOU calibrate (Anthropic does not publish token limits)
  - hourly / daily / weekly / monthly charts, stacked by model
  - an hour-of-day x weekday heatmap of when you burn
  - cache economics (the 90%+ of your volume that cache reads usually are)
  - computed optimization findings

Everything is local. Nothing is uploaded anywhere. No dependencies beyond
the Python 3.8+ standard library.

Why a ledger: Claude Code prunes transcripts after ~30 days, so history
evaporates. The ledger (data/ledger.json) accumulates hourly aggregates
forever; merges are elementwise-max per (hour, model, metric), which makes
every rescan idempotent and safe. Never hand-edit or delete it.

Usage:
  python3 token_tracker.py            # scan new transcripts, render, open
  python3 token_tracker.py --full     # re-parse every transcript (first run)
  python3 token_tracker.py --no-open  # for scheduled/headless runs

Optional config.json next to this script (see config.example.json).
"""
import argparse
import datetime
import glob
import html
import json
import os
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
PROJECTS = os.path.expanduser("~/.claude/projects")
STATS_CACHE = os.path.expanduser("~/.claude/stats-cache.json")
LEDGER = os.path.join(HERE, "data", "ledger.json")
DASHBOARD = os.path.join(HERE, "dashboard.html")
SCAN_MARGIN_S = 7200  # re-parse files touched up to 2h before the last scan
METRICS = ("in", "out", "cw", "cr", "msgs")

# List API pricing per MTok: (input, output, cache_write, cache_read).
# Used only as WEIGHTS: plan limits meter compute cost, not flat token counts,
# so burn is measured in "usage units" (list-price USD equivalent).
PRICING = {
    "fable-5":  (10.0, 50.0, 12.50, 1.00),
    "opus-4-x": (5.0, 25.0, 6.25, 0.50),
    "sonnet":   (3.0, 15.0, 3.75, 0.30),
    "haiku":    (1.0, 5.0, 1.25, 0.10),
    "other":    (3.0, 15.0, 3.75, 0.30),
}
FAMILY_ORDER = ["fable-5", "opus-4-x", "sonnet", "haiku", "other"]
FAMILY_LABEL = {"fable-5": "Fable 5", "opus-4-x": "Opus 4.x",
                "sonnet": "Sonnet", "haiku": "Haiku", "other": "Other"}
# Categorical palette, colorblind-validated on white. Entity-stable: a family
# keeps its color regardless of which families appear.
FAMILY_COLOR = {"fable-5": "#5B3FBF", "opus-4-x": "#C85301",
                "sonnet": "#3A8A37", "haiku": "#2E5FA3", "other": "#8a8374"}
PREMIUM = ("fable-5", "opus-4-x")

DEFAULT_CONFIG = {
    "plan_name": "Claude Max 20x",
    # Budgets are usage units (list-price $ equivalent). These defaults are
    # ROUGH STARTING POINTS, not published numbers. Calibrate: run /usage in
    # Claude Code, compare its percentages to the gauges, scale these.
    "session_5h_units": 200,
    "week_units": 1100,
    "week_premium_units": 1000,
    # Set to the reset instant /usage shows (ISO, e.g. "2026-07-02T09:00:00-05:00").
    # null = rolling 7 days.
    "week_reset_anchor": None,
    # Optional shell command run once per weekly window when premium burn
    # crosses alert_pct. "{message}" is replaced. Example:
    #   "osascript -e 'display notification \"{message}\"'"
    "alert_command": None,
    "alert_pct": 80,
}


def family(model):
    if not model:
        return None
    m = model.lower()
    if "<synthetic>" in m:
        return None
    for key in ("fable", "opus", "sonnet", "haiku"):
        if key in m:
            return {"fable": "fable-5", "opus": "opus-4-x",
                    "sonnet": "sonnet", "haiku": "haiku"}[key]
    return "other"


def load_config():
    cfg = dict(DEFAULT_CONFIG)
    try:
        with open(os.path.join(HERE, "config.json")) as f:
            cfg.update(json.load(f))
    except (OSError, ValueError):
        pass
    return cfg


# --------------------------------------------------------------------------
# ledger
# --------------------------------------------------------------------------
def load_ledger():
    try:
        with open(LEDGER) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {"schema_version": 1, "created": None, "last_scan_mtime": 0,
                "last_run": None, "hours": {}, "daily_backbone": {},
                "alert_state": {}}


def save_ledger(ledger):
    os.makedirs(os.path.dirname(LEDGER), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(LEDGER), suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(ledger, f, separators=(",", ":"))
        os.replace(tmp, LEDGER)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


# --------------------------------------------------------------------------
# collection
# --------------------------------------------------------------------------
def _iso_to_local_hourkey(ts):
    try:
        dt = datetime.datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        return None
    return dt.astimezone().strftime("%Y-%m-%dT%H")


def parse_file_hours(path):
    """One transcript -> {(hourkey, family): [in,out,cw,cr,msgs]}.

    Streamed assistant lines repeat message.id with cumulative usage; dedupe
    per file by id, last occurrence wins.
    """
    per_msg = {}
    with open(path, "r", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if rec.get("type") != "assistant":
                continue
            msg = rec.get("message") or {}
            fam = family(msg.get("model"))
            if fam is None:
                continue
            u = msg.get("usage") or {}
            mid = msg.get("id") or rec.get("uuid")
            per_msg[mid] = (rec.get("timestamp"), fam, (
                u.get("input_tokens", 0) or 0,
                u.get("output_tokens", 0) or 0,
                u.get("cache_creation_input_tokens", 0) or 0,
                u.get("cache_read_input_tokens", 0) or 0))
    out = {}
    for ts, fam, tok in per_msg.values():
        hk = _iso_to_local_hourkey(ts)
        if not hk:
            continue
        a = out.setdefault((hk, fam), [0, 0, 0, 0, 0])
        for i in range(4):
            a[i] += tok[i]
        a[4] += 1
    return out


def merge_max(hours, scanned):
    """Elementwise max per (hour, family, metric): every scan sees a subset of
    the truth (files prune whole-file), so max only moves buckets toward the
    true total and repeated runs are idempotent."""
    for (hk, fam), vals in scanned.items():
        cur = hours.setdefault(hk, {}).setdefault(fam, [0] * len(METRICS))
        for i, v in enumerate(vals):
            if v > cur[i]:
                cur[i] = v


def import_daily_backbone(ledger):
    """Claude Code's own stats cache keeps ~52 days of daily by-model totals.
    Fold them in as a coarse fallback for days before the ledger existed."""
    try:
        with open(STATS_CACHE) as f:
            stats = json.load(f)
    except (OSError, ValueError):
        return
    bb = ledger.setdefault("daily_backbone", {})
    for row in stats.get("dailyModelTokens", []):
        date = row.get("date")
        if not date:
            continue
        day = bb.setdefault(date, {})
        for model, tok in (row.get("tokensByModel") or {}).items():
            fam = family(model) or "other"
            if tok > day.get(fam, 0):
                day[fam] = tok


def collect(full=False, projects_dir=PROJECTS, now=None):
    now = now or datetime.datetime.now().astimezone()
    ledger = load_ledger()
    since = 0 if full or not ledger["hours"] else \
        max(0, ledger.get("last_scan_mtime", 0) - SCAN_MARGIN_S)
    files = glob.glob(os.path.join(projects_dir, "**", "*.jsonl"), recursive=True)
    parsed = 0
    max_mtime = ledger.get("last_scan_mtime", 0)
    for path in files:
        try:
            mtime = os.path.getmtime(path)
        except OSError:
            continue
        if mtime <= since:
            continue
        try:
            merge_max(ledger["hours"], parse_file_hours(path))
        except OSError:
            continue
        parsed += 1
        if mtime > max_mtime:
            max_mtime = mtime
    import_daily_backbone(ledger)
    ledger["last_scan_mtime"] = max_mtime
    ledger["last_run"] = now.isoformat(timespec="seconds")
    ledger["created"] = ledger.get("created") or ledger["last_run"]
    save_ledger(ledger)
    return ledger, {"files_seen": len(files), "files_parsed": parsed,
                    "hours_tracked": len(ledger["hours"])}


# --------------------------------------------------------------------------
# window math (estimates)
# --------------------------------------------------------------------------
def usage_units(fam, vals):
    pi, po, pcw, pcr = PRICING.get(fam, PRICING["other"])
    return (vals[0] * pi + vals[1] * po + vals[2] * pcw + vals[3] * pcr) / 1e6


def _hourkey(dt):
    return dt.strftime("%Y-%m-%dT%H")


def _parse_hourkey(hk):
    return datetime.datetime.strptime(hk, "%Y-%m-%dT%H").astimezone()


def session_window_start(hours, now, span_h=5, lookback_h=48):
    """Simulate 5h session windows: one opens at the first activity after the
    previous window expires. Returns the active window's start, or None."""
    start_scan = now - datetime.timedelta(hours=lookback_h)
    active = sorted(hk for hk in hours
                    if hk >= _hourkey(start_scan) and any(
                        any(v) for v in hours[hk].values()))
    win = None
    for hk in active:
        t = _parse_hourkey(hk)
        if win is None or t >= win + datetime.timedelta(hours=span_h):
            win = t
    if win is None or now >= win + datetime.timedelta(hours=span_h):
        return None
    return win


def _sum_range(hours, t0, t1, fams=None):
    tot = {"units": 0.0, "tokens": {}}
    k0, k1 = _hourkey(t0), _hourkey(t1)
    for hk, fams_d in hours.items():
        if not (k0 <= hk <= k1):
            continue
        for fam, vals in fams_d.items():
            if fams and fam not in fams:
                continue
            tot["units"] += usage_units(fam, vals)
            a = tot["tokens"].setdefault(fam, [0] * len(METRICS))
            for i, v in enumerate(vals):
                a[i] += v
    return tot


def week_window(config, now):
    anchor = config.get("week_reset_anchor")
    if anchor:
        try:
            a = datetime.datetime.fromisoformat(anchor)
            if a.tzinfo is None:
                a = a.astimezone()
            n = int((now - a).total_seconds() // (7 * 86400))
            start = a + datetime.timedelta(days=7 * n)
            return start, start + datetime.timedelta(days=7)
        except ValueError:
            pass
    return now - datetime.timedelta(days=7), now


def gauges(ledger, config, now=None):
    now = now or datetime.datetime.now().astimezone()
    hours = ledger["hours"]
    out = []
    ws = session_window_start(hours, now)
    if ws:
        burn = _sum_range(hours, ws, now)
        resets = (ws + datetime.timedelta(hours=5)).strftime("%H:%M")
    else:
        burn = {"units": 0.0, "tokens": {}}
        resets = "fresh window"
    out.append({"key": "session", "label": "Session window (5h, all models)",
                "burn": burn, "budget": config.get("session_5h_units"),
                "resets": resets,
                "window": "active since " + ws.strftime("%H:%M") if ws else "no active window"})
    w0, w1 = week_window(config, now)
    anchored = bool(config.get("week_reset_anchor"))
    wk_resets = w1.strftime("%a %m-%d %H:%M") if anchored else "rolling 7 days"
    out.append({"key": "week_all", "label": "Weekly window (all models)",
                "burn": _sum_range(hours, w0, now), "budget": config.get("week_units"),
                "resets": wk_resets, "window": w0.strftime("%m-%d %H:%M") + " ->"})
    out.append({"key": "week_premium", "label": "Weekly window (premium models)",
                "burn": _sum_range(hours, w0, now, fams=PREMIUM),
                "budget": config.get("week_premium_units"),
                "resets": wk_resets, "window": w0.strftime("%m-%d %H:%M") + " ->"})
    for g in out:
        b = g["budget"]
        g["pct"] = round(g["burn"]["units"] / b * 100, 1) if b else None
    return out


def maybe_alert(ledger, config, gauge_list):
    cmd = config.get("alert_command")
    prem = next((g for g in gauge_list if g["key"] == "week_premium"), None)
    if not cmd or not prem or prem["pct"] is None:
        return False
    if prem["pct"] < config.get("alert_pct", 80):
        return False
    marker = prem["window"]
    state = ledger.setdefault("alert_state", {})
    if state.get("week_premium") == marker:
        return False
    state["week_premium"] = marker
    save_ledger(ledger)
    msg = ("Claude plan burn: premium models at ~%.0f%% of the estimated weekly "
           "budget (resets %s)." % (prem["pct"], prem["resets"]))
    subprocess.run(cmd.replace("{message}", msg), shell=True, check=False)
    return True


# --------------------------------------------------------------------------
# snapshot
# --------------------------------------------------------------------------
def _series(hours, backbone, now):
    """Chart series. Values are non-cache-read tokens (in + out + cache-write)
    per bucket per family; cache reads ride along as _cr so the chart can show
    them without letting them drown everything."""
    def bucket_add(dst, key, fam, vals):
        b = dst.setdefault(key, {})
        b[fam] = b.get(fam, 0) + vals[0] + vals[1] + vals[2]
        b["_cr"] = b.get("_cr", 0) + vals[3]

    hourly, daily = {}, {}
    for hk, fams_d in hours.items():
        for fam, vals in fams_d.items():
            bucket_add(hourly, hk, fam, vals)
            bucket_add(daily, hk[:10], fam, vals)
    for date, fams_d in backbone.items():
        if date in daily:
            continue
        for fam, tok in fams_d.items():
            daily.setdefault(date, {})[fam] = tok
    weekly, monthly = {}, {}
    for date, fams_d in daily.items():
        d = datetime.date.fromisoformat(date)
        wk = (d - datetime.timedelta(days=d.weekday())).isoformat()
        for fam, v in fams_d.items():
            weekly.setdefault(wk, {})[fam] = weekly.get(wk, {}).get(fam, 0) + v
            monthly.setdefault(date[:7], {})[fam] = monthly.get(date[:7], {}).get(fam, 0) + v

    hours_48 = [_hourkey(now - datetime.timedelta(hours=i)) for i in range(47, -1, -1)]
    days_30 = [(now.date() - datetime.timedelta(days=i)).isoformat() for i in range(29, -1, -1)]
    monday = now.date() - datetime.timedelta(days=now.date().weekday())
    mondays = [(monday - datetime.timedelta(weeks=i)).isoformat() for i in range(11, -1, -1)]
    return {
        "hourly": [dict({"k": k}, **hourly.get(k, {})) for k in hours_48],
        "daily": [dict({"k": k}, **daily.get(k, {})) for k in days_30],
        "weekly": [dict({"k": k}, **weekly.get(k, {})) for k in mondays],
        "monthly": [dict({"k": k}, **monthly[k]) for k in sorted(monthly)],
    }


def _heatmap(hours, now, weeks=4):
    grid = [[0] * 24 for _ in range(7)]
    cutoff = _hourkey(now - datetime.timedelta(weeks=weeks))
    for hk, fams_d in hours.items():
        if hk < cutoff:
            continue
        t = _parse_hourkey(hk)
        grid[t.weekday()][t.hour] += sum(v[0] + v[1] + v[2] for v in fams_d.values())
    return grid


def _cache_stats(hours, now, days=7):
    cutoff = _hourkey(now - datetime.timedelta(days=days))
    agg = {}
    for hk, fams_d in hours.items():
        if hk < cutoff:
            continue
        for fam, vals in fams_d.items():
            a = agg.setdefault(fam, [0] * len(METRICS))
            for i, v in enumerate(vals):
                a[i] += v
    tot = [sum(a[i] for a in agg.values()) for i in range(len(METRICS))]
    fresh = tot[0] + tot[2]
    return {"by_family": agg, "totals": tot, "days": days,
            "cache_hit_ratio": tot[3] / (tot[3] + fresh) if (tot[3] + fresh) else None}


def snapshot(ledger, config, now=None):
    now = now or datetime.datetime.now().astimezone()
    g = gauges(ledger, config, now)
    maybe_alert(ledger, config, g)
    return {"generated": now.strftime("%Y-%m-%d %H:%M"),
            "last_run": ledger.get("last_run"),
            "gauges": g,
            "series": _series(ledger["hours"], ledger.get("daily_backbone", {}), now),
            "heatmap": _heatmap(ledger["hours"], now),
            "cache": _cache_stats(ledger["hours"], now),
            "plan_name": config.get("plan_name", "your plan")}


# --------------------------------------------------------------------------
# render
# --------------------------------------------------------------------------
def fmt_tok(n):
    if n >= 1e9:
        return "%.2fB" % (n / 1e9)
    if n >= 1e6:
        return "%.1fM" % (n / 1e6)
    if n >= 1e3:
        return "%.1fK" % (n / 1e3)
    return "{:,.0f}".format(n)


CSS = """
:root { --accent:#264E24; --warm:#FD6B02; --paper:#FAF7F2; --ink:#222; --muted:#6b7263;
        --card:#fff; --line:#e5dfd2; }
* { box-sizing:border-box; }
body { font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;
       background:var(--paper); color:var(--ink); margin:0; padding:32px;
       max-width:1080px; margin-inline:auto; }
h1 { color:var(--accent); margin:0 0 2px; font-size:26px; }
h2 { color:var(--accent); font-size:15px; text-transform:uppercase; letter-spacing:.06em;
     margin:34px 0 12px; border-bottom:2px solid var(--accent); padding-bottom:6px; }
.sub { color:var(--muted); font-size:12.5px; }
.meta { color:var(--muted); font-size:13px; margin-bottom:22px; }
.kpis { display:grid; grid-template-columns:repeat(auto-fit,minmax(220px,1fr)); gap:14px; }
.kpi { background:var(--card); border:1px solid var(--line); border-radius:10px;
       padding:16px; border-top:3px solid var(--accent); }
.kpi .label { font-size:11px; text-transform:uppercase; letter-spacing:.06em; color:var(--muted); }
.kpi .value { font-size:24px; font-weight:700; color:var(--accent); margin-top:6px; line-height:1.1; }
.kpi .note { font-size:11.5px; color:var(--muted); margin-top:6px; }
.kpi .value.ok { color:#3a8a37; } .kpi .value.warn { color:#9a6a0b; } .kpi .value.crit { color:#a32626; }
.est { font-size:9px; background:#f4ead7; color:#9a6a0b; border-radius:999px;
       padding:1px 6px; vertical-align:middle; letter-spacing:.05em; }
.gbar { background:#ece7db; border-radius:4px; height:8px; margin-top:8px; overflow:hidden; }
.gbar > span { display:block; height:100%; border-radius:4px; }
.gbar > span.ok { background:#3a8a37; } .gbar > span.warn { background:#c8871e; }
.gbar > span.crit { background:#a32626; }
table { width:100%; border-collapse:collapse; background:var(--card);
        border:1px solid var(--line); border-radius:10px; overflow:hidden; }
th { text-align:left; font-size:11px; text-transform:uppercase; letter-spacing:.05em;
     color:var(--muted); padding:10px 14px; border-bottom:1px solid var(--line); }
td { padding:10px 14px; border-bottom:1px solid var(--line); font-size:13.5px; }
tr:last-child td { border-bottom:none; }
.num { text-align:right; white-space:nowrap; font-variant-numeric:tabular-nums; }
.callout { background:#fff8f0; border:1px solid #f0dcc4; border-left:3px solid var(--warm);
           border-radius:8px; padding:12px 16px; font-size:13px; color:#5a4326; }
code { font:12px ui-monospace,Menlo,monospace; background:#f6f1e7; border:1px solid #ece4d6;
       border-radius:5px; padding:2px 7px; color:#4a463d; }
.chartbar { display:flex; justify-content:space-between; align-items:center;
            flex-wrap:wrap; gap:10px; margin-bottom:10px; }
.seg { display:inline-flex; border:1px solid var(--line); border-radius:8px; overflow:hidden; }
.rng { border:none; background:var(--card); color:var(--muted); padding:6px 14px;
       font-size:12.5px; font-weight:600; cursor:pointer; border-right:1px solid var(--line); }
.rng:last-child { border-right:none; }
.rng.active { background:var(--accent); color:#fff; }
.crlab { font-size:12.5px; color:var(--muted); display:flex; gap:6px; align-items:center; }
.chartbox { background:var(--card); border:1px solid var(--line); border-radius:10px; padding:10px 6px 2px; }
.chartbox svg { width:100%; height:auto; display:block; }
.tk-ax { font:11px -apple-system,sans-serif; fill:var(--muted); font-variant-numeric:tabular-nums; }
.legend { display:flex; gap:16px; flex-wrap:wrap; margin-top:8px; font-size:12.5px; }
.lg { display:inline-flex; align-items:center; gap:6px; }
.swatch { display:inline-block; width:10px; height:10px; border-radius:3px; margin-right:2px; }
.tok-tip { position:absolute; display:none; z-index:20; background:#fff; border:1px solid var(--line);
           border-radius:8px; box-shadow:0 4px 14px rgba(0,0,0,.12); padding:9px 12px;
           font-size:12px; line-height:1.7; pointer-events:none; max-width:260px;
           font-variant-numeric:tabular-nums; }
.tok-tip .tk-k { font-weight:700; color:var(--accent); margin-bottom:2px; }
.tok-tip .tk-t { border-top:1px solid var(--line); margin-top:4px; padding-top:3px; color:var(--muted); }
.hm { display:grid; grid-template-columns:38px repeat(24,1fr); gap:2px;
      background:var(--card); border:1px solid var(--line); border-radius:10px; padding:12px; }
.hm-cell { aspect-ratio:1/1; border-radius:2px; min-width:8px; }
.hm-lab, .hm-hour { font-size:10px; color:var(--muted); align-self:center;
                    font-variant-numeric:tabular-nums; }
.hm-hour { text-align:center; }
footer { color:var(--muted); font-size:11.5px; margin-top:34px; line-height:1.6;
         border-top:1px solid var(--line); padding-top:14px; }
footer a { color:var(--accent); }
"""

TOK_JS = """
(function(){
var D=JSON.parse(document.getElementById('tok-data').textContent);
var box=document.getElementById('tok-chart');
var legend=document.getElementById('tok-legend');
var CR='#b9b2a2';
var tip=document.createElement('div');tip.className='tok-tip';document.body.appendChild(tip);
function fmt(n){return n>=1e9?(n/1e9).toFixed(2)+'B':n>=1e6?(n/1e6).toFixed(1)+'M':n>=1e3?(n/1e3).toFixed(1)+'K':String(Math.round(n));}
function xlab(k,r){if(r==='hourly')return k.slice(11)+':00';if(r==='monthly')return k;return k.slice(5);}
function draw(){
  var r=document.querySelector('.rng.active').dataset.r;
  var showCr=document.getElementById('show-cr').checked;
  var rows=D.series[r]||[];
  var fams=D.families.filter(function(f){return rows.some(function(row){return row[f];});});
  var series=showCr?fams.concat(['_cr']):fams;
  var W=960,H=280,padL=56,padB=26,padT=10,plotW=W-padL-10,plotH=H-padT-padB;
  var max=1;
  rows.forEach(function(row){var t=0;series.forEach(function(f){t+=row[f]||0;});if(t>max)max=t;});
  var step=Math.pow(10,Math.floor(Math.log10(max)));
  var nice=Math.ceil(max/step)*step;
  var n=Math.max(rows.length,1),band=plotW/n,bw=Math.max(2,band-2);
  var svg='<svg viewBox="0 0 '+W+' '+H+'" role="img" aria-label="Token burn, '+r+'">';
  for(var i=0;i<=4;i++){var y=padT+plotH-plotH*i/4;
    svg+='<line x1="'+padL+'" x2="'+(W-10)+'" y1="'+y+'" y2="'+y+'" stroke="#ece7db"/>'
       +'<text x="'+(padL-8)+'" y="'+(y+4)+'" text-anchor="end" class="tk-ax">'+fmt(nice*i/4)+'</text>';}
  var lblEvery=r==='hourly'?6:r==='daily'?5:r==='weekly'?2:1;
  rows.forEach(function(row,i){
    var x=padL+i*band,y=padT+plotH;
    series.forEach(function(f){var v=row[f]||0;if(!v)return;var h=plotH*v/nice;y-=h;
      svg+='<rect x="'+x.toFixed(1)+'" y="'+(y+1).toFixed(1)+'" width="'+bw.toFixed(1)
         +'" height="'+Math.max(0.5,h-2).toFixed(1)+'" rx="1.5" fill="'+(f==='_cr'?CR:D.colors[f])+'"/>';});
    if(i%lblEvery===0)svg+='<text x="'+(x+bw/2).toFixed(1)+'" y="'+(H-8)
      +'" text-anchor="middle" class="tk-ax">'+xlab(row.k,r)+'</text>';
    svg+='<rect class="tk-hit" data-i="'+i+'" x="'+x.toFixed(1)+'" y="'+padT
       +'" width="'+band.toFixed(1)+'" height="'+plotH+'" fill="transparent"/>';
  });
  svg+='</svg>';
  box.innerHTML=svg;
  legend.innerHTML=series.map(function(f){
    return '<span class="lg"><span class="swatch" style="background:'+(f==='_cr'?CR:D.colors[f])
      +'"></span>'+(f==='_cr'?'Cache reads (all models)':D.labels[f])+'</span>';}).join('');
  Array.prototype.forEach.call(box.querySelectorAll('.tk-hit'),function(el){
    el.addEventListener('mousemove',function(e){var row=rows[+el.dataset.i];
      var parts=series.filter(function(f){return row[f];}).map(function(f){
        return '<span class="swatch" style="background:'+(f==='_cr'?CR:D.colors[f])+'"></span>'
          +(f==='_cr'?'Cache reads':D.labels[f])+': <b>'+fmt(row[f])+'</b>';});
      var tot=0;series.forEach(function(f){tot+=row[f]||0;});
      tip.innerHTML='<div class="tk-k">'+row.k+'</div>'+(parts.join('<br>')||'no activity')
        +'<div class="tk-t">total '+fmt(tot)+'</div>';
      tip.style.display='block';tip.style.left=(e.pageX+14)+'px';tip.style.top=(e.pageY-10)+'px';});
    el.addEventListener('mouseleave',function(){tip.style.display='none';});
  });
}
Array.prototype.forEach.call(document.querySelectorAll('.rng'),function(b){
  b.addEventListener('click',function(){
    Array.prototype.forEach.call(document.querySelectorAll('.rng'),function(x){x.classList.remove('active');});
    b.classList.add('active');draw();});});
document.getElementById('show-cr').addEventListener('change',draw);
draw();
})();
"""


def _gauge_cards(snap):
    cards = []
    for g in snap["gauges"]:
        pct = g["pct"]
        toks = g["burn"]["tokens"]
        prem_tok = sum(sum(v[:3]) for f, v in toks.items() if f in PREMIUM)
        all_tok = sum(sum(v[:3]) for v in toks.values())
        if pct is None:
            level, val, note = "", "-", "set a budget in config.json"
        else:
            level = "crit" if pct >= 90 else "warn" if pct >= 70 else "ok"
            val = "%.0f%%" % min(pct, 100)
            note = "resets " + g["resets"]
        remaining = ""
        if g["budget"]:
            rem = max(0.0, g["budget"] - g["burn"]["units"])
            remaining = "~%.0f%% left · " % (rem / g["budget"] * 100)
        bar = ""
        if pct is not None:
            bar = ('<div class="gbar"><span class="%s" style="width:%.1f%%"></span></div>'
                   % (level, min(pct, 100)))
        cards.append(
            '<div class="kpi"><div class="label">%s <span class="est">est.</span></div>'
            '<div class="value %s">%s</div>%s<div class="note">%s%s</div>'
            '<div class="note">%s tok burned%s</div></div>'
            % (html.escape(g["label"]), level, val, bar, remaining, html.escape(note),
               fmt_tok(all_tok),
               " · %s premium" % fmt_tok(prem_tok) if g["key"] != "week_premium" else ""))
    return '<div class="kpis">%s</div>' % "".join(cards)


def _chart_block(snap):
    payload = json.dumps({"series": snap["series"], "families": FAMILY_ORDER,
                          "colors": FAMILY_COLOR, "labels": FAMILY_LABEL},
                         separators=(",", ":"))
    return ("""
<h2>Token burn over time <span class="sub" style="text-transform:none">· stacked by model · input + output + cache-write (toggle cache reads)</span></h2>
<div class="chartbar">
  <div class="seg" role="tablist">
    <button class="rng active" data-r="hourly">Hourly · 48h</button>
    <button class="rng" data-r="daily">Daily · 30d</button>
    <button class="rng" data-r="weekly">Weekly · 12w</button>
    <button class="rng" data-r="monthly">Monthly</button>
  </div>
  <label class="crlab"><input type="checkbox" id="show-cr"> include cache reads</label>
</div>
<div id="tok-chart" class="chartbox"></div>
<div id="tok-legend" class="legend"></div>
<script id="tok-data" type="application/json">%s</script>
""" % payload)


def _heatmap_block(grid):
    peak = max((v for row in grid for v in row), default=0) or 1
    days = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
    cells = []
    for di, row in enumerate(grid):
        cells.append('<div class="hm-lab">%s</div>' % days[di])
        for h, v in enumerate(row):
            a = (v / peak) ** 0.5
            cells.append('<div class="hm-cell" style="background:rgba(38,78,36,%.2f)" '
                         'title="%s %02d:00 · %s tok"></div>' % (a, days[di], h, fmt_tok(v)))
    hours_row = "<div></div>" + "".join(
        '<div class="hm-hour">%s</div>' % (h if h % 3 == 0 else "") for h in range(24))
    return ('<h2>When the burn happens <span class="sub" style="text-transform:none">'
            '· hour-of-day x weekday, last 4 weeks, non-cache-read tokens</span></h2>'
            '<div class="hm">%s%s</div>'
            '<div class="sub" style="margin-top:6px">Schedule heavy automated runs '
            '(agents, cron jobs, batch work) into the light cells so they never contend '
            'with your interactive peak for the 5h session window.</div>'
            % (hours_row, "".join(cells)))


def _cache_block(cache):
    t = cache["totals"]
    ratio = cache["cache_hit_ratio"]
    rows = []
    for fam in FAMILY_ORDER:
        if fam not in cache["by_family"]:
            continue
        a = cache["by_family"][fam]
        rows.append(
            '<tr><td><span class="swatch" style="background:%s"></span><strong>%s</strong></td>'
            '<td class="num">%s</td><td class="num">%s</td><td class="num">%s</td>'
            '<td class="num">%s</td><td class="num">%s</td><td class="num">$%.2f</td></tr>'
            % (FAMILY_COLOR[fam], FAMILY_LABEL[fam], fmt_tok(a[0]), fmt_tok(a[1]),
               fmt_tok(a[2]), fmt_tok(a[3]), "{:,}".format(a[4]), usage_units(fam, a)))
    kpi = "%.1f%%" % (ratio * 100) if ratio is not None else "-"
    return (
        '<h2>Cache economics <span class="sub" style="text-transform:none">· last %d days</span></h2>'
        '<div class="kpis"><div class="kpi"><div class="label">Cache hit ratio</div>'
        '<div class="value">%s</div><div class="note">cache reads ÷ (cache reads + fresh input). '
        'Higher = cheaper context. Long sessions and a stable CLAUDE.md keep this high; '
        'frequent /clear and cold headless runs lower it.</div></div>'
        '<div class="kpi"><div class="label">Fresh input (full price)</div>'
        '<div class="value">%s</div><div class="note">input + cache-write tok</div></div>'
        '<div class="kpi"><div class="label">Cache reads (~10%% price)</div>'
        '<div class="value">%s</div><div class="note">the volume that would be unaffordable at full price</div></div>'
        '<div class="kpi"><div class="label">Output</div>'
        '<div class="value">%s</div><div class="note">the only tokens you cannot cache</div></div></div>'
        '<table style="margin-top:12px"><tr><th>Model</th><th class="num">Input</th>'
        '<th class="num">Output</th><th class="num">Cache write</th><th class="num">Cache read</th>'
        '<th class="num">Msgs</th><th class="num">Usage units</th></tr>%s</table>'
        % (cache["days"], kpi, fmt_tok(t[0] + t[2]), fmt_tok(t[3]), fmt_tok(t[1]), "".join(rows)))


def _findings_block(snap):
    finds = []
    cache = snap["cache"]
    wk = next((g for g in snap["gauges"] if g["key"] == "week_all"), None)
    prem = next((g for g in snap["gauges"] if g["key"] == "week_premium"), None)
    if wk and prem and wk["burn"]["units"]:
        share = prem["burn"]["units"] / wk["burn"]["units"]
        if share > 0.9:
            finds.append(
                "<strong>%.0f%% of this week's burn is premium models.</strong> "
                "Bulk mechanical work (file sweeps, formatting, data extraction) routed to "
                "Sonnet or Haiku subagents stretches the premium window furthest: pass "
                "<code>model: haiku</code> on agent stages that don't need deep reasoning." % (share * 100))
    if cache["cache_hit_ratio"] is not None and cache["cache_hit_ratio"] < 0.85:
        finds.append(
            "<strong>Cache hit ratio is %.0f%%</strong> (healthy is 90%%+). Cold starts are "
            "expensive: batch related asks into one session instead of many short ones."
            % (cache["cache_hit_ratio"] * 100))
    grid = snap["heatmap"]
    flat = [(d, h, v) for d, row in enumerate(grid) for h, v in enumerate(row) if v]
    if flat:
        night = sum(v for d, h, v in flat if h < 7 or h >= 22)
        total = sum(v for _, _, v in flat)
        if total and night / total > 0.25:
            finds.append(
                "<strong>%.0f%% of burn lands overnight (22:00-07:00)</strong>: scheduled "
                "agents are doing real volume. Check their model tier and cadence; each one "
                "that can drop a tier or halve its frequency is pure headroom." % (night / total * 100))
    if not finds:
        finds.append("No optimization flags this period. Burn mix, cache ratio, and "
                     "scheduling all look healthy.")
    return ('<h2>Optimization findings <span class="sub" style="text-transform:none">'
            '· computed from the current data</span></h2>'
            + "".join('<div class="callout" style="margin-bottom:8px">%s</div>' % f for f in finds))


def render(snap):
    cal = ("Budgets are <strong>calibrated estimates</strong>: Anthropic doesn't publish "
           "plan token numbers, and they vary. To calibrate: run <code>/usage</code> in "
           "Claude Code, note its session and weekly percentages, and scale the budgets in "
           "<code>config.json</code> until these gauges match. Set <code>week_reset_anchor</code> "
           "from the reset time /usage shows.")
    return """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Claude Token Tracker</title><style>%s</style></head><body>
<h1>Claude Token Tracker</h1>
<div class="meta">Generated %s · ledger last collected %s · all projects, subagents included ·
plan: %s · burn measured in usage units (list-price $ equivalent) · 100%% local</div>
%s
<div class="callout" style="margin-top:12px">%s</div>
%s%s%s%s
<footer>All data is parsed locally from <code>~/.claude/projects</code> and
<code>~/.claude/stats-cache.json</code>; nothing leaves this machine. History accumulates in
<code>data/ledger.json</code> and survives Claude Code's ~30-day transcript pruning; never
delete it. Gauges are estimates, not Anthropic's numbers.
Part of <a href="https://github.com/adamoakleyew/claude-skills">claude-skills</a>.</footer>
<script>%s</script></body></html>""" % (
        CSS, snap["generated"], html.escape(snap.get("last_run") or "never"),
        html.escape(snap["plan_name"]), _gauge_cards(snap), cal,
        _chart_block(snap), _heatmap_block(snap["heatmap"]),
        _cache_block(snap["cache"]), _findings_block(snap), TOK_JS)


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--full", action="store_true", help="re-parse every transcript")
    ap.add_argument("--no-open", action="store_true", help="don't open the dashboard")
    ap.add_argument("--projects", default=PROJECTS, help="transcripts root (default ~/.claude/projects)")
    args = ap.parse_args()

    config = load_config()
    ledger, stats = collect(full=args.full, projects_dir=args.projects)
    snap = snapshot(ledger, config)
    with open(DASHBOARD, "w") as f:
        f.write(render(snap))
    print(json.dumps({"dashboard": DASHBOARD, "gauges": {
        g["key"]: g["pct"] for g in snap["gauges"]}, **stats}, indent=1))
    if not args.no_open and sys.platform == "darwin":
        subprocess.run(["open", DASHBOARD], check=False)


if __name__ == "__main__":
    main()
