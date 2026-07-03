# token-limit-tracker

See and optimize your Claude Code token usage. One Python file, no dependencies,
100% local.

![Token tracker dashboard](assets/dashboard.png)

Claude Code keeps full transcripts of every session on your machine, including
per-message token usage by model. This skill parses them into a persistent
hourly ledger and renders a single `dashboard.html`:

- **Plan-limit gauges**: estimated burn inside the 5h session window and the
  weekly windows (all models, and premium models separately), with reset times
- **Burn charts**: hourly, daily, weekly, monthly, stacked by model, with a
  toggle for cache reads (which are usually 90%+ of raw volume)
- **Heatmap**: hour-of-day by weekday, so you can schedule heavy automated work
  away from your interactive peak
- **Cache economics**: your cache hit ratio and what it saves you
- **Optimization findings**: computed callouts, like "97% of this week's burn
  is premium models" or "28% of burn lands overnight"

## Why a ledger

Claude Code prunes transcripts after about 30 days, so your history evaporates.
`data/ledger.json` accumulates hourly aggregates forever. Merges are
elementwise-max per hour/model/metric, which makes every rescan idempotent:
partial scans can never double-count or shrink history.

## Install

```bash
# as a Claude Code skill (then just ask Claude: "show my token usage")
cp -r token-limit-tracker ~/.claude/skills/

# or run it directly
cd token-limit-tracker && python3 token_tracker.py --full
```

Optional but recommended, keep the ledger current in the background (macOS):

```bash
./install-launchd.sh
```

## Calibrating the gauges

Anthropic does not publish per-plan token limits, so the gauges compare burn
against budgets you calibrate in `config.json` (copy `config.example.json`).
Burn is measured in "usage units" (list-price USD equivalent), because plan
limits meter compute cost, not flat token counts.

Run `/usage` inside Claude Code, compare its percentages to the gauges, and
scale the three budget numbers until they match. Set `week_reset_anchor` from
the reset time `/usage` shows. Two readings a few days apart get you within a
few percent.

## Privacy

Everything is parsed locally from `~/.claude/projects` and
`~/.claude/stats-cache.json`. Nothing is uploaded, no analytics, no network
calls at all. The dashboard is a static local file.

## FAQ

**Does this show my real limits?** No. It estimates burn against budgets you
calibrate. Anthropic's own `/usage` is the ground truth; this tool gives you
the history, breakdowns, and optimization signals `/usage` doesn't.

**Which sessions count?** All of them: every project directory and subagent
transcripts too, since plan limits are account-wide per machine login.

**What are "usage units"?** Tokens weighted by list API pricing per model and
token type (input, output, cache write, cache read). A cache-read token costs
about 1% of an output token, so counting raw tokens would wildly misread burn.

---

<div align="center">

Genericized from the internal version we run on our own Claude Max plan at
[Express Writers](https://expresswriters.com/?utm_source=github&utm_medium=skill_repo&utm_campaign=claude_skills).
Part of [claude-skills](../README.md). If it saved you a limit lockout, star the repo.

by [Adam Oakley](https://www.linkedin.com/in/adam-oakley) · president, Express Writers

</div>
