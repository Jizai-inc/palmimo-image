"""Behavior contracts for the platform bundle (platform/) -- see
doc/design/palmimo-app-platform.md 2.8 (palmimo-devkit monorepo).

Account creation (useradd/groupadd/usermod) is exercised through
PALMIMO_FAKE_ACCOUNTS, never against the real account database -- these
tests never need root.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import pwd
import re
import runpy
import shutil
import stat
import subprocess
import sys
import tarfile
import time
import types
from collections.abc import Callable
from pathlib import Path

import pytest
from packaging.version import Version


REPO_ROOT = Path(__file__).resolve().parents[1]
PLATFORM_DIR = REPO_ROOT / "platform"
INSTALL_SH = PLATFORM_DIR / "install.sh"
MANIFEST_PATH = PLATFORM_DIR / "manifest.json"
VERIFY_TOOL = PLATFORM_DIR / "verify_platform.py"

APPLY_SCRIPT = REPO_ROOT / "apply-pi.sh"
PIGEN_STAGE_SCRIPT = REPO_ROOT / "pigen" / "stage-palmimo" / "05-app-platform" / "00-run.sh"
BUILD_BUNDLE_SCRIPT = REPO_ROOT / "tools" / "build_platform_bundle.py"

APP_UNIT = PLATFORM_DIR / "files" / "etc" / "systemd" / "system" / "palmimo-app@.service"
APP_SYNC_UNIT = PLATFORM_DIR / "files" / "etc" / "systemd" / "system" / "palmimo-app-sync@.service"
APP_DATA_PURGE_UNIT = APP_UNIT.with_name("palmimo-app-data-purge@.service")
APP_PURGE_UNIT = APP_UNIT.with_name("palmimo-app-purge@.service")
POLKIT_RULES = PLATFORM_DIR / "files" / "etc" / "polkit-1" / "rules.d" / "60-palmimo-app-platform.rules"
POLKIT_APP_DATA_PURGE_RULES = POLKIT_RULES.with_name("65-palmimo-app-data-purge.rules")
POLKIT_APP_PURGE_RULES = POLKIT_RULES.with_name("66-palmimo-app-purge.rules")
POLKIT_COMITUP_RULES = PLATFORM_DIR / "files" / "etc" / "polkit-1" / "rules.d" / "62-palmimo-portal-comitup.rules"
APP_SYNC_HELPER = PLATFORM_DIR / "files" / "usr" / "lib" / "palmimo" / "app-sync"
APP_LAUNCH_HELPER = PLATFORM_DIR / "files" / "usr" / "lib" / "palmimo" / "app-launch"
APP_DATA_PURGE_HELPER = APP_LAUNCH_HELPER.with_name("app-data-purge")
PREVIOUS_RELEASE_FILTER = REPO_ROOT / ".github" / "scripts" / "previous-platform-release.jq"

# Paths that would identify the platform's internals leaking into a script
# that is only supposed to call the installer.
_PLATFORM_INTERNAL_MARKERS = [
    "/usr/lib/palmimo",
    "polkit-1/rules.d/60-",
    "tmpfiles.d/palmimo",
    "journald.conf.d",
    "palmimo-app@",
]


def _stub_uv(tmp_path: Path, version: str | None = None) -> Path:
    stub = tmp_path / "fake-uv"
    version = version or json.loads(MANIFEST_PATH.read_text())["owns"]["external_binaries"][0]["version"]
    stub.write_text(f'#!/bin/sh\n[ "$1" = --version ] || exit 99\necho uv {version}\n', encoding="utf-8")
    stub.chmod(0o755)
    return stub


def _collector_entry(manifest: dict) -> dict:
    return next(e for e in manifest["owns"]["external_binaries"] if e["path"] == "usr/local/bin/otelcol-k8s")


def _offline_collector_bundle(source: Path, dest: Path) -> Path:
    shutil.copytree(source, dest, ignore=shutil.ignore_patterns("__pycache__"))
    manifest_path = dest / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    entry = _collector_entry(manifest)
    stub = dest.parent / "fake-otelcol"
    stub.write_text(f'#!/bin/sh\n[ "$1" = --version ] || exit 99\necho otelcol-k8s version {entry["version"]}\n')
    stub.chmod(0o755)
    archive = dest.parent / "otelcol.tar.gz"
    with (
        gzip.GzipFile(filename=str(archive), mode="wb", mtime=0) as compressed,
        tarfile.open(fileobj=compressed, mode="w") as tar,
    ):
        info = tar.gettarinfo(stub, arcname="otelcol-k8s")
        info.mtime = 0
        with stub.open("rb") as content:
            tar.addfile(info, content)
    entry["url"] = archive.as_uri()
    entry["sha256"] = hashlib.sha256(archive.read_bytes()).hexdigest()
    manifest_path.write_text(json.dumps(manifest))
    return dest


def _run_install(
    root: Path,
    fake_accounts: Path,
    uv_source: Path | None,
    *,
    command: str = "install",
    installer: Path = INSTALL_SH,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess:
    if command == "install" and not (extra_env or {}).get("PALMIMO_OTELCOL_SOURCE"):
        bundle = root.parent / "offline-platform"
        if bundle.exists():
            shutil.rmtree(bundle)
        installer = _offline_collector_bundle(installer.parent, bundle) / "install.sh"
    return subprocess.run(
        ["bash", str(installer), command, "--root", str(root)],
        env={
            "PATH": "/usr/bin:/bin:/usr/local/bin",
            "PALMIMO_FAKE_ACCOUNTS": str(fake_accounts),
            **({"PALMIMO_UV_SOURCE": str(uv_source)} if uv_source else {}),
            **(extra_env or {}),
        },
        capture_output=True,
        text=True,
    )


@pytest.mark.parametrize("installed_version", [None, "0.12.5", "0.13.5", "0.14.0"])
def test_install_converges_system_uv_to_pin(tmp_path: Path, installed_version: str | None) -> None:
    root = tmp_path / "root"
    dest = root / "usr/local/bin/uv"
    if installed_version:
        dest.parent.mkdir(parents=True)
        shutil.copy2(_stub_uv(tmp_path, installed_version), dest)
        dest.chmod(0o700)
    source = _stub_uv(tmp_path)
    result = _run_install(root, tmp_path / "accounts", source)
    assert result.returncode == 0, result.stderr
    assert subprocess.check_output([str(dest), "--version"]) == subprocess.check_output([str(source), "--version"])
    assert stat.S_IMODE(dest.stat().st_mode) == 0o755


@pytest.mark.skipif(
    shutil.which("dpkg", path="/usr/bin:/bin:/usr/local/bin") is None, reason="requires Debian version comparison"
)
@pytest.mark.parametrize(
    "installed_version,replace", [(None, True), ("0.12.5", True), ("0.13.5", False), ("0.14.0", False)]
)
def test_install_updates_only_older_user_uv(tmp_path: Path, installed_version: str | None, replace: bool) -> None:
    root = tmp_path / "root"
    dest = root / "home/user/.local/bin/uv"
    member_uv = root / "home/member/.local/bin/uv"
    member_uv.parent.mkdir(parents=True)
    member_uv.write_text("member-owned")
    before = b""
    if installed_version:
        dest.parent.mkdir(parents=True)
        shutil.copy2(_stub_uv(tmp_path, installed_version), dest)
        dest.chmod(0o700)
        before = dest.read_bytes()
    source = _stub_uv(tmp_path)
    result = _run_install(root, tmp_path / "accounts", source)
    assert result.returncode == 0, result.stderr
    assert dest.read_bytes() == (source.read_bytes() if replace else before)
    assert stat.S_IMODE(dest.stat().st_mode) == (0o755 if replace else 0o700)
    assert member_uv.read_text() == "member-owned"


@pytest.mark.skipif(os.geteuid() != 0, reason="requires root to assert target account ownership")
@pytest.mark.parametrize("existing_directories", [False, True])
def test_install_user_uv_creates_only_missing_directories_as_user(tmp_path: Path, existing_directories: bool) -> None:
    root = tmp_path / "root"
    (root / "etc").mkdir(parents=True)
    (root / "etc/passwd").write_text("root:x:0:0::/root:/bin/sh\nuser:x:1234:1234::/home/user:/bin/sh\n")
    (root / "etc/group").write_text("root:x:0:\nuser:x:1234:\n")
    home = root / "home/user"
    home.mkdir(parents=True)
    directories = (home / ".local", home / ".local/bin")
    if existing_directories:
        for directory in directories:
            directory.mkdir()
    result = subprocess.run(
        ["bash", str(INSTALL_SH), "uv", "--root", str(root)],
        env={"PATH": "/usr/bin:/bin:/usr/local/bin", "PALMIMO_UV_SOURCE": str(_stub_uv(tmp_path))},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    expected_id = 0 if existing_directories else 1234
    for directory in directories:
        assert (directory.stat().st_uid, directory.stat().st_gid) == (expected_id, expected_id)


@pytest.mark.skipif(os.geteuid() != 0, reason="requires root to install with target account ownership")
def test_offline_install_keeps_newer_user_uv(tmp_path: Path) -> None:
    root = tmp_path / "root"
    (root / "etc").mkdir(parents=True)
    (root / "etc/passwd").write_text("root:x:0:0::/root:/bin/sh\nuser:x:1234:1234::/home/user:/bin/sh\n")
    (root / "etc/group").write_text("root:x:0:\nuser:x:1234:\n")
    home_uv = root / "home/user/.local/bin/uv"
    home_uv.parent.mkdir(parents=True)
    (tmp_path / "newer").mkdir()
    newer = _stub_uv(tmp_path / "newer", "0.14.0")
    shutil.copy(newer, home_uv)
    result = subprocess.run(
        ["bash", str(INSTALL_SH), "uv", "--root", str(root)],
        env={"PATH": "/usr/bin:/bin:/usr/local/bin", "PALMIMO_UV_SOURCE": str(_stub_uv(tmp_path))},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert home_uv.read_bytes() == newer.read_bytes()


@pytest.mark.parametrize("source_version", ["0.12.5", "0.14.0"])
def test_install_rejects_unpinned_uv_source_without_replacing_binaries(tmp_path: Path, source_version: str) -> None:
    root = tmp_path / "root"
    dest = root / "usr/local/bin/uv"
    dest.parent.mkdir(parents=True)
    dest.write_text("existing")
    source = _stub_uv(tmp_path, source_version)
    result = _run_install(root, tmp_path / "accounts", source)
    assert result.returncode != 0
    assert dest.read_text() == "existing"
    assert not (root / "home/user/.local/bin/uv").exists()
    assert not (root / "var/lib/palmimo/platform/installed.json").exists()


@pytest.mark.parametrize("valid_hash", [False, True])
def test_install_checks_uv_archive_before_placing_binaries(tmp_path: Path, valid_hash: bool) -> None:
    bundle = tmp_path / "bundle"
    shutil.copytree(PLATFORM_DIR, bundle)
    archive = tmp_path / "uv.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        tar.add(_stub_uv(tmp_path), arcname="uv-aarch64-unknown-linux-gnu/uv")
    manifest_path = bundle / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    entry = manifest["owns"]["external_binaries"][0]
    entry["url"] = archive.as_uri()
    entry["sha256"] = hashlib.sha256(archive.read_bytes()).hexdigest() if valid_hash else "0" * 64
    manifest_path.write_text(json.dumps(manifest))
    root = tmp_path / "root"
    result = _run_install(root, tmp_path / "accounts", None, installer=bundle / "install.sh")
    assert (result.returncode == 0) == valid_hash, result.stderr
    for path in ("usr/local/bin/uv", "home/user/.local/bin/uv"):
        dest = root / path
        if valid_hash:
            assert dest.read_bytes() == (tmp_path / "fake-uv").read_bytes()
        else:
            assert not dest.exists()


def test_offline_install_does_not_upgrade_managed_python(tmp_path: Path) -> None:
    root = tmp_path / "root"
    for path in ("var/lib/palmimo/uv-python", "home/user/.local/share/uv/python"):
        interpreter = root / path / "cpython-3.12.14-linux-aarch64-gnu/bin/python3.12"
        interpreter.parent.mkdir(parents=True)
        interpreter.write_text("existing interpreter")
    result = _run_install(root, tmp_path / "accounts", _stub_uv(tmp_path))
    assert result.returncode == 0, result.stderr
    assert len(list(root.rglob("python3.12"))) == 2


def test_install_upgrades_only_populated_python_stores_without_bin_or_user_config(tmp_path: Path) -> None:
    stores = [tmp_path / name for name in ("shared-python", "user-python", "empty-python", "missing-python")]
    for store in stores[:2]:
        interpreter = store / "cpython-3.12.14-linux-aarch64-gnu/bin/python3.12"
        interpreter.parent.mkdir(parents=True)
        interpreter.touch()
    stores[2].mkdir()
    source = _stub_uv(tmp_path)
    version_script = source.read_text().replace(
        '[ "$1" = --version ] || exit 99',
        'if [ "$1" != --version ]; then\n  printf \'%s|%s|%s|%s\\n\' "$*" "$UV_PYTHON_INSTALL_DIR" "${UV_PYTHON_DOWNLOADS-unset}" "${UV_PYTHON_INSTALL_BIN-unset}" >> "$UPGRADE_LOG"\n  exit 0\nfi',
    )
    source.write_text(version_script)
    upgrade_log = tmp_path / "upgrades"
    result = _run_install(
        tmp_path / "root",
        tmp_path / "accounts",
        source,
        extra_env={
            "PALMIMO_UV_PYTHON_DIRS": "\n".join(map(str, stores)),
            "UV_PYTHON_DOWNLOADS": "never",
            "UPGRADE_LOG": str(upgrade_log),
        },
    )
    assert result.returncode == 0, result.stderr
    assert upgrade_log.read_text().splitlines() == [
        f"python upgrade --no-config|{store}|unset|0" for store in stores[:2]
    ]


def _tree_hash(root: Path) -> str:
    # Same walk as tools/compute_tree_hash.py, which the CI convergence
    # check (.github/workflows/ci.yml) uses instead of this pytest-only
    # helper.
    digest = hashlib.sha256()
    for path in sorted(p for p in root.rglob("*") if p.is_file()):
        digest.update(path.relative_to(root).as_posix().encode())
        digest.update(path.read_bytes())
    return digest.hexdigest()


@pytest.fixture()
def installed_root(tmp_path: Path) -> tuple[Path, Path, Path]:
    root = tmp_path / "root"
    root.mkdir()
    fake_accounts = tmp_path / "fake_accounts.txt"
    fake_accounts.touch()
    uv_source = _stub_uv(tmp_path)
    result = _run_install(root, fake_accounts, uv_source)
    assert result.returncode == 0, result.stderr
    return root, fake_accounts, uv_source


def test_install_twice_is_idempotent(installed_root: tuple[Path, Path, Path]) -> None:
    root, fake_accounts, uv_source = installed_root
    hash_before = _tree_hash(root)
    fake_accounts_before = fake_accounts.read_text(encoding="utf-8")

    result = _run_install(root, fake_accounts, uv_source)

    assert result.returncode == 0, result.stderr
    assert _tree_hash(root) == hash_before
    assert fake_accounts.read_text(encoding="utf-8") == fake_accounts_before


@pytest.mark.parametrize("directory", ["apps", "uv-cache"])
@pytest.mark.parametrize("existing_mode", [None, 0o2775])
def test_install_closes_private_app_storage(tmp_path: Path, directory: str, existing_mode: int | None) -> None:
    root = tmp_path / "root"
    root.mkdir()
    target = root / "var/lib/palmimo" / directory
    payload = target / "myapp" / "private-data"
    if existing_mode is not None:
        payload.parent.mkdir(parents=True)
        payload.write_bytes(b"keep app data")
        target.chmod(existing_mode)
    fake_accounts = tmp_path / "fake_accounts.txt"
    fake_accounts.touch()

    result = _run_install(root, fake_accounts, _stub_uv(tmp_path))

    assert result.returncode == 0, result.stderr
    assert stat.S_IMODE(target.stat().st_mode) == 0o2770
    if existing_mode is not None:
        assert payload.read_bytes() == b"keep app data"


@pytest.mark.parametrize("directory", ["apps", "uv-cache"])
def test_verify_detects_private_app_storage_open_to_others(
    installed_root: tuple[Path, Path, Path], directory: str
) -> None:
    root, fake_accounts, _uv_source = installed_root
    relative_path = f"var/lib/palmimo/{directory}"
    (root / relative_path).chmod(0o2775)

    result = _run_install(root, fake_accounts, Path(), command="verify")

    assert result.returncode == 1, result.stdout + result.stderr
    diffs = [json.loads(line) for line in result.stdout.splitlines()]
    assert {"kind": "mode", "path": relative_path, "expected": "2770", "actual": "2775"} in diffs


def test_install_declares_shared_resource_lock_directory(installed_root: tuple[Path, Path, Path]) -> None:
    root, _fake_accounts, _uv_source = installed_root
    entries = [line.split() for line in (root / "etc/tmpfiles.d/palmimo.conf").read_text().splitlines()]
    assert ["d", "/run/lock/palmimo", "1777", "root", "root", "-"] in entries


def test_app_unit_allows_shared_resource_lock_writes() -> None:
    unit = _parse_service_section(APP_UNIT)
    assert "/run/lock/palmimo" in unit.get("ReadWritePaths", [])


@pytest.mark.parametrize("backend", ["fake", "target"])
@pytest.mark.parametrize(
    "missing_user, missing_group",
    [
        (None, None),
        (None, "palmimo-apps"),
        ("palmimo-app", "video"),
        ("palmimo-app", "audio"),
        ("palmimo-app", "dialout"),
        ("palmimo-app", "palmimo-apps"),
        ("user", "palmimo-apps"),
        ("user", None),
    ],
)
def test_verify_detects_app_account_drift(
    installed_root: tuple[Path, Path, Path], backend: str, missing_user: str | None, missing_group: str | None
) -> None:
    root, fake_accounts, _uv_source = installed_root
    (root / "etc/passwd").write_text(
        "palmimo-otelcol:x:1237:1237::/nonexistent:/usr/sbin/nologin\n"
        + "palmimo-app:x:1236:1236::/nonexistent:/usr/sbin/nologin\n"
        + ("" if (missing_user, missing_group) == ("user", None) else "user:x:1234:1234::/home/user:/bin/sh\n")
    )
    group_lines = []
    for name, gid, members in [
        ("palmimo-apps", 1235, ["user", "palmimo-app"]),
        ("palmimo-otelcol", 1237, ["user"]),
        ("video", 44, ["palmimo-app"]),
        ("audio", 29, ["palmimo-app"]),
        ("dialout", 20, ["palmimo-app"]),
    ]:
        if name == missing_group:
            if missing_user is None:
                continue
            members.remove(missing_user)
        group_lines.append(f"{name}:x:{gid}:" + ",".join(members))
    (root / "etc/group").write_text("\n".join(group_lines) + "\n")
    env = {"PATH": "/usr/bin:/bin:/usr/local/bin"}
    if backend == "fake":
        lines = fake_accounts.read_text().splitlines()
        if missing_user is None and missing_group is not None:
            lines = [line for line in lines if line != f"groupadd --system {missing_group}"]
        elif missing_user == "user":
            lines = [line for line in lines if not (line.startswith("usermod ") and line.endswith(" user"))]
        elif missing_user == "palmimo-app":
            for i, line in enumerate(lines):
                if line.startswith("useradd ") and line.endswith(" palmimo-app"):
                    groups = line.split("--groups ")[1].split()[0]
                    lines[i] = line.replace(groups, ",".join(g for g in groups.split(",") if g != missing_group))
                    if missing_group == "palmimo-apps":
                        lines[i] = lines[i].replace("--gid palmimo-apps", "--gid app-primary")
        fake_accounts.write_text("\n".join(lines) + "\n")
        env["PALMIMO_FAKE_ACCOUNTS"] = str(fake_accounts)
    result = subprocess.run(
        ["bash", str(INSTALL_SH), "verify", "--root", str(root)],
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode in (0, 1), result.stdout + result.stderr
    diffs = [json.loads(line) for line in result.stdout.splitlines()]
    account_diffs = [d for d in diffs if d["kind"] in ("group_missing", "user_missing", "group_membership")]
    if missing_user is None and missing_group is None:
        assert account_diffs == [], result.stdout + result.stderr
    else:
        assert result.returncode == 1, result.stdout + result.stderr
        expected = (
            {"kind": "group_missing", "path": missing_group}
            if missing_user is None
            else {"kind": "user_missing", "path": missing_user}
            if missing_group is None
            else {"kind": "group_membership", "path": missing_user, "expected": missing_group}
        )
        assert expected in account_diffs


def test_install_fails_when_the_manifest_cannot_be_read(tmp_path: Path) -> None:
    shim_dir = tmp_path / "bin"
    shim_dir.mkdir()
    shim = shim_dir / "python3"
    shim.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    shim.chmod(0o755)
    root = tmp_path / "root"
    root.mkdir()
    fake_accounts = tmp_path / "fake_accounts.txt"
    fake_accounts.touch()

    result = subprocess.run(
        ["bash", str(INSTALL_SH), "install", "--root", str(root)],
        env={
            "PATH": f"{shim_dir}:/usr/bin:/bin:/usr/local/bin",
            "PALMIMO_FAKE_ACCOUNTS": str(fake_accounts),
            "PALMIMO_UV_SOURCE": str(_stub_uv(tmp_path)),
        },
        capture_output=True,
        text=True,
    )

    assert result.returncode != 0


def test_verify_passes_after_install(installed_root: tuple[Path, Path, Path]) -> None:
    root, fake_accounts, _uv_source = installed_root
    result = _run_install(root, fake_accounts, Path(), command="verify")
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout == ""


def test_app_data_storage_ownership_and_modes() -> None:
    directories = {entry["path"]: entry for entry in json.loads(MANIFEST_PATH.read_text())["owns"]["state_directories"]}
    for name, group, mode in [("app-data", "palmimo-apps", "2750"), ("app-data-trash", "user", "0700")]:
        entry = directories[f"var/lib/palmimo/{name}"]
        assert (entry["owner"], entry["group"], entry["mode"]) == ("user", group, mode)


def test_pigen_portal_tag_meets_platform_requirement() -> None:
    config = (REPO_ROOT / "pigen" / "config").read_text(encoding="utf-8")
    tag = re.search(r'^export PALMIMO_PORTAL_TAG="\$\{PALMIMO_PORTAL_TAG:-([^}]+)\}"$', config, re.MULTILINE)
    assert tag
    required = json.loads(MANIFEST_PATH.read_text())["requires_portal"]
    assert Version(tag[1]) >= Version(required)


def test_verify_reports_a_diff_when_an_owned_file_is_modified(installed_root: tuple[Path, Path, Path]) -> None:
    root, fake_accounts, _uv_source = installed_root
    tampered = root / "etc" / "tmpfiles.d" / "palmimo.conf"
    tampered.write_text(tampered.read_text(encoding="utf-8") + "# tampered\n", encoding="utf-8")

    result = _run_install(root, fake_accounts, Path(), command="verify")

    assert result.returncode != 0
    diffs = [json.loads(line) for line in result.stdout.splitlines()]
    assert any(d["path"] == "etc/tmpfiles.d/palmimo.conf" and d["kind"] == "content" for d in diffs)


def test_verify_reports_a_diff_when_an_owned_file_is_removed(installed_root: tuple[Path, Path, Path]) -> None:
    root, fake_accounts, _uv_source = installed_root
    removed = root / "etc" / "polkit-1" / "rules.d" / "60-palmimo-app-platform.rules"
    removed.unlink()

    result = _run_install(root, fake_accounts, Path(), command="verify")

    assert result.returncode != 0
    diffs = [json.loads(line) for line in result.stdout.splitlines()]
    assert any(
        d["path"] == "etc/polkit-1/rules.d/60-palmimo-app-platform.rules" and d["kind"] == "missing" for d in diffs
    )


def test_verify_reports_a_diff_when_a_managed_helper_loses_its_exec_bit(
    installed_root: tuple[Path, Path, Path],
) -> None:
    root, fake_accounts, _uv_source = installed_root
    helper = root / "usr" / "lib" / "palmimo" / "app-launch"
    helper.chmod(0o644)

    result = _run_install(root, fake_accounts, Path(), command="verify")

    assert result.returncode != 0
    diffs = [json.loads(line) for line in result.stdout.splitlines()]
    assert any(
        d == {"kind": "mode", "path": "usr/lib/palmimo/app-launch", "expected": "0755", "actual": "0644"} for d in diffs
    )


def test_verify_reports_a_diff_when_a_retired_path_is_present(tmp_path: Path) -> None:
    # verify_platform.verify() takes the manifest as data, so this exercises
    # the retired-path check without needing a real v(N-1) -> v1 bundle
    # pair (platform v1 itself retires nothing yet).
    sys.path.insert(0, str(PLATFORM_DIR))
    try:
        import verify_platform
    finally:
        sys.path.pop(0)

    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    manifest["retired"] = ["usr/lib/palmimo-old-helper"]
    root = tmp_path / "root"
    (root / "usr" / "lib").mkdir(parents=True)
    (root / "usr" / "lib" / "palmimo-old-helper").write_text("stale", encoding="utf-8")

    diffs = verify_platform.verify(manifest, PLATFORM_DIR / "files", root, None)

    assert any(d["kind"] == "retired_present" and d["path"] == "usr/lib/palmimo-old-helper" for d in diffs)


def test_install_converges_stale_leftovers_to_a_fresh_install_tree_hash(tmp_path: Path) -> None:
    # Simulates a device carrying v(N-1)-style leftovers: a stray file
    # inside a bundle-owned directory, and a path a hypothetical next
    # version would retire. Both must disappear so a pre-existing device
    # and a fresh image converge to the same tree.
    bundle_dir = tmp_path / "bundle"
    _offline_collector_bundle(PLATFORM_DIR, bundle_dir)
    manifest = json.loads((bundle_dir / "manifest.json").read_text(encoding="utf-8"))
    manifest["retired"] = ["etc/palmimo-old-app-platform.conf"]
    (bundle_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    install_sh = bundle_dir / "install.sh"

    fake_accounts = tmp_path / "fake_accounts.txt"
    fake_accounts.touch()
    uv_source = _stub_uv(tmp_path)
    env = {
        "PATH": "/usr/bin:/bin:/usr/local/bin",
        "PALMIMO_FAKE_ACCOUNTS": str(fake_accounts),
        "PALMIMO_UV_SOURCE": str(uv_source),
    }

    stale_root = tmp_path / "stale_root"
    stale_root.mkdir()
    (stale_root / "usr" / "lib" / "palmimo").mkdir(parents=True)
    (stale_root / "usr" / "lib" / "palmimo" / "old-helper.py").write_text("stale", encoding="utf-8")
    (stale_root / "etc").mkdir()
    (stale_root / "etc" / "palmimo-old-app-platform.conf").write_text("stale", encoding="utf-8")
    result = subprocess.run(
        ["bash", str(install_sh), "install", "--root", str(stale_root)], env=env, capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr

    fresh_root = tmp_path / "fresh_root"
    fresh_root.mkdir()
    fresh_fake_accounts = tmp_path / "fresh_fake_accounts.txt"
    fresh_fake_accounts.touch()
    fresh_env = dict(env, PALMIMO_FAKE_ACCOUNTS=str(fresh_fake_accounts))
    result = subprocess.run(
        ["bash", str(install_sh), "install", "--root", str(fresh_root)], env=fresh_env, capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr

    assert not (stale_root / "usr" / "lib" / "palmimo" / "old-helper.py").exists()
    assert not (stale_root / "etc" / "palmimo-old-app-platform.conf").exists()
    assert _tree_hash(stale_root) == _tree_hash(fresh_root)


def test_install_writes_only_declared_paths_and_standard_user_uv(tmp_path: Path) -> None:
    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    owned_prefixes = [entry["path"] for entry in manifest["owns"]["files"]]
    owned_prefixes += [entry["path"] for entry in manifest["owns"]["managed_directories"]]
    owned_prefixes += [entry["path"] for entry in manifest["owns"]["state_directories"]]
    owned_prefixes += [entry["path"] for entry in manifest["owns"]["external_binaries"]]
    owned_prefixes.append("home/user/.local/bin/uv")
    owned_prefixes.append("var/log/journal")  # mkdir'd directly, not chowned/tracked as state
    owned_prefixes.append("var/tmp")  # Shared scratch space is not a bundle-owned state directory.

    root = tmp_path / "root"
    root.mkdir()
    fake_accounts = tmp_path / "fake_accounts.txt"
    fake_accounts.touch()
    uv_source = _stub_uv(tmp_path)
    before = set(root.rglob("*"))

    result = _run_install(root, fake_accounts, uv_source)
    assert result.returncode == 0, result.stderr

    written = {p.relative_to(root).as_posix() for p in root.rglob("*") if p not in before}
    for written_path in written:
        # A written path is fine either as (or under) an owned path, or as
        # an ancestor directory mkdir -p had to create to reach one --
        # e.g. "etc/systemd/system" on the way to
        # "etc/systemd/system/palmimo-app@.service".
        assert any(
            written_path == prefix or written_path.startswith(prefix + "/") or prefix.startswith(written_path + "/")
            for prefix in owned_prefixes
        ), f"install.sh wrote {written_path!r}, which is outside manifest.owns"


def test_bundle_build_is_deterministic(tmp_path: Path) -> None:
    out1 = tmp_path / "b1.tar.gz"
    out2 = tmp_path / "b2.tar.gz"
    for out in (out1, out2):
        result = subprocess.run(
            [sys.executable, str(REPO_ROOT / "tools" / "build_platform_bundle.py"), "--out", str(out)],
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, result.stderr

    assert hashlib.sha256(out1.read_bytes()).hexdigest() == hashlib.sha256(out2.read_bytes()).hexdigest()


# ---------------------------------------------------------------------------
# contract: the pi-gen stage and apply-pi.sh call the installer, they do not
# reimplement any part of what it owns
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("script", [APPLY_SCRIPT, PIGEN_STAGE_SCRIPT], ids=lambda p: p.name)
def test_platform_paths_appear_only_via_the_installer_call(script: Path) -> None:
    text = script.read_text(encoding="utf-8")
    for marker in _PLATFORM_INTERNAL_MARKERS:
        assert marker not in text, f"{script.name} references platform internal path {marker!r} directly"


def test_pigen_stage_script_passes_bash_syntax_check() -> None:
    result = subprocess.run(["bash", "-n", str(PIGEN_STAGE_SCRIPT)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_install_sh_passes_bash_syntax_check() -> None:
    result = subprocess.run(["bash", "-n", str(INSTALL_SH)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


@pytest.mark.skipif(shutil.which("shellcheck") is None, reason="shellcheck not installed")
def test_install_sh_shellcheck_clean() -> None:
    result = subprocess.run(["shellcheck", str(INSTALL_SH)], capture_output=True, text=True)
    assert result.returncode == 0, result.stdout


# ---------------------------------------------------------------------------
# /run/palmimo ownership: the Portal (running as "user") creates
# /run/palmimo/apps/<name>/ itself at start time (design 2.1/3.5), so both
# directories must be writable by "user", not root-only.
# ---------------------------------------------------------------------------


def test_tmpfiles_conf_makes_run_palmimo_apps_writable_by_user() -> None:
    tmpfiles_conf = PLATFORM_DIR / "files" / "etc" / "tmpfiles.d" / "palmimo.conf"
    entries = {}
    for line in tmpfiles_conf.read_text(encoding="utf-8").splitlines():
        fields = line.split()
        if not fields:
            continue
        entries[fields[1]] = fields

    assert entries["/run/palmimo/apps"][3] == "user"


# ---------------------------------------------------------------------------
# add_user_to_group: never touch the host account DB, and never re-record
# membership a device (or a previous install) already has
# ---------------------------------------------------------------------------


def test_add_user_to_group_is_idempotent_when_membership_already_exists(tmp_path: Path) -> None:
    root = tmp_path / "root"
    (root / "etc").mkdir(parents=True)
    (root / "etc" / "group").write_text("palmimo-apps:x:999:user\npalmimo-otelcol:x:998:user\n", encoding="utf-8")
    (root / "etc" / "passwd").write_text("user:x:1000:1000::/home/user:/bin/bash\n", encoding="utf-8")
    fake_accounts = tmp_path / "fake_accounts.txt"
    fake_accounts.touch()
    uv_source = _stub_uv(tmp_path)

    result = _run_install(root, fake_accounts, uv_source)

    assert result.returncode == 0, result.stderr
    assert "usermod" not in fake_accounts.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# bundle cache: what the Portal runs `install.sh verify` from later (at
# startup and periodically), per manifest owns.bundle_cache
# ---------------------------------------------------------------------------


def test_verify_staged_bundle_leaves_no_bytecode_and_ignores_caches(installed_root: tuple[Path, Path, Path]) -> None:
    root, fake_accounts, _uv_source = installed_root
    platform_dir = root / "var/lib/palmimo/platform"
    current = platform_dir / "current"
    staging = platform_dir / "staging/staging"
    shutil.copytree(current, staging)
    python_path = {"PATH": f"{Path(sys.executable).parent}:/usr/bin:/bin:/usr/local/bin"}
    baseline = _run_install(
        root, fake_accounts, None, command="verify", installer=current / "install.sh", extra_env=python_path
    )
    assert baseline.returncode in (0, 1), baseline.stdout + baseline.stderr
    for bundle in (current, platform_dir / "staging.stale-test/staging"):
        cache = bundle / "__pycache__"
        cache.mkdir(parents=True, exist_ok=True)
        (cache / "kernel_cmdline.cpython-312.pyc").write_bytes(b"stale")

    result = _run_install(
        root, fake_accounts, None, command="verify", installer=staging / "install.sh", extra_env=python_path
    )

    assert not (staging / "__pycache__").exists()
    assert (result.returncode, result.stdout) == (baseline.returncode, baseline.stdout)


@pytest.mark.parametrize("has_leftovers", [True, False], ids=["with-leftovers", "without-leftovers"])
def test_install_cleans_platform_bundle_leftovers(installed_root: tuple[Path, Path, Path], has_leftovers: bool) -> None:
    root, fake_accounts, uv_source = installed_root
    platform_dir = root / "var/lib/palmimo/platform"
    current = platform_dir / "current"
    staging = platform_dir / "staging/staging"
    staging.mkdir(parents=True)
    staged_file = staging / "manifest.json"
    staged_file.touch()
    if has_leftovers:
        for bundle in (current, platform_dir / "staging.stale-first/staging", platform_dir / "staging.stale-second"):
            cache = bundle / "__pycache__"
            cache.mkdir(parents=True)
            (cache / "kernel_cmdline.cpython-312.pyc").write_bytes(b"stale")

    result = _run_install(root, fake_accounts, uv_source)

    assert result.returncode == 0, result.stdout + result.stderr
    assert not list(platform_dir.glob("staging.stale-*"))
    assert not (current / "__pycache__").exists()
    assert (current / "install.sh").is_file()
    assert staged_file.is_file()


def test_install_leaves_a_verifiable_bundle_cache(installed_root: tuple[Path, Path, Path]) -> None:
    root, fake_accounts, _uv_source = installed_root
    cached_install_sh = root / "var" / "lib" / "palmimo" / "platform" / "current" / "install.sh"
    assert cached_install_sh.is_file()

    result = subprocess.run(
        ["bash", str(cached_install_sh), "verify", "--root", str(root)],
        env={"PATH": "/usr/bin:/bin:/usr/local/bin", "PALMIMO_FAKE_ACCOUNTS": str(fake_accounts)},
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stdout + result.stderr


def test_cached_verify_reports_a_diff_when_app_launch_loses_its_exec_bit(
    installed_root: tuple[Path, Path, Path],
) -> None:
    root, fake_accounts, _uv_source = installed_root
    helper = root / "usr" / "lib" / "palmimo" / "app-launch"
    helper.chmod(0o644)
    cached_install_sh = root / "var" / "lib" / "palmimo" / "platform" / "current" / "install.sh"

    result = subprocess.run(
        ["bash", str(cached_install_sh), "verify", "--root", str(root)],
        env={"PATH": "/usr/bin:/bin:/usr/local/bin", "PALMIMO_FAKE_ACCOUNTS": str(fake_accounts)},
        capture_output=True,
        text=True,
    )

    assert result.returncode != 0
    diffs = [json.loads(line) for line in result.stdout.splitlines()]
    assert any(
        diff == {"kind": "mode", "path": "usr/lib/palmimo/app-launch", "expected": "0755", "actual": "0644"}
        for diff in diffs
    )


# ---------------------------------------------------------------------------
# .staging/.trash: the Portal (uid "user") needs group-write on these
# parents so palmimo-app-owned entries under them (created/rmdir'd as
# palmimo-app) can be renamed/removed by the Portal's own job bookkeeping.
# ---------------------------------------------------------------------------


def test_install_creates_staging_and_trash_setgid_for_the_apps_group(
    installed_root: tuple[Path, Path, Path],
) -> None:
    root, _fake_accounts, _uv_source = installed_root
    for name in ("staging", "trash"):
        path = root / "var" / "lib" / "palmimo" / "apps" / f".{name}"
        assert path.is_dir()
        mode = stat.S_IMODE(path.stat().st_mode)
        assert oct(mode) == "0o2775", f".{name} has mode {oct(mode)}, expected 0o2775"


# ---------------------------------------------------------------------------
# palmimo-app-sync@.service: same sandbox as palmimo-app@.service, so an
# untrusted pyproject's build backend / path deps run confined the same way
# `uv run` does for the app itself
# ---------------------------------------------------------------------------

_SANDBOX_KEYS = ["ProtectSystem", "ProtectHome", "PrivateTmp", "NoNewPrivileges", "ProtectProc", "InaccessiblePaths"]


def _parse_service_section(unit_path: Path) -> dict[str, list[str]]:
    values: dict[str, list[str]] = {}
    for line in unit_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or line.startswith("[") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        values.setdefault(key, []).append(value)
    return values


def test_app_sync_unit_sandbox_keys_match_app_unit() -> None:
    app = _parse_service_section(APP_UNIT)
    app_sync = _parse_service_section(APP_SYNC_UNIT)
    for key in _SANDBOX_KEYS:
        assert key in app, f"{APP_UNIT.name} is missing {key}"
        assert key in app_sync, f"{APP_SYNC_UNIT.name} is missing {key}"
        assert app[key] == app_sync[key], f"{key} differs: {app[key]!r} (app) vs {app_sync[key]!r} (app-sync)"


# ---------------------------------------------------------------------------
# uv cache and Python interpreters are shared only through Portal-owned
# preparation. A sync job gets one staging cache and read-only interpreters.
# ---------------------------------------------------------------------------


def test_app_sync_unit_uses_a_staging_cache_and_never_downloads_python() -> None:
    app_sync = _parse_service_section(APP_SYNC_UNIT)
    env_blob = " ".join(app_sync.get("Environment", []))
    assert "UV_CACHE_DIR=/var/lib/palmimo/apps/.staging/%i/.uv-cache" in env_blob
    assert "UV_PYTHON_DOWNLOADS=never" in env_blob
    # The Portal-installed interpreters in UV_PYTHON_INSTALL_DIR are managed ones.
    assert "UV_PYTHON_PREFERENCE=only-system" not in env_blob
    assert "/var/lib/palmimo/uv-cache" not in app_sync.get("BindPaths", [])


def test_app_sync_unit_hides_apps_trash() -> None:
    app_sync = _parse_service_section(APP_SYNC_UNIT)
    assert app_sync["TemporaryFileSystem"] == ["/var/lib/palmimo:ro"]
    assert app_sync["BindPaths"] == ["/var/lib/palmimo/apps/.staging/%i"]
    assert app_sync["BindReadOnlyPaths"] == ["/var/lib/palmimo/uv-python"]


def test_app_data_is_bound_only_to_its_own_app_unit() -> None:
    app = _parse_service_section(APP_UNIT)
    assert "/var/lib/palmimo:ro" in app["TemporaryFileSystem"]
    assert "PALMIMO_DATA_DIR=/var/lib/palmimo/app-data/%i" in app["Environment"]
    assert "-/var/lib/palmimo/app-data/%i" in app["BindPaths"]
    assert all("app-data-trash" not in value for values in app.values() for value in values)
    sync = _parse_service_section(APP_SYNC_UNIT)
    assert all("app-data" not in value for values in sync.values() for value in values)


@pytest.mark.parametrize(
    ("unit", "trash", "args"),
    [
        (APP_DATA_PURGE_UNIT, "app-data-trash", "%i"),
        (APP_PURGE_UNIT, "apps/.trash", "--trash apps %i"),
    ],
    ids=["app-data", "apps"],
)
def test_app_data_purge_unit_sandbox(unit: Path, trash: str, args: str) -> None:
    expected = {
        "Type": "oneshot",
        "User": "root",
        "ExecStart": f"/usr/bin/python3 -I /usr/lib/palmimo/app-data-purge {args}",
        "TemporaryFileSystem": "/var/lib/palmimo:ro",
        "BindPaths": f"/var/lib/palmimo/{trash}",
        "ProtectSystem": "strict",
        "ProtectHome": "yes",
        "PrivateTmp": "yes",
        "PrivateDevices": "yes",
        "PrivateNetwork": "yes",
        "ProtectKernelTunables": "yes",
        "ProtectControlGroups": "yes",
        "RestrictSUIDSGID": "yes",
        "RestrictAddressFamilies": "none",
        "SystemCallFilter": "@system-service",
        "NoNewPrivileges": "yes",
        "CapabilityBoundingSet": "CAP_DAC_OVERRIDE CAP_FOWNER",
        "LimitNOFILE": "524288",
        "TimeoutStartSec": "300",
        "CollectMode": "inactive-or-failed",
    }
    actual = _parse_service_section(unit)
    assert not actual.get("BindReadOnlyPaths")
    assert {key: actual.get(key) for key in expected} == {key: [value] for key, value in expected.items()}


def test_app_unit_never_downloads_python() -> None:
    # UV_PYTHON_INSTALL_DIR is bind-mounted read-only (see
    # test_uv_python_install_dir_is_set_and_bound below), same as the sync
    # unit -- without this, `uv run` would attempt a download on a missing
    # interpreter and fail on the read-only mount instead of the clear
    # "never" refusal.
    env_blob = " ".join(_parse_service_section(APP_UNIT).get("Environment", []))
    assert "UV_PYTHON_DOWNLOADS=never" in env_blob


@pytest.mark.parametrize(
    "unit_path, bind_directive",
    [(APP_SYNC_UNIT, "BindReadOnlyPaths"), (APP_UNIT, "BindReadOnlyPaths")],
    ids=["sync_unit_read_only", "app_unit_read_only"],
)
def test_uv_python_install_dir_is_set_and_bound(unit_path: Path, bind_directive: str) -> None:
    values = _parse_service_section(unit_path)
    env_blob = " ".join(values.get("Environment", []))
    assert "UV_PYTHON_INSTALL_DIR=/var/lib/palmimo/uv-python" in env_blob
    assert "/var/lib/palmimo/uv-python" in values.get(bind_directive, [])


@pytest.mark.parametrize(
    "frozen, expected_sync_argv_tail",
    [
        (True, "--frozen"),
        # uv 0.11 has no --no-frozen flag ("unexpected argument"): omitting
        # --frozen entirely is what "resolve normally" means to uv.
        (False, ""),
    ],
    ids=["frozen", "not_frozen"],
)
def test_app_sync_helper_builds_expected_uv_sync_argv(
    tmp_path: Path, frozen: bool, expected_sync_argv_tail: str
) -> None:
    stub_dir = tmp_path / "stub-bin"
    stub_dir.mkdir()
    uv_log = tmp_path / "uv.log"
    (stub_dir / "uv").write_text('#!/bin/sh\necho "$@" >> "$FAKE_UV_LOG"\nexit 0\n', encoding="utf-8")
    (stub_dir / "uv").chmod(0o755)

    staging_dir = tmp_path / "staging"
    project_dir = tmp_path / "apps" / "myapp"
    (project_dir / ".venv").mkdir(parents=True)  # pre-existing venv: skip the `uv venv` step
    (staging_dir / "myapp").mkdir(parents=True)
    (staging_dir / "myapp" / "sync.json").write_text(
        json.dumps({"project": str(project_dir), "frozen": frozen, "relocatable": True}),
        encoding="utf-8",
    )

    result = subprocess.run(
        [sys.executable, str(APP_SYNC_HELPER), "myapp"],
        env={
            "PATH": f"{stub_dir}:/usr/bin:/bin",
            "PALMIMO_STAGING_DIR": str(staging_dir),
            "FAKE_UV_LOG": str(uv_log),
        },
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    logged = uv_log.read_text(encoding="utf-8").splitlines()
    expected_sync = (
        f"sync --project {project_dir} --no-editable --python {sys.executable} {expected_sync_argv_tail}".rstrip()
    )
    assert logged == [expected_sync, "cache prune"]


def test_app_sync_helper_ignores_an_unrecognized_sync_json_key(tmp_path: Path) -> None:
    # The Portal used to send "package" for `uv sync --package`; it no
    # longer decides workspace membership (uv does, from the project's own
    # directory), so this key -- like any other key app-sync doesn't read --
    # must not change the uv invocation or fail the sync.
    stub_dir = tmp_path / "stub-bin"
    stub_dir.mkdir()
    uv_log = tmp_path / "uv.log"
    (stub_dir / "uv").write_text('#!/bin/sh\necho "$@" >> "$FAKE_UV_LOG"\nexit 0\n', encoding="utf-8")
    (stub_dir / "uv").chmod(0o755)

    staging_dir = tmp_path / "staging"
    project_dir = tmp_path / "apps" / "myapp"
    (project_dir / ".venv").mkdir(parents=True)
    (staging_dir / "myapp").mkdir(parents=True)
    (staging_dir / "myapp" / "sync.json").write_text(
        json.dumps({"project": str(project_dir), "package": "mypkg", "frozen": True, "relocatable": True}),
        encoding="utf-8",
    )

    result = subprocess.run(
        [sys.executable, str(APP_SYNC_HELPER), "myapp"],
        env={
            "PATH": f"{stub_dir}:/usr/bin:/bin",
            "PALMIMO_STAGING_DIR": str(staging_dir),
            "FAKE_UV_LOG": str(uv_log),
        },
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    logged = uv_log.read_text(encoding="utf-8").splitlines()
    assert logged == [f"sync --project {project_dir} --no-editable --python {sys.executable} --frozen", "cache prune"]


def test_app_sync_helper_uses_only_its_staging_cache(tmp_path: Path) -> None:
    stub_dir = tmp_path / "stub-bin"
    stub_dir.mkdir()
    uv_log = tmp_path / "uv.log"
    (stub_dir / "uv").write_text('#!/bin/sh\necho "$UV_CACHE_DIR|$@" >> "$FAKE_UV_LOG"\nexit 0\n', encoding="utf-8")
    (stub_dir / "uv").chmod(0o755)

    staging_dir = tmp_path / "staging"
    project_dir = tmp_path / "apps" / "myapp"
    project_dir.mkdir(parents=True)
    (staging_dir / "myapp").mkdir(parents=True)
    (staging_dir / "myapp" / "sync.json").write_text(
        json.dumps({"project": str(project_dir), "frozen": True, "relocatable": True}), encoding="utf-8"
    )

    result = subprocess.run(
        [sys.executable, str(APP_SYNC_HELPER), "myapp"],
        env={
            "PATH": f"{stub_dir}:/usr/bin:/bin",
            "PALMIMO_STAGING_DIR": str(staging_dir),
            "FAKE_UV_LOG": str(uv_log),
        },
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    cache = staging_dir / "myapp" / ".uv-cache"
    assert uv_log.read_text(encoding="utf-8").splitlines() == [
        f"{cache}|venv --relocatable --python {sys.executable} {project_dir / '.venv'}",
        f"{cache}|sync --project {project_dir} --no-editable --python {sys.executable} --frozen",
        f"{cache}|cache prune",
    ]


@pytest.mark.parametrize(
    "requires_python, expected_venv_argv_tail, expected_sync_argv_tail",
    [
        (">=3.12", "--relocatable --python >=3.12", "--no-editable --python >=3.12 --frozen"),
        (None, f"--relocatable --python {sys.executable}", f"--no-editable --python {sys.executable} --frozen"),
    ],
    ids=["with_requires_python", "without_requires_python"],
)
def test_app_sync_helper_passes_requires_python_to_uv_venv_and_uv_sync(
    tmp_path: Path, requires_python: str | None, expected_venv_argv_tail: str, expected_sync_argv_tail: str
) -> None:
    # Without --python, `uv venv` falls back to discovering a
    # `.python-version` from any ancestor directory -- e.g. a devkit
    # monorepo root the project was cloned as part of -- which can pin an
    # interpreter this project's own requires-python never asked for. `uv
    # sync` does its own separate discovery, so it needs the same --python.
    stub_dir = tmp_path / "stub-bin"
    stub_dir.mkdir()
    uv_log = tmp_path / "uv.log"
    (stub_dir / "uv").write_text('#!/bin/sh\necho "$@" >> "$FAKE_UV_LOG"\nexit 0\n', encoding="utf-8")
    (stub_dir / "uv").chmod(0o755)

    staging_dir = tmp_path / "staging"
    project_dir = tmp_path / "apps" / "myapp"
    project_dir.mkdir(parents=True)  # no .venv: exercise the `uv venv` step
    if requires_python is not None:
        (project_dir / "pyproject.toml").write_text(
            f'[project]\nname = "myapp"\nrequires-python = "{requires_python}"\n', encoding="utf-8"
        )
    (staging_dir / "myapp").mkdir(parents=True)
    (staging_dir / "myapp" / "sync.json").write_text(
        json.dumps({"project": str(project_dir), "frozen": True, "relocatable": True}),
        encoding="utf-8",
    )

    result = subprocess.run(
        [sys.executable, str(APP_SYNC_HELPER), "myapp"],
        env={
            "PATH": f"{stub_dir}:/usr/bin:/bin",
            "PALMIMO_STAGING_DIR": str(staging_dir),
            "FAKE_UV_LOG": str(uv_log),
        },
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    logged = uv_log.read_text(encoding="utf-8").splitlines()
    assert logged[0] == f"venv {expected_venv_argv_tail} {project_dir / '.venv'}"
    assert logged[1] == f"sync --project {project_dir} {expected_sync_argv_tail}"


@pytest.mark.parametrize(
    ("requires_python", "expected_python"),
    [(">=3.12", ">=3.12"), (None, sys.executable)],
    ids=["with_requires_python", "without_requires_python"],
)
def test_app_sync_helper_venv_argv_is_unaffected_by_an_ancestor_python_version_file(
    tmp_path: Path, requires_python: str | None, expected_python: str
) -> None:
    # Regression: `uv venv` walks up from the project directory looking for
    # a `.python-version` file -- and `uv sync` repeats that same ancestor
    # discovery independently of `uv venv` (seen on a device: `uv venv
    # --python ">=3.12"` picked the system 3.13, then `uv sync` found an
    # ancestor `.python-version` pinning 3.12 and recreated the venv with a
    # downloaded 3.12). A monorepo checkout containing the project (e.g.
    # an app directory inside a larger repository clone) has one at its workspace
    # root pinning an unrelated version. Both commands' argv must come from
    # the project's requires-python alone, never from that file.
    stub_dir = tmp_path / "stub-bin"
    stub_dir.mkdir()
    uv_log = tmp_path / "uv.log"
    (stub_dir / "uv").write_text('#!/bin/sh\necho "$@" >> "$FAKE_UV_LOG"\nexit 0\n', encoding="utf-8")
    (stub_dir / "uv").chmod(0o755)

    monorepo = tmp_path / "monorepo"
    monorepo.mkdir()
    (monorepo / ".python-version").write_text("3.999\n", encoding="utf-8")
    project_dir = monorepo / "examples" / "myapp"
    project_dir.mkdir(parents=True)
    pyproject = '[project]\nname = "myapp"\n'
    if requires_python is not None:
        pyproject += f'requires-python = "{requires_python}"\n'
    (project_dir / "pyproject.toml").write_text(pyproject, encoding="utf-8")
    staging_dir = tmp_path / "staging"
    (staging_dir / "myapp").mkdir(parents=True)
    (staging_dir / "myapp" / "sync.json").write_text(
        json.dumps({"project": str(project_dir), "frozen": True, "relocatable": True}),
        encoding="utf-8",
    )

    result = subprocess.run(
        [sys.executable, str(APP_SYNC_HELPER), "myapp"],
        env={
            "PATH": f"{stub_dir}:/usr/bin:/bin",
            "PALMIMO_STAGING_DIR": str(staging_dir),
            "FAKE_UV_LOG": str(uv_log),
        },
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    logged = uv_log.read_text(encoding="utf-8").splitlines()
    assert logged[0] == f"venv --relocatable --python {expected_python} {project_dir / '.venv'}"
    assert logged[1] == f"sync --project {project_dir} --no-editable --python {expected_python} --frozen"


def test_app_sync_helper_suggests_requires_python_when_the_system_interpreter_is_unavailable(tmp_path: Path) -> None:
    stub_dir = tmp_path / "stub-bin"
    stub_dir.mkdir()
    (stub_dir / "uv").write_text('#!/bin/sh\necho "No interpreter found" >&2\nexit 1\n', encoding="utf-8")
    (stub_dir / "uv").chmod(0o755)
    staging_dir = tmp_path / "staging"
    project_dir = tmp_path / "apps" / "myapp"
    project_dir.mkdir(parents=True)
    (project_dir / "pyproject.toml").write_text('[project]\nname = "myapp"\n', encoding="utf-8")
    (staging_dir / "myapp").mkdir(parents=True)
    (staging_dir / "myapp" / "sync.json").write_text(json.dumps({"project": str(project_dir)}), encoding="utf-8")

    result = subprocess.run(
        [sys.executable, str(APP_SYNC_HELPER), "myapp"],
        env={"PATH": f"{stub_dir}:/usr/bin:/bin", "PALMIMO_STAGING_DIR": str(staging_dir)},
        capture_output=True,
        text=True,
    )

    assert result.returncode == 1
    assert "add project.requires-python to pyproject.toml" in result.stderr


@pytest.mark.parametrize("destination", [".trash", ".staging", "outside"])
def test_app_sync_helper_rejects_legacy_purge_requests(tmp_path: Path, destination: str) -> None:
    staging_dir = tmp_path / "apps" / ".staging"
    job = staging_dir / "myapp"
    job.mkdir(parents=True)
    target = tmp_path / "apps" / destination / "old-app"
    target.mkdir(parents=True)
    payload = target / "keep"
    payload.touch()
    (job / "sync.json").write_text(json.dumps({"purge": str(target)}), encoding="utf-8")

    result = subprocess.run(
        [sys.executable, str(APP_SYNC_HELPER), "myapp"],
        env={"PATH": "/usr/bin:/bin", "PALMIMO_STAGING_DIR": str(staging_dir)},
    )

    assert result.returncode != 0
    assert payload.is_file()


# ---------------------------------------------------------------------------
# app-launch: the Portal's needs_repair mapping (exit 78) and the exact uv
# invocation it execs into
# ---------------------------------------------------------------------------


def test_app_launch_exits_78_with_one_stderr_line_when_venv_is_missing(tmp_path: Path) -> None:
    run_dir = tmp_path / "run"
    project_dir = tmp_path / "apps" / "myapp"
    (run_dir / "myapp").mkdir(parents=True)
    project_dir.mkdir(parents=True)  # no .venv under it
    (run_dir / "myapp" / "argv.json").write_text(
        json.dumps({"argv": ["myapp"], "project": str(project_dir), "python": ">=3.12"}), encoding="utf-8"
    )

    result = subprocess.run(
        [sys.executable, str(APP_LAUNCH_HELPER), "myapp"],
        env={"PATH": "/usr/bin:/bin", "PALMIMO_RUN_DIR": str(run_dir)},
        capture_output=True,
        text=True,
    )

    assert result.returncode == 78
    assert len(result.stderr.splitlines()) == 1


@pytest.mark.parametrize(
    ("python_field", "expected_python_args"),
    [
        ({"python": ">=3.12"}, "--python >=3.12 "),
        ({"python": None}, f"--python {sys.executable} "),
        ({}, f"--python {sys.executable} "),
    ],
    ids=["requires_python", "null", "absent"],
)
def test_app_launch_execs_uv_run_with_the_portal_selected_python(
    tmp_path: Path, python_field: dict[str, str | None], expected_python_args: str
) -> None:
    stub_dir = tmp_path / "stub-bin"
    stub_dir.mkdir()
    uv_log = tmp_path / "uv.log"
    (stub_dir / "uv").write_text('#!/bin/sh\necho "$@" >> "$FAKE_UV_LOG"\nexit 0\n', encoding="utf-8")
    (stub_dir / "uv").chmod(0o755)

    run_dir = tmp_path / "run"
    project_dir = tmp_path / "apps" / "myapp"
    (project_dir / ".venv" / "bin").mkdir(parents=True)
    (project_dir / ".venv" / "bin" / "python").touch()
    (run_dir / "myapp").mkdir(parents=True)
    (run_dir / "myapp" / "argv.json").write_text(
        json.dumps({"argv": ["myapp", "--foo"], "project": str(project_dir), **python_field}),
        encoding="utf-8",
    )

    result = subprocess.run(
        [sys.executable, str(APP_LAUNCH_HELPER), "myapp"],
        env={
            "PATH": f"{stub_dir}:/usr/bin:/bin",
            "PALMIMO_RUN_DIR": str(run_dir),
            "FAKE_UV_LOG": str(uv_log),
        },
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    logged = uv_log.read_text(encoding="utf-8").splitlines()
    assert logged == [f"run --frozen --no-sync --project {project_dir} {expected_python_args}-- myapp --foo"]


@pytest.mark.parametrize("case", ["missing", "symlink", "file", "unwritable", "unsearchable", "writable"])
def test_app_launch_exports_only_usable_data_dir(tmp_path: Path, case: str) -> None:
    data_dir = tmp_path / "data"
    if case == "symlink":
        data_dir.symlink_to(tmp_path, target_is_directory=True)
    elif case == "file":
        data_dir.touch()
    elif case in {"unwritable", "unsearchable", "writable"}:
        data_dir.mkdir()
        data_dir.chmod({"unwritable": 0o555, "unsearchable": 0o200, "writable": 0o755}[case])
        if case != "writable" and os.access(data_dir, os.W_OK | os.X_OK):
            pytest.skip("the current user bypasses directory permissions")

    uv = tmp_path / "uv"
    uv.write_text('#!/bin/sh\nprintf "%s" "${PALMIMO_DATA_DIR-unset}"\n')
    uv.chmod(0o755)
    python = tmp_path / ".venv/bin/python"
    python.parent.mkdir(parents=True)
    python.touch()
    app_run_dir = tmp_path / "myapp"
    app_run_dir.mkdir()
    (app_run_dir / "argv.json").write_text(json.dumps({"argv": ["myapp"], "project": str(tmp_path)}))

    result = subprocess.run(
        [sys.executable, str(APP_LAUNCH_HELPER), "myapp"],
        env={"PATH": str(tmp_path), "PALMIMO_RUN_DIR": str(tmp_path), "PALMIMO_DATA_DIR": str(data_dir)},
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout == (str(data_dir) if case == "writable" else "unset")


@pytest.fixture(params=["app-data", "apps"])
def purge_entry(
    request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Callable[[str], int]:
    main = runpy.run_path(str(APP_DATA_PURGE_HELPER))["main"]
    roots = {"app-data": tmp_path / "unused-app-data", "apps": tmp_path / "unused-apps"}
    roots[request.param] = tmp_path / "trash"
    monkeypatch.setitem(main.__globals__, "TRASH_ROOTS", roots)
    options = ["--trash", "apps"] if request.param == "apps" else []

    def run(token: str) -> int:
        return main([*options, token])

    return run


@pytest.mark.parametrize("token", ["..", "../outside", "nested/job", "-option", "A", "a" * 41, "job\n"])
def test_app_data_purge_rejects_invalid_token(tmp_path: Path, token: str, purge_entry: Callable[[str], int]) -> None:
    trash = tmp_path / "trash"
    trash.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    in_trash = trash / "job"
    in_trash.mkdir()
    (trash / token).mkdir(parents=True, exist_ok=True)
    entries = sorted(trash.iterdir())

    if token.startswith("-"):
        with pytest.raises(SystemExit) as exit_info:
            purge_entry(token)
        assert exit_info.value.code == 2
    else:
        assert purge_entry(token) != 0
    assert sorted(tmp_path.iterdir()) == [outside, trash]
    assert sorted(trash.iterdir()) == entries


@pytest.mark.parametrize("kind", ["symlink", "file", "fifo", "directory", "missing"])
def test_app_data_purge_removes_only_the_requested_entry(
    tmp_path: Path, kind: str, purge_entry: Callable[[str], int]
) -> None:
    trash = tmp_path / "trash"
    trash.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    payload = outside / "keep"
    payload.touch()
    entry = trash / "job"
    if kind == "symlink":
        entry.symlink_to(outside, target_is_directory=True)
    elif kind == "file":
        entry.touch()
    elif kind == "fifo":
        os.mkfifo(entry)
    elif kind == "directory":
        entry.mkdir()
        (entry / "nested-link").symlink_to(outside, target_is_directory=True)

    sibling = trash / "other-job"
    sibling.mkdir()
    assert purge_entry("job") == 0
    assert list(trash.iterdir()) == [sibling]
    assert payload.is_file()


def test_app_data_purge_rejects_symlink_trash_root(tmp_path: Path, purge_entry: Callable[[str], int]) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    entry = outside / "job"
    entry.mkdir()
    trash = tmp_path / "trash"
    trash.symlink_to(outside, target_is_directory=True)

    assert purge_entry("job") != 0
    assert entry.is_dir()


@pytest.mark.skipif(sys.platform != "linux" or os.geteuid() != 0, reason="requires root on Linux")
def test_app_data_purge_removes_locked_tree(tmp_path: Path, purge_entry: Callable[[str], int]) -> None:
    entry = tmp_path / "trash" / "job"
    locked = entry / "sticky" / "locked"
    locked.mkdir(parents=True)
    payload = locked / "payload"
    payload.touch()
    os.chown(locked.parent, 65534, 65534)
    locked.parent.chmod(0o1777)
    os.chown(locked, 65533, 65533)
    locked.chmod(0o000)

    assert purge_entry("job") == 0
    assert not entry.exists()


def test_previous_release_filter_selects_a_release_using_its_own_tag_name(tmp_path: Path) -> None:
    releases = [
        {
            "tag_name": "v1",
            "draft": False,
            "prerelease": False,
            "published_at": "2026-01-01T00:00:00Z",
            "assets": [{"name": "palmimo-platform-v1.tar.gz"}],
        }
    ]
    release_json = tmp_path / "releases.json"
    release_json.write_text(json.dumps(releases), encoding="utf-8")

    result = subprocess.run(
        ["jq", "-r", "-f", str(PREVIOUS_RELEASE_FILTER), str(release_json)],
        env={"PATH": "/usr/bin:/bin", "TAG": "v2"},
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout == "v1\n"


# ---------------------------------------------------------------------------
# release asset: a standalone manifest.json the Portal can poll without
# downloading the whole tarball
# ---------------------------------------------------------------------------


def test_build_platform_bundle_emits_manifest_asset_matching_its_sha256(tmp_path: Path) -> None:
    manifest_out = tmp_path / "palmimo-platform-v1.manifest.json"
    manifest_sha_out = tmp_path / "palmimo-platform-v1.manifest.json.sha256"
    result = subprocess.run(
        [
            sys.executable,
            str(BUILD_BUNDLE_SCRIPT),
            "--out",
            str(tmp_path / "bundle.tar.gz"),
            "--manifest-out",
            str(manifest_out),
            "--manifest-sha256-out",
            str(manifest_sha_out),
        ],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr

    assert manifest_out.read_bytes() == MANIFEST_PATH.read_bytes()
    recorded_sha256 = manifest_sha_out.read_text(encoding="utf-8").split()[0]
    assert recorded_sha256 == hashlib.sha256(manifest_out.read_bytes()).hexdigest()


# ---------------------------------------------------------------------------
# verify's exit code is a contract the Portal reads -- 0 clean, 1 drift
# found, 2+ could not run at all
# ---------------------------------------------------------------------------


def test_verify_exit_code_is_1_for_drift_not_2(installed_root: tuple[Path, Path, Path]) -> None:
    root, fake_accounts, _uv_source = installed_root
    tampered = root / "etc" / "tmpfiles.d" / "palmimo.conf"
    tampered.write_text(tampered.read_text(encoding="utf-8") + "# tampered\n", encoding="utf-8")

    result = _run_install(root, fake_accounts, Path(), command="verify")

    assert result.returncode == 1


def test_verify_exit_code_is_2_when_it_cannot_run() -> None:
    result = subprocess.run(
        [sys.executable, str(VERIFY_TOOL), "/no/such/manifest.json", "/no/such/files", "/no/such/root"],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 2


# ---------------------------------------------------------------------------
# check_platform_version.py: a content change to platform/ must come with a
# manifest.json version bump, or the Portal's version-number comparison
# never notices the change exists.
# ---------------------------------------------------------------------------

CHECK_VERSION_TOOL = REPO_ROOT / "tools" / "check_platform_version.py"


def _make_platform_dir(root: Path, *, version: int, extra: str = "unchanged") -> Path:
    platform_dir = root / "platform"
    (platform_dir / "files").mkdir(parents=True)
    (platform_dir / "manifest.json").write_text(json.dumps({"version": version}), encoding="utf-8")
    (platform_dir / "files" / "a.txt").write_text(extra, encoding="utf-8")
    return platform_dir


@pytest.mark.parametrize(
    "base_version, head_version, base_extra, head_extra, expected_returncode",
    [
        (1, 1, "same", "same", 0),
        (1, 2, "same", "different", 0),
        (1, 1, "same", "different", 1),
    ],
    ids=["identical_content_same_version", "changed_content_bumped", "changed_content_not_bumped"],
)
def test_check_platform_version_returncode(
    tmp_path: Path,
    base_version: int,
    head_version: int,
    base_extra: str,
    head_extra: str,
    expected_returncode: int,
) -> None:
    base_dir = _make_platform_dir(tmp_path / "base", version=base_version, extra=base_extra)
    head_dir = _make_platform_dir(tmp_path / "head", version=head_version, extra=head_extra)

    result = subprocess.run(
        ["python3", str(CHECK_VERSION_TOOL), str(base_dir), str(head_dir)],
        capture_output=True,
        text=True,
    )

    assert result.returncode == expected_returncode, result.stdout + result.stderr
    if expected_returncode == 1:
        assert str(base_version) in result.stderr
        assert str(head_version) in result.stderr


def test_check_platform_version_ignores_manifest_formatting_and_version_field(tmp_path: Path) -> None:
    base_dir = _make_platform_dir(tmp_path / "base", version=1)
    head_dir = _make_platform_dir(tmp_path / "head", version=1)
    # Reformat head's manifest.json (different whitespace, different version
    # value) without touching any other file -- content is unchanged.
    head_manifest = head_dir / "manifest.json"
    head_manifest.write_text(json.dumps({"version": 1}, indent=2) + "\n", encoding="utf-8")

    result = subprocess.run(
        ["python3", str(CHECK_VERSION_TOOL), str(base_dir), str(head_dir)],
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize(
    "relpath",
    ["README.md", "files/__pycache__/a.cpython-312.pyc", "__pycache__/verify_platform.cpython-312.pyc"],
)
def test_check_platform_version_ignores_files_the_bundle_does_not_ship(tmp_path: Path, relpath: str) -> None:
    base_dir = _make_platform_dir(tmp_path / "base", version=1)
    head_dir = _make_platform_dir(tmp_path / "head", version=1)
    extra = head_dir / relpath
    extra.parent.mkdir(parents=True, exist_ok=True)
    extra.write_bytes(b"not shipped")

    result = subprocess.run(
        ["python3", str(CHECK_VERSION_TOOL), str(base_dir), str(head_dir)],
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stdout + result.stderr


def test_check_platform_version_exits_2_on_missing_directory(tmp_path: Path) -> None:
    result = subprocess.run(
        ["python3", str(CHECK_VERSION_TOOL), str(tmp_path / "no-such-base"), str(tmp_path / "no-such-head")],
        capture_output=True,
        text=True,
    )

    assert result.returncode == 2


# ---------------------------------------------------------------------------
# verify must catch a helper tree left owned by whoever extracted it
# (confirmed on device: rsync -a as root preserved the staged tree's
# unprivileged owner instead of the manifest's root:root). None of these
# checks need root: they build a --root tree by hand and call
# verify_platform.verify() directly, without going through install.sh.
# ---------------------------------------------------------------------------


def _import_verify_platform() -> types.ModuleType:
    sys.path.insert(0, str(PLATFORM_DIR))
    try:
        import verify_platform
    finally:
        sys.path.pop(0)
    return verify_platform


def _build_owner_check_root(tmp_path: Path) -> tuple[dict, Path]:
    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    root = tmp_path / "root"
    file_entry = manifest["owns"]["files"][0]
    dir_entry = manifest["owns"]["managed_directories"][0]
    binary_entry = manifest["owns"]["external_binaries"][0]

    dst_file = root / file_entry["path"]
    dst_file.parent.mkdir(parents=True)
    shutil.copyfile(PLATFORM_DIR / "files" / file_entry["path"], dst_file)
    dst_file.chmod(int(file_entry["mode"], 8))

    dst_dir = root / dir_entry["path"]
    shutil.copytree(PLATFORM_DIR / "files" / dir_entry["path"], dst_dir)
    dst_dir.chmod(int(dir_entry["mode"], 8))
    for p in dst_dir.rglob("*"):
        if p.is_file():
            p.chmod(0o755)

    dst_binary = root / binary_entry["path"]
    dst_binary.parent.mkdir(parents=True)
    dst_binary.write_text("#!/bin/sh\n", encoding="utf-8")
    dst_binary.chmod(int(binary_entry["mode"], 8))

    return manifest, root


@pytest.mark.skipif(os.geteuid() == 0, reason="a root-owned tree cannot show an owner diff")
def test_verify_reports_owner_diff_for_files_managed_dirs_and_external_binaries(tmp_path: Path) -> None:
    verify_platform = _import_verify_platform()
    manifest, root = _build_owner_check_root(tmp_path)
    file_entry = manifest["owns"]["files"][0]
    dir_entry = manifest["owns"]["managed_directories"][0]
    binary_entry = manifest["owns"]["external_binaries"][0]

    diffs = verify_platform.verify(manifest, PLATFORM_DIR / "files", root, None)

    assert any(d["kind"] == "owner" and d["path"] == file_entry["path"] for d in diffs)
    assert any(d["kind"] == "owner" and d["path"].startswith(dir_entry["path"] + "/") for d in diffs)
    assert any(d["kind"] == "owner" and d["path"] == binary_entry["path"] for d in diffs)


def test_verify_reports_no_owner_diff_when_manifest_owner_matches_actual_owner(tmp_path: Path) -> None:
    verify_platform = _import_verify_platform()
    manifest, root = _build_owner_check_root(tmp_path)
    import grp

    current_user = pwd.getpwuid(os.getuid()).pw_name
    current_group = grp.getgrgid(os.getgid()).gr_name
    for entry in (
        manifest["owns"]["files"][0],
        manifest["owns"]["managed_directories"][0],
        manifest["owns"]["external_binaries"][0],
    ):
        entry["owner"] = current_user
        entry["group"] = current_group
    # Out of scope for this test: the fixture's file/dir/binary entries sit
    # under ancestor directories (e.g. etc/systemd/system) that are also
    # repair_root_owned paths, which always expect root and are exercised
    # separately below.
    manifest["owns"]["repair_root_owned"] = []

    diffs = verify_platform.verify(manifest, PLATFORM_DIR / "files", root, None)

    assert not any(d["kind"] == "owner" for d in diffs)


# ---------------------------------------------------------------------------
# `install.sh record` must never leave a partially written installed.json:
# the Portal reads this file to decide what version is on disk, and a crash
# mid-write must not corrupt or truncate an existing one.
# ---------------------------------------------------------------------------


def _run_record(root: Path, sha: str, extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", str(INSTALL_SH), "record", "--root", str(root), "--sha", sha],
        env={"PATH": "/usr/bin:/bin:/usr/local/bin", **(extra_env or {})},
        capture_output=True,
        text=True,
        umask=0o077,
    )


def test_record_makes_platform_versions_readable_by_collector(tmp_path: Path) -> None:
    result = _run_record(tmp_path, "a" * 64)
    assert result.returncode == 0, result.stderr
    installed = tmp_path / "var/lib/palmimo/platform/installed.json"
    assert stat.S_IMODE(installed.stat().st_mode) == 0o644


@pytest.mark.parametrize("live_root", [True, False])
@pytest.mark.parametrize("running_systemd", [True, False])
@pytest.mark.parametrize("restart_status", [0, 1])
def test_record_restarts_active_collector_after_writing_version(
    tmp_path: Path, live_root: bool, running_systemd: bool, restart_status: int
) -> None:
    root = tmp_path / "root"
    stubs = tmp_path / "bin"
    stubs.mkdir()
    systemctl = stubs / "systemctl"
    systemctl.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\nfrom pathlib import Path\n"
        "root = Path(os.environ['RECORD_ROOT'])\n"
        "assert json.loads((root / 'var/lib/palmimo/platform/installed.json').read_text())['bundle_sha256'] == 'new-bundle'\n"
        "Path(os.environ['RESTART_CALLS']).write_text(json.dumps(sys.argv[1:]))\n"
        "sys.exit(int(os.environ['RESTART_STATUS']))\n"
    )
    systemctl.chmod(0o755)
    shell_env = tmp_path / "shell-env"
    # Virtualize the live-host checks while all filesystem writes use the test root.
    shell_env.write_text(r"""
