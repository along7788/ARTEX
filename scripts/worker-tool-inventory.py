#!/usr/bin/python3 -I
"""Offline inventory of the three pinned worker tools; never invokes a scan.

The manifest is build provenance, not a source of executable paths or arguments.
Only fixed version probes run, with automatic update checks disabled. JSON is
always emitted; exit 0 means every check is ready, exit 1 means an incomplete or
failed inventory. --check explicitly selects the same strict default behavior.
Template readiness checks the build marker and one readable, nonempty YAML file;
it does not rehash the complete template tree or establish assessment coverage.
"""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import selectors
import signal
import stat
import subprocess
import sys
import tempfile
import time


MANIFEST_PATH = Path("/opt/artex/tool-manifest.json")
TEMPLATE_PATH = Path("/opt/nuclei-templates")
TEMPLATE_MARKER = ".artex-template-commit"
TOOL_PATHS = {
    name: Path("/usr/local/bin") / name for name in ("nuclei", "httpx", "katana")
}
VERSION_ARGS = ("-version", "-duc")
PROBE_TIMEOUT_SECONDS = 3.0
MAX_PROBE_OUTPUT_BYTES = 16 * 1024
MAX_MANIFEST_BYTES = 64 * 1024
MAX_BINARY_BYTES = 512 * 1024 * 1024
TEMPLATE_SEARCH_SECONDS = 2.0
MAX_TEMPLATE_ENTRIES = 100000
ANSI_CONTROL_PATTERN = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
VERSION_PATTERN = re.compile(
    r"(?im)\b(?:nuclei\s+engine\s+version|current\s+version|"
    r"(?:httpx|katana)\s+version|version)\s*[:=]?\s*v?"
    r"([0-9]+\.[0-9]+\.[0-9]+(?:[-+][0-9A-Za-z.-]+)?)(?![0-9A-Za-z.+-])"
)
SEMVER_PATTERN = re.compile(r"v?([0-9]+\.[0-9]+\.[0-9]+(?:[-+][0-9A-Za-z.-]+)?)")
SHA256_PATTERN = re.compile(r"[a-f0-9]{64}")
COMMIT_PATTERN = re.compile(r"[a-f0-9]{40}")


def open_regular(path):
    """Reject special files and symlinks instead of blocking on them."""
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("not a regular file")
        return os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise


def read_small_file(path, limit):
    with open_regular(path) as source:
        data = source.read(limit + 1)
    if len(data) > limit:
        raise ValueError("file exceeds size limit")
    return data


def binary_sha256(path):
    with open_regular(path) as source:
        if os.fstat(source.fileno()).st_size > MAX_BINARY_BYTES:
            raise ValueError("binary exceeds size limit")
        digest = hashlib.sha256()
        total = 0
        while chunk := source.read(1024 * 1024):
            total += len(chunk)
            if total > MAX_BINARY_BYTES:
                raise ValueError("binary exceeds size limit")
            digest.update(chunk)
    return digest.hexdigest()


def load_manifest():
    manifest = json.loads(read_small_file(MANIFEST_PATH, MAX_MANIFEST_BYTES))
    if (not isinstance(manifest, dict) or type(manifest.get("schema_version")) is not int
            or manifest["schema_version"] != 1):
        raise ValueError("unsupported manifest schema")
    if not isinstance(manifest.get("tools"), dict):
        raise ValueError("manifest tools must be an object")
    return manifest


def stop_probe(process):
    # Kill the session even if the direct child has exited: inherited pipe handles
    # in descendants must not defeat the timeout or the output bound.
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    process.wait()


def run_version_probe(path):
    output = bytearray()
    error = None
    returncode = None
    # Do not inherit proxy, credential, plugin, or user configuration variables.
    # A disposable HOME also keeps version checks away from a user's tool config.
    with tempfile.TemporaryDirectory(prefix="artex-tool-inventory-") as home:
        env = {
            "PATH": "/usr/local/bin:/usr/bin:/bin",
            "HOME": home,
            "XDG_CONFIG_HOME": home + "/.config",
            "XDG_CACHE_HOME": home + "/.cache",
            "NUCLEI_TEMPLATES_DIR": str(TEMPLATE_PATH),
            "DISABLE_NUCLEI_TEMPLATES_PUBLIC_DOWNLOAD": "true",
            "LANG": "C",
            "LC_ALL": "C",
            "NO_COLOR": "1",
        }
        try:
            process = subprocess.Popen(
                [str(path), *VERSION_ARGS],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                cwd="/",
                env=env,
                start_new_session=True,
            )
        except OSError as exc:
            return {"error": "probe_start_failed", "detail": type(exc).__name__}
        deadline = time.monotonic() + PROBE_TIMEOUT_SECONDS
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(process.stdout, selectors.EVENT_READ)
                while selector.get_map():
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        error = "probe_timeout"
                        break
                    for key, _ in selector.select(remaining):
                        chunk = os.read(key.fd, min(4096, MAX_PROBE_OUTPUT_BYTES + 1 - len(output)))
                        if not chunk:
                            selector.unregister(key.fileobj)
                            continue
                        output.extend(chunk)
                        if len(output) > MAX_PROBE_OUTPUT_BYTES:
                            error = "probe_output_limit"
                            break
                    if error:
                        break
            if error is None:
                try:
                    returncode = process.wait(timeout=max(0, deadline - time.monotonic()))
                except subprocess.TimeoutExpired:
                    error = "probe_timeout"
        finally:
            stop_probe(process)
            process.stdout.close()
    result = {
        "returncode": returncode,
        "output": bytes(output[:MAX_PROBE_OUTPUT_BYTES]).decode("utf-8", errors="replace"),
    }
    if error:
        result["error"] = error
    elif returncode != 0:
        result["error"] = "probe_exit_nonzero"
    return result


