import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import webbrowser
from sys import platform

import requests
from path import Path

from strata_backend import (
    DEFAULT_STRATA_PORT,
    StrataKoboldBridge,
    build_strata_serve_command,
    discover_running_server,
    list_strata_profiles,
    normalize_base_url,
    prepare_serve_profile,
    resolve_strata_command,
    resolve_strata_profile,
    strata_install_dir,
)


KOBOLDCPP_BACKEND = "koboldcpp"
HYPURA_BACKEND = "hypura"
STRATA_BACKEND = "strata"
STRATA_DEFAULT_READY_TIMEOUT = 300.0
MODEL_QUERY_TIMEOUT = 5.0
CHECK_RETRY_BUDGET = 1.0
CHECK_RETRY_INTERVAL = 0.05
STREAM_BACKENDS = (HYPURA_BACKEND, STRATA_BACKEND)
HYPURA_MIN_TEMP_FREE_BYTES = 8 * 1024 * 1024 * 1024
HYPURA_TEMP_DIR_ENV = "HYPURA_TEMP_DIR"
DEFAULT_LLM_NAME = "[元祖] LightChatAssistant-TypeB-2x7B-IQ4_XS"
DEFAULT_GPU_LAYER = 0
DIRECT_SELECT_PREFIX = "[直接選択] "
WRAPPED_PROMPT_MARKERS = (
    "<|im_start|>",
    "<start_of_turn>",
    "[INST]",
    "USER:",
    "ASSISTANT:",
    "### 指示:",
    "### 応答:",
)
THINK_BLOCK_RE = re.compile(r"<think>.*?</think>\s*", re.IGNORECASE | re.DOTALL)
THINK_MARKER_RE = re.compile(r"\[/?Start thinking\]\s*", re.IGNORECASE)
LEADING_META_RE = re.compile(r"^\s*(?:私が書きます[:：]\s*)+", re.IGNORECASE)


def normalize_backend_name(raw_backend):
    if raw_backend is None:
        return KOBOLDCPP_BACKEND

    backend = str(raw_backend).strip().lower()
    if backend == HYPURA_BACKEND:
        return HYPURA_BACKEND
    if backend == STRATA_BACKEND:
        return STRATA_BACKEND
    return KOBOLDCPP_BACKEND


def display_backend_name(raw_backend):
    backend = normalize_backend_name(raw_backend)
    if backend == HYPURA_BACKEND:
        return "Hypura"
    if backend == STRATA_BACKEND:
        return "Strata"
    return "KoboldCpp"


def build_hypura_command(executable, model_path, host, port, context_size):
    return [
        executable,
        "koboldcpp",
        model_path,
        "--host",
        str(host),
        "--port",
        str(port),
        "--context",
        str(context_size),
    ]


def resolve_hypura_temp_dir(min_free_bytes=HYPURA_MIN_TEMP_FREE_BYTES):
    configured = os.environ.get(HYPURA_TEMP_DIR_ENV)
    if configured:
        os.makedirs(configured, exist_ok=True)
        return configured

    current_temp = tempfile.gettempdir()
    candidates = [current_temp]
    if platform == "win32":
        for letter in "ABCDEFGHIJKLMNOPQRSTUVWXYZ":
            root = f"{letter}:\\"
            if os.path.exists(root):
                candidates.append(root)

    best_path = current_temp
    best_free = -1
    for candidate in dict.fromkeys(candidates):
        try:
            free_bytes = shutil.disk_usage(candidate).free
        except OSError:
            continue
        if free_bytes > best_free:
            best_path = candidate
            best_free = free_bytes

    try:
        current_free = shutil.disk_usage(current_temp).free
    except OSError:
        current_free = -1

    root = current_temp
    if current_free < min_free_bytes and best_free > current_free:
        root = best_path

    temp_dir = os.path.join(root, "HypuraTemp")
    os.makedirs(temp_dir, exist_ok=True)
    return temp_dir


def sequence_matches_model(sequence, model_name):
    if not model_name:
        return False
    model_name = str(model_name).lower()
    for candidate in sequence.get("model_names", []):
        if str(candidate).lower() in model_name:
            return True
    return False


def find_sequence_config(sequences, model_names):
    for sequence in sequences.values():
        for model_name in model_names:
            if sequence_matches_model(sequence, model_name):
                return sequence
    return None


def looks_wrapped_prompt(text):
    if not text:
        return False
    return any(marker in text for marker in WRAPPED_PROMPT_MARKERS)


