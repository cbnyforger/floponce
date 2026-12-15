## What changed

<!-- One change per PR. Link the issue: "Closes #N". -->

## Why

## How I tested it

- [ ] `python3 -m unittest discover tests` passes
- [ ] dry run (`run ... --dry-run`) if `run`, offers or guards changed

## Can this change what gets paid?

- [ ] No
- [ ] Yes, and a test shows a line still can't be paid twice and `--cap` still holds

## Checklist

- [ ] No wallet, keystore, ledger or real channel id in the diff
- [ ] Sessions still go through the official CLI with `--via offer`
- [ ] Standard library only in `floponce.py`
