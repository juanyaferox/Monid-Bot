"""Command-line interface: chat, ask, setup, install, doctor, balance, spent."""

from __future__ import annotations

import argparse
import getpass
import json
import os
import shutil
import subprocess
import sys
import uuid

from . import __version__
from .backends import (
    BackendError, ClaudeBackend, GeminiBackend, app_binary, app_installed, gemini_has_monid, install_commands,
    make_backend, parse_llm,
)
from .config import DEFAULT_ENV_FILE, Settings, load_config, write_dotenv
from .monid import MonidClient, MonidError, money
from .tools import Ledger

# -- terminal styling ------------------------------------------------------------------

_COLOR = sys.stderr.isatty() and not os.environ.get("NO_COLOR")


def _c(code: str, text: str) -> str:
    return f"\033[{code}m{text}\033[0m" if _COLOR else text


def dim(t: str) -> str: return _c("2", t)
def bold(t: str) -> str: return _c("1", t)
def green(t: str) -> str: return _c("32", t)
def yellow(t: str) -> str: return _c("33", t)
def red(t: str) -> str: return _c("31", t)
def cyan(t: str) -> str: return _c("36", t)


def _clip(text: str, n: int) -> str:
    return text if len(text) <= n else text[: n - 1] + "…"


def _usd(value: float | None) -> str:
    """$1.50, $0.10, $0.003: at least cents, more digits only when they matter."""
    if value is None:
        return "?"
    if abs(value) >= 1:
        return f"${value:.2f}"
    whole, _, frac = f"{value:.4f}".rstrip("0").partition(".")
    return f"${whole}.{frac.ljust(2, '0')}"


class Printer:
    """Shows what the model is doing with Monid, as short lines on stderr."""

    def __init__(self, quiet: bool = False, verbose: bool = False):
        self.quiet, self.verbose = quiet, verbose

    def __call__(self, kind: str, data: dict) -> None:
        if self.quiet and kind != "notice":
            return
        out = sys.stderr
        if kind == "notice":
            print(yellow(f"  ! {data['message']}"), file=out)
        elif kind == "tool_start":
            print(dim("  → ") + self._describe(data["name"], data.get("arguments") or {}), file=out)
        elif kind == "tool_end":
            self._result(data, out)

    def _result(self, data: dict, out) -> None:
        try:
            result = json.loads(data["content"])
        except (ValueError, TypeError):
            if data.get("is_error"):
                print(red(f"    ✗ {_clip(str(data.get('content')), 300)}"), file=out)
            return
        if not isinstance(result, dict):
            return
        if result.get("error") or data.get("is_error"):
            print(red(f"    ✗ {_clip(str(result.get('error', data['content'])), 300)}"), file=out)
        elif "results" in result and "query" in result:
            print(dim(f"    ← {result.get('count', 0)} endpoints"), file=out)
        elif "howToCall" in result:
            print(dim(f"    ← {result.get('price', '')}"), file=out)
        elif "runId" in result:
            parts = [result.get("status", "?")]
            if result.get("providerHttpStatus") not in (None, 200):
                parts.append(f"provider {result['providerHttpStatus']}")
            parts.append(_usd(result.get("costUsd")))
            if result.get("fullOutputSavedTo"):
                parts.append(f"saved {result['fullOutputSavedTo']}")
            good = result.get("status") == "COMPLETED" and (result.get("providerHttpStatus") or 200) < 400
            print("    " + (green if good else yellow)("← " + " · ".join(parts)), file=out)
        elif "balance" in result:
            print(dim(f"    ← balance {_usd(money(result.get('balance')))}"), file=out)
        if self.verbose:
            print(dim("    " + _clip(data["content"], 800)), file=out)

    @staticmethod
    def _describe(name: str, args: dict) -> str:
        if name == "monid_discover":
            return f"discover {cyan(repr(args.get('query', '')))}"
        if name in ("monid_inspect", "monid_run"):
            verb = name.split("_", 1)[1]
            return f"{verb} {cyan(str(args.get('provider')) + ' ' + str(args.get('endpoint')))}"
        if name == "monid_get_run":
            return f"check run {args.get('run_id')}"
        if name == "monid_balance":
            return "balance"
        return dim(f"{name} {_clip(json.dumps(args, ensure_ascii=False), 120)}")


def _ledger(settings: Settings) -> Ledger:
    return Ledger(settings.output_dir / "ledger.jsonl")


def _new_session() -> str:
    return "bot-" + uuid.uuid4().hex[:12]


