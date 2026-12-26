"""화면/Windows 없이 돌아가는 로직 테스트.  실행:  python -m unittest discover -s tests -v"""
import http.server
import json
import os
import sys
from unittest import mock
import tempfile
import threading
import unittest
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from vac import ai  # noqa: E402
from vac.capture import imread_unicode, imwrite_unicode  # noqa: E402
from vac.config import Config, Settings, Step  # noqa: E402
from vac.detector import MotionDetector, TemplateMatcher  # noqa: E402
from vac.engine import Engine, QuizPlan, StepPlan, build_quiz  # noqa: E402

H, W = 90, 160
STATIC = np.full((H, W, 3), 80, np.uint8)


def noise(t):
    return np.random.default_rng(int(t * 1000)).integers(0, 255, (H, W, 3), dtype=np.uint8)


class Clock:
    t = 0.0

    def __call__(self):
        return self.t


class FakeGrabber:
    def __init__(self, clock, frame_fn, screen=None, origin=(0, 0)):
        self.clock, self.frame_fn, self.screen, self.origin = clock, frame_fn, screen, origin

    def grab_region(self, rect):
        return self.frame_fn(self.clock.t)

    def grab_virtual(self):
        return self.screen, self.origin


def moving_windows(*windows):
    """windows: (시작, 끝) 구간에서는 움직이는 영상, 그 외에는 정지 화면"""
    return lambda t: noise(t) if any(a <= t < b for a, b in windows) else STATIC


def drive(plans, frame_fn, settings=None, screen=None, origin=(0, 0), idle_fn=lambda: 99.0, limit=100.0):
    settings = settings or Settings(freeze_seconds=5, interval=0.5, idle_wait=0, retry_seconds=0)
    clock, clicks, logs = Clock(), [], []
    eng = Engine((0, 0, W, H), plans, settings, FakeGrabber(clock, frame_fn, screen, origin),
                 lambda x, y: clicks.append((round(clock.t, 1), x, y)), idle_fn,
                 logs.append, lambda s: None, clock)
    result = None
    while result is None and clock.t <= limit:
        result = eng.tick()
        clock.t += settings.interval
    return result, clicks, logs


class MotionTests(unittest.TestCase):
    def test_static_is_not_motion(self):
        d = MotionDetector()
        d.check(STATIC)
        self.assertFalse(d.check(STATIC.copy())[0])

    def test_moving_is_motion(self):
        d = MotionDetector()
        d.check(noise(0))
        self.assertTrue(d.check(noise(1))[0])

    def test_small_blink_is_ignored_but_local_movement_is_caught(self):
        d = MotionDetector()
        d.check(STATIC)
        tiny = STATIC.copy()
        tiny[0:2, 0:2] = 255                      # 시계/커서 정도의 아주 작은 변화
        self.assertFalse(d.check(tiny)[0])
        d.reset()
        d.check(STATIC)
        local = STATIC.copy()
        local[20:50, 40:100] = 255                # 화면 일부가 움직임
        self.assertTrue(d.check(local)[0])


class TemplateTests(unittest.TestCase):
    def test_find_and_miss(self):
        rng = np.random.default_rng(1)
        screen = rng.integers(0, 255, (200, 300, 3), dtype=np.uint8)
        tpl = rng.integers(0, 255, (20, 30, 3), dtype=np.uint8)
        screen[50:70, 100:130] = tpl
        m = TemplateMatcher(0.85).find(screen, tpl)
        self.assertEqual((m.cx, m.cy), (115, 60))
        other = rng.integers(0, 255, (20, 30, 3), dtype=np.uint8)
        self.assertIsNone(TemplateMatcher(0.85).find(screen, other))
        self.assertIsNone(TemplateMatcher(0.85).find(screen, np.full((20, 30, 3), 7, np.uint8)))
        score, loc = TemplateMatcher(0.85).best(screen, tpl)
        self.assertTrue(score > 0.99 and loc == (100, 50))
        self.assertLess(TemplateMatcher(0.85).best(screen, other)[0], 0.85)   # 못 찾아도 점수는 알 수 있음


