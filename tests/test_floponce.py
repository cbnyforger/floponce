"""Offline tests: a fake CLI and a fake indexer, no wallet, no network. Run: python3 -m unittest discover tests"""
import hashlib, http.server, importlib.util, io, json, os, re, sqlite3, subprocess, sys, tempfile, threading, time, unittest, unittest.mock
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__)); TOOL = os.environ.get("FLOPONCE_TOOL") or os.path.join(HERE, "..", "floponce.py")
GOLDEN = os.path.join(HERE, "golden_run.txt")    # what floponce 0.1 printed for the scenarios in test_run_output_unchanged
OFFERS = {"offers": [{"offer": {"miner": f"5Miner{i}", "minEscrow": str(10 ** 18), "maxDuration": 3600}, "model_slug": "qwen/qwen3-14b",
                      "endpoint": f"https://m{i}.example"} for i in range(5)]}

def load_tool():
    spec = importlib.util.spec_from_file_location("floponce", TOOL); m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m); return m
try: import rich; HAVE_RICH = True
except ImportError: HAVE_RICH = False

def on_pty(cmd, keys=b"", delay=1.5, cwd=None, env=None, timeout=30, when=None):
    """Run cmd with stdin/stdout/stderr on a 100x40 pseudo-terminal; type `keys` after `delay` s, or once when() is true.
    -> (returncode, output)."""
    import fcntl, pty, select, struct, termios
    m, sl = pty.openpty(); fcntl.ioctl(sl, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 100, 0, 0))
    def ctty(): os.setsid(); fcntl.ioctl(0, termios.TIOCSCTTY, 0)      # the pty becomes the controlling terminal: Ctrl-C is SIGINT
    p = subprocess.Popen(cmd, stdin=sl, stdout=sl, stderr=sl, cwd=cwd, env=dict(env or os.environ, TERM="xterm"), close_fds=True,
                         preexec_fn=ctty); os.close(sl)
    out, t0, sent = b"", time.time(), not keys
    while time.time() - t0 < timeout:
        if not sent and (when() if when else time.time() - t0 > delay): os.write(m, keys); sent = True
        if select.select([m], [], [], 0.1)[0]:
            try: d = os.read(m, 65536)
            except OSError: d = b""
            out += d
            if d: continue
        if p.poll() is not None: break
    else:
        p.kill()
    os.close(m); return p.wait(), re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", out.decode(errors="replace"))    # without SGR/cursor codes

LEADER = """import os, signal, subprocess, sys
for x in (signal.SIGINT, signal.SIGQUIT): signal.signal(x, lambda *_: None)
p = subprocess.Popen(sys.argv[2:], close_fds=True); f = os.fdopen(int(sys.argv[1]), "w"); print(p.pid, file=f, flush=True); print(p.wait(), file=f, flush=True)
while True: signal.pause()"""
class Term:
    """A command on a 100x60 pseudo-terminal, which a test can read, type into and signal while it runs. Like a shell, its parent outlives it,
    so the settings that it leaves the terminal with can be read."""
    def __init__(self, cmd, env=None, **io_):
        import fcntl, pty, struct, termios
        self.m, self.sl = pty.openpty(); fcntl.ioctl(self.sl, termios.TIOCSWINSZ, struct.pack("HHHH", 60, 100, 0, 0)); self.before = self.settings(); r, w = os.pipe()
        def ctty(): os.setsid(); fcntl.ioctl(2, termios.TIOCSCTTY, 0)
        self.shell = subprocess.Popen([sys.executable, "-c", LEADER, str(w), *cmd], **dict(dict(stdin=self.sl, stdout=self.sl, stderr=self.sl), **io_),
                                      env=dict(env or os.environ, TERM="xterm"), preexec_fn=ctty, pass_fds=(w,)); os.close(w)
        self.info = os.fdopen(r); self.pid = int(self.info.readline()); self.raw, self.at = b"", 0
    def settings(self):
        import termios; x = termios.tcgetattr(self.sl); x[3] &= ~termios.PENDIN; return x      # PENDIN: the system's own note, not a setting
    def cbreak(self): import termios; return not self.settings()[3] & (termios.ICANON | termios.ECHO) and bool(self.settings()[3] & termios.ISIG)
    def text(self): return re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", self.raw[self.at:].decode(errors="replace"))      # since the last type()
    def read(self, t=0.05):
        import select
        while select.select([self.m], [], [], t)[0]: self.raw += os.read(self.m, 65536); t = 0
    def until(self, what, timeout=20):
        """Read until the text since the last type() matches, or a function returns true."""
        t0 = time.time()
        while not (what() if callable(what) else re.search(what, self.text())):
            self.read()
            if time.time() - t0 > timeout: self.close(); raise AssertionError(f"never saw {what!r} in ...{self.text()[-3000:]}")
        return self.text()
    def type(self, keys): self.read(); self.at = len(self.raw); os.write(self.m, keys)
    def kill(self, sig): os.kill(self.pid, sig)
    def close(self):
        import signal
        try: self.kill(signal.SIGKILL)
        except ProcessLookupError: pass
        self.shell.kill(); self.shell.wait(); [os.close(f) for f in (self.m, self.sl)]; self.info.close()
    def end(self, timeout=20):
        """-> (the command's exit code, the terminal's settings after it)"""
        import select
        self.until(lambda: select.select([self.info], [], [], 0)[0], timeout); rc = int(self.info.readline()); self.read(); after = self.settings(); self.close()
        return rc, after

class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        b = json.dumps(OFFERS).encode(); self.send_response(200); self.send_header("Content-Type", "application/json"); self.end_headers(); self.wfile.write(b)
    def log_message(self, *a): pass

FAKE = r'''#!/usr/bin/env python3
import json, os, sys
a = sys.argv; m = a[a.index("--miner") + 1]; mode = os.environ.get("FAKE_MODE", "ok")
with open(os.environ["FAKE_LOG"], "a") as f: f.write(m + "\n")
if mode == "ok": print(json.dumps({"reply": "A summary. " * 200, "channel": "0xabc", "settle_tx": "0xdef", "miner": m, "completion_tokens": 812,
                                   "finish_reason": "stop", "cooperative": True, "verified_turns": 1}))
elif mode == "short": print(json.dumps({"reply": "Too short.", "channel": "0xabc", "settle_tx": "0xdef"}))
elif mode == "sleep": import time; time.sleep(60)
elif mode == "nooffer": print("no live signed offer matches"); sys.exit(5)
elif mode == "unknown": print(json.dumps({"error": "timeout", "channel": "0x123"})); sys.exit(1)
elif mode == "fail": print(json.dumps({"error": "boom"})); sys.exit(1)
elif mode == "errchannel": print(json.dumps({"ok": False, "code": "SESSION_FAILED", "message": "direct session failed; on-chain recovery failed",
                                             "channel": "0x" + "9" * 64}, indent=2), file=sys.stderr); sys.exit(1)      # how the real CLI reports it
elif mode == "errtext": print("warning: {odd\nfatal: recovery failed (channel 0x" + "8" * 64 + ")", file=sys.stderr); sys.exit(1)
elif mode == "errnooffer": print(json.dumps({"ok": False, "message": "no live signed offer matches the miner"}, indent=2), file=sys.stderr); sys.exit(1)
elif mode == "fee": print(json.dumps({"ok": False, "code": "SESSION_FAILED", "message": "direct session open refused: chain fee multiplier 84.5"})); sys.exit(1)
'''

