"""Optional Rich renderer for `floponce watch` and `floponce run --live` (pip install rich).

floponce.py never needs this file: without it, or without Rich, it draws the same screen with its own stdlib renderer.
Both draw floponce.screen(), so the words and the layout are the same; colour here only repeats what the words say.
"""
import sys

from rich.console import Console, Group
from rich.live import Live
from rich.style import Style
from rich.text import Text

# The designer's palette, on its own dark background, so it looks the same in a light and a dark terminal. A terminal with 256
# colours gets the closest ones by eye (Rich's own rounding turns the text light blue). One with 16
# keeps its own colours and background, and no bold on a colour: many terminals brighten that until it can't be read.
NAMES = ("bg", "text", "white", "grey", "dot", "cyan", "amber", "green", "tile", "red")
PALETTE = {"truecolor": dict(zip(NAMES, ("#0a0e13", "#e9ecf1", "#f5f5f7", "#8593a3", "#2a3542", "#00b4d8", "#f2b544", "#6cc04a", "#56687b", "#f07178"))),
           "256": dict(zip(NAMES, (f"color({n})" for n in (233, 255, 231, 246, 237, 38, 221, 113, 241, 210)))),
           "standard": dict(zip(NAMES, ("black", "default", "default", "bright_black", "bright_black", "cyan", "yellow", "green", "bright_black", "red")))}
# The tint behind the line in session (@run) and the one that waits (@wait): the cyan and the orange at 16%. 256 colours have no such dark
# tint, only a dark grey, and 16 colours have neither: there the connector shows what belongs together.
TINT = {"truecolor": {"run": "#082933", "wait": "#2f291b"}, "256": {"run": "color(236)", "wait": "color(236)"}, "standard": {"run": "", "wait": ""}}
def styles(system):
    """Style names of screen() -> Rich styles for one colour system, and the style of the whole area."""
    system = system if system in PALETTE else "standard"; c = PALETTE[system]; on = "default" if c["bg"] == "black" else c["bg"]
    bold = "" if c["bg"] == "black" else "bold "
    s = {"": c["text"], "b": f"bold {c['text']}", "CYAN": bold + c["cyan"], "AMBER": bold + c["amber"], "RED": bold + c["red"], "link": f"{bold}underline {c['cyan']}"}
    s.update({k: c[k] for k in ("white", "grey", "dot", "cyan", "amber", "tile", "red")})
    s.update({k: f"{bold}{c['bg']} on {c[k2]}" if bold or k != "chip" else "reverse" for k, k2 in (("badge", "green"), ("chip", "grey"), ("warn", "amber"))})
    s.update({f"{k}@{name}": f"{st} on {tint}" if tint else st for name, tint in TINT[system].items() for k, st in list(s.items()) if "reverse" not in st and " on " not in st})
    return s, f"{c['text']} on {on}"
STYLE = {system: styles(system) for system in PALETTE}

def linked(t, style):
    """The style of a piece, with the address that a floponce.Link opens."""
    url = getattr(t, "url", None); return Style.parse(style) + Style(link=url) if url else style

def render(lines, system="truecolor", margin=0):
    """screen() lines -> Rich; never markup (ids and notes are data). Every row is filled to the same width."""
    style, area = STYLE.get(system) or STYLE["standard"]; side = " " * margin
    width = max([0] + [sum(len(t) for t, _ in ps) for ps in lines])
    return Group(*(Text.assemble(side, *((t, linked(t, style[s])) for t, s in ps), " " * (width - sum(len(t) for t, _ in ps)) + side,
                                 style=area, no_wrap=True, overflow="crop") for ps in lines))

def frame(get_lines, console):
    """The view at the terminal's size. On its own background it gets a margin, if there is room for one."""
    w, h = console.size; system = console.color_system; painted = system in ("truecolor", "256") and not console.no_color
    margin = 2 if painted and w >= 100 else 0
    lines = get_lines(w - 2 * margin, h)
    if margin and len(lines) + 2 < h: lines = [[]] + lines + [[]]
    return render(lines, system, margin)

def live(get_lines, mode):
    """Live display under the prompt. For `run --live` it takes over stdout and stderr, so the lines the view doesn't show print above it."""
    console = Console(file=sys.stdout)                     # the terminal itself, whatever later wraps sys.stdout
    def get():
        try: return frame(get_lines, console)
        except Exception as e: return Text(f"floponce view: {type(e).__name__}", style="bold red")   # never stops a run
    return Live("", get_renderable=get, console=console,   # with a first renderable Live draws at once, not after a second
                refresh_per_second=1, transient=False, redirect_stdout=mode == "live", redirect_stderr=mode == "live")
