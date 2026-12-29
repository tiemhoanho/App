"""Chạy: python -m unittest discover -s tests -v
Các test end-to-end cần Blender 5.2 (tự bỏ qua nếu không có)."""
import gc
import json
import math
import os
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
import tkinter as tk
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import DentalBatchApp as app_module
import blender_worker as worker

HAS_BLENDER = os.path.isfile(app_module.DEFAULT_BLENDER_EXE)


def walk(widget):
    for child in widget.winfo_children():
        yield child
        yield from walk(child)


def open_dialog(root):
    (dlg,) = [w for w in root.winfo_children() if isinstance(w, tk.Toplevel)]
    return dlg


def click(widget, text):
    (button,) = [w for w in walk(widget) if w.winfo_class() == "TButton" and text in w.cget("text")]
    button.invoke()


def write_stl(path, tris):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(b"\0" * 80 + struct.pack("<I", len(tris)))
        for tri in tris:
            f.write(struct.pack("<12fH", 0, 0, 0, *[c for v in tri for c in v], 0))


def read_stl(path):
    with open(path, "rb") as f:
        data = f.read()
    (count,) = struct.unpack("<I", data[80:84])
    assert len(data) == 84 + 50 * count
    return [(t[3:6], t[6:9], t[9:12]) for t in struct.iter_unpack("<12fH", data[84:])]


def bounds(tris):
    return [(min(v[a] for t in tris for v in t), max(v[a] for t in tris for v in t)) for a in range(3)]


def arch_tris(segments=80, rows=6, teeth=0.0, side=(), spike=None):
    """Khối chữ U đơn giản (rộng 10 mm, cao 12 mm) thay cho mẫu hàm; teeth là độ nhấp nhô mặt nhai."""
    def ring(i):
        t = math.pi * i / segments
        cx, cy = math.cos(t), -math.sin(t)
        pts = [(cx * (15 + 10 * r / rows), cy * (25 + 10 * r / rows)) for r in range(rows + 1)]
        # side: các cao độ có thêm đỉnh ở mặt ngoài; spike=(vòng, cao độ, mm): kéo một đỉnh đó ra thành gai
        outer = []
        for z in side:
            pull = spike[2] if spike and spike[:2] == (i, z) else 0.0
            outer.append((pts[-1][0] + cx * pull, pts[-1][1] + cy * pull, z))
        return [(x, y, 0.0) for x, y in pts] + outer + [
            (x, y, 12.0 + teeth * math.sin(i * 0.7) ** 2) for x, y in reversed(pts)
        ]

    rings = [ring(i) for i in range(segments + 1)]
    n = len(rings[0])
    tris = []
    for a, b in zip(rings, rings[1:]):
        for j in range(n):
            k = (j + 1) % n
            tris += [(a[j], a[k], b[k]), (a[j], b[k], b[j])]
    first, last = rings[0], rings[-1]
    for j in range(1, n - 1):
        tris += [(first[0], first[j + 1], first[j]), (last[0], last[j], last[j + 1])]
    # Pháp tuyến hướng ra ngoài: thể tích có dấu phải dương.
    vol = sum(
        a[0] * (b[1] * c[2] - b[2] * c[1]) - a[1] * (b[0] * c[2] - b[2] * c[0]) + a[2] * (b[0] * c[1] - b[1] * c[0])
        for a, b, c in tris
    )
    return tris if vol > 0 else [(a, c, b) for a, b, c in tris]


def flat_tris():
    """Không có đủ điểm mặt nhai để cắt/khắc."""
    a, b, c, d = (0, 0, 0), (10, 0, 0), (0, 10, 0), (0, 0, 10)
    return [(a, c, b), (a, b, d), (a, d, c), (b, c, d)]


class OutputPathTests(unittest.TestCase):
    def outputs(self, *rel_paths):
        with tempfile.TemporaryDirectory() as tmp:
            for rel in rel_paths:
                path = os.path.join(tmp, *rel.split("/"))
                os.makedirs(os.path.dirname(path), exist_ok=True)
                open(path, "w").close()
            out = os.path.join(tmp, "..", "out")
            return {
                os.path.relpath(t[0], tmp).replace(os.sep, "/"): os.path.relpath(t[1], out).replace(os.sep, "/")
                for t in worker.discover_tasks([tmp], out)
            }

    def test_unique_files_keep_their_names(self):
        self.assertEqual(
            self.outputs("AB123/01/scan/U1_Processed.stl", "AB123/02/scan/U1_Processed.stl"),
            {
                "AB123/01/scan/U1_Processed.stl": "AB123/01/U1_Processed.stl",
                "AB123/02/scan/U1_Processed.stl": "AB123/02/U1_Processed.stl",
            },
        )

    def test_real_export_layout_is_shortened_to_case_and_step(self):
        deep = "NGUYEN VAN MAU LX001-0812/Nguyễn Văn Mẫu_1abCDe2fghIJ/1ab_klmN3P4Q/ProcessedModel"
        self.assertEqual(
            self.outputs(f"{deep}/55/Processed_L_55.stl", f"{deep}/56/Processed_U_56.stl"),
            {
                f"{deep}/55/Processed_L_55.stl": "NGUYEN VAN MAU LX001-0812/55/Processed_L_55.stl",
                f"{deep}/56/Processed_U_56.stl": "NGUYEN VAN MAU LX001-0812/56/Processed_U_56.stl",
            },
        )

    def test_same_name_in_sibling_folders_gets_folder_suffix(self):
        self.assertEqual(
            self.outputs("AB123/01/scanA/U1_Processed.stl", "AB123/01/scanB/u1_processed.stl"),
            {
                "AB123/01/scanA/U1_Processed.stl": "AB123/01/U1_Processed__scanA.stl",
                "AB123/01/scanB/u1_processed.stl": "AB123/01/u1_processed__scanB.stl",
            },
        )

    def test_generated_name_never_hits_an_existing_name(self):
        result = self.outputs(
            "AB123/01/a/x_processed.stl",
            "AB123/01/b/x_processed.stl",
            "AB123/01/x_processed__a.stl",
            "AB123/01/a/b/y_processed.stl",
            "AB123/01/a_b/y_processed.stl",
        )
        self.assertEqual(result["AB123/01/x_processed__a.stl"], "AB123/01/x_processed__a.stl")
        self.assertEqual(len({p.lower() for p in result.values()}), 5, result)


class CaseFolderTests(unittest.TestCase):
    CASE = "NGUYEN VAN MAU LX001-0812"
    DEEP = CASE + "/Nguyễn Văn Mẫu_1abCDe2fghIJ/1ab_klmN3P4Q/ProcessedModel/55"

    def task(self, chosen_input, deep=DEEP):
        """Trả về (đường dẫn đầu ra, mã khắc) khi người dùng chọn chosen_input làm đầu vào."""
        with tempfile.TemporaryDirectory() as tmp:
            folder = os.path.join(tmp, "in", *deep.split("/"))
            os.makedirs(folder)
            open(os.path.join(folder, "Processed_L_55.stl"), "w").close()
            out = os.path.join(tmp, "out")
            (task,) = worker.discover_tasks([os.path.join(tmp, "in", *chosen_input.split("/"))], out)
            return os.path.relpath(task[1], out).replace(os.sep, "/"), task[3]

    def test_every_input_level_gives_same_case_folder_and_code(self):
        parts = self.DEEP.split("/")
        for depth in range(len(parts) + 1):
            chosen = "/".join(parts[:depth])
            with self.subTest(chosen=chosen):
                self.assertEqual(self.task(chosen), (self.CASE + "/55/Processed_L_55.stl", "LX001"))

    def test_case_without_code_keeps_top_folder_name(self):
        self.assertEqual(
            self.task("", "NGUYEN VAN A/ProcessedModel/55"), ("NGUYEN VAN A/55/Processed_L_55.stl", "CASE")
        )

    def test_loosely_code_like_parent_does_not_replace_case_name(self):
        self.assertEqual(
            self.task("STL2024", "STL2024/NGUYEN VAN A/55"), ("NGUYEN VAN A/55/Processed_L_55.stl", "CASE")
        )


