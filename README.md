# Monid Bot

Ask about LinkedIn in plain language and get answers from your **Claude** or **Gemini subscription**: no paid model API keys. The data comes from [Monid](https://monid.ai)'s pay-per-call LinkedIn endpoints. **This bot only works with LinkedIn** (see [LinkedIn only](#linkedin-only)).

```
$ monid-bot ask "Which endpoints can search LinkedIn profiles by job title?"
  → discover 'linkedin profile search job title'
    ← 8 endpoints
- apify /harvestapi/linkedin-profile-search: keyword search with title, company, school and location filters, 0.03 USD tiered
- everyinfra /linkedin/profile_search: by current job title and location, 0.000556 USD per result
...
```

What you can ask for:

- **People:** a profile by URL or name, or a search by keyword, title, company, school or location.
- **Companies:** a company page and its employees.
- **Posts:** a person's or a company's recent posts with engagement, or a search by text.
- **Jobs:** job search by title, location and workplace type, and a job's full details.

## Just open the folder and ask

The simplest way to use it: open this folder in **Claude Code** or **Antigravity** and say what you want. No commands, no approvals.

```bash
cd ~/dev/projects/monid-bot
claude        # or: agy    (or open the folder in T3 Code / the Antigravity app)
> Find 10 product designers in Barcelona and save them to a CSV
```

The agent uses Monid on its own and saves files to `results/`. What makes that work:

- **Instructions:** `AGENTS.md` tells the agent to do data tasks itself with Monid; `CLAUDE.md` imports it for Claude Code, and Antigravity reads it directly.
- **Claude Code:** `.mcp.json` starts the Monid server (`monid-bot mcp`), and `.claude/settings.json` pre-approves that server, its tools, and writing to `results/`.
- **Antigravity:** `monid-bot install gemini` registers the server globally and adds the `mcp(monid/*)` allow rule to `~/.gemini/antigravity-cli/settings.json`, so it doesn't ask before each call.

The spending caps below still apply to every run. Each chat session gets its own budget.

## How the CLI works

The `monid-bot` command doesn't call any model API either. It runs the AI apps you're already signed into, in headless mode:

| `--llm` | App | Signed in with |
|---|---|---|
| `claude`, `claude:sonnet`, `claude:opus`, `claude:haiku` | Claude Code (`claude -p`) | your Claude subscription |
| `gemini`, `gemini:<model>` | Antigravity CLI (`agy -p`) | your Google account / Google AI plan |

Monid reaches both apps through a small local MCP server (`python -m monid_bot.mcp_server`) that reads your Monid key from the bot's config file. Every question follows Monid's **discover → inspect → run** flow ([SKILL.md](https://monid.ai/SKILL.md)).

Models for `gemini:` are whatever `agy models` lists, for example `gemini-4-neon-high`. Antigravity also serves Claude models (`gemini:claude-sonnet-5-5-medium`), which bill against your Google plan.

**Each run is locked down to Monid only.** Monid results contain scraped web content, which could carry instructions aimed at the model:

- **Claude Code** runs with no built-in tools at all (`--tools ""`), only the Monid server (`--strict-mcp-config`), and refuses anything else (`--permission-mode dontAsk`).
- **Antigravity** runs with per-session permissions: Monid allowed; shell commands, file writes and web browsing denied; and no reading of credential folders (`~/.ssh`, `~/.config`, OAuth tokens, ...).
- **No API billing:** API-key variables (`ANTHROPIC_API_KEY`, `GEMINI_API_KEY`, ...) are removed from the app's environment, so it always uses your signed-in subscription.

## LinkedIn only

The Monid server enforces it (`monid_bot/tools.py`), so it holds in the bot's chat, in the open folder and in your other sessions:

- An endpoint counts as LinkedIn when its provider or its path says `linkedin`, in any case: `apify /harvestapi/linkedin-profile-search`, `litescrape /linkedin/jobs`, `anyapi /linkedin.profile`.
- `monid_discover` adds "linkedin" to a search that doesn't mention it and returns LinkedIn endpoints only.
- `monid_inspect` and `monid_run` refuse any other endpoint before Monid is called, so nothing else can be charged.
- The model is told to answer anything else with "this bot only works with LinkedIn".

## Setup

```bash
python3 -m venv .venv && .venv/bin/pip install -e .   # stdlib only, nothing else to install
.venv/bin/monid-bot setup        # Monid key, default app, spending limits
.venv/bin/monid-bot doctor --live
```

`setup` writes `~/.config/monid-bot/config.env` (owner-only). For Gemini it also registers the Monid server in Antigravity (`agy mcp add monid ...`, undo with `agy mcp remove monid`), which makes Monid available in your own `agy` sessions too. To get Monid in your normal Claude Code sessions as well, run `monid-bot install claude`; the bot itself doesn't need that.

## Usage

```bash
monid-bot                                    # chat with your default app
monid-bot --llm gemini                       # chat with Gemini (Antigravity)
monid-bot ask "Remote backend jobs in Spain posted this week, with salary when shown"
monid-bot --llm claude:opus ask "Stripe's LinkedIn page: size, HQ, industry, and its last 5 posts"
echo "Find 10 product designers in Barcelona" | monid-bot ask -
monid-bot spent                              # every paid run, with its cost
monid-bot balance                            # Monid wallet
```

In chat: `/model gemini` or `/model claude:sonnet` switches app or model, `/new` starts over, `/spent`, `/balance`, `/exit`. Follow-up questions continue the same conversation (Claude Code `--resume`, Antigravity `--conversation`). Switching between Claude and Gemini starts a fresh conversation.

## Spending controls

Discover and inspect are free; runs are charged to your Monid wallet. The MCP server enforces:

- **Per-run cap** (`MONID_MAX_COST_PER_RUN`, default $0.10, or `--max-cost`): sent to Monid as `maxCost`, so Monid itself refuses a run estimated above it. Per-result and metered endpoints bill actual usage and can end slightly above.
- **Session budget** (`MONID_SESSION_BUDGET`, default $1.00, or `--budget`): one chat, or one `ask`. Each run's cap shrinks to what's left; at zero, runs are refused.
- **Idempotency keys** on every run, so a retry never charges twice.
- **A ledger** at `~/.local/share/monid-bot/runs/ledger.jsonl` with every paid run and its cost (`monid-bot spent`). Full outputs are saved next to it; the model sees a trimmed copy.

These limits also apply when you use Monid from your own `agy` or Claude Code sessions, where each app session gets its own budget.

## Files

```
monid_bot/
  backends.py     runs claude -p / agy -p headless, locked down, and parses their stream-json
  mcp_server.py   Monid as a stdio MCP server (stdlib only)
  tools.py        the 5 Monid tools, LinkedIn only + cost guards + ledger
  monid.py        Monid REST client (retries, async run polling, cost parsing)
  cli.py          chat / ask / setup / install / doctor / balance / spent
  config.py       ~/.config/monid-bot/config.env
tests/            offline: fake Monid API + fake claude/agy executables that start the real MCP server
```

Run the tests with `.venv/bin/python -m unittest` (about 3 seconds). For coverage and the quality tools: `pip install -e ".[dev]"`.
