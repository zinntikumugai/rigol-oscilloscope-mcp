# Muse 統合（rigol-muse CLI）

Muse（Meta のホステッド AI 環境）から本リポジトリのオシロスコープ操作を使うための統合ドキュメント。
MCP サーバー本体の仕様は [Requirements.md](Requirements.md) と [tools.md](tools.md) が正で、本書は「Muse からどう到達し、どう運用するか」だけを扱う。

> **前提として：この統合は、一般の Muse ユーザーがそのまま使えるものではない。**
> Muse の実行環境はユーザーの自宅・ラボ LAN の外にあるため、機器へ到達するには
> **機器と同一 LAN に常駐する Linux ホスト（踏み台）と、Muse からそのホストへの到達経路**
> という同等の環境を自分で用意する必要がある。踏み台が無い環境では本書の方式は使えない。
> 手元の PC で完結させたい場合は、Claude Code / Codex から stdio MCP サーバーを使う従来の
> 導線（[../README.md](../README.md) の「インストール・起動」）が正解である。

## 1. なぜ stdio MCP をそのまま使えないか

MCP サーバー（`server.py`）は stdio 前提の常駐プロセスで、次の状態をプロセス内に保持する設計である。

- **接続状態**: `ConnectionManager` が「いま接続している機器・世代（generation）」を持つ。Tool は接続済みであることを前提に呼ばれる
- **confirm トークン**: 危険操作の2段階確認は、サーバープロセス内で発行され、接続世代と引数・設定スナップショットに束縛されて保持される

一方、Muse のカスタムコネクター実行モデルは「1 呼び出し = 1 プロセス」に近く、呼び出し間でプロセス内状態を引き継げない。`connect` した接続も、発行した confirm トークンも、次の呼び出しでは消えている。常駐化（HTTP daemon 化）は可能だが、セッション管理・復旧・機器状態の共有まで含めると運用が重くなる。

そこで本統合では、**リポジトリ内に第2の入口として CLI `rigol-muse` を追加**し、1 回の CLI 実行の中で「接続 → 操作 → 切断」までを完結させる。SCPI 方言・フェイルクローズ・read-back・安全分類・監査といった中核は MCP サーバーと同一の共通層（service / driver / transport / profiles / safety）をそのまま使うため、入口が増えても機器挙動の仕様は1つに保たれる。

## 2. アーキテクチャ

```
Muse ──(到達経路: SSH 等)──▶ 踏み台ホスト ──(LAN SCPI :5555 / USB)──▶ オシロスコープ
                                 │
                                 ├─ uv run rigol-muse ...（1実行 = 1セッション）
                                 │    ├─ cli_dispatch.py : Tool 対応表（共通層へ委譲）
                                 │    └─ muse_cli.py     : 複合コマンド・承認判定・flock・全体タイムアウト
                                 ├─ 成果物（スクリーンショット / 設定ファイル）
                                 └─ 監査ログ（~/.local/state/rigol-oscilloscope-mcp/audit.jsonl）
```

- CLI の結果は **stdout に JSON 1 つだけ**。ログ・ヘルプ本文は stderr に出す（機械可読性の契約）
- 終了コードは **0 = 成功 / 2 = 承認不足（`APPROVAL_REQUIRED`、機器へ送信ゼロ）/ 1 = その他の失敗**
- 失敗時は `{"error": true, "code", "message", "detail"}` の形で MCP と同じ機械可読エラーを返す
- 設定（アドレス・ポート・保存先など）は MCP サーバーと共通の config（環境変数 `RIGOL_MCP_*` / TOML）をそのまま使う

## 3. 前提条件

踏み台ホスト側:

- Linux（flock と SIGALRM を使うため。CLI 本体は Python）
- 機器と同一 LAN にあり、LAN SCPI ポート（既定 5555）へ到達できること（USB 接続でも可）
- Python 環境はリポジトリの `mise` + `uv` に従う
- Muse から踏み台へ到達する経路（SSH 等。具体的なネットワーク構成は環境ごとに異なるため本書の対象外）

Muse 側:

- 踏み台上でコマンドを実行し、stdout の JSON を解釈できる実行手段（カスタムコネクター等）
- 手順スキル `skills/muse-operation/`（§5）

## 4. セットアップ手順

### 4.1 踏み台への配置

```bash
git clone https://github.com/zinntikumugai/rigol-oscilloscope-mcp.git
cd rigol-oscilloscope-mcp
uv run rigol-muse --help   # 起動確認（ヘルプ本文は stderr、stdout は JSON）
```

`uvx --from git+https://github.com/zinntikumugai/rigol-oscilloscope-mcp rigol-muse ...` でも起動できる（タグ指定する場合は CLI を含む版以降を選ぶこと。v0.2.0 には CLI は含まれない）。

### 4.2 設定

接続先は会話で指示するのが基本だが、固定環境では config に寄せてもよい（MCP サーバーと共通）。

