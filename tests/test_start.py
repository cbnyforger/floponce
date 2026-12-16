"""Offline tests of start.py: a copy of the project in a temporary folder, with the fake CLI and indexer of test_floponce."""
import argparse, fcntl, json, os, pty, re, select, shlex, shutil, signal, sqlite3, struct, subprocess, sys, tempfile, termios, threading, time, unittest
from pathlib import Path
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__)); ROOT = os.path.join(HERE, ".."); sys.path.insert(0, HERE)
import test_floponce as base

PW = "correct-horse-7351"
LOOK = "import sys, json, start; x = start.look(sys.argv[1]); print(json.dumps([len(x.run), len(x.paid), len(x.held), len(x.skipped), x.cap, x.tries, x.cost]))"

def talk(cmd, steps, cwd, env, timeout=60):
    """Run cmd on a 100x40 pseudo-terminal. Each step (text, keys): once text has appeared, type keys. -> (returncode, output)"""
    m, sl = pty.openpty(); fcntl.ioctl(sl, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 100, 0, 0))
    def ctty(): os.setsid(); fcntl.ioctl(0, termios.TIOCSCTTY, 0)          # its controlling terminal: getpass and Ctrl-C work
    p = subprocess.Popen(cmd, stdin=sl, stdout=sl, stderr=sl, cwd=cwd, env=dict(env, TERM="xterm"), preexec_fn=ctty); os.close(sl)
    raw, at, t0, steps = b"", 0, time.time(), list(steps)
    while time.time() - t0 < timeout:
        text = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", raw.decode(errors="replace"))
        if steps and steps[0][0] in text[at:]:
            at = text.index(steps[0][0], at) + len(steps[0][0]); time.sleep(0.2); os.write(m, steps.pop(0)[1])
        if select.select([m], [], [], 0.1)[0]:
            try: d = os.read(m, 65536)
            except OSError: d = b""
            raw += d
            if d: continue
        if p.poll() is not None: break
    else: p.kill()
    os.close(m); text = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", raw.decode(errors="replace"))
    assert not steps, (steps, text[-1500:])                                 # every step was reached
    return p.wait(), text

