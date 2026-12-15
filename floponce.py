#!/usr/bin/env python3
"""floponce: run a JSONL file of requests on the FLOP testnet, one paid direct session per line, each line paid once.

    floponce.py run jobs.jsonl --keystore wallet.json [--password-env FLOP_PW] [--live] [options]
    floponce.py watch [--db floponce.db]     # read-only live view of a run (another terminal, tmux, launchd)
    floponce.py                              # in a terminal, with an existing floponce.db: the same view
    floponce.py status [--db floponce.db]
    floponce.py render --out results.md      # accepted replies as a markdown page
    floponce.py export --out results.jsonl   # every line with its outcome
    floponce.py resolve <line-id> --settled | --retry   # after you checked an 'unknown' channel yourself

Every session goes through the official FLOP CLI (`npx @flop-labs/cli session run --via offer`), paid from YOUR wallet,
at the matching signed offer's minimum escrow. The ledger (SQLite) is written before each open, so a crash or a restart
can never open a line twice: a line with a settled session is done, a line whose outcome is unknown waits for you.
Python 3.10+, standard library only (Rich, if installed, draws a nicer live view); Node.js >= 22 for the CLI.
"""
import argparse, atexit, fcntl, json, math, os, random, re, shutil, signal, sqlite3, subprocess, sys, threading, time, urllib.parse, urllib.request

CLI_VERSION = os.environ.get("FLOPONCE_CLI_VERSION", "0.12.1")
DEFAULT_INDEXERS = ["https://hayesfloptribe.com", "https://flopmesh.com"]      # public signed-offer indexers
# G_n per token by model (FLOP gateway catalog); a session's metered compute is about (prompt + output tokens) x this.
GN_PER_TOKEN = {"qwen3-32b": 66, "qwen3-30b-a3b": 6, "qwen3-coder-30b-a3b": 6, "qwen3-14b": 30, "qwen2.5-14b": 30,
                "qwen3-8b": 17, "qwen2.5-7b": 16, "qwen2.5-coder-7b": 16, "qwen3-4b": 8, "qwen3-1.7b": 4}
UA = "floponce/0.1 (+https://github.com/cbnyforger/floponce)"
DEFAULT_RPC = "https://testnet.flop.network"
FEE_KEY = "0x3f1467a096bcd71a5b6a0c8155e208103f2edf3bdf381debe331ab7446addfdc"   # TransactionPayment.NextFeeMultiplier

def fee_multiplier(rpc):
    """The chain's next fee multiplier (1.0 = no surcharge), or None if the RPC can't be read."""
    try:
        body = json.dumps({"id": 1, "jsonrpc": "2.0", "method": "state_getStorage", "params": [FEE_KEY]}).encode()
        req = urllib.request.Request(rpc, data=body, headers={"Content-Type": "application/json", "User-Agent": UA})
        r = json.load(urllib.request.urlopen(req, timeout=15)).get("result")
        return int.from_bytes(bytes.fromhex(r[2:]), "little") / 1e18 if r else 1.0
    except Exception:
        return None

def now(): return int(time.time())
def log(*a, in_view=False):
    """One line of output. in_view: the live view says the same, so print it only when there is no live view on the screen."""
    if not (in_view and view_on_screen()): print(time.strftime("%H:%M:%S"), *a, flush=True)

def gn_per_token(model):
    s = (model or "").lower().split("/")[-1]
    for k in sorted(GN_PER_TOKEN, key=len, reverse=True):
        if s.startswith(k): return GN_PER_TOKEN[k]
    m = re.search(r"(\d+(?:\.\d+)?)b", s)
    return 2 * float(m.group(1)) if m else 10

def est_tokens(text): return math.ceil(len(text) / 3.3)     # conservative (real English is ~4 chars per token)

def strip_think(s): return re.sub(r"(?s)<think>.*?</think>", "", s or "").strip()

# ---------- ledger ----------
# Outcome columns added in 0.2 (NULL in older rows): when the CLI exited, what its result JSON said, the planned compute,
# and why a settled reply was not accepted for the page (NULL = accepted).
NEW_COLS = (("end_ts", "INTEGER"), ("completion_tokens", "INTEGER"), ("finish_reason", "TEXT"), ("cooperative", "INTEGER"),
            ("verified_turns", "INTEGER"), ("planned_gn", "INTEGER"), ("reply_note", "TEXT"))
# One overwritten row (id 1) that `watch` reads: what the run is doing now. Advisory only, never the money record, and it
# never holds the keystore path, the password variable, the jobs path or argv.
STATUS_COLS = ("pid INTEGER, started_ts INTEGER, updated_ts INTEGER, phase TEXT, line TEXT, miner TEXT, escrow REAL, pool INTEGER, "
               "fee REAL, note TEXT, stop_reason TEXT, model TEXT, cap INTEGER, tries INTEGER, per_miner INTEGER, duration INTEGER, "
               "max_fee REAL, dry_run INTEGER, lines TEXT")

def db(path):
    c = sqlite3.connect(path, isolation_level=None); c.execute("PRAGMA journal_mode=WAL")
    c.execute("""CREATE TABLE IF NOT EXISTS attempts(id INTEGER PRIMARY KEY, line TEXT, ts INTEGER, miner TEXT, model TEXT,
                 escrow REAL, indexer TEXT, state TEXT, channel TEXT, settle_tx TEXT, reply TEXT, detail TEXT, prompt_chars INTEGER)""")
    have = {r[1] for r in c.execute("PRAGMA table_info(attempts)")}
    for col, typ in NEW_COLS:                              # CREATE TABLE IF NOT EXISTS never adds columns to an older ledger
        if col not in have:
            try: c.execute(f"ALTER TABLE attempts ADD COLUMN {col} {typ}")
            except sqlite3.OperationalError as e:
                if "duplicate column" not in str(e): raise      # another process added it first
    c.execute("CREATE INDEX IF NOT EXISTS attempts_line ON attempts(line)")
    c.execute(f"CREATE TABLE IF NOT EXISTS run_status(id INTEGER PRIMARY KEY, {STATUS_COLS})")
    return c
# attempt states: opening (written before the CLI starts) -> settled | noffer (nothing opened) | failed (no channel)
#                 | unknown (a channel may exist; never retried until `resolve`)
def line_state(c, lid):
    rows = c.execute("SELECT state, miner FROM attempts WHERE line=?", (lid,)).fetchall()
    st = {r[0] for r in rows}
    if "settled" in st: return "done", rows
    if "opening" in st or "unknown" in st: return "hold", rows
    return "open", rows

def reply_check(reply, prompt, ratio, min_chars):
    r = strip_think(reply)
    if len(r) < min_chars: return f"reply too short ({len(r)} chars)"
    if len(r) * ratio < len(prompt): return f"prompt is {len(prompt) / max(1, len(r)):.1f}x the reply (more than {ratio:g}x)"
    rn, pn = re.sub(r"\s+", " ", r).lower(), re.sub(r"\s+", " ", prompt).lower()
    ch = [rn[i:i + 60] for i in range(0, len(rn) - 59, 60)]
    if ch and sum(1 for x in ch if x in pn) / len(ch) > 0.5: return "reply copies the prompt"
    return None

# ---------- shared work registry (optional): one key per unit of work, across ledgers and tools ----------
# A line may carry "key" (e.g. "gh:flop-labs/network#3742"). With --registry, the key is claimed in that SQLite file in
# the same step as the ledger's "opening" row, so a rebuilt job file with new ids, a second ledger, or another tool that
# uses the same registry can never pay the same work twice. Only keys and states are stored, never prompts or replies.
def registry(path):
    r = sqlite3.connect(path, isolation_level=None, timeout=30); r.execute("PRAGMA journal_mode=WAL")
    r.execute("CREATE TABLE IF NOT EXISTS work(key TEXT PRIMARY KEY, tool TEXT, line TEXT, ts INTEGER, state TEXT)")
    return r
def claim(r, key, line):
    """True if this run now holds the key; False if any tool has claimed it (opening, unknown or settled)."""
    try:
        r.execute("INSERT INTO work(key, tool, line, ts, state) VALUES(?,?,?,?,?)", (key, "floponce", line, now(), "opening")); return True
    except sqlite3.IntegrityError:
        return False
def settle_key(r, key, state):
    if state == "settled": r.execute("UPDATE work SET state='settled', ts=? WHERE key=?", (now(), key))
    elif state == "unknown": r.execute("UPDATE work SET state='unknown', ts=? WHERE key=?", (now(), key))
    else: r.execute("DELETE FROM work WHERE key=? AND tool='floponce' AND state='opening'", (key,))   # nothing paid: free it

# ---------- offers ----------
def offers(indexers, model, max_flop, duration):
    out = []
    for ix in indexers:
        try:
            req = urllib.request.Request(f"{ix.rstrip('/')}/api/session-offers?limit=500", headers={"User-Agent": UA})
            d = json.load(urllib.request.urlopen(req, timeout=20))
        except Exception as e:
            log(f"offers from {ix} unavailable: {e}"); continue
        for x in (d.get("offers") or d.get("data") or []) if isinstance(d, dict) else d:
            o = x.get("offer") or {}; m = o.get("miner"); slug = x.get("model_slug") or x.get("model")
            if not m or not slug or not x.get("endpoint") or x.get("routable") is False or x.get("capacity_fits") is False: continue
            if slug.lower().split("/")[-1] != model.lower().split("/")[-1]: continue
            if int(o.get("maxDuration") or 0) < duration: continue
            esc = math.ceil(round(int(o.get("minEscrow") or 0) / 1e18 * 10, 6)) / 10      # round up to 0.1 FLOP
            if esc > max_flop: continue
            out.append(dict(miner=m, model=slug, endpoint=x["endpoint"], indexer=ix, escrow=max(esc, 0.1)))
    seen, uniq = set(), []
    for o in out:                                          # one offer per miner (first indexer listed wins)
        if o["miner"] not in seen: seen.add(o["miner"]); uniq.append(o)
    return uniq