class MultipleInputTests(unittest.TestCase):
    def outputs(self, chosen, files):
        with tempfile.TemporaryDirectory() as tmp:
            for rel in files:
                path = os.path.join(tmp, "in", *rel.split("/"))
                os.makedirs(os.path.dirname(path), exist_ok=True)
                open(path, "w").close()
            out = os.path.join(tmp, "out")
            tasks = worker.discover_tasks([os.path.join(tmp, "in", *c.split("/")) for c in chosen], out)
            return [(os.path.relpath(t[1], out).replace(os.sep, "/"), t[3]) for t in tasks]

    def test_each_case_gets_its_own_folder_and_code(self):
        self.assertEqual(
            self.outputs(
                ["A LX001-0812", "B LX002-0912"],
                ["A LX001-0812/x/55/Processed_L_55.stl", "B LX002-0912/y/55/Processed_L_55.stl",
                 "C LX003-1012/z/55/Processed_L_55.stl"],
            ),
            [("A LX001-0812/55/Processed_L_55.stl", "LX001"), ("B LX002-0912/55/Processed_L_55.stl", "LX002")],
        )

    def test_cases_without_code_use_the_chosen_folder_name(self):
        self.assertEqual(
            [o for o, _ in self.outputs(
                ["NGUYEN A", "TRAN B"],
                ["NGUYEN A/ProcessedModel/55/Processed_L.stl", "TRAN B/ProcessedModel/55/Processed_L.stl"],
            )],
            ["NGUYEN A/55/Processed_L.stl", "TRAN B/55/Processed_L.stl"],
        )

    def test_overlapping_choices_process_each_file_once(self):
        self.assertEqual(
            self.outputs([".", "A LX001-0812"], ["A LX001-0812/55/Processed_L_55.stl"]),
            [("A LX001-0812/55/Processed_L_55.stl", "LX001")],
        )

    def test_same_case_name_from_two_places_does_not_overwrite(self):
        outputs = [o for o, _ in self.outputs(
            ["may1", "may2"],
            ["may1/A LX001/55/Processed_L_55.stl", "may2/A LX001/55/Processed_L_55.stl"],
        )]
        self.assertEqual(
            outputs, ["A LX001/55/Processed_L_55__may1.stl", "A LX001/55/Processed_L_55__may2.stl"]
        )


class LabelWarningTests(unittest.TestCase):
    def warnings(self, case_folder, filename):
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, case_folder))
            open(os.path.join(tmp, case_folder, filename), "w").close()
            (task,) = worker.discover_tasks([tmp], os.path.join(tmp, "out"))
            return worker.label_warnings(task[2], task[3])

    def test_complete_labels_have_no_warning(self):
        self.assertEqual(self.warnings("NGUYEN VAN MAU LX001-0812", "Processed_L_55.stl"), [])

    def test_missing_case_code(self):
        self.assertEqual(self.warnings("NGUYEN VAN A", "Processed_L_55.stl"), ["Không có mã ca"])

    def test_unknown_jaw(self):
        self.assertEqual(self.warnings("A LX001", "Processed_55.stl"), ["Không rõ hàm trên/dưới"])

    def test_missing_step_number(self):
        self.assertEqual(self.warnings("A LX001", "Processed_Upper.stl"), ["Không có số bước"])


class DoneRecordTests(unittest.TestCase):
    SETTINGS = {"VOXEL_SIZE_MM": "0.075", "APP_VERSION": "1.0.0"}

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.in_dir = os.path.join(tmp.name, "in")
        self.source = os.path.join(self.in_dir, "A LX001", "55", "Processed_L_55.stl")
        write_stl(self.source, flat_tris())
        self.record = os.path.join(tmp.name, "processed.json")
        (self.task,) = worker.discover_tasks([self.in_dir], os.path.join(tmp.name, "out"))
        write_stl(self.task[1], flat_tris())
        worker.mark_done(self.record, self.task, worker.task_signature(self.task, self.SETTINGS))

    def is_done(self, task=None, settings=None):
        task = task or self.task
        return worker.find_done([task], self.record, settings or self.SETTINGS) == {task[1]}

    def test_unchanged_file_is_done(self):
        self.assertTrue(self.is_done())

    def test_output_edited_by_hand_is_still_done(self):
        write_stl(self.task[1], flat_tris() * 2)
        self.assertTrue(self.is_done())

    def test_changed_source_is_not_done(self):
        write_stl(self.source, flat_tris() * 2)
        self.assertFalse(self.is_done())

    def test_changed_settings_are_not_done(self):
        self.assertFalse(self.is_done(settings={**self.SETTINGS, "VOXEL_SIZE_MM": "0.1"}))
        self.assertFalse(self.is_done(settings={**self.SETTINGS, "APP_VERSION": "1.0.1"}))

    def test_changed_trimline_is_not_done(self):
        line = os.path.join(os.path.dirname(self.source), "Trimline_L_55.pts")
        with open(line, "w") as f:
            f.write("END\n1 2 3 1 2\n")
        self.assertFalse(self.is_done())
        worker.mark_done(self.record, self.task, worker.task_signature(self.task, self.SETTINGS))
        self.assertTrue(self.is_done())
        with open(line, "w") as f:
            f.write("END\n1 2 4 1 2\n9 9 9 1 2\n")
        self.assertFalse(self.is_done())

    def test_changed_engraving_is_not_done(self):
        self.assertFalse(self.is_done(task=(*self.task[:3], "LX999", *self.task[4:])))

    def test_deleted_or_empty_output_is_not_done(self):
        open(self.task[1], "w").close()
        self.assertFalse(self.is_done())
        os.remove(self.task[1])
        self.assertFalse(self.is_done())

    def test_forgotten_file_is_not_done(self):
        worker.forget_done(self.record, self.task)
        self.assertFalse(self.is_done())

    def test_damaged_record_means_nothing_is_done(self):
        for content in ("{broken", "[]", '{"x": 1}'):
            with open(self.record, "w") as f:
                f.write(content)
            self.assertFalse(self.is_done())