class S(unittest.TestCase):
    setUpClass = classmethod(base.T.setUpClass.__func__)
    def setUp(self):
        self.d = os.path.realpath(tempfile.mkdtemp()); self.addCleanup(shutil.rmtree, self.d, True); self.t = os.path.realpath(tempfile.mkdtemp()); self.addCleanup(shutil.rmtree, self.t, True)
        for f in ("start.py", "floponce_ui.py", "jobs.jsonl"): shutil.copy(os.path.join(ROOT, f), self.d)
        shutil.copytree(os.path.join(ROOT, "examples"), os.path.join(self.d, "examples"), ignore=shutil.ignore_patterns("my-miners.txt", "__pycache__"))
        # The real floponce.py, which as a program also notes its arguments and password, and uses the fake CLI and indexer.
        guard = 'if __name__ == "__main__":\n'; src = Path(base.TOOL).read_text(); self.assertEqual(src.count(guard), 1)
        Path(self.d, "floponce.py").write_text(src.replace(guard, guard + '    with open(os.environ["TEST_ARGV"], "a") as f: f.write(json.dumps([sys.argv, os.environ.get("FLOP_PW")]) + "\\n")\n'
                                                                          '    if "run" in sys.argv: sys.argv += json.loads(os.environ["TEST_ARGS"])\n'))
        self.cli, self.log, self.argv = (os.path.join(self.t, n) for n in ("fakecli", "calls", "argv")); Path(self.cli).write_text(base.FAKE); os.chmod(self.cli, 0o755)
        os.mkdir(os.path.join(self.t, "bin")); shutil.copy(self.cli, os.path.join(self.t, "bin", "npx")); self.wallet = Path(self.d, "my-testnet-wallet.json"); self.wallet.write_text("{}")
        self.env = dict(os.environ, FAKE_MODE="ok", FAKE_LOG=self.log, TEST_ARGV=self.argv, PATH=os.path.join(self.t, "bin") + os.pathsep + os.environ["PATH"], PYTHONDONTWRITEBYTECODE="1",
                        TEST_ARGS=json.dumps(["--cli", self.cli, "--indexer", self.ix, "--rpc", "http://127.0.0.1:9", "--gap", "0", "--wait", "0", "--max-waits", "0"])); self.env.pop("FLOP_PW", None)
    def start(self, steps, *args, **env): return talk([sys.executable, "start.py", *args], steps, self.d, dict(self.env, **env))
    def piped(self, *args, **env): return subprocess.run([sys.executable, "start.py", *args], cwd=self.d, env=dict(self.env, **env), stdin=subprocess.DEVNULL, capture_output=True, text=True)
    def look(self, path): p = subprocess.run([sys.executable, "-c", LOOK, path], cwd=self.d, env=self.env, capture_output=True, text=True); self.assertEqual(p.returncode, 0, p.stderr); return json.loads(p.stdout)
    def opened(self): return len(Path(self.log).read_text().split()) if os.path.exists(self.log) else 0
    def runs(self, cmd="run"): return [x for x in map(json.loads, Path(self.argv).read_text().splitlines()) if cmd in x[0]] if os.path.exists(self.argv) else []
    def ledger(self, name, *rows):
        """A ledger with one attempt (line, state) per row, made by floponce itself."""
        Path(self.d, name).touch(); subprocess.run([sys.executable, base.TOOL, "--db", os.path.join(self.d, name), "status"], capture_output=True, check=True); c = sqlite3.connect(os.path.join(self.d, name))
        c.executemany("INSERT INTO attempts(line, ts, miner, model, escrow, state) VALUES(?, 1, '5MinerOld', 'qwen/qwen3-14b', 1.0, ?)", rows); c.commit(); c.close()
    def ids(self, name): return [json.loads(l)["id"] for l in Path(self.d, "examples", name + ".jsonl").read_text().splitlines()]
    MENU, ASK, PASSWORD = "Number, or q to quit", "[y/N] ", "Wallet password: "

    # ---------- menu and questions ----------
    def test_menu_dry_run_question_and_run(self):
        rc, out = self.start([(self.MENU, b"batch\r"), (self.ASK, b"y\r"), (self.PASSWORD, PW.encode() + b"\r")])
        self.assertEqual(rc, 0, out); self.assertEqual(self.opened(), 4); self.assertIn("Run it now? Up to 4 FLOP of escrow, plus chain fees [y/N] ", out)
        self.assertLess(out.index("DRY batch-"), out.index("Run it now?")); self.assertIn("PAID RUN", out); self.assertIn("render --jobs examples/batch.jsonl --out results-batch.md", out)
        dry, paid = self.runs(); self.assertEqual((dry[0][-1], paid[0][-1]), ("--dry-run", "--live")); self.assertEqual(dry[0][:-1], paid[0][:-1])
        self.assertEqual((dry[1], paid[1]), (None, PW))                     # only the child that pays gets it, through its environment
        self.assertNotIn(PW, out); self.assertNotIn(PW, " ".join(dry[0] + paid[0]))
        for f in sorted(Path(self.d).rglob("*")):
            if f.is_file(): self.assertNotIn(PW.encode(), f.read_bytes(), f)
        self.assertFalse(os.path.exists(os.path.join(self.d, "floponce.db")))      # an example never touches your own ledger
        rc, out = self.start([], "batch"); self.assertEqual(rc, 0); self.assertIn("batch: nothing to run.\nPaid: 4.", out.replace("\r", "")); self.assertEqual(self.opened(), 4)
    def test_enter_picks_your_own_file_and_the_answer_is_no_by_default(self):
        for answer in (b"\r", b"n\r", b"x\r"):
            rc, out = self.start([(self.MENU + " [1]: ", b"\r"), (self.ASK, answer)]); self.assertEqual(rc, 0, out)
            self.assertIn("Dry run of jobs.jsonl", out); self.assertIn("Not run. No session was opened.", out); self.assertNotIn(self.PASSWORD, out)
        self.assertEqual(self.opened(), 0); self.assertTrue(all("--dry-run" in a for a, _ in self.runs())); self.assertEqual(len(self.runs()), 3)
    def test_enter_never_picks_an_example(self):
        own = Path(self.d, "jobs.jsonl"); text = own.read_text(); self.ledger("floponce.db", (json.loads(text.splitlines()[0])["id"], "settled"))
        for body in (text, "{broken\n", None):                              # fully paid, broken, missing
            own.write_text(body) if body else own.unlink()
            rc, out = self.start([(self.MENU + ": ", b"\r"), (self.MENU + ": ", b"q\r")]); self.assertEqual(rc, 0, out); self.assertIn("Type a number from 1 to ", out)
            if body and "broken" in body: self.assertIn("Skipped jobs.jsonl: jobs.jsonl:1: not a line of JSON", out)
        self.assertEqual(self.runs(), [])
    def test_menu_shows_what_each_file_would_cost(self):
        self.ledger("batch.db", (self.ids("batch")[0], "settled"), (self.ids("batch")[1], "unknown")); Path(self.d, "probe.db").write_text("not a ledger")
        rc, out = self.start([(self.MENU, b"9\r"), (self.MENU, b"q\r")]); self.assertEqual(rc, 0)
        self.assertRegex(out, r"1  jobs\.jsonl +1 to run +up to 1 FLOP +\S"); self.assertRegex(out, r"2  batch +2 to run, 1 paid, 1 held +up to 2 FLOP +\S.* \+ 3 more")
        self.assertRegex(out, r"Skipped probe\.jsonl: can't read probe\.db \("); self.assertIn("Type a number from 1 to 4.", out); self.assertNotIn("probe ", out)
    def test_ctrl_c_and_ctrl_d_at_every_prompt(self):
        for key in (b"\x03", b"\x04"):
            for steps, args in (([(self.MENU, key)], ()), ([(self.ASK, key)], ("probe",)), ([(self.ASK, b"y\r"), (self.PASSWORD, key)], ("probe",))):
                rc, out = self.start(steps, *args); self.assertEqual(rc, 130, out); self.assertIn("Stopped. No session was opened.", out); self.assertNotIn("Traceback", out)
        self.assertEqual(self.opened(), 0)
    def test_ctrl_c_during_a_session_lets_floponce_hold_the_line(self):
        rc, out = self.start([(self.ASK, b"y\r"), ("in session on", b"\x03")], "probe", FAKE_MODE="sleep", FLOP_PW=PW)
        self.assertEqual(rc, 130, out); self.assertNotIn("Traceback", out); self.assertIn("--db probe.db resolve " + self.ids("probe")[0] + " --retry", out)
        c = sqlite3.connect(os.path.join(self.d, "probe.db")); self.assertEqual(c.execute("SELECT state FROM attempts").fetchall(), [("opening",)])
        self.assertEqual(c.execute("SELECT phase FROM run_status").fetchone(), ("stopped",)); c.close()      # it ended by itself and wasn't killed
        self.assertNotIn(PW, out); self.assertNotIn(self.PASSWORD, out)
    def test_dry_run_stops_there(self):
        rc, out = self.start([], "unattended", "--dry-run"); self.assertEqual(rc, 0, out); self.assertEqual(out.count("DRY "), 2)
        self.assertNotIn("Run it now", out); self.assertEqual((self.opened(), len(self.runs())), (0, 1))
        self.start([(self.MENU, b"\r")], "--dry-run"); self.assertEqual((self.opened(), len(self.runs())), (0, 2))

    # ---------- limits ----------
    def test_limits_by_ledger(self):
        ids = self.ids("batch"); f = "examples/batch.jsonl"
        self.assertEqual(self.look(f), [4, 0, 0, 0, 4, 1, 4])               # fresh: [to run, paid, held, too long, cap, tries, FLOP]
        self.assertFalse(os.path.exists(os.path.join(self.d, "batch.db")))  # looking creates nothing
        self.ledger("batch.db", (ids[0], "failed"), (ids[1], "noffer"), (ids[0], "settled"), (ids[1], "failed"), (ids[1], "failed"), ("gone", "settled"))
        self.assertEqual(self.look(f), [3, 1, 0, 0, 8, 3, 3])               # partly paid: 5 opened before, 2 tries on one open line; a refused open is neither
        self.ledger("batch.db", (ids[2], "opening"), (ids[3], "unknown")); self.assertEqual(self.look(f), [1, 1, 2, 0, 8, 3, 1])      # held lines don't run
        self.ledger("batch.db", *[(i, "settled") for i in ids[1:]]); self.assertEqual(self.look(f)[:3] + self.look(f)[-1:], [0, 4, 0, 0])
        rc, out = self.start([], "batch"); self.assertEqual((rc, self.runs()), (0, [])); self.assertIn("batch: nothing to run.", out)
    def test_one_start_never_opens_more_than_it_said(self):
        self.env["TEST_ARGS"] = json.dumps(json.loads(self.env["TEST_ARGS"]) + ["--per-miner", "99"])     # the picks are random: with the limit of 3, two full miners can end a run early
        for n, ledger in ((4, 4), (4, 8)):                                  # every session fails: no more than one per line, and the next start may try again
            rc, out = self.start([(self.ASK, b"y\r")], "batch", FAKE_MODE="fail", FLOP_PW=PW); self.assertEqual(self.opened(), ledger, out); self.assertIn(f"Up to {n} FLOP", out)
        with open(os.path.join(self.d, "jobs.jsonl"), "w") as f: [f.write(json.dumps({"id": f"mine-{i}", "prompt": "Summarise: " + "text " * 50}) + "\n") for i in range(3)]
        rc, out = self.start([(self.ASK, b"y\r")], "jobs.jsonl", FLOP_PW=PW); self.assertEqual(self.opened(), 11, out); self.assertIn("Up to 3 FLOP", out)
        self.assertEqual({a[a.index("--max-flop") + 1] for a, _ in self.runs()}, {"1"})
    def test_the_docs_state_the_real_limits(self):
        readme, ref, ex = (" ".join(Path(ROOT, *f).read_text().split()) for f in (("README.md",), ("docs", "REFERENCE.md"), ("examples", "README.md")))
        for name in ("batch", "miner", "probe", "unattended"):              # "one session less than the limits below"
            x = self.look(f"examples/{name}.jsonl"); self.assertEqual((x[4], x[6]), (len(self.ids(name)),) * 2)
            self.assertRegex(ex, rf"\(#{name}\) \|[^|]+\| {x[6] + 1} FLOP \|")
        self.assertIn("as many sessions as your file has unpaid lines, with up to 1 testnet FLOP of escrow each", readme); self.assertIn("| Escrow per session | up to 1 FLOP (`--max-flop`) | up to 2 FLOP (`--max-flop`) |", ref)
        src = Path(base.TOOL).read_text(); default = lambda o: re.search(rf'add_argument\("{o}", type=\w+, default=([\d.]+)', src).group(1)
        self.assertEqual([float(default(o)) for o in ("--cap", "--max-flop", "--tries")], [20, 2, 3]); self.assertIn("(sessions, 20 by default) and `--max-flop` (FLOP per session, 2 by default)", readme)
    def test_held_lines_stay_held(self):
        i = self.ids("unattended")[0]; self.ledger("unattended.db", *[(x, "unknown") for x in self.ids("unattended")])
        rc, out = self.start([], "unattended"); self.assertEqual((rc, self.runs(), self.opened()), (0, [], 0)); self.assertIn("Held, so that nothing is paid twice", out); (asked, *_), = self.runs("check"); self.assertEqual(asked[asked.index("--registry") + 1], "work.db")      # once, about this ledger
        cmd = next(l for l in out.splitlines() if "Or decide: " in l).split(": ", 1)[1].split("   (")[0]; self.assertIn("--registry work.db", cmd)
        p = subprocess.run([sys.executable, *shlex.split(cmd)[1:]], cwd=self.d, env=self.env, capture_output=True, text=True); self.assertIn(f"1 attempt(s) of {i} marked settled", p.stdout)
    def test_an_unreadable_ledger_never_runs(self):
        for name, db in (("batch", "batch.db"), ("jobs.jsonl", "floponce.db"), ("unattended", "work.db")):
            Path(self.d, db).write_text("not a ledger " * 50); rc, out = self.start([], name); self.assertEqual(rc, 1); self.assertIn(f"Not running: can't read {db}", out)
            self.assertNotIn("Traceback", out); self.assertEqual(Path(self.d, db).read_text(), "not a ledger " * 50)
        self.assertEqual(self.runs(), [])
    def test_lines_with_a_key_use_the_shared_list_of_paid_work(self):
        self.assertEqual(self.start([(self.ASK, b"y\r")], "unattended", FLOP_PW=PW)[0], 0); self.assertEqual(self.opened(), 2)
        self.assertTrue(all(a[a.index("--registry") + 1] == "work.db" for a, _ in self.runs()))
        lines = [json.loads(l) for l in Path(self.d, "examples", "unattended.jsonl").read_text().splitlines()]; copy = os.path.join(self.d, "again.jsonl")
        with open(copy, "w") as f: [f.write(json.dumps(dict(j, id=j["id"] + "-new")) + "\n") for j in lines]
        self.assertEqual(self.look("again.jsonl")[:3], [0, 2, 0])           # new ids in another ledger, but the keys are paid
        self.start([(self.ASK, b"\r")], "batch"); self.assertNotIn("--registry", self.runs()[-1][0])
    def test_too_long_lines_are_the_ones_floponce_skips(self):
        sizes = (7900, 8000, 15800, 15900, 19700, 19900, 26000)                   # around its two limits: prompt <= 4 x max_tokens, and 240,000 G_n
        with open(os.path.join(self.d, "jobs.jsonl"), "w") as f: [f.write(json.dumps({"id": f"n{n}-{m}", "prompt": "x" * n, "max_tokens": m}) + "\n") for n in sizes for m in (600, 1200, 2000)]
        got = self.look("jobs.jsonl"); self.start([], "jobs.jsonl", "--dry-run"); c = sqlite3.connect(os.path.join(self.d, "floponce.db"))
        verdicts = [x["guard"] for x in json.loads(c.execute("SELECT lines FROM run_status").fetchone()[0])]; c.close()
        self.assertEqual(got[3], sum(v is not None for v in verdicts)); self.assertEqual(got[0], verdicts.count(None)); self.assertTrue(0 < got[3] < len(verdicts))

    # ---------- what it needs ----------
    def test_missing_wallet(self):
        self.wallet.unlink(); before = sorted(os.listdir(self.d)); readme = Path(ROOT, "README.md").read_text()
        for args in ((), ("batch",), ("batch", "--dry-run")):
            rc, out = self.start([], *args); self.assertEqual(rc, 1); self.assertIn("There is no my-testnet-wallet.json", out)
            cmds = [l.strip() for l in out.splitlines() if l.startswith("  ")]; self.assertEqual(len(cmds), 3)
            for c in cmds: self.assertIn("\n" + c + "\n", readme)           # the README's own commands
        self.assertEqual(sorted(os.listdir(self.d)), before); self.assertEqual(self.runs(), [])
    def test_without_a_terminal_it_prints_the_command(self):
        p = self.piped("batch"); self.assertEqual((p.returncode, self.runs()), (2, [])); self.assertIn("needs a terminal", p.stderr); self.assertEqual(len(p.stdout.splitlines()), 1)
        self.assertEqual(p.stdout.strip(), "python3 floponce.py --db batch.db run examples/batch.jsonl --keystore my-testnet-wallet.json --password-env FLOP_PW --max-flop 1 --cap 4 --tries 1")
        self.assertIn(" run jobs.jsonl ", self.piped().stdout); self.assertTrue(self.piped("--dry-run").stdout.endswith(" --dry-run\n")); self.assertEqual(self.runs(), [])
        subprocess.run([sys.executable, *shlex.split(p.stdout)[1:]], cwd=self.d, env=self.env, capture_output=True, check=True); self.assertEqual(self.opened(), 4)      # and it works
        self.assertEqual(self.piped("nope").returncode, 1); self.assertIn("Examples: batch, miner, probe, unattended.", self.piped("nope").stderr)
    def test_your_own_miners_are_never_paid(self):
        rc, out = self.start([(self.ASK, b"\r")], "miner"); self.assertEqual(out.count("Do you run miners?"), 1); self.assertNotIn("--exclude", self.runs()[-1][0])
        Path(self.d, "examples", "my-miners.txt").write_text("".join(f"5Miner{i}\n" for i in range(4)))       # leaves one offer, fewer than --min-pool
        rc, out = self.start([(self.ASK, b"y\r")], "miner", FLOP_PW=PW); self.assertNotIn("Do you run miners?", out); self.assertEqual(self.opened(), 0)
        self.assertTrue(all(a[a.index("--exclude") + 1] == "examples/my-miners.txt" for a, _ in self.runs()[-2:]))
    def test_without_node_nothing_starts(self):
        rc, out = self.start([], "probe", PATH=os.path.join(self.t, "none")); self.assertEqual((rc, self.runs()), (1, [])); self.assertIn("Node.js 22", out)
    def test_windows_gets_an_explanation(self):
        p = subprocess.run([sys.executable, "-c", "import sys, runpy; sys.modules['fcntl'] = None; sys.path.insert(0, '.'); runpy.run_path('start.py', run_name='__main__')"],
                           cwd=self.d, env=self.env, capture_output=True, text=True); self.assertEqual(p.returncode, 1); self.assertIn("WSL", p.stderr); self.assertNotIn("Traceback", p.stderr)
    def test_works_from_another_folder(self):
        rc, out = talk([sys.executable, os.path.join(self.d, "start.py")], [(self.MENU, b"probe\r"), (self.ASK, b"y\r")], self.t, dict(self.env, FLOP_PW=PW)); self.assertEqual(rc, 0, out)
        self.assertEqual(self.opened(), 1); self.assertTrue(os.path.exists(os.path.join(self.d, "probe.db"))); self.assertEqual(sorted(os.listdir(self.t)), ["argv", "bin", "calls", "fakecli"])