| 方法 | 例 |
|---|---|
| CLI 引数 | `rigol-muse --address 192.0.2.10 --port 5555 inspect` |
| 環境変数 | `RIGOL_MCP_ADDRESS` / `RIGOL_MCP_PORT` / `RIGOL_MCP_TRANSPORT` 等（README「設定（環境変数）」参照） |
| TOML | `RIGOL_MCP_CONFIG` でファイルを指定 |

スクリーンショット等の成果物の保存先は config の `screenshot_dir`（`RIGOL_MCP_SCREENSHOT_DIR` > `PWD` 環境変数 > 実行ディレクトリ）に従い、保存は許可ルート（allowed_dirs）の範囲内に制限される。Muse 側で成果物を表示する場合は、踏み台から必要なファイルだけを転送して提示する。

### 4.3 Muse 側の用意

1. スキル原稿 `skills/muse-operation/SKILL.md` を Muse 側のスキル置き場へコピーする。
   **コピーが正、リポジトリは原稿**。更新時はリポジトリ → コピーの一方向で反映する
2. 踏み台を叩く helper（コネクター）を用意する。役割は次の3つに限る:
   - 引数 JSON を一時ファイル / stdin で渡し、踏み台上で `rigol-muse` を実行する
     （引数をシェル文字列へ埋め込まない。CLI は `--args -` / `--set -` / `--modulation -` で stdin から読める）
   - stdout の JSON を解釈し、エラーコードを利用者向けの言葉に整形する
   - 成果物ファイルが必要な場合だけ踏み台から転送する
3. 認証情報は踏み台への到達経路（SSH 鍵等）の既存管理に任せ、API キー類を新規に作らない

## 5. 使い方

グローバルオプション（`--address` / `--transport` / `--port` / `--allow-restricted` / `--allow-dangerous` / `--timeout-s`）は**サブコマンドより前**に置く。後ろに置くと parse エラー（`INVALID_PARAMETER`）になる。

| コマンド | 内容 |
|---|---|
| `inspect [--sections a,b,...]` | identify + capabilities + get_state を1接続で（sections は channels,timebase,trigger,acquisition） |
| `measure --channel CH --measurements a,b [--channel-b CH] [--statistics]` | 測定項目の値（必要なら統計も） |
| `capture [--channel CH] [--max-points N] [--analyses stats,fft,...]` | スクリーンショット＋波形保存＋任意でホスト解析。`--no-screenshot` / `--no-waveform` で片方を省略可 |
| `setup --set <JSON\|-> [--no-restore-point]` | channel/timebase/trigger/acquisition の一括設定。既定で変更前に退避（save_setup）を作り、変更前後の state を返す |
| `acquire --action run\|stop\|single\|force_trigger [--wait-s S]` | 取り込み制御と取り込み状態の返却 |
| `afg [--waveform ...] [--frequency-hz ...] [--modulation <JSON\|->] [--arb-file ...] [--output on\|off]` | AFG の設定・状態確認・出力制御。`--output on` は DANGEROUS（§6）、`--output off` は安全方向 |
| `restore-point [--path ...]` | 現在の設定を設定ファイルとして踏み台に保存（復元は `call restore_setup`） |
| `call <tool名> --args <JSON\|->` | 汎用 dispatch。複合コマンドに無い Tool（デコード、Bode、LA、録画 等）もここから到達できる |

全体タイムアウトは既定 120 秒（`--timeout-s`）。`RIGOL_MCP_FAKE=1` を付けると実機の代わりに内蔵 FakeScope へ接続し、呼び出し形式の確認だけを実機なしで行える（この場合も接続先アドレスの解決自体は必要だが、`--address` フラグでなく環境変数 `RIGOL_MCP_ADDRESS` や設定ファイル（TOML）の `address` で与えてもよい）。

コマンドの選び方・報告の作法はスキル原稿（`skills/muse-operation/SKILL.md`）に寄せ、本書には複製しない。

## 6. 承認モデル（confirm トークンの置き換え）

元の confirm トークンは「LLM の誤操作・早とちり」を防ぐ仕組みであり、悪意あるホストへの防御ではない（README の信頼モデルと同じ）。Muse 経路ではこの目的を次の3点で等価に満たす。

1. **CLI 側の fail-closed**: RESTRICTED_WRITE / DANGEROUS_WRITE の操作は、専用フラグなしでは SCPI を1バイトも送らず終了コード 2 で拒否する。分類は `safety/classes.py` をそのまま使い、`configure_channel` の `impedance="50"` のような引数依存の格上げも共通層の判定で実効クラス化してから承認判定する。承認判定は引数検証・ロック取得・接続の**前**に行う（未承認の呼び出しには、引数の正しさではなく承認不足だけを返す）
2. **会話での明示承認**: Muse は対象操作・変更内容・現在値を提示してユーザーの明示承認を得てからでなければフラグを付けない。承認はチャットに残る
3. **監査**: 承認を経た実行は監査ログに残る（§7）

