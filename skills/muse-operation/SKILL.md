---
name: muse-operation
description: Operate a Rigol oscilloscope from Muse through the rigol-muse CLI on a jump host (one run = one session, JSON in/out). Use whenever the user asks Muse to check, measure, capture, or change settings on the oscilloscope, or to run the AFG / Bode plot, outside a local MCP session.
---

# Muse からオシロスコープを操作する（rigol-muse CLI）

Muse（ホステッド環境）は機器と同一 LAN にいないため、stdio MCP サーバーを直接は使えない。
代わりに、機器と同一 LAN の常駐ホスト（踏み台）上で `rigol-muse` CLI を実行する。
統合の前提・セットアップは [docs/muse-integration.md](../../docs/muse-integration.md) を参照。

## 呼び出しの約束

- 1 実行 = 1 セッション。CLI が「接続 → 操作 → 切断」までを行い、結果は **stdout に JSON 1 つだけ**で返る。ログとヘルプ本文は stderr 側
- 接続先アドレスは会話でユーザーが指示するのが基本。アドレスをコード・文書・コミットに残さない（例示が必要なら `192.0.2.x` を使う）
- 引数の JSON はファイルや stdin で渡す（`--args -` / `--set -` / `--modulation -`）。シェル文字列へ埋め込まない
- **グローバルオプション（`--address` / `--transport` / `--port` / `--allow-restricted` / `--allow-dangerous` / `--timeout-s`）はサブコマンドより前に置く**。後ろに置くと parse エラーになる

```bash
# 踏み台ホスト上での実行形（clone から）
uv run --directory <repo> rigol-muse --address <address> inspect
```

## 基本フロー

1. **設定を変える前に必ず `inspect`** で現在値を取得する（変更の前提と、変更後の比較に使う）
2. 数値を聞かれたらスクリーンショットの目視ではなく **`measure`** で答える
3. 波形を見せるときは **`capture`**（スクリーンショット＋波形データ＋任意で解析）
4. 設定変更は **`setup`**（変更前に退避が自動で作られ、変更前後の state が返る）
5. 取り込み制御は **`acquire`**、AFG は **`afg`**、複合コマンドに無い操作は **`call`**

| やりたいこと | コマンド |
|---|---|
| 今の設定・接続状態を知る | `inspect`（`--sections channels,timebase,trigger,acquisition` で絞れる） |
| 周波数・Vpp 等の数値 | `measure --channel CH1 --measurements frequency,vpp`（`--statistics` で統計も） |
| 波形を見せる・保存する | `capture`（`--analyses stats,fft` でホスト解析。解析は波形を取り直すため、連続取り込み中は保存した波形と別アクイジションになり得る） |
| チャンネル/時間軸/トリガ/取り込み設定を変える | `setup --set <JSON>`（セクションは channel/timebase/trigger/acquisition） |
| Run / Stop / Single / 強制トリガ | `acquire --action run|stop|single|force_trigger`（`--wait-s` で完了待ち） |
| 変更前の設定を退避する | `restore-point`（復元は `call restore_setup`、RESTRICTED） |
| AFG の設定・状態・出力制御 | `afg`（`--output on` は DANGEROUS、`--output off` は安全方向で承認不要） |
| 上記に無い Tool | `call <tool名> --args <JSON>`（Tool の仕様と操作クラスは docs/tools.md と safety/classes.py が正） |

## 安全クラスと承認フロー

操作は 4 クラスに分類される（`safety/classes.py` が正）。引数依存の格上げもある
（例: `configure_channel` の `impedance="50"` は RESTRICTED_WRITE に格上げ）。

| クラス | 扱い |
|---|---|
| READ_ONLY | 承認不要。そのまま実行 |
| SAFE_WRITE | 承認不要。実行後に requested / applied と変更後 state を必ず報告する |
| RESTRICTED_WRITE | ユーザーの明示承認後に `--allow-restricted` を付けて実行 |
| DANGEROUS_WRITE | 明示承認に加えて操作内容を復唱確認してから `--allow-dangerous` を付けて実行 |

- 承認フラグなしで RESTRICTED / DANGEROUS を実行すると、**機器へは何も送られないまま**
  終了コード **2**・コード `APPROVAL_REQUIRED` が返る（`detail.required_flag` に必要なフラグ、
  `detail.scpi_sent: false` が送信ゼロの明示）
- 終了コード 2 が返ったら、勝手にフラグを足して再実行しない。対象操作・変更内容・現在値を
  提示してユーザーの承認を得てから、フラグを付けて再実行する。承認はこの実行にだけ効く
- `--allow-restricted` で DANGEROUS は開かない（フラグはクラスごとに独立）
- **`raw_scpi` は CLI では恒久無効**。フラグを付けても実行できない（生 SCPI が必要なら
  MCP 側の話として切り分ける）
- 安全方向の操作（`afg --output off`、`acquire --action stop`、`stop_bode_plot` 等）は
  承認でブロックされない。そのまま実行してよい

## エラーコードの読み方（ユーザーへの伝え方）

結果 JSON が `{"error": true, "code": ..., "message": ..., "detail": {...}}` の形なら失敗。
終了コードは 0=成功 / 2=承認不足 / 1=その他の失敗。

| code | 意味と対応 |
|---|---|
| `APPROVAL_REQUIRED` | 承認不足（終了コード 2）。何も送信されていない。上記の承認フローへ |
| `SCOPE_BUSY` | 同じ踏み台ホストで別の `rigol-muse` 実行が走っている。既定のロックはホスト全体で1つの固定ファイルのため、この機器ではなく別のオシロスコープを操作している実行でも起こり得る。少し待って再実行する（MCP サーバー側の使用中とは限らない点に注意） |
| `DEVICE_NOT_FOUND` | 接続できない。アドレス・機器の電源・LAN を確認するよう伝える |
| `TIMEOUT` | 全体タイムアウト（既定 120 秒、`--timeout-s` で変更可）。機器の状態は `inspect` で再確認してから次を決める |
| `INVALID_PARAMETER` | 引数や値が不正。`message` / `detail` を見て入力を直す。コマンドラインの parse エラー（オプションの位置違い等）もこのコードで返る |
| `UNSUPPORTED_FEATURE` | その機種プロファイルでは未検証・未対応の機能。送信ゼロで拒否されている（機器の故障ではない） |
| `NO_SIGNAL` | 測定対象の信号が無い。プローブ接続と入力を確認するよう伝える |
| `SCPI_ERROR` / `ACQUISITION_FAILED` 等 | 機器側の失敗。`detail` の内容を添えて伝える |

## 注意

- `single` の待機中に別コマンドで割り込むことはできない（1 実行 = 1 接続のため）。
  待機は `--wait-s`（取得側）と全体タイムアウトの範囲で完結させる
- `setup` の退避（restore point）は踏み台ホスト上に保存される。復元（`restore_setup`）は
  RESTRICTED なので承認フローに載せる
- 書き込みは監査ログ（踏み台の `~/.local/state/rigol-oscilloscope-mcp/audit.jsonl`）に
  `via: muse-cli` 付きで残る。何をしたか問われたら監査で答えられる
- Muse 経由で操作している間は、手元の MCP サーバーから同じ機器を操作しない
  （CLI のロックは CLI 同士しか直列化しない）