[() {
  if test "$#" -eq 4 && test "$1" = "$RECORD_ROOT" && test "$2" = = && test "$3" = /; then
    test "$LIVE_ROOT" = yes
  elif test "$#" -eq 3 && test "$1" = -d && test "$2" = /run/systemd/system; then
    test "$RUNNING_SYSTEMD" = yes
  else
    builtin [ "$@"
  fi
}
""")
    calls = tmp_path / "restart-calls"
    result = _run_record(
        root,
        "new-bundle",
        {
            "PATH": f"{stubs}:/usr/bin:/bin:/usr/local/bin",
            "BASH_ENV": str(shell_env),
            "RECORD_ROOT": str(root),
            "LIVE_ROOT": "yes" if live_root else "no",
            "RUNNING_SYSTEMD": "yes" if running_systemd else "no",
            "RESTART_STATUS": str(restart_status),
            "RESTART_CALLS": str(calls),
        },
    )
    assert result.returncode == 0, result.stderr
    assert calls.exists() == (live_root and running_systemd)
    if calls.exists():
        assert json.loads(calls.read_text()) == ["try-restart", "--no-block", "palmimo-otelcol.service"]
        if restart_status:
            assert result.stdout.strip()


# ---------------------------------------------------------------------------
# repair_root_owned: images built before palmimo-image commit 28fdabb shipped
# files/ via `rsync -a` from a macOS checkout, leaving these paths owned by a
# non-root uid on every device in the field. The platform bundle is the only
# update vehicle those devices have.
# ---------------------------------------------------------------------------


def test_install_records_chown_intent_only_for_repair_paths_present_in_root(tmp_path: Path) -> None:
    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    repair_paths = set(manifest["owns"]["repair_root_owned"])
    assert {"etc", "etc/comitup.conf", "usr/local/lib/palmimo", "etc/cloud"} <= repair_paths

    root = tmp_path / "root"
    (root / "etc").mkdir(parents=True)
    (root / "etc" / "comitup.conf").write_text("x", encoding="utf-8")
    fake_accounts = tmp_path / "fake_accounts.txt"
    fake_accounts.touch()
    uv_source = _stub_uv(tmp_path)

    result = _run_install(root, fake_accounts, uv_source)

    assert result.returncode == 0, result.stderr
    recorded = fake_accounts.read_text(encoding="utf-8")
    assert f"chown root:root {root / 'etc'}" in recorded
    assert f"chown root:root {root / 'etc' / 'comitup.conf'}" in recorded
    firmware_directory = root / "usr/local/lib/palmimo/display-firmware"
    assert firmware_directory.is_dir()
    assert stat.S_IMODE(firmware_directory.stat().st_mode) == 0o755
    assert f"chown root:root {root / 'usr' / 'local' / 'lib' / 'palmimo'}" in recorded
    assert f"chown root:root {root / 'etc' / 'cloud'}" not in recorded


@pytest.mark.skipif(os.geteuid() == 0, reason="a root-owned tree cannot show an owner diff")
def test_verify_reports_owner_diff_for_a_repair_root_owned_path_owned_by_current_user(tmp_path: Path) -> None:
    verify_platform = _import_verify_platform()
    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    root = tmp_path / "root"
    (root / "etc").mkdir(parents=True)

    diffs = verify_platform.verify(manifest, PLATFORM_DIR / "files", root, None)

    assert any(d["kind"] == "owner" and d["path"] == "etc" for d in diffs)


def test_record_replaces_installed_json_without_leaving_a_temp_file(tmp_path: Path) -> None:
    root = tmp_path / "root"
    platform_dir = root / "var" / "lib" / "palmimo" / "platform"
    platform_dir.mkdir(parents=True)
    (platform_dir / "installed.json").write_text('{"version": 0}', encoding="utf-8")

    result = _run_record(root, "deadbeef")

    assert result.returncode == 0, result.stderr
    entries = sorted(p.name for p in platform_dir.iterdir())
    assert entries == ["installed.json"]
    data = json.loads((platform_dir / "installed.json").read_text(encoding="utf-8"))
    assert data["bundle_sha256"] == "deadbeef"


def test_record_fails_instead_of_chowning_when_target_group_entry_is_missing(tmp_path: Path) -> None:
    root = tmp_path / "root"
    (root / "etc").mkdir(parents=True)
    # "user" resolves to the current process's own uid in passwd (so a
    # `chown <uid>:` needs no privilege and would otherwise go unnoticed)
    # but has no matching entry in group. Before this was fixed, a
    # `chown "$(target_uid ...):$(target_gid ...)"` ran as `chown "1000:"`
    # (empty group segment) -- chown(1) treats a trailing empty group as
    # "leave the group unchanged" and exits 0 despite the group never
    # having resolved, and set -e does not catch the inner failure because
    # it is inside a command substitution nested in a larger command.
    (root / "etc" / "passwd").write_text(f"user:x:{os.getuid()}:1000::/home/user:/bin/bash\n", encoding="utf-8")
    (root / "etc" / "group").write_text("root:x:0:\n", encoding="utf-8")

    result = _run_record(root, "deadbeef")

    assert result.returncode != 0
    assert "group entry missing for user" in result.stderr


# ---------------------------------------------------------------------------
# apt packages: apps run as palmimo-app and cannot install system libraries
# themselves (see manifest owns.apt_packages) -- an app that needs one
# (e.g. opencv-python's libGL/libglib) only gets it through this bundle.
# ---------------------------------------------------------------------------


def test_install_records_an_apt_intent_for_each_manifest_apt_package(
    installed_root: tuple[Path, Path, Path],
) -> None:
    _root, fake_accounts, _uv_source = installed_root
    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    recorded = fake_accounts.read_text(encoding="utf-8")
    for pkg in manifest["owns"]["apt_packages"]:
        assert f"apt-get install {pkg}" in recorded


@pytest.fixture()
def minimum_apt_root(tmp_path: Path) -> tuple[Path, Path, Path]:
    if shutil.which("dpkg-query", path="/usr/bin:/bin:/usr/local/bin") is None:
        pytest.skip("requires Debian package database queries")
    bundle = tmp_path / "bundle"
    shutil.copytree(PLATFORM_DIR, bundle)
    manifest_path = bundle / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["owns"]["apt_minimum_versions"] = {"ca-certificates": "2.0"}
    manifest_path.write_text(json.dumps(manifest))
    root = tmp_path / "root"
    database = root / "var/lib/dpkg"
    database.mkdir(parents=True)
    return bundle, root, database / "status"


def _write_certificate_status(path: Path, version: str | None, status: str) -> None:
    path.write_text(
        f"Package: ca-certificates\nStatus: {status}\nArchitecture: all\n"
        f"Version: {version}\nDescription: test package\n\n"
        if version
        else ""
    )


@pytest.mark.parametrize(
    "installed_version,package_status,upgrade,configure",
    [
        (None, "", False, False),
        ("1.0", "install ok installed", True, True),
        ("2.0", "install ok installed", False, False),
        ("3.0", "install ok installed", False, False),
        ("1.0", "deinstall ok config-files", False, False),
        ("1.0", "hold ok installed", True, True),
        ("2.0", "install ok unpacked", False, True),
    ],
)
def test_install_records_apt_actions_for_package_state(
    tmp_path: Path,
    minimum_apt_root: tuple[Path, Path, Path],
    installed_version: str | None,
    package_status: str,
    upgrade: bool,
    configure: bool,
) -> None:
    bundle, root, status_path = minimum_apt_root
    _write_certificate_status(status_path, installed_version, package_status)
    accounts = tmp_path / "accounts"
    result = _run_install(root, accounts, _stub_uv(tmp_path), installer=bundle / "install.sh")
    assert result.returncode == 0, result.stderr
    intents = accounts.read_text().splitlines()
    assert ("apt-get install --only-upgrade ca-certificates" in intents) == upgrade
    assert ("dpkg --configure -a --force-confold" in intents) == configure


@pytest.mark.parametrize("version,status", [("1.0", "install ok installed"), ("2.0", "install ok unpacked")])
def test_install_fails_when_apt_minimum_remains_unsatisfied(
    tmp_path: Path, minimum_apt_root: tuple[Path, Path, Path], version: str, status: str
) -> None:
    bundle, root, status_path = minimum_apt_root
    _write_certificate_status(status_path, version, status)
    result = _run_install(
        root,
        tmp_path / "accounts",
        _stub_uv(tmp_path),
        installer=bundle / "install.sh",
        extra_env={"PALMIMO_FAKE_APT_VERIFY": "1"},
    )
    assert result.returncode != 0


# ---------------------------------------------------------------------------
# polkit unit-name patterns: 60-palmimo-app-platform.rules grants
# manage-units only to app IDs (<namespace>.<name>, doc/design/
# palmimo-app-platform.md 3.9) and to the sync unit's own instance form.
# There is no JS engine in this test environment to run the rules file
# itself, so the two regex literals are extracted from it and evaluated
# directly -- this still catches a regex edit that silently widens or
# narrows what the rule accepts, which a Python re-implementation typed by
# hand next to it would not.
# ---------------------------------------------------------------------------


def _polkit_unit_regexes() -> tuple[str, str]:
    text = POLKIT_RULES.read_text(encoding="utf-8")
    app = re.search(r"isAppUnit = unit && /(\^.*\$)/\.test\(unit\);", text)
    sync = re.search(r"isSyncUnit = unit && /(\^.*\$)/\.test\(unit\);", text)
    assert app and sync, "could not find isAppUnit/isSyncUnit regex literals in the rules file"
    return app.group(1), sync.group(1)


def _polkit_allowed_verbs() -> set[str]:
    return set(re.findall(r'verb === "([^"]+)"', POLKIT_RULES.read_text(encoding="utf-8")))


@pytest.mark.parametrize(
    "unit, expect_allowed",
    [
        ("palmimo-app@alice.teleop.service", True),
        # Pre-namespace unit names (bare app name, no "<namespace>.") must
        # no longer be granted -- an old unit left running across an
        # in-place platform upgrade must not keep being manageable.
        ("palmimo-app@teleop.service", False),
        ("palmimo-app@../x.service", False),
        # The sync unit's own pattern has no namespace segment; an app-ID-
        # shaped instance must not slip through it.
        ("palmimo-app-sync@alice.teleop.service", False),
    ],
)
def test_polkit_rules_grant_only_the_intended_unit_names(unit: str, expect_allowed: bool) -> None:
    app_regex, sync_regex = _polkit_unit_regexes()
    allowed = bool(re.fullmatch(app_regex, unit)) or bool(re.fullmatch(sync_regex, unit))
    assert allowed is expect_allowed


@pytest.mark.parametrize(
    ("verb", "expect_allowed"),
    [
        ("start", True),
        ("stop", True),
        ("restart", True),
        ("reset-failed", True),
        ("set-property", True),
        ("reload", False),
    ],
)
def test_polkit_rules_grant_only_the_intended_unit_verbs(verb: str, expect_allowed: bool) -> None:
    assert (verb in _polkit_allowed_verbs()) is expect_allowed


@pytest.mark.parametrize(
    ("path", "unit_name"),
    [
        (POLKIT_APP_DATA_PURGE_RULES, "palmimo-app-data-purge"),
        (POLKIT_APP_PURGE_RULES, "palmimo-app-purge"),
    ],
)
def test_app_data_purge_polkit_grants_portal_start_only(path: Path, unit_name: str) -> None:
    rule = path.read_text(encoding="utf-8")
    unit = re.search(rf"/\^{unit_name}@(.*)\\\.service\$/\.test\(unit\)", rule)
    assert unit
    token = runpy.run_path(str(APP_DATA_PURGE_HELPER))["TOKEN_PATTERN"]
    _, sync = _polkit_unit_regexes()
    assert f"^{unit[1]}$" == token.pattern
    assert sync == rf"^palmimo-app-sync@{unit[1]}\.service$"
    assert re.findall(r'action\.lookup\("verb"\) === "([^"]+)"', rule) == ["start"]
    assert re.findall(r'subject\.user !== "([^"]+)"', rule) == ["user"]
    assert re.findall(r'action\.id !== "([^"]+)"', rule) == ["org.freedesktop.systemd1.manage-units"]


def test_polkit_comitup_rule_grants_only_start_and_stop_of_comitup() -> None:
    text = POLKIT_COMITUP_RULES.read_text(encoding="utf-8")
    assert re.findall(r'action\.lookup\("unit"\) !== "([^"]+)"', text) == ["comitup.service"]
    assert set(re.findall(r'verb === "([^"]+)"', text)) == {"start", "stop"}


@pytest.mark.skipif(shutil.which("dpkg-query") is None, reason="dpkg-query not installed")
def test_verify_reports_missing_for_an_apt_package_not_in_the_dpkg_status_file(tmp_path: Path) -> None:
    verify_platform = _import_verify_platform()
    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    installed_pkg, *absent_pkgs = manifest["owns"]["apt_packages"]

    root = tmp_path / "root"
    dpkg_dir = root / "var" / "lib" / "dpkg"
    dpkg_dir.mkdir(parents=True)
    (dpkg_dir / "status").write_text(
        "\n".join(
            [
                f"Package: {installed_pkg}",
                "Status: install ok installed",
                "Priority: optional",
                "Section: libs",
                "Installed-Size: 1",
                "Maintainer: Test <test@example.com>",
                "Architecture: arm64",
                "Version: 1.0",
                "",
            ]
        ),
        encoding="utf-8",
    )

    diffs = verify_platform.verify(manifest, PLATFORM_DIR / "files", root, None)

    apt_diffs = [d for d in diffs if d["path"] in manifest["owns"]["apt_packages"]]
    assert apt_diffs == [{"kind": "missing", "path": pkg} for pkg in absent_pkgs]


def test_install_records_offline_display_unit_enable(installed_root: tuple[Path, Path, Path]) -> None:
    root, accounts, _ = installed_root
    assert f"systemctl --root={root} enable palmimo-display-firmware.service" in accounts.read_text().splitlines()
    unit_link = root / "etc/systemd/system/multi-user.target.wants/palmimo-display-firmware.service"
    unit_link.parent.mkdir(parents=True, exist_ok=True)
    unit_link.symlink_to("/not-required-by-verification")
    assert _run_install(root, accounts, None, command="verify").returncode == 0


def test_install_keeps_wifi_qr_reader_disabled(installed_root: tuple[Path, Path, Path]) -> None:
    root, accounts, _ = installed_root
    unit = "palmimo-wifi-qr.service"
    assert (root / "etc/systemd/system" / unit).is_file()
    assert not any("enable" in line and unit in line for line in accounts.read_text().splitlines())
    assert not list((root / "etc/systemd/system").glob(f"*.wants/{unit}"))


@pytest.mark.parametrize("root", ["/", "/offline"])
def test_display_enable_normalizes_root(root: str) -> None:
    text = INSTALL_SH.read_text()
    function = text[text.index("enable_display_firmware() {") : text.index("\ndo_install() {")]
    result = subprocess.run(
        ["bash", "-c", function + '\nsystemctl() { printf "%s\\n" "$@"; }; enable_display_firmware'],
        env={"PATH": "/usr/bin:/bin", "ROOT": root},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0
    assert result.stdout.splitlines() == [f"--root={root}", "enable", "palmimo-display-firmware.service"]


def test_install_records_offline_identity_relocate_unit_enable(installed_root: tuple[Path, Path, Path]) -> None:
    root, accounts, _ = installed_root
    assert f"systemctl --root={root} enable palmimo-identity-relocate.service" in accounts.read_text().splitlines()
    unit_link = root / "etc/systemd/system/multi-user.target.wants/palmimo-identity-relocate.service"
    unit_link.parent.mkdir(parents=True, exist_ok=True)
    unit_link.symlink_to("/not-required-by-verification")
    assert _run_install(root, accounts, None, command="verify").returncode == 0


def test_install_ships_display_asset_converter_and_decoder(installed_root: tuple[Path, Path, Path]) -> None:
    root, accounts, _ = installed_root
    converter = root / "usr/local/libexec/palmimo/palmimo-display-assets"
    assert (
        converter.read_bytes() == (PLATFORM_DIR / "files/usr/local/libexec/palmimo/palmimo-display-assets").read_bytes()
    )
    assert stat.S_IMODE(converter.stat().st_mode) == 0o755
    assert "apt-get install python3-pil" in accounts.read_text().splitlines()


def test_install_ships_protocol_named_firmware_and_retires_legacy_file(installed_root: tuple[Path, Path, Path]) -> None:
    root, accounts, uv_source = installed_root
    directory = root / "usr/local/lib/palmimo/display-firmware"
    manifest = json.loads((directory / "firmware.json").read_text())
    assert manifest["schema"] == 2
    assert set(manifest["firmware"]) == {"1", "2"}
    for protocol in (1, 2):
        filename = f"face_serial_v{protocol}.bin.gz"
        assert manifest["firmware"][str(protocol)]["file"] == filename
        assert (directory / filename).read_bytes() == (
            PLATFORM_DIR / "files/usr/local/lib/palmimo/display-firmware" / filename
        ).read_bytes()
    documentation = PLATFORM_DIR / "files/usr/share/doc/palmimo-display-firmware"
    for source in documentation.rglob("*"):
        if source.is_file():
            assert (
                root / "usr/share/doc/palmimo-display-firmware" / source.relative_to(documentation)
            ).read_bytes() == source.read_bytes()
    legacy = directory / "face_serial.bin.gz"
    legacy.write_bytes(b"old bundle leftover")
    assert _run_install(root, accounts, uv_source).returncode == 0
    assert not legacy.exists()


def test_standard_asset_preview_sources_match_binaries_and_are_owned() -> None:
    # Without this contract, a standard asset can ship without a readable Portal preview.
    assets = PLATFORM_DIR / "files/usr/local/share/palmimo/display-assets"
    binaries = {path.stem for path in assets.glob("*.bin")}
    sources = list((assets / "source").iterdir())
    assert binaries
    assert {path.name for path in sources} == {f"{name}.json" for name in binaries}
    owned = {entry["path"]: entry for entry in json.loads(MANIFEST_PATH.read_text())["owns"]["files"]}
    for source in sources:
        entry = owned[source.relative_to(PLATFORM_DIR / "files").as_posix()]
        assert (entry["owner"], entry["group"], entry["mode"]) == ("root", "root", "0644")
        assert isinstance(json.loads(source.read_bytes())["layers"], list)


def test_install_ships_standard_asset_preview_sources(installed_root: tuple[Path, Path, Path]) -> None:
    # Without this, installation can omit or alter previews even when the source tree is complete.
    root, _accounts, _uv = installed_root
    relative = Path("usr/local/share/palmimo/display-assets/source")
    expected = {path.name: path.read_bytes() for path in (PLATFORM_DIR / "files" / relative).iterdir()}
    installed = list((root / relative).iterdir())
    assert expected
    assert {path.name: path.read_bytes() for path in installed} == expected
    assert all(stat.S_IMODE(path.stat().st_mode) == 0o644 for path in installed)


def test_install_ships_asset_store_and_standard_assets(installed_root: tuple[Path, Path, Path]) -> None:
    root, _accounts, _uv = installed_root
    catalog = root / "usr/local/share/palmimo/display-assets/catalog.json"
    source = PLATFORM_DIR / "files/usr/local/share/palmimo/display-assets"
    assert json.loads(catalog.read_text()) == json.loads((source / "catalog.json").read_text())
    assert len(json.loads(catalog.read_text())["assets"]) == 14
    expected = {path.name: path.read_bytes() for path in source.glob("*.bin")}
    actual = {path.name: path.read_bytes() for path in catalog.parent.glob("*.bin")}
    assert len(actual) == 17
    assert actual == expected
    assert stat.S_IMODE(catalog.stat().st_mode) == 0o644
    helper = root / "usr/local/libexec/palmimo/display_assets.py"
    assert helper.read_bytes() == (PLATFORM_DIR / "files/usr/local/libexec/palmimo/display_assets.py").read_bytes()


@pytest.mark.parametrize("installed_version", [None, "0.165.0", "pinned", "999.0.0"])
def test_collector_installs_only_when_version_differs(tmp_path: Path, installed_version: str | None) -> None:
    bundle = _offline_collector_bundle(PLATFORM_DIR, tmp_path / "bundle")
    archive = tmp_path / "otelcol.tar.gz"
    version = _collector_entry(json.loads((bundle / "manifest.json").read_text()))["version"]
    if installed_version == "pinned":
        installed_version = version
    root = tmp_path / "root"
    dest = root / "usr/local/bin/otelcol-k8s"
    if installed_version:
        dest.parent.mkdir(parents=True)
        dest.write_text(f"#!/bin/sh\necho otelcol-k8s version {installed_version}\n")
        dest.chmod(0o755)
    if installed_version == version:
        archive.unlink()
    result = _run_install(
        root,
        tmp_path / "accounts",
        _stub_uv(tmp_path),
        installer=bundle / "install.sh",
        extra_env={"PALMIMO_OTELCOL_SOURCE": str(archive)},
    )
    assert result.returncode == 0, result.stderr
    assert subprocess.check_output([str(dest), "--version"], text=True).strip() == f"otelcol-k8s version {version}"
    assert not (root / "home/user/.local/bin/otelcol-k8s").exists()


@pytest.mark.parametrize("failure", ["checksum", "version"])
def test_collector_rejects_invalid_archive_without_replacing_binary(tmp_path: Path, failure: str) -> None:
    bundle = _offline_collector_bundle(PLATFORM_DIR, tmp_path / "bundle")
    archive = tmp_path / "otelcol.tar.gz"
    if failure == "checksum":
        archive.write_bytes(b"corrupt archive")
    else:
        stub = tmp_path / "fake-otelcol"
        stub.write_text("#!/bin/sh\necho otelcol-k8s version 0.165.0\n")
        with tarfile.open(archive, "w:gz") as tar:
            tar.add(stub, arcname="otelcol-k8s")
        manifest_path = bundle / "manifest.json"
        manifest = json.loads(manifest_path.read_text())
        _collector_entry(manifest)["sha256"] = hashlib.sha256(archive.read_bytes()).hexdigest()
        manifest_path.write_text(json.dumps(manifest))
    root = tmp_path / "root"
    dest = root / "usr/local/bin/otelcol-k8s"
    dest.parent.mkdir(parents=True)
    original = "#!/bin/sh\necho otelcol-k8s version 0.164.0\n"
    dest.write_text(original)
    dest.chmod(0o755)
    result = _run_install(
        root,
        tmp_path / "accounts",
        _stub_uv(tmp_path),
        installer=bundle / "install.sh",
        extra_env={"PALMIMO_OTELCOL_SOURCE": str(archive)},
    )
    assert result.returncode != 0
    assert dest.read_text() == original


@pytest.mark.parametrize("version", ["0.165.0", "unreadable", "non-utf8", "timeout"])
def test_verify_reports_collector_version_drift(installed_root: tuple[Path, Path, Path], version: str) -> None:
    root, accounts, _ = installed_root
    body = {"non-utf8": "printf '\\377'", "timeout": "exec sleep 20"}.get(
        version, f"echo otelcol-k8s version {version}"
    )
    (root / "usr/local/bin/otelcol-k8s").write_text(f"#!/bin/sh\n{body}\n")
    result = _run_install(root, accounts, None, command="verify")
    assert result.returncode == 1
    diffs = [json.loads(line) for line in result.stdout.splitlines()]
    assert any(d["kind"] == "version" and d["path"] == "usr/local/bin/otelcol-k8s" for d in diffs)


@pytest.mark.parametrize("drift", ["user", "group", "membership", "primary"])
def test_verify_reports_collector_account_drift(installed_root: tuple[Path, Path, Path], drift: str) -> None:
    root, accounts, _ = installed_root
    lines = accounts.read_text().splitlines()
    if drift == "user":
        lines = [line for line in lines if not line.endswith(" palmimo-otelcol") or not line.startswith("useradd ")]
    elif drift == "group":
        lines.remove("groupadd --system palmimo-otelcol")
    elif drift == "membership":
        lines.remove("usermod -aG palmimo-otelcol user")
    else:
        lines = [line.replace("--gid palmimo-otelcol", "--gid palmimo-apps") for line in lines]
    accounts.write_text("\n".join(lines) + "\n")
    result = _run_install(root, accounts, None, command="verify")
    assert result.returncode == 1
    diffs = [json.loads(line) for line in result.stdout.splitlines()]
    kind = {
        "user": "user_missing",
        "group": "group_missing",
        "membership": "group_membership",
        "primary": "primary_group",
    }[drift]
    name = "user" if drift == "membership" else "palmimo-otelcol"
    assert any(d["kind"] == kind and d["path"] == name for d in diffs)


@pytest.fixture
def collector_launch(tmp_path: Path) -> tuple[dict[str, str], Path]:
    root = tmp_path / "collector"
    for directory in (
        "usr/lib/palmimo/otelcol",
        "usr/local/bin",
        "var/lib/palmimo/otelcol",
        "run/palmimo-otelcol",
        "var/log/palmimo/telemetry",
        "var/lib/palmimo/otelcol-state/queue",
    ):
        (root / directory).mkdir(parents=True)
    shutil.copyfile(
        PLATFORM_DIR / "files/usr/lib/palmimo/otelcol/config.yaml", root / "usr/lib/palmimo/otelcol/config.yaml"
    )
    binary = root / "usr/local/bin/otelcol-k8s"
    binary.write_text(
        '#!/bin/sh\nif [ "$1" = validate ]; then\n'
        'printf "%s\\n" "$2" >> "$VALIDATION_CALLS"\n'
        'cat "${2#--config=}" > "$VALIDATED_CONFIG"\n'
        'exit "${VALIDATE_STATUS:-0}"\nfi\n'
        'cat "${1#--config=}" > "$EXEC_CONFIG"\n'
        'printf "%s\\n" "$@"\n'
    )
    binary.chmod(0o755)
    return {
        **os.environ,
        "PALMIMO_OTELCOL_ROOT": str(root),
        "INVOCATION_ID": "test-invocation",
        "VALIDATION_CALLS": str(root / "validation-calls"),
        "VALIDATED_CONFIG": str(root / "validated-config"),
        "EXEC_CONFIG": str(root / "exec-config"),
    }, root


def _launch_collector(env: dict[str, str], *args: str, umask: int = 0o027) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-I", str(PLATFORM_DIR / "files/usr/lib/palmimo/otelcol-launch"), *args],
        env=env,
        capture_output=True,
        text=True,
        umask=umask,
    )


def _assert_collector_config_matches(actual: bytes, original: bytes) -> None:
    document = json.loads(actual)
    expected = json.loads(original)
    document.get("processors", {}).pop("resource/palmimo_versions", None)
    document.get("processors", {}).pop("attributes/palmimo_board", None)
    if not document.get("processors") and "processors" not in expected:
        document.pop("processors", None)
    for pipeline in document.get("service", {}).get("pipelines", {}).values():
        if "processors" in pipeline:
            pipeline["processors"] = [
                p for p in pipeline["processors"] if p not in ("resource/palmimo_versions", "attributes/palmimo_board")
            ]
    assert document == expected


@pytest.mark.parametrize("source", ["portal", "default", "invalid-portal"])
@pytest.mark.parametrize("indent", [None, 2])
def test_collector_launcher_inserts_versions_after_memory_limiter(
    collector_launch: tuple[dict[str, str], Path], source: str, indent: int | None
) -> None:
    env, root = collector_launch
    (root / "var/lib/palmimo/otelcol/versions.env").write_text("PALMIMO_PORTAL_VERSION=0.3.4-rc5\n")
    installed = root / "var/lib/palmimo/platform/installed.json"
    installed.parent.mkdir()
    installed.write_text(json.dumps({"version": 11, "bundle_sha256": "abcdef0123456789" * 4}))
    default = root / "usr/lib/palmimo/otelcol/config.yaml"
    default.write_text(json.dumps(json.loads(default.read_bytes()), indent=indent))
    config: dict = {
        "processors": {"batch": {}, "memory_limiter/named": {}},
        "extensions": {"health_check": {"endpoint": "127.0.0.1:13133"}},
        "service": {
            "pipelines": {
                "traces": {"processors": ["batch"]},
                "metrics/host": {"processors": ["memory_limiter/named", "batch"]},
                "logs": {"processors": ["batch", "memory_limiter/named"]},
                "logs/extra": {"processors": []},
            }
        },
    }
    candidate = root / "var/lib/palmimo/otelcol/config.yaml"
    if source == "portal":
        candidate.write_text(json.dumps(config, indent=indent))
    elif source == "invalid-portal":
        config["service"]["pipelines"]["logs"]["processors"] = None
        candidate.write_text(json.dumps(config, indent=indent))
    original = (candidate if source == "portal" else default).read_bytes()
    result = _launch_collector(env)
    assert result.returncode == 0, result.stderr
    actual = Path(env["EXEC_CONFIG"]).read_bytes()
    assert actual == (root / "run/palmimo-otelcol/config.yaml").read_bytes()
    assert actual == Path(env["VALIDATED_CONFIG"]).read_bytes()
    effective = json.loads(actual)
    attributes = effective["processors"]["resource/palmimo_versions"]["attributes"]
    original_pipelines = json.loads(original)["service"]["pipelines"]
    assert effective["service"]["pipelines"].keys() == original_pipelines.keys()
    for name, pipeline in effective["service"]["pipelines"].items():
        processors = [p for p in pipeline["processors"] if p != "attributes/palmimo_board"]
        previous = original_pipelines[name]["processors"]
        position = next((i + 1 for i, name in enumerate(previous) if name.split("/", 1)[0] == "memory_limiter"), 0)
        assert processors == [*previous[:position], "resource/palmimo_versions", *previous[position:]]
    assert attributes == [
        {"key": "palmimo.portal.version", "value": "0.3.4-rc5", "action": "upsert"},
        {"key": "palmimo.platform.version", "value": "11", "action": "upsert"},
        {"key": "palmimo.platform.bundle_sha256", "value": "abcdef012345", "action": "upsert"},
    ]
    status = json.loads((root / "run/palmimo-otelcol/status.json").read_bytes())
    assert status["source"] == ("portal" if source == "portal" else "default")
    assert status["reason"] == {"portal": None, "default": "missing", "invalid-portal": "invalid"}[source]
    assert status["sha256"] == hashlib.sha256(original).hexdigest()
    assert status["effective_sha256"] == hashlib.sha256(actual).hexdigest()
    assert (candidate if source == "portal" else default).read_bytes() == original


@pytest.mark.parametrize("source", ["portal", "default"])
def test_collector_launcher_inserts_board_type_only_in_metrics(
    collector_launch: tuple[dict[str, str], Path], source: str
) -> None:
    env, root = collector_launch
    config = {
        "processors": {"memory_limiter": {}, "batch": {}},
        "extensions": {"health_check": {"endpoint": "127.0.0.1:13133"}},
        "service": {
            "pipelines": {
                name: {"processors": ["memory_limiter", "batch"]}
                for name in ("metrics", "metrics/host", "traces", "logs")
            }
        },
    }
    path = root / (
        "var/lib/palmimo/otelcol/config.yaml" if source == "portal" else "usr/lib/palmimo/otelcol/config.yaml"
    )
    path.write_text(json.dumps(config))
    result = _launch_collector(env)
    assert result.returncode == 0, result.stderr
    effective = json.loads(Path(env["EXEC_CONFIG"]).read_bytes())
    assert effective["processors"]["attributes/palmimo_board"] == {
        "include": {"match_type": "strict", "metric_names": ["hw.temperature", "hw.temperature.limit"]},
        "actions": [{"key": "hw.type", "value": "board", "action": "insert"}],
    }
    for name, pipeline in effective["service"]["pipelines"].items():
        expected = ["memory_limiter", "resource/palmimo_versions"]
        if name.split("/", 1)[0] == "metrics":
            expected.append("attributes/palmimo_board")
        assert pipeline["processors"] == [*expected, "batch"]
    assert json.loads((root / "run/palmimo-otelcol/status.json").read_bytes())["source"] == source


@pytest.mark.parametrize("source", ["portal", "default"])
@pytest.mark.parametrize("processor", ["resource/palmimo_versions", "attributes/palmimo_board"])
def test_collector_launcher_retries_without_versions_when_only_the_processor_is_rejected(
    collector_launch: tuple[dict[str, str], Path], source: str, processor: str
) -> None:
    env, root = collector_launch
    default = root / "usr/lib/palmimo/otelcol/config.yaml"
    document = json.loads(default.read_bytes())
    for exporter in document["exporters"].values():
        exporter["path"] = str(root / "var/log/palmimo/telemetry" / Path(exporter["path"]).name)
    document["processors"]["batch"]["timeout"] = "7s"
    candidate = root / "var/lib/palmimo/otelcol/config.yaml"
    if source == "portal":
        candidate.write_text(json.dumps(document))
    original = (candidate if source == "portal" else default).read_bytes()
    binary = root / "usr/local/bin/otelcol-k8s"
    binary.write_text(
        binary.read_text().replace(
            'exit "${VALIDATE_STATUS:-0}"',
            f'if /usr/bin/grep -q {processor} "${{2#--config=}}"; then exit 1; fi\nexit 0',
        )
    )
    result = _launch_collector(env)
    assert result.returncode == 0, result.stderr
    actual = Path(env["EXEC_CONFIG"]).read_bytes()
    assert actual == original
    status = json.loads((root / "run/palmimo-otelcol/status.json").read_bytes())
    assert status == {
        "source": source,
        "reason": None if source == "portal" else "missing",
        "sha256": hashlib.sha256(original).hexdigest(),
        "effective_sha256": hashlib.sha256(actual).hexdigest(),
        "invocation_id": "test-invocation",
    }
    assert len(Path(env["VALIDATION_CALLS"]).read_text().splitlines()) == 2


@pytest.mark.parametrize(
    "contents,version",
    [
        ("PALMIMO_PORTAL_VERSION=0.3.4\n", "0.3.4"),
        (
            "PALMIMO_OTELCOL_ROOT=/outside\nLD_PRELOAD=/outside.so\nGOMEMLIMIT=1MiB\nPALMIMO_PORTAL_VERSION=0.3.4\n",
            "0.3.4",
        ),
        ('PALMIMO_PORTAL_VERSION="0.3.4"\n', None),
        ("OTHER=0.3.4\n", None),
        ("PALMIMO_PORTAL_VERSION=0.3.4\nPALMIMO_PORTAL_VERSION=0.3.5\n", None),
    ],
)
def test_collector_launcher_reads_only_portal_version_without_importing_environment(
    collector_launch: tuple[dict[str, str], Path], contents: str, version: str | None
) -> None:
    env, root = collector_launch
    env["PALMIMO_PORTAL_VERSION"] = "9.9.9"
    env["GOMEMLIMIT"] = "200MiB"
    env.pop("LD_PRELOAD", None)
    (root / "var/lib/palmimo/otelcol/versions.env").write_text(contents)
    binary = root / "usr/local/bin/otelcol-k8s"
    binary.write_text(
        binary.read_text()
        + 'printf "%s\\n" "$PALMIMO_OTELCOL_ROOT" "$GOMEMLIMIT" "${LD_PRELOAD-unset}" "$PALMIMO_PORTAL_VERSION" > "$EXEC_ENV"\n'
    )
    env["EXEC_ENV"] = str(root / "exec-env")
    result = _launch_collector(env)
    assert result.returncode == 0, result.stderr
    actual = json.loads(Path(env["EXEC_CONFIG"]).read_bytes())
    attribute = next(
        a
        for a in actual["processors"]["resource/palmimo_versions"]["attributes"]
        if a["key"] == "palmimo.portal.version"
    )
    assert attribute == (
        {"key": "palmimo.portal.version", "value": version, "action": "upsert"}
        if version
        else {"key": "palmimo.portal.version", "action": "delete"}
    )
    assert Path(env["EXEC_ENV"]).read_text().splitlines() == [str(root), "200MiB", "unset", "9.9.9"]
    if contents != "PALMIMO_PORTAL_VERSION=0.3.4\n":
        assert any("versions.env" in line for line in result.stderr.splitlines())
    unit = (PLATFORM_DIR / "files/etc/systemd/system/palmimo-otelcol.service").read_text()
    assert not re.search(r"^EnvironmentFile=.*versions\.env", unit, re.M)


@pytest.mark.parametrize(
    "case,omitted",
    [
        ("missing-installed", {"platform.version", "platform.bundle_sha256"}),
        ("unreadable-installed", {"platform.version", "platform.bundle_sha256"}),
        ("broken-installed", {"platform.version", "platform.bundle_sha256"}),
        ("non-object-installed", {"platform.version", "platform.bundle_sha256"}),
        ("missing-env", {"portal.version"}),
        ("dollar-env", {"portal.version"}),
        ("long-env", {"portal.version"}),
        ("quoted-env", {"portal.version"}),
        ("string-version", {"platform.version"}),
        ("bool-version", {"platform.version"}),
        ("float-version", {"platform.version"}),
        ("bad-sha", {"platform.bundle_sha256"}),
        ("short-sha", {"platform.bundle_sha256"}),
        ("no-values", {"portal.version", "platform.version", "platform.bundle_sha256"}),
    ],
)
def test_collector_launcher_deletes_unavailable_versions_and_reports_reasons(
    collector_launch: tuple[dict[str, str], Path], case: str, omitted: set[str]
) -> None:
    env, root = collector_launch
    portal = {"dollar-env": "0.3.$4", "long-env": "a" * 65, "quoted-env": '"0.3.4"'}.get(case, "0.3.4")
    if case not in ("missing-env", "no-values"):
        (root / "var/lib/palmimo/otelcol/versions.env").write_text(f"PALMIMO_PORTAL_VERSION={portal}\n")
    installed = root / "var/lib/palmimo/platform/installed.json"
    installed.parent.mkdir()
    values = {"version": 11, "bundle_sha256": "a" * 64}
    if case in ("string-version", "bool-version", "float-version"):
        values["version"] = {"string-version": "11", "bool-version": True, "float-version": 11.0}[case]
    elif case in ("bad-sha", "short-sha"):
        values["bundle_sha256"] = "z" * 64 if case == "bad-sha" else "abc"
    if case == "unreadable-installed":
        installed.mkdir()
    elif case not in ("missing-installed", "no-values"):
        installed.write_text(
            "broken" if case == "broken-installed" else "[]" if case == "non-object-installed" else json.dumps(values)
        )
    candidate = root / "var/lib/palmimo/otelcol/config.yaml"
    candidate.write_text(
        json.dumps(
            {
                "extensions": {"health_check": {"endpoint": "127.0.0.1:13133"}},
                "service": {"pipelines": {"logs": {"receivers": ["otlp"]}}},
            }
        )
    )
    result = _launch_collector(env)
    assert result.returncode == 0, result.stderr
    effective = json.loads(Path(env["EXEC_CONFIG"]).read_bytes())
    attributes = effective["processors"]["resource/palmimo_versions"]["attributes"]
    assert {a["key"] for a in attributes} == {
        "palmimo.portal.version",
        "palmimo.platform.version",
        "palmimo.platform.bundle_sha256",
    }
    assert {a["key"] for a in attributes if a["action"] == "delete"} == {"palmimo." + key for key in omitted}
    for attribute in attributes:
        if attribute["action"] == "delete":
            assert "value" not in attribute
    assert effective["service"]["pipelines"]["logs"]["processors"] == ["resource/palmimo_versions"]
    for key in omitted:
        lines = [line for line in result.stderr.splitlines() if "palmimo." + key in line]
        assert len(lines) == 1
        assert lines[0].split("palmimo." + key, 1)[1].strip(" :")


@pytest.mark.parametrize(
    "candidate",
    [
        "missing",
        "unreadable",
        pytest.param("permission", marks=pytest.mark.skipif(os.geteuid() == 0, reason="root can read mode 0000")),
        "non-json",
        "non-object",
        "outside",
        "parent",
        "symlink",
        "storage-outside",
        "compaction-outside",
        "storage-parent",
        "storage-symlink",
        "validate-failure",
        "valid",
    ],
)
@pytest.mark.parametrize("invocation", [True, False])
@pytest.mark.parametrize("umask", [0o027, 0o077])
def test_collector_launcher_selects_config(
    collector_launch: tuple[dict[str, str], Path], candidate: str, invocation: bool, umask: int
) -> None:
    env, root = collector_launch
    if not invocation:
        env.pop("INVOCATION_ID", None)
    config = root / "var/lib/palmimo/otelcol/config.yaml"
    logs = root / "var/log/palmimo/telemetry"
    queue = root / "var/lib/palmimo/otelcol-state/queue"
    document: dict = {
        "exporters": {"file": {"path": str(logs / "local/log.jsonl")}},
        "extensions": {
            "health_check": {"endpoint": "127.0.0.1:13133"},
            "file_storage/remote": {
                "directory": str(queue / "remote"),
                "compaction": {"directory": str(queue / "compact")},
            },
        },
    }
    if candidate == "outside":
        document["exporters"]["file"]["path"] = str(root / "outside.jsonl")
    elif candidate == "parent":
        document["exporters"]["file"]["path"] = str(logs / "../escape.jsonl")
    elif candidate == "symlink":
        (logs / "link").symlink_to(root, target_is_directory=True)
        document["exporters"]["file"]["path"] = str(logs / "link/escape.jsonl")
    elif candidate == "storage-outside":
        document["extensions"]["file_storage/remote"]["directory"] = str(root / "outside")
    elif candidate == "compaction-outside":
        document["extensions"]["file_storage/remote"]["compaction"]["directory"] = str(root / "outside")
    elif candidate == "storage-parent":
        document["extensions"]["file_storage/remote"]["directory"] = str(queue / "../escape")
    elif candidate == "storage-symlink":
        (queue / "remote").symlink_to(root, target_is_directory=True)
    elif candidate == "validate-failure":
        env["VALIDATE_STATUS"] = "1"
    if candidate == "unreadable":
        config.mkdir()
    elif candidate != "missing":
        config.write_text(
            "not json" if candidate == "non-json" else "[]" if candidate == "non-object" else json.dumps(document)
        )
    if candidate == "permission":
        config.chmod(0o000)
    result = _launch_collector(env, umask=umask)
    assert result.returncode == 0, result.stderr
    snapshot = root / "run/palmimo-otelcol/config.yaml"
    status = root / "run/palmimo-otelcol/status.json"
    expected = config if candidate == "valid" else root / "usr/lib/palmimo/otelcol/config.yaml"
    _assert_collector_config_matches(snapshot.read_bytes(), expected.read_bytes())
    assert stat.S_IMODE(snapshot.stat().st_mode) == 0o640
    assert stat.S_IMODE(status.stat().st_mode) == 0o644
    reason = {"valid": None, "missing": "missing", "unreadable": "unreadable", "permission": "unreadable"}.get(
        candidate, "invalid"
    )
    assert json.loads(status.read_text()) == {
        "source": "portal" if candidate == "valid" else "default",
        "reason": reason,
        "sha256": hashlib.sha256(expected.read_bytes()).hexdigest(),
        "effective_sha256": hashlib.sha256(snapshot.read_bytes()).hexdigest(),
        "invocation_id": "test-invocation" if invocation else None,
    }
    assert result.stdout.strip() == f"--config={snapshot}"


@pytest.mark.parametrize(
    "mutation",
    [
        "top-colon",
        "nested-colon",
        "storage-colon",
        "list-colon",
        "file-provider",
        "env-provider",
        "list-provider",
        "odd-dollars",
        "escaped-provider",
        "even-dollars",
        "path-dollars",
        "queue-dollars",
        "receiver",
        "processor",
        "reserved-processor",
        "reserved-board-processor",
        "exporter",
        "extension",
        "connector",
        "telemetry-logs",
        "health-missing",
        "health-endpoint-missing",
        "health-endpoint-wrong",
        "allowed-types",
        "named-types",
    ],
)
def test_collector_launcher_restricts_portal_config(
    collector_launch: tuple[dict[str, str], Path], mutation: str
) -> None:
    env, root = collector_launch
    config: dict = {
        "receivers": {"otlp": {"protocols": {"http": {"endpoint": "127.0.0.1:4318"}}}},
        "processors": {"batch": {}},
        "exporters": {"file/a": {"path": str(root / "var/log/palmimo/telemetry/a.jsonl")}},
        "extensions": {"health_check": {"endpoint": "127.0.0.1:13133"}},
        "service": {
            "extensions": ["health_check"],
            "telemetry": {"metrics": {"level": "none"}},
            "pipelines": {"logs": {"receivers": ["otlp"], "processors": ["batch"], "exporters": ["file/a"]}},
        },
    }
    if mutation == "top-colon":
        config["exporters::file/a::path"] = "/out/x"
    elif mutation == "nested-colon":
        config["exporters"] = {"file::path": "/out/x"}
    elif mutation == "storage-colon":
        config["extensions::file_storage/q"] = {"directory": str(root / "var/lib/palmimo/otelcol-state/queue/q")}
    elif mutation == "list-colon":
        config["processors"]["resource_detection"] = {"attributes": [{"nested::key": "value"}]}
    elif mutation in ("file-provider", "env-provider", "odd-dollars", "escaped-provider", "even-dollars"):
        token = {
            "file-provider": "${file:/out/config}",
            "env-provider": "${env:HOME}",
            "odd-dollars": "$$${env:HOME}",
            "escaped-provider": "$${env:HOME}",
            "even-dollars": "$$$${env:HOME}",
        }[mutation]
        if mutation in ("escaped-provider", "even-dollars"):
            config["exporters"]["otlp_http/b"] = {"headers": {"x": token}}
        else:
            config["exporters"]["file/a"]["path"] += token
    elif mutation == "path-dollars":
        config["exporters"]["file/a"]["path"] = str(root / "var/log/palmimo/telemetry/a$$b.jsonl")
    elif mutation == "queue-dollars":
        config["extensions"]["file_storage/q"] = {"directory": str(root / "var/lib/palmimo/otelcol-state/queue/q$$b")}
    elif mutation == "list-provider":
        config["processors"]["resource_detection"] = {"detectors": ["${env:DETECTOR}"]}
    elif mutation in ("receiver", "processor", "exporter", "extension"):
        section = {
            "receiver": "receivers",
            "processor": "processors",
            "exporter": "exporters",
            "extension": "extensions",
        }[mutation]
        config[section]["unknown/component"] = {}
    elif mutation == "reserved-processor":
        config["processors"]["resource/palmimo_versions"] = {"attributes": []}
    elif mutation == "reserved-board-processor":
        config["processors"]["attributes/palmimo_board"] = {"actions": []}
    elif mutation == "connector":
        config["connectors"] = {"unknown/component": {}}
    elif mutation == "telemetry-logs":
        config["service"]["telemetry"]["logs"] = {"output_paths": ["/out/x"]}
    elif mutation == "health-missing":
        config["extensions"] = {}
    elif mutation == "health-endpoint-missing":
        config["extensions"]["health_check"] = {}
    elif mutation == "health-endpoint-wrong":
        config["extensions"]["health_check"]["endpoint"] = "0.0.0.0:13133"
    elif mutation in ("allowed-types", "named-types"):
        suffix = "/named" if mutation == "named-types" else ""
        config = {
            "receivers": {name + suffix: {} for name in ("otlp", "host_metrics")},
            "processors": {name + suffix: {} for name in ("memory_limiter", "resource_detection", "batch")},
            "exporters": {
                "file" + suffix: {"path": str(root / "var/log/palmimo/telemetry/a.jsonl")},
                "otlp_http" + suffix: {},
            },
            "extensions": {
                "health_check" + suffix: {"endpoint": "127.0.0.1:13133"},
                "file_storage" + suffix: {"directory": str(root / "var/lib/palmimo/otelcol-state/queue/q")},
            },
        }
    candidate = root / "var/lib/palmimo/otelcol/config.yaml"
    candidate.write_text(json.dumps(config))
    result = _launch_collector(env)
    assert result.returncode == 0, result.stderr
    status = json.loads((root / "run/palmimo-otelcol/status.json").read_bytes())
    accepted = mutation in ("escaped-provider", "even-dollars", "allowed-types", "named-types")
    assert status["source"] == ("portal" if accepted else "default")
    assert status["reason"] == (None if accepted else "invalid")
    assert Path(env["VALIDATION_CALLS"]).exists()
    expected = candidate if accepted else root / "usr/lib/palmimo/otelcol/config.yaml"
    _assert_collector_config_matches(Path(env["EXEC_CONFIG"]).read_bytes(), expected.read_bytes())
    assert result.stdout.strip() == f"--config={root / 'run/palmimo-otelcol/config.yaml'}"


def test_collector_launcher_records_validate_timeout(
    collector_launch: tuple[dict[str, str], Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    env, root = collector_launch
    (root / "var/lib/palmimo/otelcol/config.yaml").write_text(
        json.dumps({"extensions": {"health_check": {"endpoint": "127.0.0.1:13133"}}})
    )
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(sys, "argv", ["otelcol-launch"])

    clock = [0.0]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])

    def timeout(*args: object, **kwargs: object) -> None:
        clock[0] += 30
        raise subprocess.TimeoutExpired("otelcol-k8s", 30)

    class ExecutedError(Exception):
        pass

    def execute(binary: Path, args: list[str]) -> None:
        subprocess.check_call([str(binary), *args[1:]])
        raise ExecutedError

    monkeypatch.setattr(subprocess, "run", timeout)
    monkeypatch.setattr(os, "execv", execute)
    with pytest.raises(ExecutedError):
        runpy.run_path(str(PLATFORM_DIR / "files/usr/lib/palmimo/otelcol-launch"), run_name="__main__")
    assert clock[0] == 30
    snapshot = root / "run/palmimo-otelcol/config.yaml"
    default = root / "usr/lib/palmimo/otelcol/config.yaml"
    assert snapshot.read_bytes() == default.read_bytes()
    assert Path(env["EXEC_CONFIG"]).read_bytes() == default.read_bytes()
    assert json.loads((root / "run/palmimo-otelcol/status.json").read_bytes()) == {
        "source": "default",
        "reason": "validate_timeout",
        "sha256": hashlib.sha256(default.read_bytes()).hexdigest(),
        "effective_sha256": hashlib.sha256(default.read_bytes()).hexdigest(),
        "invocation_id": "test-invocation",
    }


@pytest.mark.parametrize("failure", ["snapshot", "status", "mkdir"])
def test_collector_launcher_falls_back_on_exception(
    collector_launch: tuple[dict[str, str], Path], failure: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    env, root = collector_launch
    runtime = root / "run/palmimo-otelcol"
    status = runtime / "status.json"
    status.write_text("{}{not current status}")
    if failure == "mkdir":
        status.unlink()
        runtime.rmdir()
        runtime.write_text("blocked")
    elif failure == "snapshot":
        (runtime / "config.yaml").mkdir()
    replace = os.replace

    def replace_file(source: str, destination: Path) -> None:
        if failure == "status" and destination == status:
            raise PermissionError("status write failed")
        replace(source, destination)

    executed: list[list[str]] = []

    def execute(binary: Path, args: list[str]) -> None:
        executed.append(args)
        subprocess.check_call([str(binary), *args[1:]])
        raise SystemExit(0)

    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(sys, "argv", ["otelcol-launch"])
    monkeypatch.setattr(os, "replace", replace_file)
    monkeypatch.setattr(os, "execv", execute)
    with pytest.raises(SystemExit) as result:
        runpy.run_path(str(PLATFORM_DIR / "files/usr/lib/palmimo/otelcol-launch"), run_name="__main__")
    assert result.value.code == 0
    default = root / "usr/lib/palmimo/otelcol/config.yaml"
    assert executed == [[str(root / "usr/local/bin/otelcol-k8s"), f"--config={default}"]]
    assert Path(env["EXEC_CONFIG"]).read_bytes() == default.read_bytes()
    assert not status.exists()


def _portal_power_config(root: Path) -> dict:
    config = json.loads((REPO_ROOT / "tests/fixtures/otelcol-journald.json").read_text())
    for exporter in config["exporters"].values():
        if "path" in exporter:
            exporter["path"] = str(root / exporter["path"].lstrip("/"))
    for extension in config["extensions"].values():
        for settings in (extension, extension.get("compaction", {})):
            if "directory" in settings:
                settings["directory"] = str(root / settings["directory"].lstrip("/"))
    return config


@pytest.mark.parametrize(
    "change,accepted",
    [
        ("canonical", True),
        ("journalctl_path", False),
        ("root_path", False),
        ("grep", False),
        ("dmesg", False),
        ("name", False),
    ],
)
def test_collector_launcher_accepts_only_canonical_journald(
    collector_launch: tuple[dict[str, str], Path], change: str, accepted: bool
) -> None:
    env, root = collector_launch
    config = _portal_power_config(root)
    receiver = config["receivers"]["journald/power"]
    if change == "name":
        config["receivers"]["journald/other"] = config["receivers"].pop("journald/power")
        config["service"]["pipelines"]["logs/power"]["receivers"] = ["journald/other"]
    elif change != "canonical":
        receiver[change] = {"journalctl_path": "/bin/true", "root_path": "/tmp", "grep": ".*", "dmesg": True}[change]
    binary = root / "usr/local/bin/otelcol-k8s"
    binary.write_text(
        binary.read_text().replace(
            'if [ "$1" = validate ]; then',
            'if [ "$1" = validate ]; then\n'
            'case "$(cat "${2#--config=}")" in *journald/power*)\n'
            'test -d "$JOURNALD_STORAGE" || exit 1;; esac',
        )
    )
    env["JOURNALD_STORAGE"] = str(root / "var/lib/palmimo/otelcol-state/queue/journald")
    candidate = root / "var/lib/palmimo/otelcol/config.yaml"
    candidate.write_text(json.dumps(config))
    result = _launch_collector(env)
    assert result.returncode == 0, result.stderr
    status = json.loads((root / "run/palmimo-otelcol/status.json").read_text())
    assert status["source"] == ("portal" if accepted else "default")
    expected = candidate if accepted else root / "usr/lib/palmimo/otelcol/config.yaml"
    _assert_collector_config_matches((root / "exec-config").read_bytes(), expected.read_bytes())
    if accepted:
        directory = root / "var/lib/palmimo/otelcol-state/queue/journald"
        assert directory.is_dir()
        assert stat.S_IMODE(directory.stat().st_mode) == 0o750


@pytest.mark.parametrize("umask", [0o027, 0o077])
def test_collector_launcher_creates_file_parents(collector_launch: tuple[dict[str, str], Path], umask: int) -> None:
    env, root = collector_launch
    logs = root / "var/log/palmimo/telemetry"
    config = {
        "exporters": {"file/traces": {"path": str(logs / "destination/nested/traces.jsonl")}},
        "extensions": {"health_check": {"endpoint": "127.0.0.1:13133"}},
    }
    (root / "var/lib/palmimo/otelcol/config.yaml").write_text(json.dumps(config))
    result = _launch_collector(env, umask=umask)
    assert result.returncode == 0, result.stderr
    for directory in (logs / "destination", logs / "destination/nested"):
        assert directory.is_dir()
        assert stat.S_IMODE(directory.stat().st_mode) == 0o750


@pytest.mark.parametrize(
    "state",
    [
        "portal",
        "versions",
        "default",
        "unhealthy",
        "disconnected",
        "stale",
        "bad-hash",
        "bad-status",
        "delete-error",
        "no-storage",
        "power-off",
        "status-write-error",
    ],
)
def test_collector_confirm_cleans_only_unused_queues(
    collector_launch: tuple[dict[str, str], Path], state: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    import http.client

    env, root = collector_launch
    if state == "versions":
        (root / "var/lib/palmimo/otelcol/versions.env").write_text("PALMIMO_PORTAL_VERSION=0.3.4\n")
    queue = root / "var/lib/palmimo/otelcol-state/queue"
    logs = root / "var/log/palmimo/telemetry"
    for directory in (queue / "used/nested", queue / "compact", queue / "journald", queue / "unused", logs / "removed"):
        directory.mkdir(parents=True)
        (directory / "data").write_text("keep local records")
    (queue / "link").symlink_to(logs, target_is_directory=True)
    config = {
        "extensions": {
            "health_check": {"endpoint": "127.0.0.1:13133"},
            "file_storage/journald": {"directory": str(queue / "journald")},
            "file_storage": {
                "directory": str(queue / "used/nested"),
                "compaction": {"directory": str(queue / "compact")},
            },
        }
    }
    if state == "no-storage":
        config = {"extensions": {"health_check": {"endpoint": "127.0.0.1:13133"}}}
    elif state == "power-off":
        config["extensions"].pop("file_storage/journald")
    elif state == "status-write-error":
        config["receivers"] = {"journald/power": _portal_power_config(root)["receivers"]["journald/power"]}
    (root / "var/lib/palmimo/otelcol/config.yaml").write_text(json.dumps(config))
    assert _launch_collector(env).returncode == 0
    status_path = root / "run/palmimo-otelcol/status.json"
    status = json.loads(status_path.read_text())
    if state == "default":
        status["source"] = "default"
    elif state == "stale":
        status["invocation_id"] = "old"
    elif state == "bad-hash":
        status["effective_sha256"] = "old"
    status_path.write_text("broken" if state == "bad-status" else json.dumps(status))
    if state == "delete-error":
        (queue / "blocked").mkdir()
        (queue / "blocked/data").write_text("blocked")

    class Health:
        def __init__(self, *args: object, **kwargs: object) -> None:
            pass

        def request(self, *args: object) -> None:
            if state == "disconnected":
                raise ConnectionRefusedError

        def getresponse(self) -> types.SimpleNamespace:
            return types.SimpleNamespace(status=503 if state == "unhealthy" else 200)

        def close(self) -> None:
            pass

    if state == "delete-error":
        (queue / "blocked").chmod(0o500)
        try:
            (queue / "blocked/data").unlink()
        except PermissionError:
            pass
        else:
            (queue / "blocked/data").write_text("blocked")
            pytest.skip("filesystem permissions do not prevent deletion")
    if state == "status-write-error":
        replace = os.replace

        def fail_status_write(source: str | Path, destination: str | Path) -> None:
            if Path(destination) == status_path:
                raise PermissionError("status is not writable")
            replace(source, destination)

        monkeypatch.setattr(os, "replace", fail_status_write)
    monkeypatch.setattr(http.client, "HTTPConnection", Health)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("PALMIMO_OTELCOL_CONFIRM_TIMEOUT", "0.01")
    monkeypatch.setattr(sys, "argv", ["otelcol-launch", "confirm"])
    before_status = status_path.read_bytes()
    try:
        runpy.run_path(str(PLATFORM_DIR / "files/usr/lib/palmimo/otelcol-launch"), run_name="__main__")
    finally:
        if state == "delete-error":
            (queue / "blocked").chmod(0o700)
    assert status_path.read_bytes() == before_status
    if state == "delete-error":
        assert (queue / "blocked/data").exists()
        assert not (queue / "unused").exists()
    else:
        assert (queue / "unused").exists() == (
            state not in ("portal", "versions", "no-storage", "power-off", "status-write-error")
        )
    assert (queue / "used/nested/data").exists() == (state != "no-storage")
    assert (queue / "compact/data").exists() == (state != "no-storage")
    assert (queue / "journald/data").read_text() == "keep local records"
    assert (logs / "removed/data").read_text() == "keep local records"
    assert (queue / "link").is_symlink()


@pytest.mark.parametrize(
    "case,expected",
    [
        ("persistent-readable", True),
        pytest.param(
            "persistent-unreadable",
            False,
            marks=pytest.mark.skipif(os.geteuid() == 0, reason="root can read mode 0000"),
        ),
        ("runtime-readable", True),
        pytest.param(
            "runtime-unreadable", False, marks=pytest.mark.skipif(os.geteuid() == 0, reason="root can read mode 0000")
        ),
        ("missing", False),
        ("disabled", None),
        pytest.param(
            "other-machine-unreadable",
            True,
            marks=pytest.mark.skipif(os.geteuid() == 0, reason="root can read mode 0000"),
        ),
    ],
)
def test_collector_confirm_reports_journald_readability(
    collector_launch: tuple[dict[str, str], Path], case: str, expected: bool | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    import http.client

    env, root = collector_launch
    machine_id = "a" * 32
    (root / "etc").mkdir()
    (root / "etc/machine-id").write_text(machine_id + "\n")
    config = _portal_power_config(root)
    if case == "disabled":
        config["receivers"].pop("journald/power")
        config["service"]["pipelines"].pop("logs/power")
    (root / "var/lib/palmimo/otelcol/config.yaml").write_text(json.dumps(config))
    if case != "missing":
        location = "run" if case.startswith("runtime") else "var"
        journal = root / location / "log/journal" / machine_id / "system.journal"
        journal.parent.mkdir(parents=True)
        journal.write_bytes(b"journal")
        journal.chmod(0o000 if case in ("persistent-unreadable", "runtime-unreadable") else 0o600)

    if case == "other-machine-unreadable":
        other_journal = root / "var/log/journal" / ("b" * 32) / "system.journal"
        other_journal.parent.mkdir(parents=True)
        other_journal.write_bytes(b"old journal")
        other_journal.chmod(0o000)

    class Health:
        def __init__(self, *args: object, **kwargs: object) -> None:
            pass

        def request(self, *args: object) -> None:
            pass

        def getresponse(self) -> types.SimpleNamespace:
            return types.SimpleNamespace(status=200)

        def close(self) -> None:
            pass

    assert _launch_collector(env).returncode == 0
    status_path = root / "run/palmimo-otelcol/status.json"
    before = json.loads(status_path.read_text())
    monkeypatch.setattr(http.client, "HTTPConnection", Health)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(sys, "argv", ["otelcol-launch", "confirm"])
    try:
        runpy.run_path(str(PLATFORM_DIR / "files/usr/lib/palmimo/otelcol-launch"), run_name="__main__")
    finally:
        if case != "missing":
            journal.chmod(0o600)
        if case == "other-machine-unreadable":
            other_journal.chmod(0o600)
    status = json.loads(status_path.read_text())
    if expected is None:
        assert "journald_readable" not in status
    else:
        assert status.pop("journald_readable") is expected
    assert status == before
    assert stat.S_IMODE(status_path.stat().st_mode) == 0o644


def test_collector_install_enables_unit_and_preserves_portal_config(installed_root: tuple[Path, Path, Path]) -> None:
    root, accounts, uv_source = installed_root
    config = root / "var/lib/palmimo/otelcol/config.yaml"
    config.write_text("Portal generated configuration")
    assert _run_install(root, accounts, uv_source).returncode == 0
    assert config.read_text() == "Portal generated configuration"
    result = _run_install(root, accounts, None, command="verify")
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"systemctl --root={root} enable palmimo-otelcol.service" in accounts.read_text().splitlines()


def test_collector_download_failure_does_not_install_or_enable_unit(tmp_path: Path) -> None:
    root = tmp_path / "root"
    accounts = tmp_path / "accounts"
    result = _run_install(
        root,
        accounts,
        _stub_uv(tmp_path),
        extra_env={"PALMIMO_OTELCOL_SOURCE": str(tmp_path / "missing-archive")},
    )
    assert result.returncode != 0
    assert not (root / "etc/systemd/system/palmimo-otelcol.service").exists()
    assert not (root / "etc/polkit-1/rules.d/64-palmimo-portal-otelcol.rules").exists()
    assert not any("enable palmimo-otelcol.service" in line for line in accounts.read_text().splitlines())


def test_collector_write_failure_preserves_existing_binary(tmp_path: Path) -> None:
    bundle = _offline_collector_bundle(PLATFORM_DIR, tmp_path / "bundle")
    root = tmp_path / "root"
    dest = root / "usr/local/bin/otelcol-k8s"
    dest.parent.mkdir(parents=True)
    original = "#!/bin/sh\necho otelcol-k8s version 0.0.0\n"
    dest.write_text(original)
    dest.chmod(0o755)
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    failing_install = stubs / "install"
    failing_install.write_text(
        '#!/bin/sh\nfor destination in "$@"; do :; done\nprintf partial > "$destination"\nexit 1\n'
    )
    failing_install.chmod(0o755)
    result = _run_install(
        root,
        tmp_path / "accounts",
        _stub_uv(tmp_path),
        installer=bundle / "install.sh",
        extra_env={
            "PALMIMO_OTELCOL_SOURCE": str(tmp_path / "otelcol.tar.gz"),
            "PATH": f"{stubs}:/usr/bin:/bin:/usr/local/bin",
        },
    )
    assert result.returncode != 0
    assert dest.read_text() == original


@pytest.mark.parametrize(
    "before,expected",
    [
        (None, None),
        (
            b"console=tty1 root=ROOTDEV  quiet\trootwait\n",
            b"console=tty1 root=ROOTDEV  quiet\trootwait cgroup_enable=memory\n",
        ),
        (b"root=PARTUUID=1234-02 rootwait", b"root=PARTUUID=1234-02 rootwait cgroup_enable=memory"),
        (b"root=ROOTDEV \t\n", b"root=ROOTDEV \t cgroup_enable=memory\n"),
        (b"root=ROOTDEV\r\n", b"root=ROOTDEV cgroup_enable=memory\r\n"),
        (b"root=X rootwait\n\n", b"root=X rootwait cgroup_enable=memory\n\n"),
        (b"root=X\n ", b"root=X cgroup_enable=memory\n "),
        (b"root=X\r\n \t\r\n", b"root=X cgroup_enable=memory\r\n \t\r\n"),
        (b"cgroup_enable=memory root=ROOTDEV\n", b"cgroup_enable=memory root=ROOTDEV\n"),
        (b"root=ROOTDEV\tcgroup_enable=memory", b"root=ROOTDEV\tcgroup_enable=memory"),
        (b"cgroup_enable=memory,cpu root=ROOTDEV\n", b"cgroup_enable=memory,cpu root=ROOTDEV cgroup_enable=memory\n"),
    ],
)
def test_install_enables_memory_cgroup_preserving_cmdline_bytes(
    tmp_path: Path, before: bytes | None, expected: bytes | None
) -> None:
    root = tmp_path / "root"
    cmdline = root / "boot/firmware/cmdline.txt"
    if before is not None:
        cmdline.parent.mkdir(parents=True)
        cmdline.write_bytes(before)
    uv_source = _stub_uv(tmp_path)
    for _ in range(2):
        result = _run_install(root, tmp_path / "accounts", uv_source)
        assert result.returncode == 0, result.stdout + result.stderr
        if expected is None:
            assert not cmdline.exists()
        else:
            assert cmdline.read_bytes() == expected


@pytest.mark.parametrize(
    "contents",
    [
        None,
        b"root=ROOTDEV\n",
        b"root=ROOTDEV cgroup_enable=memory\n",
        b"root=X\n\n",
        b"root=X\n ",
        b"",
        b"root=X\nquiet\n",
    ],
)
def test_verify_reports_only_missing_memory_cgroup_argument(
    installed_root: tuple[Path, Path, Path], contents: bytes | None
) -> None:
    root, accounts, uv_source = installed_root
    cmdline = root / "boot/firmware/cmdline.txt"
    if contents is not None:
        cmdline.parent.mkdir(parents=True)
        cmdline.write_bytes(contents)
    result = _run_install(root, accounts, None, command="verify")
    assert result.returncode in (0, 1), result.stderr
    diffs = [json.loads(line) for line in result.stdout.splitlines()]
    kernel_diffs = [d for d in diffs if d["kind"] == "kernel_cmdline"]
    missing = contents in (b"root=ROOTDEV\n", b"root=X\n\n", b"root=X\n ")
    assert bool(kernel_diffs) == missing
    if missing:
        assert kernel_diffs[0]["path"] == "boot/firmware/cmdline.txt"
        result = _run_install(root, accounts, uv_source)
        assert result.returncode == 0, result.stderr
        result = _run_install(root, accounts, None, command="verify")
        assert result.returncode in (0, 1), result.stderr
        assert not any(json.loads(line)["kind"] == "kernel_cmdline" for line in result.stdout.splitlines())


@pytest.mark.parametrize("contents", [b"root=ROOTDEV\nquiet\n", b"root=ROOTDEV\rquiet", b"", b" \n\t"])
def test_install_skips_unrepairable_kernel_cmdline(tmp_path: Path, contents: bytes) -> None:
    root = tmp_path / "root"
    cmdline = root / "boot/firmware/cmdline.txt"
    cmdline.parent.mkdir(parents=True)
    cmdline.write_bytes(contents)
    result = _run_install(root, tmp_path / "accounts", _stub_uv(tmp_path))
    assert result.returncode == 0, result.stdout + result.stderr
    assert cmdline.read_bytes() == contents


@pytest.mark.parametrize(
    "failure",
    [
        pytest.param(
            "permissions", marks=pytest.mark.skipif(os.geteuid() == 0, reason="root bypasses mode permissions")
        ),
        "full",
    ],
)
def test_unwritable_kernel_cmdline_does_not_block_install_or_report_drift(tmp_path: Path, failure: str) -> None:
    root = tmp_path / "root"
    cmdline = root / "boot/firmware/cmdline.txt"
    cmdline.parent.mkdir(parents=True)
    original = b"root=ROOTDEV\n"
    cmdline.write_bytes(original)
    extra_env = {}
    if failure == "permissions":
        cmdline.parent.chmod(0o555)
    else:
        stubs = tmp_path / "python-stubs"
        stubs.mkdir()
        (stubs / "sitecustomize.py").write_text(
            "import os\noriginal = os.statvfs\n"
            "def statvfs(path):\n"
            "    values = list(original(path))\n"
            "    if str(path).endswith('/boot/firmware'):\n"
            "        values[3] = values[4] = 0\n"
            "    return os.statvfs_result(values)\n"
            "os.statvfs = statvfs\n"
        )
        extra_env["PYTHONPATH"] = str(stubs)
    try:
        result = _run_install(root, tmp_path / "accounts", _stub_uv(tmp_path), extra_env=extra_env)
        assert result.returncode == 0, result.stdout + result.stderr
        assert cmdline.read_bytes() == original
        result = _run_install(root, tmp_path / "accounts", None, command="verify", extra_env=extra_env)
        assert result.returncode in (0, 1), result.stderr
        assert not any(json.loads(line)["kind"] == "kernel_cmdline" for line in result.stdout.splitlines())
    finally:
        cmdline.parent.chmod(0o755)


def test_collector_confirm_stops_waiting_when_the_collector_exits(
    collector_launch: tuple[dict[str, str], Path],
) -> None:
    env, _ = collector_launch
    finished = subprocess.Popen(["true"])
    finished.wait()
    started = time.monotonic()
    result = subprocess.run(
        [sys.executable, str(PLATFORM_DIR / "files/usr/lib/palmimo/otelcol-launch"), "confirm"],
        env={
            **env,
            "MAINPID": str(finished.pid),
            "PALMIMO_OTELCOL_HEALTH_PORT": "9",
            "PALMIMO_OTELCOL_CONFIRM_TIMEOUT": "30",
        },
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0
    assert time.monotonic() - started < 10
