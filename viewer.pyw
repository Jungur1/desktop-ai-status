# -*- coding: utf-8 -*-
"""AI 요청함 감시자(agy·클로드 코드·Qwen 로컬) 실시간 요약 로그 창.

기존 감시자 설정이나 동작은 전혀 건드리지 않고 로그만 읽기 전용으로 따라가며,
기술 용어를 줄인 한국어 요약으로 현재 작업·단계·완료·실패·예상 시간을 한눈에 보여준다.
"""

from __future__ import annotations

import base64
import ctypes
import math
import os
import shutil
import subprocess
import sys
import threading
import time
import tkinter as tk
import webbrowser
from datetime import datetime
from pathlib import Path
from tkinter import font as tkfont
from tkinter import messagebox, ttk
from typing import Any, Callable, Dict, List, Optional, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
import app_config as cfg_mod  # noqa: E402
import log_parser as lp  # noqa: E402
import updater as upd  # noqa: E402
from version import APP_DISPLAY_NAME, APP_VERSION, GITHUB_RELEASES_URL  # noqa: E402


# 색상 팔레트 (차분한 다크 슬레이트)
BG = "#11161F"
CARD_BG = "#1A2230"
CARD_BORDER = "#2A3548"
PANEL_BG = "#161D29"
TEXT_PRIMARY = "#F1F5F9"
TEXT_MUTED = "#94A3B8"
TEXT_DIM = "#64748B"
ACCENT_BLUE = "#38BDF8"
ACCENT_BLUE_BG = "#0F2A3D"
ACCENT_GREEN = "#4ADE80"
ACCENT_GREEN_BG = "#102C20"
ACCENT_AMBER = "#FBBF24"
ACCENT_AMBER_BG = "#33250B"
ACCENT_RED = "#F87171"
ACCENT_RED_BG = "#351519"
ACCENT_PURPLE = "#C084FC"
ACCENT_PURPLE_BG = "#261938"
ACCENT_CORAL = "#F08A5D"
ACCENT_CORAL_BG = "#332015"
ACCENT_VIOLET = "#A78BFA"
ACCENT_VIOLET_BG = "#241B3D"
ACCENT_TEAL = "#2DD4BF"
ACCENT_TEAL_BG = "#0E2E2B"
BTN_BG = "#243044"
BTN_ACTIVE = "#32425D"

ENGINE_COLUMNS = [
    {
        "id": "agy",
        "title": "agy",
        "subtitle": "Q1~Q3",
        "accent": ACCENT_BLUE,
        "accent_bg": ACCENT_BLUE_BG,
    },
    {
        "id": "claude-code",
        "title": "claude-code",
        "subtitle": "Q1~Q3",
        "accent": ACCENT_CORAL,
        "accent_bg": ACCENT_CORAL_BG,
    },
    {
        "id": "codex",
        "title": "codex",
        "subtitle": "요청함·세션",
        "accent": ACCENT_TEAL,
        "accent_bg": ACCENT_TEAL_BG,
    },
    {
        "id": "qwen",
        "title": "qwen",
        "subtitle": "로컬",
        "accent": ACCENT_VIOLET,
        "accent_bg": ACCENT_VIOLET_BG,
    },
]

FONT_FAMILY = "맑은 고딕"
# 열·카드 레이아웃 통일 기준 (v1.2.0): 내용 길이와 상관없이 모든 열·카드를 같은 크기로 그린다
CARD_REQ_LINES = 2
CARD_STAGE_LINES = 2
CARD_ETA_LINES = 2
USAGE_HEADLINE_LINES = 1
USAGE_DETAIL_LINES = 2
POLL_ACTIVE_MS = 2000
POLL_PENDING_MS = 4000
POLL_IDLE_MS = 10000
MIN_MANUAL_REFRESH_MS = 320
REFRESH_DONE_BTN_MS = 1400
REFRESH_ERROR_BTN_MS = 1800
REFRESH_FEEDBACK_HIGHLIGHT_MS = 4000
ANIM_TICK_MS = 50

# 정적 PowerShell 세션 이어받기 스크립트 (사용자·요청 문자열을 코드에 직접 보간하지 않고 환경변수로 전달)
_STATIC_RESUME_PS = r"""
[Console]::OutputEncoding = [Text.Encoding]::UTF8
[Console]::InputEncoding = [Text.Encoding]::UTF8
$exe = $env:DAS_RESUME_EXE
$sid = $env:DAS_RESUME_SESSION
$title = $env:DAS_RESUME_TITLE
$mode = $env:DAS_RESUME_MODE
$isRunning = $env:DAS_RESUME_RUNNING
Write-Host ("=== 세션 이어받기: " + $title + " ===") -ForegroundColor Cyan
if ($isRunning -eq '1') {
    Write-Host '⚠ 주의: 이 작업은 아직 백그라운드에서 실행 중입니다. 동시 입력 시 작업이 꼬일 수 있습니다.' -ForegroundColor Yellow
}
if ($mode -eq 'agy-resume') {
    Write-Host ("실행: agy --resume " + $sid) -ForegroundColor DarkGray
    & $exe '--resume' $sid
} elseif ($mode -eq 'agy-list') {
    Write-Host '이 작업의 세션 ID를 자동으로 찾지 못해 저장된 대화 목록을 표시합니다.' -ForegroundColor Yellow
    & $exe 'conversations' 'list'
    Write-Host '위 목록에서 ID를 확인한 뒤: agy --resume <ID>  (가장 최근 세션은 agy --continue)' -ForegroundColor Green
} elseif ($mode -eq 'claude-resume') {
    Write-Host ("실행: claude --resume " + $sid) -ForegroundColor DarkGray
    & $exe '--resume' $sid
} elseif ($mode -eq 'claude-picker') {
    Write-Host '세션 ID를 자동으로 찾지 못해 Claude Code 세션 선택 화면을 엽니다.' -ForegroundColor Yellow
    & $exe '--resume'
}
""".strip()
_STATIC_RESUME_ENCODED = base64.b64encode(_STATIC_RESUME_PS.encode("utf-16-le")).decode("ascii")


def enable_dpi_awareness() -> None:
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def status_style(status: str) -> Tuple[str, str, str]:
    mapping = {
        "진행중": ("● 처리중", ACCENT_BLUE, ACCENT_BLUE_BG),
        "처리중": ("● 처리중", ACCENT_BLUE, ACCENT_BLUE_BG),
        "작업 중": ("● 처리중", ACCENT_BLUE, ACCENT_BLUE_BG),
        "완료": ("✓ 완료", ACCENT_GREEN, ACCENT_GREEN_BG),
        "확인필요": ("! 확인 필요", ACCENT_AMBER, ACCENT_AMBER_BG),
        "실패": ("✕ 실패", ACCENT_RED, ACCENT_RED_BG),
        "정리됨": ("· 정리됨", TEXT_MUTED, "#1E2634"),
        "제외": ("− 자동 제외", TEXT_MUTED, "#1E2634"),
        "안내": ("· 안내", TEXT_MUTED, "#1E2634"),
        "대기": ("● 대기", TEXT_MUTED, "#1E2634"),
        "대기작업": ("◷ 대기", ACCENT_PURPLE, ACCENT_PURPLE_BG),
        "대기열": ("◷ 대기열", ACCENT_PURPLE, ACCENT_PURPLE_BG),
        "대기 중": ("● 대기", TEXT_MUTED, "#1E2634"),
        "일시정지": ("⏸ 일시정지", ACCENT_AMBER, ACCENT_AMBER_BG),
        "폴더 없음": ("· 미설치", TEXT_DIM, "#1E2634"),
    }
    return mapping.get(status, (status, TEXT_PRIMARY, CARD_BG))


def _resolve_cli_executable(run: lp.RunEntry) -> Optional[str]:
    candidates: List[Path] = []
    if run.cli_path:
        p = cfg_mod.sanitize_path(run.cli_path)
        if p is not None:
            candidates.append(p)

    if run.watcher_id == "agy":
        found = shutil.which("agy")
        if found:
            candidates.append(Path(found))
        candidates.append(Path.home() / "AppData" / "Local" / "agy" / "bin" / "agy.exe")
    elif run.watcher_id == "claude-code":
        found = shutil.which("claude")
        if found:
            candidates.append(Path(found))
        candidates.extend(
            [
                Path.home() / ".local" / "bin" / "claude.exe",
                Path.home() / "AppData" / "Roaming" / "npm" / "claude.cmd",
            ]
        )
    elif cfg_mod.is_safe_watcher_id(run.watcher_id):
        found = shutil.which(run.watcher_id)
        if found:
            candidates.append(Path(found))

    for cand in candidates:
        try:
            if cand.is_file():
                return str(cand.resolve())
        except OSError:
            continue
    return None


def build_resume_spec(run: lp.RunEntry) -> Tuple[str, Dict[str, str], Path]:
    """(표시 명령 문자열, 정적 스크립트용 환경변수 dict, 작업 폴더) 반환.

    세션 ID는 엄격한 UUID 형식만 허용하며, 사용자 입력을 명령 문자열에 보간하지 않는다.
    """
    work_dir = run.work_dir if (run.work_dir and run.work_dir.is_dir()) else (Path.home() / "Desktop")
    if not work_dir.is_dir():
        work_dir = Path.home()

    exe = _resolve_cli_executable(run)
    if not exe:
        return "", {}, work_dir

    valid_sid = run.session_id.strip() if cfg_mod.is_valid_uuid(run.session_id) else ""
    safe_title = f"[{run.watcher_label}] {run.title}".replace("\r", " ").replace("\n", " ")[:180]
    env_vars: Dict[str, str] = {
        "DAS_RESUME_EXE": exe,
        "DAS_RESUME_SESSION": valid_sid,
        "DAS_RESUME_TITLE": safe_title,
        "DAS_RESUME_RUNNING": "1" if run.status == "진행중" else "0",
    }

    if run.watcher_id == "agy":
        if valid_sid:
            env_vars["DAS_RESUME_MODE"] = "agy-resume"
            display_cmd = f"agy --resume {valid_sid}"
        else:
            env_vars["DAS_RESUME_MODE"] = "agy-list"
            display_cmd = "agy conversations list (세션 ID 선택 안내)"
    elif run.watcher_id == "claude-code":
        if valid_sid:
            env_vars["DAS_RESUME_MODE"] = "claude-resume"
            display_cmd = f"claude --resume {valid_sid}"
        else:
            env_vars["DAS_RESUME_MODE"] = "claude-picker"
            display_cmd = "claude --resume"
    else:
        return "", {}, work_dir

    return display_cmd, env_vars, work_dir


def launch_resume_terminal(run: lp.RunEntry) -> Tuple[bool, str]:
    """버튼 클릭 시에만 새 터미널 창을 열어 세션을 이어받는다(인자 배열 + 환경변수 전달)."""
    display_cmd, env_vars, work_dir = build_resume_spec(run)
    if not display_cmd:
        if run.watcher_id in ("agy", "claude-code"):
            return False, f"{run.watcher_id} 실행 파일을 찾지 못했습니다. PATH 또는 설치 경로를 확인해 주세요."
        return False, "이 항목은 CLI 세션 이어받기를 지원하지 않습니다."

    tab_title = f"세션 이어받기 - {run.watcher_label}".replace(";", " ").replace("\r", " ").replace("\n", " ")
    child_env = os.environ.copy()
    child_env.update(env_vars)

    wt_exe = shutil.which("wt.exe")
    try:
        if wt_exe:
            subprocess.Popen(
                [
                    wt_exe,
                    "-w",
                    "new",
                    "new-tab",
                    "--title",
                    tab_title,
                    "-d",
                    str(work_dir),
                    "powershell.exe",
                    "-NoLogo",
                    "-NoExit",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-EncodedCommand",
                    _STATIC_RESUME_ENCODED,
                ],
                cwd=str(work_dir),
                env=child_env,
            )
        else:
            subprocess.Popen(
                [
                    "powershell.exe",
                    "-NoLogo",
                    "-NoExit",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-EncodedCommand",
                    _STATIC_RESUME_ENCODED,
                ],
                cwd=str(work_dir),
                env=child_env,
                creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0),
            )
        return True, display_cmd
    except OSError as exc:
        return False, f"터미널을 열지 못했습니다: {exc}"


def fit_text_lines(text: str, measure: Callable[[str], int], width_px: int, max_lines: int) -> str:
    """text를 width_px 안에 줄바꿈해 최대 max_lines 줄로 자른다(넘치면 마지막 줄 끝에 …).

    카드·열 머리글 높이를 내용과 무관하게 같게 유지하려고 쓴다. measure는 글자열 픽셀 폭 함수.
    """
    max_lines = max(1, int(max_lines))
    width_px = max(20, int(width_px))
    lines: List[str] = []
    truncated = False
    for para in str(text or "").split("\n"):
        cur = ""
        for ch in para:
            if measure(cur + ch) <= width_px or not cur:
                cur += ch
                continue
            # 공백 기준으로 끊을 수 있으면 단어 단위로 넘긴다
            cut = cur.rfind(" ")
            if cut > 0 and len(cur) - cut < 14:
                lines.append(cur[:cut])
                cur = cur[cut + 1:] + ch
            else:
                lines.append(cur)
                cur = ch
            if len(lines) >= max_lines:
                truncated = True
                break
        if truncated:
            break
        lines.append(cur)
        if len(lines) >= max_lines:
            break
    # 원문이 더 남았는지 확인
    if not truncated:
        consumed = "\n".join(lines)
        if len(consumed.replace("\n", "").replace(" ", "")) < len(str(text or "").replace("\n", "").replace(" ", "")):
            truncated = True
    lines = lines[:max_lines]
    if truncated and lines:
        last = lines[-1].rstrip()
        while last and measure(last + "…") > width_px:
            last = last[:-1]
        lines[-1] = last + "…"
    return "\n".join(lines)


class FixedLinesLabel(tk.Label):
    """항상 max_lines 줄 높이를 차지하는 라벨. 넘치는 글은 … 으로 줄이고 전체 문장은 보관한다."""

    def __init__(self, master: tk.Widget, max_lines: int = 1, text: str = "", **kw: Any) -> None:
        kw.setdefault("anchor", "nw")
        kw.setdefault("justify", "left")
        super().__init__(master, text="", height=max_lines, **kw)
        self.max_lines = max_lines
        self._full_text = ""
        self._fit_width = 0
        self._shown = ""
        self._font = tkfont.Font(font=self.cget("font"))
        self.set_text(text)

    def set_width(self, width_px: int) -> None:
        width_px = int(width_px)
        if width_px != self._fit_width:
            self._fit_width = width_px
            self._refit()

    def set_text(self, text: str) -> None:
        text = str(text or "")
        if text != self._full_text:
            self._full_text = text
            self._refit()

    def full_text(self) -> str:
        return self._full_text

    def _refit(self) -> None:
        width = self._fit_width or 320
        shown = fit_text_lines(self._full_text, self._font.measure, width, self.max_lines)
        if shown != self._shown:
            self._shown = shown
            self.config(text=shown)


