"""Command-line interface: chat, ask, setup, install, doctor, balance, spent."""

from __future__ import annotations

import argparse
import getpass
import json
import os
import subprocess
import sys
import uuid

from . import __version__, mcp_server
from .backends import (
    APP_BINARIES, MONID_GRANT, Backend, BackendError, ClaudeBackend, GeminiBackend, allow_monid_in_gemini, app_binary,
    app_installed, gemini_allows_monid, gemini_has_monid, install_commands, make_backend, parse_llm,
)
from .config import DEFAULT_ENV_FILE, Settings, load_config, write_dotenv
from .monid import MonidClient, MonidError, money
from .tools import Ledger, clip, entry_cost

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


def _usd(value: float | None) -> str:
    """$1.50, $0.10, $0.003: at least cents, more digits only when they matter."""
    if value is None:
        return "?"
    if abs(value) >= 1:
        return f"${value:.2f}"
    whole, _, frac = f"{value:.4f}".rstrip("0").partition(".")
    return f"${whole}.{frac.ljust(2, '0')}"


# -- status lines -----------------------------------------------------------------------


class Printer:
    """Shows what the model is doing with Monid, as short lines on stderr."""

    def __init__(self, quiet: bool, verbose: bool):
        self.quiet, self.verbose = quiet, verbose

    def __call__(self, kind: str, data: dict) -> None:
        if self.quiet and kind != "notice":
            return
        if kind == "notice":
            print(yellow(f"  ! {data['message']}"), file=sys.stderr)
        elif kind == "tool_start":
            print(dim("  → ") + _describe_call(data["name"], data.get("arguments") or {}), file=sys.stderr)
        elif kind == "tool_end":
            self._result(data)

    def _result(self, data: dict) -> None:
        content, is_error = data["content"], bool(data.get("is_error"))
        result = _json_object(content)
        if result is None:
            if is_error:
                print(red(f"    ✗ {clip(str(content), 300)}"), file=sys.stderr)
            return
        line = _result_line(result, content, is_error)
        if line:
            print(line, file=sys.stderr)
        if self.verbose:
            print(dim("    " + clip(content, 800)), file=sys.stderr)


def _json_object(text) -> dict | None:
    try:
        value = json.loads(text)
    except (ValueError, TypeError):
        return None
    return value if isinstance(value, dict) else None


def _result_line(result: dict, content: str, is_error: bool) -> str | None:
    if result.get("error") or is_error:
        return red(f"    ✗ {clip(str(result.get('error', content)), 300)}")
    for matches, render in _RESULT_LINES:
        if matches(result):
            return render(result)
    return None


def _run_line(result: dict) -> str:
    parts = [result.get("status", "?")]
    if result.get("providerHttpStatus") not in (None, 200):
        parts.append(f"provider {result['providerHttpStatus']}")
    parts.append(_usd(result.get("costUsd")))
    if result.get("fullOutputSavedTo"):
        parts.append(f"saved {result['fullOutputSavedTo']}")
    good = result.get("status") == "COMPLETED" and (result.get("providerHttpStatus") or 200) < 400
    return "    " + (green if good else yellow)("← " + " · ".join(parts))


_RESULT_LINES = [
    (lambda r: "results" in r and "query" in r, lambda r: dim(f"    ← {r.get('count', 0)} endpoints")),
    (lambda r: "howToCall" in r, lambda r: dim(f"    ← {r.get('price', '')}")),
    (lambda r: "runId" in r, _run_line),
    (lambda r: "balance" in r, lambda r: dim(f"    ← balance {_usd(money(r.get('balance')))}")),
]


def _describe_call(name: str, args: dict) -> str:
    if name == "monid_discover":
        return f"discover {cyan(repr(args.get('query', '')))}"
    if name in ("monid_inspect", "monid_run"):
        return f"{name.split('_', 1)[1]} {cyan(str(args.get('provider')) + ' ' + str(args.get('endpoint')))}"
    if name == "monid_get_run":
        return f"check run {args.get('run_id')}"
    if name == "monid_balance":
        return "balance"
    return dim(f"{name} {clip(json.dumps(args, ensure_ascii=False), 120)}")


# -- shared helpers ---------------------------------------------------------------------


def _ledger(settings: Settings) -> Ledger:
    return Ledger(settings.output_dir / "ledger.jsonl")


def _new_session() -> str:
    return "bot-" + uuid.uuid4().hex[:12]


def _monid(settings: Settings, key: str | None = None) -> MonidClient:
    return MonidClient(key or settings.monid_api_key or "", settings.monid_api_base)


