# Palmimo Image

The Raspberry Pi SD image that ships on the Palmimo device: a pi-gen custom
stage, a manual apply script for the dev loop, the on-device file tree, and
the SD-card provisioning CLI. Together these three flows carry a device from
a clean checkout to a bootable, individualized unit:

```
build the image       flash + individualize            first boot (on-device)
make_image.py    ->   provision_sd.py            ->    palmimo-firstboot.service
dist/*.img.xz          writes the image to the SD +      individualizes hostname
                        injects the identity file          and AP password, AP comes up
```

## Status

This repository is the shipped image: `tools/make_image.py` here is what
produces the `.img.xz` that goes on every Palmimo unit's SD card, and
`tools/provision_sd.py` is what manufacturing uses to flash and individualize
each card.

## Layout

```
apply-pi.sh             -> manual apply script (dev loop, over SSH)
files/                  -> files placed at the same absolute path on the device
  etc/systemd/system/palmimo-portal.service
  etc/systemd/system/palmimo-firstboot.service
  etc/systemd/system/comitup-web.service   -> no-op replacement (never masked)
  etc/polkit-1/rules.d/50-palmimo-portal.rules
  etc/comitup.conf
  etc/NetworkManager/dispatcher.d/50-palmimo-avahi
  etc/asound.conf                          -> ALSA default pinned to the ReSpeaker by card name
  usr/local/lib/palmimo/firstboot.sh
  boot/firmware/licenses/         -> third-party license texts and notices (see
                                      "Licenses and corresponding source" below)
tools/
  make_image.py          -> build the shipped .img.xz (pi-gen, Docker)
  provision_sd.py        -> flash an SD card + inject the identity file
  make_identity.py       -> generate a test identity file
  build_platform_bundle.py -> build the platform/ release tarball deterministically
  generate_rust_crate_licenses.py -> regenerate oss-static-licenses/rust-crates/<dist>-<version>/
lib/
  collect_oss_compliance.py -> OSS source/license collector run in the pi-gen OSS stage
oss-static-licenses/     -> license texts for code statically linked into Portal's native wheels (map.txt)
packages.txt             -> apt package list (shared source for apply-pi.sh and pigen/)
platform/                -> app execution platform bundle (see "Platform bundle" below)
  manifest.json            -> version, requires_portal, and the explicit "owns" enumeration
  install.sh               -> idempotent installer: install / verify / record subcommands
  files/                   -> unit template, tmpfiles, polkit rules, journald config, app-launch
  lib/                     -> comitup patches (install.sh, apply-pi.sh, and pi-gen all run these)
pigen/                   -> pi-gen custom stage (see pigen/README.md for stage notes)
dist/                    -> built images land here (gitignored)
doc/design.md            -> design rationale, verification history, failure matrix
```

`files/` reproduces the target's absolute paths as a tree, so apply-pi.sh and
the pi-gen stage can both just rsync/copy it — placement logic lives in one
place.

## Quick start

### 1. Build an image

```bash
uv run tools/make_image.py
```

