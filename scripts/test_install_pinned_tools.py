#!/usr/bin/env python3
"""Offline installer regression tests: real archives/hashes, fake curl and git.

No security tool is executed and no upstream service is contacted. These tests
check the install contract; the built images still need their own smoke tests.
"""

import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
import zipfile


SCRIPTS = Path(__file__).resolve().parent
TOOLS = ("nuclei", "httpx", "katana", "subfinder", "ffuf", "dalfox")
WORKER_TOOLS = {"nuclei", "httpx", "katana"}


class InstallPinnedToolsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        for command in ("sh", "unzip", "tar", "install", "sha256sum"):
            if shutil.which(command) is None:
                raise unittest.SkipTest(f"installer test needs {command}")
        cls.tmp = tempfile.TemporaryDirectory(prefix="artex-tools-test-")
        cls.addClassCleanup(cls.tmp.cleanup)
        cls.root = Path(cls.tmp.name)
        cls.bindir = cls.root / "bin"
        cls.assets = cls.root / "assets"
        cls.bindir.mkdir()
        cls.assets.mkdir()
        cls.pins = dict(re.findall(
            r"^([A-Z0-9_]+)=\$\{[A-Z0-9_]+:-([^}]+)\}$",
            (SCRIPTS / "tool-versions.env").read_text(), re.MULTILINE,
        ))
        cls.digests = {}
        cls.asset_names = {}
        for arch in ("amd64", "arm64"):
            for name in TOOLS:
                version = cls.pins[name.upper() + "_VERSION"]
                payload = f"fixture {name} {version} {arch}\n".encode()
                if name == "dalfox":
                    suffix = "x86_64" if arch == "amd64" else "aarch64"
                    asset = f"dalfox-{version}-linux-{suffix}-musl.tar.gz"
                else:
                    ext = "tar.gz" if name == "ffuf" else "zip"
                    asset = f"{name}_{version.removeprefix('v')}_linux_{arch}.{ext}"
                target = cls.assets / asset
                if asset.endswith(".zip"):
                    with zipfile.ZipFile(target, "w") as archive:
                        archive.writestr(name, payload)
                else:
                    with tarfile.open(target, "w:gz") as archive:
                        entry = tarfile.TarInfo(name)
                        entry.size, entry.mode = len(payload), 0o755
                        archive.addfile(entry, io.BytesIO(payload))
                cls.asset_names[name, arch] = asset
                key = name.upper() + "_SHA256_" + arch.upper()
                cls.digests[key] = hashlib.sha256(target.read_bytes()).hexdigest()

        cls.stub("curl", '''import os, shutil, sys
from pathlib import Path
args = sys.argv[1:]
url = next(a for a in args if a.startswith("https://"))
with open(os.environ["FIXTURE_LOG"], "a") as f:
    f.write("download " + url + "\\n")
shutil.copyfile(Path(os.environ["FIXTURE_ASSETS"]) / url.rsplit("/", 1)[-1],
                args[args.index("-o") + 1])
''')
        cls.stub("git", '''import os, sys
from pathlib import Path
args = sys.argv[1:]
if args[0] == "clone":
    dest = Path(args[-1])
    dest.mkdir(parents=True)
    (dest / ".git").mkdir()
    with open(os.environ["FIXTURE_LOG"], "a") as f:
        f.write("clone " + args[-2] + "\\n")
    if dest.name == "nuclei-templates":
        first = dest / "0.yaml"
        first.write_text("id: fixture\\n")
        for i in range(1, 10001):
            os.link(first, dest / (str(i) + ".yaml"))
    else:
        (dest / "sqlmap.py").write_text("# fixture only\\n")
elif args[0] == "-C" and args[-2:] == ["rev-parse", "HEAD"]:
    key = "FIXTURE_TEMPLATE_COMMIT" if Path(args[1]).name == "nuclei-templates" else "FIXTURE_SQLMAP_COMMIT"
    print(os.environ[key])
else:
    raise SystemExit("unexpected git arguments: " + str(args))
''')
        for command in ("unzip", "tar"):
            real = shutil.which(command)
            cls.stub(command, f'''import os, sys
with open(os.environ["FIXTURE_LOG"], "a") as f:
    f.write("extract {command}\\n")
os.execv({real!r}, [{real!r}] + sys.argv[1:])
''')

    @classmethod
    def stub(cls, name, code):
        path = cls.bindir / name
        path.write_text(f"#!{sys.executable}\n" + code)
        path.chmod(0o755)

    def run_installer(self, profile="worker", arch="amd64", overrides=None):
        case = Path(tempfile.mkdtemp(dir=self.root))
        dest, log = case / "image", case / "events.log"
        log.touch()
        # A minimal environment also prevents ambient build overrides from
        # weakening a fixture. Only the two command stubs can fetch inputs.
        env = {
            "PATH": str(self.bindir) + os.pathsep + os.environ.get("PATH", ""),
            "HOME": str(case), "LC_ALL": "C", **self.digests,
            "FIXTURE_ASSETS": str(self.assets), "FIXTURE_LOG": str(log),
            "FIXTURE_TEMPLATE_COMMIT": self.pins["NUCLEI_TEMPLATES_COMMIT"],
            "FIXTURE_SQLMAP_COMMIT": self.pins["SQLMAP_COMMIT"],
            **(overrides or {}),
        }
        proc = subprocess.run(
            ["sh", str(SCRIPTS / "install-pinned-tools.sh"), profile, arch, str(dest)],
            env=env, text=True, capture_output=True, timeout=30,
        )
        return dest, log.read_text(), proc

    def test_profile_and_architecture_contract(self):
        for profile in ("worker", "panel"):
            for arch in ("amd64", "arm64"):
                with self.subTest(profile=profile, arch=arch):
                    dest, log, proc = self.run_installer(profile, arch)
                    self.assertEqual(proc.returncode, 0, proc.stderr)
                    manifest_path = dest / "opt/artex/tool-manifest.json"
                    manifest = json.loads(manifest_path.read_text())
                    expected = set(TOOLS) if profile == "panel" else WORKER_TOOLS
                    self.assertEqual(set(manifest["tools"]), expected)
                    self.assertEqual({p.name for p in (dest / "out").iterdir()}, expected)
                    self.assertEqual((manifest["profile"], manifest["architecture"]), (profile, arch))
                    for name, item in manifest["tools"].items():
                        self.assertEqual(item["sha256"], hashlib.sha256((dest / "out" / name).read_bytes()).hexdigest())
                        self.assertEqual(item["archive_sha256"], self.digests[name.upper() + "_SHA256_" + arch.upper()])
                        self.assertEqual(item["version"], self.pins[name.upper() + "_VERSION"].removeprefix("v"))
                        self.assertIn(self.asset_names[name, arch], log)
                    marker = dest / "opt/nuclei-templates/.artex-template-commit"
                    self.assertEqual(marker.read_text().strip(), manifest["nuclei_templates"]["commit"])
                    self.assertFalse(manifest_path.stat().st_mode & 0o222)
                    self.assertFalse(marker.stat().st_mode & 0o222)
                    self.assertEqual((dest / "opt/sqlmap/sqlmap.py").exists(), profile == "panel")

    def test_checksum_failure_precedes_extraction(self):
        dest, log, proc = self.run_installer(overrides={"NUCLEI_SHA256_AMD64": "0" * 64})
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("checksum mismatch", proc.stderr)
        self.assertNotIn("extract ", log)
        self.assertNotIn("clone ", log)
        self.assertFalse((dest / "out/nuclei").exists())

    def test_moved_tags_cannot_publish_manifest(self):
        for profile, key, tool in (("worker", "TEMPLATE", "nuclei-templates"), ("panel", "SQLMAP", "sqlmap")):
            with self.subTest(tool=tool):
                dest, _, proc = self.run_installer(profile, overrides={f"FIXTURE_{key}_COMMIT": "0" * 40})
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn(f"{tool} commit mismatch", proc.stderr)
                self.assertFalse((dest / "opt/artex/tool-manifest.json").exists())

    def test_invalid_architecture_or_version_cannot_download(self):
        for arch, overrides in (("riscv64", {}), ("amd64", {"NUCLEI_VERSION": "v3.11.1\nunsafe"})):
            with self.subTest(arch=arch, overrides=overrides):
                _, log, proc = self.run_installer(arch=arch, overrides=overrides)
                self.assertNotEqual(proc.returncode, 0)
                self.assertEqual(log, "")


if __name__ == "__main__":
    unittest.main(verbosity=2)
