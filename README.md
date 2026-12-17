# Monid Bot

Ask for live data in plain language and get answers from your **Claude** or **Gemini subscription**: no paid model API keys. The data comes from [Monid](https://monid.ai), which puts thousands of pay-per-call endpoints behind one key: web search and scraping, social media (including the Chinese platforms), people and company enrichment, email and phone verification, maps and reviews, e-commerce prices, real estate, financial and on-chain data, news, and image, video, speech and music generation.

```
$ monid-bot ask "Which Monid endpoints can get Google Maps reviews for a business?"
  → discover 'google maps reviews'
    ← 3 endpoints
- everyinfra /google_maps_reviews/reviews: reviews of one place, 0.001389 USD per result
- crawl4ai /google/maps-reviews: reviews of a place, 0.00014 USD per call
...
```

## Just open the folder and ask

The simplest way to use it: open this folder in **Claude Code** or **Antigravity** and say what you want. No commands, no approvals.

```bash
cd ~/dev/projects/monid-bot
claude        # or: agy    (or open the folder in T3 Code / the Antigravity app)
> Compare the 5 best-rated 27-inch 4K monitors on Amazon under $400 and save a CSV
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
monid-bot ask "Top 5 Amazon results for a 27-inch 4K monitor, with price and rating"
monid-bot --llm claude:opus ask "Enrich the company stripe.com: size, funding, HQ"
echo "Latest 10 posts on r/LocalLLaMA about Qwen" | monid-bot ask -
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
  tools.py        the 5 Monid tools + cost guards + ledger
  monid.py        Monid REST client (retries, async run polling, cost parsing)
  cli.py          chat / ask / setup / install / doctor / balance / spent
  config.py       ~/.config/monid-bot/config.env
tests/            offline: fake Monid API + fake claude/agy executables that start the real MCP server
```

Run the tests with `.venv/bin/python -m unittest` (about 3 seconds). For coverage and the quality tools: `pip install -e ".[dev]"`.