def _rounded_rect_points(x1: float, y1: float, x2: float, y2: float, r: float) -> List[float]:
    r = max(0.0, min(r, (x2 - x1) / 2.0, (y2 - y1) / 2.0))
    return [
        x1 + r, y1,
        x1 + r, y1,
        x2 - r, y1,
        x2 - r, y1,
        x2, y1,
        x2, y1 + r,
        x2, y1 + r,
        x2, y2 - r,
        x2, y2 - r,
        x2, y2,
        x2 - r, y2,
        x2 - r, y2,
        x1 + r, y2,
        x1 + r, y2,
        x1, y2,
        x1, y2 - r,
        x1, y2 - r,
        x1, y1 + r,
        x1, y1 + r,
        x1, y1,
    ]


class InteractiveRefreshButton(tk.Canvas):
    """경량 수동 새로고침 버튼 (상시 애니메이션 없음, 수동 클릭 시에만 동작)."""

    def __init__(
        self,
        master: tk.Widget,
        command: Callable[[], None],
        width: int = 136,
        height: int = 32,
    ) -> None:
        super().__init__(
            master,
            width=width,
            height=height,
            bg=BG,
            highlightthickness=0,
            bd=0,
            cursor="hand2",
        )
        self._command = command
        self._btn_w = width
        self._btn_h = height
        self._state = "idle"  # idle | checking | done | error
        self._hovered = False
        self._pressed = False
        self._icon_angle = 45.0
        self._dot_phase = 0
        self._anim_after_id: Optional[str] = None

        self.bind("<Enter>", self._on_enter)
        self.bind("<Leave>", self._on_leave)
        self.bind("<ButtonPress-1>", self._on_press)
        self.bind("<ButtonRelease-1>", self._on_release)
        self._render()

    def cancel_timers(self) -> None:
        if self._anim_after_id is not None:
            try:
                self.after_cancel(self._anim_after_id)
            except tk.TclError:
                pass
            self._anim_after_id = None

    def _on_enter(self, _event: tk.Event) -> None:
        self._hovered = True
        if self._state != "checking":
            self._render()

    def _on_leave(self, _event: tk.Event) -> None:
        self._hovered = False
        self._pressed = False
        if self._state != "checking":
            self._render()

    def _on_press(self, _event: tk.Event) -> None:
        if self._state == "checking":
            return
        self._pressed = True
        self._render()

    def _on_release(self, event: tk.Event) -> None:
        if not self._pressed:
            return
        self._pressed = False
        inside = 0 <= event.x <= self._btn_w and 0 <= event.y <= self._btn_h
        self._render()
        if inside and self._state != "checking":
            self._command()

    def set_state(self, mode: str) -> None:
        self._state = mode
        if mode == "checking":
            self.configure(cursor="watch")
            self._dot_phase = 0
            self._ensure_anim_loop()
        else:
            self.cancel_timers()
            self.configure(cursor="hand2")
            if mode == "idle":
                self._icon_angle = 45.0
        self._render()

    def _ensure_anim_loop(self) -> None:
        if self._anim_after_id is None:
            self._anim_after_id = self.after(ANIM_TICK_MS, self._tick_anim)

    def _tick_anim(self) -> None:
        self._anim_after_id = None
        if self._state != "checking":
            return
        self._icon_angle = (self._icon_angle - 28.0) % 360.0
        self._dot_phase = (self._dot_phase + 1) % 3
        try:
            self._render()
            self._anim_after_id = self.after(ANIM_TICK_MS, self._tick_anim)
        except tk.TclError:
            self._anim_after_id = None

    def _draw_refresh_icon(self, cx: float, cy: float, r: float, angle_deg: float, color: str) -> None:
        self.create_arc(
            cx - r,
            cy - r,
            cx + r,
            cy + r,
            start=angle_deg,
            extent=275,
            style="arc",
            outline=color,
            width=2.0,
        )
        rad = math.radians(angle_deg)
        tip_x = cx + r * math.cos(rad)
        tip_y = cy - r * math.sin(rad)
        tx = math.sin(rad)
        ty = math.cos(rad)
        nx = math.cos(rad)
        ny = -math.sin(rad)
        arrow_pts = [
            tip_x + tx * 2.2,
            tip_y + ty * 2.2,
            tip_x - tx * 2.8 + nx * 2.6,
            tip_y - ty * 2.8 + ny * 2.6,
            tip_x - tx * 2.4 - nx * 2.5,
            tip_y - ty * 2.4 - ny * 2.5,
        ]
        self.create_polygon(arrow_pts, fill=color, outline="")

    def _draw_check_icon(self, cx: float, cy: float, color: str) -> None:
        r = 6.2
        self.create_oval(cx - r, cy - r, cx + r, cy + r, outline=color, width=1.6)
        self.create_line(
            cx - 3.0,
            cy + 0.2,
            cx - 0.7,
            cy + 2.6,
            cx + 3.4,
            cy - 2.4,
            fill=color,
            width=2.0,
            capstyle="round",
            joinstyle="round",
        )

    def _draw_error_icon(self, cx: float, cy: float, color: str) -> None:
        r = 6.2
        self.create_oval(cx - r, cy - r, cx + r, cy + r, outline=color, width=1.6)
        d = 2.6
        self.create_line(cx - d, cy - d, cx + d, cy + d, fill=color, width=2.0, capstyle="round")
        self.create_line(cx + d, cy - d, cx - d, cy + d, fill=color, width=2.0, capstyle="round")

    def _render(self) -> None:
        self.delete("all")
        w, h = float(self._btn_w), float(self._btn_h)
        pad = 4.5 if self._pressed else 3.0
        x1, y1, x2, y2 = pad, pad, w - pad, h - pad
        mid_y = h / 2.0

        if self._state == "checking":
            fill, border, fg, bw = ACCENT_BLUE_BG, ACCENT_BLUE, ACCENT_BLUE, 1.5
        elif self._state == "done":
            fill, border, fg, bw = ACCENT_GREEN_BG, ACCENT_GREEN, ACCENT_GREEN, 1.5
        elif self._state == "error":
            fill, border, fg, bw = ACCENT_RED_BG, ACCENT_RED, ACCENT_RED, 1.5
        else:
            fill = BTN_ACTIVE if self._hovered else BTN_BG
            border = "#4A6288" if self._hovered else "#33445E"
            fg, bw = TEXT_PRIMARY, 1.2

        self.create_polygon(
            _rounded_rect_points(x1, y1, x2, y2, 7.0),
            smooth=True,
            fill=fill,
            outline=border,
            width=bw,
        )

        icon_cx = x1 + 17.0
        if self._state == "checking":
            self._draw_refresh_icon(icon_cx, mid_y, 5.5, self._icon_angle, ACCENT_BLUE)
            dots = "." * (self._dot_phase + 1)
            self.create_text(
                x1 + 31.0,
                mid_y,
                text=f"확인 중{dots}",
                fill=ACCENT_BLUE,
                font=(FONT_FAMILY, 9, "bold"),
                anchor="w",
            )
        elif self._state == "done":
            self._draw_check_icon(icon_cx + 2.0, mid_y, ACCENT_GREEN)
            self.create_text(
                x1 + 34.0,
                mid_y,
                text="확인 완료",
                fill=ACCENT_GREEN,
                font=(FONT_FAMILY, 9, "bold"),
                anchor="w",
            )
        elif self._state == "error":
            self._draw_error_icon(icon_cx + 2.0, mid_y, ACCENT_RED)
            self.create_text(
                x1 + 34.0,
                mid_y,
                text="확인 실패",
                fill=ACCENT_RED,
                font=(FONT_FAMILY, 9, "bold"),
                anchor="w",
            )
        else:
            self._draw_refresh_icon(icon_cx, mid_y, 5.5, self._icon_angle, ACCENT_BLUE if self._hovered else TEXT_MUTED)
            self.create_text(
                x1 + 31.0,
                mid_y,
                text="지금 새로고침",
                fill=fg,
                font=(FONT_FAMILY, 9),
                anchor="w",
            )


class RefreshProgressBar(tk.Canvas):
    """헤더 하단에 표시되는 경량 갱신 진행 바."""

    def __init__(self, master: tk.Widget, height: int = 3) -> None:
        super().__init__(master, height=height, bg=BG, highlightthickness=0, bd=0)
        self._bar_h = height
        self._mode = "idle"
        self._pos = 0.0
        self._anim_after_id: Optional[str] = None
        self._clear_after_id: Optional[str] = None
        self.bind("<Configure>", lambda _e: self._render())

    def cancel_timers(self) -> None:
        for attr in ("_anim_after_id", "_clear_after_id"):
            aid = getattr(self, attr)
            if aid is not None:
                try:
                    self.after_cancel(aid)
                except tk.TclError:
                    pass
                setattr(self, attr, None)

    def start(self) -> None:
        self.cancel_timers()
        self._mode = "checking"
        self._pos = -0.25
        self._render()
        self._anim_after_id = self.after(ANIM_TICK_MS, self._tick)

    def finish(self, ok: bool) -> None:
        self.cancel_timers()
        self._mode = "done" if ok else "error"
        self._render()
        hold_ms = 900 if ok else 1400
        self._clear_after_id = self.after(hold_ms, self.reset)

    def reset(self) -> None:
        self.cancel_timers()
        self._mode = "idle"
        try:
            self._render()
        except tk.TclError:
            pass

    def _tick(self) -> None:
        self._anim_after_id = None
        if self._mode != "checking":
            return
        self._pos += 0.07
        if self._pos > 1.05:
            self._pos = -0.25
        try:
            self._render()
            self._anim_after_id = self.after(ANIM_TICK_MS, self._tick)
        except tk.TclError:
            self._anim_after_id = None

    def _render(self) -> None:
        self.delete("all")
        w = max(1, self.winfo_width())
        h = self._bar_h
        if self._mode == "idle":
            return
        if self._mode == "done":
            self.create_rectangle(0, 0, w, h, fill=ACCENT_GREEN, outline="")
            return
        if self._mode == "error":
            self.create_rectangle(0, 0, w, h, fill=ACCENT_RED, outline="")
            return
        self.create_rectangle(0, 0, w, h, fill="#1B2638", outline="")
        bar_w = max(48.0, w * 0.25)
        x1 = self._pos * w
        self.create_rectangle(x1, 0, x1 + bar_w, h, fill=ACCENT_BLUE, outline="")


class WatcherCard(tk.Frame):
    """감시자 큐 1개의 현재 상태를 보여주는 카드 (변경된 값만 diff 갱신)."""

    def __init__(
        self,
        master: tk.Widget,
        label: str,
        on_resume: Optional[Callable[[lp.RunEntry], None]] = None,
    ) -> None:
        super().__init__(
            master,
            bg=CARD_BG,
            highlightbackground=CARD_BORDER,
            highlightthickness=1,
            padx=10,
            pady=5,
        )
        self._on_resume = on_resume
        self._target_run: Optional[lp.RunEntry] = None
        self._last_render_sig: Optional[Tuple[Any, ...]] = None

        top = tk.Frame(self, bg=CARD_BG)
        top.pack(fill="x")
        self.top_frame = top

        self.name_lbl = tk.Label(
            top,
            text=label,
            bg=CARD_BG,
            fg=TEXT_PRIMARY,
            font=(FONT_FAMILY, 9, "bold"),
        )
        self.name_lbl.pack(side="left")

        self.badge_lbl = tk.Label(
            top,
            text="● 대기",
            bg="#1E2634",
            fg=TEXT_MUTED,
            font=(FONT_FAMILY, 8, "bold"),
            padx=7,
            pady=1,
        )
        self.badge_lbl.pack(side="right")

        # 카드 높이 통일: 요청 2줄 · 단계 2줄 · 예상 2줄 · 충돌 경고 1줄을 항상 같은 높이로 잡는다
        self.req_lbl = FixedLinesLabel(
            self,
            max_lines=CARD_REQ_LINES,
            text="처리 중인 요청 없음",
            bg=CARD_BG,
            fg=TEXT_PRIMARY,
            font=(FONT_FAMILY, 12, "bold"),
        )
        self.req_lbl.pack(fill="x", pady=(7, 4))

        self.stage_lbl = FixedLinesLabel(
            self,
            max_lines=CARD_STAGE_LINES,
            text="새 요청을 기다리는 중",
            bg=CARD_BG,
            fg=TEXT_MUTED,
            font=(FONT_FAMILY, 8),
        )
        self.stage_lbl.pack(fill="x", pady=(0, 1))

        self.eta_lbl = FixedLinesLabel(
            self,
            max_lines=CARD_ETA_LINES,
            text="",
            bg=CARD_BG,
            fg=TEXT_DIM,
            font=(FONT_FAMILY, 8),
        )
        self.eta_lbl.pack(fill="x", pady=(0, 2))

        # 충돌 경고 줄은 항상 자리를 잡아 두고, 진행 중이 아닐 때는 빈 줄로 둔다(카드 높이 고정)
        self.conflict_lbl = tk.Label(
            self,
            text="",
            bg=CARD_BG,
            fg=ACCENT_AMBER,
            font=(FONT_FAMILY, 8, "bold"),
            anchor="w",
            padx=6,
            pady=1,
        )
        self.conflict_lbl.pack(fill="x", pady=(0, 2))

        bottom = tk.Frame(self, bg=CARD_BG)
        bottom.pack(fill="x", pady=(2, 0))
        self.bottom_frame = bottom

        self.stats_lbl = tk.Label(
            bottom,
            text="오늘 완료 0 · 대기 0 · 확인 0 · 실패 0",
            bg=CARD_BG,
            fg=TEXT_DIM,
            font=(FONT_FAMILY, 8),
            anchor="w",
        )
        self.stats_lbl.pack(side="left", fill="x", expand=True)

        self.resume_btn = tk.Button(
            bottom,
            text="세션 없음",
            command=self._handle_resume_click,
            bg=BTN_BG,
            fg=TEXT_DIM,
            activebackground=BTN_ACTIVE,
            activeforeground=TEXT_PRIMARY,
            disabledforeground=TEXT_DIM,
            relief="flat",
            padx=8,
            pady=1,
            font=(FONT_FAMILY, 8, "bold"),
            cursor="hand2",
            state="disabled",
        )
        # 버튼을 먼저 배치해 좁은 카드에서 통계 글이 버튼 밑으로 겹치지 않게 한다
        self.resume_btn.pack(side="right", padx=(6, 0), before=self.stats_lbl)

        self.bind("<Configure>", self._on_card_resize)

    def _on_card_resize(self, event: tk.Event) -> None:
        wrap = max(140, event.width - 28)
        self.req_lbl.set_width(wrap)
        self.stage_lbl.set_width(wrap)
        self.eta_lbl.set_width(wrap)

    def _handle_resume_click(self) -> None:
        if self._target_run and self._on_resume:
            self._on_resume(self._target_run)

    def update_snapshot(self, snap: lp.WatcherSnapshot) -> bool:
        """스냅샷 내용이 바뀐 경우에만 위젯을 갱신하고, 변경 여부를 반환한다."""
        badge_text, fg, bg = status_style(snap.state_label)
        if snap.state_label == "대기열" and snap.pending_runs:
            badge_text = f"◷ 대기 {len(snap.pending_runs)}건"

        stats = snap.duration_stats
        if stats and stats.has_estimate and stats.avg_min is not None:
            basis_line = f"예상 기준: 평균 {lp.format_avg_min_ko(stats.avg_min)} ({stats.scope_label} n={stats.sample_count})"
        else:
            basis_line = "예상 기준: 완료 표본 없음 (예상 불가)"

        target_run: Optional[lp.RunEntry] = None
        show_conflict = False
        if snap.running and snap.current_run:
            target_run = snap.current_run
            border_color = ACCENT_BLUE
            req_text, req_fg = f"진행: {snap.current_run.title}", TEXT_PRIMARY
            stage_text, stage_fg = snap.current_run.stage, ACCENT_BLUE
            eta_lines = [snap.current_run.eta_detail or snap.current_run.eta_short or basis_line]
            if snap.pending_runs:
                nxt = snap.pending_runs[0]
                eta_lines.append(f"대기 {len(snap.pending_runs)}건 · 다음 #1 {nxt.title[:20]} ({nxt.eta_short})")
            eta_text, eta_fg = "\n".join(eta_lines), ACCENT_BLUE
            show_conflict = True
        elif snap.pending_runs:
            first_p = snap.pending_runs[0]
            target_run = (
                snap.latest_run
                if (snap.latest_run and snap.latest_run.status in ("확인필요", "실패"))
                else None
            )
            border_color = ACCENT_PURPLE
            req_text, req_fg = f"대기 #1: {first_p.title}", TEXT_PRIMARY
            stage_text, stage_fg = first_p.eta_detail or first_p.eta_short, ACCENT_PURPLE
            if len(snap.pending_runs) > 1:
                eta_text, eta_fg = f"총 대기 {len(snap.pending_runs)}건 · {basis_line}", TEXT_MUTED
            else:
                eta_text, eta_fg = basis_line, TEXT_DIM
        elif snap.latest_run and snap.latest_run.status in ("확인필요", "실패"):
            target_run = snap.latest_run
            border_color = CARD_BORDER
            st_lbl, st_fg, _ = status_style(snap.latest_run.status)
            hhmm = snap.latest_run.start_time.strftime("%H:%M") if snap.latest_run.start_time else ""
            req_text, req_fg = f"최근 ({hhmm}): {snap.latest_run.title}", TEXT_PRIMARY
            stage_text, stage_fg = f"{st_lbl} · {snap.latest_run.summary}", st_fg
            eta_text, eta_fg = basis_line, TEXT_DIM
        else:
            border_color = CARD_BORDER
            if snap.latest_run:
                req_text, req_fg = "대기 중 (처리 중인 작업 없음)", TEXT_MUTED
                stage_text, stage_fg = "새 요청을 기다리는 중 · 완료 내역은 하단 목록 참조", TEXT_DIM
            else:
                req_text, req_fg = "작업 기록 없음", TEXT_MUTED
                stage_text, stage_fg = snap.last_event_text, TEXT_DIM
            eta_text, eta_fg = basis_line, TEXT_DIM

        self._target_run = target_run if (target_run and target_run.can_resume) else None
        resume_mode = "none"
        if self._target_run:
            resume_mode = "running" if self._target_run.status == "진행중" else "normal"

        stats_text = (
            f"오늘 완료 {snap.today_done} · 대기 {len(snap.pending_runs)} · "
            f"확인 {snap.today_check} · 실패 {snap.today_fail}"
        )

        sig = (
            snap.label,
            badge_text,
            fg,
            bg,
            border_color,
            req_text,
            req_fg,
            stage_text,
            stage_fg,
            eta_text,
            eta_fg,
            show_conflict,
            resume_mode,
            stats_text,
        )
        if sig == self._last_render_sig:
            return False
        self._last_render_sig = sig

        self.name_lbl.config(text=snap.label)
        self.badge_lbl.config(text=badge_text, fg=fg, bg=bg)
        self.config(highlightbackground=border_color)
        self.req_lbl.config(fg=req_fg)
        self.req_lbl.set_text(req_text)
        self.stage_lbl.config(fg=stage_fg)
        self.stage_lbl.set_text(stage_text)
        self.eta_lbl.config(fg=eta_fg)
        self.eta_lbl.set_text(eta_text)

        if show_conflict:
            self.conflict_lbl.config(text="⚠ 실행 중 · 동시 이어받기 충돌 주의", bg=ACCENT_AMBER_BG)
        else:
            self.conflict_lbl.config(text="", bg=CARD_BG)

        if resume_mode == "running":
            self.resume_btn.config(
                state="normal",
                text="⚠ 이어받기",
                bg=ACCENT_AMBER_BG,
                fg=ACCENT_AMBER,
                activebackground="#4A3510",
                activeforeground=ACCENT_AMBER,
            )
        elif resume_mode == "normal":
            self.resume_btn.config(
                state="normal",
                text="▶ 이어받기",
                bg=ACCENT_BLUE_BG,
                fg=ACCENT_BLUE,
                activebackground="#173D59",
                activeforeground=TEXT_PRIMARY,
            )
        else:
            self.resume_btn.config(state="disabled", text="세션 없음", bg=BTN_BG, fg=TEXT_DIM)

        self.stats_lbl.config(text=stats_text)
        return True


