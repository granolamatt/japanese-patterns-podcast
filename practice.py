#!/usr/bin/env python3
"""Practice state for the /practice chat tutor, and the bridge to the podcast.

The chat (Claude Code skill .claude/skills/practice) calls this script to read what the learner
knows and to record every answer. The morning podcast run reads practice.json to decide whether
the episode adds a new pattern or reviews, and which sentences/words to drill.

  practice.py status                  everything the tutor needs, as JSON
  practice.py episode N               one episode's dialogue + examples (material for exercises)
  practice.py record KIND ID GRADE    KIND = pattern|word, GRADE = good|hard|miss  [--note "..."]
  practice.py introduce [--force]     the next syllabus pattern was taught in chat -> next episode uses it
  practice.py plan < plan.json        what the next episode should drill (sentences, topic, words)
  practice.py end --summary "..."     close the session
  practice.py sync-pull / sync-push   git sync when the chat runs on another machine (e.g. a Chromebook)

Spaced repetition is SM-2 (as in m98/fluent): good=5, hard=3, miss=1.
Standard library only.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
# practice.json lives in its own PRIVATE git repo (config.env: practice_repo), cloned here.
# It can hold personal things the learner typed, so it never goes in the public project repo.
STATE_DIR = ROOT / "practice-state"
PRACTICE_FILE = STATE_DIR / "practice.json"
PROGRESS_FILE = ROOT / "progress.json"
SYLLABUS_FILE = ROOT / "syllabus.json"

GRADES = {"good": 5, "hard": 3, "miss": 1}
CATCH_UP_DEFAULT = 6        # review-only episodes before the next new pattern (set once, on first use)
GATE_PATTERNS = 2           # the newest N patterns must be solid before a new one is introduced
GATE_MIN_ATTEMPTS = 4       # ...each answered at least this often in the last GATE_DAYS days
GATE_ACCURACY = 0.75        # ...with this share of good/hard answers
GATE_DAYS = 7


def today() -> str:
    return dt.date.today().isoformat()


def load(path: Path, default):
    return json.loads(path.read_text()) if path.exists() else default


def load_practice() -> dict:
    p = load(PRACTICE_FILE, None)
    if p is None:
        p = {"items": {}, "attempts": [], "sessions": [], "introduced": [],
             "review_episodes_left": CATCH_UP_DEFAULT, "next_episode": None}
    return p


def save_practice(p: dict) -> None:
    STATE_DIR.mkdir(exist_ok=True)
    tmp = PRACTICE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(p, ensure_ascii=False, indent=2))
    tmp.replace(PRACTICE_FILE)


def covered_patterns(progress: dict, syllabus: list) -> list[dict]:
    ids = [ep["pattern_id"] for ep in progress["episodes"]]
    by_id = {s["id"]: s for s in syllabus}
    seen, out = set(), []
    for i in ids:
        if i in by_id and i not in seen:
            seen.add(i)
            out.append(by_id[i])
    return out


def next_pattern(progress: dict, syllabus: list) -> dict | None:
    done = {ep["pattern_id"] for ep in progress["episodes"]}
    return next((s for s in syllabus if s["id"] not in done), None)


# ---------------------------------------------------------------- SM-2
def sm2(item: dict, q: int, day: str) -> None:
    ease = item.get("ease", 2.5)
    reps = item.get("reps", 0)
    interval = item.get("interval", 0)
    if q < 3:
        reps, interval = 0, 1
    else:
        reps += 1
        interval = 1 if reps == 1 else 3 if reps == 2 else round(interval * ease)
    ease = max(1.3, ease + 0.1 - (5 - q) * (0.08 + (5 - q) * 0.02))
    item.update(ease=round(ease, 2), reps=reps, interval=interval,
                due=(dt.date.fromisoformat(day) + dt.timedelta(days=interval)).isoformat(), last=day)


def item_key(kind: str, ident: str) -> str:
    return f"{kind}:{ident}"


def stats_for(p: dict, key: str, since: str | None = None) -> dict:
    a = [x for x in p["attempts"] if x["item"] == key and (since is None or x["date"] >= since)]
    ok = sum(1 for x in a if x["grade"] in ("good", "hard"))
    return {"attempts": len(a), "correct": ok, "accuracy": round(ok / len(a), 2) if a else None}


def gate(p: dict, progress: dict, syllabus: list) -> dict:
    """Is the learner ready for the next new pattern?"""
    cov = covered_patterns(progress, syllabus)
    newest = cov[-GATE_PATTERNS:]
    since = (dt.date.today() - dt.timedelta(days=GATE_DAYS)).isoformat()
    checks = []
    for s in newest:
        st = stats_for(p, item_key("pattern", s["id"]), since)
        ok = st["attempts"] >= GATE_MIN_ATTEMPTS and (st["accuracy"] or 0) >= GATE_ACCURACY
        checks.append({"pattern_id": s["id"], "pattern": s["pattern"], **st, "solid": ok})
    nxt = next_pattern(progress, syllabus)
    queued = nxt is not None and nxt["id"] in p["introduced"]
    return {"ready": all(c["solid"] for c in checks) and not queued, "checks": checks,
            "rule": (f"each of the newest {GATE_PATTERNS} patterns: >= {GATE_MIN_ATTEMPTS} answers in the last "
                     f"{GATE_DAYS} days, >= {int(GATE_ACCURACY * 100)}% good/hard"),
            "next_pattern_already_introduced": queued}


# ---------------------------------------------------------------- commands
def episode_material(progress: dict, number: int) -> dict | None:
    ep = next((e for e in progress["episodes"] if e["number"] == number), None)
    if not ep:
        return None
    d = load(ROOT / ep["data_file"], None)
    if not d:
        return None

    def sent(words):
        return {"jp": "".join(w["jp"] for w in words),
                "kana": "".join(w["kana"] for w in words),
                "words": [f"{w['jp']}({w['kana']})={w['en']} [{w['role']}]" for w in words if w["role"] != "punct"]}

    return {"number": ep["number"], "date": ep["date"], "topic": ep["topic"], "pattern": ep["pattern"],
            "title": ep["title"],
            "lines": [{"speaker": l["speaker"], **sent(l["words"]), "en": l["en"], "literal": l["literal"]}
                      for l in d["lines"]],
            "examples": [{**sent(x["words"]), "en": x["en"]} for x in d["examples"]]}


def cmd_status(_args) -> None:
    p = load_practice()
    progress = load(PROGRESS_FILE, {"episodes": [], "vocab": {}})
    syllabus = load(SYLLABUS_FILE, [])
    day = today()
    cov = covered_patterns(progress, syllabus)
    nxt = next_pattern(progress, syllabus)

    def item_view(key):
        it = p["items"].get(key, {})
        kind, ident = key.split(":", 1)
        return {"item": key, "due": it.get("due", "new"), "ease": it.get("ease"), **stats_for(p, key)}

    keys = [item_key("pattern", s["id"]) for s in cov] + [item_key("word", w) for w in progress["vocab"]]
    due = [k for k in keys if p["items"].get(k, {}).get("due", day) <= day]
    # never-practiced items count as due; show patterns first, newest first
    due.sort(key=lambda k: (not k.startswith("pattern:"), p["items"].get(k, {}).get("due", ""),
                            -keys.index(k)))
    weak = sorted((k for k in keys if stats_for(p, k)["attempts"] >= 2 and (stats_for(p, k)["accuracy"] or 0) < 0.7),
                  key=lambda k: stats_for(p, k)["accuracy"])
    last_eps = progress["episodes"][-3:]
    out = {
        "today": day,
        "episodes_so_far": len(progress["episodes"]),
        "patterns_known": [{"id": s["id"], "pattern": s["pattern"], "name": s["name"], "formula": s["formula"],
                            "english": s.get("english", ""), **stats_for(p, item_key("pattern", s["id"]))}
                           for s in cov],
        "vocab_known": {jp: f"{v['kana']} = {v['en']} ({v['role']})" for jp, v in progress["vocab"].items()},
        "next_pattern": nxt and {k: nxt.get(k) for k in ("id", "pattern", "name", "formula", "romaji", "english",
                                                         "example_jp", "example_en", "level")},
        "next_pattern_introduced": bool(nxt and nxt["id"] in p["introduced"]),
        "gate": gate(p, progress, syllabus),
        "catch_up_review_episodes_left": p.get("review_episodes_left", 0),
        "due_now": [item_view(k) for k in due[:20]],
        "due_count": len(due),
        "weak": [item_view(k) for k in weak[:10]],
        "recent_episodes": [{"number": e["number"], "date": e["date"], "pattern": e["pattern"], "topic": e["topic"],
                             "title": e["title"]} for e in last_eps],
        "latest_episode_material": episode_material(progress, last_eps[-1]["number"]) if last_eps else None,
        "pending_plan_for_next_episode": p.get("next_episode"),
        "last_sessions": p["sessions"][-3:],
        "answers_today": sum(1 for x in p["attempts"] if x["date"] == day),
    }
    print(json.dumps(out, ensure_ascii=False, indent=1))


def cmd_episode(args) -> None:
    progress = load(PROGRESS_FILE, {"episodes": []})
    m = episode_material(progress, args.number)
    if not m:
        sys.exit(f"no episode {args.number}")
    print(json.dumps(m, ensure_ascii=False, indent=1))


def cmd_record(args) -> None:
    if args.grade not in GRADES:
        sys.exit(f"grade must be one of {list(GRADES)}")
    if args.kind not in ("pattern", "word"):
        sys.exit("kind must be pattern or word")
    progress = load(PROGRESS_FILE, {"episodes": [], "vocab": {}})
    syllabus = load(SYLLABUS_FILE, [])
    valid = ({s["id"] for s in syllabus} if args.kind == "pattern" else set(progress["vocab"]))
    if args.id not in valid:
        sys.exit(f"unknown {args.kind} {args.id!r} (patterns use the syllabus id, words the jp spelling from status)")
    p = load_practice()
    day, key = today(), item_key(args.kind, args.id)
    sm2(p["items"].setdefault(key, {}), GRADES[args.grade], day)
    p["attempts"].append({"date": day, "item": key, "grade": args.grade,
                          **({"note": args.note} if args.note else {})})
    save_practice(p)
    it = p["items"][key]
    print(json.dumps({"recorded": key, "grade": args.grade, "next_due": it["due"], **stats_for(p, key)},
                     ensure_ascii=False))


def cmd_introduce(args) -> None:
    p = load_practice()
    progress = load(PROGRESS_FILE, {"episodes": []})
    syllabus = load(SYLLABUS_FILE, [])
    nxt = next_pattern(progress, syllabus)
    if not nxt:
        sys.exit("syllabus finished")
    g = gate(p, progress, syllabus)
    if g["next_pattern_already_introduced"]:
        sys.exit(f"{nxt['pattern']} is already queued for the next episode")
    if not g["ready"] and not args.force:
        print(json.dumps({"refused": "not ready yet", **g}, ensure_ascii=False, indent=1))
        sys.exit(1)
    p["introduced"].append(nxt["id"])
    p["review_episodes_left"] = 0  # learner proved ready: catch-up is over
    save_practice(p)
    print(json.dumps({"introduced": nxt["id"], "pattern": nxt["pattern"],
                      "effect": "the next podcast episode is built around this pattern"}, ensure_ascii=False))


def cmd_plan(_args) -> None:
    try:
        plan = json.load(sys.stdin)
    except json.JSONDecodeError as e:
        sys.exit(f"plan must be JSON on stdin: {e}")
    sentences = plan.get("sentences", [])
    if not isinstance(sentences, list) or not all(isinstance(s, dict) and s.get("jp") and s.get("en")
                                                  for s in sentences):
        sys.exit('"sentences" must be a list of {"jp": ..., "en": ...}')
    p = load_practice()
    p["next_episode"] = {"made": today(), "topic": plan.get("topic") or None,
                         "sentences": sentences[:8], "focus_words": plan.get("focus_words", [])[:10],
                         "focus_patterns": plan.get("focus_patterns", [])[:4], "notes": plan.get("notes", "")}
    save_practice(p)
    print(json.dumps({"saved_plan": p["next_episode"]}, ensure_ascii=False, indent=1))


def cmd_end(args) -> None:
    p = load_practice()
    day = today()
    todays = [x for x in p["attempts"] if x["date"] == day]
    ok = sum(1 for x in todays if x["grade"] in ("good", "hard"))
    p["sessions"].append({"date": day, "answers": len(todays), "correct": ok, "summary": args.summary})
    save_practice(p)
    print(json.dumps(p["sessions"][-1], ensure_ascii=False))


# ---------------------------------------------------------------- git sync (chat on another machine)
def read_config() -> dict:
    cfg = {}
    for line in (ROOT / "config.env").read_text().splitlines():
        k, sep, v = line.partition("=")
        if sep and not line.lstrip().startswith("#"):
            cfg[k.strip()] = v.strip()
    return cfg


def git(*args: str, repo: Path = STATE_DIR) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)


def git_identity() -> list[str]:
    """Commit as the GitHub noreply identity in config.env, never the machine's global git identity."""
    cfg = read_config()
    return ["-c", f"user.name={cfg['git_author_name']}", "-c", f"user.email={cfg['git_author_email']}"]


