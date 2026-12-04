"""Claude API(비전)로 퀴즈 화면을 읽고 정답을 고릅니다. 표준 라이브러리 urllib만 사용합니다."""
from __future__ import annotations

import base64
import json
import urllib.error
import urllib.request
from typing import Sequence

import cv2
import numpy as np

API_URL = "https://api.anthropic.com/v1/messages"
DEFAULT_MODEL = "claude-sonnet-5-5"
MAX_WIDTH = 1600
_CIRCLED = {"①": "1", "②": "2", "③": "3", "④": "4", "⑤": "5"}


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


def solve(frame: np.ndarray, api_key: str, model: str, allowed: Sequence[str],
          timeout: float = 60.0) -> tuple[str, str]:
    """(정답 값, 근거)를 돌려줍니다. 실패하면 RuntimeError/ValueError."""
    options = list(allowed) + ["none"]   # none = 문제가 없는 화면
    body = {
        "model": model or DEFAULT_MODEL,
        "max_tokens": 500,
        "messages": [{"role": "user", "content": [
            {"type": "image", "source": {"type": "base64", "media_type": "image/png",
                                         "data": encode_image(frame)}},
            {"type": "text", "text": build_prompt(options)},
        ]}],
    }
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
        raise RuntimeError(f"API 오류 {exc.code}. {hint} {detail}".strip()) from None
    except urllib.error.URLError as exc:
        raise RuntimeError(f"네트워크 오류: {exc.reason}") from None
    except TimeoutError:
        raise RuntimeError("AI 응답 시간이 초과되었습니다.") from None
    text = "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")
    obj = extract_json(text)
    return normalize_answer(obj.get("answer"), options), str(obj.get("reason", "")).strip()
