"""메인 화면(tkinter). 감시 스레드와는 queue로만 통신합니다."""
from __future__ import annotations

import base64
import logging
import os
import queue
import threading
import time
import tkinter as tk
import traceback
import webbrowser
from functools import partial
from logging.handlers import RotatingFileHandler
from tkinter import filedialog, messagebox, ttk

import cv2

from . import ai, winapi
from .capture import ScreenGrabber, WindowGrabber, imread_unicode, imwrite_unicode
from .config import QUIZ_KEYS, Config, Step, data_dir
from .engine import Engine, build_plans, build_quiz
from .overlay import pick_point, select_region
from .target import WindowTarget, is_pickable, point_to_client, rect_to_client

APP_VERSION = "V 3.0"
CREATOR_NAME = "MoonHouse"
CREATOR_URL = "https://moonhouse.co.kr/"
APP_TITLE = f"동영상 정지 감지 오토클릭  {APP_VERSION} | 제작자:{CREATOR_NAME}"
FONT = "맑은 고딕"


def make_photo(img, max_w: int, max_h: int) -> tk.PhotoImage:
    h, w = img.shape[:2]
    scale = min(max_w / w, max_h / h, 1.0)
    if scale < 1.0:
        img = cv2.resize(img, (max(1, int(w * scale)), max(1, int(h * scale))), interpolation=cv2.INTER_AREA)
    ok, buf = cv2.imencode(".png", img)
    if not ok:
        raise ValueError("미리보기 인코딩 실패")
    return tk.PhotoImage(data=base64.b64encode(buf.tobytes()).decode("ascii"))


class ScrollableFrame(ttk.Frame):
    """내용이 길어지면 세로 스크롤이 생기는 프레임. 내용은 .inner 에 넣으세요."""

    def __init__(self, parent, height: int = 560):
        super().__init__(parent)
        self.canvas = tk.Canvas(self, highlightthickness=0, height=height)
        self.vbar = ttk.Scrollbar(self, orient="vertical", command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=self.vbar.set)
        self.vbar.pack(side="right", fill="y")
        self.canvas.pack(side="left", fill="both", expand=True)
        self.inner = ttk.Frame(self.canvas)
        self._win = self.canvas.create_window((0, 0), window=self.inner, anchor="nw")
        self.inner.bind("<Configure>", lambda e: self.canvas.configure(scrollregion=self.canvas.bbox("all")))
        self.canvas.bind("<Configure>", lambda e: self.canvas.itemconfigure(self._win, width=e.width))
        self.bind("<Enter>", lambda e: self.canvas.bind_all("<MouseWheel>", self._on_wheel))
        self.bind("<Leave>", self._on_leave)

    def _on_leave(self, _event):
        widget = self.winfo_containing(*self.winfo_pointerxy())
        if widget is not None and str(widget).startswith(str(self)):
            return  # 자식 위젯으로 이동했을 뿐
        self.canvas.unbind_all("<MouseWheel>")

    def _on_wheel(self, event):
        self.canvas.yview_scroll(int(-event.delta / 120), "units")


