"""Strata を KoboldCpp API 互換サーバーとして使うためのブリッジ。

zapabob/Strata は OpenAI / Anthropic 互換 API (例: http://127.0.0.1:8095/v1) を
localhost で公開する。EasyNovelAssistant をはじめ KoboldCpp API
(/api/v1/generate, /api/extra/generate/stream, /api/extra/generate/check,
/api/extra/abort) を話すクライアントは、このブリッジを挟むだけで
Strata を KoboldCpp の代わりに使える。

- Python 3.10 以上で標準ライブラリだけで動く (requests 等の依存は不要)。
- 生成は Strata の /v1/chat/completions をストリーミングで消費し、
  Kobold 互換の NDJSON ({"token": "..."}) に変換して流す。
- 中断 (abort) は上流ストリームを閉じて即座に反映し、
  途中までのテキストは check で取得できる。
- 単体でも起動できる:
    python strata_backend.py --listen-port 5001 --upstream http://127.0.0.1:8095
  --upstream を省略すると Strata の ready ファイルから起動中のサーバーを探す。
"""

import argparse
import json
import os
import re
import secrets
import shutil
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BRIDGE_NAME = "StrataKoboldBridge"
BRIDGE_VERSION = "0.1.1"
DEFAULT_STRATA_PORT = 8095
DERIVED_PROFILE_SUFFIX = "-ena.json"
DEFAULT_UPSTREAM_TIMEOUT = 600.0
DEFAULT_POLL_INTERVAL = 1.0
MAX_STOP_SEQUENCES = 4
SSE_DONE = "[DONE]"


def normalize_base_url(raw_url):
    """接続先 URL を正規化する。空や None は None にする。末尾の / を落とす。"""
    if raw_url is None:
        return None
    url = str(raw_url).strip()
    if not url:
        return None
    if "://" not in url:
        url = "http://" + url
    return url.rstrip("/")


def strata_runtime_dir():
    """Strata のランタイム (ready ファイル) ディレクトリを返す。"""
    configured = os.environ.get("STRATA_RUNTIME_DIR")
    if configured:
        return configured
    local_app_data = os.environ.get("LOCALAPPDATA")
    if not local_app_data:
        local_app_data = os.path.expanduser("~")
    return os.path.join(local_app_data, "Strata", "runtime")


def strata_install_dir():
    """Strata の実行プロファイル (run config json) の既定ディレクトリを返す。"""
    configured = os.environ.get("STRATA_INSTALL_DIR")
    if configured:
        return configured
    local_app_data = os.environ.get("LOCALAPPDATA")
    if not local_app_data:
        local_app_data = os.path.expanduser("~")
    return os.path.join(local_app_data, "Strata", "install")


def discover_running_server(runtime_dir=None):
    """起動中の Strata サーバーを ready ファイルから探して URL を返す。

    ready ファイルは Strata 側が書く {"api_state": "ready", "api_url": ...}。
    見つからなければ None。失効したレコードは除外しない (呼び出し側が
    実際に疎通を確認する)。新しいものから順に調べる。
    """
    directory = runtime_dir or strata_runtime_dir()
    try:
        entries = [name for name in os.listdir(directory) if name.endswith(".ready.json")]
    except OSError:
        return None

    records = []
    for name in entries:
        path = os.path.join(directory, name)
        try:
            with open(path, "r", encoding="utf-8") as file:
                record = json.load(file)
        except (OSError, ValueError):
            continue
        if not isinstance(record, dict):
            continue
        api_url = record.get("api_url")
        if not isinstance(api_url, str) or not api_url.strip():
            continue
        try:
            mtime = os.path.getmtime(path)
        except OSError:
            mtime = 0.0
        records.append((mtime, api_url.strip()))

    records.sort(reverse=True)
    for _, api_url in records:
        return normalize_base_url(api_url)
    return None


def resolve_strata_profile(configured_profile, install_dir=None):
    """設定値 (パスまたはファイル名) を run config json のパスに解決する。"""
    if configured_profile is None:
        return None
    profile = str(configured_profile).strip()
    if not profile:
        return None
    if os.path.isabs(profile):
        return profile if os.path.exists(profile) else None

    directory = install_dir or strata_install_dir()
    candidate = os.path.join(directory, profile)
    if not os.path.splitext(candidate)[1]:
        candidate += ".json"
    return candidate if os.path.exists(candidate) else None


