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

class CodexResumeTests(unittest.TestCase):
    def test_header(self):
        import runpy
        build = runpy.run_path(str(Path(__file__).with_name("viewer.pyw")))["build_resume_spec"]
        sid = "01234567-89ab-7abc-8123-0123456789ab"
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "run-err.txt"
            run = lp.RunEntry("codex", "Codex", "task.md", "task", "", "완료", "", "", None, err_file=path)
            for header in ("user\nsession id: " + sid, "session id: " + sid + ";bad", "session id: " + sid):
                path.write_text(f"workdir: {td}\n{header}\n", encoding="utf8")
                run.session_id = lp.resolve_session_id(run)
                cmd, env, cwd = build(run)
                if header == "session id: " + sid:
                    self.assertEqual((cmd, env["DAS_RESUME_MODE"], cwd), ("codex resume " + sid, "codex-resume", Path(td)))
                else:
                    self.assertFalse(run.can_resume)
                    self.assertFalse(cmd)


class LimitDisplayTests(unittest.TestCase):
    def test_live_limits_match_codex_format(self):
        now = datetime.now()
        agy_out = ("Gemini Models\tWeekly Limit Remaining\t12%\t2099-01-01T00:00:00Z\n"
                   "Gemini Models\tFive Hour Limit Remaining\tdisabled\t\n"
                   "Claude and GPT models\tWeekly Limit Remaining\t100%\t\n")
        rows = eu._gemini_windows(agy_out)
        self.assertEqual([(r[0], r[1]) for r in rows], [(88.0, 10080)])
        claude = {"five_hour": {"utilization": 19.0, "resets_at": "2099-01-01T09:00:00+00:00"},
                  "seven_day": {"utilization": 100.0, "resets_at": "2099-01-03T00:00:00+00:00"},
                  "seven_day_opus": None}
        crow = eu.parse_claude_usage(claude)
        self.assertEqual([(r[0], r[1]) for r in crow], [(19.0, 300), (100.0, 10080)])
        for engine, data, head, level, bar in (
            ("agy", rows, "한도 주간 88%", "warn", 88.0),
            ("claude-code", crow, "⛔ 한도 도달 · 한도 5시간 19% · 주간 100%", "limit", 100.0),
        ):
            base = eu.summarize_runs_usage(engine, [], now)
            u = eu.apply_limit_rows(base, data, now)
            self.assertEqual((u.headline, u.level, u.bar_percent), (head, level, bar))
            self.assertTrue(u.detail.startswith("초기화 "), u.detail)
            self.assertIn("오늘 0건", u.detail)
            reset_line, rest_line = u.detail.split("\n")
            self.assertTrue(reset_line.startswith("초기화 ") and rest_line.startswith("오늘 0건"), u.detail)
        past = [(70.0, 300, now.timestamp() - 60)]
        u = eu.apply_limit_rows(eu.summarize_runs_usage("agy", [], now), past, now)
        self.assertEqual((u.headline, u.bar_percent), ("한도 5시간 0%", 0.0))

    def test_default_limits(self):
        now = datetime.now()
        for engine in ("agy", "claude-code", "qwen"):
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                def read():
                    return eu.summarize_runs_usage(engine, [], now, root)
                self.assertEqual(read().headline, "한도 정보 없음")
                data = {"primary": dict(used_percent=84, window_minutes=300, resets_at=now.timestamp()+600)}
                path = root / "rate_limits.json"
                path.write_text(json.dumps(data), encoding="utf8")
                self.assertEqual(read().headline, "한도 5시간 84%")
                self.assertEqual(read().bar_percent, 84)
                self.assertEqual(read().level, "warn")
                data["primary"]["resets_at"] -= 1200
                path.write_text(json.dumps(data), encoding="utf8")
                self.assertIsNone(read().bar_percent)


ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import app_config as cfg_mod  # noqa: E402
import engine_usage as eu  # noqa: E402
import log_parser as lp  # noqa: E402
import updater as upd  # noqa: E402



