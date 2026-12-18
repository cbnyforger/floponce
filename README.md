<p align="center"><img src="assets/floponce-banner.png" alt="floponce: one ask → one op → paid once, full stop. A community tool for the FLOP testnet, not a FLOP Labs product." width="100%"></p>

# floponce

**Run a file of prompts on the [FLOP](https://github.com/flop-labs/network) testnet. Each line is one prompt, and once its
session has settled, that line is never paid again.**

You pay from your own testnet wallet, through the official FLOP CLI. floponce is a community tool, not a FLOP Labs
product.

## Why we built it

The official CLI runs one paid session at a time. It doesn't keep track of which of your prompts are already paid. With
5 prompts you can do that by hand. With 50, or in a job that runs unattended, one crash or one careless retry can
buy the same answer twice.

floponce adds that missing memory. It writes every session to a local ledger *before* opening it, so after a crash, a
Ctrl-C or a re-run it knows which lines are paid, which can still run, and which need a look first.

**What you get**

- **No double payment.** Re-run the same file as often as you like: settled lines are skipped.
- **A spending limit.** `start.py` opens at most as many sessions as your file has unpaid lines, with up to 1 testnet FLOP
  of escrow each. It shows the total and asks first. Chain fees come on top.
- **A dry run** that reads the live offers, shows what it would pick and spends nothing.
- **One page of results.** Replies are saved, and `render` puts them in a Markdown file.
- **A live view** of the run, which also works from a second terminal.

## Who it's for

Each group has a [ready-made example](examples/README.md). The commands start as dry runs, so you can try them without
spending.

**You have a batch of prompts** (summaries, digests, translations, test questions)
- Put them in one file, set a limit and start it with one command.
- If the run stops halfway, start it again. Settled lines are skipped. A line
  whose outcome isn't clear yet is held, and the next run checks the chain first.
- **Try it:** [a summary, a rewrite, a translation and a test question](examples/README.md#batch)

**You run unattended jobs or build an agent**
- A session with an unclear ending is put on hold instead of being paid again.
- Your own tools can take turns with one wallet (`--wallet-lock`) and share a list of work that's already paid
  (`--registry`). Each tool has to support this.
- **Try it:** [a job you can start again and again without paying twice](examples/README.md#unattended)

**You run a miner**
- Other people's prompts can reach you as paid sessions, at your offer's minimum. floponce picks at random from the
  eligible offers, and by default opens at most 3 sessions per miner.
- If you use floponce yourself, `--exclude` keeps your own miners out of the picks.
- **Try it:** [a run that never pays your own miners](examples/README.md#miner)

**You build on FLOP or test it**
- Every attempt is recorded with its miner, time, outcome and error, which helps when you report a bug.
- The core is one Python file that uses only the standard library, under the MIT license. Runs go through the official CLI.
- **Try it:** [one test session, and a table for your bug report](examples/README.md#probe)

## Quick start

You need macOS or Linux (on Windows, use WSL), Python 3.10+, Node.js 22+ and a FLOP **testnet** wallet.

**1. Get the tool and a wallet**

```
git clone https://github.com/cbnyforger/floponce && cd floponce
read -rs FLOP_PW && export FLOP_PW     # type a password of your choice, then Enter
npx @flop-labs/cli@0.12.2 keys generate --type sr25519 --out my-testnet-wallet.json --password-env FLOP_PW
npx @flop-labs/cli@0.12.2 --network testnet --keystore my-testnet-wallet.json --password-env FLOP_PW faucet request
```

The faucet's first grant is 5 FLOP (1 FLOP until mid-December 2026), and it can refuse when it is busy or its daily limit is
reached; then try again later. A later grant (10 FLOP) needs the earlier one to have paid an independent miner, and the faucet
counts a session only if the miner got at least its refill minimum: 0.425 FLOP on 18 December 2026, so 0.5 FLOP of escrow, since
the miner gets 85% of it on a cooperative settle. floponce pays each offer's minimum, which can be lower: `python3 floponce.py
miners` shows it for each miner. Check the fees before you spend: [a high fee can use up a small
wallet](#fees-and-a-small-wallet).

Already have a testnet wallet? Save its exported keystore as `my-testnet-wallet.json`. Git ignores that file; never
commit it. [`my-testnet-wallet.example.json`](my-testnet-wallet.example.json) shows its shape, without a real key.

**2. Write your prompts** in [`jobs.jsonl`](jobs.jsonl), one per line. The repo comes with one line to try first.

```json
{"id": "issue-3744", "prompt": "Summarise this thread ...", "max_tokens": 1200}
```

Every `id` must be unique, and must stay the same when you run the file again. It's how floponce knows a line is paid.

**3. Look first, then run**

```
python3 start.py
```

Pick your own file or an example. You see a dry run, the chain's fee multiplier and the most it can spend, and nothing is paid
until you answer `y`. Then the run starts in the live view. To set your own limits, use [the plain commands](docs/REFERENCE.md#startpy-and-the-plain-commands).

**4. Read the results**

```
python3 floponce.py status
python3 floponce.py render --jobs jobs.jsonl --out results.md
```

### Let an AI agent run it

Do step 1 yourself, so that the password is set in your terminal and never in a chat. Then start your coding agent in the same
terminal and tell it:

> Read AGENTS.md, then run jobs.jsonl. At most 3 sessions and 1 FLOP per session. Show me the dry run first.

[`AGENTS.md`](AGENTS.md) tells it which commands to use, when to ask you, and what never to touch. It uses the plain commands, not
the live view; you can still follow along with `python3 floponce.py watch` in another terminal.

### Fees and a small wallet

Every open costs a chain fee on top of the escrow, and the testnet multiplies that fee when it is busy. **The official CLI opens
nothing while the multiplier is above 50x.** By default floponce then waits, up to an hour, and stops without spending. Start it
again when the multiplier is lower; `python3 start.py --dry-run` shows it, free.

On 18 December 2026 at 4:30 PM ET it was 99.7x, at the chain's own cap of 100x. The official CLI has no option to go above 50x:
not 0.12.2, which floponce runs, and not the newer 0.12.3
([#3658](https://github.com/flop-labs/network/issues/3658), [#3749](https://github.com/flop-labs/network/issues/3749)). Just
under 50x, an open costs about 0.6 FLOP in fees, also when it fails because the wallet holds too little
([#3753](https://github.com/flop-labs/network/issues/3753)), so a 5 FLOP grant pays for a few sessions, not many. Before each
open, floponce compares the wallet's balance with the escrow and an estimate of this fee. If no offer fits, it stops, and
nothing is opened or charged.

## Before you spend

- **It spends real testnet FLOP.** For a first test, run a file with one line. `floponce.py run` has its own limits: `--cap`
  (sessions, 20 by default) and `--max-flop` (FLOP per session, 2 by default). Every opened session counts toward the
  cap, also one that failed, is held or was refunded. A refused one doesn't.
- **You set the most FLOP per job.** A paid session costs its whole escrow, and floponce pays what the miner's offer asks, never more.
  So a higher `--max-flop` gives you more miners to choose from, not better answers. For one job with a lower limit, add
  `"max_flop": 0.5` to its line. A line can't go above `--max-flop`.
- **Your prompts are public.** Each one goes to a miner you don't control. Send only text you'd be happy to publish.
- **A held line waits for the chain.** If a session opened but didn't report a settle, its line is **held**, so it can't
  be paid twice. The next run asks the chain how it ended (not with
  `--no-explorer` or in a dry run), and so does `python3 floponce.py check`, which is free:

  | The chain shows | The line becomes |
  |---|---|
  | The miner was paid | **paid**: done, even if no reply came |
  | The whole escrow came back | **refunded**: tried again when a run next reaches that line |
  | Nothing final yet | still **held** |

  If nobody was paid, the escrow doesn't come back by itself: [your wallet has to claim it](docs/REFERENCE.md#held-lines). If you
  know better than the chain check, decide yourself:

  ```
  python3 floponce.py resolve issue-3744 --settled   # it was paid: the line is done
  python3 floponce.py resolve issue-3744 --retry     # it was not: the line may run again
  ```

- **What other sites see.** Your wallet's address goes only to the chain node (`--rpc`, the public FLOP node by default),
  which the official CLI uses anyway. The offer indexers (`--indexer`, community sites, not FLOP Labs) and the block explorer
  (testnet.flopscan.io) see your IP address and when you ask. The official CLI reads your offer from the same indexer seconds
  before it opens your channel, and during a session floponce asks the explorer about that channel by its id, which the chain
  links to your wallet. So the explorer, and an indexer that compares times, can tell which wallet is yours.
  `--no-explorer` stops the explorer questions, and with them the link in the view, the check on a CLI that fails without
  naming a channel, and `--pick fast`; `check` always asks the explorer.
- **Keep it honest.** Use one wallet per operator, never pay your own miners, and don't resend the same work, or pad a
  prompt, to inflate spend or compute.

## Pick miners by their history

By default floponce picks at random from the offers that fit. It can also look at how fast the miners on offer settled
lately, from the block explorer's public data:

```
python3 floponce.py miners        # free: a table of the miners on offer
```

Add `--pick fast` to a run, and the ones that settled fast are picked more often. It is history, not a promise.
[How the score works](docs/REFERENCE.md#how-fast-the-miners-settle-miners-and---pick-fast).

## Watch a run

`start.py` and `run --live` show the view during a run. `python3 floponce.py watch` shows it in another terminal; it only
reads the ledger and never spends.

<p align="center"><img src="assets/floponce-live-view.png" alt="The live view in a terminal during a run. At the top: the FLOPONCE logo two rows high, a PAID RUN badge and the time, then SETTLED MAX 2.7 FLOP, 5 of 20 sessions opened, 70 eligible offers, a fee multiplier of 12.3x, the model and the ledger. A table lists eight lines: hello-1 and hello-4 settled with the note reply accepted; hello-2 paid, with the note paid, but no reply received; hello-3 HELD with the note miner gave up; claim the escrow back; hello-5 in session for 2:12 of 30:00, with a link to the block explorer; hello-6 to hello-8 queued. Below: STATUS says LIVE, 4 of 8 lines finished, 1 held line with up to 0.9 FLOP at risk, and REFUNDS: 0.9 FLOP to claim; then RECENT MINERS, LOG and INFO." width="100%"></p>

This is a paid run at its fifth line, with made-up data. Two lines settled, and one was paid without a reply. One miner gave up:
floponce moved on after three minutes, and that line is HELD until the chain shows how it ended. `watch` shows
`READ-ONLY: SPENDS NOTHING` instead of `PAID RUN`.

When the chain shows how a held line ended, that line moves on by itself:

<p align="center"><img src="assets/floponce-held-lines.png" alt="The live view in another run. The table lists six lines: summary settled with the note reply accepted; rewrite paid, in cyan, with the note paid, but no reply received; translation refunded, in grey, with the note escrow is back; a new run tries again; questions HELD, in orange, with the note miner gave up; claim the escrow back; digest in session for 2:12 of 30:00; outline queued. STATUS says LIVE, 3 of 6 lines finished, 1 held line with up to 0.9 FLOP at risk, and REFUNDS: 0.9 FLOP to claim, 0.9 FLOP came back. The LOG shows when the chain said so: translation refunded at 12:06:40, rewrite paid at 12:03:20." width="100%"></p>

`paid` is done, `refunded` is tried again when a run next reaches that line, and `HELD` still waits ([what each one means](#before-you-spend)). This
picture has made-up data too.

For this look, run `pip install rich`. Without it, the same view is plain text. If your terminal changes the look, see
[Colours, fonts and icons](docs/REFERENCE.md#colours-fonts-and-icons). The view never shows replies or wallet details, and no
channel ids, so a screenshot is safe to share. The ids are inside its links to the block explorer, so a copy of the
terminal's raw output can carry them.

## Commands and options

| Command | What it does |
|---|---|
| `start.py [JOBS]` | Shows a dry run of a job file, asks, then runs it in the live view. |
| `floponce.py run JOBS` | Runs the lines of a job file, one paid session at a time, with your own limits. |
| `floponce.py miners` | Lists how fast the miners on offer settled lately. Free. |
| `floponce.py watch` | Shows the live view of a ledger. It only reads. |
| `floponce.py status` | Prints the totals of a ledger and its held lines. |
| `floponce.py check` | Asks the chain how the held lines ended, and updates them. Free. |
| `floponce.py resolve LINE` | Lets you say what happened to a held line: paid, or not. |
| `floponce.py render` | Writes the replies to a Markdown page. |
| `floponce.py export` | Writes the whole ledger to a JSONL file, replies included. |

Start each with `python3`. `--help` works after any of them. In a terminal, `floponce.py` without a command
shows the live view, if there is a ledger.

<details>
<summary><b>Every option, with its default</b></summary>

The [reference](docs/REFERENCE.md) explains what a run does with them.

**`floponce.py`**: goes before the command, as in `python3 floponce.py --db work.db status`.

| Option | Default | What it does |
|---|---|---|
| `--db FILE` | `floponce.db` | The ledger: what was opened and paid. A run creates it. |

**`start.py [JOBS]`**: `JOBS` is an example's name or a path. Without it you get a menu.

| Option | Default | What it does |
|---|---|---|
| `--dry-run` | off | Stops after the dry run. |
| `--max-flop FLOP` | `1` | The most escrow for one session. |

**`floponce.py run JOBS`**

| Option | Default | What it does |
|---|---|---|
| `--keystore FILE` | required | Your testnet wallet. |
| `--password-env NAME` | none | The environment variable that holds the wallet's password. The official CLI needs it for a paid run. |
| `--model NAME` | `qwen/qwen3-14b` | The model to buy. |
| `--max-flop FLOP` | `2` | The most escrow for one session: offers that ask for more are left out. A line can set a lower one with `max_flop`. |
| `--max-tokens N` | `1200` | The longest answer, for lines that don't set their own `max_tokens`. |
| `--duration SECONDS` | `1200` | How long a session's channel may stay open. The chain counts it in blocks, one per second, and a block took 1.6 to 2.4 s in December 2026. The miner has to settle within it. |
| `--cap N` | `20` | The most sessions this ledger may ever open. Refused ones don't count. |
| `--tries N` | `3` | The most sessions for one line. |
| `--per-miner N` | `3` | The most sessions with one miner, in this ledger. |
| `--min-pool N` | `3` | Waits while fewer offers than this fit. |
| `--indexer URL` | `https://hayesfloptribe.com`, `https://flopmesh.com` | Where to read the offers. Repeat it for more than one. |
| `--exclude FILE` | none | Never pays the miners in this file, one address per line. Repeat it for more files. |
| `--pick HOW` | `random` | `random` or `fast`: with `fast`, miners that settled fast lately are picked more often. |
| `--max-gn N` | `240000` | Skips a line that would need more compute than this, in G_n. |
| `--ratio N` | `4` | Skips a line if its prompt is more than this many times its longest answer. |
| `--min-chars N` | `300` | Marks a shorter reply as not accepted. The line stays paid. |
| `--gap SECONDS` | `5` | The pause between sessions. |
| `--wait SECONDS` | `120` | How long each wait for offers or a lower fee takes. |
| `--max-waits N` | `30` | Stops the run after this many waits. The wait for the wallet ends after as much time. |
| `--max-misses N` | `20` | Stops the run after this many refused sessions. Three that the chain refused stop it sooner: each of those costs the open's fee. |
| `--registry FILE` | none | A list of paid work to share between ledgers and tools: a line with a `key` is paid once. |
| `--wallet-lock DIR` | none | Waits while this folder exists, then holds it, so that two tools don't use one wallet at once. |
| `--wallet-stop-file FILE` | none | During that wait in the live view, the key `k` creates this file to ask the other tool to finish. |
| `--rpc URL` | `https://testnet.flop.network` | The chain node that tells the fee multiplier. |
| `--max-fee-multiplier N` | `50` | Waits while the chain's fee multiplier is above this. The official CLI opens nothing above 50x, whatever you set here. |
| `--no-explorer` | off | Doesn't ask the block explorer for a session's channel, so the view has no link to it. Not with `--pick fast`. |
| `--cli COMMAND` | none | The command to use instead of `npx @flop-labs/cli`. |
| `--dry-run` | off | Shows which miner each line would go to, and spends nothing. |
| `--live` | off | Shows the run in the live view, if it has a terminal. |
| `--plain` | off | With `--live`: the plain view, even if Rich is installed. |

**`floponce.py miners`**

| Option | Default | What it does |
|---|---|---|
| `--model NAME` | `qwen/qwen3-14b` | Lists miners that offer this model. |
| `--max-flop FLOP` | `2` | Leaves out offers that ask for more escrow than this. |
| `--duration SECONDS` | `1200` | Leaves out offers for shorter sessions than this. |
| `--indexer URL` | `https://hayesfloptribe.com`, `https://flopmesh.com` | Where to read the offers. Repeat it for more than one. |
| `--exclude FILE` | none | Leaves out the miners in this file. Repeat it for more files. |

**`floponce.py watch`**

| Option | Default | What it does |
|---|---|---|
| `--db FILE` | `floponce.db` | The ledger to watch. Here it may also follow the command. |
| `--plain` | off | The plain view, even if Rich is installed. |
| `--once` | off | Prints the view once and ends, as it does without a terminal. |

**`floponce.py status`** has no options of its own.

**`floponce.py check`**

| Option | Default | What it does |
|---|---|---|
| `--registry FILE` | none | The registry of the run, so that the work keys follow. Needed for a held line with a key. |

**`floponce.py resolve LINE`**: `LINE` is the line's `id`. Give one of the first two.

| Option | Default | What it does |
|---|---|---|
| `--settled` | required | It was paid: the line is done. |
| `--retry` | required | It was not paid: the line may run again. |
| `--registry FILE` | none | Also updates the line's key in this list of paid work. |

**`floponce.py render`**

| Option | Default | What it does |
|---|---|---|
| `--out FILE` | required | The page to write. |
| `--jobs FILE` | none | Takes the order, titles and links from this job file. |
| `--ratio N` | `4` | Leaves out a reply if its prompt is more than this many times as long. |
| `--min-chars N` | `300` | Leaves out shorter replies. |
| `--title TEXT` | `floponce results` | The heading of the page. |

**`floponce.py export`**

| Option | Default | What it does |
|---|---|---|
| `--out FILE` | required | The file to write. |
| `--jobs FILE` | none | Accepted, but not used by `export`. |
| `--ratio N` | `4` | Accepted, but not used by `export`. |
| `--min-chars N` | `300` | Accepted, but not used by `export`. |
| `--title TEXT` | `floponce results` | Accepted, but not used by `export`. |

</details>

## More

- **[Reference](docs/REFERENCE.md):** what a run does step by step, all outcomes, every label in the live view, sharing a
  wallet or a work list between tools.
- **[Examples](examples/README.md):** the four above, and a script that builds a job file from a GitHub repo's newest issues.
- **[Contributing](CONTRIBUTING.md):** how to help, and what's on the roadmap.
- **License:** MIT

<p align="center"><img src="assets/floponce-header.png" alt="floponce: one ask → one op → paid once, full stop. A community tool for the FLOP testnet, not a FLOP Labs product." width="100%"></p>
