"""설정 저장/불러오기. exe로 묶었을 때도 같은 폴더(또는 %APPDATA%)에 저장됩니다."""
from __future__ import annotations

import json
import os
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path

APP_NAME = "VideoAutoClick"
STEP_COUNT = 3
QUIZ_KEYS = ["1", "2", "3", "4", "5", "O", "X", "submit"]  # 보기 번호 / OX / 제출 버튼
AI_PROVIDERS = ("claude", "gemini")      # AI 문제 풀기 제공자 (기본: claude)
DEFAULT_GEMINI_MODEL = "gemini-3.5-flash-lite"


def _app_dir() -> Path:
    if getattr(sys, "frozen", False):  # PyInstaller exe
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def data_dir() -> Path:
    """config.json / images / 로그 저장 위치. 쓰기 불가하면 %APPDATA%로 대체."""
    base = _app_dir()
    try:
        (base / "images").mkdir(parents=True, exist_ok=True)
        probe = base / ".write_test"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        return base
    except OSError:
        alt = Path(os.environ.get("APPDATA") or Path.home()) / APP_NAME
        (alt / "images").mkdir(parents=True, exist_ok=True)
        return alt


@dataclass
class Step:
    image: str = ""  # images 폴더 안의 파일명
    click_x: int | None = None
    click_y: int | None = None

    def has_click(self) -> bool:
        return self.click_x is not None and self.click_y is not None


@dataclass
class Settings:
    freeze_seconds: float = 5.0     # 이 시간 동안 변화가 없으면 '정지'
    interval: float = 1.0           # 화면 비교 주기 (기본 1초)
    motion_percent: float = 0.5     # 바뀐 픽셀 비율(%)이 이 값 이상이면 '움직임'
    idle_wait: float = 1.0          # 사용자가 마우스/키보드를 쓰는 중이면 클릭 보류
    retry_seconds: float = 15.0     # 클릭 후 이 시간 동안 안 움직이면 재시도 (0=끔)
    stuck_seconds: float = 10.0     # 영상 화면이 이 시간(초) 동안 전혀 안 바뀌면 자동 중지 (0=끔)
    threshold: float = 0.85         # 이미지 일치도
    use_images: bool = True         # 이미지가 화면에 보일 때만 클릭
    loop: bool = False              # 마지막 단계 후 1번부터 반복
    restore_cursor: bool = True     # 클릭 후 마우스를 원래 위치로
    minimize_on_start: bool = False # 시작 시 창 최소화
    restore_window: bool = True     # (대상 창 모드) 클릭 후 원래 앞에 있던 창으로 복귀


def _coerce(default, value):
    if isinstance(default, bool):
        return value if isinstance(value, bool) else default
    if isinstance(default, (int, float)):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return default
        return float(value) if isinstance(default, float) else int(value)
    return default


def _int_or_none(value):
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _valid_region(reg) -> bool:
    return (isinstance(reg, list) and len(reg) == 4 and all(_int_or_none(v) is not None for v in reg)
            and reg[2] > 0 and reg[3] > 0)


def _valid_point(pt) -> bool:
    return isinstance(pt, list) and len(pt) == 2 and all(_int_or_none(v) is not None for v in pt)


@dataclass
class Quiz:
    """문제 영역이 바뀌어 멈추면 AI(Claude 또는 Gemini)가 문제인지 판단해 풀고 정답 위치를 클릭하는 기능.
    region/points는 대상 창이 있으면 창 기준, 없으면 화면 기준 좌표입니다."""
    enabled: bool = False
    use_window: bool = True                 # 대상 창이 지정돼 있으면 창 전체를 문제 영역으로 사용
    region: list[int] | None = None         # 직접 지정한 문제 영역 [left, top, width, height]
    start_image: str = ""                   # 퀴즈/시험이 시작될 때 나타나는 이미지 (비우면 항상 AI가 확인)
    start_click: bool = True                # 시작 이미지가 보이면 그 이미지를 클릭
    start_visible_only: bool = True         # 시작 이미지가 사라지면 AI 문제 확인을 멈춤 (끄면 시작 후 일정 시간 계속 확인)
    after_images: list[str] = field(default_factory=list)   # 정답 후 순서대로 누를 버튼 이미지들 ('' = 아직 캡처 안 한 칸)
    points: dict[str, list[int] | None] = field(default_factory=lambda: {k: None for k in QUIZ_KEYS})
    ai_provider: str = "claude"             # "claude" | "gemini"
    model: str = "claude-sonnet-5-5"         # Claude 모델
    api_key: str = ""                       # Claude API 키 (비워 두면 환경변수 ANTHROPIC_API_KEY 사용)
    gemini_model: str = DEFAULT_GEMINI_MODEL # Gemini 모델
    gemini_api_key: str = ""                # Gemini API 키 (비워 두면 환경변수 GEMINI_API_KEY / GOOGLE_API_KEY 사용)
    submit_delay: float = 1.0               # 정답 클릭 후 다음/제출 버튼을 찾기까지 대기(초)
    next_wait: float = 10.0                 # 정답 후 버튼 이미지가 나타나길 기다리는 최대 시간(초)