def list_strata_profiles(install_dir=None):
    """インストール済みの run config json ファイル名の一覧を返す。

    EasyNovelAssistant が API キー注入のために作る派生プロファイル
    (DERIVED_PROFILE_SUFFIX 付き) は選択肢に現れないように隠す。
    """
    directory = install_dir or strata_install_dir()
    try:
        names = [
            name
            for name in os.listdir(directory)
            if name.endswith(".json") and not name.endswith(DERIVED_PROFILE_SUFFIX)
        ]
    except OSError:
        return []
    return sorted(names)


def prepare_serve_profile(profile_path, preferred_key=None):
    """`strata serve` に渡すプロファイルと API キーを用意する。

    Strata サーバーの API キーは run config json の "api_key" フィールドで
    指定される (環境変数では指定できない)。そこで:

    - プロファイルにすでに "api_key" (または "api_keys") がある場合は、
      そのキーをそのまま使い、プロファイルは書き換えない。
    - なければ preferred_key (設定済みならそれ) か新規に生成したキーを
      入れた派生プロファイルを同じフォルダに作り、そちらを serve する。
      元のプロファイルは変更しない。

    戻り値は (serve_profile_path, api_key, warning)。
    """
    path = str(profile_path)
    try:
        with open(path, "r", encoding="utf-8") as file:
            profile = json.load(file)
    except (OSError, ValueError) as error:
        return path, str(preferred_key or ""), f"プロファイルを読めませんでした ({error})"

    if not isinstance(profile, dict):
        return path, str(preferred_key or ""), "プロファイルが JSON オブジェクトではありません"

    existing = profile.get("api_key")
    if isinstance(existing, str) and existing.strip():
        return path, existing.strip(), None

    api_keys = profile.get("api_keys")
    if isinstance(api_keys, dict):
        for key in api_keys:
            if isinstance(key, str) and key.strip():
                return path, key.strip(), None

    key = str(preferred_key or "").strip() or generate_api_key()
    derived = dict(profile)
    derived["api_key"] = key
    directory = os.path.dirname(os.path.abspath(path))
    stem = os.path.splitext(os.path.basename(path))[0]
    serve_path = os.path.join(directory, stem + DERIVED_PROFILE_SUFFIX)
    try:
        with open(serve_path, "w", encoding="utf-8") as file:
            json.dump(derived, file, indent=1, ensure_ascii=False)
    except OSError as error:
        return path, "", f"API キー付きプロファイルを書けませんでした ({error})。API キーなしで起動します。"
    return serve_path, key, None


CHATML_BLOCK_RE = re.compile(
    r"<\|im_start\|>(user|system|assistant)(?:\n|\s*$)(.*?)(?:<\|im_end\|>|\s*<\|im_start\|>|$)",
    re.DOTALL,
)
LLAMA2_RE = re.compile(
    r"^\s*\[INST\]\s*(?:<<SYS>>\s*\n?(?P<system>.*?)\s*<</SYS>>\s*)?(?P<user>.*?)\s*\[/INST\]\s*$",
    re.DOTALL,
)
GEMMA_RE = re.compile(
    r"^\s*<start_of_turn>user\s*\n(?P<user>.*?)<end_of_turn>\s*<start_of_turn>model\s*$",
    re.DOTALL,
)
FUGAKU_RE = re.compile(r"^\s*### 指示:\s*\n(?P<user>.*?)\n\s*### 応答:\s*$", re.DOTALL)
VICUNA_LEADING_RE = re.compile(r"^(\s*</s>\s*)+")


