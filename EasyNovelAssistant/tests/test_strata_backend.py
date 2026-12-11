import json
import sys
from pathlib import Path


SRC_DIR = Path(__file__).resolve().parents[1] / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from kobold_cpp import KoboldCpp
from strata_backend import (
    DERIVED_PROFILE_SUFFIX,
    build_openai_request,
    list_strata_profiles,
    prepare_serve_profile,
    split_wrapped_prompt,
)


QWEN_PROMPT = (
    "<|im_start|>system\n"
    "あなたは日本語で自然な小説文を続けるアシスタントです。<|im_end|>\n"
    "<|im_start|>user\n"
    "吾輩は猫である。<|im_end|>\n"
    "<|im_start|>assistant\n"
)


def test_split_wrapped_prompt_chatml_keeps_system_and_user():
    messages = split_wrapped_prompt(QWEN_PROMPT)
    assert messages == [
        {"role": "system", "content": "あなたは日本語で自然な小説文を続けるアシスタントです。"},
        {"role": "user", "content": "吾輩は猫である。"},
    ]


def test_split_wrapped_prompt_llama2_extracts_system_and_user():
    prompt = "[INST] <<SYS>>\nあなたは小説のアシスタントです。\n<</SYS>>\n\n続きを書いて [/INST]"
    messages = split_wrapped_prompt(prompt)
    assert messages == [
        {"role": "system", "content": "あなたは小説のアシスタントです。"},
        {"role": "user", "content": "続きを書いて"},
    ]


def test_split_wrapped_prompt_simple_llama2_maps_to_user():
    messages = split_wrapped_prompt("[INST] 続きを書いて [/INST]")
    assert messages == [{"role": "user", "content": "続きを書いて"}]


def test_split_wrapped_prompt_vicuna_maps_roles():
    messages = split_wrapped_prompt("SYSTEM: \nUSER: 続きを書いて\nASSISTANT: ")
    assert messages == [{"role": "user", "content": "続きを書いて"}]

    messages = split_wrapped_prompt("</s>\nUSER: 続きを書いて\nASSISTANT: ")
    assert messages == [{"role": "user", "content": "続きを書いて"}]


def test_split_wrapped_prompt_gemma_and_fugaku_map_to_user():
    assert split_wrapped_prompt("<start_of_turn>user\n続きを書いて<end_of_turn>\n<start_of_turn>model\n") == [
        {"role": "user", "content": "続きを書いて"}
    ]
    assert split_wrapped_prompt("### 指示:\n続きを書いて\n\n### 応答:\n") == [
        {"role": "user", "content": "続きを書いて"}
    ]


def test_split_wrapped_prompt_plain_prompt_becomes_user_message():
    assert split_wrapped_prompt("吾輩は猫である。名前はまだない。") == [
        {"role": "user", "content": "吾輩は猫である。名前はまだない。"}
    ]


def test_build_openai_request_uses_split_messages_and_forwards_sampling():
    args = {
        "prompt": QWEN_PROMPT,
        "max_length": 512,
        "temperature": 0.7,
        "top_p": 0.92,
        "min_p": 0.05,
        "top_k": 100,
        "rep_pen": 1.1,
        "rep_pen_range": 320,
        "stop_sequence": ["<|im_end|>", "<|endoftext|>"],
    }
    body = build_openai_request(args, model="m", stream=True)
    assert body["stream"] is True
    assert body["model"] == "m"
    assert body["messages"] == [
        {"role": "system", "content": "あなたは日本語で自然な小説文を続けるアシスタントです。"},
        {"role": "user", "content": "吾輩は猫である。"},
    ]
    assert body["max_tokens"] == 512
    assert body["temperature"] == 0.7
    assert body["top_p"] == 0.92
    assert body["min_p"] == 0.05
    assert body["top_k"] == 100
    assert body["repetition_penalty"] == 1.1
    assert body["penalty_last_n"] == 320
    assert body["stop"] == ["<|im_end|>", "<|endoftext|>"]


def test_prepare_serve_profile_reuses_existing_api_key(tmp_path):
    profile_path = tmp_path / "model.json"
    profile_path.write_text(
        json.dumps({"model_name": "m", "port": 8080, "api_key": "sk-existing"}, ensure_ascii=False),
        encoding="utf-8",
    )
    serve_path, key, warning = prepare_serve_profile(str(profile_path))
    assert serve_path == str(profile_path)
    assert key == "sk-existing"
    assert warning is None
    assert not (tmp_path / f"model{DERIVED_PROFILE_SUFFIX}").exists()


