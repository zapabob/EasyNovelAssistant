"""実機 E2E 回帰: Strata バックエンド (KoboldCpp 代替) の通しテスト。

実機で次を検証する (config.json は書き換えない、ユーザーの実機サーバー (8080/8081) には
生成リクエストを送らず、疎通状態の検出だけを確認する):

  T1  実 Strata サーバー (--engine mock, GPU 不要) を自分のポートで起動
  T2  実アプリ経路 (Context -> KoboldCpp.launch_server -> bridge 5001) で接続
  T3  KoboldCpp API 互換の全エンドポイント (model/generate/stream/check/abort)
  T4  実機の既存 Strata サーバーに対する自動検出と状態検出 (401 フォールバックの入力)
  T5  後始末 (bridge 停止, 自分のサーバー停止, ポート解放)

使い方:
    python tools/e2e_strata_regression.py [--strata-port 18095] [--bridge-port 5001]
        [--profile NAME.json] [--skip-server]

終了コード: 0 = 全 PASS, 1 = FAIL あり。
"""

import argparse
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "EasyNovelAssistant" / "src"
sys.path.insert(0, str(SRC_DIR))

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

import requests  # noqa: E402

from context import Context  # noqa: E402
from kobold_cpp import KoboldCpp, clean_generated_text  # noqa: E402
from strata_backend import (  # noqa: E402
    build_strata_serve_command,
    discover_running_server,
    resolve_strata_command,
    resolve_strata_profile,
)

RESULTS = []
FALLBACK_PROFILE = "strata-inkling-2-mini-gsq-rco-iq3_s.json"


def check(name, ok, detail=""):
    mark = "PASS" if ok else "FAIL"
    RESULTS.append(ok)
    print(f"[{mark}] {name}" + (f" :: {detail}" if detail else ""))
    return ok


def port_free(port):
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.5)
        return sock.connect_ex(("127.0.0.1", port)) != 0


