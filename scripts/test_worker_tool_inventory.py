"""Controlled local fixtures only: no real security tools or network targets."""

import contextlib
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest import mock


SPEC = importlib.util.spec_from_file_location(
    "worker_tool_inventory", Path(__file__).with_name("worker-tool-inventory.py")
)
inventory = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(inventory)


class WorkerToolInventoryTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.paths = {name: self.root / name for name in inventory.TOOL_PATHS}
        self.templates = self.root / "templates"
        self.templates.mkdir()
        self.manifest_path = self.root / "manifest.json"
        for attribute, value in (
            ("TOOL_PATHS", self.paths),
            ("TEMPLATE_PATH", self.templates),
            ("MANIFEST_PATH", self.manifest_path),
        ):
            patcher = mock.patch.object(inventory, attribute, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.manifest = {
            "schema_version": 1,
            "tools": {},
            "nuclei_templates": {"path": str(self.templates), "commit": "a" * 40},
        }
        for name in self.paths:
            self.fixture(name, 'print("[INF] Current Version: v1.2.3")')
        (self.templates / inventory.TEMPLATE_MARKER).write_text("a" * 40 + "\n")
        (self.templates / "fixture.yaml").write_text("id: controlled-fixture\n")
        self.save_manifest()

    def fixture(self, name, body):
        path = self.paths[name]
        path.write_text(
            f"#!{sys.executable} -I\nimport sys\n"
            "assert sys.argv[1:] == ['-version', '-duc'], sys.argv\n" + body + "\n"
        )
        path.chmod(0o755)
        self.manifest["tools"][name] = {
            "path": str(path),
            "version": "1.2.3",
            "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        }

    def save_manifest(self):
        self.manifest_path.write_text(json.dumps(self.manifest))

    def tool_check(self, name="httpx"):
        return inventory.check_tool(name, self.manifest)

    def test_ready_requires_all_tools_and_templates(self):
        self.fixture("nuclei", 'print("[INF] Nuclei Engine Version: v1.2.3", file=sys.stderr)')
        self.save_manifest()
        result = inventory.collect_inventory()
        self.assertTrue(result["ready"])
        self.assertTrue(all(tool["status"] == "ready" for tool in result["tools"].values()))
        self.assertEqual("ready", result["nuclei_templates"]["status"])
        self.assertEqual("fixture.yaml", result["nuclei_templates"]["readable_yaml_sample"])

    def test_missing_binary_is_not_ready(self):
        self.paths["httpx"].unlink()
        result = inventory.collect_inventory()
        self.assertFalse(result["ready"])
        self.assertEqual("missing", result["tools"]["httpx"]["status"])
        self.assertEqual("missing_executable", result["tools"]["httpx"]["reason"])

    def test_colored_version_output_is_parsed_without_losing_raw_diagnostics(self):
        self.fixture("nuclei", 'print("\\x1b[34m[INF]\\x1b[0m Nuclei Engine Version: \\x1b[32mv1.2.3\\x1b[0m", file=sys.stderr)')
        result = self.tool_check("nuclei")
        self.assertEqual("ready", result["status"])
        self.assertEqual("1.2.3", result["observed_version"])
        self.assertIn("\x1b[32mv1.2.3\x1b[0m", result["output"])

    def test_version_mismatch_is_not_ready(self):
        self.fixture("httpx", 'print("[INF] Current Version: v9.9.9")')
        result = self.tool_check()
        self.assertEqual("version_mismatch", result["status"])
        self.assertEqual("9.9.9", result["observed_version"])

    def test_timeout_after_version_output_is_not_ready(self):
        self.fixture("httpx", 'import time\nprint("Version: 1.2.3", flush=True)\ntime.sleep(10)')
        with mock.patch.object(inventory, "PROBE_TIMEOUT_SECONDS", 0.15):
            started = time.monotonic()
            result = self.tool_check()
        self.assertLess(time.monotonic() - started, 2)
        self.assertEqual("probe_failed", result["status"])
        self.assertEqual("probe_timeout", result["reason"])

    def test_descendant_cannot_hold_pipe_open_past_timeout(self):
        self.fixture("httpx", 'import os, time\nif os.fork() == 0:\n    time.sleep(10)\nelse:\n    print("Version: 1.2.3", flush=True)')
        with mock.patch.object(inventory, "PROBE_TIMEOUT_SECONDS", 0.15):
            started = time.monotonic()
            result = self.tool_check()
        self.assertLess(time.monotonic() - started, 2)
        self.assertEqual("probe_timeout", result["reason"])

    def test_flooded_output_is_bounded_and_not_ready(self):
        self.fixture("httpx", 'print("Version: 1.2.3")\nprint("x" * 100000)')
        result = self.tool_check()
        self.assertEqual("probe_failed", result["status"])
        self.assertEqual("probe_output_limit", result["reason"])
        self.assertLessEqual(len(result["output"].encode()), inventory.MAX_PROBE_OUTPUT_BYTES)

    def test_nonzero_exit_after_version_is_not_ready(self):
        self.fixture("httpx", 'print("Version: 1.2.3")\nsys.exit(2)')
        result = self.tool_check()
        self.assertEqual("probe_failed", result["status"])
        self.assertEqual("probe_exit_nonzero", result["reason"])

    def test_probe_does_not_inherit_user_config_or_credentials(self):
        self.fixture("httpx", 'import os\nassert "HTTP_PROXY" not in os.environ\nassert "PYTHONPATH" not in os.environ\nassert "FIXTURE_TOKEN" not in os.environ\nassert os.environ["HOME"] != "/task-home"\nassert os.getcwd() == "/"\nprint("Version: 1.2.3")')
        with mock.patch.dict(os.environ, {
            "HTTP_PROXY": "https://fixture.invalid", "PYTHONPATH": "/task-modules",
            "FIXTURE_TOKEN": "fixture-only", "HOME": "/task-home",
        }):
            result = self.tool_check()
        self.assertEqual("ready", result["status"])

    def test_unrecognized_or_ambiguous_versions_are_not_ready(self):
        for output in ("", "version check unsupported", "Version: 1.2.3\\nVersion: 9.9.9"):
            with self.subTest(output=output):
                self.fixture("httpx", f'print("{output}")')
                result = self.tool_check()
                self.assertEqual("probe_failed", result["status"])
                self.assertEqual("version_unrecognized_or_ambiguous", result["reason"])

    def test_changed_binary_is_rejected_before_execution(self):
        self.paths["httpx"].write_text(self.paths["httpx"].read_text() + "# changed\n")
        with mock.patch.object(inventory, "run_version_probe") as probe:
            result = self.tool_check()
        self.assertEqual("probe_failed", result["status"])
        self.assertEqual("binary_checksum_mismatch", result["reason"])
        probe.assert_not_called()

    def test_manifest_cannot_choose_executable_or_skip_checksum(self):
        for key, value in (("path", "/tmp/task-chosen-command"), ("sha256", None), ("version", None)):
            with self.subTest(key=key):
                original = self.manifest["tools"]["httpx"][key]
                self.manifest["tools"]["httpx"][key] = value
                with mock.patch.object(inventory, "run_version_probe") as probe:
                    result = self.tool_check()
                self.assertEqual("probe_failed", result["status"])
                self.assertEqual("invalid_manifest_entry", result["reason"])
                probe.assert_not_called()
                self.manifest["tools"]["httpx"][key] = original

    def test_invalid_manifests_do_not_execute_probes(self):
        for data in (None, "{", "[]", '{"schema_version":2,"tools":{}}', "x" * (inventory.MAX_MANIFEST_BYTES + 1)):
            with self.subTest(data_length=None if data is None else len(data)):
                if data is None:
                    self.manifest_path.unlink(missing_ok=True)
                else:
                    self.manifest_path.write_text(data)
                with mock.patch.object(inventory, "run_version_probe") as probe:
                    result = inventory.collect_inventory()
                self.assertFalse(result["ready"])
                self.assertTrue(all(check["status"] == "probe_failed" for check in result["tools"].values()))
                probe.assert_not_called()

    def test_non_executable_and_symlink_are_not_ready(self):
        self.paths["httpx"].chmod(0o644)
        self.assertEqual("not_executable", self.tool_check()["reason"])
        self.paths["httpx"].unlink()
        self.paths["httpx"].symlink_to(self.paths["nuclei"])
        self.assertEqual("probe_failed", self.tool_check()["status"])

    def test_templates_need_marker_and_real_readable_yaml(self):
        marker = self.templates / inventory.TEMPLATE_MARKER
        marker.unlink()
        self.assertEqual("probe_failed", inventory.check_templates(self.manifest)["status"])
        marker.write_text("b" * 40)
        self.assertEqual("version_mismatch", inventory.check_templates(self.manifest)["status"])
        marker.write_text("a" * 40)
        (self.templates / "fixture.yaml").write_text("")
        self.assertEqual("probe_failed", inventory.check_templates(self.manifest)["status"])

    def test_unreadable_template_sample_is_not_ready(self):
        # A permission mock works under both root and an unprivileged CI user.
        with mock.patch.object(inventory, "readable_template_sample", side_effect=PermissionError):
            result = inventory.check_templates(self.manifest)
        self.assertEqual("probe_failed", result["status"])
        self.assertEqual("templates_unreadable_or_incomplete", result["reason"])

    def test_missing_template_directory_is_not_ready(self):
        for file in self.templates.iterdir():
            file.unlink()
        self.templates.rmdir()
        result = inventory.collect_inventory()
        self.assertFalse(result["ready"])
        self.assertEqual("missing", result["nuclei_templates"]["status"])

    def test_default_and_check_exit_nonzero_on_incomplete_inventory(self):
        self.paths["httpx"].unlink()
        for args in ([], ["--check"]):
            with self.subTest(args=args), contextlib.redirect_stdout(io.StringIO()) as output:
                code = inventory.main(args)
            self.assertEqual(1, code)
            self.assertFalse(json.loads(output.getvalue())["ready"])

    def test_cli_success_emits_json_and_no_arbitrary_path_override(self):
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(0, inventory.main(["--check"]))
        self.assertTrue(json.loads(output.getvalue())["ready"])
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as raised:
            inventory.main(["--manifest", "/tmp/task-manifest.json"])
        self.assertEqual(2, raised.exception.code)


if __name__ == "__main__":
    unittest.main()