# ---------- one session ----------
def run_cli(cmd, limit):
    """Run the CLI in a process group of its own and leave nothing of it behind. npx starts the real CLI as its own child, so
    stopping npx alone would leave a program that can still sign with the wallet."""
    with subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, stdin=subprocess.DEVNULL, start_new_session=True) as p:
        try: out, err = p.communicate(timeout=limit)
        except BaseException: stop_group(p); raise         # the time limit, Ctrl-C, a closed terminal, kill
    return p.returncode, out or "", err or ""

def stop_group(p, grace=10):
    """Ask every process of the group to stop, and after `grace` s (or a second Ctrl-C) force it."""
    def send(s):
        p.poll()                                           # collects npx, so that an empty group reads as gone
        try: os.killpg(p.pid, s); return True
        except (ProcessLookupError, PermissionError): return False       # macOS says EPERM when only ended processes are left
    try:
        end = time.monotonic() + grace; send(signal.SIGTERM)
        while send(0) and time.monotonic() < end: time.sleep(.1)
    finally: send(signal.SIGKILL)

def run_session(a, o, prompt, max_tokens):
    cmd = (a.cli.split() if a.cli else ["npx", "-y", f"@flop-labs/cli@{CLI_VERSION}"]) + \
          ["--network", "testnet", "--keystore", a.keystore] + (["--password-env", a.password_env] if a.password_env else []) + \
          ["session", "run", "--miner", o["miner"], "--model", o["model"], "--prompt", prompt, "--max-flop", f"{o['escrow']:g}",
           "--max-tokens", str(max_tokens), "--max-duration", str(a.duration), "--via", "offer", "--indexer", o["indexer"],
           "--endpoint", o["endpoint"], "--json"]
    try:
        rc, stdout, stderr = run_cli(cmd, a.duration + 600); out = stdout + "\n" + stderr
    except subprocess.TimeoutExpired:
        return dict(state="unknown", detail=f"CLI still running after {a.duration + 600} s (stopped): check the wallet's channels")
    j = {}
    for text in (stdout, stderr):                      # the CLI prints a result on stdout, but an error on stderr
        m = re.search(r"(?ms)^\{.*\}", text or "")
        if m and not j:
            try: j = json.loads(m.group(0))
            except Exception: pass
        if not isinstance(j, dict): j = {}
    ch = j.get("channel")
    if not ch:                                             # unreadable JSON that still names a channel: one may be open
        m = re.search(r"(?i)channel(?:Id)?\W{1,5}(0x[0-9a-f]{64})\b", out); ch = m.group(1) if m else None
    if j.get("settle_tx") or (rc == 0 and j.get("reply") is not None and ch):
        extra = {k: j.get(k) for k in ("completion_tokens", "finish_reason", "cooperative", "verified_turns")}
        extra = {k: v if isinstance(v, (int, float, str)) else None for k, v in extra.items()}   # scalars only (a bool is an int)
        return dict(state="settled", channel=ch, settle_tx=j.get("settle_tx"), reply=j.get("reply"), detail="settled", **extra)
    detail = (j.get("message") or j.get("error") or j.get("code") or out.strip()[-300:])
    detail = detail if isinstance(detail, str) else json.dumps(detail)
    if not ch and re.search(r"no live signed offer|No matching unused signed|OfferNonceUsed|MinerCapacityFullyReserved|OfferExpired|fee multiplier", out):
        return dict(state="noffer", detail=detail[:300])
    if ch: return dict(state="unknown", channel=ch, detail=detail[:300])   # a channel exists: settle or refund is not ours to guess
    return dict(state="failed", detail=detail[:300])

# ---------- commands ----------
def load_jobs(path):
    jobs, ids = [], set()
    for n, l in enumerate(open(path), 1):
        l = l.strip()
        if not l or l.startswith("#"): continue
        j = json.loads(l)
        if not j.get("id") or not j.get("prompt"): sys.exit(f"{path}:{n}: every line needs an 'id' and a 'prompt'")
        if j["id"] in ids: sys.exit(f"{path}:{n}: duplicate id {j['id']}")
        ids.add(j["id"]); jobs.append(j)
    return jobs

def planned_gn(a, j): return gn_per_token(a.model) * (est_tokens(j["prompt"]) + int(j.get("max_tokens") or a.max_tokens))

def guard(a, j):
    """-> why this line must not run (the 250k G_n and prompt <= ratio x answer rules), or None."""
    mt = int(j.get("max_tokens") or a.max_tokens); pt = est_tokens(j["prompt"]); g = planned_gn(a, j)
    if g > a.max_gn: return f"~{g:,.0f} G_n planned (> {a.max_gn:,}): shorten the prompt"
    if pt > a.ratio * mt: return f"prompt ~{pt} tokens is more than {a.ratio:g}x max_tokens {mt}: shorten it or ask for a longer answer"
    return None

# ---------- run status for `watch`: advisory, so it never stops a run, and never written between BEGIN and COMMIT ----------
def status_begin(c, a, verdicts):
    try:
        c.execute("INSERT OR REPLACE INTO run_status(id, pid, started_ts, updated_ts, phase, model, cap, tries, per_miner, duration, "
                  "max_fee, dry_run, lines) VALUES(1,?,?,?,?,?,?,?,?,?,?,?,?)",
                  (os.getpid(), now(), now(), "starting", a.model, a.cap, a.tries, a.per_miner, a.duration, a.max_fee_multiplier,
                   int(bool(a.dry_run)), json.dumps([{"id": lid, "guard": why} for lid, why in verdicts])))
    except Exception:
        pass
def note(c, **f):
    """Overwrite fields of the run_status row (phase, line, miner prefix, escrow, pool, fee, note, stop_reason)."""
    try:
        f["updated_ts"] = now()
        c.execute(f"UPDATE run_status SET {', '.join(k + '=?' for k in f)} WHERE id=1", tuple(f.values()))
    except Exception:
        pass

class WalletLock:
    """--wallet-lock DIR: a folder that exists while one program signs with the wallet (mkdir is atomic, so any tool can share
    it). Taken just before the first open, touched every minute, and removed at the end only if it is still this run's own."""
    def __init__(self, path): self.path, self.ino, self.t, self.done = path, None, None, threading.Event()
    def mine(self):
        try: return self.ino is not None and os.stat(self.path).st_ino == self.ino
        except OSError: return False
    def take(self):
        if self.mine(): return True
        try: os.mkdir(self.path)
        except FileExistsError: return False
        self.ino = os.stat(self.path).st_ino
        if not self.t: self.t = threading.Thread(target=self._keep, daemon=True); self.t.start()
        return True
    def _keep(self):
        while not self.done.wait(60):
            try: self.mine() and os.utime(self.path)
            except OSError: pass
    def release(self):
        self.done.set()
        try: self.mine() and os.rmdir(self.path)
        except OSError: pass

WALLET_BUSY = "another program is using this wallet; starts when it finishes"
ASKED = "asked the other program at"
def wait_for_wallet(c, lock, line, limit, keys):
    """Wait until no other program uses the wallet; False after `limit` s. The live view counts the wait, and its key k asks
    the other program to finish (--wallet-stop-file)."""
    t0 = time.monotonic(); keys.ask.clear()                # a press counts only during a wait
    while not lock.take():
        w = int(time.monotonic() - t0); pressed = keys.ask.is_set()
        if w >= limit: return False
        if not w: log(f"the wallet is in use by another program; waiting up to {mmss(limit)}", in_view=True)
        new = keys.request()
        note(c, phase="waiting_wallet", line=line, miner=None, escrow=None, note=f"{WALLET_BUSY} ({mmss(w)})" + (f"; {new}" if new else ""))
        if pressed: keys.redraw()
        keys.ask.wait(min(2, limit - w))                   # a press ends this pause at once
    return True

