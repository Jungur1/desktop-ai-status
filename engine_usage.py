# -*- coding: utf-8 -*-
"""엔진별 사용량(한도·토큰·오늘 작업량) 요약 모듈 — 읽기 전용.

- Codex: ``~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl``의 마지막 ``token_count`` 이벤트에서
  5시간·주간 한도 사용률(rate_limits)과 세션 토큰을 읽는다. 파일 끝부분만 읽고 (mtime, size)로 캐싱한다.
- agy: ``agy usage``의 Gemini 5시간·주간 잔여율, claude-code: Claude OAuth usage API(/usage와 같은 값)를
  5분마다 조회해 Codex와 같은 형식("한도 5시간 N% · 주간 M%", "초기화 …")으로 표시한다.
- 위 조회가 안 되거나 qwen이면 감시자 루트 ``rate_limits.json``과 실행 기록(오늘 처리 건수·작업 시간·
  최근 한도 도달 메시지)으로 요약한다.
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
    details = [f"오늘 토큰 {format_tokens(status.today_tokens)} · 세션 {status.today_sessions}"]
    if today_done or today_minutes:
        details.append(f"요청 {today_done}건 · {_format_minutes(today_minutes)}")
    return EngineUsage("codex", headline, _join_reset(reset, " · ".join(details)), level, bar,
                       {"plan": status.plan_type})


def _join_reset(reset: str, rest: str) -> str:
    """초기화 시각과 나머지(오늘 토큰·작업량)는 줄을 나눠 표시한다."""
    if reset and rest:
        return f"{reset}\n{rest}"
    return reset or rest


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

# ── 외부 한도 조회(agy·claude-code) ─────────────────────────────────────
# 두 엔진 모두 5분마다 백그라운드 스레드로 조회하고, 결과는 Codex와 같은 LimitWindow로 바꿔
# _limit_display로 표시한다(헤드라인 "한도 5시간 N% · 주간 M%", 상세 "초기화 …").
LIMIT_REFRESH_SEC = 300
LIMIT_RETRY_SEC = 60  # 실패하면 1분 뒤 다시 시도(연속 실패 시 두 배씩, 최대 LIMIT_RETRY_MAX_SEC)
LIMIT_RETRY_MAX_SEC = 900
LIMIT_STALE_SEC = 600  # 마지막 성공 조회가 이보다 오래되면 "N분 전 조회"를 붙인다.
_limit_lock = threading.Lock()
_limit_next: Dict[str, float] = {}
_limit_rows: Dict[str, List[Tuple[float, int, Optional[float]]]] = {}  # (used%, window_min, resets_epoch)
_limit_checked: Dict[str, datetime] = {}
_limit_fail: Dict[str, int] = {}
_limit_error: Dict[str, str] = {}
_limit_cache_loaded = False


class LimitFetchError(Exception):
    """한도 조회 실패. retry_after(초)가 있으면 그만큼 기다린 뒤 다시 조회한다."""

    def __init__(self, message: str, retry_after: Optional[float] = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


def limit_cache_path() -> Path:
    """마지막으로 성공한 한도 조회 결과를 앱 data 폴더에 남긴다(업데이트·재시작 직후에도 바로 표시)."""
    return Path(__file__).resolve().parent / "data" / "limit_cache.json"


def _load_limit_cache_locked() -> None:
    global _limit_cache_loaded
    if _limit_cache_loaded:
        return
    _limit_cache_loaded = True
    try:
        raw = json.loads(limit_cache_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if not isinstance(raw, dict):
        return
    for engine_id, item in raw.items():
        if engine_id not in _LIMIT_FETCHERS or not isinstance(item, dict) or engine_id in _limit_rows:
            continue
        rows = []
        for row in item.get("rows") or []:
            try:
                used, minutes, reset = row
                rows.append((float(used), int(minutes), float(reset) if reset is not None else None))
            except (TypeError, ValueError):
                continue
        try:
            checked = datetime.fromisoformat(str(item.get("checked") or ""))
        except ValueError:
            continue
        if rows:
            _limit_rows[engine_id] = rows
            _limit_checked[engine_id] = checked


def _save_limit_cache_locked() -> None:
    data = {
        eid: {"rows": [list(r) for r in rows], "checked": _limit_checked[eid].isoformat(timespec="seconds")}
        for eid, rows in _limit_rows.items()
        if eid in _limit_checked
    }
    path = limit_cache_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass


_GEMINI_WINDOWS = {"five hour": ("5시간", 300), "weekly": ("주간", 10080)}


def parse_gemini(output):
    """``agy usage`` 출력에서 Gemini 모델 한도를 읽어 {라벨: (잔여%, 초기화 epoch)}로 돌려준다."""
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


def _gemini_windows(output: str) -> List[Tuple[float, int, Optional[float]]]:
    rows = parse_gemini(output)
    out = []
    for label, minutes in (("5시간", 300), ("주간", 10080)):
        if label in rows:
            remaining, reset = rows[label]
            out.append((100.0 - remaining, minutes, reset))
    return out


def _fetch_agy() -> List[Tuple[float, int, Optional[float]]]:
    exe = Path.home() / "AppData/Local/agy/bin/agy.exe"
    result = subprocess.run(
        [str(exe) if exe.exists() else shutil.which("agy") or "agy", "usage"],
        capture_output=True, stdin=subprocess.DEVNULL, timeout=25, check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return _gemini_windows(result.stdout.decode("utf8", "replace"))


def claude_credentials_path() -> Path:
    env = os.environ.get("CLAUDE_CONFIG_DIR", "").strip()
    base = Path(env).expanduser() if env and "\x00" not in env else Path.home() / ".claude"
    return base / ".credentials.json"


def parse_claude_usage(raw: Any) -> List[Tuple[float, int, Optional[float]]]:
    """Claude OAuth usage 응답(five_hour·seven_day)을 (사용률, 창 분, 초기화 epoch) 목록으로 바꾼다."""
    out = []
    if not isinstance(raw, dict):
        return out
    for key, minutes in (("five_hour", 300), ("seven_day", 10080)):
        item = raw.get(key)
        if not isinstance(item, dict):
            continue
        try:
            used = float(item.get("utilization"))
        except (TypeError, ValueError):
            continue
        reset = None
        text = str(item.get("resets_at") or "")
        if text:
            try:
                reset = datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
            except ValueError:
                reset = None
        out.append((max(0.0, min(100.0, used)), minutes, reset))
    return out


def _fetch_claude() -> List[Tuple[float, int, Optional[float]]]:
    """Claude Code 로그인 토큰으로 /api/oauth/usage(= /usage 화면과 같은 값)를 조회한다.

    토큰은 읽기만 하고 갱신·저장하지 않는다(만료면 Claude Code가 다음 실행 때 갱신).
    """
    import urllib.request

    with claude_credentials_path().open(encoding="utf-8") as f:
        oauth = json.load(f).get("claudeAiOauth") or {}
    token = str(oauth.get("accessToken") or "")
    expires = oauth.get("expiresAt")
    if not token:
        raise LimitFetchError("Claude Code 로그인 정보 없음")
    if isinstance(expires, (int, float)) and expires / 1000 <= time.time():
        # 토큰은 Claude Code가 다음 실행 때 갱신한다. 그때까지는 마지막 값을 보여 주고 자주 다시 본다.
        raise LimitFetchError("Claude 로그인 토큰 만료(Claude Code 실행 시 갱신)", retry_after=LIMIT_RETRY_SEC)
    req = urllib.request.Request(
        "https://api.anthropic.com/api/oauth/usage",
        headers={
            "Authorization": "Bearer " + token,
            "anthropic-beta": "oauth-2025-04-20",
            "Accept": "application/json",
            "User-Agent": "desktop-ai-status",
        },
    )
    import urllib.error

    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return parse_claude_usage(json.loads(resp.read(1_000_000).decode("utf-8")))
    except urllib.error.HTTPError as err:
        # 이 API는 같은 계정의 Claude Code 세션들과 호출 한도를 같이 써서 429가 자주 난다.
        try:
            retry_after = float(err.headers.get("retry-after") or 0) or None
        except (TypeError, ValueError):
            retry_after = None
        reason = {429: "조회 제한(429)", 401: "로그인 만료(401)", 403: "권한 없음(403)"}.get(err.code, f"HTTP {err.code}")
        raise LimitFetchError(reason, retry_after) from err


_LIMIT_FETCHERS = {"agy": _fetch_agy, "claude-code": _fetch_claude}


def _retry_delay(fails: int, retry_after: Optional[float]) -> float:
    delay = min(LIMIT_RETRY_MAX_SEC, LIMIT_RETRY_SEC * (2 ** max(0, fails - 1)))
    if retry_after:
        delay = max(delay, min(float(retry_after) + 1, LIMIT_RETRY_MAX_SEC))
    return delay


def _refresh_limits(engine_id: str) -> None:
    retry_after: Optional[float] = None
    error = ""
    try:
        rows = _LIMIT_FETCHERS[engine_id]()
        if not rows:
            error = "응답에 한도 없음"
    except LimitFetchError as exc:  # 이전 값을 유지하고 잠시 뒤 재시도
        rows, error, retry_after = None, str(exc), exc.retry_after
    except Exception as exc:  # 네트워크·CLI 오류
        rows, error = None, type(exc).__name__
    with _limit_lock:
        if rows:
            _limit_rows[engine_id] = rows
            _limit_checked[engine_id] = datetime.now()
            _limit_fail[engine_id] = 0
            _limit_error.pop(engine_id, None)
            _save_limit_cache_locked()
        else:
            fails = _limit_fail.get(engine_id, 0) + 1
            _limit_fail[engine_id] = fails
            _limit_error[engine_id] = error
            _limit_next[engine_id] = time.monotonic() + _retry_delay(fails, retry_after)


def apply_limit_rows(usage: EngineUsage, rows: List[Tuple[float, int, Optional[float]]], now: datetime) -> EngineUsage:
    """조회한 한도를 Codex와 같은 형식(헤드라인·막대·초기화 시각)으로 usage에 덮어쓴다."""
    windows = []
    for used, minutes, reset in rows:
        reset_dt = _epoch_to_local(reset) if reset else None
        win = LimitWindow(used_percent=used, window_minutes=minutes, resets_at=reset_dt)
        if reset_dt is not None and reset_dt <= now:  # 이미 초기화된 창
            win.used_percent, win.resets_at = 0.0, None
        windows.append(win)
    if not windows:
        return usage
    status = CodexStatus(found=True, primary=windows[0], secondary=windows[1] if len(windows) > 1 else None)
    headline, bar, level, reset = _limit_display(status, now)
    # 한도 막대가 생기면 실행 기록의 "최근 한도 도달" 문구 대신 실제 수치를 기준으로 한다.
    detail = usage.detail
    if usage.bar_percent is None and usage.level == "limit" and usage.extra:
        e = usage.extra
        detail = (f"오늘 {e.get('done', 0) + e.get('check', 0) + e.get('fail', 0)}건 · 작업 "
                  f"{_format_minutes(float(e.get('minutes') or 0))} · 완료 {e.get('done', 0)} · "
                  f"확인 {e.get('check', 0)} · 실패 {e.get('fail', 0)}")
    usage.headline = headline
    usage.bar_percent = bar
    usage.level = level
    usage.detail = _join_reset(reset, detail)
    return usage


def with_live_limits(engine_id: str, usage: EngineUsage, now: datetime) -> EngineUsage:
    """agy·claude-code 사용량 줄에 실시간 한도를 붙인다(조회는 백그라운드, 5분 간격)."""
    if engine_id not in _LIMIT_FETCHERS:
        return usage
    with _limit_lock:
        if time.monotonic() >= _limit_next.get(engine_id, 0.0):
            _limit_next[engine_id] = time.monotonic() + LIMIT_REFRESH_SEC
            threading.Thread(target=_refresh_limits, args=(engine_id,), daemon=True).start()
        _load_limit_cache_locked()
        rows = list(_limit_rows.get(engine_id, []))
        checked = _limit_checked.get(engine_id)
        error = _limit_error.get(engine_id, "")
    if not rows:
        if error and engine_id == "claude-code" and usage.bar_percent is None:
            usage.detail = _join_reset(f"한도 조회 실패: {error} · 곧 다시 시도", usage.detail)
        return usage
    usage = apply_limit_rows(usage, rows, now)
    note = stale_note(checked, now)
    if note:
        first, sep, rest = usage.detail.partition("\n")
        usage.detail = f"{first} · {note}{sep}{rest}" if first else note + sep + rest
    return usage


def stale_note(checked: Optional[datetime], now: datetime) -> str:
    """마지막 성공 조회가 오래됐으면 '(N분 전 조회)'를 돌려준다."""
    if checked is None:
        return ""
    age = (now - checked).total_seconds()
    if age < LIMIT_STALE_SEC:
        return ""
    minutes = int(age // 60)
    return f"{minutes // 60}시간 전 조회" if minutes >= 120 else f"{minutes}분 전 조회"


def with_gemini(usage, now):
    """하위 호환: agy 한도 표시."""
    return with_live_limits("agy", usage, now)