def _print_balance(data: dict) -> None:
    print(f"  Monid balance {_usd(money(data.get('balance')))}  ·  held for running jobs {_usd(money(data.get('held')))}")


def _print_spent(settings: Settings, session: str | None) -> None:
    entries = [e for e in _ledger(settings).entries() if session is None or e.get("session") == session]
    for e in entries[-50:]:
        print(f"  {e.get('ts', ''):<19}  {e.get('status', ''):<10} {_usd(e.get('costUsd')):>8}  "
              f"{e.get('provider')} {e.get('endpoint')}")
    total = sum(entry_cost(e) for e in entries)
    scope = "this session" if session else f"all time ({len(entries)} runs)"
    print(f"  total {scope}: {_usd(total)}")


def _installed_apps() -> list[str]:
    return [app for app in APP_BINARIES if app_installed(app)]


# -- chat -------------------------------------------------------------------------------

HELP = """Commands:
  /model [spec]   show or switch: claude, claude:opus, claude:sonnet, gemini, gemini:<model>
  /new            start a new conversation (same spending budget)
  /balance        Monid wallet balance
  /spent          paid runs in this session
  /help           this help
  /exit           quit (Ctrl-D also works; Ctrl-C stops the current question)"""


def cmd_chat(settings: Settings, args) -> int:
    session = _new_session()
    backend: Backend | None = make_backend(settings, session)
    printer = Printer(quiet=False, verbose=args.verbose)
    _enable_line_editing()
    print(bold("Monid Bot") + dim(f"  ·  {backend.label}  ·  run cap {_usd(settings.max_cost_per_run)}"
                                 f"  ·  session budget {_usd(settings.session_budget)}"))
    print(dim("Ask for any data: prices, reviews, social posts, company info, search... /help for commands.\n"))
    while backend is not None:
        line = _prompt()
        if line is None:
            break
        if line.startswith("/"):
            backend = _slash(line, backend, settings, session)
        elif line:
            _chat_turn(backend, line, settings, session, printer, args.verbose)
    return 0


def _enable_line_editing() -> None:
    try:
        import readline  # noqa: F401  (line editing and history for input())
    except ImportError:
        pass


def _prompt() -> str | None:
    """The next line typed, "" after Ctrl-C, None at end of input."""
    try:
        return input(bold("you › ")).strip()
    except EOFError:
        print()
        return None
    except KeyboardInterrupt:
        print()
        return ""


def _chat_turn(backend: Backend, line: str, settings: Settings, session: str, printer: Printer,
               verbose: bool) -> None:
    ledger = _ledger(settings)
    spent_before = ledger.spent(session)
    try:
        turn = backend.ask(line, printer)
    except KeyboardInterrupt:
        print(yellow("\n  ! Stopped."))
        return
    except BackendError as e:
        print(red(f"  ✗ {e}"))
        return
    print("\n" + bold("bot › ") + turn.text.strip() + "\n")
    spent = ledger.spent(session)
    if spent != spent_before or verbose:
        print(dim(f"  Monid spent this session: {_usd(spent)} of {_usd(settings.session_budget)}\n"))


def _slash(line: str, backend: Backend, settings: Settings, session: str) -> Backend | None:
    """Run a /command. Returns the backend to continue with, or None to leave the chat."""
    cmd, _, rest = line.partition(" ")
    cmd = cmd.lower()
    if cmd in ("/exit", "/quit", "/q"):
        return None
    handler = _SLASH_COMMANDS.get(cmd)
    if handler is None:
        print(f"  Unknown command {cmd}. /help lists commands.")
        return backend
    return handler(rest.strip(), backend, settings, session)


def _slash_help(_rest: str, backend: Backend, _settings: Settings, _session: str) -> Backend:
    print(HELP)
    return backend


def _slash_new(_rest: str, backend: Backend, _settings: Settings, _session: str) -> Backend:
    backend.reset()
    print(dim("  New conversation."))
    return backend


def _slash_balance(_rest: str, backend: Backend, settings: Settings, _session: str) -> Backend:
    try:
        _print_balance(_monid(settings).balance())
    except MonidError as e:
        print(red(f"  ✗ {e}"))
    return backend


def _slash_spent(_rest: str, backend: Backend, settings: Settings, session: str) -> Backend:
    _print_spent(settings, session)
    return backend


def _slash_model(spec: str, backend: Backend, settings: Settings, session: str) -> Backend:
    if not spec:
        print(f"  {backend.label}")
        return backend
    try:
        new = make_backend(settings, session, spec)
    except ValueError as e:
        print(red(f"  ✗ {e}"))
        return backend
    if new.name == backend.name:
        new.conversation = backend.conversation
    else:
        print(dim("  Switched apps: the new one starts a fresh conversation."))
    print(dim(f"  Now using {new.label}"))
    return new


