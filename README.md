<p align="center"><img src="assets/floponce-banner.png" alt="floponce: one ask → one op → paid once, full stop. A community tool for the FLOP testnet, not a FLOP Labs product." width="100%"></p>

# floponce

Run a JSONL file of requests on the [FLOP](https://github.com/flop-labs/network) testnet, **one paid session per line,
each line paid once.**

- **One line = one paid session.** Each line becomes one direct session on the official FLOP CLI's signed-offer path
  (`flop session run --via offer`), at that offer's minimum escrow. A local ledger records every open *before* it
  happens, so a line with a settled session is never paid again, even after a crash or a re-run.
- **Your wallet, your prompts.** You pay from your own testnet wallet. Every prompt is sent to a miner you don't control,
  so send only text you are happy to make public. This is a local command-line tool, not a hosted service, and it never
  spends from a shared wallet.
- **Community tool, real spend.** It is not a FLOP Labs product. A settled session spends real testnet FLOP. A failed
  open is retried on a different miner; a settled line stays settled, whatever the reply looks like.

The repo comes with a one-line [`jobs.jsonl`](jobs.jsonl) to try first; replace it with your own requests.

Defaults spend at most `--cap 20` sessions × `--max-flop 2` = **40 testnet FLOP** per ledger (escrow is the offer
minimum, rounded up to 0.1 FLOP). Lower them for a first run.

```
python3 floponce.py run jobs.jsonl --keystore my-testnet-wallet.json --password-env FLOP_PW --dry-run   # look first
python3 floponce.py run jobs.jsonl --keystore my-testnet-wallet.json --password-env FLOP_PW
python3 floponce.py status
python3 floponce.py watch                       # in another terminal: a read-only live view of the run
python3 floponce.py render --jobs jobs.jsonl --out results.md
```

## Requirements

- Python 3.10+. The core, `floponce.py`, uses the standard library only. Optional: `pip install rich` for a nicer
  live view (drawn by `floponce_ui.py`); without Rich the view uses its own plain renderer.
- Node.js 22+ (the tool runs `npx @flop-labs/cli@0.12.1`; set `FLOPONCE_CLI_VERSION` to pin another release).
- A funded FLOP **testnet** wallet (next section).

## Wallet file

floponce reads your wallet from an encrypted Polkadot JSON keystore. Create one with the official CLI, then ask the
faucet for testnet FLOP:

```
read -rs FLOP_PW && export FLOP_PW     # type a password of your choice, then Enter
npx @flop-labs/cli@0.12.1 keys generate --type sr25519 --out my-testnet-wallet.json --password-env FLOP_PW
npx @flop-labs/cli@0.12.1 --network testnet --keystore my-testnet-wallet.json --password-env FLOP_PW faucet request
```

Already have a testnet wallet? Save its exported keystore as `my-testnet-wallet.json`.

[`my-testnet-wallet.example.json`](my-testnet-wallet.example.json) shows the shape of the file. Its `encoded` field is a
placeholder, not a key. Git ignores `my-testnet-wallet.json`. Never commit that file, and never put a real key in the
example.

## Job file

One JSON object per line:

```json
{"id": "issue-3744", "prompt": "Summarise this thread ...", "max_tokens": 1200, "title": "#3744: ...", "url": "https://..."}
```

`id` and `prompt` are required; `id` must be unique and stable (it is what makes a line "paid once"). `max_tokens`,
`title` and `url` are optional; `title` and `url` appear on the rendered page.

**Work keys (optional).** Give a line a `key` for the unit of work, e.g. `"key": "gh:flop-labs/network#3742"`, and run with
`--registry work.db`. The key is claimed in that file together with the ledger's open, so a rebuilt job file with new ids,
a second ledger, or another tool that uses the same registry never pays the same work twice. A key is freed only when
nothing was paid (offer gone, open refused, failed with no channel). The registry stores keys and states only, never
prompts or replies. Pick keys that change when the work should be bought again (e.g. add a revision).

[`examples/github_digest.py`](examples/github_digest.py) builds a job file from a GitHub repo's newest issues:

```
python3 examples/github_digest.py --repo flop-labs/network --n 15 --skip-author your-login > digest.jsonl
```

## What a run does

For each line, in order:

1. Skip it if the ledger shows a settled session (done) or an open/unknown one (held, see below).
2. Check the line against two guards and skip it if either fails:
   - estimated compute ≤ `--max-gn` (240,000 G_n; prompt + `max_tokens` × the model's G_n per token);
   - prompt ≤ `--ratio` × `max_tokens` (4×). Send prompts that need a real answer, not padding.
3. Read live signed offers from the indexers (`--indexer`, default: hayesfloptribe.com and flopmesh.com). Keep offers
   for `--model`, with a minimum escrow ≤ `--max-flop`, a duration ≥ `--duration`, and a miner that isn't in your
   `--exclude` files, hasn't been tried for this line, and is under `--per-miner`.
4. Wait while fewer than `--min-pool` offers are eligible, or while the chain fee multiplier (read from `--rpc`) is above
   `--max-fee-multiplier` (50x, the official CLI's own pre-open ceiling, which it doesn't let you raise). Otherwise pick one at random, write the attempt to the ledger,
   then run the session.
5. Record the outcome:

| Outcome | Meaning | Next |
|---|---|---|
| `settled` | channel settled, reply stored | line done, never paid again |
| `noffer` | nothing opened: offer gone, or the CLI refused on fees | try another offer (doesn't count as a try or toward the cap) |
| `failed` | no channel opened | retry on another miner, up to `--tries` |
| `unknown` | a channel exists but the CLI didn't report a settle (or timed out) | **held**: check it yourself, then `resolve` |

`--cap` (default 20) limits the opened sessions in a ledger, ever. Use a new `--db` for a new budget.

Replies are checked for the page, not for payment. `render` shows a reply only if it is at least `--min-chars` long, at
least 1/`--ratio` of the prompt, and not a copy of the prompt. There is no judge model.

## Held lines

If a run is interrupted, or a channel opened without a reported settle, the line is held so it can't be paid twice.
Look the channel up (`flop channel ...`, or an explorer), then either:

```
python3 floponce.py resolve issue-3744 --settled   # it did settle: keep the line done
python3 floponce.py resolve issue-3744 --retry     # it did not: the line may run again
```

## Watching a run

`watch` is a read-only view of a ledger. It spends nothing and makes no network calls: it reads the local ledger
(opened read-only) once a second, so it works for a run in another terminal, in tmux, or under launchd or cron.

```
python3 floponce.py watch                      # floponce.db in this directory; q or Ctrl-C quits
python3 floponce.py watch --db other.db        # another ledger
python3 floponce.py run jobs.jsonl --keystore my-testnet-wallet.json --live   # the same view, under the run's log lines
python3 floponce.py                            # bare, in a terminal, with an existing floponce.db: the same view
```

- Without a terminal (a pipe, cron, CI), `watch` prints one snapshot and exits; `--once` does that in a terminal too.
  `run --live` without a terminal prints one note on stderr and otherwise runs exactly as without it.
- Bare `floponce` opens the view only when stdout is a terminal and the ledger already exists. Otherwise it prints the
  usage and exits 2, as before. It never creates a ledger.
- With Rich installed the view is drawn by `floponce_ui.py`; `--plain` uses the built-in renderer. `NO_COLOR` and
  `TERM=dumb` are respected.

The built-in renderer during a session, on a test ledger (fake miners). With Rich it has colour, line-drawing boxes, `■` and
`□` tiles and the block-letter name. Every state has this layout, and the panels keep their place from session to session:

```
floponce    PAID RUN                                          qwen3-14b  |  floponce.db  |  11:35:56
----------------------------------------------------------------------------------------------------

SETTLED MAX                   CAP                              POOL                           FEE
3.0 FLOP                      4/20 opened                      75 eligible                    12.3x

+-  IN SESSION  -----------------------------------------------------------------------------------+
|   LINE             OPENED          MINER           TRY        ESCROW CAP        CLI TIME LIMIT   |
|   issue-3747       11:33:43        5Miner4F        1/3        1.0 FLOP          2:13 / 30:00     |
|   TIME USED: ######.......................................................................  7%   |
+--------------------------------------------------------------------------------------------------+

+--------------------------------------------------------------------------------------------------+
|   LINE       STATE        TRY MINER    MAX FLOP TOOK  TOKENS NOTE                                |
+--------------------------------------------------------------------------------------------------+
|   issue-3747 # in session 1/3 5Miner4F 1.0 FLOP 2:13       - not settled yet                     |
|   issue-3746 # settled    1/3 5Miner1b 1.0 FLOP 3:00     655 reply accepted                      |
|   issue-3745 # settled    1/3 5Miner3d 1.0 FLOP 3:10     702 reply accepted                      |
|   issue-3744 # settled    1/3 5Miner0a 1.0 FLOP 3:20     812 reply accepted                      |
|   ... 3 more lines                                                                               |
+--------------------------------------------------------------------------------------------------+
|   LINES  ####...   3 of 7 runnable lines finished                                                |
|   3 settled, 1 in session, 3 queued                                                              |
+--------------------------------------------------------------------------------------------------+

-- RECENT MINERS  one session at a time, not parallel lanes ----------------------------------------
5Miner4F 1 in session   5Miner1b 1 settled   5Miner3d 1 settled   5Miner0a 1 settled

-- LOG  from the ledger ----------------------------------------------------------------------------
11:33:43  issue-3747  opened on 5Miner4F, escrow cap 1.0
11:30:56  issue-3746  settled, 655 tokens, finish stop
11:27:56  issue-3746  opened on 5Miner1b, escrow cap 1.0
11:27:36  issue-3745  settled, 702 tokens, finish length
11:24:26  issue-3745  opened on 5Miner3d, escrow cap 1.0

-- INFO --------------------------------------------------------------------------------------------
* SETTLED MAX is the offer minimum, not a receipt
* CAP counts failed and held lines
* last event 11:33:43  |  LIVE (pid ok)
* issue-3747 in session on 5Miner4F: 2:13 of 30:00; no progress until the CLI exits
* a line in session stays HELD until resolve

----------------------------------------------------------------------------------------------------
 ctrl-c  stop the run
```

What the labels mean:

- **`PAID RUN`**: this screen belongs to a `run --live` that pays for its sessions. `watch` shows **`READ-ONLY: SPENDS
  NOTHING`** instead, because it only reads the ledger, and a dry run shows **`DRY RUN: SPENDS NOTHING`**.
- **`SETTLED MAX`**: the escrow caps of the settled sessions, added up (the offer minimum, not a receipt). A session can
  cost less. The chain has the real figures.
- **`CAP n/N opened`**: what `--cap` counts: every open except a refused one, so failed and held lines count.
- **`POOL` and `FEE`**: the eligible offers and the chain's fee multiplier at the last check.
- **The first card** says what the run is doing: `IN SESSION`, `STARTING`, `WAITING` (for fees, offers or the wallet),
  `BETWEEN SESSIONS`, `DRY RUN`, `DONE` with the reason it stopped, `STALE`, or `NO RUN STATUS`. Its time limit and tiles
  appear only while a session runs. After the run it shows how many lines ended in each state. `INFO` has the same state line.
- **`CLI TIME LIMIT`, `TIME USED` and `in session on ...: 2:13 of 30:00`**: the official CLI reports nothing while a
  session runs (open, serve and settle are one step), so this is elapsed time against the CLI's time limit (`--duration`
  + 600 s), not progress. `#` is the time used so far, `.` the time left.
- **`LINES`**: one tile per line of the job file (at most 40): `#` finished or in session, `.` queued or refused.
- **`queued`**: a line that has not run yet. After a run stops, its queued lines wait for the next `run`.
- **`HELD: 1 line, up to 1.0 FLOP at risk`**: the escrow caps of the held lines, added up, and what to do next: check the
  wallet's channels, then `resolve` each line.
- **`RECENT MINERS`**: floponce runs one session at a time. These are not parallel lanes.
- **`LIVE` / `STALE` / `DONE`**: the run's process is alive (its pid and start time match the ledger), gone without a
  stop record (a crash or a kill), or stopped. If a stopped or STALE run left held lines, INFO names them: a new run skips
  them until you `resolve` them. Ctrl-C during a session leaves that line held, and the view says so.
- The full layout needs about 113 columns and 60 rows. A smaller terminal gets a tighter one: a narrow one leaves out the
  TOKENS and TOOK columns, and a short one the spacing, the notes, RECENT MINERS, LOG and, last, the first card.
- The view shows miners as 8-character prefixes. It never shows replies, channels, the keystore path, the password
  variable or the command line, so a screenshot is safe to share. It never opens the run's lock file.

## A `floponce` command

The script has a shebang, so a symlink is enough (there is no package yet):

```
chmod +x floponce.py
ln -s "$PWD/floponce.py" ~/.local/bin/floponce     # any directory on your PATH
floponce watch
```

Keep `floponce_ui.py` next to `floponce.py` if you want the Rich view. Python follows the symlink to find it.

## Etiquette

- Don't loop the same lines to inflate spend. Re-running a finished job does nothing, by design.
- If you also run miners, list their addresses in an `--exclude` file. Paying your own miners is self-dealing.
- Keep one wallet per operator.
- Leave `--gap` and `--wait` at their defaults when you use the public indexers. Each attempt reads one page (500 offers)
  from each indexer.
- One run per ledger at a time (a lock file next to the `--db` enforces it).
- If another program signs with the same wallet, share a lock folder with it: `--wallet-lock DIR`. The run waits while the
  folder exists (the live view counts the wait), creates it before its first open and removes it when it ends. The other
  program must do the same. After a crash or a `kill`, remove the folder yourself once nothing uses the wallet.

## Roadmap

- [ ] **A full-screen Textual app**, like Claude Code's terminal UI: the line table, a detail pane for the selected line
  (reply preview, channel, settle tx; hidden by default so screenshots stay clean), the log, and keys for `render` and
  `export` (export asks before it overwrites `--out`). It stays **read-only**: a paid run is always a shell command,
  never a keypress.
- Later ideas, each starting with an issue:
  - `run --parallel N` for real parallel lanes. One wallet in several CLI processes risks nonce clashes, and Ctrl-C
    would leave several held lines.
  - An event stream from the official CLI (e.g. `session run --events`), so the view can show open, serve and settle as
    separate stages. floponce would pass such a flag only if the pinned CLI's `--help` lists it, because an unknown
    flag fails the open, and that uses a try and a cap slot.
  - A `pyproject.toml`, so that `pipx install` gives a `floponce` command.

## Contributing

Issues and pull requests are welcome; see [CONTRIBUTING.md](CONTRIBUTING.md). Run the offline tests with
`python3 -m unittest discover tests` (a fake CLI and indexer, no wallet, no network).

## License

MIT

<p align="center"><img src="assets/floponce-header.png" alt="floponce: one ask → one op → paid once, full stop. A community tool for the FLOP testnet, not a FLOP Labs product." width="100%"></p>