def ensure_state_repo() -> None:
    """Clone the private practice repo into practice-state/ on first use (same protocol as origin)."""
    if (STATE_DIR / ".git").exists():
        return
    name = read_config().get("practice_repo")
    if not name:
        sys.exit("config.env has no practice_repo")
    origin = git("remote", "get-url", "origin", repo=ROOT).stdout.strip()
    url = f"git@github.com:{name}.git" if origin.startswith("git@") else f"https://github.com/{name}.git"
    local = PRACTICE_FILE.read_bytes() if PRACTICE_FILE.exists() else None
    if STATE_DIR.exists() and local is not None:
        PRACTICE_FILE.unlink()
    r = subprocess.run(["git", "clone", "-q", url, str(STATE_DIR)], capture_output=True, text=True)
    if r.returncode != 0:
        if local is not None:
            PRACTICE_FILE.write_bytes(local)
        sys.exit(f"could not clone the private practice repo {name}: {r.stderr.strip()}\n"
                 "This machine needs GitHub access to it (SSH key or `gh auth login`).")
    if local is not None and not PRACTICE_FILE.exists():
        PRACTICE_FILE.write_bytes(local)


def merge_practice(base: dict, upstream: dict, local: dict) -> dict:
    """Both machines changed practice.json since the last sync: keep everything from both."""
    m = dict(upstream)
    for k in ("attempts", "sessions"):  # append-only logs: upstream's, then what local added
        m[k] = upstream.get(k, []) + local.get(k, [])[len(base.get(k, [])):]
    m["introduced"] = list(dict.fromkeys(upstream.get("introduced", []) + local.get("introduced", [])))
    items = dict(upstream.get("items", {}))
    for key, it in local.get("items", {}).items():  # newest review wins
        if key not in items or it.get("last", "") >= items[key].get("last", ""):
            items[key] = it
    m["items"] = items
    m["review_episodes_left"] = min(upstream.get("review_episodes_left", 0), local.get("review_episodes_left", 0))
    # a plan made in the chat beats "cleared by the episode run"; otherwise take upstream's
    if local.get("next_episode") != base.get("next_episode"):
        m["next_episode"] = local.get("next_episode")
    return m