def split_wrapped_prompt(prompt):
    """EasyNovelAssistant が事前に整形した指示プロンプトを役割に分解する。

    KoboldCpp の /api/v1/generate はプロンプトを raw 完成補完するが、Strata の
    /v1/chat/completions はモデルのチャットテンプレートを適用する。そのため
    auto_instruct でテンプレート済みのプロンプトをそのまま 1 通の user メッセージに
    入れるとテンプレートが二重に掛かる。既知の形式はここで role に分解して、
    テンプレートの適用が 1 回で済むようにする。未知の形式は None を返す。
    """
    if not isinstance(prompt, str) or not prompt.strip():
        return None

    text = prompt.strip()
    messages = None

    blocks = CHATML_BLOCK_RE.findall(text)
    if blocks and CHATML_BLOCK_RE.sub("", text).strip() == "":
        candidates = []
        for role, content in blocks:
            content = content.strip()
            if not content:
                continue
            candidates.append({"role": role, "content": content})
        if candidates:
            messages = candidates

    if messages is None:
        llama = LLAMA2_RE.match(text)
        if llama is not None:
            system = (llama.group("system") or "").strip()
            user = (llama.group("user") or "").strip()
            candidates = []
            if system:
                candidates.append({"role": "system", "content": system})
            if user:
                candidates.append({"role": "user", "content": user})
            if candidates:
                messages = candidates

    if messages is None:
        gemma = GEMMA_RE.match(text)
        if gemma is not None and gemma.group("user").strip():
            messages = [{"role": "user", "content": gemma.group("user").strip()}]

    if messages is None:
        fugaku = FUGAKU_RE.match(text)
        if fugaku is not None and fugaku.group("user").strip():
            messages = [{"role": "user", "content": fugaku.group("user").strip()}]

    if messages is None:
        vicuna = VICUNA_LEADING_RE.sub("", text)
        if vicuna.startswith("SYSTEM:"):
            head, _, rest = vicuna.partition("USER:")
            system = head[len("SYSTEM:"):].strip()
            user, _, tail = rest.partition("ASSISTANT:")
            user = user.strip()
            tail = tail.strip()
            if user and not tail:
                candidates = []
                if system:
                    candidates.append({"role": "system", "content": system})
                candidates.append({"role": "user", "content": user})
                messages = candidates
        elif vicuna.startswith("USER:"):
            user, _, tail = vicuna[len("USER:"):].partition("ASSISTANT:")
            user = user.strip()
            tail = tail.strip()
            if user and not tail:
                messages = [{"role": "user", "content": user}]

    if messages is None:
        # ChatML 等の特殊トークンを含む未知形式はそのまま 1 通の user メッセージにする。
        return [{"role": "user", "content": prompt}]
    return messages


def resolve_strata_command(configured_path=None, is_win32=None, which_func=None):
    """strata CLI の起動コマンド (argv の先頭) と作業ディレクトリを解決する。

    戻り値は (command_head_list, cwd) か、見つからなければ (None, None)。
    configured_path には strata.cmd / strata.exe のパス、strata.py のパス、
    またはそれらを含むディレクトリを指定できる。
    """
    if is_win32 is None:
        is_win32 = sys.platform == "win32"
    if which_func is None:
        which_func = shutil.which

    candidates = []
    if configured_path is not None:
        configured_path = str(configured_path).strip()
    if configured_path:
        if os.path.isdir(configured_path):
            names = ["strata.cmd", "strata.exe", "strata.py"] if is_win32 else ["strata", "strata.py"]
            candidates.extend(os.path.join(configured_path, name) for name in names)
        else:
            candidates.append(configured_path)

    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        known = os.path.join(local_app_data, "Programs", "Strata", "control")
        if is_win32:
            candidates.append(os.path.join(known, "bin", "strata.cmd"))
            candidates.append(os.path.join(known, "strata.py"))
        else:
            candidates.append(os.path.join(known, "strata.py"))

    for candidate in candidates:
        if not candidate or not os.path.exists(candidate):
            continue
        lowered = candidate.lower()
        if lowered.endswith((".cmd", ".bat", ".exe")):
            return [candidate], os.path.dirname(os.path.dirname(os.path.abspath(candidate)))
        if lowered.endswith(".py"):
            python_exe = _strata_control_python(candidate)
            if python_exe is not None:
                return [python_exe, candidate], os.path.dirname(os.path.abspath(candidate))
            return [sys.executable, candidate], os.path.dirname(os.path.abspath(candidate))

    on_path = which_func("strata")
    if on_path:
        return [on_path], None
    return None, None


def _strata_control_python(strata_py_path):
    """strata.py と同梱の control\\python\\python.exe があれば返す。"""
    control_dir = os.path.dirname(os.path.abspath(strata_py_path))
    python_exe = os.path.join(control_dir, "python", "python.exe")
    return python_exe if os.path.exists(python_exe) else None