class PreviewTests(unittest.TestCase):
    def test_done_files_are_skipped_unless_unticked(self):
        with tempfile.TemporaryDirectory() as tmp:
            for step in ("55", "56"):
                write_stl(os.path.join(tmp, "in", "A LX001", step, f"Processed_L_{step}.stl"), flat_tris())
            out = os.path.join(tmp, "out")
            tasks = worker.discover_tasks([os.path.join(tmp, "in")], out)
            write_stl(tasks[0][1], flat_tris())
            everything = {t[1] for t in tasks}

            def preview(done, untick):
                seen = {}
                root = tk.Tk()

                def act():
                    dlg = open_dialog(root)
                    (tree,) = [w for w in walk(dlg) if w.winfo_class() == "Treeview"]
                    (box,) = [w for w in walk(dlg) if w.winfo_class() == "TCheckbutton"]
                    if untick:
                        box.invoke()
                    seen["status"] = sorted(tree.set(i, "status") for i in tree.get_children())
                    click(dlg, "Bắt đầu chạy")  # nút bị khóa thì invoke không làm gì
                    if dlg.winfo_exists():
                        click(dlg, "Hủy")

                try:
                    with mock.patch.object(
                        app_module.DentalBatchApp, "_config_file_path", lambda _: os.path.join(tmp, "config.json")
                    ):
                        app = app_module.DentalBatchApp(root)
                        root.after(200, act)
                        return app._confirm_preview(tasks, done, out), seen["status"]
                finally:
                    root.destroy()
                    app = root = None
                    gc.collect()

            self.assertEqual(preview({tasks[0][1]}, False), (True, ["Mới", "Đã xong, bỏ qua"]))
            self.assertEqual(preview({tasks[0][1]}, True), (False, ["Làm lại (ghi đè)", "Mới"]))
            self.assertEqual(preview(everything, False)[0], None)  # không còn gì để chạy

    def preview(self, files, button):
        """Bấm Bắt đầu rồi bấm button trong bảng xem trước."""
        seen = {}
        with tempfile.TemporaryDirectory() as tmp:
            for rel in files:
                write_stl(os.path.join(tmp, "in", *rel.split("/")), flat_tris())
            root = tk.Tk()

            def act():
                dlg = open_dialog(root)
                (tree,) = [w for w in walk(dlg) if w.winfo_class() == "Treeview"]
                seen["rows"] = [tuple(map(str, tree.item(i, "values"))) for i in tree.get_children()]
                seen["text"] = " ".join(str(w.cget("text")) for w in walk(dlg) if w.winfo_class() == "TLabel")
                if button:
                    click(dlg, button)
                else:
                    dlg.destroy()

            try:
                with mock.patch.object(
                    app_module.DentalBatchApp, "_config_file_path", lambda _: os.path.join(tmp, "config.json")
                ), mock.patch.object(app_module.threading, "Thread") as thread:
                    app = app_module.DentalBatchApp(root)
                    app.set_input_dirs([os.path.join(tmp, "in")])
                    app.output_var.set(os.path.join(tmp, "out"))
                    app.blender_var.set(sys.executable)
                    root.after(200, act)
                    app.start_processing()
                    seen["started"] = thread.called
                    seen["out_created"] = os.path.exists(os.path.join(tmp, "out"))
            finally:
                root.destroy()
                app = root = None
                gc.collect()
        return seen

    def test_shows_output_and_engraving_then_runs(self):
        seen = self.preview(["A LX001/x/55/Processed_L_55.stl"], "Bắt đầu chạy")
        self.assertEqual(seen["rows"], [(os.path.join("A LX001", "55", "Processed_L_55.stl"), "LX001", "L55", "Mới", "")])
        self.assertTrue(seen["started"])

    def test_files_without_code_are_listed_first_with_warning(self):
        seen = self.preview(
            ["A LX001/55/Processed_L_55.stl", "NGUYEN B/55/Processed_L_55.stl"], "Vẫn chạy"
        )
        self.assertEqual(
            seen["rows"][0], (os.path.join("NGUYEN B", "55", "Processed_L_55.stl"), "CASE", "L55", "Mới", "Không có mã ca")
        )
        self.assertIn("1/2 file", seen["text"])
        self.assertTrue(seen["started"])

    def test_cancel_does_not_run_or_create_output(self):
        for button in ("Hủy", None):
            with self.subTest(button=button):
                seen = self.preview(["A LX001/55/Processed_L_55.stl"], button)
                self.assertFalse(seen["started"] or seen["out_created"])


class DeviationRatingTests(unittest.TestCase):
    LIMITS = {"GOOD_MM": 0.1, "GOOD_PCT": 5.0, "BAD_MM": 0.25, "BAD_PCT": 1.0}

    def test_levels(self):
        for over_good, over_bad, expected in (
            (0.0, 0.0, "Đạt"), (5.0, 1.0, "Đạt"), (5.1, 0.0, "Cần kiểm tra"), (2.0, 1.1, "Không đạt"),
            (50.0, 50.0, "Không đạt"),
        ):
            with self.subTest(over_good=over_good, over_bad=over_bad):
                stats = {"over_good": over_good, "over_bad": over_bad}
                self.assertEqual(worker.rate_deviation(stats, self.LIMITS), expected)


class MergePlanTests(unittest.TestCase):
    def plan(self, files, steps=3):
        with tempfile.TemporaryDirectory() as tmp:
            for rel in files:
                path = os.path.join(tmp, "in", *rel.split("/"))
                os.makedirs(os.path.dirname(path), exist_ok=True)
                open(path, "w").close()
            out = os.path.join(tmp, "out")
            groups = worker.plan_merges(worker.discover_tasks([os.path.join(tmp, "in")], out), steps)
            for g in groups:
                g["out"] = os.path.relpath(g["out_path"], out).replace(os.sep, "/")
            return groups

    def files(self, case, steps, jaws="UL"):
        return [f"{case}/x/{s}/Processed_{j}_{s}.stl" for s in steps for j in jaws]

    def test_every_three_steps_of_each_case_become_one_file(self):
        groups = self.plan(self.files("A LX001-0812", range(55, 60)) + self.files("B LX002-0912", range(55, 58)))
        self.assertEqual(
            [g["out"] for g in groups],
            ["A LX001-0812/Gop/LX001-0812_555657.stl", "A LX001-0812/Gop/LX001-0812_5859.stl",
             "B LX002-0912/Gop/LX002-0912_555657.stl"],
        )
        self.assertEqual([len(g["members"]) for g in groups], [6, 4, 6])
        self.assertEqual([g["error"] for g in groups], [None] * 3)

    def test_gap_in_steps_is_visible_in_the_name(self):
        (group,) = self.plan(self.files("A LX001", [55, 57, 58]))
        self.assertEqual(group["out"], "A LX001/Gop/LX001_555758.stl")

    def test_name_uses_code_and_date_from_case_folder(self):
        for folder, expected in (
            ("NGUYEN A LX001-0812", "LX001-0812_0506.stl"),
            ("NGUYEN A LX001 - 0812 gap", "LX001-0812_0506.stl"),
            ("nguyen a lx001_0812", "LX001-0812_0506.stl"),
            ("LX001", "LX001_0506.stl"),
            ("NGUYEN A", "CASE_0506.stl"),
        ):
            with self.subTest(folder=folder):
                (group,) = self.plan(self.files(folder, ["05", "06"]))
                self.assertEqual(os.path.basename(group["out_path"]), expected)

    def test_missing_jaw_is_listed(self):
        (group,) = self.plan(self.files("A LX001", [55, 56]) + self.files("A LX001", [57], "L"))
        self.assertEqual((group["missing"], group["error"]), (["U57"], None))

    def test_single_jaw_case_has_nothing_missing(self):
        (group,) = self.plan(self.files("A LX001", [55, 56, 57], "L"))
        self.assertEqual(group["missing"], [])

    def test_two_models_for_the_same_place_are_not_merged(self):
        (group,) = self.plan(["A LX001/55/a/Processed_U_55.stl", "A LX001/55/b/Processed_U_55.stl"])
        self.assertIn("U55", group["error"])

    def test_file_without_jaw_is_reported(self):
        groups = self.plan(self.files("A LX001", [55]) + ["A LX001/55/Processed_thu.stl"])
        self.assertEqual([bool(g["error"]) for g in groups], [False, True])
        self.assertIn("Processed_thu.stl", groups[1]["error"])


class ConfigTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.appdata = os.path.join(tmp.name, "Roaming")
        patcher = mock.patch.dict(os.environ, {"APPDATA": self.appdata})
        patcher.start()
        self.addCleanup(patcher.stop)
        # Nếu code còn ghi cạnh app thì ghi vào thư mục tạm, không làm bẩn dự án.
        patcher = mock.patch.object(app_module, "__file__", os.path.join(tmp.name, "app.py"))
        patcher.start()
        self.addCleanup(patcher.stop)

    def with_app(self, action):
        root = tk.Tk()
        root.withdraw()
        try:
            return action(app_module.DentalBatchApp(root))
        finally:
            root.destroy()
            root = None
            gc.collect()

    def save_preset(self, app):
        app.param_vars["TEXT_SIZE_MM"].set("7.5")
        with mock.patch.object(app_module.simpledialog, "askstring", return_value="Ca khó"), \
                mock.patch.object(app_module.messagebox, "showinfo") as info, \
                mock.patch.object(app_module.messagebox, "showerror") as error:
            app.save_preset()
            return info.call_count, error.call_count

    def test_preset_is_stored_in_appdata_and_survives_restart(self):
        self.assertEqual(self.with_app(self.save_preset), (1, 0))
        self.assertTrue(
            os.path.isfile(os.path.join(self.appdata, "Dental STL Batch Processor", "dental_batch_config.json"))
        )
        self.assertEqual(self.with_app(lambda app: app.presets["Ca khó"]["TEXT_SIZE_MM"]), "7.5")

    def test_trimline_engraving_is_off_until_chosen_and_survives_restart(self):
        def turn_on(app):
            before = app._collect_trimline_settings()
            app.trimline_enabled_var.set(True)
            app.trimline_depth_var.set("0.3")
            app._save_config()
            return before
        # {} giữ nguyên ghi nhớ của các file đã xong khi không khắc
        self.assertEqual(self.with_app(turn_on), {})
        self.assertEqual(self.with_app(lambda app: app._collect_trimline_settings()), {"TRIMLINE_DEPTH_MM": "0.3"})

    def test_trimline_depth_out_of_range_is_refused(self):
        def bad(app):
            app.trimline_enabled_var.set(True)
            app.trimline_depth_var.set("2")
            with mock.patch.object(app_module.messagebox, "showerror") as error:
                return app._collect_trimline_settings(), error.call_count
        self.assertEqual(self.with_app(bad), (None, 1))

    def test_view_button_opens_finished_model_in_blender(self):
        def press(app):
            app.blender_var.set(sys.executable)
            app.finished_outputs = [os.path.normpath("D:/out/A LX001/55/Processed_L_55.stl")]
            with mock.patch.object(app_module.filedialog, "askopenfilename", return_value="D:/out/A LX001/56/x.stl") as ask, \
                    mock.patch.object(app_module.subprocess, "Popen") as popen:
                click(app.root, "Xem mẫu đã xong")
            return ask.call_args.kwargs["initialdir"], popen.call_args.args[0]

        start, cmd = self.with_app(press)
        self.assertEqual(start, os.path.normpath("D:/out/A LX001/55"))
        self.assertEqual(cmd[0], sys.executable)
        self.assertNotIn("--background", cmd)
        self.assertEqual(cmd[-2:], ["--", os.path.normpath("D:/out/A LX001/56/x.stl")])

    def test_window_title_shows_version(self):
        self.assertRegex(app_module.APP_VERSION, r"^\d+\.\d+\.\d+$")
        self.assertIn(app_module.APP_VERSION, self.with_app(lambda app: app.root.title()))

    def write_config(self, cfg):
        folder = os.path.join(self.appdata, "Dental STL Batch Processor")
        os.makedirs(folder)
        with open(os.path.join(folder, "dental_batch_config.json"), "w", encoding="utf-8") as f:
            json.dump(cfg, f)

    def test_single_input_folder_from_old_config_is_kept(self):
        self.write_config({"input_dir": "D:/STL_Input"})
        self.assertEqual(self.with_app(lambda app: app.input_dirs), [os.path.normpath("D:/STL_Input")])

    def test_input_list_survives_restart(self):
        def save(app):
            app.set_input_dirs(["D:/in/A", "D:/in/B"])
            app._save_config()
        self.with_app(save)
        expected = [os.path.normpath("D:/in/A"), os.path.normpath("D:/in/B")]
        self.assertEqual(
            self.with_app(lambda app: (app.input_dirs, list(app.lst_input.get(0, "end")))), (expected, expected)
        )

    def test_merge_options_default_and_survive_restart(self):
        def change(app):
            defaults = app._collect_merge_options()
            app.merge_vars["ANGLE_DEG"].set("0")
            app._save_config()
            return defaults
        self.assertEqual(
            self.with_app(change),
            {"STEPS": 3, "ANGLE_DEG": 15.0, "LIFT_MM": 3.0, "PLATE_W_MM": 211.68, "PLATE_D_MM": 118.37},
        )
        self.assertEqual(self.with_app(lambda app: app._collect_merge_options()["ANGLE_DEG"]), 0.0)

    def test_check_options_default(self):
        self.assertEqual(
            self.with_app(lambda app: app._collect_check_options()),
            {"GOOD_MM": 0.1, "GOOD_PCT": 5.0, "BAD_MM": 0.25, "BAD_PCT": 1.0},
        )

    def test_bad_limit_below_good_limit_is_rejected(self):
        def collect(app):
            app.check_vars["BAD_MM"].set("0.05")
            with mock.patch.object(app_module.messagebox, "showerror") as error:
                return app._collect_check_options(), error.call_count
        self.assertEqual(self.with_app(collect), (None, 1))

    def test_adding_same_folder_twice_keeps_one(self):
        def add(app):
            app.add_input_dirs(["D:/in/A"])
            app.add_input_dirs(["d:/IN/a/", "D:/in/B"])
            return len(app.input_dirs)
        self.assertEqual(self.with_app(add), 2)

    def test_picker_adds_only_the_clicked_cases(self):
        parent = os.path.join(os.path.dirname(self.appdata), "STL_Input")
        for name in ("A LX001", "B LX002", "C LX003"):
            os.makedirs(os.path.join(parent, name))

        def pick(app):
            def choose():
                dlg = open_dialog(app.root)
                (lst,) = [w for w in walk(dlg) if isinstance(w, tk.Listbox)]
                lst.selection_set(0)
                lst.selection_set(2)
                click(dlg, "Thêm")

            app.root.deiconify()
            app.root.after(200, choose)
            with mock.patch.object(app_module.filedialog, "askdirectory", return_value=parent):
                app.browse_multiple_inputs()
            return [os.path.basename(d) for d in app.input_dirs]

        self.assertEqual(self.with_app(pick), ["A LX001", "C LX003"])

    def test_remove_deletes_only_selected_folders(self):
        def remove(app):
            app.set_input_dirs(["D:/in/A", "D:/in/B", "D:/in/C"])
            app.lst_input.selection_set(0)
            app.lst_input.selection_set(2)
            app.remove_selected_inputs()
            return app.input_dirs
        self.assertEqual(self.with_app(remove), [os.path.normpath("D:/in/B")])

    def test_failed_save_reports_error_instead_of_success(self):
        with open(self.appdata, "w"):  # APPDATA là file nên không thể tạo thư mục bên trong
            pass
        self.assertEqual(self.with_app(self.save_preset), (0, 1))


