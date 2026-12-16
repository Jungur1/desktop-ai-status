# -*- coding: utf-8 -*-
"""GitHub Releases 공개 API 기반 앱 내 업데이트 확인 및 자동 업데이트 모듈.

설계 원칙:
- GitHub CLI가 인증과 최신 조회를 담당하며 앱은 토큰을 읽거나 저장하지 않는다.
- 요청함·볼트 내용 등 로컬 데이터는 절대 외부로 전송하지 않는다.
- 상시 백그라운드 업데이트 폴링이나 사용자 동의 없는 자동 설치를 하지 않는다.
- SHA-256 무결성 검증에 실패하거나 체크섬이 없으면 즉시 중단하고 파일을 실행하지 않는다.
- config.json·data/를 보존한 채 교체하고, 실패 시 이전 버전으로 자동 롤백한다.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from version import (
    APP_NAME,
    APP_VERSION,
    GITHUB_LATEST_RELEASE_API,
    GITHUB_RELEASES_URL,
    GITHUB_REPO_URL,
)

SEMVER_RE = re.compile(r"^[vV]?(\d+)\.(\d+)\.(\d+)$")
SHA256_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")
SHA256_NOTES_RE = re.compile(r"SHA-?256\s*[:：]\s*`?([0-9a-fA-F]{64})`?", re.IGNORECASE)
DEFAULT_TIMEOUT_SEC = 5.0
DOWNLOAD_TIMEOUT_SEC = 30.0
ALLOWED_OPEN_PREFIXES = (
    "https://github.com/",
    "https://objects.githubusercontent.com/",
    "https://release-assets.githubusercontent.com/",
    "https://api.github.com/",
)
LOCAL_TEST_PREFIXES = (
    "http://127.0.0.1:",
    "http://localhost:",
)
PRESERVE_ENTRY_NAMES = ("config.json", "data")
UPDATE_RESULT_FILENAME = "update_result.json"

CREATE_NO_WINDOW = 0x08000000
CREATE_NEW_PROCESS_GROUP = 0x00000200


class UpdateError(Exception):
    """자동 업데이트 단계별 오류(복구 안내 포함)."""

    def __init__(self, code: str, message: str, recovery: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.recovery = recovery or default_recovery_guide(code)


def default_recovery_guide(error_code: str) -> str:
    if error_code in {"SHA256_MISMATCH", "SHA256_MISSING"}:
        return (
            "기존 버전과 설정(config.json)·데이터(data/)는 변경되지 않았습니다. "
            "잠시 후 다시 시도하거나 GitHub 릴리스 페이지에서 패키지와 SHA-256 값을 직접 확인한 뒤 수동 교체하세요."
        )
    if error_code in {"NETWORK_ERROR", "TIMEOUT", "DOWNLOAD_FAILED"}:
        return (
            "기존 버전은 그대로 유지되었습니다. 인터넷 연결을 확인한 뒤 다시 시도하거나 "
            "GitHub 릴리스 페이지에서 수동으로 내려받아 교체하세요."
        )
    return (
        "기존 버전과 설정(config.json)·데이터(data/)는 안전하게 유지되었습니다. "
        "다시 시도하거나 GitHub 릴리스 페이지에서 최신 .zip을 내려받아 수동 교체할 수 있습니다."
    )


def parse_semver(version_str: str) -> Optional[Tuple[int, int, int]]:
    raw = str(version_str or "").strip()
    m = SEMVER_RE.match(raw)
    if not m:
        return None
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)))


def compare_semver(current_version: str, latest_version: str) -> Optional[int]:
    cur = parse_semver(current_version)
    lat = parse_semver(latest_version)
    if cur is None or lat is None:
        return None
    if lat > cur:
        return 1
    if lat < cur:
        return -1
    return 0


def _format_published_date(raw_iso: str) -> str:
    raw = str(raw_iso or "").strip()
    if not raw:
        return ""
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        return dt.strftime("%Y-%m-%d")
    except Exception:
        return raw[:10] if len(raw) >= 10 else raw


def _extract_digest_sha256(asset: Dict[str, Any]) -> str:
    digest = str(asset.get("digest") or "").strip()
    if digest.lower().startswith("sha256:"):
        candidate = digest.split(":", 1)[1].strip()
        if SHA256_HEX_RE.match(candidate):
            return candidate.lower()
    return ""


def parse_sha256_text(text: str, asset_name: str = "") -> str:
    target_lower = str(asset_name or "").strip().lower()
    fallback_hash = ""
    lines = [ln.strip() for ln in str(text or "").splitlines() if ln.strip()]
    for ln in lines:
        parts = ln.split()
        if not parts:
            continue
        candidate = parts[0].strip().lower()
        if not SHA256_HEX_RE.match(candidate):
            continue
        if len(parts) == 1:
            if not fallback_hash:
                fallback_hash = candidate
            continue
        fname = parts[-1].lstrip("*").strip()
        fname_base = Path(fname).name.lower()
        if target_lower and (fname.lower() == target_lower or fname_base == target_lower):
            return candidate
        if not fallback_hash:
            fallback_hash = candidate
    return fallback_hash


def extract_sha256_from_notes(notes: str, asset_name: str = "") -> str:
    text = str(notes or "")
    if not text:
        return ""
    if asset_name:
        lines = text.splitlines()
        for idx, line in enumerate(lines):
            if asset_name.lower() in line.lower():
                window = "\n".join(lines[max(0, idx - 1) : min(len(lines), idx + 3)])
                m = SHA256_NOTES_RE.search(window)
                if m:
                    return m.group(1).lower()
    m = SHA256_NOTES_RE.search(text)
    if m:
        return m.group(1).lower()
    return ""


def _pick_download_asset(release: Dict[str, Any]) -> Tuple[str, str, int, str, str]:
    assets = release.get("assets")
    checksum_url = ""
    if isinstance(assets, list):
        zip_assets = [
            a
            for a in assets
            if isinstance(a, dict)
            and str(a.get("name", "")).lower().endswith(".zip")
            and str(a.get("browser_download_url", "")).startswith("https://")
        ]
        checksum_assets = [
            a
            for a in assets
            if isinstance(a, dict)
            and (
                str(a.get("name", "")).lower().endswith(".sha256")
                or str(a.get("name", "")).lower() in {"sha256sums.txt", "sha256sums", "checksums.txt"}
            )
            and str(a.get("browser_download_url", "")).startswith("https://")
        ]
        if checksum_assets:
            checksum_url = str(checksum_assets[0].get("browser_download_url", "")).strip()
        if zip_assets:
            first = zip_assets[0]
            asset_name = str(first.get("name", "")).strip()
            for ca in checksum_assets:
                cname = str(ca.get("name", "")).lower()
                if asset_name and asset_name.lower() in cname:
                    checksum_url = str(ca.get("browser_download_url", "")).strip()
                    break
            try:
                asset_size = int(first.get("size") or 0)
            except Exception:
                asset_size = 0
            asset_sha = _extract_digest_sha256(first)
            if not asset_sha:
                asset_sha = extract_sha256_from_notes(str(release.get("body") or ""), asset_name)
            return (
                str(first.get("browser_download_url", "")).strip(),
                asset_name,
                asset_size,
                asset_sha,
                checksum_url,
            )
    html_url = str(release.get("html_url", "")).strip()
    if html_url.startswith("https://"):
        return (html_url, "", 0, "", checksum_url)
    return (GITHUB_RELEASES_URL, "", 0, "", checksum_url)


def _error_result(
    current_version: str,
    error_code: str,
    error_message: str,
    checked_at: Optional[datetime] = None,
) -> Dict[str, Any]:
    now = checked_at or datetime.now()
    return {
        "ok": False,
        "status": "error",
        "hasUpdate": False,
        "currentVersion": current_version,
        "latestVersion": "",
        "latestTag": "",
        "releaseName": "",
        "publishedAt": "",
        "publishedAtRaw": "",
        "releaseNotes": "",
        "releaseUrl": GITHUB_RELEASES_URL,
        "downloadUrl": GITHUB_RELEASES_URL,
        "assetName": "",
        "assetSize": 0,
        "assetSha256": "",
        "checksumUrl": "",
        "repoUrl": GITHUB_REPO_URL,
        "checkedAt": now.strftime("%Y-%m-%d %H:%M"),
        "checkedDate": now.strftime("%Y-%m-%d"),
        "fromCache": False,
        "errorCode": error_code,
        "errorMessage": error_message,
    }


def parse_release_payload(
    payload: Any,
    current_version: str = APP_VERSION,
    checked_at: Optional[datetime] = None,
) -> Dict[str, Any]:
    now = checked_at or datetime.now()
    checked_at_str = now.strftime("%Y-%m-%d %H:%M")
    checked_date_str = now.strftime("%Y-%m-%d")

    release: Optional[Dict[str, Any]] = None
    if isinstance(payload, list):
        for item in payload:
            if not isinstance(item, dict):
                continue
            if item.get("draft") or item.get("prerelease"):
                continue
            release = item
            break
        if release is None:
            return _error_result(current_version, "NO_STABLE_RELEASE", "안정 릴리스가 아직 게시되지 않았습니다.", now)
    elif isinstance(payload, dict):
        if payload.get("draft") or payload.get("prerelease"):
            return _error_result(
                current_version,
                "PRERELEASE_OR_DRAFT",
                "사전 릴리스 또는 초안은 업데이트 대상으로 취급하지 않습니다.",
                now,
            )
        release = payload
    else:
        return _error_result(current_version, "INVALID_RESPONSE", "GitHub 릴리스 응답 형식이 올바르지 않습니다.", now)

    tag_name = str(release.get("tag_name") or "").strip()
    parsed_latest = parse_semver(tag_name)
    if parsed_latest is None:
        return _error_result(
            current_version,
            "INVALID_VERSION",
            f"릴리스 버전 형식({tag_name or '없음'})을 해석할 수 없습니다.",
            now,
        )

    latest_version = f"{parsed_latest[0]}.{parsed_latest[1]}.{parsed_latest[2]}"
    cmp_val = compare_semver(current_version, latest_version)
    if cmp_val is None:
        return _error_result(current_version, "INVALID_CURRENT_VERSION", "현재 앱 버전 형식이 올바르지 않습니다.", now)

    has_update = cmp_val > 0
    release_name = str(release.get("name") or "").strip() or f"v{latest_version}"
    published_raw = str(release.get("published_at") or release.get("created_at") or "").strip()
    published_date = _format_published_date(published_raw)
    release_notes = str(release.get("body") or "").strip()
    release_url = str(release.get("html_url") or "").strip()
    if not release_url.startswith("https://"):
        release_url = GITHUB_RELEASES_URL
    download_url, asset_name, asset_size, asset_sha256, checksum_url = _pick_download_asset(release)

    return {
        "ok": True,
        "status": "update_available" if has_update else "up_to_date",
        "hasUpdate": has_update,
        "currentVersion": current_version,
        "latestVersion": latest_version,
        "latestTag": tag_name if tag_name.startswith(("v", "V")) else f"v{latest_version}",
        "releaseName": release_name,
        "publishedAt": published_date,
        "publishedAtRaw": published_raw,
        "releaseNotes": release_notes,
        "releaseUrl": release_url,
        "downloadUrl": download_url,
        "assetName": asset_name,
        "assetSize": asset_size,
        "assetSha256": asset_sha256,
        "checksumUrl": checksum_url,
        "repoUrl": GITHUB_REPO_URL,
        "checkedAt": checked_at_str,
        "checkedDate": checked_date_str,
        "fromCache": False,
        "errorCode": "",
        "errorMessage": "",
    }


def is_cache_valid_for_today(
    cache: Any,
    current_version: str = APP_VERSION,
    today: Optional[str] = None,
) -> bool:
    if not isinstance(cache, dict):
        return False
    today_str = today or datetime.now().strftime("%Y-%m-%d")
    if str(cache.get("checkedDate", "")) != today_str:
        return False
    if str(cache.get("status", "")) not in {"up_to_date", "update_available"}:
        return False
    if str(cache.get("currentVersion", "")) != current_version:
        return False
    if parse_semver(str(cache.get("latestVersion", ""))) is None:
        return False
    return True


def build_cached_result(cache: Dict[str, Any], current_version: str = APP_VERSION) -> Dict[str, Any]:
    latest_ver = str(cache.get("latestVersion", "")).strip()
    cmp_val = compare_semver(current_version, latest_ver)
    has_update = bool(cmp_val is not None and cmp_val > 0)
    try:
        asset_size = int(cache.get("assetSize") or 0)
    except Exception:
        asset_size = 0
    return {
        "ok": True,
        "status": "update_available" if has_update else "up_to_date",
        "hasUpdate": has_update,
        "currentVersion": current_version,
        "latestVersion": latest_ver,
        "latestTag": str(cache.get("latestTag") or (f"v{latest_ver}" if latest_ver else "")),
        "releaseName": str(cache.get("releaseName") or ""),
        "publishedAt": str(cache.get("publishedAt") or ""),
        "publishedAtRaw": str(cache.get("publishedAtRaw") or ""),
        "releaseNotes": str(cache.get("releaseNotes") or ""),
        "releaseUrl": str(cache.get("releaseUrl") or GITHUB_RELEASES_URL),
        "downloadUrl": str(cache.get("downloadUrl") or GITHUB_RELEASES_URL),
        "assetName": str(cache.get("assetName") or ""),
        "assetSize": asset_size,
        "assetSha256": str(cache.get("assetSha256") or ""),
        "checksumUrl": str(cache.get("checksumUrl") or ""),
        "repoUrl": GITHUB_REPO_URL,
        "checkedAt": str(cache.get("checkedAt") or ""),
        "checkedDate": str(cache.get("checkedDate") or ""),
        "fromCache": True,
        "errorCode": "",
        "errorMessage": "",
    }


def sanitize_update_cache(raw: Any) -> Dict[str, Any]:
    if not isinstance(raw, dict):
        return {}
    allowed_keys = (
        "status",
        "hasUpdate",
        "currentVersion",
        "latestVersion",
        "latestTag",
        "releaseName",
        "publishedAt",
        "publishedAtRaw",
        "releaseNotes",
        "releaseUrl",
        "downloadUrl",
        "assetName",
        "assetSize",
        "assetSha256",
        "checksumUrl",
        "checkedAt",
        "checkedDate",
        "errorCode",
        "errorMessage",
    )
    out: Dict[str, Any] = {}
    for k in allowed_keys:
        if k in raw:
            val = raw[k]
            if k == "releaseNotes" and isinstance(val, str) and len(val) > 8000:
                val = val[:8000] + "\n..."
            out[k] = val
    return out


def is_safe_update_url(url: str, allow_local_http: bool = False) -> bool:
    cleaned = str(url or "").strip()
    if any(cleaned.startswith(prefix) for prefix in ALLOWED_OPEN_PREFIXES):
        return True
    if allow_local_http and any(cleaned.startswith(prefix) for prefix in LOCAL_TEST_PREFIXES):
        return True
    return False


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def __init__(self, allow_local_http: bool = False) -> None:
        super().__init__()
        self._allow_local_http = allow_local_http

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not is_safe_update_url(newurl, allow_local_http=self._allow_local_http):
            raise urllib.error.URLError(f"허용되지 않은 리다이렉트 주소: {newurl}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _gh_latest(timeout: float) -> Optional[bytes]:
    # Use the installed CLI, never an executable in the working directory.
    if sys.platform != "win32":
        return None
    cli = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "GitHub CLI" / "gh.exe"
    if not cli.is_file():
        return None
    try:
        result = subprocess.run(
            [str(cli), "api", "--hostname", "github.com",
             GITHUB_LATEST_RELEASE_API],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            creationflags=CREATE_NO_WINDOW, timeout=timeout,
            env={**os.environ, "GH_PROMPT_DISABLED": "1", "GH_DEBUG": ""},
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return result.stdout if result.returncode == 0 else None


def fetch_latest_release(
    api_url=GITHUB_LATEST_RELEASE_API, current_version=APP_VERSION,
    timeout_sec=DEFAULT_TIMEOUT_SEC, fetcher=None, checked_at=None,
):
    result = _fetch_api(api_url, current_version, timeout_sec, fetcher, checked_at)
    if result["ok"] or fetcher is not None or api_url != GITHUB_LATEST_RELEASE_API:
        return result
    try:
        req = urllib.request.Request(GITHUB_RELEASES_URL + "/latest", method="HEAD")
        with urllib.request.build_opener(_SafeRedirectHandler()).open(req, timeout=timeout_sec) as resp:
            url = resp.geturl()
        prefix = GITHUB_RELEASES_URL + "/tag/"
        tag = url[len(prefix):]
        if not url.startswith(prefix) or not re.fullmatch(r"v[0-9]+[.][0-9]+[.][0-9]+", tag):
            return result
        base = GITHUB_RELEASES_URL + "/download/" + tag + "/"
        names = (f"desktop-ai-status-{tag}.zip", "SHA256SUMS.txt")
        return parse_release_payload({
            "tag_name": tag, "html_url": url,
            "assets": [{"name": n, "browser_download_url": base + n} for n in names],
        }, current_version, checked_at)
    except (OSError, ValueError):
        return result


def _fetch_api(
    api_url: str = GITHUB_LATEST_RELEASE_API,
    current_version: str = APP_VERSION,
    timeout_sec: float = DEFAULT_TIMEOUT_SEC,
    fetcher: Optional[Callable[[str, float], Tuple[int, str, Dict[str, str]]]] = None,
    checked_at: Optional[datetime] = None,
) -> Dict[str, Any]:
    now = checked_at or datetime.now()
    try:
        if fetcher is not None:
            status_code, body_text, _ = fetcher(api_url, timeout_sec)
        elif api_url == GITHUB_LATEST_RELEASE_API and (body := _gh_latest(timeout_sec)):
            status_code, body_text = 200, body.decode("utf-8", errors="replace")
        else:
            req = urllib.request.Request(
                api_url,
                headers={
                    "Accept": "application/vnd.github+json",
                    "User-Agent": f"{APP_NAME}/{current_version}",
                    "X-GitHub-Api-Version": "2022-11-28",
                },
                method="GET",
            )
            with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
                status_code = int(getattr(resp, "status", 200))
                body_text = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        code = int(getattr(exc, "code", 0) or 0)
        hdrs = {k.lower(): v for k, v in (exc.headers.items() if exc.headers else [])}
        if code == 404:
            return _error_result(current_version, "NO_RELEASE", "게시된 GitHub 릴리스가 아직 없습니다.", now)
        if (code == 403 and hdrs.get("x-ratelimit-remaining") == "0") or code == 429:
            return _error_result(
                current_version,
                "RATE_LIMITED",
                "GitHub API 요청 제한에 도달했습니다. 잠시 후 다시 시도하세요.",
                now,
            )
        return _error_result(current_version, f"HTTP_{code}", f"GitHub 응답 오류 (HTTP {code})", now)
    except (TimeoutError, socket.timeout):
        return _error_result(current_version, "TIMEOUT", "업데이트 서버 응답 시간이 초과되었습니다.", now)
    except urllib.error.URLError:
        return _error_result(current_version, "NETWORK_ERROR", "네트워크에 연결할 수 없습니다.", now)
    except Exception as exc:
        return _error_result(current_version, "UNKNOWN_ERROR", f"업데이트 확인 중 오류: {exc}", now)

    if status_code == 404:
        return _error_result(current_version, "NO_RELEASE", "게시된 GitHub 릴리스가 아직 없습니다.", now)
    if status_code in (403, 429):
        return _error_result(current_version, "RATE_LIMITED", "GitHub API 요청 제한에 도달했습니다.", now)
    if status_code < 200 or status_code >= 300:
        return _error_result(current_version, f"HTTP_{status_code}", f"GitHub 응답 오류 (HTTP {status_code})", now)

    try:
        payload = json.loads(body_text)
    except Exception:
        return _error_result(current_version, "INVALID_JSON", "GitHub 릴리스 응답을 JSON으로 해석할 수 없습니다.", now)

    return parse_release_payload(payload, current_version=current_version, checked_at=now)


def compute_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest().lower()


def download_file_with_progress(
    url: str,
    dest_path: Path,
    *,
    expected_size: int = 0,
    timeout_sec: float = DOWNLOAD_TIMEOUT_SEC,
    on_progress: Optional[Callable[[int, int], None]] = None,
    allow_local_http: bool = False,
    current_version: str = APP_VERSION,
) -> Tuple[int, str]:
    if not is_safe_update_url(url, allow_local_http=allow_local_http):
        raise UpdateError("INVALID_URL", f"허용되지 않은 다운로드 주소입니다: {url}")

    opener = urllib.request.build_opener(_SafeRedirectHandler(allow_local_http=allow_local_http))
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": f"{APP_NAME}/{current_version}",
            "Accept": "application/octet-stream, */*",
        },
        method="GET",
    )
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    h = hashlib.sha256()
    downloaded = 0
    total = max(0, int(expected_size or 0))
    last_cb_bytes = 0

    try:
        with opener.open(req, timeout=timeout_sec) as resp:
            status = int(getattr(resp, "status", 200))
            if status < 200 or status >= 300:
                raise UpdateError("DOWNLOAD_FAILED", f"패키지 다운로드 실패 (HTTP {status})")
            cl = resp.headers.get("Content-Length")
            if cl and str(cl).isdigit():
                total = int(cl)
            with dest_path.open("wb") as out:
                while True:
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    out.write(chunk)
                    h.update(chunk)
                    downloaded += len(chunk)
                    if on_progress and (downloaded - last_cb_bytes >= 65536 or (total > 0 and downloaded >= total)):
                        last_cb_bytes = downloaded
                        on_progress(downloaded, total)
    except UpdateError:
        raise
    except (TimeoutError, socket.timeout) as exc:
        raise UpdateError("TIMEOUT", f"다운로드 시간이 초과되었습니다: {exc}") from exc
    except urllib.error.HTTPError as exc:
        raise UpdateError("DOWNLOAD_FAILED", f"패키지 다운로드 오류 (HTTP {exc.code})") from exc
    except urllib.error.URLError as exc:
        raise UpdateError("NETWORK_ERROR", f"다운로드 중 네트워크 오류: {exc.reason}") from exc
    except Exception as exc:
        raise UpdateError("DOWNLOAD_FAILED", f"패키지 다운로드 중 오류: {exc}") from exc

    if downloaded <= 0:
        raise UpdateError("DOWNLOAD_FAILED", "다운로드된 패키지 파일이 비어 있습니다.")

    if on_progress:
        on_progress(downloaded, total or downloaded)
    return downloaded, h.hexdigest().lower()


def resolve_expected_sha256(
    update_info: Dict[str, Any],
    *,
    timeout_sec: float = 15.0,
    allow_local_http: bool = False,
    current_version: str = APP_VERSION,
) -> Tuple[str, str]:
    direct = str(update_info.get("assetSha256") or "").strip().lower()
    if SHA256_HEX_RE.match(direct):
        return direct, "github_digest"

    asset_name = str(update_info.get("assetName") or "").strip()
    checksum_url = str(update_info.get("checksumUrl") or "").strip()
    if checksum_url and is_safe_update_url(checksum_url, allow_local_http=allow_local_http):
        try:
            opener = urllib.request.build_opener(_SafeRedirectHandler(allow_local_http=allow_local_http))
            req = urllib.request.Request(
                checksum_url,
                headers={"User-Agent": f"{APP_NAME}/{current_version}"},
                method="GET",
            )
            with opener.open(req, timeout=timeout_sec) as resp:
                text = resp.read().decode("utf-8", errors="replace")
            parsed = parse_sha256_text(text, asset_name=asset_name)
            if parsed:
                return parsed, "checksum_asset"
        except Exception:
            pass

    from_notes = extract_sha256_from_notes(str(update_info.get("releaseNotes") or ""), asset_name=asset_name)
    if from_notes:
        return from_notes, "release_notes"

    return "", ""


def _has_entry_point(folder: Path) -> bool:
    return (folder / "viewer.pyw").is_file() or (folder / f"{APP_NAME}.exe").is_file()


def extract_and_validate_zip(zip_path: Path, extract_dir: Path) -> Path:
    extract_dir.mkdir(parents=True, exist_ok=True)
    extract_resolved = extract_dir.resolve()
    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            bad = zf.testzip()
            if bad is not None:
                raise UpdateError("CORRUPT_ZIP", f"압축 파일이 손상되었습니다({bad}).")
            for info in zf.infolist():
                member_path = (extract_resolved / info.filename).resolve()
                if not (member_path == extract_resolved or extract_resolved in member_path.parents):
                    raise UpdateError("UNSAFE_ZIP_PATH", f"허용되지 않은 압축 경로가 포함되어 있습니다: {info.filename}")
            zf.extractall(extract_resolved)
    except UpdateError:
        raise
    except zipfile.BadZipFile as exc:
        raise UpdateError("CORRUPT_ZIP", f"유효한 ZIP 파일이 아닙니다: {exc}") from exc
    except Exception as exc:
        raise UpdateError("EXTRACT_FAILED", f"압축 해제 중 오류: {exc}") from exc

    payload_root: Optional[Path] = None
    for cand in (extract_resolved / APP_NAME, extract_resolved):
        if _has_entry_point(cand):
            payload_root = cand
            break
    if payload_root is None:
        subdirs = [p for p in extract_resolved.iterdir() if p.is_dir()]
        if len(subdirs) == 1 and _has_entry_point(subdirs[0]):
            payload_root = subdirs[0]

    if payload_root is None:
        raise UpdateError(
            "INVALID_PACKAGE",
            "다운로드한 패키지 안에서 실행 파일(viewer.pyw 또는 DesktopAIStatus.exe)을 찾을 수 없습니다.",
        )

    # 안전장치: 사용자 설정·데이터가 페이로드에 섞여 있더라도 절대 덮어쓰지 않도록 제거
    for preserve in PRESERVE_ENTRY_NAMES:
        for item in list(payload_root.iterdir()):
            if item.name.lower() == preserve.lower():
                if item.is_dir():
                    shutil.rmtree(item, ignore_errors=True)
                else:
                    try:
                        item.unlink()
                    except Exception:
                        pass

    return payload_root


def _ps_quote(value: str) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def _resolve_restart_command(install_dir: Path, extra_args: Optional[List[str]] = None) -> Tuple[str, List[str]]:
    exe_path = install_dir / f"{APP_NAME}.exe"
    if exe_path.is_file():
        return str(exe_path), list(extra_args or [])

    viewer_path = install_dir / "viewer.pyw"
    py_exe = Path(sys.executable)
    if py_exe.name.lower() == "python.exe":
        pyw = py_exe.with_name("pythonw.exe")
        if pyw.is_file():
            py_exe = pyw
    return str(py_exe), [str(viewer_path)] + list(extra_args or [])


def build_apply_script(
    *,
    old_pid: int,
    install_dir: Path,
    payload_dir: Path,
    staging_dir: Path,
    from_version: str,
    to_version: str,
    sha256: str,
    restart_after: bool = True,
    restart_args: Optional[List[str]] = None,
    wait_timeout_sec: int = 25,
    simulate_apply_failure: bool = False,
) -> str:
    """앱 종료 대기 -> 백업 -> config.json·data/ 보존 교체 -> 실패 시 자동 롤백 -> 숨김 재시작 스크립트."""
    launch_exe, launch_args = _resolve_restart_command(install_dir, restart_args)
    args_literal = _ps_quote(subprocess.list2cmdline(launch_args))
    restart_flag = "$true" if restart_after else "$false"
    sim_fail_line = "throw 'SIMULATED_APPLY_FAILURE'" if simulate_apply_failure else ""

    return f"""# -*- coding: utf-8 -*-
