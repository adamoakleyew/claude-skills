# claude-skills

**Claude Code skills we run for real at [Express Writers](https://expresswriters.com/?utm_source=github&utm_medium=skill_repo&utm_campaign=claude_skills), published as we learn what works.**

These aren't prompt packs. They're working tools: parsers, ledgers, dashboards, and
scoring logic that Claude Code can drive, built for our own operations first and
genericized here. We run a content marketing agency serving enterprise clients
heavily on Claude Code; the internal tools that survive daily use are the ones
that get published.

**Zero setup by design:** standard-library Python only. No pip installs, no API
keys, no accounts, no telemetry. Copy a folder, run one file.

---

## Skills

| Skill | What it does | Highlights |
|---|---|---|
| [**token-limit-tracker**](./token-limit-tracker/) | See and optimize your Claude Code token usage before you hit plan limits | Burn gauges for the 5h session + weekly windows, hourly-to-monthly charts by model, cache economics, hour-of-day heatmap, computed optimization findings |

<p align="center"><img src="token-limit-tracker/assets/dashboard.png" alt="token-limit-tracker dashboard" width="720"></p>

---

## Quick start

```bash
git clone https://github.com/adamoakleyew/claude-skills.git

# install as a Claude Code skill
cp -r claude-skills/token-limit-tracker ~/.claude/skills/

# then, in any Claude Code session:
#   /token-limit-tracker
#   ...or just ask: "show my token usage"
```

Or run any skill standalone, no Claude required:

```bash
cd claude-skills/token-limit-tracker
python3 token_tracker.py --full
```

Each skill folder is self-contained: `SKILL.md` is the brain Claude reads, the
README covers standalone use, and everything runs from the folder it lives in.

---

## What makes these different

**Built to survive real use, not to demo well:**

- **token-limit-tracker** keeps a persistent hourly ledger with elementwise-max merges,
  so history survives Claude Code's ~30-day transcript pruning and rescans can
  never double-count. Burn is weighted by per-model, per-token-type pricing
  ("usage units"), because plan limits meter compute cost, and a raw token count
  misreads burn by 50x when 95% of your volume is cache reads.
- Session windows are simulated the way the plan actually works: a 5h window
  opens at the first activity after the previous one expires.
- Chart palettes are colorblind-validated, not eyeballed.
- Everything degrades gracefully: a missing config, a pruned transcript, or a
  new model id never breaks a run.

**And private by construction:** every skill parses local files only. Nothing is
uploaded, there are no network calls, and there is no telemetry of any kind, not
even opt-in. Your usage data is yours.

---

## Coming next

The internal versions of these already run our agency; they get genericized and
published as they stabilize:

- **roi-tracker**: mine your own Claude Code transcripts into a valued ledger of
  what the work would have cost to buy
- **geo-aeo-audit**: score how visible a site is in AI search (ChatGPT,
  Perplexity, Google AI Overviews) across a 5-pillar framework
- **site-health**: an autonomous detect/triage loop for production WordPress

Star or watch the repo to catch them when they land.

---

## Contributing

Issues and PRs welcome. Keep skills self-contained (stdlib-only Python, no
network calls), keep SKILL.md honest about what triggers it, and never commit
runtime data (`data/`, `dashboard.html`, `config.json` are gitignored).

## License

MIT. Use them, fork them, ship them.

---

<div align="center">

**Want content built for AI search, by a senior human team? →
[Express Writers](https://expresswriters.com/?utm_source=github&utm_medium=skill_repo&utm_campaign=claude_skills)**

*These skills are how we run our own shop. Written by people. Built for authority.*

by [Adam Oakley](https://www.linkedin.com/in/adam-oakley) · president, Express Writers

</div>