class ChituboxTests(unittest.TestCase):
    setUp = ConfigTests.setUp
    with_app = ConfigTests.with_app

    def merged(self, folder, name, error=None, age=0):
        path = os.path.join(folder, "Gop", name)
        write_stl(path, flat_tris())
        if age:
            os.utime(path, (time.time() - age, time.time() - age))
        return {"out_path": path, "members": [], "missing": [], "error": error}

    def test_finds_saved_path_then_default_install(self):
        with tempfile.TemporaryDirectory() as tmp:
            exe = os.path.join(tmp, "CHITUBOX", "CHITUBOX.exe")
            os.makedirs(os.path.dirname(exe))
            open(exe, "w").close()
            with mock.patch.object(app_module, "CHITUBOX_GLOBS", [os.path.join(tmp, "CHITUBOX*", "CHITUBOX.exe")]):
                self.assertEqual(app_module.find_chitubox(""), exe)
                self.assertEqual(app_module.find_chitubox(os.path.join(tmp, "missing.exe")), exe)
            with mock.patch.object(app_module, "CHITUBOX_GLOBS", []):
                self.assertEqual(app_module.find_chitubox(""), "")
                self.assertEqual(app_module.find_chitubox(exe), exe)

    def test_only_merged_files_written_in_this_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            start = time.time() - 1
            fresh = self.merged(tmp, "LX001_555657.stl")
            old = self.merged(tmp, "LX001_525354.stl", age=3600)
            failed = self.merged(tmp, "LX001_585960.stl", error="Chưa gộp")
            missing = {"out_path": os.path.join(tmp, "Gop", "x.stl"), "error": None}
            self.assertEqual(app_module.merged_outputs([fresh, old, failed, missing], start), [fresh["out_path"]])

    def finish(self, app, groups, problems=()):
        app.run_started = time.time() - 1
        app.run_groups = groups
        app.chitubox_var.set(sys.executable)
        app.final_result = {"total": 6, "problems": list(problems)}
        with mock.patch.object(app_module.subprocess, "Popen") as popen, \
                mock.patch.object(app_module.messagebox, "showinfo"), \
                mock.patch.object(app_module.messagebox, "showwarning"):
            app._notify_completed_once()
        return [c.args[0] for c in popen.call_args_list]

    def test_opens_first_merged_file_after_clean_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            groups = [self.merged(tmp, "A_555657.stl"), self.merged(tmp, "B_555657.stl")]
            calls = self.with_app(lambda app: self.finish(app, groups))
            self.assertEqual(calls, [[sys.executable, groups[0]["out_path"]]])

    def test_does_not_open_when_files_need_review(self):
        with tempfile.TemporaryDirectory() as tmp:
            groups = [self.merged(tmp, "A_555657.stl")]
            problem = [{"file": "L55.stl", "reason": "Không đạt"}]
            self.assertEqual(self.with_app(lambda app: self.finish(app, groups, problem)), [])

    def test_option_off_and_saved(self):
        with tempfile.TemporaryDirectory() as tmp:
            groups = [self.merged(tmp, "A_555657.stl")]

            def turn_off(app):
                app.open_chitubox_var.set(False)
                app._save_config()
                return self.finish(app, groups)

            self.assertEqual(self.with_app(turn_off), [])
            self.assertFalse(self.with_app(lambda app: app.open_chitubox_var.get()))

    def test_button_opens_chosen_file(self):
        def press(app):
            app.chitubox_var.set(sys.executable)
            with mock.patch.object(app_module.filedialog, "askopenfilename", return_value="D:/x/Gop/A.stl"), \
                    mock.patch.object(app_module.subprocess, "Popen") as popen:
                click(app.root, "Mở trong Chitubox")
            return [c.args[0] for c in popen.call_args_list]

        self.assertEqual(self.with_app(press), [[sys.executable, os.path.normpath("D:/x/Gop/A.stl")]])


class OutputFolderGuardTests(unittest.TestCase):
    def start(self, out_rel):
        """Bấm Bắt đầu với đầu vào <tmp>/in; trả về (có chạy worker không, số cảnh báo)."""
        with tempfile.TemporaryDirectory() as tmp:
            in_dir = os.path.join(tmp, "in")
            write_stl(os.path.join(in_dir, "AB123", "U1_processed.stl"), flat_tris())
            root = tk.Tk()
            root.withdraw()
            try:
                with mock.patch.object(
                    app_module.DentalBatchApp, "_config_file_path", lambda _: os.path.join(tmp, "config.json")
                ), mock.patch.object(app_module.threading, "Thread") as thread, \
                        mock.patch.object(app_module.messagebox, "showwarning") as warning:
                    app = app_module.DentalBatchApp(root)
                    app.set_input_dirs([in_dir])
                    app.output_var.set(os.path.join(tmp, out_rel))
                    app.blender_var.set(sys.executable)
                    app._confirm_preview = lambda *args: True
                    app.start_processing()
                    return thread.called, warning.call_count
            finally:
                root.destroy()
                app = root = None
                gc.collect()

    def test_same_folder_is_blocked(self):
        self.assertEqual(self.start("in"), (False, 1))

    def test_same_folder_spelled_differently_is_blocked(self):
        self.assertEqual(self.start("x/../IN/"), (False, 1))

    def test_output_inside_input_is_blocked(self):
        self.assertEqual(self.start("in/out"), (False, 1))

    def test_input_inside_output_is_blocked(self):
        self.assertEqual(self.start("."), (False, 1))

    def test_sibling_with_same_prefix_is_allowed(self):
        self.assertEqual(self.start("in_Output"), (True, 0))


