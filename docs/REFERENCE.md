# floponce reference

The details behind the [README](../README.md). `python3 floponce.py run --help` lists every option.

- [`start.py` and the plain commands](#startpy-and-the-plain-commands)
- [What a run does](#what-a-run-does)
- [How fast the miners settle: `miners` and `--pick fast`](#how-fast-the-miners-settle-miners-and---pick-fast)
- [Job file fields](#job-file-fields)
- [Work keys: one list of paid work for several tools](#work-keys-one-list-of-paid-work-for-several-tools)
- [Sharing a wallet, and the public indexers](#sharing-a-wallet-and-the-public-indexers)
- [The live view](#the-live-view), and its [colours, fonts and icons](#colours-fonts-and-icons)
- [A `floponce` command](#a-floponce-command)

## `start.py` and the plain commands

```
python3 start.py               # a menu: your own jobs.jsonl, or one of the examples
python3 start.py batch         # an example by its name, or the path of a job file: no menu
python3 start.py --dry-run     # stop after the dry run
python3 start.py --max-flop 3  # up to 3 FLOP per session, not 1
```

`start.py` calls `floponce.py`, with limits for that one start:

| | `start.py`, each start | `floponce.py run`, by default |
|---|---|---|
| Sessions it can open | the lines still to run; settled and held lines are skipped | 20 in the ledger, ever (`--cap`) |
| Escrow per session | up to 1 FLOP (`--max-flop`) | up to 2 FLOP (`--max-flop`) |
| Lines that failed before | may run again | up to 3 tries per line, ever (`--tries`) |

- It uses `my-testnet-wallet.json` in the project folder. The password comes from `FLOP_PW`; if that isn't set, it asks. It
  is never saved or put on a command line.
- Your own files use the ledger `floponce.db`. Each example has its own, such as `batch.db`.
- If a line has a `key`, it uses the registry `work.db` ([work keys](#work-keys-one-list-of-paid-work-for-several-tools)).
- If `examples/my-miners.txt` exists, its miners are never paid.
- It doesn't use a wallet lock. If another program signs with the same wallet, use `floponce.py` with `--wallet-lock`.
- If the wallet can't be opened or can't pay, or `npx` is missing, the run stops at once and exits 1.
- Without a terminal it asks nothing and runs nothing: it prints the `floponce.py` command for the same run and exits 2.

The plain commands, for your own limits or a job without a terminal (the README lists
[every command and option](../README.md#commands-and-options)):

```
python3 floponce.py run jobs.jsonl --keystore my-testnet-wallet.json --password-env FLOP_PW --dry-run
python3 floponce.py run jobs.jsonl --keystore my-testnet-wallet.json --password-env FLOP_PW --live
```

## What a run does

For each line, in order:

1. Skip it if the ledger shows a settled session (done). If it shows an open/unknown one (held), ask the chain how that ended
   ([held lines](#held-lines)), and skip the line unless its escrow came back.
2. Check the line against two guards and skip it if either fails:
   - estimated compute ≤ `--max-gn` (240,000 G_n; prompt + `max_tokens` × the model's G_n per token);
   - prompt ≤ `--ratio` × `max_tokens` (4×). Send prompts that need a real answer, not padding.
3. Read live signed offers from the indexers (`--indexer`, default: hayesfloptribe.com and flopmesh.com). Keep offers
   for `--model`, with a minimum escrow ≤ `--max-flop` (or the line's lower `max_flop`), a duration ≥ `--duration`, and a miner that isn't in your
   `--exclude` files, hasn't been tried for this line, and is under `--per-miner`.
4. Wait while fewer than `--min-pool` offers are eligible, or while the chain fee multiplier (read from `--rpc`) is above
   `--max-fee-multiplier` (50x, the official CLI's own pre-open ceiling, which it doesn't let you raise). Leave out offers that
   the wallet can't pay: its balance, from `--rpc`, must cover the escrow and the chain fee of an open, about 0.012 FLOP × the
   multiplier in December 2026. If none is left, the run stops. If the balance can't be read, all stay in. Otherwise pick one
   at random (or, with `--pick fast`, by [how fast the miners settle](#how-fast-the-miners-settle-miners-and---pick-fast)),
   write the attempt to the ledger, then run the session.
5. Record the outcome:

| Outcome | Meaning | Next |
|---|---|---|
| `settled` | channel settled, reply stored (or paid on the chain, but no reply received) | line done, never paid again |
| `noffer` | nothing opened: offer gone, the CLI refused on fees or couldn't reach the chain, it couldn't start or open the wallet, or the chain refused the open (the miner was full, or its offer was used or expired: that one still costs the open's fee) | try another offer (doesn't count as a try or toward the cap). A CLI that can't start or can't open the wallet stops the run; after `--max-misses` refused opens it stops too, and after 3 that the chain refused (a miner the chain refused is not asked again in that run) |
| `failed` | no channel opened | retry on another miner, up to `--tries`; if the wallet can't pay, the run stops, because an open that fails on the chain still costs its fee |
| `unknown` | a channel exists but the CLI didn't report a settle (or timed out, or the miner gave up), or the CLI broke off and nobody can say whether a channel exists | **held** until the chain shows how it ended, or you `resolve` it |
| `refunded` | a held session whose whole escrow came back, as the chain shows | the next run tries another miner (doesn't count as a try, but counts toward the cap) |

While a session runs, the run asks the block explorer every 30 seconds what became of its channel, and once or twice more
if the session ends without a clear result (not with `--no-explorer`). Two answers change something; no answer never does:

- **The miner gave up.** It released the capacity it had reserved for the session (`CapacityReservationDropped` on the
  chain) and there is no sign of work. The official CLI doesn't notice and would wait until the time limit. If the same is
  true a minute later, the run stops the CLI, holds the line and goes on with the next one.
- **The session was paid**, though the CLI ended without saying so. The line is done: `paid, but no reply received`. A
  line that you `resolve` with `--settled` reads the same.

### Held lines

A run asks the explorer about a held line when it reaches that line, and every 5 minutes about all held ones in its ledger.
`floponce.py check` asks once, without a run. It is free and needs no wallet. A run with `--no-explorer` or `--dry-run` asks
nothing; `check` always asks.

- **`Settled` is final on the chain**: the line is done, as `paid`. It has no reply.
- **`TimedOutRefunded` is final, and the amount is the whole escrow**: the line is `refunded`, and its work key is free again.
  The run that saw it goes on; a line it has already passed waits for the next run.
- **Anything else, or no answer**: the line stays held.
- **The channel may not be its own**: if the CLI named no channel and your wallet opened two with that miner at the time, or the
  line is from an older floponce, only `resolve` can decide.

**The escrow of a held line doesn't come back by itself.** If the session was never paid, the wallet that opened it can
claim the escrow with the chain call `computeChannel.timeout`, but not before the channel is `--duration` **blocks** old:
1,200 blocks at the default, which took 33 to 48 minutes in December 2026, not 20. An earlier claim is refused. The
official CLI (0.12.2) makes this claim only for a session that it is still running at that time, and has no command for
it. That is why a run lets the CLI run for the whole lifetime of the channel, counted at 3 s a block, plus 10 minutes. floponce
can't make the claim itself. Until the claim, the miner could still settle, so wait for it before you `resolve` with
`--retry`.

`--cap` (default 20) limits the opened sessions in a ledger, ever. Use a new `--db` for a new budget.

Replies are checked for the page, not for payment. `render` shows a reply only if it is at least `--min-chars` long, at
least 1/`--ratio` of the prompt, and not a copy of the prompt. There is no judge model.

## How fast the miners settle: `miners` and `--pick fast`

```
python3 floponce.py miners                                    # free: the miners on offer, with their recent history
python3 floponce.py run jobs.jsonl --keystore my-testnet-wallet.json --password-env FLOP_PW --pick fast
```

By default a run picks at random from the eligible offers. With `--pick fast` it picks miners that settled fast more often.
The history comes from the public explorer (testnet.flopscan.io). It is not a promise.

- **The score** is the share of a miner's sessions that were paid within 20 minutes of opening, over the last hour. (Until 18
  December 2026 it was 5 minutes; since the chain upgrade of 16 December few sessions settle that fast.) 20 minutes is only the
  score's cutoff: a channel lives longer, and a session that settles later is paid all the same. With fewer
  than 10 sessions in that hour it covers up to 24 hours, as far as the newest 200 channels reach; with still fewer than 10
  the miner is unknown. One that is still open after 20 minutes counts as not fast.
- **Left out**: sessions younger than 20 minutes, escrows under 1 FLOP, the miner's payments to itself, and all but the newest
  5 sessions of each buyer.
- **The pick** is random, weighted by the score squared plus a little for everyone, so slow and new miners still get a turn.
  A small sample is pulled towards the average of the miners on offer, and an unknown miner counts as that average. The last 5
  sessions with a miner in your own ledger count too. `--exclude`, `--per-miner`, `--tries` and the guards work as before.
- **The questions** name only the miners on offer. They go out four at a time, for 20 s at most, and the answers are used for
  15 minutes. They are kept, as totals only, in `miners.db` next to the ledger; you can delete it at any time.
- **If the explorer doesn't answer**, the run picks at random and `INFO` says why. Scoring never decides whether a line runs,
  only which offer it gets.
- `miners` prints the score, the median time of the paid sessions, the number of sessions, the window and the lowest price for
  each miner. It takes `--model`, `--max-flop`, `--duration`, `--indexer` and `--exclude`, like `run`.

## Job file fields

One JSON object per line, in UTF-8. Empty lines and lines that begin with `#` are skipped. `id` and `prompt` are required. `id` must be unique and stable: it is what makes a line "paid
once". `max_tokens`, `max_flop`, `title`, `url` and `key` are optional; `title` and `url` appear on the rendered page.

**`max_flop`** is the most FLOP of escrow for this line. It can only lower the run's `--max-flop`: a line that asks for more stays at
`--max-flop`, and the run says so when it starts. The escrow is the price: the official CLI pays it in full when a session settles.
floponce sends the minimum of the miner's offer, rounded up to 0.1 FLOP. With a low limit fewer offers fit, so a line can wait for
`--min-pool` offers, and after `--max-waits` waits the run stops.

```json
{"id": "issue-3744", "prompt": "Summarise this thread ...", "max_tokens": 1200, "title": "#3744: ...", "url": "https://..."}
```

[`examples/github_digest.py`](../examples/github_digest.py) builds a job file from a GitHub repo's newest issues:

```
python3 examples/github_digest.py --repo flop-labs/network --n 15 --skip-author your-login > digest.jsonl
```

It needs the [GitHub CLI](https://cli.github.com), `gh`, logged in.

## Work keys: one list of paid work for several tools

Give a line a `key` for the unit of work, e.g. `"key": "gh:flop-labs/network#3742"`, and run with
`--registry work.db`. The key is claimed in that file together with the ledger's open, so a rebuilt job file with new ids,
a second ledger, or another tool that uses the same registry never pays the same work twice. A key is freed only when
nothing was paid (offer gone, open refused, failed with no channel). The registry stores keys and states only, never
prompts or replies. Pick keys that change when the work should be bought again (e.g. add a revision).

## Sharing a wallet, and the public indexers

- Leave `--gap` and `--wait` at their defaults when you use the public indexers. Each attempt reads one page (500 offers)
  from each indexer.
- During a session the run also asks the public block explorer (testnet.flopscan.io) for the miner's newest channels, up to
  five times in the first five minutes, and picks the one your wallet opened. The request names the miner, not your wallet:
  the run compares the answer with the public address in your keystore file. Once the run knows the channel, its questions
  (every 30 s, for a held line, and from `check`) name that channel, and the explorer can see on the chain which wallet opened
  it. The id is for the link in the live view and for a
  line that ends up held. If the CLI fails without naming a channel, the run asks once more (10 s at most): if your wallet did
  open one with that miner since the attempt began, the line is **held**, not tried again, so it can't be paid twice. Without
  an answer in that time, or with `--no-explorer`, which turns the questions off, the CLI's own words decide: if it reported an
  error and no channel, the line counts as failed. If it broke off without a report (a crash, half an answer), the line is
  **held**, unless the explorer already shows sessions that were opened later and still none of yours with that miner. After a
  refused open there is no such question.
- One run per ledger at a time (a lock file next to the `--db` enforces it).
- If another program signs with the same wallet, share a lock folder with it: `--wallet-lock DIR`. The run waits while the
  folder exists (the live view counts the wait), creates it before its first open and removes it when it ends. The other
  program must do the same. When a run stops (the time limit of a session, Ctrl-C, a closed terminal, `kill`), it first
  stops the CLI with everything the CLI started, and only then removes the folder. After a crash or a `kill -9`, remove it
  yourself once nothing uses the wallet: the CLI of a session that was running can outlive the run and still sign.
- If the other program can be asked to finish, add `--wallet-stop-file FILE`. While a `run --live` waits for the wallet, the
  key `k` creates that (empty) file. The other program has to watch for it, start nothing new, finish what it is doing and
  release the folder. It also has to remove the file when it starts again; floponce never does. If the file is already there
  when the wait begins, the view shows that the request was made.

The tool runs `npx @flop-labs/cli@0.12.2`. Set `FLOPONCE_CLI_VERSION` to pin another release.

## The live view

`watch` is a read-only view of a ledger. It spends nothing and makes no network calls: it reads the local ledger
(opened read-only) once a second, so it works for a run in another terminal, in tmux, or under launchd or cron.

```
python3 floponce.py watch                      # floponce.db in this directory; q or Ctrl-C quits
python3 floponce.py watch --db other.db        # another ledger
python3 floponce.py run jobs.jsonl --keystore my-testnet-wallet.json --password-env FLOP_PW --live   # the same view, of this run
python3 floponce.py                            # bare, in a terminal, with an existing floponce.db: the same view
```

- Without a terminal (a pipe, cron, CI), `watch` prints one snapshot and exits; `--once` does that in a terminal too.
  `run --live` without a terminal prints one note on stderr and otherwise runs exactly as without it.
- With `--live`, the run prints only what the view doesn't show in full, above it: an offer list it can't read, a line it
  refuses to run and why, a work key that is already claimed, a session that didn't settle, a reply that wasn't accepted,
  and dry-run picks. Lines that are already paid or held appear only in the view. Without `--live` it prints everything.
- Bare `floponce` opens the view only when stdout is a terminal and the ledger already exists. Otherwise it prints the
  usage and exits 2, as before. It never creates a ledger.
- With Rich installed the view is drawn by `floponce_ui.py`; `--plain` uses the built-in renderer. `NO_COLOR` and
  `TERM=dumb` are respected.
- Rich draws the name at the top two rows high if the terminal has colour and Unicode and a row is free. Otherwise it
  takes one row. At most empty rows make room for it, never a line of the table or a panel.

Every state has the same layout, and the panels keep their place from session to session: the run's figures, the lines of the
job, `STATUS` (what is true now), `RECENT MINERS`, `LOG`, and `INFO` (what the ledger tells, and what the figures mean).

A ledger can hold several runs. The view shows the latest one, also after it has ended: `RECENT MINERS`, `LOG` and the count of
failures have only what happened since that run started. What comes from an earlier run says so. The
ledger keeps every session: `status` prints the totals, and `export` writes them all to a file.

What the labels mean:

- **`PAID RUN`**: this screen belongs to a `run --live` that pays for its sessions. `watch` shows **`READ-ONLY: SPENDS
  NOTHING`** instead, because it only reads the ledger, and a dry run shows **`DRY RUN: SPENDS NOTHING`**.
- **Keys**: the last row lists what you can press. `c` clears the LOG on this screen; newer entries appear as usual, and the
  ledger keeps every entry. `k` asks the program that holds the wallet to finish; it is listed only during that wait and only
  with `--wallet-stop-file`. `watch` has `c` and `q`. Without a terminal to type in, or in the background, there are no keys.
- **`SETTLED MAX`**: the escrow caps of the ledger's settled sessions, added up: the minimums of their offers. It is not the
  bill: a session can cost less. The chain has the real figures.
- **`CAP n/N opened`**: what `--cap` counts: every open in this ledger except a refused one, so failed, held and refunded lines
  count. It says `opened in all` if earlier runs opened some of them.
- **`paid` and `refunded`** (next to `settled`, `HELD` and the others): what [the chain showed](#held-lines) about a held line. `paid`
  is done without a reply; `refunded` is tried again when a run next reaches it.
- **`POOL` and `FEE`**: the eligible offers and the chain's fee multiplier at the last check. `INFO` names the multiplier above
  which the run waits (`--max-fee-multiplier`).
- **`MODEL` and `DB`**: the model the run buys, and the file name of its ledger.
- **The table** has the lines in the order of the job file: what is finished, the line in session, then what is `queued`.
  When they don't all fit, it keeps the current line in sight and says how many are hidden above and below it. A line that an
  earlier run paid or gave up is not opened again: it keeps its state, and its note begins with `earlier run:`.
- **The expanded row**: the line in session has a second row, with the time the session was `OPENED`, its `ESCROW CAP`,
  `LIMIT`, `EXPLORER` and `TIME USED`. While the run waits for the wallet, for offers or for a lower fee, that row says what
  it waits for, in orange, and so is the border of the table. Between sessions and after the run no line is expanded.
- **`LIMIT 2:12 / 70:00`**: the time used, and when floponce stops the official CLI: `--duration` blocks at 3 s each, more than the
  1.6 to 2.4 s a block took in December 2026, + 600 s. That is after the chain's own deadline for the session. It is the limit for one
  session of one line, not for the run: it starts again for each line and each try.
- **`EXPLORER open ↗`**: the state of the session's channel on the chain, `open` or `paid`, as a link to its page on the block
  explorer. On that page, "Finalized" only means that the block with the opening is final, not that the session is over. It is
  `–` until the run knows the channel, and `tx ↗` if it doesn't know the state. In a terminal that isn't known to open links
  it is plain text. The states of settled, failed and HELD lines are links too, without an underline (Cmd-click or
  Ctrl-click, as your terminal does it); `status` prints the address of a held one. See [links](#colours-fonts-and-icons).
- **`typical 4:10`**: with `--pick fast`, the median time in which this miner's recent paid sessions settled. It is left out
  when the miner is unknown. `ESCROW CAP` makes room for it; the same number is in the row above, as `MAX FLOP`.
- **`TIME USED`**: the same as tiles: `■` is the time used so far, `□` the time left (without Rich: `#` and `.`). It is not
  progress: the CLI reports nothing while a session runs (open, serve and settle are one step).
- **`queued`**: a line that this run has not come to yet. If an earlier run tried it without success, the note says how that
  ended, as in `earlier try failed: time limit reached`, and `TRY` counts it. After a run stops, its queued lines wait for the
  next `run`.
- **`STATUS`** begins with **`LIVE`**, **`STALE`** or **`DONE`**: the run's process is alive (its pid and start time match the
  ledger), gone without a stop record (a crash or a kill), or stopped, with the reason. Then, on the same row if it fits, how
  many lines ended in each state. Lines of another job file in the same ledger count only if they are held. Under it are the
  time of the last event and what the run does now.
- **`HELD: 1 line, up to 1.0 FLOP at risk`**: the escrow caps of the held lines, added up. The run [asks the chain](#held-lines)
  about them; what that can't settle is yours to look up and `resolve`. If a stopped or STALE run left held lines, STATUS names
  them, and a new run asks again. Ctrl-C during a session leaves that line held, and the view says so.
- **`REFUNDS: 0.9 FLOP to claim (1 line)  ·  1.4 FLOP came back (2 sessions)`**: only if there is something to say. To claim is the
  escrow of held lines whose miner gave up before any work: [your wallet has to claim it](#held-lines). What came back is the
  escrow of refunded sessions whose line hasn't opened a new one yet. Chain fees don't come back.
- **`INFO`** begins with up to three sentences from the ledger. Each appears once there is enough to go by:
  - `3 of 4 failures: miner timed out.` The most common cause of this run's failed tries, once it came up twice. Held lines and
    refused opens are not failures. A cause that floponce doesn't know is not named; the CLI's own words are in `LOG`.
  - `Settled in 4 min typical, 11 min slowest (6 sessions).` The median and the longest time, from three settled sessions on.
    With sessions from before this run it says `(6 sessions, earlier runs too)`.
  - `About 40 min left for 8 lines, at the pace of the last 6.` While a paid run goes on, from three finished lines on: the time
    that the last finished lines took (ten at most, also those of earlier runs), failed tries included, without the waits for the
    wallet, the fee or offers.
    `for 2 of 8 lines (CAP)`: `--cap` ends the run before the others.
- **`RECENT MINERS`**: the miners of this run's sessions. floponce runs one session at a time; these are not parallel lanes.
- **`LOG`**: the last entries of this run, also what the chain said meanwhile about a session that an earlier run left held.
- The full layout needs about 110 columns, and about 60 rows for a job of 8 lines. A narrower terminal leaves out the TOKENS
  and TOOK columns and part of the expanded row. A shorter one leaves out, in this order, part of the spacing, `INFO` (first
  what the figures mean), `RECENT MINERS`, `LOG`, and parts of `STATUS`. In 24 rows a run still has its figures, the table
  with the expanded row, `STATUS` and the keys.
- The view shows miners as 8-character prefixes. It never shows replies, the keystore path, the password variable or the
  command line. A channel id is not visible on the screen either, so a screenshot is safe to share, but it is inside the link
  to the explorer: a copy of the terminal's raw output can carry it. The view never opens the run's lock file.

### Colours, fonts and icons

With Rich the view has its own dark background and palette, so it looks the same in a light and a dark terminal. These
terminal settings can still change it:

- **VS Code and Cursor** raise the contrast of dark colours, which turns the outlined tiles and the dots grey. Set
  `"terminal.integrated.minimumContrastRatio": 1` (the default is 4.5).
- **iTerm2**: Settings > Profiles > Colors > Minimum contrast, at 0.
- **Colours look rough**: the terminal says it has only 256 or 16 colours. Check `echo $COLORTERM`: it should print
  `truecolor`. ssh and tmux often drop it; the macOS Terminal app may not support it.
  With 256 colours the expanded row has a grey background, with 16 colours none.
- **Font**: the design uses JetBrains Mono. Any monospace font works; the size of the tiles and the clock depends on it.
- **The clock's icon**: `FLOPONCE_ICONS=nerd` uses the design's own shape and needs a Nerd Font in the terminal.
  `FLOPONCE_ICONS=none` leaves it out.
- **Links** need Rich and a terminal that is known to open them: iTerm2, VS Code, Cursor, Ghostty, kitty, WezTerm, Zed, Warp,
  Alacritty, Windows Terminal, and GNOME Terminal and others that use VTE. The macOS Terminal app has none, and tmux and
  screen may drop them. `FORCE_HYPERLINK=1` shows them anyway, `FORCE_HYPERLINK=0` never.

## A `floponce` command

The script has a shebang, so a symlink is enough (there is no package yet):

```
chmod +x floponce.py
ln -s "$PWD/floponce.py" ~/.local/bin/floponce     # any directory on your PATH
floponce watch
```

Keep `floponce_ui.py` next to `floponce.py` if you want the Rich view. Python follows the symlink to find it.