class T(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = http.server.HTTPServer(("127.0.0.1", 0), H); threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.ix = f"http://127.0.0.1:{cls.srv.server_port}"
    def setUp(self):
        self.d = tempfile.mkdtemp(); self.db = os.path.join(self.d, "l.db"); self.log = os.path.join(self.d, "calls")
        self.cli = os.path.join(self.d, "fakecli"); open(self.cli, "w").close(); __import__("pathlib").Path(self.cli).write_text(FAKE); os.chmod(self.cli, 0o755)
        self.jobs = os.path.join(self.d, "jobs.jsonl")
        with open(self.jobs, "w") as f:
            for i in range(3): f.write(json.dumps({"id": f"l{i}", "prompt": "Summarise: " + "text " * 100}) + "\n")
    def run_tool(self, mode="ok", *extra):
        env = dict(os.environ, FAKE_MODE=mode, FAKE_LOG=self.log)
        return subprocess.run([sys.executable, TOOL, "--db", self.db, "run", self.jobs, "--keystore", "k.json", "--cli", self.cli,
                               "--indexer", self.ix, "--rpc", "http://127.0.0.1:9", "--gap", "0", "--wait", "0", "--max-waits", "0", *extra], env=env, capture_output=True, text=True)
    def calls(self): return __import__("pathlib").Path(self.log).read_text().split() if os.path.exists(self.log) else []
    def states(self): return sqlite3.connect(self.db).execute("SELECT line, state FROM attempts ORDER BY id").fetchall()

    def test_paid_once_across_runs(self):
        self.run_tool(); self.run_tool()
        self.assertEqual(len(self.calls()), 3)                       # second run opens nothing
        self.assertEqual({s for _, s in self.states()}, {"settled"})
    def test_examples_run_as_documented(self):
        root = os.path.dirname(TOOL); text = __import__("pathlib").Path(root, "examples", "README.md").read_text()
        cmds = [l.split() for l in text.splitlines() if l.startswith("python3 floponce.py") and " run " in l]
        self.assertEqual(len(cmds), 4); ids = []
        with open(os.path.join(self.d, "mine.txt"), "w") as f: f.write("# none\n")
        for c in cmds:
            self.assertEqual(c[-1], "--dry-run"); jobs = c[c.index("run") + 1]; cap = int(c[c.index("--cap") + 1])
            with open(os.path.join(root, jobs)) as f: lines = [json.loads(l) for l in f]
            ids += [j["id"] for j in lines]; self.assertEqual(cap, len(lines) + 1)
            self.assertIn(f"| {cap * int(c[c.index('--max-flop') + 1])} FLOP |", text)
            args = [os.path.join(root, x) if x == jobs else os.path.join(self.d, "mine.txt") if x.endswith("my-miners.txt") else x for x in c[2:-1]]
            fake = ["--cli", self.cli, "--indexer", self.ix, "--rpc", "http://127.0.0.1:9", "--gap", "0", "--wait", "0", "--max-waits", "0", "--max-flop", "9"]
            env = dict(os.environ, FAKE_MODE="ok", FAKE_LOG=self.log); before = len(self.calls())
            for extra, opened in ((["--dry-run"], 0), ([], len(lines)), ([], 0)):      # a dry run, a real one, and the same again
                p = subprocess.run([sys.executable, TOOL, *args, *fake, *extra], cwd=self.d, env=env, capture_output=True, text=True)
                self.assertEqual(p.returncode, 0, p.stderr); self.assertEqual(len(self.calls()) - before, opened, (jobs, extra, p.stdout)); before = len(self.calls())
        self.assertEqual(len(ids), len(set(ids)))
    def test_bug_report(self):
        script = os.path.join(os.path.dirname(TOOL), "examples", "bug_report.py"); self.run_tool("errchannel"); self.run_tool("ok")
        before = open(self.db, "rb").read()
        p = subprocess.run([sys.executable, script, self.db], capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stderr); self.assertIn("held: outcome unknown", p.stdout); self.assertIn("0x" + "9" * 64, p.stdout)
        for private in ("Summarise:", "A summary.", self.d): self.assertNotIn(private, p.stdout)
        self.assertEqual(open(self.db, "rb").read(), before); self.assertNotEqual(subprocess.run([sys.executable, script, self.db + "x"], capture_output=True).returncode, 0)
    def test_unknown_is_held(self):
        self.run_tool("unknown"); self.run_tool("ok")
        self.assertEqual(len(self.calls()), 3)                       # held lines are never reopened
        self.assertTrue(all(s == "unknown" for _, s in self.states()))
    def test_a_channel_named_on_stderr_is_held_not_retried(self):
        for mode, digit in (("errchannel", "9"), ("errtext", "8")):
            [os.remove(f) for f in (self.db, self.db + "-wal", self.db + "-shm", self.log) if os.path.exists(f)]; self.one_line()
            self.run_tool(mode, "--tries", "3"); self.run_tool("ok"); self.assertEqual(len(self.calls()), 1, mode)      # never opened again
            self.assertEqual(sqlite3.connect(self.db).execute("SELECT state, channel FROM attempts").fetchall(), [("unknown", "0x" + digit * 64)])
        [os.remove(f) for f in (self.db, self.db + "-wal", self.db + "-shm") if os.path.exists(f)]; self.run_tool("errnooffer", "--max-misses", "1")
        self.assertEqual(sqlite3.connect(self.db).execute("SELECT state, detail FROM attempts").fetchone(), ("noffer", "no live signed offer matches the miner"))
    def test_fail_retries_on_other_miners(self):
        self.run_tool("fail", "--tries", "3")
        per = {}
        for l, s in self.states(): per.setdefault(l, 0); per[l] += 1
        self.assertEqual(per, {"l0": 3, "l1": 3, "l2": 3})
        calls = self.calls()
        self.assertEqual(len(set(calls[:3])), 3)                     # each retry of a line on a new miner
    def test_crash_after_open_holds_the_line(self):
        self.run_tool("fail", "--tries", "1", "--cap", "1")         # creates the ledger, one failed attempt on l0
        c = sqlite3.connect(self.db); c.execute("INSERT INTO attempts(line, ts, miner, state) VALUES('l1', 0, '5MinerX', 'opening')"); c.commit(); c.close()
        open(self.log, "w").close(); self.run_tool("ok", "--cap", "10")
        self.assertNotIn(("l1", "settled"), self.states())          # the interrupted line is held, never reopened
        self.assertIn(("l2", "settled"), self.states())
    def test_second_run_refused_while_locked(self):
        import fcntl
        self.run_tool("ok", "--cap", "0"); f = open(self.db + ".lock", "w"); fcntl.flock(f, fcntl.LOCK_EX)
        out = self.run_tool(); f.close(); self.assertIn("another floponce run", out.stderr); self.assertEqual(self.calls(), [])
    def test_fee_refusal_is_not_a_try(self):
        self.run_tool("fee", "--tries", "1", "--cap", "1", "--max-misses", "3")   # every open refused on fees: nothing counts
        self.assertTrue(all(s == "noffer" for _, s in self.states()))
        self.run_tool("ok", "--cap", "1"); self.assertIn(("l0", "settled"), self.states())
    def test_registry_pays_work_once_across_ledgers(self):
        reg = os.path.join(self.d, "work.db")
        with open(self.jobs, "w") as f: f.write(json.dumps({"id": "a1", "key": "gh:x#1", "prompt": "Summarise: " + "text " * 100}) + "\n")
        self.run_tool("ok", "--registry", reg)
        with open(self.jobs, "w") as f: f.write(json.dumps({"id": "renamed", "key": "gh:x#1", "prompt": "Summarise: " + "text " * 100}) + "\n")
        other = os.path.join(self.d, "other.db"); env = dict(os.environ, FAKE_MODE="ok", FAKE_LOG=self.log)
        subprocess.run([sys.executable, TOOL, "--db", other, "run", self.jobs, "--keystore", "k.json", "--cli", self.cli, "--indexer", self.ix,
                        "--rpc", "http://127.0.0.1:9", "--gap", "0", "--wait", "0", "--max-waits", "0", "--registry", reg], env=env, capture_output=True)
        self.assertEqual(len(self.calls()), 1)                       # same key, new id, new ledger: not paid again
    def test_registry_frees_key_when_nothing_paid(self):
        reg = os.path.join(self.d, "work.db")
        with open(self.jobs, "w") as f: f.write(json.dumps({"id": "a1", "key": "gh:x#2", "prompt": "Summarise: " + "text " * 100}) + "\n")
        self.run_tool("fail", "--registry", reg, "--tries", "1")
        self.assertEqual(sqlite3.connect(reg).execute("SELECT count(*) FROM work").fetchone()[0], 0)
    def test_registry_frees_key_when_the_open_is_not_recorded(self):
        reg = os.path.join(self.d, "work.db")
        with open(self.jobs, "w") as f: f.write(json.dumps({"id": "a1", "key": "gh:x#3", "prompt": "Summarise: " + "text " * 100}) + "\n")
        self.run_tool("ok", "--cap", "0")                            # creates the ledger
        c = sqlite3.connect(self.db); c.execute("CREATE TRIGGER boom BEFORE INSERT ON attempts BEGIN SELECT RAISE(ABORT, 'disk full'); END"); c.close()
        out = self.run_tool("ok", "--registry", reg)
        self.assertNotEqual(out.returncode, 0); self.assertIn("disk full", out.stderr); self.assertEqual(self.calls(), [])
        self.assertEqual(sqlite3.connect(reg).execute("SELECT count(*) FROM work").fetchone()[0], 0)   # nothing paid: key free again
    def test_cap(self):
        self.run_tool("ok", "--cap", "2"); self.assertEqual(len(self.calls()), 2)
    def test_guard_blocks_prefill_heavy(self):
        with open(self.jobs, "w") as f: f.write(json.dumps({"id": "big", "prompt": "x" * 40000, "max_tokens": 200}) + "\n")
        out = self.run_tool(); self.assertIn("skip big", out.stdout); self.assertEqual(self.calls(), [])
    def test_exclude(self):
        ex = os.path.join(self.d, "ex.txt"); open(ex, "w").write("\n".join(f"5Miner{i}" for i in range(5)))
        self.run_tool("ok", "--exclude", ex, "--min-pool", "1"); self.assertEqual(self.calls(), [])

    # ---------- ledger columns and the run_status row (what `watch` reads) ----------
    def status_row(self):
        c = sqlite3.connect(self.db); c.row_factory = sqlite3.Row; return dict(c.execute("SELECT * FROM run_status WHERE id=1").fetchone())
    def one_line(self, prompt="Summarise: " + "text " * 100):
        with open(self.jobs, "w") as f: f.write(json.dumps({"id": "l0", "prompt": prompt}) + "\n")
    def test_old_ledger_migrates(self):
        c = sqlite3.connect(self.db); c.execute("""CREATE TABLE attempts(id INTEGER PRIMARY KEY, line TEXT, ts INTEGER, miner TEXT, model TEXT,
                 escrow REAL, indexer TEXT, state TEXT, channel TEXT, settle_tx TEXT, reply TEXT, detail TEXT, prompt_chars INTEGER)""")
        c.execute("INSERT INTO attempts(line, ts, miner, state, escrow) VALUES('old', 1, '5MinerX', 'settled', 1.0)"); c.commit(); c.close()
        for _ in range(2):                                           # idempotent
            p = subprocess.run([sys.executable, TOOL, "--db", self.db, "status"], capture_output=True, text=True); self.assertEqual(p.returncode, 0)
        c = sqlite3.connect(self.db); cols = {r[1] for r in c.execute("PRAGMA table_info(attempts)")}
        self.assertTrue({"end_ts", "completion_tokens", "finish_reason", "cooperative", "verified_turns", "planned_gn", "reply_note"} <= cols)
        self.assertEqual(c.execute("SELECT line, state, end_ts FROM attempts").fetchall(), [("old", "settled", None)])
        self.assertEqual(c.execute("SELECT count(*) FROM run_status").fetchone()[0], 0)
    def test_outcome_columns_land(self):
        self.one_line(); self.run_tool("ok")
        r = sqlite3.connect(self.db).execute("SELECT ts, end_ts, completion_tokens, finish_reason, cooperative, verified_turns, planned_gn, reply_note "
                                             "FROM attempts").fetchone()
        self.assertGreaterEqual(r[1], r[0]); self.assertEqual(r[2:6], (812, "stop", 1, 1))
        self.assertEqual(r[6], 30 * (__import__("math").ceil(len("Summarise: " + "text " * 100) / 3.3) + 1200)); self.assertIsNone(r[7])
        os.remove(self.db); self.run_tool("short")
        self.assertEqual(sqlite3.connect(self.db).execute("SELECT state, reply_note FROM attempts").fetchone(), ("settled", "reply too short (10 chars)"))
    def test_run_status_after_a_run(self):
        with open(self.jobs, "a") as f: f.write(json.dumps({"id": "big", "prompt": "x" * 40000, "max_tokens": 200}) + "\n")
        p = self.run_tool("ok", "--password-env", "FAKE_PW"); s = self.status_row()
        self.assertEqual((s["phase"], s["stop_reason"], s["model"], s["cap"], s["dry_run"]), ("stopped", "end of the job file", "qwen/qwen3-14b", 20, 0))
        self.assertGreater(s["pid"], 1); self.assertLessEqual(s["started_ts"], s["updated_ts"])
        lines = json.loads(s["lines"]); self.assertEqual([x["id"] for x in lines], ["l0", "l1", "l2", "big"])
        self.assertIsNone(lines[0]["guard"]); self.assertIn("G_n planned", lines[3]["guard"])
        dump = "\n".join(sqlite3.connect(self.db).iterdump())          # never a keystore path, password variable, jobs path or argv
        for secret in ("k.json", "FAKE_PW", self.jobs, "--keystore", self.cli): self.assertNotIn(secret, dump)
    def test_dry_run_writes_status_but_no_attempt(self):
        self.run_tool("ok", "--dry-run"); self.assertEqual(self.states(), [])
        s = self.status_row(); self.assertEqual((s["phase"], s["dry_run"]), ("stopped", 1)); self.assertIn("dry run: would open", s["note"])
    def test_refused_run_does_not_migrate(self):
        import fcntl
        c = sqlite3.connect(self.db); c.execute("CREATE TABLE attempts(id INTEGER PRIMARY KEY, line TEXT, ts INTEGER, miner TEXT, state TEXT)"); c.close()
        f = open(self.db + ".lock", "w"); fcntl.flock(f, fcntl.LOCK_EX); out = self.run_tool(); f.close()
        self.assertIn("another floponce run", out.stderr)
        self.assertEqual([r[0] for r in sqlite3.connect(self.db).execute("SELECT name FROM sqlite_master WHERE type='table'")], ["attempts"])
    def test_refused_run_leaves_status_alone(self):
        import fcntl
        self.run_tool("ok", "--cap", "0"); before = self.status_row(); f = open(self.db + ".lock", "w"); fcntl.flock(f, fcntl.LOCK_EX)
        out = self.run_tool(); f.close(); self.assertIn("another floponce run", out.stderr); self.assertEqual(self.status_row(), before)
    def start_sleeping_run(self, *extra):
        env = dict(os.environ, FAKE_MODE="sleep", FAKE_LOG=self.log)
        p = subprocess.Popen([sys.executable, TOOL, "--db", self.db, "run", self.jobs, "--keystore", "k.json", "--cli", self.cli, "--indexer", self.ix,
                              "--rpc", "http://127.0.0.1:9", "--gap", "0", *extra], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        for _ in range(200):
            try:
                if self.states() == [("l0", "opening")] and self.status_row()["phase"] == "in_session": return p
            except (sqlite3.Error, TypeError): pass                  # not created yet
            __import__("time").sleep(0.05)
        p.kill(); self.fail("the run never reached in_session")
    def test_ctrl_c_holds_the_line_and_records_the_stop(self):
        import signal
        p = self.start_sleeping_run(); p.send_signal(signal.SIGINT); out, err = p.communicate(timeout=20)
        self.assertEqual(p.returncode, 130); self.assertNotIn("Traceback", err)
        self.assertIn("floponce: interrupted (Ctrl-C); l0 is HELD until resolve", err)
        s = self.status_row(); self.assertEqual(s["phase"], "stopped"); self.assertEqual(s["stop_reason"], "interrupted (Ctrl-C); l0 is HELD until resolve")
        self.assertEqual(self.states(), [("l0", "opening")])          # held, not failed: a new run won't reopen it
    def test_kill_leaves_the_status_unstopped(self):
        p = self.start_sleeping_run(); p.kill(); p.communicate(timeout=20)
        self.assertEqual(self.status_row()["phase"], "in_session"); self.assertEqual(self.states(), [("l0", "opening")])

    # ---------- watch, run --live, bare command ----------
    def tool(self, *args, cwd=None):
        return subprocess.run([sys.executable, TOOL, *args], capture_output=True, text=True, cwd=cwd)
    def mixed_ledger(self):
        """3 settled, 1 held (interrupted), 1 skipped by a guard."""
        with open(self.jobs, "a") as f: f.write(json.dumps({"id": "big", "prompt": "x" * 40000, "max_tokens": 200}) + "\n")
        self.run_tool("ok", "--password-env", "FAKE_PW")
        c = sqlite3.connect(self.db); c.execute("INSERT INTO attempts(line, ts, miner, model, escrow, state) VALUES('l9', 1, '5MinerHeldFixture', 'qwen/qwen3-14b', 1.0, 'opening')")
        c.commit(); c.close()
    def ledger_bytes(self): return hashlib.sha256(Path(self.db).read_bytes()).hexdigest()
    def test_watch_without_a_terminal_prints_one_snapshot(self):
        self.mixed_ledger(); before = self.ledger_bytes()
        p = self.tool("watch", "--db", self.db); out = p.stdout
        self.assertEqual(p.returncode, 0); self.assertEqual(out.count("READ-ONLY: SPENDS NOTHING"), 1)
        for label in ("DONE: end of the job file", "3.0 FLOP", "SETTLED MAX is the offer minimum, not a receipt", "4/20 opened", "CAP counts failed and held lines",
                      "RECENT MINERS  one session at a time, not parallel lanes", "LOG  from the ledger", "reply accepted", "3 settled, 1 held",
                      "HELD: l9: a new run skips these lines until you resolve them", "skipped", "5MinerHe"):
            self.assertIn(label, out)
        for secret in ("k.json", "FAKE_PW", self.d, "5MinerHeldFixture", "\x1b["): self.assertNotIn(secret, out)
        self.assertEqual(self.ledger_bytes(), before); self.assertFalse(os.path.exists(self.db + ".lock") and os.path.getsize(self.db + ".lock"))
    def test_watch_opens_nothing_it_should_not(self):
        p = self.tool("watch", "--db", os.path.join(self.d, "none.db"))
        self.assertNotEqual(p.returncode, 0); self.assertIn("no ledger at", p.stderr); self.assertEqual(sorted(os.listdir(self.d)), ["fakecli", "jobs.jsonl"])
        self.one_line(); self.run_tool("ok"); os.remove(self.db + ".lock")
        self.tool("watch", "--db", self.db); self.tool("--db", self.db, "watch", "--once")
        self.assertFalse(os.path.exists(self.db + ".lock"))           # never touches the run lock
    def test_watch_reads_an_old_ledger_without_migrating_it(self):
        c = sqlite3.connect(self.db); c.execute("""CREATE TABLE attempts(id INTEGER PRIMARY KEY, line TEXT, ts INTEGER, miner TEXT, model TEXT,
                 escrow REAL, indexer TEXT, state TEXT, channel TEXT, settle_tx TEXT, reply TEXT, detail TEXT, prompt_chars INTEGER)""")
        c.execute("INSERT INTO attempts(line, ts, miner, model, state, escrow) VALUES('old', 1, '5MinerOld0', 'qwen/qwen3-14b', 'settled', 1.0)"); c.commit(); c.close()
        before = self.ledger_bytes(); p = self.tool("watch", "--db", self.db)
        self.assertEqual(p.returncode, 0); self.assertIn("no run status in this ledger", p.stdout); self.assertIn("no reply verdict recorded", p.stdout)
        self.assertEqual(self.ledger_bytes(), before)
        cols = {r[1] for r in sqlite3.connect(self.db).execute("PRAGMA table_info(attempts)")}; self.assertNotIn("end_ts", cols)
    def test_stale_run_is_the_loudest_line(self):
        p = self.start_sleeping_run(); p.kill(); p.communicate(timeout=20)
        out = self.tool("watch", "--db", self.db).stdout
        self.assertIn("STALE: the run (pid", out); self.assertIn("HELD: l0: a new run skips these lines until you resolve them", out)
    def test_watch_shows_a_live_session(self):
        p = self.start_sleeping_run()
        try: out = self.tool("watch", "--db", self.db).stdout
        finally: p.kill(); p.communicate(timeout=20)
        self.assertIn("LIVE (pid ok)", out); self.assertIn("l0 in session on 5Miner", out); self.assertIn("no progress until the CLI exits", out)
        self.assertIn("not settled yet", out); self.assertRegex(out, r"in session\s+1/3\s+5Miner\d")
        self.assertIn(" IN SESSION ", out); self.assertRegex(out, r"TIME USED: # (\. )+ +0%"); self.assertIn(" / 30:00 ", out)
    def test_bare_command(self):
        p = self.tool(cwd=self.d)                                     # no terminal: usage, exit 2, nothing created
        self.assertEqual(p.returncode, 2); self.assertIn("usage:", p.stderr); self.assertNotIn("floponce.db", os.listdir(self.d))
        rc, out = on_pty([sys.executable, TOOL], cwd=self.d)          # a terminal but no ledger: the same
        self.assertEqual(rc, 2); self.assertIn("usage:", out); self.assertNotIn("floponce.db", os.listdir(self.d))
        self.one_line(); self.run_tool("ok"); os.rename(self.db, os.path.join(self.d, "floponce.db"))
        rc, out = on_pty([sys.executable, TOOL], b"q", cwd=self.d)    # a terminal and a ledger: the read-only view, q quits
        self.assertEqual(rc, 0); self.assertIn("READ-ONLY: SPENDS NOTHING", out); self.assertRegex(out, r" q\s+quit")
        rc, out = on_pty([sys.executable, TOOL, "--db", os.path.join(self.d, "floponce.db")], b"\x03")   # Ctrl-C quits too
        self.assertEqual(rc, 0); self.assertIn("READ-ONLY", out)
    def test_run_live_without_a_terminal_changes_nothing(self):
        note = "floponce: --live needs a terminal; running without the live view\n"       # one line on stderr; stdout as before
        self.assertEqual(self.transcript(extra=("--live",), drop=note), Path(GOLDEN).read_text())
        self.assertEqual(self.run_tool("ok", "--live").stderr, note)
    def live_run(self, mode, *extra, keys=b"", when=None):
        return on_pty([sys.executable, TOOL, "--db", self.db, "run", self.jobs, "--keystore", "k.json", "--cli", self.cli, "--indexer", self.ix,
                       "--rpc", "http://127.0.0.1:9", "--gap", "0", "--live", *extra], keys, env=dict(os.environ, FAKE_MODE=mode, FAKE_LOG=self.log), when=when)
    def in_session(self):
        try: return self.status_row()["phase"] == "in_session"
        except (sqlite3.Error, TypeError): return False
    def test_run_live_in_a_terminal(self):
        for extra in (("--plain",), ()):                             # the stdlib view, then Rich if it is installed
            self.one_line(); [os.remove(f) for f in (self.db, self.db + "-wal", self.db + "-shm") if os.path.exists(f)]
            rc, out = self.live_run("ok", *extra)
            self.assertEqual(rc, 0); self.assertNotIn("l0: settled settled", out); self.assertNotIn("l0 -> ", out)       # the view says both
            self.assertRegex(out, r"l0\s+\S\s+settled"); self.assertIn("PAID RUN", out); self.assertNotIn("SPENDS NOTHING", out)
            self.assertIn("DONE: end of the job file", out); self.assertRegex(out, r"ctrl-c\s+stop the run")
            self.assertNotIn("k.json", out.split("l0 ->")[-1]); self.assertEqual(self.states(), [("l0", "settled")])
    def test_run_live_ctrl_c_holds_the_line(self):
        for extra in (("--plain",), ()):                             # the stdlib view, then Rich if it is installed
            self.one_line(); [os.remove(f) for f in (self.db, self.db + "-wal", self.db + "-shm") if os.path.exists(f)]
            rc, out = self.live_run("sleep", *extra, keys=b"\x03", when=self.in_session)
            self.assertEqual(rc, 130); self.assertNotIn("Traceback", out); self.assertIn("DONE: interrupted (Ctrl-C); l0 is HELD until resolve", out)
            self.assertEqual(self.states(), [("l0", "opening")]); self.assertEqual(self.status_row()["phase"], "stopped")

    # ---------- --wallet-lock: one wallet shared with other tools ----------
    def waiting(self):
        try: return self.status_row()["phase"] == "waiting_wallet"
        except (sqlite3.Error, TypeError): return False
    def test_wallet_lock_waits_in_the_live_view_then_runs_and_frees_it(self):
        lock = os.path.join(self.d, "w.lock")
        for extra in (("--plain",), ()):                             # the stdlib view, then Rich if it is installed
            self.one_line(); [os.remove(f) for f in (self.db, self.db + "-wal", self.db + "-shm", self.log) if os.path.exists(f)]
            os.mkdir(lock); seen = []
            def free():
                for _ in range(200):
                    if self.waiting(): break
                    time.sleep(0.05)
                time.sleep(1.5); seen.append(self.calls()); os.rmdir(lock)      # the view redraws once a second
            t = threading.Thread(target=free); t.start(); rc, out = self.live_run("ok", "--wallet-lock", lock, *extra); t.join()
            self.assertEqual((rc, seen), (0, [[]])); self.assertEqual(self.states(), [("l0", "settled")])      # nothing opened while it waited
            self.assertRegex(out, r"WAITING: another program is using this wallet; starts when it finishes \((◷ )?0:0\d\) -*─*[+╮]"); self.assertRegex(out, r"l0\s+\S\s+waiting"); self.assertNotIn("w.lock", out)
            self.assertFalse(os.path.exists(lock))
    def test_the_wallet_wait_is_printed_only_without_the_live_view(self):
        line = r"\d\d:\d\d:\d\d the wallet is in use by another program; waiting up to 0:03"; lock = os.path.join(self.d, "w.lock"); os.mkdir(lock); self.one_line()
        wait = ("--wallet-lock", lock, "--wait", "3", "--max-waits", "1")
        for extra in ((), ("--live",)): self.assertRegex(self.run_tool("ok", *wait, *extra).stdout, line)      # no terminal: the only notice, also with --live
        rc, out = on_pty([sys.executable, TOOL, "--db", self.db, "run", self.jobs, "--keystore", "k.json", "--cli", self.cli, "--indexer", self.ix, "--rpc",
                          "http://127.0.0.1:9", *wait], env=dict(os.environ, FAKE_MODE="ok", FAKE_LOG=self.log))
        self.assertEqual(rc, 0); self.assertRegex(out, line); self.assertNotIn("WAITING", out)                # a terminal without --live
        for extra in (("--plain",), ()):                             # the stdlib view, then Rich if it is installed
            rc, out = self.live_run("ok", *wait, *extra)
            self.assertEqual(rc, 0); self.assertNotIn("waiting up to", out); self.assertIn("another program is using this wallet", out)
            self.assertNotRegex(out, r"\d\d:\d\d:\d\d the wallet was still in use"); self.assertIn("DONE: the wallet was still in use: stopping", out)
        self.assertEqual(self.states(), []); self.assertTrue(os.path.exists(lock))
    def test_the_live_view_prints_what_it_does_not_show(self):
        with open(self.jobs, "a") as f: f.write(json.dumps({"id": "big", "prompt": "x" * 40000, "max_tokens": 200}) + "\n")
        for extra in (("--plain",), ()):
            [os.remove(f) for f in (self.db, self.db + "-wal", self.db + "-shm") if os.path.exists(f)]
            rc, out = self.live_run("fail", "--tries", "1", *extra); self.assertEqual(rc, 0)
            self.assertRegex(out, r"\d\d:\d\d:\d\d skip big: "); self.assertRegex(out, r"\d\d:\d\d:\d\d l0: failed ")       # the reasons, in full
            self.assertNotRegex(out, r"\d\d:\d\d:\d\d l0: 1 tries used")
    def test_wallet_lock_is_held_in_session_and_freed_on_ctrl_c_and_hangup(self):
        import signal
        lock = os.path.join(self.d, "w.lock")
        for sig, rc in ((signal.SIGINT, 130), (signal.SIGHUP, 129)):
            [os.remove(f) for f in (self.db, self.db + "-wal", self.db + "-shm") if os.path.exists(f)]
            p = self.start_sleeping_run("--wallet-lock", lock); self.assertTrue(os.path.isdir(lock))
            p.send_signal(sig); p.communicate(timeout=20); self.assertEqual(p.returncode, rc); self.assertFalse(os.path.exists(lock))
            self.assertEqual(self.states(), [("l0", "opening")])
    def test_wallet_lock_of_another_program_is_never_removed(self):
        lock = os.path.join(self.d, "w.lock"); os.mkdir(lock); self.one_line()
        p = self.run_tool("ok", "--wallet-lock", lock)               # --wait 0: gives up at once
        self.assertEqual(p.returncode, 0); self.assertIn("the wallet was still in use: stopping", p.stdout)
        rc, out = self.live_run("ok", "--wallet-lock", lock, keys=b"\x03", when=self.waiting)
        self.assertEqual(rc, 130); self.assertIn("nothing was in session", out)
        self.assertTrue(os.path.isdir(lock)); self.assertEqual((self.calls(), self.states()), ([], []))
        self.run_tool("ok", "--wallet-lock", lock, "--dry-run"); self.assertIn("dry run: would open", self.status_row()["note"])   # no wait
    def test_wallet_lock_is_not_awaited_when_nothing_is_left_to_pay(self):
        lock = os.path.join(self.d, "w.lock"); self.one_line(); self.run_tool("ok"); os.mkdir(lock)
        self.assertIn("l0: done", self.run_tool("ok", "--wallet-lock", lock).stdout); self.assertEqual(self.status_row()["stop_reason"], "end of the job file")
        p = self.run_tool("ok", "--wallet-lock", os.path.join(self.d, "none", "w.lock")); self.assertIn("--wallet-lock: the folder", p.stderr)

    # ---------- the keys of the live view: k asks for the wallet, c clears the LOG ----------
    def term(self, *extra, mode="ok", **io_):
        [os.remove(f) for f in (self.db, self.db + "-wal", self.db + "-shm", self.log) if os.path.exists(f) and not io_.pop("keep", False)]
        return Term([sys.executable, TOOL, "--db", self.db, "run", self.jobs, "--keystore", "k.json", "--cli", self.cli, "--indexer", self.ix,
                     "--rpc", "http://127.0.0.1:9", "--gap", "0", "--live", *extra], dict(os.environ, FAKE_MODE=mode, FAKE_LOG=self.log), **io_)
    VIEWS = (("--plain",), ()) if HAVE_RICH else (("--plain",),)     # the stdlib view, then Rich
    def test_k_asks_the_other_program_for_the_wallet(self):
        lock = os.path.join(self.d, "w.lock"); ask = os.path.join(self.d, "other.stop"); self.one_line()
        for extra in self.VIEWS:
            os.mkdir(lock); t = self.term("--wallet-lock", lock, "--wallet-stop-file", ask, *extra)
            s = t.until(r"k  ask for the wallet   +c  clear the log"); self.assertRegex(s, r"another program is using this wallet; starts when it finishes \((◷ )?0:0\d\)"); self.assertIn("k asks the other program to finish", s)
            self.assertFalse(os.path.exists(ask)); t.type(b"k")
            s = t.until(r"k  asked for the wallet   +c  clear the log"); self.assertTrue(os.path.exists(ask))
            self.assertRegex(s, r"asked the other program at \d\d:\d\d:\d\d; it is finishing its sessions"); count = lambda: [int(x) for x in re.findall(r"finishes \((?:◷ )?0:(\d\d)\)", t.text())]
            first = count()[-1]; Path(ask).write_text("theirs"); t.type(b"kK"); t.until(lambda: max(count(), default=0) > first + 1)      # a second press changes nothing, and the count goes on
            self.assertNotIn("k asks", t.text()); self.assertEqual(Path(ask).read_text(), "theirs")
            os.remove(ask); t.type(b""); t.until(r"k  ask for the wallet"); t.type(b"k"); t.until(r"k  asked for the wallet")      # it started again: ask again
            self.assertEqual(self.calls(), []); self.assertNotIn("other.stop", t.raw.decode(errors="replace"))
            self.assertNotIn("other.stop", "\n".join(sqlite3.connect(self.db).iterdump())); os.rmdir(lock)      # the other program is done
            rc, after = t.end(); self.assertEqual((rc, after), (0, t.before)); self.assertEqual(self.states(), [("l0", "settled")])
            self.assertTrue(os.path.exists(ask)); os.remove(ask)      # its file, never removed by the run
    def test_a_wallet_asked_for_before_the_start_is_shown_as_asked_from_the_first_frame(self):
        lock = os.path.join(self.d, "w.lock"); ask = os.path.join(self.d, "other.stop"); self.one_line()
        for extra in self.VIEWS:
            os.mkdir(lock); Path(ask).touch(); t = self.term("--wallet-lock", lock, "--wallet-stop-file", ask, *extra)
            s = t.until(r"k  asked for the wallet   +c  clear the log"); self.assertRegex(s, r"finishes \((◷ )?0:0[01]\)"); at = time.strftime("%H:%M:%S", time.localtime(os.stat(ask).st_mtime))
            self.assertIn(f"asked the other program at {at}; it is finishing its sessions", s)        # when that program was asked, whoever did it
            t.until(r"finishes \((◷ )?0:0[2-9]\)"); self.assertNotIn("k asks", t.text()); self.assertNotIn("ask for the wallet", t.text())
            os.remove(ask); t.until(r"k  ask for the wallet"); self.assertIn("k asks the other program to finish", t.text())      # it started again
            os.rmdir(lock); self.assertEqual(t.end(), (0, t.before)); self.assertEqual(self.states(), [("l0", "settled")]); self.assertFalse(os.path.exists(ask))
    def npx(self, stubborn=False):
        """A --cli that works like npx: a small program that starts the real CLI as its own child. -> (the command, the file with the child's pid)"""
        pid = os.path.join(self.d, "cli.pid"); sh = os.path.join(self.d, "npx.sh"); trap = "trap '' TERM; " if stubborn else ""
        Path(sh).write_text(f"{trap}{sys.executable} {self.cli.split()[-1]} \"$@\" &\necho $! > {pid}\nwait\n"); return f"sh {sh}", pid
    def gone(self, pidfile):
        pid = int(Path(pidfile).read_text()); os.remove(pidfile)
        for _ in range(60):
            try: os.kill(pid, 0); __import__("time").sleep(0.05)
            except ProcessLookupError: return True
        os.kill(pid, 9); return False
    def test_nothing_of_the_cli_is_left_when_a_run_stops(self):
        """Ctrl-C, a closed terminal and a kill: the CLI under npx ends too, and only then is the wallet free. The line stays held."""
        import signal
        lock = os.path.join(self.d, "w.lock"); self.one_line(); self.cli, pid = self.npx()
        for sig, rc in ((signal.SIGINT, 130), (signal.SIGHUP, 129), (signal.SIGTERM, 143)):
            [os.remove(f) for f in (self.db, self.db + "-wal", self.db + "-shm") if os.path.exists(f)]
            p = self.start_sleeping_run("--wallet-lock", lock); self.wait_file(pid); self.assertTrue(os.path.isdir(lock))
            p.send_signal(sig); p.communicate(timeout=20); self.assertEqual(p.returncode, rc); self.assertTrue(self.gone(pid), sig)
            self.assertFalse(os.path.exists(lock), sig); self.assertEqual(self.states(), [("l0", "opening")])
        [os.remove(f) for f in (self.db, self.db + "-wal", self.db + "-shm") if os.path.exists(f)]
        t = self.term("--wallet-lock", lock, "--plain", mode="sleep"); t.until("IN SESSION"); self.wait_file(pid); t.kill(signal.SIGTERM)      # the same with the live view
        self.assertEqual(t.end(), (143, t.before)); self.assertTrue(self.gone(pid)); self.assertFalse(os.path.exists(lock))
    def test_nothing_of_the_cli_is_left_after_the_time_limit(self):
        import time
        f = load_tool()
        os.environ.update(FAKE_MODE="sleep", FAKE_LOG=self.log); self.addCleanup(lambda: [os.environ.pop(k, None) for k in ("FAKE_MODE", "FAKE_LOG")])
        for stubborn, grace in ((False, 10), (True, .5)):      # one that ignores the request is forced
            cmd, pid = self.npx(stubborn); t0 = time.monotonic(); stop = f.stop_group
            with unittest.mock.patch.object(f, "stop_group", lambda p: stop(p, grace)), self.assertRaises(subprocess.TimeoutExpired):
                f.run_cli(cmd.split() + ["session", "run", "--miner", "5Miner", "--model", "m", "--prompt", "x", "--max-flop", "1"], 1.5)
            self.assertTrue(self.gone(pid), stubborn); self.assertLess(time.monotonic() - t0, 8)
    def wait_file(self, path):
        for _ in range(100):
            if os.path.exists(path) and Path(path).read_text().strip(): return
            __import__("time").sleep(0.05)
        self.fail(f"no {path}")
    def test_k_does_nothing_without_a_stop_file_or_a_wait(self):
        lock = os.path.join(self.d, "w.lock"); ask = os.path.join(self.d, "other.stop"); self.one_line(); os.mkdir(lock)
        t = self.term("--wallet-lock", lock, "--plain"); s = t.until(r"c  clear the log"); self.assertNotIn("the wallet  ", s); t.type(b"k")
        self.assertNotIn("k asks", t.until(r"another program is using this wallet; starts when it finishes \(0:0[2-9]\)")); cpu = self.cpu(t.pid); time.sleep(1); self.assertLess(self.cpu(t.pid) - cpu, 0.5)
        os.rmdir(lock); self.assertEqual(t.end()[0], 0)
        t = self.term("--wallet-lock", lock, "--wallet-stop-file", ask, "--plain", mode="sleep"); t.until("IN SESSION"); t.type(b"k"); s = t.until(r"(?s)(TIME USED.*){3}")
        self.assertNotRegex(s, "for the wallet"); t.type(b"\x03"); self.assertEqual(t.end()[0], 130); self.assertFalse(os.path.exists(ask))
        os.mkdir(lock); os.chmod(self.d, 0o500)                       # the folder can't be written any more: say so, and go on waiting
        try: keys = load_tool().Keys(ask); keys.ask.set(); self.assertEqual(keys.request(), "could not ask the other program (PermissionError)")
        finally: os.chmod(self.d, 0o700)
        self.assertIsNone(load_tool().Keys(ask).request())
    def cpu(self, pid):
        m, s = subprocess.run(["ps", "-o", "time=", "-p", str(pid)], capture_output=True, text=True, env=dict(os.environ, LC_ALL="C")).stdout.strip().split(":")[-2:]; return int(m) * 60 + float(s)
    def test_the_stop_file_option_is_checked_at_the_start(self):
        lock = os.path.join(self.d, "w.lock")
        for args, why in ((("--wallet-stop-file", lock), "needs --wallet-lock"), (("--wallet-lock", lock, "--wallet-stop-file", self.d), "--wallet-stop-file: it is a folder"),
                          (("--wallet-lock", lock, "--wallet-stop-file", os.path.join(self.d, "none", "x")), "--wallet-stop-file: it is a folder, or the folder that")):
            p = self.run_tool("ok", *args); self.assertEqual(p.returncode, 1); self.assertIn(why, p.stderr); self.assertFalse(os.path.exists(self.db))
        self.one_line(); p = self.run_tool("ok", "--wallet-lock", lock, "--wallet-stop-file", os.path.join(self.d, "s")); self.assertEqual((p.returncode, self.states()), (0, [("l0", "settled")]))
    def files(self): return {f: Path(f).read_bytes() for f in (self.db, self.db + "-wal") if os.path.exists(f)}
    def test_c_clears_the_log_of_a_run_and_never_the_ledger(self):
        for extra in self.VIEWS:
            with open(self.jobs, "w") as f: f.write(json.dumps({"id": "l0", "prompt": "Summarise: " + "text " * 100}) + "\n")
            [os.remove(f) for f in (self.db, self.db + "-wal", self.db + "-shm") if os.path.exists(f)]; self.run_tool("ok")
            with open(self.jobs, "a") as f: f.write(json.dumps({"id": "l1", "prompt": "Summarise: " + "text " * 100}) + "\n")
            t = self.term(*extra, mode="sleep", keep=True); t.until(r"(?s)LOG  from the ledger.*l1  opened on.*l0  settled.*c  clear the log"); before = self.files(); rows = list(sqlite3.connect(self.db).iterdump())
            t.type(b"c"); s = t.until(r"(?s)log cleared on this screen; the ledger keeps every entry.*stop the run"); s = s[s.rindex("LOG  from the ledger"):]
            self.assertNotIn("opened on", s.split("INFO")[0]); self.assertNotIn("l0  settled", s)
            time.sleep(1.2); self.assertEqual(self.files(), before); self.assertEqual(list(sqlite3.connect(self.db).iterdump()), rows)       # byte for byte
            t.type(b"\x03"); rc, after = t.end(); self.assertEqual((rc, after), (130, t.before)); self.assertEqual(self.states(), [("l0", "settled"), ("l1", "opening")])
            n = len(self.calls()); self.run_tool("ok"); self.assertEqual((len(self.calls()), self.states()), (n, [("l0", "settled"), ("l1", "opening")]))      # still never paid twice
    def test_c_clears_the_log_in_watch_and_never_the_ledger(self):
        self.mixed_ledger(); before = self.ledger_bytes()
        for extra in self.VIEWS:
            t = Term([sys.executable, TOOL, "watch", "--db", self.db, *extra]); t.until(r"(?s)l2  opened on.*q  quit   +c  clear the log")
            t.type(b"c"); s = t.until(r"(?s)log cleared on this screen.*q  quit"); self.assertNotIn("l2  opened on", s[s.rindex("LOG  "):])
            t.type(b"q"); rc, after = t.end(); self.assertEqual((rc, after), (0, t.before)); self.assertEqual(self.ledger_bytes(), before)
    def test_the_terminal_gets_its_settings_back(self):
        import signal
        lock = os.path.join(self.d, "w.lock"); self.one_line()
        for extra in self.VIEWS:
            t = self.term(*extra); self.assertEqual(t.end(), (0, t.before)); self.assertIn(b"\x1b[?25h", t.raw)                 # the normal end
            for how, rc in (("ctrl-c", 130), ("error", 1), (signal.SIGTERM, 143), (signal.SIGHUP, 129), ("waiting", 143)):
                if how == "waiting": os.mkdir(lock)
                t = self.term(*extra, *(("--wallet-lock", lock) if how == "waiting" else ()), mode="sleep"); t.until("WAITING" if how == "waiting" else "IN SESSION"); t.until("clear the log")
                self.assertTrue(t.cbreak(), how)                       # no echo, no Enter needed, and Ctrl-C still a signal
                if how == "ctrl-c": t.type(b"\x03")
                elif how == "error":                                  # the ledger breaks under the run
                    c = sqlite3.connect(self.db); c.execute("DROP TABLE attempts"); c.close(); subprocess.run(["pkill", "-P", str(t.pid)])
                else: t.kill(signal.SIGTERM if how == "waiting" else how)
                self.assertEqual(t.end(), (rc, t.before), (extra, how)); self.assertIn(b"\x1b[?25h", t.raw, (extra, how))       # the settings, and the cursor
                if how == "waiting": self.assertTrue(os.path.isdir(lock)); os.rmdir(lock)
        for how, rc in ((b"q", 0), (b"\x03", 0), (signal.SIGTERM, -signal.SIGTERM)):
            t = Term([sys.executable, TOOL, "watch", "--db", self.db, "--plain"]); t.until("clear the log"); self.assertTrue(t.cbreak())
            t.type(how) if isinstance(how, bytes) else t.kill(how); self.assertEqual(t.end(), (rc, t.before), how)
    def test_no_keys_without_a_terminal_to_type_in_or_in_the_background(self):
        self.one_line(); t = self.term("--plain", stdin=subprocess.DEVNULL); s = t.until("DONE: end of the job file"); self.assertNotIn("clear the log", s); self.assertEqual(t.end(), (0, t.before))
        cmd = [sys.executable, TOOL, "--db", self.db, "run", self.jobs, "--keystore", "k.json", "--cli", self.cli, "--indexer", self.ix, "--rpc", "http://127.0.0.1:9", "--gap", "0", "--live", "--plain"]
        os.remove(self.db); t = Term(["bash", "-mc", '"$@" & wait $!', "bash", *cmd], dict(os.environ, FAKE_MODE="ok", FAKE_LOG=self.log))     # touching the terminal would stop it
        self.assertEqual(t.end(), (0, t.before)); self.assertEqual(self.states(), [("l0", "settled")])

    # ---------- `run` prints exactly what floponce 0.1 printed (unattended jobs parse it) ----------
    def seeded_run(self, d, mode, jobs, *extra, tool=TOOL):
        """One `run` with random seeded, so the miner picks match between versions."""
        code = "import random, runpy, sys; random.seed(7); sys.argv = sys.argv[1:]; runpy.run_path(sys.argv[0], run_name='__main__')"
        env = dict(os.environ, FAKE_MODE=mode, FAKE_LOG=os.path.join(d, "calls"))
        return subprocess.run([sys.executable, "-c", code, tool, "--db", os.path.join(d, "l.db"), "run", jobs, "--keystore", "k.json",
                               "--password-env", "FAKE_PW", "--cli", self.cli, "--indexer", self.ix, "--rpc", "http://127.0.0.1:9",
                               "--gap", "0", "--wait", "0", "--max-waits", "0", *extra], env=env, capture_output=True, text=True)
    def transcript(self, tool=TOOL, extra=(), drop=""):
        def jobs(d, lines):
            p = os.path.join(d, "jobs.jsonl"); Path(p).write_text("".join(json.dumps(x) + "\n" for x in lines)); return p
        three = [{"id": f"l{i}", "prompt": "Summarise: " + "text " * 100} for i in range(3)]
        ex = os.path.join(self.d, "ex.txt"); Path(ex).write_text("\n".join(f"5Miner{i}" for i in range(5)))
        scenarios = [
            ("ok, then a re-run", three, [("ok",), ("ok",)]),
            ("fail, 2 tries", three, [("fail", "--tries", "2")]),
            ("unknown is held, then ok", three, [("unknown",), ("ok",)]),
            ("fee refusals", three, [("fee", "--tries", "1", "--cap", "1", "--max-misses", "3")]),
            ("no offer", three, [("nooffer", "--max-misses", "2")]),
            ("cap 2", three, [("ok", "--cap", "2")]),
            ("guard skips", [{"id": "big", "prompt": "x" * 40000, "max_tokens": 200}, {"id": "pad", "prompt": "y" * 9000, "max_tokens": 100}] + three[:1],
             [("ok",)]),
            ("dry run", three, [("ok", "--dry-run")]),
            ("min pool wait", three, [("ok", "--min-pool", "9", "--max-waits", "1")]),
            ("exclude all", three, [("ok", "--exclude", ex, "--min-pool", "1")]),
            ("short reply", three, [("short", "--cap", "1")]),
            ("indexer down", three, [("ok", "--cap", "1", "--indexer", "http://127.0.0.1:9")]),
            ("registry key claimed", [{"id": "a", "key": "k#1", "prompt": "Summarise: " + "text " * 100},
                                      {"id": "b", "key": "k#1", "prompt": "Summarise: " + "text " * 100}], [("ok", "--registry", "REG")]),
            ("lock refused", three, [("ok", "LOCKED")]),
        ]
        out = []
        for n, (name, lines, runs) in enumerate(scenarios):
            d = os.path.join(self.d, f"s{n}"); os.makedirs(d); jf = jobs(d, lines)
            for mode, *args in runs:
                held = None
                if "LOCKED" in args:
                    import fcntl; args.remove("LOCKED"); held = open(os.path.join(d, "l.db.lock"), "w"); fcntl.flock(held, fcntl.LOCK_EX)
                args = [os.path.join(d, "reg.db") if x == "REG" else x for x in args]
                p = self.seeded_run(d, mode, jf, *args, *extra, tool=tool)
                if held: held.close()
                err = p.stderr.replace(drop, "", 1) if drop else p.stderr
                out += [f"## {name}: {mode} {' '.join(args)}", f"rc {p.returncode}", "-- stdout", p.stdout.rstrip("\n"), "-- stderr", err.rstrip("\n")]
        t = "\n".join(out) + "\n"
        t = re.sub(r"(?m)^\d\d:\d\d:\d\d ", "HH:MM:SS ", t).replace(self.d, "<D>")
        t = re.sub(r"127\.0\.0\.1:(?!9\b)\d+", "127.0.0.1:PORT", t); return re.sub(r"\[Errno \d+\]", "[Errno N]", t)
    def test_run_output_unchanged(self):
        got = self.transcript()
        if os.environ.get("FLOPONCE_WRITE_GOLDEN"): Path(GOLDEN).write_text(got)
        self.assertEqual(got, Path(GOLDEN).read_text())

class V(unittest.TestCase):
    """The view model and helpers, in process."""
    @classmethod
    def setUpClass(cls): cls.f = load_tool()
    def snap(self, attempts=(), status=None, live="DONE"):
        base = dict(id=0, line="x", ts=100, miner="5MinerAbcdefgh", model="qwen/qwen3-14b", escrow=1.0, state="settled", detail="settled",
                    end_ts=160, completion_tokens=500, finish_reason="stop", cooperative=1, verified_turns=1, planned_gn=9, reply_note=None)
        return dict(db="l.db", now=200, attempts=[dict(base, id=i, **a) for i, a in enumerate(attempts)], status=status, live=live)
    def test_scrub(self):
        s = self.f.scrub("open '/Users/someone/wallet.json' failed; env FLOP_PW unset; see https://x.example/a/b; k.json\x1b[2J")
        for bad in ("/Users", "someone", "FLOP_PW", "k.json", "\x1b"): self.assertNotIn(bad, s)
        self.assertIn("https://x.example/a/b", s)
        self.assertEqual(self.f.scrub("keystore password environment variable is unset: my_pw"), "keystore password environment variable is unset: <env>")
        for p in ("./wallet.json", "../keys/k.json", "keys/wallet.json", "~/k"): self.assertEqual(self.f.scrub(f"open '{p}'"), "open '<path>'")
        for keep in ("SESSION_FAILED: direct session open refused: chain fee multiplier 84.5", "--password-env is required with --keystore"):
            self.assertEqual(self.f.scrub(keep), keep)
    def test_safe_out_never_raises_for_the_view(self):
        class Broken:
            def write(self, s): raise OSError("view gone")
            def flush(self): raise OSError("view gone")
        real = io.StringIO(); o = self.f.SafeOut(Broken(), real); o.write("12:00:00 l0 -> 5Miner0 qwen escrow 1 FLOP\n"); o.flush(); o.write("next\n")
        self.assertEqual(real.getvalue(), "12:00:00 l0 -> 5Miner0 qwen escrow 1 FLOP\nnext\n")
    def test_liveness(self):
        L = self.f.liveness; me = os.getpid(); t = int(time.time())
        self.assertIsNone(L(None)); self.assertEqual(L(dict(phase="stopped", pid=me, started_ts=t)), "DONE")
        self.assertEqual(L(dict(phase="in_session", pid=0, started_ts=t)), "STALE"); self.assertEqual(L(dict(phase="in_session", pid=-1, started_ts=t)), "STALE")
        self.assertEqual(L(dict(phase="in_session", pid=me, started_ts=t)), "LIVE")
        self.assertEqual(L(dict(phase="in_session", pid=me, started_ts=t - 3600)), "STALE")    # this pid started after that run: recycled
        dead = subprocess.Popen(["true"]); dead.wait(); self.assertEqual(L(dict(phase="in_session", pid=dead.pid, started_ts=t)), "STALE")
    def test_view_words_and_labels(self):
        st = dict(phase="stopped", stop_reason="cap of 2 opened sessions reached", cap=2, tries=3, model="qwen/qwen3-14b", fee=1.25, max_fee=50,
                  pool=4, duration=1200, updated_ts=190, lines=json.dumps([{"id": "a", "guard": None}, {"id": "b", "guard": None},
                                                                        {"id": "c", "guard": "too big"}, {"id": "d", "guard": None}]))
        v = self.f.view(self.snap([dict(line="a"), dict(line="b", state="failed", detail="boom", end_ts=120),
                                   dict(line="b", state="settled", reply_note="reply too short (10 chars)", ts=130, end_ts=150)], st))
        rows = {r["line"]: r for r in v["rows"]}
        self.assertEqual([rows[k]["state"] for k in "abcd"], ["settled", "settled", "skipped", "not run"])
        v2 = self.f.view(self.snap([dict(line="d", state="noffer", detail="no live signed offer")], st))
        self.assertEqual({r["line"]: r["state"] for r in v2["rows"]}["d"], "refused"); self.assertIn(("1 refused", "refused"), v2["counts"])
        self.assertEqual(rows["b"]["note"], "reply NOT accepted: reply too short (10 chars); 1 earlier try failed"); self.assertEqual(rows["b"]["try_"], "2/3")
        self.assertEqual(rows["a"]["miner"], "5MinerAb"); self.assertEqual(rows["a"]["took"], "1:00")
        self.assertEqual(v["metrics"], [("SETTLED MAX", "2.0 FLOP", "", False), ("CAP", "3/2", "opened", False), ("POOL", "4", "eligible", False), ("FEE", "1.2x", "", False)])
        self.assertIn(([("DONE: cap of 2 opened sessions reached (%s)" % self.f.clock(190), "b")], False), v["info"])
        text = "\n".join(self.f.plain(v, 100)); self.assertTrue(text.isascii())
        self.assertIn("one session at a time, not parallel lanes", text); self.assertNotIn("5MinerAbc", text)
    def test_screen_fits_the_terminal_and_keeps_what_matters(self):
        st = dict(phase="waiting_fee", pid=os.getpid(), started_ts=1, line="job-7", cap=20, tries=3, model="qwen/qwen3-14b", fee=100.0, max_fee=50, updated_ts=190,
                  note="fee multiplier 100.0x > 50x; waiting 120 s", lines=json.dumps([{"id": f"job-{i}", "guard": None} for i in range(30)]))
        atts = [dict(line=f"job-{i}", ts=100 + i) for i in range(6)] + [dict(line="job-6", state="unknown", detail="killed")]
        for mode, live in (("live", "LIVE"), ("watch", "STALE")):
            v = self.f.view(self.snap(atts, st, live=live), mode)
            for w in (60, 80, 100, 112, 200):
                for h in (16, 23, 30, 40, 60):
                    s = self.f.screen(v, w, h); text = "\n".join("".join(t for t, _ in ps) for ps in s)
                    self.assertLessEqual(len(s), h, (mode, w, h)); self.assertLessEqual(max(sum(len(t) for t, _ in ps) for ps in s), w)
                    for must in ("PAID RUN" if mode == "live" else "READ-ONLY: SPENDS NOTHING", "job-6", "HELD", "fee multiplier 100.0x > 50x" if live == "LIVE" else "STALE: the run"):
                        self.assertIn(must, text, (mode, w, h))
        self.assertEqual(self.f.view(self.snap([], dict(st, dry_run=1), live="LIVE"), "live")["badge"][0], "DRY RUN: SPENDS NOTHING")
    STATES = {"starting": ("starting", None, "STARTING"), "offers": ("reading_offers", "reading signed offers", "BETWEEN SESSIONS"),
              "wallet": ("waiting_wallet", "another program is using this wallet; starts when it finishes (1:24)", "WAITING"),
              "pool": ("waiting_pool", "2 eligible offers (< 3); waiting 120 s", "WAITING"), "fee": ("waiting_fee", "fee multiplier 60.0x > 50x; waiting 120 s", "WAITING"),
              "session": ("in_session", "opened on 5MinerAb", "IN SESSION"), "between": ("between", "settled: settled", "BETWEEN SESSIONS"),
              "dry": ("between", "dry run: would open on 5MinerAb, escrow 0.9", "DRY RUN"), "capped": ("stopped", None, "DONE"), "finished": ("stopped", None, "DONE"),
              "stale": ("in_session", "x", "STALE"), "none": (None, None, "NO RUN STATUS")}
    def state(self, name, mode="live", lines=8, used=132):
        """view() of one ledger in one state: line-1 is the current line, `used` seconds into the CLI's 30:00 when it is in session; the others are
        settled, held, failed, refused, skipped, queued."""
        phase, text, _ = self.STATES[name]; ids = [f"line-{i}" for i in range(1, lines + 1)]
        st = dict(phase=phase, note=text, pid=os.getpid(), started_ts=1, updated_ts=9000, line="line-1", miner="5MinerAb", escrow=0.9, cap=20, tries=3, pool=70,
                  fee=12.3, max_fee=50, duration=1200, dry_run=int(name == "dry"), stop_reason={"capped": "cap of 4 opened sessions reached"}.get(name, "end of the job file"),
                  model="qwen/qwen3-14b", lines=json.dumps([{"id": l, "guard": "too big" if l == "line-7" else None} for l in ids]))
        atts = [dict(line="line-2", ts=8000, end_ts=8048, completion_tokens=1208), dict(line="line-3", state="unknown", detail="CLI killed", ts=8100, end_ts=8200),
                dict(line="line-4", state="failed", detail="boom", miner="5MinerFail", ts=8300, end_ts=8310),
                dict(line="line-5", state="noffer", detail="SESSION_FAILED: no live signed offer", miner="5MinerGone", ts=8400, end_ts=8401)]
        if name in ("session", "stale"): atts.append(dict(line="line-1", state="opening", escrow=0.9, ts=9000, end_ts=None, completion_tokens=None))
        if name in ("between", "finished"): atts.append(dict(line="line-1", escrow=0.9, ts=9000, end_ts=9100))
        live = {"capped": "DONE", "finished": "DONE", "stale": "STALE", "none": None}.get(name, "LIVE")
        snap = self.snap([] if name in ("starting", "dry") else atts, None if name == "none" else st, live=live)
        return self.f.view(dict(snap, now=9000 + used), mode)
    def session(self, used=132, mode="live", lines=8): return self.state("session", mode, lines, used)
    def text(self, v, w=112, h=None): return ["".join(t for t, _ in ps) for ps in self.f.screen(v, w, h)]
    def test_every_state_shows_every_field_of_the_view(self):
        for name, (_, _, title) in self.STATES.items():
            for mode, badge in (("live", "PAID RUN"), ("watch", "READ-ONLY: SPENDS NOTHING")):
                v = self.state(name, mode); out = "\n".join(self.text(v)); squeezed = " ".join(out.split())
                self.assertIn("DRY RUN: SPENDS NOTHING" if name == "dry" else badge, out); self.assertEqual("SPENDS NOTHING" in out, mode == "watch" or name == "dry")
                self.assertIn("╭─  WAITING: another program is using this wallet; starts when it finishes (◷ 1:24) ─" if name == "wallet" else f"╭─  {title}  ─", out); self.assertEqual("IN SESSION" in out, name == "session")
                want = [v["db"], v["model"], v["clock"], v["progress"], self.f.shown(", ".join(t for t, _ in v["counts"])), " ".join(v["key"] or ())]
                want += [x for n, val, unit, _ in v["metrics"] for x in (n, f"{val} {unit}".strip())] + [x for m in v["miners"] for x in m]
                want += [w for _, _, t in v["log"] for w in re.split(r"[:,] ", t, maxsplit=0 if ": " in t else 1)]          # the same words, with the designer's signs
                want += [self.f.said("".join(t for t, _ in ps)) for ps, _ in v["info"] if name != "wallet" or ps[0][1] != "amber"]
                for r in v["rows"]: want += [f"{r['line']} {self.f.mark(r['state'])[0]} {self.f.shown(r['state'])} {r['try_']} {r['miner']}", r["took"], re.sub(r"^(\d)(\d{3})$", r"\1,\2", r["tokens"]), r["note"][:30]]
                for x in want: self.assertIn(" ".join(x.split()), squeezed, (name, mode))
                self.assertEqual(v["key"] is None, mode == "live" and title in ("DONE", "STALE", "NO RUN STATUS"))
        for name in self.STATES.keys() - {"wallet"}:                  # the state line is said once, in INFO
            v = self.state(name); said = next(ps[0][0] for ps, standing in v["info"] if not standing and not ps[0][0].startswith("last event "))
            for out in ("\n".join(self.text(v)), "\n".join(self.f.plain(v, 113))):
                for part in (self.f.said(said), said.split(": ", 1)[-1]): self.assertEqual(out.count(self.f.said(part)), 1 if part != "settled" else out.count(part), (name, part))
        for w, h in ((60, 16), (80, 23), (112, 29), (112, None)):
            for out in ("\n".join(self.text(self.state("wallet"), w, h)), "\n".join(self.f.plain(self.state("wallet"), w + 1, h))):
                self.assertEqual((out.count("WAITING"), len(re.findall("another program is using this wallet|wallet in use", out)), len(re.findall(r"\((?:◷ )?1:24\)", out))), (1 if h != 16 else 0, 1, 1), (w, h))
        self.assertRegex("\n".join(self.text(self.state("capped"))), r"│   SETTLED +HELD +FAILED +REFUSED +SKIPPED +QUEUED +│\n│   1 +1 +1 +1 +1 +3 +│")
    def test_every_state_fits_the_terminal(self):
        for name, (_, _, title) in self.STATES.items():
            for mode, lines in (("live", 1), ("live", 8), ("watch", 60)):
                v = self.state(name, mode, lines)
                for w in (60, 61, 72, 80, 100, 112, 160, 200):
                    for h in (16, 20, 23, 30, 40, 52, 60, None):
                        s = self.text(v, w, h); W = min(w, 132); at = (name, mode, lines, w, h); text = "\n".join(s)
                        if h: self.assertLessEqual(len(s), h, at)
                        self.assertLessEqual(max(map(len, s)), W, at)
                        for l in s:
                            if l[:1] in tuple("│╭╰├"): self.assertEqual((len(l), l[-1]), (W, dict(zip("│╭╰├", "│╮╯┤"))[l[0]]), at)
                        musts = [v["badge"][0], self.f.said(next(ps[0][0] for ps, standing in v["info"] if not standing and not ps[0][0].startswith("last event ")))[:30]]   # the state line, whatever else goes
                        card = (h or 60) >= 23 + (mode == "watch")               # 23 rows are drawn in a 24-row terminal: `run --live` keeps the card there
                        if name == "wallet" and card: musts[1] = "WAITING: another program is using this wallet (◷ 1:24)" if w >= 61 else "WAITING: wallet in use (◷ 1:24)"
                        if name == "wallet" and w >= 87 and card: musts[1] = "WAITING: another program is using this wallet; starts when it finishes (◷ 1:24)"
                        if card and name != "wallet": musts.append(f" {title} ")
                        if any(r["state"] == "HELD" for r in v["rows"]): musts += ["■ HELD", "line-3", "HELD: ", " FLOP at risk: check ", "resolve"]
                        if name == "wallet": self.assertEqual(len(re.findall(r"\((?:◷ )?1:24\)", text)), 1, at); musts[1:2] = musts[1:2] if card else []
                        for must in musts: self.assertIn(must, text, at)
                        if card: self.assertEqual("IN SESSION" in text, name == "session", at)
                        p = self.f.plain(v, w + 1, h, color=True); self.assertTrue("".join(p).isascii()); self.assertLessEqual(len(p), h or len(s), at)
    def test_panels_keep_their_place_between_sessions(self):
        frame = lambda s: [(i, l[:1]) for i, l in enumerate(s) if l[:1] in tuple("╭╰├") or l.startswith("──")]; heads = lambda s: [(i, l) for i, l in enumerate(s) if "MINER  " in l and "LINE" in l]
        for lines in (6, 8, 60):
            for w in (60, 80, 100, 112, 200):
                for h in (16, 23, 30, 40, 52, 60):
                    a = self.text(self.state("session", lines=lines), w, h)
                    for name in ("between", "offers", "wallet", "pool", "fee"):
                        b = self.text(self.state(name, lines=lines), w, h); at = (name, lines, w, h)
                        if name == "wallet":                              # its sentence is in the card, so only INFO gets shorter, and what is below it
                            info = next(i for i, l in enumerate(a) if l.startswith("── INFO")); above = lambda s: [x for x in frame(s) if x[0] < info]
                            self.assertEqual((above(a), heads(a)), (above(b), heads(b)), at); self.assertLessEqual(len(b), len(a), at)
                        else: self.assertEqual((len(a), frame(a), heads(a)), (len(b), frame(b), heads(b)), at)
    def keyed(self, name, mode="live", lines=8, stop_file="x", asked=False, clear=False):
        """view() with the keys of a terminal; clear: c was pressed on this very screen."""
        k = self.f.Keys(stop_file); k.fd = 0; view = self.f.view
        def capture(s, m):
            k.seen = s["attempts"]; clear and k.press("c"); rs = s["status"]
            if asked and rs and self.f.ASKED not in (rs.get("note") or ""): rs["note"] = f"{rs['note']}; {self.f.ASKED} 12:00:00; it is finishing its sessions"
            return view(s, m, k)
        with unittest.mock.patch.object(self.f, "view", capture): return self.state(name, mode, lines)
    def test_the_footer_lists_the_keys_that_do_something_and_fits(self):
        for name, (_, _, title) in self.STATES.items():
            for mode in ("live", "watch"):
                for asked in (False, True):
                    for clear in (False, True):
                        v = self.keyed(name, mode, asked=asked, clear=clear); wallet = name == "wallet" and mode == "live"
                        self.assertEqual(v["key"], self.state(name, mode)["key"])                      # as before: the first key only
                        self.assertEqual([k for k, _, _ in v["keys"]], (["k"] if wallet else []) + ["c"] if v["key"] else [])
                        for w in (40, 46, 60, 68, 79, 99, 112, 200):
                            for h in (16, 20, 23, 30, 40, 60, None):
                                s = self.text(v, w, h); at = (name, mode, asked, clear, w, h)
                                if w >= 60 and h: self.assertLessEqual(len(s), h, at)
                                if not v["key"]: self.assertNotIn("clear the log", s[-1]); continue
                                log = any(l.startswith("── LOG") for l in s); last = s[-1]; self.assertLessEqual(len(last), w, at); self.assertNotIn("…", last)
                                self.assertTrue(last.startswith(f" {v['key'][0]}  {v['key'][1].split()[0]}"), at); self.assertEqual(" c  clear" in last, log, at)
                                self.assertEqual((" k  asked" in last, " k  ask" in last), (wallet and asked, wallet), at)
                                if w >= 68: self.assertEqual(f"{'asked' if asked else 'ask'} for the wallet" in last, wallet, at)
                                if h is None or h >= 20: self.assertEqual(s[-3:-1], ["", ""], at)
        self.assertEqual(self.keyed("wallet", stop_file=None)["keys"], [("c", "clear the log", True)])
        self.assertEqual(self.keyed("wallet", asked=True)["keys"][0], ("k", "asked for the wallet", False))
        chip = lambda asked: next(st for t, st in self.f.screen(self.keyed("wallet", asked=asked), 112)[-1] if t == " k "); self.assertEqual((chip(False), chip(True)), ("chip", "grey"))
    def test_a_cleared_log_hides_what_was_there_and_shows_what_comes(self):
        st = dict(phase="in_session", pid=os.getpid(), started_ts=1, updated_ts=190, line="b", miner="5MinerAb", cap=20, tries=3, duration=1200, model="qwen/qwen3-14b",
                  lines=json.dumps([{"id": x, "guard": None} for x in "abcdefgh"]))
        a, b = dict(line="a"), dict(line="b", state="opening", end_ts=None, ts=170); k = self.f.Keys(); k.fd = 0
        see = lambda *atts: self.f.view(self.snap(atts, st, live="LIVE"), "live", k)
        v = see(a, b); self.assertEqual((len(v["log"]), v["log_cleared"]), (3, None)); k.seen = self.snap([a, b])["attempts"]; k.press("c")
        v = see(a, b); self.assertEqual(v["log"], []); self.assertRegex(v["log_cleared"], r"^\d\d:\d\d:\d\d$")
        self.assertEqual(self.f.doing(v)[0], "IN SESSION"); self.assertEqual([r["state"] for r in v["rows"][:2]], ["in session", "settled"]); self.assertEqual(v["metrics"][0][1], "1.0 FLOP")
        done = dict(b, state="settled", end_ts=180); v = see(a, done); self.assertEqual([(l, x.split(",")[0]) for _, l, x in v["log"]], [("b", "settled")])      # ended after the press: new
        more = [dict(line=x, ts=200 + i, end_ts=210 + i) for i, x in enumerate("cdefgh")]
        log = lambda v, h=80: (lambda s: s[next(i for i, l in enumerate(s) if l.startswith("── LOG")) + 1:next(i for i, l in enumerate(s) if l.startswith("── INFO"))])(self.text(v, 112, h))
        for n, rows in ((0, 2), (1, 4), (2, 5), (6, 5)):                # no blank rows but the two between panels; the note goes once five newer entries are there
            got = log(see(a, done, *more[:n])); self.assertEqual((len(got), got[rows:], "" in got[:rows]), (rows + 2, ["", ""], False), n)
            self.assertEqual([i for i, l in enumerate(got) if "log cleared on this screen; the ledger keeps every entry" in l], [rows - 1] if n < 2 else [], n)
        for name in self.STATES:                                      # nothing above the LOG moves
            for w in (60, 100, 112, 200):
                for h in (23, 30, 40, 48, 52, 60, None):
                    s, c = self.text(self.keyed(name), w, h), self.text(self.keyed(name, clear=True), w, h); top = next((i for i, l in enumerate(s) if l.startswith("── LOG")), len(s))
                    self.assertEqual(s[:top], c[:top], (name, w, h)); self.assertLessEqual(len(c), len(s))
    def test_between_sessions_says_how_the_last_one_ended(self):
        for w, h in ((60, 30), (112, 60)):
            t = "\n".join(self.text(self.state("between"), w, h))
            self.assertIn("last session settled", t); self.assertNotIn("settled: settled", t)

    def test_the_wait_for_the_wallet_is_said_in_the_header_of_the_card(self):
        busy = "another program is using this wallet; starts when it finishes"; at = "asked the other program at 16:20:11; it is finishing its sessions"; hint = "k asks the other program to finish"
        for used in ("0:00", "9:59", "59:58", "600:07"):
            for new, asked, stop_file, says in ((None, False, "x", hint), (None, False, None, None), (at, True, "x", at), ("could not ask the other program (PermissionError)", False, "x", "could not ask the other program (PermissionError)")):
                with unittest.mock.patch.dict(self.STATES, wallet=("waiting_wallet", f"{busy} ({used})" + (f"; {new}" if new else ""), "WAITING")):
                    for mode in ("live", "watch"):
                        v = self.keyed("wallet", mode, stop_file=stop_file, asked=asked); says_ = None if says == hint and mode == "watch" else says
                        for w in (40, 46, 54, 60, 61, 70, 79, 86, 87, 99, 112, 200):
                            for h in (16, 18, 20, 23, 30, 40, 60, 80, None):
                                for s, glyph in ((self.text(v, w, h), "◷ "), (self.f.plain(v, w + 1, h), "")):
                                    text = "\n".join(s); where = (used, says, mode, w, h, glyph); top = next((l for l in s if "WAITING" in l), None); waited = f"({glyph}{used})"
                                    self.assertNotRegex(text, r"\(◷? ?\d+:\d\d\); ", where)
                                    if not top: self.assertLess(h or 99, 23 + (mode == "watch"), where); self.assertRegex(text, rf"another program is using .*\({used}\)", where); continue       # no room for the card: in INFO, as before
                                    self.assertEqual((text.count(waited), top.count(waited), len(re.findall("another program is using|wallet in use", text))), (1, 1, 1), where)
                                    self.assertEqual((len(top), top[-1]), (min(w, 132), "╮" if glyph else "+"), where); self.assertRegex(top, r"\) [─-]+[╮+]$", where); self.assertNotIn("…", top)
                                    full = [x for x in (busy, busy.split(";")[0], "wallet in use") if len(f"╭─  WAITING: {x} {waited} ─╮") <= min(w, 132)]
                                    self.assertIn(f"  WAITING: {full[0]} {waited} ", top, where)                       # the longest one that fits
                                    infos = s[next((i for i, l in enumerate(s) if l[3:7] == "INFO"), len(s)):]
                                    self.assertEqual(sum((says_ or hint)[:28] in l for l in infos), 1 if says_ else 0, where); self.assertNotEqual(len(infos), 1, where)
                                    if not infos: self.assertEqual((says_, s[-3:-1], bool(s[-4])), (None, ["", ""], True), where)      # nothing to say: no section, and the spacing stays
        with unittest.mock.patch.dict(os.environ, FLOPONCE_ICONS="none"): self.assertIn("finishes (1:24) ─", "\n".join(self.text(self.state("wallet"))))
        with unittest.mock.patch.dict(os.environ, FLOPONCE_ICONS="nerd"): self.assertIn("finishes (\U000f0150 1:24) ─", "\n".join(self.text(self.state("wallet"))))
        self.assertIn("2 eligible offers (< 3); waiting 120 s", "\n".join(self.text(self.state("pool")))); self.assertNotIn("WAITING:", "\n".join(self.text(self.state("pool"))))     # only for the wallet
    def test_only_the_card_of_a_wait_has_an_orange_border(self):
        for name, (_, _, title) in self.STATES.items():
            for w, h in ((60, 23), (80, 30), (112, 60), (112, None)):
                box = []; on = False
                for ps in self.f.screen(self.state(name), w, h):
                    on = on or ps[:1] and ps[0][0] == "╭─ "
                    if on: box.append(ps); on = not ps[0][0].startswith("╰")
                    else: self.assertFalse([1 for t, st in ps if set(t) & set("│╭╮╰╯├┤") and st == "amber"], name)
                styles = {st for ps in box for t, st in ps if set(t) & set("│╭╮╰╯─")}; self.assertEqual(styles, {"amber" if title == "WAITING" else self.f.BORDER}, (name, w, h))
        if HAVE_RICH:
            sys.path.insert(0, os.path.dirname(TOOL)); import floponce_ui
            for style, _ in floponce_ui.STYLE.values(): self.assertTrue(style["warn"].endswith(" on " + style["amber"]))     # the colour of the badge
    def test_an_extra_empty_line_above_the_log(self):
        log = lambda s: next((i for i, l in enumerate(s) if l.startswith("── LOG")), None)
        for name in self.STATES:
            for mode in ("live", "watch"):
                for w in (40, 60, 80, 112, 200):
                    for lines in (1, 8, 60):
                        v = self.state(name, mode, lines); s = self.text(v, w); i = log(s); at = (name, mode, w, lines)
                        self.assertEqual((s[i - 3:i], bool(s[i - 4])), ([""] * 3, True), at)                 # two between all other panels
                        for h in range(30, 70, 3):
                            s = self.text(v, w, h); i = log(s)
                            if i: self.assertEqual(s[i - 1], "", (*at, h))
                    high = self.text(v := self.state(name, mode), w, 200); h = len(self.text(self.state("fee" if name == "wallet" else name, mode), w, 200)); i = log(high)
                    self.assertEqual(self.text(v, w, h), high, at); self.assertEqual(self.text(v, w, h - 1), high[:i - 1] + high[i:], at)      # one row less: this line goes, and nothing else
    def test_borders_have_the_colour_of_the_logo(self):
        f = self.f; self.assertEqual(f.LOGO_O, f.BORDER)
        for name in self.STATES:
            for w, h in ((60, 16), (80, 23), (112, 29), (112, None), (200, 60)):
                ps = [p for row in f.screen(self.state(name), w, h) for p in row]; frames = [st for t, st in ps if set(t) & set("│╭╮╰╯├┤─")]
                self.assertEqual(set(frames) - ({"amber"} if self.STATES[name][2] == "WAITING" else set()), {f.BORDER}, (name, w, h)); self.assertTrue([st for t, st in ps if t in ("o", "█▀█", "█ █", "▀▀▀") and st.lower() == f.BORDER])
        if HAVE_RICH:
            sys.path.insert(0, os.path.dirname(TOOL)); import floponce_ui
            for style, _ in floponce_ui.STYLE.values(): self.assertEqual(style[f.LOGO_O.upper()].split()[-1], style[f.BORDER])
    def test_empty_lines_under_the_name_above_info_and_above_the_key(self):
        for name in self.STATES:
            for mode in ("live", "watch"):
                for lines in (1, 2, 8, 60):
                    for w in (60, 80, 100, 112, 132, 200):
                        for h in (20, 23, 27, 29, 40, 60, None):
                            v = self.state(name, mode, lines); s = [l.strip() for l in self.text(v, w, h)]; at = (name, mode, lines, w, h)
                            logo = next(i for i, l in enumerate(s) if v["clock"] in l); logo += 1 if s[0].startswith("█") else 0
                            self.assertEqual((s[logo + 1], bool(s[logo + 2])), ("", True), at)
                            info = next((i for i, l in enumerate(s) if l.startswith("── INFO")), None)
                            if info is None: self.assertEqual(name, "wallet")         # the card says it, and INFO has nothing to add
                            else: self.assertEqual(s[info - 1], "", at)
                            if v["key"]: self.assertEqual((s[-3:-1], s[-1], bool(s[-4])), (["", ""], "  ".join(v["key"]), True), at)        # exactly two, and the key is the last row
    def test_session_card_columns(self):
        order = ["LINE", "OPENED", "MINER", "TRY", "ESCROW CAP", "CLI TIME LIMIT"]; values = ["line-1", self.f.clock(9000), "5MinerAb", "1/3", "0.9 FLOP", "2:12 / 30:00"]
        for name, vals in (("session", values), ("wallet", ["line-1", "–", "–", "0/3", "–", "–"]), ("between", ["–"] * 6)):
            v = self.state(name)
            for s, side in ((self.text(v), "│"), (self.f.plain(v, 113), "|")):
                i = next(i for i, l in enumerate(s) if "CLI TIME LIMIT" in l); label, value = s[i], s[i + 1]
                self.assertEqual(re.split(r"\s{3,}", label.strip(side + " ")), order); self.assertEqual(re.split(r"\s{3,}", value.strip(side + " ")), [x.replace("–", "–" if side == "│" else "-") for x in vals])
                self.assertTrue(label.endswith("CLI TIME LIMIT   " + side))                       # in line with the percentage below
                if name == "session": self.assertTrue(next(l for l in s if "TIME USED" in l).endswith("7%   " + side))
        for w, gone in ((60, []), (54, ["OPENED"]), (46, ["OPENED", "TRY"])):                     # the last to go: line, miner, escrow cap, time limit
            label = next(l for l in self.text(self.session(), w) if "CLI TIME LIMIT" in l); self.assertEqual([k for k in order if k not in label], gone)
        styles = [ps for ps in self.f.screen(self.session(), 112) if any(t == "2:12" for t, _ in ps) and any(" / 30:00" in t for t, _ in ps)][0]
        self.assertEqual([st for t, st in styles if t.strip() and t[0] != "│"], ["b", "b", "b", "b", "b", "grey", "b", "grey"])
    def test_time_tiles(self):
        bar = lambda v, w: next((l for l in self.text(v, w) if "TIME USED" in l), None)
        for w in (60, 80, 112, 200):
            for used, pct in ((0, "0%"), (132, "7%"), (900, "50%"), (1799, "99%"), (1800, "100%"), (1860, "103%")):
                l = bar(self.session(used), w); row = re.search("[■□][■□ ]*[■□]", l).group(); full = row.count("■"); n = len(row.split())
                self.assertEqual(len(l), min(w, 132)); self.assertRegex(l, rf"[■□]  +{pct} +│$"); self.assertEqual(row, " ".join("■" * full + "□" * (n - full)))
                self.assertEqual(full, n if used >= 1800 else n * used // 1800 + 1, (w, used))        # the tiles used, then the current one
                styles = [st for ps in self.f.screen(self.session(used), w) if any(t == "TIME USED: " for t, _ in ps) for t, st in ps if t.strip() in ("■", "□")]
                self.assertEqual(styles, ["white"] * n if used >= 1800 else ["white"] * (full - 1) + ["cyan"] + ["tile"] * (n - full))
                self.assertIn(" ".join("#" * full + "." * (n - full)), "\n".join(self.f.plain(self.session(used), w + 1)))      # without colour
            v = self.session(); v["info"] = [([(t.replace(" of 30:00", ""), st) for t, st in ps], standing) for ps, standing in v["info"]]
            text = "\n".join(self.text(v, w)); self.assertIsNone(bar(v, w)); self.assertNotIn("CLI TIME LIMIT", text)           # no limit: no bar, none made up
            self.assertRegex(text, r"5MinerAb .*0\.9 FLOP +2:12 +│"); self.assertIn(" TOOK ", text)
    def test_one_tile_helper_for_lines_and_time(self):
        f = self.f; self.assertEqual(f.tiles(["settled", "in session", "not run"], 3), f.tiles(["used", "current", "left"], 3))
        self.assertEqual(f.tiles(["settled", "not run"], 4), [("■ ", "white"), ("■ ", "white"), ("□ ", "tile"), ("□", "tile")]); self.assertEqual(f.tiles([], 0), [])
    def test_a_line_that_has_not_run_is_shown_as_queued(self):
        st = dict(phase="stopped", stop_reason="end of the job file", cap=20, tries=3, lines=json.dumps([{"id": i, "guard": None} for i in ("a", "not run", "c")]))
        done = self.f.view(self.snap([dict(line="a")], st)); live = self.session()
        self.assertEqual([r["state"] for r in done["rows"]], ["settled", "not run", "not run"])           # the view's own key stays
        self.assertIn(("2 not run", "not run"), done["counts"])
        for v, count in ((done, "1 settled, 2 queued"), (live, "2 queued")):
            for w in (60, 72, 80, 100, 112, 160, 200):
                for h in (16, 23, 40, 60, None):
                    s = self.text(v, w, h); text = "\n".join(s); at = (count, w, h)
                    self.assertLessEqual(max(map(len, s)), min(w, 132), at); self.assertNotRegex(re.sub(r"(?m)^│ +not run ", "", text), "not run", at)
                    for out in (text, "\n".join(self.f.plain(v, w + 1, h))):
                        if v is done: self.assertRegex(out, r"c +\S queued +0/3 ", at)                    # the state column, not cut off
                        if w >= 112: self.assertIn(count, out, at)
        self.assertRegex("\n".join(self.text(live)), r"line-8 +□ queued +0/3 "); self.assertIn("QUEUED", "\n".join(self.text(done)))     # and the final card
        self.assertRegex("\n".join(self.text(done)), r"not run +□ queued +0/3 ")                            # a line's own id is never reworded
    def test_header_icons(self):
        import unicodedata
        line = lambda: next(l for l in self.text(self.session()) if "qwen3-14b" in l)
        with unittest.mock.patch.dict(os.environ):
            os.environ.pop("FLOPONCE_ICONS", None); self.assertIn("▣ qwen3-14b  ·  ⛁ l.db  ·  ◷ ", line())
            for name, icons in self.f.ICONS.items():
                os.environ["FLOPONCE_ICONS"] = name.upper(); self.assertEqual([c for c in line() if c in "".join(self.f.ICONS.values())], list(icons))
                self.assertEqual({c for c in icons if unicodedata.east_asian_width(c) in "WF"}, set())            # one column each
                self.assertIn("qwen3-14b  |  l.db  |  ", "\n".join(self.f.plain(self.session(), 113)))               # the plain view has none
            os.environ["FLOPONCE_ICONS"] = "typo"; self.assertIn("▣ qwen3-14b", line())
    def test_the_logo_stays_while_there_is_room(self):
        for name in self.STATES:
            for lines in (1, 2, 8, 60):
                for w, h in ((107, 27), (127, 27), (131, 27), (131, 39)):
                    s = self.text(self.state(name, "watch" if name in ("none", "dry") else "live", lines), w, h); text = "\n".join(s)
                    if w >= 112 or name not in ("none", "dry"): self.assertIn("█▀▀", text, (name, lines, w, h))
                    self.assertRegex(text, f" {self.STATES[name][2]}:? ")                                          # and the first card with it
    def test_every_style_has_a_colour(self):
        stopped = self.f.view(self.snap([dict(line="a", state="failed"), dict(line="b", state="opening")], dict(phase="stopped", cap=2, tries=3, fee=9, max_fee=1)))
        used = {st for v in (self.session(), self.session(mode="watch"), stopped) for ps in self.f.screen(v, 112) for _, st in ps} - {""}
        self.assertLessEqual({"session", "dot", "tile", "red", "RED"}, used); self.assertLessEqual(used, set(self.f.SGR))
        if HAVE_RICH:
            sys.path.insert(0, os.path.dirname(TOOL)); import floponce_ui
            for style, _ in floponce_ui.STYLE.values(): self.assertEqual(set(self.f.SGR) | {""}, set(style))
    @unittest.skipUnless(HAVE_RICH, "rich is not installed (optional)")
    def test_rich_colours_per_terminal(self):
        from rich.console import Console
        sys.path.insert(0, os.path.dirname(TOOL)); import floponce_ui
        for system, has, has_not in (("truecolor", ["48;2;10;14;19", "38;2;233;236;241", "38;2;42;53;66"], []), ("256", ["48;5;233", "38;5;255", "38;5;237"], ["48;2;", "38;2;"]),
                                     ("standard", ["33", "36"], ["48;", "38;", "\x1b[1;33m"]), ("truecolor", [], ["38;", "48;", ";3", "[3", "[4"])):
            plain_ = not has; seen = []
            for name in self.STATES:
                for w, h in ((60, 17), (80, 24), (100, 30), (112, 40), (132, 28), (132, 66), (204, 60)):
                    c = Console(file=io.StringIO(), width=w, height=h, color_system=system, force_terminal=True, no_color=plain_)
                    c.print(floponce_ui.frame(lambda w_, h_: self.f.screen(self.state(name), w_ - 1, h_ - 1), c)); out = c.file.getvalue(); seen.append(out)
                    rows = re.sub(r"\x1b\[[\d;]*m", "", out).split("\n")[:-1]; at = (system, plain_, name, w, h)
                    self.assertLess(len(rows), h, at); self.assertEqual(len({len(r) for r in rows}), 1, at); self.assertLess(len(rows[0]), w, at)       # one even block
                    self.assertTrue(all(r.startswith("  ") for r in rows) if w >= 100 and system != "standard" and not plain_ else any(r[0] != " " for r in rows), at)
            for x in has: self.assertIn(x, "".join(seen), system)
            for x in has_not: self.assertNotIn(x, "".join(seen), (system, plain_))
    @unittest.skipUnless(HAVE_RICH, "rich is not installed (optional)")
    def test_rich_draws_every_state(self):
        from rich.console import Console
        sys.path.insert(0, os.path.dirname(TOOL)); import floponce_ui
        for name in self.STATES:
            for w, h in ((60, 16), (80, 23), (112, 52), (200, 60)):
                lines = self.f.screen(self.state(name), w, h); c = Console(file=io.StringIO(), width=w + 1, color_system=None); c.print(floponce_ui.render(lines))
                self.assertEqual([l.rstrip() for l in c.file.getvalue().splitlines()], ["".join(t for t, _ in ps).rstrip() for ps in lines], (name, w, h))
    @unittest.skipUnless(HAVE_RICH, "rich is not installed (optional)")
    def test_rich_renderer(self):
        from rich.console import Console
        sys.path.insert(0, os.path.dirname(TOOL)); import floponce_ui
        st = dict(phase="in_session", pid=os.getpid(), started_ts=int(time.time()), line="a", miner="5MinerAb", escrow=1.0, cap=20, tries=3,
                  duration=1200, model="qwen/qwen3-14b", lines=json.dumps([{"id": "a", "guard": None}, {"id": "[bold]b", "guard": None}]))
        v = self.f.view(self.snap([dict(line="a", state="opening", end_ts=None, completion_tokens=None)], st, live="LIVE"), "watch")
        c = Console(file=io.StringIO(), width=113, color_system=None); c.print(floponce_ui.render(self.f.screen(v, 112))); out = c.file.getvalue()
        for label in ("READ-ONLY: SPENDS NOTHING", "LIVE (pid ok)", "a in session on 5MinerAb", "no progress until the CLI exits", "not settled yet",
                      "SETTLED MAX is the offer minimum, not a receipt", "one session at a time, not parallel lanes", "[bold]b", " q  quit", "█▀█"):
            self.assertIn(label, out)

if __name__ == "__main__":
    unittest.main()
