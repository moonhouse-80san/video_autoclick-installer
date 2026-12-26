"""AI(Claude / Google Gemini)로 퀴즈 화면을 읽고 정답을 고릅니다. 표준 라이브러리 urllib만 사용합니다."""
from __future__ import annotations

import base64
import json
import os
import urllib.error
import urllib.request
from typing import Sequence

import cv2
import numpy as np

API_URL = "https://api.anthropic.com/v1/messages"
DEFAULT_MODEL = "claude-sonnet-5-5"
GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta/models"
GEMINI_DEFAULT_MODEL = "gemini-3.5-flash-lite"
GEMINI_MAX_OUTPUT_TOKENS = 2048
PROVIDERS = ("claude", "gemini")
ENV_KEYS = {"claude": ("ANTHROPIC_API_KEY",), "gemini": ("GEMINI_API_KEY", "GOOGLE_API_KEY")}
MAX_WIDTH = 1600
_CIRCLED = {"①": "1", "②": "2", "③": "3", "④": "4", "⑤": "5"}


def default_model(provider: str = "claude") -> str:
    return GEMINI_DEFAULT_MODEL if provider == "gemini" else DEFAULT_MODEL


def env_key_names(provider: str = "claude") -> tuple[str, ...]:
    return ENV_KEYS.get(provider, ENV_KEYS["claude"])


def api_key_for(provider: str, saved_key: str = "") -> str:
    """입력한 API 키 → 없으면 제공자에 맞는 환경변수 값."""
    key = (saved_key or "").strip()
    if key:
        return key
    for name in env_key_names(provider):
        value = os.environ.get(name, "").strip()
        if value:
            return value
    return ""


def mask_secret(text: str, secret: str) -> str:
    """오류 메시지·로그에 API 키가 그대로 드러나지 않게 가립니다."""
    if secret and len(secret) >= 3:
        text = text.replace(secret, "***")
    return text


def encode_image(frame: np.ndarray) -> str:
    h, w = frame.shape[:2]
    if w > MAX_WIDTH:
        frame = cv2.resize(frame, (MAX_WIDTH, max(1, int(h * MAX_WIDTH / w))), interpolation=cv2.INTER_AREA)
    ok, buf = cv2.imencode(".png", frame)
    if not ok:
        raise ValueError("이미지 인코딩 실패")
    return base64.b64encode(buf.tobytes()).decode("ascii")


def build_prompt(allowed: Sequence[str]) -> str:
    options = ", ".join(f'"{a}"' for a in allowed)
    return (
        "이 이미지는 강의 화면의 일부입니다. 객관식(최대 5지선다) 또는 OX 문제가 출제되어 있으면 정답을 고르세요.\n"
        "- 객관식은 보기 번호를 아라비아 숫자로(①→1, ②→2 ...), OX 문제는 O 또는 X로 답합니다.\n"
        "- 문제가 없는 화면(영상 장면, 강의 슬라이드, 정답/결과 안내 화면 등)이면 answer에 \"none\"을 쓰세요.\n"
        f"- answer에 쓸 수 있는 값: {options}\n"
        '- 반드시 {"reason": "근거를 1~2문장으로", "answer": "값"} 형태의 JSON만 출력하세요.'
    )


def extract_json(text: str) -> dict:
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        raise ValueError(f"AI 응답에서 JSON을 찾지 못했습니다: {text[:80]!r}")
    return json.loads(text[start:end + 1])


def normalize_answer(raw, allowed: Sequence[str]) -> str:
    value = str(raw).strip()
    value = _CIRCLED.get(value, value).upper().rstrip("번.) ")
    if value in ("NONE", "없음", "해당없음"):
        value = "none"
    if value not in allowed:
        raise ValueError(f"AI 응답을 해석할 수 없습니다: {raw!r} (허용: {', '.join(allowed)})")
    return value


# ------------------------------------------------------------------ Claude
def build_claude_body(model: str, prompt: str, image_b64: str) -> dict:
    return {
        "model": model or DEFAULT_MODEL,
        "max_tokens": 500,
        "messages": [{"role": "user", "content": [
            {"type": "image", "source": {"type": "base64", "media_type": "image/png",
                                         "data": image_b64}},
            {"type": "text", "text": prompt},
        ]}],
    }


