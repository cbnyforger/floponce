#!/usr/bin/env python3
"""Start here: pick a job file, see a dry run, say yes, and watch it run.

    python3 start.py               # a menu: your own jobs.jsonl, or one of the examples
    python3 start.py batch         # an example by its name, or the path of a job file: no menu
    python3 start.py --dry-run     # stop after the dry run
    python3 start.py --max-flop 3  # let a session cost up to 3 FLOP, not 1

It needs your wallet as my-testnet-wallet.json in this folder. Each start opens at most as many sessions as the file has
unpaid lines, with up to 1 FLOP of escrow each (or your --max-flop), and only after you say yes. All it does is call floponce.py next to it; for
other limits, run that yourself (docs/REFERENCE.md).
"""
import argparse, getpass, glob, os, pathlib, shlex, shutil, signal, sqlite3, subprocess, sys
from types import SimpleNamespace

if sys.version_info < (3, 10): sys.exit(f"floponce needs Python 3.10 or newer. This is {sys.version.split()[0]}.")
try: import floponce                                       # its own rules for job files and paid lines, so both always agree
except ModuleNotFoundError as e:
    if e.name != "fcntl": raise
    sys.exit("floponce runs on macOS and Linux. On Windows, run it inside WSL (Windows Subsystem for Linux).")

HERE = os.path.dirname(os.path.realpath(__file__)); EXAMPLES = os.path.join(HERE, "examples")
WALLET = os.path.join(HERE, "my-testnet-wallet.json"); OWN = os.path.join(HERE, "jobs.jsonl")
MY_MINERS = os.path.join(EXAMPLES, "my-miners.txt"); REGISTRY = os.path.join(HERE, "work.db")
MAX_FLOP = 1                                               # escrow per session, unless --max-flop says otherwise
DEFAULTS = SimpleNamespace(model="qwen/qwen3-14b", max_tokens=1200, max_gn=240000, ratio=4.0)      # floponce run's own, for guard()
CLI = f"npx @flop-labs/cli@{floponce.CLI_VERSION}"
NO_WALLET = f"""There is no my-testnet-wallet.json in {HERE}

Create a testnet wallet there and ask the faucet for FLOP:

  read -rs FLOP_PW && export FLOP_PW     # type a password of your choice, then Enter
  {CLI} keys generate --type sr25519 --out my-testnet-wallet.json --password-env FLOP_PW
  {CLI} --network testnet --keystore my-testnet-wallet.json --password-env FLOP_PW faucet request

Or save the exported keystore of a testnet wallet you already have under that name. Then start again."""

class Unreadable(Exception): pass

def rel(path):
    """The path as typed from here if it is below the current folder, else the full path."""
    cwd = os.getcwd() + os.sep; short = path[len(cwd):] if path.startswith(cwd) else path
    return path if short.startswith("-") else short

def read(path, table):
    """A read-only connection, or None if there is nothing in it yet. Never creates or changes the file."""
    if not os.path.exists(path): return None
    try:
        c = sqlite3.connect(pathlib.Path(path).resolve().as_uri() + "?mode=ro", uri=True)
        if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone(): return c
        c.close()
    except sqlite3.Error as e: raise Unreadable(f"can't read {rel(path)} ({e})") from None

def look(path):
    """What one start would do with this job file: its lines by state, its ledger and the limits."""
    path = os.path.abspath(path); stem = os.path.splitext(os.path.basename(path))[0]
    example = os.path.dirname(os.path.realpath(path)) == EXAMPLES
    x = SimpleNamespace(path=path, example=example, name=stem if example else os.path.basename(path), run=[], paid=[], held=[], skipped=[],
                        db=os.path.join(HERE, stem + ".db" if example else "floponce.db"), out=f"results-{stem}.md" if example else "results.md")
    try:
        jobs = floponce.load_jobs(rel(path)); too_long = {j["id"]: floponce.guard(DEFAULTS, j) for j in jobs}
        x.keyed = any({j.get("key") for j in jobs})
    except SystemExit as e: raise Unreadable(str(e)) from None
    except OSError as e: raise Unreadable(f"can't read {rel(path)} ({e.strerror})") from None
    except (ValueError, TypeError, AttributeError) as e: raise Unreadable(f"{rel(path)}: every line must be a JSON object with an 'id' and a 'prompt' ({e})") from None
    x.title = " ".join(str(jobs[0].get("title") or jobs[0]["prompt"]).split()) if jobs else ""; x.more = len(jobs) - 1
    x.title = "".join(ch for ch in x.title if ch.isprintable()); tries = [0]; opened = cost = 0
    ledger = read(x.db, "attempts"); registry = read(REGISTRY, "work") if x.keyed else None
    try:
        keys = dict(registry.execute("SELECT key, state FROM work")) if registry else {}
        if ledger: opened = ledger.execute("SELECT count(*) FROM attempts WHERE state != 'noffer'").fetchone()[0]
        for j in jobs:
            state, rows = floponce.line_state(ledger, j["id"]) if ledger else ("open", [])
            if state == "open" and j.get("key") in keys: state = "done" if keys[j["key"]] == "settled" else "hold"      # by another tool or ledger
            if state == "open" and too_long[j["id"]]: state = "skip"; x.skipped.append(f"{j['id']}: {too_long[j['id']]}")
            else: {"done": x.paid, "hold": x.held, "open": x.run}[state].append(str(j["id"]))
            if state == "open": tries.append(sum(r[0] not in floponce.NO_TRY for r in rows)); cost += floponce.most(MAX_FLOP, j)
    except sqlite3.Error as e: raise Unreadable(f"can't read the ledger of {x.name} ({e})") from None
    finally: [c.close() for c in (ledger, registry) if c]
    # floponce counts sessions and tries over the ledger's whole life, so this start's share goes on top of what is there.
    x.cap = opened + len(x.run); x.tries = max(tries) + 1; x.cost = round(cost, 6)
    return x