def cmd_run(a):
    jobs = load_jobs(a.jobs)
    if a.wallet_lock and not os.access(os.path.dirname(os.path.abspath(a.wallet_lock)), os.W_OK):
        sys.exit("--wallet-lock: the folder that would hold the lock doesn't exist or can't be written")
    if a.wallet_stop_file and not a.wallet_lock: sys.exit("--wallet-stop-file needs --wallet-lock")
    if a.wallet_stop_file and (os.path.isdir(a.wallet_stop_file) or not os.access(os.path.dirname(os.path.abspath(a.wallet_stop_file)), os.W_OK)):
        sys.exit("--wallet-stop-file: it is a folder, or the folder that would hold it doesn't exist or can't be written")
    lockf = open(a.db + ".lock", "w")                      # one run per ledger: a second process could pass the same checks
    try: fcntl.flock(lockf, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError: sys.exit(f"another floponce run holds {a.db}.lock; wait for it or use another --db")
    c = db(a.db)                                           # after the lock: a refused run doesn't even migrate the schema
    exclude = set()
    for f in a.exclude or []:
        exclude |= {l.split()[0] for l in open(f) if l.strip() and not l.startswith("#")}
    opened = lambda: c.execute("SELECT count(*) FROM attempts WHERE state NOT IN ('noffer')").fetchone()[0]
    per_miner = lambda m: c.execute("SELECT count(*) FROM attempts WHERE miner=? AND state NOT IN ('noffer')", (m,)).fetchone()[0]
    verdicts = [(j["id"], guard(a, j)) for j in jobs]; bad = [b for b in verdicts if b[1]]
    for lid, why in bad: log(f"skip {lid}: {why}")
    todo = [j for j in jobs if j["id"] not in {b[0] for b in bad}]
    misses = nmiss = 0
    reg = registry(a.registry) if a.registry else None
    status_begin(c, a, verdicts)
    st = {"stop": "end of the job file", "line": None}    # the stop reason, and the line whose session is running
    def stop(msg): log(msg, in_view=True); st["stop"] = msg
    lock = WalletLock(a.wallet_lock) if a.wallet_lock and not a.dry_run else None
    for s in (signal.SIGHUP, signal.SIGTERM):              # a closed terminal or a kill: stop the CLI, then free the wallet (not under nohup)
        if signal.getsignal(s) == signal.SIG_DFL: signal.signal(s, lambda n, _: sys.exit(128 + n))
    keys = Keys(a.wallet_stop_file)                        # does nothing until the live view is up
    shown = None                                           # --live: the same read-only view, under the few lines it doesn't show
    if a.live and not terminal_ok(): print("floponce: --live needs a terminal; running without the live view", file=sys.stderr)
    try:
        if a.live and terminal_ok():                       # advisory: a view that fails never stops the run
            real = sys.stdout
            try: keys.__enter__(); keys.listen()
            except Exception: keys.__exit__()              # no keys then; the view lists only Ctrl-C
            try: v = live_view(a.db, a.plain, "live", keys); v.__enter__(); shown = v; sys.stdout = SafeOut(sys.stdout, real)
            except Exception as e:
                keys.__exit__(); sys.stdout = real; real.write("\x1b[?25h")
                print(f"floponce: live view unavailable ({type(e).__name__}); running without it", file=sys.stderr)
        for j in todo:
            while True:
                state, rows = line_state(c, j["id"])
                if state != "open":
                    msg = 'done' if state == 'done' else 'held (outcome unknown; see status)'
                    log(f"{j['id']}: {msg}", in_view=True); note(c, phase="between", line=j["id"], miner=None, escrow=None, note=msg); break
                tries = sum(1 for r in rows if r[0] not in ("noffer",))
                if tries >= a.tries:
                    log(f"{j['id']}: {tries} tries used, giving up", in_view=True)
                    note(c, phase="between", line=j["id"], miner=None, escrow=None, note=f"{tries} tries used, giving up"); break
                if opened() >= a.cap: stop(f"cap of {a.cap} opened sessions reached"); return
                if lock and not wait_for_wallet(c, lock, j["id"], a.wait * a.max_waits, keys):
                    stop("the wallet was still in use: stopping (if no other program uses it, remove the --wallet-lock folder)"); return
                tried = {r[1] for r in rows if r[0] != "noffer"}      # a miner where nothing opened may be tried again
                note(c, phase="reading_offers", line=j["id"], miner=None, escrow=None, note="reading signed offers")
                pool = [o for o in offers(a.indexer or DEFAULT_INDEXERS, a.model, a.max_flop, a.duration)
                        if o["miner"] not in exclude and o["miner"] not in tried and per_miner(o["miner"]) < a.per_miner]
                note(c, pool=len(pool))
                if len(pool) < a.min_pool:
                    misses += 1
                    if misses > a.max_waits: stop(f"fewer than {a.min_pool} eligible offers {misses} times: stopping"); return
                    log(f"{len(pool)} eligible offers (< {a.min_pool}); waiting {a.wait} s", in_view=True)
                    note(c, phase="waiting_pool", note=f"{len(pool)} eligible offers (< {a.min_pool}); waiting {a.wait} s")
                    time.sleep(a.wait); continue
                if not a.dry_run: note(c, note="reading the chain fee multiplier")
                fm = None if a.dry_run else fee_multiplier(a.rpc)
                if fm is not None: note(c, fee=fm)
                if fm is not None and fm > a.max_fee_multiplier:      # the CLI refuses the open above its ceiling (50x by default)
                    misses += 1
                    if misses > a.max_waits: stop(f"fee multiplier {fm:.1f}x above {a.max_fee_multiplier:g}x {misses} times: stopping"); return
                    log(f"fee multiplier {fm:.1f}x > {a.max_fee_multiplier:g}x; waiting {a.wait} s", in_view=True)
                    note(c, phase="waiting_fee", note=f"fee multiplier {fm:.1f}x > {a.max_fee_multiplier:g}x; waiting {a.wait} s")
                    time.sleep(a.wait); continue
                o = random.choice(pool); mt = int(j.get("max_tokens") or a.max_tokens)
                if a.dry_run:
                    log(f"DRY {j['id']} -> {o['miner'][:8]} {o['model']} escrow {o['escrow']:g} ({len(pool)} eligible)")
                    note(c, phase="between", miner=o["miner"][:8], escrow=o["escrow"],
                         note=f"dry run: would open on {o['miner'][:8]}, escrow {o['escrow']:g}"); break
                c.execute("BEGIN IMMEDIATE")                       # re-check and record the open in one transaction
                if line_state(c, j["id"])[0] != "open" or opened() >= a.cap or per_miner(o["miner"]) >= a.per_miner:
                    c.execute("ROLLBACK"); continue
                claimed = reg is not None and j.get("key")
                if claimed and not claim(reg, j["key"], j["id"]):
                    c.execute("ROLLBACK"); log(f"{j['id']}: work key {j['key']} already claimed in the registry: skipped")
                    note(c, note="work key already claimed in the registry: skipped"); break
                try:
                    aid = c.execute("INSERT INTO attempts(line, ts, miner, model, escrow, indexer, state, prompt_chars, planned_gn) "
                                    "VALUES(?,?,?,?,?,?,?,?,?)", (j["id"], now(), o["miner"], o["model"], o["escrow"], o["indexer"],
                                                                  "opening", len(j["prompt"]), math.ceil(planned_gn(a, j)))).lastrowid
                    c.execute("COMMIT")
                except BaseException:      # the CLI was never started, so nothing can have been paid: free the key this run just claimed
                    try: c.execute("ROLLBACK")
                    except sqlite3.Error: pass
                    if claimed: settle_key(reg, j["key"], "failed")
                    raise
                st["line"] = j["id"]
                log(f"{j['id']} -> {o['miner'][:8]} {o['model']} escrow {o['escrow']:g} FLOP", in_view=True)
                note(c, phase="in_session", miner=o["miner"][:8], escrow=o["escrow"],
                     note=f"opened on {o['miner'][:8]}, escrow cap {o['escrow']:g}, {len(pool)} eligible")
                r = run_session(a, o, j["prompt"], mt); end = now(); why = None
                if r["state"] == "settled":                        # checked before the UPDATE so the verdict is stored with it
                    try: why = reply_check(r.get("reply"), j["prompt"], a.ratio, a.min_chars)
                    except Exception as e: why = f"reply check failed ({type(e).__name__})"
                c.execute("UPDATE attempts SET state=?, channel=?, settle_tx=?, reply=?, detail=?, end_ts=?, completion_tokens=?, "
                          "finish_reason=?, cooperative=?, verified_turns=?, reply_note=? WHERE id=?",
                          (r["state"], r.get("channel"), r.get("settle_tx"), r.get("reply"), r.get("detail"), end, r.get("completion_tokens"),
                           r.get("finish_reason"), r.get("cooperative"), r.get("verified_turns"), why, aid))
                st["line"] = None
                if reg is not None and j.get("key"): settle_key(reg, j["key"], r["state"])
                log(f"{j['id']}: {r['state']} {r.get('detail', '')[:120]}", in_view=r["state"] == "settled")
                note(c, phase="between", note=f"{r['state']}: {r.get('detail', '')[:120]}")
                if r["state"] == "settled":
                    if why: log(f"{j['id']}: settled but reply not accepted ({why}); the line stays settled and is not paid again")
                    break
                if r["state"] == "unknown": break
                if r["state"] == "noffer":
                    nmiss += 1
                    if nmiss >= a.max_misses: stop(f"{nmiss} opens refused before a channel (offers gone or fees): stopping"); return
                time.sleep(a.gap)
            time.sleep(a.gap)
    except BaseException as e:
        st["stop"] = ("interrupted (Ctrl-C)" if isinstance(e, KeyboardInterrupt) else f"stopped by {type(e).__name__}") + \
                     (f"; {st['line']} is HELD until resolve" if st["line"] else "")
        if isinstance(e, KeyboardInterrupt): raise KeyboardInterrupt(st["stop"] + ("" if st["line"] else "; nothing was in session")) from None
        raise
    finally:
        if lock: lock.release()
        note(c, phase="stopped", stop_reason=st["stop"])
        keys.__exit__()
        if shown:
            if isinstance(sys.stdout, SafeOut): sys.stdout = sys.stdout.view
            try: shown.__exit__(None, None, None)
            except Exception: pass

def cmd_status(a):
    c = db(a.db)
    for s, n, e in c.execute("SELECT state, count(*), coalesce(sum(escrow),0) FROM attempts GROUP BY state"): print(f"{s:9} {n:4}  {e:g} FLOP escrow")
    n = c.execute("SELECT count(DISTINCT miner) FROM attempts WHERE state != 'noffer'").fetchone()[0]
    print(f"distinct miners {n}")
    for lid, ch, d in c.execute("SELECT line, channel, detail FROM attempts WHERE state IN ('unknown','opening')"):
        print(f"HELD {lid}: channel {ch or '?'}: {d or 'run interrupted'}. Check it (`flop channel ...`), then `resolve {lid} --settled|--retry`")

def cmd_resolve(a):
    c = db(a.db); n = c.execute("UPDATE attempts SET state=? WHERE line=? AND state IN ('unknown','opening')",
                                ("settled" if a.settled else "failed", a.line)).rowcount
    print(f"{n} attempt(s) of {a.line} marked {'settled' if a.settled else 'failed (line may run again)'}")
    if a.registry:
        r = registry(a.registry)
        k = (r.execute("UPDATE work SET state='settled' WHERE line=? AND tool='floponce'", (a.line,)) if a.settled else
             r.execute("DELETE FROM work WHERE line=? AND tool='floponce' AND state IN ('opening','unknown')", (a.line,))).rowcount
        print(f"registry: {k} key(s) {'settled' if a.settled else 'freed'}")

def accepted(c, a):
    out = {}
    for lid, model, reply, pc in c.execute("SELECT line, model, reply, prompt_chars FROM attempts WHERE state='settled' ORDER BY ts"):
        r = strip_think(reply)
        if r and len(r) >= a.min_chars and len(r) * a.ratio >= (pc or 0): out[lid] = (model, r)
    return out

def cmd_render(a):
    c = db(a.db); acc = accepted(c, a); jobs = load_jobs(a.jobs) if a.jobs else [{"id": k} for k in acc]
    md = [f"# {a.title}", "", f"{sum(1 for j in jobs if j['id'] in acc)} of {len(jobs)} lines answered. Each answer was written by a "
          "FLOP testnet miner in one paid session; check sources before relying on it.", ""]
    for j in jobs:
        if j["id"] not in acc: continue
        model, r = acc[j["id"]]
        md += [f"## {j.get('title') or j['id']}", "", " · ".join(x for x in (j.get("url"), model.split("/")[-1]) if x), "", r, ""]
    open(a.out, "w").write("\n".join(md)); print(f"wrote {a.out}")

def cmd_export(a):
    c = db(a.db)
    with open(a.out, "w") as f:
        for lid, st, model, ch, tx, reply in c.execute("SELECT line, state, model, channel, settle_tx, reply FROM attempts ORDER BY ts"):
            f.write(json.dumps(dict(id=lid, state=st, model=model, channel=ch, settle_tx=tx, reply=reply)) + "\n")
    print(f"wrote {a.out}")

# ---------- watch: a read-only view of a ledger ----------
# The viewer opens the ledger read-only and never calls db() (no CREATE, ALTER or journal change). It never touches
# <db>.lock: a probe at the moment a run starts would make that run exit. It makes no network call. It shows miners as
# 8-character prefixes and never a reply, channel, keystore path, password variable or command line. (SQLite itself may
# create the empty -wal/-shm side files of a WAL ledger for a read-only reader; the ledger file is never written.)
# Best effort, since the viewer never knows the keystore path or the variable name: paths (/x, ~/x, ./x, ../x), file names
# like wallet.json, the name after "environment variable ...:" (the CLI says "keystore password environment variable
# is unset: NAME"), and an upper-case name shortly after "env" or "password".
PATHLIKE = re.compile(r"(?<![\w:/.~-])(?:~|\.{1,2})?/[^\s'\"`,;)]+|(?<![\w/.~-])[\w.-]+(?:/[\w.-]+)*\.(?:json|key|pem|txt|env)\b")
ENVLIKE = re.compile(r"((?i:environment variable)[^:\n]{0,24}:\s*)[`'\"]?[\w.-]+|((?i:env|password)[^\n]{0,40}?)\b[A-Z][A-Z0-9_]{2,}\b")
def scrub(s):
    """Text from the CLI or a ledger, safe to show: no control characters, file paths or environment variable names."""
    s = PATHLIKE.sub("<path>", re.sub(r"[\x00-\x1f\x7f-\x9f]", " ", str(s or "")))
    return ENVLIKE.sub(lambda m: (m.group(1) or m.group(2)) + "<env>", s)

_starts = {}
def proc_start(pid):
    """When process `pid` started (epoch s, from ps), or None. Re-read every 5 s, so a recycled pid is noticed."""
    t, at = _starts.get(pid, (None, 0))
    if time.time() - at > 5:
        try:
            out = subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)], capture_output=True, text=True, timeout=5,
                                 env=dict(os.environ, LC_ALL="C")).stdout
            t = time.mktime(time.strptime(" ".join(out.split()), "%a %b %d %H:%M:%S %Y")) if out.strip() else None
        except Exception:
            t = None
        _starts[pid] = (t, time.time())
    return t

