#!/usr/bin/env python3
"""floponce: run a JSONL file of requests on the FLOP testnet, one paid direct session per line, each line paid once.

    floponce.py run jobs.jsonl --keystore wallet.json [--password-env FLOP_PW] [--live] [options]
    floponce.py watch [--db floponce.db]     # read-only live view of a run (another terminal, tmux, launchd)
    floponce.py                              # in a terminal, with an existing floponce.db: the same view
    floponce.py miners [--model M]          # free: how fast the miners on offer settled lately
    floponce.py status [--db floponce.db]
    floponce.py render --out results.md      # accepted replies as a markdown page
    floponce.py export --out results.jsonl   # every line with its outcome
    floponce.py check                        # free: asks the chain how the held lines ended
    floponce.py resolve <line-id> --settled | --retry   # after you checked an 'unknown' channel yourself

Every session goes through the official FLOP CLI (`npx @flop-labs/cli session run --via offer`), paid from YOUR wallet,
at the matching signed offer's minimum escrow. The ledger (SQLite) is written before each open, so a crash or a restart
can never pay a line twice: a line with a settled session is done, a line whose outcome is unknown is held until the chain shows it.
Python 3.10+, standard library only (Rich, if installed, draws a nicer live view); Node.js >= 22 for the CLI.
"""
import argparse, atexit, collections, errno, fcntl, hashlib, json, math, os, random, re, shutil, signal, sqlite3, statistics, subprocess, sys, threading, time
import urllib.error, urllib.parse, urllib.request

CLI_VERSION = os.environ.get("FLOPONCE_CLI_VERSION", "0.12.2")
DEFAULT_INDEXERS = ["https://hayesfloptribe.com", "https://flopmesh.com"]      # public signed-offer indexers
# G_n per token by model (FLOP gateway catalog); a session's metered compute is about (prompt + output tokens) x this.
GN_PER_TOKEN = {"qwen3-32b": 66, "qwen3-30b-a3b": 6, "qwen3-coder-30b-a3b": 6, "qwen3-14b": 30, "qwen2.5-14b": 30,
                "qwen3-8b": 17, "qwen2.5-7b": 16, "qwen2.5-coder-7b": 16, "qwen3-4b": 8, "qwen3-1.7b": 4}
UA = "floponce/0.1 (+https://github.com/cbnyforger/floponce)"
DEFAULT_RPC = "https://testnet.flop.network"
CLI_FEE = 50                                               # the official CLI refuses to open above this fee multiplier, and has no option for it
EXPLORER = "https://testnet.flopscan.io"                    # the public block explorer: links to a session's page
LOOK_AT = (15, 30, 60, 120, 300)                           # s into a session when the run asks it for the channel, until it knows
CHECK, GRACE, AGAIN = 30, 60, 15                           # s between two looks at that channel; from a miner's giving up to the second look; before asking again if it was paid
RECHECK = 300                                              # s between two looks, during a run, at how the held sessions ended
ASK, LAST_LOOK = 8, 10                                     # s for one question, all included, and the longest that a failed session waits for it
FAST, FRESH, SCORE_LIMIT, ENOUGH = 1200, 900, 20, 10       # s: a fast settlement, how long a score is used, the most that scoring takes; sessions for a score
# FAST is 20 minutes of wall clock, a cutoff for the score only (a channel lives longer, and a line is done whenever it settles). It was
# 300 until 18 Dec 2026: since the chain upgrade of 16 Dec few sessions settle within 5 minutes, and that share was the same for all miners.
FEE_KEY = "0x3f1467a096bcd71a5b6a0c8155e208103f2edf3bdf381debe331ab7446addfdc"   # TransactionPayment.NextFeeMultiplier
ACCOUNT_KEY = "0x26aa394eea5630e07c48ae0c9558cef7b99d880ec681799c0cf30e8886371da9"   # System.Account, then the account
OPEN_FEE = .012                                            # FLOP: what an open costs on the chain at a multiplier of 1x (December 2026)
BLOCK_S = 3                                                # s: the slowest block time the CLI's time limit allows for (1.6-2.4 s measured in December 2026)
def cli_limit(duration):
    """How long the CLI may run, in s. A channel lives `duration` blocks, not seconds (the SDK counts a block per expected second), and
    the CLI waits for the settle until that lifetime is over, then claims the refund itself. Stopped before that, a late settle loses
    its reply and an unsettled escrow stays locked until somebody claims it. So: the lifetime at BLOCK_S s a block, and 10 minutes."""
    return math.ceil((duration or 0) * BLOCK_S) + 600

def storage(rpc, key):
    """What the chain keeps under `key`; None if it has nothing there."""
    body = json.dumps({"id": 1, "jsonrpc": "2.0", "method": "state_getStorage", "params": [key]}).encode()
    req = urllib.request.Request(rpc, data=body, headers={"Content-Type": "application/json", "User-Agent": UA})
    r = json.load(urllib.request.urlopen(req, timeout=15))["result"]
    return None if r is None else bytes.fromhex(r[2:])
def fee_multiplier(rpc):
    """The chain's next fee multiplier (1.0 = no surcharge), or None if the RPC can't be read."""
    try: return int.from_bytes(storage(rpc, FEE_KEY), "little") / 1e18 or None
    except Exception: return None
def balance(rpc, address):
    """The FLOP that the wallet can spend, 0 if the chain doesn't know it, or None if that can't be read."""
    try:
        n = 0
        for ch in address: n = 58 * n + "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz".index(ch)
        raw = n.to_bytes(35, "big"); who = raw[1:33]       # network, account, checksum
        if hashlib.blake2b(b"SS58PRE" + raw[:33]).digest()[:2] != raw[33:]: return None
        x = storage(rpc, ACCOUNT_KEY + hashlib.blake2b(who, digest_size=16).hexdigest() + who.hex())
        if x is None: return 0
        return max(0, int.from_bytes(x[16:32], "little") - int.from_bytes(x[48:64], "little")) / 1e18 if len(x) >= 64 else None
    except Exception: return None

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
# and why a settled reply was not accepted for the page (NULL = accepted). Later ones: 1 if the channel is surely this attempt's
# (NULL: not known), its work key in the registry, and when the chain showed how a held session ended.
NEW_COLS = (("end_ts", "INTEGER"), ("completion_tokens", "INTEGER"), ("finish_reason", "TEXT"), ("cooperative", "INTEGER"),
            ("verified_turns", "INTEGER"), ("planned_gn", "INTEGER"), ("reply_note", "TEXT"),
            ("sure", "INTEGER"), ("key", "TEXT"), ("chain_ts", "INTEGER"))
# One overwritten row (id 1) that `watch` reads: what the run is doing now. Advisory only, never the money record, and it
# never holds the keystore path, the password variable, the jobs path or argv.
STATUS_COLS = ("pid INTEGER, started_ts INTEGER, updated_ts INTEGER, phase TEXT, line TEXT, miner TEXT, escrow REAL, pool INTEGER, "
               "fee REAL, note TEXT, stop_reason TEXT, model TEXT, cap INTEGER, tries INTEGER, per_miner INTEGER, duration INTEGER, "
               "max_fee REAL, dry_run INTEGER, lines TEXT")
STATUS_NEW = (("pick", "TEXT"), ("typical", "INTEGER"), ("chain", "TEXT"))        # how the miners are picked; of the one in session: the usual settlement time, s, and the state of its channel

def db(path):
    """The ledger, created or brought up to date. A file that can't be one is left as it is, and ends the command with a sentence."""
    try:
        c = sqlite3.connect(path, isolation_level=None); tables = {n for n, in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if tables and "attempts" not in tables: sys.exit(f"{path} is another program's SQLite file, not a floponce ledger")
        return tables_of(c)
    except sqlite3.Error as e: sys.exit(f"can't use {path} as the ledger: {e}")
def ledger(a):
    """The ledger for a command that has nothing to do without one: a typo in --db never makes an empty one."""
    if not os.path.isfile(a.db): sys.exit(f"no ledger at {a.db}: start a run first, or pass --db")
    return db(a.db)
def tables_of(c):
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("""CREATE TABLE IF NOT EXISTS attempts(id INTEGER PRIMARY KEY, line TEXT, ts INTEGER, miner TEXT, model TEXT,
                 escrow REAL, indexer TEXT, state TEXT, channel TEXT, settle_tx TEXT, reply TEXT, detail TEXT, prompt_chars INTEGER)""")
    c.execute(f"CREATE TABLE IF NOT EXISTS run_status(id INTEGER PRIMARY KEY, {STATUS_COLS})")
    for table, cols in (("attempts", NEW_COLS), ("run_status", STATUS_NEW)):      # CREATE TABLE IF NOT EXISTS never adds columns to an older ledger
        have = {r[1] for r in c.execute(f"PRAGMA table_info({table})")}
        for col, typ in cols:
            if col in have: continue
            try: c.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typ}")
            except sqlite3.OperationalError as e:
                if "duplicate column" not in str(e): raise      # another process added it first
    c.execute("CREATE INDEX IF NOT EXISTS attempts_line ON attempts(line)")
    return c
# attempt states: opening (written before the CLI starts) -> settled | noffer (nothing opened) | failed (no channel)
#                 | unknown (a channel may exist; never retried until `resolve`, or until the chain shows how it ended: settled | refunded)
NO_TRY = ("noffer", "refunded")                            # these don't use up one of --tries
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
    try:
        r = sqlite3.connect(path, isolation_level=None, timeout=30); r.execute("PRAGMA journal_mode=WAL")
        r.execute("CREATE TABLE IF NOT EXISTS work(key TEXT PRIMARY KEY, tool TEXT, line TEXT, ts INTEGER, state TEXT)")
        return r
    except sqlite3.Error as e: sys.exit(f"can't use {path} as the registry: {e}")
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
            d = json.load(urllib.request.urlopen(req, timeout=20)); d = (d.get("offers") or d.get("data") or []) if isinstance(d, dict) else d
            if not isinstance(d, list): raise ValueError("the answer has no list of offers")
        except Exception as e:
            log(f"offers from {ix} unavailable: {e}"); continue
        for x in d:
            try:
                o = x.get("offer") or {}; m = o.get("miner"); slug = x.get("model_slug") or x.get("model"); to = x.get("endpoint")
                if not all(isinstance(v, str) and v for v in (m, slug, to)) or x.get("routable") is False or x.get("capacity_fits") is False: continue
                if slug.lower().split("/")[-1] != model.lower().split("/")[-1]: continue
                if int(o.get("maxDuration") or 0) < duration: continue
                esc = math.ceil(round(int(o.get("minEscrow") or 0) / 1e18 * 10, 6)) / 10      # round up to 0.1 FLOP
            except (AttributeError, TypeError, ValueError, OverflowError): continue           # not an offer
            if esc > max_flop: continue
            out.append(dict(miner=m, model=slug, endpoint=to, indexer=ix, escrow=max(esc, 0.1)))
    seen, uniq = set(), []
    for o in out:                                          # one offer per miner (first indexer listed wins)
        if o["miner"] not in seen: seen.add(o["miner"]); uniq.append(o)
    return uniq

# ---------- one session ----------
class NotStarted(Exception):
    """The CLI never ran, so nothing can have been opened."""
def run_cli(cmd, limit, gone=None):
    """Run the CLI in a process group of its own and leave nothing of it behind. npx starts the real CLI as its own child, so
    stopping npx alone would leave a program that can still sign with the wallet. Once the event `gone` is set, the CLI is stopped
    before its time limit; what it printed until then is returned, since it may have settled at the last moment."""
    end = time.monotonic() + limit
    try: p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL, start_new_session=True)
    except (OSError, ValueError) as e: raise NotStarted(NO_NODE if cmd[0] == "npx" and isinstance(e, FileNotFoundError) else f"can't start {cmd[0]}: {e}") from e
    with p:
        try:
            while True:
                left = max(0, end - time.monotonic())
                try: out, err = p.communicate(timeout=min(1, left) if gone else left); break
                except subprocess.TimeoutExpired:
                    if time.monotonic() >= end: raise
                if gone and gone.is_set():
                    stop_group(p)
                    try: out, err = p.communicate(timeout=5)
                    except subprocess.TimeoutExpired: out = err = ""
                    break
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

# The CLI names the channel only when it exits. Until then the run asks the public explorer, for the link in the live view, for a line
# that ends up held, and for a CLI that fails without naming a channel: if there is one, the line is held, not tried again.
def channel_url(ch):
    """The session's page on the explorer; None for anything that isn't a channel id."""
    return f"{EXPLORER}/channels/{ch}" if isinstance(ch, str) and re.fullmatch(r"0x[0-9a-f]{64}", ch) else None
def own_address(keystore):
    """The wallet's public address, which a keystore file has in plain text, or None."""
    try:
        with open(keystore) as f: me = json.load(f)["address"]
        return me if isinstance(me, str) and me else None
    except Exception: return None
def within(limit, f):
    """f()'s result if it has one in `limit` s, else TimeoutError, whatever it waits for: a socket's timeout ends neither a slow DNS
    lookup nor an answer that trickles in. What f() still finds out later goes nowhere."""
    if limit <= 0: raise TimeoutError
    box = []
    def work():
        try: box.append((f(), None))
        except Exception as e: box.append((None, e))
    t = threading.Thread(target=work, daemon=True); t.start(); t.join(limit)
    if not box: raise TimeoutError
    if box[0][1]: raise box[0][1]
    return box[0][0]