def draw_engine_icon(canvas: tk.Canvas, engine_id: str, size: int = 28) -> None:
    canvas.delete("all")
    s = size
    pad = 2

    if engine_id == "agy":
        canvas.create_oval(pad, pad, s - pad, s - pad, fill=ACCENT_BLUE_BG, outline=ACCENT_BLUE, width=1.8)
        canvas.create_line(s * 0.50, s * 0.24, s * 0.27, s * 0.75, fill=ACCENT_BLUE, width=2.2, capstyle="round")
        canvas.create_line(s * 0.50, s * 0.24, s * 0.73, s * 0.75, fill=ACCENT_BLUE, width=2.2, capstyle="round")
        canvas.create_line(s * 0.36, s * 0.59, s * 0.64, s * 0.59, fill="#E0F2FE", width=1.8, capstyle="round")
        canvas.create_oval(s * 0.45, s * 0.19, s * 0.55, s * 0.29, fill="#E0F2FE", outline="")
    elif engine_id == "claude-code":
        canvas.create_rectangle(pad + 1, pad + 1, s - pad - 1, s - pad - 1, fill=ACCENT_CORAL_BG, outline=ACCENT_CORAL, width=1.8)
        cx, cy = s * 0.50, s * 0.50
        r_main, r_diag = s * 0.29, s * 0.21
        canvas.create_line(cx, cy - r_main, cx, cy + r_main, fill=ACCENT_CORAL, width=2.2, capstyle="round")
        canvas.create_line(cx - r_main, cy, cx + r_main, cy, fill=ACCENT_CORAL, width=2.2, capstyle="round")
        canvas.create_line(cx - r_diag, cy - r_diag, cx + r_diag, cy + r_diag, fill="#FDBA74", width=1.8, capstyle="round")
        canvas.create_line(cx + r_diag, cy - r_diag, cx - r_diag, cy + r_diag, fill="#FDBA74", width=1.8, capstyle="round")
        canvas.create_oval(cx - 2.2, cy - 2.2, cx + 2.2, cy + 2.2, fill="#FFF7ED", outline="")
    elif engine_id == "codex":
        canvas.create_polygon(
            _rounded_rect_points(pad + 1, pad + 1, s - pad - 1, s - pad - 1, s * 0.22),
            smooth=True,
            fill=ACCENT_TEAL_BG,
            outline=ACCENT_TEAL,
            width=1.8,
        )
        # 터미널 프롬프트 ">_" 모양
        canvas.create_line(
            s * 0.27, s * 0.34, s * 0.45, s * 0.50, s * 0.27, s * 0.66,
            fill=ACCENT_TEAL, width=2.3, capstyle="round", joinstyle="round",
        )
        canvas.create_line(s * 0.52, s * 0.68, s * 0.74, s * 0.68, fill="#CCFBF1", width=2.2, capstyle="round")
    else:
        cx, cy, rx, ry = s * 0.50, s * 0.50, s * 0.43, s * 0.43
        pts = [
            cx, cy - ry,
            cx + rx * 0.87, cy - ry * 0.50,
            cx + rx * 0.87, cy + ry * 0.50,
            cx, cy + ry,
            cx - rx * 0.87, cy + ry * 0.50,
            cx - rx * 0.87, cy - ry * 0.50,
        ]
        canvas.create_polygon(pts, fill=ACCENT_VIOLET_BG, outline=ACCENT_VIOLET, width=1.8)
        canvas.create_oval(s * 0.30, s * 0.27, s * 0.68, s * 0.65, outline="#DDD6FE", width=2.1)
        canvas.create_line(s * 0.56, s * 0.55, s * 0.73, s * 0.74, fill=ACCENT_VIOLET, width=2.4, capstyle="round")