@dataclass
class Config:
    region: list[int] | None = None  # [left, top, width, height] (target이 있으면 창 기준, 없으면 화면 픽셀)
    target: dict | None = None       # 대상 창 {'title','cls','exe'}. 있으면 region/클릭 좌표는 창 기준
    steps: list[Step] = field(default_factory=lambda: [Step() for _ in range(STEP_COUNT)])
    settings: Settings = field(default_factory=Settings)
    left_collapsed: bool = False
    quiz: Quiz = field(default_factory=Quiz)

    def save(self, path: Path) -> None:
        data = {
            "region": self.region,
            "target": self.target,
            "steps": [asdict(s) for s in self.steps],
            "settings": asdict(self.settings),
            "left_collapsed": self.left_collapsed,
            "quiz": asdict(self.quiz),
        }
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)

    @classmethod
    def load(cls, path: Path) -> "Config":
        cfg = cls()
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return cfg
        if not isinstance(raw, dict):
            return cfg

        reg = raw.get("region")
        if (isinstance(reg, list) and len(reg) == 4
                and all(_int_or_none(v) is not None for v in reg) and reg[2] > 0 and reg[3] > 0):
            cfg.region = list(reg)

        tgt = raw.get("target")
        if isinstance(tgt, dict) and isinstance(tgt.get("cls"), str) and tgt["cls"]:
            cfg.target = {k: (tgt.get(k) if isinstance(tgt.get(k), str) else "") for k in ("title", "cls", "exe")}

        steps = raw.get("steps")
        if isinstance(steps, list):
            count = max(STEP_COUNT, len(steps))
            cfg.steps = [Step() for _ in range(count)]
            for i, item in enumerate(steps):
                if not isinstance(item, dict):
                    continue
                image = item.get("image", "")
                x, y = _int_or_none(item.get("click_x")), _int_or_none(item.get("click_y"))
                if x is None or y is None:
                    x = y = None
                cfg.steps[i] = Step(image=image if isinstance(image, str) else "", click_x=x, click_y=y)

        saved = raw.get("settings")
        if isinstance(saved, dict):
            for key, value in saved.items():
                if hasattr(cfg.settings, key):
                    setattr(cfg.settings, key, _coerce(getattr(cfg.settings, key), value))
            old_minutes = saved.get("stuck_minutes")   # 이전 버전(분 단위) 설정 변환
            if "stuck_seconds" not in saved and isinstance(old_minutes, (int, float)) and not isinstance(old_minutes, bool):
                cfg.settings.stuck_seconds = float(old_minutes) * 60

        if isinstance(raw.get("left_collapsed"), bool):
            cfg.left_collapsed = raw["left_collapsed"]

        qraw = raw.get("quiz")
        if isinstance(qraw, dict):
            q = cfg.quiz
            q.enabled = _coerce(q.enabled, qraw.get("enabled"))
            q.submit_delay = _coerce(q.submit_delay, qraw.get("submit_delay"))
            q.next_wait = _coerce(q.next_wait, qraw.get("next_wait"))
            q.start_click = _coerce(q.start_click, qraw.get("start_click"))
            q.start_visible_only = _coerce(q.start_visible_only, qraw.get("start_visible_only"))
            imgs = qraw.get("after_images")
            if isinstance(imgs, list):
                q.after_images = [x for x in imgs if isinstance(x, str)]
            else:   # 이전 버전(다음/제출 + 결과 확인 이미지) 설정을 목록으로 변환
                q.after_images = [qraw[k] for k in ("next_image", "result_image")
                                  if isinstance(qraw.get(k), str) and qraw[k]]
            q.use_window = _coerce(q.use_window, qraw.get("use_window"))
            provider = qraw.get("ai_provider")
            if isinstance(provider, str) and provider.strip().lower() in AI_PROVIDERS:
                q.ai_provider = provider.strip().lower()
            for name in ("start_image", "model", "api_key", "gemini_model", "gemini_api_key"):
                if isinstance(qraw.get(name), str):
                    setattr(q, name, qraw[name])
            if _valid_region(qraw.get("region")):
                q.region = list(qraw["region"])
            pts = qraw.get("points")
            if isinstance(pts, dict):
                for key in QUIZ_KEYS:
                    if _valid_point(pts.get(key)):
                        q.points[key] = list(pts[key])
        return cfg
