# -*- coding: utf-8 -*-
"""엔진별 사용량(한도·토큰·오늘 작업량) 요약 모듈 — 읽기 전용.

- Codex: ``~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl``의 마지막 ``token_count`` 이벤트에서
  5시간·주간 한도 사용률(rate_limits)과 세션 토큰을 읽는다. 파일 끝부분만 읽고 (mtime, size)로 캐싱한다.
- agy·claude-code·qwen: 로컬에 한도 사용률이 남지 않으므로 감시자 실행 기록으로
  오늘 처리 건수·작업 시간과 최근 한도 도달 메시지를 요약한다.
"""

from __future__ import annotations

import json
import subprocess
import shutil
import re
import os
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

CODEX_HOME_ENV = "CODEX_HOME"
CODEX_ACTIVE_SEC = 120  # 마지막 기록이 이 시간 안이면 세션 활동 중으로 본다.
CODEX_SCAN_TTL_SEC = 5.0
CODEX_LOOKBACK_DAYS = 8  # 주간 한도 창(7일) + 여유
TAIL_BYTES = 262_144

_LOCK = threading.RLock()
_FILE_CACHE: Dict[str, Tuple[int, int, Dict[str, Any]]] = {}
_SCAN_CACHE: Dict[str, Any] = {"ts": 0.0, "root": "", "data": None}


@dataclass
class LimitWindow:
    used_percent: float
    window_minutes: int
    resets_at: Optional[datetime]

    @property
    def label(self) -> str:
        m = self.window_minutes
        if m >= 10080 - 60 and m <= 10080 + 60:
            return "주간"
        if m % 1440 == 0 and m >= 1440:
            return f"{m // 1440}일"
        if m % 60 == 0:
            return f"{m // 60}시간"
        return f"{m}분"


@dataclass
class CodexStatus:
    found: bool = False
    active: bool = False
    last_activity: Optional[datetime] = None
    session_id: str = ""
    session_cwd: str = ""
    session_started: Optional[datetime] = None
    plan_type: str = ""
    primary: Optional[LimitWindow] = None
    secondary: Optional[LimitWindow] = None
    limit_reached: str = ""
    today_tokens: int = 0
    today_sessions: int = 0
    rate_checked_at: Optional[datetime] = None


@dataclass
class EngineUsage:
    engine_id: str
    headline: str
    detail: str = ""
    level: str = "ok"  # ok | warn | limit | idle
    bar_percent: Optional[float] = None  # 0~100, 막대로 표시할 대표 사용률
    extra: Dict[str, Any] = field(default_factory=dict)

    @property
    def signature(self) -> Tuple[Any, ...]:
        return (self.headline, self.detail, self.level, None if self.bar_percent is None else round(self.bar_percent, 1))


def codex_home() -> Path:
    env = os.environ.get(CODEX_HOME_ENV, "").strip()
    if env and "\x00" not in env:
        return Path(env).expanduser()
    return Path.home() / ".codex"


def _parse_iso_utc_to_local(text: str) -> Optional[datetime]:
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone().replace(tzinfo=None)
    return dt


def _epoch_to_local(value: Any) -> Optional[datetime]:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    if v <= 0:
        return None
    try:
        return datetime.fromtimestamp(v)
    except (OverflowError, OSError, ValueError):
        return None


def _read_tail(path: Path, max_bytes: int = TAIL_BYTES) -> str:
    try:
        size = path.stat().st_size
        with path.open("rb") as f:
            if size > max_bytes:
                f.seek(size - max_bytes)
            data = f.read(max_bytes)
    except OSError:
        return ""
    text = data.decode("utf-8", errors="replace")
    if size > max_bytes:
        nl = text.find("\n")
        text = text[nl + 1 :] if nl >= 0 else ""
    return text


def _read_head_line(path: Path, max_bytes: int = 65_536) -> str:
    try:
        with path.open("rb") as f:
            data = f.read(max_bytes)
    except OSError:
        return ""
    first = data.split(b"\n", 1)[0]
    return first.decode("utf-8", errors="replace")


def _parse_limit_window(raw: Any) -> Optional[LimitWindow]:
    if not isinstance(raw, dict):
        return None
    try:
        used = float(raw.get("used_percent"))
    except (TypeError, ValueError):
        return None
    try:
        win = int(raw.get("window_minutes") or 0)
    except (TypeError, ValueError):
        win = 0
    resets = _epoch_to_local(raw.get("resets_at"))
    if resets is None and raw.get("resets_in_seconds") is not None:
        try:
            resets = datetime.now() + timedelta(seconds=float(raw["resets_in_seconds"]))
        except (TypeError, ValueError):
            resets = None
    return LimitWindow(used_percent=max(0.0, min(100.0, used)), window_minutes=win, resets_at=resets)