_SLASH_COMMANDS = {"/help": _slash_help, "/new": _slash_new, "/reset": _slash_new, "/balance": _slash_balance,
                   "/spent": _slash_spent, "/model": _slash_model}


# -- one-shot commands ------------------------------------------------------------------


def cmd_ask(settings: Settings, args) -> int:
    question = " ".join(args.question).strip()
    if question in ("", "-"):
        question = sys.stdin.read().strip()
    if not question:
        print("Nothing to ask.", file=sys.stderr)
        return 2
    session = _new_session()
    turn = make_backend(settings, session).ask(question, Printer(quiet=args.quiet, verbose=args.verbose))
    print(turn.text.strip())
    spent = _ledger(settings).spent(session)
    if not args.quiet and spent:
        print(dim(f"\n  Monid spent: {_usd(spent)}"), file=sys.stderr)
    return 0 if turn.ok else 1


def cmd_balance(settings: Settings, _args) -> int:
    _print_balance(_monid(settings).balance())
    return 0


def cmd_spent(settings: Settings, _args) -> int:
    _print_spent(settings, None)
    return 0


def cmd_install(_settings: Settings, args) -> int:
    for target in args.targets or ["gemini"]:
        if not app_installed(target):
            print(red(f"  ✗ {app_binary(target)} not found; skipping {target}."))
            continue
        for step in install_commands(target):
            print(dim("  $ " + " ".join(step)))
            if subprocess.run(step).returncode != 0:
                print(red(f"  ✗ Registering Monid in {target} failed."))
                return 1
        if target == "gemini":
            print(dim(f"  allowed {MONID_GRANT} in {allow_monid_in_gemini()}"))
    return 0


def cmd_mcp(_settings: Settings, _args) -> int:
    """Serve Monid over stdio, for clients that start `monid-bot mcp` (this project's .mcp.json)."""
    mcp_server.main()
    return 0


# -- doctor -----------------------------------------------------------------------------


def cmd_doctor(settings: Settings, args) -> int:
    ok = _doctor_monid(settings)
    claude, gemini = _doctor_claude(settings), _doctor_gemini(settings)
    if args.live:
        ok = _doctor_live([b for b in (claude, gemini) if b.available()]) and ok
    else:
        print(dim("\nAdd --live to also ask each app one short question through Monid."))
    return 0 if ok else 1


def _doctor_monid(settings: Settings) -> bool:
    print(bold("Monid"))
    if not settings.monid_api_key:
        print(red("  ✗ MONID_API_KEY is not set. Run `monid-bot setup`."))
        return False
    try:
        client = _monid(settings)
        client.whoami()
        print(green("  ✓ API key accepted"))
        _print_balance(client.balance())
        return True
    except MonidError as e:
        print(red(f"  ✗ {e}"))
        return False


def _doctor_claude(settings: Settings) -> Backend:
    print(bold("Claude (Claude Code)"))
    claude = ClaudeBackend(settings, "doctor")
    if claude.available():
        version = subprocess.run([claude.binary, "--version"], capture_output=True, text=True).stdout.strip()
        print(green(f"  ✓ {version or claude.binary}"))
    else:
        print(yellow(f"  - not installed. {claude.install_hint}"))
    return claude


def _doctor_gemini(settings: Settings) -> Backend:
    print(bold("Gemini (Antigravity CLI)"))
    gemini = GeminiBackend(settings, "doctor")
    if not gemini.available():
        print(yellow(f"  - not installed. {gemini.install_hint}"))
        return gemini
    registered, allowed = bool(gemini_has_monid()), gemini_allows_monid()
    status = "; Monid registered and pre-approved" if registered and allowed else "; Monid registered" if registered else ""
    print(green("  ✓ agy installed") + status)
    if not (registered and allowed):
        problem = "isn't pre-approved" if registered else "isn't registered"
        print(yellow(f"  ! Monid {problem} in Antigravity: run `monid-bot install gemini`"))
    return gemini


def _doctor_live(backends: list[Backend]) -> bool:
    ok = True
    for backend in backends:
        print(bold(f"Live check: {backend.name}") + dim("  (one short question, uses a little subscription quota)"))
        try:
            turn = backend.ask("Call monid_balance and reply with just the balance in USD.")
            print((green("  ✓ ") if turn.ok else yellow("  ! ")) + clip(turn.text.strip(), 200))
        except BackendError as e:
            print(red(f"  ✗ {e}"))
            ok = False
    return ok


# -- setup ------------------------------------------------------------------------------