$ErrorActionPreference = 'Stop'

$OldPid = {int(old_pid)}
$InstallDir = {_ps_quote(str(install_dir.resolve()))}
$PayloadDir = {_ps_quote(str(payload_dir.resolve()))}
$StagingDir = {_ps_quote(str(staging_dir.resolve()))}
$BackupDir = Join-Path $StagingDir 'backup'
$DataDir = Join-Path $InstallDir 'data'
$LogPath = Join-Path $DataDir 'update.log'
$ResultPath = Join-Path $DataDir {_ps_quote(UPDATE_RESULT_FILENAME)}
$LaunchExe = {_ps_quote(launch_exe)}
$LaunchArgs = {args_literal}
$FromVersion = {_ps_quote(from_version)}
$ToVersion = {_ps_quote(to_version)}
$ExpectedSha = {_ps_quote(sha256)}
$RestartAfter = {restart_flag}
$WaitTimeoutSec = {int(max(3, wait_timeout_sec))}
$PreserveNames = @('config.json', 'data', '.git')

if (-not (Test-Path -LiteralPath $DataDir)) {{
    New-Item -ItemType Directory -Path $DataDir -Force | Out-Null
}}

function Write-UpdateLog([string]$Msg) {{
    $ts = Get-Date -Format 'yyyy-MM-dd HH:mm:ss'
    try {{
        Add-Content -LiteralPath $LogPath -Value "[$ts] $Msg" -Encoding UTF8
    }} catch {{}}
}}