@unittest.skipUnless(os.name == "nt", "Khóa file chỉ xảy ra trên Windows")
class ProgressFileTests(unittest.TestCase):
    """App đang mở file tiến độ để đọc thì worker không được chết theo."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = os.path.join(tmp.name, "progress.json")
        patcher = mock.patch.object(worker, "PROGRESS_FILE", self.path)
        patcher.start()
        self.addCleanup(patcher.stop)
        worker.write_progress(0, 2, "start")

    def test_final_status_is_written_after_reader_releases_file(self):
        reader = open(self.path, encoding="utf-8")
        timer = threading.Timer(0.3, reader.close)
        timer.start()
        self.addCleanup(timer.join)
        worker.write_progress(2, 2, "end", status="done")
        with open(self.path, encoding="utf-8") as f:
            self.assertEqual(json.load(f)["status"], "done")

    def test_intermediate_update_is_dropped_when_file_stays_locked(self):
        with open(self.path, encoding="utf-8"):
            worker.write_progress(1, 2, "middle")

    def test_final_status_raises_when_file_stays_locked(self):
        with open(self.path, encoding="utf-8"), self.assertRaises(PermissionError):
            worker.write_progress(2, 2, "end", status="done")


@unittest.skipUnless(HAS_BLENDER, "Cần Blender 5.2")
class EndToEndTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.in_dir = os.path.join(tmp.name, "in")
        self.out_dir = os.path.join(tmp.name, "out")
        patcher = mock.patch.object(
            app_module.DentalBatchApp, "_config_file_path", lambda _: os.path.join(tmp.name, "config.json")
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        # Không mở Chitubox thật trên máy khi chạy test
        self.opened = []
        patcher = mock.patch.object(app_module.DentalBatchApp, "open_in_chitubox", lambda _, path: self.opened.append(path))
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_app(self, worker_script=None, input_dirs=None, merge=False, check=None, trimline=None):
        """Chạy app với Blender thật, trả về các hộp thoại [(loại, nội dung)]."""
        dialogs = []

        def record(kind):
            return lambda title, message, **kw: dialogs.append((kind, message))

        root = tk.Tk()
        root.withdraw()
        try:
            with mock.patch.multiple(
                app_module.messagebox,
                showinfo=record("info"), showwarning=record("warning"), showerror=record("error"),
            ):
                app = app_module.DentalBatchApp(root)
                app.set_input_dirs(input_dirs or [self.in_dir])
                app.output_var.set(self.out_dir)
                app.blender_var.set(app_module.DEFAULT_BLENDER_EXE)
                app.run_headless_var.set(True)
                app.param_vars["VOXEL_SIZE_MM"].set("0.5")
                app.merge_enabled_var.set(merge)
                app.check_enabled_var.set(check is not None)
                app.trimline_enabled_var.set(bool(trimline))  # cấu hình lần trước được nhớ lại
                if trimline:
                    app.trimline_depth_var.set(trimline)
                for key, value in (check or {}).items():
                    app.check_vars[key].set(value)
                if worker_script:
                    app._get_worker_script_path = lambda: worker_script
                root.after(300, lambda: click(open_dialog(root), "chạy"))
                app.start_processing()
                deadline = time.time() + 180

                def check():
                    finished = dialogs and app.worker_proc and app.worker_proc.poll() is not None
                    if finished or time.time() > deadline:
                        root.after(1000, root.quit)  # chờ thêm để bắt hộp thoại thừa
                    else:
                        root.after(50, check)

                root.after(50, check)
                root.mainloop()  # luồng đọc log của app cần mainloop thật
                self.log = app.txt_log.get("1.0", "end")
        finally:
            root.destroy()
            app = root = None
            gc.collect()  # hủy biến Tk ngay trên luồng chính
        self.assertEqual(len(dialogs), 1, (dialogs, self.log))
        return dialogs[0]

    def test_all_good_files_report_success(self):
        write_stl(os.path.join(self.in_dir, "AB123", "01", "U1_processed.stl"), arch_tris())
        kind, message = self.run_app()
        self.assertEqual(kind, "info", (message, self.log))
        self.assertTrue(os.path.isfile(os.path.join(self.out_dir, "AB123", "01", "U1_processed.stl")))

    def test_two_chosen_cases_run_in_one_batch(self):
        cases = [os.path.join(self.in_dir, name) for name in ("A LX001-0812", "Đỗ B LX002-0912")]
        for case in cases:
            write_stl(os.path.join(case, "x", "55", "Processed_L_55.stl"), arch_tris())
        kind, message = self.run_app(input_dirs=cases)
        self.assertEqual(kind, "info", (message, self.log))
        for case in cases:
            out = os.path.join(self.out_dir, os.path.basename(case), "55", "Processed_L_55.stl")
            self.assertTrue(os.path.isfile(out), self.log)
        self.assertIn("Trái='LX001'", self.log)
        self.assertIn("Trái='LX002'", self.log)

    def test_output_that_cannot_be_overwritten_is_reported_and_not_done(self):
        write_stl(os.path.join(self.in_dir, "A LX001", "55", "Processed_L_55.stl"), arch_tris())
        out = os.path.join(self.out_dir, "A LX001", "55", "Processed_L_55.stl")
        write_stl(out, flat_tris())
        os.chmod(out, stat.S_IREAD)
        try:
            kind, message = self.run_app()
        finally:
            os.chmod(out, stat.S_IWRITE)
        self.assertEqual(kind, "warning", (message, self.log))
        self.assertIn("Processed_L_55.stl", message)
        self.assertEqual(self.run_app()[0], "info", self.log)  # lần sau vẫn được làm lại

    def test_second_run_only_processes_unfinished_files(self):
        case = os.path.join(self.in_dir, "A LX001")
        write_stl(os.path.join(case, "55", "Processed_L_55.stl"), arch_tris())
        write_stl(os.path.join(case, "56", "Processed_L_56.stl"), flat_tris())  # không cắt được
        self.assertEqual(self.run_app()[0], "warning", self.log)
        finished = os.path.join(self.out_dir, "A LX001", "55", "Processed_L_55.stl")
        before = os.stat(finished).st_mtime_ns

        write_stl(os.path.join(case, "57", "Processed_L_57.stl"), arch_tris())
        kind, message = self.run_app()
        self.assertEqual(os.stat(finished).st_mtime_ns, before)
        self.assertNotIn("Đang xử lý: Processed_L_55", self.log)
        self.assertIn("Đang xử lý: Processed_L_56", self.log)
        self.assertIn("Đang xử lý: Processed_L_57", self.log)
        self.assertEqual(kind, "warning", self.log)
        self.assertIn("1/2 file", message)

    def make_steps(self, steps, jaws="UL"):
        for step in steps:
            for jaw in jaws:
                write_stl(
                    os.path.join(self.in_dir, "A LX001", str(step), f"Processed_{jaw}_{step}.stl"),
                    arch_tris(teeth=2.0),
                )

    def test_merged_file_holds_all_models_tilted_and_lifted(self):
        self.make_steps([55, 56, 57])
        self.assertEqual(self.run_app(merge=True)[0], "info", self.log)
        case = os.path.join(self.out_dir, "A LX001")
        merged = read_stl(os.path.join(case, "Gop", "LX001_555657.stl"))
        singles = sum(
            len(read_stl(os.path.join(case, str(s), f"Processed_{j}_{s}.stl"))) for s in (55, 56, 57) for j in "UL"
        )
        self.assertEqual(len(merged), singles)
        (x0, x1), (y0, y1), (z0, z1) = bounds(merged)
        self.assertAlmostEqual(z0, 3.0, places=3)
        self.assertGreater(z1 - z0, 18)  # nằm phẳng chỉ cao khoảng 14
        self.assertLessEqual(x1 - x0, 211.68)
        self.assertLessEqual(y1 - y0, 118.37)

        # Chạy lại khi mọi file lẻ đã xong vẫn tạo lại được file gộp.
        os.remove(os.path.join(case, "Gop", "LX001_555657.stl"))
        self.assertEqual(self.run_app(merge=True)[0], "info", self.log)
        self.assertNotIn("Đang xử lý", self.log)
        self.assertTrue(os.path.isfile(os.path.join(case, "Gop", "LX001_555657.stl")))

    def test_group_with_untrimmed_model_is_not_merged(self):
        self.make_steps([55, 56])
        write_stl(os.path.join(self.in_dir, "A LX001", "57", "Processed_L_57.stl"), flat_tris())
        kind, message = self.run_app(merge=True)
        self.assertEqual(kind, "warning", self.log)
        self.assertIn("LX001_555657.stl", message)
        self.assertIn("Processed_L_57.stl", message)
        self.assertFalse(os.path.exists(os.path.join(self.out_dir, "A LX001", "Gop", "LX001_555657.stl")))

    def measure(self, source, processed, trimline=None):
        src = os.path.join(self.in_dir, "Processed_L_55.stl")
        out = os.path.join(self.in_dir, "out.stl")
        write_stl(src, source)
        write_stl(out, processed)
        if trimline is not None:
            with open(os.path.join(self.in_dir, "Trimline_L_55.pts"), "w") as f:
                f.write("MARK\n0 0 0\n0 0 0\nEND\n" + "".join(f"{x} {y} {z} 1 2\n" for x, y, z in trimline))
        code = (
            f"import sys, json; sys.path.insert(0, {ROOT!r}); sys.dont_write_bytecode = True; "
            f"import blender_worker as w; print('STATS=' + json.dumps(w.measure_deviation({src!r}, {out!r}, 0.1, 0.25)))"
        )
        run = subprocess.run(
            [app_module.DEFAULT_BLENDER_EXE, "--background", "--python-exit-code", "1", "--python-expr", code],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
        )
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        return json.loads(run.stdout.split("STATS=")[1].splitlines()[0])

    def test_unchanged_model_has_no_deviation(self):
        stats = self.measure(arch_tris(teeth=2.0), arch_tris(teeth=2.0))
        self.assertEqual((stats["over_good"], stats["over_bad"]), (0.0, 0.0))

    def test_shaved_teeth_are_measured(self):
        arch = arch_tris()
        shaved = [tuple((x, y, z - 0.2 if z > 6 else z) for x, y, z in t) for t in arch]
        stats = self.measure(arch, shaved)
        self.assertGreater(stats["over_good"], 50)
        self.assertEqual(stats["over_bad"], 0.0)

    def test_only_the_part_above_the_trimline_counts(self):
        arch = arch_tris()
        line = [(20 * math.cos(a / 10), -30 * math.sin(a / 10), 6.0) for a in range(32)]
        low = [tuple((x, y, z - 1 if z < 6 else z) for x, y, z in t) for t in arch]
        self.assertEqual(self.measure(arch, low, line)["over_good"], 0.0)
        flipped = lambda tris: [tuple((x, -y, -z) for x, y, z in t) for t in tris]
        arch, low = arch_tris(teeth=2.0), [
            tuple((x, y, z - 1 if z < 6 else z) for x, y, z in t) for t in arch_tris(teeth=2.0)]
        self.assertEqual(
            self.measure(flipped(arch), flipped(low), [(x, -y, -z) for x, y, z in line])["over_good"], 0.0)

    def test_hidden_surfaces_inside_the_model_are_ignored(self):
        def box(c, h):
            v = [(c[0] + x * h, c[1] + y * h, c[2] + z * h) for x in (-1, 1) for y in (-1, 1) for z in (-1, 1)]
            quads = [(0, 1, 3, 2), (4, 6, 7, 5), (0, 4, 5, 1), (2, 3, 7, 6), (0, 2, 6, 4), (1, 5, 7, 3)]
            return [(v[a], v[b], v[c_]) for a, b, c_, _ in quads] + [(v[a], v[c_], v[d]) for a, _, c_, d in quads]
        arch = arch_tris()
        self.assertEqual(self.measure(arch + box((0, -30, 9), 1), arch)["over_good"], 0.0)

    def test_deviation_is_reported_again_when_file_is_skipped(self):
        self.make_steps([55], "L")
        strict = {"GOOD_MM": "0.01", "GOOD_PCT": "0", "BAD_MM": "0.02", "BAD_PCT": "0"}
        for _ in range(2):  # lần 2 file đã xong và được bỏ qua
            kind, message = self.run_app(check=strict, merge=True)
            self.assertEqual(kind, "warning", self.log)
            self.assertIn("Không đạt", message)
        self.assertNotIn("Đang xử lý", self.log)
        loose = {"GOOD_MM": "4", "GOOD_PCT": "5", "BAD_MM": "5", "BAD_PCT": "1"}
        self.assertEqual(self.run_app(check=loose, merge=True)[0], "info", self.log)
        self.assertIn("Đạt", self.log)

    # Đường cắt khép kín quanh khối chữ U ở cao độ 6 mm
    RING = (
        [((25 - 10 * j) * math.cos(a), -(35 - 10 * j) * math.sin(a), 6.0)
         for j in (0, 1) for a in [math.pi * (i if j == 0 else 400 - i) / 400 for i in range(401)]]
    )

    def blender_json(self, code):
        script = os.path.join(self.in_dir, "run.py")
        os.makedirs(self.in_dir, exist_ok=True)
        with open(script, "w", encoding="utf-8") as f:
            f.write(f"import sys, json; sys.path.insert(0, {ROOT!r}); sys.dont_write_bytecode = True\n"
                    f"import bpy, blender_worker as w\n{code}\nprint('OUT=' + json.dumps(result))\n")
        run = subprocess.run(
            [app_module.DEFAULT_BLENDER_EXE, "--background", "--python-exit-code", "1", "--python", script],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
        )
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        return json.loads(run.stdout.split("OUT=")[1].splitlines()[0])

    def test_trimline_groove_has_the_chosen_depth_and_stays_on_the_line(self):
        src = os.path.join(self.in_dir, "a.stl")
        write_stl(src, arch_tris(segments=200))
        moved = self.blender_json(f"""
