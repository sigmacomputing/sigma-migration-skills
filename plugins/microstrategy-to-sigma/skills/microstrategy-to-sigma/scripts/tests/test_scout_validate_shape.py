#!/usr/bin/env python3
"""Regression test for scout-validate.py + learned-rules.py (shared gap-scout pair).

CANONICAL COPY: shared/scripts/tests/test_scout_validate_shape.py, vendored
byte-identical next to each converter's scripts/scout-validate.py by
tools/sync-shared.rb. Offline, creds-free: the Sigma transport is stubbed.

Live POST /v2/workbooks REJECTS a flat body with HTTP 400 -- every non-metadata
field must nest under a top-level `contents` key (`document` on the retired
/v2/workbooks/spec endpoint). scout-validate.py builds a throwaway "SCOUT TEST"
workbook and POSTs it to validate a candidate formula; this drives main() against
a stub api() and checks the POST target and body actually sent: built via the
vendored code_rep adapter, elements document-global, pages metadata-only, and a
canonical <Element> layout. It also pins the per-skill home derivation that
replaced the hand-edited per-plugin defaults.

Run: python3 scripts/tests/test_scout_validate_shape.py
"""
import importlib.util
import io
import json
import os
import re
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.normpath(os.path.join(HERE, ".."))
SCRIPT = os.path.join(SCRIPTS, "scout-validate.py")
RULES = os.path.join(SCRIPTS, "learned-rules.py")
SKILL = os.path.basename(os.path.dirname(SCRIPTS))
sys.path.insert(0, os.path.join(SCRIPTS, "lib"))
import code_rep  # noqa: E402  (vendored adapter; sys.path set above)


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


DM_SPEC = {"pages": [{"id": "p", "elements": [{
    "id": "el1", "name": "Orders", "source": {"kind": "warehouse-table", "path": ["DB", "S", "ORDERS"]},
    "columns": [{"id": "c1", "name": "Net Revenue", "formula": "[ORDERS/NET_REVENUE]"},
                {"id": "c2", "formula": "[ORDERS/Order Id]"}]}]}]}


