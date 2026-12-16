# -*- coding: utf-8 -*-
"""PC 요청함 감시자(agy·claude-code·codex·qwen) 로그를 읽기 전용으로 읽어
기술 용어를 줄인 한국어 요약으로 정리하는 고성능 증분 파서 모듈.
"""

from __future__ import annotations

import copy
import json
import os
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

import app_config as cfg_mod
import engine_usage as eu


_APP_CFG = cfg_mod.load_config()
WATCHER_DEFS: List[Dict[str, Any]] = cfg_mod.resolve_watcher_defs(_APP_CFG)
DEFAULT_INBOX_DIR: Path = cfg_mod.discover_inbox_dir(_APP_CFG, WATCHER_DEFS)

MIN_QUEUE_SAMPLES = 3
INBOX_SCAN_TTL_SEC = 3.0
SESSION_INDEX_TTL_SEC = 15.0

AGY_BRAIN_DIR = Path.home() / ".gemini" / "antigravity-cli" / "brain"
CLAUDE_PROJECTS_DIR = Path.home() / ".claude" / "projects"

# 정규식 미리 컴파일
_UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_START_RE = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\s+(?:\[(q\d+)\]\s+)?START\s+(\S+)\s*$")
_END_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\s+(?:\[(q\d+)\]\s+)?END\s+(\S+)\s+exit=(\S+)\s+([\d.]+)min\s+status=(\S+)(?:\s+out=(.+))?$"
)
_EVENT_LINE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\s+(?:\[(q\d+)\]\s+)?(.+)$")
_FILENAME_META_RE = re.compile(r"^\d{8}-\d{4}-([^-]+)-(?:claude-code|agy|codex|qwen|[^-]+)-(.+)$")
_OUT_STAMP_RE = re.compile(r"^(\d{8}-\d{6})-out\.txt$")
_REQ_DATE_PREFIX_RE = re.compile(r"^\d{8}-")
_REQ_CREATED_PREFIX_RE = re.compile(r"^(\d{8})-(\d{4})-")
_REQ_RESULT_HEADER_RE = re.compile(r"^##\s*결과\s*$")
_FM_BLOCK_RE = re.compile(r"\A\ufeff?---\r?\n(.*?)\r?\n---", re.DOTALL)
_FM_LINE_RE = re.compile(r"^([^:#\s][^:]*):\s*(.*)$")
_FM_COMMENT_RE = re.compile(r"\s+#.*$")
_QUEUE_NUM_RE = re.compile(r"^\s*[qQ]?([1-9]\d*)\s*$")
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")
_MD_BOLD_RE = re.compile(r"\*\*(.+?)\*\*")
_MD_CODE_RE = re.compile(r"`([^`]+)`")
_WIN_PATH_RE = re.compile(r"[A-Za-z]:\\(?:[^\\/:*?\"<>|\r\n]+\\)+([^\\/:*?\"<>|\r\n\s]+)")
_PAREN_REQ_RE = re.compile(r"\(\d{8}-\d{4,6}-[^)]+\.(?:md|txt)\)")
_MD_HEADING_RE = re.compile(r"^#{1,6}\s*", re.MULTILINE)
_MULTI_SPACE_RE = re.compile(r"\s{2,}")
_TRACE_SKIP_RE = re.compile(r"^(at\s+\S+|Traceback|File \"|---|===)")
_LIMIT_RE = re.compile(r"hit your (\d+-hour|\w+) limit.*?(?:resets?\s+([^\r\n]+))?", re.IGNORECASE)
_RATE_LIMIT_RE = re.compile(r"rate\s*limit|too many requests|\bhttp\s*429\b|\bstatus\s*429\b")
_AGY_PROMPT_STAMP_RE = re.compile(
    r"inbox-watcher-agy[\\/]+runs(?:[\\/]+q\d+)?[\\/]+(\d{8}-\d{6})-prompt\.md", re.IGNORECASE
)
_AGY_REQ_HINT_RE = re.compile(r"00 요청함(?:\\+|/+)([^\\/\r\n\"`]+?\.md)")
_CLAUDE_TS_RE = re.compile(r'"timestamp"\s*:\s*"([^"]+)"')
_REQ_FILENAME_REF_RE = re.compile(r"\d{8}-\d{4}-[^\s`\"'\]<>|()]+?\.md")
_HANDOFF_HINT_RE = re.compile(r"이관|재투입|재요청|재발행|취소|대체|이전\s*파일|옛\s*파일|원본\s*요청")
_REQUEUE_SUFFIX_RE = re.compile(r"(?:재요청|재투입|재시도|이관본|이관|재발행)+$")

# 증분·캐시 저장소 (스레드 안전)
_CACHE_LOCK = threading.RLock()
_META_CACHE: Dict[str, Tuple[int, int, str, List[str]]] = {}
_CONFIG_CACHE: Dict[str, Tuple[int, int, Dict[str, object]]] = {}
_NAME_SET_CACHE: Dict[str, Tuple[int, int, Set[str]]] = {}
_OUT_SUMMARY_CACHE: Dict[str, Tuple[int, int, bool, str, List[str]]] = {}

# runs.log 증분 파싱 캐시: key -> dict(mtime_ns, size, offset, entries, open_by_file)
_RUNS_LOG_CACHE: Dict[str, Dict[str, Any]] = {}
# watcher-*.log 증분 파싱 캐시: key -> dict(mtime_ns, size, offset, extra, last_event)
_EVENTS_FILE_CACHE: Dict[str, Dict[str, Any]] = {}
# runs*.log 완료 소요 시간 증분 캐시: key -> dict(mtime_ns, size, offset, open_starts, results)
_DURATION_FILE_CACHE: Dict[str, Dict[str, Any]] = {}

# 세션 파일 메타 캐시 & 인덱스 TTL 캐시
_AGY_SESSION_CACHE: Dict[str, Tuple[int, int, Optional[datetime], str, str]] = {}
_CLAUDE_SESSION_CACHE: Dict[str, Tuple[int, int, Optional[datetime], bool, str]] = {}
_AGY_INDEX_STATE: Dict[str, Any] = {"ts": 0.0, "by_stamp": {}, "records": []}
_CLAUDE_INDEX_STATE: Dict[str, Dict[str, Any]] = {}
_RESOLVED_SESSION_CACHE: Dict[Tuple[str, str, str, str], Optional[str]] = {}

# 통합 요청함 스캔 캐시 (해소 인덱스 + 대기 요청을 단일 os.scandir로 처리)
_INBOX_FILE_CACHE: Dict[str, Tuple[int, int, Dict[str, str], str, Set[str]]] = {}
_INBOX_DIR_CACHE: Dict[str, Dict[str, Any]] = {}


def clear_caches() -> None:
    """테스트·설정 변경 시 모든 내부 캐시를 초기화한다."""
    with _CACHE_LOCK:
        _META_CACHE.clear()
        _CONFIG_CACHE.clear()
        _NAME_SET_CACHE.clear()
        _OUT_SUMMARY_CACHE.clear()
        _RUNS_LOG_CACHE.clear()
        _EVENTS_FILE_CACHE.clear()
        _DURATION_FILE_CACHE.clear()
        _AGY_SESSION_CACHE.clear()
        _CLAUDE_SESSION_CACHE.clear()
        _AGY_INDEX_STATE["ts"] = 0.0
        _AGY_INDEX_STATE["by_stamp"] = {}
        _AGY_INDEX_STATE["records"] = []
        _CLAUDE_INDEX_STATE.clear()
        _RESOLVED_SESSION_CACHE.clear()
        _INBOX_FILE_CACHE.clear()
        _INBOX_DIR_CACHE.clear()


@dataclass
class DurationStats:
    avg_min: Optional[float]
    sample_count: int
    scope_label: str
    is_fallback: bool = False

    @property
    def has_estimate(self) -> bool:
        return self.avg_min is not None and self.sample_count > 0


@dataclass
class RunEntry:
    watcher_id: str
    watcher_label: str
    req_filename: str
    title: str
    sender: str
    status: str  # 진행중 | 대기 | 완료 | 확인필요 | 실패 | 정리됨 | 제외 | 안내
    stage: str
    summary: str
    start_time: Optional[datetime]
    end_time: Optional[datetime] = None
    duration_min: Optional[float] = None
    exit_code: Optional[str] = None
    out_file: Optional[Path] = None
    err_file: Optional[Path] = None
    raw_output: str = ""
    detail_lines: List[str] = field(default_factory=list)
    queue_tag: str = ""
    watcher_base_label: str = ""
    session_id: Optional[str] = None
    work_dir: Optional[Path] = None
    base_work_dir: Optional[Path] = None
    cli_path: Optional[str] = None
    queue_position: Optional[int] = None
    elapsed_sec: Optional[int] = None
    est_start_time: Optional[datetime] = None
    est_end_time: Optional[datetime] = None
    est_remaining_sec: Optional[int] = None
    est_overrun_sec: Optional[int] = None
    est_avg_min: Optional[float] = None
    est_sample_count: int = 0
    est_scope_label: str = ""
    eta_short: str = ""
    eta_detail: str = ""

    @property
    def sort_key(self) -> datetime:
        return self.start_time or self.end_time or datetime.min

    @property
    def queue_display(self) -> str:
        if self.queue_tag:
            return self.queue_tag.upper()
        return "-" if self.watcher_id == "codex" else "이전"

    @property
    def can_resume(self) -> bool:
        if self.watcher_id == "codex":
            return self.status in ("진행중", "완료", "실패", "확인필요") and cfg_mod.is_valid_uuid(self.session_id)
        return (
            self.watcher_id in ("agy", "claude-code")
            and self.status not in ("제외", "안내", "대기", "정리됨")
            and bool(self.req_filename)
        )


@dataclass
class WatcherSnapshot:
    watcher_id: str
    label: str
    root_dir: Path
    exists: bool
    paused: bool
    running: bool
    state_label: str  # 처리중 | 대기 | 대기열 | 완료 | 확인필요 | 실패 | 일시정지 | 폴더 없음
    current_run: Optional[RunEntry]
    latest_run: Optional[RunEntry]
    today_done: int
    today_check: int
    today_fail: int
    today_running: int
    last_event_text: str
    queue_tag: str = ""
    queue_label: str = ""
    watcher_base_label: str = ""
    log_dir: Optional[Path] = None
    total_entries: int = 0
    pending_runs: List[RunEntry] = field(default_factory=list)
    duration_stats: Optional[DurationStats] = None
    engine_duration_stats: Optional[DurationStats] = None
    engine_usage: Optional["eu.EngineUsage"] = None

    @property
    def card_key(self) -> str:
        return f"{self.watcher_id}:{self.queue_tag}" if self.queue_tag else self.watcher_id


def _stat_sig(path: Optional[Path]) -> Optional[Tuple[int, int]]:
    if not path:
        return None
    try:
        st = path.stat()
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def _read_text_safe(path: Optional[Path], max_bytes: int = 128_000) -> str:
    if not path:
        return ""
    try:
        size = path.stat().st_size
        with open(path, "rb") as f:
            if size > max_bytes:
                f.seek(size - max_bytes)
            data = f.read()
        return data.decode("utf-8", errors="replace").lstrip("\ufeff")
    except OSError:
        return ""


def _read_head_safe(path: Optional[Path], max_bytes: int = 8_192) -> str:
    if not path:
        return ""
    try:
        with open(path, "rb") as f:
            data = f.read(max_bytes)
        return data.decode("utf-8", errors="replace").lstrip("\ufeff")
    except OSError:
        return ""