def build_strata_serve_command(command_head, profile_path, host, port):
    """strata serve の起動コマンド全文を返す。"""
    command = list(command_head)
    command.extend(
        [
            "serve",
            "--profile",
            str(profile_path),
            "--host",
            str(host),
            "--port",
            str(port),
            "--quiet",
        ]
    )
    return command


def generate_api_key():
    """自分で Strata サーバーを起動するときに使う API キーを生成する。"""
    return f"sk-strata-{secrets.token_hex(16)}"


def build_openai_request(args, model=None, stream=True):
    """Kobold 形式の generate 引数を Strata (/v1/chat/completions) の body に変換する。

    対応: max_length→max_tokens, temperature, top_p, top_k, min_p,
    rep_pen→repetition_penalty, rep_pen_range→penalty_last_n,
    stop_sequence→stop (先頭 4 件)。tfs / top_a / typical / sampler_order は
    Strata の API 面に相当物がないため落とす。
    """
    prompt = ""
    if isinstance(args, dict):
        prompt = args.get("prompt") or ""
    if not isinstance(prompt, str):
        prompt = str(prompt)

    body = {
        "stream": bool(stream),
        "messages": split_wrapped_prompt(prompt) or [{"role": "user", "content": prompt}],
    }
    if model:
        body["model"] = model

    max_length = args.get("max_length") if isinstance(args, dict) else None
    if isinstance(max_length, (int, float)) and max_length > 0:
        body["max_tokens"] = int(max_length)

    def _copy_number(key, target):
        value = args.get(key) if isinstance(args, dict) else None
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            body[target] = value

    _copy_number("temperature", "temperature")
    _copy_number("top_p", "top_p")
    _copy_number("min_p", "min_p")
    _copy_number("rep_pen", "repetition_penalty")

    top_k = args.get("top_k") if isinstance(args, dict) else None
    if isinstance(top_k, int) and not isinstance(top_k, bool):
        body["top_k"] = top_k

    rep_pen_range = args.get("rep_pen_range") if isinstance(args, dict) else None
    if isinstance(rep_pen_range, int) and not isinstance(rep_pen_range, bool) and rep_pen_range > 0:
        body["penalty_last_n"] = rep_pen_range

    stop_sequence = args.get("stop_sequence") if isinstance(args, dict) else None
    if isinstance(stop_sequence, (list, tuple)):
        stops = [str(item) for item in stop_sequence if str(item)]
        if stops:
            body["stop"] = stops[:MAX_STOP_SEQUENCES]

    return body


def extract_delta_content(payload):
    """OpenAI 互換レスポンスからアシスタント本文の差分を取り出す。

    reasoning_content (思考過程) は小説生成では不要なため無視する。
    非ストリーミングの message.content 形式も受け付ける。
    """
    if not isinstance(payload, dict):
        return None
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices:
        return None
    choice = choices[0]
    if not isinstance(choice, dict):
        return None
    delta = choice.get("delta")
    if isinstance(delta, dict) and isinstance(delta.get("content"), str):
        return delta["content"]
    message = choice.get("message")
    if isinstance(message, dict) and isinstance(message.get("content"), str):
        return message["content"]
    text = choice.get("text")
    if isinstance(text, str):
        return text
    return None


class UpstreamError(Exception):
    """Strata 上流 API の呼び出しに失敗した。"""