class EngineColumn(tk.Frame):
    """엔진별 1열 컨테이너: 아이콘+이름 헤더 + 독립 스크롤 카드 영역."""

    def __init__(
        self,
        master: tk.Widget,
        engine_id: str,
        title: str,
        subtitle: str,
        accent: str,
        accent_bg: str,
        on_resume: Optional[Callable[[lp.RunEntry], None]] = None,
    ) -> None:
        # width/height=1 + pack_propagate(False): 내용 길이가 열 요청 폭에 영향을 주지 않게 해서
        # grid uniform 열이 창 폭과 상관없이 항상 같은 너비로 나뉘게 한다.
        super().__init__(
            master,
            bg=PANEL_BG,
            highlightbackground=CARD_BORDER,
            highlightthickness=1,
            width=1,
            height=1,
        )
        self.pack_propagate(False)
        self.engine_id = engine_id
        self.title_text = title
        self.accent = accent
        self.accent_bg = accent_bg
        self._on_resume = on_resume
        self.cards: Dict[str, WatcherCard] = {}
        self._last_header_sig: Optional[Tuple[str, str, str]] = None

        tk.Frame(self, bg=accent, height=2).pack(fill="x")

        header = tk.Frame(self, bg=CARD_BG, padx=10, pady=7)
        header.pack(fill="x")
        self.header = header

        self.icon_canvas = tk.Canvas(header, width=28, height=28, bg=CARD_BG, highlightthickness=0, bd=0)
        self.icon_canvas.pack(side="left", padx=(0, 8))
        draw_engine_icon(self.icon_canvas, engine_id, size=28)

        title_box = tk.Frame(header, bg=CARD_BG)
        title_box.pack(side="left", fill="x", expand=True)
        self.title_box = title_box

        self.title_lbl = tk.Label(
            title_box,
            text=title,
            bg=CARD_BG,
            fg=TEXT_PRIMARY,
            font=(FONT_FAMILY, 11, "bold"),
            anchor="w",
        )
        self.title_lbl.pack(side="left")

        self.subtitle_lbl: Optional[tk.Label] = None
        if subtitle:
            self.subtitle_lbl = tk.Label(
                title_box,
                text=subtitle,
                bg=CARD_BG,
                fg=TEXT_DIM,
                font=(FONT_FAMILY, 8),
                padx=6,
            )
            self.subtitle_lbl.pack(side="left", pady=(2, 0))

        self.count_lbl = tk.Label(
            header,
            text="● 대기",
            bg="#1E2634",
            fg=TEXT_MUTED,
            font=(FONT_FAMILY, 8, "bold"),
            padx=7,
            pady=2,
        )
        # 좁은 창에서도 상태 배지가 제목에 덮이지 않게 제목 상자보다 먼저 배치한다
        self.count_lbl.pack(side="right", padx=(6, 0), before=title_box)

        # 사용량 줄: 한도/오늘 작업량 요약 + (사용률이 있으면) 막대
        usage = tk.Frame(self, bg=CARD_BG, padx=10)
        usage.pack(fill="x")
        self.usage_frame = usage
        # 머리글 높이 통일: 요약 1줄 + 막대 자리(항상 확보) + 상세 2줄
        self.usage_lbl = FixedLinesLabel(
            usage,
            max_lines=USAGE_HEADLINE_LINES,
            text="사용량 확인 중…",
            bg=CARD_BG,
            fg=TEXT_MUTED,
            font=(FONT_FAMILY, 8, "bold"),
        )
        self.usage_lbl.pack(fill="x")
        self.usage_bar = tk.Canvas(usage, height=4, bg=CARD_BG, highlightthickness=0, bd=0)
        self.usage_bar.pack(fill="x", pady=(2, 2))
        self.usage_detail_lbl = FixedLinesLabel(
            usage,
            max_lines=USAGE_DETAIL_LINES,
            text="",
            bg=CARD_BG,
            fg=TEXT_DIM,
            font=(FONT_FAMILY, 8),
        )
        self.usage_detail_lbl.pack(fill="x", pady=(0, 6))
        self.usage_bar.bind("<Configure>", lambda _e: self._draw_usage_bar())
        usage.bind("<Configure>", self._on_usage_resize)
        self._usage_sig: Optional[Tuple[Any, ...]] = ()
        self._usage_pct: Optional[float] = None
        self._usage_color = accent

        tk.Frame(self, bg=CARD_BORDER, height=1).pack(fill="x")

        body = tk.Frame(self, bg=PANEL_BG)
        body.pack(fill="both", expand=True)

        self.inner = body
        self.summaries = {}
        self.popup = None
        self.selector = None
        body.bind("<Configure>", self._fit_cards)
        self.empty_lbl: Optional[tk.Label] = None

    def _on_usage_resize(self, event: tk.Event) -> None:
        wrap = max(120, event.width - 20)
        self.usage_lbl.set_width(wrap)
        self.usage_detail_lbl.set_width(wrap)

    def _draw_usage_bar(self) -> None:
        c = self.usage_bar
        c.delete("all")
        w = max(1, c.winfo_width())
        h = int(c.cget("height"))
        c.create_rectangle(0, 0, w, h, fill="#243044", outline="")
        if self._usage_pct is None:
            c.create_line(0, h/2, w, h/2, fill=TEXT_DIM, dash=(3, 4))
            return
        fill_w = int(w * max(0.0, min(100.0, self._usage_pct)) / 100.0)
        if fill_w > 0:
            c.create_rectangle(0, 0, fill_w, h, fill=self._usage_color, outline="")

    def update_usage(self, usage: Optional[Any]) -> None:
        sig = usage.signature if usage is not None else None
        if sig == self._usage_sig:
            return
        self._usage_sig = sig
        if usage is None:
            self.usage_lbl.config(fg=TEXT_DIM)
            self.usage_lbl.set_text("한도 정보 없음")
            self.usage_detail_lbl.set_text("")
            self._usage_pct = None
        else:
            level = getattr(usage, "level", "ok")
            fg = {
                "limit": ACCENT_RED,
                "warn": ACCENT_AMBER,
                "idle": TEXT_DIM,
            }.get(level, self.accent)
            self._usage_color = {"limit": ACCENT_RED, "warn": ACCENT_AMBER}.get(level, self.accent)
            self.usage_lbl.config(fg=fg)
            self.usage_lbl.set_text(usage.headline)
            self.usage_detail_lbl.set_text(usage.detail)
            self._usage_pct = 100 if level == "limit" else usage.bar_percent
        # 막대 자리는 모든 열에 항상 두고, 사용률이 없으면 비워 둔다(열 머리글 높이 통일)
        self._draw_usage_bar()

    def _show_card(self, key):
        if self.popup and self.popup.winfo_exists():
            self.popup.destroy()
        self.popup = tk.Toplevel(self)
        self.popup.transient(self.winfo_toplevel())
        self.popup.title(self.title_text + " · " + self.snapshots[key].label)
        self.popup.bind("<Escape>", lambda e: e.widget.winfo_toplevel().destroy())
        self.popup_key = key
        self.detail = WatcherCard(self.popup, self.snapshots[key].label, on_resume=self._on_resume)
        self.detail.pack(fill="both", expand=True)
        self.detail.update_snapshot(self.snapshots[key])
        self.popup.minsize(440, 1)

    def _fit_cards(self, event=None):
        if not self.cards:
            return
        height = self.inner.winfo_height()
        count = len(self.cards)
        slot = height // count
        tiny = slot < max(b.winfo_reqheight() for b in self.summaries.values()) + 2
        if tiny:
            self.selector.place(x=4, y=0, relwidth=1, width=-8, height=height)
        else:
            self.selector.place_forget()
        for idx, (key, card) in enumerate(self.cards.items()):
            button = self.summaries[key]
            snap = self.snapshots[key]
            run = snap.current_run or (snap.pending_runs[0] if snap.pending_runs else snap.latest_run)
            task = " ".join(run.title.split()) if run else ""
            if tiny:
                self.queue_menu.entryconfigure(2 * idx, label=f"{snap.label}  {task}".rstrip())
                self.queue_menu.entryconfigure(2 * idx + 1, state=card.resume_btn["state"],
                                               label=f'{snap.label}  {card.resume_btn["text"]}')
                card.place_forget()
                button.place_forget()
                continue
            compact = slot < card.winfo_reqheight() + 6
            visible, hidden = (button, card) if compact else (card, button)
            hidden.place_forget()
            if compact:
                card.quick.configure(**{k: card.resume_btn[k] for k in ("state", "text", "bg", "fg")})
                action_width = card.quick.winfo_reqwidth()
                card.quick.place(relx=1, rely=.5, anchor="e", x=-5, width=action_width,
                                 height=min(slot - 6, card.quick.winfo_reqheight()))
                width = max(20, self.inner.winfo_width() - 34 - action_width)
                small = self.summary_font.metrics("linespace")
                large = self.task_font.metrics("linespace")
                available = slot - 10
                queue = snap.queue_tag.upper() or snap.label
                status = card.badge_lbl.cget("text")
                heading = task or card.req_lbl.full_text()
                rows = []
                if available < small + large + 4:
                    face = self.task_font if available >= large else self.summary_font
                    rows.append((f"{queue} {snap.state_label} · {heading}", face, TEXT_PRIMARY))
                else:
                    rows.append((f"{snap.label}   {status}   ›", self.summary_font, card.badge_lbl.cget("fg")))
                    remaining = available - small - 4
                    name = fit_text_lines(heading, self.task_font.measure, width,
                                          2 if remaining >= large * 2 + 4 else 1)
                    for line in name.split("\n"):
                        rows.append((line, self.task_font, TEXT_PRIMARY))
                        remaining -= large + 4
                    for label in (card.stage_lbl, card.eta_lbl):
                        value = " ".join(label.full_text().split())
                        if value and remaining >= small:
                            rows.append((value, self.summary_font, TEXT_MUTED))
                            remaining -= small + 4
                total = sum(face.metrics("linespace") + 4 for _, face, _ in rows) - 4
                y = (slot - 2 - total) // 2
                for index, label in enumerate(button.rows):
                    if index >= len(rows):
                        label.place_forget()
                        continue
                    value, face, color = rows[index]
                    h = face.metrics("linespace")
                    label.configure(text=fit_text_lines(value, face.measure, width, 1), font=face, fg=color)
                    label.place(x=10, y=y, width=width, height=h)
                    y += h + 4
            visible.place(x=5, y=idx * slot + 1, relwidth=1, width=-10, height=slot - 2)

    def sync_snapshots(self, snapshots: List[lp.WatcherSnapshot]) -> Dict[str, WatcherCard]:
        self.snapshots = {s.card_key: s for s in snapshots}
        keys = list(self.snapshots)
        if self.popup and self.popup.winfo_exists():
            if self.popup_key in self.snapshots:
                self.detail.update_snapshot(self.snapshots[self.popup_key])
            else:
                self.popup.destroy()
        structure_changed = list(self.cards.keys()) != keys or (not snapshots and self.empty_lbl is None)
        if structure_changed:
            for child in self.inner.winfo_children():
                child.destroy()
            self.cards.clear()
            self.summaries.clear()
            self.empty_lbl = None

            if not snapshots:
                self.empty_lbl = tk.Label(
                    self.inner,
                    text="연결된 큐 없음",
                    bg=PANEL_BG,
                    fg=TEXT_DIM,
                    font=(FONT_FAMILY, 9),
                    pady=24,
                )
                self.empty_lbl.pack(fill="x", padx=10)
            else:
                import tkinter.font as font
                self.summary_font = font.Font(root=self, family=FONT_FAMILY, size=9)
                self.task_font = font.Font(root=self, family=FONT_FAMILY, size=12, weight="bold")
                self.selector = tk.Menubutton(self.inner, text=f"큐 {len(keys)}개 보기 ▾",
                                              bg=CARD_BG, fg=TEXT_PRIMARY)
                self.queue_menu = menu = tk.Menu(self.selector, tearoff=False)
                self.selector.configure(menu=menu)
                for snap in snapshots:
                    card = WatcherCard(self.inner, snap.label, on_resume=self._on_resume)
                    show = lambda k=snap.card_key: self._show_card(k)
                    menu.add_command(label=snap.label, command=show)
                    menu.add_command(label="이어받기", command=card._handle_resume_click)
                    button = tk.Frame(self.inner, bg=CARD_BG, cursor="hand2", takefocus=True,
                                      height=self.summary_font.metrics("linespace") + 8,
                                      highlightthickness=1, highlightbackground=PANEL_BG,
                                      highlightcolor=TEXT_PRIMARY)
                    button.rows = [tk.Label(button, bg=CARD_BG, anchor="w", bd=0, padx=0, pady=0)
                                   for _ in range(5)]
                    for widget in [button, *button.rows]:
                        widget.bind("<ButtonRelease-1>", lambda event, open_card=show: open_card())
                    for key_event in ("<Return>", "<space>"):
                        button.bind(key_event, lambda event, open_card=show: open_card())
                    card.quick = tk.Button(button, command=card._handle_resume_click,
                                           font=self.summary_font, relief="flat", padx=4, pady=2)
                    self.summaries[snap.card_key] = button
                    self.cards[snap.card_key] = card

        self.update_usage(snapshots[0].engine_usage if snapshots else None)

        any_card_changed = structure_changed
        for snap in snapshots:
            if self.cards[snap.card_key].update_snapshot(snap):
                any_card_changed = True

        total = len(snapshots)
        running = sum(1 for s in snapshots if s.running)
        pending = sum(len(s.pending_runs) for s in snapshots)
        paused = sum(1 for s in snapshots if s.paused)
        if total == 0:
            h_sig = ("미설치", "#1E2634", TEXT_DIM)
        elif running > 0:
            txt = f"● 진행 {running}/{total}" if pending == 0 else f"● 진행 {running}/{total} · 대기 {pending}"
            h_sig = (txt, self.accent_bg, self.accent)
        elif pending > 0:
            h_sig = (f"◷ 대기 {pending}건", ACCENT_PURPLE_BG, ACCENT_PURPLE)
        elif paused == total:
            h_sig = (f"⏸ 일시정지 ({total})", ACCENT_AMBER_BG, ACCENT_AMBER)
        else:
            h_sig = (f"● 대기 ({total})", "#1E2634", TEXT_MUTED)

        if h_sig != self._last_header_sig:
            self._last_header_sig = h_sig
            self.count_lbl.config(text=h_sig[0], bg=h_sig[1], fg=h_sig[2])

        if any_card_changed:
            self.inner.after_idle(self._fit_cards)
        return self.cards


class DetailContentFrame(tk.Frame):
    """상세 요약 본문 공용 프레임 (내용 불변 시 재렌더링 생략 + 원본 출력 지연 로드)."""

    def __init__(
        self,
        master: tk.Widget,
        show_raw_var: tk.BooleanVar,
        on_resume: Callable[[lp.RunEntry], None],
        on_close: Callable[[], None],
        on_popout: Optional[Callable[[lp.RunEntry], None]] = None,
        on_toggle_raw: Optional[Callable[[], None]] = None,
        border_color: str = CARD_BORDER,
    ) -> None:
        super().__init__(
            master,
            bg=CARD_BG,
            highlightbackground=border_color,
            highlightthickness=1,
            padx=16,
            pady=12,
        )
        self._show_raw_var = show_raw_var
        self._on_resume = on_resume
        self._on_close = on_close
        self._on_popout = on_popout
        self._on_toggle_raw = on_toggle_raw
        self._current_run: Optional[lp.RunEntry] = None
        self._last_now: datetime = datetime.now()
        self._last_run_key: Optional[str] = None
        self._last_body_text: Optional[str] = None

        head = tk.Frame(self, bg=CARD_BG)
        head.pack(fill="x", pady=(0, 8))

        self.title_lbl = tk.Label(
            head,
            text="",
            bg=CARD_BG,
            fg=TEXT_PRIMARY,
            font=(FONT_FAMILY, 11, "bold"),
            anchor="w",
            justify="left",
            wraplength=460,
        )
        self.title_lbl.pack(side="left", fill="x", expand=True)

        tk.Button(
            head,
            text="✕ 닫기",
            command=self._on_close,
            bg=BTN_BG,
            fg=TEXT_MUTED,
            activebackground=BTN_ACTIVE,
            activeforeground=TEXT_PRIMARY,
            relief="flat",
            padx=10,
            pady=4,
            font=(FONT_FAMILY, 9),
            cursor="hand2",
        ).pack(side="right", padx=(6, 0))

        if on_popout is not None:
            tk.Button(
                head,
                text="↗ 새 창",
                command=self._handle_popout,
                bg=BTN_BG,
                fg=TEXT_PRIMARY,
                activebackground=BTN_ACTIVE,
                activeforeground=TEXT_PRIMARY,
                relief="flat",
                padx=10,
                pady=4,
                font=(FONT_FAMILY, 9),
                cursor="hand2",
            ).pack(side="right", padx=(6, 0))

        self.resume_btn = tk.Button(
            head,
            text="▶ 세션 이어받기",
            command=self._handle_resume,
            bg=BTN_BG,
            fg=TEXT_DIM,
            activebackground=BTN_ACTIVE,
            activeforeground=TEXT_PRIMARY,
            disabledforeground=TEXT_DIM,
            relief="flat",
            padx=12,
            pady=4,
            font=(FONT_FAMILY, 9, "bold"),
            cursor="hand2",
            state="disabled",
        )
        self.resume_btn.pack(side="right", padx=(10, 0))

        tk.Checkbutton(
            head,
            text="원본 출력 함께 보기",
            variable=self._show_raw_var,
            command=self._handle_raw_toggle,
            bg=CARD_BG,
            fg=TEXT_MUTED,
            selectcolor=PANEL_BG,
            activebackground=CARD_BG,
            activeforeground=TEXT_PRIMARY,
            font=(FONT_FAMILY, 8),
            cursor="hand2",
        ).pack(side="right")

        self.conflict_lbl = tk.Label(
            self,
            text="⚠ 현재 실행 중인 작업입니다. 같은 세션을 두 곳에서 동시에 이어받으면 작업 내용이나 파일 수정이 꼬일 수 있습니다.",
            bg=ACCENT_AMBER_BG,
            fg=ACCENT_AMBER,
            font=(FONT_FAMILY, 9, "bold"),
            anchor="w",
            padx=10,
            pady=5,
        )

        self.meta_lbl = tk.Label(
            self,
            text="",
            bg=CARD_BG,
            fg=TEXT_MUTED,
            font=(FONT_FAMILY, 9),
            anchor="w",
            justify="left",
            wraplength=720,
        )
        self.meta_lbl.pack(fill="x", pady=(0, 8))

        text_box_wrap = tk.Frame(self, bg=PANEL_BG)
        text_box_wrap.pack(fill="both", expand=True)

        self.detail_text = tk.Text(
            text_box_wrap,
            bg=PANEL_BG,
            fg=TEXT_PRIMARY,
            insertbackground=TEXT_PRIMARY,
            relief="flat",
            wrap="word",
            font=(FONT_FAMILY, 9),
            padx=12,
            pady=10,
            state="disabled",
        )
        self.detail_text.pack(side="left", fill="both", expand=True)

        self.bind("<Configure>", self._on_resize)

    def _on_resize(self, event: tk.Event) -> None:
        w = max(300, event.width - 40)
        self.meta_lbl.config(wraplength=w)
        self.title_lbl.config(wraplength=max(220, w - 340))

    def _handle_resume(self) -> None:
        if self._current_run and self._current_run.can_resume:
            self._on_resume(self._current_run)

    def _handle_popout(self) -> None:
        if self._current_run and self._on_popout:
            self._on_popout(self._current_run)

    def _handle_raw_toggle(self) -> None:
        if self._on_toggle_raw:
            self._on_toggle_raw()
        self._last_body_text = None
        if self._current_run is not None:
            self.update_run(self._current_run, self._last_now, self._last_run_key)

    def update_run(self, run: lp.RunEntry, now: datetime, run_key: Optional[str] = None) -> None:
        same_run = run_key is not None and run_key == self._last_run_key
        prev_yview = self.detail_text.yview()[0] if same_run else 0.0

        self._current_run = run
        self._last_now = now
        self._last_run_key = run_key

        st_key = "대기작업" if run.status == "대기" else run.status
        st_lbl, _, _ = status_style(st_key)
        self.title_lbl.config(text=f"[{run.watcher_label}] {run.title}")

        if run.can_resume:
            if run.status == "진행중":
                self.resume_btn.config(
                    state="normal",
                    text="⚠ 세션 이어받기 (충돌 주의)",
                    bg=ACCENT_AMBER_BG,
                    fg=ACCENT_AMBER,
                    activebackground="#4A3510",
                    activeforeground=ACCENT_AMBER,
                )
            else:
                self.resume_btn.config(
                    state="normal",
                    text="▶ 세션 이어받기",
                    bg=ACCENT_BLUE_BG,
                    fg=ACCENT_BLUE,
                    activebackground="#173D59",
                    activeforeground=TEXT_PRIMARY,
                )
        else:
            self.resume_btn.config(state="disabled", text="세션 없음", bg=BTN_BG, fg=TEXT_DIM)

        if run.status == "진행중":
            if not self.conflict_lbl.winfo_ismapped():
                self.conflict_lbl.pack(fill="x", pady=(0, 8), before=self.meta_lbl)
        else:
            if self.conflict_lbl.winfo_ismapped():
                self.conflict_lbl.pack_forget()

        start_s = run.start_time.strftime("%Y-%m-%d %H:%M:%S") if run.start_time else "-"
        if run.status == "대기":
            time_meta = f"접수: {start_s}"
        else:
            end_s = run.end_time.strftime("%H:%M:%S") if run.end_time else "진행 중"
            time_meta = f"시각: {start_s} ~ {end_s}"
        sender_s = f"요청자: {run.sender}" if run.sender else ""
        session_s = ""
        if run.can_resume:
            session_s = f"세션: {run.session_id[:8]}…" if run.session_id else "세션: 선택 화면"
        meta_parts = [p for p in [f"상태: {st_lbl}", f"단계: {run.stage}", sender_s, session_s, time_meta] if p]
        self.meta_lbl.config(text="  |  ".join(meta_parts))

        body_lines: List[str] = []
        if run.status == "진행중":
            body_lines.append("예상 처리 시간 (예상값):")
            body_lines.append(f"• 시작 시각: {start_s}")
            if run.elapsed_sec is not None:
                body_lines.append(f"• 지금까지 걸린 시간: {lp.format_duration_ko(run.elapsed_sec, approx=False)}")
            if run.est_avg_min is not None and run.est_sample_count > 0:
                avg_s = lp.format_avg_min_ko(run.est_avg_min)
                if run.est_overrun_sec is not None:
                    over_s = lp.format_duration_ko(run.est_overrun_sec, approx=True)
                    body_lines.append(f"• 예상 완료: 평균 소요 시간 초과 (+{over_s}, 곧 완료 예상)")
                elif run.est_end_time and run.est_remaining_sec is not None:
                    rem_s = lp.format_duration_ko(run.est_remaining_sec, approx=True)
                    body_lines.append(f"• 예상 완료 시각: ~{lp.format_hhmm(run.est_end_time, now)} ({rem_s} 남음)")
                body_lines.append(f"• 계산 기준: 과거 완료 평균 {avg_s} ({run.est_scope_label}, 표본 {run.est_sample_count}건)")
            else:
                body_lines.append("• 예상 완료 시각: 완료 표본이 없어 예상하기 어렵습니다.")
            body_lines.append("")
        elif run.status == "대기":
            body_lines.append("예상 처리 시간 (예상값):")
            body_lines.append(f"• 큐 안 대기 순번: {run.watcher_label} 대기 #{run.queue_position or 1}")
            if run.est_avg_min is not None and run.est_sample_count > 0 and run.est_start_time and run.est_end_time:
                avg_s = lp.format_avg_min_ko(run.est_avg_min)
                body_lines.append(f"• 예상 시작 시각: ~{lp.format_hhmm(run.est_start_time, now)}")
                body_lines.append(f"• 예상 완료 시각: ~{lp.format_hhmm(run.est_end_time, now)} (예상 소요 약 {avg_s})")
                body_lines.append(f"• 계산 기준: 과거 완료 평균 {avg_s} ({run.est_scope_label}, 표본 {run.est_sample_count}건)")
            else:
                body_lines.append("• 예상 시작·완료 시각: 완료 표본이 없어 예상하기 어렵습니다.")
            body_lines.append("")

        if run.detail_lines:
            body_lines.append("핵심 요약:")
            for line in run.detail_lines:
                body_lines.append(f"• {line}")
        else:
            body_lines.append(run.summary)

        if self._show_raw_var.get():
            raw_text = lp.load_run_raw_output(run).strip()
            body_lines.append("")
            body_lines.append("──────── 원본 출력 ────────")
            body_lines.append(raw_text if raw_text else "(원본 출력 없음)")

        rendered = "\n".join(body_lines)
        if same_run and rendered == self._last_body_text:
            return
        self._last_body_text = rendered

        self.detail_text.config(state="normal")
        self.detail_text.delete("1.0", "end")
        self.detail_text.insert("1.0", rendered)
        self.detail_text.config(state="disabled")
        if same_run and prev_yview > 0:
            self.detail_text.yview_moveto(prev_yview)