This automates the whole pi-gen build: preflight (Docker reachable, no stray
build container), clone/pin [pi-gen](https://github.com/RPi-Distro/pi-gen),
sync `pigen/stage-palmimo` and `pigen/config` into the pi-gen checkout, run
the Docker build (streamed to stdout and to `pigen/.workspace/build.log`),
then copy the resulting `.img.xz` into `dist/` and print its sha256.

Useful flags: `--portal-tag` (which palmimo-portal tag to bake in, default
`v0.3.11`), `--pigen-ref` (pin override for one-off builds), `--dry-run`
(print the plan, touch nothing), `--clean` (wipe the pi-gen workspace).

Requires an arm64 Docker host (Docker Desktop on Apple Silicon works). The
image is identical for every unit — it carries no per-device identity.

### 2. Flash + individualize an SD card

```bash
sudo $(which uv) run tools/provision_sd.py \
  --image dist/image_<date>-palmimo.img.xz \
  --device-id 406 --password <sticker-value>
```

- Needs `sudo` (writing `/dev/rdiskN` requires root on macOS; the script
  refuses with guidance up front rather than mid-flash).
- `--device-id` must match `^[a-z0-9-]{1,32}$`, `--password` must match
  `^[A-Za-z0-9]{8,63}$` (the 8-char floor is the WPA2-PSK minimum). Omit
  `--password` to have one generated and printed at the end for the sticker.
- After flashing, it writes `palmimo-identity.json` (device id + initial
  password) to the boot (FAT) partition and touches nothing else —
  individualization itself happens on the device at first boot.
- `--dry-run` prints the plan without touching a real device (no root
  needed).

Safety model: only external removable disks (or an SD card in a built-in
reader — Secure Digital bus + removable media) with no mounted system
partition are ever offered; the operator must retype the exact disk
identifier (e.g. `disk4`) to confirm, not a bare y/N; the disk's fingerprint
is re-checked before flashing and before writing the identity file, in case
the card was swapped mid-sequence; an oversized image is refused before any
byte is written.

### 3. What happens at first boot

`palmimo-firstboot.service` reads the manufacturing identity input, or the
protected identity when the boot copy is absent, and:

- sets the hostname to `palmimo-<device-id>` (this becomes the AP's SSID)
- sets comitup's AP password to the sticker's initial password

After personalization, `palmimo-identity-relocate.service` protects the identity
for Palmimo Portal ([storage and handoff](doc/design.md#識別ファイルの保管と移動)).
The buyer joins the AP with the sticker password, hits the captive portal,
and completes setup in Palmimo Portal.

A unit with no identity file injected (a DIY build) keeps hostname
`palmimo` and Portal falls back to the open first-setup flow — this is an
intentional degradation, not a failure mode.

### Debug flow: apply-pi.sh (apply without reflashing)

Development-loop tool. Applies the same configuration (apt packages, the
nm.py patch, `files/`, units) to a running Raspberry Pi OS Lite (64-bit,
trixie) machine over SSH. **Not used in the shipping path** — shipping
always goes through image build + flash.

```bash
PI_HOST=user@<addr> PORTAL_TAG=v0.3.11 apply-pi.sh
PI_HOST=user@<addr> PORTAL_TAG=v0.3.11 apply-pi.sh --identity ./palmimo-identity.json
PI_HOST=user@<addr> PORTAL_TAG=v0.3.11 apply-pi.sh --no-apt   # faster re-run once apt is done
```

Generate a test identity file:

```bash
uv run tools/make_identity.py --device-id 405 --password <plain>
```

Prerequisites: SSH key auth, and passwordless sudo for the Pi user (both the
Raspberry Pi Imager default). Each step is idempotent; a failed step stops
the script without touching later steps, and running from the start always
converges.

## Platform bundle

`platform/` is the app execution platform: the `palmimo-app` system user,
the `palmimo-app@.service` unit template, the `app-launch` helper, tmpfiles,
polkit rules, persistent journald config, and the apt packages that let
Portal run third-party apps in their own sandbox. It installs, via apt, the
shared libraries apps commonly need but cannot install for themselves
(currently OpenGL and GLib, for `opencv-python`). It ships out-of-band from the SD
image itself — as a tagged `palmimo-platform-<tag>.tar.gz` GitHub Release
asset (`.github/workflows/release.yml`) — so existing devices can pick up
platform changes without a reflash. The design lives in an internal design
document (`palmimo-app-platform.md`, chapter 2); this repository only
implements it.

Both consumers just call the bundle's own installer — no platform-specific
path belongs in either:

- `pigen/stage-palmimo/05-app-platform/00-run.sh` (image build)
- `apply-pi.sh`'s equivalent step (dev-loop apply)

```bash
sudo platform/install.sh install          # apply to the running root
sudo platform/install.sh verify           # check for drift, exit non-zero on any
```

`verify`'s exit code is a contract the Portal reads: `0` clean, `1` drift found
(differences are printed to stdout as JSON lines, one per difference), `2`+
could not run at all (bad arguments, unreadable manifest, ...). Don't collapse
these to a bare zero/nonzero check on either side.

`install` also repairs ownership of a fixed set of `/etc`, `/usr` and root-level
paths left owned by a non-root uid on devices flashed from images built before
palmimo-image commit `28fdabb` (which shipped `files/` via a non-root-preserving
`rsync -a`). Those devices can only be fixed through this bundle, since a
reflash is not an update path.

Portal moves each app's cache into its sync staging directory before starting
`palmimo-app-sync@`; the unit never receives the shared cache directory. It
also binds the shared `uv-python` directory read-only and cannot download an
interpreter. Before sync, Portal obtains any interpreter required by the app,
without executing the app's project code.

### Security model

The platform installer is invoked through `sudo` from Portal and its staged
bundle and cached `current/` copy are writable by `user`. This is not a
privilege boundary: the shipped image deliberately gives `user` passwordless
sudo for device administration. Portal must only stage a bundle whose archive
and manifest have passed its release verification; a local process that can
write those paths already has the same authority as `user`.

`tools/build_platform_bundle.py` produces the release tarball
deterministically (used by CI and available locally for the same output).

`manifest.json`'s integer `version` must be bumped whenever `platform/`
content changes — the Portal decides whether a device needs an update purely
by comparing that number, so a content change under an unbumped version never
reaches devices. `tools/check_platform_version.py` enforces this: a PR-time
CI job (`platform_version_guard`) checks it against the PR's base branch, and
the release workflow checks it against the previous published release before
attaching any asset.

### Image release order

Publish the `palmimo-portal` release that `pigen/config`'s
`PALMIMO_PORTAL_TAG` and `platform/manifest.json`'s `requires_portal` name
first. Then push the image tag: `release.yml` creates a draft release and
attaches the platform bundle. Publish the draft. When the release comes with
a new official-app catalog, publish its `examples-v*` release in
palmimo-devkit after that.

A release carries only the platform bundle. The SD image itself is not
attached: it is built from the release tag with `tools/make_image.py` (see
[Build an image](#1-build-an-image)) by whoever flashes units. With its
corresponding source collected, it exceeds GitHub's 2 GiB limit per release
asset.

Between publishing the Portal release and the image release, Portal can
report that the newest platform bundle is unavailable; this is expected until
the image release publishes its platform asset.

Do not publish an image release manually before pushing its tag. The release
workflow refuses to replace assets on a published release, so doing so leaves
the platform bundle unattached.

## Licenses and corresponding source

### comitup's modified nm.py (GPLv2 §2(a))

comitup 1.43's hotspot code (`/usr/share/comitup/comitup/nm.py`, GPL-2.0)
only sets `key-mgmt`/`psk` on the setup AP, which leaves NetworkManager free
to negotiate WPA1/TKIP with PMF unset — modern Apple clients then fail the
handshake against the AP (verified on hardware). `platform/lib/patch_comitup_nm.py`
pins `proto=rsn` / `pairwise=ccmp` / `group=ccmp` and disables PMF
(`brcmfmac` doesn't support PMF in AP mode) right after the anchor lines.
The same patch script runs both in apply-pi.sh (piped over SSH as
`sudo python3 -`) and in the pi-gen custom stage (copied into the chroot),
so the two consumers never diverge. It fails loud — non-zero exit naming the
comitup version it targets — if its anchor lines are missing, so a comitup
upgrade that changes `nm.py`'s structure cannot silently ship an unpatched
hotspot.

Shipping this modified `nm.py` on the SD image triggers GPLv2 §2(a): the
patch inserts a `Modified by Jizai Inc. on <date>` comment right alongside
the changed lines, satisfying the "carry a prominent notice with the date"
requirement. The idempotency key is that notice marker itself, not just the
presence of the new keys, so re-running the patch is always a safe no-op.
The modified `nm.py` stays on the image as plain Python source (never
compiled or stripped) — that covers the source-availability side for this
modification. `platform/lib/patch_comitup_nm.py` itself — the script that performs
the patch — is Jizai Inc.'s own work and is licensed under this
repository's Apache-2.0 license. It necessarily quotes the two anchor lines
it searches for in `nm.py`, a de-minimis excerpt used only to locate the
insertion point; the lines it inserts become part of the GPL-2.0 file once
applied.

### comitup's modified mdns.py, nm.py and states.py (GPLv2 §2(a))

`platform/lib/patch_comitup_reconnect.py` changes comitup 1.43 files under
the same rules. In `mdns.py` it rebuilds the avahi entry group after an
avahi restart instead of raising, so a device whose Wi-Fi network
disappears falls back to the setup AP; without it the AP does not come back
until a reboot (verified on hardware). In `nm.py` it tries saved networks in
`connection.autoconnect-priority` order, filtering to visible, hidden or currently connected
networks only at hotspot connection decisions. APs seen in or after the request
second count as visible. A shared five-second budget allows at most one retry
when enough time remains. A successful empty scan keeps the setup AP even if
the retry fails; errors before the first result keep all candidates.
In `states.py` it ignores residual disconnect signals during the single-device
startup hotspot through its pass callback so saved candidates can be tried
before starting the AP.
See [the design notes](doc/design.md#comitup-設定) for timings and fallback conditions.
Each change carries its own dated
`Modified by Jizai Inc.` notice, which is also that change's idempotency
key, and a missing anchor fails loud. The modified files stay on the image
as plain Python source. The patch script is Jizai Inc.'s own work under
Apache-2.0; the anchor excerpts it quotes are de-minimis, used only to
locate the changes.

### Corresponding source for the rest of the image (GPLv2 §3(a) / GPLv3 §6(a))

Palmimo DevKit is sold, so GPLv2 §3(c) (a public-mirror pointer) is
unavailable — that clause is noncommercial-only. Of the two remaining
options we bundle (§3(a) / GPLv3 §6(a)) rather than run a written-offer
request process (§3(b) / §6(b)), since the SD card already ships with every
unit.

At build time, the `04-oss-compliance` pi-gen stage
(`lib/collect_oss_compliance.py`, run inside the chroot) enumerates every
apt source package actually installed, fetches each one's `.dsc` + tarball
at the installed version into
`/usr/share/palmimo/sources/debian/<source>_<version>/`, and writes a
`MANIFEST.txt`. Every source package is collected — not just ones apt's
license metadata flags GPL/LGPL, which isn't trusted to filter reliably —
except the small, hand-reviewed `oss-source-exclude.txt` list. The same
stage also generates the apt and Portal license trees under
`/boot/firmware/licenses/` below; see `doc/design.md` for the full design
and failure matrix.

`uv` (a prebuilt binary) and Palmimo Portal's venv/frontend bundle sit
outside this apt machinery entirely; whether either carries a (L)GPL
component requiring corresponding source is an open question this
repository has not resolved (the stage flags any uv-managed Python runtime
as `STATUS: INCOMPLETE` for exactly this reason). A further gap: `uv`
statically links Rust crates that `tools/uv/`'s license files don't yet
attribute per-crate.

GPLv3 §6's User Product / Installation Information clause does not apply
here — the owner already has an unrestricted root account with no
signature verification standing between them and installing modified
software.

`tools/make_image.py --skip-corresponding-source` (or
`PALMIMO_SKIP_CORRESPONDING_SOURCE=1`) skips only the source-fetch step for
a faster dev-loop rebuild, stamping `MANIFEST.txt` `STATUS: INCOMPLETE` so
the result can't be mistaken for shippable.

The corresponding-source addition to image size is not yet measured
against a real build.

### Face display firmware and standard assets

The Jizai Inc. portions of the bundled face display firmware binaries (v1 and
v2) and standard display assets are licensed under Apache-2.0, like this
repository (see [LICENSE](LICENSE)). Third-party notices and full license texts
remain in `files/boot/firmware/licenses/display-firmware/` and are also shipped
under `/usr/share/doc/palmimo-display-firmware/`; `NOTICE-v2` records the
v2 source notices and linked SDK/USB components.

### `/boot/firmware/licenses/`

MIT, BSD, Apache-2.0, and OFL all require attaching copyright notices and
license text to binary distributions, and the SD card is this product's
only bundled medium. `files/boot/firmware/` places a `licenses/` directory
on the boot (FAT32) partition, readable from any PC, with one subdirectory
per source of static third-party software:

- `display-firmware/` — the RP2350 face-display firmware's third-party
  notices and full license texts; see `NOTICE` there. This is the canonical
  copy, also shipped in platform bundles under
  `/usr/share/doc/palmimo-display-firmware/`.
- `tools/uv/` — license texts for the `uv` binary this image installs.
- `pi/`, `portal/` — apt package and Palmimo Portal dependency license
  trees, generated at build time by the `04-oss-compliance` pi-gen stage.
  A native wheel's dist-info licenses cover only its own project, not the
  C libraries or Rust crates it statically links, so
  `oss-static-licenses/map.txt` maps each native dist, by exact version,
  to the extra license texts kept beside it; the stage copies them to
  `portal/python/<dist>/static-linked/`. A native dist (one that installed
  a `*.so`) with no line for its version marks `MANIFEST.txt`
  `STATUS: INCOMPLETE`, so a Portal dependency bump that adds or upgrades
  one cannot ship unreviewed. Rust crate trees are regenerated with
  `tools/generate_rust_crate_licenses.py --sdist <dist>-<version>.tar.gz
  --out oss-static-licenses/rust-crates/<dist>-<version>` (needs cargo).

See `files/boot/firmware/licenses/README.txt` for the full layout
explanation, written for whoever is holding the SD card.

## Security model

The identity file holds the device's initial login password in plaintext
and is retained in protected device storage for factory credential recovery.
See [identity storage](doc/design.md#識別ファイルの保管と移動) for the manufacturing
input, final path, permissions, and Portal configuration. The threat model
treats whoever holds the physical SD card as the device's owner; theft of
the SD card itself is out of scope.
SSH ships key-only (`PasswordAuthentication no` +
`KbdInteractiveAuthentication no`); the `user` account ships password-locked
with NOPASSWD sudo, since Palmimo Portal — not SSH — is the key-registration
path. NOPASSWD sudo is there because Palmimo Portal runs the device's own
maintenance actions (Wi-Fi setup, updates, power, SSH-key registration)
through polkit/systemd as this account, so the account is root-equivalent
by design; since it has no password and no SSH access except keys the owner
registered through the Portal, the trust boundary is "whoever can log in to
the Portal / holds the SD card", not the sudo rule.

## More detail

See [`doc/design.md`](doc/design.md) for the full design: the confirmed
service/unit contracts, the polkit rule set, the comitup configuration
decisions, the identity file spec, the pi-gen stage structure, and the
on-device verification history. See [`pigen/README.md`](pigen/README.md)
for pi-gen stage implementation notes and the manual (non-`make_image.py`)
build recipe.

### Face display firmware

Platform installs enable `palmimo-display-firmware.service`, which runs before
Portal and retries interrupted face updates. It converges to the protocol in
`/var/lib/palmimo/display-firmware/desired.json`. When that file is absent,
`ensure` returns `{"result":"undesired"}` without contacting the display or
writing state; Portal selects the initial protocol before calling `ensure`.
The bundle's schema 2 `firmware.json` declares each available protocol's version,
SHA-256 and filename under `/usr/local/lib/palmimo/display-firmware/`.
Protocols 1 and 2 ship as `face_serial_v1.bin.gz` and `face_serial_v2.bin.gz`. Selecting an unavailable protocol makes `ensure` fail with a
configuration error before accessing hardware. Licensing and third-party notices
are described in [Licenses and corresponding source](#licenses-and-corresponding-source).

Select the desired protocol without flashing it with
`sudo /usr/local/libexec/palmimo/palmimo-display-firmware desire 1 --by initial`.
Use `--by app-start` for app-driven selection. This root-only command atomically
saves `{"schema":1,"protocol":1,"by":"initial"}` and reports
`{"protocol":1,"changed":true}`; repeating the same protocol and reason reports
`changed:false`. Both selection and flashing take the display reservation
without waiting, so selection cannot race an ongoing write.

Run `sudo /usr/local/libexec/palmimo/palmimo-display-firmware ensure --json` to
apply the desired protocol or retry manually. The tool reserves the display, checks its identity and version,
and restores an awake face after an update. Progress goes to stderr/journal;
the final JSON and `/var/lib/palmimo/display-firmware/state.json` report results.
Boot retries wait up to 15 seconds for USB and stop writing after three consecutive
write failures for the same desired protocol and declared version. Changing the
protocol or its declared version starts a new count; changing the other
protocol's declaration or only the selection reason does not. A manual retry
resets that count. VERSION matching is exact, and switching in either direction
uses the same identity and write-order checks.

If a face is absent, `ensure` returns `absent` successfully so apps can still
start. A previously seen face also includes a recovery reason; check USB and use its BOOT + RST buttons
to enter BOOTSEL for recovery. If the SD card was reimaged and the face is already
in BOOTSEL, disconnect every Pico except the face and explicitly adopt it with
`sudo /usr/local/libexec/palmimo/palmimo-display-firmware ensure --adopt-bootsel --json`.
For a CDC face that does not respond to VERSION, disconnect other Picos, run
`sudo picotool reboot -u -f`, then use `ensure --adopt-bootsel` as above.
This records that single RP2350's identity before writing; boot updates and Portal
never adopt an unrecorded device automatically. After intentionally removing or replacing a face,
stop display users and remove `state.json` to forget its identity. To disable boot
updates, create `/etc/palmimo/display-firmware.disabled`; platform verification
checks the unit file, not whether the unit is enabled.


### Face display assets

The root-only `palmimo-display-firmware assets` commands store validated assets
and synchronize them with protocol 2 firmware. Convert a source with
`/usr/local/libexec/palmimo/palmimo-display-assets convert source.json -o asset.bin --json`, then install it
with `sudo /usr/local/libexec/palmimo/palmimo-display-firmware assets install zip.my-app welcome asset.bin`.
`assets uninstall zip.my-app` removes the local app assets; flash copies remain
until space is needed. `assets override happy asset.bin` replaces a
standard asset (catalogued or `system.*`), and `assets override --reset happy` restores its bundled default.

Run `sudo /usr/local/libexec/palmimo/palmimo-display-firmware assets sync --app zip.my-app --json` before
starting that app, or omit `--app` to synchronize only the standard assets.
Sync skips firmware that does not advertise protocol 2 and returns busy when
the display is reserved. Transfers use bounded windows and cumulative ACKs;
only the final firmware reply confirms success. When flash space is fragmented,
sync evicts other apps in launch order, then reloads the selected app's assets if
needed. Standard assets are kept. Local overrides, app assets and the launch
sequence are private to root under `/var/lib/palmimo/display-assets/`.

The standard catalog is `/usr/local/share/palmimo/display-assets/catalog.json`.
It provides 14 expression assets as SDK/agent vocabulary. The standard set is
all 17 `.bin` files in that directory, including `system.idle`, `system.sleep`
and `system.wake`, which are kept out of the vocabulary. Sync, overrides and
capacity accounting use all 17. Portal enumerates the public `.bin` files for
its replacement screen; no additional inventory CLI is needed.


Portal installs and updates an app's complete collection with
`palmimo-display-firmware assets replace <app-id> <staging-dir>` (using the same
`/usr/local/libexec/palmimo/` path as above). A staging directory contains only
validated `<name>.bin` files; an empty directory removes the app's collection.
The tool stages the full collection before renaming it into place. Interruption
between the two renames can leave an empty collection; the next replace,
uninstall or status removes abandoned work directories.

`assets status --json` reports effective and default standard metadata, per-app
allocation, and orphan overrides without contacting the display. Portal reads
this root-owned state through the tool instead of reading private files.
Replace and override recheck capacity before saving; a rejected request reports
`short_by` and leaves the previous content. Reset can also remove orphan
overrides. Store operations wait up to 120 seconds for the store lock and return
exit 75 if it stays busy; sync keeps its immediate busy response.

### OpenTelemetry Collector

Platform 11 installs and enables `palmimo-otelcol.service` on new images and
existing devices. The pinned `otelcol-k8s` 0.166.0 accepts OTLP/HTTP
(including JSON) at `127.0.0.1:4318`; health checks listen on `127.0.0.1:13133`.
By default it only records app-supplied traces, logs and metrics as JSON Lines
in `/var/log/palmimo/telemetry/`. It does not collect host metrics (CPU, memory,
etc.); it adds identifiers such as `host.name` and does not export to a remote
service. Each signal rotates at 32 MB with eight backups and
14-day retention (about 0.9 GB total). CPU is capped at 25%, with memory
pressure at 256 MiB and a hard limit of 320 MiB. `MemoryHigh` and `MemoryMax`
require the memory cgroup controller. Platform installation appends
`cgroup_enable=memory` to `/boot/firmware/cmdline.txt` when that file exists;
this takes effect on the next reboot.

The bundle owns `/usr/lib/palmimo/otelcol/config.yaml`, whose contents are JSON
(also valid YAML). Portal can supply
JSON at `/var/lib/palmimo/otelcol/config.yaml`. The Python 3 launcher accepts
it only when it is readable, parses as JSON, passes the path rules below and
passes Collector validation. Otherwise it uses the default with reason
`missing`, `unreadable`, `invalid` or `validate_timeout` (validation exceeded
30 seconds). Platform updates and verification leave Portal's configuration alone.

Portal configurations may only contain `receivers`, `processors`, `exporters`,
`extensions` and `service`. Allowed component types (with optional `/name`) are:
receivers `otlp` and `host_metrics`; processors `memory_limiter`,
`resource_detection` and `batch`; exporters `file` and `otlp_http`; extensions
`health_check` and `file_storage`. A health check endpoint of
`127.0.0.1:13133` is required. `service.telemetry` may only configure `metrics`.
Keys containing `::` and string values containing unescaped `${` are rejected
before Collector validation. Escaped literals such as `$${env:HOME}` are allowed.
These checks prevent Collector key expansion and configuration providers from
bypassing the path checks or changing the meaning of the saved snapshot.

File exporter paths must be below `/var/log/palmimo/telemetry/`; file storage
`directory` and `compaction.directory` must be below
`/var/lib/palmimo/otelcol-state/queue/`. Paths containing `..` or symlinks that
escape these directories are rejected. The launcher creates file exporter
parent directories with mode 0750. Collector creates its queue directories;
Portal configurations must enable `create_directory` for file storage.

Before validation, the launcher inserts `resource/palmimo_versions` immediately
after `memory_limiter` (including named instances) in every pipeline, or first
if the pipeline has no memory limiter. It upserts string resource attributes
`palmimo.portal.version` from the optional `/var/lib/palmimo/otelcol/versions.env`,
`palmimo.platform.version` from
`/var/lib/palmimo/platform/installed.json`'s integer `version`, and
`palmimo.platform.bundle_sha256` from the first 12 characters of its 64-digit
hexadecimal `bundle_sha256`. For each missing or invalid value, it logs the
reason on one stderr line and adds an `action: delete` attribute rule to remove
any application-supplied value with that name.
The launcher reads `versions.env` itself and accepts exactly one valid
`PALMIMO_PORTAL_VERSION=<value>` line, with the value matching
`[0-9A-Za-z.+-]{1,64}`. Other lines are ignored with a diagnostic; duplicate
valid version lines are rejected. The file is never loaded into the process
environment. `install.sh record` writes `installed.json` with mode 0644, then
requests a nonblocking restart of an active Collector on a running systemd host.
Restart request failures are logged and do not fail the platform update.

For both Portal and default configurations, metrics pipelines also receive
`attributes/palmimo_board` immediately after `resource/palmimo_versions`.
It inserts `hw.type=board` on `hw.temperature` and `hw.temperature.limit`,
preserving an existing `hw.type` such as `servo`. Traces and logs are unaffected.
Portal cannot supply either reserved processor under the component allowlist.

If validation rejects the attribute processors, the launcher retries the same
configuration without both processors, preserving Portal's configuration when
it validates on its own. This also applies to the default configuration.
All validation attempts share a 30-second deadline. The actual configuration
used is still recorded in `status.json` when attribute processing is unavailable.

The resulting bytes are copied to `/run/palmimo-otelcol/config.yaml` (0640),
and Collector starts with that copy. The launcher atomically writes
`/run/palmimo-otelcol/status.json` (0644) with `source` (`portal` or `default`),
`reason` (null for Portal), the original selected file's `sha256`, the copy's
`effective_sha256`, and systemd's `invocation_id`
(null outside systemd). If the launcher encounters an internal exception,
it logs one line and starts Collector directly with the default configuration.
Normal selection logs `source` and `reason` on one stderr line; validation
stderr is passed through to the journal. Validation timeouts retain status.json
with `source: default` and `reason: validate_timeout`.

The unit keeps disk queues in `/var/lib/palmimo/otelcol-state/queue/` under a
0750 state directory: Portal (`user`, in the `palmimo-otelcol` group) must be
able to look up the queue paths when it runs `otelcol-k8s validate` on a
configuration it is about to write. After startup, `confirm` waits up to 45 seconds for the
health check. For a healthy Portal configuration it removes unused queue
directories belonging to removed destinations. It preserves every configured
storage and compaction directory, including their containing queue directory.
Default configuration, missing health or unconfirmed status leaves queues alone.
Cleanup never removes local records in `/var/log/palmimo/telemetry/`, including
records from removed destinations. Cleanup errors do not fail service startup.
A health timeout logs one line and leaves status.json unchanged. The unit allows
90 seconds for startup and cleanup.

Portal's `user` account can read telemetry through the dedicated
`palmimo-otelcol` group and can start, stop, restart or reset-failed only this
Collector unit through its Collector polkit rule.
Portal must write its configuration with group read permission (0640 or broader)
so the setgid directory's inherited `palmimo-otelcol` group can read it.
Portal is granted only start, stop, restart and reset-failed; each platform install
enables and restarts Collector, so persistent stopping needs a separate Portal design.
Verification does not check whether Collector is running; use the health check
at `127.0.0.1:13133`.

RC device checks: before reboot, record `/proc/cmdline`; installing the boot
argument does not change the running kernel. After reboot, confirm `memory`
is present in `/sys/fs/cgroup/cgroup.controllers` and inspect
`systemctl show palmimo-otelcol.service -p MemoryMax -p MemoryCurrent`.
`MemoryMax` should be 335544320 bytes (320 MiB); also record idle `MemoryCurrent`.
The Go runtime uses `GOMEMLIMIT=200MiB`.

### Collector host-metric inventory

`platform/otelcol-inventory.json` lists what the pinned Collector emits when Portal
turns on host metrics: each metric's name, instrument, unit and attribute keys, the
attribute types, and the resource attributes (`host.name`, `os.type`). Names, units
and attribute keys change with the Collector version, and ClickHouse tables,
dashboards and alerts depend on them. The `otelcol_inventory` CI job runs the pinned
release on an arm64 runner with `weaver registry infer`, reduces the result with
`tools/generate_otelcol_inventory.py` (observed values are dropped so runs agree),
and fails when the committed file differs. The hardware scraper reads the hwmon tree
in `tests/fixtures/otelcol-hwmon/` (a Raspberry Pi 5) through `HOST_SYS`, so
`hw.temperature` is part of the inventory on any runner. The scraper list mirrors
Portal's; a scraper added there needs the same entry in the tool.
The inventory records upstream names and attributes; it excludes attributes added
by the platform (versions and `hw.type=board`).

### Upgrading Collector

Update the `otelcol-k8s` version, arm64 archive SHA-256 and URL in the manifest,
and its amd64 archive SHA-256 in `ci.yml`. Bump the platform version. Download
both release archives and verify their SHA-256 against the upstream release
checksums before running `--version` and `validate` with the new binaries.
Download the arm64 `.tar.gz.sbom.json` release asset and compare its SHA-256
with the release checksum before replacing both `sbom.spdx.json` copies under
`platform/files/usr/share/doc/palmimo-otelcol/` and
`files/boot/firmware/licenses/otelcol/`. Check its SPDX version, package list
and license declarations, and update the LICENSE from the matching
`opentelemetry-collector-releases` tag. For 0.166.0 the SPDX 2.3 SBOM lists
527 packages and its SHA-256 is
`589078e3c16b3bb5818b5d88262d325376090703b242610449fb00ac5037c905`.
When the CI `otelcol_inventory` job fails on the version bump, download its
`otelcol-inventory` artifact, replace `platform/otelcol-inventory.json` with it, read the
diff (removed or renamed metrics, changed units, instruments or attribute keys) and
tell whoever owns the downstream tables, dashboards and alerts before merging.

Regenerate `THIRD_PARTY_NOTICES.txt` with Go installed and network access:

```bash
uv run tools/generate_otelcol_notices.py \
  --sbom platform/files/usr/share/doc/palmimo-otelcol/sbom.spdx.json \
  --out platform/files/usr/share/doc/palmimo-otelcol/THIRD_PARTY_NOTICES.txt
cp platform/files/usr/share/doc/palmimo-otelcol/THIRD_PARTY_NOTICES.txt \
  files/boot/firmware/licenses/otelcol/THIRD_PARTY_NOTICES.txt
```

Go downloads use `https://proxy.golang.org` and `sum.golang.org`, clearing
`GOFLAGS`, `GONOSUMDB`, `GONOSUMCHECK`, `GOPRIVATE` and `GOINSECURE` in the child
environment; the caller's GOPATH remains available. The tool searches each module
recursively, excluding hidden directories and directories whose names contain
`testdata` (case-insensitive). It collects LICENSE, LICENCE, COPYING and COPYRIGHT
files and every file under LICENSES directories, groups byte-identical texts,
and retains each NOTICE and PATENTS file. Each attribution identifies the
`module@version / relative/path`. Modules listed in
`oss-otelcol-license-missing-allow.txt` as exact `module@version` entries with
reviewed reasons after `#` are not downloaded; their reasons are included as
license text exceptions. The distribution's generated main module is covered by
the bundled LICENSE. Unlisted download failures or missing license texts fail
generation; parent directories are not searched. Allow entries absent from the
SBOM also fail generation and must be reviewed when updating dependencies.
Review the generated file and both copies before shipping. The contract test
checks the manifest archive checksum against the SBOM, byte equality of both
SBOM and notice copies, the header's SBOM checksum, and the module inventory. The header records the source SBOM's byte-level SHA-256, so changing
SBOM formatting or package order changes that checksum while notice order stays
stable.

The bundled license is Apache-2.0; dependency license texts and notices are in
`THIRD_PARTY_NOTICES.txt`. Sources for MPL-2.0 dependencies are available from
the upstream tags identified by the SBOM's package versions.