class UpstreamClient:
    """Strata の OpenAI 互換 API を呼ぶ最小限のクライアント (標準ライブラリのみ)。"""

    def __init__(self, base_url, api_key="", connect_timeout=5.0, read_timeout=900.0):
        self.base_url = normalize_base_url(base_url)
        self.api_key = api_key or ""
        self.connect_timeout = connect_timeout
        self.read_timeout = read_timeout

    def _open(self, path, body=None, timeout=None):
        url = f"{self.base_url}{path}"
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
        request = urllib.request.Request(url, data=data, headers=headers, method="POST" if data is not None else "GET")
        timeout = timeout if timeout is not None else (self.connect_timeout if data is None else self.read_timeout)
        return urllib.request.urlopen(request, timeout=timeout)

    def list_models(self, timeout=None):
        """/v1/models の最初のモデル id を返す。上流に繋がらなければ UpstreamError。"""
        try:
            response = self._open("/v1/models", timeout=timeout)
        except urllib.error.HTTPError as error:
            raise UpstreamError(f"HTTP {error.code}: /v1/models") from error
        except Exception as error:
            raise UpstreamError(f"接続できません: {error}") from error
        try:
            payload = json.loads(response.read().decode("utf-8"))
        except (ValueError, OSError) as error:
            raise UpstreamError(f"/v1/models の応答が不正です: {error}") from error
        finally:
            response.close()

        data = payload.get("data") if isinstance(payload, dict) else None
        if isinstance(data, list) and data and isinstance(data[0], dict):
            model_id = data[0].get("id")
            if isinstance(model_id, str) and model_id.strip():
                return model_id.strip()
        raise UpstreamError("/v1/models にモデル id がありません")

    def stream_chat(self, body, on_token, should_abort=None, active_slot=None):
        """/v1/chat/completions をストリーミングで読み、本文の差分を on_token に渡す。

        戻り値は結合した本文。should_abort がセットされたら上流を閉じて
        そこまでの本文を返す。active_slot は辞書で、開いた応答を入れておく
        (別スレッドからの強制切断に使う)。
        """
        full_parts = []
        response = None
        try:
            response = self._open("/v1/chat/completions", body=body, timeout=self.read_timeout)
            if active_slot is not None:
                active_slot["response"] = response
            for raw_line in response:
                if should_abort is not None and should_abort.is_set():
                    break
                line = raw_line.decode("utf-8", "replace").strip()
                if not line or not line.startswith("data:"):
                    continue
                data = line[len("data:"):].strip()
                if not data:
                    continue
                if data == SSE_DONE:
                    break
                try:
                    payload = json.loads(data)
                except ValueError:
                    continue
                token = extract_delta_content(payload)
                if token:
                    full_parts.append(token)
                    try:
                        on_token(token)
                    except Exception:
                        pass
        except Exception as error:
            if should_abort is None or not should_abort.is_set():
                raise UpstreamError(f"生成ストリームの読み取りに失敗しました: {error}") from error
        finally:
            if active_slot is not None:
                active_slot.pop("response", None)
            if response is not None:
                try:
                    response.close()
                except Exception:
                    pass
        return "".join(full_parts)


