"""Read a mailbox-v1 pair without running jobs or revealing free text."""
import argparse
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID

import yaml


class StrictLoader(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        pairs = self.construct_pairs(node, deep=deep)
        if any(not isinstance(key, str) for key, _ in pairs) or len(dict(pairs)) != len(pairs):
            raise ValueError
        return dict(pairs)


def read_card(root, stem):
    if any(root.glob(stem + ".sync-conflict*")):
        raise ValueError
    path = root / (stem + ".md")
    if path.is_symlink() or path.resolve().parent != root:
        raise ValueError
    try:
        with path.open("rb") as source:
            raw = source.read(262145)
    except FileNotFoundError:
        if stem == "HANDOFF":
            return None
        raise
    if len(raw) > 262144:
        raise ValueError
    text = raw.decode("utf-8-sig").replace("\r\n", "\n")
    blocks = re.findall(r"(?ms)^```ya?ml[ \t]*\n(.*?)^```[ \t]*$", text)
    if len(re.findall(r"(?m)^```ya?ml[ \t]*$", text)) != 1:
        raise ValueError
    if len(blocks) != 1 or re.search(r"(?m)^(?:<<<<<<<|=======|>>>>>>>)", text):
        raise ValueError
    if any(isinstance(t, (yaml.tokens.AliasToken, yaml.tokens.AnchorToken))
           for t in yaml.scan(blocks[0])):
        raise ValueError
    card = yaml.load(blocks[0], Loader=StrictLoader)
    if stem == "HANDOFF" and isinstance(card, dict) and card.get("channel") == "direct":
        if (card.get("dispatch_id") is not None or card.get("accepted_revision") is not None
                or not isinstance(card.get("task_id"), str) or not card["task_id"].strip()
                or card.get("status") not in ("done", "working", "blocked", "waiting", "review", "failed")):
            raise ValueError
        return card
    if not isinstance(card, dict) or card.get("schema") != "mailbox-v1":
        raise ValueError
    return card


def timestamp(value):
    date = value if isinstance(value, datetime) else datetime.fromisoformat(value)
    if date.utcoffset() is None:
        raise ValueError
    return date


def valid_task(value):
    try:
        task = UUID(value)
        return bool(task.int) and str(task) == value.lower()
    except (ValueError, TypeError, AttributeError):
        return False


def inspect(root, project, recipient, sender="coordinator", now=None):
    """Return (result, exit_code). A matching receipt never confers execution rights."""
    out = dict(project_id=project, receipt="unknown", issues=[])
    issues = out["issues"]
    now = now or datetime.now(timezone.utc)
    try:
        root = Path(root).resolve(strict=True)
        d = read_card(root, "DISPATCH")
        h = read_card(root, "HANDOFF")
        if (d, h) != (read_card(root, "DISPATCH"), read_card(root, "HANDOFF")):
            raise ValueError
        if (d["project_id"], d["sender"], d["recipient"]) != (project, sender, recipient):
            raise ValueError
        mode, rev, dispatch = d["mode"], d["revision"], d["dispatch_id"]
        if mode not in ("hold", "cancel", "inspect", "execute") or type(rev) is not int or rev < 0:
            raise ValueError
        if dispatch is not None and not re.fullmatch(r"[\w.:-]{1,160}", dispatch):
            raise ValueError
        bound = valid_task(d["task_id"])
        out.update(mode=mode, revision=rev, dispatch_id=dispatch, task_bound=bound)
        if mode in ("hold", "cancel"):
            issues.append(mode)
        if not bound:
            issues.append("task_unbound")
        if mode in ("inspect", "execute"):
            if not dispatch or rev == 0:
                issues.append("dispatch_unbound")
            if not all(isinstance(d.get(k), str) and d[k].strip()
                       for k in ("authorization_ref", "goal", "budget", "priority")):
                issues.append("missing_terms")
            if not all(isinstance(d.get(k), list) and d[k] and
                       all(isinstance(s, str) and s.strip() for s in d[k])
                       for k in ("input_refs", "write_scope", "acceptance", "stop_on")):
                issues.append("missing_scope")
            issued = timestamp(d["issued_at"])
            if issued > now:
                issues.append("future_dispatch")
            if d["deadline"] is not None:
                deadline = timestamp(d["deadline"])
                out["deadline"] = deadline.isoformat()
                if deadline < issued:
                    raise ValueError
                if now >= deadline:
                    issues.append("expired")
        if h is None:
            out["receipt"] = "absent"
            if mode in ("inspect", "execute"):
                issues.append("no_handoff")
        elif h.get("channel") == "direct":
            if h["project_id"] != project:
                raise ValueError
            out.update(receipt="separate", direct_status=h["status"])
            issues.append("direct_only")
            if mode in ("inspect", "execute"):
                issues.append("no_handoff")
        elif (h["project_id"], h["task_id"], h["dispatch_id"]) != (project, d["task_id"], dispatch):
            out["receipt"] = "unrelated"
            issues.append("identity_mismatch")
        else:
            ack, status = h["accepted_revision"], h["status"]
            empty = mode == "hold" and rev == ack == 0 and status == "paused" and h.get("updated_at") is None
            updated = None if empty else timestamp(h["updated_at"])
            if type(ack) is not int or ack < 0 or status not in (
                    "received", "running", "review", "verified", "blocked", "paused", "cancelled", "failed"):
                raise ValueError
            out.update(accepted_revision=ack, reported_status=status, updated_at=updated.isoformat() if updated else None,
                       decision_requested=bool(h.get("decision_request")))
            if (not all(isinstance(h.get(k), str) and h[k].strip() for k in ("progress", "resource", "next"))
                    or not isinstance(h.get("evidence"), list)
                    or h.get("verification") not in ("PASS", "FAIL", "INCONCLUSIVE")):
                issues.append("incomplete_handoff")
            if not ack:
                out["receipt"] = "unaccepted"
                issues.append("revision_zero")
            elif ack != rev:
                out["receipt"] = "older" if ack < rev else "ahead"
                issues.append("revision_mismatch")
            elif not bound or not dispatch:
                out["receipt"] = "unbound"
                issues.append("identity_incomplete")
            elif updated > now or (mode in ("inspect", "execute") and updated < issued):
                out["receipt"] = "time_conflict"
                issues.append("time_conflict")
            else:
                out["receipt"] = "matched"
            if h.get("verification") == "FAIL":
                issues.append("reported_failure")
            if status in ("blocked", "paused", "cancelled", "failed"):
                issues.append("lead_" + status)
            if out["decision_requested"]:
                issues.append("decision_requested")
        return out, int(bool(issues))
    except (OSError, KeyError, ValueError, TypeError, OverflowError, RuntimeError, yaml.YAMLError):
        return dict(project_id=project, receipt="unknown", issues=["check_mailbox_input"]), 2


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--project-id", required=True)
    parser.add_argument("--recipient", required=True)
    parser.add_argument("--sender", default="coordinator")
    args = parser.parse_args()
    result, code = inspect(args.root, args.project_id, args.recipient, args.sender)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return code


if __name__ == "__main__":
    sys.exit(main())
