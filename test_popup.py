import runpy
import tkinter as tk
import unittest
from pathlib import Path

import log_parser as lp


class PopupTest(unittest.TestCase):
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