def solve_claude(frame: np.ndarray, api_key: str, model: str, allowed: Sequence[str],
                 timeout: float = 60.0) -> tuple[str, str]:
    """(정답 값, 근거)를 돌려줍니다. 실패하면 RuntimeError/ValueError."""
    options = list(allowed) + ["none"]   # none = 문제가 없는 화면
    body = build_claude_body(model, build_prompt(options), encode_image(frame))
    req = urllib.request.Request(
        API_URL, data=json.dumps(body).encode("utf-8"), method="POST",
        headers={"x-api-key": api_key, "anthropic-version": "2023-06-01", "content-type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.load(resp)
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = json.loads(exc.read().decode("utf-8", "replace")).get("error", {}).get("message", "")
        except Exception:
            pass
        hint = {401: "API 키가 올바르지 않습니다.", 403: "API 키 권한이 없습니다.",
                404: "모델 이름을 확인하세요.", 429: "요청 한도를 초과했습니다."}.get(exc.code, "")
        raise RuntimeError(mask_secret(f"API 오류 {exc.code}. {hint} {detail}".strip(), api_key)) from None
    except urllib.error.URLError as exc:
        raise RuntimeError(f"네트워크 오류: {mask_secret(str(exc.reason), api_key)}") from None
    except TimeoutError:
        raise RuntimeError("AI 응답 시간이 초과되었습니다.") from None
    text = "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")
    obj = extract_json(text)
    return normalize_answer(obj.get("answer"), options), str(obj.get("reason", "")).strip()


# ------------------------------------------------------------------ Gemini
def gemini_model_name(model: str) -> str:
    name = (model or "").strip() or GEMINI_DEFAULT_MODEL
    if name.startswith("models/"):
        name = name[len("models/"):]
    return name


def gemini_url(model: str) -> str:
    return f"{GEMINI_API_BASE}/{gemini_model_name(model)}:generateContent"


def build_gemini_body(prompt: str, image_b64: str) -> dict:
    return {
        "contents": [{"role": "user", "parts": [
            {"inlineData": {"mimeType": "image/png", "data": image_b64}},
            {"text": prompt},
        ]}],
        "generationConfig": {
            "maxOutputTokens": GEMINI_MAX_OUTPUT_TOKENS,
            "responseMimeType": "application/json",
            "responseSchema": {
                "type": "object",
                "properties": {"reason": {"type": "string"}, "answer": {"type": "string"}},
                "required": ["reason", "answer"],
            },
        },
    }


def extract_gemini_text(data: dict) -> str:
    """candidates의 최종 답변 text만 이어 붙입니다. (생각(thought) 파트는 건너뜀)"""
    texts = []
    finish = ""
    for cand in data.get("candidates") or []:
        if not isinstance(cand, dict):
            continue
        finish = finish or str(cand.get("finishReason") or "")
        content = cand.get("content") or {}
        for part in content.get("parts") or []:
            if not isinstance(part, dict) or part.get("thought"):
                continue
            text = part.get("text")
            if isinstance(text, str) and text:
                texts.append(text)
    if not texts:
        block = str((data.get("promptFeedback") or {}).get("blockReason") or "")
        detail = block or finish
        suffix = f" ({detail})" if detail else ""
        raise RuntimeError(f"Gemini 응답이 비어 있습니다{suffix}. 모델 이름과 안전 필터를 확인하세요.")
    return "".join(texts)


def _gemini_error_message(code: int, detail: str, status: str, api_key: str) -> str:
    lower = detail.lower()
    if code == 400 and ("api key" in lower or "api_key" in lower or "api-key" in lower):
        hint = "API 키가 올바르지 않습니다."
    elif status == "RESOURCE_EXHAUSTED":
        hint = "요청 한도(무료 티어 할당량)를 초과했습니다. 잠시 후 다시 시도하세요."
    else:
        hint = {400: "요청이 잘못되었습니다. 모델 이름을 확인하세요.",
                401: "API 키가 올바르지 않습니다.",
                403: "API 키 권한이 없습니다. (API가 사용 설정되어 있는지 확인하세요)",
                404: "모델 이름을 확인하세요.",
                429: "요청 한도(무료 티어 할당량)를 초과했습니다. 잠시 후 다시 시도하세요."}.get(code, "")
    return mask_secret(f"Gemini API 오류 {code}. {hint} {detail}".strip(), api_key)


def solve_gemini(frame: np.ndarray, api_key: str, model: str, allowed: Sequence[str],
                 timeout: float = 60.0) -> tuple[str, str]:
    """Google Gemini REST(generateContent)로 문제를 풉니다. (정답 값, 근거) — 실패하면 RuntimeError/ValueError."""
    options = list(allowed) + ["none"]
    body = build_gemini_body(build_prompt(options), encode_image(frame))
    req = urllib.request.Request(
        gemini_url(model), data=json.dumps(body).encode("utf-8"), method="POST",
        headers={"x-goog-api-key": api_key, "content-type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.load(resp)
    except urllib.error.HTTPError as exc:
        detail, status = "", ""
        try:
            err = json.loads(exc.read().decode("utf-8", "replace")).get("error", {})
            if isinstance(err, dict):
                detail = str(err.get("message") or "")
                status = str(err.get("status") or "")
        except Exception:
            pass
        raise RuntimeError(_gemini_error_message(exc.code, detail, status, api_key)) from None
    except urllib.error.URLError as exc:
        raise RuntimeError(f"네트워크 오류: {mask_secret(str(exc.reason), api_key)}") from None
    except TimeoutError:
        raise RuntimeError("AI 응답 시간이 초과되었습니다.") from None
    except ValueError:
        raise RuntimeError("Gemini 응답을 JSON으로 읽지 못했습니다.") from None
    text = extract_gemini_text(data)
    obj = extract_json(mask_secret(text, api_key))
    reason = mask_secret(str(obj.get("reason", "")).strip(), api_key)
    return normalize_answer(obj.get("answer"), options), reason


def solve(frame: np.ndarray, api_key: str, model: str, allowed: Sequence[str],
          timeout: float = 60.0, provider: str = "claude") -> tuple[str, str]:
    """provider(\"claude\" | \"gemini\")에 맞는 API로 풉니다. 기본값은 기존과 같은 Claude."""
    prov = (provider or "claude").strip().lower()
    if prov == "gemini":
        return solve_gemini(frame, api_key, model, allowed, timeout)
    if prov != "claude":
        raise ValueError(f"지원하지 않는 AI 제공자입니다: {provider!r}")
    return solve_claude(frame, api_key, model, allowed, timeout)