def check_tool(name, manifest):
    path = TOOL_PATHS[name]
    result = {"path": str(path), "status": "probe_failed"}
    if not path.exists():
        return {**result, "status": "missing", "reason": "missing_executable"}
    entry = manifest.get("tools", {}).get(name)
    if not isinstance(entry, dict):
        return {**result, "reason": "missing_manifest_entry"}
    expected = entry.get("version")
    version = SEMVER_PATTERN.fullmatch(expected) if isinstance(expected, str) else None
    checksum = entry.get("sha256")
    if (entry.get("path") != str(path) or version is None
            or not isinstance(checksum, str) or SHA256_PATTERN.fullmatch(checksum) is None):
        return {**result, "reason": "invalid_manifest_entry"}
    result["expected_version"] = version.group(1)
    result["expected_sha256"] = checksum
    try:
        if not os.access(path, os.X_OK):
            return {**result, "reason": "not_executable"}
        result["observed_sha256"] = binary_sha256(path)
        if result["observed_sha256"] != checksum:
            return {**result, "reason": "binary_checksum_mismatch"}
        probe = run_version_probe(path)
    except (OSError, ValueError) as exc:
        return {**result, "reason": "probe_io_error", "detail": type(exc).__name__}
    result.update(probe)
    if "error" in probe:
        result["reason"] = result.pop("error")
        return result
    # ProjectDiscovery loggers may color the label or version itself. Normalize
    # only for parsing; retain the original bounded output for diagnostics.
    plain_output = ANSI_CONTROL_PATTERN.sub("", probe["output"])
    observed = set(VERSION_PATTERN.findall(plain_output))
    if len(observed) != 1:
        return {**result, "reason": "version_unrecognized_or_ambiguous"}
    result["observed_version"] = observed.pop()
    if result["observed_version"] != result["expected_version"]:
        return {**result, "status": "version_mismatch", "reason": "version_mismatch"}
    return {**result, "status": "ready"}


def readable_template_sample():
    deadline = time.monotonic() + TEMPLATE_SEARCH_SECONDS
    visited = 0

    def walk_error(error):
        raise error

    for directory, _, files in os.walk(TEMPLATE_PATH, followlinks=False, onerror=walk_error):
        if time.monotonic() >= deadline:
            raise ValueError("template search limit reached")
        for filename in files:
            visited += 1
            if visited > MAX_TEMPLATE_ENTRIES or time.monotonic() >= deadline:
                raise ValueError("template search limit reached")
            if not filename.endswith((".yaml", ".yml")):
                continue
            path = Path(directory) / filename
            if path.is_symlink():
                continue
            with open_regular(path) as source:
                if source.read(1):
                    return str(path.relative_to(TEMPLATE_PATH))
    raise ValueError("no readable nonempty YAML template")


def check_templates(manifest):
    result = {
        "path": str(TEMPLATE_PATH),
        "status": "probe_failed",
        "verification": "commit_marker_and_readable_yaml_sample",
    }
    if not TEMPLATE_PATH.exists():
        return {**result, "status": "missing", "reason": "templates_missing"}
    entry = manifest.get("nuclei_templates")
    if not isinstance(entry, dict):
        return {**result, "reason": "missing_manifest_entry"}
    commit = entry.get("commit")
    if (entry.get("path") != str(TEMPLATE_PATH) or not isinstance(commit, str)
            or COMMIT_PATTERN.fullmatch(commit) is None):
        return {**result, "reason": "invalid_manifest_entry"}
    result["expected_commit"] = commit
    try:
        if TEMPLATE_PATH.is_symlink() or not TEMPLATE_PATH.is_dir():
            return {**result, "reason": "invalid_template_directory"}
        observed = read_small_file(TEMPLATE_PATH / TEMPLATE_MARKER, 128).decode("ascii").strip()
        if COMMIT_PATTERN.fullmatch(observed) is None:
            return {**result, "reason": "invalid_template_marker"}
        result["observed_commit"] = observed
        if observed != commit:
            return {**result, "status": "version_mismatch", "reason": "template_commit_mismatch"}
        result["readable_yaml_sample"] = readable_template_sample()
    except (OSError, ValueError, UnicodeError) as exc:
        return {**result, "reason": "templates_unreadable_or_incomplete", "detail": type(exc).__name__}
    return {**result, "status": "ready"}


def collect_inventory():
    result = {"schema_version": 1, "manifest_path": str(MANIFEST_PATH), "ready": False}
    try:
        manifest = load_manifest()
    except (OSError, ValueError, UnicodeError) as exc:
        result["manifest_error"] = type(exc).__name__
        result["tools"] = {
            name: {"path": str(path), "status": "probe_failed", "reason": "manifest_unavailable"}
            for name, path in TOOL_PATHS.items()
        }
        result["nuclei_templates"] = {
            "path": str(TEMPLATE_PATH), "status": "probe_failed", "reason": "manifest_unavailable",
        }
        return result
    result["tools"] = {name: check_tool(name, manifest) for name in TOOL_PATHS}
    result["nuclei_templates"] = check_templates(manifest)
    result["ready"] = all(
        check["status"] == "ready"
        for check in [*result["tools"].values(), result["nuclei_templates"]]
    )
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="strict readiness check (also the default)")
    parser.parse_args(argv)
    result = collect_inventory()
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result["ready"] else 1


if __name__ == "__main__":
    sys.exit(main())