def test_prepare_serve_profile_injects_generated_key_without_touching_original(tmp_path):
    original = {"model_name": "m", "port": 8080}
    profile_path = tmp_path / "model.json"
    profile_path.write_text(json.dumps(original, ensure_ascii=False), encoding="utf-8")
    serve_path, key, warning = prepare_serve_profile(str(profile_path), preferred_key="sk-fixed")
    assert warning is None
    assert key == "sk-fixed"
    derived = tmp_path / f"model{DERIVED_PROFILE_SUFFIX}"
    assert serve_path == str(derived)
    stored = json.loads(derived.read_text(encoding="utf-8"))
    assert stored["api_key"] == "sk-fixed"
    assert stored["model_name"] == "m"
    assert json.loads(profile_path.read_text(encoding="utf-8")) == original


def test_list_strata_profiles_hides_derived_profiles(tmp_path):
    (tmp_path / "alpha.json").write_text("{}", encoding="utf-8")
    (tmp_path / f"alpha{DERIVED_PROFILE_SUFFIX}").write_text("{}", encoding="utf-8")
    (tmp_path / "readme.txt").write_text("", encoding="utf-8")
    assert list_strata_profiles(install_dir=str(tmp_path)) == ["alpha.json"]


def _make_kobold(ctx_values):
    kobold = object.__new__(KoboldCpp)
    kobold.ctx = dict(ctx_values)
    return kobold


def test_launch_strata_falls_back_to_own_server_when_discovered_one_needs_key(monkeypatch):
    kobold = _make_kobold(
        {
            "strata_base_url": "",
            "strata_api_key": "",
            "strata_port": 8095,
        }
    )
    calls = {"serve": 0, "bridge": None}

    monkeypatch.setattr(KoboldCpp, "_resolve_strata_upstream", lambda self: ("http://127.0.0.1:8081", "", False))
    monkeypatch.setattr(KoboldCpp, "_strata_upstream_state", lambda self, url, key: "unauthorized")

    def fake_serve(self):
        calls["serve"] += 1
        self.ctx["strata_api_key"] = "sk-generated"
        return None

    monkeypatch.setattr(KoboldCpp, "_start_strata_serve", fake_serve)

    def fake_bridge(self, base_url, api_key):
        calls["bridge"] = (base_url, api_key)
        return None

    monkeypatch.setattr(KoboldCpp, "_ensure_strata_bridge", fake_bridge)
    monkeypatch.setattr(KoboldCpp, "_wait_for_strata_model", lambda self, url, key: None)

    error = kobold._launch_strata()

    assert error is None
    assert calls["serve"] == 1
    assert calls["bridge"] == ("http://127.0.0.1:8095", "sk-generated")


def test_launch_strata_keeps_error_for_explicit_server_needing_key(monkeypatch):
    kobold = _make_kobold({"strata_base_url": "http://127.0.0.1:8081", "strata_api_key": "", "strata_port": 8095})
    monkeypatch.setattr(
        KoboldCpp, "_resolve_strata_upstream", lambda self: ("http://127.0.0.1:8081", "", True)
    )
    monkeypatch.setattr(KoboldCpp, "_strata_upstream_state", lambda self, url, key: "unauthorized")
    monkeypatch.setattr(KoboldCpp, "_start_strata_serve", lambda self: (_ for _ in ()).throw(AssertionError("not expected")))

    error = kobold._launch_strata()

    assert error is not None
    assert "API キー" in error


def test_launch_strata_uses_own_server_when_nothing_is_running(monkeypatch):
    kobold = _make_kobold({"strata_base_url": "", "strata_api_key": "", "strata_port": 8095})
    seen = {}

    monkeypatch.setattr(KoboldCpp, "_resolve_strata_upstream", lambda self: (None, "", False))
    monkeypatch.setattr(
        KoboldCpp, "_strata_upstream_state", lambda self, url, key: seen.setdefault("state", "ready")
    )

    def fake_serve(self):
        self.ctx["strata_api_key"] = "sk-generated"
        return None

    monkeypatch.setattr(KoboldCpp, "_start_strata_serve", fake_serve)
    monkeypatch.setattr(
        KoboldCpp,
        "_ensure_strata_bridge",
        lambda self, url, key: seen.setdefault("bridge", (url, key)) and None,
    )
    monkeypatch.setattr(KoboldCpp, "_wait_for_strata_model", lambda self, url, key: None)

    assert kobold._launch_strata() is None
    assert seen["bridge"] == ("http://127.0.0.1:8095", "sk-generated")
