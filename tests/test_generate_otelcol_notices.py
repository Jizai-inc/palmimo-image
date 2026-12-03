"""Offline generation checks and the shipped Collector notice inventory contract."""

from __future__ import annotations

import importlib.util
import json
import re
import sys
from pathlib import Path
from types import ModuleType
from urllib.parse import unquote

import pytest


REPO_ROOT = Path(__file__).resolve().parents[1]
DOC_DIR = REPO_ROOT / "platform/files/usr/share/doc/palmimo-otelcol"
BOOT_DIR = REPO_ROOT / "files/boot/firmware/licenses/otelcol"


def _load_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "generate_otelcol_notices", REPO_ROOT / "tools/generate_otelcol_notices.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


notices = _load_module()


def _sbom(path: Path, modules: list[str], distribution: str = "otelcol-k8s") -> Path:
    packages: list[dict] = [
        {"externalRefs": [{"referenceType": "purl", "referenceLocator": f"pkg:golang/{module.replace('+', '%2B')}"}]}
        for module in modules
    ]
    packages.append({"name": f"{distribution}_1.2.3_linux_arm64.tar.gz"})
    path.write_text(json.dumps({"name": f"{distribution}_1.2.3_linux_arm64.tar.gz", "packages": packages}))
    return path


def _module(path: Path, files: dict[str, bytes]) -> Path:
    path.mkdir()
    for name, body in files.items():
        (path / name).write_bytes(body)
    return path


def test_identical_license_bytes_are_printed_once_with_all_modules(tmp_path: Path) -> None:
    modules = ["example.org/b@v2.0.0", "example.org/a@v1.0.0+incompatible"]
    source = _sbom(tmp_path / "sbom.json", modules)
    body = b"Copyright example authors\nPermission granted.\xff\n"
    dirs = {
        modules[0]: _module(tmp_path / "b", {"licence.md": body}),
        modules[1]: _module(tmp_path / "a", {"LICENSE.txt": body, "COPYING": body}),
    }
    out = tmp_path / "notices.txt"
    assert notices.main(["--sbom", str(source), "--out", str(out)], download=dirs.__getitem__) == 0
    output = out.read_bytes()
    assert output.count(body) == 1
    license_section = output.split(b"License text\n", 1)[1].split(body, 1)[0]
    for module in modules:
        assert module.encode() in license_section


@pytest.mark.parametrize("filename", ["NOTICE.txt", "patents"])
def test_notices_and_patents_are_retained_for_each_module(tmp_path: Path, filename: str) -> None:
    modules = ["example.org/a@v1.0.0", "example.org/b@v1.0.0"]
    source = _sbom(tmp_path / "sbom.json", modules)
    body = b"Additional attribution for this module.\n"
    dirs = {
        m: _module(tmp_path / str(i), {"LICENSE": b"License body\n", filename: body}) for i, m in enumerate(modules)
    }
    out = tmp_path / "notices.txt"
    assert notices.main(["--sbom", str(source), "--out", str(out)], download=dirs.__getitem__) == 0
    output = out.read_bytes()
    assert output.count(body) == len(modules)
    for module in modules:
        assert f"{module} / {filename}\n".encode() + body in output


@pytest.mark.parametrize("allowed", [False, True])
def test_all_missing_licenses_must_be_explicitly_allowed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], allowed: bool
) -> None:
    modules = ["example.org/a@v1.0.0", "example.org/b@v2.0.0"]
    source = _sbom(tmp_path / "sbom.json", modules)
    (tmp_path / "LICENSE").write_text("Parent license must not be used")
    dirs = {
        modules[0]: _module(tmp_path / "a", {"LICENSE": b" \n", "NOTICE": b"Attribution only"}),
        modules[1]: _module(tmp_path / "b", {}),
    }
    nested = dirs[modules[1]] / "nested"
    nested.mkdir()
    (nested / "LICENSE").write_text("Nested license must not be used")
    allow = tmp_path / "allow.txt"
    allow.write_text("\n".join(f"{m} # Reviewed exception for this version" for m in modules) if allowed else "")
    out = tmp_path / "notices.txt"
    out.write_bytes(b"Previous notices\n")
    result = notices.main(
        ["--sbom", str(source), "--out", str(out), "--allow-file", str(allow)], download=dirs.__getitem__
    )
    assert result == (0 if allowed else 1)
    if allowed:
        output = out.read_text()
        for module in modules:
            assert f"Module: {module}\n" in output
    else:
        errors = capsys.readouterr().err
        for module in modules:
            assert module in errors
        assert out.read_bytes() == b"Previous notices\n"