def parse_codex_rollout(path: Path) -> Dict[str, Any]:
    """rollout 파일 1개에서 세션 메타·마지막 토큰 사용량·마지막 한도 정보를 추출한다."""
    info: Dict[str, Any] = {
        "session_id": "",
        "cwd": "",
        "started": None,
        "last_ts": None,
        "total_tokens": 0,
        "rate": None,
        "rate_ts": None,
    }
    head = _read_head_line(path)
    if head:
        try:
            obj = json.loads(head)
            payload = obj.get("payload") if isinstance(obj, dict) else None
            if isinstance(payload, dict) and obj.get("type") == "session_meta":
                info["session_id"] = str(payload.get("id") or payload.get("session_id") or "")
                info["cwd"] = str(payload.get("cwd") or "")
                info["started"] = _parse_iso_utc_to_local(str(payload.get("timestamp") or obj.get("timestamp") or ""))
        except ValueError:
            pass

    tail = _read_tail(path)
    for line in reversed(tail.splitlines()):
        line = line.strip()
        if not line:
            continue
        if info["last_ts"] is None:
            try:
                obj_any = json.loads(line)
                if isinstance(obj_any, dict):
                    info["last_ts"] = _parse_iso_utc_to_local(str(obj_any.get("timestamp") or ""))
            except ValueError:
                pass
        if '"token_count"' not in line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        payload = obj.get("payload") if isinstance(obj, dict) else None
        if not isinstance(payload, dict) or payload.get("type") != "token_count":
            continue
        tinfo = payload.get("info")
        if not info["total_tokens"] and isinstance(tinfo, dict):
            total = tinfo.get("total_token_usage")
            if isinstance(total, dict):
                try:
                    info["total_tokens"] = int(total.get("total_tokens") or 0)
                except (TypeError, ValueError):
                    pass
        rl = payload.get("rate_limits")
        if info["rate"] is None and isinstance(rl, dict) and (rl.get("primary") or rl.get("secondary")):
            info["rate"] = rl
            info["rate_ts"] = _parse_iso_utc_to_local(str(obj.get("timestamp") or ""))
        if info["total_tokens"] and info["rate"] is not None:
            break
    return info


def _iter_recent_rollouts(sessions_dir: Path, now: datetime, days: int) -> Iterable[Tuple[Path, float, int]]:
    for back in range(days):
        d = (now - timedelta(days=back)).date()
        day_dir = sessions_dir / f"{d.year:04d}" / f"{d.month:02d}" / f"{d.day:02d}"
        try:
            with os.scandir(day_dir) as it:
                for de in it:
                    if not de.name.endswith(".jsonl") or not de.is_file():
                        continue
                    try:
                        st = de.stat()
                    except OSError:
                        continue
                    yield Path(de.path), st.st_mtime, st.st_size
        except OSError:
            continue


def _cached_rollout(path: Path, mtime: float, size: int) -> Dict[str, Any]:
    key = str(path)
    mt_ns = int(mtime * 1e9)
    cached = _FILE_CACHE.get(key)
    if cached and cached[0] == mt_ns and cached[1] == size:
        return cached[2]
    info = parse_codex_rollout(path)
    _FILE_CACHE[key] = (mt_ns, size, info)
    return info


