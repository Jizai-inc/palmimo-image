#!/usr/bin/env python3
"""Generate Collector dependency notices from an SPDX SBOM using Go's module cache.

Download verification and cache settings are handled by `go mod download`.
Modules are searched recursively, excluding hidden and testdata directories.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from urllib.parse import unquote


DEFAULT_ALLOW_FILE = Path(__file__).resolve().parents[1] / "oss-otelcol-license-missing-allow.txt"
LICENSE_FILE = re.compile(r"^(LICENSE|LICENCE|COPYING|COPYRIGHT)", re.IGNORECASE)
NOTICE_FILE = re.compile(r"^(NOTICE|PATENTS)", re.IGNORECASE)


def download_module(module: str) -> Path:
    name, _, version = module.rpartition("@")
    # SPDX lists the Go standard library as stdlib@<go version>. It is not a module, but
    # the toolchain module for that Go release holds the same tree, LICENSE included, and
    # `go mod download` verifies it like any other module.
    source = f"golang.org/toolchain@v0.0.1-go{version}.linux-amd64" if name == "stdlib" else module
    environment = {
        **os.environ,
        **dict.fromkeys(("GOFLAGS", "GONOSUMDB", "GONOSUMCHECK", "GOPRIVATE", "GOINSECURE"), ""),
        "GOSUMDB": "sum.golang.org",
        "GOPROXY": "https://proxy.golang.org",
        # Values saved with `go env -w` would otherwise fill the emptied variables back in.
        "GOENV": "off",
    }
    result = subprocess.run(
        ["go", "mod", "download", "-json", source],
        check=False,
        capture_output=True,
        text=True,
        errors="replace",
        env=environment,
    )
    try:
        response = json.loads(result.stdout)
    except json.JSONDecodeError:
        response = {}
    if result.returncode or response.get("Error"):
        reason = response.get("Error") or result.stderr.strip() or result.stdout.strip() or f"exit {result.returncode}"
        raise ValueError(f"{module}: {reason}")
    directory = Path(response["Dir"])
    if not directory.is_dir():
        raise ValueError(f"{module}: module directory not found: {directory}")
    return directory


def _modules(sbom: dict) -> list[str]:
    modules = set()
    for package in sbom["packages"]:
        for ref in package.get("externalRefs", []):
            locator = ref.get("referenceLocator", "")
            if ref.get("referenceType") != "purl" or not locator.startswith("pkg:golang/"):
                continue
            module = unquote(locator.removeprefix("pkg:golang/").split("?", 1)[0].split("#", 1)[0])
            name, separator, version = module.rpartition("@")
            if not name or not separator or not version:
                raise ValueError(f"Go package URL has no module version: {locator}")
            modules.add(module)
    return sorted(modules)


def _allowed_modules(path: Path) -> dict[str, str]:
    allowed = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        name, _, reason = raw_line.partition("#")
        name, reason = name.strip(), reason.strip()
        if not name:
            continue
        if not reason:
            raise ValueError(f"{path}: missing reason for {name}")
        allowed[name] = reason
    return allowed


def generate_notices(
    sbom_path: Path,
    output_path: Path,
    allow_file: Path = DEFAULT_ALLOW_FILE,
    *,
    download: Callable[[str], Path] = download_module,
) -> None:
    """Write notices after every module has a license text or a reviewed exception.

    The download callback receives module@version and returns its local directory.
    Failure leaves an existing output untouched until collection has completed.
    """
    source = sbom_path.read_bytes()
    sbom = json.loads(source)
    modules = _modules(sbom)
    allowed = _allowed_modules(allow_file)
    stale = sorted(set(allowed) - set(modules))
    if stale:
        raise ValueError("Allowed modules absent from SBOM:\n" + "\n".join(stale))
    licenses: dict[bytes, set[str]] = {}
    notices: list[tuple[str, str, bytes]] = []
    missing = []
    for module in modules:
        if module in allowed:
            missing.append(module)
            continue
        directory = download(module)
        has_license = False
        for root, directories, filenames in os.walk(directory):
            directories[:] = sorted(d for d in directories if not d.startswith(".") and "testdata" not in d.casefold())
            for filename in sorted(filenames):
                path = Path(root) / filename
                if not path.is_file():
                    continue
                relative = path.relative_to(directory)
                label = f"{module} / {relative.as_posix()}"
                in_licenses = any(part.casefold() == "licenses" for part in relative.parts[:-1])
                if LICENSE_FILE.match(filename) or in_licenses:
                    body = path.read_bytes()
                    if body.strip():
                        licenses.setdefault(body, set()).add(label)
                        has_license = True
                elif NOTICE_FILE.match(filename):
                    notices.append((module, relative.as_posix(), path.read_bytes()))
        if not has_license:
            missing.append(module)
    unallowed = [module for module in missing if module not in allowed]
    if unallowed:
        raise ValueError("Missing license text (not allowed):\n" + "\n".join(unallowed))

    artifact = sbom["name"]
    match = re.fullmatch(r"([^_]+)_([^_]+)_.+\.tar\.gz", artifact)
    if not match:
        raise ValueError(f"Cannot determine Collector distribution and version from SPDX name: {artifact}")
    header = [
        f"Third-party notices for {match[1]} {match[2]}",
        f"SBOM SHA256: {hashlib.sha256(source).hexdigest()}",
        "Generate: uv run tools/generate_otelcol_notices.py --sbom <sbom.spdx.json> --out <THIRD_PARTY_NOTICES.txt>",
        "",
        "Module inventory",
        *(f"Module: {module}" for module in modules),
        "",
    ]
    chunks = [("\n".join(header) + "\n").encode()]
    for module in missing:
        chunks.append(f"License text exception: {module}\n{allowed[module]}\n\n".encode())
    for body, users in sorted(licenses.items(), key=lambda item: (min(item[1]), tuple(sorted(item[1])), item[0])):
        chunks.append(("License text\n" + "\n".join(sorted(users)) + "\n\n----\n").encode())
        chunks.extend([body, b"\n\n"])
    for module, filename, body in notices:
        chunks.extend([f"{module} / {filename}\n".encode(), body, b"\n\n"])
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_bytes(b"".join(chunks))


def main(argv: list[str] | None = None, *, download: Callable[[str], Path] = download_module) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sbom", required=True, type=Path, help="Upstream SPDX SBOM path.")
    parser.add_argument("--out", required=True, type=Path, help="Output THIRD_PARTY_NOTICES.txt path.")
    parser.add_argument("--allow-file", default=DEFAULT_ALLOW_FILE, type=Path)
    args = parser.parse_args(argv)
    try:
        generate_notices(args.sbom, args.out, args.allow_file, download=download)
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
