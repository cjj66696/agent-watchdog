"""Single-pass change detector. Python 3.11+. No scheduler, execution or network."""
import argparse
import hashlib
import json
import math
import os
import re
import sqlite3
import stat
import sys
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

KINDS = {"file", "job", "mailbox", "deadline", "reply", "schedule"}
ACTIVE = {"queued", "pending", "running", "submitted", "configuring", "completing"}
FINISHED = {"completed", "done", "succeeded", "success"}
FAILED = {"failed", "cancelled", "canceled", "timeout", "out_of_memory", "node_fail", "error"}
LIMIT = 2**22


def digest(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True).encode()).hexdigest()


def stamp(s):
    d = datetime.fromisoformat(s)
    if d.utcoffset() is None:
        raise ValueError("timezone required")
    return d


def stable(path, *, hash_only=False):
    if path.is_symlink() or not stat.S_ISREG(path.stat().st_mode):
        raise ValueError("regular file expected")
    with path.open("rb") as src:
        before = os.fstat(src.fileno())
        data = hashlib.file_digest(src, "sha256").hexdigest() if hash_only else src.read(LIMIT + 1)
    after = path.stat()
    if (before.st_ino, before.st_mtime_ns, before.st_size) != (
            after.st_ino, after.st_mtime_ns, after.st_size):
        raise OSError("unstable")
    if not hash_only and len(data) > LIMIT:
        raise ValueError("too large")
    return data, after.st_mtime


def age(w, now, when):
    if when > now.timestamp() + 300:
        raise ValueError("future sample")
    return "stale" if now.timestamp() - when >= w.get("stale_s", math.inf) else "fresh"


def receipt(w, path):
    import yaml
    if not path.is_dir():
        raise FileNotFoundError
    found = {}
    for f in path.glob("*-" + w["agent"] + "-*.md"):
        raw, _ = stable(f)
        lines = raw.decode("utf-8-sig").splitlines()
        if not lines or lines[0].strip() != "---":
            continue
        if w["contact_id"].encode() not in raw:
            continue
        end = lines.index("---", 1)
        header = "\n".join(lines[1:end])
        if len(header) > 16384:
            raise ValueError("oversize")
        try:
            if any(isinstance(t, (yaml.tokens.AliasToken, yaml.tokens.AnchorToken)) for t in yaml.scan(header)):
                raise ValueError("unsupported YAML")
            card = yaml.safe_load(header)
        except yaml.YAMLError as exc:
            raise ValueError("invalid YAML") from exc
        if not isinstance(card, dict):
            raise ValueError("header")
        if not all(card.get(key) == w[key] for key in (
                "agent", "session_id", "recipient", "contact_id", "reply_to")):
            continue
        ident, kind = card["round_id"], card["message_type"]
        if not isinstance(ident, str) or not ident or kind not in {"ack","update","blocked","done","delivery"}:
            raise ValueError("receipt")
        if ident in found and found[ident] != kind:
            raise ValueError("conflicting receipt")
        found[ident] = kind
    return ("reply" if found else "waiting"), {"count": len(found),
            "types": sorted(set(found.values()))}, digest(found)


def observe(w, base, now):
    k = w["kind"]
    if k == "deadline":
        due = stamp(w["at"])
        return ("due" if now >= due else "waiting"), {}, ""
    p = base / w["path"]
    if k == "file":
        if w.get("metadata_only", False):
            s = p.stat()
            if not stat.S_ISREG(s.st_mode) or p.is_symlink():
                raise ValueError("not a file")
            sig, modified = digest([s.st_size, s.st_mtime_ns]), s.st_mtime
        else:
            sig, modified = stable(p, hash_only=True)
        return age(w, now, modified), {}, sig
    if k == "reply":
        return receipt(w, p)
    if k == "mailbox":
        lib = Path(__file__).resolve().parents[2] / "inspect-mailbox" / "scripts"
        if not (lib / "inspect_mailbox.py").is_file():
            raise ImportError("mailbox")
        sys.path.insert(0, str(lib))
        try:
            from inspect_mailbox import inspect
        finally:
            sys.path.pop(0)
        result, rc = inspect(p, w["project"], w["recipient"], w["sender"], now=now)
        if rc == 2:
            raise ValueError("invalid mailbox")
        detail = {s: result[s] for s in ("mode", "revision", "accepted_revision", "receipt",
                                         "reported_status","decision_requested","issues") if s in result}
        flag = "idle" if result["mode"] in ("hold","cancel") else "check" if rc else "matched"
        return flag, detail, digest(result)
    raw, mtime = stable(p)
    data = json.loads(raw)
    if k == "schedule":
        when = stamp(data.get("schedule_as_of") or data["as_of"]).timestamp()
        selected = [a for a in data["agents"] if a["name"] == w["agent"]]
        if len(selected) != 1:
            raise ValueError("agent")
        agent = selected[0]
        plans = agent["schedules"]
        matches = [s for s in plans if s["minutes"] == w["minutes"] and s["status"] == w["status"]]
        mismatch = len(matches) != 1 or agent.get("effort") != w["effort"]
        if w["status"] == "PAUSED" and any(s["status"] != "PAUSED" for s in plans):
            mismatch = True
        if age(w, now, when) == "stale" or ("since" in w and when < stamp(w["since"]).timestamp()):
            return "unverified", {}, ""
        return ("mismatch" if mismatch else "aligned"), {}, digest([plans, agent.get("effort")])
    status = data["status"].strip().lower()
    if status not in ACTIVE | FINISHED | FAILED:
        raise ValueError("unsupported status")
    if "job_id" in w and str(data.get("job_id")) != w["job_id"]:
        raise ValueError("wrong job")
    updated = stamp(data["updated_at"]).timestamp() if "updated_at" in data else mtime
    state = status
    if status in ACTIVE and age(w, now, updated) == "stale":
        state = "stale"
    return state, {"status": status}, digest(data.get("job_id"))