function Write-ResultJson([hashtable]$Obj) {{
    try {{
        $json = $Obj | ConvertTo-Json -Depth 4
        [System.IO.File]::WriteAllText($ResultPath, $json, [System.Text.UTF8Encoding]::new($false))
    }} catch {{
        Write-UpdateLog "결과 파일 기록 실패: $_"
    }}
}}

function Is-Preserved([string]$Name) {{
    return ($PreserveNames -contains $Name.ToLowerInvariant())
}}

function Remove-WithRetry([string]$TargetPath) {{
    for ($i = 0; $i -lt 15; $i++) {{
        if (-not (Test-Path -LiteralPath $TargetPath)) {{ return }}
        try {{
            Remove-Item -LiteralPath $TargetPath -Recurse -Force -ErrorAction Stop
            return
        }} catch {{
            Start-Sleep -Milliseconds 250
        }}
    }}
    Remove-Item -LiteralPath $TargetPath -Recurse -Force -ErrorAction Stop
}}

function Launch-App() {{
    if (-not $RestartAfter) {{ return }}
    if (-not (Test-Path -LiteralPath $LaunchExe)) {{ return }}
    try {{
        if ($LaunchArgs) {{
            Start-Process -FilePath $LaunchExe -ArgumentList $LaunchArgs -WorkingDirectory $InstallDir -WindowStyle Hidden
        }} else {{
            Start-Process -FilePath $LaunchExe -WorkingDirectory $InstallDir -WindowStyle Hidden
        }}
        Write-UpdateLog "앱 재시작 실행 완료: $LaunchExe"
    }} catch {{
        Write-UpdateLog "앱 재시작 실패: $_"
    }}
}}

