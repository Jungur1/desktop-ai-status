# -*- coding: utf-8 -*-
"""사용자 설정·상태 저장 및 경로·식별자 검증 모듈.

- 개인 경로를 코드에 하드코딩하지 않고 config.json 또는 감시자 config.json에서 탐색한다.
- 설정 저장은 임시 파일 + 원자적 교체(os.replace)를 사용해 기존 설정 손상을 방지한다.
- 업데이트 시 config.json과 data/는 보존된다.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional

APP_DIR = Path(__file__).resolve().parent
DATA_DIR = APP_DIR / "data"
CONFIG_FILENAME = "config.json"

UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
SAFE_QUEUE_RE = re.compile(r"^q[1-9]\d*$", re.IGNORECASE)
SAFE_WATCHER_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{1,32}$")

DEFAULT_HISTORY_LIMIT = 200
MIN_HISTORY_LIMIT = 20
MAX_HISTORY_LIMIT = 2000


def is_valid_uuid(value: Optional[str]) -> bool:
    if not value or not isinstance(value, str):
        return False
    return bool(UUID_RE.match(value.strip()))


def is_safe_watcher_id(value: Optional[str]) -> bool:
    if not value or not isinstance(value, str):
        return False
    return bool(SAFE_WATCHER_ID_RE.match(value.strip()))


def is_safe_queue_tag(value: Optional[str]) -> bool:
    if not value:
        return True
    if not isinstance(value, str):
        return False
    return bool(SAFE_QUEUE_RE.match(value.strip()))


def sanitize_path(raw: Any) -> Optional[Path]:
    """널 바이트나 제어 문자가 없는 안전한 로컬 경로만 허용한다."""
    if not raw or not isinstance(raw, (str, Path)):
        return None
    s = str(raw).strip()
    if not s or "\x00" in s or "\n" in s or "\r" in s:
        return None
    try:
        return Path(s).expanduser()
    except (OSError, ValueError):
        return None


def get_config_path(app_dir: Optional[Path] = None) -> Path:
    env_override = os.environ.get("DESKTOP_AI_STATUS_CONFIG", "").strip()
    if env_override:
        p = sanitize_path(env_override)
        if p is not None:
            return p
    base = app_dir if app_dir is not None else APP_DIR
    return base / CONFIG_FILENAME


def get_data_dir(app_dir: Optional[Path] = None) -> Path:
    base = app_dir if app_dir is not None else APP_DIR
    return base / "data"


def default_watcher_defs() -> List[Dict[str, Any]]:
    home = Path.home()
    return [
        {
            "id": "agy",
            "label": "agy",
            "dir": home / "inbox-watcher-agy",
            "queues": ["q1", "q2", "q3"],
            "required": True,
        },
        {
            "id": "claude-code",
            "label": "클로드 코드",
            "dir": home / "inbox-watcher",
            "queues": ["q1", "q2", "q3"],
            "required": True,
        },
        {
            "id": "codex",
            "label": "Codex",
            "dir": home / "inbox-watcher-codex",
            "queues": ["q1", "q2", "q3"],
            # 전용 감시자(Q1~Q3) 로그를 읽고, 로그에 없는 요청함 담당 기록(codex*)·Codex 세션 활동도 큐 카드에 붙인다.
            "required": True,
        },
        {
            "id": "qwen",
            "label": "Qwen 로컬",
            "dir": home / "inbox-watcher-qwen",
            "queues": ["q1"],
            "required": False,
        },
    ]


def default_config() -> Dict[str, Any]:
    return {
        "inboxDir": "",
        "watchers": [],
        "historyLimit": DEFAULT_HISTORY_LIMIT,
        "ui": {
            "geometry": "1560x900",
            "sashY": 530,
            "filterMode": "all",
            "queueFilterMode": "all",
            "topmost": False,
            "showRaw": False,
        },
        "updateCache": {},
    }


def load_config(config_path: Optional[Path] = None) -> Dict[str, Any]:
    cfg = default_config()
    path = config_path if config_path is not None else get_config_path()
    if not path.is_file():
        return cfg
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return cfg
    if not isinstance(raw, dict):
        return cfg

    if isinstance(raw.get("inboxDir"), str):
        cfg["inboxDir"] = raw["inboxDir"].strip()
    if isinstance(raw.get("watchers"), list):
        cfg["watchers"] = raw["watchers"]
    if isinstance(raw.get("historyLimit"), int):
        cfg["historyLimit"] = max(MIN_HISTORY_LIMIT, min(MAX_HISTORY_LIMIT, raw["historyLimit"]))
    if isinstance(raw.get("ui"), dict):
        ui_raw = raw["ui"]
        ui = dict(cfg["ui"])
        if isinstance(ui_raw.get("geometry"), str) and re.match(
            r"^\d{3,4}x\d{3,4}([+-]\d+[+-]\d+)?$", ui_raw["geometry"].strip()
        ):
            ui["geometry"] = ui_raw["geometry"].strip()
        if isinstance(ui_raw.get("sashY"), int) and 150 <= ui_raw["sashY"] <= 2000:
            ui["sashY"] = ui_raw["sashY"]
        if isinstance(ui_raw.get("filterMode"), str) and ui_raw["filterMode"] in (
            "all",
            "agy",
            "claude-code",
            "codex",
            "qwen",
            "attention",
        ):
            ui["filterMode"] = ui_raw["filterMode"]
        if isinstance(ui_raw.get("queueFilterMode"), str) and ui_raw["queueFilterMode"] in (
            "all",
            "q1",
            "q2",
            "q3",
            "legacy",
        ):
            ui["queueFilterMode"] = ui_raw["queueFilterMode"]
        if isinstance(ui_raw.get("topmost"), bool):
            ui["topmost"] = ui_raw["topmost"]
        if isinstance(ui_raw.get("showRaw"), bool):
            ui["showRaw"] = ui_raw["showRaw"]
        cfg["ui"] = ui
    if isinstance(raw.get("updateCache"), dict):
        cfg["updateCache"] = raw["updateCache"]
    return cfg


def save_config(cfg: Dict[str, Any], config_path: Optional[Path] = None) -> bool:
    """설정을 원자적으로 저장한다. 기존 파일의 알 수 없는 키를 잃지 않도록 병합한다."""
    path = config_path if config_path is not None else get_config_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        existing: Dict[str, Any] = {}
        if path.is_file():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8-sig"))
                if isinstance(loaded, dict):
                    existing = loaded
            except (OSError, ValueError):
                existing = {}

        merged = dict(existing)
        for k, v in cfg.items():
            if k == "ui" and isinstance(v, dict) and isinstance(existing.get("ui"), dict):
                merged["ui"] = {**existing["ui"], **v}
            else:
                merged[k] = v

        encoded = json.dumps(merged, ensure_ascii=False, indent=2) + "\n"
        tmp_path: Optional[Path] = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=str(path.parent),
                prefix=f".{path.name}.",
                suffix=".tmp",
                delete=False,
            ) as f:
                tmp_path = Path(f.name)
                f.write(encoded)
                f.flush()
                os.fsync(f.fileno())
            os.replace(str(tmp_path), str(path))
            tmp_path = None
            return True
        finally:
            if tmp_path is not None and tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass
    except OSError:
        return False


def resolve_watcher_defs(cfg: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    """설정 또는 기본값에서 감시자 정의 목록을 반환한다."""
    defaults = default_watcher_defs()
    if not cfg or not isinstance(cfg.get("watchers"), list) or not cfg["watchers"]:
        return defaults

    resolved: List[Dict[str, Any]] = []
    for item in cfg["watchers"]:
        if not isinstance(item, dict):
            continue
        wid = str(item.get("id") or "").strip()
        if not is_safe_watcher_id(wid):
            continue
        wdir = sanitize_path(item.get("dir"))
        if wdir is None:
            continue
        raw_queues = item.get("queues") or []
        queues = [str(q).lower() for q in raw_queues if isinstance(q, str) and is_safe_queue_tag(q)]
        resolved.append(
            {
                "id": wid,
                "label": str(item.get("label") or wid).strip(),
                "dir": wdir,
                "queues": queues,
                "required": bool(item.get("required", False)),
            }
        )
    if not resolved:
        return defaults
    # 예전 config.json의 감시자 목록에 codex가 없으면 기본 codex 항목을 자동으로 붙인다.
    if not any(w["id"] == "codex" for w in resolved):
        codex_def = next((d for d in defaults if d["id"] == "codex"), None)
        if codex_def is not None:
            insert_at = next((i for i, w in enumerate(resolved) if w["id"] == "qwen"), len(resolved))
            resolved.insert(insert_at, dict(codex_def))
    return resolved


def discover_inbox_dir(
    cfg: Optional[Dict[str, Any]] = None,
    watcher_defs: Optional[List[Dict[str, Any]]] = None,
) -> Path:
    """요청함 폴더를 config.json -> 감시자 config.json -> 기본값 순으로 탐색한다."""
    env_inbox = os.environ.get("DESKTOP_AI_STATUS_INBOX", "").strip()
    if env_inbox:
        p = sanitize_path(env_inbox)
        if p is not None:
            return p

    if cfg and isinstance(cfg.get("inboxDir"), str) and cfg["inboxDir"].strip():
        p = sanitize_path(cfg["inboxDir"])
        if p is not None:
            return p

    defs = watcher_defs if watcher_defs is not None else resolve_watcher_defs(cfg)
    for wdef in defs:
        root_dir = sanitize_path(wdef.get("dir"))
        if root_dir is None:
            continue
        wcfg_path = root_dir / "config.json"
        if not wcfg_path.is_file():
            continue
        try:
            wcfg = json.loads(wcfg_path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            continue
        if isinstance(wcfg, dict):
            for key in ("inbox", "inboxDir"):
                val = wcfg.get(key)
                p = sanitize_path(val)
                if p is not None:
                    return p

    return Path.home() / "inbox"