def validate(watches):
    if not isinstance(watches, list) or not watches:
        raise ValueError
    seen = set()
    for w in watches:
        k, name = w["kind"], w["id"]
        if k not in KINDS or not re.fullmatch(r"[a-zA-Z0-9._-]{1,80}", name) or name in seen:
            raise ValueError("invalid or duplicate watch")
        seen.add(name)
        keys = {"id", "kind"}
        required = {
            "deadline": {"at"}, "mailbox": {"project","sender","recipient"},
            "reply": {"agent","session_id","recipient","contact_id","reply_to"},
            "schedule": {"agent","effort","minutes","status","stale_s"}
        }.get(k, set()) | ({"path"} if k != "deadline" else set())
        optional = {"job":{"job_id","stale_s"}, "schedule":{"since"},
                    "file":{"metadata_only","stale_s"}}.get(k, set())
        if set(w) - keys - required - optional or not required.issubset(w):
            raise ValueError
        for key in set(w) - {"stale_s","minutes","metadata_only"}:
            if not isinstance(w[key], str) or not w[key].strip():
                raise ValueError
        if type(w.get("metadata_only", False)) is not bool:
            raise ValueError
        for key in ("stale_s", "minutes"):
            if key in w and (type(w[key]) is not int or w[key] <= 0):
                raise ValueError
        if k == "schedule" and w["status"] not in {"ACTIVE","PAUSED"}:
            raise ValueError
        if k == "reply" and not re.fullmatch(r"[\w.-]+", w["agent"]):
            raise ValueError
        for key in ("at","since"):
            if key in w:
                stamp(w[key])


def scan(db, watches, base, now):
    validate(watches)
    created, errors, counts = [], [], {}
    for w in watches:
        name = w["id"]
        try:
            state, detail, sig = observe(w, base, now)
        except FileNotFoundError:
            state, detail, sig = "missing", {}, ""
        except (OSError, ImportError, ValueError, TypeError, KeyError, AttributeError,
                OverflowError, RecursionError) as exc:
            state, detail, sig = "invalid", {"error": type(exc).__name__}, ""
        if state in ("missing", "invalid"):
            errors.append(name)
        counts[state] = counts.get(state, 0) + 1
        mark = digest([w, state, detail, sig])
        prev = db.execute("SELECT mark, state FROM seen WHERE name=?", (name,)).fetchone()
        if prev and prev[0] == mark:
            continue
        db.execute("INSERT OR REPLACE INTO seen VALUES(?,?,?)", (name, mark, state))
        if not prev and state in {"idle","fresh","waiting","aligned"} | ACTIVE:
            continue
        event = {"watch":name, "kind":w["kind"], "previous":prev[1] if prev else None,
                 "state":state, "at":now.isoformat(), **detail}
        ev = db.execute("INSERT INTO events(body) VALUES(?)", (json.dumps(event),))
        created.append(dict(event, event_id=ev.lastrowid))
    return {"checked":len(watches),"counts":counts,"errors":errors,"new":created}


def run(config, state_dir, action, ids=(), now=None):
    if action == "scan":
        config = config.resolve(strict=True)
        watches = json.loads(config.read_text(encoding="utf-8-sig"))["watches"]
        validate(watches)
        state_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
    store = state_dir / "monitor.sqlite3"
    if store.is_symlink() or (action != "scan" and not store.is_file()):
        raise ValueError
    with closing(sqlite3.connect(store, timeout=8)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS seen(name TEXT PRIMARY KEY, mark TEXT, state TEXT)")
        db.execute("CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY AUTOINCREMENT, body TEXT)")
        if action == "scan":
            out = scan(db, watches, config.parent, now or datetime.now(timezone.utc))
        elif action == "ack":
            if not ids or min(ids) <= 0:
                raise ValueError
            out = {"acknowledged":db.executemany("DELETE FROM events WHERE id=?", [(i,) for i in ids]).rowcount}
        else:
            out = {"events":[dict(json.loads(body), event_id=i) for i,body in
                             db.execute("SELECT id,body FROM events ORDER BY id LIMIT 100")]}
        out["pending"] = db.execute("SELECT count(*) FROM events").fetchone()[0]
        return out


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", required=True, type=Path)
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("scan").add_argument("config", type=Path)
    commands.add_parser("pending")
    commands.add_parser("ack").add_argument("ids", nargs="+", type=int)
    args = parser.parse_args()
    try:
        out = run(getattr(args,"config",None), args.state, args.action, getattr(args,"ids",()))
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error, OverflowError) as exc:
        print(json.dumps({"error":type(exc).__name__}))
        return 2
    print(json.dumps(out, ensure_ascii=False))
    return 2 if out.get("errors") else 1 if out["pending"] else 0


if __name__ == "__main__":
    sys.exit(main())