def wait_port_free(port, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if port_free(port):
            return True
        time.sleep(0.5)
    return False


def wait_upstream(url, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            response = requests.get(f"{url}/v1/models", timeout=3)
            if response.status_code == 200:
                data = response.json().get("data") or []
                if data:
                    return data[0].get("id")
        except Exception:
            pass
        time.sleep(1.0)
    return None


def spawn_server(command_head, profile_path, port, log_path):
    command = build_strata_serve_command(command_head, profile_path, "127.0.0.1", port)
    command += ["--engine", "mock"]
    log_file = open(log_path, "w", encoding="utf-8", errors="replace")
    popen = subprocess.Popen(command, stdout=log_file, stderr=subprocess.STDOUT)
    print(f"[INFO] server spawn: {' '.join(command)}")
    print(f"[INFO] server log: {log_path}")
    return popen, log_file


def stop_server(popen, log_file):
    """strata.cmd (cmd.exe) -> python (strata.py serve) のツリーごと停止する。"""
    try:
        subprocess.run(["taskkill", "/PID", str(popen.pid), "/T", "/F"], capture_output=True)
    except Exception:
        try:
            popen.terminate()
        except Exception:
            pass
    try:
        popen.wait(timeout=10)
    except Exception:
        pass
    finally:
        try:
            log_file.close()
        except Exception:
            pass


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--strata-port", type=int, default=18095)
    parser.add_argument("--bridge-port", type=int, default=5001)
    parser.add_argument("--profile", default=None, help="mock サーバー用プロファイル (未指定なら config 値)")
    parser.add_argument("--skip-server", action="store_true")
    args = parser.parse_args()

    os.chdir(REPO_ROOT)

    ctx = Context()
    upstream_url = f"http://127.0.0.1:{args.strata_port}"
    bridge_url = f"http://127.0.0.1:{args.bridge_port}"

    print("[INFO] config: llm_backend =", ctx["llm_backend"], "/ strata_profile =", ctx["strata_profile"])
    ctx["llm_backend"] = "strata"
    ctx["strata_base_url"] = upstream_url
    ctx["strata_api_key"] = ""
    ctx["strata_ready_timeout"] = 120

    kobold = None
    server_proc = None
    server_log = None
    try:
        # --- T1: 自分の Strata サーバー (mock engine) を起動 ------------------
        if not args.skip_server:
            check("T1-pre: ポートが空いている", port_free(args.strata_port) and port_free(args.bridge_port),
                  f"strata {args.strata_port} / bridge {args.bridge_port}")
            command_head, _cwd = resolve_strata_command(ctx["strata_path"])
            if not check("T1: strata コマンド解決", command_head is not None, str(command_head)):
                return 1

            log_path = str(REPO_ROOT / "log" / "e2e_strata_server.log")
            requested = args.profile or ctx["strata_profile"]
            for attempt, profile_name in enumerate((requested, FALLBACK_PROFILE)):
                profile = resolve_strata_profile(profile_name)
                if not check(f"T1: プロファイル解決 ({profile_name})", profile is not None, str(profile)):
                    return 1
                server_proc, server_log = spawn_server(command_head, profile, args.strata_port, log_path)
                model_id = wait_upstream(upstream_url, 90)
                if model_id is not None:
                    check("T1: 実 Strata サーバーが /v1/models を返す", True,
                          f"model_id={model_id}" + (" (フォールバックプロファイル)" if attempt else ""))
                    break
                check("T1: サーバー起動の再試行", attempt == 0,
                      f"{profile_name} で起動できず、{FALLBACK_PROFILE} で再試行します")
                stop_server(server_proc, server_log)
                server_proc, server_log = None, None
            else:
                check("T1: 実 Strata サーバーが /v1/models を返す", False, "両プロファイルで起動失敗")
                return 1

        # --- T2: 実アプリ経路で launch ----------------------------------------
        kobold = KoboldCpp(ctx)
        check("T2: backend=strata", kobold.backend == "strata")
        check("T2: is_stream_backend()", kobold.is_stream_backend())
        check("T2: display_backend_name()==Strata", kobold.display_backend_name() == "Strata")
        check("T2: 起動直前 get_model() は None", kobold.get_model() is None)

        error = kobold.launch_server()
        check("T2: launch_server() エラーなし", error is None, str(error))
        model = kobold.get_model()
        check("T2: get_model() がモデル名を返す", bool(model), str(model))

        # --- T3: KoboldCpp API 互換エンドポイント -----------------------------
        prompt = (
            "<|im_start|>system\n"
            "あなたは日本語で小説の続きを書くアシスタントです。<|im_end|>\n"
            "<|im_start|>user\n"
            "吾輩は猫である。<|im_end|>\n"
            "<|im_start|>assistant\n"
        )

        tokens = []
        done = threading.Event()
        result_holder = {}

        def worker():
            result_holder["text"] = kobold.generate_stream(prompt, on_token=tokens.append)
            done.set()

        thread = threading.Thread(target=worker, daemon=True)
        thread.start()
        thread.join(timeout=120)
        check("T3: ストリーム生成が完了する", done.is_set())
        text = result_holder.get("text")
        check("T3: ストリーム生成の本文が非空", bool(text), repr(text)[:80])
        check("T3: on_token が複数回呼ばれる", len(tokens) > 1, f"tokens={len(tokens)}")
        expected = clean_generated_text("".join(tokens))
        check("T3: on_token 結合 (クリーン後) と本文が一致", text == expected)

        checked = kobold.check()
        check("T3: check() が直前の本文を返す", checked == text, repr(checked)[:80])

        response = requests.post(
            f"{bridge_url}/api/v1/generate",
            json={"prompt": "USER: 続き\nASSISTANT: ", "max_length": 32},
            timeout=60,
        )
        body = response.json() if response.status_code == 200 else {}
        check("T3: /api/v1/generate の応答形状", "results" in body and bool(body["results"][0].get("text")),
              json.dumps(body, ensure_ascii=False)[:80])

        response = requests.get(f"{bridge_url}/api/v1/model", timeout=5)
        check("T3: /api/v1/model の応答形状", response.status_code == 200 and "result" in response.json(),
              response.text[:80])

        response = requests.post(f"{bridge_url}/api/extra/abort", timeout=5)
        check("T3: /api/extra/abort の応答形状",
              response.status_code == 200 and response.json().get("success") is True, response.text[:80])

        # --- T4: 実機の既存 Strata サーバーへの挙動 ---------------------------
        discovered = discover_running_server()
        check("T4: 実機 ready ファイルからサーバーを検出", discovered is not None, str(discovered))
        if discovered:
            state = kobold._strata_upstream_state(discovered, "")
            check("T4: 実機サーバーの状態検出が機能", state in ("unauthorized", "ready"), state)

        # --- T5: 後始末 --------------------------------------------------------
        kobold._stop_strata_bridge()
        check("T5: bridge 停止後はポートが閉じる", port_free(args.bridge_port), str(args.bridge_port))
    finally:
        if server_proc is not None:
            stop_server(server_proc, server_log)
            check("T5: 自分のサーバー停止後にポートが閉じる", wait_port_free(args.strata_port, 15),
                  str(args.strata_port))
        if kobold is not None:
            kobold._stop_strata_bridge()

    failed = RESULTS.count(False)
    print(f"\n=== E2E regression: {len(RESULTS) - failed} passed / {failed} failed ===")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
