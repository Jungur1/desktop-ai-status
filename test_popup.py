import runpy
import tkinter as tk
import unittest
from pathlib import Path

import log_parser as lp


class PopupTest(unittest.TestCase):
    def test_queue_task_text(self):
        from types import SimpleNamespace
        task = runpy.run_path(str(Path(__file__).with_name("viewer.pyw")))["queue_task_text"]
        snap = SimpleNamespace(state_label="대기", current_run=None, pending_runs=[],
                               latest_run=SimpleNamespace(title="이전 작업"))
        self.assertEqual(task(snap), "대기 중")
        snap.state_label = "확인필요"
        self.assertEqual(task(snap), "이전 작업")
        snap.state_label = "대기열"
        snap.pending_runs = [SimpleNamespace(title="다음 작업")]
        self.assertEqual(task(snap), "다음 작업")
        snap.state_label = "처리중"
        snap.current_run = SimpleNamespace(title="현재 작업")
        self.assertEqual(task(snap), "현재 작업")

    def test_initial_layout(self):
        column = runpy.run_path(str(Path(__file__).with_name("viewer.pyw")))["EngineColumn"]
        root = tk.Tk()
        root.withdraw()
        self.addCleanup(root.destroy)
        root.attributes("-alpha", 0)
        root.geometry("900x600+0+0")
        root.deiconify()
        c = column(root, "codex", "Codex", "", "blue", "black")
        c.pack()
        root.update()
        c.snapshots = {"q2": lp.WatcherSnapshot(
            "codex", "Q2", Path("."), True, False, False, "대기",
            None, None, 0, 0, 0, 0, "")}
        for size in ("900x600", "510x400"):
            c._show_card("q2")
            root.update()
            root.geometry(size)
            root.update()
            self.assertGreaterEqual(c.detail.winfo_height(), c.detail.winfo_reqheight())
            self.assertTrue(c.detail.name_lbl.winfo_ismapped())
            self.assertLessEqual(c.detail.winfo_width(), root.winfo_width()-24)
