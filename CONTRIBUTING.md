# Contributing

Thanks for helping. A few rules keep this tool safe to run with real testnet FLOP:

- **Never weaken "paid once".** An attempt is written to the ledger before the CLI starts. A line with a settled,
  opening or unknown attempt must not be opened again without an explicit `resolve`. Every change to the run loop
  needs a test in `tests/` that proves it.
- **Use the official CLI only.** Sessions go through `@flop-labs/cli session run --via offer`. No patched SDKs, no
  forced opens, no raw transactions.
- **Keep the guards.** The G_n ceiling and the prompt ≤ ratio × answer rule stay on by default.
- **Standard library only** for `floponce.py`, so it runs anywhere Python 3.10+ does.
- No secrets, wallet files or ledgers in commits. `*.db` and files named `*wallet*.json` or `*keystore*.json` are
  git-ignored; keep any other keystore outside the repo.

Run the tests before a pull request:

```
python3 -m unittest discover tests
```

Ideas that fit: resumable parallel runs with a shared lock, more job builders in `examples/`, a JSON results schema,
better offer parsing for new indexers.
