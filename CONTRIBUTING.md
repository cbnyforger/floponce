# Contributing

Thanks for helping. A few rules keep this tool safe to run with real testnet FLOP:

- **Never weaken "paid once".** An attempt is written to the ledger before the CLI starts. A line with a settled,
  opening or unknown attempt must not be opened again without an explicit `resolve` or a final refund on the chain. Every change to the run loop
  needs a test in `tests/` that proves it.
- **Use the official CLI only.** Sessions go through `@flop-labs/cli session run --via offer`. No patched SDKs, no
  forced opens, no raw transactions.
- **Keep the guards.** The G_n ceiling and the prompt ≤ ratio × answer rule stay on by default.
- **Standard library only** for `floponce.py`, so it runs anywhere Python 3.10+ does. The one optional extra is
  `floponce_ui.py`, which may import Rich; `floponce.py` must keep working without it.
- **Keep the view read-only.** `watch` and `run --live` open the ledger read-only, never call `db()`, never touch the
  run's lock file and make no network calls. A paid run is started from the shell, never from the view. The view never
  shows a reply, a channel, the keystore path, the password variable or the command line.
- **Keep `run`'s output.** Unattended jobs read it. `tests/golden_run.txt` holds what `run` printed for a set of
  scenarios; a change to it needs a reason in the pull request.
- No secrets, wallet files or ledgers in commits. `*.db` and files named `*wallet*.json` or `*keystore*.json` are
  git-ignored; keep any other keystore outside the repo.

## How to contribute: pull requests

1. **Open an issue first** for anything bigger than a typo or a small fix: say what you want to change and why. A short
   agreement up front saves a rewrite later. Changes to the run loop or the ledger always start with an issue.
2. **Fork the repo and branch from `main`.** Name the branch after the change, e.g. `fix/held-line-message`,
   `feat/parallel-runs`, `docs/examples`.
3. **Keep a pull request to one change.** Small PRs get reviewed faster. Don't mix a refactor with a behaviour change.
4. **Add or update a test** in `tests/` for every behaviour change. Tests must stay offline: use the fake CLI and indexer
   in `tests/test_floponce.py`. Never put a wallet, a keystore or a real channel in a test.
5. **Run the tests** (below) and **dry-run** any change to `run` against the public indexers:
   `python3 floponce.py run jobs.jsonl --keystore none --dry-run --max-waits 0`. A dry run opens nothing.
6. **Open the pull request** against `main` and fill in the template: what changed, why, how you tested it, and whether
   it can change what gets paid.
7. **Review and merge.** A maintainer reviews every PR; CI runs the tests on Python 3.10 and 3.12. A PR that touches
   paying, the ledger or the guards needs a test that shows a line still can't be paid twice. PRs are squash-merged.

Spent testnet FLOP can't be refunded by a fix. If you find a bug that can pay twice or pass `--cap`, open an issue
right away (no exploit details needed beyond the steps) and stop using the affected version.

## Tests

Run the tests before a pull request:

```
python3 -m unittest discover tests                    # everything, about 8 minutes
python3 -m unittest discover tests -p test_e2e.py     # only the end-to-end tests, about 2 minutes
```

- They need no wallet, no network and no packages, and pay nothing. With Rich installed they also test its view.
- `tests/test_e2e.py` types whole commands, also those of the README and the guides, into a copy of the project with a fake FLOP
  network: indexers, chain node, explorer and a CLI that counts every payment itself. Its scenarios break one of these at a time,
  or stop the run at every stage, and then check that no line was paid twice. A new option or a new way to fail belongs there.
- Run them in the foreground: in a shell's background job (`&`) Ctrl-C is switched off, and the tests of it fail.

## Roadmap

None of this is built yet.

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

Ideas that fit: resumable parallel runs with a shared lock, more job builders in `examples/`, a JSON results schema, better offer parsing for new indexers.
