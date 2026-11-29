import io
import plistlib
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_runner import cli, service


class LaunchAgentTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp())
        self.calls = []
        self.loaded = False

        def launchctl(*args, check=True):
            self.calls.append(args)
            code = 0 if args[0] != "print" or self.loaded else 113
            return subprocess.CompletedProcess(["launchctl", *args], code, stdout="", stderr="")

        for target, kwargs in (
            (service.Path, {"attribute": "home", "return_value": self.home}),
            (service, {"attribute": "_launchctl", "side_effect": launchctl}),
            (service.shutil, {"attribute": "which", "return_value": "/opt/homebrew/bin/gh"}),
            (service.sys, {"attribute": "platform", "new": "darwin"}),
        ):
            patcher = patch.object(target, **kwargs)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_definition_starts_this_installation_with_gh_on_path(self):
        definition = service.agent_definition(8765)
        self.assertEqual(definition["ProgramArguments"][:4],
                         [sys.executable, "-m", "agent_runner", "dashboard"])
        self.assertIn("--no-browser", definition["ProgramArguments"])
        self.assertIn("/opt/homebrew/bin", definition["EnvironmentVariables"]["PATH"].split(":"))
        self.assertTrue(definition["RunAtLoad"])
        self.assertEqual(definition["KeepAlive"], {"SuccessfulExit": False})

    def test_install_writes_and_loads_the_agent(self):
        with patch("sys.stdout", new_callable=io.StringIO) as stdout:
            self.assertEqual(cli.main(["dashboard", "--install", "--port", "9000"]), 0)
        plist = self.home / "Library/LaunchAgents" / f"{service.LABEL}.plist"
        with plist.open("rb") as handle:
            self.assertIn("9000", plistlib.load(handle)["ProgramArguments"])
        self.assertIn(("bootstrap", service._domain(), str(plist)), self.calls)
        self.assertNotIn("bootout", [call[0] for call in self.calls])
        self.assertIn("http://127.0.0.1:9000/", stdout.getvalue())

    def test_reinstall_replaces_a_loaded_agent(self):
        self.loaded = True
        with patch("sys.stdout", new_callable=io.StringIO):
            service.install(8765)
        commands = [call[0] for call in self.calls]
        self.assertLess(commands.index("bootout"), commands.index("bootstrap"))

    def test_uninstall_unloads_and_removes_the_agent(self):
        with patch("sys.stdout", new_callable=io.StringIO):
            service.install(8765)
            self.loaded = True
            self.assertEqual(cli.main(["dashboard", "--uninstall"]), 0)
        self.assertFalse(service.plist_path().exists())
        self.assertEqual(self.calls[-1][0], "bootout")

    def test_other_platforms_are_refused(self):
        with patch.object(service.sys, "platform", "linux"), \
                self.assertRaisesRegex(RuntimeError, "macOS only"):
            service.install(8765)


class RunningDashboardTests(unittest.TestCase):
    def test_second_start_reuses_the_running_dashboard(self):
        from http.server import ThreadingHTTPServer
        import threading
        from agent_runner import server

        with patch.object(server.remote, "status_gist_pool", return_value=[]):
            httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.make_handler(server.GistCache(lambda gist: ("", {}))))
            threading.Thread(target=httpd.serve_forever, daemon=True).start()
            try:
                port = httpd.server_address[1]
                with patch.object(server.shutil, "which", return_value="/opt/homebrew/bin/gh"), \
                        patch.object(server.webbrowser, "open") as browser, \
                        patch("sys.stdout", new_callable=io.StringIO) as stdout:
                    self.assertEqual(server.serve(port), 0)
                browser.assert_called_once_with(f"http://127.0.0.1:{port}/")
                self.assertIn("already running", stdout.getvalue())
            finally:
                httpd.shutdown()
                httpd.server_close()


if __name__ == "__main__":
    unittest.main()