class App:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.dir = data_dir()
        self.images_dir = self.dir / "images"
        self.config_path = self.dir / "config.json"
        self.cfg = Config.load(self.config_path)

        handler = RotatingFileHandler(self.dir / "autoclick.log", maxBytes=500_000, backupCount=1,
                                      encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s %(message)s", "%Y-%m-%d %H:%M:%S"))
        self.logger = logging.getLogger("vac")
        self.logger.setLevel(logging.INFO)
        if not self.logger.handlers:
            self.logger.addHandler(handler)

        self.ui_queue: queue.Queue = queue.Queue()
        self.stop_event = threading.Event()
        self.worker: threading.Thread | None = None
        self.engine: Engine | None = None
        self._photos: dict[str, tk.PhotoImage] = {}
        self._drag_src: int | None = None
        self._drag_target: int | None = None
        self._drag_ghost: tk.Toplevel | None = None
        self._default_row_bg: str = "SystemButtonFace"
        self._left_collapsed: bool = bool(self.cfg.left_collapsed)
        self._expanded_size: tuple[int, int] | None = None

        self.status_var = tk.StringVar(value="대기 중")
        self.region_text = tk.StringVar()
        self.run_var_names = ("freeze", "interval", "motion", "idle", "retry", "stuck", "threshold")
        self.v = {name: tk.StringVar() for name in self.run_var_names}
        self.b_use_images = tk.BooleanVar()
        self.b_loop = tk.BooleanVar()
        self.b_restore = tk.BooleanVar()
        self.b_minimize = tk.BooleanVar()
        self.b_restore_win = tk.BooleanVar()
        self.target_text = tk.StringVar()
        self._target: WindowTarget | None = None
        self.step_widgets: list[dict] = []
        self.b_quiz = tk.BooleanVar()
        self.b_quiz_window = tk.BooleanVar()
        self.b_start_click = tk.BooleanVar()
        self.b_start_visible = tk.BooleanVar()
        self.quiz_start_label = None
        self.quiz_after_container = None
        self.v_provider = tk.StringVar(value="claude")
        self.v_api_key = tk.StringVar()
        self.v_model = tk.StringVar()
        self.v_gemini_key = tk.StringVar()
        self.v_gemini_model = tk.StringVar()
        self.ai_hint_text = tk.StringVar()
        self.ai_provider_frames: dict[str, ttk.Frame] = {}
        self.quiz_region_text = tk.StringVar()
        self.quiz_point_vars = {k: tk.StringVar() for k in QUIZ_KEYS}

        root.title(APP_TITLE)
        root.protocol("WM_DELETE_WINDOW", self.close)
        root.report_callback_exception = self._on_tk_error
        try:
            style = ttk.Style()
            if "vista" in style.theme_names():
                style.theme_use("vista")
        except tk.TclError:
            pass

        self._build_ui()
        self._load_vars()
        self._refresh_region()
        self._rebuild_steps()
        self._refresh_quiz()
        self._apply_left_panel_state(initial=True)

        self.hotkeys = winapi.HotkeyListener({winapi.VK_F8: lambda: self.ui_queue.put(("toggle",))})
        self.hotkeys.start()
        self.hotkeys.ready.wait(1.0)
        if self.hotkeys.failed:
            self._log("F8 단축키를 등록하지 못했습니다(다른 프로그램이 사용 중). 버튼으로 시작/중지하세요.")
        self.root.after(100, self._poll)

    # ------------------------------------------------------------------ UI
    def _open_creator_url(self, _event=None):
        try:
            webbrowser.open_new_tab(CREATOR_URL)
        except Exception as exc:
            self._log(f"브라우저 열기 실패: {exc}")

    def _build_ui(self):
        self.outer = ttk.Frame(self.root, padding=10)
        self.outer.pack(fill="both", expand=True)
        self.outer.columnconfigure(1, weight=1)
        self.outer.rowconfigure(1, weight=1)

        # 최상단 헤더: 프로그램 제목 + 우측 버전/제작자 링크
        self.header_bar = ttk.Frame(self.outer)
        self.header_bar.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 8))
        self.header_title_lbl = ttk.Label(
            self.header_bar,
            text="동영상 정지 감지 오토클릭",
            font=(FONT, 11, "bold"),
        )
        self.header_title_lbl.pack(side="left")

        self.creator_link_lbl = tk.Label(
            self.header_bar,
            text=f"{APP_VERSION} | 제작자:{CREATOR_NAME}",
            font=(FONT, 9, "underline"),
            fg="#1d4ed8",
            cursor="hand2",
        )
        self.creator_link_lbl.pack(side="right", padx=(8, 0))
        self.creator_link_lbl.bind("<Button-1>", self._open_creator_url)
        self.creator_link_lbl.bind("<Enter>", lambda _e: self.creator_link_lbl.configure(fg="#1e40af"))
        self.creator_link_lbl.bind("<Leave>", lambda _e: self.creator_link_lbl.configure(fg="#1d4ed8"))

        self.left_panel = ttk.Frame(self.outer)
        self.left_panel.grid(row=1, column=0, sticky="n", padx=(0, 12))
        self.right_panel = ttk.Frame(self.outer)
        self.right_panel.grid(row=1, column=1, sticky="nsew")
        self.left_tabs = ttk.Notebook(self.left_panel)
        self.left_tabs.pack(fill="both", expand=True)
        tab_main = ttk.Frame(self.left_tabs, padding=(0, 6, 0, 0))
        tab_quiz = ttk.Frame(self.left_tabs, padding=(0, 6, 0, 0))
        self.left_tabs.add(tab_main, text="영역 · 단계")
        self.left_tabs.add(tab_quiz, text="AI 문제 풀기")
        self._build_region(tab_main)
        self._build_steps(tab_main)
        self._build_quiz(tab_quiz)
        self._build_settings(self.right_panel)
        self._build_controls(self.right_panel)
        self._build_log(self.right_panel)

    def _apply_left_panel_state(self, initial: bool = False):
        self.root.update_idletasks()
        cur_w = self.root.winfo_width()
        cur_h = self.root.winfo_height()
        cur_x = self.root.winfo_x()
        cur_y = self.root.winfo_y()

        if self._left_collapsed:
            if not initial and cur_w > 1 and cur_h > 1:
                self._expanded_size = (cur_w, cur_h)
            self.header_title_lbl.configure(text="오토클릭", font=(FONT, 9, "bold"))
            self.left_panel.grid_remove()
            self.settings_box.pack_forget()
            self.f8_hint_lbl.pack_forget()
            self.log_text.configure(width=30, height=5)
            self.status_lbl.configure(wraplength=230)
            self.toggle_left_btn.configure(text="▶ 펼치기")
            self.root.update_idletasks()
            req_w = max(265, self.outer.winfo_reqwidth() + 8)
            req_h = self.outer.winfo_reqheight() + 8
            if initial:
                self.root.geometry(f"{req_w}x{req_h}")
            else:
                self.root.geometry(f"{req_w}x{req_h}+{cur_x}+{cur_y}")
        else:
            self.header_title_lbl.configure(text="동영상 정지 감지 오토클릭", font=(FONT, 11, "bold"))
            self.left_panel.grid()
            self.settings_box.pack(fill="x", before=self.controls_bar)
            self.f8_hint_lbl.pack(side="left", padx=6, before=self.toggle_left_btn)
            self.log_text.configure(width=56, height=7)
            self.status_lbl.configure(wraplength=420)
            self.toggle_left_btn.configure(text="◀ 접기")
            self.root.update_idletasks()
            if self._expanded_size is not None:
                req_w, req_h = self._expanded_size
            else:
                req_w = self.outer.winfo_reqwidth() + 8
                req_h = self.outer.winfo_reqheight() + 8
            if initial:
                self.root.geometry(f"{req_w}x{req_h}")
            else:
                self.root.geometry(f"{req_w}x{req_h}+{cur_x}+{cur_y}")

    def toggle_left_panel(self):
        self._left_collapsed = not self._left_collapsed
        self.cfg.left_collapsed = self._left_collapsed
        self._apply_left_panel_state(initial=False)
        self._save()

    def _build_region(self, parent):
        box = ttk.LabelFrame(parent, text="① 감시 영역 (동영상 화면)", padding=10)
        box.pack(fill="x")
        self.region_img = ttk.Label(box, text="미리보기 없음", width=18, anchor="center", relief="groove")
        self.region_img.grid(row=0, column=0, rowspan=3, padx=(0, 10))
        ttk.Label(box, textvariable=self.region_text).grid(row=0, column=1, sticky="w")
        ttk.Button(box, text="영역 드래그로 지정", command=self.pick_region).grid(row=1, column=1, sticky="w", pady=4)
        ttk.Button(box, text="미리보기 새로고침", command=self.refresh_region_preview).grid(row=2, column=1, sticky="w")
        trow = ttk.Frame(box)
        trow.grid(row=3, column=0, columnspan=2, sticky="we", pady=(10, 0))
        ttk.Label(trow, textvariable=self.target_text, wraplength=300, justify="left").pack(side="left")
        ttk.Button(trow, text="해제", width=5, command=self.clear_target).pack(side="right")
        ttk.Button(trow, text="창 지정", width=8, command=self.pick_target).pack(side="right", padx=4)

    def _bind_drag(self, widget, idx: int):
        widget.bind("<ButtonPress-1>", lambda e, i=idx: self._on_drag_start(e, i))
        widget.bind("<B1-Motion>", lambda e, i=idx: self._on_drag_motion(e, i))
        widget.bind("<ButtonRelease-1>", lambda e, i=idx: self._on_drag_drop(e, i))

    def _create_step_row(self, parent, i: int):
        top_bar = tk.Frame(parent, height=3, bg=self._default_row_bg)
        top_bar.pack(fill="x", pady=(2, 0))

        row = tk.Frame(parent, bd=1, relief="groove", padx=6, pady=5)
        row.pack(fill="x", pady=(1, 1))
        self._default_row_bg = row.cget("bg")
        top_bar.configure(bg=self._default_row_bg)

        grip = tk.Label(row, text=f"☰ {i + 1}번", font=(FONT, 10, "bold"), cursor="fleur", padx=4)
        grip.grid(row=0, column=0, rowspan=2, padx=(0, 6))
        self._bind_drag(grip, i)
        self._bind_drag(row, i)

        img = ttk.Label(row, text="이미지 없음", width=14, anchor="center", relief="groove")
        img.grid(row=0, column=1, rowspan=2, padx=(0, 8))

        bf = ttk.Frame(row)
        bf.grid(row=0, column=2, sticky="w")
        ttk.Button(bf, text="이미지 캡처", command=partial(self.capture_image, i)).pack(side="left")
        ttk.Button(bf, text="파일 선택", command=partial(self.load_image, i)).pack(side="left", padx=4)
        ttk.Button(bf, text="삭제", width=5, command=partial(self.clear_image, i)).pack(side="left")

        del_btn = ttk.Button(row, text="단계 삭제", width=8, command=partial(self.remove_step, i))
        del_btn.grid(row=0, column=3, padx=(8, 0), sticky="ne")

        cf = ttk.Frame(row)
        cf.grid(row=1, column=2, columnspan=2, sticky="w", pady=(4, 0))
        coord_var = tk.StringVar()
        ttk.Label(cf, textvariable=coord_var, width=26).pack(side="left")
        ttk.Button(cf, text="좌표 지정", command=partial(self.pick_click, i)).pack(side="left")
        ttk.Button(cf, text="삭제", width=5, command=partial(self.clear_click, i)).pack(side="left", padx=4)

        self.step_widgets.append({
            "row": row,
            "grip": grip,
            "top_bar": top_bar,
            "img": img,
            "coord": coord_var,
            "del_btn": del_btn,
        })

    def _rebuild_steps(self):
        self._destroy_drag_ghost()
        for w in self.step_widgets:
            for key in ("top_bar", "row"):
                try:
                    w[key].destroy()
                except tk.TclError:
                    pass
        if hasattr(self, "_bottom_drop_bar") and self._bottom_drop_bar is not None:
            try:
                self._bottom_drop_bar.destroy()
            except tk.TclError:
                pass
            self._bottom_drop_bar = None

        self.step_widgets.clear()
        total = len(self.cfg.steps)
        for i in range(total):
            self._create_step_row(self.steps_container, i)
            self._refresh_step(i)

        self._bottom_drop_bar = tk.Frame(self.steps_container, height=3, bg=self._default_row_bg)
        self._bottom_drop_bar.pack(fill="x", pady=(0, 2))

        if len(self.step_widgets) == 1:
            self.step_widgets[0]["del_btn"].configure(state="disabled")

    def _build_steps(self, parent):
        box = ttk.LabelFrame(parent, text="② 단계별 이미지 · 클릭 좌표 (드래그로 순서 이동)", padding=10)
        box.pack(fill="x", pady=(10, 0))
        top_bar = ttk.Frame(box)
        top_bar.pack(fill="x", pady=(0, 4))
        ttk.Label(top_bar, text="단계 추가:", foreground="#555").pack(side="left")
        ttk.Button(top_bar, text="+", width=3, command=self.add_step).pack(side="left", padx=6)
        ttk.Label(top_bar, text="☰ 또는 행을 드래그해 순서 변경", foreground="#777").pack(side="left", padx=4)

        self.steps_container = ttk.Frame(box)
        self.steps_container.pack(fill="x")
        self._bottom_drop_bar = None

    def add_step(self):
        self.cfg.steps.append(Step())
        idx = len(self.cfg.steps) - 1
        self._rebuild_steps()
        self._save()
        self._log(f"{idx + 1}번 단계 추가")

    def remove_step(self, idx: int):
        if len(self.cfg.steps) <= 1:
            messagebox.showinfo("단계 삭제", "최소 1개 이상의 단계가 필요합니다.")
            return
        if idx < 0 or idx >= len(self.cfg.steps):
            return
        removed = self.cfg.steps.pop(idx)
        if removed.image:
            try:
                (self.images_dir / removed.image).unlink(missing_ok=True)
            except OSError:
                pass
        self._rebuild_steps()
        self._save()
        self._log(f"{idx + 1}번 단계 삭제")

    # ------------------------------------------------------- drag & drop
    def _create_drag_ghost(self, src: int, x_root: int, y_root: int):
        self._destroy_drag_ghost()
        try:
            step = self.cfg.steps[src]
            detail = []
            if step.image:
                detail.append("이미지")
            if step.has_click():
                detail.append(f"({step.click_x}, {step.click_y})")
            sub = " · ".join(detail) if detail else "미설정"

            ghost = tk.Toplevel(self.root)
            ghost.overrideredirect(True)
            ghost.attributes("-topmost", True)
            try:
                ghost.attributes("-alpha", 0.88)
            except tk.TclError:
                pass
            lbl = tk.Label(
                ghost,
                text=f"☰ {src + 1}번 단계 이동 중  [{sub}]",
                bg="#1d4ed8",
                fg="white",
                font=(FONT, 9, "bold"),
                padx=10,
                pady=5,
                relief="solid",
                bd=1,
            )
            lbl.pack()
            ghost.geometry(f"+{x_root + 14}+{y_root - 14}")
            self._drag_ghost = ghost
        except tk.TclError:
            self._drag_ghost = None

    def _move_drag_ghost(self, x_root: int, y_root: int):
        if self._drag_ghost is not None:
            try:
                self._drag_ghost.geometry(f"+{x_root + 14}+{y_root - 14}")
            except tk.TclError:
                pass

    def _destroy_drag_ghost(self):
        if self._drag_ghost is not None:
            try:
                self._drag_ghost.destroy()
            except tk.TclError:
                pass
            self._drag_ghost = None

    def _find_drop_index(self, y_root: int) -> int | None:
        if not self.step_widgets:
            return None
        for idx, w in enumerate(self.step_widgets):
            row = w["row"]
            top_y = row.winfo_rooty()
            bot_y = top_y + row.winfo_height()
            if top_y <= y_root <= bot_y:
                return idx
        first_top = self.step_widgets[0]["row"].winfo_rooty()
        if y_root < first_top:
            return 0
        last_bot = self.step_widgets[-1]["row"].winfo_rooty() + self.step_widgets[-1]["row"].winfo_height()
        if y_root > last_bot:
            return len(self.step_widgets) - 1
        return None

    def _update_drag_visuals(self, target: int | None):
        src = self._drag_src
        if self._bottom_drop_bar is not None:
            try:
                self._bottom_drop_bar.configure(bg=self._default_row_bg)
            except tk.TclError:
                pass

        for i, w in enumerate(self.step_widgets):
            try:
                w["top_bar"].configure(bg=self._default_row_bg)
                if src is not None and i == src:
                    w["row"].configure(bg="#e5e7eb", highlightbackground="#6b7280", highlightthickness=1)
                    w["grip"].configure(bg="#e5e7eb", fg="#6b7280")
                elif src is not None and target is not None and i == target and target != src:
                    w["row"].configure(bg="#fef3c7", highlightbackground="#2563eb", highlightthickness=2)
                    w["grip"].configure(bg="#fef3c7", fg="#1d4ed8")
                    if target < src:
                        w["top_bar"].configure(bg="#2563eb")
                    elif target > src:
                        if i + 1 < len(self.step_widgets):
                            self.step_widgets[i + 1]["top_bar"].configure(bg="#2563eb")
                        elif self._bottom_drop_bar is not None:
                            self._bottom_drop_bar.configure(bg="#2563eb")
                else:
                    w["row"].configure(bg=self._default_row_bg, highlightthickness=0)
                    w["grip"].configure(bg=self._default_row_bg, fg="#111827")
            except tk.TclError:
                pass

    def _on_drag_start(self, event, idx: int):
        if isinstance(event.widget, (tk.Button, ttk.Button)):
            return
        self._drag_src = idx
        self._drag_target = idx
        self._update_drag_visuals(idx)
        self._create_drag_ghost(idx, event.x_root, event.y_root)

    def _on_drag_motion(self, event, idx: int):
        if self._drag_src is None:
            return
        self._move_drag_ghost(event.x_root, event.y_root)
        target = self._find_drop_index(event.y_root)
        if target is not None and target != self._drag_target:
            self._drag_target = target
            self._update_drag_visuals(target)
            if self._drag_ghost is not None:
                try:
                    lbl = self._drag_ghost.winfo_children()[0]
                    if target == self._drag_src:
                        lbl.configure(text=f"☰ {self._drag_src + 1}번 단계 이동 중 (제자리)")
                    else:
                        lbl.configure(text=f"☰ {self._drag_src + 1}번 → {target + 1}번 위치로 이동")
                except tk.TclError:
                    pass

    def _on_drag_drop(self, event, idx: int):
        src = self._drag_src
        target = self._find_drop_index(event.y_root)
        self._drag_src = None
        self._drag_target = None
        self._destroy_drag_ghost()
        self._update_drag_visuals(None)
        if src is None or target is None or src == target:
            return
        item = self.cfg.steps.pop(src)
        self.cfg.steps.insert(target, item)
        self._rebuild_steps()
        self._save()
        self._log(f"단계 순서 이동: {src + 1}번 → {target + 1}번 위치")

    def _build_settings(self, parent):
        self.settings_box = ttk.LabelFrame(parent, text="③ 감시 설정", padding=10)
        self.settings_box.pack(fill="x")
        box = self.settings_box
        rows = [
            ("정지 판단 시간(초)", "freeze", "이 시간 동안 변화가 없으면 정지"),
            ("화면 확인 간격(초)", "interval", "기본 1초 (0.1~5초)"),
            ("움직임 기준(%)", "motion", "바뀐 화면 비율이 이 값 이상이면 움직임 (낮을수록 민감)"),
            ("사용자 입력 대기(초)", "idle", "내가 마우스/키보드를 쓰는 중이면 클릭 보류"),
            ("클릭 후 재시도(초)", "retry", "이 시간 안에 안 움직이면 재클릭 (0=끔, 최대 3회)"),
            ("화면 정지 자동 중지(초)", "stuck", "영상 화면이 이 시간 동안 전혀 안 바뀌면 감시 중지 (0=끔)"),
            ("이미지 일치도(0~1)", "threshold", "이미지 인식 기준, 기본 0.85"),
        ]
        for r, (label, key, hint) in enumerate(rows):
            ttk.Label(box, text=label).grid(row=r, column=0, sticky="w", pady=3)
            ttk.Entry(box, textvariable=self.v[key], width=8).grid(row=r, column=1, sticky="w", padx=8)
            ttk.Label(box, text=hint, foreground="#666", wraplength=230, justify="left").grid(row=r, column=2, sticky="w")
        checks = [
            (self.b_use_images, "이미지가 보이면 바로 클릭 (영상 움직임 무관)"),
            (self.b_loop, "마지막 단계 후 1번부터 반복"),
            (self.b_restore, "클릭 후 마우스를 원래 위치로 되돌리기"),
            (self.b_minimize, "시작하면 창 최소화"),
            (self.b_restore_win, "대상 창 모드: 클릭 후 원래 창으로 복귀"),
        ]
        for i, (var, text) in enumerate(checks):
            ttk.Checkbutton(box, text=text, variable=var).grid(row=len(rows) + i, column=0, columnspan=3,
                                                              sticky="w", pady=(6 if i == 0 else 0, 0))

    def _build_controls(self, parent):
        self.controls_bar = ttk.Frame(parent)
        self.controls_bar.pack(fill="x", pady=(0, 8))
        bar = self.controls_bar
        self.start_btn = ttk.Button(bar, text="감시 시작 (F8)", command=self.start)
        self.start_btn.pack(side="left")
        self.stop_btn = ttk.Button(bar, text="감시 중지 (F8)", command=self.stop, state="disabled")
        self.stop_btn.pack(side="left", padx=4)
        self.f8_hint_lbl = ttk.Label(bar, text="F8은 다른 창을 쓰는 중에도 동작합니다", foreground="#666")
        self.f8_hint_lbl.pack(side="left", padx=6)
        self.toggle_left_btn = ttk.Button(bar, text="◀ 접기", width=8, command=self.toggle_left_panel)
        self.toggle_left_btn.pack(side="right")

    def _build_log(self, parent):
        self.log_box = ttk.LabelFrame(parent, text="상태", padding=8)
        self.log_box.pack(fill="both", expand=True)
        box = self.log_box
        self.status_lbl = ttk.Label(box, textvariable=self.status_var, wraplength=420, font=(FONT, 9, "bold"))
        self.status_lbl.pack(anchor="w")
        self.log_text = tk.Text(box, height=7, width=56, wrap="word", state="disabled", font=(FONT, 9))
        self.log_text.pack(fill="both", expand=True, pady=(6, 0))

    # ------------------------------------------------------------ settings
    def _load_vars(self):
        s = self.cfg.settings
        self.v["freeze"].set(f"{s.freeze_seconds:g}")
        self.v["interval"].set(f"{s.interval:g}")
        self.v["motion"].set(f"{s.motion_percent:g}")
        self.v["idle"].set(f"{s.idle_wait:g}")
        self.v["retry"].set(f"{s.retry_seconds:g}")
        self.v["stuck"].set(f"{s.stuck_seconds:g}")
        self.v["threshold"].set(f"{s.threshold:g}")
        self.b_use_images.set(s.use_images)
        self.b_loop.set(s.loop)
        self.b_restore.set(s.restore_cursor)
        self.b_minimize.set(s.minimize_on_start)
        self.b_restore_win.set(s.restore_window)
        q = self.cfg.quiz
        self.b_quiz.set(q.enabled)
        self.b_quiz_window.set(q.use_window)
        self.b_start_click.set(q.start_click)
        self.b_start_visible.set(q.start_visible_only)
        self.v_provider.set(q.ai_provider if q.ai_provider in ai.PROVIDERS else "claude")
        self.v_api_key.set(q.api_key)
        self.v_model.set(q.model or ai.DEFAULT_MODEL)
        self.v_gemini_key.set(q.gemini_api_key)
        self.v_gemini_model.set(q.gemini_model or ai.GEMINI_DEFAULT_MODEL)
        self._on_provider_change()

    @staticmethod
    def _num(var, name, lo, hi):
        try:
            value = float(var.get().strip())
        except ValueError:
            raise ValueError(f"{name}: 숫자를 입력하세요.")
        if not lo <= value <= hi:
            raise ValueError(f"{name}: {lo:g} ~ {hi:g} 범위로 입력하세요.")
        return value

    def _apply_settings(self, show_error=True) -> bool:
        try:
            freeze = self._num(self.v["freeze"], "정지 판단 시간", 0.5, 3600)
            interval = self._num(self.v["interval"], "화면 확인 간격", 0.1, 5)
            motion = self._num(self.v["motion"], "움직임 기준", 0.01, 50)
            idle = self._num(self.v["idle"], "사용자 입력 대기", 0, 60)
            retry = self._num(self.v["retry"], "클릭 후 재시도", 0, 3600)
            stuck = self._num(self.v["stuck"], "화면 정지 자동 중지", 0, 86400)
            threshold = self._num(self.v["threshold"], "이미지 일치도", 0.5, 0.99)
            if 0 < retry < 3:
                raise ValueError("클릭 후 재시도: 0(끔) 또는 3초 이상으로 입력하세요.")
        except ValueError as exc:
            if show_error:
                messagebox.showerror("설정 확인", str(exc))
            return False
        s = self.cfg.settings
        s.freeze_seconds, s.interval, s.motion_percent = freeze, interval, motion
        s.idle_wait, s.retry_seconds, s.threshold = idle, retry, threshold
        s.stuck_seconds = stuck
        s.use_images, s.loop = self.b_use_images.get(), self.b_loop.get()
        s.restore_cursor, s.minimize_on_start = self.b_restore.get(), self.b_minimize.get()
        s.restore_window = self.b_restore_win.get()
        qz = self.cfg.quiz
        qz.enabled = self.b_quiz.get()
        qz.use_window = self.b_quiz_window.get()
        provider = self.v_provider.get()
        qz.ai_provider = provider if provider in ai.PROVIDERS else "claude"
        qz.api_key = self.v_api_key.get().strip()
        qz.model = self.v_model.get().strip() or ai.DEFAULT_MODEL
        qz.gemini_api_key = self.v_gemini_key.get().strip()
        qz.gemini_model = self.v_gemini_model.get().strip() or ai.GEMINI_DEFAULT_MODEL
        qz.start_click = self.b_start_click.get()
        qz.start_visible_only = self.b_start_visible.get()
        return True

    def _save(self):
        self.cfg.left_collapsed = self._left_collapsed
        try:
            self.cfg.save(self.config_path)
        except OSError as exc:
            self._log(f"설정 저장 실패: {exc}")

    # -------------------------------------------------------------- region
    def _grab(self, rect):
        try:
            with ScreenGrabber() as g:
                return g.grab_region(rect)
        except Exception as exc:
            self._log(f"화면 캡처 실패: {exc}")
            return None

    def _show_photo(self, key, label, frame, w, h, empty_text, empty_width):
        if frame is None:
            self._photos.pop(key, None)
            label.configure(image="", text=empty_text, width=empty_width)
            return
        try:
            photo = make_photo(frame, w, h)
        except Exception:
            label.configure(image="", text="미리보기 오류", width=empty_width)
            return
        self._photos[key] = photo
        label.configure(image=photo, text="", width=0)

    def _get_target(self) -> WindowTarget | None:
        t = self.cfg.target
        if not t:
            self._target = None
            return None
        if self._target is None or self._target.to_dict() != t:
            self._target = WindowTarget.from_dict(t)
        return self._target

    def _client_rect(self, target: WindowTarget):
        """대상 창의 클라이언트 영역(화면 좌표). 실패하면 안내 후 None."""
        hwnd = target.resolve()
        rect = winapi.client_rect_screen(hwnd) if hwnd else None
        if rect is None:
            messagebox.showerror("대상 창", "대상 창을 찾을 수 없거나 최소화되어 있습니다.\n"
                                          "창을 화면에 띄운 뒤 다시 시도하세요.")
        return rect

    def _preview_grab(self, rect):
        """미리보기용 캡처: 대상 창 모드면 창 캡처(가려져 있어도 됨), 아니면 화면 캡처."""
        t = self._get_target()
        if t is None:
            return self._grab(rect)
        try:
            return WindowGrabber(t).grab_region(rect)
        except Exception as exc:
            self._log(f"창 캡처 실패: {exc}")
            return None

    def _reset_coords(self):
        """좌표 기준(화면 ↔ 창)이 바뀌면 기존 영역/클릭 좌표는 쓸 수 없으므로 초기화."""
        self.cfg.region = None
        for st in self.cfg.steps:
            st.click_x = st.click_y = None
        self.cfg.quiz.region = None
        self.cfg.quiz.points = {k: None for k in QUIZ_KEYS}
        self._refresh_quiz()
        self._refresh_region()
        for i in range(len(self.cfg.steps)):
            self._refresh_step(i)

    def _refresh_region(self, frame=None):
        r = self.cfg.region
        t = self._get_target()
        suffix = "  (창 기준)" if t else ""
        self.region_text.set("영역 미지정" if not r else f"X={r[0]}, Y={r[1]}  크기 {r[2]}×{r[3]}{suffix}")
        self.target_text.set(f"대상 창: {t.label()}" if t else "대상 창: 없음 (화면 기준 · 영상이 가려지면 안 됨)")
        self._show_photo("region", self.region_img, frame, 200, 112, "미리보기 없음", 18)

    def pick_target(self):
        pick_point(self.root, self._on_target_point,
                   "감시할 동영상이 있는 창 안을 클릭하세요\n(Esc / 우클릭: 취소)")

    def _on_target_point(self, pt):
        if not pt:
            return
        hwnd = winapi.top_window_at(pt[0], pt[1])
        info = winapi.window_info(hwnd) if hwnd else None
        if not is_pickable(info, os.getpid()):
            messagebox.showerror("대상 창", "창을 확인하지 못했습니다. 동영상이 보이는 창 안을 클릭하세요.")
            return
        new = WindowTarget.from_info(info)
        old = self.cfg.target
        changed = not old or old.get("cls") != new.cls or old.get("exe") != new.exe
        self.cfg.target = new.to_dict()
        self._target = new
        if changed:
            self._reset_coords()
        else:
            self._refresh_region()
        self._save()
        self._log(f"대상 창 지정: {new.label()}")
        if changed:
            self._log("좌표 기준이 창으로 바뀌어 감시 영역/클릭 좌표를 초기화했습니다. 다시 지정하세요. (이미지는 유지)")

    def clear_target(self):
        if not self.cfg.target:
            return
        has_coords = (bool(self.cfg.region) or any(st.has_click() for st in self.cfg.steps)
                      or bool(self.cfg.quiz.region) or any(self.cfg.quiz.points.values()))
        if has_coords and not messagebox.askyesno(
                "대상 창 해제", "대상 창을 해제하면 감시 영역과 클릭 좌표가 초기화됩니다.\n계속할까요?"):
            return
        self.cfg.target = None
        self._target = None
        self._reset_coords()
        self._save()
        self._log("대상 창 해제: 화면 기준으로 동작합니다.")

    def pick_region(self):
        select_region(self.root, self._on_region,
                      "동영상이 재생되는 영역을 드래그하세요\n(Esc / 우클릭: 취소)")

    def _on_region(self, rect):
        if not rect:
            return
        t = self._get_target()
        if t:
            client = self._client_rect(t)
            if client is None:
                return
            rect = rect_to_client(rect, client)
            if rect is None:
                messagebox.showerror("감시 영역", "선택한 영역이 대상 창 밖입니다. 창 안쪽을 드래그하세요.")
                return
        self.cfg.region = list(rect)
        self._save()
        self._refresh_region(self._preview_grab(rect))
        self._log(f"감시 영역 지정{' (창 기준)' if t else ''}: X={rect[0]}, Y={rect[1]}, {rect[2]}×{rect[3]}")

    def refresh_region_preview(self):
        if not self.cfg.region:
            messagebox.showinfo("감시 영역", "먼저 감시 영역을 지정하세요.")
            return
        rect = tuple(self.cfg.region)
        if self._get_target():  # 창 캡처는 이 프로그램 창이 앞에 있어도 영향 없음
            self._refresh_region(self._preview_grab(rect))
            return
        self.root.withdraw()

        def go():
            try:
                frame = self._grab(rect)
            finally:
                self.root.deiconify()
            self._refresh_region(frame)

        self.root.after(250, go)

    # --------------------------------------------------------------- steps
    def _image_path(self, i):
        return self.images_dir / f"step{i + 1}.png"

    def _refresh_step(self, i):
        step, w = self.cfg.steps[i], self.step_widgets[i]
        img_file = (self.images_dir / step.image) if step.image else None
        frame = imread_unicode(img_file) if img_file and img_file.exists() else None
        self._show_photo(f"step{i}", w["img"], frame, 112, 63, "이미지 없음", 14)
        if step.has_click():
            w["coord"].set(f"클릭 좌표: ({step.click_x}, {step.click_y})" + (" (창 기준)" if self.cfg.target else ""))
        elif step.image:
            w["coord"].set("이미지가 보이면 그 중앙 클릭")
        else:
            w["coord"].set("미설정 (건너뜀)")

    def _store_image(self, i, frame):
        try:
            self.images_dir.mkdir(parents=True, exist_ok=True)
            imwrite_unicode(self._image_path(i), frame)
        except OSError as exc:
            messagebox.showerror("이미지 저장", f"이미지를 저장하지 못했습니다.\n{exc}")
            return
        self.cfg.steps[i].image = self._image_path(i).name
        self._save()
        self._refresh_step(i)
        self._log(f"{i + 1}번 이미지 등록 ({frame.shape[1]}×{frame.shape[0]})")

    def capture_image(self, i):
        select_region(self.root, partial(self._on_image_rect, i),
                      f"{i + 1}번으로 등록할 화면 부분을 드래그하세요\n(Esc / 우클릭: 취소)")

    def _on_image_rect(self, i, rect):
        if not rect:
            return
        frame = self._grab(rect)
        if frame is not None:
            self._store_image(i, frame)

    def load_image(self, i):
        path = filedialog.askopenfilename(
            title=f"{i + 1}번 이미지 선택",
            filetypes=[("이미지 파일", "*.png *.jpg *.jpeg *.bmp"), ("모든 파일", "*.*")])
        if not path:
            return
        frame = imread_unicode(path)
        if frame is None:
            messagebox.showerror("이미지 선택", "이미지를 읽을 수 없습니다.")
            return
        self._store_image(i, frame)

    def clear_image(self, i):
        step = self.cfg.steps[i]
        if step.image:
            try:
                (self.images_dir / step.image).unlink(missing_ok=True)
            except OSError:
                pass
        step.image = ""
        self._save()
        self._refresh_step(i)

    def pick_click(self, i):
        pick_point(self.root, partial(self._on_click_point, i),
                   f"{i + 1}번에서 클릭할 위치를 클릭하세요\n(Esc / 우클릭: 취소)")

    def _on_click_point(self, i, pt):
        if not pt:
            return
        t = self._get_target()
        if t:
            client = self._client_rect(t)
            if client is None:
                return
            pt = point_to_client(pt, client)
            if pt is None:
                messagebox.showerror("클릭 좌표", "클릭 위치가 대상 창 밖입니다. 창 안쪽을 클릭하세요.")
                return
        self.cfg.steps[i].click_x, self.cfg.steps[i].click_y = int(pt[0]), int(pt[1])
        self._save()
        self._refresh_step(i)
        self._log(f"{i + 1}번 클릭 좌표 지정: ({pt[0]}, {pt[1]})")

    def clear_click(self, i):
        self.cfg.steps[i].click_x = self.cfg.steps[i].click_y = None
        self._save()
        self._refresh_step(i)

    # ------------------------------------------------------ AI 문제 풀기
    def _build_quiz(self, parent):
        sf = ScrollableFrame(parent, height=560)
        sf.pack(fill="both", expand=True)
        body = sf.inner
        ttk.Checkbutton(body, text="문제가 나오면 AI로 풀어서 정답을 클릭", variable=self.b_quiz,
                        command=self._on_quiz_toggle).pack(anchor="w")

        box1 = ttk.LabelFrame(body, text="① 문제 영역", padding=8)
        box1.pack(fill="x", pady=(6, 0))
        ttk.Checkbutton(box1, text="대상 창 전체를 문제 영역으로 사용 ('영역 · 단계' 탭의 창 지정)",
                        variable=self.b_quiz_window, command=self._refresh_quiz).grid(row=0, column=0, columnspan=2, sticky="w")
        ttk.Label(box1, textvariable=self.quiz_region_text, width=36).grid(row=1, column=0, sticky="w", pady=(6, 0))
        ttk.Button(box1, text="문제 영역 지정(드래그)", command=self.pick_quiz_region).grid(row=1, column=1, sticky="w", pady=(6, 0))
        ttk.Label(box1, text="이 영역이 바뀐 뒤 멈추면 AI가 '문제인지' 판단하고, 문제면 풉니다. "
                             "문제마다 이미지를 등록할 필요가 없습니다.",
                  foreground="#666", wraplength=380, justify="left").grid(row=2, column=0, columnspan=2, sticky="w", pady=(6, 0))

        box2 = ttk.LabelFrame(body, text="② 퀴즈 / 시험 시작 이미지 (선택)", padding=8)
        box2.pack(fill="x", pady=(8, 0))
        self.quiz_start_label = ttk.Label(box2, text="이미지 없음", width=14, anchor="center", relief="groove")
        self.quiz_start_label.grid(row=0, column=0, rowspan=2, padx=(0, 8))
        bf = ttk.Frame(box2)
        bf.grid(row=0, column=1, sticky="w")
        ttk.Button(bf, text="이미지 캡처", command=partial(self.capture_quiz_image, "start")).pack(side="left")
        ttk.Button(bf, text="파일 선택", command=partial(self.load_quiz_image, "start")).pack(side="left", padx=4)
        ttk.Button(bf, text="삭제", width=5, command=self.clear_start_image).pack(side="left")
        ttk.Checkbutton(box2, text="시작 이미지가 보이면 그 이미지를 클릭", variable=self.b_start_click).grid(
            row=1, column=1, sticky="w", pady=(6, 0))
        ttk.Checkbutton(box2, text="시작 이미지가 사라지면 AI 문제 확인 중지", variable=self.b_start_visible).grid(
            row=2, column=0, columnspan=2, sticky="w", pady=(4, 0))
        ttk.Label(box2, text="이 이미지가 문제 영역 안에 나타난 뒤에만 AI가 문제를 확인합니다. 비워 두면 항상 확인합니다. "
                             "'사라지면 중지'를 켜면 이미지가 약 8초 이상 안 보일 때 확인을 멈추고, 다시 나타나면 재개합니다. "
                             "끄면(시작 버튼처럼 눌러서 사라지는 이미지용) 시작 후 5분 동안 문제를 못 풀 때까지 계속 확인합니다.",
                  foreground="#666", wraplength=380, justify="left").grid(row=3, column=0, columnspan=2, sticky="w", pady=(6, 0))

        box3 = ttk.LabelFrame(body, text="③ 정답 클릭 좌표 (쓰는 것만 지정)", padding=8)
        box3.pack(fill="x", pady=(8, 0))
        labels = {"1": "1번", "2": "2번", "3": "3번", "4": "4번", "5": "5번", "O": "O", "X": "X", "submit": "제출"}
        for idx, key in enumerate(QUIZ_KEYS):
            r, c = idx % 4, (idx // 4) * 4
            ttk.Label(box3, text=labels[key], width=4).grid(row=r, column=c, sticky="w", pady=2)
            ttk.Label(box3, textvariable=self.quiz_point_vars[key], width=11).grid(row=r, column=c + 1, sticky="w")
            ttk.Button(box3, text="지정", width=5, command=partial(self.pick_quiz_point, key)).grid(row=r, column=c + 2)
            ttk.Button(box3, text="×", width=3, command=partial(self.clear_quiz_point, key)).grid(
                row=r, column=c + 3, padx=(2, 12))

        box4 = ttk.LabelFrame(body, text="④ 정답 체크 후 누를 버튼 (이미지, 순서대로)", padding=8)
        box4.pack(fill="x", pady=(8, 0))
        top_bar = ttk.Frame(box4)
        top_bar.pack(fill="x", pady=(0, 4))
        ttk.Label(top_bar, text="버튼 추가:", foreground="#555").pack(side="left")
        ttk.Button(top_bar, text="+", width=3, command=self.add_after_button).pack(side="left", padx=6)
        ttk.Label(top_bar, text="예) 다음 / 제출 → 결과 확인", foreground="#777").pack(side="left", padx=4)
        self.quiz_after_container = ttk.Frame(box4)
        self.quiz_after_container.pack(fill="x")
        ttk.Label(box4, text="정답을 클릭한 뒤 1번 → 2번 … 순서로 이미지가 보이면 차례로 클릭합니다 (각각 최대 10초 대기, "
                             "문제 영역 안에 있어야 함). 1번을 못 찾으면 ③의 '제출' 좌표를 쓰고, 이미지가 하나도 없으면 "
                             "'제출' 좌표만 씁니다.",
                  foreground="#666", wraplength=380, justify="left").pack(anchor="w", pady=(4, 0))

        box5 = ttk.LabelFrame(body, text="⑤ AI 설정", padding=8)
        box5.pack(fill="x", pady=(8, 0))
        ttk.Label(box5, text="AI 제공자").grid(row=0, column=0, sticky="w")
        prov_bar = ttk.Frame(box5)
        prov_bar.grid(row=0, column=1, columnspan=2, sticky="w", padx=6)
        ttk.Radiobutton(prov_bar, text="Claude (Anthropic)", value="claude",
                        variable=self.v_provider, command=self._on_provider_change).pack(side="left")
        ttk.Radiobutton(prov_bar, text="Gemini (Google · 무료 티어)", value="gemini",
                        variable=self.v_provider, command=self._on_provider_change).pack(side="left", padx=(10, 0))
        for provider in ai.PROVIDERS:
            frame = ttk.Frame(box5)
            frame.grid(row=1, column=0, columnspan=3, sticky="w", pady=(6, 0))
            self.ai_provider_frames[provider] = frame
            key_var = self.v_gemini_key if provider == "gemini" else self.v_api_key
            model_var = self.v_gemini_model if provider == "gemini" else self.v_model
            ttk.Label(frame, text="API 키").grid(row=0, column=0, sticky="w")
            ttk.Entry(frame, textvariable=key_var, show="*", width=34).grid(row=0, column=1, columnspan=2,
                                                                             sticky="w", padx=6)
            ttk.Label(frame, text="모델").grid(row=1, column=0, sticky="w")
            ttk.Entry(frame, textvariable=model_var, width=24).grid(row=1, column=1, sticky="w", padx=6, pady=4)
            ttk.Button(frame, text="AI 테스트", command=self.test_ai).grid(row=1, column=2, sticky="w")
        ttk.Label(box5, textvariable=self.ai_hint_text, foreground="#666", wraplength=380,
                  justify="left").grid(row=2, column=0, columnspan=3, sticky="w", pady=(4, 0))

    AI_HINTS = {
        "claude": ("화면 감시·비교는 PC에서만 하므로 무료이고, AI를 호출할 때만 API 비용이 듭니다. "
                   "API 키는 config.json에 저장되며 비워 두면 환경변수 ANTHROPIC_API_KEY를 씁니다. "
                   "모델 기본값은 claude-sonnet-5-5이며, 문제 영역 이미지는 Anthropic 서버로 전송됩니다."),
        "gemini": ("Gemini API는 무료 티어가 있습니다(무료 한도 초과 시 과금). 무료 키는 Google AI Studio"
                   "(aistudio.google.com/apikey)에서 발급하세요. API 키는 config.json에 저장되며 비워 두면 "
                   "환경변수 GEMINI_API_KEY(GOOGLE_API_KEY)를 씁니다. 모델 기본값은 gemini-3.5-flash-lite이며, "
                   "문제 영역 이미지는 Google 서버로 전송됩니다."),
    }

    def _on_provider_change(self):
        """선택한 AI 제공자의 키·모델 입력칸만 보여주고 안내 문구를 바꿉니다."""
        provider = self.v_provider.get()
        if provider not in ai.PROVIDERS:
            provider = "claude"
        for name, frame in self.ai_provider_frames.items():
            if name == provider:
                frame.grid()
            else:
                frame.grid_remove()
        self.ai_hint_text.set(self.AI_HINTS.get(provider, self.AI_HINTS["claude"]))

    def _on_quiz_toggle(self):
        """체크를 바꾸면 실행 중인 감시에도 바로 반영 (끄면 문제 찾기 중지)."""
        on = self.b_quiz.get()
        self.cfg.quiz.enabled = on
        self._save()
        eng = self.engine
        if eng is None:
            return
        if eng.quiz is None:
            if on:
                self._log("AI 문제 풀기 설정(문제 영역·정답 좌표·API 키)이 부족해 켜지지 않았습니다. 설정 후 감시를 다시 시작하세요.")
            return
        eng.set_quiz_enabled(on)

    def _resolve_quiz_region(self):
        """'창 전체 사용'이 켜져 있고 대상 창이 있으면 창 전체(창 기준), 아니면 직접 지정한 영역. 없으면 None."""
        q = self.cfg.quiz
        if self.b_quiz_window.get():
            t = self._get_target()
            if t:
                client = self._client_rect(t)
                if client is None:
                    return None
                return (0, 0, client[2], client[3])
        return tuple(q.region) if q.region else None

    def _refresh_quiz(self):
        q = self.cfg.quiz
        self._show_photo("quiz_start", self.quiz_start_label, self._load_quiz_frame(q.start_image),
                         112, 63, "이미지 없음", 14)
        self._rebuild_after_rows()
        r = q.region
        if self.b_quiz_window.get() and self._get_target():
            self.quiz_region_text.set("대상 창 전체를 문제 영역으로 사용")
        elif r:
            suffix = " (창 기준)" if self.cfg.target else ""
            self.quiz_region_text.set(f"X={r[0]}, Y={r[1]}  {r[2]}×{r[3]}{suffix}")
        else:
            self.quiz_region_text.set("문제 영역 미지정 (창을 지정하거나 드래그로 지정)")
        for key in QUIZ_KEYS:
            pt = q.points.get(key)
            self.quiz_point_vars[key].set(f"({pt[0]}, {pt[1]})" if pt else "미지정")

    def _to_target_rect(self, rect, title):
        """대상 창 모드면 화면 사각형 → 창 기준 사각형. 실패하면 안내 후 None."""
        t = self._get_target()
        if not t:
            return rect
        client = self._client_rect(t)
        if client is None:
            return None
        out = rect_to_client(rect, client)
        if out is None:
            messagebox.showerror(title, "선택한 영역이 대상 창 밖입니다. 창 안쪽을 드래그하세요.")
        return out

    def _to_target_point(self, pt, title):
        t = self._get_target()
        if not t:
            return pt
        client = self._client_rect(t)
        if client is None:
            return None
        out = point_to_client(pt, client)
        if out is None:
            messagebox.showerror(title, "클릭 위치가 대상 창 밖입니다. 창 안쪽을 클릭하세요.")
        return out

    def _load_quiz_frame(self, name):
        if not name:
            return None
        path = self.images_dir / name
        return imread_unicode(path) if path.exists() else None

    def _rebuild_after_rows(self):
        """④ 정답 후 버튼 목록을 설정에 맞게 다시 그림"""
        q = self.cfg.quiz
        for w in self.quiz_after_container.winfo_children():
            w.destroy()
        for i, name in enumerate(q.after_images):
            row = ttk.Frame(self.quiz_after_container)
            row.pack(fill="x", pady=3)
            ttk.Label(row, text=f"{i + 1}번", width=4).grid(row=0, column=0, sticky="w")
            lbl = ttk.Label(row, text="이미지 없음", width=14, anchor="center", relief="groove")
            lbl.grid(row=0, column=1, padx=6)
            bf = ttk.Frame(row)
            bf.grid(row=0, column=2, sticky="w")
            ttk.Button(bf, text="이미지 캡처", command=partial(self.capture_quiz_image, i)).pack(side="left")
            ttk.Button(bf, text="파일 선택", command=partial(self.load_quiz_image, i)).pack(side="left", padx=4)
            ttk.Button(bf, text="삭제", width=5, command=partial(self.remove_after, i)).pack(side="left")
            self._show_photo(f"quiz_after_{i}", lbl, self._load_quiz_frame(name), 112, 63, "이미지 없음", 14)
        for key in [k for k in self._photos if k.startswith("quiz_after_")
                    and int(k.rsplit("_", 1)[1]) >= len(q.after_images)]:
            self._photos.pop(key, None)

    def add_after_button(self):
        self.cfg.quiz.after_images.append("")
        self._save()
        self._rebuild_after_rows()
        self._log(f"정답 후 버튼 {len(self.cfg.quiz.after_images)}번 추가")

    def remove_after(self, idx):
        imgs = self.cfg.quiz.after_images
        if not 0 <= idx < len(imgs):
            return
        name = imgs.pop(idx)
        if name:
            try:
                (self.images_dir / name).unlink(missing_ok=True)
            except OSError:
                pass
        self._save()
        self._rebuild_after_rows()

    @staticmethod
    def _quiz_image_title(target):
        return "시작 이미지" if target == "start" else f"정답 후 버튼 {target + 1}번"

    def _store_quiz_image(self, target, frame):
        q = self.cfg.quiz
        if target != "start" and not 0 <= target < len(q.after_images):
            return
        old = q.start_image if target == "start" else q.after_images[target]
        fname = "quiz_start.png" if target == "start" else f"quiz_btn_{int(time.time() * 1000)}.png"
        try:
            self.images_dir.mkdir(parents=True, exist_ok=True)
            imwrite_unicode(self.images_dir / fname, frame)
        except OSError as exc:
            messagebox.showerror("이미지 저장", f"이미지를 저장하지 못했습니다.\n{exc}")
            return
        if old and old != fname:
            try:
                (self.images_dir / old).unlink(missing_ok=True)
            except OSError:
                pass
        if target == "start":
            q.start_image = fname
        else:
            q.after_images[target] = fname
        self._save()
        self._refresh_quiz()
        self._log(f"{self._quiz_image_title(target)} 등록 ({frame.shape[1]}×{frame.shape[0]})")

    def capture_quiz_image(self, target):
        select_region(self.root, partial(self._on_quiz_image_rect, target),
                      f"{self._quiz_image_title(target)}으로 등록할 부분을 드래그하세요\n(Esc / 우클릭: 취소)")

    def _on_quiz_image_rect(self, target, rect):
        if not rect:
            return
        frame = self._grab(rect)
        if frame is not None:
            self._store_quiz_image(target, frame)

    def load_quiz_image(self, target):
        path = filedialog.askopenfilename(
            title=f"{self._quiz_image_title(target)} 이미지 선택",
            filetypes=[("이미지 파일", "*.png *.jpg *.jpeg *.bmp"), ("모든 파일", "*.*")])
        if not path:
            return
        frame = imread_unicode(path)
        if frame is None:
            messagebox.showerror("이미지 선택", "이미지를 읽을 수 없습니다.")
            return
        self._store_quiz_image(target, frame)

    def clear_start_image(self):
        q = self.cfg.quiz
        if q.start_image:
            try:
                (self.images_dir / q.start_image).unlink(missing_ok=True)
            except OSError:
                pass
        q.start_image = ""
        self._save()
        self._refresh_quiz()

    def pick_quiz_region(self):
        select_region(self.root, self._on_quiz_region,
                      "문제가 나타나는 영역을 드래그하세요\n(Esc / 우클릭: 취소)")

    def _on_quiz_region(self, rect):
        if not rect:
            return
        rect = self._to_target_rect(rect, "문제 영역")
        if rect is None:
            return
        self.cfg.quiz.region = list(rect)
        self.b_quiz_window.set(False)   # 직접 지정했으니 창 전체 사용은 끔
        self._save()
        self._refresh_quiz()
        self._log(f"문제 영역 지정: X={rect[0]}, Y={rect[1]}, {rect[2]}×{rect[3]}")

    def pick_quiz_point(self, key):
        name = {"O": "O", "X": "X", "submit": "제출 버튼"}.get(key, f"{key}번 보기")
        pick_point(self.root, partial(self._on_quiz_point, key),
                   f"{name}의 클릭 위치를 클릭하세요\n(Esc / 우클릭: 취소)")

    def _on_quiz_point(self, key, pt):
        if not pt:
            return
        pt = self._to_target_point(pt, "클릭 좌표")
        if pt is None:
            return
        self.cfg.quiz.points[key] = [int(pt[0]), int(pt[1])]
        self._save()
        self._refresh_quiz()
        self._log(f"AI 문제 풀기 '{key}' 클릭 좌표 지정: ({pt[0]}, {pt[1]})")

    def clear_quiz_point(self, key):
        self.cfg.quiz.points[key] = None
        self._save()
        self._refresh_quiz()

    def test_ai(self):
        """지금 화면의 문제 영역을 AI에 보내 키/영역/응답 형식을 확인합니다. (클릭은 하지 않음)"""
        q = self.cfg.quiz
        rect = self._resolve_quiz_region()
        if rect is None:
            messagebox.showinfo("AI 테스트", "먼저 문제 영역을 지정하세요. (대상 창 지정 + '창 전체 사용', 또는 드래그)")
            return
        provider = self.v_provider.get()
        if provider not in ai.PROVIDERS:
            provider = "claude"
        key_var = self.v_gemini_key if provider == "gemini" else self.v_api_key
        model_var = self.v_gemini_model if provider == "gemini" else self.v_model
        key = ai.api_key_for(provider, key_var.get())
        if not key:
            env_names = " / ".join(ai.env_key_names(provider))
            messagebox.showinfo("AI 테스트", f"API 키를 입력하세요. (또는 환경변수 {env_names})")
            return
        model = model_var.get().strip() or ai.default_model(provider)
        allowed = [k for k in QUIZ_KEYS if k != "submit" and q.points.get(k)] or ["1", "2", "3", "4", "5", "O", "X"]

        def work(frame):
            try:
                answer, reason = ai.solve(frame, key, model, allowed, provider=provider)
                head = "AI 판단: 문제가 없는 화면입니다." if answer == "none" else f"AI 정답: {answer}"
                self.ui_queue.put(("info", "AI 테스트", f"{head}\n\n근거: {reason}"))
            except Exception as exc:
                self.ui_queue.put(("info", "AI 테스트 실패", str(exc)))

        def launch(frame):
            if frame is None:
                return
            self.status_var.set("AI 테스트 중...")
            threading.Thread(target=work, args=(frame,), daemon=True).start()

        if self._get_target():
            launch(self._preview_grab(tuple(rect)))
            return
        self.root.withdraw()

        def go():
            try:
                frame = self._grab(tuple(rect))
            finally:
                self.root.deiconify()
            launch(frame)

        self.root.after(250, go)

    # --------------------------------------------------------- run control
    @property
    def running(self) -> bool:
        return self.worker is not None and self.worker.is_alive()

    def start(self):
        if self.running:
            return
        if not self._apply_settings():
            return
        plans = build_plans(self.cfg, self.images_dir, self._log)
        quiz_on = self.cfg.quiz.enabled
        quiz, problem = build_quiz(self.cfg, self.images_dir, self._resolve_quiz_region(), ignore_enabled=True)
        if quiz_on and problem:
            messagebox.showwarning("AI 문제 풀기 설정", problem)
            return
        if not plans and not (quiz_on and quiz is not None):
            messagebox.showwarning("단계 설정 필요", "단계 중 하나 이상에 클릭 좌표나 이미지를 설정하거나, "
                                                  "'AI 문제 풀기'를 설정하고 체크하세요.")
            return
        if plans and not self.cfg.region:
            messagebox.showwarning("감시 영역 필요", "먼저 '영역 드래그로 지정'으로 동영상 영역을 지정하세요.")
            return
        t = self._get_target()
        if t:  # 시작 전에 창 캡처가 되는지 확인 (검은 화면을 정지로 오인하는 사고 방지)
            try:
                for rect in ([self.cfg.region] if plans else []) + ([quiz.region] if (quiz and quiz_on) else []):
                    WindowGrabber(t).grab_region(tuple(rect))
            except Exception as exc:
                messagebox.showerror("대상 창", f"대상 창을 캡처할 수 없어 시작하지 않았습니다.\n\n{exc}")
                return
        self._save()
        self.stop_event.clear()
        self.start_btn.configure(state="disabled")
        self.stop_btn.configure(state="normal")
        self.status_var.set("감시 중...")
        steps_text = " → ".join(p.label for p in plans) or "없음"
        self._log(f"단계: {steps_text}" + (" · AI 문제 풀기 켜짐" if (quiz and quiz_on) else ""))
        self.worker = threading.Thread(target=self._run_engine, args=(plans, quiz), daemon=True)
        self.worker.start()
        if self.cfg.settings.minimize_on_start:
            self.root.iconify()

    def stop(self):
        if self.running:
            self.stop_event.set()

    def toggle(self):
        self.stop() if self.running else self.start()

    def _run_engine(self, plans, quiz=None):
        result = ("error", "알 수 없는 오류")
        grabber = None
        try:
            s = self.cfg.settings
            t = self._get_target()
            if t:
                grabber = WindowGrabber(t)

                def clicker(x, y):
                    hwnd = t.resolve()
                    if not hwnd or not winapi.click_in_window(hwnd, x, y, s.restore_cursor, s.restore_window):
                        self._log("클릭 실패: 대상 창을 앞으로 가져오지 못했거나 클릭 위치가 다른 창에 가려져 있습니다.")
            else:
                grabber = ScreenGrabber()  # 감시 스레드 안에서 생성

                def clicker(x, y):
                    winapi.click(x, y, restore_cursor=s.restore_cursor)
            engine = Engine(
                region=self.cfg.region, plans=plans, settings=s, grabber=grabber,
                clicker=clicker, quiz=quiz,
                idle_fn=winapi.idle_seconds, log=self._log,
                status=lambda text: self.ui_queue.put(("status", text)))
            engine.quiz_enabled = self.cfg.quiz.enabled
            self.engine = engine
            result = engine.run(self.stop_event)
        except Exception as exc:
            self.logger.error(traceback.format_exc())
            result = ("error", f"오류: {exc}")
        finally:
            self.engine = None
            if grabber is not None:
                grabber.close()
        self.ui_queue.put(("done", result[0], result[1]))

    def _on_done(self, kind, message):
        self.start_btn.configure(state="normal")
        self.stop_btn.configure(state="disabled")
        self.status_var.set(message)
        if kind != "stopped":
            self.root.deiconify()
            self.root.lift()
            winapi.beep()

    # ------------------------------------------------------------- plumbing
    def _log(self, message: str):
        """어느 스레드에서 불러도 안전."""
        self.logger.info(message)
        self.ui_queue.put(("log", f"[{time.strftime('%H:%M:%S')}] {message}"))

    def _append_log(self, line: str):
        self.log_text.configure(state="normal")
        self.log_text.insert("end", line + "\n")
        if int(self.log_text.index("end-1c").split(".")[0]) > 500:
            self.log_text.delete("1.0", "100.0")
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def _poll(self):
        try:
            while True:
                item = self.ui_queue.get_nowait()
                kind = item[0]
                if kind == "log":
                    self._append_log(item[1])
                elif kind == "status":
                    if self.running:
                        self.status_var.set(item[1])
                elif kind == "toggle":
                    self.toggle()
                elif kind == "done":
                    self._on_done(item[1], item[2])
                elif kind == "info":
                    messagebox.showinfo(item[1], item[2])
        except queue.Empty:
            pass
        self.root.after(100, self._poll)

    def _on_tk_error(self, exc, val, tb):
        self.logger.error("".join(traceback.format_exception(exc, val, tb)))
        self._append_log(f"[오류] {val}")

    def close(self):
        self.stop_event.set()
        self.hotkeys.stop()
        if self._apply_settings(show_error=False):
            self._save()
        self.root.destroy()


def run():
    root = tk.Tk()
    App(root)
    root.mainloop()
