"""Optional Rich renderer for `floponce watch` and `floponce run --live` (pip install rich).

floponce.py never needs this file: without it, or without Rich, it draws the same screen with its own stdlib renderer.
Both draw floponce.screen(), so the words and the layout are the same; colour here only repeats what the words say.
"""
import sys

from rich.console import Console, Group
from rich.live import Live
from rich.text import Text

# The designer's palette. Plain text keeps the terminal's own colour, so a light terminal stays readable.
STYLE = {"": "", "b": "bold", "grey": "#8593a3", "rule": "#2a3542", "cyan": "#00b4d8", "CYAN": "bold #00b4d8", "amber": "#f2b544",
         "AMBER": "bold #f2b544", "badge": "bold #0a0e13 on #6cc04a", "chip": "bold #0a0e13 on #8593a3", "warn": "bold #0a0e13 on #f2b544",
         "session": "bold #0a0e13 on #00b4d8", "edge": "#065062", "tile": "#56687b", "red": "#f07178", "RED": "bold #f07178"}

def render(lines):
    """screen() lines -> Rich; never markup (ids and notes are data)."""
    return Group(*(Text.assemble(*((t, STYLE[s]) for t, s in ps), no_wrap=True, overflow="crop") for ps in lines))

def live(get_lines, mode):
    """Live display under the prompt. For `run --live` it takes over stdout and stderr, so the log lines print above it."""
    console = Console(file=sys.stdout)                     # the terminal itself, whatever later wraps sys.stdout
    def get():
        try: return render(get_lines(console.size.width, console.size.height))
        except Exception as e: return Text(f"floponce view: {type(e).__name__}", style="bold red")   # never stops a run
    return Live(get_renderable=get, console=console,
                refresh_per_second=1, transient=False, redirect_stdout=mode == "live", redirect_stderr=mode == "live")
