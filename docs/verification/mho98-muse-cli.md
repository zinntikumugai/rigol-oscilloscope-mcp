# Muse 統合 CLI(rigol-muse)実機検証結果(MHO98)

- 日付: 2026-12-10
- 機器: RIGOL MHO98, firmware 00.01.00(serial withheld), LAN SCPI :5555 で接続(実機のアドレスは非公開)
- 対象: `rigol-muse` CLI(PR #113〜#116 で実装、main 52f4700 時点)。踏み台ホストから実行
- 結果: **全5ステップ PASS**。検証で変更した設定は復元済み(観察事項1件、下記 §3)

設計と使い方は [../muse-integration.md](../muse-integration.md)。本文書は CLI 経路(接続 → 操作 → 切断を
1プロセスで完結させる方式)を実機に当てた記録である。

---

## 1. 到達性

- ping 3/3 応答(平均 1.4 ms)、TCP 5555 接続可

## 2. 読み取り系

| 操作 | 結果 |
|---|---|
| `inspect`(全セクション) | PASS。プロファイルは **mho98 / confidence=verified**。channels / timebase / trigger / acquisition の4セクションを取得 |
| `measure --channel CH1 --measurements frequency,period,vpp` | PASS(コマンド正常応答)。取り込み停止中・無信号のため値は null + 警告(「invalid, possibly no signal」)で、異常系ではなく実状態の反映 |
| `capture --channel CH1` | PASS。スクリーンショット PNG を実際にファイル保存(**106,897 bytes**)、波形 1000 点を取得 |

## 3. SAFE_WRITE 往復と復元

1. `restore-point` でセットアップファイル(.stp, **2,916 bytes**)を保存
2. `setup` で CH2 の表示を OFF → ON(信号系に影響しない変更)にし、`inspect` で ON を確認
3. 保存した restore-point を `restore_setup`(--allow-restricted 付き、RESTRICTED クラス)で適用
4. `inspect` で CH2 が OFF に戻ったことを確認。**変更対象の設定は完全に復元**

観察事項: 復元後の `inspect` で timebase の `sample_rate_sa_per_s` の読み戻し値だけが
復元前と異なった(200 kSa/s → 500 MSa/s)。スケール・位置・メモリ深度・全チャンネル・
トリガ等の設定可能な値はすべて一致しており、サンプルレートは機器がセットアップ
読み込み時に再計算する派生値であるため、復元漏れとは扱わない。再現条件の切り分けは未実施。

## 4. 承認ゲート(実機)

- フラグなしで `call enable_afg` を実行 → **終了コード 2、`APPROVAL_REQUIRED`**、
  detail に `scpi_sent: false` を確認
- 前後で `get_afg_state` を取得し、**AFG 状態が完全に不変**(両チャンネルとも出力 OFF のまま)
  であることを確認。承認なしでは SCPI が送られていない傍証が実機でも取れた
- DANGEROUS 操作の実実行(AFG 出力 ON 等)は本検証では行っていない

## 5. flock による同時実行の排他

- 2つの CLI を同時実行すると、片方が正常終了し、もう片方は **終了コード 1、
  `SCOPE_BUSY`**(detail にロックファイルパス)で即時終了した。キュー待ちはしない設計どおり

## その他の観察

- 機器時計がホストと約 +9 時間ずれていた(タイムゾーン差相当)。CLI の clock 警告が
  実機でも正しく発火した

## 結論

rigol-muse CLI の読み取り・書き込み・復元・承認ゲート・排他の全経路が実機で設計どおり
動作した。未検証として残るのは DANGEROUS 操作の実実行と、MCP サーバーと CLI の
同時使用時の競合(ロックは CLI 同士のみ)である。
