#!/usr/bin/env python3
"""Write the inventory of host metrics the pinned Collector emits, as seen by `weaver registry infer`.

Runs the otelcol-k8s release pinned in platform/manifest.json against a fixed hwmon tree,
points it at a local `weaver registry infer`, and reduces what infer observed to
platform/otelcol-inventory.json. Linux arm64 only (the pinned binaries are arm64 builds).

The scraper list and the resource_detection settings mirror Portal's render_collector_config
(palmimo_portal/core/telemetry.py in the palmimo-portal repository). Another repository owns
that function, so nothing here notices when its scraper list changes: update this file by hand.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import platform
import signal
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import yaml


REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_MANIFEST = REPO_ROOT / "platform/manifest.json"
DEFAULT_OUTPUT = REPO_ROOT / "platform/otelcol-inventory.json"
DEFAULT_HWMON_ROOT = REPO_ROOT / "tests/fixtures/otelcol-hwmon/sys"
COLLECTOR_PATH = "usr/local/bin/otelcol-k8s"
COLLECTOR_MEMBER = "otelcol-k8s"

WEAVER_VERSION = "0.29.0"
WEAVER_URL = f"https://github.com/open-telemetry/weaver/releases/download/v{WEAVER_VERSION}/weaver-aarch64-unknown-linux-gnu.tar.xz"
WEAVER_SHA256 = "bbafa201933209a192b19fdeab59593f58d0ee8d618e6ca3dae4132a037f91f6"
WEAVER_MEMBER = "weaver-aarch64-unknown-linux-gnu/weaver"

GRPC_PORT = 4317
ADMIN_PORT = 8080
# Weaver also opens an OTLP/HTTP listener, on 4318 by default: the port a robot's own Collector holds.
HTTP_PORT = 14318

# compression: none because infer's gRPC listener does not accept gzip, the exporter's default.
# Every scraper takes its default settings, as in Portal.
COLLECTOR_CONFIG = {
    "receivers": {
        "host_metrics": {
            "collection_interval": "1s",
            "scrapers": {
                name: {}
                for name in (
                    "cpu",
                    "memory",
                    "load",
                    "filesystem",
                    "network",
                    "paging",
                    "processes",
                    "system",
                    "hardware",
                )
            },
        }
    },
    "processors": {
        "resource_detection": {
            "detectors": ["system"],
            "system": {"hostname_sources": ["os"]},
            "override": False,
        }
    },
    "exporters": {
        "otlp_grpc": {
            "endpoint": f"127.0.0.1:{GRPC_PORT}",
            "compression": "none",
            "tls": {"insecure": True},
        }
    },
    "service": {
        "telemetry": {"metrics": {"level": "none"}},
        "pipelines": {
            "metrics": {
                "receivers": ["host_metrics"],
                "processors": ["resource_detection"],
                "exporters": ["otlp_grpc"],
            }
        },
    },
}


def normalize_registry(registry: dict[str, Any]) -> dict[str, Any]:
    """Reduce an infer registry to what a downstream consumer depends on.

    Attribute examples, briefs, stability and enum members vary with the host and the run,
    so they are dropped. infer writes no resource section: attribute keys that no metric
    references are the resource attributes.
    """
    attribute_types = {}
    for attribute in registry.get("attributes", []):
        kind = attribute["type"]
        attribute_types[attribute["key"]] = kind if isinstance(kind, str) else "enum"
    metrics = []
    referenced: set[str] = set()
    for metric in registry.get("metrics", []):
        keys = sorted(ref["ref"] for ref in metric.get("attributes", []))
        referenced.update(keys)
        metrics.append(
            {"name": metric["name"], "instrument": metric["instrument"], "unit": metric["unit"], "attributes": keys}
        )
    metrics.sort(key=lambda metric: metric["name"])
    return {
        "metrics": metrics,
        "resource_attributes": sorted(key for key in attribute_types if key not in referenced),
        "attribute_types": dict(sorted(attribute_types.items())),
    }


def render_inventory(registry: dict[str, Any]) -> str:
    return json.dumps(normalize_registry(registry), indent=2, sort_keys=True) + "\n"


def _download(url: str, sha256: str) -> bytes:
    with urllib.request.urlopen(url, timeout=120) as response:
        body = response.read()
    digest = hashlib.sha256(body).hexdigest()
    if digest != sha256:
        raise ValueError(f"{url}: sha256 {digest} does not match the pinned {sha256}")
    return body


def _fetch_binary(url: str, sha256: str, member: str, target: Path) -> None:
    archive = target.parent / f"{target.name}.archive"
    archive.write_bytes(_download(url, sha256))
    with tarfile.open(archive) as tar:
        extracted = tar.extractfile(member)
        if extracted is None:
            raise ValueError(f"{url}: {member} is not a file in the archive")
        target.write_bytes(extracted.read())
    target.chmod(0o755)
    archive.unlink()


def fetch_collector(manifest_path: Path, directory: Path) -> Path:
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    entry = next(e for e in manifest["owns"]["external_binaries"] if e["path"] == COLLECTOR_PATH)
    target = directory / "otelcol-k8s"
    _fetch_binary(entry["url"].format(version=entry["version"]), entry["sha256"], COLLECTOR_MEMBER, target)
    return target


def fetch_weaver(directory: Path) -> Path:
    target = directory / "weaver"
    _fetch_binary(WEAVER_URL, WEAVER_SHA256, WEAVER_MEMBER, target)
    return target


def _wait_for_port(port: int, process: subprocess.Popen[bytes], timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(f"weaver exited early with {process.returncode}")
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=1):
                return
        except OSError:
            time.sleep(0.2)
    raise RuntimeError(f"nothing listens on port {port} after {timeout:.0f}s")


def _stop_weaver(weaver: subprocess.Popen[bytes]) -> None:
    request = urllib.request.Request(f"http://127.0.0.1:{ADMIN_PORT}/stop", method="POST")
    with urllib.request.urlopen(request, timeout=10):
        pass
    weaver.wait(timeout=60)


def infer_registry(
    collector: Path, weaver_binary: Path, hwmon_root: Path, work: Path, duration: float
) -> dict[str, Any]:
    config = work / "collector.yaml"
    config.write_text(json.dumps(COLLECTOR_CONFIG), encoding="utf-8")
    output = work / "infer"
    weaver = subprocess.Popen(
        [
            str(weaver_binary),
            "registry",
            "infer",
            "-o",
            str(output),
            "--otlp-grpc-address",
            "127.0.0.1",
            "--otlp-grpc-port",
            str(GRPC_PORT),
            "--otlp-http-port",
            str(HTTP_PORT),
            "--admin-port",
            str(ADMIN_PORT),
            "--inactivity-timeout",
            "0",
        ]
    )
    try:
        _wait_for_port(GRPC_PORT, weaver)
        # HOST_SYS makes the hardware scraper read a fixed hwmon tree: a CI runner has no
        # temperature sensors, and the sensors a build host does have would change the inventory.
        environment = {**os.environ, "HOST_SYS": str(hwmon_root)}
        with _running(collector, config, environment) as running:
            time.sleep(duration)
            if running.poll() is not None:
                raise RuntimeError(f"Collector exited early with {running.returncode}")
        _stop_weaver(weaver)
    finally:
        if weaver.poll() is None:
            weaver.kill()
            weaver.wait()
    return yaml.safe_load((output / "registry.yaml").read_text(encoding="utf-8"))


@contextlib.contextmanager
def _running(collector: Path, config: Path, environment: dict[str, str]) -> Iterator[subprocess.Popen[bytes]]:
    process = subprocess.Popen([str(collector), "--config", str(config)], env=environment)
    try:
        yield process
    finally:
        if process.poll() is None:
            process.send_signal(signal.SIGINT)
        try:
            process.wait(timeout=30)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--hwmon-root", type=Path, default=DEFAULT_HWMON_ROOT, help="Value passed as HOST_SYS.")
    parser.add_argument("--duration", type=float, default=20.0, help="Seconds the Collector runs.")
    args = parser.parse_args(argv)
    if platform.system() != "Linux" or platform.machine() not in ("aarch64", "arm64"):
        print("error: the pinned binaries are linux arm64 builds", file=sys.stderr)
        return 1
    try:
        with tempfile.TemporaryDirectory() as temporary:
            work = Path(temporary)
            collector = fetch_collector(args.manifest, work)
            weaver = fetch_weaver(work)
            registry = infer_registry(collector, weaver, args.hwmon_root.resolve(), work, args.duration)
        text = render_inventory(registry)
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    args.out.write_text(text, encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
