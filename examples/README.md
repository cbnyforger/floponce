# Examples

Four ready-made job files, one for each group in [Who it's for](../README.md#who-its-for). Set up your wallet first
([Quick start](../README.md#quick-start)), then run the commands from the repo's main folder.

**The short way:** `python3 start.py` has all four in a menu, with one session less than the limits below.

**Every command below is a dry run: it reads live offers and spends nothing. Remove `--dry-run` to run it for real.** Each
example has its own ledger (`--db`), so it has its own spending limit and never touches your other runs.

| Example | For | Most it can spend |
|---|---|---|
| [Batch](#batch) | people with a batch of prompts | 5 FLOP |
| [Unattended](#unattended) | unattended jobs and agents | 3 FLOP |
| [Miner](#miner) | miner operators who also use floponce | 2 FLOP |
| [Probe](#probe) | people who build on FLOP or test it | 2 FLOP |

The limit is testnet FLOP of escrow (`--cap` × `--max-flop`); chain fees come on top. The examples use 1 FLOP per session. To
change that, give another `--max-flop` in the command, or `python3 start.py batch --max-flop 3`. It allows one session more than the
file has lines, so one failed session doesn't stop the example.

## Batch

[`batch.jsonl`](batch.jsonl): a summary, a plain-English rewrite, a translation and a test question.

```
python3 floponce.py --db batch.db run examples/batch.jsonl --keystore my-testnet-wallet.json --password-env FLOP_PW --cap 5 --max-flop 1 --dry-run
```

After a real run, put the replies on one page:

```
python3 floponce.py --db batch.db render --jobs examples/batch.jsonl --out results-batch.md
```

**Next step:** replace the prompts with your own, or build a file from a GitHub repo's newest issues with
[`github_digest.py`](github_digest.py).

## Unattended

[`unattended.jsonl`](unattended.jsonl): two lines, each with a `key` that names the work.

```
python3 floponce.py --db unattended.db run examples/unattended.jsonl --registry work.db --wallet-lock wallet.lock --keystore my-testnet-wallet.json --password-env FLOP_PW --cap 3 --max-flop 1 --dry-run
```

- **Start it as often as you like**, for example from cron. Lines that are paid are skipped.
- **`--registry work.db`** remembers the paid keys. Another job file or tool that uses the same registry won't pay for them
  again. To buy a new version, change both the `id` and the `key`, for example from `v1` to `v2`.
- **`--wallet-lock wallet.lock`** makes tools that use the same folder take turns with the wallet.
- **Check for held lines** after a run with `python3 floponce.py --db unattended.db check --registry work.db`.
  It asks the chain how they ended; [see what can happen](../README.md#before-you-spend).

## Miner

[`miner.jsonl`](miner.jsonl): one question that is useful to an operator, about a server that has become slow to answer.

First list your own miners, so floponce never pays them:

```
cp examples/my-miners.example.txt examples/my-miners.txt     # then add your miners' addresses
```

```
python3 floponce.py --db miner.db run examples/miner.jsonl --exclude examples/my-miners.txt --keystore my-testnet-wallet.json --password-env FLOP_PW --cap 2 --max-flop 1 --dry-run
```

The dry run prints the miner it would pick. Git ignores `my-miners.txt`, so your list stays on your machine. Use
`--exclude` in every run, not only in this one.

## Probe

[`probe.jsonl`](probe.jsonl): one short question that takes a session through the whole path, from offer to settlement.

```
python3 floponce.py --db probe.db run examples/probe.jsonl --keystore my-testnet-wallet.json --password-env FLOP_PW --cap 2 --max-flop 1 --dry-run
```

If a real run fails, [`bug_report.py`](bug_report.py) turns the ledger into a table you can paste into an issue, with the
time, miner, outcome, channel and error text:

```
python3 examples/bug_report.py probe.db
```

It leaves out the prompts and replies. Read the table before you post it, because the error text can still quote them.