class TestScoutValidateShape(unittest.TestCase):
    def setUp(self):
        self.sv = load("scout_validate_under_test", SCRIPT)
        self.calls = []
        self.columns = {"entries": [{"name": "scout_test", "type": {"type": "number"}}]}

    def fake_api(self, method, path, body=None, accept_json=True):
        self.calls.append((method, path, body))
        if method == "GET" and path.endswith("/spec"):
            return 200, json.dumps(DM_SPEC)
        if method == "POST":
            return 200, json.dumps({"workbookId": "wb-1"})
        if method == "GET" and path.endswith("/columns"):
            return 200, json.dumps(self.columns)
        return 200, ""

    def run_main(self, *extra):
        argv = ["scout-validate.py", "--formula", "Sum([Orders/Net Revenue])",
                "--data-model-id", "dm", "--element-id", "el1", "--folder-id", "f",
                "--feature", "ratio", *extra]
        out = io.StringIO()
        with mock.patch.object(self.sv, "api", self.fake_api), \
             mock.patch.object(sys, "argv", argv), redirect_stdout(out):
            self.sv.main()
        return json.loads(out.getvalue())

    # Sanity-checks the shared adapter itself.
    def test_create_body_nests_contents(self):
        doc = {"schemaVersion": 1, "pages": []}
        body = code_rep.create_body(doc, {"name": "n", "folderId": "f"})
        self.assertEqual(body["contents"], {**doc, "elements": []})
        self.assertEqual({"name": "n", "folderId": "f"},
                         {k: v for k, v in body.items() if k != "contents"})
        self.assertNotIn("pages", body)
        self.assertNotIn("document", body)
        self.assertEqual(code_rep.create_path(), "/v2/workbooks")

    def test_document_resolves_nested_readback(self):
        nested = {"workbookId": "w", "contents": {"schemaVersion": 1, "pages": [{"id": "p"}]}}
        self.assertEqual(code_rep.document(nested)["pages"], [{"id": "p"}])
        self.assertIsNone(nested.get("pages"), "proves the old flat read was nil")
        legacy = {"workbookId": "w", "document": {"schemaVersion": 1, "pages": [{"id": "p"}]}}
        self.assertEqual(code_rep.document(legacy)["pages"], [{"id": "p"}])

    # Real regression signal: the POST body main() actually sends.
    def test_post_body_sent_by_main(self):
        with tempfile.TemporaryDirectory() as home:
            res = self.run_main("--home", home)
        self.assertEqual("validated", res["status"])
        posts = [c for c in self.calls if c[0] == "POST"]
        self.assertEqual(1, len(posts))
        _, path, body = posts[0]
        self.assertEqual(code_rep.create_path(), path)
        self.assertEqual("SCOUT TEST ratio", body["name"])
        self.assertEqual("f", body["folderId"])
        contents = body["contents"]
        for flat_key in ("pages", "elements", "layout", "schemaVersion", "document"):
            self.assertNotIn(flat_key, {k for k in body if k != "contents"})
        self.assertEqual(["m", "scout"], [e["id"] for e in contents["elements"]])
        self.assertEqual({"d", "t"}, {p["id"] for p in contents["pages"]})
        for page in contents["pages"]:
            self.assertNotIn("elements", page, "workbook pages are metadata-only")
        data_page = next(p for p in contents["pages"] if p["id"] == "d")
        self.assertEqual("hidden", data_page.get("visibility"))
        master = contents["elements"][0]
        self.assertEqual(["[Orders/Net Revenue]", "[Orders/Order Id]"],
                         [c["formula"] for c in master["columns"]])
        self.assertIn('<Element elementId="m"', contents["layout"])
        self.assertIn('<Element elementId="scout"', contents["layout"])
        # the throwaway workbook is cleaned up
        self.assertIn(("DELETE", "/v2/files/wb-1", None), self.calls)

    def test_source_has_no_retired_endpoints_or_tags(self):
        with open(SCRIPT, encoding="utf-8") as fh:
            src = fh.read()
        self.assertNotIn("/v2/workbooks/spec", src)
        self.assertNotRegex(src, r"</?(?:LayoutElement|GridContainer)\b")
        self.assertIsNotNone(re.search(r'api\("POST",\s*code_rep\.create_path\(\),\s*(\w+)\)', src))

    def test_error_column_escalates_with_current_interpreter(self):
        self.columns = {"entries": [{"name": "scout_test", "type": {"type": "error"}}]}
        with tempfile.TemporaryDirectory() as home:
            res = self.run_main("--home", home)
        self.assertEqual("error", res["status"])
        self.assertTrue(res["escalation"]["dry_run_cmd"].startswith(sys.executable)
                        or res["escalation"]["dry_run_cmd"].startswith("'" + sys.executable))

    def test_dm_spec_failure_is_reported_not_parsed(self):
        def failing(method, path, body=None, accept_json=True):
            return 404, '{"message":"not found"}'
        with mock.patch.object(self.sv, "api", failing):
            with self.assertRaises(SystemExit) as cm:
                self.sv.dm_element_master_columns("dm", "el1")
        self.assertIn("404", str(cm.exception))

    # Per-skill home: derived from the vendored location, env-overridable.
    def test_default_home_is_derived_from_skill_dir(self):
        env = SKILL.upper().replace("-", "_") + "_HOME"
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(env, None)
            self.assertEqual(os.path.expanduser("~/." + SKILL), self.sv.default_home())
            os.environ[env] = "/tmp/scout-home-override"
            self.assertEqual("/tmp/scout-home-override", self.sv.default_home())

    @unittest.skipUnless(importlib.util.find_spec("yaml"), "PyYAML not installed")
    def test_learned_rules_reads_the_same_home(self):
        lr = load("learned_rules_under_test", RULES)
        env = SKILL.upper().replace("-", "_") + "_HOME"
        with tempfile.TemporaryDirectory() as home:
            with open(os.path.join(home, "learned-rules.yaml"), "w") as fh:
                fh.write("rules:\n- source_pattern: '\\bRunningSum\\((\\w+)\\)'\n"
                         "  sigma_template: 'CumulativeSum([Orders/\\1])'\n  hint: h\n")
            with mock.patch.dict(os.environ, {env: home}):
                rules = lr.load()
            self.assertEqual(1, len(rules))
            self.assertEqual(("CumulativeSum([Orders/Rev])", "h"), lr.apply(rules, "RunningSum(Rev)"))
            self.assertEqual((None, None), lr.apply(rules, "Sum(Rev)"))
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(env, None)
            self.assertEqual(os.path.expanduser("~/." + SKILL), lr.home_dir(env=lr.default_env()))


if __name__ == "__main__":
    unittest.main()