# -- commands ---------------------------------------------------------------------------

HELP = """Commands:
  /model [spec]   show or switch: claude, claude:opus, claude:sonnet, gemini, gemini:<model>
  /new            start a new conversation (same spending budget)
  /balance        Monid wallet balance
  /spent          paid runs in this session
  /help           this help
  /exit           quit (Ctrl-D also works; Ctrl-C stops the current question)"""


def cmd_chat(settings: Settings, args) -> int:
    session = _new_session()
    backend = make_backend(settings, session)
    printer = Printer(verbose=args.verbose)
    try:
        import readline  # noqa: F401  (line editing and history)
    except ImportError:
        pass
    print(bold("Monid Bot") + dim(f"  ·  {backend.label}  ·  run cap {_usd(settings.max_cost_per_run)}"
                                 f"  ·  session budget {_usd(settings.session_budget)}"))
    print(dim("Ask for any data: prices, reviews, social posts, company info, search... /help for commands.\n"))
    while True:
        try:
            line = input(bold("you › ")).strip()
        except EOFError:
            print()
            return 0
        except KeyboardInterrupt:
            print()
            continue
        if not line:
            continue
        if line.startswith("/"):
            result = _slash(line, backend, settings, session)
            if result is True:
                return 0
            if result is not None:
                backend = result
            continue
        spent_before = _ledger(settings).spent(session)
        try:
            turn = backend.ask(line, printer)
        except KeyboardInterrupt:
            print(yellow("\n  ! Stopped."))
            continue
        except BackendError as e:
            print(red(f"  ✗ {e}"))
            continue
        print("\n" + bold("bot › ") + turn.text.strip() + "\n")
        spent = _ledger(settings).spent(session)
        if spent != spent_before or args.verbose:
            print(dim(f"  Monid spent this session: {_usd(spent)} of {_usd(settings.session_budget)}\n"))


def _slash(line: str, backend, settings: Settings, session: str):
    cmd, _, rest = line.partition(" ")
    cmd = cmd.lower()
    if cmd in ("/exit", "/quit", "/q"):
        return True
    if cmd == "/help":
        print(HELP)
    elif cmd in ("/new", "/reset"):
        backend.reset()
        print(dim("  New conversation."))
    elif cmd == "/balance":
        try:
            _print_balance(MonidClient(settings.monid_api_key or "", settings.monid_api_base).balance())
        except MonidError as e:
            print(red(f"  ✗ {e}"))
    elif cmd == "/spent":
        _print_spent(settings, session)
    elif cmd == "/model":
        if not rest.strip():
            print(f"  {backend.label}")
            return None
        try:
            new = make_backend(settings, session, rest.strip())
        except ValueError as e:
            print(red(f"  ✗ {e}"))
            return None
        if new.name != backend.name:
            print(dim("  Switched apps: the new one starts a fresh conversation."))
        else:
            new.conversation = backend.conversation
        print(dim(f"  Now using {new.label}"))
        return new
    else:
        print(f"  Unknown command {cmd}. /help lists commands.")
    return None


def cmd_ask(settings: Settings, args) -> int:
    question = " ".join(args.question).strip()
    if question in ("", "-"):
        question = sys.stdin.read().strip()
    if not question:
        print("Nothing to ask.", file=sys.stderr)
        return 2
    session = _new_session()
    backend = make_backend(settings, session)
    turn = backend.ask(question, Printer(quiet=args.quiet, verbose=args.verbose))
    print(turn.text.strip())
    spent = _ledger(settings).spent(session)
    if not args.quiet and spent:
        print(dim(f"\n  Monid spent: {_usd(spent)}"), file=sys.stderr)
    return 0 if turn.ok else 1


def cmd_balance(settings: Settings, _args) -> int:
    _print_balance(MonidClient(settings.monid_api_key or "", settings.monid_api_base).balance())
    return 0


def cmd_spent(settings: Settings, _args) -> int:
    _print_spent(settings, None)
    return 0


def _print_balance(data: dict) -> None:
    print(f"  Monid balance {_usd(money(data.get('balance')))}  ·  held for running jobs {_usd(money(data.get('held')))}")


def _print_spent(settings: Settings, session: str | None) -> None:
    entries = [e for e in _ledger(settings).entries() if session is None or e.get("session") == session]
    for e in entries[-50:]:
        print(f"  {e.get('ts', ''):<19}  {e.get('status', ''):<10} {_usd(e.get('costUsd')):>8}  "
              f"{e.get('provider')} {e.get('endpoint')}")
    total = sum(float(e.get("costUsd") or 0) for e in entries)
    scope = "this session" if session else f"all time ({len(entries)} runs)"
    print(f"  total {scope}: {_usd(total)}")


