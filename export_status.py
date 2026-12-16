# -*- coding: utf-8 -*-
"""데스크탑 AI 작업 현황판 데이터를 JSON으로 내보내는 스크립트.

기존 log_parser.py의 읽기 전용 파싱 로직을 재사용해
구글 드라이브 요청함 폴더에 _데스크탑현황.json을 원자적으로 저장한다.
세션 ID·토큰·키·로컬 경로 등 민감 정보는 제외한다.
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import log_parser as lp  # noqa: E402

KST = timezone(timedelta(hours=9))
DEFAULT_OUTPUT_PATH = lp.DEFAULT_INBOX_DIR / "_데스크탑현황.json"
DEFAULT_RECENT_LIMIT = 20


def _to_kst_iso(dt: Optional[datetime]) -> Optional[str]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=KST)
    else:
        dt = dt.astimezone(KST)
    return dt.isoformat(timespec="seconds")


def _serialize_current(run: lp.RunEntry) -> Dict[str, Any]:
    elapsed_sec = run.elapsed_sec
    return {
        "title": run.title,
        "sender": run.sender,
        "stage": run.stage,
        "started_at": _to_kst_iso(run.start_time),
        "elapsed_sec": elapsed_sec,
        "elapsed_text": lp.format_duration_ko(elapsed_sec) if elapsed_sec is not None else "",
        "est_end_at": _to_kst_iso(run.est_end_time),
        "est_remaining_sec": run.est_remaining_sec,
        "eta_short": run.eta_short,
    }


def _serialize_pending(run: lp.RunEntry) -> Dict[str, Any]:
    return {
        "position": run.queue_position,
        "title": run.title,
        "sender": run.sender,
        "created_at": _to_kst_iso(run.start_time),
        "est_start_at": _to_kst_iso(run.est_start_time),
        "est_end_at": _to_kst_iso(run.est_end_time),
        "eta_short": run.eta_short,
    }


def _serialize_queue(snap: lp.WatcherSnapshot) -> Dict[str, Any]:
    avg_min = None
    if snap.duration_stats and snap.duration_stats.avg_min is not None:
        avg_min = round(snap.duration_stats.avg_min, 2)

    return {
        "engine": snap.watcher_id,
        "engine_label": snap.watcher_base_label or snap.watcher_id,
        "queue": snap.queue_tag,
        "label": snap.label,
        "state": snap.state_label,
        "running": bool(snap.running),
        "paused": bool(snap.paused),
        "current": _serialize_current(snap.current_run) if snap.current_run else None,
        "pending_count": len(snap.pending_runs),
        "pending": [_serialize_pending(p) for p in snap.pending_runs],
        "today": {
            "done": snap.today_done,
            "check": snap.today_check,
            "fail": snap.today_fail,
            "running": snap.today_running,
        },
        "avg_duration_min": avg_min,
    }


def _serialize_recent(run: lp.RunEntry) -> Dict[str, Any]:
    return {
        "title": run.title,
        "engine": run.watcher_id,
        "engine_label": run.watcher_base_label or run.watcher_id,
        "queue": run.queue_tag,
        "label": run.watcher_label,
        "sender": run.sender,
        "status": run.status,
        "started_at": _to_kst_iso(run.start_time),
        "ended_at": _to_kst_iso(run.end_time),
        "duration_min": round(run.duration_min, 2) if run.duration_min is not None else None,
    }


def build_status_payload(
    inbox_dir: Path = lp.DEFAULT_INBOX_DIR,
    recent_limit: int = DEFAULT_RECENT_LIMIT,
) -> Dict[str, Any]:
    now_kst = datetime.now(KST)
    now_naive = now_kst.replace(tzinfo=None)
    snapshots, all_runs = lp.collect_all(now=now_naive, inbox_dir=inbox_dir)

    queues = [_serialize_queue(snap) for snap in snapshots]

    # 최근 작업: 대기 항목은 queues[].pending에 있으므로 진행중·완료·확인필요·실패 등 실제 기록 위주로 최신순 정렬
    recent_candidates = [r for r in all_runs if r.status != "대기"]
    recent_candidates.sort(
        key=lambda r: (r.end_time or r.start_time or datetime.min),
        reverse=True,
    )
    recent = [_serialize_recent(r) for r in recent_candidates[:recent_limit]]

    usage: Dict[str, Any] = {}
    for snap in snapshots:
        u = snap.engine_usage
        if u is None or snap.watcher_id in usage:
            continue
        usage[snap.watcher_id] = {
            "headline": u.headline,
            "detail": u.detail,
            "level": u.level,
            "percent": round(u.bar_percent, 1) if u.bar_percent is not None else None,
        }

    hostname = os.environ.get("COMPUTERNAME") or socket.gethostname()
    summary = {
        "total_queues": len(queues),
        "running_queues": sum(1 for q in queues if q["running"]),
        "paused_queues": sum(1 for q in queues if q["paused"]),
        "pending_tasks": sum(q["pending_count"] for q in queues),
        "today_done": sum(q["today"]["done"] for q in queues),
        "today_check": sum(q["today"]["check"] for q in queues),
        "today_fail": sum(q["today"]["fail"] for q in queues),
    }

    return {
        "updated_at": now_kst.isoformat(timespec="seconds"),
        "hostname": hostname,
        "summary": summary,
        "queues": queues,
        "usage": usage,
        "recent": recent,
    }


def write_json_atomic(target_path: Path, payload: Dict[str, Any]) -> None:
    parent = target_path.parent
    if not parent.exists():
        raise FileNotFoundError(f"Output directory does not exist: {parent}")

    encoded = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    tmp_path: Optional[Path] = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(parent),
            prefix=f".{target_path.name}.",
            suffix=".tmp",
            delete=False,
        ) as f:
            tmp_path = Path(f.name)
            f.write(encoded)
            f.flush()
            os.fsync(f.fileno())

        last_err: Optional[OSError] = None
        for attempt in range(4):
            try:
                os.replace(str(tmp_path), str(target_path))
                tmp_path = None
                return
            except PermissionError as exc:
                last_err = exc
                time.sleep(0.2 * (attempt + 1))
        if last_err is not None:
            raise last_err
    finally:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Export desktop AI watcher status to JSON.")
    parser.add_argument(
        "--output",
        type=Path,
        default=DEFAULT_OUTPUT_PATH,
        help="Output JSON file path",
    )
    parser.add_argument(
        "--inbox-dir",
        type=Path,
        default=lp.DEFAULT_INBOX_DIR,
        help="Inbox directory path",
    )
    parser.add_argument(
        "--recent-limit",
        type=int,
        default=DEFAULT_RECENT_LIMIT,
        help="Maximum number of recent entries",
    )
    args = parser.parse_args(argv)

    if not args.output.parent.exists():
        return 0

    payload = build_status_payload(
        inbox_dir=args.inbox_dir,
        recent_limit=max(1, args.recent_limit),
    )
    write_json_atomic(args.output, payload)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
