# Strata バックエンド (KoboldCpp 代替) 追加

日付: 2026-12-11

## 目的

Python 3.10 以上で動く LLM サーバー [zapabob/Strata](https://github.com/zapabob/Strata) を
KoboldCpp の代わりに使えるようにする。KoboldCpp API を話す EasyNovelAssistant 側を
変更せずに済むよう、KoboldCpp API 互換ブリッジで面を合わせる。

## 実装

- `EasyNovelAssistant/src/strata_backend.py` (新規)
	- 標準ライブラリのみ (Python 3.10+) の KoboldCpp API 互換 HTTP ブリッジ `StrataKoboldBridge`。
	- 対応エンドポイント: `/api/v1/model`, `/api/v1/generate`,
	  `/api/extra/generate/stream` (Kobold 形式の NDJSON `{"token": ...}`),
	  `/api/extra/generate/check`, `/api/extra/abort`。
	- 生成は Strata の OpenAI 互換 `/v1/chat/completions` をストリーミング消費して
	  変換する。ChatML / Llama2 / Vicuna / Gemma / Fugaku で包まれたプロンプトは
	  role 付き messages に分解して送る。
	- 起動済み Strata サーバーは ready ファイル
	  (`%LOCALAPPDATA%\Strata\runtime\*.ready.json` の `{"api_state","api_url"}`) から
	  自動検出する。なければ `strata serve --profile <run config json>` を起動する
	  (`%LOCALAPPDATA%\Strata\install\*.json`、または `PATH` / 既定インストール先の
	  `strata.cmd`)。
	- API キーは run config json の `api_key` で指定されるため、キーがない場合は
	  自動生成キーを注入した派生プロファイル (`*-ena.json`) を作って serve する。
	  元のプロファイルは書き換えない。
	- 単体起動も可能:
	  `python strata_backend.py --listen-port 5001 --upstream http://127.0.0.1:8095`
- `EasyNovelAssistant/src/kobold_cpp.py`
	- `llm_backend: "strata"` を追加 (`KOBOLDCPP` / `HYPURA` / `STRATA`)。
	- `KoboldCpp.launch_server()` の strata 経路: 接続先解決 (設定値 or 自動検出) →
	  401 なら自分でサーバーを起動 → ブリッジを `koboldcpp_host:koboldcpp_port`
	  (既定 127.0.0.1:5001) で立てて `/api/v1/model` が応答するまで待機。
	- `generate_stream()` が strata でも Hypura と同じ Kobold ストリームを使える。
- `EasyNovelAssistant/src/generator.py`
	- ストリーミング バックエンド判定を `is_stream_backend()` に統一し、
	  strata 選択時も生成中のテキストが逐次表示されるようにした。
- `EasyNovelAssistant/src/menu/setting_menu.py`
	- `設定` メニューに `Strata` バックエンドと
	  `Strata 実行ファイル / プロファイル / 接続先URL / APIキー / サーバーポート`
	  の設定項目を追加。
- `config.json`
	- `llm_backend: "strata"`, `strata_port: 8095` を設定。
- `Run-EasyNovelAssistant-Strata.bat` (新規): KoboldCpp 用ランチャーの Strata 版。
- `README.md`: LLM バックエンド切り替えに Strata の説明を追加。

## 動作確認

- `pytest EasyNovelAssistant/tests` → 56 passed, 1 skipped (Python 3.12 venv)。
- 全差分ソースを Python 3.10.20 (`py -3.10 -m py_compile`) でコンパイル確認。
- Strata 本体の `--engine mock` を 18095 で起動し、Python 3.10 でブリッジを 15001 で起動:
	- `GET /api/v1/model` → `{"result": "<model_id>"}` (KoboldCpp と同一形状)
	- `POST /api/v1/generate` → `{"results":[{"text": ...}]}`
	- `POST /api/extra/generate/stream` → `{"token": ...}` の NDJSON
	- `GET /api/extra/generate/check` / `POST /api/extra/abort` → 正常応答
- 実機の `Context()` + `KoboldCpp()` で headless 起動確認:
	- ready ファイルから起動中サーバー (127.0.0.1:8081) を検出 → API キー要求 (401) →
	  自前サーバー起動にフォールバック → プロファイル未設定なら候補一覧付きの
	  エラーメッセージを返す。

## 実機 E2E 回帰 (2026-12-11)

`tools/e2e_strata_regression.py` を追加し、実機で通し回帰を実施した。
実 Strata サーバー (`strata serve --engine mock`、GPU不要) を 18095 に起動し、
実アプリ経路 (`Context` → `KoboldCpp.launch_server` → bridge 5001) で検証。

結果: **22 passed / 0 failed** (exit code 0)。合わせて `pytest` は 56 passed / 1 skipped。

- T1: 実 Strata サーバー起動 (config 既定プロファイル
  `strata-qwen4-35b-a3b-uncensored-v2-ad-q4_k_m.json` + mock engine で動作、
  model_id を返す)。プロファイル起動失敗時は `strata-inkling-2-mini-gsq-rco-iq3_s.json`
  にフォールバック。
- T2: `backend=strata` / `is_stream_backend()` / `display_backend_name()=="Strata"` /
  `launch_server()` エラーなし / `get_model()` が model_id を返す。
- T3: `/api/v1/generate`・`/api/v1/model`・`/api/extra/abort` の応答形状が
  KoboldCpp と同一。ストリーム生成 (`generate_stream` + on_token) は複数トークンの
  逐次配信・結合一致・`check()` での取得を確認。
- T4: 実機の既存 Strata サーバー (8081) を ready ファイルから自動検出し、
  API キー要求 (401) を正しく `unauthorized` と判定。
- T5: bridge 停止・自分のサーバー停止 (`taskkill /T` でツリーごと) 後に
  5001/18095 とも解放を確認。ユーザーの実機サーバー (8080/8081) は生成リクエストを
  送らず無事。

再実行方法: `python tools/e2e_strata_regression.py`
(オプション: `--strata-port`, `--bridge-port`, `--profile`, `--skip-server`)。

## 使い方

1. `設定` メニューで LLM バックエンドを `Strata` にする (config.json に既設定)。
2. `設定 -> Strata プロファイル` で使うモデルの run config json を選ぶ
   (例: `strata-inkling-2-mini-gsq-rco-iq3_s.json`)。
3. 起動済み Strata サーバーがあれば自動で繋がる。API キーを要求される場合は
   `設定 -> Strata APIキー` を設定する。