def format_prompt_for_generate(text, sequence):
    if sequence is None:
        return text
    if not sequence.get("auto_instruct", False):
        return text
    template = sequence.get("instruct")
    if not template or "{0}" not in template:
        return text
    if looks_wrapped_prompt(text):
        return text
    return template.format(text)


def apply_sequence_generate_args(args, sequence):
    if sequence is None:
        return args
    overrides = sequence.get("generate_args")
    if not isinstance(overrides, dict):
        return args
    for key, value in overrides.items():
        if key in args:
            args[key] = value
    return args


def clean_generated_text(text):
    if not text:
        return text
    cleaned = THINK_BLOCK_RE.sub("", text)
    think_start = cleaned.lower().find("<think>")
    if think_start != -1:
        cleaned = cleaned[:think_start]
    cleaned = THINK_MARKER_RE.sub("", cleaned)
    cleaned = LEADING_META_RE.sub("", cleaned)
    return cleaned.lstrip()


class KoboldCpp:
    BAT_TEMPLATE = r"""@echo off
chcp 65001 > NUL
pushd %~dp0
set CURL_CMD=C:\Windows\System32\curl.exe -k

@REM 7B: 33, 35B: 41, 70B: 65
set GPU_LAYERS=0

@REM 2048, 4096, 8192, 16384, 32768, 65536, 131072
set CONTEXT_SIZE={context_size}

{curl_cmd}
koboldcpp.exe --gpulayers %GPU_LAYERS% {option} --contextsize %CONTEXT_SIZE% {file_name}
if %errorlevel% neq 0 ( pause & popd & exit /b 1 )
popd
"""

    CURL_TEMPLATE = """if not exist {file_name} (
    start "" {info_url}
    %CURL_CMD% -LO {url}
)
"""

    def __init__(self, ctx):
        self.ctx = ctx
        self.base_url = f'http://{ctx["koboldcpp_host"]}:{ctx["koboldcpp_port"]}'
        self.model_url = f"{self.base_url}/api/v1/model"
        self.generate_url = f"{self.base_url}/api/v1/generate"
        self.stream_url = f"{self.base_url}/api/extra/generate/stream"
        self.check_url = f"{self.base_url}/api/extra/generate/check"
        self.abort_url = f"{self.base_url}/api/extra/abort"
        self.backend = normalize_backend_name(ctx["llm_backend"])
        self.model_name = None
        self._strata_bridge = None

        self._prepare_llm_entries()

    def _prepare_llm_entries(self):
        for llm_name, llm in self.ctx.llm.items():
            name = llm_name
            if "/" in llm_name:
                _, name = llm_name.split("/", 1)
            if " " in name:
                name = name.split(" ")[-1]
            llm["name"] = name

            if llm.get("local_file", False):
                if "file_name" not in llm:
                    if llm.get("urls"):
                        llm["file_name"] = llm["urls"][0].split("/")[-1]
                    else:
                        llm["file_name"] = "unknown.gguf"
                llm["file_names"] = [llm["file_name"]]
                llm["info_url"] = "local_file"
            else:
                llm["file_names"] = [url.split("/")[-1] for url in llm["urls"]]
                llm["file_name"] = llm["file_names"][0]
                if "/resolve/main/" in llm["urls"][0]:
                    llm["info_url"] = llm["urls"][0].split("/resolve/main/")[0]
                elif "/resolve/" in llm["urls"][0]:
                    llm["info_url"] = llm["urls"][0].split("/resolve/")[0]
                else:
                    llm["info_url"] = llm["urls"][0]

            context_size = min(llm["context_size"], self.ctx["llm_context_size"])
            safe_name = Path.get_path_name(llm["name"])
            bat_file = os.path.join(Path.kobold_cpp, f"Run-{safe_name}-C{context_size // 1024}K-L0.bat")
            curl_cmd = ""
            if not llm.get("local_file", False):
                for url in llm["urls"]:
                    curl_cmd += self.CURL_TEMPLATE.format(
                        url=url,
                        file_name=url.split("/")[-1],
                        info_url=llm["info_url"],
                    )
            bat_text = self.BAT_TEMPLATE.format(
                curl_cmd=curl_cmd,
                option=self.ctx["koboldcpp_arg"],
                context_size=context_size,
                file_name=llm["file_name"],
            )
            with open(bat_file, "w", encoding="utf-8") as file:
                file.write(bat_text)

    def set_backend(self, backend):
        normalized = normalize_backend_name(backend)
        self.ctx["llm_backend"] = normalized
        self.backend = normalized
        if normalized != STRATA_BACKEND:
            self._stop_strata_bridge()

    def is_stream_backend(self):
        return self.backend in STREAM_BACKENDS

    def display_backend_name(self, backend=None):
        if backend is None:
            backend = self.backend
        return display_backend_name(backend)

    def _ensure_selected_model(self):
        llm_name = self.ctx["llm_name"]
        if llm_name in self.ctx.llm:
            return llm_name, self.ctx.llm[llm_name], None

        recovered_llm = self._recover_direct_selected_model(llm_name)
        if recovered_llm is not None:
            return llm_name, recovered_llm, None

        if DEFAULT_LLM_NAME in self.ctx.llm:
            llm_name = DEFAULT_LLM_NAME
        else:
            llm_name = next(iter(self.ctx.llm), None)

        if llm_name is None:
            return None, None, "モデル設定がありません。llm.json を確認してください。"

        self.ctx["llm_name"] = llm_name
        self.ctx["llm_gpu_layer"] = DEFAULT_GPU_LAYER
        return llm_name, self.ctx.llm[llm_name], None

    def _recover_direct_selected_model(self, llm_name):
        if not isinstance(llm_name, str) or not llm_name.startswith(DIRECT_SELECT_PREFIX):
            return None

        stored_name = self.ctx["direct_gguf_model_name"]
        stored_llm = self.ctx["direct_gguf_model"]
        if llm_name == stored_name and isinstance(stored_llm, dict):
            stored_path = self._resolve_model_path(stored_llm)
            if os.path.exists(stored_path):
                self.ctx.llm[llm_name] = stored_llm
                return stored_llm

        model_name = llm_name[len(DIRECT_SELECT_PREFIX):].strip()
        if not model_name:
            return None

        file_name = f"{model_name}.gguf"
        model_path = os.path.join(Path.kobold_cpp, file_name)
        if not os.path.exists(model_path):
            return None

        gpu_layer = self.ctx["llm_gpu_layer"]
        if gpu_layer is None:
            gpu_layer = DEFAULT_GPU_LAYER

        llm = {
            "max_gpu_layer": gpu_layer,
            "context_size": 4096,
            "urls": [f"file://{model_path}"],
            "file_name": file_name,
            "name": model_name,
            "local_file": True,
            "temporary": True,
        }
        self.ctx.llm[llm_name] = llm
        return llm

    def _resolve_model_path(self, llm):
        if llm.get("local_file", False) and llm.get("urls"):
            local_url = llm["urls"][0]
            if local_url.startswith("file://"):
                return local_url[7:]
        return os.path.join(Path.kobold_cpp, llm["file_name"])

    def _resolve_hypura_executable(self):
        configured_path = self.ctx["hypura_path"]
        if configured_path is not None:
            configured_path = str(configured_path).strip()
        if configured_path:
            if os.path.isdir(configured_path):
                filename = "hypura.exe" if platform == "win32" else "hypura"
                candidate = os.path.join(configured_path, filename)
                if os.path.exists(candidate):
                    return candidate
            if os.path.exists(configured_path):
                return configured_path
            return None

        return shutil.which("hypura")

    def get_model(self):
        # koboldcpp_command_timeout (既定 0.05) は check/abort のポーリング用。
        # get_model は起動直後などの 1 回きりの照会なので、ブリッジが上流へ
        # 同期的に問い合わせる時間 (数秒) にも耐える長めのタイムアウトを使う。
        timeout = max(MODEL_QUERY_TIMEOUT, float(self.ctx["koboldcpp_command_timeout"] or 0.0))
        try:
            response = requests.get(self.model_url, timeout=timeout)
            if response.status_code == 200:
                payload = response.json()
                result = payload.get("result")
                if isinstance(result, str) and result.strip():
                    self.model_name = result.split("/")[-1]
                    return self.model_name
        except Exception:
            pass

        self.model_name = None
        return None

    def get_instruct_sequence(self):
        sequence = self._get_sequence_config()
        if sequence is None:
            return None
        return sequence["instruct"]

    def _get_model_name_hints(self):
        names = []
        if self.model_name is not None:
            names.append(self.model_name)

        configured_name = self.ctx["llm_name"]
        if configured_name:
            names.append(configured_name)
            llm = self.ctx.llm.get(configured_name)
            if llm is not None:
                if "name" in llm:
                    names.append(llm["name"])
                if "file_name" in llm:
                    names.append(llm["file_name"])
        return names

    def _get_sequence_config(self):
        return find_sequence_config(self.ctx.llm_sequence, self._get_model_name_hints())

    def get_stop_sequence(self):
        sequence = self._get_sequence_config()
        if sequence is not None:
            return sequence.get("stop", [])
        return []

    def formats_prompt_for_generate(self, text):
        sequence = self._get_sequence_config()
        return format_prompt_for_generate(text, sequence) != text

    def download_model(self, llm_name):
        llm = self.ctx.llm[llm_name]
        if llm.get("local_file", False):
            return None

        webbrowser.open(llm["info_url"])
        for url in llm["urls"]:
            curl_cmd = f"curl -k -LO {url}"
            if subprocess.run(curl_cmd, shell=True, cwd=Path.kobold_cpp).returncode != 0:
                return f"{llm_name} のダウンロードに失敗しました。\n{curl_cmd}"
        return None

    def download_url(self, url):
        curl_cmd = f"curl -k -LO {url}"
        if subprocess.run(curl_cmd, shell=True, cwd=Path.kobold_cpp).returncode != 0:
            return f"モデルのダウンロードに失敗しました。\n{curl_cmd}"
        return None

    def _launch_koboldcpp(self, llm_name, gpu_layer, llm_path, context_size):
        if platform == "win32":
            if not os.path.exists(Path.kobold_cpp_win):
                return f"KoboldCpp が見つかりません。\n{Path.kobold_cpp_win}"
            command_args = (
                f'{self.ctx["koboldcpp_arg"]} --gpulayers {gpu_layer} '
                f"--contextsize {context_size} {llm_path}"
            )
            command = ["start", f"{llm_name} L{gpu_layer}", "cmd", "/c"]
            command.append(f"{Path.kobold_cpp_win} {command_args} || pause")
            subprocess.run(command, cwd=Path.kobold_cpp, shell=True)
            return None

        if not os.path.exists(Path.kobold_cpp_linux):
            return f"KoboldCpp が見つかりません。\n{Path.kobold_cpp_linux}"

        command_args = (
            f'{self.ctx["koboldcpp_arg"]} --gpulayers {gpu_layer} '
            f"--contextsize {context_size} {llm_path}"
        )
        subprocess.Popen(f"{Path.kobold_cpp_linux} {command_args}", cwd=Path.kobold_cpp, shell=True)
        return None

    def _launch_hypura(self, llm_path, context_size):
        executable = self._resolve_hypura_executable()
        configured_path = self.ctx["hypura_path"]
        if configured_path is not None:
            configured_path = str(configured_path).strip()

        if executable is None:
            if configured_path:
                return (
                    "Hypura 実行ファイルが見つかりません。\n"
                    f"設定値: {configured_path}\n"
                    "設定メニューで Hypura 実行ファイルのパスを確認してください。"
                )
            return (
                "Hypura 実行ファイルが見つかりません。\n"
                "設定メニューで Hypura 実行ファイルのパスを設定するか、PATH に hypura を追加してください。"
            )

        command = build_hypura_command(
            executable=executable,
            model_path=llm_path,
            host=self.ctx["koboldcpp_host"],
            port=self.ctx["koboldcpp_port"],
            context_size=context_size,
        )

        hypura_env = os.environ.copy()
        hypura_temp_dir = resolve_hypura_temp_dir()
        hypura_env["TEMP"] = hypura_temp_dir
        hypura_env["TMP"] = hypura_temp_dir
        hypura_env["TMPDIR"] = hypura_temp_dir

        popen_kwargs = {"cwd": os.getcwd(), "env": hypura_env}
        if platform == "win32" and hasattr(subprocess, "CREATE_NEW_CONSOLE"):
            popen_kwargs["creationflags"] = subprocess.CREATE_NEW_CONSOLE

        try:
            subprocess.Popen(command, **popen_kwargs)
        except Exception as error:
            return f"Hypura の起動に失敗しました。\n{error}"

        return None

    # --- Strata (zapabob/Strata) バックエンド ----------------------------

    def _stop_strata_bridge(self):
        bridge = self._strata_bridge
        if bridge is not None:
            try:
                bridge.stop()
            except Exception:
                pass
            self._strata_bridge = None

    def _resolve_strata_upstream(self):
        """接続先 Strata サーバーの URL と API キーを決める。

        戻り値は (base_url, api_key, explicit)。explicit は接続先を設定で
        指定した場合 True、ready ファイルからの自動検出なら False。
        """
        api_key = str(self.ctx["strata_api_key"] or "").strip()
        base_url = normalize_base_url(self.ctx["strata_base_url"])
        if base_url is not None:
            return base_url, api_key, True

        discovered = discover_running_server()
        if discovered is not None:
            return discovered, api_key, False
        return None, api_key, False

    def _strata_upstream_state(self, base_url, api_key):
        headers = {}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        try:
            response = requests.get(f"{base_url}/v1/models", headers=headers, timeout=5)
        except Exception:
            return "down"
        if response.status_code == 200:
            return "ready"
        if response.status_code == 401:
            return "unauthorized"
        return "down"

    def _ensure_strata_bridge(self, base_url, api_key):
        bridge = self._strata_bridge
        if bridge is not None and bridge.is_running():
            if normalize_base_url(bridge.upstream) == normalize_base_url(base_url) and (
                bridge.api_key or ""
            ) == (api_key or ""):
                return None
            self._stop_strata_bridge()

        listen_host = self.ctx["koboldcpp_host"] or "127.0.0.1"
        listen_port = int(self.ctx["koboldcpp_port"] or 5001)
        bridge = StrataKoboldBridge(
            upstream=base_url,
            api_key=api_key,
            listen_host=listen_host,
            listen_port=listen_port,
        )
        try:
            bridge.start()
        except OSError as error:
            self._strata_bridge = None
            return f"Strata ブリッジを起動できませんでした (ポート {listen_port}): {error}"
        self._strata_bridge = bridge
        return None

    def _start_strata_serve(self):
        command_head, cwd = resolve_strata_command(self.ctx["strata_path"])
        if command_head is None:
            return (
                "strata コマンドが見つかりません。\n"
                "設定メニューで Strata 実行ファイル (strata.cmd など) を設定するか、"
                "PATH に strata を追加してください。"
            )

        profile = resolve_strata_profile(self.ctx["strata_profile"])
        if profile is None:
            configured = str(self.ctx["strata_profile"] or "").strip()
            hint = f"設定値: {configured}\n" if configured else ""
            known = list_strata_profiles()
            examples = "\n".join(f"  - {name}" for name in known[:5])
            return (
                "Strata のモデルプロファイル (run config json) が見つかりません。\n"
                f"{hint}"
                "設定メニューで Strata プロファイルを設定してください。\n"
                f"既定の配置先: {strata_install_dir()}"
                + (f"\n例:\n{examples}" if examples else "")
            )

        host = "127.0.0.1"
        port = int(self.ctx["strata_port"] or DEFAULT_STRATA_PORT)

        # Strata の API キーは run config json の "api_key" で指定される
        # (環境変数では渡せない)。なければ派生プロファイルに注入する。
        serve_profile, api_key, warning = prepare_serve_profile(
            profile, preferred_key=str(self.ctx["strata_api_key"] or "").strip()
        )
        if warning:
            print(f"[Strata] {warning}")
        if api_key:
            self.ctx["strata_api_key"] = api_key

        command = build_strata_serve_command(command_head, serve_profile, host, port)

        popen_kwargs = {"cwd": cwd or os.getcwd(), "env": os.environ.copy()}
        if platform == "win32" and hasattr(subprocess, "CREATE_NEW_CONSOLE"):
            popen_kwargs["creationflags"] = subprocess.CREATE_NEW_CONSOLE

        try:
            subprocess.Popen(command, **popen_kwargs)
        except Exception as error:
            return f"Strata サーバーの起動に失敗しました。\n{error}"

        print(f"[Strata] サーバーを起動しました: {' '.join(command)}")
        return None

    def _wait_for_strata_model(self, base_url, api_key):
        bridge = self._strata_bridge
        if bridge is None:
            return None

        state = self._strata_upstream_state(base_url, api_key)
        if state == "unauthorized":
            return (
                "Strata サーバーは API キーを要求しています。\n"
                "設定メニューで Strata APIキーを設定してください。\n"
                f"接続先: {base_url}"
            )
        if state == "ready":
            bridge.refresh_model(timeout=5.0)
            return None

        timeout = float(self.ctx["strata_ready_timeout"] or STRATA_DEFAULT_READY_TIMEOUT)
        started = time.monotonic()
        deadline = started + timeout
        last_print = 0.0
        while time.monotonic() < deadline:
            if bridge.refresh_model(timeout=3.0) is not None:
                return None
            now = time.monotonic()
            if now - last_print >= 30.0:
                last_print = now
                print(f"[Strata] モデルのロード待機中... ({int(now - started)} 秒経過)")
            time.sleep(2.0)

        return (
            "Strata サーバーは起動しましたが、モデルのロードを確認できませんでした。\n"
            "サーバーのコンソールを確認し、ロード完了後に生成を開始してください。\n"
            f"接続先: {base_url}"
        )

    def _launch_strata(self):
        base_url, api_key, explicit = self._resolve_strata_upstream()

        if base_url is None:
            serve_error = self._start_strata_serve()
            if serve_error is not None:
                return serve_error
            port = int(self.ctx["strata_port"] or DEFAULT_STRATA_PORT)
            base_url = f"http://127.0.0.1:{port}"
            api_key = str(self.ctx["strata_api_key"] or "").strip()
        else:
            state = self._strata_upstream_state(base_url, api_key)
            if state == "down":
                # ready ファイルが古いだけの可能性があるため、自分でサーバーを起動する
                serve_error = self._start_strata_serve()
                if serve_error is not None:
                    return serve_error
                port = int(self.ctx["strata_port"] or DEFAULT_STRATA_PORT)
                base_url = f"http://127.0.0.1:{port}"
                api_key = str(self.ctx["strata_api_key"] or "").strip()
            elif state == "unauthorized":
                if explicit or api_key:
                    return (
                        "Strata サーバーは API キーを要求しています。\n"
                        "設定メニューで Strata APIキーを設定するか、接続先を確認してください。\n"
                        f"接続先: {base_url}"
                    )
                # 自動検出した他アプリのサーバーはキーが分からないため、
                # 自分で Strata サーバーを起動してそちらに繋ぐ。
                print(f"[Strata] {base_url} は API キーを要求するため、自分でサーバーを起動します。")
                serve_error = self._start_strata_serve()
                if serve_error is not None:
                    return serve_error
                port = int(self.ctx["strata_port"] or DEFAULT_STRATA_PORT)
                base_url = f"http://127.0.0.1:{port}"
                api_key = str(self.ctx["strata_api_key"] or "").strip()

        bridge_error = self._ensure_strata_bridge(base_url, api_key)
        if bridge_error is not None:
            return bridge_error

        return self._wait_for_strata_model(base_url, api_key)

    def launch_server(self):
        loaded_model = self.get_model()
        if loaded_model is not None:
            return (
                f"{loaded_model} がすでにロード済みです。\n"
                "モデルサーバーのコマンドプロンプトを閉じてからロードしてください。"
            )

        if self.backend == STRATA_BACKEND:
            return self._launch_strata()

        llm_name, llm, error = self._ensure_selected_model()
        if error is not None:
            return error

        llm_path = self._resolve_model_path(llm)
        if not os.path.exists(llm_path) and not llm.get("local_file", False):
            result = self.download_model(llm_name)
            if result is not None:
                return result

        if not os.path.exists(llm_path):
            return f"{llm_path} がありません。"

        context_size = min(llm["context_size"], self.ctx["llm_context_size"])
        gpu_layer = self.ctx["llm_gpu_layer"]
        if self.backend == HYPURA_BACKEND:
            return self._launch_hypura(llm_path, context_size)
        return self._launch_koboldcpp(llm_name, gpu_layer, llm_path, context_size)

    def _build_generate_args(self, text):
        _, llm, error = self._ensure_selected_model()
        if error is not None:
            raise RuntimeError(error)

        max_context_length = min(llm["context_size"], self.ctx["llm_context_size"])
        if self.ctx["max_length"] >= max_context_length:
            print(
                f'生成文の長さ ({self.ctx["max_length"]}) がコンテキストサイズ上限 '
                f'({max_context_length}) 以上なため、{max_context_length // 2} に短縮します。'
            )
            self.ctx["max_length"] = max_context_length // 2

        sequence = self._get_sequence_config()
        prompt = format_prompt_for_generate(text, sequence)

        args = {
            "max_context_length": max_context_length,
            "max_length": self.ctx["max_length"],
            "prompt": prompt,
            "quiet": False,
            "stop_sequence": self.get_stop_sequence(),
            "rep_pen": self.ctx["rep_pen"],
            "rep_pen_range": self.ctx["rep_pen_range"],
            "rep_pen_slope": self.ctx["rep_pen_slope"],
            "temperature": self.ctx["temperature"],
            "tfs": self.ctx["tfs"],
            "top_a": self.ctx["top_a"],
            "top_k": self.ctx["top_k"],
            "top_p": self.ctx["top_p"],
            "typical": self.ctx["typical"],
            "min_p": self.ctx["min_p"],
            "sampler_order": self.ctx["sampler_order"],
        }
        return apply_sequence_generate_args(args, sequence)

    def generate(self, text):
        try:
            args = self._build_generate_args(text)
        except Exception as error:
            print(f"[例外] KoboldCpp.generate(): {error}")
            return None

        print(f"KoboldCpp.generate({args})")
        try:
            response = requests.post(self.generate_url, json=args)
            if response.status_code == 200:
                if self.model_name is not None:
                    args["model_name"] = self.model_name
                raw_result = response.json()["results"][0]["text"]
                args["result"] = clean_generated_text(raw_result)
                if args["result"] != raw_result:
                    args["raw_result"] = raw_result
                print(f'KoboldCpp.generate(): {args["result"]}')
                with open(Path.generate_log, "a", encoding="utf-8-sig") as file:
                    json.dump(args, file, indent=4, ensure_ascii=False)
                    file.write("\n")
                return args["result"]
            print(f"[失敗] KoboldCpp.generate(): {response.text}")
        except Exception as error:
            print(f"[例外] KoboldCpp.generate(): {error}")
        return None

    def generate_stream(self, text, on_token=None):
        if self.backend not in STREAM_BACKENDS:
            result = self.generate(text)
            if result and on_token is not None:
                on_token(result)
            return result

        try:
            args = self._build_generate_args(text)
        except Exception as error:
            print(f"[例外] KoboldCpp.generate_stream(): {error}")
            return None

        print(f"KoboldCpp.generate_stream(max_length={args.get('max_length')})")
        try:
            response = requests.post(self.stream_url, json=args, stream=True, timeout=600)
            if response.status_code != 200:
                print(f"[失敗] KoboldCpp.generate_stream(): {response.text}")
                return None

            full_parts = []
            for line in response.iter_lines(decode_unicode=True):
                if not line:
                    continue
                line_stripped = line.strip()
                if not line_stripped:
                    continue
                try:
                    payload = json.loads(line_stripped)
                except json.JSONDecodeError:
                    continue
                if isinstance(payload, dict) and payload.get("error"):
                    print(f"[失敗] KoboldCpp.generate_stream(): {payload['error']}")
                    return None
                token = payload.get("token")
                if not token:
                    continue
                full_parts.append(token)
                if on_token is not None:
                    on_token(token)

            full_text = clean_generated_text("".join(full_parts))
            if self.model_name is not None:
                args["model_name"] = self.model_name
            args["result"] = full_text
            with open(Path.generate_log, "a", encoding="utf-8-sig") as file:
                json.dump(args, file, indent=4, ensure_ascii=False)
                file.write("\n")
            return full_text
        except Exception as error:
            print(f"[例外] KoboldCpp.generate_stream(): {error}")
        return None

    def check(self):
        timeout = float(self.ctx["koboldcpp_command_timeout"] or 0.0)
        deadline = time.monotonic() + CHECK_RETRY_BUDGET
        while True:
            try:
                response = requests.get(self.check_url, timeout=timeout)
                if response.status_code == 200:
                    return clean_generated_text(response.json()["results"][0]["text"])
                print(f"[失敗] KoboldCpp.check(): {response.text}")
                return None
            except Exception:
                # 短いタイムアウト (koboldcpp_command_timeout 既定 0.05 秒) は
                # 応答が遅いだけで捨てない。予算内で数回取り直す。
                if time.monotonic() >= deadline:
                    return None
                time.sleep(CHECK_RETRY_INTERVAL)

    def abort(self):
        try:
            response = requests.post(self.abort_url, timeout=self.ctx["koboldcpp_command_timeout"])
            if response.status_code == 200:
                return response.json()["success"]
            print(f"[失敗] KoboldCpp.abort(): {response.text}")
        except Exception as error:
            print(f"[例外] KoboldCpp.abort(): {error}")
        return None
