#!/usr/bin/env python3
"""floponce: run a JSONL file of requests on the FLOP testnet, one paid direct session per line, each line paid once.

    floponce.py run jobs.jsonl --keystore wallet.json [--password-env FLOP_PW] [options]
    floponce.py status [--db floponce.db]
    floponce.py render --out results.md      # accepted replies as a markdown page
    floponce.py export --out results.jsonl   # every line with its outcome
    floponce.py resolve <line-id> --settled | --retry   # after you checked an 'unknown' channel yourself

Every session goes through the official FLOP CLI (`npx @flop-labs/cli session run --via offer`), paid from YOUR wallet,
at the matching signed offer's minimum escrow. The ledger (SQLite) is written before each open, so a crash or a restart
can never open a line twice: a line with a settled session is done, a line whose outcome is unknown waits for you.
Python 3.10+, standard library only; Node.js >= 22 for the CLI.
"""
import argparse, fcntl, json, math, os, random, re, sqlite3, subprocess, sys, time, urllib.request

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
def log(*a): print(time.strftime("%H:%M:%S"), *a, flush=True)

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
def run_session(a, o, prompt, max_tokens):
    cmd = (a.cli.split() if a.cli else ["npx", "-y", f"@flop-labs/cli@{CLI_VERSION}"]) + \
          ["--network", "testnet", "--keystore", a.keystore] + (["--password-env", a.password_env] if a.password_env else []) + \
          ["session", "run", "--miner", o["miner"], "--model", o["model"], "--prompt", prompt, "--max-flop", f"{o['escrow']:g}",
           "--max-tokens", str(max_tokens), "--max-duration", str(a.duration), "--via", "offer", "--indexer", o["indexer"],
           "--endpoint", o["endpoint"], "--json"]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=a.duration + 600, stdin=subprocess.DEVNULL)
        out, rc = (p.stdout or "") + "\n" + (p.stderr or ""), p.returncode
    except subprocess.TimeoutExpired as e:
        return dict(state="unknown", detail=f"CLI still running after {a.duration + 600} s (killed): check the wallet's channels")
    j = {}
    m = re.search(r"(?ms)^\{.*\}", p.stdout or "")
    if m:
        try: j = json.loads(m.group(0))
        except Exception: pass
    ch = j.get("channel")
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

def cmd_run(a):
    jobs = load_jobs(a.jobs); c = db(a.db)
    lockf = open(a.db + ".lock", "w")                      # one run per ledger: a second process could pass the same checks
    try: fcntl.flock(lockf, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError: sys.exit(f"another floponce run holds {a.db}.lock; wait for it or use another --db")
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
    def stop(msg): log(msg); st["stop"] = msg
    try:
        for j in todo:
            note(c, phase="between", line=j["id"], miner=None, escrow=None, note=None)
            while True:
                state, rows = line_state(c, j["id"])
                if state != "open":
                    msg = 'done' if state == 'done' else 'held (outcome unknown; see status)'
                    log(f"{j['id']}: {msg}"); note(c, note=msg); break
                tries = sum(1 for r in rows if r[0] not in ("noffer",))
                if tries >= a.tries: log(f"{j['id']}: {tries} tries used, giving up"); note(c, note=f"{tries} tries used, giving up"); break
                if opened() >= a.cap: stop(f"cap of {a.cap} opened sessions reached"); return
                tried = {r[1] for r in rows if r[0] != "noffer"}      # a miner where nothing opened may be tried again
                note(c, phase="reading_offers", note="reading signed offers")
                pool = [o for o in offers(a.indexer or DEFAULT_INDEXERS, a.model, a.max_flop, a.duration)
                        if o["miner"] not in exclude and o["miner"] not in tried and per_miner(o["miner"]) < a.per_miner]
                note(c, pool=len(pool))
                if len(pool) < a.min_pool:
                    misses += 1
                    if misses > a.max_waits: stop(f"fewer than {a.min_pool} eligible offers {misses} times: stopping"); return
                    log(f"{len(pool)} eligible offers (< {a.min_pool}); waiting {a.wait} s")
                    note(c, phase="waiting_pool", note=f"{len(pool)} eligible offers (< {a.min_pool}); next check in {a.wait} s")
                    time.sleep(a.wait); continue
                if not a.dry_run: note(c, note="reading the chain fee multiplier")
                fm = None if a.dry_run else fee_multiplier(a.rpc)
                if fm is not None: note(c, fee=fm)
                if fm is not None and fm > a.max_fee_multiplier:      # the CLI refuses the open above its ceiling (50x by default)
                    misses += 1
                    if misses > a.max_waits: stop(f"fee multiplier {fm:.1f}x above {a.max_fee_multiplier:g}x {misses} times: stopping"); return
                    log(f"fee multiplier {fm:.1f}x > {a.max_fee_multiplier:g}x; waiting {a.wait} s")
                    note(c, phase="waiting_fee", note=f"fee multiplier {fm:.1f}x > {a.max_fee_multiplier:g}x; next check in {a.wait} s")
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
                except BaseException:                              # no session was started: undo, and free the key this run just claimed
                    try: c.execute("ROLLBACK")
                    except sqlite3.Error: pass
                    if claimed: settle_key(reg, j["key"], "failed")
                    raise
                st["line"] = j["id"]
                log(f"{j['id']} -> {o['miner'][:8]} {o['model']} escrow {o['escrow']:g} FLOP")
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
                log(f"{j['id']}: {r['state']} {r.get('detail', '')[:120]}")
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
        raise
    finally:
        note(c, phase="stopped", stop_reason=st["stop"])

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
    r.add_argument("--rpc", default=DEFAULT_RPC, help="HTTPS RPC used to read the fee multiplier before each open")
    r.add_argument("--max-fee-multiplier", type=float, default=50, help="wait while the chain fee multiplier is above this (the CLI's own ceiling is 50x)")
    r.add_argument("--cli", help="CLI command instead of npx (tests)"); r.add_argument("--dry-run", action="store_true")
    sp.add_parser("status")
    s = sp.add_parser("resolve"); s.add_argument("line"); g = s.add_mutually_exclusive_group(required=True)
    g.add_argument("--settled", action="store_true"); g.add_argument("--retry", action="store_true"); s.add_argument("--registry")
    for name in ("render", "export"):
        x = sp.add_parser(name); x.add_argument("--out", required=True); x.add_argument("--jobs")
        x.add_argument("--ratio", type=float, default=4.0); x.add_argument("--min-chars", type=int, default=300)
        x.add_argument("--title", default="floponce results")
    a = ap.parse_args()
    {"run": cmd_run, "status": cmd_status, "resolve": cmd_resolve, "render": cmd_render, "export": cmd_export}[a.cmd](a)

if __name__ == "__main__":
    main()