def pull_rebase() -> subprocess.CompletedProcess:
    """git pull --rebase, auto-merging practice.json conflicts; anything else aborts."""
    r = git("pull", "--rebase", "--autostash", "-q")
    for _ in range(20):  # one round per replayed commit
        if r.returncode == 0:
            return r
        conflicted = git("diff", "--name-only", "--diff-filter=U").stdout.split()
        if conflicted != ["practice.json"]:
            git("rebase", "--abort")
            return r
        # during a rebase: stage 2 = upstream, stage 3 = the local commit being replayed
        stage = lambda n: json.loads(git("show", f":{n}:practice.json").stdout or "{}")
        merged = merge_practice(stage(1), stage(2), stage(3))
        PRACTICE_FILE.write_text(json.dumps(merged, ensure_ascii=False, indent=2))
        git("add", "practice.json")
        r = git(*git_identity(), "-c", "core.editor=true", "rebase", "--continue")
    git("rebase", "--abort")
    return r


def commit_practice(msg: str) -> None:
    if git("status", "--porcelain", "practice.json").stdout.strip():
        git("add", "practice.json")
        r = git(*git_identity(), "commit", "-q", "-m", msg, "--", "practice.json")
        if r.returncode != 0:
            sys.exit("commit failed: " + (r.stderr.strip() or r.stdout.strip()))