def load_run_raw_output(entry: RunEntry, max_bytes: int = 128_000) -> str:
    """상세 창에서 '원본 출력 함께 보기'가 켜졌을 때만 출력 파일을 지연 로드한다."""
    if entry.raw_output:
        return entry.raw_output
    out_text = _read_text_safe(entry.out_file, max_bytes=max_bytes) if entry.out_file else ""
    if out_text:
        return out_text
    return _read_text_safe(entry.err_file, max_bytes=max_bytes) if entry.err_file else ""


def _parse_dt(text: str) -> Optional[datetime]:
    try:
        return datetime.strptime(text.strip(), "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None


def _parse_iso_local(text: str) -> Optional[datetime]:
    if not text:
        return None
    s = text.strip()
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is not None:
            dt = dt.astimezone().replace(tzinfo=None)
        return dt
    except ValueError:
        return None


def _load_watcher_config(root_dir: Path) -> Dict[str, object]:
    cfg_path = root_dir / "config.json"
    key = str(cfg_path)
    sig = _stat_sig(cfg_path)
    if sig is None:
        return {}
    mtime_ns, size = sig
    cached = _CONFIG_CACHE.get(key)
    if cached and cached[0] == mtime_ns and cached[1] == size:
        return cached[2]
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
        if isinstance(data, dict):
            _CONFIG_CACHE[key] = (mtime_ns, size, data)
            return data
    except (OSError, ValueError):
        pass
    return {}


def _encode_claude_project_dir(work_dir: Path) -> str:
    return re.sub(r"[:\\/]", "-", str(work_dir))


def _queue_work_dir(root_dir: Path, queue_tag: str) -> Optional[Path]:
    if not queue_tag:
        return None
    cfg = _load_watcher_config(root_dir)
    ws_root_str = str(cfg.get("workspaceRoot", "")).strip()
    ws_root = Path(ws_root_str) if ws_root_str else (root_dir / "workspaces")
    q_dir = ws_root / queue_tag.lower()
    return q_dir if q_dir.is_dir() else None


def _refresh_agy_session_index(force: bool = False) -> Tuple[Dict[str, str], List[Tuple[str, Optional[datetime], str, str]]]:
    """AGY 세션 폴더를 TTL 간격으로 1회만 os.scandir해 O(1) 조회 인덱스를 구축한다."""
    now_m = time.monotonic()
    if not force and (now_m - float(_AGY_INDEX_STATE["ts"])) < SESSION_INDEX_TTL_SEC:
        return _AGY_INDEX_STATE["by_stamp"], _AGY_INDEX_STATE["records"]

    by_stamp: Dict[str, str] = {}
    records: List[Tuple[str, Optional[datetime], str, str]] = []
    if not AGY_BRAIN_DIR.exists():
        _AGY_INDEX_STATE.update({"ts": now_m, "by_stamp": by_stamp, "records": records})
        return by_stamp, records

    try:
        with os.scandir(AGY_BRAIN_DIR) as it:
            for de in it:
                if not de.is_dir():
                    continue
                uuid_str = de.name
                if not _UUID_RE.match(uuid_str):
                    continue
                transcript = Path(de.path) / ".system_generated" / "logs" / "transcript.jsonl"
                sig = _stat_sig(transcript)
                if sig is None:
                    continue
                mtime_ns, size = sig
                cached = _AGY_SESSION_CACHE.get(uuid_str)
                if cached and cached[0] == mtime_ns and cached[1] == size:
                    created_dt, prompt_stamp, req_hint = cached[2], cached[3], cached[4]
                else:
                    created_dt = None
                    prompt_stamp = ""
                    req_hint = ""
                    try:
                        with open(transcript, "rb") as f:
                            head = f.read(24_576).decode("utf-8", errors="replace")
                        first_line = head.splitlines()[0] if head else ""
                        if first_line:
                            obj = json.loads(first_line)
                            created_dt = _parse_iso_local(str(obj.get("created_at", "")))
                            content = str(obj.get("content", ""))
                            mp = _AGY_PROMPT_STAMP_RE.search(content)
                            if mp:
                                prompt_stamp = mp.group(1)
                        mr = _AGY_REQ_HINT_RE.search(head)
                        if mr:
                            req_hint = mr.group(1)
                    except (OSError, ValueError):
                        pass
                    _AGY_SESSION_CACHE[uuid_str] = (mtime_ns, size, created_dt, prompt_stamp, req_hint)

                if prompt_stamp:
                    by_stamp[prompt_stamp] = uuid_str
                records.append((uuid_str, created_dt, prompt_stamp, req_hint))
    except OSError:
        pass

    _AGY_INDEX_STATE.update({"ts": now_m, "by_stamp": by_stamp, "records": records})
    return by_stamp, records


def _find_agy_session_id(entry: RunEntry) -> Optional[str]:
    if not AGY_BRAIN_DIR.exists():
        return None

    target_stamp = ""
    if entry.out_file:
        m = _OUT_STAMP_RE.match(entry.out_file.name)
        if m:
            target_stamp = m.group(1)
    if not target_stamp and entry.start_time:
        target_stamp = entry.start_time.strftime("%Y%m%d-%H%M%S")

    by_stamp, records = _refresh_agy_session_index()
    if target_stamp and target_stamp in by_stamp:
        return by_stamp[target_stamp]

    best_id: Optional[str] = None
    best_score = -1.0
    for uuid_str, created_dt, prompt_stamp, req_hint in records:
        score = -1.0
        diff_sec = abs((created_dt - entry.start_time).total_seconds()) if (created_dt and entry.start_time) else None
        if entry.req_filename and req_hint and req_hint == entry.req_filename:
            if diff_sec is None or diff_sec <= 180:
                score = 200.0 - (diff_sec or 0.0)
        elif prompt_stamp and diff_sec is not None and diff_sec <= 30:
            score = 100.0 - diff_sec
        if score > best_score:
            best_score = score
            best_id = uuid_str
    return best_id


def _refresh_claude_session_index(proj_dir: Path, force: bool = False) -> List[Tuple[str, Optional[datetime], bool, str]]:
    key = str(proj_dir)
    now_m = time.monotonic()
    state = _CLAUDE_INDEX_STATE.get(key)
    if state and not force and (now_m - float(state["ts"])) < SESSION_INDEX_TTL_SEC:
        return state["records"]

    records: List[Tuple[str, Optional[datetime], bool, str]] = []
    if not proj_dir.exists():
        _CLAUDE_INDEX_STATE[key] = {"ts": now_m, "records": records}
        return records

    try:
        with os.scandir(proj_dir) as it:
            for de in it:
                if not de.is_file() or not de.name.endswith(".jsonl"):
                    continue
                uuid_str = de.name[:-6]
                if not _UUID_RE.match(uuid_str):
                    continue
                try:
                    st = de.stat(follow_symlinks=False)
                except OSError:
                    continue
                mtime_ns, size = st.st_mtime_ns, st.st_size
                cached = _CLAUDE_SESSION_CACHE.get(uuid_str)
                if cached and cached[0] == mtime_ns and cached[1] == size:
                    start_dt, is_inbox, head_text = cached[2], cached[3], cached[4]
                else:
                    start_dt = None
                    is_inbox = False
                    head_text = ""
                    try:
                        with open(de.path, "rb") as f:
                            head_text = f.read(49_152).decode("utf-8", errors="replace")
                        is_inbox = "Process the inbox request" in head_text
                        for line in head_text.splitlines()[:12]:
                            m_ts = _CLAUDE_TS_RE.search(line)
                            if m_ts:
                                dt = _parse_iso_local(m_ts.group(1))
                                if dt and (start_dt is None or dt < start_dt):
                                    start_dt = dt
                    except OSError:
                        pass
                    _CLAUDE_SESSION_CACHE[uuid_str] = (mtime_ns, size, start_dt, is_inbox, head_text)
                records.append((uuid_str, start_dt, is_inbox, head_text))
    except OSError:
        pass

    _CLAUDE_INDEX_STATE[key] = {"ts": now_m, "records": records}
    return records


def _find_claude_session_id_in(entry: RunEntry, work_dir: Path) -> Optional[str]:
    proj_dir = CLAUDE_PROJECTS_DIR / _encode_claude_project_dir(work_dir)
    if not proj_dir.exists():
        return None

    records = _refresh_claude_session_index(proj_dir)
    best_id: Optional[str] = None
    best_score = -1.0
    for uuid_str, start_dt, is_inbox, head_text in records:
        if not start_dt or not entry.start_time:
            continue
        diff_sec = abs((start_dt - entry.start_time).total_seconds())
        if diff_sec > 180:
            continue
        score = -1.0
        if entry.req_filename and entry.req_filename in head_text:
            score = 200.0 - diff_sec
        elif is_inbox and diff_sec <= 45:
            score = 100.0 - diff_sec
        if score > best_score:
            best_score = score
            best_id = uuid_str
    return best_id


def _find_claude_session_id(entry: RunEntry) -> Optional[str]:
    if not CLAUDE_PROJECTS_DIR.exists():
        return None
    candidates: List[Path] = []
    for d in (entry.work_dir, entry.base_work_dir, Path.home() / "Desktop"):
        if d and d not in candidates:
            candidates.append(d)
    for cand in candidates:
        found = _find_claude_session_id_in(entry, cand)
        if found:
            if entry.work_dir != cand:
                entry.work_dir = cand
            return found
    return None


def resolve_session_id(entry: RunEntry) -> Optional[str]:
    if entry.watcher_id == "codex":
        # Only trust the CLI header, never a session ID quoted in the transcript.
        path = entry.err_file
        if not path or (entry.queue_tag and path.parent.name != entry.queue_tag):
            return None
        if not entry.end_time and entry.start_time and path.name != entry.start_time.strftime("%Y%m%d-%H%M%S-err.txt"):
            return None
        try:
            with path.open("rb") as stream:
                lines = stream.read(4096).decode("utf-8-sig", "replace").splitlines()
        except OSError:
            return None
        cwd = None
        for line in lines[:24]:
            if line in ("user", "assistant", "developer", "system"):
                break
            if line.startswith("workdir: "):
                cwd = Path(line[9:].strip())
            if line.startswith("session id: "):
                sid = line[12:].strip()
                if cfg_mod.is_valid_uuid(sid):
                    if cwd and cwd.is_absolute():
                        entry.work_dir = cwd
                    return sid
                break
        return None
    if not entry.can_resume:
        return None
    cache_key = (
        entry.watcher_id,
        entry.req_filename,
        entry.start_time.isoformat() if entry.start_time else "",
        entry.out_file.name if entry.out_file else "",
    )
    # 완료된 항목은 한 번 찾았거나 탐색을 마쳤으면 재탐색하지 않는다.
    if entry.status != "진행중" and cache_key in _RESOLVED_SESSION_CACHE:
        return _RESOLVED_SESSION_CACHE[cache_key]

    found: Optional[str] = None
    if entry.watcher_id == "agy":
        found = _find_agy_session_id(entry)
    elif entry.watcher_id == "claude-code":
        found = _find_claude_session_id(entry)

    if found or entry.status != "진행중":
        _RESOLVED_SESSION_CACHE[cache_key] = found
    return found


def _parse_filename_meta(req_filename: str) -> Tuple[str, str]:
    stem = req_filename[:-3] if req_filename.endswith(".md") else req_filename
    m = _FILENAME_META_RE.match(stem)
    if m:
        return m.group(1), m.group(2)
    parts = stem.split("-")
    if len(parts) >= 4:
        return parts[2], "-".join(parts[3:])
    return "", stem


def _get_request_meta(req_filename: str, inbox_dir: Path = DEFAULT_INBOX_DIR) -> Tuple[str, str, List[str]]:
    sender, fallback_title = _parse_filename_meta(req_filename)
    req_path = inbox_dir / req_filename
    sig = _stat_sig(req_path)
    if sig is None:
        return sender, fallback_title, []
    mtime_ns, size = sig
    cache_key = f"{inbox_dir}|{req_filename}"
    cached = _META_CACHE.get(cache_key)
    if cached and cached[0] == mtime_ns and cached[1] == size:
        return sender, cached[2], cached[3]

    text = _read_text_safe(req_path, max_bytes=32_768)
    title = fallback_title
    result_lines: List[str] = []
    in_result = False
    for line in text.splitlines():
        s = line.strip()
        if title == fallback_title and s.startswith("# "):
            t = s[2:].strip()
            if t:
                title = t
        if _REQ_RESULT_HEADER_RE.match(s):
            in_result = True
            continue
        if in_result:
            if s.startswith("## "):
                break
            cleaned = _clean_markdown(s).strip(" -•*\t")
            if cleaned:
                result_lines.append(cleaned)
    trimmed = result_lines[:8]
    _META_CACHE[cache_key] = (mtime_ns, size, title, trimmed)
    return sender, title, trimmed


def _get_request_title(req_filename: str, inbox_dir: Path = DEFAULT_INBOX_DIR) -> Tuple[str, str]:
    sender, title, _ = _get_request_meta(req_filename, inbox_dir)
    return sender, title


def _clean_markdown(text: str) -> str:
    if not text:
        return ""
    text = _MD_LINK_RE.sub(r"\1", text)
    text = _MD_BOLD_RE.sub(r"\1", text)
    text = _MD_CODE_RE.sub(r"\1", text)
    text = _WIN_PATH_RE.sub(r"\1", text)
    text = _PAREN_REQ_RE.sub("", text)
    text = _MD_HEADING_RE.sub("", text)
    text = _MULTI_SPACE_RE.sub(" ", text)
    return text.strip()


def translate_known_message(raw: str) -> Optional[str]:
    if not raw:
        return None
    low = raw.lower()
    m = _LIMIT_RE.search(raw)
    if m:
        reset = (m.group(2) or "").strip()
        if reset:
            reset_kr = reset.replace("(Asia/Seoul)", "").strip()
            return f"클로드 사용 한도에 도달해 중단됨 (초기화: {reset_kr})"
        return "클로드 사용 한도에 도달해 중단됨"

    if _RATE_LIMIT_RE.search(low):
        return "요청 한도 초과로 잠시 막힘"
    if "authentication" in low or "unauthorized" in low or "invalid api key" in low or "not logged in" in low:
        return "로그인 또는 인증이 필요해 중단됨"
    if "timed out" in low or "timeout" in low:
        return "제한 시간 초과로 중단됨"
    if "network" in low or "econnrefused" in low or "enotfound" in low or "connection refused" in low:
        return "네트워크 연결 문제로 중단됨"
    if "permission denied" in low or "eacces" in low or "액세스가 거부" in raw:
        return "접근 권한 문제로 중단됨"
    if "no such file" in low or "enoent" in low or "cannot find" in low:
        return "필요한 파일을 찾지 못해 중단됨"
    return None


def summarize_output(out_text: str, err_text: str, is_error: bool = False) -> Tuple[str, List[str]]:
    combined = (out_text or "").strip()
    err_clean = (err_text or "").strip()

    known = None
    if is_error or (not combined and err_clean) or len(combined) < 220:
        known = translate_known_message(combined) or translate_known_message(err_clean)

    lines: List[str] = []
    source_text = combined if combined else err_clean
    for raw_line in source_text.splitlines():
        cleaned = _clean_markdown(raw_line).strip(" -•*\t")
        if not cleaned:
            continue
        if _TRACE_SKIP_RE.match(cleaned):
            continue
        lines.append(cleaned)
        if len(lines) >= 12:
            break

    if known:
        detail = [known] + [ln for ln in lines[:6] if ln != known]
        return known, detail

    if not lines:
        return "", []

    first = lines[0]
    if len(first) > 90:
        first = first[:87] + "..."
    return first, lines[:8]


def _summarize_output_files_cached(
    out_path: Optional[Path],
    err_path: Optional[Path],
    is_error: bool,
) -> Tuple[str, List[str]]:
    """완료된 실행의 -out.txt/-err.txt 요약을 (mtime_ns, size) 캐시로 반환한다."""
    out_sig = _stat_sig(out_path)
    err_sig = _stat_sig(err_path)
    if out_sig is None and err_sig is None:
        return "", []
    cache_key = f"{out_path or ''}|{err_path or ''}"
    combined_mtime = (out_sig[0] if out_sig else 0) ^ (err_sig[0] if err_sig else 0)
    combined_size = (out_sig[1] if out_sig else 0) + (err_sig[1] if err_sig else 0)
    cached = _OUT_SUMMARY_CACHE.get(cache_key)
    if cached and cached[0] == combined_mtime and cached[1] == combined_size and cached[2] == is_error:
        return cached[3], cached[4]

    out_text = _read_text_safe(out_path) if out_sig is not None else ""
    err_text = _read_text_safe(err_path) if err_sig is not None else ""
    one_line, detail_lines = summarize_output(out_text, err_text, is_error=is_error)
    _OUT_SUMMARY_CACHE[cache_key] = (combined_mtime, combined_size, is_error, one_line, detail_lines)
    return one_line, detail_lines


def _find_live_output_files(
    root_dir: Path,
    start_dt: Optional[datetime],
    queue_tag: str = "",
) -> Tuple[Optional[Path], Optional[Path]]:
    search_dirs: List[Path] = []
    if queue_tag:
        q_dir = root_dir / "runs" / queue_tag
        if q_dir.exists():
            search_dirs.append(q_dir)
    base_runs = root_dir / "runs"
    if base_runs.exists():
        search_dirs.append(base_runs)
    if not search_dirs:
        return None, None

    for runs_dir in search_dirs:
        if start_dt:
            stamp = start_dt.strftime("%Y%m%d-%H%M%S")
            exact_out = runs_dir / f"{stamp}-out.txt"
            exact_err = runs_dir / f"{stamp}-err.txt"
            if exact_out.exists() or exact_err.exists():
                return (exact_out if exact_out.exists() else None), (exact_err if exact_err.exists() else None)

        candidates: List[Tuple[float, Path]] = []
        try:
            with os.scandir(runs_dir) as it:
                for de in it:
                    if de.is_file() and de.name.endswith("-out.txt"):
                        try:
                            candidates.append((de.stat(follow_symlinks=False).st_mtime, Path(de.path)))
                        except OSError:
                            continue
        except OSError:
            continue

        candidates.sort(key=lambda item: item[0], reverse=True)
        for _, cand in candidates[:5]:
            if start_dt:
                m = _OUT_STAMP_RE.match(cand.name)
                if m:
                    try:
                        cdt = datetime.strptime(m.group(1), "%Y%m%d-%H%M%S")
                        if abs((cdt - start_dt).total_seconds()) <= 15:
                            err_p = cand.with_name(f"{m.group(1)}-err.txt")
                            return cand, (err_p if err_p.exists() else None)
                    except ValueError:
                        pass
    return None, None


def _format_elapsed(start_dt: Optional[datetime], now: datetime) -> str:
    if not start_dt:
        return ""
    secs = max(0, int((now - start_dt).total_seconds()))
    mins, rem = divmod(secs, 60)
    if mins > 0:
        return f"{mins}분 {rem}초 경과"
    return f"{rem}초 경과"


def _infer_running_stage(out_text: str, err_text: str, start_dt: Optional[datetime], now: datetime) -> Tuple[str, str]:
    elapsed = _format_elapsed(start_dt, now)
    if not out_text.strip() and not err_text.strip():
        stage = f"요청 분석·작업 수행 중 ({elapsed})" if elapsed else "요청 분석·작업 수행 중"
        summary = "백그라운드에서 작업을 진행하고 있으며, 마무리되면 결과가 기록됩니다."
        return stage, summary

    one_line, lines = summarize_output(out_text, err_text)
    last_line = lines[-1] if lines else one_line
    low = (out_text + "\n" + err_text).lower()

    if any(k in low for k in ("테스트", "test", "검증", "확인 중", "waiting")):
        base_stage = "동작 확인·검증 중"
    elif any(k in low for k in ("수정", "변경", "저장", "작성", "fixed", "updated")):
        base_stage = "파일 수정·정리 중"
    elif any(k in low for k in ("알림", "완료", "마감")):
        base_stage = "결과 보고 마무리 중"
    else:
        base_stage = "실시간 작업 진행 중"

    stage = f"{base_stage} ({elapsed})" if elapsed else base_stage
    summary = last_line or one_line or "작업을 진행 중입니다."
    if len(summary) > 90:
        summary = summary[:87] + "..."
    return stage, summary


def _read_incremental_lines(path: Path, prev_offset: int, max_initial_bytes: int) -> Tuple[List[str], int]:
    """파일의 이전 읽기 위치(prev_offset) 이후 새로 추가된 줄만 읽는다."""
    try:
        size = path.stat().st_size
        if size < prev_offset:
            prev_offset = 0
        with open(path, "rb") as f:
            if prev_offset == 0 and size > max_initial_bytes:
                f.seek(size - max_initial_bytes)
                f.readline()  # 잘린 첫 줄 건너뛰기
                data = f.read()
                new_offset = f.tell()
            else:
                f.seek(prev_offset)
                data = f.read()
                new_offset = prev_offset + len(data)
        if not data:
            return [], new_offset
        # 마지막 개행 이전까지만 완전한 줄로 처리해 쓰기 중인 반쪽 줄을 보존한다.
        last_nl = data.rfind(b"\n")
        if last_nl == -1:
            # 아직 줄바꿈이 없더라도 파일 끝 단일 줄이면 그대로 읽되 오프셋은 유지하지 않고 소비
            text = data.decode("utf-8", errors="replace").lstrip("\ufeff")
            return text.splitlines(), new_offset
        complete = data[: last_nl + 1]
        trailing = len(data) - (last_nl + 1)
        if trailing > 0:
            new_offset -= trailing
        text = complete.decode("utf-8", errors="replace").lstrip("\ufeff")
        return text.splitlines(), new_offset
    except OSError:
        return [], prev_offset


def _parse_single_runs_log(
    watcher_id: str,
    watcher_label: str,
    root_dir: Path,
    runs_log: Path,
    queue_tag: str,
    now: datetime,
    inbox_dir: Path,
    work_dir: Optional[Path],
    cli_path: Optional[str],
) -> List[RunEntry]:
    sig = _stat_sig(runs_log)
    if sig is None:
        return []
    mtime_ns, size = sig
    cache_key = f"{runs_log}|{queue_tag}|{inbox_dir}"

    state = _RUNS_LOG_CACHE.get(cache_key)
    if state is None or size < int(state.get("offset", 0)):
        state = {
            "mtime_ns": -1,
            "size": -1,
            "offset": 0,
            "entries": [],
            "open_by_file": {},
        }
        _RUNS_LOG_CACHE[cache_key] = state

    entries: List[RunEntry] = state["entries"]
    open_by_file: Dict[str, RunEntry] = state["open_by_file"]

    if state["mtime_ns"] != mtime_ns or state["size"] != size:
        new_lines, new_offset = _read_incremental_lines(runs_log, int(state["offset"]), max_initial_bytes=256_000)
        state["offset"] = new_offset
        state["mtime_ns"] = mtime_ns
        state["size"] = size

        q_work_dir = _queue_work_dir(root_dir, queue_tag) or work_dir
        for raw_line in new_lines:
            line = raw_line.strip()
            if not line:
                continue

            ms = _START_RE.match(line)
            if ms:
                dt = _parse_dt(ms.group(1))
                q_tag = (ms.group(2) or queue_tag).lower()
                req_name = ms.group(3)
                sender, title = _get_request_title(req_name, inbox_dir)
                disp_label = f"{watcher_label} {q_tag.upper()}" if q_tag else f"{watcher_label} (이전)"
                entry = RunEntry(
                    watcher_id=watcher_id,
                    watcher_label=disp_label,
                    req_filename=req_name,
                    title=title,
                    sender=sender,
                    status="진행중",
                    stage="요청 접수·작업 시작",
                    summary="작업을 시작했습니다.",
                    start_time=dt,
                    queue_tag=q_tag,
                    watcher_base_label=watcher_label,
                    work_dir=_queue_work_dir(root_dir, q_tag) or q_work_dir,
                    base_work_dir=work_dir,
                    cli_path=cli_path,
                )
                prev = open_by_file.get(req_name)
                if prev is not None:
                    prev.status = "실패"
                    prev.stage = "중단됨 (종료 기록 없이 재시작됨)"
                    prev.summary = "감시자가 종료 기록 없이 멈춰 같은 요청을 다시 집었습니다."
                    prev.end_time = dt
                entries.append(entry)
                open_by_file[req_name] = entry
                continue

            me = _END_RE.match(line)
            if me:
                dt = _parse_dt(me.group(1))
                q_tag = (me.group(2) or queue_tag).lower()
                req_name = me.group(3)
                exit_code = me.group(4)
                try:
                    dur = float(me.group(5))
                except ValueError:
                    dur = None
                raw_status = me.group(6)
                out_str = (me.group(7) or "").strip()
                out_path = Path(out_str) if out_str else None
                err_path = None
                if out_path and out_path.name.endswith("-out.txt"):
                    cand_err = out_path.with_name(out_path.name.replace("-out.txt", "-err.txt"))
                    if cand_err.exists():
                        err_path = cand_err

                entry = open_by_file.pop(req_name, None)
                if entry is None:
                    sender, title = _get_request_title(req_name, inbox_dir)
                    disp_label = f"{watcher_label} {q_tag.upper()}" if q_tag else f"{watcher_label} (이전)"
                    entry = RunEntry(
                        watcher_id=watcher_id,
                        watcher_label=disp_label,
                        req_filename=req_name,
                        title=title,
                        sender=sender,
                        status="완료",
                        stage="",
                        summary="",
                        start_time=dt,
                        queue_tag=q_tag,
                        watcher_base_label=watcher_label,
                        work_dir=_queue_work_dir(root_dir, q_tag) or q_work_dir,
                        base_work_dir=work_dir,
                        cli_path=cli_path,
                    )
                    entries.append(entry)

                entry.end_time = dt
                entry.duration_min = dur
                entry.exit_code = exit_code
                entry.out_file = out_path
                entry.err_file = err_path
                entry.raw_output = ""  # 지연 로드 (메모리 절감)

                is_err = not (raw_status in ("완료", "확인필요") and exit_code == "0")
                one_line, detail_lines = _summarize_output_files_cached(out_path, err_path, is_err)

                _, _, req_results = _get_request_meta(req_name, inbox_dir)
                if not is_err and req_results:
                    one_line = req_results[0]
                    if len(one_line) > 90:
                        one_line = one_line[:87] + "..."
                    detail_lines = req_results
                entry.detail_lines = detail_lines

                dur_str = f"{dur:g}분 소요" if dur is not None else ""
                if raw_status == "완료" and exit_code == "0":
                    entry.status = "완료"
                    entry.stage = f"작업 완료 ({dur_str})" if dur_str else "작업 완료"
                    entry.summary = one_line or "요청을 정상적으로 마쳤습니다."
                elif raw_status == "확인필요":
                    entry.status = "확인필요"
                    entry.stage = f"확인 필요 ({dur_str})" if dur_str else "확인 필요"
                    entry.summary = one_line or "직접 확인이나 결정이 필요해 멈췄습니다."
                elif exit_code == "TIMEOUT":
                    entry.status = "실패"
                    entry.stage = f"시간 초과 중단 ({dur_str})" if dur_str else "시간 초과 중단"
                    entry.summary = one_line or "제한 시간을 넘겨 자동으로 중단했습니다."
                else:
                    entry.status = "실패"
                    entry.stage = f"실행 실패 ({dur_str})" if dur_str else "실행 실패"
                    entry.summary = one_line or "작업을 끝내지 못하고 중단했습니다."

                entry.session_id = resolve_session_id(entry)

    # 아직 END가 없는 실행(진행 중)만 실시간 갱신
    if open_by_file:
        lock_file = root_dir / (f"watcher-{queue_tag}.lock" if queue_tag else "watcher.lock")
        lock_exists = lock_file.exists()
        for entry in open_by_file.values():
            if entry.out_file is None and entry.err_file is None:
                out_p, err_p = _find_live_output_files(root_dir, entry.start_time, entry.queue_tag)
                entry.out_file = out_p
                entry.err_file = err_p
            out_text = _read_text_safe(entry.out_file, max_bytes=32_768) if entry.out_file else ""
            err_text = _read_text_safe(entry.err_file, max_bytes=32_768) if entry.err_file else ""
            entry.raw_output = out_text if out_text else err_text
            _, detail_lines = summarize_output(out_text, err_text)
            entry.detail_lines = detail_lines

            if lock_exists:
                entry.status = "진행중"
                stage, summary = _infer_running_stage(out_text, err_text, entry.start_time, now)
                entry.stage = stage
                entry.summary = summary
            else:
                entry.status = "실패"
                entry.stage = "중단됨 (종료 기록 없음)"
                one_line, _ = summarize_output(out_text, err_text)
                entry.summary = one_line or "작업이 정상적으로 마무리되지 않고 멈췄습니다."
            if entry.session_id is None:
                entry.session_id = resolve_session_id(entry)

    # 캐시된 원본을 직접 변형하지 않도록 얕은 복제본 반환 (reconcile/ETA가 호출마다 갱신)
    out_entries: List[RunEntry] = []
    for e in entries:
        cloned = copy.copy(e)
        if cloned.session_id is None and cloned.can_resume:
            cloned.session_id = resolve_session_id(cloned)
            e.session_id = cloned.session_id
        out_entries.append(cloned)
    return out_entries


def _get_watcher_runtime_info(watcher_id: str, root_dir: Path) -> Tuple[Path, Optional[str]]:
    cfg = _load_watcher_config(root_dir)
    work_dir_str = str(cfg.get("workDir", "")).strip()
    work_dir = Path(work_dir_str) if work_dir_str else (Path.home() / "Desktop")
    cli_key = "agy" if watcher_id == "agy" else ("claude" if watcher_id == "claude-code" else "")
    if watcher_id == "codex" and cfg.get("codex") != "auto":
        cli_key = "codex"
    cli_path = str(cfg.get(cli_key, "")).strip() if cli_key else None
    return work_dir, cli_path


def _parse_single_event_file(
    watcher_id: str,
    watcher_label: str,
    log_path: Path,
    queue_tag: str,
    inbox_dir: Path,
) -> Tuple[List[RunEntry], str]:
    sig = _stat_sig(log_path)
    if sig is None:
        return [], ""
    mtime_ns, size = sig
    cache_key = f"{log_path}|{queue_tag}|{inbox_dir}"
    state = _EVENTS_FILE_CACHE.get(cache_key)
    if state is None or size < int(state.get("offset", 0)):
        state = {
            "mtime_ns": -1,
            "size": -1,
            "offset": 0,
            "extra": [],
            "last_event": "",
        }
        _EVENTS_FILE_CACHE[cache_key] = state

    if state["mtime_ns"] == mtime_ns and state["size"] == size:
        return state["extra"], str(state["last_event"])

    new_lines, new_offset = _read_incremental_lines(log_path, int(state["offset"]), max_initial_bytes=64_000)
    state["offset"] = new_offset
    state["mtime_ns"] = mtime_ns
    state["size"] = size

    q_norm = queue_tag.lower()
    disp_label = f"{watcher_label} {q_norm.upper()}" if q_norm else f"{watcher_label} (이전)"
    extra_entries: List[RunEntry] = state["extra"]
    last_event_text: str = str(state["last_event"])

    for raw_line in new_lines:
        m = _EVENT_LINE_RE.match(raw_line.strip())
        if not m:
            continue
        dt = _parse_dt(m.group(1))
        line_q = (m.group(2) or q_norm).lower()
        line_disp = f"{watcher_label} {line_q.upper()}" if line_q else disp_label
        msg = m.group(3).strip()
        hhmm = dt.strftime("%H:%M") if dt else ""

        if msg.startswith("집음(처리중"):
            req = msg.split("):", 1)[1].strip() if "):" in msg else msg.split(":", 1)[-1].strip()
            _, title = _get_request_title(req, inbox_dir) if req else ("", "요청")
            last_event_text = f"{hhmm} · '{title}' 작업 시작"
        elif msg.startswith("충돌 대기("):
            req = msg.split("):", 1)[1].strip() if "):" in msg else ""
            _, title = _get_request_title(req, inbox_dir) if req else ("", "요청")
            last_event_text = f"{hhmm} · 충돌 대기 ({title})"
        elif msg.startswith("실행 끝:"):
            last_event_text = f"{hhmm} · 작업 마무리"
        elif msg.startswith("알림 작성:"):
            last_event_text = f"{hhmm} · 결과 알림 전송"
        elif msg.startswith("제외("):
            parts = msg.split("):", 1)
            reason = parts[0].replace("제외(", "").strip()
            req = parts[1].strip() if len(parts) > 1 else ""
            sender, title = _get_request_title(req, inbox_dir) if req else ("", "요청")
            last_event_text = f"{hhmm} · 자동 실행 제외 ({title})"
            extra_entries.append(
                RunEntry(
                    watcher_id=watcher_id,
                    watcher_label=line_disp,
                    req_filename=req,
                    title=title,
                    sender=sender,
                    status="제외",
                    stage="자동 실행 제외",
                    summary=f"직접 확인이 필요한 내용({reason})이 있어 실행하지 않고 대기로 두었습니다.",
                    start_time=dt,
                    end_time=dt,
                    queue_tag=line_q,
                    watcher_base_label=watcher_label,
                )
            )
        elif msg.startswith("하루 실행 한도"):
            last_event_text = f"{hhmm} · 오늘 자동 실행 한도 도달"
            extra_entries.append(
                RunEntry(
                    watcher_id=watcher_id,
                    watcher_label=line_disp,
                    req_filename="",
                    title="하루 실행 한도 도달",
                    sender="감시자",
                    status="안내",
                    stage="대기 중",
                    summary=msg,
                    start_time=dt,
                    end_time=dt,
                    queue_tag=line_q,
                    watcher_base_label=watcher_label,
                )
            )
        elif msg.startswith("오류:"):
            err_body = msg[3:].strip()
            friendly = translate_known_message(err_body) or err_body
            last_event_text = f"{hhmm} · 감시자 오류 발생"
            extra_entries.append(
                RunEntry(
                    watcher_id=watcher_id,
                    watcher_label=line_disp,
                    req_filename="",
                    title="감시자 동작 오류",
                    sender="감시자",
                    status="실패",
                    stage="오류 발생",
                    summary=friendly,
                    start_time=dt,
                    end_time=dt,
                    queue_tag=line_q,
                    watcher_base_label=watcher_label,
                )
            )
        elif msg.startswith("요청함 폴더 없음"):
            last_event_text = f"{hhmm} · 요청함 폴더 연결 안 됨"

    state["last_event"] = last_event_text
    return extra_entries, last_event_text


def _parse_watcher_events_in_dir(
    watcher_id: str,
    watcher_label: str,
    log_dir: Path,
    queue_tag: str = "",
    inbox_dir: Path = DEFAULT_INBOX_DIR,
) -> Tuple[List[RunEntry], str]:
    if not log_dir or not log_dir.exists():
        return [], "로그 기록 없음"

    log_files = sorted(log_dir.glob("watcher-*.log"))
    if not log_files:
        return [], "로그 기록 없음"

    extra_all: List[RunEntry] = []
    last_event_text = "새 요청 대기 중"
    for p in log_files[-2:]:
        extra, ev = _parse_single_event_file(watcher_id, watcher_label, p, queue_tag, inbox_dir)
        if extra:
            extra_all.extend(copy.copy(e) for e in extra)
        if ev:
            last_event_text = ev
    return extra_all, last_event_text


def format_duration_ko(seconds: float, approx: bool = False) -> str:
    sec = max(0, int(round(seconds)))
    prefix = "약 " if approx else ""
    if sec < 60:
        return f"{prefix}{sec}초"
    mins, rem = divmod(sec, 60)
    if mins < 60:
        if rem > 0:
            return f"{prefix}{mins}분 {rem}초"
        return f"{prefix}{mins}분"
    hours, rem_m = divmod(mins, 60)
    if rem_m > 0:
        return f"{prefix}{hours}시간 {rem_m}분"
    return f"{prefix}{hours}시간"


def format_avg_min_ko(avg_min: float) -> str:
    if avg_min < 1.0:
        return f"{max(1, int(round(avg_min * 60.0)))}초"
    return f"{avg_min:.1f}분"


def format_hhmm(dt: datetime, now: datetime) -> str:
    if dt.date() == now.date():
        return dt.strftime("%H:%M")
    return dt.strftime("%m-%d %H:%M")


def _extract_completed_durations_from_file(
    runs_log: Path,
    default_queue_tag: str,
) -> List[Tuple[str, str, str, float]]:
    sig = _stat_sig(runs_log)
    if sig is None:
        return []
    mtime_ns, size = sig
    cache_key = f"{runs_log}|{default_queue_tag}"
    state = _DURATION_FILE_CACHE.get(cache_key)
    if state is None or size < int(state.get("offset", 0)):
        state = {
            "mtime_ns": -1,
            "size": -1,
            "offset": 0,
            "open_starts": {},
            "results": [],
        }
        _DURATION_FILE_CACHE[cache_key] = state

    if state["mtime_ns"] == mtime_ns and state["size"] == size:
        return state["results"]

    new_lines, new_offset = _read_incremental_lines(runs_log, int(state["offset"]), max_initial_bytes=512_000)
    state["offset"] = new_offset
    state["mtime_ns"] = mtime_ns
    state["size"] = size

    open_starts: Dict[str, Optional[datetime]] = state["open_starts"]
    results: List[Tuple[str, str, str, float]] = state["results"]

    for raw_line in new_lines:
        line = raw_line.strip()
        if not line:
            continue
        ms = _START_RE.match(line)
        if ms:
            open_starts[ms.group(3)] = _parse_dt(ms.group(1))
            continue
        me = _END_RE.match(line)
        if me:
            end_str = me.group(1)
            end_dt = _parse_dt(end_str)
            q_tag = (me.group(2) or default_queue_tag).lower()
            req_name = me.group(3)
            exit_code = me.group(4)
            raw_status = me.group(6)
            start_dt = open_starts.pop(req_name, None)

            if exit_code != "0" or raw_status != "완료":
                continue
            try:
                dur = float(me.group(5))
            except ValueError:
                dur = 0.0
            if dur <= 0.0 and start_dt and end_dt and end_dt >= start_dt:
                dur = (end_dt - start_dt).total_seconds() / 60.0
            if dur <= 0.0:
                dur = 1.0 / 60.0
            results.append((q_tag, req_name, end_str, dur))

    return results


def _collect_duration_tables(
    active_watchers: List[Dict[str, object]],
) -> Tuple[Dict[Tuple[str, str], List[float]], Dict[str, List[float]], List[float]]:
    by_queue: Dict[Tuple[str, str], List[float]] = {}
    by_engine: Dict[str, List[float]] = {}
    all_samples: List[float] = []
    seen: Set[Tuple[str, str, str]] = set()

    for wdef in active_watchers:
        watcher_id = str(wdef["id"])
        root_dir = Path(wdef["dir"])
        queues: List[str] = list(wdef.get("queues") or [])
        logs_dir = root_dir / "logs"
        if not logs_dir.exists():
            continue

        log_targets: List[Tuple[str, Path]] = []
        for q_tag in queues:
            q_dir = logs_dir / q_tag
            if q_dir.exists():
                for p in sorted(q_dir.glob("runs*.log")):
                    log_targets.append((q_tag.lower(), p))
        for p in sorted(logs_dir.glob("runs*.log")):
            log_targets.append(("", p))

        for default_q, log_path in log_targets:
            for q_tag, req_name, end_str, dur in _extract_completed_durations_from_file(log_path, default_q):
                dedup_key = (watcher_id, req_name, end_str)
                if dedup_key in seen:
                    continue
                seen.add(dedup_key)
                if q_tag:
                    by_queue.setdefault((watcher_id, q_tag), []).append(dur)
                by_engine.setdefault(watcher_id, []).append(dur)
                all_samples.append(dur)

    return by_queue, by_engine, all_samples


def _resolve_duration_stats(
    watcher_id: str,
    base_label: str,
    queue_tag: str,
    by_queue: Dict[Tuple[str, str], List[float]],
    by_engine: Dict[str, List[float]],
    all_samples: List[float],
) -> DurationStats:
    q_norm = queue_tag.lower()
    if q_norm:
        q_samples = by_queue.get((watcher_id, q_norm), [])
        if len(q_samples) >= MIN_QUEUE_SAMPLES:
            return DurationStats(
                avg_min=sum(q_samples) / len(q_samples),
                sample_count=len(q_samples),
                scope_label=f"{base_label} {q_norm.upper()}",
                is_fallback=False,
            )

    eng_samples = by_engine.get(watcher_id, [])
    if eng_samples:
        return DurationStats(
            avg_min=sum(eng_samples) / len(eng_samples),
            sample_count=len(eng_samples),
            scope_label=f"{base_label} 전체",
            is_fallback=bool(q_norm),
        )

    if all_samples:
        return DurationStats(
            avg_min=sum(all_samples) / len(all_samples),
            sample_count=len(all_samples),
            scope_label="전체 엔진 평균",
            is_fallback=True,
        )

    return DurationStats(avg_min=None, sample_count=0, scope_label="표본 없음", is_fallback=True)


def _resolve_engine_stats(
    watcher_id: str,
    base_label: str,
    by_engine: Dict[str, List[float]],
) -> DurationStats:
    eng_samples = by_engine.get(watcher_id, [])
    if eng_samples:
        return DurationStats(
            avg_min=sum(eng_samples) / len(eng_samples),
            sample_count=len(eng_samples),
            scope_label=f"{base_label} 전체",
            is_fallback=False,
        )
    return DurationStats(avg_min=None, sample_count=0, scope_label="표본 없음", is_fallback=True)


def _parse_frontmatter(text: str) -> Tuple[Dict[str, str], str]:
    fm: Dict[str, str] = {}
    m = _FM_BLOCK_RE.match(text)
    if not m:
        return fm, ""
    for line in m.group(1).splitlines():
        mm = _FM_LINE_RE.match(line)
        if mm:
            val = _FM_COMMENT_RE.sub("", mm.group(2)).strip()
            fm[mm.group(1).strip()] = val
    body = text[m.end() :]
    title = ""
    for line in body.splitlines():
        s = line.strip()
        if s.startswith("# "):
            title = s[2:].strip()
            break
    return fm, title


def _read_name_set(path: Path) -> Set[str]:
    sig = _stat_sig(path)
    if sig is None:
        return set()
    mtime_ns, size = sig
    key = str(path)
    cached = _NAME_SET_CACHE.get(key)
    if cached and cached[0] == mtime_ns and cached[1] == size:
        return cached[2]
    try:
        names = {
            line.strip()
            for line in path.read_text(encoding="utf-8", errors="replace").splitlines()
            if line.strip()
        }
        _NAME_SET_CACHE[key] = (mtime_ns, size, names)
        return names
    except OSError:
        return set()


def _match_target_queue(fm: Dict[str, str], agent: str, max_q: int) -> int:
    to_val = fm.get("to", "").strip()
    if not to_val:
        return 0
    if to_val == agent:
        q_raw = fm.get("큐") or fm.get("queue") or ""
        if not q_raw:
            return 1
        mq = _QUEUE_NUM_RE.match(q_raw)
        if mq:
            num = int(mq.group(1))
            if 1 <= num <= max_q:
                return num
        return 0
    m2 = re.match(rf"^{re.escape(agent)}-[qQ]?([1-9]\d*)$", to_val)
    if m2:
        num = int(m2.group(1))
        if 1 <= num <= max_q:
            return num
    return 0


def _parse_created_dt(fm: Dict[str, str], filename: str) -> Optional[datetime]:
    raw = fm.get("created", "").strip()
    if raw:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
            try:
                return datetime.strptime(raw, fmt)
            except ValueError:
                pass
    m = _REQ_CREATED_PREFIX_RE.match(filename)
    if m:
        try:
            return datetime.strptime(f"{m.group(1)}-{m.group(2)}", "%Y%m%d-%H%M")
        except ValueError:
            pass
    return None


def _normalize_task_slug(req_filename: str) -> str:
    _, slug = _parse_filename_meta(req_filename)
    norm = re.sub(r"[\s_\-]+", "", slug).lower()
    norm = _REQUEUE_SUFFIX_RE.sub("", norm)
    return norm


def _scan_inbox_unified(inbox_dir: Path, force: bool = False) -> Dict[str, Any]:
    """요청함 폴더를 단일 os.scandir()로 1회만 순회해 해소 인덱스와 대기 후보를 함께 캐싱한다."""
    empty = {
        "ok": False,
        "file_status": {},
        "completed_by_ref": {},
        "completed_by_slug": {},
        "pending_candidates": [],
        "owned_candidates": [],
    }
    if not inbox_dir:
        return empty
    dir_sig = _stat_sig(inbox_dir)
    if dir_sig is None:
        return empty
    dir_mtime_ns = dir_sig[0]
    key = str(inbox_dir)
    now_m = time.monotonic()

    cached_dir = _INBOX_DIR_CACHE.get(key)
    if (
        cached_dir is not None
        and not force
        and cached_dir["dir_mtime_ns"] == dir_mtime_ns
        and (now_m - float(cached_dir["ts"])) < INBOX_SCAN_TTL_SEC
    ):
        return cached_dir["data"]

    local_completions = {}
    file_status: Dict[str, Tuple[str, str, Optional[datetime]]] = {}
    completed_by_ref: Dict[str, Tuple[str, str, Optional[datetime]]] = {}
    completed_by_slug: Dict[str, Tuple[str, str, Optional[datetime]]] = {}
    pending_candidates: List[Tuple[str, float, Dict[str, str], str]] = []
    owned_candidates: List[Tuple[str, float, Dict[str, str], str]] = []

    found_any = False
    try:
        entries_raw: List[Tuple[str, str, int, int, float]] = []
        with os.scandir(inbox_dir) as it:
            for de in it:
                name = de.name
                if not name.endswith(".md") or not _REQ_DATE_PREFIX_RE.match(name):
                    continue
                if "conflict" in name.lower():
                    continue
                if not de.is_file():
                    continue
                try:
                    st = de.stat(follow_symlinks=False)
                except OSError:
                    continue
                entries_raw.append((name, de.path, st.st_mtime_ns, st.st_size, st.st_mtime))
        entries_raw.sort(key=lambda item: item[0])
    except OSError:
        return empty

    if not entries_raw:
        _INBOX_DIR_CACHE[key] = {"ts": now_m, "dir_mtime_ns": dir_mtime_ns, "data": empty}
        return empty

    found_any = True
    for name, full_path, mtime_ns, size, mtime in entries_raw:
        f_key = f"{key}|{name}"
        f_cached = _INBOX_FILE_CACHE.get(f_key)
        if f_cached and f_cached[0] == mtime_ns and f_cached[1] == size:
            fm, md_title, refs = f_cached[2], f_cached[3], f_cached[4]
        else:
            head_text = _read_head_safe(Path(full_path), max_bytes=8_192)
            fm, md_title = _parse_frontmatter(head_text)
            refs: Set[str] = set()
            own_slug = _normalize_task_slug(name)
            for line in head_text.splitlines():
                line_refs = _REQ_FILENAME_REF_RE.findall(line)
                if not line_refs:
                    continue
                has_hint = bool(_HANDOFF_HINT_RE.search(line))
                for ref in line_refs:
                    if ref == name:
                        continue
                    if has_hint or (len(own_slug) >= 4 and _normalize_task_slug(ref) == own_slug):
                        refs.add(ref)
            _INBOX_FILE_CACHE[f_key] = (mtime_ns, size, fm, md_title, refs)

        if fm.get("type") != "요청":
            continue

        st_val = fm.get("status", "").strip()
        _, fallback_title = _parse_filename_meta(name)
        title = md_title or fallback_title
        created_dt = _parse_created_dt(fm, name)
        file_status[name] = (st_val, title, created_dt)

        if st_val == "대기":
            pending_candidates.append((name, mtime, fm, md_title))
        if st_val in ("처리중", "완료", "확인필요", "실패"):
            owned_candidates.append((name, mtime, fm, md_title))
        if st_val == "완료":
            local_completions[name] = (fm, mtime)
            rec = (name, title, created_dt)
            for ref_name in refs:
                prev = completed_by_ref.get(ref_name)
                if prev is None or (created_dt or datetime.min) >= (prev[2] or datetime.min):
                    completed_by_ref[ref_name] = rec
            slug = _normalize_task_slug(name)
            if len(slug) >= 4:
                prev_s = completed_by_slug.get(slug)
                if prev_s is None or (created_dt or datetime.min) >= (prev_s[2] or datetime.min):
                    completed_by_slug[slug] = rec

    data = {
        "ok": found_any,
        "file_status": file_status,
        "local_completions": local_completions,
        "completed_by_ref": completed_by_ref,
        "completed_by_slug": completed_by_slug,
        "pending_candidates": pending_candidates,
        "owned_candidates": owned_candidates,
    }
    _INBOX_DIR_CACHE[key] = {"ts": now_m, "dir_mtime_ns": dir_mtime_ns, "data": data}
    return data


_INBOX_OWNER_STATUS_MAP = {"처리중": "진행중", "완료": "완료", "확인필요": "확인필요", "실패": "실패"}


def _fm_value(fm: Dict[str, str], *keys: str) -> str:
    for k in keys:
        v = fm.get(k, "")
        if v:
            return v.strip().strip("'\"").strip()
    return ""


def _parse_fm_dt(text: str) -> Optional[datetime]:
    if not text:
        return None
    s = text.strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    return _parse_iso_local(s)


def _is_owned_by(fm: Dict[str, str], engine_id: str) -> bool:
    owner = _fm_value(fm, "담당", "owner").lower()
    eid = engine_id.lower()
    if owner:
        return owner == eid or owner.startswith(eid + "-") or owner.startswith(eid + "_")
    to_val = _fm_value(fm, "to").lower()
    return to_val == eid or bool(re.match(rf"^{re.escape(eid)}-[qQ]?\d+$", to_val))


def _request_duration(fm: Dict[str, str], start: Optional[datetime], end: Optional[datetime]) -> Optional[float]:
    minutes = re.match(r"^\s*(\d+(?:\.\d+)?)", _fm_value(fm, "duration_min", "소요"))
    if minutes:
        return float(minutes.group(1))
    if start and end and end >= start:
        return round((end - start).total_seconds() / 60.0, 1)
    return None


def build_inbox_owned_runs(
    inbox_data: Dict[str, Any],
    engine_id: str,
    label: str,
    now: datetime,
    lookback_days: float = 7.0,
) -> List[RunEntry]:
    """전용 감시자 로그가 없는 엔진(예: Codex)의 작업 상태를 요청함 frontmatter(담당·status)로 복원한다."""
    out: List[RunEntry] = []
    if not inbox_data.get("ok"):
        return out
    for name, mtime, fm, md_title in inbox_data.get("owned_candidates") or []:
        if not _is_owned_by(fm, engine_id):
            continue
        st_val = fm.get("status", "").strip()
        status = _INBOX_OWNER_STATUS_MAP.get(st_val)
        if not status:
            continue
        created_dt = _parse_created_dt(fm, name)
        start_dt = _parse_fm_dt(_fm_value(fm, "started_at", "시작")) or created_dt
        end_dt = _parse_fm_dt(_fm_value(fm, "completed_at", "처리", "완료"))
        ref_dt = end_dt or start_dt or datetime.fromtimestamp(mtime)
        if (now - ref_dt).total_seconds() > lookback_days * 86400:
            continue
        sender, fallback_title = _parse_filename_meta(name)
        sender = fm.get("from", "").strip() or sender
        title = md_title or fallback_title
        owner = _fm_value(fm, "담당", "owner") or engine_id
        q_tag = ""
        mq = re.match(rf"^{re.escape(engine_id)}[-_][qQ]?(\d+)$", owner, re.IGNORECASE)
        if mq:
            q_tag = f"q{mq.group(1)}"

        duration_min = _request_duration(fm, start_dt, end_dt)

        entry = RunEntry(
            watcher_id=engine_id,
            watcher_label=label,
            req_filename=name,
            title=title,
            sender=sender,
            status=status,
            stage="",
            summary="",
            start_time=start_dt,
            end_time=end_dt if status != "진행중" else None,
            duration_min=duration_min if status != "진행중" else None,
            queue_tag="",
            watcher_base_label=label,
        )
        if status == "진행중":
            elapsed = int((now - start_dt).total_seconds()) if start_dt else None
            entry.elapsed_sec = elapsed if elapsed is not None and elapsed >= 0 else None
            entry.stage = f"{owner} 처리 중 · 경과 {_format_elapsed(start_dt, now)}" if start_dt else f"{owner} 처리 중"
            entry.summary = f"요청함 기준 {owner}이(가) 처리 중입니다."
        else:
            entry.stage = f"{st_val} ({owner})"
            entry.summary = f"요청함 기준 {owner} 처리 결과: {st_val}"
        entry.detail_lines = [f"담당: {owner}", f"요청 파일: {name}", "출처: 요청함 frontmatter (전용 감시자 로그 없음)"]
        out.append(entry)
    return out


def _merge_codex_extra_runs(
    q_specs: List[Dict[str, object]],
    inbox_data: Dict[str, object],
    codex_status: Optional["eu.CodexStatus"],
    now: datetime,
    running_filenames: Set[str],
    all_runs: List[RunEntry],
) -> None:
    """전용 Codex 감시자(Q1~Q3)가 있을 때, 감시자 로그에 없는 요청함 담당 기록(Codex 앱 직접 처리 등)과
    세션 활동을 큐 카드에 덧붙인다. 담당이 codex-qN이면 그 큐, 아니면 첫 큐 카드에 붙인다."""
    logged: Set[str] = set()
    for sp in q_specs:
        for r in list(sp["runs"]) + list(sp["extra"]):  # type: ignore[arg-type]
            if r.req_filename:
                logged.add(r.req_filename)
    by_tag = {str(sp["queue_tag"]).lower(): sp for sp in q_specs}
    first = q_specs[0]
    label = str(first["base_label"])
    extra_runs = [r for r in build_inbox_owned_runs(inbox_data, "codex", label, now) if r.req_filename not in logged]
    for r in extra_runs:
        owner_line = next((d for d in r.detail_lines if d.startswith("담당: ")), "")
        mq = re.match(r"^담당: codex[-_][qQ]?(\d+)$", owner_line, re.IGNORECASE)
        target = by_tag.get(f"q{mq.group(1)}") if mq else None
        if target is None:
            target = first
        r.queue_tag = str(target["queue_tag"])
        target["runs"] = list(target["runs"]) + [r]  # type: ignore[arg-type]
        target["exists"] = True
        if r.status == "진행중" and r.req_filename:
            running_filenames.add(r.req_filename)
        all_runs.append(r)


    if not codex_status or not codex_status.active:
        return
    target = None
    if codex_status.session_cwd:
        root = Path(str(first.get("root_dir", Path.home() / "inbox-watcher-codex")))
        workspace = Path(_load_watcher_config(root).get("workspaceRoot") or root / "workspaces")
        cwd = Path(codex_status.session_cwd)
        if cwd.is_relative_to(workspace):
            parts = cwd.relative_to(workspace).parts
            if parts:
                target = by_tag.get(parts[0].lower())
    # Only suppress a known session when its own queue already has a running request.
    for sp in ([target] if target else q_specs):
        if any(run.status == "진행중" for run in sp["runs"]):
            return
    target = target or first
    sess = build_codex_session_run(codex_status, label, now)
    if sess is not None:
        sess.queue_tag = str(target["queue_tag"])
        target["runs"] = list(target["runs"]) + [sess]
        target["exists"] = True
        all_runs.append(sess)


def build_codex_session_run(status: "eu.CodexStatus", label: str, now: datetime) -> Optional[RunEntry]:
    """요청함에 처리중 항목이 없을 때 Codex 세션 활동을 '진행중' 항목으로 보여준다."""
    if not status.active:
        return None
    start = status.session_started or status.last_activity or now
    folder = Path(status.session_cwd).name if status.session_cwd else ""
    title = f"Codex 세션 활동{f' ({folder})' if folder else ''}"
    entry = RunEntry(
        watcher_id="codex",
        watcher_label=label,
        req_filename="",
        title=title,
        session_id=status.session_id,
        work_dir=Path(status.session_cwd) if status.session_cwd else None,
        sender="codex",
        status="진행중",
        stage=f"Codex 세션 응답 중 · 경과 {_format_elapsed(start, now)}",
        summary="요청함 연결 없이 Codex 세션이 작업 중입니다 (~/.codex/sessions 기록 기준).",
        start_time=start,
        watcher_base_label=label,
    )
    elapsed = int((now - start).total_seconds())
    entry.elapsed_sec = elapsed if elapsed >= 0 else None
    last = status.last_activity.strftime("%H:%M:%S") if status.last_activity else "-"
    entry.detail_lines = [f"마지막 기록: {last}", f"세션 폴더: {folder or '-'}"]
    return entry


def _build_pending_from_inbox(
    inbox_data: Dict[str, Any],
    active_watchers: List[Dict[str, object]],
    running_filenames: Set[str],
    now: datetime,
) -> Dict[Tuple[str, str], List[RunEntry]]:
    pending_map: Dict[Tuple[str, str], List[RunEntry]] = {}
    if not inbox_data.get("ok"):
        return pending_map

    candidates: List[Tuple[str, float, Dict[str, str], str]] = inbox_data.get("pending_candidates") or []
    if not candidates:
        return pending_map

    watcher_meta: List[Tuple[str, str, int, List[str], float, Set[str]]] = []
    for wdef in active_watchers:
        w_id = str(wdef["id"])
        w_label = str(wdef["label"])
        root_dir = Path(wdef["dir"])
        queues: List[str] = list(wdef.get("queues") or [])
        cfg = _load_watcher_config(root_dir)
        max_q = int(cfg.get("queueCount") or len(queues) or 1)
        lookback = float(cfg.get("lookbackDays") or 7)
        excluded = _read_name_set(root_dir / "baseline.txt") | _read_name_set(root_dir / "skipped.txt")
        watcher_meta.append((w_id, w_label, max_q, queues, lookback, excluded))

    for name, mtime, fm, md_title in candidates:
        if name in running_filenames:
            continue
        mtime_dt = datetime.fromtimestamp(mtime)
        for w_id, w_label, max_q, queues, lookback, excluded in watcher_meta:
            if name in excluded:
                continue
            if (now - mtime_dt).total_seconds() > lookback * 86400:
                continue
            q_num = _match_target_queue(fm, w_id, max_q)
            if q_num <= 0:
                continue

            q_tag = f"q{q_num}" if queues else ""
            disp_label = f"{w_label} {q_tag.upper()}" if q_tag else w_label
            sender, fallback_title = _parse_filename_meta(name)
            sender = fm.get("from", "").strip() or sender
            title = md_title or fallback_title
            created_dt = _parse_created_dt(fm, name)

            bucket = pending_map.setdefault((w_id, q_tag), [])
            pos = len(bucket) + 1
            bucket.append(
                RunEntry(
                    watcher_id=w_id,
                    watcher_label=disp_label,
                    req_filename=name,
                    title=title,
                    sender=sender,
                    status="대기",
                    stage=f"대기 #{pos}",
                    summary=f"{disp_label} 대기열 {pos}번 순번으로 처리 대기 중입니다.",
                    start_time=created_dt,
                    queue_tag=q_tag,
                    watcher_base_label=w_label,
                    queue_position=pos,
                )
            )
            break

    return pending_map


def _reconcile_resolved_entries(
    entries: List[RunEntry],
    inbox_dir: Path,
    inbox_data: Dict[str, Any],
) -> None:
    if not inbox_data.get("ok"):
        return

    file_status = inbox_data["file_status"]
    completed_by_ref = inbox_data["completed_by_ref"]
    completed_by_slug = inbox_data["completed_by_slug"]

    for entry in entries:
        if entry.status not in ("진행중", "실패", "확인필요") or not entry.req_filename:
            continue

        req_name = entry.req_filename
        if entry.status == "진행중":
            # 큐 잠금은 개별 실행의 생존 증거가 아니다. 이관·유사 제목만으로는 종료하지 않는다.
            completion = inbox_data.get("local_completions", {}).get(req_name)
            if completion is None:
                continue
            fm, mtime = completion
            end = _parse_fm_dt(_fm_value(fm, "completed_at", "처리", "완료"))
            start = entry.start_time
            # 요청함 시각은 분 단위다. 재실행보다 오래된 완료 기록은 무시한다.
            if start and (end or datetime.fromtimestamp(mtime)) < start.replace(second=0, microsecond=0):
                continue
            entry.status = "완료"
            entry.end_time = max(start, end) if start and end else end
            entry.duration_min = _request_duration(fm, start, entry.end_time)
            entry.stage = "요청 파일 완료 (로그 종료 기록 없음)"
            _, _, results = _get_request_meta(req_name, inbox_dir)
            entry.detail_lines = results
            entry.summary = results[0][:90] if results else "요청 파일에서 완료를 확인했습니다."
            continue

        if req_name in file_status:
            fm_status, fm_title, _ = file_status[req_name]
            if fm_title and entry.title == _parse_filename_meta(req_name)[1]:
                entry.title = fm_title

            if fm_status == "실패" and entry.status == "확인필요":
                entry.status = "실패"
                entry.stage = "요청 파일에서 실패로 변경"
                entry.summary = "현재 요청 상태는 실패입니다. 상세 로그는 최초 실행 기록입니다."
                continue

            if fm_status == "완료":
                orig_status = entry.status
                entry.status = "완료"
                entry.stage = f"후속 완료 (이어받기 · 원본 {orig_status})"
                _, _, req_results = _get_request_meta(req_name, inbox_dir)
                if req_results:
                    one_line = req_results[0]
                    if len(one_line) > 90:
                        one_line = one_line[:87] + "..."
                    entry.summary = one_line
                    entry.detail_lines = req_results
                else:
                    entry.summary = "요청 파일이 완료 처리되어 후속 완료로 반영했습니다."
                continue

            if fm_status in ("취소", "이관", "제외", "정리됨"):
                entry.status = "정리됨"
                entry.stage = f"요청 {fm_status} 정리"
                entry.summary = f"요청함 상태가 '{fm_status}'로 바뀌어 실패 표시에서 정리했습니다."
                continue

            handoff = completed_by_ref.get(req_name)
            if handoff is not None:
                entry.status = "정리됨"
                entry.stage = "이관·재요청 완료"
                entry.summary = f"후속 요청({handoff[1]})이 완료되어 실패 표시에서 정리했습니다."
                continue
        else:
            handoff = completed_by_ref.get(req_name)
            if handoff is None:
                slug = _normalize_task_slug(req_name)
                cand = completed_by_slug.get(slug) if len(slug) >= 4 else None
                if cand is not None:
                    c_dt = cand[2]
                    if entry.start_time is None or c_dt is None or c_dt >= (entry.start_time - timedelta(minutes=10)):
                        handoff = cand

            entry.status = "정리됨"
            if handoff is not None:
                entry.stage = "이관·재요청 완료"
                entry.summary = f"후속 요청({handoff[1]})이 완료되어 실패 표시에서 정리했습니다."
            else:
                entry.stage = "요청 정리됨 (파일 없음)"
                entry.summary = "원본 요청 파일이 요청함에서 정리되어 실패 표시에서 제외했습니다."


def _apply_queue_etas(
    snapshot: WatcherSnapshot,
    stats: DurationStats,
    now: datetime,
) -> None:
    snapshot.duration_stats = stats
    avg_min = stats.avg_min
    has_est = stats.has_estimate
    avg_sec = (avg_min * 60.0) if (has_est and avg_min is not None) else None
    avg_str = format_avg_min_ko(avg_min) if (has_est and avg_min is not None) else ""
    basis_str = f"평균 {avg_str} · {stats.scope_label} n={stats.sample_count}" if has_est else "표본 없음"

    cursor: Optional[datetime] = now

    if snapshot.current_run is not None:
        run = snapshot.current_run
        run.est_avg_min = avg_min
        run.est_sample_count = stats.sample_count
        run.est_scope_label = stats.scope_label
        elapsed_sec = max(0, int((now - run.start_time).total_seconds())) if run.start_time else 0
        run.elapsed_sec = elapsed_sec
        start_hhmm = format_hhmm(run.start_time, now) if run.start_time else "-"
        elapsed_str = format_duration_ko(elapsed_sec, approx=False)

        if has_est and avg_sec is not None:
            if elapsed_sec < avg_sec:
                rem_sec = max(1, int(round(avg_sec - elapsed_sec)))
                est_end = now + timedelta(seconds=rem_sec)
                run.est_end_time = est_end
                run.est_remaining_sec = rem_sec
                run.est_overrun_sec = None
                rem_str = format_duration_ko(rem_sec, approx=True)
                end_hhmm = format_hhmm(est_end, now)
                run.eta_short = f"예상 ~{end_hhmm} ({rem_str} 남음)"
                run.eta_detail = (
                    f"시작 {start_hhmm} · 경과 {elapsed_str} · "
                    f"예상 완료 ~{end_hhmm} ({rem_str} 남음) [{basis_str}]"
                )
                cursor = est_end
            else:
                over_sec = int(round(elapsed_sec - avg_sec))
                run.est_end_time = now
                run.est_remaining_sec = 0
                run.est_overrun_sec = over_sec
                over_str = format_duration_ko(over_sec, approx=True)
                run.eta_short = f"평균 초과 (+{over_str} · 곧 완료 예상)"
                run.eta_detail = (
                    f"시작 {start_hhmm} · 경과 {elapsed_str} · "
                    f"평균 초과 (+{over_str}, 곧 완료 예상) [{basis_str}]"
                )
                cursor = now
        else:
            run.est_end_time = None
            run.est_remaining_sec = None
            run.est_overrun_sec = None
            run.eta_short = "예상 불가 (표본 없음)"
            run.eta_detail = f"시작 {start_hhmm} · 경과 {elapsed_str} · 완료 표본이 없어 예상 완료 시각 계산 불가"
            cursor = None

    for idx, pending in enumerate(snapshot.pending_runs, start=1):
        pending.queue_position = idx
        pending.est_avg_min = avg_min
        pending.est_sample_count = stats.sample_count
        pending.est_scope_label = stats.scope_label

        if has_est and avg_sec is not None and cursor is not None:
            est_start = cursor
            est_end = est_start + timedelta(seconds=avg_sec)
            pending.est_start_time = est_start
            pending.est_end_time = est_end
            s_hhmm = format_hhmm(est_start, now)
            e_hhmm = format_hhmm(est_end, now)
            pending.stage = f"대기 #{idx} · 시작 ~{s_hhmm}"
            pending.eta_short = f"대기 #{idx} · ~{s_hhmm}~{e_hhmm}"
            pending.eta_detail = (
                f"대기 순번 #{idx} · 예상 시작 ~{s_hhmm} · 예상 완료 ~{e_hhmm} "
                f"(예상 소요 약 {avg_str}) [{basis_str}]"
            )
            pending.summary = f"예상 시작 ~{s_hhmm} · 예상 완료 ~{e_hhmm} ({basis_str})"
            cursor = est_end
        else:
            pending.est_start_time = None
            pending.est_end_time = None
            pending.stage = f"대기 #{idx}"
            pending.eta_short = f"대기 #{idx} · 예상 불가 (표본 없음)"
            pending.eta_detail = f"대기 순번 #{idx} · 완료 표본이 없어 예상 시작·완료 시각 계산 불가"
            pending.summary = "완료 표본이 없어 예상 처리 시간을 계산할 수 없습니다."


def _fill_finished_eta_short(entry: RunEntry) -> None:
    if entry.status in ("진행중", "대기"):
        return
    if entry.duration_min is not None:
        entry.eta_short = f"{format_avg_min_ko(entry.duration_min)} 소요"
    else:
        entry.eta_short = "—"


def _build_snapshot(
    watcher_id: str,
    base_label: str,
    root_dir: Path,
    log_dir: Path,
    queue_tag: str,
    exists: bool,
    paused: bool,
    runs: List[RunEntry],
    extra: List[RunEntry],
    pending_runs: List[RunEntry],
    last_event: str,
    today_date,
) -> WatcherSnapshot:
    q_norm = queue_tag.lower()
    q_label = q_norm.upper() if q_norm else ""
    disp_label = f"{base_label} {q_label}" if q_label else base_label

    combined = runs + extra
    combined.sort(key=lambda r: r.sort_key, reverse=True)

    current_run = next((r for r in combined if r.status == "진행중"), None)
    latest_run = combined[0] if combined else None
    running = current_run is not None

    if not exists:
        state_label = "폴더 없음"
    elif paused:
        state_label = "일시정지"
    elif running:
        state_label = "처리중"
    elif pending_runs:
        state_label = "대기열"
    elif latest_run and latest_run.status in ("확인필요", "실패"):
        state_label = latest_run.status
    else:
        state_label = "대기"

    today_done = sum(1 for r in runs if r.start_time and r.start_time.date() == today_date and r.status == "완료")
    today_check = sum(1 for r in runs if r.start_time and r.start_time.date() == today_date and r.status == "확인필요")
    today_fail = sum(1 for r in runs if r.start_time and r.start_time.date() == today_date and r.status == "실패")
    today_running = sum(1 for r in runs if r.start_time and r.start_time.date() == today_date and r.status == "진행중")

    return WatcherSnapshot(
        watcher_id=watcher_id,
        label=disp_label,
        root_dir=root_dir,
        exists=exists,
        paused=paused,
        running=running,
        state_label=state_label,
        current_run=current_run,
        latest_run=latest_run,
        today_done=today_done,
        today_check=today_check,
        today_fail=today_fail,
        today_running=today_running,
        last_event_text=last_event,
        queue_tag=q_norm,
        queue_label=q_label,
        watcher_base_label=base_label,
        log_dir=log_dir,
        total_entries=len(combined) + len(pending_runs),
        pending_runs=list(pending_runs),
    )


def summarize_engine_duration_stats(snapshots: List[WatcherSnapshot]) -> List[Tuple[str, DurationStats]]:
    seen: Set[str] = set()
    summary: List[Tuple[str, DurationStats]] = []
    for snap in snapshots:
        if snap.watcher_id in seen:
            continue
        seen.add(snap.watcher_id)
        if snap.engine_duration_stats is not None:
            summary.append((snap.watcher_base_label or snap.watcher_id, snap.engine_duration_stats))
    return summary


def _detect_queue_dirs(root_dir: Path) -> List[str]:
    logs_dir = root_dir / "logs"
    found: List[Tuple[int, str]] = []
    try:
        with os.scandir(logs_dir) as it:
            for de in it:
                m = re.match(r"^q([1-9]\d*)$", de.name, re.IGNORECASE)
                if m and de.is_dir():
                    found.append((int(m.group(1)), f"q{m.group(1)}"))
    except OSError:
        return []
    return [tag for _, tag in sorted(found)]


def collect_all(
    now: Optional[datetime] = None,
    inbox_dir: Path = DEFAULT_INBOX_DIR,
    *,
    force_inbox_refresh: bool = False,
    history_limit: Optional[int] = None,
) -> Tuple[List[WatcherSnapshot], List[RunEntry]]:
    """모든 감시자 큐의 현재 상태 스냅샷과 통합 작업 내역을 증분 캐시 기반으로 반환한다."""
    with _CACHE_LOCK:
        now = now or datetime.now()
        today_date = now.date()

        active_watchers: List[Dict[str, object]] = []
        for wdef in WATCHER_DEFS:
            root_dir: Path = Path(wdef["dir"])
            if not root_dir.exists() and not wdef["required"]:
                continue
            if not wdef.get("queues") and root_dir.exists():
                # 큐 목록이 비어 있어도 감시자 폴더에 logs/qN이 있으면 큐형 감시자로 자동 인식한다.
                detected = _detect_queue_dirs(root_dir)
                if detected:
                    wdef = dict(wdef)
                    wdef["queues"] = detected
            active_watchers.append(wdef)

        by_queue, by_engine, all_samples = _collect_duration_tables(active_watchers)

        snapshots: List[WatcherSnapshot] = []
        all_runs: List[RunEntry] = []
        running_filenames: Set[str] = set()
        raw_snap_specs: List[Dict[str, object]] = []

        # 1단계: 실행 로그(진행중·완료·실패 등) 증분 수집
        for wdef in active_watchers:
            watcher_id = str(wdef["id"])
            base_label = str(wdef["label"])
            root_dir = Path(wdef["dir"])
            queues: List[str] = list(wdef.get("queues") or [])
            exists = root_dir.exists()

            paused = exists and (root_dir / "PAUSED").exists()
            work_dir, cli_path = (
                _get_watcher_runtime_info(watcher_id, root_dir) if exists else (Path.home() / "Desktop", None)
            )
            logs_dir = root_dir / "logs"

            if queues:
                for q_tag in queues:
                    q_log_dir = logs_dir / q_tag
                    q_runs_file = q_log_dir / "runs.log"
                    q_paused = paused or (exists and (root_dir / f"PAUSED-{q_tag}").exists())
                    q_runs = (
                        _parse_single_runs_log(
                            watcher_id, base_label, root_dir, q_runs_file, q_tag, now, inbox_dir, work_dir, cli_path
                        )
                        if (exists and q_runs_file.exists())
                        else []
                    )
                    q_extra, q_last_event = (
                        _parse_watcher_events_in_dir(watcher_id, base_label, q_log_dir, q_tag, inbox_dir)
                        if exists
                        else ([], "폴더 없음")
                    )
                    for r in q_runs:
                        if r.status == "진행중" and r.req_filename:
                            running_filenames.add(r.req_filename)
                    all_runs.extend(q_runs)
                    all_runs.extend(q_extra)
                    raw_snap_specs.append(
                        {
                            "watcher_id": watcher_id,
                            "base_label": base_label,
                            "root_dir": root_dir,
                            "log_dir": q_log_dir,
                            "queue_tag": q_tag,
                            "exists": exists,
                            "paused": q_paused,
                            "runs": q_runs,
                            "extra": q_extra,
                            "last_event": q_last_event,
                        }
                    )

                if exists and logs_dir.exists():
                    legacy_runs_file = logs_dir / "runs.log"
                    if legacy_runs_file.exists():
                        legacy_runs = _parse_single_runs_log(
                            watcher_id, base_label, root_dir, legacy_runs_file, "", now, inbox_dir, work_dir, cli_path
                        )
                        for r in legacy_runs:
                            if r.status == "진행중" and r.req_filename:
                                running_filenames.add(r.req_filename)
                        all_runs.extend(legacy_runs)
                    legacy_extra, _ = _parse_watcher_events_in_dir(watcher_id, base_label, logs_dir, "", inbox_dir)
                    all_runs.extend(legacy_extra)
            else:
                runs_file = logs_dir / "runs.log"
                runs = (
                    _parse_single_runs_log(
                        watcher_id, base_label, root_dir, runs_file, "", now, inbox_dir, work_dir, cli_path
                    )
                    if (exists and runs_file.exists())
                    else []
                )
                extra, last_event = (
                    _parse_watcher_events_in_dir(watcher_id, base_label, logs_dir, "", inbox_dir)
                    if exists
                    else ([], "폴더 없음")
                )
                for r in runs:
                    if r.status == "진행중" and r.req_filename:
                        running_filenames.add(r.req_filename)
                all_runs.extend(runs)
                all_runs.extend(extra)
                raw_snap_specs.append(
                    {
                        "watcher_id": watcher_id,
                        "base_label": base_label,
                        "root_dir": root_dir,
                        "log_dir": logs_dir,
                        "queue_tag": "",
                        "exists": exists,
                        "paused": paused,
                        "runs": runs,
                        "extra": extra,
                        "last_event": last_event,
                    }
                )

        # 1.5~2단계: 단일 요청함 스캔(해소 반영 + 대기열 수집)
        inbox_data = _scan_inbox_unified(inbox_dir, force=force_inbox_refresh)
        _reconcile_resolved_entries(all_runs, inbox_dir, inbox_data)

        # 1.7단계: 전용 감시자 폴더가 없는 Codex는 요청함 담당 기록 + 세션 로그로 상태를 만든다.
        codex_status: Optional[eu.CodexStatus] = None
        if any(str(sp["watcher_id"]) == "codex" for sp in raw_snap_specs):
            codex_status = eu.read_codex_status(now)
        codex_q_specs = [sp for sp in raw_snap_specs if str(sp["watcher_id"]) == "codex" and sp["queue_tag"]]
        if codex_q_specs:
            _merge_codex_extra_runs(codex_q_specs, inbox_data, codex_status, now, running_filenames, all_runs)
        for spec in raw_snap_specs:
            if str(spec["watcher_id"]) != "codex" or spec["queue_tag"]:
                continue
            if spec["exists"] and (spec["runs"] or spec["extra"]):
                continue  # 전용 감시자 로그가 있으면 그 기록을 우선한다.
            c_label = str(spec["base_label"])
            c_runs = build_inbox_owned_runs(inbox_data, "codex", c_label, now)
            if codex_status is not None and not any(r.status == "진행중" for r in c_runs):
                sess = build_codex_session_run(codex_status, c_label, now)
                if sess is not None:
                    c_runs.append(sess)
            for r in c_runs:
                if r.status == "진행중" and r.req_filename:
                    running_filenames.add(r.req_filename)
            spec["exists"] = True
            spec["runs"] = c_runs
            if codex_status is not None and codex_status.last_activity:
                spec["last_event"] = f"Codex 마지막 활동 {codex_status.last_activity.strftime('%m/%d %H:%M')}"
            else:
                spec["last_event"] = "Codex 활동 기록 없음"
            all_runs.extend(c_runs)

        pending_map = _build_pending_from_inbox(inbox_data, active_watchers, running_filenames, now)

        # 3단계: 스냅샷 생성 및 큐별 예상 처리 시간 계산
        for spec in raw_snap_specs:
            w_id = str(spec["watcher_id"])
            base_label = str(spec["base_label"])
            q_tag = str(spec["queue_tag"]).lower()
            q_pending = pending_map.get((w_id, q_tag), [])

            snap = _build_snapshot(
                watcher_id=w_id,
                base_label=base_label,
                root_dir=Path(spec["root_dir"]),
                log_dir=Path(spec["log_dir"]),
                queue_tag=q_tag,
                exists=bool(spec["exists"]),
                paused=bool(spec["paused"]),
                runs=list(spec["runs"]),
                extra=list(spec["extra"]),
                pending_runs=q_pending,
                last_event=str(spec["last_event"]),
                today_date=today_date,
            )
            q_stats = _resolve_duration_stats(w_id, base_label, q_tag, by_queue, by_engine, all_samples)
            snap.engine_duration_stats = _resolve_engine_stats(w_id, base_label, by_engine)
            _apply_queue_etas(snap, q_stats, now)
            snapshots.append(snap)
            all_runs.extend(snap.pending_runs)

        for entry in all_runs:
            _fill_finished_eta_short(entry)

        # 4단계: 엔진별 사용량 요약(카드 열 머리글 표시용)
        runs_by_engine: Dict[str, List[RunEntry]] = {}
        for entry in all_runs:
            runs_by_engine.setdefault(entry.watcher_id, []).append(entry)
        usage_by_engine: Dict[str, eu.EngineUsage] = {}
        for snap in snapshots:
            w_id = snap.watcher_id
            if w_id in usage_by_engine:
                continue
            run_usage = eu.summarize_runs_usage(w_id, runs_by_engine.get(w_id, []), now, snap.root_dir)
            if w_id == "codex":
                cs = codex_status if codex_status is not None else eu.read_codex_status(now)
                done_n = int(run_usage.extra.get("done") or 0)
                # 세션 활동(진행중) 경과는 제외하고 요청 처리 시간만 합산한다.
                minutes = sum(
                    float(r.duration_min)
                    for r in runs_by_engine.get(w_id, [])
                    if r.start_time
                    and r.start_time.date() == today_date
                    and r.duration_min
                    and r.status in ("완료", "확인필요", "실패")
                )
                usage_by_engine[w_id] = eu.summarize_codex(cs, now, today_done=done_n, today_minutes=minutes)
            else:
                usage_by_engine[w_id] = eu.with_live_limits(w_id, run_usage, now)
        for snap in snapshots:
            snap.engine_usage = usage_by_engine.get(snap.watcher_id)

        running_list = sorted([r for r in all_runs if r.status == "진행중"], key=lambda r: r.sort_key, reverse=True)
        pending_list = sorted(
            [r for r in all_runs if r.status == "대기"],
            key=lambda r: (r.watcher_id, r.queue_tag, r.queue_position or 9999, r.req_filename),
        )
        history_list = sorted(
            [r for r in all_runs if r.status not in ("진행중", "대기")],
            key=lambda r: r.sort_key,
            reverse=True,
        )
        if history_limit is not None and history_limit > 0:
            history_list = history_list[:history_limit]
        return snapshots, running_list + pending_list + history_list
