> 本書が前提にする palmimo-portal の設計ドキュメント（機能要件・横断判断・出荷イメージの構成表）は非公開。

# palmimo-image 設計 — 出荷イメージの構成物と適用

palmimo-portal 設計ドキュメント（機能要件・横断判断・出荷イメージの構成表を
持つ）を前提に、**OS に焼く構成物の実体**と
その適用手段を定義する。O3（イメージビルドパイプライン）の入力仕様を兼ねる。

- 本書の範囲: **デバイス構成の実体**（`files/`・unit・comitup 設定・
  firstboot・共有パッチ）と、それを消費する **2 経路** — 開発機への
  手適用（`apply-pi.sh`）／出荷イメージビルド + 焼き込み
  （`pigen/` + `provision_sd.py`）。後者の詳細は
  「pi-gen イメージビルドと焼き込み CLI」のとおり本書の成果物を
  そのまま入力にする
- 実機検証は **構成物・両経路が揃った後に 1 回**（検証計画の節）
- 前提となる決定: Portal は palmimo-portal リポジトリのタグ clone
  （分離、2026-08-20）/ 個体番号は識別ファイル注入で持たせる方式に
  2026-08-20 に改訂（CPU シリアル等からの導出はやめた）/ 検証用タグは
  pre-release（`v*-*`、上書き可）

## 配置

```
palmimo-image/ (このリポジトリ)     -> 出荷イメージビルドの入力
  README.md                        -> 使い方・前提・トラブルシュート
  apply-pi.sh                      -> 手適用スクリプト（開発機から SSH で実行）
  files/                           -> イメージに置くファイルの実体（適用先パスを配下に再現）
    etc/systemd/system/palmimo-portal.service
    etc/systemd/system/palmimo-firstboot.service
    etc/systemd/system/comitup-web.service  -> no-op 置き換え（mask しない）
    etc/polkit-1/rules.d/50-palmimo-portal.rules
    etc/comitup.conf
    etc/NetworkManager/dispatcher.d/50-palmimo-avahi  -> AP->STA 切替後の avahi 再登録（#683）
    etc/asound.conf                  -> ALSA 既定を ReSpeaker にカード名で固定（#9）
    usr/local/lib/palmimo/firstboot.sh
  tools/
    make_identity.py               -> テスト用ダミー識別ファイル生成（uv script）
```

- `files/` は「適用先の絶対パスをそのまま再現したツリー」。apply-pi.sh も
  pi-gen ステージも同じツリーを rsync/コピーするだけにして、
  **配置ロジックを 1 箇所に固定**する
- palmimo-devkit リポジトリの開発 push ツールとは独立。互いに参照しない

## palmimo-portal.service（確定契約の実体化）

```ini
[Unit]
Description=Palmimo Portal
# AP モード中も配信するため network-online は待たない。
After=basic.target
# 識別ファイルのマウント前に起動して「識別不能」状態を作らない。
RequiresMountsFor=/boot/firmware

[Service]
User=user
StateDirectory=palmimo
Environment=PALMIMO_ADAPTERS=real
Environment=PALMIMO_PORT=80
AmbientCapabilities=CAP_NET_BIND_SERVICE
# unit が指す venv = Updater の uv 同期が更新する venv（palmimo-portal
# リポジトリルートの .venv）。この一致が update 反映の契約。
ExecStart=/home/user/palmimo-portal/.venv/bin/python -m palmimo_portal
Restart=on-failure
RestartSec=2

[Install]
WantedBy=multi-user.target
```

決定事項の補足:

- `PALMIMO_PORTAL_DIR` は既定（settings が自リポジトリルートを導出）で
  正しいため設定しない。`PALMIMO_UPDATE_REPO` も既定のまま
