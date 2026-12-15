# -*- coding: utf-8 -*-
"""DesktopAIStatus 핵심 단위·통합 테스트."""

from __future__ import annotations

import functools
import hashlib
import http.server
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
import zipfile
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import app_config as cfg_mod  # noqa: E402
import log_parser as lp  # noqa: E402
import updater as upd  # noqa: E402


class TestAppConfig(unittest.TestCase):
    def test_uuid_and_path_validation(self) -> None:
        self.assertTrue(cfg_mod.is_valid_uuid("9af1aec9-702f-402d-9c00-f5b29ace2f93"))
        self.assertFalse(cfg_mod.is_valid_uuid("not-a-uuid; calc.exe"))
        self.assertFalse(cfg_mod.is_valid_uuid(""))
        self.assertIsNone(cfg_mod.sanitize_path("C:\\bad\x00path"))
        self.assertIsNone(cfg_mod.sanitize_path("C:\\bad\npath"))
        self.assertIsNotNone(cfg_mod.sanitize_path("C:\\Users\\test"))

    def test_atomic_save_preserves_unknown_keys(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "config.json"
            p.write_text(json.dumps({"customKey": "keep-me", "ui": {"geometry": "1200x800"}}), encoding="utf-8")
            ok = cfg_mod.save_config({"ui": {"topmost": True}}, config_path=p)
            self.assertTrue(ok)
            loaded = json.loads(p.read_text(encoding="utf-8"))
            self.assertEqual(loaded["customKey"], "keep-me")
            self.assertEqual(loaded["ui"]["geometry"], "1200x800")
            self.assertTrue(loaded["ui"]["topmost"])


class TestLogParserIncremental(unittest.TestCase):
    def setUp(self) -> None:
        lp.clear_caches()

    def test_incremental_runs_log_append_and_truncate(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            inbox = base / "inbox"
            inbox.mkdir()
            req1 = "20261215-1000-user-agy-first.md"
            req2 = "20261215-1005-user-agy-second.md"
            (inbox / req1).write_text("---\ntype: 요청\nstatus: 완료\n---\n# 첫 번째 작업\n## 결과\n- 완료됨\n", encoding="utf-8")
            (inbox / req2).write_text("---\ntype: 요청\nstatus: 완료\n---\n# 두 번째 작업\n## 결과\n- 두 번째 완료\n", encoding="utf-8")

            root_dir = base / "watcher"
            log_dir = root_dir / "logs" / "q1"
            log_dir.mkdir(parents=True)
            runs_log = log_dir / "runs.log"
            runs_log.write_text(
                f"2026-12-15 10:00:00 [q1] START {req1}\n"
                f"2026-12-15 10:02:00 [q1] END {req1} exit=0 2.0min status=완료\n",
                encoding="utf-8",
            )

            now = datetime(2026, 12, 15, 10, 10, 0)
            e1 = lp._parse_single_runs_log("agy", "agy", root_dir, runs_log, "q1", now, inbox, None, None)
            self.assertEqual(len(e1), 1)
            self.assertEqual(e1[0].title, "첫 번째 작업")

            # Append second run
            with open(runs_log, "a", encoding="utf-8") as f:
                f.write(
                    f"2026-12-15 10:05:00 [q1] START {req2}\n"
                    f"2026-12-15 10:08:00 [q1] END {req2} exit=0 3.0min status=완료\n"
                )
            e2 = lp._parse_single_runs_log("agy", "agy", root_dir, runs_log, "q1", now, inbox, None, None)
            self.assertEqual(len(e2), 2)
            self.assertEqual(e2[1].title, "두 번째 작업")

            # Truncate/rotate log
            runs_log.write_text(
                f"2026-12-15 10:05:00 [q1] START {req2}\n"
                f"2026-12-15 10:08:00 [q1] END {req2} exit=0 3.0min status=완료\n",
                encoding="utf-8",
            )
            e3 = lp._parse_single_runs_log("agy", "agy", root_dir, runs_log, "q1", now, inbox, None, None)
            self.assertEqual(len(e3), 1)
            self.assertEqual(e3[0].title, "두 번째 작업")


class TestUpdater(unittest.TestCase):
    def test_semver_and_url_security(self) -> None:
        self.assertEqual(upd.compare_semver("1.0.0", "1.0.1"), 1)
        self.assertEqual(upd.compare_semver("1.0.0", "v1.0.0"), 0)
        self.assertEqual(upd.compare_semver("1.2.0", "1.1.9"), -1)
        self.assertIsNone(upd.compare_semver("1.0.0", "1.0.1-beta"))

        self.assertTrue(upd.is_safe_update_url("https://github.com/Jungur1/desktop-ai-status/releases"))
        self.assertFalse(upd.is_safe_update_url("https://evil.example.com/payload.zip"))
        self.assertFalse(upd.is_safe_update_url("http://127.0.0.1:8000/a.zip", allow_local_http=False))
        self.assertTrue(upd.is_safe_update_url("http://127.0.0.1:8000/a.zip", allow_local_http=True))

    def test_zip_slip_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            zpath = Path(td) / "evil.zip"
            with zipfile.ZipFile(zpath, "w") as zf:
                zf.writestr("../escape.txt", "bad")
            with self.assertRaises(upd.UpdateError) as ctx:
                upd.extract_and_validate_zip(zpath, Path(td) / "out")
            self.assertEqual(ctx.exception.code, "UNSAFE_ZIP_PATH")

    def _serve_dir(self, directory: Path):
        handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(directory))

        class QuietHandler(http.server.SimpleHTTPRequestHandler):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, directory=str(directory), **kwargs)

            def log_message(self, format, *args):
                pass

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), QuietHandler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        return srv, srv.server_address[1]

    def _make_release_zip(self, zip_path: Path, ver_text: str, include_config: bool = True) -> str:
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("DesktopAIStatus/viewer.pyw", f"# viewer {ver_text}\n")
            zf.writestr("DesktopAIStatus/version.py", f'APP_VERSION = "{ver_text}"\n')
            if include_config:
                # 악의적/실수로 config.json이 포함돼도 절대 덮어쓰지 않아야 함
                zf.writestr("DesktopAIStatus/config.json", '{"inboxDir": "OVERWRITTEN"}')
        return upd.compute_sha256(zip_path)

    def test_sha256_mismatch_aborts_without_modifying_install(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            serve_dir = base / "serve"
            serve_dir.mkdir()
            install_dir = base / "install"
            install_dir.mkdir()
            (install_dir / "viewer.pyw").write_text("# old v1.0.0\n", encoding="utf-8")
            (install_dir / "config.json").write_text('{"inboxDir": "KEEP"}', encoding="utf-8")

            zpath = serve_dir / "desktop-ai-status-v1.1.0.zip"
            self._make_release_zip(zpath, "1.1.0")

            srv, port = self._serve_dir(serve_dir)
            try:
                info = {
                    "latestVersion": "1.1.0",
                    "assetName": zpath.name,
                    "downloadUrl": f"http://127.0.0.1:{port}/{zpath.name}",
                    "assetSha256": "0" * 64,
                }
                res = upd.prepare_and_apply_update(
                    info,
                    install_dir=install_dir,
                    current_version="1.0.0",
                    current_pid=0,
                    allow_local_http=True,
                    restart_after=False,
                    launch_helper=False,
                )
                self.assertFalse(res["ok"])
                self.assertEqual(res["errorCode"], "SHA256_MISMATCH")
                self.assertEqual((install_dir / "viewer.pyw").read_text(encoding="utf-8"), "# old v1.0.0\n")
                self.assertIn("KEEP", (install_dir / "config.json").read_text(encoding="utf-8"))
            finally:
                srv.shutdown()
                srv.server_close()

    def test_apply_preserves_config_and_rollback_on_failure(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            serve_dir = base / "serve"
            serve_dir.mkdir()
            install_dir = base / "install"
            install_dir.mkdir()
            (install_dir / "data").mkdir()
            (install_dir / "viewer.pyw").write_text("# old v1.0.0\n", encoding="utf-8")
            (install_dir / "version.py").write_text('APP_VERSION = "1.0.0"\n', encoding="utf-8")
            (install_dir / "config.json").write_text('{"inboxDir": "KEEP_USER_CONFIG"}', encoding="utf-8")
            (install_dir / "data" / "note.txt").write_text("KEEP_USER_DATA", encoding="utf-8")

            zpath = serve_dir / "desktop-ai-status-v1.1.0.zip"
            sha = self._make_release_zip(zpath, "1.1.0", include_config=True)
            (serve_dir / "SHA256SUMS.txt").write_text(f"{sha}  {zpath.name}\n", encoding="utf-8")

            srv, port = self._serve_dir(serve_dir)
            try:
                info = {
                    "latestVersion": "1.1.0",
                    "assetName": zpath.name,
                    "downloadUrl": f"http://127.0.0.1:{port}/{zpath.name}",
                    "checksumUrl": f"http://127.0.0.1:{port}/SHA256SUMS.txt",
                }
                # 1) 실패 시뮬레이션 -> 자동 롤백 검증
                fail_res = upd.prepare_and_apply_update(
                    info,
                    install_dir=install_dir,
                    current_version="1.0.0",
                    current_pid=0,
                    allow_local_http=True,
                    restart_after=False,
                    launch_helper=False,
                    simulate_apply_failure=True,
                )
                self.assertTrue(fail_res["ok"])
                proc_fail = subprocess.run(
                    ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", fail_res["scriptPath"]],
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertNotEqual(proc_fail.returncode, 0)
                self.assertIn("old v1.0.0", (install_dir / "viewer.pyw").read_text(encoding="utf-8"))
                self.assertIn("KEEP_USER_CONFIG", (install_dir / "config.json").read_text(encoding="utf-8"))
                self.assertEqual((install_dir / "data" / "note.txt").read_text(encoding="utf-8"), "KEEP_USER_DATA")
                rb_result = upd.read_and_consume_update_result(install_dir / "data")
                self.assertIsNotNone(rb_result)
                self.assertEqual(rb_result["status"], "failed")
                self.assertTrue(rb_result["rolledBack"])

                # 2) 정상 교체 -> 새 버전 반영 + config.json/data/ 보존 검증
                ok_res = upd.prepare_and_apply_update(
                    info,
                    install_dir=install_dir,
                    current_version="1.0.0",
                    current_pid=0,
                    allow_local_http=True,
                    restart_after=False,
                    launch_helper=False,
                )
                self.assertTrue(ok_res["ok"])
                proc_ok = subprocess.run(
                    ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", ok_res["scriptPath"]],
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertEqual(proc_ok.returncode, 0, proc_ok.stderr)
                self.assertIn("viewer 1.1.0", (install_dir / "viewer.pyw").read_text(encoding="utf-8"))
                self.assertIn("KEEP_USER_CONFIG", (install_dir / "config.json").read_text(encoding="utf-8"))
                self.assertEqual((install_dir / "data" / "note.txt").read_text(encoding="utf-8"), "KEEP_USER_DATA")
                ok_result = upd.read_and_consume_update_result(install_dir / "data")
                self.assertIsNotNone(ok_result)
                self.assertEqual(ok_result["status"], "success")
                self.assertEqual(ok_result["toVersion"], "1.1.0")
            finally:
                srv.shutdown()
                srv.server_close()


if __name__ == "__main__":
    unittest.main()
