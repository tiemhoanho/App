"""Chạy: python -m unittest discover -s tests -v
Các test end-to-end cần Blender 5.2 (tự bỏ qua nếu không có)."""
import gc
import json
import math
import os
import stat
import struct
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


def arch_tris(segments=80, rows=6):
    """Khối chữ U đơn giản (rộng 10 mm, cao 12 mm) thay cho mẫu hàm."""
    def ring(i):
        t = math.pi * i / segments
        cx, cy = math.cos(t), -math.sin(t)
        pts = [(cx * (15 + 10 * r / rows), cy * (25 + 10 * r / rows)) for r in range(rows + 1)]
        return [(x, y, 0.0) for x, y in pts] + [(x, y, 12.0) for x, y in reversed(pts)]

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
                    app._confirm_preview = lambda tasks, done, out_dir: True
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

    def run_app(self, worker_script=None, input_dirs=None):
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