class StrataKoboldBridge:
    """KoboldCpp API の面を持ち、生成を Strata に中継する HTTP サーバー。"""

    def __init__(
        self,
        upstream,
        api_key="",
        listen_host="127.0.0.1",
        listen_port=5001,
        model_hint=None,
        upstream_timeout=DEFAULT_UPSTREAM_TIMEOUT,
        poll_interval=DEFAULT_POLL_INTERVAL,
    ):
        self.upstream = normalize_base_url(upstream)
        self.api_key = api_key or ""
        self.listen_host = listen_host
        self.listen_port = int(listen_port)
        self.model_hint = model_hint
        self.upstream_timeout = float(upstream_timeout)
        self.poll_interval = float(poll_interval)

        self._lock = threading.RLock()
        self._abort = threading.Event()
        self._buffer = []
        self._generating = False
        self._model_name = None
        self._active_slot = {}
        self._server = None
        self._thread = None
        self._probe_thread = None
        self._client = UpstreamClient(self.upstream, self.api_key, read_timeout=self.upstream_timeout)

    # --- ライフサイクル -------------------------------------------------

    def start(self):
        if self._server is not None:
            return
        handler = _make_handler(self)
        self._server = ThreadingHTTPServer((self.listen_host, self.listen_port), handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        self._probe_thread = threading.Thread(target=self._probe_model_loop, daemon=True)
        self._probe_thread.start()

    def stop(self):
        server = self._server
        if server is None:
            return
        self._server = None
        try:
            server.shutdown()
        except Exception:
            pass
        try:
            server.server_close()
        except Exception:
            pass

    def is_running(self):
        return self._server is not None

    def set_model_name(self, model_name):
        with self._lock:
            self._model_name = model_name

    def get_model_name(self):
        with self._lock:
            return self._model_name

    def refresh_model(self, timeout=5.0):
        """上流 /v1/models を問い合わせ、モデル id をキャッシュして返す。失敗時 None。"""
        try:
            model_id = self._client.list_models(timeout=timeout)
        except UpstreamError:
            return None
        self.set_model_name(model_id)
        return model_id

    def abort(self):
        self._abort.set()
        with self._lock:
            response = self._active_slot.get("response")
        if response is not None:
            try:
                response.close()
            except Exception:
                pass

    def _probe_model_loop(self):
        """上流モデル id を裏で取得してキャッシュする (モデルロード中も継続)。"""
        interval = max(self.poll_interval, 1.0)
        relaxed_interval = 30.0
        while self.is_running():
            try:
                model_id = self._client.list_models(timeout=3.0)
                self.set_model_name(model_id)
                interval = relaxed_interval
            except UpstreamError:
                interval = max(self.poll_interval, 1.0)
            time.sleep(interval)

    # --- 生成 -----------------------------------------------------------

    def _reset_generation(self):
        with self._lock:
            self._abort.clear()
            self._buffer = []
            self._generating = True

    def _finish_generation(self):
        with self._lock:
            self._generating = False

    def _on_token(self, token):
        with self._lock:
            self._buffer.append(token)

    def _check_text(self):
        with self._lock:
            return "".join(self._buffer)

    def _wait_upstream_ready(self):
        """上流がモデルを受け付けられるまで待つ。中断されたら False。"""
        deadline = time.monotonic() + self.upstream_timeout
        last_print = 0.0
        while True:
            try:
                model_id = self._client.list_models(timeout=5.0)
                self.set_model_name(model_id)
                return True
            except UpstreamError as error:
                if self._abort.is_set():
                    return False
                if time.monotonic() > deadline:
                    raise UpstreamError(
                        f"Strata サーバーが {self.upstream_timeout:.0f} 秒以内に準備できませんでした: {error}"
                    ) from error
                now = time.monotonic()
                if now - last_print >= 30.0:
                    last_print = now
                    print(f"[Strata] 上流サーバーの準備を待機中... {error}")
                time.sleep(max(self.poll_interval, 0.5))

    def _generation_body(self, args):
        model = self.get_model_name() or self.model_hint
        return build_openai_request(args, model=model, stream=True)

    def run_generation(self, args):
        """生成を実行して本文を返す。失敗時は UpstreamError。"""
        self._reset_generation()
        try:
            self._wait_upstream_ready()
            body = self._generation_body(args)
            return self._client.stream_chat(
                body,
                on_token=self._on_token,
                should_abort=self._abort,
                active_slot=self._active_slot,
            )
        finally:
            self._finish_generation()

    # --- HTTP 面から呼ぶ API --------------------------------------------

    def handle_model_request(self):
        """Kobold /api/v1/model 相当。未準備なら 503。"""
        model_name = self.get_model_name()
        if model_name:
            return 200, {"result": model_name}
        # キャッシュが無ければ一度だけ同期的に問い合わせる (待ち時間は短く)。
        model_id = self.refresh_model(timeout=2.0)
        if model_id:
            return 200, {"result": model_id}
        return 503, {"error": "Strata サーバーに接続できないか、まだモデルがロードされていません"}

    def handle_generate(self, args):
        """Kobold /api/v1/generate 相当 (同期)。"""
        try:
            text = self.run_generation(args)
        except UpstreamError as error:
            return 502, {"error": str(error)}
        return 200, {"results": [{"text": text}]}

    def handle_stream(self, args, write_chunk):
        """Kobold /api/extra/generate/stream 相当 (NDJSON)。"""
        self._reset_generation()
        try:
            self._wait_upstream_ready()
            body = self._generation_body(args)

            def on_token(token):
                self._on_token(token)
                write_chunk(json.dumps({"token": token}, ensure_ascii=False))

            text = self._client.stream_chat(
                body,
                on_token=on_token,
                should_abort=self._abort,
                active_slot=self._active_slot,
            )
            return 200, text
        except UpstreamError as error:
            write_chunk(json.dumps({"error": str(error)}, ensure_ascii=False))
            return 502, ""
        finally:
            self._finish_generation()

    def handle_check(self):
        return 200, {"results": [{"text": self._check_text()}]}

    def handle_abort(self):
        was_generating = self._generating
        self.abort()
        return 200, {"success": True, "was_generating": bool(was_generating)}


def _make_handler(bridge):
    class StrataKoboldHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):  # noqa: A003 - 静かにする
            pass

        def _send_json(self, status, payload):
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            try:
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
                # 短いタイムアウトのクライアントが応答前に切断しても静かに捨てる。
                self.close_connection = True

        def _read_json_body(self):
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0:
                return {}
            raw = self.rfile.read(length)
            try:
                payload = json.loads(raw.decode("utf-8"))
            except ValueError:
                return None
            return payload if isinstance(payload, dict) else None

        def do_GET(self):  # noqa: N802
            path = self.path.split("?", 1)[0]
            if path == "/api/v1/model":
                status, payload = bridge.handle_model_request()
                self._send_json(status, payload)
            elif path == "/api/extra/generate/check":
                status, payload = bridge.handle_check()
                self._send_json(status, payload)
            elif path == "/api/extra/version":
                self._send_json(200, {"result": BRIDGE_NAME, "version": BRIDGE_VERSION})
            elif path == "/":
                self._send_json(
                    200,
                    {
                        "bridge": BRIDGE_NAME,
                        "version": BRIDGE_VERSION,
                        "upstream": bridge.upstream,
                        "endpoints": [
                            "/api/v1/model",
                            "/api/v1/generate",
                            "/api/extra/generate/stream",
                            "/api/extra/generate/check",
                            "/api/extra/abort",
                        ],
                    },
                )
            else:
                self._send_json(404, {"error": f"unknown path: {path}"})

        def do_POST(self):  # noqa: N802
            path = self.path.split("?", 1)[0]
            if path not in ("/api/v1/generate", "/api/extra/generate/stream", "/api/extra/abort"):
                self._send_json(404, {"error": f"unknown path: {path}"})
                return

            if path == "/api/extra/abort":
                status, payload = bridge.handle_abort()
                self._send_json(status, payload)
                return

            args = self._read_json_body()
            if args is None:
                self._send_json(400, {"error": "JSON ボディを読めませんでした"})
                return

            if path == "/api/v1/generate":
                status, payload = bridge.handle_generate(args)
                self._send_json(status, payload)
                return

            # ストリーミング: Kobold 互換の NDJSON (1 行 = 1 JSON) で流す
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()

            def write_chunk(text):
                data = (text + "\n").encode("utf-8")
                self.wfile.write(f"{len(data):x}\r\n".encode("ascii"))
                self.wfile.write(data)
                self.wfile.write(b"\r\n")
                try:
                    self.wfile.flush()
                except Exception:
                    pass

            status, _ = bridge.handle_stream(args, write_chunk)
            self.wfile.write(b"0\r\n\r\n")
            try:
                self.wfile.flush()
            except Exception:
                pass
            self.close_connection = True

    return StrataKoboldHandler


