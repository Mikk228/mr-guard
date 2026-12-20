"""Integration tests for the CI entry point. Only GitLab HTTP responses are simulated."""
import json
import os
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import unquote, urlsplit

from core.ci import main


def mr(iid):
    sha = f"sha{iid}"
    return dict(iid=iid, id=100 + iid, created_at=f"2026-01-0{iid}", state="opened",
                source_project_id=42, target_branch="main", sha=sha, description="",
                diff_refs=dict(head_sha=sha, base_sha="base"), changes_count="1")


class PipelineTests(unittest.TestCase):
    def setUp(self):
        self.out = Path(self.enterContext(tempfile.TemporaryDirectory()))
        env = dict(
            CI_PROJECT_ID="42", CI_MERGE_REQUEST_IID="2", CI_COMMIT_SHA="sha2",
            CI_API_V4_URL="https://gitlab.test/api/v4", MR_GUARD_TOKEN="read-token",
        )
        
        if "XDG_CACHE_HOME" in os.environ:
            env["XDG_CACHE_HOME"] = os.environ["XDG_CACHE_HOME"]
        self.enterContext(patch.dict(os.environ, env, clear=True))
        self.send = self.enterContext(patch("requests.Session.send", side_effect=self.respond))
        self.mrs = {2: mr(2), 1: mr(1)}
        self.files = {1: "pkg/api.py", 2: "use.py"}
        self.sources = {"pkg/api.py": "def target():\n    return 1", "use.py": "target()"}
        self.downloads = []
        self.new_files = {2}
        self.limited = set()

    def respond(self, request, **kwargs):
        url = urlsplit(request.url)
        path = unquote(url.path).removeprefix("/api/v4/projects/42/")
        if path == "merge_requests":
            data = list(self.mrs.values())
        elif path.startswith("merge_requests/"):
            iid = int(path.split("/")[1])
            data = self.mrs[iid]
            if path.endswith("/diffs"):
                file = self.files[iid]
                diff = "@@ -1,2 +1,2 @@\n def target():\n-    pass\n+    return 1"
                if iid in self.new_files:
                    lines = self.sources[file].splitlines()
                    diff = f"@@ -0,0 +1,{len(lines)} @@\n+" + "\n+".join(lines)
                data = [dict(new_path=file, diff=diff, new_file=iid in self.new_files, too_large=iid in self.limited,
                             deleted_file=False, renamed_file=False)]
        elif path == "pipelines/17/jobs":
            data = [dict(id=8, name="mr-dependency-check", status="failed")]
        elif path == "jobs/8/retry" and request.method == "POST":
            return Mock(status_code=201)
        elif path.startswith("repository/files/"):
            file = path.removeprefix("repository/files/").removesuffix("/raw")
            self.downloads.append((file, url.query))
            return Mock(status_code=200, content=self.sources[file].encode())
        else:
            self.fail(f"Unexpected request: {request.url}")
        return Mock(status_code=200, headers={}, **{"json.return_value": data})

    def check(self, code, command="check"):
        self.assertEqual(main([command, "--output", str(self.out)]), code)
        suite = ET.parse(self.out / "junit.xml").getroot()
        report = json.loads((self.out / "report.json").read_text())
        markdown = (self.out / "report.md").read_text()
        self.assertEqual(suite.find(".//failure") is not None, code == 1)
        self.assertEqual(suite.find(".//error") is not None, code == 2)
        self.assertEqual(bool(report["error"]), code == 2)
        if report["error"]:
            self.assertIn(report["error"], markdown)
        for result in report["results"]:
            for reason in result["reasons"]:
                self.assertIn(reason, markdown)
                self.assertIn(reason, "".join(suite.itertext()))
        return report["results"]

    def test_bootstrap_cache_and_close(self):
        results = self.check(1, "audit")
        self.assertEqual([r["iid"] for r in results], [1, 2])
        self.assertFalse(results[0]["blocked"])
        self.assertEqual(self.check(1)[0]["reasons"], ["!1 — target (pkg/api.py:1) ← use.py:1"])
        del self.mrs[1]
        self.check(0)
        self.assertEqual(self.downloads, [("pkg/api.py", "ref=sha1"), ("use.py", "ref=sha2")])

    def test_empty_project_then_first_mr(self):
        self.mrs.clear()
        self.assertEqual(self.check(0, "audit"), [])
        self.check(2)
        self.mrs[2] = mr(2)
        self.check(0)

    def test_description_change_without_push(self):
        self.mrs[1]["description"] = "Depends on (!2)"
        self.assertTrue(self.check(1, "audit")[0]["blocked"])
        self.mrs[2]["description"] = "Depends on !1"
        self.assertEqual(len(self.check(1)[0]["reasons"]), 2)
        os.environ["MR_GUARD_EXPLICIT"] = "warn"
        self.assertEqual(self.check(1)[0]["warnings"], ["!1 — ссылка в описании"])
        self.assertEqual(len(self.downloads), 2)

    def test_stale_pipeline_then_updated_source(self):
        self.check(1)
        self.mrs[2]["sha"] = self.mrs[2]["diff_refs"]["head_sha"] = "updated"
        self.check(2)
        self.assertEqual(len(self.downloads), 2)
        os.environ["CI_MERGE_REQUEST_SOURCE_BRANCH_SHA"] = "updated"
        self.sources["use.py"] = "print('target()')"
        self.check(0)
        self.assertEqual(self.downloads[-1], ("use.py", "ref=updated"))

    def test_incomplete_diff(self):
        self.mrs[1]["changes_count"] = "2"
        self.check(2)
        self.assertIn("неполный список файлов", (self.out / "report.md").read_text())

    def test_api_failure_replaces_previous_reports_and_masks_token(self):
        self.check(1)
        self.send.side_effect = None
        self.send.return_value = Mock(status_code=403, text="denied read-token")
        self.assertEqual(self.check(2), [])
        for name in ("report.md", "report.json", "junit.xml"):
            text = (self.out / name).read_text()
            self.assertIn("403", text)
            self.assertNotIn("read-token", text)

    def test_new_file_import(self):
        self.new_files.add(1)
        self.sources["use.py"] = "import pkg.api"
        self.assertIn("файл pkg/api.py", self.check(1)[0]["reasons"][0])

    def test_limited_diff_keeps_last_complete_cache(self):
        self.check(1)
        self.mrs[1]["diff_refs"]["base_sha"] = "changed"
        self.limited.add(1)
        self.check(2)
        self.mrs[1]["diff_refs"]["base_sha"] = "base"
        self.check(1)
        self.assertEqual(len(self.downloads), 2)

    def test_js_import(self):
        self.files[2] = "use.js"
        self.sources["use.js"] = "import {target as fn} from './api';"
        self.check(1)

    def test_auto_switch_before_submit(self):
        os.environ.update(MR_GUARD_API_URL="https://guard.test", MR_GUARD_API_TOKEN="key", MR_GUARD_AUTO_SWITCH="true")
        
        for error in (503, 401, 403):
            with self.subTest(status=error), patch("core.ci.requests.get", return_value=Mock(status_code=error)):
                self.send.reset_mock()
                if error == 503:
                    self.check(1)
                    self.assertTrue(self.send.called)
                else:
                    self.check(2)
                    self.send.assert_not_called()

    def test_no_auto_switch_after_submit(self):
        os.environ.update(MR_GUARD_API_URL="https://guard.test", MR_GUARD_API_TOKEN="key", MR_GUARD_AUTO_SWITCH="true")
        ready = Mock(status_code=200)
        ready.json.return_value = {"ready": True}
        self.send.side_effect = [Mock(status_code=503)]
        with patch("core.ci.requests.get", return_value=ready):
            self.check(2)
        self.send.assert_called_once()

    def test_missing_read_token(self):
        del os.environ["MR_GUARD_TOKEN"]
        self.check(2)
        self.send.assert_not_called()

    def test_retrigger_requires_separate_token(self):
        self.assertEqual(main(["retrigger"]), 2)
        self.send.assert_not_called()
        self.mrs[1]["head_pipeline"] = dict(project_id=42, id=17, status="failed")
        os.environ["MR_GUARD_RETRY_TOKEN"] = "write-token"
        self.assertEqual(main(["retrigger"]), 0)
        posts = [c.args[0] for c in self.send.call_args_list if c.args[0].method == "POST"]
        self.assertEqual([r.url for r in posts], ["https://gitlab.test/api/v4/projects/42/jobs/8/retry"])
        self.assertEqual(posts[0].headers["PRIVATE-TOKEN"], "write-token")