def explorer(path, until):
    """The list under "data" in the explorer's answer about channels."""
    req = urllib.request.Request(f"{EXPLORER}/api/compute-channels{path}", headers={"User-Agent": UA.split()[0]})
    with urllib.request.urlopen(req, timeout=max(.1, until - time.monotonic())) as r:
        body = b""
        while piece := r.read1(65536):
            body += piece
            if time.monotonic() > until or len(body) > 4_000_000: raise TimeoutError
    return json.loads(body)["data"]
def channels(miner, until, offset=0):
    """A hundred channels of a miner, newest first. The request names only the miner."""
    rows = explorer(f"?limit=100&miner={urllib.parse.quote(miner, safe='')}" + (f"&offset={offset}" if offset else ""), until)
    return [x for x in rows if x.get("miner") == miner and isinstance(x.get("openedAt"), (int, float))]
PAGE = 50                                                  # the events of one channel to ask for; the longest seen had 16
def fate(channel):
    """What became of a channel, by its events on the chain -> ("open" | "gave up" | "paid" | "refunded", the transaction of the last two). An
    error if the explorer doesn't know. Refunded means the whole escrow. Only what is final counts as paid, refunded or given up, and evidence of work, final or not, means that the miner is at it. A full page can
    hide that evidence, so it never counts as given up."""
    until = time.monotonic() + ASK; rows = within(ASK, lambda: explorer(f"/{channel}/events?limit={PAGE}", until)); full = len(rows) >= PAGE
    rows = [(x["event"].split(".")[-1], x.get("observationHead") == "finalized", x) for x in rows if x["data"].get("channelId") == channel]
    final = {e: x for e, done, x in rows if done}; seen = {e for e, *_ in rows}
    if "ChannelOpened" not in seen: raise LookupError(channel)
    tx = lambda e: str(final[e].get("extrinsicHash") or ""); flop = lambda x, k: re.sub(r"\D", "", str(x["data"].get(k) or ""))
    if "Settled" in final: return "paid", tx("Settled")
    if "TimedOutRefunded" in final and "ChannelOpened" in final and 0 < int(flop(final["ChannelOpened"], "escrow") or 0) == int(flop(final["TimedOutRefunded"], "refunded") or 0):
        return "refunded", tx("TimedOutRefunded")
    return "gave up" if "CapacityReservationDropped" in final and not full and not seen & {"SessionEvidenceRegistered", "Settled"} else "open", None
def paid_by(channel):
    """The transaction that paid a session whose CLI ended without saying so ("" if it has no hash), or None: not paid, or no answer."""
    for wait in (0, AGAIN):                                # the CLI can be done before the explorer has the last block
        time.sleep(wait)
        try:
            state, tx = fate(channel)
            if state != "open": return tx if state == "paid" else None
        except Exception: pass
    return None
class Lookup:
    """Learns the channel of one attempt while its session runs, in a thread, and saves the id with the attempt. Then it looks every
    CHECK s what became of that channel, and sets `gone` if the miner gave the session up. Without an address (`me`) it does nothing.
    No answer, or a wrong one, is the same as no lookup."""
    def __init__(self, path, aid, miner, me):
        self.path, self.aid, self.miner, self.me, self.since = path, aid, miner, me, now()
        self.over, self.until, self.t, self.gone, self.channel, self.none = threading.Event(), None, None, threading.Event(), None, False
        if not me: return
        try: t = threading.Thread(target=self.run, daemon=True); t.start(); self.t = t
        except Exception: pass                             # the session goes on without it
    def run(self):
        t0 = time.monotonic()
        for at in (*LOOK_AT, None):
            over = self.over.wait(None if at is None else max(0, t0 + at - time.monotonic()))
            if over and not self.until: return
            found = self.ask(self.until if over else time.monotonic() + ASK)
            if over: return
            if found and self.channel: self.tell("open"); self.watch()
            if found: return
    def watch(self):
        """Two answers that the miner gave up, GRACE s apart and with no other answer between them, set `gone`. A failed question
        changes nothing, and the next one waits longer."""
        pause, first = CHECK, False
        while not self.over.wait(pause):
            try: state, _ = fate(self.channel)
            except Exception: pause = min(2 * pause, 120); continue
            self.tell("paid" if state == "paid" else "open")
            if state == "gave up" and first: self.gone.set(); return
            first = state == "gave up"; pause = GRACE if first else CHECK
    def tell(self, state):
        """Save the state of the channel for the view, as long as this session runs."""
        try:
            c = sqlite3.connect(self.path, isolation_level=None, timeout=1)
            try: c.execute("UPDATE run_status SET chain=? WHERE id=1 AND EXISTS(SELECT 1 FROM attempts WHERE id=? AND state='opening')", (state, self.aid))
            finally: c.close()
        except Exception: pass
    def ask(self, until):
        """Find the first channel that this wallet opened with this miner since the attempt began, and save it with the attempt. -> whether
        that is done. The wallet's address is compared here. After `until` nothing is written."""
        try:
            rows = within(until - time.monotonic(), lambda: channels(self.miner, until)); c = sqlite3.connect(self.path, isolation_level=None, timeout=1)
            try:
                others = {ch for ch, in c.execute("SELECT channel FROM attempts WHERE id != ?", (self.aid,))}      # whatever this computer's clock says
                mine = [(x["openedAt"], x["channelId"]) for x in rows if x.get("agent") == self.me and channel_url(x.get("channelId"))
                        and x["channelId"] not in others and x["openedAt"] >= self.since * 1000]
                self.none = bool(rows) and not mine        # (an empty list says nothing about a miner that has offers out)
                if not mine or time.monotonic() > until: return False
                if not c.execute("UPDATE attempts SET channel=?, sure=? WHERE id=? AND state='opening' AND channel IS NULL", (min(mine)[1], 1 if len(mine) == 1 else None, self.aid)).rowcount: return False      # a later one is another open
                self.channel = mine[0][1] if len(mine) == 1 else None      # two opens at once: which one is ours is not sure enough to stop the CLI
                return True
            finally: c.close()
        except Exception: return False
    def end(self, failed, mute=False):
        """The CLI is done. If it failed without naming a channel, ask once more. One deadline holds for that question and for one that is
        still under way, so the thread has written its answer, or never will, before the line is stored and can be tried again. mute: it
        didn't even say that it failed. -> whether there is surely no channel then: only if the explorer, once it has sessions that were
        opened after the CLI's end, still shows none of this attempt."""
        if failed: self.until = time.monotonic() + ASK
        self.over.set(); t = time.time()
        if failed and self.t: self.t.join(LAST_LOOK)
        if not mute or not self.t or self.t.is_alive(): return False
        time.sleep(AGAIN); self.none, until = False, time.monotonic() + ASK
        try: newest = within(ASK, lambda: explorer("?limit=1", until))[0]["openedAt"] / 1000
        except Exception: return False
        if newest > t: self.ask(time.monotonic() + ASK)
        return self.none

GAVE_UP = "the miner gave up this session before it did any work; its escrow stays locked until its refund is claimed"
NO_REPLY = "paid on the chain, but no reply received"
REFUNDED = "refunded on the chain: nothing was paid, the line may run again"
def held(c, line=None):
    """The attempts whose outcome is unknown, of one line or of the whole ledger."""
    return [dict(zip(("id", "line", "state", "channel", "sure", "key", "escrow"), r)) for r in c.execute(
        "SELECT id, line, state, channel, sure, key, escrow FROM attempts WHERE state IN ('unknown','opening') AND (? IS NULL OR line=?) ORDER BY id", (line, line))]
def ended(c, reg, x):
    """Ask the chain how the session of a held attempt ended, and move its line on if that is final: paid is done, refunded may run
    again. -> what fate() says, None if the channel isn't surely this attempt's (then only `resolve` can say), or "key" if its work key
    isn't in this registry: moving the line alone could leave the key free to be paid twice. An error: no answer, nothing changed."""
    if not x["sure"] or not channel_url(x["channel"]): return None
    key = x["key"]
    if key and (reg is None or not reg.execute("SELECT 1 FROM work WHERE key=? AND tool='floponce'", (key,)).fetchone()): return "key"
    state, tx = fate(x["channel"])
    if state == "gave up": c.execute("UPDATE attempts SET detail=? WHERE id=? AND state='unknown'", (GAVE_UP, x["id"]))
    if state not in ("paid", "refunded"): return state
    c.execute("BEGIN IMMEDIATE")                           # the ledger and the registry change together, or neither does
    try:
        new, detail = ("settled", NO_REPLY) if state == "paid" else ("refunded", REFUNDED)      # paid stands, even if `resolve --retry` came first
        n = c.execute("UPDATE attempts SET state=?, settle_tx=?, detail=?, chain_ts=? WHERE id=? AND (state=? OR ?='settled' AND state!='settled')",
                      (new, tx or None, detail, now(), x["id"], x["state"], new)).rowcount
        if n and key and new == "settled": reg.execute("INSERT INTO work(key, tool, line, ts, state) VALUES(?,'floponce',?,?,'settled') ON CONFLICT(key) DO UPDATE SET state='settled', ts=excluded.ts", (key, x["line"], now()))
        elif n and key: reg.execute("DELETE FROM work WHERE key=? AND tool='floponce' AND state IN ('opening','unknown')", (key,))
        c.execute("COMMIT")
    except BaseException:
        c.execute("ROLLBACK"); raise
    return state if n else "open"
class Recheck:
    """Asks every RECHECK s, while a run goes on, how the held sessions of its ledger ended. It leaves alone the attempt that the run is
    still busy with (st["own"]). A question without an answer changes nothing, and after three of them it waits for the next time."""
    def __init__(self, a, st):
        self.a, self.st, self.over = a, st, threading.Event()
        try: threading.Thread(target=self.run, daemon=True).start()
        except Exception: pass                             # the run goes on without it
    def run(self):
        while not self.over.wait(RECHECK):
            c = reg = None; misses = 0
            try:
                c = sqlite3.connect(self.a.db, isolation_level=None, timeout=5); reg = registry(self.a.registry) if self.a.registry else None
                if reg: reg.execute("PRAGMA busy_timeout=2000")      # ended() holds the ledger meanwhile, and the run needs that
                for x in held(c):
                    if self.over.is_set() or misses == 3: break
                    if x["state"] == "opening" or x["id"] == self.st["own"]: continue
                    try: ended(c, reg, x)
                    except LookupError: pass               # an answer, but not about this channel
                    except Exception: misses += 1
            except (Exception, SystemExit): pass           # a ledger or registry that is busy now: the next time, then
            finally: [f.close() for f in (c, reg) if f]
NO_NODE = "npx isn't installed. The FLOP CLI needs Node.js 22 or newer: https://nodejs.org"
# What the official CLI says when another miner or line can't help, so the run stops. It can't open the wallet: nothing was signed. The wallet
# can't pay: an open that fails on the chain for lack of FLOP costs its fee all the same, each time.
NO_KEY = re.compile(r"invalid Polkadot keystore|keystore password (environment variable )?is |--password-env is required|(ENOENT|EACCES|EISDIR): .*\bopen ")
ON_CHAIN = r"OfferNonceUsed|MinerCapacityFullyReserved|OfferExpired"      # the chain refuses the open after taking its fee
FEE_MISSES = 3                                             # opens the chain refused in a run, each at the cost of its fee, before the run stops
NO_FLOP = re.compile(r"FundsUnavailable|Inability to pay|InsufficientBalance|insufficient (asset|fee|free|balance|funds)|balance too low", re.I)
def run_session(a, o, prompt, max_tokens, gone=None):
    """-> the state of the attempt and what is known about it. stop: no other line can do better now. skip: this line can't run. mute: the
    CLI ended without a result or an error of its own, so "failed" is only a guess."""
    cmd = (a.cli.split() if a.cli else ["npx", "-y", f"@flop-labs/cli@{CLI_VERSION}"]) + \
          ["--network", "testnet", "--keystore", a.keystore] + (["--password-env", a.password_env] if a.password_env else []) + \
          ["session", "run", "--miner", o["miner"], "--model", o["model"], "--prompt", prompt, "--max-flop", f"{o['escrow']:g}",
           "--max-tokens", str(max_tokens), "--max-duration", str(a.duration), "--via", "offer", "--indexer", o["indexer"],
           "--endpoint", o["endpoint"], "--json"]
    try:
        rc, stdout, stderr = run_cli(cmd, cli_limit(a.duration), gone); out = stdout + "\n" + stderr
    except NotStarted as e:
        own = isinstance(e.__cause__, ValueError) or getattr(e.__cause__, "errno", 0) == errno.E2BIG        # this prompt doesn't fit on a command line
        return dict(state="noffer", detail=str(e)[:300], **({"skip": True} if own else {"stop": str(e)[:300]}))
    except subprocess.TimeoutExpired:
        return dict(state="unknown", detail=f"CLI still running after {cli_limit(a.duration)} s (stopped): check the wallet's channels")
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
    if gone and gone.is_set(): return dict(state="unknown", channel=ch, detail=GAVE_UP)
    detail = (j.get("message") or j.get("error") or j.get("code") or out.strip()[-300:])
    detail = detail if isinstance(detail, str) else json.dumps(detail)
    if not ch and j and NO_KEY.match(detail): return dict(state="noffer", detail=detail[:300], stop=f"the CLI can't open the wallet: {detail[:200]}")
    npm = not ch and not j and rc and re.search(r"(?m)^npm (?:error|ERR!) code (?!ELIFECYCLE)E\w+", stderr)
    if npm: return dict(state="noffer", detail=stderr.strip()[:300], stop=f"npx can't get the FLOP CLI: {npm.group()}")
    broke = dict(stop=f"the wallet can't pay for a session: {detail[:200]}") if j and NO_FLOP.search(detail) else {}
    if not ch and j and detail.startswith("RPC unreachable: "): return dict(state="noffer", detail=detail[:300])      # the CLI connects before it opens anything
    if not ch and not broke and re.search(r"no live signed offer|No matching unused signed|fee multiplier", out):
        return dict(state="noffer", detail=detail[:300])
    if not ch and not broke and re.search(ON_CHAIN, out):         # refused by the chain: nothing opened, but the open's fee is paid
        return dict(state="noffer", detail=detail[:300], fee=True)
    if ch: return dict(state="unknown", channel=ch, detail=detail[:300], **broke)   # a channel exists: settle or refund is not ours to guess
    return dict(state="failed", detail=detail[:300] or f"the CLI ended without a word (exit code {rc})", mute=not j, **broke)

