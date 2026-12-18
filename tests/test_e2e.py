"""End to end: whole commands, as the README and the guides give them, in a copy of the project with a fake FLOP network.

Each World is one such network: a local server for the two offer indexers, the chain node and the block explorer, and a fake `npx` that behaves
like the official CLI. It checks the wallet and the password, and it writes down every payment itself: "paid once" is counted by the payer, not
by floponce's own ledger. No network, no wallet, nothing is paid. Run only these: python3 -m unittest discover tests -p test_e2e.py"""
import collections, hashlib, http.server, json, os, pathlib, re, resource, shlex, shutil, signal, sqlite3, subprocess, sys, tempfile, threading, time, unittest
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__)); ROOT = os.path.dirname(HERE); sys.path.insert(0, HERE)
import test_start

def address(key):
    """An invented account as a testnet address."""
    raw = b"*" + key; n = int.from_bytes(raw + hashlib.blake2b(b"SS58PRE" + raw).digest()[:2], "big"); out = ""
    while n: n, i = divmod(n, 58); out = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"[i] + out
    return out
KEY = b"floponce test wallet: not a key!"; PW, ME = "correct horse 7351", address(KEY)
FILES = ("start.py", "floponce.py", "floponce_ui.py", "jobs.jsonl", "my-testnet-wallet.example.json", "README.md", "AGENTS.md", "llms.txt")

