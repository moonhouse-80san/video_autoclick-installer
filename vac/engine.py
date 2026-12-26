"""감시/클릭 상태머신. GUI·Windows API와 분리되어 있어 가짜 입력으로 테스트할 수 있습니다.

흐름:  WAIT_FREEZE(정지 대기) → 클릭 → WAIT_MOTION(다시 움직일 때까지 대기) → 다음 단계 → ...
"""
from __future__ import annotations

import collections
import time
import traceback
from dataclasses import dataclass, field
from enum import Enum, auto
from pathlib import Path
from typing import Callable

import numpy as np

from . import ai
from .capture import imread_unicode
from .config import QUIZ_KEYS, Config
from .detector import MotionDetector, TemplateMatcher, frame_signature, signature_diff

RunResult = tuple[str, str]  # ("completed" | "stopped" | "error", 메시지)


class State(Enum):
    WAIT_FREEZE = auto()
    WAIT_MOTION = auto()


@dataclass
class StepPlan:
    index: int                          # 0부터 시작하는 원래 단계 번호
    click: tuple[int, int] | None       # 지정 좌표 (없으면 이미지 중앙 클릭)
    template: np.ndarray | None         # 있으면 화면에서 찾은 뒤에만 클릭

    @property
    def label(self) -> str:
        return f"{self.index + 1}번"


@dataclass
class QuizPlan:
    region: tuple[int, int, int, int]           # 문제가 나타나는 영역 (창 모드면 창 기준)
    points: dict[str, tuple[int, int]]          # "1".."5", "O", "X", "submit" → 클릭 좌표
    solver: Callable[[np.ndarray], tuple[str, str]]   # 영역 이미지 → (정답 | "none", 근거)
    after_templates: list[np.ndarray] = field(default_factory=list)   # 정답 후 순서대로 누를 버튼 이미지
    start_template: np.ndarray | None = None    # 있으면 이 이미지가 나타난 뒤에만 AI가 문제를 확인
    start_click: bool = True                    # 시작 이미지를 클릭할지
    start_visible_only: bool = True             # 시작 이미지가 사라지면 AI 문제 확인을 멈출지
    submit_delay: float = 1.0
    next_wait: float = 10.0


def build_quiz(config: Config, images_dir: Path, region=None,
               ignore_enabled: bool = False) -> tuple[QuizPlan | None, str]:
    """(계획, 안내문). 기능이 꺼져 있으면 (None, ""), 설정이 부족하면 (None, 안내문).
    region: 창 전체를 문제 영역으로 쓸 때 GUI가 계산해 넘겨주는 영역(없으면 직접 지정한 영역 사용).
    ignore_enabled: 체크가 꺼져 있어도 설정이 충분하면 계획을 만들어 둠 (감시 도중 체크를 켜면 바로 쓰도록)."""
    q = config.quiz
    if not q.enabled and not ignore_enabled:
        return None, ""
    rect = tuple(region) if region else (tuple(q.region) if q.region else None)
    if rect is None:
        return None, ("AI 문제 풀기: 문제 영역을 지정하세요. "
                      "(영역 · 단계 탭에서 대상 창을 지정하고 '창 전체 사용'을 켜거나, 영역을 드래그로 지정)")
    points = {k: (v[0], v[1]) for k, v in q.points.items() if v}
    allowed = [k for k in QUIZ_KEYS if k in points and k != "submit"]
    if not allowed:
        return None, "AI 문제 풀기: 보기(1~5 / O / X) 클릭 좌표를 하나 이상 지정하세요."

    def load(name: str, title: str):
        img = imread_unicode(images_dir / name)
        if img is None:
            return None, f"AI 문제 풀기: {title} 이미지를 읽을 수 없습니다. 다시 등록하세요."
        if img.shape[0] >= rect[3] or img.shape[1] >= rect[2]:
            return None, f"AI 문제 풀기: {title} 이미지가 문제 영역보다 큽니다. 영역을 넓히거나 이미지를 작게 다시 등록하세요."
        return img, ""

    start = None
    if q.start_image:
        start, problem = load(q.start_image, "시작")
        if start is None:
            return None, problem
    after = []
    for i, name in enumerate(q.after_images, 1):
        if not name:        # 아직 캡처하지 않은 빈 칸은 건너뜀
            continue
        img, problem = load(name, f"정답 후 버튼 {i}번")
        if img is None:
            return None, problem
        after.append(img)
    provider = q.ai_provider if q.ai_provider in ai.PROVIDERS else "claude"
    saved_key = q.gemini_api_key if provider == "gemini" else q.api_key
    key = ai.api_key_for(provider, saved_key)
    if not key:
        env_name = ai.env_key_names(provider)[0]
        label = "Gemini " if provider == "gemini" else ""
        return None, f"AI 문제 풀기: {label}API 키를 입력하세요. (또는 환경변수 {env_name})"
    saved_model = q.gemini_model if provider == "gemini" else q.model
    model = saved_model.strip() or ai.default_model(provider)
    return QuizPlan(rect, points, lambda frame: ai.solve(frame, key, model, allowed, provider=provider),
                    after, start, q.start_click, q.start_visible_only, q.submit_delay, q.next_wait), ""