def test_output_order_is_stable_across_sbom_order_and_repeated_runs(tmp_path: Path) -> None:
    modules = ["example.org/c@v1.0.0", "example.org/b@v1.0.0", "example.org/a@v1.0.0"]
    dirs = {
        m: _module(tmp_path / str(i), {"LICENSE": b"Shared\n" if i != 1 else b"Different\n", "NOTICE": b"Notice\n"})
        for i, m in enumerate(modules)
    }
    source = tmp_path / "sbom.json"
    out = tmp_path / "notices.txt"
    outputs = []
    for order in [modules, modules, list(reversed(modules))]:
        _sbom(source, order)
        assert notices.main(["--sbom", str(source), "--out", str(out)], download=dirs.__getitem__) == 0
        outputs.append(out.read_bytes())
    assert outputs[0] == outputs[1]
    # The provenance checksum identifies the input bytes, including package order.
    normalized = [re.sub(rb"SBOM SHA256: [0-9a-f]{64}", b"SBOM SHA256: <input>", output) for output in outputs]
    assert normalized[0] == normalized[2]


def test_shipped_notice_modules_match_sbom() -> None:
    paths = [DOC_DIR / "THIRD_PARTY_NOTICES.txt", BOOT_DIR / "THIRD_PARTY_NOTICES.txt"]
    if not any(path.exists() for path in paths):
        pytest.skip("生成待ち")
    sbom = json.loads((DOC_DIR / "sbom.spdx.json").read_text())
    expected = {
        unquote(ref["referenceLocator"].removeprefix("pkg:golang/").split("?", 1)[0].split("#", 1)[0])
        for package in sbom["packages"]
        for ref in package.get("externalRefs", [])
        if ref.get("referenceType") == "purl" and ref["referenceLocator"].startswith("pkg:golang/")
    }
    for path in paths:
        inventory = path.read_bytes().split(b"Module inventory\n", 1)[1].split(b"\n\n", 1)[0]
        actual = {module.decode() for module in re.findall(rb"^Module: (.+)$", inventory, flags=re.MULTILINE)}
        assert actual == expected


@pytest.mark.parametrize("allowed", [False, True])
def test_download_exceptions_require_an_explicit_allow_entry(tmp_path: Path, allowed: bool) -> None:
    module = "example.org/generated-main@v1.0.0"
    source = _sbom(tmp_path / "sbom.json", [module])
    allow = tmp_path / "allow.txt"
    reason = "Build-generated module covered by the bundled LICENSE"
    allow.write_text(f"{module} # {reason}\n" if allowed else "")
    calls = []

    def download(name: str) -> Path:
        calls.append(name)
        raise ValueError("Module cannot be downloaded")

    out = tmp_path / "notices.txt"
    out.write_bytes(b"Previous notices\n")
    result = notices.main(["--sbom", str(source), "--out", str(out), "--allow-file", str(allow)], download=download)
    assert result == (0 if allowed else 1)
    assert calls == ([] if allowed else [module])
    if allowed:
        assert f"License text exception: {module}\n{reason}\n" in out.read_text()
    else:
        assert out.read_bytes() == b"Previous notices\n"


@pytest.mark.parametrize("distribution", ["otelcol-k8s", "otelcol-custom"])
def test_notice_header_identifies_sbom_distribution_and_version(tmp_path: Path, distribution: str) -> None:
    module = "example.org/a@v1.0.0"
    source = _sbom(tmp_path / "sbom.json", [module], distribution)
    directory = _module(tmp_path / "a", {"LICENSE": b"License body\n"})
    out = tmp_path / "notices.txt"
    result = notices.main(["--sbom", str(source), "--out", str(out)], download={module: directory}.__getitem__)
    assert result == 0
    assert out.read_text().splitlines()[0] == f"Third-party notices for {distribution} 1.2.3"


def test_the_standard_library_is_fetched_as_its_toolchain_module(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    requested: list[str] = []

    def fake_run(argv: list[str], **_: object) -> object:
        requested.append(argv[-1])
        return type("Result", (), {"stdout": json.dumps({"Dir": str(tmp_path)})})()

    monkeypatch.setattr(notices.subprocess, "run", fake_run)
    notices.download_module("stdlib@1.27.4")
    notices.download_module("example.com/a@v1.0.0")
    assert requested == ["golang.org/toolchain@v0.0.1-go1.27.4.linux-amd64", "example.com/a@v1.0.0"]