# The official CLI 0.12.2 as far as floponce uses it, with its own error texts. What it does is in the file `cli` of the world: a mode for every
# session, or one per call, the last one for all that follow.
NPX = r'''#!PYTHON
import hashlib, json, os, signal, sys, time
a = sys.argv[1:]; W = os.environ["WORLD"]; say = lambda f, **k: open(os.path.join(W, f), "a").write(json.dumps(k) + "\n")
if a[0] == "-y": a = a[1:]
assert a.pop(0) == "@flop-labs/cli@0.12.2"
def fail(m, channel=None, code=1): print(json.dumps({"ok": False, "code": "SESSION_FAILED", "message": m, "channel": channel, "recovery": "no channel reported"}, indent=2), file=sys.stderr); sys.exit(code)
o = {a[i]: a[i + 1] for i in range(len(a) - 1) if a[i].startswith("--")}; words = [x for i, x in enumerate(a) if not x.startswith("--") and (i == 0 or a[i - 1] not in o or a[i - 1] == "--json")]
known = {"--network", "--keystore", "--password-env", "--type", "--out", "--miner", "--model", "--prompt", "--max-flop", "--max-tokens", "--max-duration", "--via", "--indexer", "--endpoint", "--json"}
if set(o) - known: print("error: unknown option", set(o) - known, file=sys.stderr); sys.exit(1)
def password():
    if "--password-env" not in o: fail("--password-env is required with --keystore")
    if not os.environ.get(o["--password-env"]): fail("keystore password environment variable is unset: " + o["--password-env"])
    return hashlib.sha256(os.environ[o["--password-env"]].encode()).hexdigest()
if words[:2] == ["keys", "generate"]:
    open(o["--out"], "w").write(json.dumps({"address": "ADDRESS", "encoded": password(), "type": o["--type"]})); print("saved", o["--out"]); sys.exit()
try: key = json.load(open(o["--keystore"]))
except FileNotFoundError: fail(f"ENOENT: no such file or directory, open '{o['--keystore']}'")
if key.get("encoded") != password(): fail("invalid Polkadot keystore or incorrect password")
if words[:2] == ["faucet", "request"]: print("funded"); sys.exit()
assert words[:2] == ["session", "run"] and "--json" in a and o["--network"] == "testnet" and o["--via"] == "offer", a
modes = open(os.path.join(W, "cli")).read().split(); say("calls", prompt=o["--prompt"], miner=o["--miner"], escrow=o["--max-flop"])
mode = modes[min(len(open(os.path.join(W, "calls")).readlines()), len(modes)) - 1]; how, _, arg = mode.partition(":")
if how == "nooffer": fail("no live signed offer matches the miner")
if how == "norpc": fail("RPC unreachable: could not connect to wss://testnet.flop.network: [object ErrorEvent]")
if how == "fee": fail("direct session open refused: chain fee multiplier 59.6x exceeds ceiling 50x")
if how == "funds": say("fees", miner=o["--miner"]); fail('direct session open failed: Tx failed: {"token":"FundsUnavailable"}')
if how == "fees1010": fail("transaction submission failed: 1010: Invalid Transaction: Inability to pay some fees , e.g. account balance too low")
if how == "silent": sys.exit(int(arg or 1))
if how == "junk": sys.stdout.buffer.write(b"\xff\xfe\x00{{{ not json \xc3\x28 }\n" * 3); sys.exit(int(arg or 0))
if how == "npm": print("npm error code ENOTFOUND\nnpm error network request to https://registry.npmjs.org failed", file=sys.stderr); sys.exit(1)
if how == "fail": fail("miner acknowledgement timed out")
if how == "full": say("fees", miner=o["--miner"]); fail(f"direct session open failed: computeChannel.{arg or 'MinerCapacityFullyReserved'}: D-0542")
ch = "0x" + hashlib.sha256(f"{o['--prompt']}{o['--miner']}{time.time_ns()}".encode()).hexdigest(); say("opened", channel=ch, miner=o["--miner"], at=int(time.time() * 1000) + 1, escrow=o["--max-flop"])
if how == "stubborn": signal.signal(signal.SIGTERM, signal.SIG_IGN)
if how == "hang": time.sleep(60)
if how == "wait" or how == "stubborn": time.sleep(float(arg))
if how == "unpaid": fail("direct session failed; on-chain recovery failed", ch)
if how == "dies": sys.exit(137)
say("paid", prompt=o["--prompt"], miner=o["--miner"], channel=ch, escrow=o["--max-flop"])
if how == "paiddies": os.kill(os.getpid(), signal.SIGKILL)
reply = ("A fine answer, with an é and a 日本. " * 60) if how != "short" else "Yes."
out = json.dumps({"reply": reply * (9000 if how == "huge" else 1), "channel": ch, "settle_tx": "0x5e771e", "completion_tokens": 812, "finish_reason": "stop", "cooperative": True, "verified_turns": 1})
print(out[:40] if how == "half" else out)
'''
# gh, for examples/github_digest.py
GH = r'''#!PYTHON
import json, os, sys
how = open(os.path.join(os.environ["WORLD"], "gh")).read()
if how == "login": print("To get started with GitHub CLI, please run:  gh auth login", file=sys.stderr); sys.exit(4)
if how == "junk": print("<html>"); sys.exit()
if sys.argv[2] == "list": print(json.dumps([] if how == "none" else [{"number": n, "author": {"login": w}} for n, w in ((7, "ann"), (9, "me"), (8, "ben"))])); sys.exit()
n = int(sys.argv[3]); print(json.dumps({"title": f"Issue {n} «é»", "body": f"The body of issue {n} says a lot. " * 60, "url": f"https://example.org/{n}", "comments": []}))
'''
class Net(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_POST(self): self.key = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["params"][0]; self.do_GET()
    def do_GET(self):
        w = self.server.world; who = self.path.split("/")[1]; how = w.net.get(who, "ok"); w.asked[who] += 1
        if how == "slow": time.sleep(1)
        if how == "hangup": self.close_connection = True; return
        body = b"<html>502 Bad Gateway</html>" if how in ("garbage", "503") else json.dumps({"none": {}, "null": None, "number": 7, "text": "maintenance", "empty": {"offers": [], "data": [], "result": None},
                "odd": {"offers": [None, 7, "x", [], {}, {"offer": 5}, {"offer": {"miner": 5}}, {"offer": {"miner": "5Odd", "minEscrow": "a lot", "maxDuration": "long"}, "model_slug": "qwen/qwen3-14b", "endpoint": "https://x"},
                                   {"offer": {"miner": "5Odd2", "minEscrow": "1", "maxDuration": 3600}, "model_slug": "qwen/qwen3-14b", "endpoint": 7}], "data": [None, 7], "result": "zzz"}}.get(how, getattr(self, who)())).encode()
        try: self.send_response(503 if how == "503" else 200); self.end_headers(); self.wfile.write(body)
        except OSError: pass
    def hayes(self): return {"offers": [self.offer(i) for i in range(self.server.world.offers)]}
    def flopmesh(self): return {"data": [self.offer(i) for i in range(3, self.server.world.offers + 2)]}
    def offer(self, i): return {"offer": {"miner": f"5Miner{i}", "minEscrow": str(5 * 10 ** 17 + i * 10 ** 16), "maxDuration": 3600}, "model_slug": "qwen/qwen3-14b", "endpoint": f"https://m{i}.example"}
    def rpc(self):
        flop = lambda x: int(x * 10 ** 18).to_bytes(16, "little"); w = self.server.world; x = flop(w.fee)
        if not self.key.startswith("0x3f1467a0"): assert self.key.endswith(hashlib.blake2b(KEY, digest_size=16).hexdigest() + KEY.hex()); x = None if w.flop is None else bytes(16) + flop(w.flop + 3) + flop(0) + flop(3) + bytes(16)      # 3 FLOP are frozen
        return {"jsonrpc": "2.0", "id": 1, "result": x and "0x" + x.hex()}
    def explorer(self):
        w = self.server.world
        if self.path.endswith("?limit=1"): return {"data": [dict(openedAt=int((time.time() - w.lag) * 1000))]}            # the newest channel of the whole network
        opened = w.read("opened") if not w.lag else []; paid = {x["channel"] for x in w.read("paid")}
        if "/events" not in self.path:
            miner = self.path.split("miner=")[-1]; before = [dict(channelId="0x" + "b" * 64, agent="5SomebodyElse", miner=miner, openedAt=1, updatedAt=2, escrow="1", paymentStatus="PAID")]; return {"data": [dict(channelId=x["channel"], agent=ME, miner=x["miner"], openedAt=x["at"], updatedAt=x["at"], escrow="500000000000000000", paymentStatus="LOCKED") for x in reversed(opened) if x["miner"] == miner] + before}
        ch = self.path.split("/")[-2]; x = next(x for x in opened if x["channel"] == ch); units = str(int(float(x["escrow"]) * 10)); fate = w.fate if ch not in paid else "paid"
        row = lambda e, head="finalized", **k: dict(event="computeChannel." + e, observationHead=head, extrinsicHash="0x7a", data=dict(channelId=ch, **k)); rows = [row("ChannelOpened", escrow=units)]
        rows += {"paid": [row("Settled")], "refunded": [row("TimedOutRefunded", refunded=units)], "partial": [row("TimedOutRefunded", refunded="1")], "not final": [row("TimedOutRefunded", "best", refunded=units)],
                 "gave up": [row("CapacityReservationDropped")]}.get(fate, [])
        return {"data": rows}

# In the copy only: the fake network's addresses, no pauses, and answers from the explorer within a second. FAST may hold more.
SETUP = '''    exec(os.environ["SETUP"])\n'''
class World:
    def __init__(self, offers=6):
        self.t = os.path.realpath(tempfile.mkdtemp()); self.d = os.path.join(self.t, "my flop (prompts) é"); self.w = os.path.join(self.t, "world"); self.bin = os.path.join(self.t, "bin"); [os.mkdir(x) for x in (self.d, self.w, self.bin)]
        for f in FILES: shutil.copy(os.path.join(ROOT, f), self.d)
        for f in ("examples", "docs"): shutil.copytree(os.path.join(ROOT, f), os.path.join(self.d, f), ignore=shutil.ignore_patterns("my-miners.txt", "__pycache__", "*.db*"))
        guard = 'if __name__ == "__main__":\n'; src = self.text("floponce.py"); assert src.count(guard) == 1; self.put("floponce.py", src.replace(guard, guard + SETUP))
        for name, text in (("npx", NPX), ("gh", GH)): self.tool(name, text.replace("PYTHON", sys.executable).replace("ADDRESS", ME))
        self.tool("python3", f'#!/bin/sh\nexec {shlex.quote(sys.executable)} "$@"\n')
        self.net, self.asked, self.fee, self.fate, self.offers, self.lag, self.flop = {}, collections.Counter(), 1.5, "open", offers, 0, 100; self.mode("ok"); self.gh("ok")
        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Net); self.srv.daemon_threads = True; self.srv.world = self; threading.Thread(target=self.srv.serve_forever, daemon=True).start(); url = f"http://127.0.0.1:{self.srv.server_port}"
        setup = (f"DEFAULT_INDEXERS[:] = ['{url}/hayes', '{url}/flopmesh']; DEFAULT_RPC = '{url}/rpc'; EXPLORER = '{url}/explorer'; LOOK_AT, CHECK, GRACE, AGAIN, ASK, LAST_LOOK = (.05, .2, .5, 1), .2, .3, .2, 3, 4\n"
                 "if 'run' in sys.argv: sys.argv += [x for k, v in (('--gap', '0'), ('--wait', '1'), ('--max-waits', '1')) if k not in sys.argv for x in (k, v)]\n")
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("FLOP", "TERM_PROGRAM"))}; self.env.update(WORLD=self.w, SETUP=setup, FLOP_PW=PW, PATH=self.bin + os.pathsep + os.environ["PATH"], PYTHONDONTWRITEBYTECODE="1", HOME=self.t, TERM="xterm")
    def close(self): self.srv.shutdown(); self.srv.server_close(); shutil.rmtree(self.t, True)
    def __enter__(self): return self
    def __exit__(self, *a): self.close()
    def path(self, f): return os.path.join(self.d, f)
    def text(self, f): return pathlib.Path(self.path(f)).read_text(encoding="utf-8")
    def put(self, f, text): pathlib.Path(self.path(f)).write_bytes(text if isinstance(text, bytes) else text.encode())
    def jobs(self, n=3, f="jobs.jsonl"): self.put(f, "".join(json.dumps(dict(id=f"line-{i}", prompt=f"Question {i}: how do payment channels work, in about 200 words?", max_tokens=600)) + "\n" for i in range(1, n + 1)))
    def tool(self, name, text): p = pathlib.Path(self.bin, name); p.write_text(text); p.chmod(0o755)
    def mode(self, how): pathlib.Path(self.w, "cli").write_text(how)
    def gh(self, how): pathlib.Path(self.w, "gh").write_text(how)
    def wallet(self): assert self.sh("npx @flop-labs/cli@0.12.2 keys generate --type sr25519 --out my-testnet-wallet.json --password-env FLOP_PW")[0] == 0
    def read(self, f): p = pathlib.Path(self.w, f); return [json.loads(l) for l in p.read_text().splitlines()] if p.exists() else []
    def paid(self): return collections.Counter(x["prompt"] for x in self.read("paid"))
    def states(self, db="floponce.db"):
        c = sqlite3.connect(self.path(db)); r = [x for x in c.execute("SELECT line, state FROM attempts ORDER BY id")]; c.close(); return r
    def sh(self, cmd, stdin="", timeout=60, limit=None, **env):
        """A command, typed in the project's folder -> (exit code, stdout, stderr). No command ever ends in a traceback."""
        p = subprocess.run(["bash", "-c", cmd], cwd=self.d, env=dict(self.env, **env), input=stdin, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout, preexec_fn=(lambda: resource.setrlimit(resource.RLIMIT_FSIZE, (limit, limit))) if limit else None)
        if "Traceback" in p.stderr + p.stdout: raise AssertionError(f"{cmd}\n{p.stdout[-600:]}\n{p.stderr[-1500:]}")
        return p.returncode, p.stdout, p.stderr
    def start(self, cmd, **env): return subprocess.Popen(shlex.split(cmd), cwd=self.d, env=dict(self.env, **env), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8")
    def until(self, what, timeout=20):
        t0 = time.time()
        while True:
            try:
                if what(): return
            except sqlite3.Error: pass
            if time.time() - t0 > timeout: raise AssertionError("it never happened")
            time.sleep(.05)
RUN = "python3 floponce.py run jobs.jsonl --keystore my-testnet-wallet.json --password-env FLOP_PW"

def commands(text):
    """The commands in the code blocks of a guide, without their comments."""
    out, fence = [], None
    for l in map(str.strip, text.splitlines()):
        if l.startswith("```"): fence = l if fence is None else None
        elif l and fence == "```": out.append(re.sub(r"\s{2,}#.*", "", l))
    return out

class E2E(unittest.TestCase):
    def world(self, *a, wallet=True, jobs=3, **k):
        w = World(*a, **k); self.addCleanup(w.close)
        if wallet: w.wallet()
        if jobs: w.jobs(jobs)
        return w
    def each(self, f, cases, workers=6):
        """f(case) for every case, some at a time: each has a world of its own."""
        with ThreadPoolExecutor(workers) as pool:
            for case, r in [(c, pool.submit(f, c)) for c in cases]:
                with self.subTest(case=case): r.result()
    def talk(self, w, cmd, steps, **env): return test_start.talk(shlex.split(cmd), steps, w.d, dict(w.env, **env))

    # ---------- the first hour of a new user ----------
    def test_the_quick_start_word_for_word(self):
        w = self.world(wallet=False, jobs=0); quick = w.text("README.md").split("## Quick start")[1].split("\n## ")[0]; cmds = commands(quick); w.env.pop("FLOP_PW")
        self.assertEqual([c.split()[0] + " " + c.split()[1] for c in cmds], ["git clone", "read -rs", "npx @flop-labs/cli@0.12.2", "npx @flop-labs/cli@0.12.2", "python3 start.py", "python3 floponce.py", "python3 floponce.py"])
        rc, out, err = w.sh("python3 start.py"); self.assertEqual(rc, 1); self.assertIn("There is no my-testnet-wallet.json", err)
        for c in cmds[2:4]: self.assertIn(c, err)           # start.py and the README say the same
        for c in cmds[5:7]:                                 # too early: a sentence, and no empty ledger or page
            rc, out, err = w.sh(c); self.assertEqual((rc, out), (1, ""), c); self.assertIn("no ledger at floponce.db: start a run first", err)
        self.assertFalse([f for f in os.listdir(w.d) if f.startswith(("floponce.db", "results"))])
        rc, out, err = w.sh("\n".join(cmds[1:4]) + "\necho \"[$FLOP_PW]\"", stdin=PW + "\n"); self.assertEqual(rc, 0, err); self.assertIn(f"funded\n[{PW}]", out); self.assertTrue(os.path.exists(w.path("my-testnet-wallet.json")))
        rc, out = self.talk(w, cmds[4], [("Number, or q to quit [1]: ", b"\r"), ("[y/N] ", b"y\r"), ("Wallet password: ", PW.encode() + b"\r")]); self.assertEqual(rc, 0, out); self.assertNotIn("Traceback", out)
        self.assertEqual(list(w.paid().values()), [1]); self.assertIn("Read the replies: " + cmds[6].replace("floponce.py ", "floponce.py --db floponce.db "), out); self.assertNotIn(PW, out)      # the README's own command, word for word
        rc, out, err = w.sh(cmds[5]); self.assertIn("settled      1  ", out); rc, out, err = w.sh(cmds[6]); self.assertEqual(out, "wrote results.md\n"); self.assertIn("1 of 1 lines answered", w.text("results.md")); self.assertIn("é and a 日本", w.text("results.md"))
        rc, out = self.talk(w, "python3 start.py jobs.jsonl", []); self.assertIn("nothing to run.\nPaid: 1.", out.replace("\r", "")); self.assertEqual(sum(w.paid().values()), 1)
    def test_every_command_of_the_guides_runs(self):
        w = self.world(jobs=1); w.mode("unpaid"); w.sh(RUN); w.mode("ok"); done = []      # line-1 is held: something to check and to resolve
        for f in ("README.md", "docs/REFERENCE.md", "examples/README.md"):
            for c in commands(w.text(f)):
                if c.startswith(("git clone", "read ", "npx ", "floponce ", "chmod", "ln ")): continue
                c = c.replace("issue-3744", "line-1").replace("other.db", "floponce.db"); done.append(c)
                if "start.py" in c or c == "python3 floponce.py": rc, out = self.talk(w, c, [("Number", b"q\r")] if c.split()[1:3] in (["start.py"], ["start.py", "--dry-run"], ["start.py", "--max-flop"]) else [("[y/N] ", b"n\r")] if "start.py" in c else [("quit", b"q")])
                elif "watch" in c: rc, out = self.talk(w, c, [("quit", b"q")])
                else: rc, out, err = w.sh(c); out += err
                self.assertEqual(rc, int("isn't held" in out and "resolve" in c), f"{f}: {c}\n{out[-1500:]}"); self.assertNotIn("Traceback", out, c)
        self.assertGreater(len(done), 20); self.assertTrue(all(n == 1 for n in w.paid().values()))
        self.assertEqual(w.sh('chmod +x floponce.py && mkdir -p ~/.local/bin && ln -s "$PWD/floponce.py" ~/.local/bin/floponce && PATH=~/.local/bin:$PATH floponce watch')[0], 0)
    def test_an_agent_runs_agents_md_word_for_word_without_a_terminal(self):
        w = self.world(jobs=1); ready, dry, run, status, tail, export = commands(w.text("AGENTS.md"))
        self.assertEqual(w.sh(ready)[:2], (0, "ready\n")); self.assertEqual(w.sh(ready, FLOP_PW="")[:2], (1, ""))
        rc, out, err = w.sh(dry); self.assertEqual(rc, 0, err); self.assertIn("DRY line-1", out); self.assertIn("fee multiplier now: 1.5x", out); self.assertEqual(w.read("calls"), [])
        self.assertEqual(run.split(" > ")[0], "nohup " + dry.replace("python3 ", "python3 -u ").replace(" --dry-run", ""))      # the user said yes to exactly this
        self.assertEqual(w.sh(run + " wait $!")[0], 0); self.assertEqual(list(w.paid().values()), [1])
        self.assertIn("settled      1  ", w.sh(status)[1]); rc, out, err = w.sh(tail); self.assertEqual(rc, 0); self.assertIn("line-1", out); self.assertNotIn(PW, out)
        self.assertEqual(w.sh(export)[0], 0); row = json.loads(w.text("results.jsonl")); self.assertEqual(list(row), ["id", "state", "model", "channel", "settle_tx", "reply"]); self.assertIn("A fine answer", row["reply"])
        w.sh(run + " wait $!"); self.assertEqual(list(w.paid().values()), [1])                    # started twice, paid once
        w = self.world(jobs=1); w.mode("wait:30"); w.sh(run + " echo $! > pid"); w.until(lambda: w.read("opened")); w.sh("kill $(cat pid)")      # `kill` works under nohup, and holds the line
        w.until(lambda: "HELD line-1" in w.sh(status)[1]); self.assertEqual(w.states(), [("line-1", "opening")]); self.assertFalse(w.read("paid"))
    def test_the_flop_per_job_is_the_users_and_a_line_can_only_lower_it(self):
        line = lambda i, **k: json.dumps(dict(id=f"line-{i}", prompt=f"Question {i}: what is an escrow?", max_tokens=600, **k)) + "\n"; w = self.world(offers=9)      # minimums from 0.5 to 0.58: 0.5 or 0.6 FLOP
        w.put("jobs.jsonl", line(1, max_flop=.5) + line(2, max_flop=50) + line(3)); rc, out, err = w.sh(RUN + " --max-flop 0.6 --min-pool 1"); self.assertEqual(rc, 0, out + err)
        self.assertIn("1 line with a max_flop above --max-flop: the limit stays 0.6 FLOP", out); cost = {x["prompt"][9]: float(x["escrow"]) for x in w.read("paid")}; self.assertEqual(sorted(cost), ["1", "2", "3"]); self.assertEqual(cost["1"], .5); self.assertLessEqual(max(cost.values()), .6)
        w = self.world(); w.put("jobs.jsonl", line(1, max_flop=.2) + line(2)); rc, out, err = w.sh(RUN); self.assertIn("0 eligible offers at 0.2 FLOP or less (< 3); waiting", out); self.assertFalse(w.read("calls"))      # nothing that cheap: it waits, and never pays more
        for bad in ("0", "-1", '"2"', "true", "NaN", "Infinity", "1e999", "[1]", "{}"):
            w.put("jobs.jsonl", line(1)[:-2] + f', "max_flop": {bad}}}\n'); rc, out, err = w.sh(RUN + " --dry-run"); self.assertEqual((rc, out), (1, ""), bad); self.assertIn("jobs.jsonl:1: 'max_flop' must be a number above 0", err)
    def test_start_takes_the_flop_per_session(self):
        w = self.world(jobs=2); w.put("jobs.jsonl", w.text("jobs.jsonl") + json.dumps(dict(id="cheap", prompt="What is an escrow?", max_tokens=600, max_flop=.5)) + "\n")
        rc, out = self.talk(w, "python3 start.py jobs.jsonl --max-flop 2.5", [("[y/N] ", b"n\r")]); self.assertEqual(rc, 0, out); self.assertIn("Up to 5.5 FLOP of escrow", out)      # 2.5 + 2.5 + 0.5
        rc, out = self.talk(w, "python3 start.py jobs.jsonl", [("[y/N] ", b"n\r")]); self.assertIn("Up to 2.5 FLOP of escrow", out)                                                 # 1 + 1 + 0.5
        rc, out, err = w.sh("python3 start.py batch --max-flop 3"); self.assertEqual(rc, 2); self.assertIn("--max-flop 3 ", out)                                                  # an example's own 1 FLOP is only the default
        for bad in ("0", "-1", "nan", "x"): self.assertEqual(w.sh(f"python3 start.py batch --max-flop={bad}")[0], 2, bad)
        self.assertFalse(w.read("calls"))
    def test_the_files_for_agents_link_only_to_what_exists(self):
        for f in ("AGENTS.md", "llms.txt"):
            links = re.findall(r"\]\(([^)]+)\)", pathlib.Path(ROOT, f).read_text(encoding="utf-8")); self.assertGreater(len(links), 3, f)
            for l in links:
                path, _, part = l.partition("#"); text = pathlib.Path(ROOT, path).read_text(encoding="utf-8")
                if part: self.assertIn(part, [re.sub(r"[^\w\- ]", "", h).strip().lower().replace(" ", "-") for h in re.findall(r"^#+ (.*)$", text, re.M)], l)
    def test_a_wallet_that_cant_be_used_stops_the_run_and_costs_no_try(self):
        for cmd, env, says in ((RUN, dict(FLOP_PW="wrong"), "incorrect password"), (RUN, dict(FLOP_PW=""), "FLOP_PW"), (RUN.replace(" --password-env FLOP_PW", ""), {}, "--password-env"), (RUN.replace("my-testnet", "no"), {}, "no-wallet.json")):
            w = self.world()
            for _ in range(4): rc, out, err = w.sh(cmd, **env); self.assertIn(says, out + err); self.assertEqual(rc, 1)
            self.assertLessEqual(len(w.read("calls")), 0); self.assertFalse([s for _, s in (w.states() if os.path.exists(w.path("floponce.db")) else []) if s != "noffer"])
            self.assertEqual(w.sh(RUN)[0], 0); self.assertEqual(sorted(w.paid().values()), [1, 1, 1])      # four typos later everything still works
        w = self.world(); rc, out = self.talk(w, "python3 start.py jobs.jsonl", [("[y/N] ", b"y\r"), ("Wallet password: ", b"typo\r")], FLOP_PW=""); self.assertIn("incorrect password", out); self.assertFalse(w.read("opened"))
    def test_a_wallet_without_flop_stops_the_run_at_the_first_open(self):
        for mode in ("funds", "fees1010"):
            w = self.world(); w.mode(mode); rc, out, err = w.sh(RUN); self.assertEqual(len(w.read("calls")), 1, out); self.assertIn("wallet", out); self.assertEqual(rc, 1); self.assertEqual(w.states(), [("line-1", "failed")])
            w.mode("ok"); self.assertEqual(w.sh(RUN)[0], 0); self.assertEqual(sorted(w.paid().values()), [1, 1, 1])
    def test_an_open_that_the_wallet_cant_pay_is_never_tried(self):
        for flop, fee, says in ((1, 45, "the wallet has 1.00 FLOP; an open takes about 0.54 in fees now and 0.5 or more of escrow"), (None, 1, "the wallet has 0.00 FLOP"), (0.4, 1, "0.40 FLOP")):
            w = self.world(); w.flop, w.fee = flop, fee; rc, out, err = w.sh(RUN); self.assertEqual((rc, w.read("calls"), w.states()), (1, [], []), out); self.assertIn(says, out)
            w.flop = 50; self.assertEqual(w.sh(RUN)[0], 0); self.assertEqual(sorted(w.paid().values()), [1, 1, 1])
        for pick in ("random", "fast"):                                                     # only one offer fits: 0.5 and its fee, not 0.6
            w = self.world(jobs=1); w.flop, w.fee = 0.65, 10; rc, out, err = w.sh(f"{RUN} --pick {pick}"); self.assertEqual((rc, [x["miner"] for x in w.read("paid")]), (0, ["5Miner0"]), out)
    def test_the_dry_run_says_what_the_fees_would_do(self):
        w = self.world(); rc, out, err = w.sh(RUN + " --dry-run"); self.assertIn("1.5x", out.splitlines()[-1]); self.assertNotIn("wait", out.splitlines()[-1])
        w.fee = 99.9; rc, out, err = w.sh(RUN + " --dry-run"); self.assertIn("99.9x", out.splitlines()[-1]); self.assertIn("A run waits while it is above 50x", out.splitlines()[-1]); self.assertEqual(rc, 0)
        w.fee = 60; self.assertIn("60.0x. The official CLI opens nothing above 50x", w.sh(RUN + " --dry-run --max-fee-multiplier 99")[1].splitlines()[-1]); self.assertIn("60.0x\n", w.sh(RUN + " --dry-run --max-fee-multiplier 99 --cli x")[1]); w.fee = 99.9
        rc, out = self.talk(w, "python3 start.py jobs.jsonl", [("99.9x", b""), ("[y/N] ", b"n\r")]); self.assertFalse(w.read("calls"))
        for how in ("503", "garbage", "hangup", "odd"): w.net["rpc"] = how; rc, out, err = w.sh(RUN + " --dry-run"); self.assertEqual((rc, len(out.splitlines())), (0, 3), (how, out))
    def test_without_node_nothing_is_held(self):
        w = self.world(); os.remove(os.path.join(w.bin, "npx")); path = w.bin + ":/usr/bin:/bin"
        if shutil.which("npx", path=path): self.skipTest("npx is in the system's own folder")
        rc, out, err = w.sh(RUN, PATH=path); self.assertEqual(rc, 1); self.assertIn("Node.js", out + err); self.assertNotIn("HELD", out + err)
        self.assertFalse([s for _, s in (w.states() if os.path.exists(w.path("floponce.db")) else []) if s != "noffer"])
        rc, out, err = w.sh(RUN + " --cli ./no-such-cli"); self.assertEqual(rc, 1); self.assertIn("no-such-cli", out + err); self.assertFalse([s for _, s in w.states() if s != "noffer"])

    # ---------- the examples, for real ----------
    def test_every_example_from_dry_run_to_bug_report(self):
        def example(name):
            with World() as w:
                w.wallet(); text = w.text("examples/README.md"); cmds = commands(text); dry = next(c for c in cmds if f"--db {name}.db run" in c); real = dry.replace(" --dry-run", ""); n = len(w.text(f"examples/{name}.jsonl").splitlines()); assert dry != real
                if "--exclude" in dry: rc, out, err = w.sh(dry); self.assertEqual(rc, 1); self.assertIn("examples/my-miners.txt", err); self.assertEqual(w.sh(next(c for c in cmds if c.startswith("cp ")))[0], 0)
                rc, out, err = w.sh(dry); self.assertEqual((rc, out.count(" DRY ")), (0, n), err); self.assertFalse(w.read("calls"))
                w.mode("unpaid ok"); rc, out, err = w.sh(real); self.assertEqual(rc, 0, out + err); self.assertEqual(sum(w.paid().values()), n - 1)      # the first line is held
                db = f"python3 floponce.py --db {name}.db "; reg = " --registry work.db" if "--registry" in real else ""; first = json.loads(w.text(f"examples/{name}.jsonl").splitlines()[0])["id"]
                self.assertIn(f"HELD {first}:", w.sh(db + "status")[1]); self.assertIn("HELD", w.sh(db + "watch --once")[1]); self.assertIn("still HELD", w.sh(db + "check" + reg)[1])
                rc, out, err = w.sh(real); self.assertEqual(sum(w.paid().values()), n - 1)                                  # started again: nothing is paid
                w.fate = "refunded"; self.assertIn(f"{first}: REFUNDED", w.sh(db + "check" + reg)[1]); rc, out, err = w.sh(real); self.assertEqual(sorted(w.paid().values()), [1] * n, out)
                rc, out, err = w.sh(real); self.assertEqual(sum(w.paid().values()), n); self.assertEqual(w.sh(db + "check")[1], "No held lines.\n")
                self.assertEqual(w.sh(db + f"render --jobs examples/{name}.jsonl --out results-{name}.md")[0], 0); self.assertIn(f"{n} of {n} lines answered", w.text(f"results-{name}.md"))
                self.assertEqual(w.sh(db + "export --out results.jsonl")[0], 0); self.assertEqual(collections.Counter(json.loads(l)["state"] for l in w.text("results.jsonl").splitlines()), {"settled": n, "refunded": 1})
                rc, out, err = w.sh(f"python3 examples/bug_report.py {name}.db"); self.assertEqual(rc, 0); self.assertIn(f"{n + 1} attempts, {n} settled, 1 shown", out); self.assertIn("refunded", out); self.assertEqual(w.sh(f"python3 examples/bug_report.py {name}.db --all")[1].count("\n| 20"), n + 1)
        self.each(example, ("batch", "unattended", "miner", "probe"))
    def test_start_runs_every_example_and_never_twice(self):
        def example(name):
            with World() as w:
                w.wallet(); n = len(w.text(f"examples/{name}.jsonl").splitlines())
                rc, out = self.talk(w, f"python3 start.py {name}", [("[y/N] ", b"y\r")]); self.assertEqual((rc, sorted(w.paid().values())), (0, [1] * n), out[-1500:]); self.assertIn(f"results-{name}.md", out)
                rc, out = self.talk(w, f"python3 start.py {name}", []); self.assertIn("nothing to run", out); self.assertEqual(sum(w.paid().values()), n); self.assertFalse(os.path.exists(w.path("floponce.db")))
        self.each(example, ("batch", "unattended", "miner", "probe"))
    def test_bug_report_of_an_odd_ledger(self):
        w = self.world(jobs=0); bug = "python3 examples/bug_report.py "
        self.assertEqual(w.sh(bug + "nope.db")[0], 1); w.put("text.db", "not a database, but long enough to be read as one" * 30); w.put("empty.db", ""); sqlite3.connect(w.path("other.db")).execute("CREATE TABLE t(x)").connection.close(); os.mkdir(w.path("dir.db"))
        for f in ("text.db", "empty.db", "other.db", "dir.db"): rc, out, err = w.sh(bug + f); self.assertEqual((rc, out), (1, ""), f); self.assertIn(f, err)
        w.jobs(1); w.mode("fail"); w.sh(RUN + " --tries 1"); os.rename(w.path("floponce.db"), w.path("50% off? #1.db")); rc, out, err = w.sh(bug + "'50% off? #1.db'"); self.assertIn("miner acknowledgement timed out", out, err)
    def test_github_digest(self):
        w = self.world(jobs=0); cmd = "python3 examples/github_digest.py --repo flop-labs/network --n 15 --skip-author me > digest.jsonl"
        self.assertEqual(w.sh(cmd)[0], 0); self.assertEqual([json.loads(l)["id"] for l in w.text("digest.jsonl").splitlines()], ["issue-8", "issue-7"])
        self.assertEqual(w.sh(RUN.replace("jobs.jsonl", "digest.jsonl") + " --registry work.db")[0], 0); self.assertEqual(sorted(w.paid().values()), [1, 1]); self.assertEqual(w.sh("python3 floponce.py render --jobs digest.jsonl --out results.md")[0], 0); self.assertIn("## #7: Issue 7 «é»", w.text("results.md"))
        for how, says in (("login", "gh auth login"), ("junk", "gh"), ("none", "no issue")): w.gh(how); rc, out, err = w.sh(cmd); self.assertEqual((rc, w.text("digest.jsonl")), (1, ""), how); self.assertIn(says, err)
        os.remove(os.path.join(w.bin, "gh")); self.assertIn("This needs the GitHub CLI", subprocess.run([sys.executable, w.path("examples/github_digest.py"), "--repo", "a/b"], env=dict(w.env, PATH=w.bin), capture_output=True, text=True).stderr)

    # ---------- options ----------
    GOOD = {"--keystore": "my-testnet-wallet.json", "--password-env": "FLOP_PW", "--model": "qwen/qwen3-14b", "--max-flop": "1.5", "--max-tokens": "700", "--duration": "1300", "--cap": "3", "--tries": "2", "--per-miner": "2", "--min-pool": "2",
            "--indexer": None, "--exclude": "ex.txt", "--pick": "fast", "--max-gn": "250000", "--ratio": "3.5", "--min-chars": "0", "--gap": "0", "--wait": "1", "--max-waits": "2", "--max-misses": "5", "--registry": "work.db", "--wallet-lock": "wallet.lock",
            "--wallet-stop-file": "stop", "--rpc": None, "--max-fee-multiplier": "40", "--cli": None}
    BAD = {"--max-flop": ("nan", "inf", "0", "-1", "two"), "--max-tokens": ("0", "-5", "1.5", "x"), "--duration": ("0", "-1", "1h"), "--cap": ("-1", "x"), "--tries": ("-1", "x"), "--per-miner": ("-1", "x"), "--min-pool": ("-1", "x"), "--pick": ("slow",),
           "--max-gn": ("0", "x"), "--ratio": ("nan", "0", "-1", "x"), "--min-chars": ("-1", "x"), "--gap": ("-1", "nan", "1e300", "x"), "--wait": ("-1", "x"), "--max-waits": ("-1", "x"), "--max-misses": ("-1", "x"), "--max-fee-multiplier": ("nan", "0", "-1", "x")}
    def test_every_option_takes_a_valid_value_and_refuses_an_invalid_one(self):
        w = self.world(); w.put("ex.txt", "5Miner0  mine\n"); flags = set(re.findall(r"(?m)^  (--[a-z-]+)", w.sh("python3 floponce.py run --help")[1]))
        self.assertEqual(flags, set(self.GOOD) | {"--no-explorer", "--dry-run", "--live", "--plain"})                       # a new option needs a row here
        rc, out, err = w.sh("python3 floponce.py run jobs.jsonl --live --plain " + " ".join(f"{k} {v}" for k, v in self.GOOD.items() if v)); self.assertEqual(rc, 0, out + err); self.assertEqual(sorted(w.paid().values()), [1, 1, 1]); self.assertFalse(os.path.exists(w.path("wallet.lock")))
        self.assertNotIn("5Miner0", {x["miner"] for x in w.read("calls")}); url = f"http://127.0.0.1:{w.srv.server_port}"
        rc, out, err = w.sh(RUN + f" --indexer {url}/hayes --indexer {url}/flopmesh --rpc {url}/rpc --cli 'npx -y @flop-labs/cli@0.12.2' --no-explorer"); self.assertEqual(rc, 0, out + err)
        before = len(w.read("calls")); os.remove(w.path("floponce.db"))
        def bad(case): rc, out, err = w.sh(f"{RUN} {case[0]} {case[1]}"); self.assertEqual((rc, out), (2, ""), case); self.assertIn(f"argument {case[0]}: ", err)
        self.each(bad, [(k, v) for k, vs in self.BAD.items() for v in vs]); self.assertEqual(len(w.read("calls")), before); self.assertFalse(os.path.exists(w.path("floponce.db")))
        for extra, says in (("--exclude none.txt", "none.txt"), ("--exclude .", "can't read . "), ("--registry no/dir/work.db", "no/dir/work.db"), ("--registry jobs.jsonl", "jobs.jsonl"), ("--registry floponce.db", "--registry"), ("--wallet-lock no/dir/lock", "--wallet-lock"), ("--wallet-stop-file stop", "--wallet-lock"), ("--pick fast --no-explorer", "--no-explorer")):
            rc, out, err = w.sh(f"{RUN} {extra}"); self.assertEqual((rc, len(w.read("calls"))), (1, before), (extra, out, err)); self.assertIn(says, err)
        for cmd, rc_ in (("miners --max-flop nan", 2), ("miners --duration x", 2), ("miners --exclude none.txt", 1), ("miners --model no/such", 0), ("render --out r.md --min-chars -1", 2), ("render --out r.md --ratio 0", 2), ("resolve line-1", 2), ("resolve line-1 --settled --retry", 2), ("resolve", 2), ("export", 2), ("nonsense", 2), ("watch --nonsense", 2), ("--db", 2)):
            self.assertEqual(w.sh(f"python3 floponce.py {cmd}")[0], rc_, cmd)
    def test_commands_that_read_never_create_a_ledger(self):
        w = self.world(); before = sorted(os.listdir(w.d))
        for cmd in ("status", "check", "watch", "watch --once", "render --out r.md", "export --out r.jsonl", "resolve line-1 --retry", "resolve line-1 --settled"):
            rc, out, err = w.sh(f"python3 floponce.py --db typo.db {cmd}"); self.assertEqual((rc, out), (1, ""), cmd); self.assertIn("no ledger at typo.db", err)
        self.assertEqual(sorted(os.listdir(w.d)), before); self.assertEqual(w.sh(RUN)[0], 0)
        rc, out, err = w.sh("python3 floponce.py resolve no-such-line --retry"); self.assertEqual(rc, 1); self.assertIn("no-such-line", out + err)
        for cmd in ("render --out no/dir/r.md", "export --out no/dir/r.jsonl", "render --out .", "render --out r.md --jobs none.jsonl"): rc, out, err = w.sh(f"python3 floponce.py {cmd}"); self.assertEqual((rc, out), (1, ""), cmd); self.assertTrue(err)

    # ---------- job files ----------
    def test_job_files_that_are_fine(self):
        w = self.world(jobs=0); line = lambda i, p="How do payment channels work, in about 200 words? ": json.dumps({"id": i, "prompt": f"{p}{i}"}, ensure_ascii=False)
        for name, data, n in (("crlf", "\r\n".join(["# mine", "", line(1), "  " + line(2) + "  ", ""]).encode(), 2), ("bom", b"\xef\xbb\xbf" + line("a").encode(), 1), ("one", line("zero-newline").encode(), 1), ("emoji", line("é/日本 🦩", "Qué es esto? 🦩   ").encode(), 1),
                              ("numbers", "\n".join(map(line, (0, 1, 2))).encode(), 3), ("dashes", line("--retry").encode(), 1), ("quotes", line("it's \"; rm -rf / #").encode(), 1)):
            w.put("j.jsonl", data); before = sum(w.paid().values())
            for _ in range(2): rc, out, err = w.sh(RUN.replace("floponce.py run jobs", f"floponce.py --db {name}.db run j")); self.assertEqual(rc, 0, (name, out, err))
            self.assertEqual(sum(w.paid().values()) - before, n, name); self.assertEqual(w.sh(f"python3 floponce.py --db {name}.db render --jobs j.jsonl --out r.md")[0], 0); self.assertIn(f"{n} of {n} lines answered", w.text("r.md"), name)
            view = w.sh(f"python3 floponce.py --db {name}.db watch")[1]; self.assertIn(f"{n} of {n} lines finished", view, name); self.assertNotIn("queued", view, name)
        w.put("j.jsonl", "# nothing yet\n"); rc, out, err = w.sh(RUN.replace("jobs", "j")); self.assertEqual(rc, 0); self.assertIn("no lines", out + err)
    def test_job_files_that_are_not(self):
        w = self.world(); ok = json.dumps({"id": "a", "prompt": "b" * 100}); cases = {"half": (ok + '\n{"id": "x", "prompt": "y', ":2"), "list": ("[1, 2]", ":1"), "text": ("just some prompts\nof mine", ":1"), "no id": ('{"prompt": "x"}', ":1"), "no prompt": ('{"id": "x"}', ":1"),
            "number": ('{"id": "x", "prompt": 5}', ":1"), "list id": ('{"id": ["x"], "prompt": "y"}', ":1"), "tokens": ('{"id": "x", "prompt": "y", "max_tokens": "many"}', ":1"), "minus": ('{"id": "x", "prompt": "y", "max_tokens": -1}', ":1"), "key": ('{"id": "x", "prompt": "y", "key": {"a": 1}}', ":1"),
            "twice": (ok + "\n" + ok, "duplicate id a"), "1 and 1": ('{"id": 1, "prompt": "x"}\n{"id": "1", "prompt": "y"}', "duplicate id 1"), "nul": ('{"id": "x", "prompt": "a\\u0000b"}', ":1"), "surrogate": ('{"id": "x", "prompt": "a\\ud800b"}', ":1"), "latin-1": ('{"id": "x", "prompt": "é"}'.encode("latin-1"), "UTF-8"), "utf-16": (ok.encode("utf-16"), "UTF-8"), "binary": (bytes(range(256)) * 9, "UTF-8")}
        def bad(name):
            data, says = cases[name]; f = name.replace(" ", "") + ".jsonl"; w.put(f, data)
            for cmd in (RUN.replace("jobs.jsonl", f), RUN.replace("jobs.jsonl", f) + " --dry-run", f"python3 start.py {f}"): rc, out, err = w.sh(cmd); self.assertEqual((rc, out), (1, ""), cmd); self.assertIn(says, err); self.assertIn(f, err)
        self.each(bad, cases); self.assertFalse(w.read("calls")); self.assertFalse(os.path.exists(w.path("floponce.db")))
        for f in ("none.jsonl", "examples"): rc, out, err = w.sh(RUN.replace("jobs.jsonl", f)); self.assertEqual((rc, out), (1, "")); self.assertIn(f, err)
    def test_a_prompt_that_is_too_long_is_skipped_and_one_the_system_cant_pass_is_not_held(self):
        w = self.world(jobs=1); w.put("jobs.jsonl", w.text("jobs.jsonl") + json.dumps({"id": "long", "prompt": "word " * 500_000}) + "\n"); rc, out, err = w.sh(RUN); self.assertIn("skip long", out); self.assertEqual((rc, sum(w.paid().values())), (0, 1))
        rc, out, err = w.sh(RUN + " --ratio 1000000 --max-gn 999999999"); self.assertIn("long", out + err); self.assertFalse([s for l, s in w.states() if l == "long" and s != "noffer"])      # longer than a command line may be

    # ---------- the ledger ----------
    def test_a_ledger_that_cant_be_used_pays_nothing(self):
        w = self.world(); w.sh(RUN); n = len(w.read("calls")); good = pathlib.Path(w.path("floponce.db")).read_bytes(); w.put("torn.db", good[:100] + os.urandom(len(good) - 100)); w.put("text.db", "hello " * 999); sqlite3.connect(w.path("other.db")).execute("CREATE TABLE customers(x)").connection.close(); os.mkdir(w.path("dir.db"))
        other = pathlib.Path(w.path("other.db")).read_bytes()
        for db in ("torn.db", "text.db", "other.db", "dir.db", "no/dir/x.db"):
            for cmd in (RUN.replace("floponce.py", f"floponce.py --db {db}"), *(f"python3 floponce.py --db {db} {x}" for x in ("status", "check", "watch", "render --out r.md", "export --out r.jsonl", "resolve line-1 --retry"))):
                rc, out, err = w.sh(cmd); self.assertEqual((rc, out), (1, ""), cmd); self.assertIn(db, err, cmd)
        self.assertEqual(pathlib.Path(w.path("other.db")).read_bytes(), other); self.assertEqual(len(w.read("calls")), n)
    @unittest.skipIf(os.geteuid() == 0, "root may write everywhere")
    def test_a_folder_that_cant_be_written_pays_nothing(self):
        w = self.world(); w.sh(RUN); n = len(w.read("calls")); w.jobs(5); os.chmod(w.path("floponce.db"), 0o444); os.chmod(w.d, 0o555); self.addCleanup(os.chmod, w.d, 0o755)
        for cmd in (RUN, RUN.replace("floponce.py", "floponce.py --db new.db"), "python3 floponce.py export --out x.jsonl"): rc, out, err = w.sh(cmd); self.assertEqual(rc, 1, cmd); self.assertTrue(err)
        self.assertEqual(len(w.read("calls")), n)
    def test_a_full_disk_never_pays_twice(self):
        def full(kb):
            with World() as w:
                w.wallet(); w.jobs(4); rc, out, err = w.sh(RUN, limit=kb * 1024)
                for _ in range(2): rc, out, err = w.sh(RUN); self.assertEqual(rc, 0, out + err)
                self.assertEqual(sorted(w.paid().values()), [1] * 4, out + err)
        self.each(full, (4, 12, 20, 28, 36, 44, 52, 60, 68, 76, 84, 92, 100, 116, 132, 148))
    def test_two_runs_on_one_ledger(self):
        w = self.world(); w.mode("wait:1"); a = w.start(RUN); w.until(lambda: w.read("opened")); rc, out, err = w.sh(RUN); self.assertEqual(rc, 1); self.assertIn("another floponce run", err); self.assertEqual(w.sh("python3 floponce.py check")[0], 1)
        self.assertIn("in session", w.sh("python3 floponce.py watch")[1]); out = w.sh("python3 floponce.py status")[1]; self.assertIn("IN SESSION line-1: channel ", out); self.assertNotIn("HELD", out); rc, out, err = w.sh("python3 floponce.py resolve line-1 --retry"); self.assertEqual(rc, 1); self.assertIn("line-1 is in session now", err); a.communicate(timeout=30); self.assertEqual(sorted(w.paid().values()), [1, 1, 1])

    def test_a_reader_that_goes_away_holds_nothing(self):
        for lines in (1, 2, 3):
            w = self.world(); w.sh(f"{RUN} | head -{lines}"); self.assertFalse([x for x in w.states() if x[1] not in ("settled", "noffer")]); self.assertEqual(w.sh(RUN)[0], 0); self.assertEqual(sorted(w.paid().values()), [1, 1, 1])

    # ---------- the network ----------
    def test_an_indexer_that_is_down_or_odd(self):
        def odd(how):
            with World() as w:
                w.wallet(); w.jobs(2); w.net["hayes"] = how; rc, out, err = w.sh(RUN); self.assertEqual((rc, sorted(w.paid().values())), (0, [1, 1]), out + err)           # the other one is enough
                w.net["flopmesh"] = how; w.jobs(3); rc, out, err = w.sh(RUN); self.assertEqual(rc, 0, out + err); self.assertIn("eligible offers", out); self.assertEqual(sum(w.paid().values()), 2)
                self.assertIn("No offers", w.sh("python3 floponce.py miners")[1])
                w.net.clear(); w.sh(RUN); self.assertEqual(sorted(w.paid().values()), [1, 1, 1])
        self.each(odd, ("503", "garbage", "hangup", "odd", "none", "null", "number", "text", "empty"))
    def test_a_chain_node_or_explorer_that_is_down_or_odd(self):
        def odd(case):
            who, how = case
            with World() as w:
                w.wallet(); w.jobs(2); w.net[who] = how; w.mode("ok fail ok"); rc, out, err = w.sh(RUN + " --pick fast"); self.assertEqual((rc, sorted(w.paid().values())), (0, [1, 1]), out + err); self.assertEqual(w.sh("python3 floponce.py miners")[0], 0)
        self.each(odd, [(who, how) for who in ("rpc", "explorer") for how in ("503", "garbage", "hangup", "odd", "none", "null", "number", "text", "empty", "slow")])
    def test_high_fees_wait_and_then_stop_without_an_open(self):
        w = self.world(); w.fee = 99.9; rc, out, err = w.sh(RUN); self.assertIn("fee multiplier 99.9x > 50x; waiting 1 s", out); self.assertIn("stopping", out); self.assertFalse(w.read("calls")); w.fee = 12; self.assertEqual(w.sh(RUN)[0], 0); self.assertEqual(sorted(w.paid().values()), [1, 1, 1])
        w = self.world(jobs=1); w.fee = 99.9; p = w.start(RUN + " --max-waits 20"); w.until(lambda: w.asked["rpc"]); w.fee = 3; self.assertEqual(p.wait(30), 0); p.stdout.close(); self.assertEqual(sum(w.paid().values()), 1)      # the fee fell: the run goes on by itself
    def test_offers_that_are_gone(self):
        w = self.world(); w.mode("nooffer fee nooffer ok"); self.assertEqual(w.sh(RUN + " --tries 1")[0], 0); self.assertEqual(sorted(w.paid().values()), [1, 1, 1])      # a refused open is not a try
        w = self.world(); w.mode("nooffer"); rc, out, err = w.sh(RUN + " --max-misses 4"); self.assertEqual(len(w.read("calls")), 4); self.assertIn("4 opens refused", out); self.assertEqual({s for _, s in w.states()}, {"noffer"})
    def test_opens_the_chain_refused_cost_a_fee_and_stop_the_run_after_three(self):
        w = self.world(); w.mode("full ok"); self.assertEqual(w.sh(RUN + " --tries 1")[0], 0); self.assertEqual(sorted(w.paid().values()), [1, 1, 1])      # not a try, as before
        calls = w.read("calls"); self.assertNotIn(calls[0]["miner"], {x["miner"] for x in calls[1:]})      # the miner that cost a fee is not asked again
        w = self.world(); w.mode("full:OfferNonceUsed full:MinerCapacityFullyReserved full:OfferExpired"); rc, out, err = w.sh(RUN + " --max-misses 20")
        self.assertEqual((len(w.read("calls")), len(w.read("fees")), len({x["miner"] for x in w.read("calls")})), (3, 3, 3), out + err)      # three miners, one fee each
        self.assertIn("3 opens refused by the chain, each at the cost of its fee", out); self.assertEqual({s for _, s in w.states()}, {"noffer"})
        w = self.world(offers=1); w.mode("full"); rc, out, err = w.sh(RUN + " --min-pool 1"); self.assertEqual((len(w.read("calls")), len(w.read("fees"))), (1, 1), out + err)      # one miner: asked once
        self.assertIn("fewer than 1 eligible offers", out)
    def test_a_cli_that_cant_reach_the_chain_opened_nothing(self):
        w = self.world(); w.mode("norpc norpc norpc norpc ok"); rc, out, err = w.sh(RUN + " --tries 1 --cap 3"); self.assertEqual((rc, sorted(w.paid().values())), (0, [1, 1, 1]), out + err)      # no try, and not toward the cap
        self.assertEqual(len(w.read("calls")), 7); self.assertIn("RPC unreachable", w.sh("python3 examples/bug_report.py floponce.db")[1])
        w = self.world(); w.mode("norpc"); rc, out, err = w.sh(RUN + " --max-misses 4"); self.assertEqual(len(w.read("calls")), 4); self.assertIn("4 opens refused before a channel (offers gone, fees or no connection): stopping", out)

    # ---------- a CLI that misbehaves: whatever it does, no line is paid twice ----------
    def test_a_cli_that_crashes_or_prints_nonsense(self):
        def odd(how):
            with World() as w:
                w.wallet(); w.jobs(2); w.mode(how + " ok"); rc, out, err = w.sh(RUN); self.assertEqual(rc, 1 if how == "npm" else 0, out + err)
                w.mode("ok"); w.fate = "refunded"; w.sh(RUN); w.sh(RUN); self.assertEqual(sorted(w.paid().values()), [1, 1], (w.states(), out))
        self.each(odd, ("silent", "silent:0", "junk", "junk:1", "half", "dies", "paiddies", "huge", "short", "unpaid", "npm"))
    def test_a_crash_without_a_word_is_held_when_nobody_can_say_what_happened(self):
        for extra, net in ((" --no-explorer", "ok"), ("", "503"), ("", "empty"), ("", "behind")):
            for how in ("paiddies", "half", "dies", "silent"):
                w = self.world(jobs=1); w.net["explorer"] = net; w.lag = 60 * (net == "behind"); w.mode(how + " ok"); rc, out, err = w.sh(RUN + extra); self.assertEqual(w.states(), [("line-1", "unknown")], (how, extra, out))
                w.sh(RUN + extra); self.assertLessEqual(sum(w.paid().values()), 1, (how, extra))
    def test_a_cli_that_hangs(self):
        w = self.world(jobs=1); w.mode("hang"); w.env["SETUP"] += "\n_r = run_cli; run_cli = lambda cmd, limit, *gone: _r(cmd, 1.5, *gone)\n"; rc, out, err = w.sh(RUN); self.assertIn("CLI still running", out); self.assertEqual(w.states(), [("line-1", "unknown")])
        w.fate = "refunded"; w.mode("ok"); w.sh(RUN); self.assertEqual(sum(w.paid().values()), 1)

    # ---------- a run that is stopped, at every stage and in every way ----------
    def test_stopped_anywhere_and_started_again(self):
        def stopped(case):
            stage, sig = case
            with World() as w:
                w.wallet(); w.jobs(3); extra = " --wallet-lock wallet.lock --wait 30 --max-waits 9"
                if stage == "offers": w.net["hayes"] = w.net["flopmesh"] = "empty"; seen = lambda: w.asked["flopmesh"]
                if stage == "fee": w.fee = 99; seen = lambda: w.asked["rpc"]
                if stage == "wallet": os.mkdir(w.path("wallet.lock")); seen = lambda: os.path.exists(w.path("floponce.db")) and "WAITING" in w.sh("python3 floponce.py watch")[1]
                if stage == "session": w.mode("wait:1.5 ok"); seen = lambda: [1 for _, c in sqlite3.connect(w.path("floponce.db")).execute("SELECT state, channel FROM attempts WHERE state='opening' AND sure=1")]
                if stage == "between": extra += " --gap 30"; seen = lambda: w.paid() and w.states()[0][1] == "settled"
                p = w.start(RUN + extra); w.until(seen); p.send_signal(sig); out, _ = p.communicate(timeout=30)
                if sig == signal.SIGINT: self.assertEqual(p.returncode, 130, out); self.assertNotIn("Traceback", out); self.assertIn("interrupted (Ctrl-C)", out)
                self.assertEqual("HELD line-1: " in w.sh("python3 floponce.py status")[1], stage == "session", case); self.assertNotEqual(p.returncode, 0); self.assertEqual(os.path.isdir(w.path("wallet.lock")), stage == "wallet" or sig == signal.SIGKILL and stage in ("session", "between", "offers", "fee"), case)
                if os.path.isdir(w.path("wallet.lock")): os.rmdir(w.path("wallet.lock"))
                w.net.clear(); w.fee = 1; w.mode("ok"); extra = " --wallet-lock wallet.lock"
                if stage == "session": rc, out, err = w.sh(RUN + extra); self.assertEqual(sum(w.paid().values()) - len([x for x in w.read("paid") if x["channel"] == w.read("opened")[0]["channel"]]), 2, out)      # its line is held, the others go on
                if stage == "session" and sig == signal.SIGKILL: w.until(lambda: len(w.paid()) == 3)      # nothing stopped the CLI: it pays after all
                elif stage == "session": w.fate = "refunded"
                rc, out, err = w.sh(RUN + extra); self.assertEqual((rc, sorted(w.paid().values())), (0, [1, 1, 1]), (case, out, w.states()))
        self.each(stopped, [(stage, sig) for stage in ("offers", "fee", "wallet", "session", "between") for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGKILL)], 8)
    def test_held_lines_end_to_end(self):
        def held(case):
            fate, pays, says = case
            with World() as w:
                w.wallet(); w.jobs(2); w.put("jobs.jsonl", w.text("jobs.jsonl").replace('"id": "line-1"', '"id": "line-1", "key": "work-1"')); w.mode("unpaid ok"); reg = " --registry work.db"; w.sh(RUN + reg); self.assertEqual(sum(w.paid().values()), 1); w.fate = fate
                self.assertIn("still HELD. Its work key isn't in this registry", w.sh("python3 floponce.py check")[1])
                rc, out, err = w.sh("python3 floponce.py check" + reg); self.assertIn(says, out); rc, out, err = w.sh(RUN + reg); self.assertEqual(len(w.read("paid")), pays, out); w.sh(RUN + reg); self.assertEqual(len(w.read("paid")), pays)
        self.each(held, (("open", 1, "still HELD"), ("partial", 1, "still HELD"), ("not final", 1, "still HELD"), ("gave up", 1, "The miner gave up"), ("refunded", 2, "REFUNDED"), ("paid", 1, "PAID, but no reply")))
        w = self.world(); w.mode("unpaid ok"); w.sh(RUN); w.mode("ok"); rc, out, err = w.sh("python3 floponce.py resolve line-1 --settled"); self.assertEqual(rc, 0); w.sh(RUN); self.assertEqual(sum(w.paid().values()), 2)
        w = self.world(); w.mode("unpaid ok"); w.sh(RUN); w.mode("ok"); rc, out, err = w.sh("python3 floponce.py resolve line-1 --retry"); self.assertEqual(rc, 0); w.sh(RUN); self.assertEqual(sorted(w.paid().values()), [1, 1, 1])
        w = self.world(); w.mode("unpaid unpaid unpaid ok"); w.sh(RUN); w.fate = "refunded"; rc, out, err = w.sh(RUN + " --cap 4"); self.assertEqual(sum(w.paid().values()), 1); self.assertIn("cap of 4", out)      # a refund doesn't give back a place under the cap
    def test_the_live_view_in_odd_terminals(self):
        import fcntl, pty, struct, termios
        def size(case):
            cols, rows, env = case
            with World() as w:
                w.wallet(); w.jobs(3); w.mode("unpaid wait:1.2 ok"); m, sl = pty.openpty(); set_ = lambda c, r: fcntl.ioctl(sl, termios.TIOCSWINSZ, struct.pack("HHHH", r, c, 0, 0)); set_(cols, rows)
                p = subprocess.Popen(shlex.split(RUN + " --live"), cwd=w.d, env=dict(w.env, **env), stdin=sl, stdout=sl, stderr=sl, start_new_session=True); raw = []
                t = threading.Thread(target=lambda: [raw.append(x) for x in iter(lambda: self.read(m), b"")], daemon=True); t.start(); w.until(lambda: len(w.read("opened")) == 2); set_(cols + 37, rows + 9); p.send_signal(signal.SIGWINCH) if env.get("TERM") != "dumb" else None
                self.assertEqual(p.wait(40), 0, case); time.sleep(.2); os.close(sl); t.join(5); os.close(m); text = b"".join(raw).decode(errors="replace"); self.assertNotIn("Traceback", text); self.assertNotIn("unavailable", text)
                self.assertEqual(sorted(w.paid().values()), [1, 1]); self.assertIn("HELD" if env.get("TERM") != "dumb" else "--live needs a terminal", text)
                if "NO_COLOR" in env: self.assertNotRegex(text, r"\x1b\[[\d;]*3[0-7]m")
        self.each(size, ((40, 10, {}), (20, 4, {}), (60, 15, {}), (250, 80, {}), (100, 40, {"NO_COLOR": "1"}), (100, 40, {"TERM": "dumb"}), (100, 40, {"LC_ALL": "C", "PYTHONIOENCODING": "ascii"})))
    @staticmethod
    def read(fd):
        try: return os.read(fd, 65536)
        except OSError: return b""

if __name__ == "__main__": unittest.main()