class DetailOverlay(tk.Frame):
    """메인 창 내부에 중앙 오버레이로 띄우는 상세 팝업."""

    def __init__(
        self,
        master: tk.Tk,
        show_raw_var: tk.BooleanVar,
        on_resume: Callable[[lp.RunEntry], None],
        on_popout: Callable[[lp.RunEntry], None],
        on_close: Callable[[], None],
        on_toggle_raw: Optional[Callable[[], None]] = None,
    ) -> None:
        super().__init__(master, bg="#0B0F17")
        self._on_close = on_close
        self._visible = False
        self.bind("<Button-1>", self._on_backdrop_click)

        self.card = DetailContentFrame(
            self,
            show_raw_var=show_raw_var,
            on_resume=on_resume,
            on_close=self.hide,
            on_popout=on_popout,
            on_toggle_raw=on_toggle_raw,
            border_color=ACCENT_BLUE,
        )
        self.card.place(relx=0.5, rely=0.5, anchor="center", relwidth=0.74, relheight=0.68)

    def _on_backdrop_click(self, event: tk.Event) -> None:
        if event.widget is self:
            self.hide()

    def is_open(self) -> bool:
        return self._visible

    def show_run(self, run: lp.RunEntry, now: datetime, run_key: Optional[str] = None) -> None:
        self.card.update_run(run, now, run_key)
        if not self._visible:
            self.place(relx=0, rely=0, relwidth=1, relheight=1)
            self.lift()
            self._visible = True

    def update_run(self, run: lp.RunEntry, now: datetime, run_key: Optional[str] = None) -> None:
        if self._visible:
            self.card.update_run(run, now, run_key)

    def hide(self) -> None:
        if self._visible:
            self.place_forget()
            self._visible = False
            self._on_close()


class DetailPopup(tk.Toplevel):
    """'새 창' 버튼을 눌렀을 때 독립 창으로 띄우는 상세 정보 팝업."""

    def __init__(
        self,
        master: tk.Tk,
        show_raw_var: tk.BooleanVar,
        on_resume: Callable[[lp.RunEntry], None],
        on_close: Callable[[], None],
        on_toggle_raw: Optional[Callable[[], None]] = None,
    ) -> None:
        super().__init__(master)
        self.title("작업 상세 정보")
        self.configure(bg=BG)
        self.minsize(560, 360)
        self.transient(master)
        self._on_close = on_close

        w, h = 800, 540
        try:
            mx = master.winfo_rootx()
            my = master.winfo_rooty()
            mw = max(master.winfo_width(), 900)
            mh = max(master.winfo_height(), 600)
            px = mx + (mw - w) // 2
            py = my + (mh - h) // 2
            self.geometry(f"{w}x{h}+{max(40, px)}+{max(40, py)}")
        except tk.TclError:
            self.geometry(f"{w}x{h}")

        self.content = DetailContentFrame(
            self,
            show_raw_var=show_raw_var,
            on_resume=on_resume,
            on_close=self._handle_close,
            on_popout=None,
            on_toggle_raw=on_toggle_raw,
            border_color=CARD_BORDER,
        )
        self.content.pack(fill="both", expand=True, padx=12, pady=12)

        self.bind("<Escape>", lambda _e: self._handle_close())
        self.protocol("WM_DELETE_WINDOW", self._handle_close)

    def _handle_close(self) -> None:
        self._on_close()
        self.destroy()

    def update_run(self, run: lp.RunEntry, now: datetime, run_key: Optional[str] = None) -> None:
        self.title(f"작업 상세 — [{run.watcher_label}] {run.title}")
        self.content.update_run(run, now, run_key)


class UpdateProgressDialog(tk.Toplevel):
    """앱 내 업데이트 다운로드·SHA-256 검증·교체 진행 창."""

    def __init__(self, master: tk.Tk, target_version: str) -> None:
        super().__init__(master)
        self.title(f"업데이트 진행 중 (v{target_version})")
        self.configure(bg=BG)
        self.resizable(False, False)
        self.transient(master)
        self.grab_set()
        self._can_close = False

        w, h = 460, 200
        try:
            mx, my = master.winfo_rootx(), master.winfo_rooty()
            mw, mh = max(master.winfo_width(), 600), max(master.winfo_height(), 400)
            self.geometry(f"{w}x{h}+{max(40, mx + (mw - w)//2)}+{max(40, my + (mh - h)//2)}")
        except tk.TclError:
            self.geometry(f"{w}x{h}")

        wrap = tk.Frame(self, bg=CARD_BG, highlightbackground=CARD_BORDER, highlightthickness=1, padx=18, pady=16)
        wrap.pack(fill="both", expand=True, padx=10, pady=10)

        self.title_lbl = tk.Label(
            wrap,
            text=f"{APP_DISPLAY_NAME} v{target_version} 업데이트",
            bg=CARD_BG,
            fg=TEXT_PRIMARY,
            font=(FONT_FAMILY, 11, "bold"),
            anchor="w",
        )
        self.title_lbl.pack(fill="x", pady=(0, 8))

        self.msg_lbl = tk.Label(
            wrap,
            text="업데이트를 준비하고 있습니다...",
            bg=CARD_BG,
            fg=TEXT_MUTED,
            font=(FONT_FAMILY, 9),
            anchor="w",
            justify="left",
            wraplength=400,
        )
        self.msg_lbl.pack(fill="x", pady=(0, 10))

        self.pbar = ttk.Progressbar(wrap, orient="horizontal", mode="determinate", maximum=100)
        self.pbar.pack(fill="x", pady=(0, 10))

        self.sub_lbl = tk.Label(
            wrap,
            text="SHA-256 무결성 검증 후 config.json·data/를 보존하며 교체합니다.",
            bg=CARD_BG,
            fg=TEXT_DIM,
            font=(FONT_FAMILY, 8),
            anchor="w",
            justify="left",
            wraplength=400,
        )
        self.sub_lbl.pack(fill="x", pady=(0, 8))

        self.close_btn = tk.Button(
            wrap,
            text="닫기",
            command=self._handle_close,
            bg=BTN_BG,
            fg=TEXT_PRIMARY,
            activebackground=BTN_ACTIVE,
            activeforeground=TEXT_PRIMARY,
            relief="flat",
            padx=12,
            pady=4,
            font=(FONT_FAMILY, 9),
            state="disabled",
        )
        self.close_btn.pack(side="right")

        self.protocol("WM_DELETE_WINDOW", self._handle_close)

    def _handle_close(self) -> None:
        if self._can_close:
            try:
                self.grab_release()
            except tk.TclError:
                pass
            self.destroy()

    def set_progress(self, state: Dict[str, Any]) -> None:
        pct = int(state.get("percent") or 0)
        msg = str(state.get("message") or "")
        self.pbar["value"] = max(0, min(100, pct))
        self.msg_lbl.config(text=msg)
        if state.get("stage") == "error":
            self._can_close = True
            self.msg_lbl.config(fg=ACCENT_RED)
            guide = str(state.get("recoveryGuide") or "")
            if guide:
                self.sub_lbl.config(text=guide, fg=TEXT_MUTED)
            self.close_btn.config(state="normal")