def cmd_install(settings: Settings, args) -> int:
    for target in args.targets or ["gemini"]:
        if not app_installed(target):
            print(red(f"  ✗ {app_binary(target)} not found; skipping {target}."))
            continue
        for step in install_commands(target):
            print(dim("  $ " + " ".join(step)))
            if subprocess.run(step).returncode != 0:
                print(red(f"  ✗ Registering Monid in {target} failed."))
                return 1
    return 0


def cmd_doctor(settings: Settings, args) -> int:
    ok = True
    print(bold("Monid"))
    if not settings.monid_api_key:
        print(red("  ✗ MONID_API_KEY is not set. Run `monid-bot setup`."))
        ok = False
    else:
        try:
            client = MonidClient(settings.monid_api_key, settings.monid_api_base)
            client.whoami()
            print(green("  ✓ API key accepted"))
            _print_balance(client.balance())
        except MonidError as e:
            print(red(f"  ✗ {e}"))
            ok = False

    print(bold("Claude (Claude Code)"))
    claude = ClaudeBackend(settings, "doctor")
    if claude.available():
        version = subprocess.run([claude.binary, "--version"], capture_output=True, text=True).stdout.strip()
        print(green(f"  ✓ {version or claude.binary}"))
    else:
        print(yellow(f"  - not installed. {claude.install_hint}"))

    print(bold("Gemini (Antigravity CLI)"))
    gemini = GeminiBackend(settings, "doctor")
    if gemini.available():
        registered = gemini_has_monid()
        print(green("  ✓ agy installed") + ("; Monid registered" if registered else ""))
        if not registered:
            print(yellow("  ! Monid isn't registered in Antigravity: run `monid-bot install gemini`"))
    else:
        print(yellow(f"  - not installed. {gemini.install_hint}"))

    if args.live:
        for backend in (claude, gemini):
            if not backend.available():
                continue
            print(bold(f"Live check: {backend.name}") + dim("  (one short question, uses a little subscription quota)"))
            try:
                turn = backend.ask("Call monid_balance and reply with just the balance in USD.", Printer(quiet=True))
                print((green("  ✓ ") if turn.ok else yellow("  ! ")) + _clip(turn.text.strip(), 200))
            except BackendError as e:
                print(red(f"  ✗ {e}"))
                ok = False
    else:
        print(dim("\nAdd --live to also ask each app one short question through Monid."))
    return 0 if ok else 1


def cmd_setup(settings: Settings, args) -> int:
    env_path = args.env_file or DEFAULT_ENV_FILE
    updates: dict[str, str] = {}
    print(bold("Monid Bot setup") + dim(f"  (writes {env_path})\n"))

    print(bold("1. Monid API key"))
    key = settings.monid_api_key if settings.monid_api_key and _check_monid(settings.monid_api_key, settings) else None
    while not key:
        print("  Create a key at https://app.monid.ai/access/api-keys")
        entered = getpass.getpass("  Paste your Monid API key (hidden): ").strip()
        if not entered:
            print(yellow("  Skipped. Set MONID_API_KEY later."))
            break
        if _check_monid(entered, settings):
            key = updates["MONID_API_KEY"] = entered

    print(bold("\n2. Which app answers by default"))
    have = [name for name, b in (("claude", ClaudeBackend), ("gemini", GeminiBackend)) if b(settings, "x").available()]
    print(f"  Installed: {', '.join(have) or 'none'}  (claude = Claude Code, gemini = Antigravity CLI)")
    current = parse_llm(settings.llm)[0]
    choice = input(f"  claude or gemini, optionally :model [{settings.llm if current in have else (have or ['claude'])[0]}]: ").strip()
    choice = choice or (settings.llm if current in have else (have or ["claude"])[0])
    parse_llm(choice)
    updates["LLM"] = choice

    print(bold("\n3. Spending limits") + dim("  (USD; Monid charges per run)"))
    per_run = input(f"  Max cost per run [{settings.max_cost_per_run}]: ").strip()
    budget = input(f"  Budget per session [{settings.session_budget}]: ").strip()
    updates["MONID_MAX_COST_PER_RUN"] = str(float(per_run)) if per_run else str(settings.max_cost_per_run)
    updates["MONID_SESSION_BUDGET"] = str(float(budget)) if budget else str(settings.session_budget)

    write_dotenv(env_path, updates)
    print(green(f"\n  ✓ Saved {env_path} (owner-only permissions)."))

    if "gemini" in have and not gemini_has_monid():
        print(bold("\n4. Register Monid in Antigravity") + dim("  (needed for gemini; also gives your own agy sessions Monid)"))
        if _yes("  Run `agy mcp add monid ...` now?", default=True):
            cmd_install(settings, argparse.Namespace(targets=["gemini"]))
    print(bold("\nDone.") + " Try " + cyan("monid-bot doctor --live") + " then " + cyan("monid-bot"))
    return 0


