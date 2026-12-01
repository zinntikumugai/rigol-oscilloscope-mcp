# MCP Toolカタログ

**対象文書:** [Requirements.md](Requirements.md) 5章の詳細仕様
**操作クラス・確認フロー:** [Requirements.md](Requirements.md) 6章
**機種差の吸収:** [device-profiles.md](device-profiles.md)

## 0. 共通規約

### 0.1 命名

- Tool名は `[a-z0-9_]` のスネークケースとする。MCPクライアントのTool名制約(`[a-zA-Z0-9_-]`)により、旧文書の `scope.identify` のようなドット付き名は使用しない
- 引数・返却のキーは スネークケース + SI単位サフィックス(`scale_v_per_div`, `frequency_hz`, `rise_time_s` など)とする

### 0.2 単位

API境界はSI基本単位(V, s, Hz, Ω, Sa/s)。「500 mV」「20 us」等の接頭辞付き表現の変換はLLM側の責務とし、Toolは float を受け取る。

### 0.3 共通返却フィールド

- 設定系Tool(`configure_*` ほか書き込みを伴うもの)は `requested` と `applied`(read-back値)を両方返す
- 危険操作は `confirm_token` フロー(6章)に従い、初回呼び出しで `USER_CONFIRMATION_REQUIRED` を返す
- エラーは機械可読形式: `{ "code": "<ERROR_CODE>", "message": "...", "detail": {...} }`。コード一覧は [Requirements.md](Requirements.md) 7.4

### 0.4 操作クラス表記

各Toolに操作クラス(READ_ONLY / SAFE_WRITE / RESTRICTED_WRITE / DANGEROUS_WRITE)とPhase(導入フェーズ)を明記する。

---

## 1. 接続管理

### `connect` — SAFE_WRITE / Phase 1

デバイスへ接続する。会話でユーザーが指定した接続先を渡すことが基本の使い方。

引数:

| 名前 | 型 | 必須 | 説明 |
|---|---|---|---|
| `address` | string | – | IPアドレス/ホスト名、またはVISAリソース文字列。省略時は設定のデフォルト接続先を使用 |
| `transport` | `"lan"` \| `"usb"` | – | 省略時はaddressの形式から推定(IP形式→lan、`USB::`等のVISA形式→usb) |
| `port` | int | – | LAN時のSCPIポート。省略時はプロファイル既定(Rigolは5555) |

動作(接続シーケンス):

1. 既存接続があれば切断して置換(単一アクティブ接続)
2. トランスポートを開く(LAN raw socket / USB USBTMC via PyVISA)
3. エラーキューを空になるまでdrain
4. `*IDN?` で機器識別
5. 機種プロファイル解決([device-profiles.md](device-profiles.md) 1章)

返却: `scope_identify` と同一の識別情報(下記)。

エラー: `address` 省略かつデフォルト設定も無い場合は `INVALID_PARAMETER` とし、メッセージで「接続先(IPアドレス等)をユーザーに確認するように」とLLMを誘導する。接続失敗は `DEVICE_NOT_FOUND`。

### `disconnect` — SAFE_WRITE / Phase 1

現在の接続を閉じる。未接続でもエラーとしない(冪等)。

### `scope_identify` — READ_ONLY / Phase 1

機器識別と接続状態を返す。専用の接続状態Toolは設けず、本Toolに統合する。

返却例:

```json
{
  "connected": true,
  "address": "192.0.2.10",
  "transport": "lan",
  "manufacturer": "RIGOL TECHNOLOGIES",
  "model": "MHO98",
  "serial": "...",
  "firmware": "00.01.00",
  "profile": { "name": "mho98", "confidence": "verified" }
}
```

未接続時は `connected: false` と、接続には `connect` が必要である旨を返す(エラーにしない)。

### `get_capabilities` — READ_ONLY / Phase 1

接続機器の利用可能機能を返す。プロファイルのcapabilities([device-profiles.md](device-profiles.md) 2.1)と実機Queryの組み合わせ。`profile`(名前・信頼度)を含み、`generic` の場合は未検証機能が制限されることを明示する。

返却:

| フィールド | 型 | 説明 |
|---|---|---|
| `profile` | object | `name` / `confidence` |
| `capabilities` | object | プロファイルのcapabilitiesブロックそのまま |
| `options` | object \| null | 導入済みライセンスオプション(意味的な名前 → `true` / `false`)。判定できなかった項目は `null` |
| `hardware` | object \| null | 機器自身の申告(issue #55): `analog_channels`(`:SYSTem:RAMount?` の実測ch数。プロファイル宣言値ではない。**状態取得やch検証にはまだ反映しない** — #24 で扱う)/ `autoset_available`(AUTO機能が有効かつロックされていない)。プロファイルの `hardware_info` 未宣言なら `null`(照会しない) |
| `clock` | object \| null | 機器時刻とホスト時刻の突き合わせ(issue #54。下記)。時計クエリを持たない機種では `null` |
| `unsupported_vendor` | bool | 製造者がRIGOLでない場合 `true` |

`clock` は `device_time`(機器の時計。タイムゾーンなしのISO 8601)/ `host_time`(ホストのローカル時刻。オフセット付き)/ `time_skew_s`(機器 − ホスト、秒)/ `warning`(ずれが10秒を超えたときの説明文。それ以外は `null`)。ずれが時差の単位(15分)の倍数から120秒以内なら、警告に「タイムゾーン設定の違いと思われる」旨と `+09:00` のようなオフセット、残りのドリフト秒数(小さくても必ず)が入る。**時計の設定はしない**(#10)。プロファイルの `system_clock` 宣言がゲートで、`:SYSTem:DATE?` → `:TIME?` → `:DATE?` の3クエリ(日付が途中で変わったら `:TIME?` を読み直す)。

`options` はプロファイルが `option_query` / `option_types` を宣言する機種でのみ得られ、**非対応機種では `null`**(照会自体を実機へ送らない。[device-profiles.md](device-profiles.md) 2.2)。実機MHO98では未ライセンス状態でも `afg_50mhz` / `memory_500mpts` が `true`(工場出荷標準)である点に注意([verification/mho98-unlicensed.md](verification/mho98-unlicensed.md))。オプションの照会結果は接続中キャッシュされる(ライセンス適用は再起動を伴うため、接続中に変化しない)。

---

## 2. 状態取得

### `get_state` — READ_ONLY / Phase 1

主要設定の一括取得。LLMが操作前に現在状態を把握するための主要Tool。

引数:

| 名前 | 型 | 必須 | 説明 |
|---|---|---|---|
| `sections` | string[] | – | 取得セクションの絞り込み: `channels` / `timebase` / `trigger` / `acquisition`。省略時は全セクション |

全取得は約42クエリ(MVP時点の実測は39クエリで1.3〜1.5秒)(負荷時はさらに増加)かかるため、目的が明確な場合は `sections` での絞り込みを推奨する(この旨をTool descriptionに記載する)。

### `get_channel` — READ_ONLY / Phase 1

引数: `channel`(`"CH1"`〜`"CH4"`)

返却: `enabled`, `scale_v_per_div`, `offset_v`, `coupling`, `impedance`, `probe_ratio`, `bandwidth_limit`


追加属性(`invert` / `vernier` / `units` / `label` / `label_display` / `bias_v` / `delay_calibration_s`。issue #67)は `get_channel`(1ch)にだけ載る。`get_state` には載せない(4ch分で28クエリ増えるため)。
### `get_timebase` — READ_ONLY / Phase 1

返却: `scale_s_per_div`, `position_s`, `sample_rate_sa_per_s`, `memory_depth`

### `get_trigger` — READ_ONLY / Phase 1

返却: `type`, `source`, `level_v`, `slope`, `sweep_mode`, `status`

### `get_acquisition_state` — READ_ONLY / Phase 1

返却: `running`(停止中以外は true)、`trigger_status`(`:TRIGger:STATus?` の生値)。
プロファイルが取得モードを宣言している機種(`acquire_types`)では `mode` / `averages` / `adc_bits` も載る(16章。未宣言の機種では設定クエリを1件も送らない)

---

## 3. 設定変更

### `configure_channel` — SAFE_WRITE(一部RESTRICTED_WRITE)/ Phase 2

引数(未指定項目は変更しない):

| 名前 | 型 | 説明 |
|---|---|---|
| `channel` | string | 必須。`"CH1"`〜`"CH4"` |
| `enabled` | bool | 表示ON/OFF |
| `scale_v_per_div` | float | 垂直感度 |
| `offset_v` | float | 垂直オフセット |
| `coupling` | `"DC"` \| `"AC"` \| `"GND"` | カップリング |
| `probe_ratio` | float | プローブ比(例: x10プローブ → 10) |
| `bandwidth_limit` | bool/string | 帯域制限 |
| `impedance` | `"1M"` \| `"50"` | 入力インピーダンス。**`"50"` はRESTRICTED_WRITE**(confirmトークン必須) |
| `invert` | bool | 波形の反転(`:INVert`。issue #67) |
| `vernier` | bool | 垂直感度の微調整(`:VERNier`) |
| `units` | `"volt"` \| `"ampere"` \| `"watt"` \| `"unknown"` | 表示単位(`:UNITs`)。電流プローブなら `"ampere"` にする。`measure` の振幅系の値はその単位になるが**キー名は `*_v` のまま**なので、`measure` は volt 以外のとき `units` と警告を返却に添える |
| `label` | string | チャンネルのラベル(`:LABel:CONTent`)。英数字と `_ . + -` のみ(送信前に検証) |
| `label_display` | bool | ラベルの表示(`:LABel:SHOW`) |
| `bias_v` | float | バイアス電圧(`:POSition`)。値域は垂直感度とインピーダンスで変わる(ガイド3.6.14) |
| `delay_calibration_s` | float | チャンネル間の遅延補正(デスキュー、`:TCALibrate`)。-100ns〜100ns(範囲外は送信前に `INVALID_PARAMETER`) |

追加属性(`invert` 以降)は基本項目の後に、表の順で送る。**検証は基本項目を書く前に済ませる**(不正な追加属性があれば基本項目も含め1コマンドも書かない)。プロファイル方言 `channel_units` が未宣言の機種では送信ゼロで `UNSUPPORTED_FEATURE`。

返却: `requested` / `applied`(read-back値)。機器はスケールを1-2-5にスナップするとは限らないため、LLMは `applied` を信頼する。

### `configure_timebase` — SAFE_WRITE / Phase 2

引数(未指定項目は変更しない。1つ以上必須):

| 名前 | 説明 |
|---|---|
| `scale_s_per_div` / `position_s` | 時間軸スケール / 水平位置 |
| `mode` | `"main"` / `"roll"`(issue #68)。**スケールより前に送る** — ROLL へ切り替えると時間軸が 50ms/div に書き換わり、MAIN へ戻しても戻らない(実機実測)。XY は `:TIMebase:MODE XY` がエラーなしで無視されるため扱わない |
| `vernier` | 水平スケールの微調整 |
| `href_mode` / `href_position` | 拡大・縮小の基準点(`center` / `left` / `right` / `trigger` / `user`)と、`user` のときの位置(-500〜500) |
| `auto_roll` | 50ms/div 以上で自動的に ROLL へ入るか(`:TIMebase:ROLL` は {0\|1}) |
| `delay_enabled` / `delay_scale_s` / `delay_offset_s` | 遅延掃引(ズーム)。送信順は 有効化 → スケール → オフセット |

- **V-6 決着(実機実測)**: 遅延掃引中でも `:WAVeform:DATA?` はズーム区間ではなく**メイン時間軸の全体**を返す(取り込み開始位置・点数・時間間隔がズーム前と同じ)。`capture_waveform` でズーム区間だけを読むことはできない
- 拡張項目は `get_timebase` にだけ載る(`get_state` には載せない)
- プロファイル方言 `timebase_modes`(ゲート)/ `timebase_href_modes`。未宣言なら拡張項目は送信ゼロで `UNSUPPORTED_FEATURE`

### `configure_trigger` — SAFE_WRITE / Phase 2(種別の拡張は Phase M5)

トリガは**いつ取り込むか**を決める。AIから見た価値は「波形を眺めて異常を探す」代わりに**機器のハードウェアに探させる**点にあるため、種別の選択がそのまま調査能力になる。詳細な種別一覧と設定キーは**15章**。

引数: `type`、`source`、`level_v`、`slope`、`sweep_mode`(`"auto"` / `"normal"` / `"single"`)、`holdoff_s`、`coupling`、`noise_reject`、`settings`(種別固有。15章)

- **`type` を省略すると「今アクティブなトリガ」へ書く。** `:TRIGger:MODE?` を1本先読みして書き込み先を決める(M2のカーソルで確立した原則)。**MVPの「常に `:TRIGger:MODE EDGE` を送る」挙動からは変わっている**
- `type` を指定した場合は `:TRIGger:MODE` を**先頭**に送ってから配下を書く
- **別の種別に属する `settings` キーは送信前に拒否**する(`INVALID_PARAMETER`、送信ゼロ)
- `source` / `level_v` / `slope` はサブツリーの項目キーと同名なので、`settings` へ入れても同じ結果になる(既存の呼び出しとの互換のため引数としても残している)

---

## 4. Acquisition

### `run` / `stop` / `single` — SAFE_WRITE / Phase 2

波形取り込みの開始 / 停止 / シングルショット。返却は `result` / `trigger_status`。

**`single` の `wait_s`(Phase M6・issue #53):** 指定すると `:TRIGger:STATus?` を0.1秒間隔でポーリングし、`STOP` を観測するか `wait_s` が尽きるまで待つ。返却に `completed`(STOP を観測したか)が加わる。時間切れはエラーにしない(`completed: false`)。値域は 0 < `wait_s` ≤ 60(送信前に検証)。**ポーリングの合間に眠る間は機器ロックを手放す**ので、待機中でも別の呼び出し(`stop` / `force_trigger` / 読み取り)が割り込める(SCPIの送受信自体は常にロック下で直列化)。待機中に `connect` / `disconnect` で接続が差し替わったら、古い接続で読み続けずに `DEVICE_DISCONNECTED` で打ち切る。待機中に別の取り込み操作(`run` / `stop` / `single` / `force_trigger` / `autoset`)が入ったら、その後の `STOP` は自分の取り込みの完了とは限らないので、待つのをやめて `interrupted: true` / `completed: false` を返す(`completed` は自分の取り込みが終わったときだけ true。`wait_s` 指定時は両方が必ず入る)。

- **`*OPC?` は完了待ちに使えない**(実機実測): `:SINGle` 直後、トリガ待ち(`WAIT`)のままでも即 `1` を返す。取り込みの完了は `STOP` の観測でしか分からない
- **`:SINGle` は掃引モードを `SINGle` に書き換える**(実機実測)。連続取り込みへ戻すときは `configure_trigger(sweep_mode=...)` + `run`

### `force_trigger` — SAFE_WRITE / Phase M6(issue #53)

`:TFORce`(ガイド3.1.5)。トリガ条件が満たされなくても1回取り込ませる。トリガ待ちで止まったシングルを終わらせる、チャンネルに何か映っているかを確かめる、といった用途。

- 実機実測: トリガ待ちのシングルへ送ると**約0.25秒で `STOP` へ遷移**する。直後の `trigger_status` はまだ `WAIT` のことがあるので、`wait_s`(`single` と同じ意味)で待つ
- 連続取り込み中は1フレーム余分に取り込むだけ(`STOP` にはならない)
- プロファイル方言 `force_trigger_command`(mho98: `:TFORce`)。未宣言なら送信ゼロで `UNSUPPORTED_FEATURE`

### `autoset` — RESTRICTED_WRITE / Phase 2

Auto Setupは利用者の設定を大きく上書きするため、confirmトークンによる承認を要求する。実行した場合は返却に「Auto Setupを実行し設定が変更された」ことを明記し、実行後の主要設定を併せて返す。

ニモニックは世代で分岐する(MHO900/DHO系: `:AUToset` / 旧世代: `:AUToscale`)ため、dialect `autoset_command` の宣言必須 — 未宣言の機種では送信せず `UNSUPPORTED_FEATURE`。経緯と実機プローブは [verification/mho98-autoset.md](verification/mho98-autoset.md)(かつての `:AUToscale` ハードコードはMHO900に存在しない未定義ヘッダだった)。


**AUTO機能の可否確認(issue #55):** 承認(confirmトークン)を消費した**後**、`:AUToset` を送る**前**に `:AUToset:ENAble?` / `:LOCK?` を読み、無効またはロック中なら実行せず `UNSUPPORTED_FEATURE` を返す(承認前は1コマンドも送らない不変条件を保つため、確認は承認後)。プロファイルの `hardware_info` 未宣言の機種では確認しない

### `configure_autoset` — SAFE_WRITE(issue #70)

autoset を**実行せずに**、実行したときの振る舞いだけを設定する(ガイド3.2.2-5)。autoset を呼ぶ前に設定しておくと、意図しない変更を防げる。

| 引数 | SCPI | 意味 |
|---|---|---|
| `peak_priority` | `:AUToset:PEAK` | オフセットの大きい信号でピーク・ピークを優先する |
| `enabled_channels_only` | `:AUToset:OPENch` | 表示中のchだけを調べる(false だと信号の無いchを autoset が OFF にする) |
| `overlay` | `:AUToset:OVERlap` | ch を重ねて表示する(false で上から順に並べる) |
| `keep_coupling` | `:AUToset:KEEPcoup` | カップリングを保つ(false だと DC に戻る) |

現在値は `get_capabilities` の `hardware.autoset_options`。capability `autoset_options`(mho98 のみ)。書き込みと読み戻しは実機で確認済み(autoset の実行は実機で禁止のまま)
---

## 5. 測定・データ取得

### `measure` — READ_ONLY / Phase 1

引数:

| 名前 | 型 | 説明 |
|---|---|---|
| `channel` | string | 必須。単一ソース項目のソース、2ソース項目のソースA |
| `measurements` | string[] | 必須。下表の意味的名(MHO98は**全41項目**) |
| `channel_b` | string | 2ソース項目(遅延・位相)のソースB。**それらを指定したときは必須**、それ以外では指定不可 |

測定項目(ガイド3.17.2 の `<item>` 41トークンに1対1で対応):

| 分類 | 項目 |
|---|---|
| 時間・周期 | `frequency` / `period` / `rise_time` / `fall_time` / `pulse_width_pos` / `pulse_width_neg` / `duty` / `duty_neg` / `time_at_vmax` / `time_at_vmin` |
| 振幅・電圧 | `vpp` / `vmax` / `vmin` / `vtop` / `vbase` / `vamp` / `vupper` / `vmid` / `vlower` / `vavg` / `rms` / `period_rms` / `ac_rms` / `overshoot` / `preshoot` |
| 面積・スルーレート | `area` / `period_area` / `slew_rate_pos` / `slew_rate_neg` |
| カウント | `pulses_pos` / `pulses_neg` / `edges_pos` / `edges_neg` |
| **位相・遅延(2ソース)** | `delay_rise_rise` / `delay_rise_fall` / `delay_fall_rise` / `delay_fall_fall` / `phase_rise_rise` / `phase_rise_fall` / `phase_fall_rise` / `phase_fall_fall` |

- 意味的測定名 → SCPIニモニックの変換はプロファイルの対応表で行う。プロファイルに無い項目は送信せず `UNSUPPORTED_FEATURE`(不正ニモニックはタイムアウト+キュー汚染のコストがあるため。[device-profiles.md](device-profiles.md) 4.2)。**41項目を宣言しているのは `mho98`(verified)のみ。DHO系は実機未検証のためガイド解読済みの10項目に留める**
- 返却キーはSI単位付き: `frequency_hz`, `vpp_v`, `rise_time_s`, `duty_ratio`(dutyは比率。MHO98実測 0.5002)、`area_vs`, `slew_rate_pos_v_per_s`, `pulses_pos_count`, `phase_rise_rise_deg` など
- **2ソース項目で `channel_b` を省略することは許さない。** ガイド3.17.2 の Remark によれば機器は省略時に「最後に選んだソース」(`:MEASure:SOURce` / `:SETup:PSA` / `:SETup:DSA`)を使うため、呼び出し側から結果が予測できなくなる。送信前に `INVALID_PARAMETER` で拒否する。逆に2ソース項目を1つも指定していないのに `channel_b` を渡した場合も拒否する(取り違えの検出)
- `channel_b` を使ったときだけ返却に `channel_b` が入る
- 可能な範囲で測定品質(`valid` / `overflow` / `no_signal` / `unstable` / `unknown`)を付与し、無効値を正常値としてLLMに解釈させない

### `clear_measurements` — SAFE_WRITE / Phase 4

画面のResultビューから**全測定項目を消す**(issue #16)。`measure` が使う `:MEASure:ITEM?`(クエリ形)は測定値を返すと同時に項目を有効化するため、測定のたびにResultビューへ項目が蓄積する — その掃除を担う。

- 引数なし・全消しのみ(ガイドに部分クリアの構文が存在しない)。返却は `{"result": "ok"}`(readback対象が無い。run/stopと同型)
- SAFE_WRITEの根拠: 表示のみの変更で取得条件(垂直・水平・トリガ)に触れず、再測定で完全に可逆
- ニモニックはファミリで分岐する(MHO900: `:MEASure:DELete` / DHO800・900系: `:MEASure:CLEar`。説明文は両ガイドで同一)ため、プロファイルdialect `measurement_clear` の宣言必須 — 未宣言の機種では送信せず `UNSUPPORTED_FEATURE`。実機検証: [verification/mho98-measure-clear.md](verification/mho98-measure-clear.md)(MHO98は両ニモニックを受理するが、ガイド記載の `DELete` を採用)

### `capture_waveform` — READ_ONLY / Phase 1

引数: `channel`(必須)、`max_points`(任意、既定/上限は設定による)、`format`(任意)

返却: サンプル配列(小規模時)またはファイル参照(大規模時)+ メタデータ(`sample_interval_s`, `time_origin_s`, 電圧変換係数, `channel`, `timestamp`。FFT演算のMATHトレースのみ時間軸のキーの代わりに `frequency_step_hz` / `frequency_start_hz` を返す。下記「MATHトレースの取得」)。巨大データはMCPレスポンスに直接格納せず、一時ファイルに保存してパスとメタデータを返す。電圧変換はプロファイルのプリアンブル規約(yorigin / yreference)に従いサーバー側で実施し、LLMには物理量(V)で返す。

注: 画面表示データは間引きされている(実測: 表示500 kSa/s vs 実サンプルレート5 MSa/s)。返却メタデータに実効サンプルレートを含める。

**MATHトレースの取得(Phase M1):** `channel` は `"CH1"`〜`"CH4"` に加えて `"MATH1"`〜`"MATH4"` を受理する(新しい引数は増やさない。11章の `configure_math` で設定したトレースをそのまま読む)。

- `:WAVeform:SOURce MATH<n>` を送る(ガイド3.28.1 の `{CHANnel1-4|MATH1-4}`)。**取得できるのは画面に表示されているデータ・`NORMal` モードのみ**(ガイド逐語。本サーバーは元から `:WAVeform:MODE NORMal` で読むため追加処理は無い)。**先にそのMATHトレースの表示をONにしておくこと**
- MATHソースのときだけ `:MATH<n>:OPERator?` を**1回**追加照会する。アナログチャンネルの取得経路には `:MATH` 系のコマンドを一切送らず、返却の形も従来と変わらない(後方互換)
- **演算子が `fft` のトレースは横軸が周波数**になる。この場合の返却は `x_unit: "Hz"` / `frequency_step_hz` / `frequency_start_hz` で、**時間軸前提のキー(`sample_interval_s` / `time_origin_s` / `effective_sample_rate_sa_per_s`)は返さない**(意味を持たないか、誤読を招くため)。`fft` 以外の演算子(および全アナログチャンネル)は従来どおり時間軸で、`x_unit` は付かない
- **FFTのx軸は実機検証で確定済み**(MHO98 / fw 00.01.00 / 2026-08-27 → [verification/mho98-math.md](verification/mho98-math.md) (c))。プリアンブルの xincrement は Hz/pt ではなく **GHz/pt** で、`frequency_step_hz` = xincrement × 1e9(表示範囲3通りで `点数 × 刻み = 表示終端周波数` が厳密に一致)。**xorigin は開始周波数ではなく時間軸の値が残る**ため、`frequency_start_hz` は `:MATH<n>:FFT:FREQuency:STARt?` から読む(FFT時のみ問い合わせ1本を追加。合計2本)。この関係は返却の `note` にも英語で記載している
- MATHチャンネル番号の検証は `math_channels` capability に委ね、未宣言の機種・範囲外の番号は**送信ゼロ**で `UNSUPPORTED_FEATURE` / `INVALID_PARAMETER`

### `analyze_waveform` — READ_ONLY / Phase 4

波形を取得し、**ホスト側(サーバー側)で**解析して要約数値だけを返す。機器の解析機能は使わない(未確認SCPIを送らない方針のため)。

引数:

| 名前 | 型 | 必須 | 説明 |
|---|---|---|---|
| `channel` | string | – | 既定 `"CH1"`。`capture_waveform` と同じく `"MATH1"`〜`"MATH4"` も受理する(下記のとおりFFT演算のトレースのみ拒否) |
| `analyses` | string[] | – | `"stats"` / `"fft"` / `"pulse"` / `"noise"` / `"thd"` / `"jitter"` の部分集合。省略時は `stats` と `fft` だけ(追加の4種は明示したときだけ計算。詳細は下記)。未知の名前は `INVALID_PARAMETER`(`detail.valid` に有効名) |
| `max_points` | int | – | `capture_waveform` と同一の意味(既定/上限は設定値。超過は丸めて `max_points_clamped: true`) |

返却:

| キー | 説明 |
|---|---|
| `channel` / `points` / `sample_interval_s` / `effective_sample_rate_sa_per_s` / `note` | `capture_waveform` と同じメタデータ |
| `stats` | `min_v`, `max_v`, `mean_v`, `rms_v`, `std_v`(母標準偏差), `vpp_v` |
| `fft` | `dominant_frequency_hz`(ピーク無しなら `null`), `frequency_resolution_hz`, `window`(`"hann"`), `peaks`(最大5本。`frequency_hz` / `amplitude_v` を振幅降順) |

**サンプル配列は返さない。** 生データが必要なときは `capture_waveform` を使う(解析結果に巨大配列を混ぜてトークンを浪費しないための分業)。

FFTの実装:

- Hann窓 → 2の冪へゼロパディング → radix-2 FFT(stdlibのみ。追加依存なし)
- 振幅はコヒーレントゲイン(0.5)補正と単側スペクトルの×2を適用済み
- 直流はピーク探索から除外し、窓掛け前に平均を引く(1レコードに数周期しか無い波形で直流の窓漏れが信号ビンを覆うのを防ぐ)

**MATHトレースの解析(Phase M1):** 非FFTのMATHトレース(加減乗除・微積分・フィルタ等)は通常どおり解析できる。**演算子が `fft` のMATHトレースは波形を取得する前に `INVALID_PARAMETER` で拒否する** — 横軸が既に周波数であり、時間軸前提の統計もホスト側FFTも意味を持たないため。機上のピーク表が要るなら `get_math_state`(11章)、スペクトルの点列が要るなら `capture_waveform` を使う(エラーメッセージでも両者を案内する)。判定は `capture_waveform` と同じ `:MATH<n>:OPERator?` 1回の照会で行い、アナログチャンネルには何も送らない。

注(周波数確度): ゼロパディングでビン間隔は細かくなるが、**真の分解能は `frequency_resolution_hz` = 1 /(点数 × `sample_interval_s`)が上限**。返り値の桁をそれ以上に信用しない。画面データが間引きされている場合は `sample_interval_s` 自体が実サンプルレートより粗い。周波数・周期の高確度な値が要るときは機器のカウンタを使う `measure` を優先する。


**解析の追加(issue #73)**: `analyses` に `pulse` / `noise` / `thd` / `jitter` を指定できる。**省略時は従来どおり `stats` / `fft` だけ**を計算する(既存の返却を変えないため)。いずれもホスト側の純関数で、機器へは何も送らない。

| 解析 | 返却 | 求め方・注意 |
|---|---|---|
| `pulse` | `top_v` / `base_v` / `amplitude_v` / `overshoot_percent` / `undershoot_percent` | トップとベースはヒストグラム(256ビン)の、2つの平坦部: 最も多いビンと、そこから全振れ幅の5%以上離れたビンの中で最も多いビン(デューティの小さいパルスでも分けられ、数の少ないスパイクは値が大きくても選ばれない)。アンダーシュートはベースより下へのはみ出しで、記録のどこで起きたか(立ち上がり前か立ち下がり後か)は区別しない。平坦な信号では `null` と `warning` |
| `noise` | `noise_rms_v` / `method` | 隣接サンプルの差の中央絶対偏差 × 1.4826 / √2(白色雑音の σ)。まばらなエッジには引っ張られない。エッジが記録の大半を占める速い信号では過大に出る |
| `thd` | `fundamental_hz` / `fundamental_v` / `thd_percent` / `harmonics`(2〜10次) | Hann窓のスペクトルで、各トーンの振幅は周囲±3ビンの電力の和から求める(ビン中央からのずれに強い)。記録は2のべき乗へ0詰めして変換し、0詰めの倍率(変換長 / 記録長)で電力とトーンの幅を補正する(補正しないと長さが2のべき乗でない記録で振幅が過大に出る)。周期数の判定も記録長で数える。**記録に約12周期以上入っていないと計算しない**(トーンが重なって基本波を高調波と数えるため。実機で 2周期のとき THD 183% と誤って出たのを受けて追加) |
| `jitter` | `cycles` / `threshold_v` / `period_mean_s` / `period_jitter_rms_s` / `period_jitter_pk_pk_s` / `cycle_to_cycle_jitter_rms_s` | しきい値は `pulse` と同じ2つの平坦部の中点(スパイクでずれない)。振幅の10%のヒステリシスで立ち上がりを1回ずつ数え(しきい値付近の雑音で余計に数えない)、交差時刻を線形補間で求める。立ち上がりが3つ未満なら `null` と `warning`(`threshold_v` は常に返す) |

リンギングは定義が一つに決まらないため見送った。
### `capture_screenshot` — READ_ONLY / Phase 1

現在の画面を画像として取得し、ファイル保存と画像返却を行う。

引数:

| 名前 | 型 | 必須 | 説明 |
|---|---|---|---|
| `path` | string | – | 保存先。ディレクトリまたはファイルパス。省略時は設定のデフォルトディレクトリ + タイムスタンプ名(`scope_YYYYmmdd_HHMMSS_mmm.png`。`mmm` はミリ秒3桁で、同一秒内の連続撮影でも上書きしない)。**相対パスはデフォルトディレクトリを基準**に解決する(プロセスのカレントディレクトリ基準ではない)。デフォルトディレクトリの既定はサーバーを起動した実行ディレクトリ(`PWD` 環境変数。無効時はプロセスのカレントディレクトリ)で、`RIGOL_MCP_SCREENSHOT_DIR` で明示指定できる |
| `format` | `"png"` \| `"jpg"` \| `"jpeg"` \| `"bmp"` \| `"webp"` | – | 省略時は `path` の拡張子から推定。拡張子も無ければ png |
| `return_image` | bool | – | 既定 true。MCP image content として画像も返す(LLM Visionでの波形確認用)。トークン節約時は false |

動作:

1. プロファイルのスクリーンショットコマンド(MHO98: `:DISPlay:DATA?` → PNG 約97KB)で画像取得
2. `path` を `~` 展開・(相対ならデフォルトディレクトリ基準で)正規化し、許可ルート([Requirements.md](Requirements.md) 9章 = 明示指定 + デフォルト保存先 + 一時ディレクトリ)内であることを検証。外なら `INVALID_PARAMETER`(`detail.hint` で `RIGOL_MCP_ALLOWED_DIRS` を案内)
3. 指定形式へ変換(Pillow)して保存。機器返却形式と同一ならそのまま保存
4. 撮影の直後に機器時刻を読み、ホスト時刻と比べる(`clock`。`get_capabilities` と同じ形。issue #54)
5. 返却: 保存した絶対パス、形式、サイズ、`clock`、(`return_image=true` なら)画像本体

画面には機器の時計が写る。`clock.warning` が付いていたら、**画面上の時刻を証拠として使う前に利用者へ伝える**(Tool descriptionで指示している)。

用途は波形形状・トリガ状態・画面異常の目視確認とLLM Vision解析。**数値はスクリーンショットのOCRではなく `measure` の結果を優先する**。

---

## 6. プロトコルデコード(Phase 4)

### `configure_decode` — SAFE_WRITE / Phase 4

シリアルプロトコルデコードのバス(`:BUS1`〜`:BUS4`)を設定する。**表示・解析層のみを変える**操作で、取り込み設定(垂直軸・水平軸・トリガ)にも出力にも触れず完全に可逆なため、`configure_channel` より侵襲性が低い SAFE_WRITE とする(confirmトークン不要)。

引数(未指定項目は変更しない):

| 名前 | 型 | 説明 |
|---|---|---|
| `protocol` | string | 必須。`uart` / `i2c` / `spi` / `can` / `lin` / `parallel` |
| `bus` | int | デコードバス番号。既定 1(MHO98は1〜4) |
| `enabled` | bool | バス表示のON/OFF(`:BUS<n>:DISPlay`) |
| `event_table` | bool | イベントテーブル表示(`:BUS<n>:EVENt`)。**有効化にはバス表示ONが先に必要**なため、`enabled=true` と同時に指定する |
| `data_format` | string | `hex` / `ascii` / `dec` / `bin` |
| `settings` | object | プロトコル別の設定(下表)。ソース値は `"CH1"`〜`"CH4"` / `"D0"`〜`"D15"` / `"off"` |

`settings` のキー(全て任意。単位付きキーはSI基本単位):

| プロトコル | キー |
|---|---|
| `uart` | `tx_source`, `rx_source`, `baud_bps`(1〜20000000), `data_bits`(5/6/7/8/9), `parity`(none/odd/even), `stop_bits`(1/1.5/2), `endian`(msb/lsb), `polarity`(positive/negative), `tx_threshold_v`, `rx_threshold_v` |
| `i2c` | `scl_source`, `sda_source`, `swap_sda_scl`, `address_bits`(7/8/10), `scl_threshold_v`, `sda_threshold_v` |
| `spi` | `clk_source`, `clk_slope`(rising/falling), `mosi_source`, `miso_source`, `cs_source`, `cs_polarity`(high/low), `frame_mode`(cs/timeout), `timeout_s`(8e-9〜10), `data_bits`(4〜32), `endian`, `polarity`(high/low), `clk_threshold_v`, `mosi_threshold_v`, `miso_threshold_v`, `cs_threshold_v` |
| `can` | `source`, `signal_type`(tx/rx/canh/canl/differential), `baud_bps`(10000〜5000000), `sample_point_percent`(10〜90), `threshold_v`。**CAN-FD オプションが導入済みなら** `fd_baud_bps`(1000000〜10000000、データフェーズ)/ `fd_sample_point_percent`(10〜90)も扱う(issue #69。未導入なら送信前に `UNSUPPORTED_FEATURE`)。FD 項目はオプションの照会が要るので、**FD のキーを渡した呼び出しのときだけ**読み書きする |
| `i2s`(Audio オプション) | `clock_source` / `data_source` / `ws_source`、`alignment`(i2s/left/right)、`clock_slope`(rising/falling)、`word_bits` / `receive_bits`(4〜32)、`ws_low`(left/right)、`endian`、`polarity`、`clock_threshold_v` / `data_threshold_v` / `ws_threshold_v` |
| `flexray`(FlexRay オプション) | `source`、`baud_bps`(2500000/5000000/10000000)、`sample_point_percent`(10〜90)、`signal_type`(bp/bm/rt)、`channel`(a/b)、`threshold_v` |
| `m1553`(Aero オプション) | `source`、`threshold_v` |
| `lin` | `source`, `baud_bps`(2400〜20000000), `parity_enabled`, `standard`(v1x/v2x/mixed), `threshold_v` |
| `parallel` | `clk_source`, `clk_slope`, `bus`(`d7_d0` / `d15_d8` / `d15_d0` / `d0_d7` / `d8_d15` / `d0_d15` / `ch1`〜`ch4` / `user`), `bus_width`(1〜16), `bit_sources`(添字=ビット番号のリスト), `endian`, `polarity`。**ビットの重みは `bus` と `endian` の組み合わせ**(実機実測): `endian="msb"` なら後に書かれたchがMSB(`d8_d15` + `msb` = D15がMSB)、`lsb` なら先に書かれたchがMSB(`d15_d8` + `lsb` = D15がMSB) |

動作・規範:

- **送信順は固定**: `:MODE` → `:FORMat` → プロトコル別設定 → ビット別ソース → `:DISPlay` → `:EVENt`。各項目は set → エラーキュー確認 → read-back(0.3節)。プロトコル別設定の順は**呼び出し側のキー順ではなく上表の並び**(前提が後の項目より先に届くことを保証する)
- **パラレルの `bus_width` / `bit_sources` は `bus` が `user` のときだけ機器が受理する**(ガイド3.4.10.4〜3.4.10.6 の Remark、実測は [verification/mho98-phase4.md](verification/mho98-phase4.md) 5章)。送信順で `bus` が先に届くので `{"bus": "user", "bus_width": 4, "bit_sources": [...]}` は**1回の呼び出しで通る**。**この結合はホスト側では検証しない** — 機器が `-200` を積んで自己申告する経路に任せる(既定方針)
- `bit_sources` は `"CH1"`〜`"CH4"` / `"D0"`〜`"D15"` を**ビット0から順に**並べたリスト。長さが `bus_width`(同時指定なら要求値、無ければ現在値)を超える指定は送信前に `INVALID_PARAMETER`。機器には一括の割り当ても一括の問い合わせも無いため、`:BITX <i>` でビットを選び直しながら `:SOURce` を1本ずつ送る。**読み取りも同じ走査が要る**が、既定の読み取りは**書き込みを一切行わない**ため `bit_sources` を返さない。`configure_decode` は `changed` の判定に必要なので前後スナップショットでのみこの走査を要求し、そのとき `bus` が `user` のバスに限り `:BITX` を書きながら読む(選択中ビットは読み終わりに元へ戻す)
- **検証は全て送信前**に行う(不正な列挙値・範囲外は1コマンドも送らずに `INVALID_PARAMETER`。実機は不正トークン1発でSCPIサーバーが沈黙するため)。他プロトコルのキーを混ぜた場合は `detail.allowed` にそのプロトコルの許容キーを返す
- `uart` の `tx_source`/`rx_source`、`spi` の `mosi_source`/`miso_source` を**両方 `off` にはできない**(デコード対象が無くなる)
- 対応プロトコルは機種プロファイルの `decode_protocols` が持つ([device-profiles.md](device-profiles.md) 2.2)。**オプション必須のプロトコル(I2S / FlexRay / MIL-STD-1553。issue #74)は、ライセンスが導入済みのときだけ使える**(未導入なら送信前に `UNSUPPORTED_FEATURE`。プロファイルの `decode_option_protocols` で宣言)。CAN-FD は CAN の追加設定として扱う
- 返却: `bus` / `requested` / `applied`(read-back値)/ `changed`

### `get_decode_result` — READ_ONLY / Phase 4

デコード結果(イベントテーブル)を `:BUS<n>:DATA?` から読む。**書き込みを一切行わない**(取り込みの停止もしない)。

引数:

| 名前 | 型 | 説明 |
|---|---|---|
| `bus` | int | デコードバス番号。既定 1 |
| `max_events` | int | 返すイベント数の上限(ホスト側で切り詰め)。未指定なら全件 |

返却:

| キー | 説明 |
|---|---|
| `bus` | バス番号 |
| `protocol` | `:BUS<n>:MODE?` 由来の意味的プロトコル名(未対応プロトコルは生の名前を小文字化) |
| `columns` | 列名。**プロトコル・機種依存**(実機MHO98のRS232は `["time_s", "tx_rx", "data", "error"]`) |
| `events` | 行(列名 → 値)。`time_s` のみ秒のfloat、他は文字列(表記は `data_format` に従う) |
| `event_count` | 切り詰め**前**の総件数 |
| `truncated` | `max_events` で切り詰めたか |
| `warnings` | 自然文の警告(下記) |

動作・規範:

- **機器がイベントテーブルを返さないことがある**(実機実測、issue #92): RS232 の `:BUS<n>:DATA?` は、何も返さず `-200` を積むことがある(SPI / CAN では起きない)。返るかどうかは**ボーレートと時間軸の組み合わせでほぼ決まる**(115200ボーで 150µs/div と 200µs/div はほぼ返らず、120µs / 180µs/div は返る。9600ボーでは試した中で 2ms/div だけが返った。サンプルレート・メモリ深さ・トリガ位置・ペイロード・表示形式・RUN/STOP は無関係)。照会の後ろに `*OPC?` を付けて応答の有無を判別し、返らなければ待たずに `SCPI_ERROR`(`detail.errors` に機器のエラー)を返す。**接続は保たれる**。読み直してもほとんど変わらないので、別の時間軸を試す

- **前提は `configure_decode(enabled=true, event_table=true)`**。どちらかがOFFのバスでは `:DATA?` を**送らず**、`configure_decode(bus=N, ...)` を促す警告付きで空の結果を返す(OFF時の `:DATA?` の実機挙動が未確認のため送らない)
- **取り込み中は警告を出すだけで停止しない**(read-onlyを崩さない)。安定した表が要るなら先に `stop` を呼ぶ。ガイドが停止を要求するのは `:BUS<n>:EEXPort` で、`:DATA?` については記載がない
- 応答はTMCブロックで、中身は「デコード種別トークン / ヘッダ行 / 行...」の改行区切りCSV。**列構成はガイドに記載が無く**、実装はヘッダ行が与える列をそのまま採用する(スキーマを持たない)。列名は小文字snake_case化のみ行い(`Tx/Rx` → `tx_rx`)、`Time` だけ `time_s` として秒へ変換する(`-2.47us` のような工学表記)
- 行が0件(信号なし)でも正常に `events: []` を返す(実機実測)
- クエリ後にエラーキューを確認する(値が返ってもエラーが積まれる実機挙動、[verification/mho98-unlicensed.md](verification/mho98-unlicensed.md) 4章)
- 列構成の実機観測は [verification/mho98-phase4.md](verification/mho98-phase4.md) に記録する(RS232のヘッダは実測済み。他プロトコルは未観測)

---

## 7. 信号発生(AFG)(Phase 4)

内蔵の任意波形/ファンクションジェネレータ(`:SOURce<n>`。MHO900は2ch)を扱う。実測根拠は [verification/mho98-afg.md](verification/mho98-afg.md)。

**設定(`configure_afg`)と出力制御(`enable_afg` / `disable_afg`)は別Toolに分けている。** `configure_afg` / `get_afg_state` は出力状態(`:SOURce<n>:OUTPut:STATe`)を**変更しない**(`get_afg_state` は読み取りのみ行う)。設定変更だけでは信号が外部の被測定回路へ出ない(= SAFE_WRITE で足りる)。**実際に信号を外へ出すのは `enable_afg` だけ**で、これのみ DANGEROUS_WRITE(confirmトークン必須)。

### `configure_afg` — SAFE_WRITE / Phase 4

引数(未指定項目は変更しない。1項目も指定しなければ `INVALID_PARAMETER`):

| 名前 | 型 | 説明 |
|---|---|---|
| `channel` | int | 信号発生チャンネル。既定 1(MHO98は1〜2。**範囲外は送信前に拒否**) |
| `waveform` | string | `sine` / `square` / `ramp` / `noise` / `dc` / `arb` / `exp_rise` / `exp_fall` / `ecg` / `gaussian` / `lorentz` / `haversine` / `sinc` |
| `frequency_hz` | float | 周波数(Hz)。> 0 |
| `amplitude_vpp` | float | 振幅(**Vpp = peak-to-peak**)。> 0 |
| `offset_v` | float | DCオフセット(V) |
| `phase_deg` | float | 位相(度)。0〜360 |
| `duty_percent` | float | 方形波のデューティ比(%)。1〜99 |
| `symmetry_percent` | float | ランプ波の対称性(%)。0〜100 |
| `impedance` | `"highz"` \| `"50"` | **信号発生器側の出力インピーダンス設定**(振幅がどの負荷を前提とするか)。`configure_channel` のオシロ**入力**インピーダンスとは無関係 |
| `arb_file` | string | 機器内蔵ストレージの**既存**ARBファイルを選択する(`C:/...` ローカル / `D:/...` USB。拡張子必須、空白・制御文字禁止)。`:SOURce<n>:LOAD:ARBitrary`(ガイド3.25.3) |
| `modulation` | object | 変調設定。下表参照(ガイド3.25.15-25) |

`modulation` のキー(いずれも省略可。1項目も無ければ他の項目と合わせて全体で1項目も無いのと同じ扱い):

| キー | 型 | 説明 |
|---|---|---|
| `enabled` | bool | 変調ON/OFF(`:MOD:STATe`)。**有効化はパラメータより先、無効化は最後**(下記quirk) |
| `type` | `"am"` \| `"fm"` \| `"pm"` | 変調タイプ(`:MOD:TYPe`) |
| `am_depth_percent` | float | AM深さ(%)。0〜120(`:MOD:AM:DEPTh`) |
| `fm_deviation_hz` | float | FM偏移(Hz)。> 0(`:MOD:FM:DEViation`。上限は搬送波依存のためハードコードしない) |
| `pm_deviation_deg` | float | PM偏移(度)。0〜360(`:MOD:PM:DEViation`) |
| `frequency_hz` | float | **変調周波数**(搬送波の`frequency_hz`とは別物)。2 mHz〜1 MHz目安、> 0のみ検証 |
| `waveform` | string | 変調波形。`sine` / `square` / `triangle` / `upramp` / `dnramp` / `noise` |

返却: `channel` / `requested` / `applied`(read-back値。`modulation` を指定した場合は `applied["modulation"]` にネストして返る)/ `changed`。

動作・規範:

- **送信順は固定**: `:FUNCtion` → (`arb_file` があれば `:LOAD:ARBitrary`) → `:IMPedance` → `:FREQuency` → `:VOLTage:AMPLitude` → `:VOLTage:OFFSet` → `:PHASe` → `:FUNCtion:SQUare:DUTY` → `:FUNCtion:RAMP:SYMMetry` → (`modulation` があれば変調ブロック)。インピーダンスと周波数が振幅の、振幅がオフセットの許容範囲を決めるため、**範囲の広い側から順に**送る(ガイド3.25)。`arb_file` は `waveform="arb"` と同じ呼び出しで使えるよう `:FUNCtion` の直後・周波数/振幅より前に送る。各項目は set → エラーキュー確認 → read-back(0.3節)
- **変調ブロックの送信順(実機quirk対応)**: 実機は **`MOD:STATe` OFF中の変調パラメータ書き込みをエラーなしで無視する**(2026-08-27実測、表示OFFチャンネルへの書き込み無視と同族 → [verification/mho98-afg.md](verification/mho98-afg.md) 6章)。このため有効化時は `TYPe` → `STATe ON` → パラメータの順、無効化時はパラメータ → `STATe OFF`(最後)。パラメータのみ指定で変調がOFFの場合は送信前に `INVALID_PARAMETER` を返し `enabled=true` の併用を促す(`MOD:STATe ON` にしても出力自体はONにならないことを実測確認済み)
- **`frequency_hz` / `waveform` のルーティング**: 変調の配下(`:MOD:<TYPE>:INTernal:*`)は「今回の呼び出しで指定した `type`」、無ければ「機器の現在の `:MOD:TYPe?`」へ送る。後者は**1回だけ**問い合わせる(検証が全て通った後、送信の直前)
- **検証は全て送信前**(1項目でも不正なら1コマンドも送らない)。特にチャンネル番号: 実機は `:SOURce3` の**1発でSCPIサーバー全体が沈黙する**(空行付き再接続で復旧)ため、`afg_channels` による範囲検証は必須
- **範囲外の振幅はサイレントにクランプされる**(HighZ上限20 Vppに対し `50` を送ると `20` になり、**エラーキューには何も積まれない**)。実測で確認した唯一の検出手段が `applied` との突合であり、Tool descriptionでもLLMに `applied` を見るよう明示する
- **周波数・振幅の上限はハードコードしない**(オプション AFG50/AFG100 と出力インピーダンスに依存する)。下限(> 0)のみ検証し、上限は機器のクランプに委ねて `applied` で見せる
- 波形依存パラメータ(デューティ・対称性)は**現在の波形に関わらず**保存され、書き込みもエラーにならない(実測)。クライアント側での波形連動チェックは行わない
- DC / NOISe 中の周波数書き込みは機器が `-200` で明示拒否する(沈黙しない)。クライアント側でゲートせず、set後のエラーキュー確認でそのまま拾う
- 対応機種はプロファイルの `afg_prefix` / `afg_waveforms` / `afg_impedances` が持つ([device-profiles.md](device-profiles.md) 2.2)。変調は追加で `afg_mod_types` / `afg_mod_waveforms` を要求する。**未宣言の機種は送信前に `UNSUPPORTED_FEATURE`** — DHO800/900の番号なし `:SOURce`(DGモジュール)は別方言なので意図的に宣言していない
- **`arb_file` はARBファイルの選択のみ**: 機器内蔵ストレージに既にあるファイルのパスを`:LOAD:ARBitrary`へ指定するだけで、**ファイルの作成・転送・削除は一切行わない**(Requirements.md 3.4)

### `get_afg_state` — READ_ONLY / Phase 4

信号発生の現在設定と**出力状態**を返す。読むだけで出力状態は変えない。

引数: `channel`(int、任意)。省略時は全チャンネル。

返却: `channel` 指定時は1チャンネル分をフラットに返す(`channel`, `output`, `waveform`, `impedance`, `frequency_hz`, `amplitude_vpp`, `offset_v`, `phase_deg`, `duty_percent`, `symmetry_percent`, `modulation`)。省略時は `{"channels": {"1": {...}, "2": {...}}}`(キーはチャンネル番号の文字列)。

`output` は現在出力がONかどうかの bool。`modulation` は現在**有効なtype配下のみ**を返す(`enabled`, `type`, その type の深さ/偏移キー, `frequency_hz`, `waveform`)。1チャンネルあたり14クエリ(基本9 + 変調5)。

### `enable_afg` — DANGEROUS_WRITE / Phase 4

信号発生の出力をONにする。**本Toolだけが実際に信号を外へ出す**(Requirements.md 6.1 の DANGEROUS_WRITE の代表例)。

引数: `channel`(int、既定 1)、`confirm_token`(string、任意)。

返却: `result: "ok"` / `channel` / `state`(切替後の全設定。`get_afg_state` と同じ形)。

動作・規範:

- **確認フローは2段階**(Requirements.md 6.2、`autoset` と同じ実装): 1段目は `confirm_token` 無しで呼ばれ、**機器へ書き込みを1つも送らずに**(現在設定の読み取りのみ)`USER_CONFIRMATION_REQUIRED` を返す(`detail` に `confirm_token` / `description` / `risk` / `instruction` / `expires_in_s`)。2段目でそのトークンを渡して初めて出力がONになる。トークンは**チャンネル単位**かつ**発行時点のAFG設定スナップショット**にバインドされ(ch1の承認でch2はONにできない。発行後に振幅等を変更するとトークンは無効になり再承認が必要)、単回・期限つき・接続世代つき
- **信頼モデル**: この確認フローが防ぐのは**LLMの誤操作・早とちり**であり、悪意あるMCPホストへの防御ではない(トークンは同じ呼び出し元に返る)。物理的な安全は配線を管理する人間の責務(Requirements.md 2.3)
- **リスク文言の趣旨**(実行時文字列は英語): ①出力ONは「今そこに物理的に繋がっているもの」へ実信号を注入する行為であること、②**何が繋がっていて駆動して安全かを人間の利用者に確認させる**こと(生きた回路・通電中の回路を知らずに駆動しない)、③波形・周波数・振幅・オフセットは**ONにした瞬間に効く**ので、`get_afg_state` で読み戻して利用者に提示してから確認を求めること。LLMが自分で承認を代行しないよう、Tool description でも同じことを求める
- 切替後の設定一式を `state` で返すのは、「実際に何が出ているか」をそのまま利用者へ示せるようにするため
- 出力ONのまま設定を変えると外へ出る信号がその場で変わる。設定は原則ONにする前に済ませる

### `disable_afg` — SAFE_WRITE / Phase 4

信号発生の出力をOFFにする。

引数: `channel`(int、既定 1)。返却は `enable_afg` と同じ形(`state.output` が `false`)。

動作・規範:

- **承認を要求しない**(1呼び出しで通る)。根拠: 出力停止は常に安全側への操作であり、**緊急OFFを確認フローでブロックしてはならない**。「止めて」と言われてから往復が要る設計は、その一往復ぶんだけ信号を出し続けることになる
- 波形などの設定は保持されるため、`enable_afg` で同じ信号を再び出せる
- 既にOFFのチャンネルへの呼び出しはエラーではない(冪等)
- 監査(Before / Action / After)は `enable_afg` と同じく記録する

### `sync_afg_phase` — SAFE_WRITE / Phase 4

両AFGチャンネルの位相を同期する(`:SOURce<n>:PHASe:SYNChronize`、ガイド3.25.7)。ガイドの記載:「実行すると、両方の出力チャンネルがプリセットの周波数・位相設定に従って再設定される。周波数が等しいか整数倍の関係にあるときに、この機能で位相を揃えられる」。

引数: `channel`(int、既定 1)。コマンドの送信先(`:SOURce<n>`)を選ぶだけで、**両チャンネルとも影響を受ける**。

返却: `result: "ok"`。read-back対象を持たないwrite-onlyコマンド(`run` / `stop` / `clear_measurements` と同型)。

動作・規範:

- **SAFE_WRITEの根拠**: 振幅・出力状態(信号が出るかどうか)には一切触れず、プリセットの周波数・位相を再適用するだけの整列操作のため、承認は要求しない
- チャンネル番号の範囲検証は他のAFG Toolと同じく `afg_channels` に委ね、範囲外(MHO98ならチャンネル3以上)は送信前に `INVALID_PARAMETER`
- 未対応機種(`afg_prefix` 未宣言)は送信前に `UNSUPPORTED_FEATURE`

---

## 8. Measurement Assistant(Phase 3)

Phase 3は**同梱スキルで実現した**(サーバー側Toolなし)。測定目的→推奨設定の対応表(信号種別10種)、UART・未知信号のワークフロー、安全プロンプト、反復上限ガイダンスは [`skills/measurement-workflows/SKILL.md`](../skills/measurement-workflows/SKILL.md) に記載し、Claudeプラグイン([Requirements.md](Requirements.md) 10.3)として配布する。

### `recommend_setup` — READ_ONLY / Phase 3(未実装・フォールバック)

測定目的(signal_type, expected_voltage, expected_frequency など)から推奨設定と根拠(`reasoning_summary`)・警告(`warnings`)を返す。**機器設定は変更しない**。

注記: 推奨ロジックはLLM自身の知識+同梱スキルで代替しており、**本Toolは実装していない**。スキルで精度不足が実証された場合のフォールバックとして仕様のみ残す。

---

## 9. Raw SCPI(デフォルト無効)

### `raw_scpi` — DANGEROUS_WRITE / 開発用

デフォルト無効(設定で明示的に有効化した場合のみ登録)。有効時もQueryのみ許可・Denylist・監査ログ・confirmトークンを適用する。開発・デバッグ用途以外では使用しない。

---

## 10. Tool一覧(サマリ)

| Tool | クラス | Phase |
|---|---|---|
| `connect` | SAFE_WRITE | 1 |
| `disconnect` | SAFE_WRITE | 1 |
| `scope_identify` | READ_ONLY | 1 |
| `get_capabilities` | READ_ONLY | 1 |
| `get_state` | READ_ONLY | 1 |
| `get_channel` | READ_ONLY | 1 |
| `get_timebase` | READ_ONLY | 1 |
| `get_trigger` | READ_ONLY | 1 |
| `get_acquisition_state` | READ_ONLY | 1 |
| `measure` | READ_ONLY | 1 |
| `clear_measurements` | SAFE_WRITE | 4 |
| `capture_waveform` | READ_ONLY | 1 |
| `analyze_waveform` | READ_ONLY | 4 |
| `capture_screenshot` | READ_ONLY | 1 |
| `configure_logic_analyzer` | SAFE_WRITE | 中(#86) |
| `configure_display` | SAFE_WRITE | 低(#101) |
| `get_display` | READ_ONLY | 低(#101) |
| `configure_beeper` | SAFE_WRITE | 低(#104) |
| `configure_bode_plot` / `stop_bode_plot` | SAFE_WRITE | 低(#102) |
| `get_bode_plot` | READ_ONLY | 低(#102) |
| `run_bode_plot` | DANGEROUS_WRITE | 低(#102) |
| `configure_recording` / `record` / `select_recorded_frame` | SAFE_WRITE | 高(#97) |
| `get_recording` | READ_ONLY | 高(#97) |
| `get_logic_analyzer` | READ_ONLY | 中(#86) |
| `configure_channel` | SAFE_WRITE(50ΩはRESTRICTED) | 2 |
| `configure_timebase` | SAFE_WRITE | 2 |
| `configure_trigger` | SAFE_WRITE | 2 |
| `run` / `stop` / `single` | SAFE_WRITE | 2 |
| `force_trigger` | SAFE_WRITE | M6 |
| `configure_autoset` | SAFE_WRITE | 中(#70) |
| `configure_search` | SAFE_WRITE | M7 |
| `get_search_results` | READ_ONLY | M7 |
| `configure_mask` | SAFE_WRITE | M7 |
| `get_measurement_histogram` | READ_ONLY | 中(#71) |
| `get_mask_result` | READ_ONLY | M7 |
| `save_setup` | READ_ONLY | 中(#72) |
| `set_device_clock` | RESTRICTED_WRITE | 低(#10) |
| `restore_setup` | RESTRICTED_WRITE | 中(#72) |
| `autoset` | RESTRICTED_WRITE | 2 |
| `recommend_setup`(未実装・スキルで代替) | READ_ONLY | 3 |
| `configure_decode` | SAFE_WRITE | 4 |
| `get_decode_result` | READ_ONLY | 4 |
| `configure_afg` | SAFE_WRITE | 4 |
| `get_afg_state` | READ_ONLY | 4 |
| `enable_afg` | DANGEROUS_WRITE | 4 |
| `disable_afg` | SAFE_WRITE | 4 |
| `sync_afg_phase` | SAFE_WRITE | 4 |
| `configure_math` | SAFE_WRITE | M1 |
| `get_math_state` | READ_ONLY | M1 |
| `configure_cursor` | SAFE_WRITE | M2 |
| `get_cursor_measurement` | READ_ONLY | M2 |
| `configure_meter` | SAFE_WRITE | M2 |
| `get_meter_value` | READ_ONLY | M2 |
| `configure_histogram` | SAFE_WRITE | M2 |
| `get_histogram_result` | READ_ONLY | M2 |
| `configure_reference` | SAFE_WRITE | M3 |
| `get_reference_state` | READ_ONLY | M3 |
| `configure_measurement` | SAFE_WRITE | M4 |
| `get_measurement_statistics` | READ_ONLY | M4 |
| `configure_acquisition` | SAFE_WRITE | M6 |
| `raw_scpi` | DANGEROUS_WRITE | 開発用 |

登録Tool数は64(Phase 1: 12 + Phase 2: 7 + Phase 4: 9 + Phase M1: 2 + Phase M2: 6 + Phase M3: 2 + Phase M4: 2 + Phase M6: 2 + Phase M7: 4 + 中優先(#70-#72): 4 + ロジックアナライザ(#86): 2 + 録画・再生(#97): 4 + 時刻の設定(#10): 1 + 表示の設定(#101): 2 + ブザー(#104): 1 + ボード線図(#102): 4。`recommend_setup` / `raw_scpi` は未登録)。Phase M1(MATH演算)の詳細は**11章**、Phase M2(カーソル・計測器・ヒストグラム)は**12章**、Phase M3(リファレンス波形)は**13章**、Phase M4(測定の前提設定と統計)は**14章**、Phase M5(トリガ種別)は**15章**、Phase M6(取得モード)は**16章**(`force_trigger` は4章)、Phase M7(イベント検索)は**17章**、Pass/Fail試験は**18章**にある(いずれも既存章番号の参照を壊さないため末尾に追加している)。

将来(Phase 4の残り): `:PERiod` / `:VOLTage:HIGH`/`:LOW`(恒久スキップ。`frequency_hz`/`amplitude_vpp`+`offset_v`で表現可能なため)、DHOファミリの `:SOURce`(番号なし・DGモジュール)対応。Logic Analyzer の設定は20章(issue #86)。

---

## 11. MATH演算(Phase M1)

オシロ内蔵の演算トレース(`:MATH1`〜`:MATH4`、ガイド3.16章)を扱う。加減乗除・論理演算・FFT・微積分系・デジタルフィルタを機器側で計算させ、その結果を1本のトレースとして表示・取得する。

**本章は章番号を末尾に置いている。** コード内コメントやテストが「tools.md 6章」「10章」のように既存の章番号を参照しているため、機能章の途中へ挿入して既存章を繰り下げることはしない(位置づけとしては5〜7章と同列の機能章)。

MATHトレースの**波形取得は新Toolを作らず** `capture_waveform` / `analyze_waveform` の `channel` 引数拡張で行う(5章)。FFTのピーク探索結果も専用Toolを作らず `get_math_state` の返却に含める。

### `configure_math` — SAFE_WRITE / Phase M1

MATH演算トレース(`:MATH<n>`)を設定する。**既に取り込まれている波形から機器内部で別トレースを計算させるだけ**の操作で、取り込み設定(垂直軸・水平軸・トリガ)にも信号発生の出力にも一切触れず、完全に可逆である。したがって `configure_decode`(6章)と同じ根拠で SAFE_WRITE とし、confirmトークンを要求しない。引数条件付きの昇格(`configure_channel` の50Ωのようなもの)も無い。

引数(未指定項目は変更しない。1項目も指定しなければ `INVALID_PARAMETER`):

| 名前 | 型 | 説明 |
|---|---|---|
| `channel` | int | MATHトレース番号。既定 1(MHO98は1〜4。範囲は `math_channels` capability。**範囲外は送信前に拒否**) |
| `display` | bool | トレース表示のON/OFF(`:DISPlay`)。**ONは最初・OFFは最後**に送る(下記) |
| `operator` | string | 演算子。`add` / `subtract` / `multiply` / `divide` / `and` / `or` / `xor` / `not` / `fft` / `integrate` / `differentiate` / `sqrt` / `log10` / `ln` / `exp` / `abs` / `lowpass` / `highpass` / `bandpass` / `bandstop` / `axb` |
| `source1` | string | 算術演算の第1オペランド(`:SOURce1`)。`"CH1"`〜`"CH4"` / `"REF1"`〜`"REF10"` / **自分より小さい番号の** `"MATH1"`〜`"MATH3"` |
| `source2` | string | 同じく第2オペランド(`:SOURce2`) |
| `lsource1` | string | 論理演算(`and` / `or` / `xor` / `not`)の第1オペランド(`:LSOurce1`)。`"D0"`〜`"D15"` / `"CH1"`〜`"CH4"`。算術のソースとは**別コマンド**なので別引数にしている |
| `lsource2` | string | 同じく第2オペランド(`:LSOurce2`) |
| `scale` | float | 演算結果トレースの垂直スケール(1目盛あたり。`:SCALe`)。単位は演算子依存 |
| `offset_v` | float | 演算結果トレースの垂直オフセット(V。`:OFFSet`) |
| `invert` | bool | 演算結果トレースの上下反転(`:INVert`) |
| `fft` | object | FFT演算の設定。下表(`operator="fft"` 用) |
| `filter` | object | デジタルフィルタの設定。下表(`operator` が `lowpass` / `highpass` / `bandpass` / `bandstop` のとき用) |

`fft` のキー(全て任意。ガイド3.16.14-3.16.29):

| キー | 型 | 説明 |
|---|---|---|
| `source` | string | **FFTの入力チャンネル**(`:FFT:SOURce`)。FFTで実際に使われるのは `source1` ではなく**こちら**。トークンの規則は `source1` と同じ(CH / REF / 下位のMATH) |
| `window` | string | 窓関数。`rectangle` / `blackman` / `hanning` / `hamming` / `flattop` / `triangle` |
| `unit` | string | 縦軸単位。`vrms`(実効電圧)/ `db`(デシベル) |
| `mode` | string | 演算モード。`normal` / `average` / `maxhold` |
| `average_count` | int | 平均回数(`mode="average"` 用)。2〜1000 |
| `scale` | float | FFTトレースの縦軸スケール(1目盛あたり。単位は `unit` に従う) |
| `offset` | float | FFTトレースの縦軸オフセット(単位は `unit` に従う) |
| `freq_start_hz` | float | 表示する周波数範囲の開始(**Hz**) |
| `freq_end_hz` | float | 表示する周波数範囲の終了(**Hz**) |
| `search_enabled` | bool | 機器内蔵のピーク探索表のON/OFF。**ONのときだけ `get_math_state` が `peaks` を返す** |
| `search_num` | int | 探索するピーク本数。1以上(**上限はガイド抽出がページ跨ぎで欠落しているため置いていない** — 機器のクランプに委ね `applied` で見せる) |
| `search_threshold` | float | ピーク判定のしきい値(縦軸単位 = `unit`) |
| `search_excursion` | float | ピーク判定の振れ幅(縦軸単位 = `unit`) |
| `search_order` | string | ピーク表の並び順。`amplitude`(振幅順)/ `frequency`(周波数順) |

`filter` のキー(全て任意。ガイド3.16.31-3.16.33):

| キー | 型 | 説明 |
|---|---|---|
| `type` | string | フィルタ種別。`lowpass` / `highpass` / `bandpass` / `bandstop` |
| `w1_hz` | float | カットオフ周波数1(**Hz**) |
| `w2_hz` | float | カットオフ周波数2(**Hz**)。`bandpass` / `bandstop` では `w1_hz` < `w2_hz` であること(判定は機器側) |

返却: `channel` / `requested` / `applied`(read-back値。`fft` / `filter` を指定した場合は `applied["fft"]` / `applied["filter"]` にネストして返る)/ `changed`(呼び出し前後の `get_math_state` 相当が変化したか。ピーク表 `peaks` / `peak_warnings` は測定のたびに変わる動的値のため判定から除外する — 監査ログには完全なスナップショットが残る)。

動作・規範:

- **送信順は固定**: `display=true` を**最初**に、`display=false` を**最後**に送り、その間を `:OPERator` → `:SOURce1` → `:SOURce2` → `:LSOurce1` → `:LSOurce2` → `:FFT:*` → `:FILTer:*` → `:SCALe` → `:OFFSet` → `:INVert` の順で送る。根拠は**表示OFF中の書き込みがエラーなく無視される実機quirk**(表示OFFチャンネルへの `:SCALe`([verification/mho98-mvp.md](verification/mho98-mvp.md) 3.3)、AFGの `MOD:STATe` OFF中のパラメータ書き込み([verification/mho98-afg.md](verification/mho98-afg.md) 6章)と同族)への対策で、**効かせたい書き込みは表示ONの後・表示OFFは全部書き終えてから**という形にしてある。**MATHでは実機検証の結果この無視quirkは存在しなかった**(表示OFF中でも書き込みは受理され read-back も一致する)が、代わりに**表示を OFF → ON に戻すと機器が縦軸を再計算して書いた値を捨てる**ことが判明した(MHO98 / fw 00.01.00 / 2026-08-27 → [verification/mho98-math.md](verification/mho98-math.md) (e))。**この再計算quirkに対しても同じ送信順が正解**である — 表示ONを先に送ることで再計算が `scale` / `offset_v` の書き込みより前に起き、書いた値が生き残る。**したがってこの順序を「単純化」してはならない**(順序はFakeScopeでテスト固定済み)。呼び出し側の注意として、**MATH表示OFFの状態で書いた `scale` / `offset_v` は表示をONに戻した時点で破棄される** — `display=true` と同じ呼び出しで指定すること。各項目は set → エラーキュー確認 → read-back(0.3節)
- **検証は全て送信前**に行う(1項目でも不正なら**1コマンドも送らずに** `INVALID_PARAMETER`。実機は不正トークン1発でSCPIサーバー全体が沈黙するため)。対象はMATHチャンネル番号、ソーストークンの形と範囲、列挙値、`average_count`(2〜1000)、`search_num`(1以上)、`fft` / `filter` の未知キー(`detail.allowed` に許容キーを返す)
- **MATHソースのカスケード則**: `source1` / `source2` / `fft.source` に別のMATHトレースを指定できるが、**自分より小さい番号だけ**(`MATH3` は `MATH1` / `MATH2` を読めるが、`MATH3` 自身や `MATH4` は読めない。ガイド3.16.3 / 3.16.4 の Remarks)。自己参照・上位参照は送信前に `INVALID_PARAMETER`。`REF<n>` の範囲は `ref_channels`、`lsource*` の `D<n>` の範囲は `digital_channels` capability が持つ
- **演算子とパラメータの結合制約は機器が強制する**(ホスト側では検証しない): 論理演算(`and` / `or` / `xor` / `not`)とFFTには `:SCALe` / `:OFFSet` が存在せず(ガイド3.16.7 / 3.16.8)、FFTは自前の `fft.scale` / `fft.offset` を持つ。演算子ごとの許容パラメータ表をホストに持たせると、ガイド未記載の組み合わせで正当な操作まで塞いでしまうため、**拒否は機器のエラーキューに委ね**、set直後のエラーキュー確認でそのまま拾う。**演算子とそのパラメータは同じ呼び出しで指定する**(送信順で `:OPERator` が先に出るため、1回の呼び出しで整合が取れる)
- **`applied` を信用し `requested` を信用しない**: 機器は範囲外の値をエラーなくクランプ・スナップすることがある(AFGの振幅で実測 — [verification/mho98-afg.md](verification/mho98-afg.md) 2章)。唯一信頼できる検出手段は read-back した `applied` との突合であり、Tool description でもLLMに `applied` を見るよう明示している
- **プロファイルゲート**: `math_channels` capability が未宣言なら**送信ゼロ**で `UNSUPPORTED_FEATURE`。演算子・FFT窓・FFT単位・FFTモード・探索順・フィルタ種別の各対応表(`math_operators` / `math_fft_windows` / `math_fft_units` / `math_fft_modes` / `math_fft_search_orders` / `math_filter_types`)も同様に、未宣言なら該当項目を送らず `UNSUPPORTED_FEATURE`([device-profiles.md](device-profiles.md) 2.1 / 2.2)。現在の宣言は `mho98.yaml` のみで、DHO800/900系は別ガイドの逐語解読が未了のため意図的に宣言していない。なお `:MATH<n>` の接頭辞に**方言キーは作っていない**(ファミリで分岐する実例が無いためドライバのハードコードとし、`math_channels` の宣言の不在をそのままゲートにしている)
- **意図的に非対応**(ガイド3.16に存在するが実装しない): `:FFT:HSCale` / `:FFT:HCENter`(`fft.freq_start_hz` / `fft.freq_end_hz` で表現できる別表現。AFGの `:PERiod` 恒久スキップと同じ原則)、`GRID` / `EXPand` / `RESet` / `WAVetype` / `SENSitivity` / `DISTance` / `THReshold`(論理演算のしきい値)/ `WINDow:TITLe?` / `LABel:SHOW` / `DISMode`

### `get_math_state` — READ_ONLY / Phase M1

MATH演算の現在設定を読む。**書き込みは一切行わず**、表示状態も変えない。

引数: `channel`(int、任意)。省略時は全MATHチャンネル。

返却: `channel` 指定時は1トレース分をフラットに返す。省略時は `{"channels": {"1": {...}, ..., "4": {...}}}`(キーはトレース番号の文字列。`get_afg_state` と同じ形)。

| キー | 説明 |
|---|---|
| `channel` / `display` / `operator` / `source1` / `source2` / `invert` | 常に返る |
| `scale` / `offset_v` | 論理演算・FFT**以外**の演算子のときだけ返る(ガイド3.16.7 / 3.16.8) |
| `lsource1` / `lsource2` | 論理演算(`and` / `or` / `xor` / `not`)のときだけ返る |
| `fft` | `operator="fft"` のときだけ返る。`configure_math` の `fft` と同じキー一式 |
| `peaks` | `operator="fft"` かつ `fft.search_enabled` が true のときだけ返る。各要素は `index` / `frequency_hz` / `amplitude` / `amplitude_unit` |
| `peak_warnings` | 解釈できないピーク行があったときだけ返る(自然文) |
| `filter` | `operator` がフィルタ系のときだけ返る。`type` / `w1_hz` / `w2_hz` |

動作・規範:

- **演算子に応じた条件付き読み取り**: 問い合わせ本数を抑えるためだけでなく、**実機未検証のサブツリーを不用意に突かない**ため(不正・未定義ヘッダ1発でSCPIサーバーが沈黙するため)、読むのは「その演算子で意味を持つ項目」だけに絞る。`add` のような算術演算ではFFT配下を1本も問い合わせない。1トレースあたりの問い合わせは共通部が5本(`display` / `operator` / `source1` / `source2` / `invert`)、算術・論理演算ではこれに2本を足して7本、FFT演算では19本(+ピーク表を読む場合1本)
- **`:DISPlay?` を最初に読む**。**MATH表示OFF時もクエリは沈黙しない**ことを実機で確認済み(MHO98 / fw 00.01.00 / 2026-08-27。MATH1〜4の全チャンネル)。短絡は不要だが、機種によって挙動が違った場合にここを短絡点にできるよう先頭のまま維持する
- **ピーク表は複数行応答**: `:MATH<n>:FFT:SEARch:RES?` は行を**改行で区切り、末尾に終端の空行を1本**返す(ピーク無し・探索OFFなら空行1本のみ)。`query()` は1行しか読まず、読み残しが以降の全クエリをdesyncさせる(実機で `ConnectionResetError` を観測)ため、**この応答だけは `Transport.query_lines()` で終端の空行まで読み切る**。`;` 区切りは実機に現れないがパーサ側では引き続き受理する
- **ピーク表は fail-open**: 各行を `5,6.50125MHz,-32.34dBV` 形式(ガイド3.16.30)としてパースし、**解釈できない行は例外にせず** `{"raw": "<元の行>"}` として残して `peak_warnings` に説明を積む。**周波数・振幅とも SI接頭辞を換算する**(周波数は `Hz` / `kHz` / `MHz` / `GHz`、振幅は実機実測の `851.6mVrms` → `amplitude=0.8516` / `amplitude_unit="Vrms"`)。ただし `dBV` / `dBm` の先頭 `d` はデシ接頭辞ではないため、**dB系は換算せず値も単位もそのまま**返す
- `channel` 省略時も、非対応機(`math_channels` 未宣言)では**1本だけ問い合わせて `UNSUPPORTED_FEATURE` を返させる**(空の `channels` を「正常」に見せない)

---

## 12. カーソル・計測器・ヒストグラム(Phase M2)

機器が画面上に重ねて表示する「測定の補助表示」3系統を扱う。カーソル(`:CURSor`、ガイド3.8章)、周波数カウンタ(`:COUNter`、3.7章)と電圧計(`:DVM`、3.10章)、ヒストグラム(`:HISTogram`、3.11章)。いずれも**既に取り込まれている波形に対する表示・統計の層**であり、取り込み条件(垂直軸・水平軸・トリガ)にも信号発生の出力にも触れない。

**本章も章番号を末尾に置いている**(11章と同じ理由 — 既存章番号への参照を壊さないため)。位置づけとしては5〜7章・11章と同列の機能章である。

3系統とも「設定Tool(SAFE_WRITE)+ 読み取りTool(READ_ONLY)」の対で構成し、`configure_*` は**未指定の項目を変更しない**差分適用、返却は `requested` / `applied` / `changed`(0.3節)で揃えている。カウンタと電圧計は「有効化 + ソース + モード + 現在値1本」という同形のサブシステムなので、**Toolを2対に分けず** `kind` 引数1つで切り替える(`configure_meter` / `get_meter_value`)。

### `configure_cursor` — SAFE_WRITE / Phase M2

カーソル(`:CURSor`)を設定する。**機器が画面に描くカーソルを動かすだけ**の操作で、取り込みにも出力にも触れず完全に可逆である。したがって `configure_math`(11章)・`configure_decode`(6章)と同じ根拠で SAFE_WRITE とし、confirmトークンを要求しない。引数条件付きの昇格も無い。

引数(未指定項目は変更しない。1項目も指定しなければ `INVALID_PARAMETER`):

| 名前 | 型 | 説明 |
|---|---|---|
| `mode` | string | カーソルのモード。`off` / `manual` / `track` / `xy`。**最初に送る**(以降の書き込み先サブツリーを決めるため) |
| `type` | string | **manual専用**。カーソルが何を測るか。`time`(時間)/ `amplitude`(振幅) |
| `source` | string | **manual専用**のカーソル対象。`"CH1"`〜`"CH4"` / `"MATH1"`〜`"MATH4"` / `"NONE"` |
| `source1` | string | **track専用**。カーソルA が追従する波形(値域は `source` と同じ) |
| `source2` | string | **track専用**。カーソルB が追従する波形(値域は `source` と同じ) |
| `ax` | float | カーソルA のX位置(**秒**) |
| `ay` | float | カーソルA のY位置(**V**) |
| `bx` | float | カーソルB のX位置(**秒**) |
| `by` | float | カーソルB のY位置(**V**) |

返却: `mode`(適用後のモード)/ `requested` / `applied`(read-back値)/ `changed`(呼び出し前後の**設定**が変化したか。読み値 — ΔX・ΔY等 — は `get_cursor_measurement` の責務で常に動くため判定から除外する。**trackモードのYは設定側の `CAY` / `CBY` も波形に追従して動く**ため、`changed` は実質「利用者が変えた項目」だけを見ることになる → [verification/mho98-m2.md](verification/mho98-m2.md) (c))。

動作・規範:

- **位置とソースは「今のモードのサブツリー」に属する**。`:CURSor:MANual:*` と `:CURSor:TRACk:*` は別コマンド群であり、書き込み先は `mode` を指定すればその値、**省略すれば実機の `:CURSor:MODE?` を1本読んで**決める。`type` / `source` はmanual専用、`source1` / `source2` はtrack専用で、**サブツリー違いの指定は送信前に `INVALID_PARAMETER`**(取り違えを黙って無視しない)
- **`mode="xy"` は受理するが、そのサブツリーは公開していない**。`xy` は機器が持つ正当なモードなので `cursor_modes` に載せて設定できるが、`:CURSor:XY:*` の位置コマンドはXY水平時間軸の対応が前提のためM2スコープ外とした。**`off` / `xy` では位置・ソースの書き込み先が定まらないため、位置を伴う呼び出しは送信前に拒否する**
- **単位は引数名が持つ**: X(`ax` / `bx`)は**秒**、Y(`ay` / `by`)は**V**。機器の `:CAX` / `:CAY` はそれぞれ秒・Vをそのまま取る(0.2節)
- **検証は全て送信前**に行う(1項目でも不正なら**1コマンドも送らずに** `INVALID_PARAMETER`)。対象はモード・種別の列挙値、ソーストークンの形と範囲(`MATH<n>` は `math_channels`、`CH<n>` は `analog_channels`)、サブツリー違いの項目。REF波形・デジタルchは `:CURSor` の値域に無いため受理しない
- **`applied` を信用し `requested` を信用しない**(11章と同じ)。各項目は set → エラーキュー確認 → read-back(0.3節)
- **プロファイルゲート**: `cursor` capability が未宣言なら**送信ゼロ**で `UNSUPPORTED_FEATURE`。`cursor_modes` / `cursor_types` の各対応表も同様に、未宣言なら該当項目を送らず `UNSUPPORTED_FEATURE`([device-profiles.md](device-profiles.md) 2.1 / 2.2)
- **意図的に非対応**(ガイド3.8にあるが実装しない): `:CURSor:MANual:VUNit`(ガイド本文がページ欠落で値域不明 — 確認できていないトークンを実機に送らないというAGENTS.mdルール2の適用)、`:CURSor:MANual:TUNit`(値が `{SECond}` の1つしかなく、設定させる意味が無い)、`:CURSor:XY:*`(XY時間軸の対応が前提)、`:CURSor:MEASure:INDicator`(画面のインジケータ表示のみ)

### `get_cursor_measurement` — READ_ONLY / Phase M2

カーソルの読み値(A/B の位置・Δ・1/ΔX)を読む。**書き込みは一切行わない**。

引数: なし。

返却:

| キー | 説明 |
|---|---|
| `mode` | 現在のカーソルモード。**常に返る** |
| `ax_s` / `bx_s` | カーソルA / B のX位置(**秒**) |
| `ay_v` / `by_v` | カーソルA / B のY位置(**V**) |
| `xdelta_s` | ΔX(カーソルB − A、**秒**) |
| `ydelta_v` | ΔY(カーソルB − A、**V**) |
| `ixdelta_hz` | 1/ΔX(その時間差に相当する周波数、**Hz**) |

動作・規範:

- **モードが `off` / `xy` のときは `mode` だけを返す**。読める値が無いだけでなく、非活性のサブツリーを問い合わせに行かないため(未検証ニモニックを不用意に突かない方針)。値のキーは**付けない**(`null` を並べて「測れているが値が無い」と誤読させない)
- **測定不能は `null`**: 機器の番兵値(±9.9E37。例えば ΔX = 0 のときの 1/ΔX)は `None` に落とす。空応答も同様に `None`(無効な計測系が空行を返す実測に合わせた共通処理 → [verification/mho98-m2.md](verification/mho98-m2.md) 1章)
- **設定側の位置(`:CAX` / `:CAY`)と読み値(`:AXValue` / `:AYValue`)は別物**。trackモードでは前者も波形に追従して動くうえ、両者は**サンプル時点が違うため桁数も値も一致しない**(実測 → [verification/mho98-m2.md](verification/mho98-m2.md) (c))。カーソルが実際に何を指しているかを見るならこのToolの返り値を使う
- **プロファイルゲート**: `cursor` capability が未宣言なら送信ゼロで `UNSUPPORTED_FEATURE`

### `configure_meter` — SAFE_WRITE / Phase M2

周波数カウンタ(`:COUNter`)または電圧計(`:DVM`)を設定する。どちらも**画面に読み値を1つ足すだけ**で、取り込みにも出力にも触れない。SAFE_WRITE の根拠は `configure_cursor` と同じ。

引数(`kind` 以外は未指定なら変更しない。`kind` 以外を1項目も指定しなければ `INVALID_PARAMETER`):

| 名前 | 型 | 説明 |
|---|---|---|
| `kind` | string | **必須**。`"counter"`(周波数カウンタ)/ `"dvm"`(電圧計) |
| `enabled` | bool | 読み値の表示ON/OFF。**最初に送る** |
| `source` | string | 測定対象。**カウンタは `"CH1"`〜`"CH4"` に加え `"D0"`〜`"D15"`(デジタルch)も取る**が、**電圧計はアナログchのみ**(ガイド3.10.3。デジタルchは送信前に拒否) |
| `mode` | string | 測定モード。**カウンタ**は `frequency`(周波数)/ `period`(周期)/ `totalize`(イベント数の累計)。**電圧計**は `ac_rms`(DC成分を除いた実効値)/ `dc`(平均)/ `dc_rms`(実効値) |
| `digits` | int | **カウンタ専用**。分解能の桁数(`:COUNter:NDIGits`、3〜6) |
| `totalize_enabled` | bool | **カウンタ専用**。Totalize統計の表示(`:COUNter:TOTalize:ENABle`) |
| `clear_totalize` | bool | **カウンタ専用**。総カウントを0に戻す(`:COUNter:TOTalize:CLEar`)。**設定を送り終えた後**に実行する |

返却: `kind` / `requested` / `applied`(read-back値。`clear_totalize` を指定した場合は `applied["clear_totalize"] = true` が付く)/ `changed`(呼び出し前後の設定が変化したか)。

動作・規範:

- **モードとの結合制約は機器が強制する**(ホスト側では検証しない): `digits` はTotalizeモードでは無効、`totalize_enabled` は逆にTotalizeモード**以外**(周波数・周期)で意味を持つ(ガイド3.7.5 / 3.7.6)。`clear_totalize` はTotalizeモードのときだけ受理される。ホストにモード別の許容表を持たせるとガイド未記載の組み合わせで正当な操作まで塞ぐため、**拒否は機器のエラーキューに委ね**、set直後のエラーキュー確認でそのまま `SCPI_ERROR` として拾う。したがって**モードとそれに依存する項目は同じ呼び出しで指定する**(送信順で `:MODE` が `:NDIGits` / `:TOTalize:ENABle` より先に出るため、1回の呼び出しなら整合が取れる)
- **送信順は固定**: `enabled` → `source` → `mode` → `digits` → `totalize_enabled` → (最後に)`clear_totalize`。`enabled` を先頭に置くのは「無効な状態への書き込みが拒否される」実測(下記)への対策で、`clear_totalize` を最後に置くのは「モードを変えて数え直す」が1往復で済むようにするため
- **`clear_totalize` はカウンタ専用**: `kind="dvm"` に指定すれば**送信前に** `INVALID_PARAMETER`。設定を1つも伴わない「クリアだけ」の呼び出しは受け付ける(設定コマンドは1本も送らない)
- **無効なカウンタへ `totalize_enabled` だけを送ると機器が拒否する**(実測。`:COUNter:TOTalize:ENABle OFF` が **カウンタ無効時は現在値と同じ値でも** `-200,"Command execute failed"` を返す → [verification/mho98-m2.md](verification/mho98-m2.md) 5章)。`enabled=true` を同じ呼び出しに含めれば先に送られるため踏まない
- **`applied` を信用し `requested` を信用しない**(11章と同じ)。各項目は set → エラーキュー確認 → read-back(0.3節)
- **プロファイルゲート**: `kind="counter"` は `frequency_counter`、`kind="dvm"` は `dvm` capability が未宣言なら**送信ゼロ**で `UNSUPPORTED_FEATURE`。`counter_modes` / `dvm_modes` の対応表も同様([device-profiles.md](device-profiles.md) 2.1 / 2.2)
- **意図的に非対応**: `:COUNter` / `:DVM` のガイド節はここに挙げた項目で尽きている(現在値は `get_meter_value` が読む)

### `get_meter_value` — READ_ONLY / Phase M2

周波数カウンタ / 電圧計の現在値を、**単位とモードを添えて**読む。書き込みは一切行わない。

引数: `kind`(string、必須。`"counter"` / `"dvm"`)。

返却: `get_meter_config` 相当の設定一式(`kind` / `enabled` / `source` / `mode`、カウンタではさらに `digits` / `totalize_enabled`)に、次の2つを加えたもの。

| キー | 説明 |
|---|---|
| `value` | 現在値(float)。**測定できないときは `null`** |
| `unit` | `value` の単位。カウンタは `mode` に応じて `"Hz"`(frequency)/ `"s"`(period)/ `"counts"`(totalize)、電圧計は全モードで `"V"` |

動作・規範:

- **単位はモード依存なので値だけを返さない**。Totalizeは無次元のイベント数なので、それが分かる語 `"counts"` を単位の位置に置く(ガイド3.7.4 / 3.10.4)
- **カウンタは有効化から約3秒の整定時間が要る**(実測 → [verification/mho98-m2.md](verification/mho98-m2.md) 6.1)。生信号が載っていても、有効化直後は `value` が `0` または `null` になり、**3秒待つと安定した値を返し始める**(2秒では `0` / 空応答、3秒後は1秒間隔の6回読みが全て同値)。**`configure_meter(enabled=true, ...)` の直後の `0` / `null` は「信号が無い」ではなく「まだ整定していない」**と解釈すること。ホスト側で待ちを入れる実装はしていない(待ち時間の要否は呼び出し側の文脈次第のため)
- **カウンタの応答書式は分解能・モードで変わる**(実測): `digits=4` → `'9000'`、`digits=3` → `'9e+03'`、`mode="period"` → `'0.000111'`。いずれも `parse_nr3` が解釈できる形式で、返り値は常にfloat + `unit`
- **無効な計では現在値を問い合わせず `value: null`** を返す。実機の電圧計は無効時に `:DVM:CURRent?` へ**空応答**を返し、そのままパースすると `SCPI_ERROR`(機器故障に見える)になるため、`:ENABle?` を先に1本読んで短絡する(有効なら合計2本)。「なぜ値が無いのか」は同じ返却に含まれる `enabled: false` が示す → [verification/mho98-m2.md](verification/mho98-m2.md) 1章
- **設定一式を必ず添える**: 無効な計の値には意味が無く、どのソースを見ているかも合わせて示す必要があるため
- **プロファイルゲート**: `configure_meter` と同じ(未対応機・未知の `kind` では機器へ1コマンドも送らない)

### `configure_histogram` — SAFE_WRITE / Phase M2

波形ヒストグラム(`:HISTogram`)を設定する。**既に取り込まれている波形から機器が統計を計算して表示するだけ**で、取り込みにも出力にも触れない。SAFE_WRITE の根拠は `configure_cursor` と同じ。

引数(未指定項目は変更しない。1項目も指定しなければ `INVALID_PARAMETER`):

| 名前 | 型 | 説明 |
|---|---|---|
| `enabled` | bool | ヒストグラムのON/OFF。**最初に送る** |
| `type` | string | 種別。`horizontal`(時間軸方向のヒストグラム)/ `vertical`(電圧方向) |
| `source` | string | 対象チャンネル。**アナログchのみ**(`"CH1"`〜`"CH4"`) |
| `height` | int | 画面上の表示高さ(div。1〜4) |
| `left_s` | float | 集計ウィンドウの左端(**秒**) |
| `right_s` | float | 同じく右端(**秒**) |
| `bottom_v` | float | 集計ウィンドウの下端(**V**) |
| `top_v` | float | 同じく上端(**V**) |
| `reset` | bool | 統計をリセットして取り直す(`:HISTogram:RESet`)。**設定を送り終えた後**に実行する |

返却: `requested` / `applied`(read-back値。`reset` を指定した場合は `applied["reset"] = true` が付く)/ `changed`(呼び出し前後の**設定**が変化したか。統計はヒット数が増え続ける動的値なので判定に含めない — `get_histogram_result` の責務)。

動作・規範:

- **範囲の大小制約(`left_s` < `right_s`、`bottom_v` < `top_v`)はガイド明記だが、ホスト側の検証は「同じ呼び出しで両端が指定されたときだけ」**行う(ガイド3.11.5-3.11.8 の Remarks)。片側だけの指定は現在の反対側との突合が要り、その突合のために毎回1本余計に読むのは割に合わないため機器に委ねている。**そのため片側だけを動かして現在の反対側を追い越すと機器がエラーを返し `SCPI_ERROR` になる — その場合の対処は「両端を同時に指定して呼び直す」**
- **送信順は固定**: `enabled` → `type` → `source` → `height` → `left_s` → `right_s` → `bottom_v` → `top_v` → (最後に)`reset`。`reset` を最後に置くのは「対象を変えて取り直す」が1往復で済むようにするため。設定を1つも伴わない「リセットだけ」の呼び出しも受け付ける(設定コマンドは1本も送らない)
- **検証は全て送信前**(1項目でも不正なら1コマンドも送らない)。対象は種別の列挙値、`source` の形と範囲(**デジタルchは送信前に拒否** — ガイドが値域をアナログchに限っているため)、`height` の 1〜4、上記の大小関係
- **`applied` を信用し `requested` を信用しない**(11章と同じ)。各項目は set → エラーキュー確認 → read-back(0.3節)
- **プロファイルゲート**: `histogram` capability が未宣言なら**送信ゼロ**で `UNSUPPORTED_FEATURE`。`histogram_types` も同様([device-profiles.md](device-profiles.md) 2.1 / 2.2)
- **意図的に非対応**: `:HISTogram:SAVE:CSV`(**機器のストレージへファイルを書く**操作で、本サーバーの保存先規約(0章・実行ディレクトリ基準の許可ルート)の外にあり、操作クラスも別建てになる。M2スコープ外)

### `get_histogram_result` — READ_ONLY / Phase M2

ヒストグラムの統計を読む(`:HISTogram:STATistics:RESult?`)。書き込みは一切行わない。

引数: なし。

返却:

| キー | 説明 |
|---|---|
| `raw` | **常に返る**。機器が返した応答行そのまま(例 `"[Sum:30.37khits, Max:1.562V, Min:-999.9mV, ...]"`)。ヒストグラム無効時は空文字 |
| `stats` | 解釈できた項目があるときだけ返る。**機器自身のラベル**を snake_case に正規化したキー → **基本単位に揃えた数値** |
| `warnings` | 解釈できない項目があったとき、およびヒストグラムが無効なときだけ返る(自然文) |

`stats` のキー(実測のラベル順。機器が返す項目がそのまま並ぶ)。**下記13ラベルとその並びは、信号の違う2回の独立した実機測定で同一だった**(2026-08-27 → [verification/mho98-m2.md](verification/mho98-m2.md) 2章 / 7章):

| キー | `<キー>_unit` | 説明 |
|---|---|---|
| `sum` | `"hits"` | 総ヒット数(`30.37khits` → `30370.0`) |
| `peaks` | `"hits"` | 機器のラベル `Peaks` の値(ヒット数。実測 `234hits`) |
| `max` / `min` / `pk_pk` | `"V"`(vertical) | 最大 / 最小 / P-P |
| `mean` / `median` / `mode` | `"V"`(vertical) | 平均 / 中央値 / 最頻値 |
| `bin_width` | `"V"`(vertical) | ビン幅 |
| `sigma` | `"V"`(vertical) | 標準偏差 |
| `mean_plus_sigma` / `mean_plus2_sigma` / `mean_plus3_sigma` | **なし** | σ倍数の項目(無次元。`_unit` キーは付かない)。実測値は `0.581421` / `1.000000` / `1.000000` で0〜1の比率に見えるが、**ガイドに定義の記載が無いため意味は確定していない** |

動作・規範:

- **`raw` は必ず残す**。機器が持つラベル集合はガイドに逐語の一覧が無く、ファームウェアや種別(horizontal / vertical)で増減しうるため、正規化に失敗しても元の応答から人が読めるようにしておく。`stats` の単位も**機器が付けてきた単位そのまま**(`horizontal` なら時間の単位になる)であり、ホストが単位を推測して付け直すことはしない
- **SI接頭辞は換算して基本単位へ揃える**(`30.37khits` → `sum=30370.0` / `sum_unit="hits"`、`-999.9mV` → `min=-0.9999` / `min_unit="V"`)。単位を持たない項目(`meanPlusSigma` 系)は数値のみで `_unit` を付けない
- **解釈は fail-open**: 読めなかった項目は飛ばして `warnings` に積むだけで、他の項目と `raw` は返す(`get_math_state` のピーク表と同じ方針)
- **無効時は統計クエリ自体を送らない**。実測では無効時に `[]` を返しつつ**エラーキューに `-200,"Command execute failed"` を積む**(沈黙はしない)ため、送ってしまうと共有状態が汚れ、**次の無関係な書き込みのエラーキュー確認に化けて出る**。`:HISTogram:ENABle?` を先に1本読んで短絡し、`raw: ""` + `warnings` を返す → [verification/mho98-m2.md](verification/mho98-m2.md) 1章 / 5章
- **応答は1行で終端の空行が無い**(実測223バイト、改行1個)。FFTピーク表(11章)と違い `query_lines()` は使えない — 使うと実機ではタイムアウトまで固まる。`query()` で1行だけ読む。なお同名に見える `:MEASure:HISTogram:STATistics:RESult?`(ガイド3.17.32)は**別サブシステムの別書式**(引用符付きの入れ子リスト)であり、混同しないこと
- **安定したスナップショットが要るなら先に `stop`**(取り込み中は統計が増え続ける)
- **プロファイルゲート**: `histogram` capability が未宣言なら送信ゼロで `UNSUPPORTED_FEATURE`

---

## 13. リファレンス波形(Phase M3)

機器内部に保存した波形のコピー(`:REFerence`、ガイド3.20章)を扱う。今のトレースを枠(スロット)へ焼き付け、以後の生波形の上に重ねて描かせることで「良品時の波形」との比較ができる。**取り込み条件(垂直軸・水平軸・トリガ)にも信号発生の出力にも触れない**表示・比較の層である。

**本章も章番号を末尾に置いている**(11章・12章と同じ理由 — 既存章番号への参照を壊さないため)。位置づけとしては5〜7章・11章・12章と同列の機能章である。

構成は他の機能章と同じ「設定Tool(SAFE_WRITE)+ 読み取りTool(READ_ONLY)」の対で、`configure_reference` は未指定項目を変更しない差分適用、返却は `requested` / `applied` / `changed`(0.3節)で揃えている。

**枠番号の渡し方だけが他サブシステムと違う。** `:MATH<n>` / `:BUS<n>` / `:SOURce<n>` は番号を**ニモニックに埋め込む**が、`:REFerence` は**コマンド引数**で取る(`:REFerence:VSCale 10,0.5`、問い合わせは `:REFerence:VSCale? 10`)。プロファイルに `ref_prefix` のような方言キーを置いていないのはこのためで、ニモニック自体はドライバ側のハードコードである。

**REF波形のデータは取得できない**(下記 `configure_reference` の最後の項)。ホスト側で数値比較したい場合は**MATHの減算を経由する**。

### `configure_reference` — SAFE_WRITE / Phase M3

リファレンス波形の枠(`REF1`〜`REF10`)を設定する。**機器が既に持っている波形を1枠へコピーし、画面に重ねて描かせるだけ**の操作で、取り込み設定にも出力にも触れない。したがって `configure_math`(11章)・`configure_cursor`(12章)と同じ根拠で SAFE_WRITE とし、confirmトークンを要求しない。引数条件付きの昇格も無い。

ただし **`save=true` だけは不可逆**である(confirmトークンの対象ではないが、下記「動作・規範」の1点目を必ず読むこと)。

引数(未指定項目は変更しない。`ref` 以外を1項目も指定しなければ `INVALID_PARAMETER`):

| 名前 | 型 | 説明 |
|---|---|---|
| `ref` | int | リファレンス枠の番号。既定 1(MHO98は1〜10。範囲は `ref_channels` capability。**範囲外は送信前に拒否**) |
| `source` | string | この枠が表示・保存する対象。`"CH1"`〜`"CH4"` / `"MATH1"`〜`"MATH4"` / `"D0"`〜`"D15"`。**`REF<n>` 自身と `NONE` は値域に無い** |
| `scale` | float | 保存波形の垂直スケール(**V/div**) |
| `offset_v` | float | 保存波形の垂直オフセット(**V**) |
| `color` | string | 表示色。`gray` / `green` / `blue` / `red` / `orange`(対応表は `reference_colors`) |
| `label` | string | トレース脇に描くラベル文字列。英数字と `_` `.` `+` `-` のみ(**空白不可**) |
| `label_display` | bool | ラベル表示のON/OFF。**全10枠共通のグローバルスイッチ**(下記) |
| `save` | bool | `source` の現在の波形をこの枠へ保存する(`:REFerence:SAVE`)。**不可逆**。設定を送り終えた**最後**に実行する |
| `reset` | bool | この枠の垂直スケール/オフセットを既定へ戻す(`:REFerence:RESet`)。設定より**前**に実行する |

返却: `ref`(適用後の枠番号)/ `requested` / `applied`(read-back値。`save` / `reset` を指定した場合は `applied["save"] = true` / `applied["reset"] = true` が付く)/ `changed`(呼び出し前後の**設定**が変化したか)。

動作・規範:

- **`save=true` は取り消せない**: 指定した枠に入っていた波形は上書きされて失われる。**元に戻す手段は無く、「その枠に既にデータが入っているか」を問い合わせる手段も機器に無い**(ガイド3.20章に該当のクエリが存在しない)。したがって**保存先の枠を潰してよいかは利用者にしか判断できない** — エージェントは `save=true` を送る前に人間へ確認すること。書き込み専用の動作コマンドなので read-back もできない
- **1回の呼び出しの中の送信順は `reset` → 設定 → `save`** に固定されており、この順序には意味がある。`reset` を**先**に送るのは、後に送ると同じ呼び出しの `scale` / `offset_v` を捨ててしまうからである(`reset` は既定の垂直スケール/オフセットへ戻す**設定**なので、利用者が明示した値より前に置くのが正しい)。`save` を**最後**に送るのは、保存が「その時点のソースの波形を焼き込む」操作であり、`source` の選択を含む設定が先に届いている必要があるからである。設定部分の送信順は `source` → `scale` → `offset_v` → `color` → `label` → `label_display`
- **設定を1つも伴わない、動作だけの呼び出しも受け付ける**(`save` だけ / `reset` だけ)。この場合、設定コマンドは1本も送らない
- **`label_display` は全10枠に効くグローバルスイッチ**(ガイド3.20.6。`:REFerence:LABel:ENABle` は**枠引数を取らない**)。`ref=1` を指定した呼び出しで切り替えても、**REF1〜REF10 の全ラベルが一斉に切り替わる**。`get_reference_state` がどの枠を読んでも同じ値を返すのはこのためである
- **`changed` は設定の差分だけを見る**。`save` / `reset` は設定値を変えないことがある(`save` は表示設定を1つも動かさない)ため、**`changed: false` でも保存は実行されている**。実行の有無は `applied["save"]` / `applied["reset"]` が示す
- **`reset` は保存済み波形の無い枠では何も起きないことがある**(実測 → [verification/mho98-m3.md](verification/mho98-m3.md) 3章)。エラーも積まれないまま値が戻らないため、**「戻ったはず」と仮定せず** `applied`(read-back値)を見ること。1件の観測であり、保存の有無が条件だと確定したわけではない
- **ソースが表示中である必要は無い**(ガイドの Remark「現在有効なチャンネルのみソースに選べる」は、このファームウェアでは成り立たない)。CH4の表示をOFFにしてから `:REFerence:SOURce 1,CHANnel4` を送るとエラー無しで受理され `CHAN4` が読み戻ることを実測している → [verification/mho98-m3.md](verification/mho98-m3.md) 2章。したがって**ホスト側では表示状態を検証しない**
- **検証は全て送信前**に行う(1項目でも不正なら**1コマンドも送らずに** `INVALID_PARAMETER`)。対象は枠番号の範囲、ソーストークンの形と範囲(`CH<n>` は `analog_channels`、`MATH<n>` は `math_channels`、`D<n>` は `digital_channels`)、色の列挙値、**ラベルの文字種**。ラベルは引用符無しでコマンドへ埋め込むため、`;`(コマンドセパレータ)や空白(引数区切り)を含む値をホワイトリストで送信前に弾く
- **`applied` を信用し `requested` を信用しない**(11章と同じ)。各項目は set → エラーキュー確認 → read-back(0.3節)
- **プロファイルゲート**: `ref_channels` capability が未宣言(または0)なら**送信ゼロ**で `UNSUPPORTED_FEATURE`。`reference_colors` の対応表も同様に、未宣言なら `color` を送らず `UNSUPPORTED_FEATURE`([device-profiles.md](device-profiles.md) 2.1 / 2.2)
- **REF波形のデータは取得できない**: `:WAVeform:SOURce` の値域はガイド3.28.1に `{CHANnel1-4|MATH1-4}` と逐語で書かれており、**`REF<n>` は入っていない**。したがって `capture_waveform("REF1")` に相当する経路は存在しない。**保存波形と生波形をホスト側で数値比較したいときはMATHの減算を経由する**:

  ```
  configure_reference(ref=1, source="CH1", save=True)          # 良品波形を焼く(不可逆)
  configure_math(channel=1, operator="subtract", source1="CH1", source2="REF1", display=True)
  capture_waveform(channel="MATH1")                            # 差分をホストへ取得
  ```

  `:MATH<n>:SOURce` は `REF1`〜`REF10` を受理する(ガイド3.16.3)ため、この経路なら差分そのものを転送できる。目視だけで足りるなら `capture_screenshot` でも良い
- **意図的にスキップ**: `:REFerence:CURRent`(→ [roadmap.md](roadmap.md) 3章「実装しないと決めたもの」)

### `get_reference_state` — READ_ONLY / Phase M3

リファレンス枠の現在設定を読む。**書き込みは一切行わない**。

引数: `ref`(int、任意)。指定すればその枠だけ、省略すれば**全枠**を返す。

返却:

| キー | 説明 |
|---|---|
| `ref` | 枠番号(`ref` 指定時) |
| `source` | この枠のソース(`"CH1"` / `"MATH1"` / `"D0"` 等。`CHAN1` は `CH1` へ正規化) |
| `scale` | 垂直スケール(**V/div**) |
| `offset_v` | 垂直オフセット(**V**) |
| `color` | 表示色(`gray` / `green` / `blue` / `red` / `orange`) |
| `label` | ラベル文字列(**引用符は付かない**) |
| `label_display` | ラベル表示のON/OFF。**全枠共通**なのでどの枠を読んでも同じ値 |

`ref` を省略した場合は `{"channels": {"1": {...}, ..., "10": {...}}}` の形で枠番号(文字列)をキーに全枠が入る。

動作・規範:

- **枠にデータが入っているかは返せない**。機器に問い合わせるコマンドが無いためで、「保存済みかどうか」を知る手段は**利用者の記憶か画面だけ**である(`configure_reference(save=true)` の不可逆性が重いのはこのため)
- **1枠あたり6本のクエリ**(`source` / `scale` / `offset_v` / `color` / `label` の5本 + グローバルの `label_display` 1本)。`ref` 省略時は10枠 × 6本 = **60本**を投げるので、1枠で足りるなら `ref` を指定する
- **全枠読みは実機で安全**(10枠とも正常応答し、エラーキューは終始 `0,"No error"`。沈黙も応答のずれも無し → [verification/mho98-m3.md](verification/mho98-m3.md) 1章)
- **色の応答はガイドの記載と違う**: ガイド3.20.7 は緑を `GRE` と書くが、**実機は `GREE` を返す**。工場出荷状態の枠4・枠9が緑なので、短形/長形の2形しか見ない実装では**未操作の実機でこのToolが丸ごと落ちる**。列挙値の照合は短形式以上・長形式以下の任意の略形を受理する(曖昧なら推測せず `SCPI_ERROR`)→ [verification/mho98-m3.md](verification/mho98-m3.md) 4章
- **プロファイルゲート**: `ref_channels` が未宣言(または0)なら、`ref` 省略時も**1枠だけ問い合わせて** `UNSUPPORTED_FEATURE` を返させる(空の `channels` を「正常」に見せない)

---

## 14. 測定の前提設定と統計(Phase M4)

**本章は章番号を末尾に置いている。** コード内コメントやテストが既存の章番号を参照しているため、機能章の途中へ挿入して既存章を繰り下げることはしない(位置づけとしては5章と同列の機能章)。

`measure`(5章)が**何を測るか**を選ぶのに対し、本章の2本は**どう解釈するか**(しきい値・測定区間・振幅算出方式)と**どれだけばらつくか**(統計)を扱う。取り込み条件(垂直・水平・トリガ)にも出力にも触れない。

### `configure_measurement` — SAFE_WRITE / Phase M4

測定の前提設定を変える。未指定の項目は変更しない(1項目も指定しなければ `INVALID_PARAMETER`)。

引数:

| 名前 | 型 | 説明 |
|---|---|---|
| `source` | string | 既定の測定ソース。`"CH1"`-`"CH4"` / `"D0"`-`"D15"`(ガイド3.17.1) |
| `threshold_source` | string | しきい値の基準ch。`"CH1"`-`"CH4"`(3.17.16) |
| `threshold_type` | string | `percent` / `absolute`(3.17.17) |
| `threshold_max` / `threshold_mid` / `threshold_min` | number | 上限・中央・下限。`percent` なら%、`absolute` ならV(3.17.9-11) |
| `threshold_default` | bool | 既定へ戻す(3.17.18)。**送信順の先頭** |
| `area` | string | 測定範囲。`main` / `zoom` / `cursor`(3.17.19) |
| `region_ax_s` / `region_bx_s` | number | `area="cursor"` のときのカーソル位置(秒。3.17.21/22) |
| `region_linked` | bool | カーソルA/Bを連動させる(3.17.23) |
| `amp_type` | string | 振幅算出方式。`auto` / `manual`(3.17.28) |
| `amp_top` / `amp_base` | string | `manual` のときのTop/Base算出。`histogram` / `maxmin`(3.17.29/30) |
| `statistics_enabled` | bool | 統計表示のON/OFF(3.17.6) |
| `statistics_count` | int | 統計のサンプル数。2〜100000(3.17.5) |
| `statistics_items` | string[] | 統計を有効化する測定項目(3.17.8 の set 形)。**`source` の同時指定が必須** |
| `statistics_reset` | bool | 履歴をクリアして取り直す(3.17.7)。**送信順の末尾** |

返却: `requested` / `applied` / `changed`(0.3節の共通規約)。

動作・規範:

- **送信順を項目表で固定している。** `threshold_default`(既定へ戻す)を先頭に置くのは、同じ呼び出しで指定されたしきい値を後から潰さないため(M3の `:REFerence:RESet` と同じ原則)。`threshold_type` は `SETup:MAX/MID/MIN` より前(値域がtypeに依存する)、`area` は `CREGion:*` より前(区間の指定先を決める)、`amp_type` は `AMP:MANual:TOP/BASE` より前。`statistics_reset` は末尾(設定を変えてから取り直す)。**この順序を後から「単純化」してはならない**
- **`area="zoom"` は遅延掃引の有効化が前提**(ガイド3.17.19 Remarks)。遅延掃引はまだ未実装で、**実測では `:MEASure:AREA ZOOM` はエラーを積まずに無言で無視される**(読み戻しは直前の値のまま)。`applied` に反映されないことで検出できる
- **`statistics_items` は `source` の同時指定を必須にしている。** ガイド3.17.8 の Remark によれば機器は省略時に「最後に選んだソース」を使い、呼び出し側から結果が予測できなくなるため
- **プロファイルゲート**: `measure_areas` / `measure_threshold_types` / `measure_amp_types` / `measure_amp_methods` が未宣言の機種では送信ゼロで `UNSUPPORTED_FEATURE`。宣言しているのは `mho98` のみ
- **意図的にスキップ**(ガイド3.17にあるが実装しない): `:MEASure:TYPE`(3.17.20)/ `:MEASure:CATegory`(3.17.33)/ `:MEASure:AMSource`(3.17.4)/ `:MEASure:INDicator`(3.17.24)— いずれも本体画面の分類・表示のみで測定値に影響しない。`:MEASure:SETup:PSA`・`PSB`・`DSA`・`DSB`(3.17.12-15)も不要 — `measure` / `get_measurement_statistics` が2ソースをコマンド引数で直接渡すため

### `get_measurement_statistics` — READ_ONLY / Phase M4

測定項目ごとの統計値(最大 / 最小 / 現在 / 平均 / 標準偏差 / 回数)を読む。**波形を1点も転送せずに「ばらつき」を数値で得る**のが用途で、「たまに出る異常」の存在証明に使える。

引数:

| 名前 | 型 | 説明 |
|---|---|---|
| `channel` | string | 必須。ソース(2ソース項目のソースA) |
| `measurements` | string[] | 必須。`measure` と同じ意味的名 |
| `types` | string[] | `maximum` / `minimum` / `current` / `average` / `deviation` / `count`。省略時は全6種 |
| `channel_b` | string | 2ソース項目(遅延・位相)のソースB。それらを指定したときは必須 |

返却: `channel` / `statistics`(意味的名 → `{統計種別: 値}`)/ `warnings`。`channel_b` は使ったときだけ入る。

動作・規範:

- **`<type>` は1つずつ指定する形式**(ガイド3.17.8)なので、項目数 × 種別数のクエリを送る。応答は科学表記の単一値
- **統計は項目ごとの有効化が前提**。先に `configure_measurement` の `statistics_items` で有効化する
- 番兵値(±9.9E37 相当)は `null` に変換し、その項目の全種別が `null` なら `warnings` に載せる


### `get_measurement_histogram` — READ_ONLY(issue #71)

**測定ヒストグラム**(`:MEASure:HISTogram`、ガイド3.17.31-32)。1つの測定項目の値が、取り込みを重ねる間にどう分布したかを返す。**波形ヒストグラム(`:HISTogram`、12章)とは別サブシステム**。

- 有効化は `configure_measurement(histogram_enabled=true)`。対象は測定結果ビューで機器が選んだ項目(応答の `item` で分かる)。**実機実測**: 既に Frequency などが並んでいるとそちらが対象のままになるので、`clear_measurements` → 目的の項目だけを `measure` → 有効化、の順にする
- 応答はラベルの無い16個の文字列(`[["92","1","0","Vpp","4","23hits","4hits","5.31mV",...]]`)。**各位置の意味はガイドに無い**。実機の応答を `:HISTogram` の13ラベルと照合し、並びと値が一致した位置(6〜15番目: `sum` / `peaks` / `max` / `min` / `pk_pk` / `mean` / `median` / `mode` / `bin_width` / `sigma`。Max − Min = Pk_Pk で整合)だけにラベルを付けて `stats` に入れる。SI接頭辞は基本単位へ換算し、`*_unit` を併記する
- 意味の分からない位置(先頭の3値・5番目・最後の値)は `unlabeled` に生のまま返す。`raw` は常に返す
- 無効のときは統計を読まない(`raw` は空、`warnings` に理由)

**`:MEASure:COUNter`(3.17.25-27)は見送った**: 有効な 1kHz 信号(Vpp 0.32V)が見えている状態でも、`:MEASure:COUNter:VALue?` が `9.90E+37`(測定不能)のままで、動作を確認できなかった
---

## 15. トリガ種別(Phase M5)

MVPは Edge トリガのみだった。ガイド3.27には20種があり、**標準搭載の非シリアル12種**(video は issue #100 で追加)とシリアル5種を `configure_trigger` の `type` + `settings` で開放している(オプション必須の IIS / FlexRay / MIL-STD-1553 は導入済みのときだけ使える(issue #74、下記)。Video は issue #100 で追加)。

新Toolは増やしていない。種別ごとの引数差は `configure_decode` と同じ `settings` オブジェクトで吸収する。

### 種別と設定キー

| `type` | 捕まえられる現象 | `settings` のキー |
|---|---|---|
| `edge` | しきい値の交差(基本) | `source` / `level_v` / `slope`(rising/falling/either) |
| `pulse` | 幅が範囲外のパルス(**グリッチ**) | `source` / `level_v` / `polarity`(positive/negative)/ `when`(greater/less/between)/ `upper_width_s` / `lower_width_s` |
| `slope` | 遷移時間が範囲外のエッジ | `source` / `polarity` / `when` / `upper_time_s` / `lower_time_s` / `window`(a/b/ab)/ `level_a_v` / `level_b_v` |
| `timeout` | 一定時間エッジが来ない(**無応答・ハング**) | `source` / `level_v` / `slope` / `time_s` |
| `duration` | 状態の継続時間が範囲外 | `source` / `level_v` / **`pattern`(ch別のリスト。`["low","ignore","high","low"]`)** / `when`(greater/less/between/outside)/ `upper_time_s` / `lower_time_s` |
| `runt` | 振幅が足りないパルス(**信号品質**) | `source` / `polarity` / `when`(none/greater/less/between)/ `upper_width_s` / `lower_width_s` / `level_a_v` / `level_b_v` |
| `window` | 電圧帯からの逸脱・進入 | `source` / `slope` / `position`(exit/enter/time)/ `time_s` / `level_a_v` / `level_b_v` |
| `delay` | 2ソースのエッジ間時間が範囲外 | `source_a` / `slope_a` / `source_b` / `slope_b` / `when`(greater/less/between/outside)/ `upper_time_s` / `lower_time_s` / `level_a_v` / `level_b_v` |
| `setup_hold` | **セットアップ/ホールド違反** | `data_source` / `clock_source` / `slope` / `pattern`(high/low)/ `when`(setup/hold/both)/ `setup_time_s` / `hold_time_s` / `data_level_v` / `clock_level_v` |
| `pattern` | 複数chの論理状態の組み合わせ | `source` / `level_v` / **`pattern`(ch別のリスト。`["high","low","ignore","ignore"]`)** |
| `nth_edge` | アイドル後のN番目のエッジ | `source` / `level_v` / `slope` / `idle_time_s` / `edge_number`(1〜65535) |
| `video` | 映像信号の同期(issue #100) | `source`(CH1〜CH4)/ `polarity` / `mode`(`odd_field` / `even_field` / `line` / `all_lines`)/ `standard`(`pal_secam` / `ntsc` / `480p` / `576p` / `720p60`〜`720p24` / `1080p60`〜`1080p24` / `1080i60` / `1080i50`)/ `line`(規格の行数まで: PAL/SECAM・576p 625、NTSC・480p 525、720p 750、1080 1125。**超えると機器は黙って上限へ丸めるので送信前に拒否**)/ `level_v`。規格は行番号より先に送る |
| `uart` | RS232/UARTの**エラーフレーム・特定データ** | `source` / `level_v` / `polarity` / `when`(start/error/check_error/data)/ `baud_bps` / `user_baud_bps` / `data_bits`(5-8)/ `stop_bits`(1/1.5/2)/ `parity`(even/odd/none)/ `data` |
| `i2c` | I2Cの**NACK・特定アドレス/データ** | `clock_source` / `clock_level_v` / `data_source` / `data_level_v` / `when`(start/restart/stop/nack/address/data/address_data)/ `address_bits`(7/8/10)/ `address` / `direction`(read/write/both)/ `data_bytes`(1-5)/ `data` |
| `spi` | SPIの**特定コマンド・データ値** | `clock_source` / `clock_level_v` / `clock_slope` / `data_source` / `data_level_v` / `cs_source` / `cs_level_v` / `cs_polarity`(high/low)/ `when`(cs/timeout)/ `timeout_s` / `data_bits`(4-32)/ `data` |
| `can` | CANの**エラーフレーム・特定ID** | `source` / `level_v` / `baud_bps` / `signal_type`(can_h/can_l/rx_tx/differential)/ `when`(13種)/ `sample_point_percent` / `extended_id` / `define`(data/id)/ `data_bytes`(1-8)/ `data` |
| `lin` | LINの**エラー・特定フレーム** | `source` / `level_v` / `standard`(v1x/v2x/both)/ `baud_bps` / `sample_point_percent` / `when`(7種)/ `error_type`(sync/id/checksum)/ `frame_id`(0-63)/ `data` |
| `flexray`(FlexRay オプション) | FlexRay のフレーム・シンボル・エラー | `source` / `level_v` / `baud_bps` / `channel`(a/b)/ `when`(frame/symbol/error/tss)/ `position`(tss/fss/fes/dts)/ `frame_type`(null/sync/startup/any)/ `symbol`(cas/wus)/ `error_type`(header/trailer/decode/any) |
| `i2s`(Audio オプション) | I2S の特定データ値 | `clock_source` / `data_source` / `ws_source` / `clock_level_v` / `ws_level_v` / `data_level_v` / `clock_slope` / `alignment` / `when`(equal 等6種)/ `audio`(left/right/either)/ `data_bits`(4〜32)/ `user_bits`(4〜data_bits)/ `data` |
| `m1553`(Aero オプション) | MIL-STD-1553 の同期・データ・コマンド・ステータス・エラー | `source` / `when`(sync_break/data/command/status/error)/ `polarity` / `sync_type`(data/status/all)/ `error_type`(sync/error)/ `data_compare` / `data`(0〜65535)/ `level_a_v` / `level_b_v` |

**シリアルバストリガは `configure_decode`(6章)と対になる。** デコードは「読んで表にする」、トリガは「条件に合った瞬間に取り込む」で、**別サブシステム**(`:BUS<n>` と `:TRIGger`)。綴りも値域も別に確認してある — 例えば I2C のアドレス幅はデコード側が `:BUS<n>:IIC:ADDBits`、トリガ側が `:TRIGger:IIC:AWIDth`。

典型的な使い方: `configure_trigger(type="i2c", settings={"when": "nack"})` で NACK の瞬間だけ捕まえ、`configure_decode(protocol="i2c", event_table=True)` + `get_decode_result` でその前後のトランザクションを読む。

共通設定(種別に依らない): `sweep_mode`、`holdoff_s`(再アームまでの不感時間)、`coupling`(`dc` / `ac` / `lf_reject` / `hf_reject`。トリガ経路のフィルタ。ガイド3.27.2)、`noise_reject`(ノイズでトリガしにくくする。アナログchがソースのときだけ有効。3.27.6)。`get_trigger` も `coupling` / `noise_reject` を返す(プロファイル未宣言の機種では `null`。issue #99)。

**オプション必須の種別(`flexray` / `i2s` / `m1553`。issue #74)** は、ライセンスが導入済みのときだけ使える(プロファイルの `trigger_option_types`)。値域や意味がガイドで決まらない項目(FlexRay の ID 比較、I2S の DMIN / DMAX、1553 の DMIN / DMAX / DRTA / DBIT / WINDow、各種 CODE)は扱わない。I2S の `data` は `user_bits` の幅に丸められる(実機実測: 4ビットのまま 1000 を書くと 15)ので、`user_bits` も一緒に指定する。

### `get_trigger` の返却

- `type` — 現在の種別。**プロファイル未宣言の種別(オプション等)では機器の生トークンをそのまま返し、配下には1本も問い合わせない**(`get_decode_result` と同じ fail-safe)
- `source` / `level_v` / `slope` — **現在の種別のサブツリーに同名の項目があるときだけ**入る。2ソース・2レベルの種別(`delay` / `setup_hold` / `slope` / `runt` / `window`)では `null` になり、値は `settings` 側にある
- `settings` — 現在の種別のサブツリー項目一式
- `sweep_mode` / `status` — 従来どおり

**他の種別のサブツリーは1本も問い合わせない。**

### 実装上の注意(ガイドの罠)

1. **`:TRIGger:MODE` のトークンとサブツリー名が一致しない種別が2つある。**
   - `window`: MODEは **`WINDow`(単数)**、サブツリーは **`:TRIGger:WINDows`(複数)**
   - `setup_hold`: MODEは **`SETup`**、サブツリーは **`:TRIGger:SHOLd`**
2. **`when` の値域は種別ごとに違う。** 共有の対応表にすると値域外のトークンを送ってしまうため、プロファイルの方言キーを種別ごとに分けている(`trigger_pulse_when` / `trigger_duration_when` / `trigger_runt_when` / `trigger_delay_types`)
3. **同じ `POSitive` / `NEGative` でも意味が違う。** `polarity` はパルスの正負、`slope` はエッジの向き。方言も `trigger_polarities` と `trigger_edge_slopes` に分けている
4. **`window` の両エッジはガイドの Range欄が誤植。** 3.27.16.2 の Range欄は `RFALI`(大文字I)だが**実機は `-222` で拒否する**。Remarks欄の `RFALl`(小文字L)が正しく、他のトリガ(EDGE / TIMeout)と同じ綴り([verification/mho98-m4-m5.md](verification/mho98-m4-m5.md) で決着)
5. **`pattern` トリガと `duration` トリガの `pattern` は「ch別のリスト」**(ガイド3.27.12.1 / 3.27.13.2 の `<pch1>[,<pch2>[,<pch3>[,<pch4>]]]`)。単一の列挙値ではない。アナログch数までのリストを渡す。**読み戻しは機器が24個返す**ことがある(デジタル/MATH分)が、書けるのはアナログch分だけなのでそこまでに切っている
6. **`:TRIGger:LIN:DATA?` は2進のビットマスク文字列を返す**(`'01100100'`。未設定ビットは `X` で `'XXXXXXXX'`)。ガイドは「整数を返す」と書いているが実機は違う。**全て0/1なら整数へ、`X` を含むならマスク文字列のまま**返す。他プロトコル(CAN等)の `:DATA?` は素の整数
7. **種別を切り替えるとトリガレベルがサブツリー間で伝播する**(実測: window の `level_a_v` を触ったあと edge に戻すと `level_v` が変わっていた)。復元するときは**元の種別へ戻したうえでレベルも明示的に書き戻す**
8. **SPIは `CLK`/`SCL` と `MISO`/`SDA` が同義の別名**(ガイドの説明文が同一)。片方(`:CLK` / `:MISO`)だけを公開している — 両方出すと同じ設定に2つの入口ができる
9. **CURRbit / CODE(データのビット単位マスク)は意図的に未対応。** 「桁を選ぶ → その桁の値を 0/1/任意 に設定」という状態を持つ2コマンドの対で、デコードの `bit_sources` と同じくリスト値のキーが要る。`data` で「この値のとき」は表現できるため、必要になってから足す
10. **プロファイルゲートは「宣言された種別」で行う。** モジュールの項目表にあるだけでは足りない — 実機未検証の機種へ `:TRIGger:MODE PULSe` を送ってしまう。DHO系プロファイルは `edge` のみ宣言している

---

## 16. 取得モード(Phase M6・issue #52)

ノイズの乗った信号には平均化、見逃したくない過渡にはピーク検出、というように**取り込み方そのものをAIが選べる**ようにする(ガイド3.3)。

### `configure_acquisition` — SAFE_WRITE / Phase M6

| 引数 | 値 | SCPI |
|---|---|---|
| `mode` | `normal` / `peak` / `average` / `high_resolution` | `:ACQuire:TYPE` |
| `averages` | 2〜65536 の**2のべき乗のみ**(`average` モードで使われる) | `:ACQuire:AVERages` |
| `adc_bits` | `14` / `16`(**`high_resolution` モードでのみ設定可**) | `:ACQuire:BITS` |
| `memory_depth` | `"auto"` または点数(1000 / 10000 / 100000 / 1M / 10M / 25M / 50M / 100M / 125M / 200M / 250M / 500M)(issue #66) | `:ACQuire:MDEPth` |

- 未指定の項目は変更しない。1つも指定しなければ `INVALID_PARAMETER`
- メモリ深さ(実機実測): 上限は表示中のch数で決まり(1ch 500M / 2ch 250M / 3〜4ch 125M。実機で2ch → 250M、4ch → 125M を確認)、**超えた値はエラーなしで上限へ丸められる**ので `applied` を見る。**`"auto"` の読み戻しは実際の深さ(数値)**で、AUTO かどうかは読み取りでは区別できない。一覧外の値は送信前に `INVALID_PARAMETER`
- **送信順は `mode` → `averages` → `adc_bits` → `memory_depth` に固定**(`adc_bits` はモードが先に決まっていないと受理されない)
- 返却: `requested` / `applied`(read-back)/ `changed`
- 実機実測で判明した制約(いずれも**送信前に `INVALID_PARAMETER`** で弾く。機器のエラーキューを汚さない):
  - `averages` の非2のべき乗は `-200` で拒否される。ガイド3.3.1 の「近い2のべき乗へ切り下げ」は前面パネルのテンキー入力の話で、SCPIには当てはまらない
  - `adc_bits` は `high_resolution` 以外のモードでは同じ値でも `-200`。`mode` を同時指定しなければ現在モードを1回だけ読んで判定する
- プロファイル方言 `acquire_types`(必須ゲート)/ `acquire_bits`(分解能の選択肢)。未宣言の機種では送信ゼロで `UNSUPPORTED_FEATURE`

読み取りは `get_acquisition_state`(1章ではなく2章の既存Tool)に `mode` / `averages` / `adc_bits` / `memory_depth` として載る。

---

## 17. イベント検索(Phase M7・issue #56)

取り込んだ波形の中から条件に合うエッジ/パルスを機器に探させ、**各イベントの時刻を数値のリストで**受け取る(ガイド3.22)。人間なら画面をスクロールして探す作業が、AIには数値ループになる。検索条件は `edge` と `pulse` の2種のみ(シリアルバスのデータ値検索はガイドに無い。特定データを狙うのはシリアルバストリガの役割)。

### `configure_search` — SAFE_WRITE / Phase M7

| 引数 | 値 |
|---|---|
| `enabled` | 検索の有効/無効(`:SEARch:STATe`) |
| `mode` | `edge` / `pulse`(`:SEARch:MODE`) |
| `settings` | 種別ごとの条件(下表)。`mode` 省略時は現在の種別のサブツリーへ書く(`:SEARch:MODE?` を1本読む) |

| 種別 | `settings` のキー |
|---|---|
| `edge` | `source`(CH1〜CH4)/ `slope`(rising/falling/either)/ `threshold_v` |
| `pulse` | `source` / `polarity`(positive/negative)/ `when`(greater/less/between)/ `upper_width_s` / `lower_width_s` / `threshold_v` |

- **送信順は モード → 条件 → 有効化**(条件が揃ってから検索を走らせる)。pulse は `when` → 上限 → 下限
- 別種別のキーは送信前に `INVALID_PARAMETER`(`detail.allowed` に有効なキー)
- 返却: `requested` / `applied` / `changed` / `search`(設定後の `get_search_config`)
- 検索は取り込み済み波形に印を付けるだけで、取り込み条件にも出力にも触れない

### `get_search_results` — READ_ONLY / Phase M7

返却: `count`(全件数)/ `events_s`(各イベントの時刻。トリガ点基準の秒、古い順)/ `truncated`(`max_events` で打ち切ったか)/ `search`(現在の検索設定)。

- `max_events`(1〜1000、既定100)件まで読む。1件ごとに `:SEARch:VALue? n` を1本送る(実測約26ms/件)
- **取り込み中は拒否する(`SAFETY_POLICY_DENIED`)。先に `stop`。** 実機実測で、**範囲外の `:SEARch:VALue?`(0件時の `0` など)はSCPIサーバーを沈黙させる**ことが分かった。取り込み中は `COUNt?` と `VALue?` の間に件数が変わりうるため、停止中に限り、かつ `1..COUNt?` の範囲だけを読む
- 検索が無効なら値を1件も読まずに `count: 0`
- `:SEARch:EVENt`(イベントへの移動)は使わない。実機で書き込みが読み戻しに反映されないことがあった
- プロファイル方言 `search_modes`(ゲート)/ `search_edge_slopes` / `search_pulse_polarities` / `search_pulse_when`。未宣言なら送信ゼロで `UNSUPPORTED_FEATURE`

---

## 18. Pass/Fail(マスク)試験(Phase M7・issue #57)

現在の波形から許容幅つきのマスクを作り、以後の各フレームがマスクに収まるかを機器に数えさせる(ガイド3.15)。合否件数が**整数で**返るので、ポーリングだけで長時間の無人監視ができる。背面 [AUX OUT] への出力(`:MASK:OUTPut:*`)は対象外。

### `configure_mask` — SAFE_WRITE / Phase M7

| 引数 | 値 | SCPI |
|---|---|---|
| `enabled` | 試験機能の有効/無効 | `:MASK:ENABle` |
| `source` | CH1〜CH4 | `:MASK:SOURce` |
| `x_margin` / `y_margin` | マスクの水平/垂直の余白 | `:MASK:X` / `:Y` |
| `create` | true でその時点の波形からマスクを作る(一発動作) | `:MASK:CREate` |
| `reset` | true で合否カウンタを0に戻す(一発動作) | `:MASK:RESet` |
| `running` | 試験の開始/停止 | `:MASK:OPERate RUN\|STOP` |

- **送信順は上の表の順に固定**(余白はマスク生成より前、リセットは開始の直前)
- 返却: `requested` / `applied` / `mask`(設定後の `get_mask_result`)
- 実機実測:
  - 試験が無効だと `:MASK:CREate` は `-200`(沈黙はしない。`SCPI_ERROR` として返る)
  - **不合格のフレームが出ると、マスク試験と取り込みの両方が止まる**(本体の Stop on Fail 相当。ガイドにSCPIは無い)。続けるには `run` の後に `configure_mask(running=true)`(`run` だけでは取り込みは再開するがマスク試験は止まったまま)
  - 余白の単位はガイド上 div だが、**実機の既定値は 2.4 / 4.8 と読める**(ガイドの既定は 0.24 / 0.48 div)。2.8 も受理し、最小付近は丸められる(X 0.005 → 0.1、Y 0.36 → 0.4)。ホスト側では値域を決め打ちせず、read-back(`applied`)を返す
  - `:MASK:OPERate STOP` してもカウンタは残る。`:MASK:CREate` と `:MASK:RESet` で0に戻る
- プロファイルの capability `mask_test`。未宣言なら送信ゼロで `UNSUPPORTED_FEATURE`

### `get_mask_result` — READ_ONLY / Phase M7

返却: `enabled` / `running` / `source` / `x_margin` / `y_margin` / `total` / `passed` / `failed` / `acquisition_running`(不合格で取り込みが止まったかどうかを見分けるため)。

---

## 19. 設定の一括保存・復元(issue #72)

機器の設定一式(`:SYSTem:SETup`、ガイド3.24.20)をホストのファイルへ保存し、後で書き戻す。たくさんの設定を変える前に保存しておけば、元へ戻せる。

### `save_setup` — READ_ONLY

`path`(省略時はデフォルト保存先の `scope_setup_<ミリ秒までの時刻>.stp`。同じ秒に続けて保存しても上書きしない)へ保存し、`saved_path` / `size_bytes` を返す。保存先は `capture_screenshot` と同じ許可ルート規約に従う。機器の設定は変えない。

### `restore_setup` — RESTRICTED_WRITE

`path` のファイルを書き戻す。**現在の設定がすべて置き換わる**ので承認(confirmトークン)が必要。

- 読込元も許可ルート内に限る(外なら `INVALID_PARAMETER`)
- 承認(confirmトークン)は**ファイルの中身(SHA-256)**に結びつく。承認を求めた後でファイルが差し替わったら、その承認では復元しない
- 復元は取り込み条件も書き換えるので、待機中の `single` / `force_trigger` には割り込みとして扱われる(`interrupted: true`)
- 承認より前に、中身が**壊れていない設定ファイルか**を確かめる(実機実測のヘッダ: 先頭4バイトが9バイト目以降の CRC32(LE)、次の4バイトが全体長−8(LE))。合わなければ送らない。上限 256KB。**どの機種で保存したかは判別できない**(ヘッダに機種を示す値が無い)ので、同じ機器で `save_setup` したファイルだけを使う前提
- 返却: `result` / `note` / `timebase`(復元後の時間軸)
- 実機実測: 応答はガイドの言う ASCII ではなくバイナリ(約3KB)。書き戻しは約1.7秒で終わり、時間軸などが保存時の値へ戻る
- capability `system_setup` と方言 `setup_header`(mho98 のみ)

---

## 20. ロジックアナライザ(issue #86)

デジタルch D0〜D15(ロジックプローブ)の設定。**デジタル波形の点列そのものは取り出せない**(`:WAVeform:SOURce D0` は実機で `-200`。ガイド3.28.1 の値域も CH / MATH のみ)。観測は D0〜D15 をソースにした `configure_decode` / `configure_trigger` / `configure_meter`(カウンタ)と `capture_screenshot` で行う。

### `configure_logic_analyzer` — SAFE_WRITE

| 引数 | 型 | 説明 |
|---|---|---|
| `enabled` | bool | LA 機能の有効化(`:LA:ENABle`) |
| `pods` | object | ポッドごとの設定 `{"1": {"enabled": true, "threshold_v": 1.65}}`。POD1 = D0〜D7、POD2 = D8〜D15。しきい値 −15〜15V(3.3V ロジックなら 1.65V) |
| `channels` | object | chごとの設定 `{"D3": {"enabled": false, "label": "SDA"}}`。ラベルは英数字と `_ . + -`(空白不可) |
| `active` | string | 強調表示するch(`D0`〜`D15`) |
| `autosort` | string | 上からの並び順 `d0_d15` / `d15_d0` |
| `size` | string | 表示サイズ `small` / `medium` / `large`(`large` は有効なchが8本以下のときだけ。超えると機器が `-222` で拒否) |

- 未指定の項目は変えない。何も指定しなければ `INVALID_PARAMETER`。不正な値が1つでもあれば1コマンドも送らない
- `pods` / `channels` は **LA が有効なときだけ**指定できる(`enabled=false` と一緒、または `enabled` 省略で機器が無効なら `INVALID_PARAMETER`)。無効のあいだは読み戻しが全て 0 になり、効いたか確かめられないため。同じポッド・chを2通りの書き方で重複指定しても `INVALID_PARAMETER`
- ラベルの長さに上限は設けない(ガイドに記載なし。実機は36文字をそのまま受け付けた)
- **送る順は固定**: LA 全体 → ポッド → ch → アクティブch → 並び順 → サイズ。実機実測: **ポッドの表示を切り替えるとそのポッドの8chが揃って切り替わる**ので、chの指定はポッドの後に送る。サイズは有効なch数に依存するので最後に送る
- 返却: `requested` / `applied`(読み戻した値。引数と同じ形)/ `changed`

### `get_logic_analyzer` — READ_ONLY

`enabled` / `active` / `autosort` / `size` / `pods`(`{"1": {"enabled", "threshold_v"}}`)/ `channels`(`{"D0": {"enabled", "label"}}`)を返す。**LA が無効のあいだはポッド・chの有効が全て `false` と読める**(有効に戻すと元の状態に戻る。実機実測)。

- capability `logic_analyzer` と方言 `la_autosort` / `la_sizes`(mho98 のみ)。ch数は `digital_channels`
- 実機所見は [verification/mho98-m6.md](verification/mho98-m6.md) §18

---

## 21. 波形の録画・再生(issue #97)

機器はトリガごとのフレームを内部メモリに録画できる(ガイド3.19)。**録ったフレームを選ぶと `:WAVeform:DATA?` がそのフレームを返す**(実機で確認。V-1)ので、`capture_waveform` / `analyze_waveform` で過去のフレームを数値として調べられる。間欠的な異常を「録っておいて後から探す」使い方ができる。

### `configure_recording` — SAFE_WRITE

| 引数 | 説明 |
|---|---|
| `enabled` | 録画機能の有効化(`:RECord:WRECord:ENABle`)。**有効に切り替えると、それまでに録ったフレームは消える**(実機実測。返却に `warning`)。有効なときに有効を書いても消えるので、今の値と同じなら書かない |
| `frames` | 録るフレーム数。1〜`max_frames`(メモリ深さで決まる。10k点で 31744)か `"max"` |
| `interval_s` | フレーム間隔 10ns〜1s。実測の間隔は設定より数%長い(0.1s → 約0.106s) |
| `completion_beep` | 録り終えたときのブザー(`:RECord:WRECord:PROMpt`。初期値 ON。issue #104) |

### `record` — SAFE_WRITE

`action` が `"start"` で録画を始め、`"stop"` で止める。録画が無効なら送信前に `INVALID_PARAMETER`。`wait_s` を渡すと録り終えるまで待ち、`completed`(録画が止まり、設定したフレーム数を録り終えた)/ `interrupted`(待っている間に別の呼び出しが録画を止めた等)を返す。**録り終えると取り込みは STOP になる**(`run` で再開)。

### `get_recording` — READ_ONLY

`enabled` / `recording` / `frames` / `interval_s` / `completion_beep` / `max_frames` / `recorded_frames` / `current_frame` / `current_time_s`(先頭フレームからの秒。録ったフレームが無ければ `null`)。

### `select_recorded_frame` — SAFE_WRITE

`frame`(1〜`recorded_frames`)を選ぶ。返却は `frame` / `time_s` / `recorded_frames`。以後の `capture_waveform` / `analyze_waveform` はそのフレームを読む。**フレームの時刻は選んでから約0.3秒たたないと更新されない**(実機実測。それより早く読むと前のフレームの時刻)ので、方言 `record_frame_settle_s`(mho98: 0.35秒)待ってから読む。波形そのものは直後でも正しい。

- capability `recording`(mho98 のみ)。実機所見は [verification/mho98-m6.md](verification/mho98-m6.md) §23

---

## 22. 機器の時刻の設定(issue #10)

### `set_device_clock` — RESTRICTED_WRITE

機器の日付と時刻(`:SYSTem:DATE` / `:TIME`。ガイド3.24.4-5)を書く。機器の時計は**タイムゾーンを持たない壁時計**なので、何時に合わせるかを次のどれかで決める:

| 引数 | 動作 |
|---|---|
| (省略) | **機器の今のタイムゾーンを保ったまま**ホストの時計に合わせる。今のずれを15分単位に丸めて時差とみなす(±2分を超えて時差に見えなければ `INVALID_PARAMETER` で `utc_offset` か `time` の指定を求める) |
| `utc_offset` | `+09:00` 形式(−12:00〜+14:00)。UTC の今にその時差を足した時刻にする |
| `time` | `2026-01-31T12:00:00` 形式の壁時計(タイムゾーンなし、1900〜2100年)。その時刻にする |

- 機器全体の設定を変えるので**承認(confirm トークン)が要る**。引数の検証と時差の推定は承認より前に済ませ、承認前は1コマンドも書かない。書く時刻は承認後に計算し、ホストの時計が次の秒に変わる瞬間まで待ってその秒を書く(機器は秒単位でしか持てない。秒未満を切り捨てると1〜2秒遅れる)
- 返却: `requested`(書こうとした時刻)/ `applied`(読み戻した時刻)/ `utc_offset`(使った時差。`time` 指定なら `null`)。2秒以上ずれていれば `warning`
- 書く順は**時刻 → 日付**(日付を先に書くと、書く間に機器の日付が変わったとき1日ずれる)。読み戻しが2秒以上ずれていれば1回だけ書き直す
- 時差の推定: ずれを15分単位に丸めた分を機器とホストの**相対**の時差とみなし(7.5分未満なら時差なし = ただの時計のずれ)、ホストの時差を足して機器の時差にする。丸めの残りが2分を超える、または結果が −12:00〜+14:00 の外なら指定を求める
- 時計の確認(ずれの検出)は `get_capabilities` / `capture_screenshot` の `clock`(issue #54)
- capability `system_clock_write`(mho98 のみ)

---

## 23. 表示の設定(issue #101)

### `configure_display` — SAFE_WRITE

| 引数 | 説明 |
|---|---|
| `persistence` | 残光時間(`:DISPlay:GRADing:TIME`)。`min` / `0.1` / `0.2` / `0.5` / `1` / `2` / `5` / `10`(秒)/ `infinite`。`infinite` にすると一度描いた波形が残り続け、まれなグリッチも後で `capture_screenshot` に写る |
| `wave_brightness` | 波形の輝度 1〜100 |
| `grid` | `full`(目盛りと座標)/ `half`(座標だけ)/ `none` |
| `grid_brightness` / `cursor_brightness` | グリッド / カーソルの輝度 0〜100 |
| `rulers` / `ruler_tracking` | 目盛り(ルーラー)の表示 / 波形の座標への追従 |
| `color_grade` | 出現頻度で色分けするカラーグレード表示 |
| `freeze` | 波形の一時停止(`:WHOLd`) |
| `clear` | true なら設定の後に画面の波形を消す(`:DISPlay:CLEar`。残光を溜め直すとき) |

- 返却: `requested` / `applied`(読み戻し)/ `cleared` / `changed`。`:DISPlay:TYPE`(VECTors のみ)は扱わない

### `get_display` — READ_ONLY

上の9項目を返す。capability `display_settings`、方言 `display_persistence` / `display_grids`(mho98)

---

## 24. ブザー(issue #104)

### `configure_beeper` — SAFE_WRITE

`enabled`(bool)でブザー(キー音・警告音。`:SYSTem:BEEPer`。ガイド3.24.3)を ON / OFF する。返却は `requested` / `applied` / `changed`。今の状態は `get_capabilities` の `hardware.beeper` で読める。録画完了のブザーは別の設定で、`configure_recording(completion_beep=...)` で切り替える(`get_recording` の `completion_beep`)。capability `beeper`(mho98)

---

## 25. ボード線図(issue #102)

内蔵 AFG から掃引する正弦波を被測定回路へ出し、入力ch / 出力chの比からゲインと位相の周波数特性を描く(ガイド3.5)。**結果を数値で読むクエリは無い**ので、`capture_screenshot` で画面を見る。ライセンスは不要。

### `configure_bode_plot` — SAFE_WRITE

`sweep_type`(`log` / `linear`)/ `input_channel` / `output_channel`(CH1〜CH4、**同じchは不可**。機器は `-222`)/ `start_hz`(10Hz〜3MHz)/ `stop_hz`(100Hz〜30MHz。**終了は開始の10倍以上**)/ `points_per_decade`(10〜100)/ `amplitude_v`(掃引振幅 0.02〜10V。`:VOLTage ALL,<amp>`)/ `gain_curve` / `phase_curve`(曲線の表示)。実行はしない。**掃引中はどの項目も変えられない**(送信前に `INVALID_PARAMETER`。承認した信号を承認なしで変えさせないため。曲線の表示は機器なら掃引中でも切り替わるが、規則を1つにするため同じく拒否する)。

- 実機実測: 開始と終了が1桁に満たないと、機器は**エラーなしで**開始を終了の1/10へ(終了を書けば開始の10倍へ)丸める。送信前に拒否し、途中で丸められないよう送る順を決める(開始を今の終了より上へ動かすときは終了を先に送る)
- 入力と出力の入れ替え(CH1/CH2 → CH2/CH1)は、途中で同じchにならないよう出力をいったん空きchへ移してから送る

### `run_bode_plot` — DANGEROUS_WRITE

ボード線図を有効にして掃引を始める。**AFG の出力に信号が出る**ので承認が要る。実機実測: **入力/出力chの縦軸と結合(AC)、時間軸、メモリ深さを書き換え、AFG の出力を切る**(有効にすると AFG2、止めると AFG1 も OFF)。掃引は1点あたり約1.5秒。先に `save_setup` しておけば `restore_setup` でチャンネル・時間軸・メモリ深さは戻るが、**AFG の出力状態は戻らない**(`enable_afg` で入れ直す)。承認トークンは発行時のボード線図の設定(振幅・周波数・ch)に束縛し、承認文に振幅と周波数範囲を出す。承認の後に設定を変えるとトークンは使えない(`enable_afg` と同じ)。掃引を始められなければボード線図を無効へ戻し、始めた後の読み戻しに失敗したら止めて無効にしてから失敗を返す。掃引中は取り込みをボード線図が使うので、`stop_bode_plot` までは `run` / `stop` / `single` / `force_trigger` を呼ばない(返却の `note` でも伝える。サーバー側では止めない: 呼び出しごとに状態を問い合わせる通信が増えるうえ、掃引中の `:STOP` などの挙動は実機で確かめていない)。

### `stop_bode_plot` — SAFE_WRITE / `get_bode_plot` — READ_ONLY

止めて無効にする(止めるのに失敗しても無効にはしてみる)/ 設定と `enabled` / `running`。capability `bode_plot`、方言 `bode_sweep_types`(mho98)

### 見送り: `:NAVigate`(issue #103)

検索ナビゲーション(`:NAVigate:SEARch:STARt` / `NEXT` / `BACK` / `END`)は実機で**常に `-200`**(停止中・検索結果ありでも)。時間ナビゲーションは停止中だけ動くが画面のスクロールにすぎない。イベントへの移動は `get_search_results` の時刻を `configure_timebase(position_s=...)` に渡せば足りるので、Tool は作らない