- uv の配置・更新方針は[uv と管理 Python](#uv-と管理-python)を参照
- ログは journald に集約（`palmimo-portal` unit 名で引ける）。
  ファイルログは持たない

## polkit ルール（sudo なし・最小許可）

`user` に対して次だけを許可する 1 ファイル:

1. comitup の D-Bus メソッド呼び出し（`org.freedesktop.DBus` 経由の
   comitup サービス。実装時に comitup が polkit action を持つか
   bus policy かを実機で確認し、必要な側に書く — T9 で D-Bus 呼び出し
   自体は user 権限で通ることを確認済みのため、追加許可が不要なら
   このルールは logind/systemd 分のみになる）
2. `org.freedesktop.login1.reboot` / `power-off`（電源操作）
3. `org.freedesktop.systemd1.manage-units` のうち unit 名が
   `palmimo-portal.service` または `palmimo-set-wifi-country@*.service`
   （将来分。P2 で unit 追加時に配列へ足す）に一致する start/restart のみ

polkit の manage-units 許可は `action.lookup("unit")` で unit 名を検査する
JavaScript ルールで書く（Debian trixie の polkitd は JS ルール対応）。

## comitup 設定

`/etc/comitup.conf`:

```
ap_name: <hostname>
enable_nuke: true
# ap_password は firstboot が識別ファイルから設定する（個体別のため
# このファイルには書かない。DIY 機 = 識別ファイル不在では未設定のまま
# = comitup 既定のオープン AP）
```

加えて apply/イメージ側で:

- `comitup-web.service` は **no-op unit で置き換える**（`systemctl mask` は
  しない）。comitup の `webmgr.py` は HOTSPOT 状態への遷移で無条件に
  `sd_start_unit("comitup-web.service")` を呼ぶため、mask されていると
  その呼び出しが `DBusException`（unit masked）を投げ、state コールバック
  内で例外が伝播して **残りの HOTSPOT セットアップ（dnsmasq の起動を含む）
  ごと中断する**（実機で確認済み: dnsmasq が上がらずクライアントが
  DHCP リースを取れない状態と journal 上の `DBusException` が同時に
  再現した）。no-op unit（`ExecStart=/bin/true` の oneshot）を
  `/etc/systemd/system/comitup-web.service` に置くと、`sd_start_unit` の
  呼び出し自体は成功して HOTSPOT セットアップが最後まで進む一方、
  同じパスを static unit より優先して読むため **本物の comitup-web が
  port 80 を取ることは構造的に起こり得ない**（Portal を一本化する目的の
  副産物として port 80 保護が手に入る）
- `dnsmasq` パッケージの導入（comitup は自分の dnsmasq プロセスを
  hotspot の DHCP/DNS 用に spawn する（`cdns.py`）が、apt の hard
  dependency ではない。バイナリが無いとクライアントは AP に associate
  はするが DHCP リースを一切もらえない — 実機で確認済み）。ただしシステム
  の `dnsmasq.service` は port 53 を握るため `disable --now` して止める。
  comitup は自分でプロセスを spawn するのでサービス化は不要
- comitup 1.43 の `make_hotspot()`（`/usr/share/comitup/comitup/nm.py`）は
  hotspot の `802-11-wireless-security` に `key-mgmt`/`psk` しか設定して
  おらず、NetworkManager が WPA1/TKIP を選び PMF を交渉できてしまう
  ため、最近の Apple 端末がハンドシェイクに失敗する（実機で確認済み）。
  `psk` の設定直後に `proto=["rsn"]` / `pairwise=["ccmp"]` /
  `group=["ccmp"]` / `pmf=dbus.Int32(1)`（brcmfmac が AP モードで PMF に
  対応しないため無効化）を追加するパッチを apply 時に当てる。
  comitup へのアップストリーム提案が本筋だが、それまでは配布物の
  `nm.py` を直接パッチして毎回冪等に再適用する。**アンカー行
  （key-mgmt/psk の設定行）が見つからない場合は fail loud**（非ゼロ終了 +
  想定している comitup バージョンを明示するメッセージ）にする —
  comitup がアップグレードでこの構造を変えたとき、パッチが無言で
  当たらずに壊れた AP を出荷することを防ぐため。この nm.py は GPL-2.0 な
  ので、配布物に含める改変版には GPLv2 2(a) 項が求める「変更した旨と
  日付の明示」が必要 — パッチは 4 行の追加と同時に
  `Modified by Jizai Inc. on <日付>` というコメント（変更通知）も挿入する。
  冪等性の判定キーはこの通知マーカーそのもの（`pmf` の有無ではない）にして
  あり、「パッチ済み」であることが構造的に「通知済み」であることを含意する
  ようにしている。旧版（4 行のみでこの通知を持たない）が当たっている
  デバイスは、次回適用時に通知だけを追記する「upgrade」パスで治癒する。
- **接続先が消えたときに AP へ戻らない**（`platform/lib/patch_comitup_reconnect.py`）:
  comitup 1.43 の `mdns.py` は avahi の EntryGroup プロキシを起動時に 1 つ
  作って使い続ける。`50-palmimo-avahi`（#683）が STA up のたびに avahi を
  再起動するため、そのプロキシは消えた D-Bus 名を指したままになる。次に
  接続先が消えると `hotspot_start()` が AP を起動する前に
  `mdns.clear_entries()` で `DBusException(ServiceUnknown)` を投げ、GLib
  コールバックごと落ちて **再起動するまで AP が立たない**。例外は
  `/var/log/comitup.log` には出ず `journalctl -u comitup` にだけ出る。
  2026-10-20 に実機で再現（他に保存済みネットワークが無い状態で接続先を
  消すと、4 分間 AP が一度も立たなかった）。他の候補が保存されていると
  NetworkManager 自身の autoconnect が先に拾うため表に出ない。
  パッチは古いプロキシを捨てて作り直し、avahi が不在でも mDNS を飛ばすだけで
  状態遷移を止めない。#683 のフックはそのまま残す。適用後の実機確認
  （2026-10-21）: 接続先が消えてから 42 秒で AP が立ち、接続先が戻ると
  次の再試行（失敗後は 360 秒周期）で自動的に再接続した
- 同じパッチで `nm.py` の `get_candidate_connections()` を
  `connection.autoconnect-priority` の高い順（同順位は ListConnections 順）に
  並べる。comitup 1.43 は優先度を見ず ListConnections 順に試すため、
  ユーザーが付けた優先度が comitup の再試行順に反映されなかった。
  優先度は comitup の設定キャッシュを通さず毎回 NetworkManager から読むので、
  comitup の実行中に並べ替えても次の再試行から効く。
  GPLv2 2(a) の変更通知・アンカー欠落時の fail loud は nm.py パッチと同じ。
  冪等性の判定キーは変更ごとの通知文言。既存の nm.py パッチは
  `Modified by Jizai Inc.` の有無で当て済みと判定するので、このパッチより
  **先に**当てる（apply-pi.sh・pi-gen とも、順序をテストで固定）
- 同じパッチで、**接続を試すか AP に居るかを決める時点だけ**候補を絞る。
  states.py の startup 中の hotspot_pass と、AP 中の周期再試行の
  hotspot_timeout が「次の candidate_connections を絞る」印を立てる。
  nm.py はその印を消費した呼び出しだけスキャンし、それ以外は優先度順の
  全候補を返す。保存済み候補が 0 件なら印があってもスキャンしない。
  connecting_start は全候補で既存接続の有無を確認するだけで、
  試す順は CONNECTING への遷移で渡した conn_list が決める。
  timeout が AP クライアントのため候補取得を飛ばした場合も、ラッパを抜ける
  ときに印を下ろす。切断ごとに新しい判断を行い、過去の検出を使い回さない。
  圏外の保存先は 1 本につき supplicant の待ち 25 秒がかかり、2 本で AP まで
  50 秒遅れる。AP 中の 180 / 360 秒周期の再試行でもその間 AP が消える。
  Pi 5 / NetworkManager 1.52.1 の実測では RequestScan は接続中
  3.5〜3.9 秒、切断中 0.5〜2.3 秒、接続試行中 1.0〜4.5 秒。
  **AP を出したままでも 3.2〜3.6 秒で終わり AP は落ちない**。
  AP 中のスキャンでは保存済み SSID の LastSeen が 0.1〜0.7 秒前に更新された
  （3 回とも）。接続中の一覧は接続先 1 件のみで、LastSeen は最後の LastScan と
  同じ秒のまま、ビーコンでは更新されない。
  Pi 5 では起動直後もスキャンが拒否されず 2.3 秒で完了して候補を絞れた。
  接続中に comitup を再起動しても接続が保たれることを実機で確認済み。
  RequestScan の直前に CLOCK_BOOTTIME を読み、秒に切り捨てた値以上の
  LastSeen を持つ AP の SSID を可視とする。LastSeen=-1 は除外。
  NM 自身が同じ秒の少し前に検出した AP も在圏と扱い、LastSeen の増加は要求しない。
  要求より前の秒にしか見えていない AP は落とす。再スキャン時には、その要求の
  直前の CLOCK_BOOTTIME を基準として取り直す。
  優先度順の候補から可視 SSID・隠しネットワーク・現在接続中の SSID を残す。
  接続中の SSID は device の ActiveConnection → Connection → GetSettings から
  直接読む。生プロキシの DBusException は接続中 SSID 無しとして扱い、
  ObjectVanished で終了する経路を持つ comitup の get_active_ssid は追加処理で使わない。
  AP・接続設定ごとの DBusException はその 1 件だけ飛ばす。ObjectVanished は
  python-networkmanager が変換して出す例外であり、生プロキシの捕捉対象にはしない。
  スキャンが正常終了し新しく見えた AP が 0 件なら空集合と扱う。元の候補が
  あるのに絞った結果が空なら、残り予算が 1 回目の所要時間より長い場合だけ
  1 回再スキャンする。それでも空なら空を返して AP を保つ。再スキャンの
  例外・時間切れでも、1 回目に得た絞り込み結果を返す。
  全候補へ戻すのは 1 回目の結果を得る前に例外・時間切れとなった場合だけ。
  空の結果で `set_state("CONNECTING", [])` しても AP に向かうのは、startup の
  HOTSPOT に入る前には conn_list が必ず空（初期値または connected_start）だから。
  再スキャンを含めた判断には **5 秒の共通予算**を設ける。D-Bus 呼び出しには
  残り時間を timeout として渡し、poll の sleep も残り時間までに制限する。
  得た結果を呼び出し後の締め切り判定で捨てない。呼び出し前の残り時間の確認と
  timeout で予算を制限し、再スキャンの失敗が正常な最初の結果を覆さないようにする。
  python-networkmanager の生成メソッド／プロパティは timeout 引数を受けないため、
  この追加処理では下層の D-Bus プロキシを使う。
  呼び出し元は GLib のメインループなので、スキャン中は他のコールバックも待つ。
  絞り込み結果または絞らない理由は comitup のログに残す。
- `states.py` では単一デバイス・startup 中の HOTSPOT に届く hotspot_fail を
  WARNING 付きで無視する。この段階では実 AP をまだ立てず、100ms 後の
  fake_hs_pass から候補の接続へ進む。実機では切断時の FAILED(120) と
  DISCONNECTED(30) が約 2ms 差で届き、後者が HOTSPOT の失敗扱いになると、
  強制 HOTSPOT が CONNECTING より先に積まれて候補を試さず AP になる事象が
  2 回中 1 回起きた。hotspot_pass もラップし、startup の HOTSPOT を pass した
  state_id を記録する。startup が偽になった後も同じ ID の残留切断を無視し、
  GLib の同優先度コールバックの実行順に依存しない。古い state ID は拒否し、
  次の ID の通常失敗や複数デバイスでは元のデコレータ付き関数へ戻す。
  state_matrix が globals() から関数を引くため本体の書き換えは不要。
  今回の修正後の追加実機測定は未実施。
- avahi-daemon が enable であることの確認
- `/etc/network/interfaces` に Wi-Fi 定義が無いことの確認（あれば fail、
  自動では消さない — 手焼き環境の意図的設定を壊さない）
- Wi-Fi 国コード `JP`（`raspi-config nonint do_wifi_country JP` 相当）。
  出荷後の変更手段は P2 の Portal 機能（テンプレート unit）で提供予定

## ALSA 既定デバイス（#9）

`/etc/asound.conf`:

```
pcm.!default "sysdefault:CARD=ArrayUAC10"

ctl.!default {
    type hw
    card ArrayUAC10
}
```

- 素の既定は card 0。SDK は `-D` を付けずに既定へ再生するので、HDMI が
  card 0 に来た起動では**配線が正しくてもスピーカーからは何も出ない**。
  出方は表示器の有無で変わる —— 繋がっていれば音は HDMI へ流れて無音、
  繋がっていなければ再生がそもそも開けずに失敗する（実測は後者）。
  2026-09-09 に `image_2026-09-08-palmimo.img.xz` から起動した 2609-0001 で
  実測し、`~/.asoundrc` も `/etc/asound.conf` も存在しないこと、`plughw` で
  ReSpeaker を明示すれば鳴ることを確認した
- **番号ではなくカード名で固定する。** ReSpeaker は 2 枚の HDMI に対する
  列挙順が起動ごとに変わり、同一個体で card 0 / card 1 / card 2 の三通りを
  実測した。番号を書くと次の再起動までしか正しくない
- 行き先を `sysdefault` にしているのは、ALSA 自身のカード別既定チェーン
  （plug / dmix / USB-Audio の定義）をそのままこのカードへ移すため。
  `hw` や `plughw` を直接指すとミキシングが外れ、2 本目の再生が EBUSY で
  落ちる。実測では既定への同時再生 2 本がどちらも成功している
- ★**`defaults.pcm.card` では書けない。** あのキーは整数しか受け付けず、
  カード名を渡すと alsa-lib が設定ファイルごと捨てる
  （`card is not a string` → `may be old or corrupted`）。番号を書けば通るが、
  それでは起動ごとの列挙順に負ける — この節が直そうとしているバグそのもの
- 置き場所は `~/.asoundrc` ではなく `/etc/asound.conf`。`files/` 経由なので
  所有者は root:root に固定され（pi-gen ステージの `rsync --chown`）、
  「`/etc` と `/usr/local` の配下に root 以外が所有するファイルが 0 件」
  という出荷検査項目と構造的に両立する。ホーム配下に置くと、この項目を
  適用ごとに人手で守ることになる
- **ReSpeaker が無い個体**では、既定への再生は HDMI へ黙って流れる代わりに
  オープンに失敗する。起動時に既定を開くものは無く、デバイスを明示する
  経路（`plughw:CARD=...` — palmimo-devkit の `resolve_alsa_device` が
  解決するもの）は影響を受けない
- 再生の確認は耳に頼らず ReSpeaker の 6ch 録音で判定できる。ファーム 4.00 の
  個体では ch1 が処理済み・ch2-5 が生マイク 4 本・ch6 が再生ループバック
  なので、440Hz を鳴らしながら 16kHz/6ch で録り、開始 2.5 秒を捨てて
  Goertzel で 440Hz 成分を取ると、鳴っていればマイク群がノイズ床の
  千倍以上になる。ch6 が正常でマイク群が無反応なら、Pi から ReSpeaker まで
  は健全でアンプから先が原因、と 1 回で切り分けられる

### 実機検証結果（2026-09-09、2609-0001 / image_2026-09-08-palmimo.img.xz）

440Hz を既定へ再生しながら 6ch 録音し、開始 2.5 秒を捨てて Goertzel を取った。

| 起動 | カード並び | asound.conf | 結果 |
|---|---|---|---|
| 修正前 | 0=HDMI / 1=ReSpeaker | 無し | `aplay` が `audio open error` で失敗 |
| A | 0=HDMI / 1=ReSpeaker | 有り | mic group 3866・loopback 8191 |
| B | 0=ReSpeaker | 有り | mic group 4021 |
| C | 0=ReSpeaker | 有り | mic group 4053 |
| D | 2=ReSpeaker | 有り | mic group 78-90・loopback 8191（下記） |

- **列挙順は実際に動く。** 同一個体で card 0 / 1 / 2 の三通りを引いた
- 既定への同時再生 2 本がどちらも成功（dmix が生きている）。`arecord -D default`
  も 6ch で録れる
- ★**D だけマイク側の値が桁違いに低い（78-90。A-C は 3866-4053）。**
  D は ReSpeaker を物理的に抜き差ししたあとの回で、`loopback 8191` は
  他と同じ＝**Pi から ReSpeaker までは健全**。落ちているのは ReSpeaker から
  先（3.5mm / アンプ / スピーカー）で、**この設定とは無関係の HW 事象**。
  この節の切り分け表そのものが「アンプから先が原因」を指している。
  経路の判定（既定がどのカードに届くか）は loopback で取れているので
  D も PASS として扱ってよいが、**音圧の低下は別途 HW 側で見る必要がある**
- **ReSpeaker を抜いた状態**での起動: 失敗ユニット 0、comitup / avahi-daemon /
  palmimo-portal / palmimo-firstboot がいずれも意図どおりの状態、Portal が 200、
  既定のオープンはハングせず即 `No such device` で終了。journal に出る
  `90-alsa-restore.rules` の警告は `alsa-utils` 自身の記述ミスで、
  `udevadm verify` で単体再現する既存事象（この設定とは無関係）

## 識別ファイルの保管と移動

製造工程と `apply-pi.sh --identity` は、共通イメージに個体情報を混ぜずに
`/boot/firmware/palmimo-identity.json` を入力として置く。ブート側の vfat は
Unix のパーミッションを持たないため、そこで秘密の読み手を制限できない。

初回起動では firstboot による個体化の後、platform バンドルの
`palmimo-identity-relocate.service` が識別ファイルを
`/etc/palmimo/identity.json`（`root:user`、`0640`）へ移す。root が所有し、
Portal の `user` グループに読み取りだけを許可する。移動先を検証してから
`/etc/palmimo/identity.env`（`root:root`、`0644`）に
`PALMIMO_IDENTITY_FILE=/etc/palmimo/identity.json` を書き、最後にブート側を
削除する。Portal の drop-in `20-identity.conf` は `Wants=` で relocate を
引き込み、relocate の `Before=` で Portal より先に実行する。relocate が
失敗しても Portal は起動する。`EnvironmentFile=-/etc/palmimo/identity.env` を
通して移動先を渡す。
移動が完了せず env が無ければ、Portal は既定のブート側を読む。

relocate は毎起動と Portal の起動時に、ブート側の識別ファイルと
`/var/lib/palmimo/firstboot-done` の両方があれば実行される。
`After=palmimo-firstboot.service` により、初回起動では firstboot が成功して
印を書いた後に条件を評価する。
ブート側を製造工程の正として扱い、移動先があっても上書きする。
firstboot が未完了ならブート側を残し、次回起動で同じ入力から個体化を再試行する。
app・app-sync・wifi-qr unit は
`InaccessiblePaths` で `/boot` 全体と移動先の識別ファイルを隠す。
この隔離により `/boot/firmware/config.txt` などを読むアプリも読めなくなる。

出荷済みの実機には platform バンドルの適用後、Portal の再起動時に届く。
バンドルはイメージ側の firstboot を更新しないが、出荷済みのすべての版も
成功時に同じ印を書く。ブート側だけを入力とする版でも、未完了なら移動せず
入力を保持するため、次回起動で firstboot を再試行できる。
移動後の出荷リセットによる再個体化には、移動先から読める firstboot を含む
イメージ、または `apply-pi.sh` での更新が必要。
出荷リセットでも `/etc/palmimo/identity.json` と `identity.env` は保持する。

| ブート側 | firstboot の印 | relocate と次回の動作 |
|---|---|---|
| あり | なし | 移動せず保持。次回起動で firstboot を再試行 |
| あり | あり | 移動先と env を確定してからブート側を削除 |
| なし | なし | relocate は実行しない。移動先対応の firstboot は保持された識別ファイルで再個体化 |
| なし | あり | relocate は実行しない。Portal は保持された env から移動先を読む |

受け入れた限界: firstboot が成功するまでブート側に秘密が残る（アプリからは見えない）。

## palmimo-firstboot.service + firstboot.sh

ワンショット（`Type=oneshot` + `ConditionPathExists`）。**個体化の情報源は
識別ファイルのみ**（上記の改訂どおり。CPU シリアル導出はしない）。

```
[Unit]
Description=Palmimo first-boot personalization
Before=comitup.service avahi-daemon.service palmimo-portal.service
RequiresMountsFor=/boot/firmware
ConditionPathExists=|/boot/firmware/palmimo-identity.json
ConditionPathExists=|/etc/palmimo/identity.json
ConditionPathExists=!/var/lib/palmimo/firstboot-done

[Service]
Type=oneshot
ExecStart=/usr/local/lib/palmimo/firstboot.sh
RemainAfterExit=yes
```

firstboot.sh の仕様:

1. ブート側の識別ファイルがあればそれを、無ければ移動先から読む
   （[保管と移動](#識別ファイルの保管と移動)）。両方にあればブート側を優先する
   （JSON 破損・`device_id` 欠落は **エラー終了 + journal に ERROR**。
   hostname を変えずに終わる — 中途半端な個体化をしない）
2. `device_id` を検証（`[a-z0-9-]{1,32}` 程度の許可正規表現。hostname に
   使えない値を弾く）し、hostname を `palmimo-<device_id>` に設定
   （`hostnamectl set-hostname` + `/etc/hosts` の 127.0.1.1 行更新）
3. comitup の `ap_password` を識別ファイルの `initial_password` に設定する
   （「識別ファイル仕様 v2」参照）
4. 成功時のみ `/var/lib/palmimo/firstboot-done` を作成（冪等マーカー。
   出荷リセット（nuke + state 初期化）では `/var/lib/palmimo/` ごと
   消える。ブート側が無くても保持された移動先から読めるので、
   リセット後の再個体化も同じ経路で走る）

DIY 機（識別ファイル不在）: `ConditionPathExists` で unit ごとスキップ。
hostname は `palmimo` のまま、Portal はオープン初回セットアップ経路。

## apply-pi.sh（手適用スクリプト）

素の Raspberry Pi OS Lite (64-bit, trixie) に SSH で流す。**開発ループ用**
であり、pi-gen カスタムステージと論理を共有する（`files/` ツリーが共通実体）。

```
PI_HOST=user@<addr> PORTAL_TAG=v0.1.0-rc1 apply-pi.sh
  [--identity <path>]   # テスト識別ファイルを /boot/firmware に配置
  [--no-apt]            # apt 済みの再実行を速くする
```

手順（各ステップ冪等）:

1. apt: `comitup` `avahi-daemon` `git` `dnsmasq` の導入（`--no-apt` で
   スキップ）→ システムの `dnsmasq.service` を `disable --now`
   （comitup が自分の dnsmasq を spawn するため、システム側が port 53 を
   握っていてはいけない。バイナリだけ入っていれば comitup から呼べる）
2. comitup の `nm.py` に WPA2/PMF パッチを当てる（`platform/lib/patch_comitup_nm.py`
   を `sudo python3 -` にパイプ。GPLv2 2(a) の変更通知マーカー
   （`Modified by Jizai Inc.`）が既に含まれていれば「already patched」で
   exit 0、アンカー行が無ければ fail loud）
3. uv: platform の共通 installer を呼ぶ（[更新方針](#uv-と管理-python)）
4. palmimo-portal: `/home/user/palmimo-portal` に **タグの clone**
   （既存なら `fetch` + そのタグへ `checkout --detach`）→ uv の frozen 同期
   → venv の python で `-m palmimo_portal.fetch_static --tag $PORTAL_TAG` を実行
   （Updater と同一コードで static asset を取得・検証）
5. `systemctl unmask comitup-web`（旧版で mask 済みのデバイスを治癒する
   冪等操作。mask のシンボリックリンクは no-op unit を置きたいパスと
   同じなので、次の rsync より前に実行する）
6. `files/` ツリーを rsync で配置（unit・polkit・comitup.conf・firstboot・
   comitup-web の no-op unit）
7. `systemctl daemon-reload` → `enable comitup avahi-daemon
   palmimo-portal palmimo-firstboot`（comitup-web は enable/mask いずれも
   しない。files/ が置いた no-op unit が static unit を上書きするだけで
   十分）
8. 検査（apply 自身のセルフチェック）: `/etc/network/interfaces` に Wi-Fi
   定義が無い / `~/.asoundrc` が無い（あると `/etc/asound.conf` より後に
   読まれて既定を上書きしてしまう。手適用機でしか起きない）/ 国コード設定済み /
   `curl -fsS localhost:80/api/v1/system/status` が 200 / `dnsmasq`
   バイナリが存在する / `systemctl cat comitup-web` に
   `ExecStart=/bin/true` がある（no-op unit に置き換わっている） /
   `nm.py` に `pmf` の行がある
   続く step 8b で platform の `install.sh install` と `record` を実行し、
   display-firmware と identity-relocate を含む各 unit の
   `systemctl is-enabled` が `enabled` か検査する
9. `--identity` 指定時はブート側に識別ファイルを配置して firstboot を実行し、
   Portal を再起動する。同じ systemd トランザクションの `Wants=` と `Before=`
   により relocate が Portal より先に走り、Portal は env を読み直す。
   SSH が切れても投入済みのジョブは続く。再起動後にブート側が無いことを検査し、
   残っていれば `journalctl -u palmimo-identity-relocate -u palmimo-firstboot` を
   案内して非ゼロ終了する（`Wants=` 自体は relocate の失敗を返さない）

失敗マトリクス（設計時に埋める表。実装 PR に対応テスト/挙動を明記）:

| ステップ × 失敗 | 途中 SSH 断 | apt/ネットワーク失敗 | 再実行 |
|---|---|---|---|
| 各ステップ | 部分状態が残るが、**再実行で収束**（clone は fetch+checkout、rsync は上書き、unmask/enable/nm.py パッチはいずれも冪等） | 該当ステップで非ゼロ終了・以降に進まない | 先頭から全ステップをやり直して安全 |

## tools/make_identity.py

テスト用の識別ファイル生成: `tools/make_identity.py --device-id 405
--password <plain>`（uv script として実行）→ `palmimo-identity.json`
（識別ファイル仕様 v2: `device_id` + `initial_password` 平文）。出荷工程
（O10）でもこの仕様が原器になる。

## 検証計画（構成物・両経路が揃った後に実機 1 回）

事前に palmimo-portal へ **`v0.1.0-rc1`**（pre-release、上書き可）を発行
（リポジトリは public 化済みの前提。未 public なら check が 404 になり
update 検証だけできない）。

| # | 項目 | 対応する既存 T |
|---|---|---|
| V1 | 素の Pi に apply-pi.sh 一発 → 電源 OFF/ON → AP `palmimo-<nnn>` が立つ | T2, T11 |
| V2 | firstboot: 識別ファイルあり → hostname/SSID/シール ID が一致。なし → `palmimo` のまま | T11（新仕様） |
| V3 | **comitup-web を mask した構成**で captive portal 自動ポップアップ（iOS/Android） | T3/T10 再検証 |
| V4 | port 80 + CAP_NET_BIND_SERVICE で Portal 応答（`http://palmimo-<nnn>.local/`） | 新規 |
| V5 | シールログイン → PW 変更 → Wi-Fi 設定 → 自動切替 → ダッシュボード | 一気通貫（8080 では確認済み） |
| V6 | polkit 越し: UI から reboot / shutdown が通り、他の systemd 操作は拒否される | 新規 |
| V7 | update 一連: check → apply(rc2) → restart → done。rollback も 1 回 | 新規（systemd 常駐で初） |
| V8 | 誤パスワード → HOTSPOT 復帰 → 再入力成功（Portal 画面での失敗表示含む） | T4 + 未確認だった UI 表示 |
| V9 | nuke（出荷リセット相当、done マーカー削除）→ 保持された識別ファイルで初期ログイン情報モード復帰 → firstboot が移動先から読み再個体化 | T7（新仕様） |

証拠は journal（`palmimo-portal` / `palmimo-firstboot`）とスクリーンショットで
回収し、結果を本書に追記する。

### 受け入れ検証結果（2026-08-25、pi-gen イメージ + provision_sd.py）

- `make_image.py` によるイメージビルド（オペレータ実行、1 コマンド）→
  焼き込み前の静的検分 12 項目 green → `provision_sd.py` で実 SD へ
  焼き込み + 識別ファイル注入（device_id 406）→ 実機起動から動作確認まで
  一気通貫で **pass**（オペレータ実施）
- この実走で CLI の考慮漏れ 2 件を発見・修正: ①Mac 内蔵 SDXC リーダーは
  `Internal` 報告のため候補から漏れる（Secure Digital バス + リムーバブルの
  carve-out で解決）②raw デバイス書き込みに root が必要（プロンプト前の
  preflight 化 + PermissionError 時の「カード無傷」明示で解決）

### 実機スモーク結果（2026-08-21、apply-pi.sh + テスト機）

- **V1 ✓**: apply-pi.sh 一発 → 電源 OFF/ON → AP `palmimo-<nnn>` が立ち、
  WPA2 でのハンドシェイクが（TKIP/PMF パッチ後）成功して join できることを確認
- **V3 ✗→✓**: captive portal の自動ポップアップは初回スモークでは未達
  （OS の疎通確認プローブに Portal 側が応答していなかった）。
  **palmimo-portal#15**（unprovisioned 時のみプローブに 302 応答）で解消し、
  2026-08-21 の再検証で iPhone の Safari 起動を契機にポータルが表示される
  ことを確認（参加した瞬間のシート自動表示は iOS 側挙動に依存し、
  サーバ応答は正しいため受容）
- **AP→STA 切替で `.local` の IPv4 レコードが失われることがある（#683）**:
  再検証で発見。avahi が新アドレス登録時に `Local name collision` で失敗し
  `<hostname>.local` が IPv6 リンクローカルのみになる — セットアップ完了
  直後の「.local で開き直す」導線がちょうど壊れる。対策として
  `files/etc/NetworkManager/dispatcher.d/50-palmimo-avahi` を追加。
  **素の restart は禁止**: `comitup.service` は
  `Requires=avahi-daemon.service` を持つため avahi の restart は comitup の
  kill→再起動に伝播し、hotspot では comitup 起動が再び wlan0 up を発火させて
  **restart ループで comitup が start-limit 死する**（2026-08-21 実機で発生・
  復旧済み）。また「壊れた時だけ restart」の検出はローカルでは不成立
  （Pi 上の getent/avahi は loopback レコードを返し、クライアントが見る
  wlan0 レコードを観測できない — これも実機で確認）。フックは
  (1) AP サブネット 10.41.* では何もしない
  (2) STA 側の up で `--job-mode=ignore-dependencies` の restart を無条件に
  1 回走らせる — 依存ジョブを作らないため comitup には一切触れず、
  ループは構造的に不可能（実機で comitup PID 不変を確認）
- **V4 ✓**: port 80 + CAP_NET_BIND_SERVICE で Portal が応答、
  `http://palmimo-<nnn>.local/` も到達
- **V5 ✓**: シールログイン → PW 変更 → Wi-Fi 設定 → 自動切替 →
  ダッシュボードの一気通貫を確認
- **V6 backend 半分 ✓**: polkit の allow/deny マトリクス（許可アクションは
  通り、それ以外は拒否）、logind 経由の reboot、boot からポータル応答まで
  **27 秒**を確認。UI 側の確認は別途
- **V8 ✓**: 誤パスワード → HOTSPOT 復帰 → 再入力成功（Portal 画面の失敗
  表示を含む）
- **firstboot ✓**（`/etc/hostname` 直接書き込み後、PR #680）。この実機での
  root cause は `/` の所有権が壊れていたことだったが、`hostnamectl` 経由
  ではなく `/etc/hostname` を直接書く方式は「壊れた環境でも通る」頑健な
  選択として維持する

**発見して修正した障害の連鎖**（すべて実機で相互に独立して setup-AP への
join を壊していた）: TKIP/PMF ハンドシェイク失敗 →（修正後に露見）
comitup-web の mask が `DBusException` で HOTSPOT セットアップ全体を
中断 →（修正後に露見）dnsmasq 未導入で DHCP リースが出ない。3 件とも
本 PR（`fix/image-hotspot-chain`）で apply-pi.sh / `files/` へ反映済み

UX 上の発見（本設計書の範囲外、palmimo-portal 側で追跡）:
**palmimo-portal#13 palmimo-portal#14 palmimo-portal#15**

## cloud-init との境界（2026-08-21 決定）

trixie の Raspberry Pi OS は cloud-init を同梱し、初回起動時に
default_user（`pi`）の作成と hostname 管理を行おうとする。本イメージでは
アカウントはビルド時に確定（`user` 1 本・パスワードロック・bash シェル）、
hostname は palmimo-firstboot の専権のため、
`files/etc/cloud/cloud.cfg.d/99-palmimo.cfg`（`users: []` +
`preserve_hostname: true`）で cloud-init をこの 2 領域から締め出す。
files/ ツリー経由なので apply-pi.sh の開発機にも同じ境界が適用される。
なお pi-gen は `FIRST_USER_PASS` 未設定だとシェルを nologin のまま残すため、
02-account-ssh が `usermod -s /bin/bash` を明示する（処女ビルドで発覚）。

## pi-gen イメージビルドと焼き込み CLI（実装済み、2026-08-21）

pi-gen（[RPi-Distro/pi-gen](https://github.com/RPi-Distro/pi-gen)、`arm64`
ブランチ、Docker ビルド経路）のカスタムステージが、apply-pi.sh と論理を
共有しながら出荷 .img を直接組み立てる。

### 共有入力（単一の正）

このリポジトリの直下に、apply-pi.sh と pi-gen ステージの両方が参照する
実体を切り出した:

- `packages.txt` — apt パッケージリスト（1 行 1 パッケージ）
- `platform/lib/patch_comitup_nm.py` — WPA2/PMF nm.py パッチ（旧: apply-pi.sh に
  埋め込みだった heredoc をファイル化。冪等・fail-loud の挙動は不変）
- `platform/lib/patch_comitup_reconnect.py` — AP フォールバックと候補順の
  mdns.py / nm.py パッチ（nm.py パッチと同じ「コピーして当てて消す」契約）
- `files/`（既存） — 適用先パスをそのまま再現したツリー

apply-pi.sh は `packages.txt` を読んで apt install し、
`platform/lib/patch_comitup_nm.py` を SSH 越しに `sudo python3 -` へパイプする
（埋め込みをやめただけで、SSH 越しに当てる動作自体は不変）。

pi-gen 側は Docker ビルドの構造上、pi-gen チェックアウトの外にあるファイルは
デフォルトでは見えない（`Dockerfile` が `COPY . /pi-gen` でビルド時に
焼き込むため）。そこで `PIGEN_DOCKER_OPTS` の `--volume` でこのリポジトリを
コンテナに `/palmimo-image` として bind mount し、`config` の
`PALMIMO_IMAGE_DIR=/palmimo-image` 経由でステージの
スクリプトから読む。`files/` と `platform/lib/patch_comitup_nm.py` はチェックイン
コピーを作らずこの経路で直接読む。`00-packages`（pi-gen がステージ内に
要求する固定ファイル名）だけは `stage-palmimo/prerun.sh` がビルド時に
`packages.txt` からコピー生成する（チェックインしない — ドリフトしようが
ない）。詳細と bind mount の張り方は `pigen/README.md`。

### ステージ構成 `pigen/stage-palmimo/`

stage2（Raspberry Pi OS Lite）の後に続く 4 サブステージ:

1. `00-packages/` — 上記のとおり `packages.txt` から生成
2. `01-palmimo-core/` — nm.py パッチ・`files/` ツリーのコピー・
   dnsmasq の disable・comitup-web の unmask・4 unit の enable
   （comitup-web は enable/mask のいずれもしない — apply-pi.sh と同じ理由）
3. `02-account-ssh/` — アカウント/SSH ポリシー（次項）
4. `03-portal/` — uv インストール・palmimo-portal のタグ clone・
   frozen 同期（`--no-dev`）・`fetch_static`（apply-pi.sh と同一コード
   パス）
5. `04-oss-compliance/` — 対応ソースとライセンスの同梱（次々項）

### アカウント/SSH ポリシーとその理由

pi-gen はゼロから組み立てるため、Raspberry Pi Imager が事前にやっている
前提（apply-pi.sh はそれに乗っている）を自分で作る必要がある:

- **パスワードログインは無効化**（`passwd -l user`。`FIRST_USER_PASS` を
  設定しない pi-gen の既定でも同じ状態になるが、テスト可能にするため
  明示する）
- **SSH は鍵認証のみ**（`ENABLE_SSH=1` で有効化した上で、
  `sshd_config.d/50-palmimo-key-only.conf` に
  `PasswordAuthentication no` + `KbdInteractiveAuthentication no`）。
  理由: **Portal が鍵登録の唯一の経路**であり、既存の「最後の鍵を消すと
  SSH から締め出される」という警告（palmimo-portal 側の既存 UX）は
  鍵認証オンリーであることを前提にしている。パスワード認証が生きていると
  この前提が崩れる
- **sudo は NOPASSWD**（`sudoers.d/010-palmimo-user`、モード `0440`、
  `visudo -c` で検証）。パスワードログインが無いのでパスワード付き sudo は
  そもそも使えない。devkit の開発ループ（apply-pi.sh の前提と同じ）を
  壊さないための割り切り

いずれも `files/` には置かない（apply-pi.sh 側では不要なため）。

### ビルド手順（要約。詳細は `pigen/README.md`）

arm64 の Docker ホストが必要（`build-docker.sh` が QEMU 経由の
アーキテクチャエミュレーションを内部で処理する）。pi-gen を clone → `arm64`
ブランチへ → `stage-palmimo` を symlink → `config` を配置 →
`PIGEN_DOCKER_OPTS` でこのリポジトリを bind mount → `./build-docker.sh`。
`PALMIMO_PORTAL_TAG`（既定は `pigen/config` が持つ）は `PIGEN_DOCKER_OPTS` に `-e` で渡す
（`config` はコンテナ内で source されるだけで、ホストの環境変数は
自動では渡らないため）。

Wi-Fi 国コード JP は pi-gen 側では `config` の `WPA_COUNTRY=JP`
（pi-gen 組み込みのビルド時設定）で焼き込む。apply-pi.sh の
`raspi-config nonint do_wifi_country JP` はライブコマンド（実行中の Pi に
対する自己検査つき適用）なので、pi-gen 側は素直にビルド時設定に置き換わる
だけで論理の共有対象ではない。

### 出荷イメージに含めないもの

識別ファイル（`palmimo-identity.json`）は焼き込まない。焼き込み/注入 CLI
（PR-B）が「公式手順で .img を焼く → boot（FAT）パーティションに
`palmimo-identity.json` を書く」だけを担う。FAT なので macOS からも書ける。
個体化はすべて firstboot が担うため、CLI は識別ファイル以外に触らない。

## 対応ソースとライセンス全文の同梱（実装済み、2026-09-02）

`04-oss-compliance/` ステージ（`03-portal` の後）が
`lib/collect_oss_compliance.py`（`patch_comitup_nm.py` と同じ「コピーして
実行して消す」契約）を通じて 3 つを行う:

1. **対応ソースの収集**（GPLv2 §3(a) / GPLv3 §6(a)）: `dpkg-query -W` で
   chroot に実際にインストールされている `(source, version)` を列挙し、
   一時的に有効化した deb-src から `apt-get source` で
   `/usr/share/palmimo/sources/debian/<src>_<ver>/` に取得（`.dsc` +
   tarball、展開しない）。`oss-source-exclude.txt` の 3 件（非フリー
   ファームウェアブロブ）だけを除く全パッケージが対象。取得後 deb-src は
   削除する。
2. **apt パッケージの copyright**: `/usr/share/common-licenses/` と各
   パッケージの `/usr/share/doc/<pkg>/copyright` を
   `/boot/firmware/licenses/pi/` に複製。
3. **Portal の Python 依存ライセンス**: `*.dist-info/METADATA` から
   ライセンス行を抜き出し `/boot/firmware/licenses/portal/python/` に、
   `THIRD_PARTY_NOTICES.md` / `THIRD_PARTY_LICENSES.txt` も
   `/boot/firmware/licenses/portal/` に写す。ネイティブ wheel が静的リンク
   した C ライブラリと Rust crate は dist-info の申告に現れないので、
   `oss-static-licenses/map.txt`（dist 名と版 → 追加のライセンス本文）で
   補い、`portal/python/<dist>/static-linked/` に写す。`*.so` を入れた dist
   のうち、その版の行が無いものは `MANIFEST.txt` を `STATUS: INCOMPLETE`
   にする。

収集結果は `/usr/share/palmimo/sources/MANIFEST.txt` に記録する。
`PALMIMO_SKIP_CORRESPONDING_SOURCE=1`（`--skip-corresponding-source` から
も渡せる）は 1. だけを飛ばす開発用エスケープハッチで、`MANIFEST.txt` は
`STATUS: INCOMPLETE` になる。`.img.xz` の増分見込みは未実測。

### 失敗マトリクス

| ステップ × 失敗 | 残る状態 | テスト | ユーザーに見えるもの | 回復手段 |
|---|---|---|---|---|
| ミラーに該当版が無い（`apt-get source` が該当版を出せない） | `apt-get source` は全ペアを試行済みだが該当パッケージだけ `.dsc` 無し（またはチェックサム検証失敗）。`MANIFEST.txt` は書かれない（コミット前に失敗を検知させるため） | `test_fetch_sources_tries_every_pair_even_after_a_failure` / `test_fetch_sources_fails_when_dsc_is_missing_despite_zero_exit`（ホスト側ユニットテスト。実 apt-get は未検証） | ビルドログに `error: failed to fetch corresponding source for the following package(s):` に続けて `  <src>=<ver>: <reason>` が全件分並び、`build-docker.sh` が非ゼロ終了。`make_image.py` はコンテナを残して調査を促す | ミラーのスナップショット違いが疑われる場合は再ビルド（別ミラー選定）か、該当パッケージの版を手動で `/usr/share/palmimo/sources/` に追加してから再ビルド |
| ネットワーク断（deb-src の `apt-get update` 自体が失敗、または個々の `apt-get source` がネットワークエラー） | `apt-get update` は `set -e` の chroot ヒアドキュメントの下で失敗し、ステージ全体が非ゼロ終了 — 部分的な `/usr/share/palmimo/sources/` は残るが `MANIFEST.txt` 無しなので「未完成」と判別できる | 静的検証のみ（`bash -n` / スクリプト構造）。実ネットワーク断は on-device 検証の対象外 | `build-docker.sh` の出力に apt のエラーがそのまま出る | ネットワーク復旧後に再ビルド（`apt-get update` は冪等、コンテナは pi-gen が最初からやり直す） |
| ディスクフル（`apt-get source` の多数呼び出しが 1.3〜2GB 超を要求） | `apt-get source` が個別に非ゼロ終了 → 上の「ミラーに無い」と同じ失敗パスに合流し、全件試行後に非ゼロ終了 | 同上（fetch_sources のアグリゲーション自体はユニットテスト済み） | ディスク関連のエラーメッセージが `error: failed to fetch corresponding source ...` の理由欄にそのまま入る | ビルドホストの空き容量を確保して再ビルド（`--clean` でワークスペースを畳んでからでも良い） |
| スキップフラグ付きビルドの誤出荷（`PALMIMO_SKIP_CORRESPONDING_SOURCE=1` のまま `dist/` の画像を配布） | イメージ自体は正常に起動するが `MANIFEST.txt` の先頭が `STATUS: INCOMPLETE -- corresponding source was skipped ...` | `test_write_manifest_records_skip_status_first_line` | `make_image.py` の標準出力末尾に警告（ビルド時点）。イメージだけを受け取った場合は `/usr/share/palmimo/sources/MANIFEST.txt`（と、PC からも読める `/boot/firmware/licenses/MANIFEST.txt` のコピー）を見るまで気づけない | 出荷前チェックリストに「`MANIFEST.txt` の `STATUS: OK` を確認」を追加する運用でカバー（自動ゲートは未実装 — 今後の課題） |
| 途中でプロセス死（ステージ実行中に chroot ごとホスト/コンテナが kill される、電源断、ビルドホストの OOM killer など） | 出力ディレクトリは毎回実行冒頭で `shutil.rmtree` される（前回の中断成果物が混入しない）。`MANIFEST.txt` は一時ファイル + `os.replace` のアトミック置換。deb-src の一時ファイルは `trap cleanup EXIT` で削除される | `test_main_cleans_previous_build_output_directories_first`、`test_oss_compliance_stage_cleans_up_via_trap_unconditionally` | 次回ビルドのログに前回の中断を示す痕跡は出ないが、`MANIFEST.txt` の `STATUS` は必ず今回の実行結果だけを反映する | 中断されたビルドは単純に再実行すればよい |

## 識別ファイル仕様 v2（2026-08-21 決定）

```json
{ "device_id": "405", "initial_password": "<シール記載の平文>" }
```

- **初期パスワードは平文 1 フィールド**。印字したシールの値と
  `initial_password` を一致させる。注入後の保管先と読み手の制限は
  [識別ファイルの保管と移動](#識別ファイルの保管と移動)を参照。
- firstboot は同じ値を comitup `ap_password` に設定（シール 1 値の原則が
  ファイル上も 1 フィールドで成立）。なお `/etc/comitup.conf` を焼き込み時に
  直接書く案は不採用: rootfs は ext4 で macOS/Windows から書けず、共通
  ファイルに個体値を混ぜると「共通イメージ + FAT 注入」の分離も崩れる。
  firstboot が注入された識別情報を comitup に反映する
- **palmimo-portal 側の追随（小 PR）**: 識別ファイル読取りを新仕様に変更し、
  初期ログイン照合を argon2 検証から定数時間比較
  （`secrets.compare_digest`、または読み取り時ハッシュ化）へ。既存のテスト
  identity ファイルも新仕様へ更新
- 製造工程（O10）への効用: 印字する値をそのまま JSON に書くだけになり、
  argon2 生成を焼き込みラインに持ち込まなくてよい
- **`initial_password` の許可文字集合は `[A-Za-z0-9]{8,63}`**
  （製造シールの原器仕様。8 文字下限は WPA2-PSK の下限、英数字限定は
  シールの可読性に加え、`comitup.conf` への書き込みや sed など下流の
  どこに渡ってもエスケープ不要で安全という理由による）。
  `tools/make_identity.py` と `firstboot.sh` の両方でこの正規表現を検査する
  （実装は sed 置換への直接埋め込みも避け、リテラルとして扱う——両対策とも
  同じレビュー指摘への対応）

## 実機基盤バンドル（platform/、2026-09-14 実装）

アプリ実行基盤（`palmimo-app` ユーザー、unit テンプレート、`app-launch`、
tmpfiles、polkit、journald 永続化）の設計・不変条件は
内部設計文書 `palmimo-app-platform.md` の
第 2 章（非公開）に一本化されている。本リポジトリは
その実装（`platform/`、`pigen/stage-palmimo/05-app-platform/`、
`.github/workflows/release.yml`）を持つだけで、設計根拠はここには書かない。

### 資源予約の共有権限（platform v2）

`/run/lock/palmimo` は tmpfiles が `1777 root root` で起動のたびに作り、
platform 更新の直後にも用意する。SDK はロックファイルを `0666` で作るため、
機体にログインできる全員とアプリが同じ資源予約に参加できる。
ロックは調停が目的であり、セキュリティ境界ではないので専用グループは作らない。

アプリ unit は `ProtectSystem=strict` の下で
`ReadWritePaths=/run/lock/palmimo` を指定し、共有ロックへの書き込みを許可する。
依存関係の同期 unit は資源を開かないため、この指定を持たない。

`palmimo-apps` はアプリの置き場と uv キャッシュへの書き込み権限も持つため、
ロック共有のために ssh ユーザーへ付与してはいけない。

`/var/lib/palmimo/apps`（アプリのコード・venv・アプリのホーム）と
`/var/lib/palmimo/uv-cache`（アプリごとのビルド成果物を含み得る）は `2770` とし、
`palmimo-apps` に属さない ssh ユーザーからは読めないようにする。Portal は所有者
`user`、アプリと同期は `palmimo-apps` として読むので影響しない。公開物だけの
`uv-python` と `platform` は閉じない。

`/var/lib/palmimo/app-data/<id>` はアプリの更新をまたいで残るアプリごとの書き込み先で、
アプリ unit は自分の分だけを `BindPaths=-` で見て、`PALMIMO_DATA_DIR` で受け取る。
`<id>` は Portal が起動のたびに `user:palmimo-apps` `2770` にそろえて作る。bind 元が
無いとき（古い Portal と組み合わさったとき）は、`app-launch` が `PALMIMO_DATA_DIR` を
外してから起動する。ルート `app-data` は `2750`（`<id>` を作るのは Portal だけ）。

アプリのデータを消すときは、Portal が `<id>` を `/var/lib/palmimo/app-data-trash/<token>`
へ rename してから消す。`app-data-trash`（`user:user` `0700`）は `app-data` の外に置く
（setgid の親の下に作ると `install.sh` の chmod では setgid が残り、verify と食い違う）。
Portal が自分の uid で消せないもの（アプリが 0000 にしたディレクトリなど）は、Portal が
`palmimo-app-data-purge@<token>.service`（root の oneshot。`app-data-trash` だけを bind し、
capability は `CAP_DAC_OVERRIDE` と `CAP_FOWNER` だけ）を start して消す。uid
`palmimo-app` で消さないのは、`ProtectProc=invisible` が同じ uid を隠さず、動作中の
別のアプリから消去中のデータが `/proc` 越しに見えるため。

platform 15 では、アプリのインストール残骸を Portal が
`/var/lib/palmimo/apps/.trash/<token>` へ rename し、
`palmimo-app-purge@<token>.service` を start して消す。この unit はアプリデータ用の
purge unit と同じ root のサンドボックスで動き、`apps/.trash` だけを bind する。
polkit は `user` にこの unit の start を許可する。信頼しないビルドを動かす同期 unit
からは `apps/.trash` が見えない。platform 15 は Portal 0.3.11 以上を要求し、
旧 Portal が同期 unit に送る `purge` リクエストはエラーになる。

既存機体には Portal の platform 更新で届く。SDK の更新と合わせ、共有ロックを
使うプロセスをすべて再起動してから共有ユーザーの利用を開始する。

## 未決（実装前に確定するもの）

- polkit の comitup 許可が実際に必要か（T9 では user 権限で D-Bus 呼び出しが
  通っている — バスポリシー次第）。実機で確認し、不要なら書かない
- 03-portal で `UV_PYTHON_DOWNLOADS=never` + システム Python を使うか、
  python-build-standalone の `licenses/` をそのまま採るかを決める
  （`collect_oss_compliance.py` は現状検出して `STATUS: INCOMPLETE` にする
  だけ — readline(GPLv3) 静的リンクの出荷可否は人間が判断）

### uv と管理 Python

uv の版・取得 URL・sha256 は `platform/manifest.json` の
`owns.external_binaries` に固定する（URL の `{version}` は固定版で展開する）。platform 更新、pi-gen、apply-pi.sh は
すべて `platform/install.sh` の同じ取得・照合・配置処理を呼ぶ。
`/usr/local/bin/uv` は固定版に一致させ、`/home/user/.local/bin/uv`
（Portal settings のフォールバック先）は無いか古い場合だけ更新する。
標準ユーザー以外の home は変更しない。verify は所有者・グループ・mode を検査し、
uv の版はアプリ起動を妨げる差分にしない。

`install --root /` は uv 配置後、インタプリタがある置き場だけ
`UV_PYTHON_INSTALL_BIN=0 uv python upgrade --no-config` を user 権限で実行する（`~/.local/bin` に実行ファイルを置かない）。対象は
`/var/lib/palmimo/uv-python`（user:palmimo-apps、setgid）と
`/home/user/.local/share/uv/python`。`UV_PYTHON_DOWNLOADS` を引き継がず、
取得・照合・Python 更新の失敗は install を失敗させ、record へ進めない。
chroot でインタプリタが未導入なら Python 更新を省略する。

### platform の apt 導入と最低版

`platform/manifest.json` の `owns.apt_packages` は未導入の共有ライブラリを
導入する一覧。`owns.apt_minimum_versions` は、導入済みパッケージに必要な最低版を
指定する別の一覧であり、未導入のものは対象にしない。既存機に必須の
セキュリティ修正や互換性修正を届ける必要があるときに最低版を追加する。
最低版の更新処理は uv と管理 Python の更新後に実行する。
最低版未満だけを `--only-upgrade` で更新し、不足パッケージの導入処理と前処理・
`apt-get update` を共有する。未構成のパッケージは configure も対象とし、
事後検査で構成完了かつ最低版以上でなければ install を失敗させる。
verify はパッケージの版のずれを起動を止める差分として扱わない。

### OpenTelemetry Collector（platform 11）

`otelcol-k8s` は、GPL のモジュールを含まない上流公式ディストリビューションとして
選んでいる。`otelcol-contrib` 0.166.0 は GPL-2.0-only のコードを含むモジュールが
あるため採用しない。k8s には systemd receiver が無いが、既定設定では使っていない。
必要な OTLP 受信・file 出力・health check・processor は含まれている。

基盤バンドルは `otelcol-k8s` 0.166.0 と `palmimo-otelcol.service` を配り、
新規イメージと既存機の更新の両方で enable する。稼働中の systemd では
`daemon-reload` 後に `restart --no-block` で反映する。
専用の system user と主グループは `palmimo-otelcol`。Portal の `user` は
このグループに所属し、polkit でこの unit の start・stop・restart・reset-failed
だけを実行できる。

受け口は OTLP/HTTP（JSON を含む）の `127.0.0.1:4318`、health check は
`127.0.0.1:13133`。既定ではアプリが送った traces・logs・metrics だけを
`/var/log/palmimo/telemetry/{traces,logs,metrics}.jsonl` に保存する。ホストのメトリクス（CPU・メモリ等）は
収集しない（host.name 等の識別は付ける）。外部へは送らない。各出力は 32 MB・バックアップ 8 個・14 日で回し、
合計の目安は約 0.9 GB。CPUQuota は 25%、Nice は 10、MemoryHigh は 256 MiB、
MemoryMax は 320 MiB。memory_limiter は各パイプラインの先頭で 96 MiB、
spike 24 MiB、1 秒間隔とし、resource_detection と 5 秒の batch が続く。
MemoryHigh / MemoryMax には memory cgroup が必要なため、基盤の install は
`/boot/firmware/cmdline.txt` があれば `cgroup_enable=memory` を末尾に追加する。
既存の引数と末尾の空白・空行を保持し、反映は次の再起動からとなる。
空のファイル、複数の有内容行、書き込めないファイルは警告して install を続ける。
verify は同じ判定で修正可能なファイルの引数だけを確認し、稼働中の `/proc/cmdline` は確認しない。
新規イメージは、install 後に引数の存在を別途確認し、不足していればビルドを止める。

Python 3（標準ライブラリだけ）の launcher は、Portal が生成する
`/var/lib/palmimo/otelcol/config.yaml` を JSON として読み、場所の規則と
Collector の validate を通るときだけ採用する。無ければ `missing`、読めなければ
`unreadable`、JSON・場所・validate が不正なら `invalid` として、基盤所有の
`/usr/lib/palmimo/otelcol/config.yaml` を使う。
既定の設定も JSON（YAML としても有効）とし、ファイル名と Collector への渡し方は
共通にする。既定の batch の `send_batch_max_size: 1024` は、file exporter が
ファイルサイズ上限を超える 1 回の書き込みを拒否するために設けている。
validate が 30 秒で時間切れになれば `validate_timeout` として、既定の設定で
status.json を書いて起動する。選択した `source` と `reason` は stderr に 1 行出し、
validate の stderr は journal に継承する。

Portal 設定のトップレベルは receivers・processors・exporters・extensions・service
だけを許可する。部品型（`<型>` または `<型>/<名前>`）は、receivers が
`otlp`・`host_metrics`・`journald`、processors が `memory_limiter`・`resource_detection`・`batch`、
exporters が `file`・`otlp_http`、extensions が `health_check`・`file_storage` に限る。
health_check は必須で、endpoint は `127.0.0.1:13133` に固定する。
`service.telemetry` は `metrics` 以外を拒否する。すべてのキーを再帰的に調べて
`::` を拒否し、すべての文字列値でエスケープされていない `${` を拒否する。
`$${env:HOME}` のように `$$` でエスケープした文字列は許可する。
Collector によるキーや値の展開で場所の検査や写しのハッシュを迂回させないため、
これらは validate より先に検査する。

file exporter の `path` は `/var/log/palmimo/telemetry/` の下、
`file_storage` の `directory` と `compaction.directory` は
`/var/lib/palmimo/otelcol-state/queue/` の下に限定する。`..` と、正規化後に
範囲外へ出る symlink は拒否する。file exporter の親ディレクトリは 0750 で作る。
file storage の保存先も launcher が validate 前に 0750 で作る（`create_directory` がない設定にも対応する）。

platform 13 以上で Portal の「電源」がオンのとき、`journald/power` がカーネルの
`Undervoltage detected`・`Voltage normalised` に一致する行だけを logs の送り先へ送る。
`convert_to_semantic_conventions: true` により MESSAGE は文字列の本文となり、
カーネルの priority は severity に変換される（低電圧の crit は ERROR2（18）、回復の info は INFO（9））。
受け口は名前・全設定が正本と一致するときだけ許可する。Portal が生成する正本の設定と
launcher の許可内容は一致させる必要がある。
読み位置は `file_storage/journald` の
`/var/lib/palmimo/otelcol-state/queue/journald` に保存する。confirm は設定から外れても
この読み位置を保持し、電源のオフ→オンで保存済みの該当行をすべて送り直すことを防ぐ。
初回は保存済み journal の該当行をすべて読み、再起動後は保存した位置から続ける。
「電源」をオフにしていた間の該当行は、オンに戻したときに当時の時刻でまとめて届く。
ログは状態の照会ではないため、起動時にすでに続いている低電圧は、記録された行がなければ分からない。
ユニットの `SupplementaryGroups=systemd-journal` で子プロセスの journalctl も journal を読める。
confirm は電源の受け口があるとき、Collector と同じユーザーで system.journal を読み取りで開き、
`status.json` の `journald_readable` に結果を書く（受け口がなければ項目もない）。
`/etc/machine-id` にある自機の ID のディレクトリだけを対象に、
`/var/log/journal/<machine-id>/system.journal` を優先し、無ければ `/run/log/journal/<machine-id>/system.journal` を調べる。
ファイルが読めれば true、読めないか両方とも無ければ false とする。
`journald_readable` は Collector のユーザーで journal のファイルを開けるかを起動ごとに 1 回調べた結果で、収集の成功を示すものではない。
`ProtectSystem=strict` は読み取りを許し、`ProtectHome`・`PrivateTmp` は journal の
`/run/log/journal`・`/var/log/journal` を隠さない。保存先は `StateDirectory` の下なので書き込める。

launcher は validate の前に、Portal・既定のどちらの設定でも全 pipeline の
`memory_limiter`（名前付きも含む）の直後、無ければ先頭へ専用の
`resource/palmimo_versions` を追加する。
`palmimo.portal.version` は launcher が直接読む任意のファイル
`/var/lib/palmimo/otelcol/versions.env` の `PALMIMO_PORTAL_VERSION`、
`palmimo.platform.version` は `/var/lib/palmimo/platform/installed.json` の整数 `version`、
`palmimo.platform.bundle_sha256` は同ファイルの `bundle_sha256` の先頭 12 文字を使い、
3 属性とも文字列のリテラルで upsert する。Portal の版は `[0-9A-Za-z.+-]{1,64}`、
sha は 16 進 64 文字に限る。値が欠損・不正な属性は、理由を属性ごとに stderr に
1 行出し、アプリ由来の同名属性によるなりすましを防ぐため `action: delete` を入れる。
`versions.env` は `PALMIMO_PORTAL_VERSION=<値>` の有効な行が一つある場合だけ
版を採用し、それ以外の行は診断を出して無視する。有効な版の行が複数あれば採用しない。
unit の EnvironmentFile にはせず、プロセスの環境変数へは一切取り込まない。
Portal の同名 processor は既存の部品型制限で拒否する。
既定・Portal のどちらも JSON として読み、同じ関数で processor を追加する。
metrics の pipeline にだけ、その直後へ `attributes/palmimo_board` を追加し、
`hw.temperature` と `hw.temperature.limit` に `hw.type=board` を insert する。
既存の `hw.type`（`servo` など）は変更せず、traces・logs には追加しない。
この processor も Portal の既存の部品型制限で拒否する。
`install.sh record` は `installed.json` を replace する前に 0644 にし、Collector の
専用ユーザーから読めるようにする。記録を書いたあと、`--root /` かつ systemd 稼働時だけ
`systemctl try-restart --no-block palmimo-otelcol.service` を呼び、更新後の版を読み直させる。
再起動要求の失敗はログに残して続け、基盤の更新を失敗にしない。

属性付きの設定が validate に失敗したら、同じ設定を両方の属性用 processor なしで再検査する。
Portal の設定自体が有効なら既定へ落とさず、既定の設定でも同じ再検査を行う。
検査全体で 30 秒の期限を共有し、属性追加を使えなかった場合も、起動に使う設定の
status.json を残す。processor を外したことと検査失敗の理由は stderr に出す。

属性追加後の設定の写し `/run/palmimo-otelcol/config.yaml`（0640）を validate と
起動に使い、`status.json`（0644）を atomic に書く。status は `source`
（`portal` / `default`）、`reason`（Portal なら null）、追加前のファイルの `sha256`、
写しの `effective_sha256`（confirm での整合性確認に使う）、
環境変数 `INVOCATION_ID` の `invocation_id`（無ければ null）を持つ。
launcher 内部で例外が出れば stderr に 1 行出し、既定の設定を直接 exec する。
RuntimeDirectory は `palmimo-otelcol`、0755。Portal 用ディレクトリは
`user:palmimo-otelcol`、2750 で用意し、設定ファイル自体は所有一覧に入れない。
Portal の設定生成は基盤の範囲外。

送信待ちは StateDirectory `palmimo/otelcol-state`（0750。Portal が書く前の設定を `user` で validate するとき、送信待ちの場所を stat できる必要がある）の
`queue/<送り先 id>/` に置く。ExecStartPost の `otelcol-launch confirm` は
health を最大 45 秒待ち、正常かつ status の invocation と写しのハッシュが一致する
Portal 設定のときだけ、設定のどの file storage にも使われていない直下の
ディレクトリを削除する（前述の journald の読み位置は除く）。
compaction の置き場所と、使う場所の祖先も残す。
既定の設定・health の時間切れ・確認不能な status では削除しない。
health の時間切れはログを 1 行出し、status.json は変えない。
削除の例外はログに出して続け、confirm は常に成功で終了する。
TimeoutStartSec は掃除の時間も見込んで 90 秒とする。
ローカル記録 `/var/log/palmimo/telemetry/` は、外した送り先の分も含めて一切消さない。
ログは systemd の LogsDirectory で作る。ディレクトリ 0750 と
palmimo-otelcol グループで、user が読める。

本体の LICENSE と上流 SBOM を root 側の `/usr/share/doc/palmimo-otelcol/` と
boot 側の `licenses/otelcol/` に同梱する。版上げと SBOM の照合手順は
[README](../README.md#upgrading-collector) にある。
