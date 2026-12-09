import json
import threading
import unittest
from http.server import ThreadingHTTPServer
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import urlopen

from agent_runner import server


SLOTS = {
    "aaa111": ("agent-run status: 99problems:/scratch/vimohr/hh", {
        "project_name": "hh", "updated": "2026-11-29T16:00:00+00:00",
        "events": [{"status": "Running", "phase": "Manuscript", "agent": "Supervisor", "round": 3}],
        "summary": {"phase": "Manuscript", "round": 2, "verdict": "Drifting", "text": "Audits again."},
    }),
    "bbb222": ("", {}),
}


class DashboardServerTests(unittest.TestCase):
    def setUp(self):
        self.reads = []

        def read(gist):
            self.reads.append(gist)
            if gist == "ccc333":
                raise RuntimeError("gh api failed: Not Found")
            return SLOTS[gist]

        pool = patch.object(server.remote, "status_gist_pool", return_value=["aaa111", "bbb222", "ccc333"])
        pool.start()
        self.addCleanup(pool.stop)
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.make_handler(server.GistCache(read)))
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.httpd.shutdown)
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def get(self, path):
        with urlopen(self.base + path) as response:
            return response.status, response.read().decode()

    def test_page_is_marked_as_served_locally(self):
        status, body = self.get("/")
        self.assertEqual(status, 200)
        self.assertIn(server.SERVER_MARKER, body)
        self.assertIn('id="run"', body)

    def test_runs_summarize_every_pool_gist(self):
        _, body = self.get("/api/runs")
        self.assertEqual(json.loads(body), [
            {"id": "aaa111", "project": "hh", "location": "99problems:/scratch/vimohr/hh",
             "status": "Running", "updated": "2026-11-29T16:00:00+00:00", "verdict": "Drifting"},
            {"id": "bbb222", "project": "", "location": "", "status": "", "updated": "", "verdict": ""},
            {"id": "ccc333", "error": "gh api failed: Not Found"},
        ])

    def test_status_is_served_and_cached(self):
        _, first = self.get("/api/status/aaa111")
        self.get("/api/status/aaa111")
        self.assertEqual(json.loads(first)["project_name"], "hh")
        self.assertEqual(self.reads.count("aaa111"), 1)

    def test_gists_outside_the_pool_are_refused(self):
        with self.assertRaises(HTTPError) as error:
            self.get("/api/status/ddd444")
        self.assertEqual(error.exception.code, 404)

    def test_unreadable_gist_reports_bad_gateway(self):
        with self.assertRaises(HTTPError) as error:
            self.get("/api/status/ccc333")
        self.assertEqual(error.exception.code, 502)
        self.assertIn("Not Found", error.exception.read().decode())


if __name__ == "__main__":
    unittest.main()
