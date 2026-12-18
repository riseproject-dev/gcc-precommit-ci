from datetime import datetime
from pathlib import Path
import sys
import unittest
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from poll_window import poll_start


class PollWindowTests(unittest.TestCase):
    current = dict(
        id=200, workflow_id=3, head_branch="main", created_at="2026-12-18T13:14:02Z"
    )

    def setUp(self):
        self.runs = [
            self.current,
            dict(id=199, created_at="2026-12-18T12:56:29Z", conclusion="failure"),
            dict(id=198, created_at="2026-12-18T12:42:15Z", conclusion="success"),
        ]
        self.jobs = [dict(name="fetch_patches", conclusion="failure")]

    def get(self, url):
        path = urlsplit(url)
        query = parse_qs(path.query)
        if path.path == "actions/workflows/3/runs":
            self.assertEqual(query["event"], ["schedule"])
            self.assertEqual(query["branch"], ["main"])
            self.assertEqual(query["created"], ["<=" + self.current["created_at"]])
            off = 100 * (int(query["page"][0]) - 1)
            return {"workflow_runs": self.runs[off : off + 100]}
        self.assertEqual(path.path, "actions/runs/199/jobs")
        self.assertEqual(query["filter"], ["latest"])
        return {"jobs": self.jobs}

    def test_403_and_cancelled_polls_are_scanned_again(self):
        self.assertEqual(
            poll_start(self.get, self.current),
            datetime.fromisoformat(self.runs[2]["created_at"]),
        )
        self.runs[1]["conclusion"] = "cancelled"
        self.runs.insert(
            1, dict(id=201, created_at=self.current["created_at"], conclusion="success")
        )
        self.assertEqual(
            poll_start(self.get, self.current),
            datetime.fromisoformat(self.runs[3]["created_at"]),
        )

    def test_running_or_failed_build_does_not_requeue_its_patch(self):
        self.jobs[0]["conclusion"] = "success"
        for conclusion in ("failure", None):
            self.runs[1]["conclusion"] = conclusion
            self.assertEqual(
                poll_start(self.get, self.current),
                datetime.fromisoformat(self.runs[1]["created_at"]),
            )

    def test_bound_catchup_and_propagate_api_errors(self):
        floor = datetime.fromisoformat("2026-12-17T12:00:00Z")
        self.runs[-1]["created_at"] = "2026-12-16T12:00:00Z"
        self.assertEqual(poll_start(self.get, self.current), floor)
        self.runs = [self.current]
        self.assertEqual(
            poll_start(self.get, self.current),
            datetime.fromisoformat("2026-12-18T12:59:02Z"),
        )
        with self.assertRaises(OSError):
            poll_start(
                lambda _: (_ for _ in ()).throw(OSError("unavailable")), self.current
            )

    def test_consecutive_missed_polls_can_cross_an_api_page(self):
        self.runs[1:2] = [
            dict(id=i, created_at="2026-12-18T12:56:29Z", conclusion="cancelled")
            for i in range(199, 100, -1)
        ]
        self.runs[-1]["id"] = 100
        self.assertEqual(
            poll_start(self.get, self.current),
            datetime.fromisoformat(self.runs[-1]["created_at"]),
        )