class EngineTests(unittest.TestCase):
    def test_sequence_clicks_in_order_and_waits_for_motion(self):
        plans = [StepPlan(0, (100, 100), None), StepPlan(1, (200, 200), None)]
        result, clicks, _ = drive(plans, moving_windows((0, 2), (10, 14)))
        self.assertEqual(result[0], "completed")
        self.assertEqual([(x, y) for _, x, y in clicks], [(100, 100), (200, 200)])
        self.assertGreaterEqual(clicks[1][0], 14 + 5)   # 2번은 화면이 다시 움직인 뒤 다시 멈춰야 클릭

    def test_no_second_click_without_motion(self):
        plans = [StepPlan(0, (1, 1), None), StepPlan(1, (2, 2), None)]
        no_timeout = Settings(freeze_seconds=5, interval=0.5, idle_wait=0, retry_seconds=0, stuck_seconds=0)
        result, clicks, _ = drive(plans, lambda t: STATIC, no_timeout, limit=60)
        self.assertIsNone(result)
        self.assertEqual(len(clicks), 1)

    def test_image_click_ignores_video_motion_and_origin_offset(self):
        """감시 영역(음수 좌표 모니터 포함) 안에서 이미지를 찾으면 영상 움직임과 무관하게 클릭하고 감시를 계속한다."""
        rng = np.random.default_rng(3)
        tpl = rng.integers(0, 255, (20, 30, 3), dtype=np.uint8)

        plans = [StepPlan(0, None, tpl)]
        settings = Settings(freeze_seconds=5, interval=0.5, idle_wait=0, retry_seconds=0)
        clock, clicks = Clock(), []

        class G(FakeGrabber):
            def grab_region(s, rect):
                # 매 tick마다 배경이 변해도(움직이는 영상) t>=12부터 영역 내부 (50..80, 80..100)에 이미지 등장
                frame = rng.integers(0, 255, (200, 300, 3), dtype=np.uint8)
                if clock.t >= 12:
                    frame[80:100, 50:80] = tpl          # 영역 내 중심 (65, 90)
                return frame

        eng = Engine((-1920, 10, 300, 200), plans, settings, G(clock, lambda t: noise(t)),
                     lambda x, y: clicks.append((clock.t, x, y)), lambda: 99.0,
                     lambda m: None, lambda s: None, clock)
        res = None
        while res is None and clock.t < 40:
            res = eng.tick()
            clock.t += 0.5
        # 이미지 모드는 클릭 후에도 감시를 계속하므로 completed가 되지 않음
        self.assertIsNone(res)
        self.assertGreaterEqual(len(clicks), 1)
        self.assertGreaterEqual(clicks[0][0], 12)
        self.assertLess(clicks[0][0], 13)   # 영상이 계속 움직여도 이미지가 나타나자마자 클릭
        self.assertEqual(clicks[0][1:], (65 - 1920, 90 + 10))   # 영역 시작 좌표(-1920, 10)가 더해진 절대 좌표

    def test_image_step_always_scans_priority_and_stays_watching(self):
        """이미지 단계가 있으면 이미지 우선순위 스캔 모드로 동작하며 클릭 후에도 감시를 유지한다."""
        rng = np.random.default_rng(5)
        base = rng.integers(0, 255, (200, 300, 3), dtype=np.uint8)
        tpl = rng.integers(0, 255, (20, 30, 3), dtype=np.uint8)
        with_tpl = base.copy()
        with_tpl[10:30, 10:40] = tpl  # 중심 (25, 20)
        plans = [StepPlan(0, None, tpl), StepPlan(1, (7, 7), None)]
        settings = Settings(freeze_seconds=5, interval=0.5, idle_wait=0, retry_seconds=0, stuck_seconds=60)
        clock, clicks = Clock(), []

        class G(FakeGrabber):
            def grab_region(s, rect):
                return with_tpl if 3 <= clock.t < 4 else base

        eng = Engine((0, 0, 300, 200), plans, settings, G(clock, moving_windows((0, 8))),
                     lambda x, y: clicks.append((clock.t, x, y)), lambda: 99.0,
                     lambda m: None, lambda s: None, clock)
        res = None
        while res is None and clock.t < 20:
            res = eng.tick()
            clock.t += 0.5
        self.assertIsNone(res)
        self.assertEqual([(x, y) for _, x, y in clicks], [(25, 20)])

    def test_waits_while_user_is_active(self):
        plans = [StepPlan(0, (5, 5), None)]
        settings = Settings(freeze_seconds=5, interval=0.5, idle_wait=1.0, retry_seconds=0)
        clock, clicks = Clock(), []
        eng = Engine((0, 0, W, H), plans, settings, FakeGrabber(clock, lambda t: STATIC),
                     lambda x, y: clicks.append(clock.t), lambda: 0.0 if clock.t < 9 else 5.0,
                     lambda m: None, lambda s: None, clock)
        res = None
        while res is None and clock.t < 30:
            res = eng.tick()
            clock.t += 0.5
        self.assertEqual(len(clicks), 1)
        self.assertGreaterEqual(clicks[0], 9)

    def test_stops_after_max_retries(self):
        plans = [StepPlan(0, (1, 1), None), StepPlan(1, (2, 2), None)]
        settings = Settings(freeze_seconds=5, interval=0.5, idle_wait=0, retry_seconds=3, stuck_seconds=60)
        result, clicks, _ = drive(plans, lambda t: STATIC, settings, limit=200)
        self.assertEqual(result[0], "error")
        self.assertEqual(len(clicks), Engine.MAX_RETRIES + 1)

    def test_loop_wraps_to_first_step(self):
        plans = [StepPlan(0, (1, 1), None)]
        settings = Settings(freeze_seconds=5, interval=0.5, idle_wait=0, retry_seconds=0, loop=True, stuck_seconds=60)
        result, clicks, _ = drive(plans, moving_windows((0, 2), (10, 14)), settings, limit=25)
        self.assertIsNone(result)
        self.assertEqual(len(clicks), 2)

    def test_run_honours_stop_event(self):
        plans = [StepPlan(0, (1, 1), None)]
        settings = Settings(freeze_seconds=5, interval=0.01, idle_wait=0, retry_seconds=0)
        ev = threading.Event()
        eng = Engine((0, 0, W, H), plans, settings, FakeGrabber(Clock(), lambda t: STATIC),
                     lambda x, y: None, lambda: 9.0, lambda m: None, lambda s: None)
        ev.set()
        self.assertEqual(eng.run(ev)[0], "stopped")

    def test_image_skips_missing_and_clicks_next(self):
        """1번 이미지가 없으면 2번을 클릭하고, 클릭 후에도 감시가 계속된다."""
        rng = np.random.default_rng(7)
        base = rng.integers(0, 255, (200, 300, 3), dtype=np.uint8)
        tpl1 = rng.integers(0, 255, (20, 30, 3), dtype=np.uint8)  # never appears
        tpl2 = rng.integers(0, 255, (20, 30, 3), dtype=np.uint8)
        with_tpl2 = base.copy()
        with_tpl2[40:60, 70:100] = tpl2  # center (85, 50)

        plans = [StepPlan(0, None, tpl1), StepPlan(1, None, tpl2)]
        settings = Settings(freeze_seconds=5, interval=0.5, idle_wait=0, retry_seconds=0, loop=True, stuck_seconds=60)
        clock, clicks = Clock(), []

        class G(FakeGrabber):
            def grab_region(s, rect):
                return with_tpl2 if clock.t < 1.0 else base

        eng = Engine((0, 0, 300, 200), plans, settings, G(clock, lambda t: STATIC),
                     lambda x, y: clicks.append((round(clock.t, 1), x, y)), lambda: 99.0,
                     lambda m: None, lambda s: None, clock)
        res = None
        while res is None and clock.t < 15:
            res = eng.tick()
            clock.t += 0.5
        self.assertIsNone(res)  # 감시 계속
        self.assertEqual(len(clicks), 1)
        self.assertEqual(clicks[0][1:], (85, 50))  # 2번만 클릭
        self.assertLess(clicks[0][0], 2)  # 1번을 기다리지 않고 바로 2번 클릭