w.clear_scene(); bpy.ops.wm.stl_import(filepath={src!r}); o = bpy.context.active_object
m = o.modifiers.new('r', 'REMESH'); m.mode = 'VOXEL'; m.voxel_size = 0.15
bpy.ops.object.modifier_apply(modifier='r')
before = [v.co.copy() for v in o.data.vertices]
w.engrave_trimline(o, {self.RING!r}, 0.2)
result = [[list(a), list(v.co)] for a, v in zip(before, o.data.vertices) if (a - v.co).length > 1e-5]
""")
        depths = [math.dist(a, b) for a, b in moved]
        self.assertAlmostEqual(max(depths), 0.2, delta=0.02)
        self.assertLess(max(abs(a[2] - 6.0) for a, _ in moved), 0.5)
        outer = [(a, b) for a, b in moved if math.hypot(a[0] / 25, a[1] / 35) > 0.9 and a[1] < -5]
        inner = [(a, b) for a, b in moved if math.hypot(a[0] / 15, a[1] / 25) < 1.1 and a[1] < -5]
        self.assertTrue(outer and inner)
        self.assertTrue(all(math.hypot(*b[:2]) < math.hypot(*a[:2]) for a, b in outer))  # lõm vào, không lồi ra
        self.assertTrue(all(math.hypot(*b[:2]) > math.hypot(*a[:2]) for a, b in inner))

    def test_engraving_needs_a_trimline_file(self):
        self.make_steps([55], "L")
        kind, message = self.run_app(trimline="0.2")
        self.assertEqual(kind, "warning", self.log)
        self.assertIn("Trimline", message)

        with open(os.path.join(self.in_dir, "A LX001", "55", "Trimline_L_55.pts"), "w") as f:
            f.write("MARK\n0 0 0\n0 0 0\nEND\n" + "".join(f"{x} {y} {z} 1 2\n" for x, y, z in self.RING))
        # Có file Trimline rồi thì phải làm lại, không coi là đã xong
        self.assertEqual(self.run_app(trimline="0.2")[0], "info", self.log)
        self.assertIn("Đã khắc đường cắt khay", self.log)
        self.assertEqual(self.run_app()[0], "info", self.log)  # tắt khắc thì làm lại file không có rãnh
        self.assertIn("Đang xử lý", self.log)
        self.assertNotIn("Đã khắc đường cắt khay", self.log)

    def test_the_groove_itself_is_not_counted_as_deviation(self):
        src, out = (os.path.join(self.in_dir, n) for n in ("Processed_L_55.stl", "out.stl"))
        side = tuple(z / 10 for z in range(5, 120, 2))
        write_stl(src, arch_tris(side=side))
        write_stl(out, [tuple((x * 0.99, y * 0.99, z) if 5.7 < z < 6.3 else (x, y, z) for x, y, z in t)
                        for t in arch_tris(side=side)])
        with open(os.path.join(self.in_dir, "Trimline_L_55.pts"), "w") as f:
            f.write("END\n" + "".join(f"{x} {y} {z} 1 2\n" for x, y, z in self.RING))
        plain, grooved = self.blender_json(
            f"result = [w.measure_deviation({src!r}, {out!r}, 0.1, 0.25, groove=g)['over_good'] for g in (False, True)]")
        self.assertGreater(plain, 0)
        self.assertEqual(grooved, 0)

    def test_merged_file_gets_a_preview_image(self):
        self.make_steps([55], "L")
        self.assertEqual(self.run_app(merge=True)[0], "info", self.log)
        with open(os.path.join(self.out_dir, "A LX001", "Gop", "LX001_55.png"), "rb") as f:
            self.assertEqual(f.read(8), b"\x89PNG\r\n\x1a\n")

    SIDE = (1.5, 3.0, 4.5, 9.0, 10.5)
    LINE = [(25 * math.cos(a / 10), -35 * math.sin(a / 10), 6.0) for a in range(32)]

    def remove_spikes(self, tris, line=LINE):
        src = os.path.join(self.in_dir, "a.stl")
        write_stl(src, tris)
        code = (
            f"import sys, json; sys.path.insert(0, {ROOT!r}); sys.dont_write_bytecode = True; import bpy; "
            f"import blender_worker as w; w.clear_scene(); bpy.ops.wm.stl_import(filepath={src!r}); "
            f"o = bpy.context.active_object; before = [v.co.copy() for v in o.data.vertices]; "
            f"n = w.remove_gum_spikes(o, {line!r}); "
            f"print('OUT=' + json.dumps([n, [[list(a), list(b.co)] for a, b in zip(before, o.data.vertices) "
            f"if (a - b.co).length > 1e-5]]))"
        )
        script = os.path.join(self.in_dir, "run.py")
        with open(script, "w", encoding="utf-8") as f:
            f.write(code)
        run = subprocess.run(
            [app_module.DEFAULT_BLENDER_EXE, "--background", "--python-exit-code", "1", "--python", script],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
        )
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        return json.loads(run.stdout.split("OUT=")[1].splitlines()[0])

    def test_gum_spike_is_flattened_and_nothing_else_moves(self):
        (fixed, left), moved = self.remove_spikes(arch_tris(side=self.SIDE, spike=(40, 3.0, 4.0)))
        self.assertEqual((fixed, left, len(moved)), (1, 0, 1))
        before, after = moved[0]
        self.assertAlmostEqual(before[1], -39.0, places=3)
        self.assertAlmostEqual(after[1], -35.0, delta=0.1)

    def test_upside_down_model_is_handled(self):
        flip = lambda v: (v[0], -v[1], -v[2])
        tris = [tuple(map(flip, t)) for t in arch_tris(teeth=2.0, side=self.SIDE, spike=(40, 3.0, 4.0))]
        low_line = [(x, y, 1.5) for x, y, _ in self.LINE]
        for line in (self.LINE, low_line):
            count, moved = self.remove_spikes(tris, [flip(v) for v in line])
            self.assertEqual((count, len(moved)), ([1, 0], 1))

    def test_gum_spike_above_a_low_trimline_is_flattened(self):
        # Đường cắt hạ thấp để cắt tay: gai trên lợi nằm trong phần khay ôm
        low_line = [(x, y, 1.5) for x, y, _ in self.LINE]
        count, moved = self.remove_spikes(arch_tris(side=self.SIDE, spike=(40, 4.5, 4.0)), low_line)
        self.assertEqual((count, len(moved)), ([1, 0], 1))

    def test_spike_at_tooth_height_is_reported_but_not_touched(self):
        self.assertEqual(self.remove_spikes(arch_tris(side=self.SIDE, spike=(40, 9.0, 4.0))), [[0, 1], []])

        write_stl(
            os.path.join(self.in_dir, "A LX001", "55", "Processed_L_55.stl"),
            arch_tris(side=self.SIDE, spike=(40, 9.0, 4.0)),
        )
        kind, message = self.run_app()
        self.assertEqual(kind, "warning", self.log)
        self.assertIn("gai", message)

    def test_clean_model_is_left_alone(self):
        self.assertEqual(self.remove_spikes(arch_tris(side=self.SIDE)), [[0, 0], []])

    def test_missing_trimline_still_removes_large_gum_spike(self):
        count, moved = self.remove_spikes(arch_tris(side=self.SIDE, spike=(40, 3.0, 4.0)), [])
        self.assertEqual((count, len(moved)), ([1, 0], 1))

    def test_only_tiny_loose_fragments_are_removed(self):
        def tetra(x, size):
            a, b, c, d = (x, 0, 5), (x + size, 0, 5), (x, size, 5), (x, 0, 5 + size)
            return [(a, c, b), (a, b, d), (a, d, c), (b, c, d)]
        arch = arch_tris()
        src = os.path.join(self.in_dir, "a.stl")
        # 2 mm có thể là gờ đính bị rời: không được tự xóa
        write_stl(src, arch + tetra(0, 0.01) + tetra(5, 2.0))
        code = (
            f"import sys; sys.path.insert(0, {ROOT!r}); sys.dont_write_bytecode = True; import bpy; "
            f"import blender_worker as w; w.clear_scene(); bpy.ops.wm.stl_import(filepath={src!r}); "
            f"o = bpy.context.active_object; o.data.vertices.add(1); n = w.remove_fragments(o); "
            f"print('OUT=', n, len(o.data.polygons))"
        )
        run = subprocess.run(
            [app_module.DEFAULT_BLENDER_EXE, "--background", "--python-exit-code", "1", "--python-expr", code],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
        )
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn(f"OUT= 2 {len(arch) + 4}", run.stdout)  # mảnh 0,01 mm và đỉnh lẻ

    def merge_in_blender(self, models, **options):
        """Gọi thẳng merge_models trong Blender (cần numpy của Blender)."""
        paths = []
        for i, tris in enumerate(models):
            paths.append(os.path.join(self.in_dir, f"{i}.stl"))
            write_stl(paths[-1], tris)
        out = os.path.join(self.in_dir, "merged.stl")
        opts = {"ANGLE_DEG": 15.0, "LIFT_MM": 3.0, "PLATE_W_MM": 211.68, "PLATE_D_MM": 118.37, **options}
        placed = [(p, i, 0) for i, p in enumerate(paths)]
        code = (
            f"import sys; sys.path.insert(0, {ROOT!r}); sys.dont_write_bytecode = True; import blender_worker as w; "
            f"print('WARN=' + repr(w.merge_models({placed!r}, {out!r}, {opts!r})))"
        )
        run = subprocess.run(
            [app_module.DEFAULT_BLENDER_EXE, "--background", "--python-exit-code", "1", "--python-expr", code],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
        )
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        return read_stl(out), "WARN=None" not in run.stdout

    def test_every_source_orientation_ends_up_the_same(self):
        arch = arch_tris(teeth=2.0)
        turn = lambda f: [tuple(f(*v) for v in t) for t in arch]
        models = [
            arch,
            turn(lambda x, y, z: (-x, -y, z)),  # quay 180 độ trên mặt bàn
            turn(lambda x, y, z: (x, -y, -z)),  # lật ngửa
        ]
        merged, warned = self.merge_in_blender(models)
        self.assertFalse(warned)
        n = len(arch)
        parts = [merged[i * n:(i + 1) * n] for i in range(3)]
        for part in parts:
            (_, _), (y0, y1), (z0, z1) = bounds(part)
            third = (y1 - y0) / 3
            front = min(v[2] for t in part for v in t if v[1] < y0 + third)  # điểm thấp nhất của mặt đế
            back = min(v[2] for t in part for v in t if v[1] > y1 - third)
            self.assertGreater(front, back + 3)  # răng cửa (phía trước) cao hơn
            self.assertAlmostEqual(z0, 3.0, places=3)
            self.assertAlmostEqual(z1, bounds(parts[0])[2][1], places=3)
        for left, right in zip(parts, parts[1:]):
            self.assertGreaterEqual(bounds(right)[0][0] - bounds(left)[0][1], 2.99)  # hở 3 mm

    def test_flat_merge_sits_on_the_plate(self):
        merged, _ = self.merge_in_blender([arch_tris(teeth=2.0)], ANGLE_DEG=0.0)
        self.assertAlmostEqual(bounds(merged)[2][0], 0.0, places=3)
        self.assertLess(bounds(merged)[2][1], 14.1)

    def test_too_big_for_plate_is_warned_but_never_scaled(self):
        merged, warned = self.merge_in_blender([arch_tris(teeth=2.0)], ANGLE_DEG=0.0, PLATE_W_MM=40.0)
        self.assertTrue(warned)
        self.assertAlmostEqual(bounds(merged)[0][1] - bounds(merged)[0][0], 50.0, places=2)

    def test_broken_and_untrimmed_files_are_named_in_warning(self):
        case = os.path.join(self.in_dir, "AB123", "01")
        write_stl(os.path.join(case, "U1_processed.stl"), arch_tris())
        write_stl(os.path.join(case, "U2_processed.stl"), flat_tris())
        with open(os.path.join(case, "U3_processed.stl"), "wb") as f:
            f.write(b"not an stl")
        kind, message = self.run_app()
        self.assertEqual(kind, "warning", (message, self.log))
        self.assertNotIn("U1_processed.stl", message)
        self.assertIn("U2_processed.stl", message)
        self.assertIn("U3_processed.stl", message)

    def test_crashed_worker_reports_error(self):
        write_stl(os.path.join(self.in_dir, "AB123", "U1_processed.stl"), flat_tris())
        script = os.path.join(os.path.dirname(self.in_dir), "crash.py")
        with open(script, "w") as f:
            f.write("raise RuntimeError('boom')\n")
        self.assertEqual(self.run_app(script)[0], "error", self.log)

    def test_worker_exiting_without_finishing_reports_error(self):
        write_stl(os.path.join(self.in_dir, "AB123", "U1_processed.stl"), flat_tris())
        script = os.path.join(os.path.dirname(self.in_dir), "quit.py")
        with open(script, "w") as f:
            f.write("print('bye')\n")
        self.assertEqual(self.run_app(script)[0], "error", self.log)


if __name__ == "__main__":
    unittest.main()