def read_codex_status(now: Optional[datetime] = None, root: Optional[Path] = None, force: bool = False) -> CodexStatus:
    now = now or datetime.now()
    base = root if root is not None else codex_home()
    sessions_dir = base / "sessions"
    with _LOCK:
        mono = time.monotonic()
        if (
            not force
            and _SCAN_CACHE["data"] is not None
            and _SCAN_CACHE["root"] == str(base)
            and (mono - float(_SCAN_CACHE["ts"])) < CODEX_SCAN_TTL_SEC
        ):
            return _SCAN_CACHE["data"]

        status = CodexStatus()
        files = sorted(_iter_recent_rollouts(sessions_dir, now, CODEX_LOOKBACK_DAYS), key=lambda t: t[1], reverse=True)
        if files:
            status.found = True
        today = now.date()
        newest_rate: Optional[Tuple[datetime, Dict[str, Any]]] = None
        for idx, (path, mtime, size) in enumerate(files):
            mdt = datetime.fromtimestamp(mtime)
            is_today = mdt.date() == today
            # 오늘 파일과 최신 몇 개만 읽는다(한도 정보는 가장 최근 기록이 정답).
            if not is_today and idx >= 3 and newest_rate is not None:
                break
            info = _cached_rollout(path, mtime, size)
            if idx == 0:
                status.last_activity = info.get("last_ts") or mdt
                status.session_id = str(info.get("session_id") or "")
                status.session_cwd = str(info.get("cwd") or "")
                status.session_started = info.get("started")
                status.active = (now - mdt).total_seconds() <= CODEX_ACTIVE_SEC
            if is_today:
                status.today_sessions += 1
                status.today_tokens += int(info.get("total_tokens") or 0)
            rate = info.get("rate")
            if isinstance(rate, dict):
                rts = info.get("rate_ts") or mdt
                if newest_rate is None or rts > newest_rate[0]:
                    newest_rate = (rts, rate)

        if newest_rate is not None:
            rts, rate = newest_rate
            status.rate_checked_at = rts
            status.plan_type = str(rate.get("plan_type") or "")
            status.primary = _parse_limit_window(rate.get("primary"))
            status.secondary = _parse_limit_window(rate.get("secondary"))
            status.limit_reached = str(rate.get("rate_limit_reached_type") or "")
            # 창이 이미 초기화됐으면 사용률을 0으로 본다(기록이 오래된 경우).
            for win in (status.primary, status.secondary):
                if win is not None and win.resets_at is not None and win.resets_at <= now:
                    win.used_percent = 0.0
                    win.resets_at = None

        _SCAN_CACHE.update({"ts": mono, "root": str(base), "data": status})
        return status


def format_tokens(n: int) -> str:
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1_000:
        return f"{n / 1_000:.0f}K"
    return str(n)


def _format_reset(dt: Optional[datetime], now: datetime) -> str:
    if dt is None:
        return ""
    if dt.date() == now.date():
        return dt.strftime("%H:%M")
    if (dt.date() - now.date()).days == 1:
        return "내일 " + dt.strftime("%H:%M")
    return dt.strftime("%m/%d %H:%M")


def summarize_codex(
    status: CodexStatus,
    now: datetime,
    today_done: int = 0,
    today_minutes: float = 0.0,
) -> EngineUsage:
    if not status.found:
        return EngineUsage("codex", "한도 정보 없음", "Codex 세션 기록(~/.codex/sessions)을 찾지 못함", level="idle")
    headline, bar, level, reset = _limit_display(status, now)
    details = [reset] if reset else []
    details.append(f"오늘 토큰 {format_tokens(status.today_tokens)} · 세션 {status.today_sessions}")
    if today_done or today_minutes:
        details.append(f"요청 {today_done}건 · {_format_minutes(today_minutes)}")
    return EngineUsage("codex", headline, " · ".join(details), level, bar, {"plan": status.plan_type})


def _limit_display(status: CodexStatus, now: datetime):
    parts: List[str] = []
    bar: Optional[float] = None
    level = "ok"
    if status.primary is not None:
        parts.append(f"{status.primary.label} {status.primary.used_percent:.0f}%")
        bar = status.primary.used_percent
    if status.secondary is not None:
        parts.append(f"{status.secondary.label} {status.secondary.used_percent:.0f}%")
        if bar is None or status.secondary.used_percent > bar:
            bar = status.secondary.used_percent
    headline = "한도 " + " · ".join(parts) if parts else "한도 정보 없음"
    if status.limit_reached or bar == 100:
        level = "limit"
        headline = "⛔ 한도 도달 · " + headline
    elif bar is not None and bar >= 80:
        level = "warn"

    details: List[str] = []
    resets: List[str] = []
    for win in (status.primary, status.secondary):
        if win is not None and win.resets_at is not None:
            resets.append(f"{win.label} {_format_reset(win.resets_at, now)}")
    return headline, bar, level, "초기화 " + " / ".join(resets) if resets else ""


def _format_minutes(minutes: float) -> str:
    m = int(round(minutes))
    if m >= 60:
        return f"{m // 60}시간 {m % 60}분" if m % 60 else f"{m // 60}시간"
    return f"{m}분"