class ConfigTests(unittest.TestCase):
    def test_roundtrip_and_korean_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "한글 폴더"
            folder.mkdir()
            cfg = Config(region=[-1920, 10, 640, 360])
            cfg.steps[1] = Step("step2.png", 300, -20)
            cfg.settings.freeze_seconds = 7
            cfg.save(folder / "config.json")
            back = Config.load(folder / "config.json")
            self.assertEqual(back.region, [-1920, 10, 640, 360])
            self.assertEqual((back.steps[1].image, back.steps[1].click_x, back.steps[1].click_y), ("step2.png", 300, -20))
            self.assertEqual(back.settings.freeze_seconds, 7.0)

            img = np.random.default_rng(0).integers(0, 255, (30, 40, 3), dtype=np.uint8)
            imwrite_unicode(folder / "그림.png", img)
            self.assertTrue(np.array_equal(imread_unicode(folder / "그림.png"), img))

    def test_corrupt_config_falls_back_to_defaults(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "config.json"
            p.write_text("{ not json", encoding="utf-8")
            self.assertIsNone(Config.load(p).region)
            p.write_text('{"region":[1,2],"steps":"x","settings":{"freeze_seconds":"abc","loop":true}}', encoding="utf-8")
            cfg = Config.load(p)
            self.assertIsNone(cfg.region)
            self.assertEqual(cfg.settings.freeze_seconds, 5.0)    # 값이 깨지면 기본값(5초)
            self.assertTrue(cfg.settings.loop)


class WindowTargetTests(unittest.TestCase):
    def test_pick_candidate_prefers_exact_title_then_similar(self):
        from vac.target import pick_candidate
        cands = [
            {"hwnd": 1, "title": "메모장", "cls": "Notepad", "exe": "notepad.exe"},
            {"hwnd": 2, "title": "강의 1강 - Google Chrome", "cls": "Chrome_WidgetWin_1", "exe": "chrome.exe"},
            {"hwnd": 3, "title": "뉴스 - Google Chrome", "cls": "Chrome_WidgetWin_1", "exe": "chrome.exe"},
        ]
        self.assertEqual(pick_candidate(cands, "뉴스 - Google Chrome", "Chrome_WidgetWin_1", "chrome.exe"), 3)
        self.assertEqual(pick_candidate(cands, "강의 2강 - Google Chrome", "Chrome_WidgetWin_1", "chrome.exe"), 2)
        self.assertIsNone(pick_candidate(cands, "x", "Other", "chrome.exe"))
        self.assertIsNone(pick_candidate([], "x", "Chrome_WidgetWin_1", "chrome.exe"))

    def test_is_pickable_rejects_desktop_taskbar_and_self(self):
        from vac.target import is_pickable
        self.assertFalse(is_pickable(None, 1))
        self.assertFalse(is_pickable({"cls": "Progman", "pid": 5}, 1))
        self.assertFalse(is_pickable({"cls": "Shell_TrayWnd", "pid": 5}, 1))
        self.assertFalse(is_pickable({"cls": "TkTopLevel", "pid": 1}, 1))
        self.assertTrue(is_pickable({"cls": "Chrome_WidgetWin_1", "pid": 5}, 1))

    def test_coordinate_conversion(self):
        from vac.target import point_to_client, rect_to_client
        client = (100, 50, 800, 600)
        self.assertEqual(rect_to_client((150, 100, 200, 100), client), (50, 50, 200, 100))
        self.assertEqual(rect_to_client((50, 20, 200, 100), client), (0, 0, 150, 70))  # 창 밖은 잘라냄
        self.assertIsNone(rect_to_client((0, 0, 50, 50), client))                       # 완전히 밖
        self.assertEqual(point_to_client((110, 60), client), (10, 10))
        self.assertIsNone(point_to_client((99, 60), client))
        self.assertIsNone(point_to_client((900, 60), client))

    def test_config_roundtrip_with_target(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "config.json"
            cfg = Config()
            cfg.target = {"title": "강의", "cls": "Chrome_WidgetWin_1", "exe": "chrome.exe"}
            cfg.region = [10, 20, 300, 200]
            cfg.settings.restore_window = False
            cfg.save(p)
            back = Config.load(p)
            self.assertEqual(back.target, cfg.target)
            self.assertEqual(back.region, [10, 20, 300, 200])
            self.assertFalse(back.settings.restore_window)
            p.write_text('{"target": {"title": 1}}', encoding="utf-8")
            self.assertIsNone(Config.load(p).target)  # cls 없으면 무시


class WindowGrabberTests(unittest.TestCase):
    class T:
        def __init__(self, hwnd=7):
            self.hwnd = hwnd

        def resolve(self):
            return self.hwnd

    def _patch(self, shot, minimized=False):
        from vac import winapi
        self._orig = (winapi.print_window, winapi.is_minimized)
        winapi.print_window = lambda hwnd: shot
        winapi.is_minimized = lambda hwnd: minimized
        self.addCleanup(lambda: (setattr(winapi, "print_window", self._orig[0]),
                                 setattr(winapi, "is_minimized", self._orig[1])))

    @staticmethod
    def _shot(fill=None, w=120, h=100, client=(10, 20, 100, 70)):
        arr = np.zeros((h, w, 4), np.uint8)
        if fill is not None:
            arr[20:90, 10:110, :3] = fill
        return w, h, arr.tobytes(), client

    def test_crops_client_and_region(self):
        from vac.capture import WindowGrabber
        self._patch(self._shot(fill=50))
        g = WindowGrabber(self.T())
        self.assertEqual(g.grab_client().shape, (70, 100, 3))
        self.assertEqual(g.grab_region((5, 5, 40, 30)).shape, (30, 40, 3))
        with self.assertRaises(RuntimeError):
            g.grab_region((500, 500, 40, 30))  # 창 밖

    def test_black_capture_minimized_and_missing_window_raise(self):
        from vac.capture import WindowGrabber
        self._patch(self._shot(fill=None))
        with self.assertRaises(RuntimeError):
            WindowGrabber(self.T()).grab_client()  # 완전 검은 화면 → 정지로 오인 금지
        self._patch(self._shot(fill=50), minimized=True)
        with self.assertRaises(RuntimeError):
            WindowGrabber(self.T()).grab_client()
        self._patch(self._shot(fill=50))
        with self.assertRaises(RuntimeError):
            WindowGrabber(self.T(hwnd=None)).grab_client()
        self._patch(None)
        with self.assertRaises(RuntimeError):
            WindowGrabber(self.T()).grab_client()

    def test_engine_works_with_window_relative_coordinates(self):
        """창 기준 좌표로 감시/클릭해도 엔진은 같은 좌표계를 그대로 클릭 함수에 전달."""
        plans = [StepPlan(0, (30, 40), None)]
        _, clicks, _ = drive(plans, moving_windows((0, 3)))
        self.assertEqual([(x, y) for _, x, y in clicks], [(30, 40)])


QUIZ_RECT = (500, 500, 300, 200)
NEXT_TPL = np.random.default_rng(31).integers(0, 255, (20, 30, 3), dtype=np.uint8)
RESULT_TPL = np.random.default_rng(32).integers(0, 255, (20, 30, 3), dtype=np.uint8)
START_TPL = np.random.default_rng(33).integers(0, 255, (20, 30, 3), dtype=np.uint8)
POINTS = {"1": (11, 11), "2": (22, 22), "3": (33, 33), "4": (44, 44), "O": (55, 55), "submit": (99, 99)}
START_CLICK = (500 + 35, 500 + 110)     # 시작 이미지 중심(영역 기준 (35, 110))의 화면 좌표


def screen(seed, with_next=True, with_result=False, with_start=False):
    """문제 영역 화면: seed마다 다른(=문제마다 다른) 내용 + 고정 위치의 버튼들"""
    img = np.random.default_rng(seed).integers(0, 255, (200, 300, 3), dtype=np.uint8)
    if with_next:
        img[150:170, 200:230] = NEXT_TPL           # 버튼 중심은 영역 기준 (215, 160)
    if with_result:
        img[20:40, 220:250] = RESULT_TPL           # 버튼 중심은 영역 기준 (235, 30)
    if with_start:
        img[100:120, 20:50] = START_TPL            # 중심은 영역 기준 (35, 110)
    return img


def quiz_frame(visible=True):
    return screen(1)


class RectGrabber:
    """영역(rect)별로 다른 화면을 돌려주는 가짜 캡처: 영상 영역 / 문제 영역"""

    def __init__(self, clock, video_fn, quiz_fn):
        self.clock, self.video_fn, self.quiz_fn = clock, video_fn, quiz_fn

    def grab_region(self, rect):
        return self.quiz_fn(self.clock.t) if tuple(rect) == QUIZ_RECT else self.video_fn(self.clock.t)


class QuizEngineTests(unittest.TestCase):
    def run_engine(self, plans, quiz_fn, solver, *, region=(0, 0, W, H), video=lambda t: STATIC,
                   busy_until=0.0, limit=30.0, points=None, after=(NEXT_TPL,),
                   start_template=None, start_click=True, enabled=True, toggles=(),
                   start_visible_only=False):
        settings = Settings(freeze_seconds=5, interval=0.5, idle_wait=1.0 if busy_until else 0,
                            retry_seconds=0, stuck_seconds=0)
        clock, clicks, sleeps, logs = Clock(), [], [], []
        quiz = QuizPlan(QUIZ_RECT, points or POINTS, solver, list(after), start_template, start_click,
                        start_visible_only=start_visible_only, submit_delay=1.0, next_wait=10.0)
        eng = Engine(region, plans, settings, RectGrabber(clock, video, quiz_fn),
                     lambda x, y: clicks.append((round(clock.t, 1), x, y)),
                     lambda: 0.0 if clock.t < busy_until else 99.0,      # 사용자가 busy_until초까지 입력 중
                     logs.append, lambda s: None, clock, quiz=quiz, sleep=sleeps.append)
        eng.quiz_enabled = enabled
        pending = list(toggles)                # [(시각, 켬/끔), ...] 감시 도중 체크를 바꾸는 상황
        result = None
        while result is None and clock.t <= limit:
            while pending and clock.t >= pending[0][0]:
                eng.set_quiz_enabled(pending.pop(0)[1])
            result = eng.tick()
            clock.t += settings.interval
        return result, clicks, sleeps, logs

    # 3초까지는 영상이 재생(화면이 계속 바뀜) → 3~20초 문제 A → 20초부터 다른 문제 B
    @staticmethod
    def two_questions(t):
        if t < 3:
            return noise(t)
        return screen(1) if t < 20 else screen(2)

    def test_solves_each_new_screen_once_and_clicks_after_button(self):
        calls = []
        result, clicks, sleeps, _ = self.run_engine([], self.two_questions,
                                                    lambda f: calls.append(1) or ("3", "근거"), limit=30)
        self.assertEqual(len(calls), 2)                                   # 문제 A, B 각각 한 번씩만
        self.assertEqual([(x, y) for _, x, y in clicks[:2]], [(33, 33), (500 + 215, 500 + 160)])  # 정답 → 다음 버튼
        self.assertEqual(clicks[0][0], 4.0)                               # 화면이 1초 이상 멈춘 뒤 질문
        self.assertEqual(sleeps[0], 1.0)

    def test_non_quiz_screen_is_not_clicked_and_not_asked_twice(self):
        calls = []
        result, clicks, _, logs = self.run_engine([], lambda t: screen(5) if t >= 3 else noise(t),
                                                  lambda f: calls.append(1) or ("none", "강의 슬라이드"))
        self.assertEqual((len(calls), clicks), (1, []))
        self.assertTrue(any("문제 화면이 아님" in m for m in logs))

    def test_moving_video_never_asks_ai(self):
        calls = []
        self.run_engine([], lambda t: noise(t), lambda f: calls.append(1) or ("1", ""), limit=20)
        self.assertEqual(calls, [])

    def test_steps_wait_until_the_screen_moves_on_after_answering(self):
        plans = [StepPlan(0, (1, 1), None)]
        # 문제 A(3초~) 풀이 후, 10초에 영상이 다시 재생되면 일반 단계 재개
        quiz_fn = lambda t: noise(t) if (t < 3 or t >= 10) else screen(1)
        result, clicks, _, _ = self.run_engine(plans, quiz_fn, lambda f: ("2", ""))
        step_clicks = [c for c in clicks if (c[1], c[2]) == (1, 1)]
        self.assertEqual(result[0], "completed")
        self.assertGreaterEqual(step_clicks[0][0], 10)                    # 문제 화면이 떠 있는 동안은 보류

    def test_clicks_added_buttons_in_order(self):
        result, clicks, _, _ = self.run_engine(
            [], lambda t: screen(1, with_result=True) if t >= 3 else noise(t), lambda f: ("2", ""),
            after=(NEXT_TPL, RESULT_TPL), limit=10)
        self.assertEqual([(x, y) for _, x, y in clicks[:3]],
                         [(22, 22), (500 + 215, 500 + 160), (500 + 235, 500 + 30)])   # 정답 → 버튼1 → 버튼2

    def test_missing_later_button_does_not_stop_the_run(self):
        result, clicks, sleeps, logs = self.run_engine(
            [], lambda t: screen(1) if t >= 3 else noise(t), lambda f: ("2", ""),
            after=(NEXT_TPL, RESULT_TPL), limit=12)
        self.assertIsNone(result)
        self.assertEqual(len(clicks), 2)
        self.assertTrue(any("정답 후 버튼 2번 이미지를 찾지 못했습니다" in m for m in logs))

    def test_falls_back_to_submit_point_when_first_button_not_found(self):
        result, clicks, sleeps, logs = self.run_engine(
            [], lambda t: screen(1, with_next=False) if t >= 3 else noise(t), lambda f: ("1", ""), limit=12)
        self.assertEqual([(x, y) for _, x, y in clicks[:2]], [(11, 11), (99, 99)])
        self.assertTrue(any("제출 좌표로 대신 클릭" in m for m in logs))
        self.assertEqual(len(sleeps), 1 + int(10 / Engine.QUIZ_NEXT_POLL))

    def test_submit_point_only_when_no_button_images(self):
        result, clicks, sleeps, _ = self.run_engine([], lambda t: screen(1) if t >= 3 else noise(t),
                                                    lambda f: ("4", ""), after=(), limit=8)
        self.assertEqual([(x, y) for _, x, y in clicks[:2]], [(44, 44), (99, 99)])
        self.assertEqual(sleeps, [1.0])

    def test_ox_answer_and_quiz_only_mode(self):
        result, clicks, _, _ = self.run_engine([], lambda t: screen(1) if t >= 3 else noise(t),
                                               lambda f: ("O", "참"), region=None, limit=8)
        self.assertIsNone(result)
        self.assertEqual((clicks[0][1], clicks[0][2]), (55, 55))

    def test_stops_with_error_after_two_ai_failures(self):
        def solver(frame):
            raise RuntimeError("API 오류 401")
        result, clicks, _, logs = self.run_engine([], lambda t: screen(1) if t >= 3 else noise(t), solver, limit=12)
        self.assertEqual(result[0], "error")
        self.assertEqual(clicks, [])
        self.assertEqual(sum("AI 풀이 실패" in m for m in logs), 2)

    def test_retries_immediately_after_a_failed_call(self):
        attempts = []

        def solver(frame):
            attempts.append(1)
            if len(attempts) == 1:
                raise RuntimeError("일시 오류")
            return "1", ""
        _, clicks, _, _ = self.run_engine([], lambda t: screen(1) if t >= 3 else noise(t), solver, limit=10)
        self.assertEqual(len(attempts), 2)
        self.assertEqual((clicks[0][1], clicks[0][2]), (11, 11))

    def test_stops_when_answer_has_no_click_point(self):
        result, clicks, _, _ = self.run_engine([], lambda t: screen(1) if t >= 3 else noise(t),
                                               lambda f: ("5", ""), limit=12)
        self.assertEqual(result[0], "error")
        self.assertEqual(clicks, [])

    def test_waits_for_user_idle_before_asking(self):
        result, clicks, _, _ = self.run_engine([], lambda t: screen(1) if t >= 2 else noise(t),
                                               lambda f: ("1", ""), busy_until=6, limit=12)
        self.assertGreaterEqual(clicks[0][0], 6)

    def test_ai_calls_are_rate_limited(self):
        calls = []
        # 3초마다 다른 정지 화면 → 매번 새 화면이지만 분당 호출 상한(6회)을 넘지 않음
        self.run_engine([], lambda t: screen(100 + int(t // 3), with_next=False),
                        lambda f: calls.append(1) or ("none", ""), limit=40)
        self.assertEqual(len(calls), Engine.QUIZ_MAX_CALLS_PER_MIN)

    # ---- 체크(켜기/끄기) ----
    def test_unchecked_never_asks_ai(self):
        calls = []
        _, clicks, _, _ = self.run_engine([], self.two_questions, lambda f: calls.append(1) or ("3", ""),
                                          enabled=False, limit=30)
        self.assertEqual((calls, clicks), ([], []))

    def test_unchecking_during_run_stops_looking_for_questions(self):
        calls = []
        _, clicks, _, logs = self.run_engine([], self.two_questions, lambda f: calls.append(1) or ("3", ""),
                                             toggles=[(10, False)], limit=40)
        self.assertEqual(len(calls), 1)               # 문제 A는 풀었고, 10초에 끈 뒤 나온 문제 B(20초)는 무시
        self.assertTrue(any("껐습니다" in m for m in logs))

    def test_checking_again_resumes_with_the_current_screen(self):
        calls = []
        self.run_engine([], self.two_questions, lambda f: calls.append(1) or ("3", ""),
                        toggles=[(10, False), (25, True)], limit=40)
        self.assertEqual(len(calls), 2)               # 25초에 다시 켜면 그때 떠 있는 문제 B를 풂

    # ---- 퀴즈/시험 시작 이미지 ----
    QUESTIONS = [screen(1), screen(2), screen(3), screen(1, with_start=True), screen(2, with_start=True)]

    @classmethod
    def smart_solver(cls, calls):
        """진짜 문제 화면에는 3번, 그 밖의 화면(시작 화면 등)에는 none 을 답하는 가짜 AI. calls에는 문제 여부를 기록"""
        def solve(frame):
            is_question = any(np.array_equal(frame, q) for q in cls.QUESTIONS)
            calls.append(is_question)
            return ("3", "문제") if is_question else ("none", "시작 화면")
        return solve
    @staticmethod
    def exam_flow(t):
        """3~6초 시작 화면(시작 이미지 표시) → 6초부터 문제 화면"""
        if t < 3:
            return noise(t)
        return screen(7, with_next=False, with_start=True) if t < 6 else screen(1)

    def test_ai_starts_only_after_start_image_and_clicks_it(self):
        calls = []
        _, clicks, _, logs = self.run_engine([], self.exam_flow, self.smart_solver(calls),
                                             start_template=START_TPL, limit=15)
        self.assertEqual(clicks[0][1:], START_CLICK)                       # 시작 이미지를 먼저 클릭
        self.assertEqual(sum(calls), 1)                                    # 문제 화면은 한 번 풀이
        self.assertEqual([(x, y) for _, x, y in clicks if (x, y) == (33, 33)].__len__(), 1)
        self.assertTrue(any("AI 문제 확인 시작" in m for m in logs))

    def test_start_without_clicking(self):
        calls = []
        _, clicks, _, _ = self.run_engine([], self.exam_flow, self.smart_solver(calls),
                                          start_template=START_TPL, start_click=False, limit=15)
        self.assertNotIn(START_CLICK, [c[1:] for c in clicks])
        self.assertEqual(sum(calls), 1)

    def test_question_screen_that_keeps_the_start_image_is_still_solved(self):
        """시작 이미지가 문제 화면에도 계속 보이는 경우(예: 퀴즈 제목)에도 그 화면의 문제를 풀어야 함"""
        calls = []
        _, clicks, _, _ = self.run_engine([], lambda t: screen(1, with_start=True) if t >= 3 else noise(t),
                                          self.smart_solver(calls), start_template=START_TPL, limit=15)
        self.assertEqual(sum(calls), 1)
        self.assertIn((33, 33), [c[1:] for c in clicks])

    def test_waiting_for_start_image_reports_match_score(self):
        _, _, _, logs = self.run_engine([], lambda t: screen(1), lambda f: ("1", ""),
                                        start_template=START_TPL, limit=35)
        self.assertTrue(any("시작 이미지를 기다리는 중 (현재 일치도" in m for m in logs))


    # ---- 시작 이미지가 사라지면 AI 확인 중지 ----
    @staticmethod
    def header_then_slides(t):
        """3~20초 퀴즈 화면(시작 이미지=제목이 계속 보임) → 20초부터 강의 슬라이드(3초마다 다른 화면)"""
        if t < 3:
            return noise(t)
        if t < 20:
            return screen(1, with_start=True)
        return screen(100 + int(t // 3), with_next=False)

    def test_stops_ai_checks_when_start_image_disappears(self):
        calls = []
        _, _, _, logs = self.run_engine([], self.header_then_slides, self.smart_solver(calls),
                                        start_template=START_TPL, start_visible_only=True, limit=60)
        self.assertTrue(any("시작 이미지가 사라져" in m for m in logs))
        self.assertLessEqual(len(calls), 4)           # 문제 1회 + 사라진 직후 유예(8초) 동안의 슬라이드 몇 번뿐

    def test_keeps_checking_after_start_image_disappears_when_option_is_off(self):
        calls = []
        self.run_engine([], self.header_then_slides, self.smart_solver(calls),
                        start_template=START_TPL, start_visible_only=False, limit=60)
        self.assertEqual(len(calls), Engine.QUIZ_MAX_CALLS_PER_MIN)   # 슬라이드마다 계속 호출(분당 상한까지)

    def test_resumes_when_start_image_comes_back(self):
        calls = []

        def flow(t):
            if t < 3:
                return noise(t)
            if t < 15:
                return screen(1, with_start=True)                       # 문제 1
            if t < 40:
                return screen(100 + int(t // 3), with_next=False)       # 슬라이드
            if t < 55:
                return screen(2, with_start=True)                       # 문제 2 (시작 이미지 다시 등장)
            return noise(t)
        _, clicks, _, _ = self.run_engine([], flow, self.smart_solver(calls), start_template=START_TPL,
                                          start_click=False, start_visible_only=True, limit=70)
        self.assertEqual(sum(calls), 2)

    def test_brief_flicker_of_start_image_does_not_end_the_session(self):
        calls = []

        def flow(t):
            if t < 3:
                return noise(t)
            if 10 <= t < 12:                                            # 2초 동안만 시작 이미지가 가려짐(유예 8초 미만)
                return screen(5, with_next=False)
            return screen(1, with_start=True) if t < 14 else screen(2, with_start=True)
        _, _, _, logs = self.run_engine([], flow, self.smart_solver(calls), start_template=START_TPL,
                                        start_click=False, start_visible_only=True, limit=30)
        self.assertFalse(any("시작 이미지가 사라져" in m for m in logs))
        self.assertGreaterEqual(sum(calls), 2)                          # 가림 이후 나온 문제 2도 계속 풂

    def test_no_ai_calls_before_the_start_image_appears(self):
        calls = []
        self.run_engine([], lambda t: screen(1) if t >= 3 else noise(t), lambda f: calls.append(1) or ("1", ""),
                        start_template=START_TPL, limit=30)
        self.assertEqual(calls, [])

    def test_session_ends_after_idle_and_restarts_on_new_start_image(self):
        calls = []

        def flow(t):
            if t < 3:
                return noise(t)
            if t < 6:
                return screen(7, with_next=False, with_start=True)      # 시작 1
            if t < 30:
                return screen(1)                                        # 문제 (7초쯤 풀이)
            if t < 45:
                return screen(2)                                        # 세션 종료 뒤 나온 화면 → 무시
            if t < 60:
                return noise(t)
            if t < 63:
                return screen(8, with_next=False, with_start=True)      # 시작 2
            return screen(3)
        with mock.patch.object(Engine, "QUIZ_SESSION_IDLE", 20.0):
            _, clicks, _, logs = self.run_engine([], flow, self.smart_solver(calls),
                                                 start_template=START_TPL, limit=80)
        self.assertEqual(sum(calls), 2)                                    # 시작1 뒤 문제1, 시작2 뒤 문제3 (세션 밖의 문제2는 무시)
        self.assertEqual([c for c in clicks if c[1:] == START_CLICK].__len__(), 2)
        self.assertTrue(any("끝난 것으로" in m for m in logs))

    def test_start_image_that_stays_visible_does_not_restart_after_session_end(self):
        with mock.patch.object(Engine, "QUIZ_SESSION_IDLE", 20.0):
            _, clicks, _, _ = self.run_engine([], lambda t: screen(7, with_next=False, with_start=True) if t >= 3 else noise(t),
                                              lambda f: ("none", ""), start_template=START_TPL, limit=60)
        self.assertEqual([c for c in clicks if c[1:] == START_CLICK].__len__(), 1)


class _Handler(http.server.BaseHTTPRequestHandler):
    reply = (200, {})
    seen = {}

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        _Handler.seen = {"key": self.headers.get("x-api-key"), "model": body["model"],
                         "has_image": body["messages"][0]["content"][0]["type"] == "image"}
        code, payload = _Handler.reply
        data = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *a):
        pass


class _GeminiHandler(http.server.BaseHTTPRequestHandler):
    reply = (200, {})
    seen = {}

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        parts = body["contents"][0]["parts"]
        image = [p for p in parts if "inlineData" in p]
        text = [p for p in parts if "text" in p]
        _GeminiHandler.seen = {
            "path": self.path,
            "key": self.headers.get("x-goog-api-key"),
            "has_image": bool(image and image[0]["inlineData"].get("mimeType") == "image/png"
                              and image[0]["inlineData"].get("data")),
            "prompt": text[0]["text"] if text else "",
            "response_mime": body.get("generationConfig", {}).get("responseMimeType"),
        }
        code, payload = _GeminiHandler.reply
        data = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *a):
        pass


class AiTests(unittest.TestCase):
    def test_normalize_answer(self):
        allowed = ["1", "2", "3", "4", "O", "X"]
        for raw, want in [("3", "3"), (" ③ ", "3"), ("4번", "4"), ("o", "O"), ("X", "X"), (2, "2")]:
            self.assertEqual(ai.normalize_answer(raw, allowed), want)
        self.assertEqual(ai.normalize_answer("none", allowed + ["none"]), "none")
        self.assertEqual(ai.normalize_answer("없음", allowed + ["none"]), "none")
        with self.assertRaises(ValueError):
            ai.normalize_answer("5", allowed)
        with self.assertRaises(ValueError):
            ai.normalize_answer("모르겠음", allowed)

    def test_extract_json_from_code_fence(self):
        self.assertEqual(ai.extract_json('설명 ```json\n{"answer": "2"}\n``` 끝')["answer"], "2")
        with self.assertRaises(ValueError):
            ai.extract_json("JSON 없음")

    def test_solve_against_local_server(self):
        server = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        old = ai.API_URL
        ai.API_URL = f"http://127.0.0.1:{server.server_port}/v1/messages"
        try:
            _Handler.reply = (200, {"content": [{"type": "text",
                                                 "text": '```json\n{"reason": "계산함", "answer": "③"}\n```'}]})
            answer = ai.solve(quiz_frame(True), "sk-test", "test-model", ["1", "2", "3", "4"])
            self.assertEqual(answer, ("3", "계산함"))
            self.assertEqual(_Handler.seen, {"key": "sk-test", "model": "test-model", "has_image": True})

            _Handler.reply = (200, {"content": [{"type": "text", "text": '{"reason": "영상 장면", "answer": "none"}'}]})
            self.assertEqual(ai.solve(quiz_frame(), "sk-test", "m", ["1", "2"]), ("none", "영상 장면"))

            _Handler.reply = (401, {"error": {"message": "invalid x-api-key"}})
            with self.assertRaises(RuntimeError) as ctx:
                ai.solve(quiz_frame(True), "bad", "m", ["1"])
            self.assertIn("API 키", str(ctx.exception))
        finally:
            ai.API_URL = old
            server.shutdown()
            server.server_close()


class GeminiAiTests(unittest.TestCase):
    def setUp(self):
        self.server = http.server.HTTPServer(("127.0.0.1", 0), _GeminiHandler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.old_base, self.old_api = ai.GEMINI_API_BASE, ai.API_URL
        ai.GEMINI_API_BASE = f"http://127.0.0.1:{self.server.server_port}/v1beta/models"
        ai.API_URL = "http://127.0.0.1:9/should-not-be-called"     # Claude API로 새면 실패

    def tearDown(self):
        ai.GEMINI_API_BASE, ai.API_URL = self.old_base, self.old_api
        self.server.shutdown()
        self.server.server_close()

    def test_request_payload_and_response_parsing(self):
        _GeminiHandler.reply = (200, {"candidates": [{"content": {"parts": [
            {"text": "생각: 3번이 맞다", "thought": True},
            {"text": '```json\n{"reason": "계산함", "answer": "③"}\n```'}]}}]})
        answer = ai.solve(quiz_frame(True), "AIza-test-key-123", "gemini-3.5-flash-lite",
                          ["1", "2", "3", "4"], provider="gemini")
        self.assertEqual(answer, ("3", "계산함"))
        seen = _GeminiHandler.seen
        self.assertEqual(seen["path"], "/v1beta/models/gemini-3.5-flash-lite:generateContent")
        self.assertEqual(seen["key"], "AIza-test-key-123")            # x-goog-api-key 헤더
        self.assertNotIn("AIza-test-key-123", seen["path"])           # 키가 주소(로그)에 남지 않음
        self.assertTrue(seen["has_image"])
        self.assertEqual(seen["response_mime"], "application/json")
        self.assertIn('"none"', seen["prompt"])

    def test_body_schema_default_model_and_none_answer(self):
        body = ai.build_gemini_body("질문", "QUJD")
        part = body["contents"][0]["parts"][0]["inlineData"]
        self.assertEqual((part["mimeType"], part["data"]), ("image/png", "QUJD"))
        conf = body["generationConfig"]
        self.assertEqual(conf["responseMimeType"], "application/json")
        self.assertEqual(conf["responseSchema"]["required"], ["reason", "answer"])
        self.assertEqual(ai.gemini_model_name("models/gemini-4-hydrogen"), "gemini-4-hydrogen")
        self.assertEqual(ai.default_model(), "claude-sonnet-5-5")
        self.assertEqual(ai.default_model("gemini"), "gemini-3.5-flash-lite")

        _GeminiHandler.reply = (200, {"candidates": [{"content": {"parts": [
            {"text": '{"reason": "영상 장면", "answer": "none"}'}]}}]})
        self.assertEqual(ai.solve(quiz_frame(), "k", "", ["1", "2"], provider="gemini"),
                         ("none", "영상 장면"))
        self.assertEqual(_GeminiHandler.seen["path"],
                         "/v1beta/models/gemini-3.5-flash-lite:generateContent")   # 빈 모델 → 기본값

    def test_error_messages_mask_key_and_explain(self):
        secret = "AIza-secret-key-123456"
        _GeminiHandler.reply = (400, {"error": {"code": 400, "status": "INVALID_ARGUMENT",
                                          "message": f"API key not valid: {secret}"}})
        with self.assertRaises(RuntimeError) as ctx:
            ai.solve(quiz_frame(True), secret, "m", ["1"], provider="gemini")
        msg = str(ctx.exception)
        self.assertIn("API 키", msg)
        self.assertNotIn(secret, msg)
        self.assertIn("***", msg)

        _GeminiHandler.reply = (429, {"error": {"status": "RESOURCE_EXHAUSTED", "message": "quota"}})
        with self.assertRaises(RuntimeError) as ctx:
            ai.solve(quiz_frame(True), "k-123456", "m", ["1"], provider="gemini")
        self.assertIn("한도", str(ctx.exception))

        _GeminiHandler.reply = (200, {"promptFeedback": {"blockReason": "SAFETY"}})
        with self.assertRaises(RuntimeError) as ctx:
            ai.solve(quiz_frame(True), "k-123456", "m", ["1"], provider="gemini")
        self.assertIn("비어 있", str(ctx.exception))
        self.assertIn("SAFETY", str(ctx.exception))

    def test_provider_dispatch_and_key_lookup(self):
        with self.assertRaises(ValueError):
            ai.solve(quiz_frame(True), "k", "m", ["1"], provider="openai")
        self.assertEqual(ai.mask_secret("키 sk-abcdef-123456 오류", "sk-abcdef-123456"), "키 *** 오류")
        env = {k: v for k, v in os.environ.items()
               if k not in ("GEMINI_API_KEY", "GOOGLE_API_KEY", "ANTHROPIC_API_KEY")}
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(ai.api_key_for("gemini", "  "), "")
            self.assertEqual(ai.api_key_for("gemini", " typed "), "typed")
        with mock.patch.dict(os.environ, {"GOOGLE_API_KEY": "goog-env"}, clear=True):
            self.assertEqual(ai.api_key_for("gemini", ""), "goog-env")
        with mock.patch.dict(os.environ, {"GEMINI_API_KEY": "g-env", "ANTHROPIC_API_KEY": "a-env"}, clear=True):
            self.assertEqual(ai.api_key_for("gemini", ""), "g-env")
            self.assertEqual(ai.api_key_for("claude", ""), "a-env")
            self.assertEqual(ai.env_key_names("claude"), ("ANTHROPIC_API_KEY",))
            self.assertEqual(ai.env_key_names("gemini")[0], "GEMINI_API_KEY")


class QuizConfigTests(unittest.TestCase):
    def test_roundtrip_and_bad_values(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            cfg = Config()
            cfg.quiz.enabled = True
            cfg.quiz.use_window = False
            cfg.quiz.start_image = "quiz_start.png"
            cfg.quiz.start_click = False
            cfg.quiz.start_visible_only = False
            cfg.quiz.after_images = ["a.png", "", "c.png"]
            cfg.quiz.region = [10, 20, 300, 200]
            cfg.quiz.points["3"] = [5, 6]
            cfg.quiz.points["submit"] = [7, 8]
            cfg.quiz.api_key = "sk-x"
            cfg.quiz.ai_provider = "gemini"
            cfg.quiz.gemini_api_key = "AIza-x"
            cfg.quiz.gemini_model = "gemini-4-hydrogen"
            cfg.quiz.next_wait = 5
            cfg.save(path)
            back = Config.load(path)
            self.assertTrue(back.quiz.enabled)
            self.assertFalse(back.quiz.use_window)
            self.assertEqual((back.quiz.start_image, back.quiz.start_click, back.quiz.start_visible_only),
                             ("quiz_start.png", False, False))
            self.assertEqual(back.quiz.after_images, ["a.png", "", "c.png"])
            self.assertEqual(back.quiz.region, [10, 20, 300, 200])
            self.assertEqual((back.quiz.points["3"], back.quiz.points["submit"], back.quiz.points["1"]),
                             ([5, 6], [7, 8], None))
            self.assertEqual((back.quiz.api_key, back.quiz.next_wait), ("sk-x", 5.0))
            self.assertEqual((back.quiz.ai_provider, back.quiz.gemini_api_key, back.quiz.gemini_model),
                             ("gemini", "AIza-x", "gemini-4-hydrogen"))
            self.assertFalse(hasattr(back.quiz, "cooldown_seconds"))

            path.write_text(json.dumps({"quiz": {"enabled": "yes", "region": [1, 2], "points": {"1": [1], "2": "x"},
                                                 "model": 5, "use_window": "no", "start_click": 3,
                                                 "after_images": ["ok.png", 5, None]}}), encoding="utf-8")
            bad = Config.load(path)
            self.assertFalse(bad.quiz.enabled)
            self.assertTrue(bad.quiz.use_window)             # 값이 깨지면 기본값(창 전체 사용)
            self.assertTrue(bad.quiz.start_click)
            self.assertTrue(bad.quiz.start_visible_only)      # 기본값: 시작 이미지가 사라지면 중지
            self.assertEqual(bad.quiz.after_images, ["ok.png"])
            self.assertIsNone(bad.quiz.region)
            self.assertTrue(all(v is None for v in bad.quiz.points.values()))
            self.assertEqual(bad.quiz.model, "claude-sonnet-5-5")
            self.assertEqual(bad.quiz.ai_provider, "claude")              # 없거나 깨지면 기본: Claude
            self.assertEqual(bad.quiz.gemini_model, "gemini-3.5-flash-lite")
            self.assertEqual(bad.quiz.gemini_api_key, "")
            path.write_text(json.dumps({"quiz": {"ai_provider": "openai"}}), encoding="utf-8")
            self.assertEqual(Config.load(path).quiz.ai_provider, "claude")
            path.write_text(json.dumps({"quiz": {"ai_provider": " GEMINI ", "gemini_api_key": 5}}),
                            encoding="utf-8")
            loaded = Config.load(path)
            self.assertEqual(loaded.quiz.ai_provider, "gemini")
            self.assertEqual(loaded.quiz.gemini_api_key, "")

    def test_build_quiz_with_gemini_provider(self):
        with tempfile.TemporaryDirectory() as tmp:
            images = Path(tmp)
            cfg = Config()
            cfg.quiz.enabled = True
            cfg.quiz.points["2"] = [1, 1]
            cfg.quiz.region = [5, 6, 300, 200]
            cfg.quiz.ai_provider = "gemini"
            cfg.quiz.gemini_api_key = "AIza-saved"
            cfg.quiz.gemini_model = "gemini-4-hydrogen"
            old = {k: os.environ.pop(k, None) for k in ("GEMINI_API_KEY", "GOOGLE_API_KEY")}
            try:
                cfg.quiz.gemini_api_key = ""
                problem = build_quiz(cfg, images)[1]
                self.assertIn("Gemini API 키", problem)
                self.assertIn("GEMINI_API_KEY", problem)
                os.environ["GEMINI_API_KEY"] = "g-env"
                plan, problem = build_quiz(cfg, images)
                self.assertEqual(problem, "")
                with mock.patch.object(ai, "solve", return_value=("2", "근거")) as solve_mock:
                    self.assertEqual(plan.solver(np.zeros((10, 10, 3), np.uint8)), ("2", "근거"))
                args, kwargs = solve_mock.call_args
                self.assertEqual(args[1:3], ("g-env", "gemini-4-hydrogen"))
                self.assertEqual(kwargs.get("provider"), "gemini")

                cfg.quiz.gemini_api_key = "AIza-saved"          # 입력한 키가 환경변수보다 우선
                plan = build_quiz(cfg, images)[0]
                with mock.patch.object(ai, "solve", return_value=("2", "근거")) as solve_mock:
                    plan.solver(np.zeros((10, 10, 3), np.uint8))
                self.assertEqual(solve_mock.call_args.args[1:3], ("AIza-saved", "gemini-4-hydrogen"))
            finally:
                os.environ.pop("GEMINI_API_KEY", None)
                for k, v in old.items():
                    if v is not None:
                        os.environ[k] = v

    def test_old_next_and_result_images_are_converted(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            path.write_text(json.dumps({"quiz": {"next_image": "quiz_next.png", "result_image": "quiz_result.png"}}),
                            encoding="utf-8")
            self.assertEqual(Config.load(path).quiz.after_images, ["quiz_next.png", "quiz_result.png"])
            path.write_text(json.dumps({"quiz": {"next_image": "quiz_next.png", "result_image": ""}}), encoding="utf-8")
            self.assertEqual(Config.load(path).quiz.after_images, ["quiz_next.png"])

    def test_build_quiz_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            images = Path(tmp)
            cfg = Config()
            self.assertEqual(build_quiz(cfg, images), (None, ""))                 # 꺼짐
            cfg.quiz.enabled = True
            self.assertIn("영역", build_quiz(cfg, images)[1])                    # 영역 없음
            region = (0, 0, 300, 200)                                             # 창 전체 사용 시 GUI가 넘겨주는 영역
            self.assertIn("좌표", build_quiz(cfg, images, region)[1])
            cfg.quiz.points["2"] = [1, 1]
            old = os.environ.pop("ANTHROPIC_API_KEY", None)
            try:
                self.assertIn("API 키", build_quiz(cfg, images, region)[1])
                os.environ["ANTHROPIC_API_KEY"] = "sk-env"
                plan, problem = build_quiz(cfg, images, region)
                self.assertEqual(problem, "")
                self.assertEqual((plan.points, plan.region, plan.after_templates, plan.start_template),
                                 ({"2": (1, 1)}, region, [], None))
                with mock.patch.object(ai, "solve", return_value=("2", "근거")) as solve_mock:
                    plan.solver(np.zeros((10, 10, 3), np.uint8))
                self.assertEqual(solve_mock.call_args.args[1:3], ("sk-env", "claude-sonnet-5-5"))
                self.assertEqual(solve_mock.call_args.kwargs.get("provider"), "claude")

                cfg.quiz.region = [5, 6, 300, 200]                                # 직접 지정한 영역
                self.assertEqual(build_quiz(cfg, images)[0].region, (5, 6, 300, 200))

                cfg.quiz.after_images = ["", "btn1.png", "btn2.png"]              # 빈 칸은 건너뜀, 파일 없음
                self.assertIn("정답 후 버튼 2번", build_quiz(cfg, images, region)[1])
                imwrite_unicode(images / "btn1.png", NEXT_TPL)
                imwrite_unicode(images / "btn2.png", RESULT_TPL)
                plan = build_quiz(cfg, images, region)[0]
                self.assertEqual(len(plan.after_templates), 2)
                self.assertIn("큽니다", build_quiz(cfg, images, (0, 0, 20, 10))[1])

                cfg.quiz.start_image = "quiz_start.png"                           # 시작 이미지: 파일 없음
                self.assertIn("시작", build_quiz(cfg, images, region)[1])
                imwrite_unicode(images / "quiz_start.png", START_TPL)
                plan = build_quiz(cfg, images, region)[0]
                self.assertIsNotNone(plan.start_template)
                self.assertTrue(plan.start_click)
                self.assertTrue(plan.start_visible_only)
            finally:
                os.environ.pop("ANTHROPIC_API_KEY", None)
                if old is not None:
                    os.environ["ANTHROPIC_API_KEY"] = old


class StuckTimeoutTests(unittest.TestCase):
    def run_until(self, frame_fn, stuck_seconds, limit):
        tpl = np.random.default_rng(7).integers(0, 255, (20, 30, 3), dtype=np.uint8)
        plans = [StepPlan(0, None, tpl)]          # 이미지가 안 나타나는 상황(영상은 정지)
        settings = Settings(freeze_seconds=5, interval=0.5, idle_wait=0, retry_seconds=0, stuck_seconds=stuck_seconds)
        clock = Clock()
        eng = Engine((0, 0, W, H), plans, settings, FakeGrabber(clock, frame_fn),
                     lambda x, y: None, lambda: 99.0, lambda m: None, lambda s: None, clock)
        result = None
        while result is None and clock.t <= limit:
            result = eng.tick()
            clock.t += 0.5
        return result, clock.t - 0.5

    def test_stops_after_one_minute_without_motion(self):
        result, at = self.run_until(lambda t: STATIC, 60, 200)
        self.assertEqual(result[0], "timeout")
        self.assertIn("60초", result[1])
        self.assertTrue(60 <= at < 61)

    def test_motion_resets_the_timer(self):
        result, at = self.run_until(moving_windows((0, 1), (50, 51)), 60, 300)
        self.assertEqual(result[0], "timeout")
        self.assertTrue(110 <= at < 112)           # 마지막 움직임(≈50초) + 60초

    def test_old_minutes_setting_is_converted(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            path.write_text(json.dumps({"settings": {"stuck_minutes": 2}}), encoding="utf-8")
            self.assertEqual(Config.load(path).settings.stuck_seconds, 120.0)
            path.write_text(json.dumps({"settings": {"stuck_minutes": 2, "stuck_seconds": 30}}), encoding="utf-8")
            self.assertEqual(Config.load(path).settings.stuck_seconds, 30.0)

    def test_zero_disables(self):
        result, _ = self.run_until(lambda t: STATIC, 0, 300)
        self.assertIsNone(result)

    def test_continuous_motion_never_times_out(self):
        result, _ = self.run_until(lambda t: noise(t), 60, 300)
        self.assertIsNone(result)


class DefaultsTests(unittest.TestCase):
    def test_default_settings(self):
        s = Settings()
        self.assertEqual((s.freeze_seconds, s.interval, s.motion_percent, s.idle_wait, s.retry_seconds, s.threshold),
                         (5.0, 1.0, 0.5, 1.0, 15.0, 0.85))
        self.assertEqual(s.stuck_seconds, 10.0)
        self.assertEqual((s.use_images, s.loop, s.restore_cursor, s.minimize_on_start, s.restore_window),
                         (True, False, True, False, True))

    def test_long_interval_still_detects_resumed_motion(self):
        plans = [StepPlan(0, (1, 1), None), StepPlan(1, (2, 2), None)]
        settings = Settings(interval=5.0, idle_wait=0, retry_seconds=0, stuck_seconds=0)   # 정지 10초 등 기본값
        frames = lambda t: noise(t) if 30 <= t < 60 else STATIC
        result, clicks, _ = drive(plans, frames, settings, limit=200)
        self.assertEqual(result[0], "completed")
        self.assertEqual([(x, y) for _, x, y in clicks], [(1, 1), (2, 2)])


if __name__ == "__main__":
    unittest.main()