def main(argv=None):
    parser = argparse.ArgumentParser(description="Strata を KoboldCpp API 互換で使うブリッジ")
    parser.add_argument("--listen-host", default="127.0.0.1")
    parser.add_argument("--listen-port", type=int, default=5001)
    parser.add_argument(
        "--upstream",
        default=None,
        help="Strata の OpenAI 互換 API のベース URL (例: http://127.0.0.1:8095)。"
        "省略時は ready ファイルから起動中のサーバーを探す。",
    )
    parser.add_argument("--api-key", default="", help="Strata サーバーの API キー (不要なら空)")
    parser.add_argument("--model-hint", default=None, help="上流モデル id を取得できるまでの代替名")
    parser.add_argument("--upstream-timeout", type=float, default=DEFAULT_UPSTREAM_TIMEOUT)
    args = parser.parse_args(argv)

    upstream = normalize_base_url(args.upstream) or discover_running_server()
    if upstream is None:
        print(
            "[Strata] 起動中の Strata サーバーが見つかりません。\n"
            "  strata serve --profile <run config.json> でサーバーを起動するか、\n"
            "  --upstream で接続先を指定してください。",
        )
        return 1

    bridge = StrataKoboldBridge(
        upstream=upstream,
        api_key=args.api_key,
        listen_host=args.listen_host,
        listen_port=args.listen_port,
        model_hint=args.model_hint,
        upstream_timeout=args.upstream_timeout,
    )
    try:
        bridge.start()
    except OSError as error:
        print(f"[Strata] ポート {args.listen_port} を listen できませんでした: {error}")
        return 1

    print(f"[{BRIDGE_NAME} {BRIDGE_VERSION}] Kobold API: http://{args.listen_host}:{args.listen_port}")
    print(f"[{BRIDGE_NAME}] 上流 Strata: {upstream}")
    try:
        while bridge.is_running():
            time.sleep(3600)
    except KeyboardInterrupt:
        pass
    finally:
        bridge.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
