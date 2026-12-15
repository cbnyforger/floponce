#!/usr/bin/env python3
"""Build a floponce job file: one summary request per recent GitHub issue (public text only).

    python3 examples/github_digest.py --repo flop-labs/network --n 15 --skip-author yourlogin > digest.jsonl

Needs the GitHub CLI (`gh`). The asked length scales with the thread (about one word per 12 characters, 150-600 words),
so the prompt stays within 4x the answer without padding short threads. Threads under 800 characters are skipped.
"""
import argparse, json, subprocess

ASK = ("Below is a public GitHub issue thread. Write a digest entry for readers who have not read it: 1) one sentence on what "
       "the issue is about; 2) the key facts and numbers reported, as 3-6 bullets; 3) what is asked and whether maintainers have "
       "replied; 4) who it affects and what they can do now. Use only the thread and do not pad a short one: about {w} words.")

def thread(repo, n):
    j = json.loads(subprocess.run(["gh", "issue", "view", str(n), "--repo", repo, "--json", "title,body,comments,url"],
                                  capture_output=True, text=True, check=True).stdout)
    t = f"# {j['title']}\n\n{j.get('body') or ''}\n" + "".join(
        f"\n--- comment by {(x.get('author') or {}).get('login', '?')}:\n{x.get('body') or ''}\n" for x in j.get("comments") or [])
    return j, t

def main():
    ap = argparse.ArgumentParser(); ap.add_argument("--repo", required=True); ap.add_argument("--n", type=int, default=15)
    ap.add_argument("--skip-author", action="append", default=[], help="skip issues by this login, and threads that mention it")
    ap.add_argument("--max-chars", type=int, default=11880, help="thread cut (3,600 tokens at 3.3 chars/token)")
    a = ap.parse_args(); skip = [s.lower() for s in a.skip_author]
    iss = json.loads(subprocess.run(["gh", "issue", "list", "--repo", a.repo, "--state", "all", "--limit", "60", "--json", "number,author"],
                                    capture_output=True, text=True, check=True).stdout)
    out = 0
    for i in sorted(iss, key=lambda i: -i["number"]):
        if (i.get("author") or {}).get("login", "").lower() in skip: continue
        j, t = thread(a.repo, i["number"])
        if len(t) < 800 or any(s in t.lower() for s in skip): continue
        t = t[: a.max_chars]; w = int(max(150, min(600, round(len(t) / 12, -1))))
        print(json.dumps(dict(id=f"issue-{i['number']}", key=f"gh:{a.repo}#{i['number']}", title=f"#{i['number']}: {j['title']}", url=j["url"],
                              prompt=f"{ASK.format(w=w)}\n\n<thread>\n{t}\n</thread>")))
        out += 1
        if out >= a.n: break

if __name__ == "__main__":
    main()
