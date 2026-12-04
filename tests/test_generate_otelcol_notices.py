"""Offline generation checks and the shipped Collector notice inventory contract."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import subprocess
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


@pytest.fixture(autouse=True)
def empty_default_allow_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    allow = tmp_path / "default-allow.txt"
    allow.write_text("")
    monkeypatch.setattr(notices, "DEFAULT_ALLOW_FILE", allow)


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
        target = path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(body)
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
    for label in [f"{modules[0]} / licence.md", f"{modules[1]} / LICENSE.txt", f"{modules[1]} / COPYING"]:
        assert label.encode() in license_section
    assert license_section.endswith(b"\n\n----\n")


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
    nested = dirs[modules[1]] / "testdata"
    nested.mkdir()
    (nested / "LICENSE").write_text("Excluded license must not be used")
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


def test_shipped_notices_match_manifest_and_sbom() -> None:
    sbom_bytes = (DOC_DIR / "sbom.spdx.json").read_bytes()
    assert sbom_bytes == (BOOT_DIR / "sbom.spdx.json").read_bytes()
    notice_bytes = (DOC_DIR / "THIRD_PARTY_NOTICES.txt").read_bytes()
    assert notice_bytes == (BOOT_DIR / "THIRD_PARTY_NOTICES.txt").read_bytes()
    sbom = json.loads(sbom_bytes)
    manifest = json.loads((REPO_ROOT / "platform/manifest.json").read_text())
    binary = next(e for e in manifest["owns"]["external_binaries"] if e["path"] == "usr/local/bin/otelcol-k8s")
    archive = next(package for package in sbom["packages"] if package["name"] == sbom["name"])
    archive_sha = next(c["checksumValue"] for c in archive["checksums"] if c["algorithm"].upper() == "SHA256")
    assert binary["sha256"] == archive_sha
    checksum = re.search(rb"^SBOM SHA256: ([a-f0-9]{64})$", notice_bytes, re.MULTILINE)
    assert checksum is not None
    assert checksum[1].decode() == hashlib.sha256(sbom_bytes).hexdigest()
    expected = {
        unquote(ref["referenceLocator"].removeprefix("pkg:golang/").split("?", 1)[0].split("#", 1)[0])
        for package in sbom["packages"]
        for ref in package.get("externalRefs", [])
        if ref.get("referenceType") == "purl" and ref["referenceLocator"].startswith("pkg:golang/")
    }
    inventory = notice_bytes.split(b"Module inventory\n", 1)[1].split(b"\n\n", 1)[0]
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
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps({"Dir": str(tmp_path)}), stderr="")

    monkeypatch.setattr(notices.subprocess, "run", fake_run)
    notices.download_module("stdlib@1.27.4")
    notices.download_module("example.com/a@v1.0.0")
    assert requested == ["golang.org/toolchain@v0.0.1-go1.27.4.linux-amd64", "example.com/a@v1.0.0"]


@pytest.mark.parametrize("license_path", ["COPYRIGHT", "third_party/component/LICENSE", "LICENSES/custom.txt"])
def test_recursive_licenses_keep_paths_and_exclude_hidden_and_testdata(tmp_path: Path, license_path: str) -> None:
    module = "example.org/a@v1.0.0"
    source = _sbom(tmp_path / "sbom.json", [module])
    directory = _module(
        tmp_path / "a",
        {
            license_path: b"Included license\n",
            "vendor/other/NOTICE": b"Included notice\n",
            "testdata/LICENSE": b"Excluded fixture license\n",
            "nested/my_TESTDATA_cases/COPYRIGHT": b"Excluded fixture license\n",
            ".hidden/LICENSE": b"Excluded hidden license\n",
            "LICENSES/.hidden/file": b"Excluded hidden license\n",
        },
    )
    out = tmp_path / "notices.txt"
    assert notices.main(["--sbom", str(source), "--out", str(out)], download={module: directory}.__getitem__) == 0
    output = out.read_bytes()
    assert f"{module} / {license_path}\n".encode() in output
    assert b"Included license\n" in output
    assert f"{module} / vendor/other/NOTICE\nIncluded notice\n".encode() in output
    assert b"Excluded" not in output


def test_stale_allow_entries_fail_before_download_and_preserve_output(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    source = _sbom(tmp_path / "sbom.json", ["example.org/a@v1.0.0"])
    stale = ["example.org/old-a@v1.0.0", "example.org/old-b@v2.0.0"]
    allow = tmp_path / "allow.txt"
    allow.write_text("\n".join(f"{module} # Reviewed exception" for module in stale))
    out = tmp_path / "notices.txt"
    out.write_bytes(b"Previous notices\n")

    def download(module: str) -> Path:
        pytest.fail(f"unexpected download: {module}")

    assert notices.main(["--sbom", str(source), "--out", str(out), "--allow-file", str(allow)], download=download) == 1
    errors = capsys.readouterr().err
    assert all(module in errors for module in stale)
    assert out.read_bytes() == b"Previous notices\n"


@pytest.mark.parametrize("json_error", [True, False])
def test_go_download_failure_reports_upstream_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, json_error: bool
) -> None:
    reason = "upstream verification refused this module"

    def fake_run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess:
        return subprocess.CompletedProcess(
            argv,
            1,
            stdout=json.dumps({"Error": reason}) if json_error else "not JSON",
            stderr="stderr fallback" if json_error else reason,
        )

    monkeypatch.setattr(notices.subprocess, "run", fake_run)
    with pytest.raises(ValueError, match=re.escape(reason)):
        notices.download_module("example.org/a@v1.0.0")


def test_go_download_overrides_verification_bypass_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    variables = ["GOFLAGS", "GONOSUMDB", "GONOSUMCHECK", "GOPRIVATE", "GOINSECURE", "GOSUMDB", "GOPROXY"]
    for variable in variables:
        monkeypatch.setenv(variable, "inherited-override")
    observed = tmp_path / "environment.json"
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    go = stubs / "go"
    go.write_text(
        "#!/usr/bin/env python3\nimport os,json\nfrom pathlib import Path\n"
        + f"Path({str(observed)!r}).write_text(json.dumps({{key: os.environ[key] for key in {[*variables, 'GOPATH', 'GOENV']!r}}}))\nprint(json.dumps({{'Dir': {str(tmp_path)!r}}}))\n"
    )
    go.chmod(0o755)
    monkeypatch.setenv("GOPATH", str(tmp_path / "caller-cache"))
    monkeypatch.setenv("PATH", f"{stubs}:" + os.environ["PATH"])
    notices.download_module("example.org/a@v1.0.0")
    environment = json.loads(observed.read_text())
    assert all(environment[variable] == "" for variable in variables[:5])
    assert environment["GOSUMDB"] == "sum.golang.org"
    assert environment["GOENV"] == "off"
    assert environment["GOPROXY"] == "https://proxy.golang.org"
    assert environment["GOPATH"] == str(tmp_path / "caller-cache")