def cmd_setup(settings: Settings, args) -> int:
    env_path = args.env_file or DEFAULT_ENV_FILE
    print(bold("Monid Bot setup") + dim(f"  (writes {env_path})\n"))
    have = _installed_apps()
    updates = {**_setup_key(settings), "LLM": _setup_app(settings, have), **_setup_limits(settings)}
    write_dotenv(env_path, updates)
    print(green(f"\n  ✓ Saved {env_path} (owner-only permissions)."))
    if "gemini" in have and not gemini_has_monid():
        print(bold("\n4. Register Monid in Antigravity") + dim("  (needed for gemini; also gives your own agy sessions Monid)"))
        if _yes("  Run `agy mcp add monid ...` now?", default=True):
            cmd_install(settings, argparse.Namespace(targets=["gemini"]))
    print(bold("\nDone.") + " Try " + cyan("monid-bot doctor --live") + " then " + cyan("monid-bot"))
    return 0


def _setup_key(settings: Settings) -> dict:
    print(bold("1. Monid API key"))
    if settings.monid_api_key and _check_monid(settings.monid_api_key, settings):
        return {}
    while True:
        print("  Create a key at https://app.monid.ai/access/api-keys")
        entered = getpass.getpass("  Paste your Monid API key (hidden): ").strip()
        if not entered:
            print(yellow("  Skipped. Set MONID_API_KEY later."))
            return {}
        if _check_monid(entered, settings):
            return {"MONID_API_KEY": entered}


def _setup_app(settings: Settings, have: list[str]) -> str:
    print(bold("\n2. Which app answers by default"))
    print(f"  Installed: {', '.join(have) or 'none'}  (claude = Claude Code, gemini = Antigravity CLI)")
    default = settings.llm if parse_llm(settings.llm)[0] in have else (have or ["claude"])[0]
    choice = input(f"  claude or gemini, optionally :model [{default}]: ").strip() or default
    parse_llm(choice)  # unknown apps raise ValueError here, before anything is written
    return choice


def _setup_limits(settings: Settings) -> dict:
    print(bold("\n3. Spending limits") + dim("  (USD; Monid charges per run)"))
    per_run = input(f"  Max cost per run [{settings.max_cost_per_run}]: ").strip() or str(settings.max_cost_per_run)
    budget = input(f"  Budget per session [{settings.session_budget}]: ").strip() or str(settings.session_budget)
    return {"MONID_MAX_COST_PER_RUN": str(float(per_run)), "MONID_SESSION_BUDGET": str(float(budget))}


def _check_monid(key: str, settings: Settings) -> bool:
    try:
        client = _monid(settings, key)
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
    sub.add_parser("mcp", parents=[common], help="serve Monid as an MCP server on stdio (used by .mcp.json)")
    return parser


_COMMANDS = {"chat": cmd_chat, "ask": cmd_ask, "setup": cmd_setup, "install": cmd_install,
             "doctor": cmd_doctor, "balance": cmd_balance, "spent": cmd_spent, "mcp": cmd_mcp}
_NEEDS_KEY = {"chat", "ask", "balance", "mcp"}
_ARG_DEFAULTS = {"env_file": None, "verbose": False, "quiet": False}
# Flags that also reach the MCP server the apps start, through the environment.
_FLAG_SETTINGS = {"max_cost": ("max_cost_per_run", "MONID_MAX_COST_PER_RUN"),
                  "budget": ("session_budget", "MONID_SESSION_BUDGET")}


def _apply_flags(settings: Settings, args) -> None:
    if hasattr(args, "llm"):
        settings.llm = args.llm
    for flag, (field, env_var) in _FLAG_SETTINGS.items():
        if hasattr(args, flag):
            setattr(settings, field, getattr(args, flag))
            os.environ[env_var] = str(getattr(args, flag))
    if args.env_file:
        os.environ["MONID_ENV_FILE"] = os.path.abspath(args.env_file)


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    for name, default in _ARG_DEFAULTS.items():
        if not hasattr(args, name):
            setattr(args, name, default)
    load_config(args.env_file)
    settings = Settings.from_env()
    _apply_flags(settings, args)
    command = args.command or "chat"
    if command in _NEEDS_KEY and not settings.monid_api_key:
        print(red("MONID_API_KEY is not set.") + " Run " + cyan("monid-bot setup"), file=sys.stderr)
        return 2
    try:
        return _COMMANDS[command](settings, args)
    except KeyboardInterrupt:
        print(file=sys.stderr)
        return 130
    except (ValueError, BackendError, MonidError) as e:
        print(red(f"✗ {e}"), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
