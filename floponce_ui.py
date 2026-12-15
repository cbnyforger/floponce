"""Optional Rich renderer for `floponce watch` and `floponce run --live` (pip install rich).

floponce.py never needs this file: without it, or without Rich, it draws the same view with its own stdlib renderer.
Both draw floponce.view(), so the words and labels are the same; colour here only repeats what the words say.
"""
import sys

from rich import box
from rich.console import Console, Group
from rich.live import Live
from rich.padding import Padding
from rich.progress_bar import ProgressBar
from rich.table import Table
from rich.text import Text

STATE = {"running": "bold cyan", "HELD": "bold red", "settled": "green", "failed": "yellow", "next": "cyan", "waiting": "cyan",
         "refused": "yellow", "skipped": "dim", "queued": "dim", "not run": "dim"}
LIVE = {"LIVE": "bold green", "LIVE?": "bold yellow", "STALE": "bold red", "DONE": "bold"}
NOW = {"live": "bold cyan", "stale": "bold red", "done": "bold"}

def T(s, style=""): return Text(str(s), style=style, no_wrap=True, overflow="ellipsis")   # one line; never markup (ids are data)

def bar_row(bar, label, width):
    g = Table.grid(padding=(0, 2)); g.add_row(ProgressBar(total=max(bar[1], 1), completed=min(bar[0], bar[1]), width=width), T(label)); return g

def render(v):
    head = Text.assemble(("floponce", "bold"), "  ", (" READ-ONLY ", "bold reverse green"), "  spends nothing   ", f"db {v['db']}   ",
                         (v["live_label"], LIVE.get(v["live"], "dim")), f"   {v['model']}", ("   DRY RUN" if v["dry"] else "", "bold yellow"),
                         f"   {v['clock']}", no_wrap=True, overflow="ellipsis")
    parts = [head, T(v["money_line"]), T(v["cap_line"]), T(v["fee_line"])]
    if v["progress"]: parts.append(bar_row(v["progress"], v["progress"][2], 44))
    n = v["now"]; parts.append(T(""))
    parts.append(T(n["head"], NOW.get(n["style"], "")))
    if n["bar"]:
        parts.append(Padding(bar_row(n["bar"], f"{n['bar'][2]} (the CLI's time limit)", 24), (0, 0, 0, 5)))
    if n["sub"]: parts.append(T("     " + n["sub"], "dim"))
    if v["loud"]: parts.append(T(v["loud"], "bold red"))
    parts.append(T(""))
    t = Table(box=box.SIMPLE_HEAD, show_edge=False, pad_edge=False, header_style="bold")
    lw = min(18, max([4] + [len(r["line"]) for r in v["rows"]]))
    for col, j, w in (                                     # only the note column gives way when the terminal is narrow
                      ("line", "left", lw), ("state", "left", 8), ("try", "right", 5), ("miner", "left", 8), ("max FLOP", "right", 8),
                      ("took", "right", 5), ("tokens", "right", 6), ("note", "left", None)):
        t.add_column(col, justify=j, no_wrap=w is not None, overflow="ellipsis", min_width=w, max_width=w if col == "line" else None)
    for r in v["rows"]:
        t.add_row(T(r["line"]), T(r["state"], STATE.get(r["state"], "")), T(r["try_"]), T(r["miner"]), T(r["max"]), T(r["took"]),
                  T(r["tokens"]), T(r["note"]), style="bold" if r["state"] == "HELD" else None)
    parts.append(t)
    if v["more"]: parts.append(T(f" ... {v['more']} more lines", "dim"))
    parts += [T("recent miners, one session at a time (not parallel lanes)", "bold"), T(" " + ("   ".join(v["miners"]) or "-")), T(""),
              T("log (from the ledger)", "bold")]
    for c, l, x in v["log"]: parts.append(Text.assemble(f" {c}  ", (l, "bold"), f"  {x}", no_wrap=True, overflow="ellipsis"))
    if v["footer"]: parts += [T(""), T(v["footer"], "dim")]
    return Group(*parts)

def live(get_view, mode):
    """Live display under the prompt. For `run --live` it takes over stdout and stderr, so the log lines print above it."""
    console = Console(file=sys.stdout)                     # the terminal itself, whatever later wraps sys.stdout
    def get():
        try: return render(get_view(console.size.width, console.size.height))
        except Exception as e: return Text(f"floponce view: {type(e).__name__}", style="bold red")   # never stops a run
    return Live(get_renderable=get, console=console,
                refresh_per_second=1, transient=False, redirect_stdout=mode == "live", redirect_stderr=mode == "live")