class WatcherViewerApp:
    def __init__(self, root: tk.Tk, check_only: bool = False) -> None:
        self.root = root
        self._check_only = check_only
        self._closing = False
        self._is_hidden_or_minimized = False

        self.app_dir = cfg_mod.APP_DIR
        self.data_dir = cfg_mod.get_data_dir(self.app_dir)
        self.config_path = cfg_mod.get_config_path(self.app_dir)
        self.config = cfg_mod.load_config(self.config_path)
        self.history_limit = int(self.config.get("historyLimit") or cfg_mod.DEFAULT_HISTORY_LIMIT)

        ui_cfg = self.config.get("ui") or {}
        self.root.title(f"{APP_DISPLAY_NAME} v{APP_VERSION} (agy · claude-code · codex · qwen)")
        self.root.geometry(str(ui_cfg.get("geometry") or "1560x900"))
        self.root.minsize(980, 680)
        self.root.configure(bg=BG)

        self.filter_mode = tk.StringVar(value=str(ui_cfg.get("filterMode") or "all"))
        self.queue_filter_mode = tk.StringVar(value=str(ui_cfg.get("queueFilterMode") or "all"))
        self.topmost_var = tk.BooleanVar(value=bool(ui_cfg.get("topmost", False)))
        self.show_raw_var = tk.BooleanVar(value=bool(ui_cfg.get("showRaw", False)))
        self._saved_sash_y = int(ui_cfg.get("sashY") or 530)

        self.engine_columns: Dict[str, EngineColumn] = {}
        self.cards: Dict[str, WatcherCard] = {}
        self.snapshots: List[lp.WatcherSnapshot] = []
        self.runs: List[lp.RunEntry] = []
        self.filtered_runs: List[lp.RunEntry] = []
        self._tree_row_cache: Dict[str, Tuple[Tuple[str, ...], Tuple[str, ...]]] = {}
        self._tree_order: List[str] = []
        self._key_to_run: Dict[str, lp.RunEntry] = {}

        self.selected_key: Optional[str] = None
        self.user_pinned = False
        self.resume_col_id = "#9"
        self.last_refresh_now = datetime.now()
        self._current_poll_ms = POLL_IDLE_MS

        # 비동기 스캔·병합 상태
        self._scan_lock = threading.Lock()
        self._scan_in_flight = False
        self._scan_pending_manual = False
        self._scan_pending_force_inbox = False
        self._pending_result: Optional[
            Tuple[datetime, List[lp.WatcherSnapshot], List[lp.RunEntry], Optional[Exception], bool]
        ] = None

        self._manual_refreshing = False
        self._manual_refresh_started = 0.0
        self._tick_after_id: Optional[str] = None
        self._delivery_after_id: Optional[str] = None
        self._btn_reset_after_id: Optional[str] = None
        self._feedback_after_id: Optional[str] = None
        self._last_feedback_mode = "idle"
        self._last_eta_bar_text = ""
        self._last_live_sig: Optional[Tuple[str, str]] = None

        self.refresh_btn: Optional[InteractiveRefreshButton] = None
        self.refresh_progress: Optional[RefreshProgressBar] = None
        self.refresh_feedback_lbl: Optional[tk.Label] = None
        self.update_btn: Optional[tk.Button] = None
        self.update_banner: Optional[tk.Frame] = None
        self.update_banner_lbl: Optional[tk.Label] = None
        self.update_apply_btn: Optional[tk.Button] = None
        self.update_open_btn: Optional[tk.Button] = None
        self.latest_update_info: Optional[Dict[str, Any]] = None
        self._update_checking = False
        self._update_applying = False
        self._update_dialog: Optional[UpdateProgressDialog] = None

        self.detail_overlay: Optional[DetailOverlay] = None
        self.overlay_run_key: Optional[str] = None
        self.detail_popup: Optional[DetailPopup] = None
        self.popup_run_key: Optional[str] = None
        self.paned: Optional[tk.PanedWindow] = None

        self._configure_styles()
        self._build_ui()
        if self.topmost_var.get():
            self.root.attributes("-topmost", True)

        self.root.protocol("WM_DELETE_WINDOW", self._on_close_window)
        self.root.bind("<Unmap>", self._on_window_unmap)
        self.root.bind("<Map>", self._on_window_map)

        if check_only:
            self._refresh_sync_once()
        else:
            self._consume_post_update_result()
            self._request_async_scan(manual=False, force_inbox=True)
            self.root.after(1500, self._check_update_on_startup)

    def _configure_styles(self) -> None:
        style = ttk.Style()
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass

        style.configure(
            "Dark.Treeview",
            background=PANEL_BG,
            foreground=TEXT_PRIMARY,
            fieldbackground=PANEL_BG,
            borderwidth=0,
            rowheight=30,
            font=(FONT_FAMILY, 9),
        )
        style.configure(
            "Dark.Treeview.Heading",
            background=CARD_BG,
            foreground=TEXT_MUTED,
            borderwidth=0,
            relief="flat",
            font=(FONT_FAMILY, 9, "bold"),
            padding=(8, 6),
        )
        style.map(
            "Dark.Treeview",
            background=[("selected", "#24354F")],
            foreground=[("selected", "#FFFFFF")],
        )
        style.configure(
            "Dark.Vertical.TScrollbar",
            background=CARD_BG,
            troughcolor=PANEL_BG,
            borderwidth=0,
            arrowcolor=TEXT_MUTED,
        )

    def _build_ui(self) -> None:
        # 1. 상단 헤더
        header = tk.Frame(self.root, bg=BG, padx=18, pady=10)
        header.pack(fill="x")

        left_h = tk.Frame(header, bg=BG)
        left_h.pack(side="left")

        tk.Label(
            left_h,
            text=APP_DISPLAY_NAME,
            bg=BG,
            fg=TEXT_PRIMARY,
            font=(FONT_FAMILY, 15, "bold"),
        ).pack(side="left")

        tk.Label(
            left_h,
            text=f"v{APP_VERSION}",
            bg="#1E2634",
            fg=TEXT_MUTED,
            font=(FONT_FAMILY, 8, "bold"),
            padx=6,
            pady=2,
        ).pack(side="left", padx=(8, 0), pady=(3, 0))

        self.live_lbl = tk.Label(
            left_h,
            text="● 실시간 감시 준비 중...",
            bg=BG,
            fg=ACCENT_GREEN,
            font=(FONT_FAMILY, 9),
            padx=10,
        )
        self.live_lbl.pack(side="left", pady=(3, 0))

        right_h = tk.Frame(header, bg=BG)
        right_h.pack(side="right")

        self.refresh_feedback_lbl = tk.Label(
            right_h,
            text="",
            bg=BG,
            fg=ACCENT_GREEN,
            font=(FONT_FAMILY, 9),
            padx=8,
            pady=2,
        )
        self.refresh_feedback_lbl.pack(side="left", padx=(0, 8))

        self.updated_lbl = tk.Label(
            right_h,
            text="마지막 갱신: -",
            bg=BG,
            fg=TEXT_DIM,
            font=(FONT_FAMILY, 9),
        )
        self.updated_lbl.pack(side="left", padx=(0, 10))

        tk.Checkbutton(
            right_h,
            text="항상 위",
            variable=self.topmost_var,
            command=self._toggle_topmost,
            bg=BG,
            fg=TEXT_MUTED,
            selectcolor=CARD_BG,
            activebackground=BG,
            activeforeground=TEXT_PRIMARY,
            font=(FONT_FAMILY, 9),
            cursor="hand2",
        ).pack(side="left", padx=(0, 8))

        self.update_btn = tk.Button(
            right_h,
            text="업데이트 확인",
            command=lambda: self.trigger_update_check(manual=True),
            bg=BTN_BG,
            fg=TEXT_MUTED,
            activebackground=BTN_ACTIVE,
            activeforeground=TEXT_PRIMARY,
            relief="flat",
            padx=10,
            pady=4,
            font=(FONT_FAMILY, 9),
            cursor="hand2",
        )
        self.update_btn.pack(side="left", padx=(0, 8))

        self.refresh_btn = InteractiveRefreshButton(right_h, command=self.trigger_manual_refresh)
        self.refresh_btn.pack(side="left")

        # 1-B. 새로고침 진행 바
        self.refresh_progress = RefreshProgressBar(self.root, height=3)
        self.refresh_progress.pack(fill="x", padx=18, pady=(0, 4))

        # 1-C. 업데이트 알림 배너 (필요 시 표시)
        self.update_banner = tk.Frame(
            self.root,
            bg=ACCENT_BLUE_BG,
            highlightbackground=ACCENT_BLUE,
            highlightthickness=1,
            padx=12,
            pady=6,
        )
        self.update_banner_lbl = tk.Label(
            self.update_banner,
            text="",
            bg=ACCENT_BLUE_BG,
            fg=TEXT_PRIMARY,
            font=(FONT_FAMILY, 9),
            anchor="w",
        )
        self.update_banner_lbl.pack(side="left", fill="x", expand=True)

        tk.Button(
            self.update_banner,
            text="닫기",
            command=self._hide_update_banner,
            bg=BTN_BG,
            fg=TEXT_MUTED,
            activebackground=BTN_ACTIVE,
            activeforeground=TEXT_PRIMARY,
            relief="flat",
            padx=8,
            pady=2,
            font=(FONT_FAMILY, 8),
            cursor="hand2",
        ).pack(side="right", padx=(6, 0))

        self.update_open_btn = tk.Button(
            self.update_banner,
            text="릴리스 보기",
            command=self._open_release_page,
            bg=BTN_BG,
            fg=TEXT_PRIMARY,
            activebackground=BTN_ACTIVE,
            activeforeground=TEXT_PRIMARY,
            relief="flat",
            padx=10,
            pady=2,
            font=(FONT_FAMILY, 8),
            cursor="hand2",
        )
        self.update_open_btn.pack(side="right", padx=(6, 0))

        self.update_apply_btn = tk.Button(
            self.update_banner,
            text="지금 업데이트",
            command=self._start_in_app_update,
            bg=ACCENT_BLUE,
            fg="#0B1220",
            activebackground="#7DD3FC",
            activeforeground="#0B1220",
            relief="flat",
            padx=12,
            pady=2,
            font=(FONT_FAMILY, 8, "bold"),
            cursor="hand2",
        )
        self.update_apply_btn.pack(side="right", padx=(6, 0))

        # 2. 엔진별 평균 소요 시간 기준 바
        self.eta_bar = tk.Frame(
            self.root,
            bg=CARD_BG,
            highlightbackground=CARD_BORDER,
            highlightthickness=1,
            padx=12,
            pady=5,
        )
        self.eta_bar.pack(fill="x", padx=18, pady=(0, 8))
        self.eta_bar_lbl = tk.Label(
            self.eta_bar,
            text="예상 처리 시간 기준(완료 평균): 계산 중...",
            bg=CARD_BG,
            fg=TEXT_MUTED,
            font=(FONT_FAMILY, 8),
            anchor="w",
        )
        self.eta_bar_lbl.pack(fill="x")

        # 3. 메인 세로 분할 영역
        paned = tk.PanedWindow(self.root, orient="vertical", bg=BG, sashwidth=6, sashrelief="flat", bd=0)
        paned.pack(fill="both", expand=True, padx=18, pady=(0, 16))
        self.paned = paned

        # 3-A. 상단 3열 엔진 카드 보드
        self.cards_frame = tk.Frame(paned, bg=BG)
        self.cards_frame.grid_rowconfigure(0, weight=1)
        for col_idx, col_spec in enumerate(ENGINE_COLUMNS):
            self.cards_frame.grid_columnconfigure(col_idx, weight=1, uniform="engine_cols")
            col_widget = EngineColumn(
                self.cards_frame,
                engine_id=col_spec["id"],
                title=col_spec["title"],
                subtitle=col_spec["subtitle"],
                accent=col_spec["accent"],
                accent_bg=col_spec["accent_bg"],
                on_resume=self._request_resume,
            )
            col_padx = (0, 6) if col_idx == 0 else ((6, 0) if col_idx == len(ENGINE_COLUMNS) - 1 else (3, 3))
            col_widget.grid(row=0, column=col_idx, sticky="nsew", padx=col_padx)
            self.engine_columns[col_spec["id"]] = col_widget


        # 3-B. 하단 작업 내역
        history_wrap = tk.Frame(paned, bg=BG)
        filter_bar = tk.Frame(history_wrap, bg=BG)
        filter_bar.pack(fill="x", pady=(4, 6))

        tk.Label(
            filter_bar,
            text="작업 내역",
            bg=BG,
            fg=TEXT_PRIMARY,
            font=(FONT_FAMILY, 11, "bold"),
        ).pack(side="left", padx=(0, 14))

        self.filter_buttons: Dict[str, tk.Button] = {}
        for key, label in [
            ("all", "전체"),
            ("agy", "agy"),
            ("claude-code", "클로드 코드"),
            ("codex", "Codex"),
            ("qwen", "Qwen 로컬"),
            ("attention", "진행·대기·확인·실패"),
        ]:
            btn = tk.Button(
                filter_bar,
                text=label,
                command=lambda k=key: self._set_filter(k),
                bg=BTN_BG,
                fg=TEXT_MUTED,
                activebackground=BTN_ACTIVE,
                activeforeground=TEXT_PRIMARY,
                relief="flat",
                padx=10,
                pady=3,
                font=(FONT_FAMILY, 9),
                cursor="hand2",
            )
            btn.pack(side="left", padx=(0, 6))
            self.filter_buttons[key] = btn

        tk.Label(filter_bar, text="|", bg=BG, fg=CARD_BORDER, font=(FONT_FAMILY, 10), padx=6).pack(side="left")

        self.queue_filter_buttons: Dict[str, tk.Button] = {}
        for q_key, q_label in [
            ("all", "전체 큐"),
            ("q1", "Q1"),
            ("q2", "Q2"),
            ("q3", "Q3"),
            ("legacy", "이전"),
        ]:
            btn = tk.Button(
                filter_bar,
                text=q_label,
                command=lambda k=q_key: self._set_queue_filter(k),
                bg=BTN_BG,
                fg=TEXT_MUTED,
                activebackground=BTN_ACTIVE,
                activeforeground=TEXT_PRIMARY,
                relief="flat",
                padx=9,
                pady=3,
                font=(FONT_FAMILY, 9),
                cursor="hand2",
            )
            btn.pack(side="left", padx=(0, 6))
            self.queue_filter_buttons[q_key] = btn

        self._style_filter_buttons()

        self.table_hint_lbl = tk.Label(
            filter_bar,
            text=f"항목 클릭 시 상세 팝업 · 최근 최대 {self.history_limit}건 표시",
            bg=BG,
            fg=TEXT_DIM,
            font=(FONT_FAMILY, 8),
        )
        self.table_hint_lbl.pack(side="right")

        table_wrap = tk.Frame(history_wrap, bg=PANEL_BG, highlightbackground=CARD_BORDER, highlightthickness=1)
        table_wrap.pack(fill="both", expand=True)
        cols = ("time", "watcher", "queue", "status", "title", "stage", "eta", "summary", "resume")
        self.resume_col_id = f"#{cols.index('resume') + 1}"
        self.tree = ttk.Treeview(
            table_wrap,
            columns=cols,
            show="headings",
            style="Dark.Treeview",
            selectmode="browse",
        )
        self.tree.heading("time", text="시각")
        self.tree.heading("watcher", text="담당")
        self.tree.heading("queue", text="큐")
        self.tree.heading("status", text="상태")
        self.tree.heading("title", text="요청 내용")
        self.tree.heading("stage", text="단계")
        self.tree.heading("eta", text="예상 / 소요")
        self.tree.heading("summary", text="한 줄 요약")
        self.tree.heading("resume", text="세션 이어받기")

        self.tree.column("time", width=88, minwidth=78, anchor="center", stretch=False)
        self.tree.column("watcher", width=80, minwidth=70, anchor="center", stretch=False)
        self.tree.column("queue", width=46, minwidth=42, anchor="center", stretch=False)
        self.tree.column("status", width=84, minwidth=74, anchor="center", stretch=False)
        self.tree.column("title", width=195, minwidth=130, anchor="w")
        self.tree.column("stage", width=150, minwidth=110, anchor="w")
        self.tree.column("eta", width=195, minwidth=145, anchor="w")
        self.tree.column("summary", width=240, minwidth=150, anchor="w")
        self.tree.column("resume", width=136, minwidth=124, anchor="center", stretch=False)

        self.tree.tag_configure("진행중", foreground=ACCENT_BLUE, background=ACCENT_BLUE_BG)
        self.tree.tag_configure("대기", foreground=ACCENT_PURPLE, background=ACCENT_PURPLE_BG)
        self.tree.tag_configure("완료", foreground=ACCENT_GREEN)
        self.tree.tag_configure("확인필요", foreground=ACCENT_AMBER)
        self.tree.tag_configure("실패", foreground=ACCENT_RED)
        self.tree.tag_configure("정리됨", foreground=TEXT_MUTED)
        self.tree.tag_configure("제외", foreground=TEXT_MUTED)
        self.tree.tag_configure("안내", foreground=TEXT_MUTED)

        self.tree.pack(side="left", fill="both", expand=True)
        self.tree.bind("<<TreeviewSelect>>", self._on_select_row)
        self.tree.bind("<Button-1>", self._on_tree_click)
        self.tree.bind("<Return>", self._on_tree_return)
        self.tree.bind("<Motion>", self._on_tree_motion)

        paned.add(self.cards_frame, minsize=260, height=self._saved_sash_y, stretch="never")
        paned.add(history_wrap, minsize=180, stretch="always")

        self.detail_overlay = DetailOverlay(
            self.root,
            show_raw_var=self.show_raw_var,
            on_resume=self._request_resume,
            on_popout=self._popout_detail_window,
            on_close=self._on_overlay_closed,
            on_toggle_raw=self._save_ui_state,
        )
        self.root.bind("<Escape>", self._on_root_escape)

    # ---------- 창 상태·종료·설정 저장 ----------

    def _save_ui_state(self) -> None:
        if self._check_only:
            return
        try:
            geom = self.root.geometry()
        except tk.TclError:
            geom = str((self.config.get("ui") or {}).get("geometry") or "1560x900")
        sash_y = self._saved_sash_y
        if self.paned is not None:
            try:
                coord = self.paned.sash_coord(0)
                if coord and len(coord) >= 2 and coord[1] >= 150:
                    sash_y = int(coord[1])
            except tk.TclError:
                pass
        self._saved_sash_y = sash_y
        self.config["ui"] = {
            "geometry": geom,
            "sashY": sash_y,
            "filterMode": self.filter_mode.get(),
            "queueFilterMode": self.queue_filter_mode.get(),
            "topmost": bool(self.topmost_var.get()),
            "showRaw": bool(self.show_raw_var.get()),
        }
        cfg_mod.save_config(self.config, self.config_path)

    def _cancel_all_timers(self) -> None:
        for attr in ("_tick_after_id", "_delivery_after_id", "_btn_reset_after_id", "_feedback_after_id"):
            aid = getattr(self, attr, None)
            if aid is not None:
                try:
                    self.root.after_cancel(aid)
                except tk.TclError:
                    pass
                setattr(self, attr, None)
        if self.refresh_btn is not None:
            self.refresh_btn.cancel_timers()
        if self.refresh_progress is not None:
            self.refresh_progress.cancel_timers()

    def _on_close_window(self) -> None:
        self._closing = True
        self._cancel_all_timers()
        self._save_ui_state()
        if self.detail_popup is not None:
            try:
                self.detail_popup.destroy()
            except tk.TclError:
                pass
            self.detail_popup = None
        if self._update_dialog is not None:
            try:
                self._update_dialog.destroy()
            except tk.TclError:
                pass
            self._update_dialog = None
        try:
            self.root.destroy()
        except tk.TclError:
            pass

    def _on_window_unmap(self, event: tk.Event) -> None:
        if event.widget is not self.root or self._closing:
            return
        try:
            st = self.root.state()
        except tk.TclError:
            return
        if st in ("iconic", "withdrawn"):
            self._is_hidden_or_minimized = True
            if self._tick_after_id is not None:
                try:
                    self.root.after_cancel(self._tick_after_id)
                except tk.TclError:
                    pass
                self._tick_after_id = None

    def _on_window_map(self, event: tk.Event) -> None:
        if event.widget is not self.root or self._closing:
            return
        if self._is_hidden_or_minimized:
            self._is_hidden_or_minimized = False
            self._request_async_scan(manual=False, force_inbox=True)

    # ---------- 비동기 스캔·적응형 폴링 ----------

    def _refresh_sync_once(self) -> None:
        now = datetime.now()
        self.last_refresh_now = now
        snapshots, runs = lp.collect_all(now=now, force_inbox_refresh=True, history_limit=self.history_limit)
        self._apply_refresh_result(now, snapshots, runs)

    def _compute_next_poll_ms(self, snapshots: List[lp.WatcherSnapshot]) -> int:
        if any(s.running for s in snapshots):
            return POLL_ACTIVE_MS
        if any(s.pending_runs for s in snapshots):
            return POLL_PENDING_MS
        return POLL_IDLE_MS

    def _schedule_next_tick(self) -> None:
        if self._closing or self._check_only or self._is_hidden_or_minimized:
            return
        if self._tick_after_id is not None:
            try:
                self.root.after_cancel(self._tick_after_id)
            except tk.TclError:
                pass
        self._tick_after_id = self.root.after(self._current_poll_ms, self._on_poll_tick)

    def _on_poll_tick(self) -> None:
        self._tick_after_id = None
        if self._closing or self._is_hidden_or_minimized:
            return
        self._request_async_scan(manual=False, force_inbox=False)

    def _request_async_scan(self, manual: bool = False, force_inbox: bool = False) -> None:
        """백그라운드 스레드에서 스캔을 수행한다. 이미 진행 중이면 1회로 병합한다."""
        if self._closing:
            return
        with self._scan_lock:
            if self._scan_in_flight:
                self._scan_pending_manual = self._scan_pending_manual or manual
                self._scan_pending_force_inbox = self._scan_pending_force_inbox or force_inbox
                return
            self._scan_in_flight = True

        def worker(is_manual: bool, do_force: bool) -> None:
            now = datetime.now()
            snaps: List[lp.WatcherSnapshot] = []
            runs: List[lp.RunEntry] = []
            err: Optional[Exception] = None
            try:
                snaps, runs = lp.collect_all(
                    now=now,
                    force_inbox_refresh=do_force,
                    history_limit=self.history_limit,
                )
            except Exception as exc:
                err = exc

            with self._scan_lock:
                prev = self._pending_result
                keep_manual = is_manual or (prev[4] if prev else False)
                self._pending_result = (now, snaps, runs, err, keep_manual)
                self._scan_in_flight = False
                again_manual = self._scan_pending_manual
                again_force = self._scan_pending_force_inbox
                self._scan_pending_manual = False
                self._scan_pending_force_inbox = False

            if not self._closing:
                try:
                    self.root.after(0, self._deliver_pending_result)
                except tk.TclError:
                    pass
                if again_manual or again_force:
                    self._request_async_scan(manual=again_manual, force_inbox=again_force)

        threading.Thread(target=worker, args=(manual, force_inbox), daemon=True).start()

    def _deliver_pending_result(self) -> None:
        if self._closing:
            return
        with self._scan_lock:
            res = self._pending_result
            if res is None:
                return
            now, snaps, runs, err, was_manual = res
            if self._manual_refreshing:
                elapsed_ms = int((time.monotonic() - self._manual_refresh_started) * 1000)
                if elapsed_ms < MIN_MANUAL_REFRESH_MS:
                    remain = max(20, MIN_MANUAL_REFRESH_MS - elapsed_ms)
                    if self._delivery_after_id is None:
                        self._delivery_after_id = self.root.after(remain, self._retry_deliver)
                    return
            self._pending_result = None

        if self._manual_refreshing:
            self._finish_manual_refresh(now, snaps, runs, err)
        else:
            if err is None:
                self._apply_refresh_result(now, snaps, runs)
            else:
                self._set_live_label(f"● 읽기 오류: {err}", ACCENT_RED)
        self._schedule_next_tick()

    def _retry_deliver(self) -> None:
        self._delivery_after_id = None
        self._deliver_pending_result()

    # ---------- 수동 새로고침 ----------

    def _reset_refresh_button(self) -> None:
        self._btn_reset_after_id = None
        if self._manual_refreshing or self._closing:
            return
        try:
            if self.refresh_btn is not None:
                self.refresh_btn.set_state("idle")
        except tk.TclError:
            pass

    def _soften_refresh_feedback(self) -> None:
        self._feedback_after_id = None
        if self._manual_refreshing or self._closing:
            return
        try:
            if self._last_feedback_mode == "done":
                if self.refresh_feedback_lbl is not None:
                    self.refresh_feedback_lbl.config(fg=TEXT_MUTED, bg=BG)
                self.updated_lbl.config(fg=TEXT_DIM)
        except tk.TclError:
            pass

    def trigger_manual_refresh(self) -> None:
        if self._manual_refreshing or self._closing:
            return
        self._manual_refreshing = True
        self._manual_refresh_started = time.monotonic()
        self._last_feedback_mode = "checking"

        for attr in ("_feedback_after_id", "_btn_reset_after_id"):
            aid = getattr(self, attr)
            if aid is not None:
                try:
                    self.root.after_cancel(aid)
                except tk.TclError:
                    pass
                setattr(self, attr, None)

        if self.refresh_btn is not None:
            self.refresh_btn.set_state("checking")
        if self.refresh_progress is not None:
            self.refresh_progress.start()
        if self.refresh_feedback_lbl is not None:
            self.refresh_feedback_lbl.config(text="최신 상태 확인 중…", fg=ACCENT_BLUE, bg=ACCENT_BLUE_BG)

        self._manual_watchdog_id = self.root.after(20000, self._manual_refresh_watchdog)
        self._request_async_scan(manual=True, force_inbox=True)

    def _manual_refresh_watchdog(self) -> None:
        self._manual_watchdog_id = None
        if self._manual_refreshing and not self._closing:
            self._finish_manual_refresh(datetime.now(), [], [], TimeoutError("새로고침 시간 초과"))

    def _finish_manual_refresh(
        self,
        now: datetime,
        snapshots: List[lp.WatcherSnapshot],
        runs: List[lp.RunEntry],
        err: Optional[Exception],
    ) -> None:
        self._manual_refreshing = False
        try:
            ts_str = now.strftime("%H:%M:%S")
            if err is None:
                self._last_feedback_mode = "done"
                self._apply_refresh_result(now, snapshots, runs)
                if self.refresh_btn is not None:
                    self.refresh_btn.set_state("done")
                if self.refresh_progress is not None:
                    self.refresh_progress.finish(ok=True)
                self.updated_lbl.config(fg=ACCENT_GREEN)
                if self.refresh_feedback_lbl is not None:
                    self.refresh_feedback_lbl.config(
                        text=f"✓ 방금 확인했어요 · {ts_str}",
                        fg=ACCENT_GREEN,
                        bg=ACCENT_GREEN_BG,
                    )
                self._btn_reset_after_id = self.root.after(REFRESH_DONE_BTN_MS, self._reset_refresh_button)
                self._feedback_after_id = self.root.after(
                    REFRESH_FEEDBACK_HIGHLIGHT_MS, self._soften_refresh_feedback
                )
            else:
                self._last_feedback_mode = "error"
                if self.refresh_btn is not None:
                    self.refresh_btn.set_state("error")
                if self.refresh_progress is not None:
                    self.refresh_progress.finish(ok=False)
                self._set_live_label(f"● 읽기 오류: {err}", ACCENT_RED)
                self.updated_lbl.config(fg=ACCENT_RED)
                if self.refresh_feedback_lbl is not None:
                    err_short = str(err).splitlines()[0][:44]
                    self.refresh_feedback_lbl.config(
                        text=f"✕ 갱신 실패 · {err_short}",
                        fg=ACCENT_RED,
                        bg=ACCENT_RED_BG,
                    )
                self._btn_reset_after_id = self.root.after(REFRESH_ERROR_BTN_MS, self._reset_refresh_button)
        except tk.TclError:
            pass

    # ---------- 화면 diff 반영 ----------

    def _set_live_label(self, text: str, fg: str) -> None:
        sig = (text, fg)
        if sig != self._last_live_sig:
            self._last_live_sig = sig
            self.live_lbl.config(text=text, fg=fg)

    def _on_root_escape(self, _event: tk.Event) -> None:
        if self.detail_overlay and self.detail_overlay.is_open():
            self.detail_overlay.hide()

    def _toggle_topmost(self) -> None:
        self.root.attributes("-topmost", bool(self.topmost_var.get()))
        self._save_ui_state()

    def _set_filter(self, mode: str) -> None:
        self.filter_mode.set(mode)
        self._style_filter_buttons()
        self._populate_table()
        self._save_ui_state()

    def _set_queue_filter(self, q_mode: str) -> None:
        self.queue_filter_mode.set(q_mode)
        self._style_filter_buttons()
        self._populate_table()
        self._save_ui_state()

    def _style_filter_buttons(self) -> None:
        cur = self.filter_mode.get()
        for key, btn in self.filter_buttons.items():
            btn.config(bg=ACCENT_BLUE_BG if key == cur else BTN_BG, fg=ACCENT_BLUE if key == cur else TEXT_MUTED)
        cur_q = self.queue_filter_mode.get()
        for key, btn in self.queue_filter_buttons.items():
            btn.config(bg=ACCENT_BLUE_BG if key == cur_q else BTN_BG, fg=ACCENT_BLUE if key == cur_q else TEXT_MUTED)

    def _entry_key(self, entry: lp.RunEntry) -> str:
        ts = entry.start_time.isoformat() if entry.start_time else ""
        return f"{entry.watcher_id}|{entry.queue_tag}|{ts}|{entry.req_filename}|{entry.title}"

    def _sync_engine_columns(self, snapshots: List[lp.WatcherSnapshot]) -> None:
        grouped: Dict[str, List[lp.WatcherSnapshot]] = {spec["id"]: [] for spec in ENGINE_COLUMNS}
        for snap in snapshots:
            if snap.watcher_id in grouped:
                grouped[snap.watcher_id].append(snap)

        all_cards: Dict[str, WatcherCard] = {}
        for engine_id, col_widget in self.engine_columns.items():
            col_cards = col_widget.sync_snapshots(grouped.get(engine_id, []))
            all_cards.update(col_cards)
        self.cards = all_cards

    def _apply_refresh_result(
        self,
        now: datetime,
        snapshots: List[lp.WatcherSnapshot],
        runs: List[lp.RunEntry],
    ) -> None:
        self.last_refresh_now = now
        self.snapshots = snapshots
        self.runs = runs
        self._current_poll_ms = self._compute_next_poll_ms(snapshots)
        self._sync_engine_columns(snapshots)

        eng_summary = lp.summarize_engine_duration_stats(snapshots)
        eng_parts: List[str] = []
        for label, est in eng_summary:
            if est.has_estimate and est.avg_min is not None:
                eng_parts.append(f"{label} {lp.format_avg_min_ko(est.avg_min)} (표본 {est.sample_count}건)")
            else:
                eng_parts.append(f"{label} 표본 없음")
        eta_text = (
            "예상 처리 기준(완료 평균 · 표본 부족 시 엔진/전체 평균 대체)  |  " + "  ·  ".join(eng_parts)
            if eng_parts
            else "예상 처리 기준: 완료 표본 없음"
        )
        if eta_text != self._last_eta_bar_text:
            self._last_eta_bar_text = eta_text
            self.eta_bar_lbl.config(text=eta_text)

        running_count = sum(1 for s in snapshots if s.running)
        pending_count = sum(len(s.pending_runs) for s in snapshots)
        sec_str = f"{self._current_poll_ms // 1000}초"
        if running_count > 0 and pending_count > 0:
            self._set_live_label(f"● {running_count}개 큐 진행 중 · 대기 {pending_count}건 ({sec_str} 갱신)", ACCENT_BLUE)
        elif running_count > 0:
            self._set_live_label(f"● {running_count}개 큐 작업 진행 중 ({sec_str} 갱신)", ACCENT_BLUE)
        elif pending_count > 0:
            self._set_live_label(f"● 대기 요청 {pending_count}건 · 감시 중 ({sec_str} 갱신)", ACCENT_PURPLE)
        else:
            self._set_live_label(f"● {len(snapshots)}개 큐 대기 중 (절전 {sec_str} 갱신)", ACCENT_GREEN)

        self.updated_lbl.config(text=f"마지막 갱신: {now.strftime('%H:%M:%S')}")
        self._populate_table()

    def _build_row_values(self, run: lp.RunEntry, now: datetime) -> Tuple[Tuple[str, ...], Tuple[str, ...]]:
        if run.status == "대기":
            if run.est_start_time:
                time_str = f"~{lp.format_hhmm(run.est_start_time, now)}"
            elif run.queue_position:
                time_str = f"대기 #{run.queue_position}"
            else:
                time_str = "대기"
        elif run.start_time:
            today = now.date()
            if run.status == "진행중" and run.start_time.date() == today:
                time_str = run.start_time.strftime("시작 %H:%M")
            elif run.start_time.date() == today:
                time_str = run.start_time.strftime("오늘 %H:%M")
            else:
                time_str = run.start_time.strftime("%m-%d %H:%M")
        else:
            time_str = "-"

        st_key = "대기작업" if run.status == "대기" else run.status
        st_lbl, _, _ = status_style(st_key)
        if not run.can_resume:
            resume_cell = "—"
        elif run.status == "진행중":
            resume_cell = "⚠ 이어받기 (충돌주의)"
        else:
            resume_cell = "▶ 세션 이어받기"
        watcher_disp = run.watcher_base_label or run.watcher_label
        eta_cell = run.eta_short or "—"
        values = (
            time_str,
            watcher_disp,
            run.queue_display,
            st_lbl,
            run.title,
            run.stage,
            eta_cell,
            run.summary,
            resume_cell,
        )
        return values, (run.status,)

    def _populate_table(self) -> None:
        """Treeview를 전체 삭제하지 않고 바뀐 행·값만 diff 갱신한다."""
        now = self.last_refresh_now
        mode = self.filter_mode.get()
        q_mode = self.queue_filter_mode.get()
        if mode == "all":
            filtered = list(self.runs)
        elif mode == "attention":
            filtered = [r for r in self.runs if r.status in ("진행중", "대기", "확인필요", "실패")]
        else:
            filtered = [r for r in self.runs if r.watcher_id == mode]

        if q_mode == "legacy":
            filtered = [r for r in filtered if not r.queue_tag and r.watcher_id != "codex"]
        elif q_mode != "all":
            filtered = [r for r in filtered if r.queue_tag == q_mode]

        self.filtered_runs = filtered

        new_order: List[str] = []
        new_rows: Dict[str, Tuple[Tuple[str, ...], Tuple[str, ...]]] = {}
        new_key_to_run: Dict[str, lp.RunEntry] = {}
        seen_keys: Dict[str, int] = {}

        target_iid: Optional[str] = None
        first_running_iid: Optional[str] = None

        for run in filtered:
            base_k = self._entry_key(run)
            cnt = seen_keys.get(base_k, 0)
            seen_keys[base_k] = cnt + 1
            iid = base_k if cnt == 0 else f"{base_k}#{cnt}"

            vals, tags = self._build_row_values(run, now)
            new_order.append(iid)
            new_rows[iid] = (vals, tags)
            new_key_to_run[iid] = run

            if self.selected_key and iid == self.selected_key:
                target_iid = iid
            if first_running_iid is None and run.status == "진행중":
                first_running_iid = iid

        # 1) 사라진 행 제거
        new_set = set(new_order)
        for old_iid in self._tree_order:
            if old_iid not in new_set:
                try:
                    self.tree.delete(old_iid)
                except tk.TclError:
                    pass
                self._tree_row_cache.pop(old_iid, None)

        # 2) 새 행 삽입 또는 변경된 행만 업데이트
        order_changed = new_order != self._tree_order
        for idx, iid in enumerate(new_order):
            vals, tags = new_rows[iid]
            prev = self._tree_row_cache.get(iid)
            if prev is None:
                self.tree.insert("", idx, iid=iid, values=vals, tags=tags)
                self._tree_row_cache[iid] = (vals, tags)
            else:
                if prev != (vals, tags):
                    self.tree.item(iid, values=vals, tags=tags)
                    self._tree_row_cache[iid] = (vals, tags)
                if order_changed:
                    self.tree.move(iid, "", idx)

        self._tree_order = new_order
        self._key_to_run = new_key_to_run

        if not self.user_pinned and first_running_iid is not None:
            target_iid = first_running_iid
        elif target_iid is None and new_order:
            target_iid = new_order[0]

        if target_iid is not None:
            cur_sel = self.tree.selection()
            if cur_sel != (target_iid,):
                self.tree.selection_set(target_iid)
            self.selected_key = target_iid

        self._refresh_detail_popup()

    def _on_select_row(self, _event: object) -> None:
        sel = self.tree.selection()
        if not sel:
            return
        iid = sel[0]
        if iid in self._key_to_run:
            self.selected_key = iid
            self.user_pinned = True

    def _on_tree_motion(self, event: tk.Event) -> None:
        region = self.tree.identify_region(event.x, event.y)
        row_iid = self.tree.identify_row(event.y)
        if region == "cell" and row_iid:
            run = self._key_to_run.get(row_iid)
            if run is not None:
                col = self.tree.identify_column(event.x)
                if col != self.resume_col_id or run.can_resume:
                    self.tree.configure(cursor="hand2")
                    return
        self.tree.configure(cursor="")

    def _on_tree_click(self, event: tk.Event) -> None:
        region = self.tree.identify_region(event.x, event.y)
        col = self.tree.identify_column(event.x)
        row_iid = self.tree.identify_row(event.y)
        if region == "cell" and row_iid:
            run = self._key_to_run.get(row_iid)
            if run is not None:
                self.tree.selection_set(row_iid)
                self.selected_key = row_iid
                self.user_pinned = True
                if col == self.resume_col_id:
                    if run.can_resume:
                        self._request_resume(run)
                else:
                    self._open_detail_overlay(run, row_iid)

    def _on_tree_return(self, _event: tk.Event) -> None:
        sel = self.tree.selection()
        if not sel:
            return
        run = self._key_to_run.get(sel[0])
        if run is not None:
            self._open_detail_overlay(run, sel[0])

    def _on_overlay_closed(self) -> None:
        self.overlay_run_key = None

    def _open_detail_overlay(self, run: lp.RunEntry, run_key: Optional[str] = None) -> None:
        if self.detail_overlay is None:
            return
        key = run_key or self._entry_key(run)
        self.overlay_run_key = key
        self.detail_overlay.show_run(run, self.last_refresh_now, key)

    def _popout_detail_window(self, run: lp.RunEntry) -> None:
        if self.detail_overlay and self.detail_overlay.is_open():
            self.detail_overlay.hide()
        self._open_detail_popup(run)

    def _on_popup_closed(self) -> None:
        self.detail_popup = None
        self.popup_run_key = None

    def _open_detail_popup(self, run: lp.RunEntry) -> None:
        run_key = self._entry_key(run)
        self.popup_run_key = run_key
        if self.detail_popup is None or not self.detail_popup.winfo_exists():
            self.detail_popup = DetailPopup(
                self.root,
                show_raw_var=self.show_raw_var,
                on_resume=self._request_resume,
                on_close=self._on_popup_closed,
                on_toggle_raw=self._save_ui_state,
            )
        self.detail_popup.update_run(run, self.last_refresh_now, run_key)
        self.detail_popup.deiconify()
        self.detail_popup.lift()
        self.detail_popup.focus_set()

    def _refresh_detail_popup(self) -> None:
        if self.detail_overlay and self.detail_overlay.is_open() and self.overlay_run_key:
            run = self._key_to_run.get(self.overlay_run_key)
            if run is None:
                for r in self.runs:
                    if self._entry_key(r) == self.overlay_run_key:
                        run = r
                        break
            if run is not None:
                self.detail_overlay.update_run(run, self.last_refresh_now, self.overlay_run_key)
        if self.detail_popup is not None and self.detail_popup.winfo_exists() and self.popup_run_key:
            run = self._key_to_run.get(self.popup_run_key)
            if run is None:
                for r in self.runs:
                    if self._entry_key(r) == self.popup_run_key:
                        run = r
                        break
            if run is not None:
                self.detail_popup.update_run(run, self.last_refresh_now, self.popup_run_key)

    def _request_resume(self, run: lp.RunEntry) -> None:
        if not run.can_resume:
            return
        display_cmd, _, _ = build_resume_spec(run)
        if run.status == "진행중":
            proceed = messagebox.askyesno(
                "실행 중인 세션 이어받기 — 충돌 주의",
                (
                    "이 작업은 현재 백그라운드에서 실행 중입니다.\n"
                    "같은 세션을 두 곳에서 동시에 이어받으면 작업 내용이나 파일 수정이 꼬일 수 있습니다.\n\n"
                    f"대상: [{run.watcher_label}] {run.title}\n"
                    f"명령: {display_cmd}\n\n"
                    "그래도 새 터미널에서 세션을 이어받으시겠습니까?"
                ),
                icon="warning",
                parent=self.root,
            )
            if not proceed:
                return

        ok, msg = launch_resume_terminal(run)
        if not ok:
            messagebox.showerror("세션 이어받기 오류", msg, parent=self.root)

    # ---------- 앱 내 업데이트 확인 및 적용 ----------

    def _consume_post_update_result(self) -> None:
        res = upd.read_and_consume_update_result(self.data_dir)
        if not res:
            return
        status = str(res.get("status") or "")
        from_v = str(res.get("fromVersion") or "")
        to_v = str(res.get("toVersion") or "")
        if status == "success":
            self._show_update_banner(
                f"✓ 업데이트 완료: v{from_v} → v{to_v} (설정·데이터 보존됨)",
                kind="success",
                show_apply=False,
            )
        elif status == "failed":
            msg = str(res.get("errorMessage") or "업데이트 교체 실패")
            rolled = " · 이전 버전으로 자동 복구됨" if res.get("rolledBack") else ""
            self._show_update_banner(f"✕ 업데이트 실패: {msg}{rolled}", kind="error", show_apply=False)

    def _show_update_banner(self, text: str, kind: str = "info", show_apply: bool = True) -> None:
        if self.update_banner is None or self.update_banner_lbl is None:
            return
        if kind == "error":
            bg, border, fg = ACCENT_RED_BG, ACCENT_RED, ACCENT_RED
        elif kind == "success":
            bg, border, fg = ACCENT_GREEN_BG, ACCENT_GREEN, ACCENT_GREEN
        else:
            bg, border, fg = ACCENT_BLUE_BG, ACCENT_BLUE, TEXT_PRIMARY

        self.update_banner.config(bg=bg, highlightbackground=border)
        self.update_banner_lbl.config(text=text, bg=bg, fg=fg)
        if self.update_apply_btn is not None:
            if show_apply:
                self.update_apply_btn.pack(side="right", padx=(6, 0))
            else:
                self.update_apply_btn.pack_forget()
        if not self.update_banner.winfo_ismapped():
            self.update_banner.pack(fill="x", padx=18, pady=(0, 6), before=self.eta_bar)

    def _hide_update_banner(self) -> None:
        if self.update_banner is not None and self.update_banner.winfo_ismapped():
            self.update_banner.pack_forget()

    def _open_release_page(self) -> None:
        url = (
            str(self.latest_update_info.get("releaseUrl") or GITHUB_RELEASES_URL)
            if self.latest_update_info
            else GITHUB_RELEASES_URL
        )
        if upd.is_safe_update_url(url):
            webbrowser.open(url)

    def _check_update_on_startup(self) -> None:
        if self._closing:
            return
        cached = self.config.get("updateCache")
        if upd.is_cache_valid_for_today(cached, current_version=APP_VERSION):
            info = upd.build_cached_result(cached, current_version=APP_VERSION)
            self.latest_update_info = info
            if info.get("hasUpdate"):
                self._show_update_banner(
                    f"새 버전 v{info['latestVersion']} 사용 가능 (현재 v{APP_VERSION}) · SHA-256 검증 후 안전 교체",
                    kind="info",
                    show_apply=True,
                )
            return
        self.trigger_update_check(manual=False)

    def trigger_update_check(self, manual: bool = True) -> None:
        if self._update_checking or self._update_applying or self._closing:
            return
        self._update_checking = True
        if manual and self.update_btn is not None:
            self.update_btn.config(text="확인 중…", state="disabled")

        def worker() -> None:
            res = upd.fetch_latest_release(current_version=APP_VERSION)
            if not self._closing:
                try:
                    self.root.after(0, lambda r=res, m=manual: self._on_update_check_done(r, m))
                except tk.TclError:
                    pass

        threading.Thread(target=worker, daemon=True).start()

    def _on_update_check_done(self, res: Dict[str, Any], manual: bool) -> None:
        self._update_checking = False
        if self._closing:
            return
        if self.update_btn is not None:
            self.update_btn.config(text="업데이트 확인", state="normal")

        if res.get("ok"):
            self.latest_update_info = res
            self.config["updateCache"] = upd.sanitize_update_cache(res)
            cfg_mod.save_config(self.config, self.config_path)
            if res.get("hasUpdate"):
                self._show_update_banner(
                    f"새 버전 v{res['latestVersion']} 사용 가능 (현재 v{APP_VERSION}) · SHA-256 검증 후 안전 교체",
                    kind="info",
                    show_apply=True,
                )
            elif manual:
                self._show_update_banner(
                    f"✓ 최신 버전입니다 (현재 v{APP_VERSION} · 최신 v{res['latestVersion']})",
                    kind="success",
                    show_apply=False,
                )
        elif manual:
            err_msg = str(res.get("errorMessage") or "업데이트 확인에 실패했습니다.")
            self._show_update_banner(f"✕ 업데이트 확인 실패: {err_msg}", kind="error", show_apply=False)

    def _start_in_app_update(self) -> None:
        if self._update_applying or not self.latest_update_info or not self.latest_update_info.get("hasUpdate"):
            return
        target_ver = str(self.latest_update_info.get("latestVersion") or "")
        proceed = messagebox.askyesno(
            "앱 내 업데이트 적용",
            (
                f"{APP_DISPLAY_NAME}을(를) v{APP_VERSION}에서 v{target_ver}(으)로 업데이트합니다.\n\n"
                "• SHA-256 무결성 검증 통과 후에만 교체합니다.\n"
                "• config.json과 data/ 설정·데이터는 그대로 보존됩니다.\n"
                "• 교체 실패 시 이전 버전으로 자동 복구됩니다.\n\n"
                "지금 업데이트를 진행하시겠습니까?"
            ),
            parent=self.root,
        )
        if not proceed:
            return

        self._update_applying = True
        self._save_ui_state()
        dlg = UpdateProgressDialog(self.root, target_ver)
        self._update_dialog = dlg
        info_copy = dict(self.latest_update_info)

        def on_prog(st: Dict[str, Any]) -> None:
            if not self._closing:
                try:
                    self.root.after(0, lambda s=st: dlg.set_progress(s) if dlg.winfo_exists() else None)
                except tk.TclError:
                    pass

        def worker() -> None:
            result = upd.prepare_and_apply_update(
                info_copy,
                install_dir=self.app_dir,
                current_version=APP_VERSION,
                current_pid=os.getpid(),
                on_progress=on_prog,
                restart_after=True,
                launch_helper=True,
            )
            if not self._closing:
                try:
                    self.root.after(0, lambda r=result: self._on_update_apply_done(r))
                except tk.TclError:
                    pass

        threading.Thread(target=worker, daemon=True).start()

    def _on_update_apply_done(self, result: Dict[str, Any]) -> None:
        self._update_applying = False
        if result.get("ok"):
            self._on_close_window()
        else:
            err_msg = str(result.get("errorMessage") or "업데이트 적용에 실패했습니다.")
            self._show_update_banner(f"✕ 업데이트 실패: {err_msg}", kind="error", show_apply=False)