class Docs(unittest.TestCase):
    """The README lists every command and every option with its default: as the two parsers have them, in their order, and nothing else."""
    def parser(self, main):
        seen = []
        def stop(ap, *a, **k): seen.append(ap); raise StopIteration
        with mock.patch.object(argparse.ArgumentParser, "parse_args", stop), mock.patch.object(sys, "argv", ["x", "status"]), self.assertRaises(StopIteration): main()
        return seen[0]
    def in_the_code(self, indexers, name, ap, top=None):
        """{"run JOBS": {"--cap": (takes a value, "`20`", choices)}} for one parser and the commands under it."""
        either = [a for g in ap._mutually_exclusive_groups if g.required for a in g._group_actions]; options, found = {}, {}
        for a in ap._actions:
            if isinstance(a, argparse._SubParsersAction):
                for cmd, sub in a.choices.items(): found |= self.in_the_code(indexers, f"{name} {cmd}", sub, ap)
            elif not a.option_strings: name += f" [{a.dest.upper()}]" if a.nargs == "?" else f" {a.dest.upper()}"
            elif not isinstance(a, argparse._HelpAction):
                d = top.get_default(a.dest) if a.default is argparse.SUPPRESS else a.default
                says = "required" if a.required or a in either else "off" if a.nargs == 0 else ", ".join(f"`{x}`" for x in indexers) if a.dest == "indexer" else "none" if d is None else f"`{d:g}`" if isinstance(d, (int, float)) else f"`{d}`"
                options[a.option_strings[0]] = (a.nargs != 0, says, tuple(a.choices or ()))
        return {name: options} | found
    def test_the_readme_lists_every_command_and_option(self):
        with mock.patch.object(sys, "path", [str(ROOT), *sys.path]): import floponce, start
        code = self.in_the_code(floponce.DEFAULT_INDEXERS, "start.py", self.parser(start.main)) | self.in_the_code(floponce.DEFAULT_INDEXERS, "floponce.py", self.parser(floponce.main))
        text = Path(ROOT, "README.md").read_text().split("## Commands and options\n")[1].split("\n## ")[0]; table, lists = text.split("<details>"); docs, at = {}, None
        self.assertEqual(sorted(re.findall(r"(?m)^\| `([^`]+)` \| .+\. \|$", table)), sorted(set(code) - {"floponce.py"}))
        for l in lists.splitlines():
            if m := re.match(r"\*\*`([^`]+)`\*\*", l): at = docs.setdefault(m[1], {})
            elif l.startswith("| `"):
                m = re.fullmatch(r"\| `(--[a-z-]+)( [A-Z]+)?` \| (.+?) \| ([^|]+\.) \|", l); self.assertTrue(m, l); self.assertNotIn(m[1], at, l)
                at[m[1]] = (bool(m[2]), m[3], code[list(docs)[-1]].get(m[1], (0, 0, ()))[2]); [self.assertIn(f"`{x}`", m[4], l) for x in at[m[1]][2]]
        self.assertEqual(sorted(docs), sorted(code))
        for name in code: self.assertEqual(list(docs[name].items()), list(code[name].items()), name)
        self.assertGreater(sum(map(len, code.values())), 50)

if __name__ == "__main__": unittest.main()