def _check_monid(key: str, settings: Settings) -> bool:
    try:
        client = MonidClient(key, settings.monid_api_base)
        client.whoami()
        print(green("  ✓ Key works.") + f" Balance {_usd(money(client.balance().get('balance')))}")
        return True
    except MonidError as e:
        print(red(f"  ✗ {e}"))
        return False


def _yes(prompt: str, default: bool) -> bool:
    try:
        answer = input(prompt + (" [Y/n] " if default else " [y/N] ")).strip().lower()
    except EOFError:
        return default
    return default if not answer else answer in ("y", "yes")


# -- entry point ------------------------------------------------------------------------


def _parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    s = argparse.SUPPRESS
    common.add_argument("--llm", default=s, help="claude[:model] or gemini[:model], e.g. claude:sonnet")
    common.add_argument("--max-cost", type=float, default=s, help="max USD per Monid run")
    common.add_argument("--budget", type=float, default=s, help="max USD per session")
    common.add_argument("--env-file", default=s, help=f"config file (default ./.env, then {DEFAULT_ENV_FILE})")
    common.add_argument("-v", "--verbose", action="store_true", default=s, help="show tool results")
    common.add_argument("-q", "--quiet", action="store_true", default=s, help="print only the answer")

    parser = argparse.ArgumentParser(
        prog="monid-bot", parents=[common],
        description="Ask for live data from Monid, answered by your Claude or Gemini subscription.",
    )
    parser.add_argument("--version", action="version", version=f"monid-bot {__version__}")
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("chat", parents=[common], help="interactive chat (default)")
    ask = sub.add_parser("ask", parents=[common], help="ask one question and print the answer")
    ask.add_argument("question", nargs="*", help="the question ('-' or empty reads stdin)")
    sub.add_parser("setup", parents=[common], help="Monid key, default app and spending limits")
    install = sub.add_parser("install", parents=[common], help="register the Monid MCP server in claude and/or gemini")
    install.add_argument("targets", nargs="*", choices=["claude", "gemini"], help="default: gemini")
    doctor = sub.add_parser("doctor", parents=[common], help="check the Monid key and both apps")
    doctor.add_argument("--live", action="store_true", help="also send each app one short question")
    sub.add_parser("balance", parents=[common], help="Monid wallet balance")
    sub.add_parser("spent", parents=[common], help="log of paid Monid runs")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    for name, default in (("env_file", None), ("verbose", False), ("quiet", False)):
        if not hasattr(args, name):
            setattr(args, name, default)
    load_config(args.env_file)
    settings = Settings.from_env()
    if hasattr(args, "llm"):
        settings.llm = args.llm
    if hasattr(args, "max_cost"):
        settings.max_cost_per_run = args.max_cost
        os.environ["MONID_MAX_COST_PER_RUN"] = str(args.max_cost)  # reaches the MCP server
    if hasattr(args, "budget"):
        settings.session_budget = args.budget
        os.environ["MONID_SESSION_BUDGET"] = str(args.budget)
    if args.env_file:
        os.environ["MONID_ENV_FILE"] = os.path.abspath(args.env_file)

    command = args.command or "chat"
    handlers = {"chat": cmd_chat, "ask": cmd_ask, "setup": cmd_setup, "install": cmd_install,
                "doctor": cmd_doctor, "balance": cmd_balance, "spent": cmd_spent}
    if command in ("chat", "ask", "balance") and not settings.monid_api_key:
        print(red("MONID_API_KEY is not set.") + " Run " + cyan("monid-bot setup"), file=sys.stderr)
        return 2
    try:
        return handlers[command](settings, args)
    except KeyboardInterrupt:
        print(file=sys.stderr)
        return 130
    except (ValueError, BackendError, MonidError) as e:
        print(red(f"✗ {e}"), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