def main() -> int:
    enable_dpi_awareness()
    check_only = "--check" in sys.argv
    root = tk.Tk()
    if check_only:
        root.withdraw()
    app = WatcherViewerApp(root, check_only=check_only)
    if check_only:
        root.update_idletasks()
        count = len(app.runs)
        snaps = list(app.snapshots)
        card_count = len(app.cards)
        eng_summary = lp.summarize_engine_duration_stats(snaps)
        root.destroy()
        print(f"OK: v{APP_VERSION} loaded {count} run entries across {card_count} queues")
        print("Engine averages:")
        for label, est in eng_summary:
            if est.has_estimate and est.avg_min is not None:
                print(f"  - {label}: avg={lp.format_avg_min_ko(est.avg_min)} ({est.avg_min:.2f}min), n={est.sample_count}")
            else:
                print(f"  - {label}: no samples")
        for s in snaps:
            st = s.duration_stats
            st_txt = (
                f"{lp.format_avg_min_ko(st.avg_min)} [{st.scope_label} n={st.sample_count}]"
                if (st and st.has_estimate and st.avg_min is not None)
                else "no-samples"
            )
            print(
                f"  - {s.label}: state={s.state_label}, entries={s.total_entries}, "
                f"today_done={s.today_done}, running={s.running}, pending={len(s.pending_runs)}, basis={st_txt}"
            )
        print("Engine usage:")
        seen_usage: set = set()
        for s in snaps:
            if s.watcher_id in seen_usage or s.engine_usage is None:
                continue
            seen_usage.add(s.watcher_id)
            u = s.engine_usage
            print(f"  - {s.watcher_base_label or s.watcher_id}: [{u.level}] {u.headline} | {u.detail}")
        return 0
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