def summarize_runs_usage(engine_id: str, runs: List[Any], now: datetime, root: Optional[Path] = None) -> EngineUsage:
    """감시자 실행 기록 기반 사용량: 오늘 처리 건수·작업 시간·최근 한도 도달."""
    today = now.date()
    done = check = fail = 0
    minutes = 0.0
    limit_msg = ""
    limit_at: Optional[datetime] = None
    seen: set = set()
    for r in runs:
        st = getattr(r, "start_time", None)
        if st is None or st.date() != today:
            continue
        key = (getattr(r, "req_filename", ""), st, getattr(r, "queue_tag", ""))
        if key in seen:
            continue
        seen.add(key)
        status = getattr(r, "status", "")
        if status == "완료":
            done += 1
        elif status == "확인필요":
            check += 1
        elif status == "실패":
            fail += 1
        if status in ("완료", "확인필요", "실패"):
            dur = getattr(r, "duration_min", None)
            if isinstance(dur, (int, float)) and dur > 0:
                minutes += float(dur)
        elif status == "진행중":
            el = getattr(r, "elapsed_sec", None)
            if isinstance(el, (int, float)) and el > 0:
                minutes += el / 60.0
        summary = str(getattr(r, "summary", "") or "")
        if "한도" in summary and ("도달" in summary or "초과" in summary):
            ts = getattr(r, "end_time", None) or st
            if limit_at is None or ts > limit_at:
                limit_at, limit_msg = ts, summary
    total = done + check + fail
    headline = f"오늘 {total}건 · 작업 {_format_minutes(minutes)}"
    detail = f"완료 {done} · 확인 {check} · 실패 {fail}"
    level = "ok" if total else "idle"
    if limit_msg and limit_at is not None and (now - limit_at) <= timedelta(hours=5):
        level = "limit"
        detail = f"{limit_at.strftime('%H:%M')} {limit_msg}"
    detail = f"{headline} · {detail}"
    headline = "한도 정보 없음"
    bar = None
    if root is not None:
        try:
            with (root / "rate_limits.json").open(encoding="utf-8-sig") as f:
                raw = json.loads(f.read(16384))
            windows = []
            for key in ("primary", "secondary"):
                item = raw.get(key) if isinstance(raw, dict) else None
                if not isinstance(item, dict) or not _epoch_to_local(item.get("resets_at")):
                    continue
                if not 0 <= float(item.get("used_percent")) <= 100:
                    continue
                win = _parse_limit_window(item)
                if win and win.window_minutes > 0 and win.resets_at > now:
                    windows.append(win)
            if windows:
                status = CodexStatus(found=True, primary=windows[0], secondary=windows[1] if len(windows)>1 else None)
                headline, bar, level, reset = _limit_display(status, now)
                detail = f"{reset} · {detail}"
        except (OSError, ValueError, TypeError, OverflowError):
            pass
    if limit_at and timedelta(0) <= now - limit_at <= timedelta(hours=5) and bar is None:
        headline, level = "⛔ 최근 한도 도달", "limit"
    return EngineUsage(
        engine_id,
        headline,
        detail,
        bar_percent=bar,
        level=level,
        extra={"done": done, "check": check, "fail": fail, "minutes": round(minutes, 1)},
    )

_gemini_lock = threading.Lock()
_gemini_next = 0.0
_gemini_rows = {}


def parse_gemini(output):
    rows = {}
    for line in output.splitlines():
        match = re.fullmatch(
            r"Gemini Models\s+(Weekly|Five Hour) Limit Remaining\s+(\d{1,3})%(?:\s+(\S+))?",
            line.strip(), re.I)
        if not match or int(match[2]) > 100:
            continue
        try:
            reset = datetime.fromisoformat(match[3].replace("Z", "+00:00")).timestamp() if match[3] else None
        except ValueError:
            continue
        rows["주간" if match[1].lower() == "weekly" else "5시간"] = (int(match[2]), reset)
    return rows


def _refresh_gemini():
    global _gemini_rows
    exe = Path.home() / "AppData/Local/agy/bin/agy.exe"
    try:
        result = subprocess.run(
            [str(exe) if exe.exists() else shutil.which("agy") or "agy", "usage"],
            capture_output=True, stdin=subprocess.DEVNULL, timeout=25, check=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        rows = parse_gemini(result.stdout.decode("utf8", "replace"))
    except (OSError, subprocess.SubprocessError):
        rows = {}
    with _gemini_lock:
        _gemini_rows = rows


def with_gemini(usage, now):
    global _gemini_next
    with _gemini_lock:
        if time.monotonic() >= _gemini_next:
            _gemini_next = time.monotonic() + 300
            threading.Thread(target=_refresh_gemini, daemon=True).start()
        rows = _gemini_rows
    remaining = {key: rows[key][0] for key in ("5시간", "주간")
                 if key in rows and (rows[key][1] is None or rows[key][1] > now.timestamp())}
    if remaining:
        used = 100 - min(remaining.values())
        usage.bar_percent = used
        usage.level = "limit" if used == 100 else "warn" if used >= 80 else "ok"
        prefix = "한도 도달 · " if used == 100 else ""
        usage.headline = prefix + "Gemini 잔여 " + " · ".join(
            f"{key} {value}%" for key, value in remaining.items())
    return usage