def build_plans(config: Config, images_dir: Path, log: Callable[[str], None] = lambda m: None) -> list[StepPlan]:
    plans = []
    for i, step in enumerate(config.steps):
        template = None
        if config.settings.use_images and step.image:
            template = imread_unicode(images_dir / step.image)
            if template is None:
                log(f"{i + 1}번 이미지 파일을 읽을 수 없습니다: {step.image}")
        click = (step.click_x, step.click_y) if step.has_click() else None
        if template is None and click is None:
            continue
        plans.append(StepPlan(i, click, template))
    return plans


class Engine:
    RESUME_WINDOW = 3.0   # 이 시간 안에
    RESUME_HITS = 2       # 움직임이 이 횟수 이상 잡히면 '다시 움직임'
    MAX_RETRIES = 3
    QUIZ_CHANGE_RATIO = 0.01     # 문제 영역에서 이 비율 넘게 바뀌면 '다른 화면'
    QUIZ_SETTLE = 1.0            # 화면이 이 시간 이상 그대로여야 '멈췄다'고 보고 AI에 질문
    QUIZ_MAX_CALLS_PER_MIN = 6   # 분당 AI 호출 상한 (비용 폭주 방지)
    QUIZ_HOLD_TIMEOUT = 30.0     # 정답 후 화면이 안 넘어가도 이 시간 뒤엔 일반 단계 재개
    QUIZ_NEXT_POLL = 0.5         # 정답 후 버튼 이미지를 찾는 간격(초)
    QUIZ_START_LOST_GRACE = 8.0  # 시작 이미지가 이 시간(초) 계속 안 보이면 '사라졌다'고 판단 (순간적인 가림 무시)
    QUIZ_SESSION_IDLE = 300.0    # 시작 이미지를 쓸 때: 이 시간(초) 동안 문제를 못 풀면 퀴즈/시험 종료로 보고 AI 확인을 멈춤
    QUIZ_MAX_TRIES = 2           # AI 풀이 연속 실패 허용 횟수, 넘으면 중지
    MIN_CLICK_GAP = 2.0   # 이미지 단계에서 같은 이미지를 연속 클릭하지 않도록 하는 최소 간격(초)

    def __init__(self, region, plans, settings, grabber, clicker, idle_fn,
                 log: Callable[[str], None], status: Callable[[str], None],
                 clock: Callable[[], float] = time.monotonic,
                 quiz: QuizPlan | None = None, sleep: Callable[[float], None] = time.sleep):
        self.region = tuple(region) if region else None
        self.plans = plans
        self.settings = settings
        self.grabber = grabber
        self.clicker = clicker
        self.idle_fn = idle_fn
        self.log = log
        self.status = status
        self.clock = clock
        self.detector = MotionDetector(ratio_threshold=settings.motion_percent / 100.0)
        self.matcher = TemplateMatcher(settings.threshold)

        self.pos = 0
        self.state = State.WAIT_FREEZE
        self.still_since: float | None = None
        self.click_time = 0.0
        self.hits: collections.deque[float] = collections.deque()
        self.retries = 0
        self._last_note = 0.0
        self.last_click_time = -1e9
        self.quiz = quiz
        self.sleep = sleep
        self.quiz_enabled = True      # 감시 도중 GUI의 체크를 끄면 False (AI 문제 확인 중지)
        self.quiz_tries = 0
        self.quiz_pause = False
        self.q_prev = None            # 직전 확인 때의 문제 영역 서명
        self.q_stable_since = 0.0     # 문제 영역이 그대로인 상태가 시작된 시각
        self.q_asked = None           # AI에게 이미 물어본 화면의 서명
        self.q_hold_since: float | None = None   # 정답을 낸 뒤 화면이 넘어가길 기다리는 중
        self.quiz_calls: collections.deque[float] = collections.deque()
        self.quiz_active = quiz is None or quiz.start_template is None   # 시작 이미지가 없으면 항상 확인
        self.quiz_start_ready = True      # 시작 이미지가 한 번 사라져야 다시 시작을 인정
        self.quiz_last_activity = 0.0
        self.quiz_start_lost_since: float | None = None
        self.last_motion: float | None = None   # 영상 영역에서 마지막으로 움직임(또는 문제 풀이)이 있던 시각

    # ---- 한 번의 감시 주기 -------------------------------------------------
    def tick(self) -> RunResult | None:
        now = self.clock()
        if self.quiz is not None and self.quiz_enabled:
            result = self._quiz_tick(now)
            if result is not None:
                return result
            if self.quiz_pause:   # 문제 화면이 떠 있는 동안은 일반 단계를 잠시 멈춤
                self.last_motion = now   # 문제 풀이 중에는 '진행 중'으로 간주
                return None
        if not self.plans:        # AI 문제 풀기만 쓰는 경우
            self.status("문제 화면이 나타나길 기다리는 중..." if self.quiz_enabled
                        else "AI 문제 풀기가 꺼져 있습니다. (체크하면 다시 시작)")
            return None
        frame = self.grabber.grab_region(self.region)
        moved, ratio = self.detector.check(frame)
        if self.last_motion is None or moved:
            self.last_motion = now
        elif self.settings.stuck_seconds > 0 and now - self.last_motion >= self.settings.stuck_seconds:
            msg = f"화면이 {self.settings.stuck_seconds:g}초 동안 넘어가지 않아 감시를 중지했습니다."
            self.log(msg)
            return ("timeout", msg)
        if self.state is State.WAIT_FREEZE:
            # 이미지 단계가 하나라도 있으면 항상 우선순위 스캔 먼저 수행
            if any(p.template is not None for p in self.plans):
                return self._image_step(now)
            return self._wait_freeze(now, moved, ratio)
        return self._wait_motion(now, moved)

    def _quiz_tick(self, now: float) -> RunResult | None:
        """문제 영역이 바뀐 뒤 멈추면 AI에게 '문제인가? 정답은?'을 물어 정답을 클릭합니다.
        같은 화면은 한 번만 묻고, 정답을 낸 뒤 화면이 넘어갈 때까지 일반 단계는 멈춥니다."""
        q = self.quiz
        self.quiz_pause = False
        frame = self.grabber.grab_region(q.region)
        sig = frame_signature(frame)
        active = self._quiz_session(now, frame, sig)

        if self.q_hold_since is not None:
            moved_on = self.q_asked is not None and signature_diff(sig, self.q_asked) > self.QUIZ_CHANGE_RATIO
            if moved_on or now - self.q_hold_since > self.QUIZ_HOLD_TIMEOUT:
                self.q_hold_since = None
            else:
                self.quiz_pause = True

        if not active:
            return None
        if self.q_prev is None or signature_diff(sig, self.q_prev) > self.QUIZ_CHANGE_RATIO:
            self.q_prev, self.q_stable_since = sig, now      # 화면이 바뀌는 중
            return None
        if now - self.q_stable_since < self.QUIZ_SETTLE:
            return None
        if self.q_asked is not None and signature_diff(sig, self.q_asked) <= self.QUIZ_CHANGE_RATIO:
            return None                                       # 이미 물어본 화면

        while self.quiz_calls and now - self.quiz_calls[0] > 60:
            self.quiz_calls.popleft()
        if len(self.quiz_calls) >= self.QUIZ_MAX_CALLS_PER_MIN:
            self._note(now, f"AI 호출이 분당 {self.QUIZ_MAX_CALLS_PER_MIN}회를 넘어 잠시 건너뜁니다.", every=60.0)
            return None
        if self.idle_fn() < self.settings.idle_wait:
            self.status("문제 영역이 멈춤 · 사용자 입력 중이라 대기")
            return None

        self.status("문제 영역이 멈춤 · AI가 문제인지 확인/풀이 중...")
        self.quiz_calls.append(now)
        try:
            answer, reason = q.solver(frame)
        except Exception as exc:
            self.quiz_tries += 1
            self.log(f"AI 풀이 실패({self.quiz_tries}/{self.QUIZ_MAX_TRIES}): {exc}")
            if self.quiz_tries >= self.QUIZ_MAX_TRIES:
                return ("error", f"AI가 문제를 풀지 못해 중지했습니다. 직접 풀어 주세요. ({exc})")
            return None
        self.quiz_tries = 0
        self.q_asked = sig
        if answer == "none":
            self.log(f"AI 판단: 문제 화면이 아님 · {reason}")
            return None
        point = q.points.get(answer)
        if point is None:
            return ("error", f"AI 정답 '{answer}'의 클릭 좌표가 지정되어 있지 않아 중지했습니다.")

        self.clicker(int(point[0]), int(point[1]))
        self.log(f"AI 정답 {answer} → ({point[0]}, {point[1]}) 클릭 · 근거: {reason}")
        self._click_after_buttons(q)
        self.quiz_last_activity = now
        self.q_hold_since = self.last_click_time = self.clock()
        self.quiz_pause = True
        return None

    def set_quiz_enabled(self, on: bool) -> None:
        """감시 도중 AI 문제 풀기를 켜고 끕니다. 끄면 문제 찾기(와 AI 호출)를 바로 멈춥니다."""
        if self.quiz is None or on == self.quiz_enabled:
            return
        self.quiz_enabled = on
        self.quiz_pause = False
        self.q_hold_since = None
        if on:   # 다시 켜면 처음 상태에서 시작
            self.q_prev = self.q_asked = None
            self.quiz_tries = 0
            self.quiz_active = self.quiz.start_template is None
            self.quiz_start_ready = True
            self.quiz_start_lost_since = None
        self.log("AI 문제 풀기를 켰습니다." if on else "AI 문제 풀기를 껐습니다. 문제 찾기를 멈춥니다.")

    def _quiz_session(self, now: float, frame: np.ndarray, sig: np.ndarray) -> bool:
        """시작 이미지가 등록돼 있으면, 그 이미지가 나타난 뒤에만 AI 문제 확인을 켭니다.
        시작 후 QUIZ_SESSION_IDLE초 동안 문제를 못 풀면 종료하고, 시작 이미지가 사라졌다 다시 나타나야 재시작합니다."""
        q = self.quiz
        if q.start_template is None:
            return True
        if self.quiz_active:
            if q.start_visible_only:
                best = self.matcher.best(frame, q.start_template)
                if best is not None and best[0] >= self.matcher.threshold:
                    self.quiz_start_lost_since = None
                elif self.quiz_start_lost_since is None:
                    self.quiz_start_lost_since = now
                elif now - self.quiz_start_lost_since >= self.QUIZ_START_LOST_GRACE:
                    self.quiz_active, self.quiz_start_ready = False, True
                    self.log("시작 이미지가 사라져 AI 문제 확인을 멈춥니다. (다시 나타나면 재개)")
                    return False
            if now - self.quiz_last_activity > self.QUIZ_SESSION_IDLE:
                self.quiz_active, self.quiz_start_ready = False, False
                self.log("퀴즈/시험이 끝난 것으로 보고 AI 문제 확인을 멈춥니다. (시작 이미지가 다시 나타나면 재개)")
                return False
            return True
        best = self.matcher.best(frame, q.start_template)
        score = best[0] if best else 0.0
        threshold = self.matcher.threshold
        if best is None or score < threshold:
            self.quiz_start_ready = True
            self.status(f"AI 문제 풀기 · 시작 이미지를 기다리는 중... (일치도 {score:.2f} / 기준 {threshold:.2f})")
            self._note(now, f"AI 문제 풀기: 시작 이미지를 기다리는 중 (현재 일치도 {score:.2f}, 기준 {threshold:.2f})", every=30.0)
            return False
        if not self.quiz_start_ready or self.idle_fn() < self.settings.idle_wait:
            return False
        x = q.region[0] + best[1][0] + q.start_template.shape[1] // 2
        y = q.region[1] + best[1][1] + q.start_template.shape[0] // 2
        if q.start_click:
            self.clicker(int(x), int(y))
            self.log(f"퀴즈/시험 시작 이미지 발견(일치 {score:.2f}) → ({x}, {y}) 클릭 · AI 문제 확인 시작")
            self.last_click_time = now
        else:
            self.log(f"퀴즈/시험 시작 이미지 발견(일치 {score:.2f}) · AI 문제 확인 시작")
        self.quiz_active, self.quiz_start_ready = True, False
        self.quiz_start_lost_since = None
        self.quiz_last_activity = now
        self.q_asked = None       # 시작 이미지가 문제 화면에 계속 보이는 경우도 있으므로, 이 화면도 문제인지 확인
        self.q_prev = None
        return True

    def _click_after_buttons(self, q: QuizPlan) -> None:
        """정답 클릭 뒤: 등록한 버튼 이미지를 순서대로 찾아 클릭. 이미지가 없으면 제출 좌표."""
        submit = q.points.get("submit")
        if not q.after_templates:
            if submit:
                self.sleep(q.submit_delay)
                self._click_submit_point(submit)
            return
        self.sleep(q.submit_delay)
        for idx, template in enumerate(q.after_templates, 1):
            label = f"정답 후 버튼 {idx}번"
            if not self._click_template(q, template, label):
                first = idx == 1 and submit
                self.log(f"{label} 이미지를 찾지 못했습니다." + (" 제출 좌표로 대신 클릭합니다." if first else ""))
                if first:
                    self._click_submit_point(submit)

    def _click_submit_point(self, submit) -> None:
        if submit:
            self.clicker(int(submit[0]), int(submit[1]))
            self.log(f"제출 → ({submit[0]}, {submit[1]}) 클릭")

    def _click_template(self, q: QuizPlan, template: np.ndarray, label: str) -> bool:
        """문제 영역에서 template이 나타날 때까지(최대 next_wait초) 기다렸다가 클릭. 못 찾으면 False."""
        for _ in range(max(1, int(q.next_wait / self.QUIZ_NEXT_POLL))):
            hit = self.matcher.find(self.grabber.grab_region(q.region), template)
            if hit is not None:
                x, y = q.region[0] + hit.cx, q.region[1] + hit.cy
                self.clicker(int(x), int(y))
                self.log(f"{label} 이미지 발견(일치 {hit.score:.2f}) → ({x}, {y}) 클릭")
                return True
            self.sleep(self.QUIZ_NEXT_POLL)
        return False

    def _image_step(self, now: float) -> RunResult | None:
        """이미지 우선순위 스캔 (1 > 2 > 3).
        - 1번 이미지가 있으면 1번만 클릭하고 2·3번은 건너뜀
        - 1번 없고 2번 있으면 2번만 클릭하고 3번은 건너뜀
        - 클릭 후에도 감시는 절대 종료하지 않음 (F8로만 중지)
        """
        if now - self.last_click_time < self.MIN_CLICK_GAP:
            return None

        # 등록된 이미지 단계만 1번 → 2번 → 3번 순으로 검사
        image_plans = [(i, p) for i, p in enumerate(self.plans) if p.template is not None]
        if not image_plans:
            return None

        for i, p in image_plans:
            found = self._find(p.template)
            if found is None:
                continue  # 이 번호 없음 → 다음 우선순위 시도

            # 가장 높은 우선순위 이미지 발견 → 클릭 후 나머지 전부 Pass
            if self.idle_fn() < self.settings.idle_wait:
                self.status(f"{p.label} · 이미지 발견, 사용자 입력 중이라 클릭 보류")
                return None

            target = p.click or (found[0], found[1])
            self.clicker(int(target[0]), int(target[1]))
            self.last_click_time = now
            self.log(f"{p.label} 이미지 발견(일치 {found[2]:.2f}) → ({target[0]}, {target[1]}) 클릭")

            # 클릭 후에도 감시 계속 (완료로 끝내지 않음)
            self.pos = 0
            self.retries = 0
            self._to_wait_freeze(now)
            return None

        # 어떤 이미지도 화면에 없음 → 계속 감시
        labels = "·".join(p.label for _, p in image_plans)
        self.status(f"{labels} · 화면에 이미지가 나타나길 기다리는 중...")
        return None

    def _wait_freeze(self, now: float, moved: bool, ratio: float) -> RunResult | None:
        plan = self.plans[self.pos]
        s = self.settings
        if moved:
            self.still_since = now
            self.status(f"{plan.label} 대기 · 화면이 움직이는 중 (변화 {ratio * 100:.2f}%)")
            return None
        if self.still_since is None:
            self.still_since = now
        elapsed = now - self.still_since
        if elapsed < s.freeze_seconds:
            self.status(f"{plan.label} 대기 · 정지 {elapsed:.1f}/{s.freeze_seconds:g}초")
            return None

        target = plan.click
        if target is None:  # build_plans가 걸러내므로 정상적으로는 오지 않음
            return ("error", f"{plan.label}: 클릭할 좌표나 이미지가 없습니다.")

        if self.idle_fn() < s.idle_wait:
            self.status(f"{plan.label} · 사용자 입력 중이라 클릭 보류")
            return None

        self.clicker(int(target[0]), int(target[1]))
        self.last_click_time = now
        self.log(f"{plan.label} 정지 {elapsed:.1f}초 감지 → ({target[0]}, {target[1]}) 클릭")

        if self.pos == len(self.plans) - 1 and not s.loop:
            self.log("모든 단계를 완료했습니다.")
            return ("completed", "모든 단계를 완료했습니다.")
        self.state = State.WAIT_MOTION
        self.click_time = now
        self.hits.clear()
        return None

    def _wait_motion(self, now: float, moved: bool) -> RunResult | None:
        plan = self.plans[self.pos]
        s = self.settings
        if moved:
            self.hits.append(now)
        window = max(self.RESUME_WINDOW, s.interval * (self.RESUME_HITS + 0.5))   # 확인 간격이 길어도 2회 감지가 가능하도록
        while self.hits and now - self.hits[0] > window:
            self.hits.popleft()

        if len(self.hits) >= self.RESUME_HITS:
            self.log(f"{plan.label} 클릭 후 화면이 다시 움직임 → 다음 단계")
            self.pos += 1
            if self.pos >= len(self.plans):
                self.pos = 0
                self.log("마지막 단계까지 끝났습니다. 처음(1단계)부터 반복합니다.")
            self.retries = 0
            self._to_wait_freeze(now)
            return None

        waited = now - self.click_time
        if s.retry_seconds > 0 and waited >= s.retry_seconds:
            self.retries += 1
            if self.retries > self.MAX_RETRIES:
                msg = f"{plan.label} 클릭 후에도 화면이 움직이지 않아 중지했습니다."
                self.log(msg)
                return ("error", msg)
            self.log(f"{plan.label} 클릭 후 {s.retry_seconds:g}초간 움직임 없음 → 다시 시도 "
                     f"({self.retries}/{self.MAX_RETRIES})")
            self._to_wait_freeze(now)
            return None

        self.status(f"{plan.label} 클릭 완료 · 화면이 다시 움직이길 기다리는 중 ({waited:.0f}초)")
        return None

    def _to_wait_freeze(self, now: float) -> None:
        self.state = State.WAIT_FREEZE
        self.still_since = now
        self.hits.clear()

    def _find(self, template: np.ndarray) -> tuple[int, int, float] | None:
        """감시 영역 안에서만 이미지를 찾습니다.
        (프로그램 창에 보이는 미리보기 이미지를 오탐하지 않도록)
        """
        frame = self.grabber.grab_region(self.region)
        if frame is None or frame.size == 0:
            return None
        hit = self.matcher.find(frame, template)
        if hit is None:
            return None
        # 영역 상대 좌표 → 화면 절대 좌표
        rx, ry = int(self.region[0]), int(self.region[1])
        return hit.cx + rx, hit.cy + ry, hit.score

    def _note(self, now: float, message: str, every: float = 10.0) -> None:
        if now - self._last_note >= every:
            self._last_note = now
            self.log(message)

    # ---- 스레드에서 실행 ---------------------------------------------------
    def run(self, stop_event) -> RunResult:
        self.log("감시를 시작했습니다.")
        try:
            while not stop_event.is_set():
                result = self.tick()
                if result is not None:
                    return result
                stop_event.wait(self.settings.interval)
        except Exception as exc:
            self.log("감시 오류:\n" + traceback.format_exc())
            return ("error", f"오류로 중단되었습니다: {exc}")
        self.log("감시를 중지했습니다.")
        return ("stopped", "감시 중지됨")
