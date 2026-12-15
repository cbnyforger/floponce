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
- If the run stops halfway, start it again. Settled lines are skipped. A held line
  stays held until you resolve it.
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
npx @flop-labs/cli@0.12.1 keys generate --type sr25519 --out my-testnet-wallet.json --password-env FLOP_PW
npx @flop-labs/cli@0.12.1 --network testnet --keystore my-testnet-wallet.json --password-env FLOP_PW faucet request
```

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

Pick your own file or an example. You see a dry run and the most it can spend, and nothing is paid until you answer `y`.
Then the run starts in the live view. To set your own limits, use [the plain commands](docs/REFERENCE.md#startpy-and-the-plain-commands).

**4. Read the results**

```
python3 floponce.py status
python3 floponce.py render --jobs jobs.jsonl --out results.md
```

## Before you spend

- **It spends real testnet FLOP.** For a first test, run a file with one line. `floponce.py run` has its own limits: `--cap`
  (sessions, 20 by default) and `--max-flop` (FLOP per session, 2 by default). Failed and held sessions count toward the
  cap; refused ones don't.
- **Your prompts are public.** Each one goes to a miner you don't control. Send only text you'd be happy to publish.
- **Some lines need your decision.** If a session opened but didn't report a settle, its line is **held**, so it can't be
  paid twice. Look up the channel, then tell floponce what happened:

  ```
  python3 floponce.py resolve issue-3744 --settled   # it was paid: the line is done
  python3 floponce.py resolve issue-3744 --retry     # it was not: the line may run again
  ```

- **Keep it honest.** Use one wallet per operator, never pay your own miners, and don't resend the same work to inflate
  spend.

## Watch a run

`start.py` and `run --live` show the view during a run. `python3 floponce.py watch` shows it in another terminal; it only reads the
ledger and never spends. This is the top of a `run --live` view during a session, on a test
ledger with made-up miners. `watch` shows `READ-ONLY: SPENDS NOTHING` instead of `PAID RUN`.

```
floponce    PAID RUN                                          qwen3-14b  |  floponce.db  |  11:35:56

----------------------------------------------------------------------------------------------------

SETTLED MAX                   CAP                              POOL                           FEE
3.0 FLOP                      4/20 opened                      75 eligible                    12.3x

+-  IN SESSION  -----------------------------------------------------------------------------------+
|   LINE             OPENED          MINER           TRY        ESCROW CAP        CLI TIME LIMIT   |
|   issue-3747       11:33:43        5Miner4F        1/3        1.0 FLOP          2:13 / 30:00     |
|   TIME USED: # # # . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . . .  7%   |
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
|   LINES  # # # # . . .   3 of 7 runnable lines finished                                          |
|   3 settled, 1 in session, 3 queued                                                              |
+--------------------------------------------------------------------------------------------------+
```

For colour, the logo and the icons, run `pip install rich`. If your terminal changes the look, see [Colours, fonts and
icons](docs/REFERENCE.md#colours-fonts-and-icons). The view never shows replies, channels or wallet details, so a
screenshot is safe to share.

## More

- **[Reference](docs/REFERENCE.md):** what a run does step by step, all outcomes, every label in the live view, sharing a
  wallet or a work list between tools.
- **[Examples](examples/README.md):** the four above, and a script that builds a job file from a GitHub repo's newest issues.
- **[Contributing](CONTRIBUTING.md):** how to help, and what's on the roadmap.
- **License:** MIT

<p align="center"><img src="assets/floponce-header.png" alt="floponce: one ask → one op → paid once, full stop. A community tool for the FLOP testnet, not a FLOP Labs product." width="100%"></p>