Write-UpdateLog "자동 업데이트 시작: v$FromVersion -> v$ToVersion (PID=$OldPid, SHA256=$ExpectedSha)"

if ($OldPid -gt 0) {{
    $deadline = (Get-Date).AddSeconds($WaitTimeoutSec)
    while ((Get-Date) -lt $deadline) {{
        $proc = Get-Process -Id $OldPid -ErrorAction SilentlyContinue
        if (-not $proc) {{ break }}
        Start-Sleep -Milliseconds 200
    }}
    $stillRunning = Get-Process -Id $OldPid -ErrorAction SilentlyContinue
    if ($stillRunning) {{
        $errMsg = "기존 앱 프로세스(PID $OldPid)가 ${{WaitTimeoutSec}}초 안에 종료되지 않아 교체를 중단했습니다."
        Write-UpdateLog $errMsg
        Write-ResultJson @{{
            status = 'failed'
            errorCode = 'PROCESS_EXIT_TIMEOUT'
            errorMessage = $errMsg
            fromVersion = $FromVersion
            toVersion = $ToVersion
            rolledBack = $true
            recoveryGuide = '실행 중인 AI 작업 실시간 현황 창을 모두 닫은 뒤 다시 시도하거나 GitHub 릴리스에서 수동 교체하세요.'
            updatedAt = (Get-Date -Format 'yyyy-MM-dd HH:mm:ss')
        }}
        exit 1
    }}
}}