# ---------- how fast the miners settle (--pick fast, `miners`) ----------
# From the explorer's public list of channels: of the sessions that a miner got lately, how many were paid within FAST s. It is history, not
# a promise, and it only changes which eligible offer is picked: without it, or if anything here fails, the pick is random.
def settle_stats(rows, miner, t):
    """A miner's channels, as of `t` -> the sessions that count (n), how many settled fast, the median time of the paid ones, and the window.
    That is the last hour, or up to a day if the hour has fewer than ENOUGH. Left out: sessions younger than FAST s, escrows under 1 FLOP,
    the miner's own, and all but the newest five of each buyer."""
    per, all_ = collections.Counter(), []
    for x in sorted({x.get("channelId"): x for x in rows}.values(), key=lambda x: -x["openedAt"]):
        age, buyer = t - x["openedAt"] / 1000, x.get("agent")
        if not FAST <= age <= 86400 or buyer == miner or not str(x.get("escrow")).isdigit() or int(x["escrow"]) < 10 ** 18: continue
        per[buyer] += 1
        if per[buyer] <= 5: all_.append((age, (x["updatedAt"] - x["openedAt"]) / 1000 if x.get("paymentStatus") == "PAID" else None))
    hour = [x for x in all_ if x[0] <= 3600]; use = hour if len(hour) >= ENOUGH else all_; paid = [s for _, s in use if s is not None]
    return dict(n=len(use), fast=sum(s <= FAST for s in paid), median=statistics.median(paid) if paid else None, window=3600 if use is hour else max([0] + [a for a, _ in use]),
                oldest=int(t - use[-1][0]) if use else None, newest=int(t - use[0][0]) if use else None)
class Speed:
    """The scores of the miners on offer, kept in miners.db (totals only) and asked for again after FRESH s."""
    COLS = ("checked_ts", "window", "n", "fast", "median", "oldest", "newest")
    def __init__(self, path):
        self.path, self.known, self.calls, self.error, self.again = path, {}, 0, None, 0
        try:
            c = self.file()
            try: self.known = {m: dict(zip(self.COLS, r)) for m, *r in c.execute(f"SELECT miner, {', '.join(self.COLS)} FROM miners")}
            finally: c.close()
        except Exception: pass                             # no file, then: the scores are for this run only
    def file(self):
        c = sqlite3.connect(self.path, isolation_level=None, timeout=.5)       # only a cache: never wait for it
        try: c.execute("CREATE TABLE IF NOT EXISTS miners(miner TEXT PRIMARY KEY, checked_ts INTEGER, window INTEGER, n INTEGER, fast INTEGER, median REAL, oldest INTEGER, newest INTEGER)"); return c
        except Exception: c.close(); raise
    def save(self, got):
        try:
            c = self.file()
            try: c.executemany(f"INSERT OR REPLACE INTO miners(miner, {', '.join(self.COLS)}) VALUES(?{',?' * len(self.COLS)})", [(m, *(x[k] for k in self.COLS)) for m, x in got.items()])
            finally: c.close()
        except Exception: pass
    def score(self, m):
        """The fresh totals of a miner with enough sessions, or None: unknown."""
        x = self.known.get(m); return x if x and x["n"] >= ENOUGH and 0 <= time.time() - x["checked_ts"] <= FRESH else None
    def typical(self, m): x = self.score(m); return round(x["median"]) if x and x["median"] is not None else None
    def ask(self, m, end):
        def page(offset): self.calls += 1; return channels(m, min(end, time.monotonic() + 10), offset)
        rows = page(0); x = settle_stats(rows, m, time.time())
        if x["window"] != 3600 and len(rows) >= 100 and rows[-1]["openedAt"] / 1000 > time.time() - 86400: x = settle_stats(rows + page(100), m, time.time())
        return dict(x, checked_ts=int(time.time()))
    def refresh(self, miners):
        """Ask about the miners without a fresh answer, four at a time, for SCORE_LIMIT s at most. -> why there is no answer at all, or None."""
        age = lambda m: time.time() - self.known.get(m, {}).get("checked_ts", 0); old = sorted((m for m in set(miners) if not 0 <= age(m) <= FRESH), key=lambda m: (-age(m), m))
        if not old or time.monotonic() < self.again: return None if len(old) < len(set(miners)) else self.error
        todo, got, bad, stop, end = collections.deque(old), {}, [], threading.Event(), time.monotonic() + SCORE_LIMIT
        def work():
            while todo and not stop.is_set() and time.monotonic() < end:
                try: m = todo.popleft(); got[m] = self.ask(m, end)
                except Exception as e:
                    bad.append(f"HTTP {e.code}" if isinstance(e, urllib.error.HTTPError) else "no answer" if isinstance(e, OSError) else "an unreadable answer")
                    if bad[-1] == "HTTP 429" or len(bad) >= 4 and not got: stop.set()           # don't insist
        ts = [threading.Thread(target=work, daemon=True) for _ in range(4)]
        for x in ts: x.start()
        for x in ts: x.join(max(0, end - time.monotonic()))
        stop.set(); got = dict(got); self.known.update(got); self.save(got)
        self.error = None if any(0 <= age(m) <= FRESH for m in miners) else bad[0] if bad else "no answer"; self.again = time.monotonic() + 300 if self.error else 0
        return self.error
    def weights(self, c, pool):
        """One weight per offer, never 0, so every miner can be picked: the share of fast sessions, squared. A small sample counts as ten more
        sessions at the average of the pool; unknown is that average. The last five sessions of this ledger (`c`) with a miner count too."""
        own = {}
        for m, st, took in c.execute("SELECT miner, state, end_ts - ts FROM attempts WHERE state IN ('settled','failed','unknown') AND end_ts IS NOT NULL ORDER BY id DESC"):
            if len(own.setdefault(m, [])) < 5: own[m].append(st == "settled" and took <= FAST)
        known = {o["miner"]: self.score(o["miner"]) for o in pool}; shares = [x["fast"] / x["n"] for x in known.values() if x]; avg = sum(shares) / len(shares) if shares else .5; out = []
        for m, x in ((o["miner"], known[o["miner"]] or dict(n=0, fast=0)) for o in pool):
            mine = own.get(m, []); out.append(((x["fast"] + sum(mine) + 10 * avg) / (x["n"] + len(mine) + 10)) ** 2 + .02)
        return out

def miners_file(a): return os.path.join(os.path.dirname(os.path.abspath(a.db)), "miners.db")
def rate(c, a, st, pool):
    """For --pick fast: the weights of the offers in `pool`, or None: pick at random, and say why. Nothing here stops or delays a run for longer than SCORE_LIMIT."""
    try:
        st["speed"] = st.get("speed") or Speed(miners_file(a)); why = st["speed"].refresh([o["miner"] for o in pool]); ws = None if why else st["speed"].weights(c, pool)
    except Exception as e: why, ws = type(e).__name__, None
    said = f"The explorer gave no settlement times ({why}). Picking at random." if why else "fast"
    if why and st.get("said") != said: log(said, in_view=True)
    st["said"] = said; note(c, pick=said); return ws
def pick(pool, ws):
    try: return random.choices(pool, ws)[0] if ws else random.choice(pool)
    except Exception: return random.choice(pool)
def typical(st, m):
    try: return st["speed"].typical(m) if st.get("speed") else None
    except Exception: return None

# ---------- commands ----------
def text_lines(path):
    """The lines of a text file that the user named, or the end of the command with a sentence. A file from Windows can begin with a mark (BOM)."""
    try:
        with open(path, encoding="utf-8-sig") as f: return list(f)
    except UnicodeDecodeError: sys.exit(f"{path} isn't UTF-8 text: save it as UTF-8")
    except OSError as e: sys.exit(f"can't read {path} ({e.strerror})")
def load_jobs(path):
    jobs, ids = [], set()
    for n, l in enumerate(text_lines(path), 1):
        l = l.strip()
        if not l or l.startswith("#"): continue
        try: j = json.loads(l)
        except ValueError as e: sys.exit(f"{path}:{n}: not a line of JSON ({e})")
        if not isinstance(j, dict) or j.get("id") in (None, "") or not j.get("prompt"): sys.exit(f"{path}:{n}: every line needs an 'id' and a 'prompt'")
        if type(j["id"]) not in (str, int) or not isinstance(j["prompt"], str) or not isinstance(j.get("key") or "", str): sys.exit(f"{path}:{n}: 'id', 'prompt' and 'key' must be text")
        try: ok = int(j.get("max_tokens") or 1) > 0
        except (TypeError, ValueError, OverflowError): ok = False
        if not ok: sys.exit(f"{path}:{n}: 'max_tokens' must be a whole number above 0")
        m = j.get("max_flop")
        if m is not None and (type(m) not in (int, float) or not 0 < m <= 10 ** 9): sys.exit(f"{path}:{n}: 'max_flop' must be a number above 0")
        if re.search("[\0\ud800-\udfff]", j["prompt"]): sys.exit(f"{path}:{n}: the prompt has a character that can't be sent (NUL or half an emoji)")
        j["id"] = str(j["id"])                             # as the ledger keeps it: 1 and "1" are one line
        if j["id"] in ids: sys.exit(f"{path}:{n}: duplicate id {j['id']}")
        ids.add(j["id"]); jobs.append(j)
    return jobs

def most(max_flop, j):
    """The most FLOP that this line's session may cost: --max-flop, or less if the line says so. A job file never raises what the user allowed."""
    return max_flop if j.get("max_flop") is None else min(max_flop, j["max_flop"])

def planned_gn(a, j): return gn_per_token(a.model) * (est_tokens(j["prompt"]) + int(j.get("max_tokens") or a.max_tokens))

def guard(a, j):
    """-> why this line must not run (compute above --max-gn, 240,000 G_n by default, under the 250,000 a session proposed in
    flop-labs/network#3326; or a prompt longer than ratio x answer), or None."""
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

def excluded(a):
    """The addresses never to pay: the first word of each line."""
    words = [re.split(r"[\s,;]+", l.strip())[0] for f in a.exclude or [] for l in text_lines(f)]
    return {w for w in words if w and not w.startswith("#")}

def wallet_problem(a):
    """What the official CLI would refuse at every open, as far as it shows before the first one: a sentence, or None."""
    if not a.password_env: return "--password-env is missing: the FLOP CLI takes the wallet's password from an environment variable (--password-env FLOP_PW)"
    if not os.environ.get(a.password_env): return f"{a.password_env} is empty. Put the wallet's password in it: read -rs {a.password_env} && export {a.password_env}"
    try:
        with open(a.keystore, encoding="utf-8") as f: json.load(f)
    except (OSError, ValueError) as e: return f"can't read the wallet {a.keystore} ({getattr(e, 'strerror', None) or 'not a JSON keystore'})"
    return None if shutil.which("npx") else NO_NODE