class LiveLimitRetryTests(unittest.TestCase):
    """claude-code 한도 조회: 429 백오프·캐시 복원·오래된 값 표시."""

    def setUp(self):
        from unittest import mock
        self.td = tempfile.TemporaryDirectory()
        self.cache = Path(self.td.name) / "limit_cache.json"
        self.patches = [mock.patch.object(eu, "limit_cache_path", lambda: self.cache)]
        for p in self.patches:
            p.start()
        for d in (eu._limit_rows, eu._limit_checked, eu._limit_next, eu._limit_fail, eu._limit_error):
            d.clear()
        eu._limit_cache_loaded = False

    def tearDown(self):
        for p in self.patches:
            p.stop()
        for d in (eu._limit_rows, eu._limit_checked, eu._limit_next, eu._limit_fail, eu._limit_error):
            d.clear()
        eu._limit_cache_loaded = False
        self.td.cleanup()

    def test_429_backoff_then_cache(self):
        from unittest import mock
        import time as _t

        def rate_limited():
            raise eu.LimitFetchError("조회 제한(429)", retry_after=200)

        with mock.patch.dict(eu._LIMIT_FETCHERS, {"claude-code": rate_limited}):
            eu._refresh_limits("claude-code")
        wait = eu._limit_next["claude-code"] - _t.monotonic()
        self.assertGreater(wait, 190)  # Retry-After를 지킨다
        now = datetime.now()
        u = eu.with_live_limits("claude-code", eu.summarize_runs_usage("claude-code", [], now), now)
        self.assertIn("한도 조회 실패: 조회 제한(429)", u.detail)
        self.assertEqual(eu._retry_delay(3, None), 240)
        self.assertEqual(eu._retry_delay(10, None), eu.LIMIT_RETRY_MAX_SEC)

        rows = [(23.0, 300, now.timestamp() + 3600), (88.0, 10080, now.timestamp() + 86400)]
        with mock.patch.dict(eu._LIMIT_FETCHERS, {"claude-code": lambda: rows}):
            eu._refresh_limits("claude-code")
        self.assertTrue(self.cache.exists())
        # 재시작(업데이트) 뒤: 메모리는 비었지만 캐시에서 바로 복원한다.
        for d in (eu._limit_rows, eu._limit_checked, eu._limit_error):
            d.clear()
        eu._limit_cache_loaded = False
        eu._limit_next["claude-code"] = _t.monotonic() + 999  # 조회 스레드 없이 확인
        u = eu.with_live_limits("claude-code", eu.summarize_runs_usage("claude-code", [], now), now)
        self.assertEqual(u.headline, "한도 5시간 23% · 주간 88%")
        self.assertNotIn("전 조회", u.detail)
        later = now + __import__("datetime").timedelta(minutes=30)
        u = eu.with_live_limits("claude-code", eu.summarize_runs_usage("claude-code", [], later), later)
        first, rest = u.detail.split("\n")
        self.assertTrue(first.startswith("초기화 ") and first.endswith("30분 전 조회"), u.detail)
        self.assertTrue(rest.startswith("오늘 0건"), u.detail)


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

    def test_missing_end_uses_completed_file_until_end_arrives(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            req = "20261216-1754-user-codex-task.md"
            (root / req).write_text(
                "---\ntype: 요청\nstatus: 완료\n처리: 2026-12-16 18:13\nduration_min: 4\n---\n## 결과\n검증 완료\n",
                encoding="utf-8",
            )
            (root / "watcher-q2.lock").touch()
            log = root / "runs.log"
            log.write_text(f"2026-12-16 18:09:24 [q2] START {req}\n", encoding="utf-8")
            data = lp._scan_inbox_unified(root)

            def read_run():
                runs = lp._parse_single_runs_log("codex", "Codex", root, log, "q2",
                                                 datetime(2026, 12, 16, 18, 20), root, None, None)
                lp._reconcile_resolved_entries(runs, root, data)
                self.assertEqual(len(runs), 1)
                return runs[0]

            for _ in range(2):
                run = read_run()
                self.assertEqual((run.status, run.duration_min, run.summary), ("완료", 4, "검증 완료"))
                self.assertEqual(run.end_time, datetime(2026, 12, 16, 18, 13))
                self.assertIsNone(run.exit_code)
            with log.open("a", encoding="utf-8") as f:
                f.write(f"2026-12-16 18:13:36 [q2] END {req} exit=0 4.2min status=완료\n")
            run = read_run()
            self.assertEqual((run.exit_code, run.duration_min), ("0", 4.2))

    def test_reconcile_only_matching_current_request(self):
        with tempfile.TemporaryDirectory() as td:
            inbox = Path(td)
            req = "20261216-1754-user-codex-task.md"
            for local, logged, end, expected in [
                ("실패", "확인필요", "18:13", "실패"),
                ("처리중", "진행중", "18:13", "진행중"),
                ("완료", "진행중", "18:08", "진행중"),
                ("완료", "진행중", "18:09", "완료"),
            ]:
                with self.subTest(local=local, logged=logged, end=end):
                    lp.clear_caches()
                    (inbox / req).write_text(
                        f"---\ntype: 요청\nstatus: {local}\ncompleted_at: 2026-12-16 {end}\n---\n", encoding="utf-8")
                    data = lp._scan_inbox_unified(inbox, force=True)
                    other = "20261216-1800-user-codex-task.md"
                    runs = [lp.RunEntry("codex", "Codex", name, "task", "user", status, "", "",
                                        datetime(2026, 12, 16, 18, 9, 24))
                            for name, status in [(req, logged), (other, "진행중")]]
                    lp._reconcile_resolved_entries(runs, inbox, data)
                    self.assertEqual([r.status for r in runs], [expected, "진행중"])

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
    def test_quota_fallback(self):
        from unittest.mock import patch
        error = upd._error_result("1.0.0", "RATE_LIMITED", "quota")
        with patch.object(upd, "_fetch_api", return_value=error), patch.object(
            upd.urllib.request, "build_opener"
        ) as opener:
            response = opener.return_value.open.return_value.__enter__.return_value
            response.geturl.return_value = upd.GITHUB_RELEASES_URL + "/tag/v2.0.0"
            info = upd.fetch_latest_release(current_version="1.0.0")
            self.assertTrue(info["hasUpdate"])
            self.assertEqual(info["assetName"], "desktop-ai-status-v2.0.0.zip")
            self.assertTrue(info["checksumUrl"].endswith("/v2.0.0/SHA256SUMS.txt"))
            response.geturl.return_value = "invalid"
            self.assertEqual(upd.fetch_latest_release(), error)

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
                    capture_output=True, creationflags=upd.CREATE_NO_WINDOW,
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
                    capture_output=True, creationflags=upd.CREATE_NO_WINDOW,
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


class TestCodexEngine(unittest.TestCase):
    def setUp(self) -> None:
        lp.clear_caches()

    def test_config_without_codex_gets_codex_appended(self) -> None:
        cfg = {
            "watchers": [
                {"id": "agy", "dir": "C:\\w\\agy", "queues": ["q1"]},
                {"id": "qwen", "dir": "C:\\w\\qwen", "queues": ["q1"]},
            ]
        }
        defs = cfg_mod.resolve_watcher_defs(cfg)
        self.assertEqual([d["id"] for d in defs], ["agy", "codex", "qwen"])
        codex = next(d for d in defs if d["id"] == "codex")
        self.assertTrue(codex["required"])

    def test_codex_rollout_rate_limits(self) -> None:
        now = datetime(2026, 12, 16, 12, 0, 0)
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            day = home / "sessions" / "2026" / "12" / "16"
            day.mkdir(parents=True)
            f = day / "rollout-2026-12-16T11-50-00-abc.jsonl"
            reset_epoch = (now.timestamp() + 3600)
            lines = [
                {"timestamp": "2026-12-16T02:50:00Z", "type": "session_meta",
                 "payload": {"id": "abc", "cwd": "C:\\work\\proj", "timestamp": "2026-12-16T02:50:00Z"}},
                {"timestamp": "2026-12-16T02:55:00Z", "type": "event_msg",
                 "payload": {"type": "token_count",
                             "info": {"total_token_usage": {"total_tokens": 12345}},
                             "rate_limits": {"primary": {"used_percent": 42.0, "window_minutes": 300, "resets_at": reset_epoch},
                                             "secondary": {"used_percent": 85.0, "window_minutes": 10080, "resets_at": reset_epoch + 86400},
                                             "plan_type": "plus", "rate_limit_reached_type": None}}},
            ]
            f.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")
            os.utime(f, (now.timestamp() - 30, now.timestamp() - 30))
            st = eu.read_codex_status(now=now, root=home, force=True)
            self.assertTrue(st.found)
            self.assertTrue(st.active)
            self.assertEqual(st.primary.used_percent, 42.0)
            self.assertEqual(st.primary.label, "5시간")
            self.assertEqual(st.secondary.label, "주간")
            self.assertEqual(st.today_tokens, 12345)
            usage = eu.summarize_codex(st, now)
            self.assertIn("5시간 42%", usage.headline)
            self.assertIn("주간 85%", usage.headline)
            self.assertEqual(usage.level, "warn")
            self.assertEqual(usage.bar_percent, 85.0)

    def test_inbox_owned_runs_for_codex(self) -> None:
        now = datetime(2026, 12, 16, 12, 0, 0)
        with tempfile.TemporaryDirectory() as td:
            inbox = Path(td)
            (inbox / "20261216-1100-뮤이-codex-작업A.md").write_text(
                "---\ntype: 요청\nfrom: 뮤이\nto: claude-code\nstatus: 처리중\n담당: codex-q1\ncreated: 2026-12-16 11:00\n---\n# 작업 A\n",
                encoding="utf-8",
            )
            (inbox / "20261216-0900-뮤이-codex-작업B.md").write_text(
                "---\ntype: 요청\nto: codex\nstatus: 완료\ncreated: 2026-12-16 09:00\n"
                "started_at: 2026-12-16 09:05\ncompleted_at: 2026-12-16 09:25\n---\n# 작업 B\n",
                encoding="utf-8",
            )
            (inbox / "20261216-0800-뮤이-agy-작업C.md").write_text(
                "---\ntype: 요청\nto: agy\nstatus: 완료\n담당: agy-q1\n---\n# 작업 C\n",
                encoding="utf-8",
            )
            data = lp._scan_inbox_unified(inbox, force=True)
            runs = lp.build_inbox_owned_runs(data, "codex", "Codex", now)
            by_title = {r.title: r for r in runs}
            self.assertEqual(set(by_title), {"작업 A", "작업 B"})
            self.assertEqual(by_title["작업 A"].status, "진행중")
            self.assertEqual(by_title["작업 A"].elapsed_sec, 3600)
            self.assertEqual(by_title["작업 B"].status, "완료")
            self.assertEqual(by_title["작업 B"].duration_min, 20.0)
            usage = eu.summarize_runs_usage("codex", runs, now)
            self.assertEqual(usage.extra["done"], 1)

    def test_default_codex_has_three_queues(self) -> None:
        codex = next(d for d in cfg_mod.default_watcher_defs() if d["id"] == "codex")
        self.assertEqual(codex["queues"], ["q1", "q2", "q3"])

    def test_session_queue_from_workspace(self):
        from engine_usage import CodexStatus
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            specs = [dict(root_dir=root, base_label="Codex", queue_tag=q, runs=[], extra=[])
                     for q in ("q1", "q2", "q3")]
            runs = []
            for folder in ("elsewhere", "workspaces/q2", "workspaces/Q3/project", "workspaces/q2"):
                status = CodexStatus(active=True, session_cwd=str(root / folder))
                lp._merge_codex_extra_runs(specs, {}, status, datetime.now(), set(), runs)
            self.assertEqual([r.queue_tag for r in runs], ["q1", "q2", "q3"])
            self.assertEqual([s["runs"] for s in specs], [[r] for r in runs])

    def test_codex_extra_runs_attach_to_queue_cards(self) -> None:
        now = datetime(2026, 12, 16, 12, 0, 0)
        with tempfile.TemporaryDirectory() as td:
            inbox = Path(td)
            # 감시자 로그에 이미 있는 건 (중복 제외 대상)
            (inbox / "20261216-1000-뮤이-codex-로그건.md").write_text(
                "---\ntype: 요청\nto: codex\nstatus: 완료\n담당: codex-q2\ncreated: 2026-12-16 10:00\n---\n# 로그건\n",
                encoding="utf-8",
            )
            # Codex 앱이 직접 처리 중인 건 (담당: codex -> Q1 카드)
            (inbox / "20261216-1100-뮤이-codex-앱건.md").write_text(
                "---\ntype: 요청\nto: codex\nstatus: 처리중\n담당: codex\ncreated: 2026-12-16 11:00\n---\n# 앱건\n",
                encoding="utf-8",
            )
            # 담당 codex-q3 완료 건 (Q3 카드)
            (inbox / "20261216-0900-뮤이-codex-큐3건.md").write_text(
                "---\ntype: 요청\nto: codex\nstatus: 완료\n담당: codex-q3\ncreated: 2026-12-16 09:00\n---\n# 큐3건\n",
                encoding="utf-8",
            )
            data = lp._scan_inbox_unified(inbox, force=True)
            logged = lp.RunEntry(
                watcher_id="codex", watcher_label="Codex", req_filename="20261216-1000-뮤이-codex-로그건.md",
                title="로그건", sender="뮤이", status="완료", stage="", summary="", start_time=None, queue_tag="q2",
            )
            specs = [
                {"watcher_id": "codex", "base_label": "Codex", "queue_tag": q, "exists": True,
                 "runs": [logged] if q == "q2" else [], "extra": []}
                for q in ("q1", "q2", "q3")
            ]
            running: set = set()
            all_runs: list = []
            lp._merge_codex_extra_runs(specs, data, None, now, running, all_runs)
            titles = {s["queue_tag"]: [r.title for r in s["runs"]] for s in specs}
            self.assertEqual(titles["q1"], ["앱건"])
            self.assertEqual(titles["q2"], ["로그건"])
            self.assertEqual(titles["q3"], ["큐3건"])
            self.assertIn("20261216-1100-뮤이-codex-앱건.md", running)
            self.assertEqual(len(all_runs), 2)


class TestLayoutFit(unittest.TestCase):
    """열·카드 높이 통일용 줄 맞춤 함수 (v1.2.0)."""

    @staticmethod
    def _viewer():
        import importlib.machinery
        import importlib.util

        loader = importlib.machinery.SourceFileLoader("viewer_mod_test", str(ROOT / "viewer.pyw"))
        spec = importlib.util.spec_from_loader("viewer_mod_test", loader)
        mod = importlib.util.module_from_spec(spec)
        loader.exec_module(mod)
        return mod

    def test_fit_text_lines_limits_and_ellipsis(self) -> None:
        fit = self._viewer().fit_text_lines
        measure = lambda t: len(t) * 10  # 글자당 10px
        self.assertEqual(fit("짧은 글", measure, 200, 2), "짧은 글")
        out = fit("가" * 50, measure, 100, 2)
        lines = out.split("\n")
        self.assertEqual(len(lines), 2)
        self.assertTrue(lines[-1].endswith("…"))
        self.assertTrue(all(measure(x) <= 100 for x in lines))
        # 원래 줄바꿈이 max_lines보다 많으면 잘리고 … 이 붙는다
        out2 = fit("a\nb\nc", measure, 100, 2)
        self.assertEqual(out2.split("\n")[0], "a")
        self.assertTrue(out2.endswith("…"))
        self.assertEqual(len(out2.split("\n")), 2)
        self.assertEqual(fit("", measure, 100, 1), "")


if __name__ == "__main__":
    unittest.main()
