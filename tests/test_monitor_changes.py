import json
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/".agents/skills/monitor-changes/scripts"))
import monitor_changes as mon


class WatchTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.state = self.root / "queue"
        self.path = self.root / "input"
        self.config = self.root / "conf.json"
        self.now = datetime.now(timezone.utc) + timedelta(seconds=1)

    def configure(self, kind, **kwargs):
        w = dict(kind=kind, id="test", path="input", **kwargs)
        if kind == "deadline":
            del w["path"]
        self.config.write_text(json.dumps({"watches":[w]}), encoding="utf8")

    def check(self, action="scan", *ids):
        return mon.run(self.config, self.state, action, ids, self.now)

    def put(self, data):
        self.path.write_text(json.dumps(data), encoding="utf8")

    def test_non_destructive_file_and_queue(self):
        self.configure("file")
        self.put("private1")
        self.assertEqual(self.check()["new"], [])
        self.put("private2")
        a = self.check()
        self.assertEqual(a["pending"], 1)
        self.assertEqual(self.check()["new"], [])
        self.assertEqual(self.check("pending")["events"], a["new"])
        self.assertEqual(self.check("ack", 1)["pending"], 0)
        self.assertEqual(self.check("ack", 1)["acknowledged"], 0)
        self.assertNotIn(b"private", (self.state/"monitor.sqlite3").read_bytes())
        self.path.unlink()
        self.assertEqual(self.check()["errors"], ["test"])
        self.put("private2")
        self.assertEqual(self.check()["new"][0]["previous"], "missing")

    def test_concurrent_due_and_timezone(self):
        self.configure("deadline", at=self.now.astimezone(timezone(timedelta(hours=8))).isoformat())
        self.now -= timedelta(seconds=1)
        self.assertFalse(self.check()["pending"])
        self.now += timedelta(seconds=1)
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda _:self.check(), range(4)))
        self.assertEqual(sum(len(x["new"]) for x in results), 1)
        self.assertEqual(self.check("pending")["events"][0]["state"], "due")
        self.configure("deadline", at="2027-01-01T00:00:00")
        with self.assertRaises(ValueError):
            self.check()

    def test_job_heartbeat(self):
        self.configure("job", job_id="job1", stale_s=60)
        for status, secs, state in [("running",0,None),("running",61,"stale"),
                                    ("running",62,None),("running",1,"running"),
                                    ("FAILED",90,"failed"),("COMPLETED",120,"completed")]:
            self.put(dict(job_id="job1", status=status, updated_at=(self.now-timedelta(seconds=secs)).isoformat()))
            ev = self.check()["new"]
            self.assertEqual(ev[0]["state"] if ev else None, state)
        self.put(dict(job_id="job2",status="completed"))
        self.assertTrue(self.check()["errors"])

    def test_schedule_freshness(self):
        self.configure("schedule", agent="A", status="PAUSED", minutes=1440, effort="high",
                       stale_s=3600, since=self.now.isoformat())
        plan = dict(name="A",effort="high",schedules=[dict(status="PAUSED", minutes=1440)])
        self.put(dict(as_of=(self.now-timedelta(minutes=5)).isoformat(),agents=[plan]))
        self.assertEqual(self.check()["new"][0]["state"],"unverified")
        self.put(dict(schedule_as_of=self.now.isoformat(),agents=[plan]))
        self.assertEqual(self.check()["new"][0]["state"],"aligned")
        plan["schedules"].append(dict(status="ACTIVE", minutes=60))
        self.put(dict(as_of=self.now.isoformat(),agents=[plan]))
        self.assertEqual(self.check()["new"][0]["state"],"mismatch")

    def test_receipt_match_and_invalid_yaml(self):
        self.path.mkdir()
        args = dict(agent="A", session_id="sid", recipient="B", contact_id="case-1", reply_to="request-1")
        self.configure("reply", **args)
        def write(i, **replace):
            header = dict(args, round_id="round", message_type="ack")
            header.update(replace)
            (self.path/f"t-A-{i}.md").write_text("---\n"+yaml.safe_dump(header)+"---\nprivate", encoding="utf8")
        write(1,session_id="wrong")
        write(2,reply_to="other")
        self.assertEqual(self.check()["pending"],0)
        write(3)
        self.assertEqual(self.check()["new"][0]["types"],["ack"])
        write(4)
        self.assertEqual(self.check()["new"],[])
        write(5,round_id="second",message_type="done")
        self.assertEqual(self.check()["new"][0]["count"],2)
        (self.path/"t-A-6.md").write_text("---\ncontact_id: case-1\nkey: [\n---\n",encoding="utf8")
        self.assertTrue(self.check()["errors"])

    def test_mailbox(self):
        self.path.mkdir()
        self.configure("mailbox", sender="Control", recipient="Owner", project="demo")
        down = dict(schema="mailbox-v1", project_id="demo", task_id=None, dispatch_id=None,
                    sender="Control", recipient="Owner", mode="hold", revision=0)
        card = self.path/"DISPATCH.md"
        def write():
            card.write_text("```yaml\n"+yaml.safe_dump(down)+"```\n",encoding="utf8")
        write()
        self.assertEqual(self.check()["counts"],{"idle":1})
        down["revision"]=1
        write()
        self.assertEqual(self.check()["new"][0]["revision"],1)
        down["recipient"]="wrong"
        write()
        self.assertTrue(self.check()["errors"])

    def test_duplicate_watch_bad_config(self):
        self.configure("file")
        conf = json.loads(self.config.read_text(encoding="utf8"))
        conf["watches"] *= 2
        self.config.write_text(json.dumps(conf),encoding="utf8")
        with self.assertRaises(ValueError):
            self.check()
        self.assertFalse(self.state.exists())

if __name__ == "__main__":
    unittest.main()