| クラス | 例 | Muse 経路での扱い |
|---|---|---|
| READ_ONLY | identify, get_state, measure, capture_waveform, screenshot, analyze | 承認不要 |
| SAFE_WRITE | configure_channel（50Ω以外）, configure_timebase/trigger, run/stop/single, configure_decode/math/cursor 等 | 承認不要。実行後に requested/applied と変更後 state を報告する |
| RESTRICTED_WRITE | impedance="50", autoset, restore_setup, set_device_clock | 明示承認後に `--allow-restricted` を付けて実行 |
| DANGEROUS_WRITE | enable_afg, run_bode_plot | 明示承認 + 操作内容の復唱確認後に `--allow-dangerous` を付けて実行 |

補足:

- フラグは**その実行にだけ**効く。config や環境変数では与えられない。`--allow-restricted` で DANGEROUS は開かない（クラスごとに独立）
- 承認がある場合、共通層の confirm トークンは CLI プロセス内で発行 → 消費まで完結する（トークンはプロセス外へ出ない。引数スナップショットへの束縛もそのまま効く）
- **`raw_scpi` は CLI では恒久的に無効**。フラグを付けても `permanently_disabled: true` で拒否される（MCP 側でも既定無効。本経路で生 SCPI を解禁しない）
- 安全方向の操作（AFG 出力 OFF、stop、stop_bode_plot 等）は SAFE_WRITE のままで、承認でブロックしない

## 7. 監査

監査ログは MCP サーバーと同一の JSONL（`~/.local/state/rigol-oscilloscope-mcp/audit.jsonl`、`XDG_STATE_HOME` に従う）を使う。CLI 経由のレコードには detail に `via: "muse-cli"` が付き、承認フラグを使った実行では `allow_restricted` / `allow_dangerous` の使用事実も記録される。「Muse 経由で何をしたか」はこのログで追える。

## 8. 直列化と同時アクセス

- 機器は単一セッション前提のため、CLI は実行全体（接続 → 切断）を踏み台上のロックファイル（既定 `~/.local/state/rigol-oscilloscope-mcp/rigol-muse.lock`、環境変数 `RIGOL_MUSE_LOCK_FILE` で変更可）への `flock` で直列化する
- ロックが取れなければ**待たずに** `SCOPE_BUSY`（終了コード 1）で即座に返す。黙ってキューに溜めない
- **このロックが防ぐのは `rigol-muse` 同士の競合だけ**である。stdio MCP サーバーはロックに参加しないため、**Muse 経由の操作中は手元の MCP サーバーから同じ機器を操作しない**ことを運用ルールとする

## 9. 制限事項

- **複数台の同時操作は不可**（共通層の単一接続の前提を継承）
- **`single` 待機中の割り込みは不可**。1 実行 = 1 接続のため、待機中に別コマンドを実行しても別接続になり割り込めない。待機は `--wait-s`（最大 60 秒）と全体タイムアウトの範囲で完結させる。割り込みたければ機器側で操作する
- **capture の解析は別アクイジションになり得る**。`--analyses` の解析は波形を取り直して行うため、連続取り込み中は保存した波形と解析対象がずれる場合がある。揃えたい場合は先に取得を止める
- **CLI 経路の実機検証は未実施**。PR-1〜PR-4 時点の検証は FakeScope（単体テスト）と CI のみで、実機（MHO98）での読み取り・書き込み検証は別途、立会いのうえで行う計画（検証記録は `docs/verification/` の流儀で追加する）
- 踏み台ホストが落ちている / 到達経路が切れている場合は、機器に問題がなくても操作できない

## 10. トラブルシューティング

| 症状 | 見立てと対応 |
|---|---|
| 終了コード 2 / `APPROVAL_REQUIRED` | 承認不足。何も送信されていない。§6 の承認フローで再実行する |
| `SCOPE_BUSY` | 同じ踏み台で別の CLI 実行が走っている（既定のロックはホスト全体で1つのため、別の機器を操作している実行でも起こり得る）。少し待って再実行する |
| `DEVICE_NOT_FOUND` | 踏み台から機器へ接続できない。アドレス、機器の電源、LAN、SCPI ポート（既定 5555）を確認する |
| `TIMEOUT`（全体） | 実行が `--timeout-s` を超過。disconnect は試行される。機器の状態は `inspect` で再確認してから次を決める |
| `INVALID_PARAMETER` / "command line parse failed" | 引数不正、またはグローバルオプションをサブコマンドの後ろに置いている（§5）。値の検証エラーは接続前に返る |
| `UNSUPPORTED_FEATURE` | その機種プロファイルでは未検証・未対応。送信ゼロで拒否されている正常な動作 |
| stdout が JSON でない | ログは stderr、結果は stdout の契約。ヘルプ表示時は stdout に `{"help": true, ...}` が返り、本文は stderr に出る |
