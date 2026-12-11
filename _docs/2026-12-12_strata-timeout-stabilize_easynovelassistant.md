# 2026-12-12 Strata バックエンド安定化 (get_model / check タイムアウト修正)

日付: 2026-12-12

## 背景

`_docs/2026-12-11_strata-koboldcpp-backend_easynovelassistant.md` の Strata バックエンドを
Python 3.10 + 実機 E2E で再検証したところ、`koboldcpp_command_timeout` (既定 0.05 秒) が
「生成チェックのポーリング用タイムアウト」なのに 1 回きりの照会にも使われており、
マシン負荷が高いと応答が間に合わず flaky になる問題が見つかった。

- `tools/e2e_strata_regression.py` 実行で `T2: get_model()` が None を返す失敗 (21/22)
- ブリッジ側にもクライアント切断 (WinError 10053) のトレースバックが出力される

## 修正

- `EasyNovelAssistant/src/kobold_cpp.py`
	- `get_model()`: `MODEL_QUERY_TIMEOUT = 5.0` を新設。`koboldcpp_command_timeout`
	  と `max()` した値で照会する。起動直後などブリッジが上流 `/v1/models` に
	  同期的に問い合わせる場合 (最大 2 秒) でも受けられる。
	- `check()`: `CHECK_RETRY_BUDGET = 1.0` 秒の予算内で `CHECK_RETRY_INTERVAL = 0.05`
	  秒間隔に再試行する。タイムアウトで取得機会を捨てない (HTTP 200 以外は従来どおり
	  即時 None)。ポーリングの速さ (既定 0.05 秒) は維持。
- `EasyNovelAssistant/src/strata_backend.py`
	- `_send_json()`: `ConnectionAbortedError` / `ConnectionResetError` /
	  `BrokenPipeError` を握りつぶして `close_connection = True`。短いタイムアウトの
	  クライアントが切断してもトレースバックを出さない。
- `pyproject.toml`
	- `requires-python` を `">=3.10,<3.13"` から `">=3.10"` に緩和 (Python 3.13 以降も許容)。
- `uv.lock`
	- `requires-python = ">=3.10"` に同期 (`uv lock` 再生成、依存バージョンは不変)。
- `.gitignore`
	- `.venv/` / `.pytest_cache/` / `.deepeval/` を追加。

## 検証

- 全 `EasyNovelAssistant/src/**/*.py` を `py -3.10 -m py_compile` → 全部 OK。
- venv (Python 3.10.20) で `pytest EasyNovelAssistant/tests` → **56 passed / 1 skipped**。
- `python tools/e2e_strata_regression.py` (実 Strata サーバー `--engine mock` + 実アプリ経路)
	→ **22 passed / 0 failed** (exit code 0)。
	- T2 `get_model()` が model_id を返す (修正前は flaky)。
	- T3 `check()` が直前の本文を返す (修正前は flaky)。
	- T1〜T5 (サーバー起動 / 実アプリ接続 / Kobold API 互換応答 / ready 検出 / ポート解放) 全 Pass。