def cmd_sync_pull(_args) -> None:
    """Start of a session (and of the 06:30 run): get the latest episodes/progress/practice state."""
    ensure_state_repo()
    commit_practice("Practice (not yet synced)")  # keep earlier unsynced practice on top
    r = pull_rebase()
    # latest episodes/progress from the public repo (read-only on the practice machine)
    pub = git("pull", "--ff-only", "-q", repo=ROOT)
    if pub.returncode != 0:
        print(json.dumps({"warning": "could not update episodes: " + pub.stderr.strip()[:300]}))
    if r.returncode != 0:
        sys.exit("sync-pull FAILED (offline?):\n" + (r.stderr.strip() or r.stdout.strip())
                 + "\nPractice still works; sync-push at the end retries.")
    last = git("log", "-1", "--format=%s (%cr)").stdout.strip()
    print(json.dumps({"sync": "up to date", "latest_commit": last}, ensure_ascii=False))


def cmd_sync_push(_args) -> None:
    """End of a session: send practice.json so the 06:30 run on the podcast machine uses it."""
    ensure_state_repo()
    s = (load_practice()["sessions"] or [{}])[-1]
    commit_practice(f"Practice {s.get('date', today())}: {s.get('correct', '?')}/{s.get('answers', '?')} correct")
    for _ in range(3):
        r = git("push", "-q")
        if r.returncode == 0:
            print(json.dumps({"sync": "pushed", "commit": git("log", "-1", "--format=%s").stdout.strip()},
                             ensure_ascii=False))
            return
        if pull_rebase().returncode != 0:  # the other machine pushed meanwhile
            break
    sys.exit("sync-push FAILED: everything is committed locally and goes up with the next sync.\n"
             + (r.stderr.strip() or r.stdout.strip()))


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status").set_defaults(fn=cmd_status)
    e = sub.add_parser("episode"); e.add_argument("number", type=int); e.set_defaults(fn=cmd_episode)
    r = sub.add_parser("record")
    r.add_argument("kind"); r.add_argument("id"); r.add_argument("grade"); r.add_argument("--note")
    r.set_defaults(fn=cmd_record)
    i = sub.add_parser("introduce"); i.add_argument("--force", action="store_true"); i.set_defaults(fn=cmd_introduce)
    sub.add_parser("plan").set_defaults(fn=cmd_plan)
    en = sub.add_parser("end"); en.add_argument("--summary", default=""); en.set_defaults(fn=cmd_end)
    sub.add_parser("sync-pull").set_defaults(fn=cmd_sync_pull)
    sub.add_parser("sync-push").set_defaults(fn=cmd_sync_push)
    args = ap.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()
