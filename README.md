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

Defaults spend at most `--cap 20` sessions × `--max-flop 2` = **40 testnet FLOP** per ledger (escrow is the offer
minimum, rounded up to 0.1 FLOP). Lower them for a first run.

```
python3 floponce.py run jobs.jsonl --keystore my-testnet-wallet.json --password-env FLOP_PW --dry-run   # look first
python3 floponce.py run jobs.jsonl --keystore my-testnet-wallet.json --password-env FLOP_PW
python3 floponce.py status
python3 floponce.py render --jobs jobs.jsonl --out results.md
```

## Requirements

- Python 3.10+ (standard library only).
- Node.js 22+ (the tool runs `npx @flop-labs/cli@0.12.1`; set `FLOPONCE_CLI_VERSION` to pin another release).
- A funded FLOP **testnet** wallet as a Polkadot JSON keystore. See the FLOP docs for `flop wallet` and the faucet.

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

## Etiquette

- Don't loop the same lines to inflate spend. Re-running a finished job does nothing, by design.
- If you also run miners, list their addresses in an `--exclude` file. Paying your own miners is self-dealing.
- Keep one wallet per operator.
- Leave `--gap` and `--wait` at their defaults when you use the public indexers. Each attempt reads one page (500 offers)
  from each indexer.
- One run per ledger at a time (a lock file next to the `--db` enforces it).

## Contributing

Issues and pull requests are welcome; see [CONTRIBUTING.md](CONTRIBUTING.md). Run the offline tests with
`python3 -m unittest discover tests` (a fake CLI and indexer, no wallet, no network).

## License

MIT