def floponce_args(x):
    return ["--db", rel(x.db), "run", rel(x.path), "--keystore", rel(WALLET), "--password-env", "FLOP_PW", "--max-flop", f"{MAX_FLOP:.12g}",
            "--cap", str(x.cap), "--tries", str(x.tries)] + (["--registry", rel(REGISTRY)] if x.keyed else []) + \
           (["--exclude", rel(MY_MINERS)] if os.path.isfile(MY_MINERS) else [])

def shown(*args): return shlex.join(["python3", rel(os.path.join(HERE, "floponce.py")), *args])

def call(x, *extra, password=None):
    """Run floponce.py in this terminal. Ctrl-C is for floponce: it records the stop, so wait for it instead of killing it."""
    before = signal.signal(signal.SIGINT, lambda *_: None)
    try: rc = subprocess.run([sys.executable, os.path.join(HERE, "floponce.py"), *floponce_args(x), *extra],
                             env=dict(os.environ, FLOP_PW=password) if password else None).returncode
    finally: signal.signal(signal.SIGINT, before)
    return rc if rc >= 0 else 128 - rc

def held_help(x):
    key = ["--registry", rel(REGISTRY)] if x.keyed else []
    return (f"Held, so that nothing is paid twice: {', '.join(x.held)}\n  Ask the chain: {shown('--db', rel(x.db), 'check', *key)}   (free)\n"
            f"  Or decide: {shown('--db', rel(x.db), 'resolve', x.held[0], '--settled', *key)}   (it was paid)\n"
            f"         or: {shown('--db', rel(x.db), 'resolve', x.held[0], '--retry', *key)}   (it was not)")

def recheck(x):
    """Held lines: let floponce ask the chain how they ended (free, public data), then look again. Some may be done or free to run now."""
    if not x.held or not os.path.exists(x.db): return x          # held by another tool: not this ledger's to ask about
    print(f"\nAsking the chain about {len(x.held)} held line{'s' * (len(x.held) > 1)}:", flush=True)
    subprocess.run([sys.executable, os.path.join(HERE, "floponce.py"), "--db", rel(x.db), "check", *(["--registry", rel(REGISTRY)] if x.keyed else [])])
    try: return look(x.path)
    except Unreadable: return x

def nothing(x):
    out = [f"{x.name}: nothing to run."]
    if x.held: out.append(held_help(x))
    if x.skipped: out.append("Too long: " + "; ".join(x.skipped))
    if x.paid: out.append(f"Paid: {len(x.paid)}. To ask again, copy the file and give its lines new ids{' and keys' if x.keyed else ''}.")
    return "\n".join(out)

def node_version():
    """The major version of Node.js, or None if it doesn't say."""
    try: return int(subprocess.run(["node", "--version"], capture_output=True, text=True, timeout=10).stdout.strip().lstrip("v").split(".")[0])
    except (OSError, ValueError, subprocess.SubprocessError): return None

def ask(prompt, read_line=input):
    try: return read_line(prompt)
    except (KeyboardInterrupt, EOFError): print("\nStopped. No session was opened."); sys.exit(130)

