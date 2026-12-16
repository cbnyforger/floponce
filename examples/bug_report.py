#!/usr/bin/env python3
"""Print a ledger's sessions as a Markdown table for a bug report: time, miner, outcome, channel and error text.

    python3 examples/bug_report.py probe.db            # only the sessions that did not settle
    python3 examples/bug_report.py probe.db --all      # the settled ones too

It opens the ledger read-only and spends nothing. It leaves out the prompt and reply fields and removes file paths from the
error text. Read the table before you post it: an error can still quote a prompt. Miner addresses and channel ids are public
on chain.
"""
import argparse, os, sqlite3, sys, time
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from floponce import scrub

OUTCOME = {"noffer": "refused before a channel", "unknown": "held: outcome unknown", "opening": "held: run interrupted"}

def main():
    ap = argparse.ArgumentParser(description="Print a floponce ledger as a Markdown table for a bug report.")
    ap.add_argument("ledger"); ap.add_argument("--all", action="store_true", help="include settled sessions"); a = ap.parse_args()
    if not os.path.isfile(a.ledger): sys.exit(f"no ledger at {a.ledger}")
    try:
        c = sqlite3.connect(Path(a.ledger).resolve().as_uri() + "?mode=ro", uri=True)
        rows = c.execute("SELECT ts, line, miner, model, escrow, state, channel, detail FROM attempts ORDER BY id").fetchall()
    except sqlite3.Error as e: sys.exit(f"{a.ledger} isn't a floponce ledger ({e})")
    show = [r for r in rows if a.all or r[5] != "settled"]
    print(f"{len(rows)} attempts, {sum(r[5] == 'settled' for r in rows)} settled, {len(show)} shown. Times are UTC.\n")
    if not show: return
    print("| Time | Line | Miner | Model | Max FLOP | Outcome | Channel | Error |\n|---|---|---|---|---|---|---|---|")
    for ts, line, miner, model, escrow, state, channel, detail in show:
        error = "" if state == "settled" else " ".join(scrub(detail).split())[:200].replace("|", "/")
        print(f"| {time.strftime('%Y-%m-%d %H:%M:%S', time.gmtime(ts))} | {line} | {miner} | {model} | {escrow:g} | "
              f"{OUTCOME.get(state, state)} | {channel or '-'} | {error or '-'} |")

if __name__ == "__main__":
    main()