def liveness(rs):
    """LIVE, LIVE? (alive, start time unknown), STALE (no stop record and the run's process is gone), DONE, or None."""
    if not rs: return None
    if rs.get("phase") == "stopped": return "DONE"
    try: pid = int(rs.get("pid") or 0)
    except (TypeError, ValueError): return "STALE"
    if pid <= 1: return "STALE"                            # kill(0) or kill(-1) would signal a whole process group
    try: os.kill(pid, 0)
    except OSError: _starts.pop(pid, None); return "STALE"   # gone, or another user's process (EPERM): not this run
    t = proc_start(pid)
    if t is None: return "LIVE?"
    return "LIVE" if t <= (rs.get("started_ts") or 0) + 5 else "STALE"     # started after the run did: a recycled pid

ATT_COLS = ("id", "line", "ts", "miner", "model", "escrow", "state", "detail") + tuple(k for k, _ in NEW_COLS)
def snapshot(path):
    """What the view needs, from the ledger opened read-only (an older ledger reads as NULL for the 0.2 columns)."""
    c = sqlite3.connect("file:" + urllib.parse.quote(os.path.abspath(path)) + "?mode=ro", uri=True)
    try:
        have = {r[1] for r in c.execute("PRAGMA table_info(attempts)")}
        sel = ", ".join(k if k in have else f"NULL AS {k}" for k in ATT_COLS)
        att = [dict(zip(ATT_COLS, r)) for r in c.execute(f"SELECT {sel} FROM attempts ORDER BY id")] if have else []
        rs = None
        if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='run_status'").fetchone():
            cur = c.execute("SELECT * FROM run_status WHERE id=1"); row = cur.fetchone()
            if row: rs = dict(zip([d[0] for d in cur.description], row))
    finally:
        c.close()
    return dict(db=os.path.basename(path), now=time.time(), attempts=att, status=rs, live=liveness(rs))

def clock(t): return time.strftime("%H:%M:%S", time.localtime(t)) if t else "--:--:--"
def mmss(s): return f"{int(s) // 60}:{int(s) % 60:02d}" if s is not None and s >= 0 else "-"
LIVE_LABEL = {"LIVE": "LIVE (pid ok)", "LIVE?": "LIVE? (pid ok, start time unknown)", "STALE": "STALE (run gone, no stop record)",
              "DONE": "DONE", None: "no run status (older ledger, or no run yet)"}