def menu():
    xs = []
    for p in ([OWN] if os.path.isfile(OWN) else []) + sorted(glob.glob(os.path.join(glob.escape(EXAMPLES), "*.jsonl"))):
        try: xs.append(look(p))
        except Unreadable as e: print(f"Skipped {os.path.basename(p)}: {e}")
    if not xs: sys.exit("There is no job file to run.")
    rows = [(str(i), x.name, ", ".join(f"{len(v)} {k}" for v, k in ((x.run, "to run"), (x.paid, "paid"), (x.held, "held"), (x.skipped, "too long")) if v) or "empty",
             f"up to {x.cost:g} FLOP" if x.run else "nothing to run") for i, x in enumerate(xs, 1)]
    ws = [max(len(r[k]) for r in rows) for k in range(4)]; room = max(12, min(48, shutil.get_terminal_size((100, 40))[0] - sum(ws) - 12))
    print("\nWhat do you want to run?\n")
    for r, x in zip(rows, xs):
        more = f" + {x.more} more" if x.more > 0 else ""; n = room - len(more)
        print("  " + "  ".join(v.ljust(w) for v, w in zip(r, ws)) + "  " + (x.title if len(x.title) <= n else x.title[:n - 3] + "...") + more)
    print("\nChain fees come on top. Next is a dry run, which spends nothing.\n")
    enter = next(("1" for x in xs[:1] if not x.example and x.run), "")             # Enter never picks an example
    while True:
        got = ask(f"Number, or q to quit{' [1]' if enter else ''}: ").strip().lower() or enter
        if got in ("q", "quit"): return None
        x = next((x for i, x in enumerate(xs, 1) if got in (str(i), x.name.lower())), None)
        if x: x = recheck(x)
        if x and x.run: return x
        print(nothing(x) if x else f"Type a number from 1 to {len(xs)}.")

def find(name):
    for p in (name, os.path.join(EXAMPLES, name + ".jsonl"), os.path.join(HERE, name), os.path.join(HERE, name + ".jsonl")):
        if os.path.isfile(p): return p
    names = sorted(os.path.splitext(os.path.basename(p))[0] for p in glob.glob(os.path.join(glob.escape(EXAMPLES), "*.jsonl")))
    sys.exit(f"There is no job file or example called {name}. Examples: {', '.join(names)}.")

def main():
    global MAX_FLOP
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("jobs", nargs="?", help="an example's name or the path of a job file (default: a menu)")
    ap.add_argument("--dry-run", action="store_true", help="stop after the dry run")
    ap.add_argument("--max-flop", type=floponce.AMOUNT, default=MAX_FLOP, metavar="FLOP", help="the most FLOP of escrow for one session (default 1); a line's own max_flop can only be lower")
    a = ap.parse_args(); MAX_FLOP = a.max_flop
    if not os.path.isfile(WALLET): sys.exit(NO_WALLET)
    terminal = sys.stdin.isatty() and sys.stdout.isatty()
    try: x = menu() if terminal and not a.jobs else recheck(look(find(a.jobs or OWN))) if terminal else look(find(a.jobs or OWN))
    except Unreadable as e: sys.exit(f"Not running: {e}")
    if not x: return 0
    if not x.run: print(nothing(x)); return 0
    if not terminal:
        print("start.py asks before it spends, so it needs a terminal. The same run without questions (set FLOP_PW first):", file=sys.stderr)
        print(shown(*floponce_args(x), *(["--dry-run"] if a.dry_run else []))); return 2
    if not a.dry_run:
        if not shutil.which("npx"): sys.exit(floponce.NO_NODE)
        node = node_version()
        if node and node < 22: print(f"Node.js {node} is installed, but the FLOP CLI needs 22 or newer: https://nodejs.org")
    print(f"\nDry run of {x.name}: reads live offers, spends nothing.")
    if not os.path.isfile(MY_MINERS): print(f"Do you run miners? Then first list them in {rel(MY_MINERS)}, so you never pay yourself (see examples/README.md).")
    print(flush=True)
    rc = call(x, "--dry-run")
    if rc or a.dry_run: return rc
    if ask(f"\nRun it now? Up to {x.cost:g} FLOP of escrow, plus chain fees [y/N] ").strip().lower() not in ("y", "yes"):
        print("Not run. No session was opened."); return 0
    password = os.environ.get("FLOP_PW") or ask("Wallet password: ", getpass.getpass)
    if not password: sys.exit("No password, so nothing was run.")
    rc = call(x, "--live", password=password)
    try: x = look(x.path)
    except Unreadable: return rc
    if x.paid: print(f"\nRead the replies: {shown('--db', rel(x.db), 'render', '--jobs', rel(x.path), '--out', x.out)}")
    if x.held: print("\n" + held_help(x))
    return rc

if __name__ == "__main__":
    try: sys.exit(main())
    except KeyboardInterrupt: print(); sys.exit(130)