def cmd_run(a):
    if a.pick == "fast" and a.no_explorer: sys.exit("--pick fast needs the explorer: leave out --no-explorer")
    jobs = load_jobs(a.jobs); exclude = excluded(a)
    if a.registry and os.path.realpath(a.registry) == os.path.realpath(a.db): sys.exit("--registry and --db must be two files")
    if not a.dry_run and not a.cli and (why := wallet_problem(a)): sys.exit(why)
    if a.wallet_lock and not os.access(os.path.dirname(os.path.abspath(a.wallet_lock)), os.W_OK):
        sys.exit("--wallet-lock: the folder that would hold the lock doesn't exist or can't be written")
    if a.wallet_stop_file and not a.wallet_lock: sys.exit("--wallet-stop-file needs --wallet-lock")
    if a.wallet_stop_file and (os.path.isdir(a.wallet_stop_file) or not os.access(os.path.dirname(os.path.abspath(a.wallet_stop_file)), os.W_OK)):
        sys.exit("--wallet-stop-file: it is a folder, or the folder that would hold it doesn't exist or can't be written")
    lockf = open(a.db + ".lock", "w")                      # one run per ledger: a second process could pass the same checks
    try: fcntl.flock(lockf, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError: sys.exit(f"another floponce run holds {a.db}.lock; wait for it or use another --db")
    c = db(a.db)                                           # after the lock: a refused run doesn't even migrate the schema
    opened = lambda: c.execute("SELECT count(*) FROM attempts WHERE state NOT IN ('noffer')").fetchone()[0]
    per_miner = lambda m: c.execute("SELECT count(*) FROM attempts WHERE miner=? AND state NOT IN ('noffer')", (m,)).fetchone()[0]
    verdicts = [(j["id"], guard(a, j)) for j in jobs]; bad = [b for b in verdicts if b[1]]
    for lid, why in bad: log(f"skip {lid}: {why}")
    if not jobs: log(f"{a.jobs}: no lines to run")
    todo = [j for j in jobs if j["id"] not in {b[0] for b in bad}]
    if over := sum((j.get("max_flop") or 0) > a.max_flop for j in todo): log(f"{over} line{'s' * (over != 1)} with a max_flop above --max-flop: the limit stays {a.max_flop:g} FLOP")
    misses = nmiss = fees = 0; charged = set()      # miners whose open the chain refused after taking its fee: not asked again in this run
    reg = registry(a.registry) if a.registry else None
    me = None if a.no_explorer or a.dry_run else own_address(a.keystore)
    status_begin(c, a, verdicts)
    st = {"stop": "end of the job file", "line": None, "own": None}      # the stop reason, the line whose session is running, and its attempt until all about it is stored
    asks = 0 if a.no_explorer or a.dry_run else 3; again = None      # questions about held lines that may fail before the run stops asking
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
        if asks: again = Recheck(a, st)
        for j in todo:
            first = True
            while True:
                state, rows = line_state(c, j["id"])
                if state == "hold" and first and asks:     # held by an earlier run: the chain may know by now
                    note(c, phase="between", line=j["id"], miner=None, escrow=None, note="held: asking the chain how its session ended")
                    for x in held(c, j["id"]):
                        try:
                            if ended(c, reg, x) == "refunded": log(f"{j['id']}: {REFUNDED}", in_view=True)
                        except LookupError: pass
                        except Exception: asks -= 1
                    state, rows = line_state(c, j["id"])
                first = False
                if state != "open":
                    msg = 'done' if state == 'done' else 'held (outcome unknown; see status)'
                    log(f"{j['id']}: {msg}", in_view=True); note(c, phase="between", line=j["id"], miner=None, escrow=None, note=msg); break
                tries = sum(1 for r in rows if r[0] not in NO_TRY)
                if tries >= a.tries:
                    log(f"{j['id']}: {tries} tries used, giving up", in_view=True)
                    note(c, phase="between", line=j["id"], miner=None, escrow=None, note=f"{tries} tries used, giving up"); break
                if opened() >= a.cap: stop(f"cap of {a.cap} opened sessions reached"); return
                if lock and not wait_for_wallet(c, lock, j["id"], a.wait * a.max_waits, keys):
                    stop("the wallet was still in use: stopping (if no other program uses it, remove the --wallet-lock folder)"); return
                tried = {r[1] for r in rows if r[0] != "noffer"}      # a miner where nothing opened may be tried again
                note(c, phase="reading_offers", line=j["id"], miner=None, escrow=None, note="reading signed offers")
                pool = [o for o in offers(a.indexer or DEFAULT_INDEXERS, a.model, most(a.max_flop, j), a.duration)
                        if o["miner"] not in exclude and o["miner"] not in charged and o["miner"] not in tried and per_miner(o["miner"]) < a.per_miner]
                note(c, pool=len(pool))
                if len(pool) < max(1, a.min_pool):
                    misses += 1; few = f" at {j['max_flop']:g} FLOP or less" if most(a.max_flop, j) < a.max_flop else ""
                    if misses > a.max_waits: stop(f"fewer than {a.min_pool} eligible offers{few} {misses} times: stopping"); return
                    log(f"{len(pool)} eligible offers{few} (< {a.min_pool}); waiting {a.wait} s", in_view=True)
                    note(c, phase="waiting_pool", note=f"{len(pool)} eligible offers{few} (< {a.min_pool}); waiting {a.wait} s")
                    time.sleep(a.wait); continue
                ws = None
                if a.pick == "fast": note(c, note="asking the explorer how fast the miners settle"); ws = rate(c, a, st, pool)
                if not a.dry_run: note(c, note="reading the chain fee multiplier")
                fm = None if a.dry_run else fee_multiplier(a.rpc)
                if fm is not None: note(c, fee=fm)
                if fm is not None and fm > a.max_fee_multiplier:      # the CLI refuses the open above its ceiling (50x by default)
                    misses += 1
                    if misses > a.max_waits: stop(f"fee multiplier {fm:.1f}x above {a.max_fee_multiplier:g}x {misses} times: stopping"); return
                    log(f"fee multiplier {fm:.1f}x > {a.max_fee_multiplier:g}x; waiting {a.wait} s", in_view=True)
                    note(c, phase="waiting_fee", note=f"fee multiplier {fm:.1f}x > {a.max_fee_multiplier:g}x; waiting {a.wait} s")
                    time.sleep(a.wait); continue
                flop = None if a.dry_run or fm is None else balance(a.rpc, own_address(a.keystore))
                if flop is not None:                       # an open that the wallet can't pay fails on the chain, and costs its fee all the same
                    fee = OPEN_FEE * fm; able = [i for i, o in enumerate(pool) if o["escrow"] + fee <= flop]
                    if not able: stop(f"the wallet has {flop:.2f} FLOP; an open takes about {fee:.2f} in fees now and {min(o['escrow'] for o in pool):g} or more of escrow: stopping"); return 1
                    pool, ws = [pool[i] for i in able], ws and [ws[i] for i in able]
                o = pick(pool, ws); mt = int(j.get("max_tokens") or a.max_tokens)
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
                    aid = c.execute("INSERT INTO attempts(line, ts, miner, model, escrow, indexer, state, prompt_chars, planned_gn, key) "
                                    "VALUES(?,?,?,?,?,?,?,?,?,?)", (j["id"], now(), o["miner"], o["model"], o["escrow"], o["indexer"],
                                                                  "opening", len(j["prompt"]), math.ceil(planned_gn(a, j)), j["key"] if claimed else None)).lastrowid
                    c.execute("COMMIT")
                except BaseException:      # the CLI was never started, so nothing can have been paid: free the key this run just claimed
                    try: c.execute("ROLLBACK")
                    except sqlite3.Error: pass
                    if claimed: settle_key(reg, j["key"], "failed")
                    raise
                st["line"], st["own"] = j["id"], aid
                try: log(f"{j['id']} -> {o['miner'][:8]} {o['model']} escrow {o['escrow']:g} FLOP", in_view=True)
                except OSError:                            # nobody reads the output any more (`| head`): stop before the CLI starts, and hold nothing
                    c.execute("UPDATE attempts SET state='noffer', detail='stopped before the CLI started' WHERE id=?", (aid,))
                    if claimed: settle_key(reg, j["key"], "noffer")
                    st["line"] = None; raise
                note(c, phase="in_session", miner=o["miner"][:8], escrow=o["escrow"], chain=None, typical=typical(st, o["miner"]),
                     note=f"opened on {o['miner'][:8]}, escrow cap {o['escrow']:g}, {len(pool)} eligible")
                look = Lookup(a.db, aid, o["miner"], me); lost = False
                try: r = run_session(a, o, j["prompt"], mt, look.gone); end = now(); lost = r["state"] == "failed" and not r.get("channel")      # (a refused open opened nothing)
                finally: none = look.end(lost, lost and r.get("mute"))
                why = None
                if r["state"] == "settled":                        # checked before the UPDATE so the verdict is stored with it
                    try: why = reply_check(r.get("reply"), j["prompt"], a.ratio, a.min_chars)
                    except Exception as e: why = f"reply check failed ({type(e).__name__})"
                with c:                                            # commits, or rolls back if it fails
                    c.execute("BEGIN IMMEDIATE"); seen = c.execute("SELECT channel FROM attempts WHERE id=?", (aid,)).fetchone()[0]      # by the explorer
                    if lost and seen: r = dict(r, state="unknown", detail=f"the CLI named no channel, but the explorer shows one: {r.get('detail')}"[:300])
                    elif lost and r.get("mute") and not none: r = dict(r, state="unknown", detail=f"the CLI broke off, and the explorer didn't say whether a channel is open: {r.get('detail')}"[:300])
                    c.execute("UPDATE attempts SET state=?, channel=?, settle_tx=?, reply=?, detail=?, end_ts=?, completion_tokens=?, "
                              "finish_reason=?, cooperative=?, verified_turns=?, reply_note=?, sure=coalesce(?, sure) WHERE id=?",
                              (r["state"], r.get("channel") or (seen if r["state"] != "noffer" else None), r.get("settle_tx"), r.get("reply"), r.get("detail"), end, r.get("completion_tokens"),
                               r.get("finish_reason"), r.get("cooperative"), r.get("verified_turns"), why, 1 if r.get("channel") else None, aid))
                ch = r.get("channel") or look.channel          # (not one that may be another program's)
                if r["state"] == "unknown" and me and channel_url(ch):      # stored as held first: whatever stops this question, the line can't run again
                    note(c, phase="between", note="asking the explorer whether this session was paid"); tx = paid_by(ch)
                    if tx is not None:
                        r = dict(r, state="settled", detail=NO_REPLY); c.execute("UPDATE attempts SET state='settled', settle_tx=?, detail=? WHERE id=? AND state='unknown'", (tx or None, NO_REPLY, aid))
                st["line"] = None
                if reg is not None and j.get("key"): settle_key(reg, j["key"], r["state"])
                st["own"] = None
                log(f"{j['id']}: {r['state']} {r.get('detail', '')[:120]}", in_view=r["state"] == "settled")
                note(c, phase="between", note=f"{r['state']}: {r.get('detail', '')[:120]}")
                if r.get("stop"): stop(f"{r['stop']}: stopping"); return 1
                if r["state"] == "settled":
                    if why: log(f"{j['id']}: settled but reply not accepted ({why}); the line stays settled and is not paid again")
                    break
                if r["state"] == "unknown" or r.get("skip"): break
                if r["state"] == "noffer":
                    nmiss += 1
                    if r.get("fee"): fees += 1; charged.add(o["miner"])
                    if fees >= FEE_MISSES: stop(f"{fees} opens refused by the chain, each at the cost of its fee (the miner was full, or its offer used or expired): stopping"); return
                    if nmiss >= a.max_misses: stop(f"{nmiss} opens refused before a channel (offers gone, fees or no connection): stopping"); return
                time.sleep(a.gap)
            time.sleep(a.gap)
        fm = fee_multiplier(a.rpc) if a.dry_run and todo else None
        if fm is not None: log(f"chain fee multiplier now: {fm:.1f}x" + (f". A run waits while it is above {a.max_fee_multiplier:g}x" if fm > a.max_fee_multiplier else
                                                                        f". The official CLI opens nothing above {CLI_FEE}x" if fm > CLI_FEE and not a.cli else ""))
    except BaseException as e:
        st["stop"] = ("interrupted (Ctrl-C)" if isinstance(e, KeyboardInterrupt) else f"stopped by {type(e).__name__}") + \
                     (f"; {st['line']} is HELD until the chain shows how it ended" if st["line"] else "")
        if isinstance(e, KeyboardInterrupt): raise KeyboardInterrupt(st["stop"] + ("" if st["line"] else "; nothing was in session")) from None
        if isinstance(e, (OSError, sqlite3.Error)): sys.exit(f"floponce: {e}: {st['stop']}")
        raise
    finally:
        if again: again.over.set()
        if lock: lock.release()
        note(c, phase="stopped", stop_reason=st["stop"])
        keys.__exit__()
        if shown:
            if isinstance(sys.stdout, SafeOut): sys.stdout = sys.stdout.view
            try: shown.__exit__(None, None, None)
            except Exception: pass

def cmd_miners(a):
    """The miners on offer and how fast they settled. Reads public data, opens nothing, and has no wallet or ledger."""
    skip = excluded(a); pool = [o for o in offers(a.indexer or DEFAULT_INDEXERS, a.model, a.max_flop, a.duration) if o["miner"] not in skip]
    if not pool: print(f"No offers for {a.model} at {a.max_flop:g} FLOP or less right now."); return
    v = Speed(miners_file(a)); t = time.monotonic(); why = v.refresh([o["miner"] for o in pool]); took = time.monotonic() - t; rows = []
    for o in pool:
        x = v.score(o["miner"]); n = v.known.get(o["miner"], {}).get("n", 0); s = v.typical(o["miner"])
        rows.append((-x["fast"] / x["n"] if x else 1, s or 9e9, o["miner"], f"{100 * x['fast'] / x['n']:.0f}%" if x else "-", mmss(s), n, f"{math.ceil(x['window'] / 3600)} h" if x else "-", f"{o['escrow']:g}"))
    print(f"{'FAST':>5}  {'TYPICAL':>7}  {'SESSIONS':>8}  {'WINDOW':>6}  {'MIN FLOP':>8}  MINER")
    for _, _, m, fast, s, n, w, esc in sorted(rows): print(f"{fast:>5}  {s:>7}  {n:>8}  {w:>6}  {esc:>8}  {m}")
    print(f"\nFAST: of a miner's sessions in the last hour, how many were paid within {FAST // 60} minutes; with fewer than {ENOUGH}, of up to 24 hours."
          f"\nTYPICAL: the median time of the paid ones. \"-\": fewer than {ENOUGH} sessions, or no answer. This is history, not a promise.")
    print(f"{len(pool)} miner{'s' * (len(pool) != 1)} offer{'s' * (len(pool) == 1)} {a.model}, {sum(r[3] != '-' for r in rows)} with a score; {v.calls} question{'s' * (v.calls != 1)} to {EXPLORER.split('//')[1]} in {took:.1f} s" + (f"; no settlement times ({why})" if why else "") + ".")

def cmd_status(a):
    c = ledger(a)
    for s, n, e in c.execute("SELECT state, count(*), coalesce(sum(escrow),0) FROM attempts GROUP BY state"): print(f"{s:9} {n:4}  {e:g} FLOP escrow")
    n = c.execute("SELECT count(DISTINCT miner) FROM attempts WHERE state != 'noffer'").fetchone()[0]
    print(f"distinct miners {n}")
    s = snapshot(a.db); running = s["status"]["line"] if s["live"] in ("LIVE", "LIVE?") and s["status"].get("phase") == "in_session" else None
    for lid, ch, d, st in c.execute("SELECT line, channel, detail, state FROM attempts WHERE state IN ('unknown','opening')"):
        url = channel_url(ch)
        if st == "opening" and lid == running: print(f"IN SESSION {lid}: channel {ch or '?'}{f' ({url})' if url else ''}"); continue
        print(f"HELD {lid}: channel {ch or '?'}: {d or 'run interrupted'}. Ask the chain with `check`, or look yourself (`flop channel ...`{f' or {url}' if url else ''}), then `resolve {lid} --settled|--retry`")

def cmd_check(a):
    """Ask the chain how the held lines ended. Reads public data, opens and pays nothing."""
    if not os.path.isfile(a.db): sys.exit(f"no ledger at {a.db}: start a run first, or pass --db")
    lockf = open(a.db + ".lock", "w")
    try: fcntl.flock(lockf, fcntl.LOCK_EX | fcntl.LOCK_NB)      # a session that still runs is not a held one
    except OSError: sys.exit(f"a run is using {a.db}: it asks about the held lines itself")
    c = db(a.db); rows = held(c); reg = registry(a.registry) if a.registry else None; n = collections.Counter()
    if not rows: print("No held lines."); return
    for x in rows:
        try: how = ended(c, reg, x)
        except Exception: how = "no answer"
        n[how] += 1; esc = f"{x['escrow'] or 0:g} FLOP"
        print(f"{x['line']}: " + {"paid": f"PAID, but no reply was received. The line is done.", "refunded": f"REFUNDED: {esc} came back. The next run tries the line again.",
              "gave up": f"still HELD. The miner gave up; claim the {esc} back, then check again.", "open": "still HELD. Nothing final on the chain yet.",
              "no answer": "still HELD. The explorer gave no answer; try again.", "key": "still HELD. Its work key isn't in this registry: pass the --registry of its run. If that was it, look yourself, then `resolve`.",
              None: f"still HELD. It's not certain which channel was its own; look yourself, then `resolve {x['line']} --settled|--retry`."}[how])
    print(f"{len(rows)} held: {n['paid']} paid, {n['refunded']} refunded, {len(rows) - n['paid'] - n['refunded']} still held.")

def cmd_resolve(a):
    c = ledger(a); lockf = open(a.db + ".lock", "w")
    try: fcntl.flock(lockf, fcntl.LOCK_EX | fcntl.LOCK_NB); busy = False
    except OSError: busy = bool(c.execute("SELECT 1 FROM attempts WHERE line=? AND state='opening'", (a.line,)).fetchone())
    if busy: sys.exit(f"{a.line} is in session now: wait until it ends")       # its work key must not be free meanwhile
    n = c.execute("UPDATE attempts SET state=? WHERE line=? AND state IN ('unknown','opening')", ("settled" if a.settled else "failed", a.line)).rowcount
    if not n and not a.registry: sys.exit(f"{a.line} isn't held in {a.db}: nothing to resolve (see `status`)")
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
    c = ledger(a); acc = accepted(c, a); jobs = load_jobs(a.jobs) if a.jobs else [{"id": k} for k in acc]
    md = [f"# {a.title}", "", f"{sum(1 for j in jobs if j['id'] in acc)} of {len(jobs)} lines answered. Each answer was written by a "
          "FLOP testnet miner in one paid session; check sources before relying on it.", ""]
    for j in jobs:
        if j["id"] not in acc: continue
        model, r = acc[j["id"]]
        md += [f"## {j.get('title') or j['id']}", "", " · ".join(str(x) for x in (j.get("url"), model.split("/")[-1]) if x), "", r, ""]
    with open(a.out, "w", encoding="utf-8") as f: f.write("\n".join(md))
    print(f"wrote {a.out}")

def cmd_export(a):
    c = ledger(a)
    with open(a.out, "w", encoding="utf-8") as f:
        for lid, st, model, ch, tx, reply in c.execute("SELECT line, state, model, channel, settle_tx, reply FROM attempts ORDER BY ts"):
            f.write(json.dumps(dict(id=lid, state=st, model=model, channel=ch, settle_tx=tx, reply=reply)) + "\n")
    print(f"wrote {a.out}")

# ---------- watch: a read-only view of a ledger ----------
# The viewer opens the ledger read-only and never calls db() (no CREATE, ALTER or journal change). It never touches
# <db>.lock: a probe at the moment a run starts would make that run exit. It makes no network call. It shows miners as
# 8-character prefixes and never a reply, keystore path, password variable or command line. A channel id is not on the
# screen either, but it is in the link to the explorer, so in a copy of the terminal's raw output too. (SQLite itself may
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

ATT_COLS = ("id", "line", "ts", "miner", "model", "escrow", "state", "channel", "detail") + tuple(k for k, _ in NEW_COLS)
def snapshot(path):
    """What the view needs, from the ledger opened read-only (an older ledger reads as NULL for the 0.2 columns)."""
    c = sqlite3.connect("file:" + urllib.parse.quote(os.path.abspath(path)) + "?mode=ro", uri=True)
    try:
        have = {r[1] for r in c.execute("PRAGMA table_info(attempts)")}
        if not have and c.execute("SELECT 1 FROM sqlite_master WHERE type='table'").fetchone(): raise sqlite3.DatabaseError("it is another program's SQLite file, not a floponce ledger")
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

# Why a try failed, in a few words: the first that fits. The CLI's own words are long and can name files; they stay in the log.
CAUSES = ((r"incorrect password|password (environment variable|env var)|password is empty", "wallet password not accepted"),
          (NO_FLOP.pattern, "wallet balance too low"),
          (r"RPC unreachable|WebSocket is not connected", "chain node not reachable"), (r"CLI still running after", "time limit reached"),
          (r"miner acknowledgement timed out|turn \d+ timed out|inference deadline", "miner timed out"), (r"MinerCapacityFullyReserved", "miner had no room"),
          (r"unreachable|ECONNREFUSED|ECONNRESET|ENOTFOUND|fetch failed", "connection failed"), (r"timed out|timeout", "timed out"))
def cause(detail): return next((c for p, c in CAUSES if re.search(p, str(detail or ""), re.I)), None)
def span(s):
    """A time in words: 48 s, 4 min, 2.5 h."""
    return f"{max(1, round(s))} s" if s < 59.5 else f"{int(s / 60 + .5)} min" if s < 5400 else f"{int(s / 1800 + .5) / 2:g} h"
def unanswered(x):
    """Paid by the word of the chain or of `resolve`, not of the CLI: there is no reply."""
    return x["state"] == "settled" and (x["detail"] == NO_REPLY or x["end_ts"] is not None and x["detail"] != "settled")
def earlier(x, rs):
    """Opened by an earlier run on this ledger, not by the one in run_status."""
    return (x["ts"] or 0) < (rs.get("started_ts") or 0)
def history(xs):
    """What earlier runs did with a line that is still to be opened, in a few words."""
    many = lambda n, one, more: f"earlier {one}" if n == 1 else f"{n} earlier {more}"; bad = [x for x in xs if x["state"] not in NO_TRY]
    if not bad: return "earlier session refunded" if any(x["state"] == "refunded" for x in xs) else many(len(xs), "open", "opens") + " refused (not a try)"
    why = cause(bad[-1]["detail"]) or scrub(bad[-1]["detail"]); return many(len(bad), "try failed", "tries failed, last") + (f": {why}" if why else "")
def insights(att, rs, listed, alive):
    """What the ledger says about the failures, the speed and the time left, a sentence each; none that too few sessions would carry."""
    out = []; tries, phase, cur = rs.get("tries"), rs.get("phase"), rs.get("line") if alive else None; by = {}
    for x in att: by.setdefault(x["line"], []).append(x)
    took = lambda x: x["end_ts"] - x["ts"] if x["end_ts"] and x["ts"] and x["end_ts"] >= x["ts"] else None      # None: an older ledger, or interrupted
    whys = [cause(x["detail"]) for x in reversed(att) if x["state"] == "failed" and not earlier(x, rs)]
    for why, n in collections.Counter(w for w in whys if w).most_common(1):
        if n >= 2: out.append(f"{n} of {len(whys)} failures: {why}.")
    good = [x for x in att if x["state"] == "settled" and x["detail"] == "settled" and took(x) is not None]; paid = [took(x) for x in good]      # not those that `resolve` settled
    if len(paid) >= 3: out.append(f"Settled in {span(statistics.median(paid))} typical, {span(max(paid))} slowest ({len(paid)} sessions{', earlier runs too' if any(earlier(x, rs) for x in good) else ''}).")
    def over(lid):                                         # this run doesn't open the line again
        st = [x["state"] for x in by.get(lid, []) if x["state"] not in NO_TRY]
        if lid == cur and phase == "in_session" and "opening" in st: return False
        return bool({"settled", "unknown", "opening"} & set(st) or tries and len(st) >= tries)
    ended = sorted((xs[-1]["end_ts"], sum(map(took, xs))) for lid, xs in by.items() if over(lid) and None not in map(took, xs))[-10:]
    ids = [x["id"] for x in listed]; left = [x["id"] for x in listed[ids.index(cur) if cur in ids else 0:] if not x.get("guard") and not over(x["id"])]
    if alive and not rs.get("dry_run") and len(ended) >= 3:      # sessions and failed tries, not the waits for the wallet or the fee
        room = rs["cap"] - sum(x["state"] != "noffer" for x in att) + (phase == "in_session") if rs.get("cap") is not None else len(left); n = min(room, len(left))
        m = max(1, int(n * sum(s for _, s in ended) / len(ended) / 60 + .5)); m = m if m < 10 else 5 * int(m / 5 + .5)
        if n > 0: out.append(f"About {f'{m} min' if m < 120 else f'{int(m / 30 + .5) / 2:g} h'} left for {n}{f' of {len(left)}' if n < len(left) else ''} line{'s' if len(left) > 1 else ''}"
                             f"{' (CAP)' if n < len(left) else ''}, at the pace of the last {len(ended)}.")
    return out

def refunds(att):
    """The escrow that waits for the wallet's claim, and what came back and wasn't used again: (FLOP, how many) each, or None. To claim is
    only what the chain shows as given up before any work; another held session may still be paid."""
    again = {x["line"] for x in att if x["state"] in ("settled", "opening", "unknown")}
    claim = [x["escrow"] or 0 for x in att if x["state"] == "unknown" and x["detail"] == GAVE_UP]; back = [x["escrow"] or 0 for x in att if x["state"] == "refunded" and x["line"] not in again]
    return [(sum(e), len(e)) if e else None for e in (claim, back)]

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
    cur = rs.get("line") if alive else None; phase = rs.get("phase"); dry = bool(rs.get("dry_run"))
    at = next((i for i, x in enumerate(listed) if x["id"] == rs.get("line")), -1)      # how far the run has come
    out, counted = [], []                                  # every line, and those that STATUS counts for this run
    for i, lid in enumerate(order):
        xs = by.get(lid, []); st = {x["state"] for x in xs}; used = sum(x["state"] not in NO_TRY for x in xs); spent = tries is not None and used >= tries
        own = [x for x in xs if not earlier(x, rs)]; real = [x for x in own or xs if x["state"] != "noffer"]; was = lambda x: "earlier run: " if earlier(x, rs) else ""
        r = dict(line=scrub(lid), state="not run", try_=f"{used}/{tries}" if tries else str(used),
                 miner="–", max="–", took="–", tokens="–", note="", ts=xs[-1]["ts"] if xs else 0, i=i, link=None)
        def use(x, took_to=None):
            end = x["end_ts"] or took_to
            r.update(miner=scrub(x["miner"] or "–")[:8], max=f"{x['escrow']:.1f}" if x["escrow"] is not None else "–",
                     took=mmss(end - x["ts"]) if end and x["ts"] else "–",
                     tokens=str(x["completion_tokens"]) if x["completion_tokens"] is not None else "–", link=channel_url(x.get("channel")))
        if "settled" in st:
            x = [x for x in xs if x["state"] == "settled"][-1]; use(x); r["state"] = "settled"
            if unanswered(x): r.update(state="paid", note="paid, no reply received" if was(x) else "paid, but no reply received")
            elif x["end_ts"] is None: r["note"] = "no reply verdict recorded"           # written by floponce 0.1
            else: r["note"] = "reply NOT accepted: " + scrub(x["reply_note"]) if x["reply_note"] else "reply accepted"
            r["note"] = was(x) + r["note"] + (f"; {used - 1} earlier tr{'y' if used == 2 else 'ies'} failed" if used > 1 else "")
        elif lid == cur and phase == "in_session" and "opening" in st:
            use([x for x in xs if x["state"] == "opening"][-1], took_to=t_now); r.update(state="in session", note="not settled yet")
        elif "opening" in st or "unknown" in st:
            x = [x for x in xs if x["state"] in ("opening", "unknown")][-1]; use(x); r["state"] = "HELD"
            r["note"] = "miner gave up; claim the escrow back" if x["detail"] == GAVE_UP else ("interrupted, outcome unknown" if x["state"] == "opening" else "unknown: " + scrub(x["detail"])) + \
                        ": check the wallet's channels, then resolve"
        elif guards.get(lid):
            r.update(state="skipped", try_="–", note=scrub(guards[lid]))
        else:
            if xs and not own and not spent and i < len(listed) and (i >= at or dry): r["note"] = history(xs)      # still to be opened, by this run or, if it's over, by the next
            elif real and real[-1]["state"] == "refunded": use(real[-1]); r.update(state="refunded", note=was(real[-1]) + "escrow is back; a new run tries again")
            elif real: use(real[-1]); r.update(state="failed", note=was(real[-1]) + ("gave up: " if spent else "") + scrub(real[-1]["detail"]))
            elif xs: use(xs[-1]); n = len(own or xs); r.update(state="refused", miner="–", max="–", took="–", link=None,
                                           note=f"{was(xs[-1])}{n} open{'s' if n > 1 else ''} refused before a channel (not a try); a new run tries again")
            if lid == cur and not spent and phase in ("reading_offers", "waiting_pool", "waiting_fee", "waiting_wallet", "between", "starting"):
                r["state"] = "waiting" if phase.startswith("waiting") else "next"; r["link"] = None     # the link is the failed try's
        out.append(r)
        if i < len(listed) or own or r["state"] == "HELD": counted.append(r)      # not what became of another job file's lines
    rank = {"in session": 0, "HELD": 1, "next": 2, "waiting": 2, "skipped": 4, "refused": 5, "not run": 5}
    shown = sorted(out, key=lambda r: (rank.get(r["state"], 3), -r["ts"] if rank.get(r["state"], 3) == 3 else r["i"]))
    kinds = [{"next": "not run", "waiting": "not run", "HELD": "held"}.get(r["state"], r["state"]) for r in counted]
    words = [k for k in ("settled", "paid", "held", "in session", "failed", "refunded", "refused", "skipped", "not run") if k in kinds]
    held = [r["line"] for r in out if r["state"] == "HELD"]; fee, mf = rs.get("fee"), rs.get("max_fee")
    opened = sum(1 for x in att if x["state"] != "noffer"); fin = sum(k in ("settled", "paid", "held", "failed") for k in kinds)
    runnable = len(counted) - kinds.count("skipped"); new = [x for x in att if not earlier(x, rs)]; all_runs = any(x["state"] != "noffer" and earlier(x, rs) for x in att)
    v = dict(db=scrub(s["db"]), model=scrub((rs.get("model") or (att[-1]["model"] if att else None) or "–").split("/")[-1]), clock=clock(t_now),
             badge=("DRY RUN: SPENDS NOTHING", "badge") if dry else ("PAID RUN", "warn") if mode == "live" else ("READ-ONLY: SPENDS NOTHING", "badge"),
             metrics=[("SETTLED MAX", f"{sum(x['escrow'] or 0 for x in att if x['state'] == 'settled'):.1f} FLOP", "", False),
                      ("CAP", f"{opened}/{rs['cap']}" if rs.get("cap") is not None else str(opened), "opened in all" if all_runs else "opened", False),
                      ("POOL", str(rs["pool"]) if rs.get("pool") is not None else "–", "eligible", False),
                      ("FEE", f"{fee:.1f}x" if fee is not None and not dry else "–", "dry run" if dry else "", bool(fee and mf and fee > mf))],
             progress=f"{fin} of {runnable} runnable lines finished", counts=[(f"{kinds.count(k)} {k}", k) for k in words],
             squares=[k for k in words if k != "skipped" for _ in range(kinds.count(k))], rows=shown, miners=[], begun=bool(new or att and phase == "between"), log=[], max_fee=mf,
             insights=insights(att, rs, listed, alive), refunds=refunds(att),
             chain=scrub(rs["chain"]) if alive and phase == "in_session" and rs.get("chain") else None,
             typical=mmss(rs["typical"]) if alive and phase == "in_session" and rs.get("typical") else None,
             pick=None if not rs.get("pick") else ("Fast miners are picked more often, by their public history. It is not a promise.", "grey") if rs["pick"] == "fast" else (scrub(rs["pick"]), "amber"))
    if alive and phase == "in_session":
        op = [x for x in by.get(cur, []) if x["state"] == "opening"]
        now_ = (f"{scrub(cur)} in session on {scrub(rs.get('miner'))}: {mmss(t_now - op[-1]['ts'] if op else 0)} of "
                f"{mmss(cli_limit(rs.get('duration')))}; no progress until the CLI exits", "cyan")
    elif alive: now_ = (scrub(rs.get("note")) or "starting", "amber" if str(phase).startswith("waiting") else "cyan")
    elif live == "DONE": now_ = (f"DONE: {scrub(rs.get('stop_reason')) or 'stopped'} ({clock(rs.get('updated_ts'))})", "b")
    elif live == "STALE": now_ = (f"STALE: the run (pid {rs.get('pid')}) is gone and left no stop record (crash or kill); last phase {scrub(phase)}", "AMBER")
    else: now_ = ("no run status in this ledger (an older floponce, or no run yet): attempts only", "grey")
    last = max([rs.get("updated_ts") or 0] + [x["end_ts"] or x["ts"] or 0 for x in att])
    # (pieces, is it a standing note that a short terminal may drop?)
    v["info"] = [([(f"SETTLED MAX adds the offer minimums{' of all runs' if all_runs else ''}. It is not the bill.", "grey")], True),
                 ([(f"CAP counts {'all runs, failed and held lines too' if all_runs else 'failed and held lines'}. A refusal does not.", "grey")], True)]
    if last: v["info"].append(([(f"last event {clock(last)}" + (f"  ·  {LIVE_LABEL[live]}" if alive else ""), "grey")], False))
    v["info"].append(([now_], False))
    if dry: v["info"].append(([("dry run: nothing is opened or paid", "grey")], False))
    if held and not alive:
        v["info"].append(([("HELD", "AMBER"), (f": {', '.join(held[:6])}{' ...' if len(held) > 6 else ''}: a new run asks the chain how these lines ended", "amber")], False))
    elif alive and not dry: v["info"].append(([("Stopping a session leaves that line ", "grey"), ("HELD", "AMBER"), (" until the chain shows how it ended.", "grey")], True))
    word = {"settled": "settled", "failed": "failed", "unknown": "held", "noffer": "refused", "refunded": "refunded"}; per = {}
    for x in reversed(new[-40:]):
        m = scrub(x["miner"] or "–")[:8]; w = "paid" if unanswered(x) else word.get(x["state"]) or ("in session" if x["line"] == cur and phase == "in_session" else "held")
        per.setdefault(m, {}); per[m][w] = per[m].get(w, 0) + 1
    v["miners"] = [(m, " ".join(f"{k} {w}" for w, k in d.items())) for m, d in list(per.items())[:6]]
    ev = []; cleared, top, running = keys and keys.mark or (None, -1, ())
    for x in att[-12:]:
        if x["id"] > top: ev.append((x["ts"] or 0, x["id"], 0, x["line"], f"opened on {scrub(x['miner'] or '–')[:8]}, escrow cap {x['escrow'] or 0:.1f}"))
        if x["state"] != "opening" and (x["id"] > top or x["id"] in running or (x.get("chain_ts") or 0) > (cleared or 0)):
            d = scrub(x["detail"])[:90]
            txt = {"settled": ("paid" if unanswered(x) else "settled") + (", no reply received" if x["detail"] != "settled" else "") + (f", {x['completion_tokens']} tokens" if x["completion_tokens"] is not None else "") +
                              (f", finish {scrub(x['finish_reason'])}" if x["finish_reason"] else ""),
                   "failed": f"failed: {d}", "unknown": "held, the miner gave up before any work" if x["detail"] == GAVE_UP else f"unknown: {d}", "noffer": f"refused before a channel: {d}", "refunded": "refunded, the escrow came back"}.get(x["state"], scrub(x["state"]))
            ev.append((x.get("chain_ts") or x["end_ts"] or x["ts"] or 0, x["id"], 1, x["line"], txt))
    ev = sorted((e for e in ev if e[0] >= (rs.get("started_ts") or 0)), reverse=True)      # this run's, and what the chain said during it: an older time would look like today's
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

LOGO_O = BORDER = "cyan"                                   # the o's in the name and every border, divider and connector: one colour
STATE = {"in session": "CYAN", "next": "cyan", "waiting": "amber", "HELD": "AMBER", "held": "amber", "failed": "red", "refused": "red",
         "paid": "cyan", "refunded": "grey", "settled": "", "skipped": "grey", "not run": "grey", "used": "", "current": "cyan", "left": "grey"}        # the last three: time tiles
def shown(t): return t.replace("not run", "queued")        # the screen's word for a line that has not run yet; view() keeps its key
def mark(k):
    if k in ("not run", "next", "waiting", "refused", "refunded", "skipped", "left"): return ("□", "tile" if STATE[k] == "grey" else STATE[k])
    return ("■", STATE[k].lower())
def time_tiles(used, limit, n):
    """n tiles, a space apart: the time used, the current one, the time left. At or past the limit every tile is used."""
    k = n * used // limit; states = ["used"] * n if k >= n else ["used"] * k + ["current"] + ["left"] * (n - k - 1)
    return [(g + (" " if i < n - 1 else ""), st or "white") for i, (g, st) in enumerate(map(mark, states))]
class Link(str):
    """Text that opens `url` where the renderer makes a link of it, and plain text for everything else."""
    def __new__(cls, text, url): t = super().__new__(cls, text); t.url = url; return t
def size(ps): return sum(len(t) for t, _ in ps)
# The clock at the top and in a wait. The default character is in the usual fonts or their fallbacks and one column wide;
# FLOPONCE_ICONS=nerd takes the designer's shape from a Nerd Font, and FLOPONCE_ICONS=none leaves it out.
ICONS = {"": "◷", "nerd": "\U000f0150", "none": ""}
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
def joined(parts, sep):
    """Lists of pieces put one after another with `sep` between them."""
    return [p for i, ps in enumerate(parts) for p in ([sep] if i else []) + ps]

IN_SESSION = re.compile(r"(.*) in session on (.*): (\d+):(\d\d) of (\d+):(\d\d)(;.*)", re.S)
def session_time(v):
    """(seconds used, the CLI's time limit in seconds) of the running session, as view() states them in INFO; None if it doesn't."""
    for ps, _ in v["info"]:
        m = IN_SESSION.fullmatch(ps[0][0])
        if m:
            a, b, c, d = map(int, m.groups()[2:6]); return (a * 60 + b, c * 60 + d) if c * 60 + d else None
def wallet_wait(v):
    """(the time waited, what was done about it or None) while the run waits for the wallet, as view() states them in INFO; else None."""
    for ps, _ in v["info"]:
        m = re.fullmatch(re.escape(WALLET_BUSY) + r" \((\d+:\d\d)\)(?:; (.*))?", ps[0][0])
        if m: return m.groups()
def said(t): return re.sub(r"^(\w+): \1$", r"last session \1", t)   # between sessions the ledger's note reads "settled: settled"
def doing(v):
    """What the run is doing, in one word or two, from the rows and the state line view() put in INFO."""
    text, st = next(ps[0] for ps, standing in v["info"] if not standing and not ps[0][0].startswith("last event "))
    if any(r["state"] == "in session" for r in v["rows"]): return "IN SESSION"
    return {"b": "DONE", "AMBER": "STALE", "amber": "WAITING", "grey": "NO RUN STATUS"}.get(st) or \
           ("DRY RUN" if v["badge"][0].startswith("DRY RUN") else "STARTING" if text == "starting" or not v["begun"] else "BETWEEN SESSIONS")

# The name two rows high, in half blocks: plain characters that every terminal draws. Every second piece is an o.
LOGO = (("█▀▀ █   ", "█▀█", " █▀█ ", "█▀█", " █▄ █ █▀▀ █▀▀"),
        ("█▀  █▄▄ ", "█▄█", " █▀▀ ", "█▄█", " █ ▀█ █▄▄ ██▄"))
# What a short terminal gives up, in this order. A step is taken only if fewer than LINES_KEPT of the job's lines would fit before it.
GIVES = ("second row above LOG", "wide spacing", "table spacing", "notes", "INFO", "a row per miner", "RECENT MINERS", "long LOG", "LOG", "last rule",
         "connector", "first rule", "facts", "counts", "STATUS rule", "spacing", "labels", "figures")
LINES_KEPT = (8,) * 7 + (6, 6, 5, 5, 4, 4, 4) + (3,) * 5
def screen(v, width, height=None, art=True, links=False, tall=False):
    """The view as lines of (text, style) pieces: one layout for every state, 112 columns wide or narrower. The table has the lines in the
    order of the job file. The one in session, or the one that waits, is expanded: a tinted block (styles ending in @run or @wait) with a
    detail line. Between sessions the table keeps the height of that block, so the panels below it stay in place. A short terminal
    goes without the things in GIVES; that line and its detail, what is HELD and what the run does now always stay.
    links: the terminal opens links, so the session's page on the explorer is in the detail line and behind the state of a line.
    tall: the name may be two rows high (LOGO), if the badge and the clock fit next to it and a row is free.
    At most empty rows go for it, never a line of the table or a panel."""
    W = max(40, min(width, 132)); pad = 2 if W >= 80 else 1; room = W - 2 - 2 * pad; none = [("–", "grey")]
    rows = sorted(v["rows"], key=lambda r: r["i"]); total = len(rows); title = doing(v); alive = title not in ("DONE", "STALE", "NO RUN STATUS")
    hue, tint = ("amber", "@wait") if title == "WAITING" else (BORDER, "@run"); dry = v["badge"][0].startswith("DRY RUN")
    run = next((i for i, r in enumerate(rows) if r["state"] == {"IN SESSION": "in session", "WAITING": "waiting"}.get(title)), None)
    at = run if run is not None else next((i for i, r in enumerate(rows) if r["state"] == "next"), None)            # the line to keep in sight
    if at is None: at = max(range(total), key=lambda i: (not alive and rows[i]["state"] == "HELD", rows[i]["ts"]), default=0)
    icon = ICONS.get(os.environ.get("FLOPONCE_ICONS", "").lower(), ICONS[""]) if art else ""; icon += " " if icon else ""
    def rule(name, sub=""):
        ps = [("── ", BORDER), (name, "b")] + ([("  " + sub, "grey")] if sub else []) + [(" ", "")]
        return ps + [("─" * max(0, W - size(ps)), BORDER)]
    def boxed(ps, tint=""):
        ps = crop(ps, room); return [("│", hue)] + [(t, st + tint) for t, st in [(" " * pad, "")] + ps + [(" " * (W - 2 - pad - size(ps)), "")]] + [("│", hue)]
    def edge(l, r): return [(l + "─" * (W - 2) + r, hue)]
    def value(t, st=""): return none if t == "–" else [(t, st)]
    def bullet(ps): return [("• ", "grey")] + crop(ps, W - 2)

    time_ = icon + v["clock"]
    def top(name):
        ps = name + [("   ", ""), (f" {v['badge'][0]} ", v["badge"][1])]; gap = W - size(ps) - len(time_)
        return ps + ([(" " * gap, ""), (time_, "grey")] if gap > 0 else [])
    head = [top([("fl", "b"), ("o", LOGO_O.upper()), ("p", "b"), ("o", LOGO_O.upper()), ("nce", "b")])]; high = head
    if tall and art:
        high = [[(t, LOGO_O if i % 2 else "white") for i, t in enumerate(ps)] for ps in LOGO]; high[1] = top(high[1])
        if high[1][-1][0] != time_: high = head            # too narrow
    # The figures: without their units, then with a shortened model and ledger, if the terminal is too narrow for all of it.
    figures = [[name, [(val, "AMBER" if warn else "b")], unit, w] for (name, val, unit, warn), w in zip(v["metrics"], (11, 12, 11, 6))]
    figures += [["MODEL", value(v["model"], "b"), "", 5], ["DB", value(v["db"], "b"), "", 2]]
    wide = lambda units=True: [max(w, len(n), size(ps) + (len(unit) + 1 if unit and units else 0)) for n, ps, unit, w in figures]
    units = sum(wide()) + 10 <= W
    if not units: figures = [f[:3] + [0] for f in figures]
    ws = wide(units); short = max(0, sum(ws) + 10 - W)
    for i in (5, 4): cut = min(short, max(0, ws[i] - 8)); ws[i] -= cut; short -= cut
    while short: short = max(0, short - ws.pop() - 2)
    figures = [columns(cells[:len(ws)], ws, W) for cells in ([[(f[0], "grey")] for f in figures], [f[1] + ([(" " + f[2], "")] if f[2] and units else []) for f in figures])]

    # The detail line of the expanded row: the session's figures, or what the run waits for.
    wait = wallet_wait(v); facts = [ps for ps, standing in v["info"] if not standing]; last = facts.pop(0)[0][0] if facts[0][0][0].startswith("last event ") else ""
    now_, now_st = facts.pop(0)[0]; now_ = said(now_)
    def detail():
        if title == "WAITING":
            ps = [("WAITING: ", "AMBER"), (now_, "")]
            for text in (WALLET_BUSY, WALLET_BUSY.split(";")[0], "wallet in use", "in use") if wait else ():       # in fewer words, but always with its time
                ps = [("WAITING: ", "AMBER"), (f"{text} ({icon}", ""), (wait[0], "b"), (")", "")]
                if size(ps) <= room - 4: break
            return ps
        r = rows[run]; t = session_time(v); opened = [("OPENED ", "grey"), (clock(r["ts"]), "b")]; cap = [("ESCROW CAP ", "grey")] + value(r["max"], "b")
        limit = [("LIMIT ", "grey"), (mmss(t[0]), "b"), (f" / {mmss(t[1])}", "grey")] if t else [("TOOK ", "grey"), (r["took"], "b")]      # no limit, none made up
        word = v["chain"] or ("tx" if links and r["link"] else "–"); linked = links and r["link"]            # the channel's own state: open until it is paid. The page's "Finalized" only means the block
        explorer = [("EXPLORER ", "grey"), (Link(word + " ↗", r["link"]), "link") if linked else (word, "" if v["chain"] else "grey"), (" " * (4 - len(word) + 2 * (not linked)), "")]
        usual = [("typical ", "grey"), (v["typical"], "b")] if v["typical"] else None
        for parts in ([[opened, cap, limit, usual, explorer], [opened, limit, usual, explorer]] if usual else []) + [[opened, cap, limit, explorer], [opened, limit, explorer], [opened, limit], [limit]]:         # the row above has the escrow cap too, as MAX FLOP
            ps = joined(parts, ("   ", "")); n = (room - 4 - size(ps) - 13) // 2     # time used, not progress: the CLI reports nothing until it exits
            if t and n >= 5: return ps + [("   ", ""), ("TIME USED: ", "grey")] + time_tiles(*t, n)
            if not t and size(ps) <= room - 4: return ps
        return ps
    def expanded(ps):
        ps = crop(ps, room - 4); return [("└ ", hue)] + ps + [(" " * (room - 3 - size(ps)), ""), ("┘", hue)]

    # The table: fixed columns, so they don't move with the states and notes; a narrow one gives its room to the notes.
    names = dict(line="LINE", state="STATE", try_="TRY", miner="MINER", max="MAX FLOP", took="TOOK", tokens="TOKENS")
    def row(r):
        off = r["state"] in ("not run", "skipped"); word = Link(shown(r["state"]), r["link"]) if links and r["link"] else shown(r["state"])
        return dict(line=[(r["line"], "grey" if off else "b")], state=[(mark(r["state"])[0] + " ", STATE[r["state"]].lower()), (word, STATE[r["state"]])],
                    try_=value(r["try_"]), miner=value(r["miner"]), max=value(r["max"], "b"), took=value(r["took"]), tokens=value(f"{int(r['tokens']):,}" if r["tokens"].isdigit() else r["tokens"]), note=[(r["note"] or "–", "grey")])
    lw = min(18 if W >= 80 else 10, max([4] + [len(r["line"]) for r in rows])); cells = [row(r) for r in rows]
    least = dict(line=lw, state=12, try_=max([3] + [len(r["try_"]) for r in rows]), miner=8, max=8, took=5, tokens=6)
    for drop in ((), ("tokens",), ("tokens", "took")):
        ks = [k for k in names if k not in drop]; ws = [lw if k == "line" else max([least[k]] + [size(c[k]) for c in cells]) for k in ks]
        free = room - sum(ws) - len(ks)
        if free >= 16: break
    gap = max(1, min(6, 1 + (free - 36) // len(ks))); ws = [-w if k == "tokens" else w for k, w in zip(ks, ws)] + [max(1, free - (gap - 1) * len(ks))]
    labels = columns([[(names[k], "grey")] for k in ks] + [[("NOTE", "grey")]], ws, room, gap)
    body = [columns([c[k] for k in ks] + [c["note"]], ws, room, gap) for c in cells]
    def table(n, has, block):
        """The table with n lines besides the block of the expanded row, or with the lines that fit in its place when there is none."""
        slots = n + block + (n < total); n = n if run is not None else min(total, n + block); first = max(0, min(at - n // 2, total - n)); o = []
        for i in range(first, first + n):
            o.append(boxed(body[i], tint if i == run else ""))
            if i == run: o += [boxed([("│", hue), (" " * (room - 2), ""), ("│", hue)], tint)] * has("connector") + [boxed(expanded(detail()), tint)] + [boxed([])] * (has("table spacing") and total > 1)
        above, below = first, total - first - n; many = f"... {above + below} more line{'s' if above + below > 1 else ''}"
        if above + below: o.append(boxed([(many + (f": {above} above, {below} below" if above and below else " above" if above else ""), "grey")]))
        o += [boxed([])] * (slots - len(o)) if total else [boxed(none)]; inset = [boxed([])] * has("table spacing")
        return [edge("╭", "╮")] + ([boxed(labels), edge("├", "┤")] if has("labels") else []) + inset + o + inset + [edge("╰", "╯")]

    # STATUS: what is true now. INFO: what the figures are and are not.
    event_ = re.fullmatch(r"last event (\S+)(?:  ·  (LIVE\??) \((.*)\))?", last); session = IN_SESSION.fullmatch(now_) if title == "IN SESSION" else None
    if alive: status = [[("● ", "cyan"), ((event_ and event_[2]) or "LIVE", "CYAN")] + ([("  " + event_[3], "grey")] if event_ and event_[3] else [])]
    else: word = re.match(r"DONE|STALE|", now_).group(); plain_st = {"AMBER": "amber", "b": ""}.get(now_st, now_st); status = [[("● ", plain_st)] + ([(word, now_st)] if word else []) + [(now_[len(word):], plain_st)]]
    seen = [[("last event ", "grey"), (event_[1], "b")]] if event_ and not now_.endswith(f"({event_[1]})") else []
    can_ask = any(k == "k" and on for k, _, on in v.get("keys", []))
    news = [[(wait[1], "amber")]] if wait and wait[1] else [[("k", "b"), (" asks the other program to finish", "grey")]] if wait and can_ask else []
    if session:
        line, miner, *t, rest = session.groups(); says = lambda all_: [[(line, "b"), (" in session on ", "grey"), (miner, ""), (": ", "grey"), (f"{t[0]}:{t[1]}", "b"), (f" of {t[2]}:{t[3]}" + (rest if all_ and len(now_) + 2 <= W else ""), "grey")]]
    elif title == "WAITING" and run is not None or not alive: says = lambda all_: []       # the detail line or the first row says it
    else: word = "" if now_.startswith(title.lower()) else title.lower() + ": "; says = lambda all_: [[(word, "grey"), (now_, "")]]
    counts = [p for i, (c, k) in enumerate(v["counts"]) for p in ((", " if i else "", "grey"), (shown(c), STATE[k].lower() or "grey"))]
    # On the first row if there is room, else on one or two of their own. During a run the room is for the longest numbers and for
    # settled, in session and queued, whatever there is now: so the panels don't move when a session opens or ends.
    digits = len(str(total)); ks = {k for _, k in v["counts"]} | {"settled", "in session", "not run"}
    needs = max(size(counts), sum(digits + 3 + len(shown(k)) for k in ks) - 2) if alive else size(counts); lead = len(v["progress"].lstrip("0123456789")) + digits
    first = [(re.sub(r" \(([\d:]+)\)$", r" \1", t), st) for t, st in status[0]]; joins = size(first) + lead - len("runnable ") + needs + 10 <= W
    if joins: status, counts = [joined([first, [(v["progress"].replace("runnable ", ""), "")], counts], ("  ·  ", "dot"))], []
    else: counts = [[(v["progress"], "")] + [("  ·  ", "dot")] + counts] if lead + needs + 7 <= W else [[(v["progress"], "")], counts]
    held = [r for r in rows if r["state"] == "HELD"]
    if held:                                               # what is at risk and what to do, whatever the table has room for
        amount = sum(float(r["max"]) for r in held if r["max"] != "–"); risk = f"up to {amount:.1f} FLOP at risk: " if amount else ""
        long = f": {len(held)} line{'s' if len(held) > 1 else ''}, {risk}check the wallet's channels, then resolve"
        held = [[("HELD", "AMBER"), (long if len(long) + 6 <= W else f": {risk}check channels, resolve", "amber")]]
    skips = next((ps for ps in facts if ps[0][0] == "HELD"), None)
    if skips:                                              # after the run view() names the held lines: said once, with what is at risk
        facts.remove(skips); more = [((risk or "outcome unknown: ") + "check the wallet's channels", "amber")]; long = skips + [("  ·  ", "dot")] + more
        held = [long] if size(long) + 2 <= W else [skips, more]
    def refunded(full):
        ps = [[(f"{x[0]:.1f} FLOP {says} ({x[1]} {what}{'s' * (x[1] > 1)})", st)] for x, says, what, st in zip(v["refunds"], ("to claim", "came back"), ("line", "session"), ("amber", "grey")) if x and (full or st == "amber")]
        return [[("REFUNDS", "b"), (": ", "grey")] + joined(ps, ("  ·  ", "dot"))] if ps else []
    fixed = [ps for ps, standing in v["info"] if standing]
    if alive and not dry and v["max_fee"]: fixed.insert(-1, [(f"FEE waits while the multiplier is above {v['max_fee']:g}x.", "grey")])
    if v["pick"]: fixed.insert(2, [v["pick"]])
    if alive and not dry: fixed.insert(-1, [("One step: open, serve, settle. No progress shows until the CLI exits.", "grey")])
    def state(has):                                        # (under() adds the row that a wait doesn't need here, so the panels keep their size)
        return [status[0]] + [bullet(ps) for ps in seen * has("facts") + says(not has("notes")) + news + counts * has("counts") + held + refunded(has("notes")) * has("facts") + facts * has("facts")]

    def event(x):                                          # what happened, then the figures, or the error code and the CLI's words
        what, sign, rest = re.match(r"(.*?)(?:([,:]) (.*))?$", x, re.S).groups()
        if sign != ":": return what, [(rest, "grey")] if rest else []
        code, words_ = re.match(r"(?:([A-Z]+(?:_[A-Z0-9]+)+)(?:: |$))?(.*)", rest, re.S).groups()
        return what, ([(code, "RED")] if code else []) + ([("  " if code else "", ""), (words_, "quote")] if words_ else [])
    def quoted(ps, w):                                     # the CLI's words keep both quotation marks when they are cut
        return [((f'"{t}"' if len(t) + 2 <= w - size(ps[:-1]) else f'"{t[:max(0, w - size(ps[:-1]) - 3)]}…"'), "grey") if st == "quote" else (t, st) for t, st in ps]
    happened = [event(x) for _, _, x in v["log"]]; lw = min(18, max([0] + [len(l) for _, l, _ in v["log"]])); ew = 30 if W >= 100 else 24; dw = max(1, W - 14 - lw - ew)
    log_ = [columns([[(c, "grey")], [(l, "b")], [(what, "")]] + [quoted(ps, dw)], [8, lw, ew, dw], W, 2) for (c, l, _), (what, ps) in zip(v["log"], happened)]
    tally = [(m, re.findall(r"(\d+) (\D+?)(?= \d|$)", d)) for m, d in v["miners"]]
    if v.get("log_cleared"): log_.append([(v["log_cleared"] + "  log cleared on this screen; the ledger keeps every entry", "grey")])
    quiet = none if title == "NO RUN STATUS" else [(f"nothing in this run{' yet' * alive}", "grey")]; log_ = log_ or [quiet]
    def tallied(m, d):                                     # fixed columns: 2 for a count, 12 for a state; a pair that doesn't fit is left out
        o = [(f"{m:<8}", "")]
        for i, (k, w) in enumerate(d):
            ps = [(" " * (8 + 20 * i + 3 - size(o)) + f"{k:>2}   ", ""), (w, STATE.get(w, "").lower())]
            if i and size(o + ps) > W: break
            o += ps
        return o
    each = [tallied(m, d) for m, d in tally] or [quiet]
    one = [joined([[(m + " ", "")] + joined([[(k + " ", ""), (w, STATE.get(w, "").lower())] for k, w in d], (" ", "")) for m, d in tally], ("   ", ""))] if len(tally) > 1 else each
    def footer(log_shown):
        ks = [(*v["key"], True)] + [k for k in v.get("keys", []) if k[0] != "c" or log_shown]
        for short in (False, True):                        # a narrow terminal gets the first word of each
            ps = [p for k, what, _ in ks for p in (("   ", ""), (f" {k} ", "chip"), (" " + (what.split()[0] if short else what), "grey"))][1:]
            if size(ps) <= W: break
        return ps

    def above(has): return head + [[("─" * W, BORDER)]] * has("first rule") + [[]] * has("spacing") + (figures if has("figures") else []) + [[]] * gaps(has)
    def gaps(has): return has("spacing") * (1 + has("wide spacing"))
    def under(has, measure=False):
        """Everything under the table. measure: with the rows that a short LOG, a wait or a young ledger leaves out, so what is above stays in place."""
        g = [[]] * gaps(has); full = 5 if has("long LOG") else 3; o = g + [rule("STATUS", "this run")] * has("STATUS rule") + state(has) + [[]] * (measure and title == "WAITING" and not news)
        if has("RECENT MINERS"): o += g + [rule("RECENT MINERS", "one session at a time, not parallel lanes")] + (each if has("a row per miner") else one)
        if has("LOG"): o += g + [[]] * has("second row above LOG") + [rule("LOG", "from the ledger")] + log_[:full] + [[]] * (full - len(log_) if measure else 0)
        info = [bullet([(t, "")]) for t in v["insights"]] + [bullet(ps) for ps in fixed] * has("notes")
        if measure and alive and not dry: info += [[]] * (3 - len(v["insights"]))       # the first sessions bring these, one by one
        if has("INFO") and info: o += g + [rule("INFO")] + info
        if v["key"]: o += ([[], [("─" * W, BORDER)]] if has("last rule") else []) + [[], []] * has("spacing") + [footer(has("LOG"))]
        return o
    n = min(total, 40); free = 1
    for taken in range(len(GIVES) + 1):
        has = lambda x, gone=frozenset(GIVES[:taken]): x not in gone
        block = has("connector") + 1 + (has("table spacing") and total > 1) if run is not None or alive and not dry else 0
        if not height: break
        fits = height - len(above(has)) - len(under(has, True)) - len(table(0, has, 0)) + (total > 0)       # table(0, ..) has a "more lines" row
        free = fits - total - block; n = total if free >= 0 else fits - block - 1
        if n >= min(total, LINES_KEPT[taken]) and (free or high is head or taken > 2): break       # no row free for the tall name: an empty one (the first three of GIVES)
    return [crop(ps, W) for ps in (high if free > 0 else head) + above(has)[1:] + table(max(min(1, total), n), has, block) + under(has)]

ASCII = str.maketrans({"─": "-", "■": "#", "□": ".", "–": "-", "•": "*", "·": "|", "…": "~",
                       "│": "|", "╭": "+", "╮": "+", "╰": "+", "╯": "+", "├": "+", "┤": "+", "└": "+", "┘": "+", "●": "*"})
SGR = {"b": "1", "white": "39", "grey": "2", "dot": "2", "cyan": "36", "CYAN": "1;36", "amber": "33", "AMBER": "1;33", "red": "31", "RED": "1;31",
       "tile": "2", "link": "1;4;36", "chip": "7", "badge": "30;42", "warn": "30;43"}
def plain(v, width=100, height=None, color=False):
    """The same screen as ASCII lines; with color, SGR styles only repeat what the words already say."""
    out = []
    for ps in screen(v, width - 1, height, art=False):
        while ps and not ps[-1][0].strip() and ps[-1][1] not in ("badge", "chip"): ps = ps[:-1]
        out.append("".join(f"\x1b[{SGR[s.split('@')[0]]}m{t.translate(ASCII)}\x1b[0m" if color and s.split("@")[0] else t.translate(ASCII) for t, s in ps).rstrip())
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

def links_ok():
    """Whether this terminal is known to open links (OSC 8). Not behind tmux or screen, which may drop them. FORCE_HYPERLINK=1 or 0 decides."""
    e = lambda k: os.environ.get(k, "")
    if e("FORCE_HYPERLINK"): return e("FORCE_HYPERLINK") != "0"
    if e("TMUX") or e("STY") or e("TERM").startswith(("tmux", "screen")): return False
    return (e("TERM_PROGRAM") in ("iTerm.app", "WezTerm", "vscode", "ghostty", "zed", "WarpTerminal") or e("TERM") in ("alacritty", "xterm-kitty", "xterm-ghostty")
            or bool(e("WT_SESSION")) or e("VTE_VERSION").isdigit() and int(e("VTE_VERSION")) > 5000)      # VTE: GNOME Terminal and others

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
    utf = "utf" in (sys.stdout.encoding or "").lower(); ui = rich_ui() if utf and not plain_only else None; tall = color_ok() and utf
    def drawn(draw):
        try: s = snapshot(path); keys.seen = s["attempts"]; out = draw(view(s, mode, keys))
        except Exception: _drawn["ok"] = False; raise
        _drawn["ok"] = True; return out
    if ui: shown = ui.live(lambda w, h: drawn(lambda v: screen(v, w - 1, h - 1, links=links_ok(), tall=tall)), mode); keys.draw = shown.refresh; return shown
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

def number(kind, least, above=False):
    """A number option: refused at the start if it is not a number, not finite or too small (NaN would switch a limit off)."""
    def read(t):
        x = kind(t)
        if not least <= x <= 10 ** 9 or above and x == least: raise argparse.ArgumentTypeError(f"{t}: it must be {'more than' if above else 'at least'} {least}, and 10^9 at most")
        return x
    read.__name__ = "number" if kind is float else "whole number"; return read
COUNT, ONE, AMOUNT, TIME = number(int, 0), number(int, 1), number(float, 0, above=True), number(float, 0)

def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", default="floponce.db"); sp = ap.add_subparsers(dest="cmd", required=True)
    r = sp.add_parser("run"); r.add_argument("jobs")
    r.add_argument("--keystore", required=True, help="your FLOP testnet wallet (Polkadot JSON keystore)")
    r.add_argument("--password-env", help="environment variable holding the keystore password")
    r.add_argument("--model", default="qwen/qwen3-14b"); r.add_argument("--max-flop", type=AMOUNT, default=2.0, help="highest offer minimum you will pay")
    r.add_argument("--max-tokens", type=ONE, default=1200); r.add_argument("--duration", type=ONE, default=1200, help="channel lifetime, s (the chain counts it in blocks, one per s)")
    r.add_argument("--cap", type=COUNT, default=20, help="opened sessions in this ledger, ever"); r.add_argument("--tries", type=COUNT, default=3)
    r.add_argument("--per-miner", type=COUNT, default=3, help="opened sessions per miner in this ledger")
    r.add_argument("--min-pool", type=COUNT, default=3, help="wait until this many eligible offers exist")
    r.add_argument("--indexer", action="append"); r.add_argument("--exclude", action="append", help="file of miner addresses never to pay")
    r.add_argument("--pick", choices=("random", "fast"), default="random", help="fast: prefer miners that settled fast lately, by the explorer's public data")
    r.add_argument("--max-gn", type=ONE, default=240000); r.add_argument("--ratio", type=AMOUNT, default=4.0, help="prompt <= ratio x answer")
    r.add_argument("--min-chars", type=COUNT, default=300); r.add_argument("--gap", type=TIME, default=5)
    r.add_argument("--wait", type=COUNT, default=120); r.add_argument("--max-waits", type=COUNT, default=30)
    r.add_argument("--max-misses", type=COUNT, default=20, help="stop the run after this many refused opens (nothing opened); 3 that the chain refused, each at the cost of its fee, stop it sooner")
    r.add_argument("--registry", help="shared SQLite work registry: lines with a 'key' are paid once across ledgers and tools")
    r.add_argument("--wallet-lock", metavar="DIR", help="share the wallet with other tools: wait while this folder exists (up to "
                   "--wait x --max-waits s), then hold it during the run")
    r.add_argument("--wallet-stop-file", metavar="FILE", help="with --wallet-lock and --live: while the run waits for the wallet, the key k "
                   "creates this file to ask the other program to finish; that program must watch for it, and remove it when it starts again")
    r.add_argument("--rpc", default=DEFAULT_RPC, help="HTTPS RPC used to read the fee multiplier before each open")
    r.add_argument("--max-fee-multiplier", type=AMOUNT, default=CLI_FEE, help="wait while the chain fee multiplier is above this (the official CLI opens nothing above 50x, whatever you set here)")
    r.add_argument("--no-explorer", action="store_true", help=f"don't ask {EXPLORER.split('//')[1]} for the channel of the session that runs (the live "
                   "view's link to its page; the first question names the miner, not your wallet, and later ones name the channel, which the chain links "
                   "to your wallet); `check` always asks")
    r.add_argument("--cli", help="CLI command instead of npx (tests)"); r.add_argument("--dry-run", action="store_true")
    r.add_argument("--live", action="store_true", help="in a terminal, show the run in the read-only live view; only what it doesn't show is printed")
    r.add_argument("--plain", action="store_true", help="with --live: the built-in view even if Rich is installed")
    m = sp.add_parser("miners", help="free: how fast the miners on offer settled lately, from public data")
    m.add_argument("--model", default="qwen/qwen3-14b"); m.add_argument("--max-flop", type=AMOUNT, default=2.0, help="highest offer minimum"); m.add_argument("--duration", type=ONE, default=1200)
    m.add_argument("--indexer", action="append"); m.add_argument("--exclude", action="append", help="file of miner addresses to leave out")
    sp.add_parser("status")
    k = sp.add_parser("check", help="free: ask the chain how the held lines ended; paid ones are done, refunded ones may run again")
    k.add_argument("--registry", help="the work registry of the run, so that its keys follow")
    w = sp.add_parser("watch", help="read-only live view of a ledger; no network, spends nothing")
    w.add_argument("--db", default=argparse.SUPPRESS, help="ledger to watch (default floponce.db)")
    w.add_argument("--plain", action="store_true", help="the built-in view even if Rich is installed")
    w.add_argument("--once", action="store_true", help="print one snapshot and exit (also the default without a terminal)")
    s = sp.add_parser("resolve"); s.add_argument("line"); g = s.add_mutually_exclusive_group(required=True)
    g.add_argument("--settled", action="store_true"); g.add_argument("--retry", action="store_true"); s.add_argument("--registry")
    for name in ("render", "export"):
        x = sp.add_parser(name); x.add_argument("--out", required=True); x.add_argument("--jobs")
        x.add_argument("--ratio", type=AMOUNT, default=4.0); x.add_argument("--min-chars", type=COUNT, default=300)
        x.add_argument("--title", default="floponce results")
    argv = sys.argv[1:]                                    # bare `floponce [--db X]`: the view, only in a terminal on an existing ledger
    if not argv or (len(argv) == 2 and argv[0] == "--db") or (len(argv) == 1 and argv[0].startswith("--db=")):
        path = argv[1] if len(argv) == 2 else argv[0][5:] if argv else "floponce.db"
        if sys.stdout.isatty() and os.path.isfile(path): return cmd_watch(argparse.Namespace(db=path, plain=False, once=False))
    a = ap.parse_args()                                    # otherwise: usage on stderr, exit 2, no file created
    return {"run": cmd_run, "miners": cmd_miners, "status": cmd_status, "check": cmd_check, "resolve": cmd_resolve, "render": cmd_render, "export": cmd_export, "watch": cmd_watch}[a.cmd](a)

if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"): sys.stdout.reconfigure(errors="replace")        # an id that the terminal can't print never stops a run
    try: sys.exit(main())
    except KeyboardInterrupt as e:                         # a normal way to stop: one line, no traceback
        print(f"floponce: {e or 'interrupted (Ctrl-C)'}", file=sys.stderr); sys.exit(130)
    except (OSError, sqlite3.Error) as e: sys.exit(f"floponce: {e}")