def view(s, mode="watch", keys=None):
    """What the screen says. Every state is a word; the INFO notes say what the numbers are and are not. `keys`: the Keys of the
    terminal the screen is on, if it has any."""
    rs, att, live, t_now = s["status"] or {}, s["attempts"], s["live"], s["now"]
    alive = live in ("LIVE", "LIVE?"); tries = rs.get("tries"); by = {}
    for x in att: by.setdefault(x["line"], []).append(x)
    try: listed = [x for x in json.loads(rs.get("lines") or "[]") if isinstance(x, dict) and "id" in x]
    except ValueError: listed = []
    guards = {x["id"]: x.get("guard") for x in listed}
    order = [x["id"] for x in listed] + [l for l in by if l not in guards]
    cur = rs.get("line") if alive else None; phase = rs.get("phase")
    out = []
    for i, lid in enumerate(order):
        xs = by.get(lid, []); st = {x["state"] for x in xs}; real = [x for x in xs if x["state"] != "noffer"]
        r = dict(line=scrub(lid), state="not run", try_=f"{len(real)}/{tries}" if tries else str(len(real)),
                 miner="–", max="–", took="–", tokens="–", note="", ts=xs[-1]["ts"] if xs else 0, i=i)
        def use(x, took_to=None):
            end = x["end_ts"] or took_to
            r.update(miner=scrub(x["miner"] or "–")[:8], max=f"{x['escrow']:.1f}" if x["escrow"] is not None else "–",
                     took=mmss(end - x["ts"]) if end and x["ts"] else "–",
                     tokens=str(x["completion_tokens"]) if x["completion_tokens"] is not None else "–")
        if "settled" in st:
            x = [x for x in xs if x["state"] == "settled"][-1]; use(x); r["state"] = "settled"
            if x["end_ts"] is None: r["note"] = "no reply verdict recorded"           # written by floponce 0.1
            else: r["note"] = "reply NOT accepted: " + scrub(x["reply_note"]) if x["reply_note"] else "reply accepted"
            if len(real) > 1: r["note"] += f"; {len(real) - 1} earlier tr{'y' if len(real) == 2 else 'ies'} failed"
        elif lid == cur and phase == "in_session" and "opening" in st:
            use([x for x in xs if x["state"] == "opening"][-1], took_to=t_now); r.update(state="in session", note="not settled yet")
        elif "opening" in st or "unknown" in st:
            x = [x for x in xs if x["state"] in ("opening", "unknown")][-1]; use(x); r["state"] = "HELD"
            r["note"] = ("interrupted, outcome unknown" if x["state"] == "opening" else "unknown: " + scrub(x["detail"])) + \
                        ": check the wallet's channels, then resolve"
        elif guards.get(lid):
            r.update(state="skipped", try_="–", note=scrub(guards[lid]))
        else:
            if real: use(real[-1]); r.update(state="failed", note=("gave up: " if tries and len(real) >= tries else "") + scrub(real[-1]["detail"]))
            elif xs: use(xs[-1]); r.update(state="refused", miner="–", max="–", took="–",
                                           note=f"{len(xs)} open{'s' if len(xs) > 1 else ''} refused before a channel (not a try); a new run tries again")
            if lid == cur and phase in ("reading_offers", "waiting_pool", "waiting_fee", "waiting_wallet", "between", "starting"):
                r["state"] = "waiting" if phase.startswith("waiting") else "next"
        out.append(r)
    rank = {"in session": 0, "HELD": 1, "next": 2, "waiting": 2, "skipped": 4, "refused": 5, "not run": 5}
    shown = sorted(out, key=lambda r: (rank.get(r["state"], 3), -r["ts"] if rank.get(r["state"], 3) == 3 else r["i"]))
    kinds = [{"next": "not run", "waiting": "not run", "HELD": "held"}.get(r["state"], r["state"]) for r in out]
    words = [k for k in ("settled", "held", "in session", "failed", "refused", "skipped", "not run") if k in kinds]
    held = [r["line"] for r in out if r["state"] == "HELD"]; dry = bool(rs.get("dry_run")); fee, mf = rs.get("fee"), rs.get("max_fee")
    opened = sum(1 for x in att if x["state"] != "noffer"); fin = sum(k in ("settled", "held", "failed") for k in kinds)
    runnable = len(out) - kinds.count("skipped")
    v = dict(db=scrub(s["db"]), model=scrub((rs.get("model") or (att[-1]["model"] if att else None) or "–").split("/")[-1]), clock=clock(t_now),
             badge=("DRY RUN: SPENDS NOTHING", "badge") if dry else ("PAID RUN", "warn") if mode == "live" else ("READ-ONLY: SPENDS NOTHING", "badge"),
             metrics=[("SETTLED MAX", f"{sum(x['escrow'] or 0 for x in att if x['state'] == 'settled'):.1f} FLOP", "", False),
                      ("CAP", f"{opened}/{rs['cap']}" if rs.get("cap") is not None else str(opened), "opened", False),
                      ("POOL", str(rs["pool"]) if rs.get("pool") is not None else "–", "eligible", False),
                      ("FEE", f"{fee:.1f}x" if fee is not None and not dry else "–", "dry run" if dry else "", bool(fee and mf and fee > mf))],
             progress=f"{fin} of {runnable} runnable lines finished", counts=[(f"{kinds.count(k)} {k}", k) for k in words],
             squares=[k for k in words if k != "skipped" for _ in range(kinds.count(k))], rows=shown, miners=[], log=[])
    if alive and phase == "in_session":
        op = [x for x in by.get(cur, []) if x["state"] == "opening"]
        now_ = (f"{scrub(cur)} in session on {scrub(rs.get('miner'))}: {mmss(t_now - op[-1]['ts'] if op else 0)} of "
                f"{mmss((rs.get('duration') or 0) + 600)}; no progress until the CLI exits", "cyan")
    elif alive: now_ = (scrub(rs.get("note")) or "starting", "amber" if str(phase).startswith("waiting") else "cyan")
    elif live == "DONE": now_ = (f"DONE: {scrub(rs.get('stop_reason')) or 'stopped'} ({clock(rs.get('updated_ts'))})", "b")
    elif live == "STALE": now_ = (f"STALE: the run (pid {rs.get('pid')}) is gone and left no stop record (crash or kill); last phase {scrub(phase)}", "AMBER")
    else: now_ = ("no run status in this ledger (an older floponce, or no run yet): attempts only", "grey")
    last = max([rs.get("updated_ts") or 0] + [x["end_ts"] or x["ts"] or 0 for x in att])
    # (pieces, is it a standing note that a short terminal may drop?)
    v["info"] = [([("SETTLED MAX is the offer minimum, not a receipt", "grey")], True), ([("CAP counts failed and held lines", "grey")], True)]
    if last: v["info"].append(([(f"last event {clock(last)}" + (f"  ·  {LIVE_LABEL[live]}" if alive else ""), "grey")], False))
    v["info"].append(([now_], False))
    if dry: v["info"].append(([("dry run: nothing is opened or paid", "grey")], False))
    if held and not alive:
        v["info"].append(([("HELD", "AMBER"), (f": {', '.join(held[:6])}{' ...' if len(held) > 6 else ''}: a new run skips these lines until you resolve them", "amber")], False))
    elif alive and not dry: v["info"].append(([("a line in session stays ", "grey"), ("HELD", "AMBER"), (" until resolve", "grey")], True))
    word = {"settled": "settled", "failed": "failed", "unknown": "held", "noffer": "refused"}; per = {}
    for x in reversed(att[-40:]):
        m = scrub(x["miner"] or "–")[:8]; w = word.get(x["state"]) or ("in session" if x["line"] == cur and phase == "in_session" else "held")
        per.setdefault(m, {}); per[m][w] = per[m].get(w, 0) + 1
    v["miners"] = [(m, " ".join(f"{k} {w}" for w, k in d.items())) for m, d in list(per.items())[:6]]
    ev = []; cleared, top, running = keys and keys.mark or (None, -1, ())
    for x in att[-12:]:
        if x["id"] > top: ev.append((x["ts"] or 0, x["id"], 0, x["line"], f"opened on {scrub(x['miner'] or '–')[:8]}, escrow cap {x['escrow'] or 0:.1f}"))
        if x["state"] != "opening" and (x["id"] > top or x["id"] in running):
            d = scrub(x["detail"])[:90]
            txt = {"settled": "settled" + (f", {x['completion_tokens']} tokens" if x["completion_tokens"] is not None else "") +
                              (f", finish {scrub(x['finish_reason'])}" if x["finish_reason"] else ""),
                   "failed": f"failed: {d}", "unknown": f"unknown: {d}", "noffer": f"refused before a channel: {d}"}.get(x["state"], scrub(x["state"]))
            ev.append((x["end_ts"] or x["ts"] or 0, x["id"], 1, x["line"], txt))
    ev.sort(reverse=True)
    v["log"] = [(clock(t), scrub(l), txt) for t, _, _, l, txt in ev[:5]]     # what the run does now is in INFO
    v["log_cleared"] = clock(cleared) if cleared else None                   # when c hid the entries up to then, on this screen only
    v["key"] = ("q", "quit") if mode == "watch" else ("ctrl-c", "stop the run") if mode == "live" and alive else None
    v["keys"] = []                                         # the other keys: (key, what it does, whether a press does something now)
    if v["key"] and keys and keys.fd is not None:
        if mode == "live" and phase == "waiting_wallet" and keys.stop_file:
            # from the note, as in INFO: both texts change in the same frame
            v["keys"].append(("k", "asked for the wallet", False) if f"; {ASKED} " in (rs.get("note") or "") else ("k", "ask for the wallet", True))
        v["keys"].append(("c", "clear the log", True))
    return v

ART = (("█▀▀ █   ", "█▀█", " █▀█ ", "█▀█", " █▄ █ █▀▀ █▀▀"), ("█▀  █   ", "█ █", " █▀▀ ", "█ █", " █ ▀█ █   █▀▀"),
       ("▀   ▀▀▀ ", "▀▀▀", " ▀   ", "▀▀▀", " ▀  ▀ ▀▀▀ ▀▀▀"))
LOGO_O = BORDER = "cyan"                                   # the o's in the name and every border, card and divider: one colour
STATE = {"in session": "CYAN", "next": "cyan", "waiting": "amber", "HELD": "AMBER", "held": "amber", "failed": "red", "refused": "red",
         "settled": "", "skipped": "grey", "not run": "grey", "used": "", "current": "cyan", "left": "grey"}        # the last three: time tiles
def shown(t): return t.replace("not run", "queued")        # the screen's word for a line that has not run yet; view() keeps its key
def mark(k):
    if k in ("not run", "next", "waiting", "refused", "skipped", "left"): return ("□", "tile" if STATE[k] == "grey" else STATE[k])
    return ("■", STATE[k].lower())
