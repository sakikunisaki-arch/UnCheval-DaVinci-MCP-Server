# UnCheval-DaVinci-MCP-Server

[English](README.md) | 日本語

DaVinci Resolve Studio（21 以降）の **編集作業** と **クリップ管理** を行うためのローカル MCP (Model Context Protocol) サーバーです。  
デスクトップアプリ UnCheval の sibling MCP server です。単独でも、**Antigravity** と **LM Studio**（ローカル LLM）から使えます。

Blackmagic Design とは関係のない、独立したプロジェクトです。DaVinci Resolve は Blackmagic Design の商標です。

## 特徴（ローカルLLM / LM Studio 向け設計）
* **完全オフライン起動 (stdio)**: `.venv\Scripts\python.exe` 直接起動のため、起動遅延やネットワークアクセスがありません。
* **フラットで誤呼び出ししにくい23ツール**: ローカル LLM でも正しく呼び出せるよう、ツールの数、引数、戻り値を小さくしています。
* **秒数（`position_sec`）とフレームの両対応**: タイムライン先頭からの秒数で直感的に配置・移動・トリミング・マーカー操作ができます。
* **自動再接続 & 構造化エラー**: DaVinci Resolve再起動後も自動再接続し、エラー時は復旧ヒント付きのJSONを返します。
* **安全ガード**: メディアプールからのクリップ削除は `confirm=True` が必須です。編集は、できないことを前もって断り、結果を読み戻して知らせます（[編集の動き](#編集の動き)）。

## 前提条件
1. **DaVinci Resolve Studio** が起動していること。Windows 11 の 21.1.2 で確かめました。macOS と Linux の場所も入れてありますが、動作はまだ確かめていません。
2. DaVinci Resolve の **環境設定 (Preferences) > システム (System) > 一般 (General) > 外部スクリプト使用 (External scripting using)** が **`ローカル (Local)`** になっていること。
3. [uv](https://docs.astral.sh/uv/)。Python は 3.12 を使い（3.11 でも動きます）、なければ uv が用意します。

## 準備
このフォルダーで次を実行します。必要なものが入った `.venv` ができます。

```powershell
uv sync --python 3.12
```

UnCheval で使うときは、このフォルダーを `UnCheval-DaVinci-MCP-Server` という名前のまま、UnCheval のフォルダーと並べて置きます。アプリが自動で見つけます。

## 提供ツール一覧（全23ツール）

### 状態確認・ナビゲーション
| ツール名 | 機能 |
| :--- | :--- |
| `resolve_get_status` | バージョン・現在ページ・プロジェクト（再生FPS・解像度含む）・タイムライン一覧・FPS・プレイヘッド取得 |
| `resolve_open_page` | ページ切り替え (`media`, `photo`, `cut`, `edit`, `fusion`, `color`, `fairlight`, `deliver`) |
| `resolve_save_project` | 現在のプロジェクトを保存 |

### クリップ管理（メディアプール）
| ツール名 | 機能 |
| :--- | :--- |
| `mediapool_list_bins` | ビン（フォルダ）階層とクリップ数一覧 |
| `mediapool_list_clips` | 指定ビン／配下ビンのクリップ一覧（検索フィルタ・件数上限対応） |
| `mediapool_create_bin` | 新規ビン作成（同名ビンがあれば既存を返す冪等設計） |
| `mediapool_import_media` | ローカルファイル／フォルダをメディアプールへインポート |
| `mediapool_move_clips` | クリップを指定ビンへ移動 |
| `mediapool_update_clip` | リネーム・クリップカラー・フラグ・In/Out点・メタデータ更新 |
| `mediapool_delete_clips` | クリップ削除（`confirm=True` 必須）。タイムラインを指定すると編集ごと消えるので、`warnings` で知らせる |

### タイムライン管理
| ツール名 | 機能 |
| :--- | :--- |
| `timeline_create` | 新規タイムライン作成（任意 `fps` / `width` / `height` / `scan_type` / `drop_frame` / `start_timecode` / 初期クリップ対応）。作成後に読み戻し、指定と違えば取り消してエラーを返す。fps の合わないクリップと、映像と音声でイン点が違うクリップは、作成の前に断る |
| `timeline_switch` | 名前指定でアクティブタイムライン切り替え |
| `timeline_get_overview` | トラック構成・配置済みクリップ（`item_id`, 秒数, フレーム等）・マーカー一覧取得 |
| `timeline_manage_track` | トラックの追加・削除・リネーム・有効/無効・ロック制御。一緒に消えたクリップを知らせる |

### タイムライン編集作業
| ツール名 | 機能 |
| :--- | :--- |
| `edit_add_clips` | メディアプールのクリップをタイムラインに追加（位置・トラック・ソースIn/Out指定可）。上書きはしない |
| `edit_move_clip` | タイムラインクリップの移動（秒/フレーム・トラック変更・リンク連動）。行き先は上書きする |
| `edit_trim_clip` | クリップの開始点・終了点をトリミング（秒/フレーム指定・リンク連動） |
| `edit_delete_clips` | 指定したクリップだけを削除（リップル削除対応）・全ギャップ削除 |
| `edit_clip_properties` | 変形（Zoom/Pan/Tilt/Rotation）・不透明度・音量・速度・フェード・有効/無効・カラー設定 |
| `edit_add_transition` | トランジション追加（Cross Dissolve 等） |
| `edit_markers` | タイムライン／クリップ／メディアプールへのマーカー追加・削除・一覧 |
| `edit_playhead` | プレイヘッド位置の取得・移動（タイムコードまたは秒数指定。ドロップフレーム・インターレース対応） |
| `edit_ripple_delete_silence` | 音声クリップの無音区間を自動リップルカット |

## 編集の動き
Resolve は、頼んだとおりにならなくても成功と返すことがあります。そのため、編集の前に調べて、できないことは断ります。編集の後は読み戻して、違いを知らせます。

* **断ったとき**: `ok: false` と理由（`error`）を返します。何も変わっていません。
* **結果が違ったとき**: `ok: false` と、頼んだ位置といまの位置を返します。変わった分は、そのまま残ります。
* **`warnings`**: 頼んだことはできたうえで、ほかに変わったものを知らせます（上書きや切り取りを受けたクリップ、残った音声など）。
* **配置**: 上書きはしません。映像は `track_index` のトラックへ、音声はその番号から1本ずつ順に入ります。どれか1本でも空きが足りなければ、置かずに、空いている長さを返します。位置を省くと、使うトラックの最後のクリップの後ろに置きます。
* **イン点とアウト点**: 範囲を省くと、素材のイン点からアウト点まで（なければ全体）を置きます。映像と音声でイン点が違う素材は、Resolve が離して置くので断ります。範囲を指定するか、`media_type` で映像と音声を分けて置きます。
* **移動と、のばすトリム**: 行き先にあるクリップを上書きし、その名前を `warnings` に出します。
* **トリム**: リンクしたクリップも、同じ長さだけ変わります。音声が映像より先に始まる編集でも、そのずれは変わりません。素材が足りないときは、途中までのばさずに断ります。「単色」などのジェネレーターと字幕は、スクリプトからトリムできません。Text+ は、短くした分だけ元に戻せます。
* **削除**: `item_ids` に入れたクリップだけを消します。リンクした音声も消すには、その `item_id` も入れます。`ripple` を付けると、消したクリップの時間をすべてのトラックから切り取るので、テロップや音楽も切れます。
* **ギャップ詰め**: マーカーは、クリップと一緒に動きます。ギャップの中にあったマーカーは、詰めた長さだけ前へ動くので、別のクリップの上に移ります。移った先のコマにマーカーがあれば上書きし、先頭より前になるマーカーはなくなります。どのマーカーかを `warnings` に出します。
* **ロックしたトラック**: 対象のクリップがロックしたトラックにあれば断ります。リップル削除とギャップ詰めでは、ロックしたトラックだけが動かないので、どこからずれるかを `warnings` に出します。
* **フレームレート**: 23.976 / 29.97 / 59.94 fps の素材は、24 / 25 / 30 / 50 / 60 fps のタイムラインには置けません。逆も同じです。Resolve が、指定と違う場所の映像を置くためです。例外として、25 fps と 50 fps の素材は、どのタイムラインにも置けます。静止画と音声ファイルには、制限がありません。
* **順番と間隔**: 同時に呼ばれても1つずつ実行し、変更のあとは 0.3 秒空けます。空けずに続けたとき、Resolve が落ちたことがあるためです。

## インターレースとドロップフレーム
1080 59.94i（29.97 DF）のタイムラインは、`timeline_create` に次の引数を渡して作成します。

```json
{"name": "OA_v1", "fps": 29.97, "width": 1920, "height": 1080, "scan_type": "interlaced", "drop_frame": true, "start_timecode": "01:00:00;00"}
```

* **`scan_type`**: `interlaced`（50i / 59.94i / 60i、上位フィールド先行）または `progressive`。省略すると、走査方式は Resolve まかせになります。
* **`fps`**: `interlaced` のとき、59.94i は 29.97 と 59.94 のどちらで指定しても同じです。Resolve はインターレースのタイムラインをフィールドで数えるため、戻り値の `fps` は 59.94 になります。
* **タイムコードの末尾はフィールド番号**: Resolve の API では、59.94i の末尾2桁は 00〜59 で、1フレームに2つずつ進みます（4秒と20フレームは `00:00:04;40`）。`edit_playhead` の `timecode` もこの番号で指定します。`offset_sec` で指定すれば換算はいらず、必ずフレームの先頭に移動します。
* **秒で指定する位置**: `edit_add_clips` と `edit_move_clip` の `position_sec` は、いちばん近いフレームの先頭になります。`record_frame` と `start_frame` は、フィールドで数えた番号をそのまま使うので、偶数で指定します。
* **トリムの長さ**: `edit_trim_clip` の秒の指定は、いちばん近いフレーム数になります。`trim_start_frames` と `trim_end_frames` はフィールドの数なので、偶数で指定します。映像を奇数でトリムする指定は断ります。
* **ドロップフレーム**: `drop_frame` を使えるのは 29.97 / 59.94 fps だけです。`start_timecode` を `;` 付きで書くときは `drop_frame` も `true` にします。インターレースの `start_timecode` は、末尾を 00 にします。
* **読み戻し**: 作成後に fps・解像度・走査方式・ドロップフレーム・開始タイムコードのうち指定したものを読み戻し、違っていればタイムラインを削除して `ok: false` を返します。プロジェクトの設定は元に戻し、変わったまま残った項目があれば `warnings`（失敗時は `error`）に書きます。

---

## テスト
Resolve なしで動く単体テストです。実際の Resolve には接続しません。

```powershell
.venv\Scripts\python.exe -m unittest discover -s tests
```

`tests/verify_mcp.py` は別物で、起動中の Resolve で**開いているプロジェクト**にタイムラインとマーカーを作り、確認後に削除します。必ずテスト用のプロジェクトを開いてから実行してください。

---

## Antigravity での設定
`~/.gemini/config/mcp_config.json` に `configs/antigravity_mcp.json` の内容を登録します。`C:\\path\\to` は、このフォルダーの場所に書き換えます。

## LM Studio での設定方法
1. LM Studio（MCP対応バージョン）を開き、右側の **Program（または Integrations / MCP）** タブから **`Edit mcp.json`** を開きます。
2. `configs/lmstudio_mcp.json` の内容を `mcpServers` に加え、`C:\\path\\to` をこのフォルダーの場所に書き換えて保存します。
3. **Tool Use（関数呼び出し）対応のローカルモデル**（Qwen3、Llama 3.3、Gemma、Mistral など）をロードし、チャットで DaVinci Resolve ツールを有効にして指示を出します。

### ローカルLLM向け推奨システムプロンプト例（LM Studio）
```text
あなたはDaVinci Resolve StudioをMCPツール経由で操作する動画編集アシスタントです。
編集作業の前に必ず resolve_get_status や timeline_get_overview / mediapool_list_clips を呼んで最新の clip_id / item_id とFPSを確認してください。
削除などの破壊的操作を行う前は、対象を明確にして慎重に実行してください。
ツールの結果で ok が false のときは error の理由を、warnings があるときはその内容を、必ずユーザーに伝えてください。
```

## ライセンス
MIT ライセンスです。[LICENSE](LICENSE) を見てください。

必要な部品（MCP Python SDK など。`uv.lock` にあります）は、このリポジトリに含めていません。準備のときに、それぞれの公式の配布元からダウンロードします。ライセンスは、それぞれのものに従います。`DaVinciResolveScript` は DaVinci Resolve の一部で、インストール済みのものを読み込みます。