Start-Sleep -Milliseconds 350

$backupReady = $false
try {{
    New-Item -ItemType Directory -Path $BackupDir -Force | Out-Null
    Get-ChildItem -LiteralPath $InstallDir -Force | ForEach-Object {{
        if (-not (Is-Preserved $_.Name)) {{
            Copy-Item -LiteralPath $_.FullName -Destination (Join-Path $BackupDir $_.Name) -Recurse -Force -ErrorAction Stop
        }}
    }}
    $backupReady = $true
    Write-UpdateLog "기존 버전 백업 완료 (config.json·data/ 제외)"

    Get-ChildItem -LiteralPath $InstallDir -Force | ForEach-Object {{
        if (-not (Is-Preserved $_.Name)) {{
            Remove-WithRetry $_.FullName
        }}
    }}

    {sim_fail_line}

    Get-ChildItem -LiteralPath $PayloadDir -Force | ForEach-Object {{
        if (-not (Is-Preserved $_.Name)) {{
            Copy-Item -LiteralPath $_.FullName -Destination (Join-Path $InstallDir $_.Name) -Recurse -Force -ErrorAction Stop
        }}
    }}

    $entryOk = (Test-Path -LiteralPath (Join-Path $InstallDir 'viewer.pyw')) -or (Test-Path -LiteralPath (Join-Path $InstallDir 'DesktopAIStatus.exe'))
    if (-not $entryOk) {{
        throw "교체 후 실행 진입점(viewer.pyw)이 확인되지 않았습니다."
    }}

    Write-UpdateLog "새 버전 v$ToVersion 파일 교체 완료"
    Write-ResultJson @{{
        status = 'success'
        fromVersion = $FromVersion
        toVersion = $ToVersion
        sha256 = $ExpectedSha
        updatedAt = (Get-Date -Format 'yyyy-MM-dd HH:mm:ss')
    }}

    Launch-App

    try {{ Remove-Item -LiteralPath $BackupDir -Recurse -Force -ErrorAction SilentlyContinue }} catch {{}}
    try {{ Remove-Item -LiteralPath $PayloadDir -Recurse -Force -ErrorAction SilentlyContinue }} catch {{}}
    exit 0
}} catch {{
    $errText = $_.Exception.Message
    Write-UpdateLog "교체 실패: $errText"
    $rolledBack = $false
    if ($backupReady -and (Test-Path -LiteralPath $BackupDir)) {{
        try {{
            Write-UpdateLog "기존 버전 자동 롤백 시작"
            Get-ChildItem -LiteralPath $InstallDir -Force | ForEach-Object {{
                if (-not (Is-Preserved $_.Name)) {{
                    try {{ Remove-WithRetry $_.FullName }} catch {{}}
                }}
            }}
            Get-ChildItem -LiteralPath $BackupDir -Force | ForEach-Object {{
                if (-not (Is-Preserved $_.Name)) {{
                    Copy-Item -LiteralPath $_.FullName -Destination (Join-Path $InstallDir $_.Name) -Recurse -Force -ErrorAction Stop
                }}
            }}
            $rolledBack = $true
            Write-UpdateLog "기존 버전 자동 롤백 완료"
        }} catch {{
            Write-UpdateLog "롤백 중 추가 오류: $_"
        }}
    }}
    Write-ResultJson @{{
        status = 'failed'
        errorCode = 'APPLY_FAILED'
        errorMessage = "파일 교체 중 오류가 발생했습니다: $errText"
        fromVersion = $FromVersion
        toVersion = $ToVersion
        rolledBack = $rolledBack
        recoveryGuide = '기존 버전과 설정(config.json)·데이터(data/)를 복구했습니다. 다른 프로그램이 설치 폴더를 사용 중인지 확인한 뒤 다시 시도하세요.'
        updatedAt = (Get-Date -Format 'yyyy-MM-dd HH:mm:ss')
    }}
    Launch-App
    exit 1
}}
"""


def launch_apply_script(script_path: Path) -> subprocess.Popen:
    cmd = [
        "powershell.exe",
        "-NoProfile",
        "-ExecutionPolicy",
        "Bypass",
        "-WindowStyle",
        "Hidden",
        "-File",
        str(script_path),
    ]
    creationflags = CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP if sys.platform == "win32" else 0
    return subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=creationflags,
        close_fds=True,
    )


def read_and_consume_update_result(data_dir: Path) -> Optional[Dict[str, Any]]:
    result_path = data_dir / UPDATE_RESULT_FILENAME
    if not result_path.is_file():
        return None
    try:
        raw = json.loads(result_path.read_text(encoding="utf-8-sig"))
    except Exception:
        raw = None
    try:
        result_path.unlink()
    except Exception:
        pass
    return raw if isinstance(raw, dict) else None


def prepare_and_apply_update(
    update_info: Dict[str, Any],
    *,
    install_dir: Path,
    current_version: str = APP_VERSION,
    current_pid: Optional[int] = None,
    on_progress: Optional[Callable[[Dict[str, Any]], None]] = None,
    allow_local_http: bool = False,
    restart_after: bool = True,
    restart_args: Optional[List[str]] = None,
    launch_helper: bool = True,
    staging_root: Optional[Path] = None,
    wait_timeout_sec: int = 25,
    simulate_apply_failure: bool = False,
) -> Dict[str, Any]:
    """새 버전 다운로드 -> SHA-256 검증 -> 압축 해제 -> 교체 스크립트 실행까지 일괄 수행한다."""
    pid = os.getpid() if current_pid is None else int(current_pid)
    target_version = str(update_info.get("latestVersion") or "").strip()
    download_url = str(update_info.get("downloadUrl") or "").strip()
    asset_name = str(update_info.get("assetName") or f"desktop-ai-status-v{target_version}.zip").strip()
    asset_size = int(update_info.get("assetSize") or 0)

    def _emit(
        stage: str,
        percent: int,
        message: str,
        *,
        downloaded_bytes: int = 0,
        total_bytes: int = 0,
        sha256: str = "",
        sha256_verified: bool = False,
        error_code: str = "",
        error_message: str = "",
        recovery_guide: str = "",
    ) -> Dict[str, Any]:
        payload = {
            "active": stage in {"preparing", "downloading", "verifying", "extracting", "applying", "restarting"},
            "stage": stage,
            "percent": max(0, min(100, int(percent))),
            "message": message,
            "fromVersion": current_version,
            "toVersion": target_version,
            "assetName": asset_name,
            "downloadedBytes": int(downloaded_bytes),
            "totalBytes": int(total_bytes),
            "sha256": sha256,
            "sha256Verified": bool(sha256_verified),
            "errorCode": error_code,
            "errorMessage": error_message,
            "recoveryGuide": recovery_guide,
        }
        if on_progress:
            on_progress(payload)
        return payload

    staging_dir: Optional[Path] = None
    try:
        if not target_version or parse_semver(target_version) is None:
            raise UpdateError("INVALID_VERSION", "업데이트할 대상 버전 정보가 올바르지 않습니다.")
        if not download_url or not asset_name.lower().endswith(".zip"):
            raise UpdateError("NO_ZIP_ASSET", "릴리스에서 다운로드할 .zip 패키지를 찾지 못했습니다.")
        if not is_safe_update_url(download_url, allow_local_http=allow_local_http):
            raise UpdateError("INVALID_URL", f"허용되지 않은 다운로드 주소입니다: {download_url}")

        _emit("preparing", 2, f"v{target_version} 업데이트 준비 중...")

        base_tmp = Path(staging_root) if staging_root else Path(tempfile.gettempdir())
        base_tmp.mkdir(parents=True, exist_ok=True)
        staging_dir = Path(tempfile.mkdtemp(prefix=f"das_update_{target_version}_", dir=str(base_tmp)))
        zip_path = staging_dir / asset_name
        extract_dir = staging_dir / "extracted"

        def _dl_progress(done: int, total: int) -> None:
            if total > 0:
                pct = 5 + int(min(1.0, done / total) * 60)
                kb_done = done / 1024
                kb_tot = total / 1024
                msg = f"새 버전 다운로드 중... ({kb_done:.0f} / {kb_tot:.0f} KB)"
            else:
                pct = 35
                kb_done = done / 1024
                msg = f"새 버전 다운로드 중... ({kb_done:.0f} KB)"
            _emit("downloading", pct, msg, downloaded_bytes=done, total_bytes=total)

        _emit("downloading", 5, f"{asset_name} 다운로드를 시작합니다...", total_bytes=asset_size)
        dl_bytes, actual_sha = download_file_with_progress(
            download_url,
            zip_path,
            expected_size=asset_size,
            on_progress=_dl_progress,
            allow_local_http=allow_local_http,
            current_version=current_version,
        )

        _emit(
            "verifying",
            72,
            "SHA-256 무결성을 검증하는 중...",
            downloaded_bytes=dl_bytes,
            total_bytes=dl_bytes,
            sha256=actual_sha,
        )
        expected_sha, sha_source = resolve_expected_sha256(
            update_info,
            allow_local_http=allow_local_http,
            current_version=current_version,
        )
        if not expected_sha:
            raise UpdateError(
                "SHA256_MISSING",
                "GitHub 릴리스에서 기대 SHA-256 체크섬을 확인할 수 없어 업데이트를 중단했습니다.",
            )
        if not hmac.compare_digest(actual_sha.lower(), expected_sha.lower()):
            raise UpdateError(
                "SHA256_MISMATCH",
                f"SHA-256 무결성 검증에 실패했습니다(기대: {expected_sha[:12]}..., 실제: {actual_sha[:12]}...).",
            )

        _emit(
            "extracting",
            80,
            "SHA-256 검증 통과 · 패키지 압축을 해제하는 중...",
            downloaded_bytes=dl_bytes,
            total_bytes=dl_bytes,
            sha256=actual_sha,
            sha256_verified=True,
        )

        payload_dir = extract_and_validate_zip(zip_path, extract_dir)
        try:
            zip_path.unlink()
        except Exception:
            pass

        _emit(
            "applying",
            92,
            "config.json·data/ 보존 교체 스크립트를 준비하는 중...",
            downloaded_bytes=dl_bytes,
            total_bytes=dl_bytes,
            sha256=actual_sha,
            sha256_verified=True,
        )
        script_text = build_apply_script(
            old_pid=pid,
            install_dir=install_dir,
            payload_dir=payload_dir,
            staging_dir=staging_dir,
            from_version=current_version,
            to_version=target_version,
            sha256=actual_sha,
            restart_after=restart_after,
            restart_args=restart_args,
            wait_timeout_sec=wait_timeout_sec,
            simulate_apply_failure=simulate_apply_failure,
        )
        script_path = staging_dir / "apply_update.ps1"
        script_path.write_text(script_text, encoding="utf-8-sig")

        if launch_helper:
            launch_apply_script(script_path)

        final_state = _emit(
            "restarting",
            100,
            f"v{target_version} 교체 준비 완료 · 잠시 후 새 버전으로 자동 재시작합니다...",
            downloaded_bytes=dl_bytes,
            total_bytes=dl_bytes,
            sha256=actual_sha,
            sha256_verified=True,
        )
        return {
            "ok": True,
            **final_state,
            "sha256Source": sha_source,
            "scriptPath": str(script_path),
            "stagingDir": str(staging_dir),
            "payloadDir": str(payload_dir),
        }
    except UpdateError as exc:
        if staging_dir and staging_dir.exists():
            shutil.rmtree(staging_dir, ignore_errors=True)
        err_state = _emit(
            "error",
            0,
            exc.message,
            error_code=exc.code,
            error_message=exc.message,
            recovery_guide=exc.recovery,
        )
        return {"ok": False, **err_state}
    except Exception as exc:
        if staging_dir and staging_dir.exists():
            shutil.rmtree(staging_dir, ignore_errors=True)
        guide = default_recovery_guide("UNKNOWN_ERROR")
        err_state = _emit(
            "error",
            0,
            f"자동 업데이트 중 예기치 않은 오류: {exc}",
            error_code="UNKNOWN_ERROR",
            error_message=str(exc),
            recovery_guide=guide,
        )
        return {"ok": False, **err_state}