def tiles(states, n):
    """A row of n tiles, a space apart, for a list of states: the run's lines and a session's time are both drawn with it."""
    ms = [mark(states[i * len(states) // n]) for i in range(n)]
    return [(g + (" " if i < n - 1 else ""), st or "white") for i, (g, st) in enumerate(ms)]
def time_tiles(used, limit, n):
    """n tiles: the time used, the current one, the time left. At or past the limit every tile is used."""
    k = n * used // limit
    return tiles(["used"] * n if k >= n else ["used"] * k + ["current"] + ["left"] * (n - k - 1), n)
def size(ps): return sum(len(t) for t, _ in ps)
# Model, ledger and clock in the header. The default characters are in the usual fonts or their fallbacks and one column wide;
# FLOPONCE_ICONS=nerd takes the designer's shapes from a Nerd Font, and FLOPONCE_ICONS=none leaves them out.
ICONS = {"": "▣⛁◷", "nerd": "\U000f167a\U000f1632\U000f0150", "none": ""}
def crop(ps, w):
    """Pieces cut to w columns; a single sentence keeps the clock or the waiting time it ends with."""
    end = re.search(r" \([-\d:]+\)$", ps[0][0]) if len(ps) == 1 and size(ps) > w else None
    if end and w > len(end.group()) + 8: return [(ps[0][0][:w - len(end.group()) - 1] + "…" + end.group(), ps[0][1])]
    out = []
    for t, st in ps:
        if w <= 0: break
        out.append((t if len(t) <= w else t[:w - 1] + "…", st)); w -= len(t)
    return out
def columns(cells, widths, room, gap=None):
    """One row of cells: `gap` apart, or with the free space shared out evenly. A negative width aligns right."""
    ws = [abs(w) for w in widths]; free = max(0, room - sum(ws)); out = []; at = 0
    for i, (ps, w) in enumerate(zip(cells, widths)):
        ps = crop(ps, ws[i]); x = sum(ws[:i]) + (i * free // max(1, len(ws) - 1) if gap is None else i * gap) + (ws[i] - size(ps) if w < 0 else 0)
        out += [(" " * (x - at), "")] + ps; at = x + size(ps)
    return out

def session_time(v):
    """(seconds used, the CLI's time limit in seconds) of the running session, as view() states them in INFO; None if it doesn't."""
    for ps, _ in v["info"]:
        m = re.search(r" in session on .*: (\d+):(\d\d) of (\d+):(\d\d);", ps[0][0])
        if m:
            a, b, c, d = map(int, m.groups()); return (a * 60 + b, c * 60 + d) if c * 60 + d else None
def wallet_wait(v):
    """(the time waited, what was done about it or None) while the run waits for the wallet, as view() states them in INFO; else None."""
    for ps, _ in v["info"]:
        m = re.fullmatch(re.escape(WALLET_BUSY) + r" \((\d+:\d\d)\)(?:; (.*))?", ps[0][0])
        if m: return m.groups()
def said(t): return re.sub(r"^(\w+): \1$", r"last session \1", t)   # between sessions the ledger's note reads "settled: settled"
def doing(v):
    """(title, its style) of the first card, from the rows and the state line view() put in INFO. The line itself stays in INFO only, but
    the wait for the wallet is said in the card's header instead."""
    text, st = next(ps[0] for ps, standing in v["info"] if not standing and not ps[0][0].startswith("last event "))
    if any(r["state"] == "in session" for r in v["rows"]): return "IN SESSION", "session"
    return {"b": ("DONE", "chip"), "AMBER": ("STALE", "warn"), "amber": ("WAITING", "warn"), "grey": ("NO RUN STATUS", "chip")}.get(st) or \
           ("DRY RUN" if v["badge"][0].startswith("DRY RUN") else "STARTING" if text == "starting" or not v["miners"] else "BETWEEN SESSIONS", "chip")

def screen(v, width, height=None, art=True):
    """The view as lines of (text, style) pieces: one layout for every state, 112 columns wide or narrower. At a given size each
    panel keeps its place and height from session to session. In a short terminal the spacing goes first, then the standing notes,
    RECENT MINERS, LOG, the last rule, the first rule, the blank rows around the cards, the logo, the time bar and the first card. The
    blank rows under the name, above INFO and above the key go last; the table, what is HELD and what the run does now never do. The
    second blank row above LOG goes before anything else."""
    W = max(40, min(width, 132)); pad = 3 if W >= 80 else 1; room = W - 2 - 2 * pad; rows = v["rows"]; none = [("–", "grey")]
    line = [("─" * W, BORDER)]
    def ends(left, right): return left + [(" " * (W - size(left) - size(right)), "")] + right if size(left) + size(right) + 2 <= W else left
    def rule(name, sub=""):
        ps = [("── ", BORDER), (name, "b")] + ([("  " + sub, "grey")] if sub else []) + [(" ", "")]
        return ps + [("─" * max(0, W - size(ps)), BORDER)]
    def frame(lines, st=BORDER): return [[("│" + " " * pad, st)] + ps + [(" " * (W - 2 - pad - size(ps)), ""), ("│", st)] for ps in (crop(ps, room) for ps in lines)]
    def edge(l, r, st=BORDER): return [(l + "─" * (W - 2) + r, st)]
    def flop(t): return none if t == "–" else [(t, "b"), (" FLOP", "grey")]
    def value(t, st=""): return none if t == "–" else [(t, st)]

    badge = [(f" {v['badge'][0]} ", v["badge"][1])]
    meta = [(v["model"], ""), ("  ·  ", "dot"), (v["db"], ""), ("  ·  ", "dot"), (v["clock"], "grey")]
    icons = ICONS.get(os.environ.get("FLOPONCE_ICONS", "").lower(), ICONS[""]) if art else ""
    for i, icon in enumerate(icons): meta.insert(3 * i, (icon + " ", "grey"))
    def head(big):
        if big and art and 32 + 3 + size(badge) + 2 + size(meta) <= W:
            art_ = [[(t, LOGO_O if i in (1, 3) else "") for i, t in enumerate(r)] for r in ART]
            return [art_[0], ends(art_[1] + [("   ", "")] + badge, meta), art_[2]]
        name = [("fl", "b"), ("o", LOGO_O.upper()), ("p", "b"), ("o", LOGO_O.upper()), ("nce", "b"), ("   ", "")] + badge
        return [ends(name, meta) if size(name) + size(meta) + 2 <= W else ends(name, meta[-1:])]      # only the clock: always fits
    ms = [([(name, "grey")], [(val, "AMBER" if warn else "b"), (" " + unit if unit else "", "")]) for name, val, unit, warn in v["metrics"]]
    metrics = [columns([m[i] for m in ms], [max(w, size(a), size(b)) for w, (a, b) in zip((12, 14, 12, 6), ms)], W) for i in (0, 1)]

    # The first card: the session, or what the run does instead. Its height and columns are the same in every state.
    v = dict(v, info=[([(said(ps[0][0]), *ps[0][1:])] + list(ps[1:]), standing) for ps, standing in v["info"]])
    title, title_st = doing(v); cur = next((r for r in rows if r["state"] == "in session"), None); t = session_time(v) if cur else None
    lw = min(18 if W >= 80 else 10, max([4] + [len(r["line"]) for r in rows])); tw = max([3] + [len(r["try_"]) for r in rows])
    if title in ("DONE", "STALE", "NO RUN STATUS"):
        card = [(shown(k).upper(), [(c.split()[0], STATE[k].upper() if k == "held" else "b")], 7) for c, k in v["counts"]]; spare = ["SKIPPED", "QUEUED"]
    else:
        of = cur or next((r for r in rows if r["state"] in ("next", "waiting")), None); spare = ["OPENED", "TRY"]
        card = [("LINE", [(of["line"], "b")] if of else none, lw), ("OPENED", [(clock(cur["ts"]), "b")] if cur else none, 8),
                ("MINER", value(cur["miner"], "b") if cur else none, 8), ("TRY", value(of["try_"], "b") if of else none, tw),
                ("ESCROW CAP", flop(cur["max"]) if cur else none, 10),
                ("TOOK" if cur and not t else "CLI TIME LIMIT", [(cur["took"], "b")] + ([(f" / {mmss(t[1])}", "grey")] if t else []) if cur else none, 14)]
    wide = lambda: [w if k == "LINE" else max(w, len(k), size(ps)) for k, ps, w in card]
    while spare and sum(wide()) + len(card) - 1 > room: card = [c for c in card if c[0] != spare[0]]; spare.pop(0)
    fields = [columns([[(k, "grey")] for k, _, _ in card], wide(), room), columns([ps for _, ps, _ in card], wide(), room)]
    if t:                                                  # time used, not progress: the CLI reports nothing until it exits
        pct = f"{100 * t[0] // t[1]}%"; left = [("TIME USED: ", "grey")] + time_tiles(*t, max(1, (room - 12 - len(pct)) // 2))
        fields2 = left + [(" " * (room - size(left) - len(pct)), ""), (pct, "b")]
    else: fields2 = []                                     # the row stays, so nothing moves; without a limit there is no bar, and none is made up
    wait = wallet_wait(v); card_st = "amber" if title == "WAITING" else BORDER; top = [("╭─ ", card_st), (f" {title} ", title_st)]
    if wait:                                               # the wait for the wallet is said here: in fewer words, but always with its time
        for text in (WALLET_BUSY, WALLET_BUSY.split(";")[0], "wallet in use"):
            top[1:] = [(f" {title}:", title_st), (f" {text} ({icons[2] + ' ' if icons else ''}{wait[0]})", "amber")]
            if size(top) + 3 <= W: break
    top += [(" " + "─" * (W - size(top) - 2) + "╮", card_st)]
    can_ask = any(k == "k" and on for k, _, on in v.get("keys", []))
    news = [(wait[1], "amber")] if wait and wait[1] else [("k", "b"), (" asks the other program to finish", "grey")] if can_ask else []
    def info(lvl, measure):
        """The INFO lines at one level. The wait for the wallet is in the card's header: here is only what is new, if anything."""
        out = [ps for ps, standing in v["info"] if lvl < 3 or not standing and (lvl < 6 or not ps[0][0].startswith("last event "))]
        if wait and not measure: out = [ps if not ps[0][0].startswith(WALLET_BUSY) else news if lvl < 11 else [(f"{WALLET_BUSY} ({wait[0]})", ps[0][1])] for ps in out]
        return [ps for ps in out if ps]

    # The table: fixed columns, so they don't move with the states and notes; a narrow one gives its room to the notes.
    names = dict(line="LINE", state="STATE", try_="TRY", miner="MINER", max="MAX FLOP", took="TOOK", tokens="TOKENS")
    def row(r):
        off = r["state"] in ("not run", "skipped")
        return dict(line=[(r["line"], "grey" if off else "b")], state=[(mark(r["state"])[0] + " ", STATE[r["state"]].lower()), (shown(r["state"]), STATE[r["state"]])],
                    try_=value(r["try_"]), miner=value(r["miner"]), max=flop(r["max"]), took=value(r["took"]), tokens=value(f"{int(r['tokens']):,}" if r["tokens"].isdigit() else r["tokens"]), note=[(r["note"] or "–", "grey")])
    cells = [row(r) for r in rows]; least = dict(line=lw, state=12, try_=tw, miner=8, max=8, took=5, tokens=6)
    for drop in ((), ("tokens",), ("tokens", "took")):
        ks = [k for k in names if k not in drop]; ws = [lw if k == "line" else max([least[k]] + [size(c[k]) for c in cells]) for k in ks]
        free = room - sum(ws) - len(ks)
        if free >= 16: break
    gap = max(1, min(6, 1 + (free - 36) // len(ks))); ws = [-w if k == "tokens" else w for k, w in zip(ks, ws)] + [max(1, free - (gap - 1) * len(ks))]
    labels = columns([[(names[k], "grey")] for k in ks] + [[("NOTE", "grey")]], ws, room, gap)
    body = [columns([c[k] for k in ks] + [c["note"]], ws, room, gap) for c in cells] or [none]
    counts = [p for i, (c, k) in enumerate(v["counts"]) for p in ((", " if i else "", "grey"), (shown(c), STATE[k].lower() or "grey"))]
    sq = v["squares"]; n_sq = max(0, min(len(sq), 40, (room - len(v["progress"]) - 9) // 2))
    foot = [([("LINES  ", "grey")] + tiles(sq, n_sq) + [("   ", "")] if n_sq else []) + [(v["progress"], "")], counts or none]
    held = [r for r in rows if r["state"] == "HELD"]
    if held:                                               # what is at risk and what to do, whatever the table has room for
        amount = sum(float(r["max"]) for r in held if r["max"] != "–"); risk = f"up to {amount:.1f} FLOP at risk: " if amount else ""
        long = f": {len(held)} line{'s' if len(held) > 1 else ''}, {risk}check the wallet's channels, then resolve"
        held = [[("HELD", "AMBER"), (long if len(long) + 4 <= room else f": {risk}check channels, resolve", "amber")]]

    def words(d): return [(x, STATE.get(x, "").lower()) for x in re.split("(" + "|".join(STATE) + ")", d) if x]
    def event(x):                                          # what happened, then the figures, or the error code and the CLI's words
        what, sign, rest = re.match(r"(.*?)(?:([,:]) (.*))?$", x, re.S).groups()
        if sign != ":": return [(what, "")] + ([("  ·  ", "dot"), (rest, "grey")] if rest else [])
        code, words_ = re.match(r"(?:([A-Z]+(?:_[A-Z0-9]+)+)(?:: |$))?(.*)", rest, re.S).groups()
        return [(what, "")] + ([("  " + code, "RED")] if code else []) + ([(f'  "{words_}"', "grey")] if words_ else [])
    each = [[(m + "    ", "")] + words(d) for m, d in v["miners"]] or [none]
    joined = [[p for i, (m, d) in enumerate(v["miners"]) for p in [(("   " if i else "") + m + " ", "")] + words(d)] or none]
    log_ = [[(c + "  ", "grey"), (l, "b"), ("  ", "")] + event(x) for c, l, x in v["log"]]
    if v.get("log_cleared"): log_ = (log_ + [[(v["log_cleared"] + "  log cleared on this screen; the ledger keeps every entry", "grey")]])[:5]     # no blank rows
    else: log_ = log_ or [none]; log_ += [[]] * (5 - len(log_) if height else 0)
    if height: each += [[]] * (6 - len(each))              # both at full height from the start: nothing moves later
    def footer(log_shown):
        ks = [(*v["key"], True)] + [k for k in v.get("keys", []) if k[0] != "c" or log_shown]
        for short in (False, True):                        # a narrow terminal gets the first word of each
            ps = [p for k, what, on in ks for p in (("   ", ""), (f" {k} ", "chip" if on else "grey"), (" " + (what.split()[0] if short else what), "grey"))][1:]
            if size(ps) <= W: break
        return ps

    def build(lvl, n, second, measure=False):
        """The rows at one level. second: the second blank row above LOG. measure: count the rows that a cleared LOG or a line that moved
        out of INFO would take, so nothing else moves when they go or come back."""
        keep = [[]] if lvl < 12 else []; one = [[]] if lvl < 8 else []; gap = [[], []] if not lvl else one
        air = [[]] if lvl < 2 else []; inset = [[]] if not lvl else []
        o = head(lvl < 9) + keep + ([line, []] if lvl < 7 else []) + metrics + gap
        if lvl < 11:
            o += [top] + frame(air + fields + air + ([fields2] if lvl < 10 else []) + air, card_st) + [edge("╰", "╯", card_st)] + one
        more = [[(f"... {len(body) - n} more line{'s' if len(body) - n > 1 else ''}", "grey")]] if n < len(body) else []
        o += [edge("╭", "╮")] + frame([labels]) + [edge("├", "┤")] + frame(inset + body[:n] + more + inset)
        if lvl < 8: o += [edge("├", "┤")]
        o += frame(held + (foot if lvl < 6 else [counts + [("  ·  ", "dot"), (v["progress"], "")]])) + [edge("╰", "╯")] + (gap or keep)
        if lvl < 4: o += [rule("RECENT MINERS", "one session at a time, not parallel lanes")] + (each if lvl < 2 else joined) + gap
        if lvl < 5: o += [[]] * second + [rule("LOG", "from the ledger")] + log_ + [[]] * (5 - len(log_) if measure else 0) + gap
        says = info(lvl, measure)
        if says: o += [rule("INFO")] + [[("• ", "grey")] + crop(ps, W - 2) for ps in says]
        while not o[-1]: o.pop()                           # without an INFO there is no room left for one
        if v["key"]: o += (keep + [line] if lvl < 6 else []) + 2 * keep + [footer(lvl < 5)]
        return o
    total = len(body); n = min(total, 40); lvl = 0; second = 1
    if height:
        for lvl, second in ((l, x) for l in range(13) for x in ((1, 0) if l < 5 else (0,))):
            room_ = height - len(build(lvl, 0, second, True)) + 1       # build(.., 0, ..) already counts a "more lines" row
            if room_ >= min(total, 41 if second else 4 if lvl < 8 else 3): break       # the second blank row never costs a row of the table
        n = min(n, room_ if room_ >= total else max(1, room_ - 1))
    return [crop(ps, W) for ps in build(lvl, n, second)]

ASCII = str.maketrans({"─": "-", "■": "#", "□": ".", "–": "-", "•": "*", "·": "|", "…": "~",
                       "│": "|", "╭": "+", "╮": "+", "╰": "+", "╯": "+", "├": "+", "┤": "+"})
SGR = {"b": "1", "white": "39", "grey": "2", "dot": "2", "cyan": "36", "CYAN": "1;36", "amber": "33", "AMBER": "1;33", "red": "31", "RED": "1;31",
       "tile": "2", "chip": "7", "badge": "30;42", "warn": "30;43", "session": "30;46"}
def plain(v, width=100, height=None, color=False):
    """The same screen as ASCII lines; with color, SGR styles only repeat what the words already say."""
    out = []
    for ps in screen(v, width - 1, height, art=False):
        while ps and not ps[-1][0].strip() and ps[-1][1] not in ("badge", "chip"): ps = ps[:-1]
        out.append("".join(f"\x1b[{SGR[s]}m{t.translate(ASCII)}\x1b[0m" if color and s else t.translate(ASCII) for t, s in ps).rstrip())
    return out

class Region:
    """A block redrawn in place at the bottom of the terminal about once a second (stdlib; like Rich's Live). While it
    is up, whole lines printed to stdout appear above it: `run --live` prints what the view doesn't show."""
    def __init__(self, frame, interval=1.0):
        self.frame, self.interval, self.out = frame, interval, sys.stdout
        self.n, self.buf, self.last, self.lock, self.done = 0, "", [], threading.RLock(), threading.Event()
    def __enter__(self):
        self.out.write("\x1b[?25l"); sys.stdout = self; self.draw()
        self.t = threading.Thread(target=self._loop, daemon=True); self.t.start(); return self
    def __exit__(self, *exc):
        self.done.set(); self.t.join(10)
        with self.lock:
            if self.buf: self.write("\n")
            sys.stdout = self.out
        self.draw(); self.out.write("\x1b[?25h"); self.out.flush()
    def _loop(self):
        try:
            while not self.done.wait(self.interval): self.draw()
        except Exception:                                  # the terminal went away: stop drawing, the run goes on
            pass
    def _paint(self, lines):
        if self.n: self.out.write(f"\r\x1b[{self.n}A\x1b[J")
        self.out.write("".join(l + "\n" for l in lines)); self.out.flush(); self.n, self.last = len(lines), lines
    def draw(self):
        try: lines = self.frame()
        except Exception as e: lines = [f"floponce view: {type(e).__name__}: {scrub(e)}"[:76]]
        with self.lock: self._paint(lines)
    def write(self, s):                                    # sys.stdout while the region is up
        with self.lock:
            self.buf += s
            if "\n" in self.buf:
                head, _, self.buf = self.buf.rpartition("\n")
                if self.n: self.out.write(f"\r\x1b[{self.n}A\x1b[J"); self.n = 0
                self.out.write(head + "\n"); self._paint(self.last)
        return len(s)
    def flush(self): self.out.flush()
    def __getattr__(self, k): return getattr(self.out, k)

class SafeOut:
    """stdout during `run --live`. log() runs between the COMMIT of an open and the CLI, so a view that raises there would
    hold a line that was never sent: if the view's writer fails once, every later write goes straight to the terminal."""
    def __init__(self, view, real): self.view, self.real, self.failed = view, real, False
    def _do(self, name, *a):
        if not self.failed:
            try: return getattr(self.view, name)(*a)
            except Exception: self.failed = True
        return getattr(self.real, name)(*a)
    def write(self, s): return self._do("write", s)
    def flush(self): return self._do("flush")
    def __getattr__(self, k): return getattr(self.real, k)
_drawn = {"ok": True}                                      # False while the view can't be drawn
def view_on_screen(): return isinstance(sys.stdout, SafeOut) and not sys.stdout.failed and _drawn["ok"]

class Keys:
    """Single keypresses from a terminal stdin (cbreak: no echo, Ctrl-C still works); without one, just a sleep. The terminal gets
    its settings back on every way out. In the background it is left alone: reading or changing it there would stop the run.
    Also what the keys of a live view did: c clears the LOG of this screen (only `mark` changes, never the ledger), and k asks
    the program that holds the wallet to finish, by creating --wallet-stop-file."""
    def __init__(self, stop_file=None):
        self.fd = self.old = self.t = self.mark = self.error = None; self.stop_file, self.seen = stop_file, []
        self.ask, self.done, self.sigs, self.draw = threading.Event(), threading.Event(), [], lambda: None
    def __enter__(self):
        fd = sys.stdin.fileno() if sys.stdin and sys.stdin.isatty() else None
        if fd is not None and self.foreground(fd):
            import termios, tty; self.old = termios.tcgetattr(fd); self.fd = fd; atexit.register(self.restore)
            self.sigs = [x for x in (signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT) if signal.getsignal(x) == signal.SIG_DFL]
            for x in self.sigs: signal.signal(x, self.killed)
            tty.setcbreak(fd)
        return self
    def __exit__(self, *exc):
        self.done.set(); self.t and self.t.join(5); self.restore(); atexit.unregister(self.restore)
        for x in self.sigs: signal.signal(x, signal.SIG_DFL)
        self.sigs = []
    def foreground(self, fd):
        try: return os.tcgetpgrp(fd) == os.getpgrp()
        except OSError: return True                        # not our controlling terminal: no job control, so nothing stops us
    def restore(self):
        fd, self.fd = self.fd, None
        if fd is None or not self.foreground(fd): return   # in the background the terminal already has the shell's settings
        import termios
        try: termios.tcsetattr(fd, termios.TCSANOW, self.old)
        except termios.error: pass                         # the terminal is gone
    def killed(self, sig, frame):
        """Die of the signal as without keys (a session in progress is left alone), but give the terminal and its cursor back first."""
        self.restore()
        try: os.write(1, b"\x1b[?25h")
        except OSError: pass
        signal.signal(sig, signal.SIG_DFL); os.kill(os.getpid(), sig)
    def get(self, timeout):
        fd = self.fd
        if fd is None or not self.foreground(fd): time.sleep(timeout); return None
        import select
        if not select.select([fd], [], [], timeout)[0]: return None
        k = os.read(fd, 1)
        if not k: self.fd = None                           # stdin closed
        return k.decode(errors="ignore")
    def listen(self):
        """Read the keys in a thread: the run itself spends its time blocked in a session or a wait."""
        def loop():
            try:
                while not self.done.is_set(): self.press(self.get(0.2))
            except Exception: self.restore()               # the run goes on without keys
        if self.fd is not None: self.t = threading.Thread(target=loop, daemon=True); self.t.start()
    def press(self, k):
        if k in ("k", "K"): self.ask.set()                 # wait_for_wallet acts on it, and nothing else does
        if k in ("c", "C"):                                # the entries on the screen, not one that arrived since it was drawn
            self.mark = (time.time(), max([x["id"] for x in self.seen], default=-1), {x["id"] for x in self.seen if x["state"] == "opening"}); self.redraw()
    def request(self):
        """During a wait for the wallet: pass on a press of k. -> what there is to say about it, or None. The file stays until the other
        program removes it, so a second press changes nothing; once it is gone, k can ask again."""
        pressed = self.ask.is_set(); self.ask.clear()
        if not self.stop_file: return None
        if pressed:
            try: open(self.stop_file, "a").close(); self.error = None
            except OSError as e: self.error = type(e).__name__
        try: at = os.stat(self.stop_file).st_mtime
        except OSError: return f"could not ask the other program ({self.error})" if self.error else None
        return f"{ASKED} {clock(at)}; it is finishing its sessions"
    def redraw(self):
        try: self.draw()
        except Exception: pass                             # the view redraws itself every second anyway

def terminal_ok(): return sys.stdout.isatty() and os.environ.get("TERM") != "dumb"
def color_ok(): return terminal_ok() and "NO_COLOR" not in os.environ

def rich_ui():
    """The optional Rich renderer (floponce_ui.py next to this file, and `pip install rich`), or None."""
    try:
        sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
        import floponce_ui; return floponce_ui
    except Exception:
        return None
    finally:
        sys.path.pop(0)

def live_view(path, plain_only, mode, keys):
    """A context manager that keeps the view drawn under the prompt: Rich if available, else the stdlib Region."""
    ui = None if plain_only else rich_ui()
    def drawn(draw):
        try: s = snapshot(path); keys.seen = s["attempts"]; out = draw(view(s, mode, keys))
        except Exception: _drawn["ok"] = False; raise
        _drawn["ok"] = True; return out
    if ui: shown = ui.live(lambda w, h: drawn(lambda v: screen(v, w - 1, h - 1)), mode); keys.draw = shown.refresh; return shown
    def frame():
        w, h = shutil.get_terminal_size((100, 40))
        return drawn(lambda v: plain(v, w, h - 1, color_ok()))[:max(1, h - 1)]
    shown = Region(frame); keys.draw = shown.draw; return shown

def cmd_watch(a):
    if not os.path.isfile(a.db): sys.exit(f"no ledger at {a.db}: start a run first, or pass --db")
    try: snap = snapshot(a.db)
    except sqlite3.Error as e: sys.exit(f"cannot read {a.db}: {e}")
    if a.once or not terminal_ok():                        # pipes, cron, CI, TERM=dumb: one snapshot, no cursor movement
        print("\n".join(plain(view(snap, "once"), shutil.get_terminal_size((160, 40))[0]))); return
    try:
        with Keys() as keys, live_view(a.db, a.plain, "watch", keys):
            while (k := keys.get(1.0)) not in ("q", "Q", "\x03"): keys.press(k)       # \x03: Ctrl-C read as a key
    except KeyboardInterrupt:
        pass

def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", default="floponce.db"); sp = ap.add_subparsers(dest="cmd", required=True)
    r = sp.add_parser("run"); r.add_argument("jobs")
    r.add_argument("--keystore", required=True, help="your FLOP testnet wallet (Polkadot JSON keystore)")
    r.add_argument("--password-env", help="environment variable holding the keystore password")
    r.add_argument("--model", default="qwen/qwen3-14b"); r.add_argument("--max-flop", type=float, default=2.0, help="highest offer minimum you will pay")
    r.add_argument("--max-tokens", type=int, default=1200); r.add_argument("--duration", type=int, default=1200, help="channel lifetime, s")
    r.add_argument("--cap", type=int, default=20, help="opened sessions in this ledger, ever"); r.add_argument("--tries", type=int, default=3)
    r.add_argument("--per-miner", type=int, default=3, help="opened sessions per miner in this ledger")
    r.add_argument("--min-pool", type=int, default=3, help="wait until this many eligible offers exist")
    r.add_argument("--indexer", action="append"); r.add_argument("--exclude", action="append", help="file of miner addresses never to pay")
    r.add_argument("--max-gn", type=int, default=240000); r.add_argument("--ratio", type=float, default=4.0, help="prompt <= ratio x answer")
    r.add_argument("--min-chars", type=int, default=300); r.add_argument("--gap", type=float, default=5)
    r.add_argument("--wait", type=int, default=120); r.add_argument("--max-waits", type=int, default=30)
    r.add_argument("--max-misses", type=int, default=20, help="stop the run after this many refused opens (nothing opened)")
    r.add_argument("--registry", help="shared SQLite work registry: lines with a 'key' are paid once across ledgers and tools")
    r.add_argument("--wallet-lock", metavar="DIR", help="share the wallet with other tools: wait while this folder exists (up to "
                   "--wait x --max-waits s), then hold it during the run")
    r.add_argument("--wallet-stop-file", metavar="FILE", help="with --wallet-lock and --live: while the run waits for the wallet, the key k "
                   "creates this file to ask the other program to finish; that program must watch for it, and remove it when it starts again")
    r.add_argument("--rpc", default=DEFAULT_RPC, help="HTTPS RPC used to read the fee multiplier before each open")
    r.add_argument("--max-fee-multiplier", type=float, default=50, help="wait while the chain fee multiplier is above this (the CLI's own ceiling is 50x)")
    r.add_argument("--cli", help="CLI command instead of npx (tests)"); r.add_argument("--dry-run", action="store_true")
    r.add_argument("--live", action="store_true", help="in a terminal, show the run in the read-only live view; only what it doesn't show is printed")
    r.add_argument("--plain", action="store_true", help="with --live: the built-in view even if Rich is installed")
    sp.add_parser("status")
    w = sp.add_parser("watch", help="read-only live view of a ledger; no network, spends nothing")
    w.add_argument("--db", default=argparse.SUPPRESS, help="ledger to watch (default floponce.db)")
    w.add_argument("--plain", action="store_true", help="the built-in view even if Rich is installed")
    w.add_argument("--once", action="store_true", help="print one snapshot and exit (also the default without a terminal)")
    s = sp.add_parser("resolve"); s.add_argument("line"); g = s.add_mutually_exclusive_group(required=True)
    g.add_argument("--settled", action="store_true"); g.add_argument("--retry", action="store_true"); s.add_argument("--registry")
    for name in ("render", "export"):
        x = sp.add_parser(name); x.add_argument("--out", required=True); x.add_argument("--jobs")
        x.add_argument("--ratio", type=float, default=4.0); x.add_argument("--min-chars", type=int, default=300)
        x.add_argument("--title", default="floponce results")
    argv = sys.argv[1:]                                    # bare `floponce [--db X]`: the view, only in a terminal on an existing ledger
    if not argv or (len(argv) == 2 and argv[0] == "--db") or (len(argv) == 1 and argv[0].startswith("--db=")):
        path = argv[1] if len(argv) == 2 else argv[0][5:] if argv else "floponce.db"
        if sys.stdout.isatty() and os.path.isfile(path): return cmd_watch(argparse.Namespace(db=path, plain=False, once=False))
    a = ap.parse_args()                                    # otherwise: usage on stderr, exit 2, no file created
    {"run": cmd_run, "status": cmd_status, "resolve": cmd_resolve, "render": cmd_render, "export": cmd_export, "watch": cmd_watch}[a.cmd](a)

if __name__ == "__main__":
    try: main()
    except KeyboardInterrupt as e:                         # a normal way to stop: one line, no traceback
        print(f"floponce: {e or 'interrupted (Ctrl-C)'}", file=sys.stderr); sys.exit(130)
