import os
import sys
import glob
import time
import json
import uuid
import shutil
import tempfile
import subprocess
import threading
import tkinter as tk
from tkinter import ttk, filedialog, messagebox, simpledialog

from blender_worker import discover_tasks, find_done, label_warnings, plan_merges


# Số phiên bản duy nhất: build.ps1 đọc dòng này để đặt cho bộ cài.
APP_VERSION = "1.6.0"

# Chỉ tăng khi cách cắt/khắc/làm mịn thay đổi: các file đã xong sẽ được làm lại.
PROCESSING_VERSION = "1.6.0"

DEFAULT_BLENDER_EXE = r"C:\Program Files\Blender Foundation\Blender 5.2\blender.exe"

DEFAULT_PARAMS = {
    "DISTAL_MARGIN_MM": "1.3",
    "VOXEL_SIZE_MM": "0.075",
    "SMOOTH_REPEAT": "11",
    "GUM_SMOOTH_REPEAT": "18",
    "TARGET_TRIANGLES": "285000",
    "ENGRAVE_DEPTH_MM": "0.35",
    "TEXT_SIZE_MM": "5.0",
}

# Khổ in mặc định: ELEGOO Saturn 4 Ultra 16K
DEFAULT_MERGE = {
    "STEPS": "3",
    "ANGLE_DEG": "15",
    "LIFT_MM": "3",
    "PLATE_W_MM": "211.68",
    "PLATE_D_MM": "118.37",
}

# Ngưỡng độ lệch so với file gốc, chỉ tính phần khay ôm
DEFAULT_CHECK = {
    "GOOD_MM": "0.1",
    "GOOD_PCT": "5",
    "BAD_MM": "0.25",
    "BAD_PCT": "1",
}

PRESET_DEFAULT_KEY = "Mặc định"

CHITUBOX_GLOBS = [
    r"C:\Program Files\CHITUBOX*\CHITUBOX.exe",
    r"C:\Program Files (x86)\CHITUBOX*\CHITUBOX.exe",
]


def find_chitubox(saved):
    """Đường dẫn CHITUBOX.exe: chỗ đã lưu nếu còn, nếu không thì nơi cài mặc định; rỗng nếu không thấy."""
    if saved and os.path.isfile(saved):
        return saved
    for pattern in CHITUBOX_GLOBS:
        found = sorted(glob.glob(pattern))
        if found:
            return found[0]
    return ""


# Chạy trong cửa sổ Blender mới: bỏ các mẫu có sẵn, nạp file STL ở sau "--" rồi phóng vừa khung nhìn
VIEWER_SCRIPT = """
import bpy, sys
for o in [o for o in bpy.data.objects if o.type == 'MESH']:
    bpy.data.objects.remove(o)
bpy.ops.wm.stl_import(filepath=sys.argv[sys.argv.index('--') + 1])
def frame():
    for window in bpy.context.window_manager.windows:
        for area in window.screen.areas:
            if area.type == 'VIEW_3D':
                region = [r for r in area.regions if r.type == 'WINDOW'][0]
                with bpy.context.temp_override(window=window, area=area, region=region):
                    bpy.ops.view3d.view_all()
bpy.app.timers.register(frame, first_interval=0.5)
"""


def merged_outputs(groups, since):
    """File gộp được ghi trong lần chạy này (bỏ nhóm không gộp được và file cũ của lần trước)."""
    return [
        g["out_path"] for g in groups
        if not g.get("error") and os.path.isfile(g["out_path"]) and os.path.getmtime(g["out_path"]) >= since
    ]


class DentalBatchApp:
    def __init__(self, root):
        self.root = root
        self.root.title(f"Dental STL Batch Processor {APP_VERSION} (Blender 5.2)")
        self.root.geometry(f"860x{min(910, self.root.winfo_screenheight() - 100)}")
        self.root.minsize(760, 740)

        self.input_dirs = []
        self.output_var = tk.StringVar()
        self.blender_var = tk.StringVar(value=self._detect_blender())
        self.open_sculpt_var = tk.BooleanVar(value=True)
        self.run_headless_var = tk.BooleanVar(value=False)
        self.reuse_blender_var = tk.BooleanVar(value=True)

        self.param_vars = {
            key: tk.StringVar(value=val) for key, val in DEFAULT_PARAMS.items()
        }

        self.merge_enabled_var = tk.BooleanVar(value=True)
        self.merge_vars = {key: tk.StringVar(value=val) for key, val in DEFAULT_MERGE.items()}
        # Mặc định tắt: rãnh có thể hằn lên mép khay nên cần in thử trước
        self.trimline_enabled_var = tk.BooleanVar(value=False)
        self.trimline_depth_var = tk.StringVar(value="0.2")
        self.finished_outputs = []
        self.open_chitubox_var = tk.BooleanVar(value=True)
        self.chitubox_var = tk.StringVar()
        self.run_started = 0.0
        self.run_groups = []
        self.last_merged = []
        self.check_enabled_var = tk.BooleanVar(value=True)
        self.check_vars = {key: tk.StringVar(value=val) for key, val in DEFAULT_CHECK.items()}

        self.presets = {
            PRESET_DEFAULT_KEY: dict(DEFAULT_PARAMS),
        }
        self.selected_preset_var = tk.StringVar(value=PRESET_DEFAULT_KEY)

        self.worker_proc = None
        self.progress_file = None
        self.last_msg = ""
        self.is_running = False
        self.stop_requested = False
        self.completion_notified = False
        self.final_result = None

        self._load_saved_config()
        self._apply_modern_style()
        self._build_ui()
        self._refresh_preset_combo()
        self._sync_ui_states()

    def _apply_modern_style(self):
        style = ttk.Style(self.root)
        for theme in ("vista", "clam", "default"):
            if theme in style.theme_names():
                style.theme_use(theme)
                break

        self.root.configure(bg="#F3F5F8")
        style.configure(".", font=("Segoe UI", 9))
        style.configure("TFrame", background="#F3F5F8")
        style.configure("Card.TFrame", background="#FFFFFF")
        style.configure("TLabel", background="#F3F5F8", foreground="#1F2937")
        style.configure("TLabelframe", background="#FFFFFF", foreground="#111827", bordercolor="#D1D5DB", relief="solid", borderwidth=1)
        style.configure("TLabelframe.Label", background="#FFFFFF", foreground="#0F4C81", font=("Segoe UI", 9, "bold"))
        style.configure("TCheckbutton", background="#FFFFFF", foreground="#1F2937")
        style.configure("TButton", padding=(10, 4), font=("Segoe UI", 9))
        style.configure("Accent.TButton", padding=(12, 5), font=("Segoe UI", 9, "bold"))
        style.configure("Modern.Horizontal.TProgressbar", troughcolor="#E5E7EB", background="#16A34A", thickness=14)

    def _config_file_path(self):
        # Không lưu cạnh file .exe: Program Files không cho ghi nếu thiếu quyền Admin.
        base_dir = os.environ.get("APPDATA") or os.path.expanduser("~")
        return os.path.join(base_dir, "Dental STL Batch Processor", "dental_batch_config.json")

    def _sanitize_param_dict(self, raw_dict):
        cleaned = dict(DEFAULT_PARAMS)
        if isinstance(raw_dict, dict):
            for k in DEFAULT_PARAMS:
                if k in raw_dict and str(raw_dict[k]).strip() != "":
                    cleaned[k] = str(raw_dict[k]).strip()
        return cleaned

    def _load_saved_config(self):
        cfg_path = self._config_file_path()
        if not os.path.isfile(cfg_path):
            return
        try:
            with open(cfg_path, "r", encoding="utf-8") as f:
                cfg = json.load(f)

            # "input_dir" là cấu hình của bản cũ, chỉ có một thư mục
            self.set_input_dirs(cfg.get("input_dirs") or [cfg.get("input_dir")])
            if cfg.get("output_dir"):
                self.output_var.set(cfg["output_dir"])
            if cfg.get("blender_exe"):
                self.blender_var.set(cfg["blender_exe"])
            if "open_sculpt" in cfg:
                self.open_sculpt_var.set(bool(cfg["open_sculpt"]))
            if "run_headless" in cfg:
                self.run_headless_var.set(bool(cfg["run_headless"]))
            if "reuse_blender" in cfg:
                self.reuse_blender_var.set(bool(cfg["reuse_blender"]))

            self.presets = {
                PRESET_DEFAULT_KEY: dict(DEFAULT_PARAMS),
            }
            self.merge_enabled_var.set(bool(cfg.get("merge_enabled", True)))
            for key, var in self.merge_vars.items():
                var.set(str(cfg.get("merge", {}).get(key) or DEFAULT_MERGE[key]))
            self.check_enabled_var.set(bool(cfg.get("check_enabled", True)))
            self.open_chitubox_var.set(bool(cfg.get("open_chitubox", True)))
            self.trimline_enabled_var.set(bool(cfg.get("trimline_enabled", False)))
            self.trimline_depth_var.set(str(cfg.get("trimline_depth") or "0.2"))
            self.chitubox_var.set(str(cfg.get("chitubox_exe", "")))
            for key, var in self.check_vars.items():
                var.set(str(cfg.get("check", {}).get(key) or DEFAULT_CHECK[key]))

            saved_presets = cfg.get("presets", {})
            if isinstance(saved_presets, dict):
                for p_name, p_vals in saved_presets.items():
                    if p_name and p_name != PRESET_DEFAULT_KEY:
                        self.presets[p_name] = self._sanitize_param_dict(p_vals)

            active_preset = cfg.get("active_preset")
            if active_preset in self.presets:
                self.selected_preset_var.set(active_preset)

            saved_params = cfg.get("params", {})
            for key, var in self.param_vars.items():
                if key in saved_params and str(saved_params[key]).strip() != "":
                    var.set(str(saved_params[key]))
        except Exception:
            pass

    def _save_config(self):
        cfg_path = self._config_file_path()
        cfg = {
            "input_dirs": self.input_dirs,
            "output_dir": self.output_var.get().strip(),
            "blender_exe": self.blender_var.get().strip(),
            "open_sculpt": self.open_sculpt_var.get(),
            "run_headless": self.run_headless_var.get(),
            "reuse_blender": self.reuse_blender_var.get(),
            "active_preset": self.selected_preset_var.get(),
            "params": {k: v.get().strip() for k, v in self.param_vars.items()},
            "presets": self.presets,
            "merge_enabled": self.merge_enabled_var.get(),
            "merge": {k: v.get().strip() for k, v in self.merge_vars.items()},
            "check_enabled": self.check_enabled_var.get(),
            "open_chitubox": self.open_chitubox_var.get(),
            "trimline_enabled": self.trimline_enabled_var.get(),
            "trimline_depth": self.trimline_depth_var.get().strip(),
            "chitubox_exe": self.chitubox_var.get().strip(),
            "check": {k: v.get().strip() for k, v in self.check_vars.items()},
        }
        try:
            os.makedirs(os.path.dirname(cfg_path), exist_ok=True)
            with open(cfg_path, "w", encoding="utf-8") as f:
                json.dump(cfg, f, indent=2, ensure_ascii=False)
            return True
        except OSError as exc:
            self.append_log(f"[Lỗi] Không lưu được cấu hình: {exc}")
            return False

    def _refresh_preset_combo(self):
        if PRESET_DEFAULT_KEY not in self.presets:
            self.presets = {PRESET_DEFAULT_KEY: dict(DEFAULT_PARAMS), **self.presets}
        names = list(self.presets.keys())
        if hasattr(self, "cmb_preset"):
            self.cmb_preset["values"] = names
            if self.selected_preset_var.get() not in names:
                self.selected_preset_var.set(PRESET_DEFAULT_KEY)
        self._update_delete_preset_btn_state()

    def _update_delete_preset_btn_state(self):
        if not hasattr(self, "btn_delete_preset"):
            return
        chosen = self.selected_preset_var.get().strip()
        if not chosen or chosen == PRESET_DEFAULT_KEY or chosen not in self.presets:
            self.btn_delete_preset.configure(state="disabled")
        else:
            self.btn_delete_preset.configure(state="normal")

    def _detect_blender(self):
        if os.path.isfile(DEFAULT_BLENDER_EXE):
            return DEFAULT_BLENDER_EXE
        found = shutil.which("blender")
        return found if found else DEFAULT_BLENDER_EXE

    def _is_blender_gui_running(self):
        if os.name != "nt":
            return False
        try:
            creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            out = subprocess.check_output(
                ["tasklist", "/FI", "IMAGENAME eq blender.exe", "/FO", "CSV", "/NH"],
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=creation_flags,
            )
            return "blender.exe" in out.lower()
        except Exception:
            return False

    def _sync_ui_states(self):
        if not hasattr(self, "chk_open_sculpt") or not hasattr(self, "chk_reuse_blender"):
            return
        if self.run_headless_var.get():
            self.chk_open_sculpt.state(["disabled"])
            self.chk_reuse_blender.state(["disabled"])
        else:
            self.chk_open_sculpt.state(["!disabled"])
            self.chk_reuse_blender.state(["!disabled"])

    def set_input_dirs(self, folders):
        self.input_dirs = []
        self.add_input_dirs(folders)

    def add_input_dirs(self, folders):
        known = {os.path.normcase(d) for d in self.input_dirs}
        for folder in folders:
            if not folder:
                continue
            folder = os.path.normpath(folder)
            if os.path.normcase(folder) not in known:
                known.add(os.path.normcase(folder))
                self.input_dirs.append(folder)
        self._refresh_input_list()

    def remove_selected_inputs(self):
        selected = set(self.lst_input.curselection())
        self.input_dirs = [d for i, d in enumerate(self.input_dirs) if i not in selected]
        self._refresh_input_list()

    def _refresh_input_list(self):
        if hasattr(self, "lst_input"):
            self.lst_input.delete(0, "end")
            self.lst_input.insert("end", *self.input_dirs)

    def _validate_and_collect_params(self):
        specs = [
            ("DISTAL_MARGIN_MM", "Viền lợi cắt (mm)", float, 0.0, 20.0),
            ("VOXEL_SIZE_MM", "Độ mịn Voxel (mm)", float, 0.01, 2.0),
            ("SMOOTH_REPEAT", "Mịn toàn hàm (lần)", int, 0, 100),
            ("GUM_SMOOTH_REPEAT", "Mịn vùng lợi/đế (lần)", int, 0, 200),
            ("TARGET_TRIANGLES", "Số tam giác tối đa", int, 10000, 5000000),
            ("ENGRAVE_DEPTH_MM", "Độ sâu khắc (mm)", float, 0.05, 5.0),
            ("TEXT_SIZE_MM", "Cỡ chữ (mm)", float, 1.0, 25.0),
        ]
        parsed = self._parse_numbers(self.param_vars, specs)
        return None if parsed is None else {key: str(val) for key, val in parsed.items()}

    def _collect_trimline_settings(self):
        """Trả về {} nếu không khắc đường cắt khay, None nếu độ sâu không hợp lệ."""
        if not self.trimline_enabled_var.get():
            return {}
        parsed = self._parse_numbers(
            {"DEPTH": self.trimline_depth_var}, [("DEPTH", "Độ sâu đường cắt khay (mm)", float, 0.05, 0.5)]
        )
        return None if parsed is None else {"TRIMLINE_DEPTH_MM": str(parsed["DEPTH"])}

    def _collect_merge_options(self):
        """Trả về {} nếu không gộp, None nếu có giá trị không hợp lệ."""
        if not self.merge_enabled_var.get():
            return {}
        return self._parse_numbers(self.merge_vars, [
            ("STEPS", "Số step mỗi file gộp", int, 1, 20),
            ("ANGLE_DEG", "Góc nghiêng (độ)", float, 0.0, 60.0),
            ("LIFT_MM", "Nâng mẫu (mm)", float, 0.0, 30.0),
            ("PLATE_W_MM", "Khổ in, chiều rộng (mm)", float, 50.0, 1000.0),
            ("PLATE_D_MM", "Khổ in, chiều sâu (mm)", float, 50.0, 1000.0),
        ])

    def _collect_check_options(self):
        """Trả về {} nếu không đo độ lệch, None nếu có giá trị không hợp lệ."""
        if not self.check_enabled_var.get():
            return {}
        options = self._parse_numbers(self.check_vars, [
            ("GOOD_MM", "Độ lệch cần kiểm tra (mm)", float, 0.01, 5.0),
            ("GOOD_PCT", "Tỷ lệ điểm cần kiểm tra (%)", float, 0.0, 100.0),
            ("BAD_MM", "Độ lệch không đạt (mm)", float, 0.01, 5.0),
            ("BAD_PCT", "Tỷ lệ điểm không đạt (%)", float, 0.0, 100.0),
        ])
        if options and options["BAD_MM"] < options["GOOD_MM"]:
            messagebox.showerror(
                "Ngưỡng không hợp lệ", "Độ lệch 'Không đạt' phải lớn hơn hoặc bằng độ lệch 'Cần kiểm tra'.",
                parent=self.root
            )
            return None
        return options

    def _parse_numbers(self, variables, specs):
        parsed = {}
        for key, label, caster, min_v, max_v in specs:
            raw = variables[key].get().strip()
            try:
                val = caster(raw)
            except ValueError:
                messagebox.showerror("Giá trị không hợp lệ", f"Thông số '{label}' phải là số hợp lệ.", parent=self.root)
                return None
            if not (min_v <= val <= max_v):
                messagebox.showerror(
                    "Ngoài khoảng cho phép",
                    f"Thông số '{label}' nên nằm trong khoảng {min_v} đến {max_v}.",
                    parent=self.root
                )
                return None
            parsed[key] = val
        return parsed

    def save_preset(self):
        parsed = self._validate_and_collect_params()
        if parsed is None:
            return

        current_choice = self.selected_preset_var.get().strip()
        default_name = current_choice if (current_choice and current_choice != PRESET_DEFAULT_KEY) else "Phương án 2"

        preset_name = simpledialog.askstring(
            "Lưu phương án",
            "Nhập tên phương án muốn lưu (ghi đè nếu trùng tên):",
            initialvalue=default_name,
            parent=self.root
        )
        if preset_name is None:
            return

        preset_name = preset_name.strip()
        if not preset_name:
            messagebox.showwarning("Tên không hợp lệ", "Tên phương án không được để trống.", parent=self.root)
            return
        if preset_name == PRESET_DEFAULT_KEY:
            messagebox.showwarning("Không thể ghi đè", f"Không thể ghi đè lên phương án '{PRESET_DEFAULT_KEY}'. Vui lòng đặt tên khác.", parent=self.root)
            return

        self.presets[preset_name] = parsed
        self.selected_preset_var.set(preset_name)
        self._refresh_preset_combo()
        if not self._save_config():
            messagebox.showerror(
                "Không lưu được",
                f"Phương án '{preset_name}' chỉ dùng được đến khi đóng ứng dụng vì không ghi được file:\n"
                f"{self._config_file_path()}",
                parent=self.root
            )
            return
        self.append_log(f"Đã lưu phương án '{preset_name}'.")
        messagebox.showinfo("Đã lưu phương án", f"Đã lưu thông số hiện tại vào phương án '{preset_name}'.", parent=self.root)

    def delete_selected_preset(self):
        chosen = self.selected_preset_var.get().strip()
        if not chosen or chosen == PRESET_DEFAULT_KEY:
            messagebox.showinfo("Không thể xóa", f"Phương án '{PRESET_DEFAULT_KEY}' là phương án gốc nên không thể xóa.", parent=self.root)
            return
        if chosen not in self.presets:
            return

        confirm = messagebox.askyesno(
            "Xác nhận xóa phương án",
            f"Bạn có chắc chắn muốn xóa phương án '{chosen}' không?",
            parent=self.root
        )
        if not confirm:
            return

        del self.presets[chosen]
        self.selected_preset_var.set(PRESET_DEFAULT_KEY)
        values = self.presets[PRESET_DEFAULT_KEY]
        for key, var in self.param_vars.items():
            var.set(values.get(key, DEFAULT_PARAMS[key]))

        self._refresh_preset_combo()
        self._save_config()
        self.append_log(f"Đã xóa phương án '{chosen}' và chuyển về '{PRESET_DEFAULT_KEY}'.")

    def apply_selected_preset(self, event=None):
        chosen = self.selected_preset_var.get().strip()
        if chosen not in self.presets:
            chosen = PRESET_DEFAULT_KEY
            self.selected_preset_var.set(chosen)

        values = self.presets[chosen]
        for key, var in self.param_vars.items():
            var.set(values.get(key, DEFAULT_PARAMS[key]))

        self._update_delete_preset_btn_state()
        self._save_config()
        self.append_log(f"Đã áp dụng phương án: '{chosen}'.")

    def _build_ui(self):
        pad = {"padx": 10, "pady": 4}

        frm_paths = ttk.LabelFrame(self.root, text="1. Chọn thư mục & Blender 5.2", padding=(4, 4))
        frm_paths.pack(fill="x", padx=12, pady=(10, 5))
        frm_paths.columnconfigure(1, weight=1)

        ttk.Label(frm_paths, text="Thư mục đầu vào:", background="#FFFFFF").grid(row=0, column=0, sticky="nw", **pad)
        frm_input = ttk.Frame(frm_paths)
        frm_input.grid(row=0, column=1, sticky="nsew", padx=4, pady=4)
        self.lst_input = tk.Listbox(
            frm_input, height=5, selectmode="extended", exportselection=False,
            font=("Segoe UI", 9), relief="solid", borderwidth=1
        )
        scr_input = ttk.Scrollbar(frm_input, orient="vertical", command=self.lst_input.yview)
        self.lst_input.configure(yscrollcommand=scr_input.set)
        self.lst_input.pack(side="left", fill="both", expand=True)
        scr_input.pack(side="right", fill="y")
        self.lst_input.bind("<Delete>", lambda _event: self.remove_selected_inputs())
        self._refresh_input_list()

        frm_input_btns = ttk.Frame(frm_paths)
        frm_input_btns.grid(row=0, column=2, sticky="n", padx=(4, 10), pady=4)
        ttk.Button(frm_input_btns, text="Chọn nhiều ca...", command=self.browse_multiple_inputs).pack(fill="x")
        ttk.Button(frm_input_btns, text="Thêm thư mục...", command=self.browse_input).pack(fill="x", pady=3)
        ttk.Button(frm_input_btns, text="Bỏ mục đã chọn", command=self.remove_selected_inputs).pack(fill="x")

        ttk.Label(frm_paths, text="Thư mục đầu ra:", background="#FFFFFF").grid(row=1, column=0, sticky="w", **pad)
        ttk.Entry(frm_paths, textvariable=self.output_var).grid(row=1, column=1, sticky="ew", padx=4, pady=4)
        ttk.Button(frm_paths, text="Chọn...", command=self.browse_output).grid(row=1, column=2, padx=(4, 10), pady=4)

        ttk.Label(frm_paths, text="Blender 5.2 (.exe):", background="#FFFFFF").grid(row=2, column=0, sticky="w", **pad)
        ttk.Entry(frm_paths, textvariable=self.blender_var).grid(row=2, column=1, sticky="ew", padx=4, pady=4)
        ttk.Button(frm_paths, text="Tìm...", command=self.browse_blender).grid(row=2, column=2, padx=(4, 10), pady=4)

        opt_row_1 = ttk.Frame(frm_paths)
        opt_row_1.configure(style="TFrame")
        opt_row_1.grid(row=3, column=0, columnspan=3, sticky="w", padx=10, pady=(2, 2))
        self.chk_run_headless = ttk.Checkbutton(
            opt_row_1,
            text="Chạy ngầm (không mở giao diện Blender)",
            variable=self.run_headless_var,
            command=self._sync_ui_states,
        )
        self.chk_run_headless.pack(side="left")

        self.chk_reuse_blender = ttk.Checkbutton(
            opt_row_1,
            text="Không mở thêm cửa sổ Blender nếu đã có",
            variable=self.reuse_blender_var,
        )
        self.chk_reuse_blender.pack(side="left", padx=(18, 0))

        opt_row_2 = ttk.Frame(frm_paths)
        opt_row_2.configure(style="TFrame")
        opt_row_2.grid(row=4, column=0, columnspan=3, sticky="w", padx=10, pady=(2, 6))
        self.chk_open_sculpt = ttk.Checkbutton(
            opt_row_2,
            text="Mở giao diện Sculpting & gắn script vào Text Editor sau khi hoàn tất",
            variable=self.open_sculpt_var,
        )
        self.chk_open_sculpt.pack(side="left")

        frm_params = ttk.LabelFrame(self.root, text="2. Điều chỉnh thông số & quản lý phương án", padding=(4, 4))
        frm_params.pack(fill="x", padx=12, pady=5)
        for col in (1, 3):
            frm_params.columnconfigure(col, weight=1)

        fields = [
            ("DISTAL_MARGIN_MM", "Viền lợi cắt (mm):", 0, 0),
            ("VOXEL_SIZE_MM", "Độ mịn Voxel (mm):", 0, 2),
            ("SMOOTH_REPEAT", "Mịn toàn hàm (lần):", 1, 0),
            ("GUM_SMOOTH_REPEAT", "Mịn lợi/đế (lần):", 1, 2),
            ("TARGET_TRIANGLES", "Số tam giác tối đa:", 2, 0),
            ("ENGRAVE_DEPTH_MM", "Độ sâu khắc (mm):", 2, 2),
            ("TEXT_SIZE_MM", "Cỡ chữ (mm):", 3, 0),
        ]
        for key, label, r, c in fields:
            ttk.Label(frm_params, text=label, background="#FFFFFF").grid(row=r, column=c, sticky="w", padx=(10, 4), pady=3)
            ttk.Entry(frm_params, textvariable=self.param_vars[key], width=14).grid(
                row=r, column=c + 1, sticky="ew", padx=(0, 10), pady=3
            )

        frm_preset_bar = ttk.Frame(frm_params)
        frm_preset_bar.grid(row=3, column=2, columnspan=2, sticky="e", padx=10, pady=3)

        frm_trimline = ttk.Frame(frm_params, style="Card.TFrame")
        frm_trimline.grid(row=4, column=0, columnspan=4, sticky="w", padx=6, pady=3)
        ttk.Checkbutton(
            frm_trimline, text="Khắc đường cắt khay lên mẫu để cắt tay theo (cần file Trimline), sâu",
            variable=self.trimline_enabled_var,
        ).pack(side="left")
        ttk.Entry(frm_trimline, textvariable=self.trimline_depth_var, width=5).pack(side="left", padx=4)
        ttk.Label(frm_trimline, text="mm", background="#FFFFFF").pack(side="left")

        ttk.Label(frm_preset_bar, text="Phương án:", background="#FFFFFF").pack(side="left", padx=(0, 4))
        self.cmb_preset = ttk.Combobox(
            frm_preset_bar,
            textvariable=self.selected_preset_var,
            values=list(self.presets.keys()),
            state="readonly",
            width=14
        )
        self.cmb_preset.pack(side="left", padx=(0, 4))
        self.cmb_preset.bind("<<ComboboxSelected>>", self.apply_selected_preset)

        ttk.Button(frm_preset_bar, text="Áp dụng", command=self.apply_selected_preset).pack(side="left", padx=(0, 4))
        ttk.Button(frm_preset_bar, text="Lưu phương án", command=self.save_preset).pack(side="left", padx=(0, 4))
        self.btn_delete_preset = ttk.Button(frm_preset_bar, text="Xóa", command=self.delete_selected_preset, state="disabled")
        self.btn_delete_preset.pack(side="left")

        frm_merge = ttk.LabelFrame(self.root, text="3. Gộp file để in (Chitubox)", padding=(4, 4))
        frm_merge.pack(fill="x", padx=12, pady=5)

        def add_entry(frame, variable, before, after, width):
            ttk.Label(frame, text=before, background="#FFFFFF").pack(side="left", padx=(0, 4), pady=4)
            ttk.Entry(frame, textvariable=variable, width=width).pack(side="left", pady=4)
            ttk.Label(frame, text=after, background="#FFFFFF").pack(side="left", padx=(4, 14), pady=4)

        row = ttk.Frame(frm_merge, style="Card.TFrame")
        row.pack(fill="x")
        ttk.Checkbutton(row, text="Gộp mỗi", variable=self.merge_enabled_var).pack(side="left", padx=(10, 0))
        add_entry(row, self.merge_vars["STEPS"], "", "step thành 1 file", 4)
        add_entry(row, self.merge_vars["ANGLE_DEG"], "Góc nghiêng:", "độ (0 = nằm phẳng)", 5)
        add_entry(row, self.merge_vars["LIFT_MM"], "Nâng:", "mm", 5)
        add_entry(row, self.merge_vars["PLATE_W_MM"], "Khổ in:", "x", 7)
        add_entry(row, self.merge_vars["PLATE_D_MM"], "", "mm", 7)
        ttk.Checkbutton(
            frm_merge, text="Mở file gộp trong Chitubox khi xong (không mở nếu có file cần kiểm tra)",
            variable=self.open_chitubox_var,
        ).pack(anchor="w", padx=(10, 0), pady=(0, 2))

        frm_check = ttk.LabelFrame(self.root, text="4. Đo độ lệch so với file gốc (phần khay ôm)", padding=(4, 4))
        frm_check.pack(fill="x", padx=12, pady=5)
        ttk.Checkbutton(frm_check, text="Đo từng file", variable=self.check_enabled_var).pack(side="left", padx=(10, 14))
        add_entry(frm_check, self.check_vars["GOOD_PCT"], "Cần kiểm tra: hơn", "% điểm lệch quá", 4)
        add_entry(frm_check, self.check_vars["GOOD_MM"], "", "mm", 5)
        add_entry(frm_check, self.check_vars["BAD_PCT"], "Không đạt: hơn", "% điểm lệch quá", 4)
        add_entry(frm_check, self.check_vars["BAD_MM"], "", "mm", 5)

        frm_ctrl = ttk.Frame(self.root)
        frm_ctrl.pack(fill="x", padx=12, pady=4)

        self.btn_start = ttk.Button(frm_ctrl, text="Bắt đầu xử lý", style="Accent.TButton", command=self.start_processing)
        self.btn_start.pack(side="left")

        self.btn_stop = ttk.Button(frm_ctrl, text="Dừng", command=self.stop_processing, state="disabled")
        self.btn_stop.pack(side="left", padx=(6, 0))

        self.btn_open_out = ttk.Button(frm_ctrl, text="Mở thư mục đầu ra", command=self.open_output_folder)
        self.btn_open_out.pack(side="left", padx=(6, 0))

        self.btn_view = ttk.Button(frm_ctrl, text="Xem mẫu đã xong...", command=self.view_finished_model)
        self.btn_view.pack(side="left", padx=(6, 0))

        self.btn_chitubox = ttk.Button(frm_ctrl, text="Mở trong Chitubox...", command=self.choose_for_chitubox)
        self.btn_chitubox.pack(side="left", padx=(6, 0))

        self.lbl_status = ttk.Label(frm_ctrl, text="Tiến độ: 0/0 (0%)")
        self.lbl_status.pack(side="left", padx=12)

        frm_prog = ttk.LabelFrame(self.root, text="5. Tiến độ xử lý", padding=(4, 4))
        frm_prog.pack(fill="both", expand=True, padx=12, pady=(2, 10))

        self.progressbar = ttk.Progressbar(
            frm_prog,
            style="Modern.Horizontal.TProgressbar",
            orient="horizontal",
            mode="determinate"
        )
        self.progressbar.pack(fill="x", padx=10, pady=(8, 6))

        self.txt_log = tk.Text(
            frm_prog,
            height=9,
            state="disabled",
            wrap="word",
            font=("Consolas", 9),
            bg="#FFFFFF",
            fg="#111827",
            relief="solid",
            borderwidth=1
        )
        scrollbar = ttk.Scrollbar(frm_prog, orient="vertical", command=self.txt_log.yview)
        self.txt_log.configure(yscrollcommand=scrollbar.set)
        self.txt_log.pack(side="left", fill="both", expand=True, padx=(10, 0), pady=(0, 8))
        scrollbar.pack(side="right", fill="y", padx=(0, 10), pady=(0, 8))

    def append_log(self, text):
        self.txt_log.configure(state="normal")
        self.txt_log.insert("end", text + "\n")
        self.txt_log.see("end")
        self.txt_log.configure(state="disabled")

    def open_output_folder(self):
        out_dir = self.output_var.get().strip()
        if out_dir and os.path.isdir(out_dir):
            os.startfile(out_dir)
        else:
            messagebox.showinfo("Chưa có thư mục", "Thư mục đầu ra chưa tồn tại.", parent=self.root)

    def open_in_chitubox(self, path):
        exe = find_chitubox(self.chitubox_var.get().strip())
        if not exe:
            exe = filedialog.askopenfilename(
                title="Chọn CHITUBOX.exe", filetypes=[("Chitubox", "*.exe")], parent=self.root
            )
            if not exe:
                return False
        if exe != self.chitubox_var.get().strip():
            self.chitubox_var.set(exe)
            self._save_config()
        try:
            subprocess.Popen([exe, os.path.normpath(path)])
        except OSError as exc:
            self.append_log(f"[Lỗi] Không mở được Chitubox: {exc}")
            return False
        self.append_log(f"Đã mở trong Chitubox: {path}")
        return True

    def view_finished_model(self):
        """Mở một mẫu đã xử lý trong cửa sổ Blender riêng, kể cả khi lô vẫn đang chạy."""
        if self.finished_outputs:
            start = os.path.dirname(self.finished_outputs[-1])
        else:
            start = self.output_var.get().strip()
        path = filedialog.askopenfilename(
            title="Chọn mẫu đã xong để xem", initialdir=start or None,
            filetypes=[("STL", "*.stl")], parent=self.root,
        )
        if not path:
            return
        blender = self.blender_var.get().strip()
        try:
            subprocess.Popen([blender, "--python-expr", VIEWER_SCRIPT, "--", os.path.normpath(path)])
        except OSError as exc:
            messagebox.showerror("Không mở được Blender", str(exc), parent=self.root)
            return
        self.append_log(f"Đang mở để xem: {path}")

    def choose_for_chitubox(self):
        start = os.path.dirname(self.last_merged[0]) if self.last_merged else self.output_var.get().strip()
        path = filedialog.askopenfilename(
            title="Chọn file gộp để mở trong Chitubox", initialdir=start or None,
            filetypes=[("STL", "*.stl")], parent=self.root,
        )
        if path:
            self.open_in_chitubox(path)

    def _open_merged_in_chitubox(self, problems):
        self.last_merged = merged_outputs(self.run_groups, self.run_started)
        if not (self.open_chitubox_var.get() and self.last_merged):
            return
        if problems:
            self.append_log("Có file cần kiểm tra nên chưa tự mở Chitubox. Xem lại rồi bấm \"Mở trong Chitubox...\".")
            return
        self.open_in_chitubox(self.last_merged[0])
        rest = self.last_merged[1:]
        if rest:
            self.append_log(f"Còn {len(rest)} file gộp khác, bấm \"Mở trong Chitubox...\" để mở tiếp:")
            for path in rest:
                self.append_log(f"- {path}")

    def stop_processing(self):
        if not self.is_running or not self.worker_proc:
            return
        self.stop_requested = True
        self.btn_stop.configure(state="disabled")
        self.lbl_status.configure(text="Đang dừng tiến trình...")
        self.append_log("Đang yêu cầu dừng tiến trình Blender...")
        try:
            self.worker_proc.terminate()
        except Exception:
            pass

    def browse_input(self):
        folder = filedialog.askdirectory(title="Chọn thư mục đầu vào để thêm", parent=self.root)
        if folder:
            self.add_input_dirs([folder])
            if not self.output_var.get():
                self.output_var.set(os.path.join(os.path.dirname(folder), os.path.basename(folder) + "_Output"))

    def browse_multiple_inputs(self):
        parent_dir = filedialog.askdirectory(
            title="Chọn thư mục mẹ chứa các ca (ví dụ STL_Input)",
            initialdir=os.path.dirname(self.input_dirs[-1]) if self.input_dirs else None,
            parent=self.root
        )
        if not parent_dir:
            return
        try:
            names = sorted((e.name for e in os.scandir(parent_dir) if e.is_dir()), key=str.lower)
        except OSError as exc:
            messagebox.showerror("Không đọc được thư mục", str(exc), parent=self.root)
            return
        if not names:
            messagebox.showinfo("Không có thư mục con", f"Không có thư mục ca nào trong:\n{parent_dir}", parent=self.root)
            return
        chosen = self._ask_case_names(parent_dir, names)
        self.add_input_dirs([os.path.join(parent_dir, name) for name in chosen])

    def _ask_case_names(self, parent_dir, names):
        """Hộp thoại bấm chọn nhiều ca; trả về danh sách tên đã chọn."""
        chosen = []
        dlg = tk.Toplevel(self.root, bg="#F3F5F8")
        dlg.title("Chọn các ca cần xử lý")
        dlg.geometry(f"520x420+{self.root.winfo_rootx() + 120}+{self.root.winfo_rooty() + 60}")
        dlg.transient(self.root)

        ttk.Label(dlg, text=f"Bấm vào từng ca để chọn hoặc bỏ chọn:\n{os.path.normpath(parent_dir)}").pack(
            anchor="w", padx=12, pady=(10, 4)
        )

        def accept():
            chosen.extend(names[i] for i in lst.curselection())
            dlg.destroy()

        frm_btns = ttk.Frame(dlg)
        frm_btns.pack(side="bottom", fill="x", padx=12, pady=10)
        ttk.Button(frm_btns, text="Chọn tất cả", command=lambda: lst.selection_set(0, "end")).pack(side="left")
        ttk.Button(frm_btns, text="Hủy", command=dlg.destroy).pack(side="right")
        ttk.Button(frm_btns, text="Thêm các ca đã chọn", style="Accent.TButton", command=accept).pack(
            side="right", padx=(0, 6)
        )

        frm_list = ttk.Frame(dlg)
        frm_list.pack(fill="both", expand=True, padx=12)
        lst = tk.Listbox(
            frm_list, selectmode="multiple", exportselection=False,
            font=("Segoe UI", 10), relief="solid", borderwidth=1
        )
        scr = ttk.Scrollbar(frm_list, orient="vertical", command=lst.yview)
        lst.configure(yscrollcommand=scr.set)
        lst.pack(side="left", fill="both", expand=True)
        scr.pack(side="right", fill="y")
        lst.insert("end", *names)

        dlg.grab_set()
        self.root.wait_window(dlg)
        return chosen

    def browse_output(self):
        folder = filedialog.askdirectory(title="Chọn thư mục lưu kết quả")
        if folder:
            self.output_var.set(folder)

    def browse_blender(self):
        exe_path = filedialog.askopenfilename(
            title="Chọn file blender.exe (Blender 5.2)",
            filetypes=[("Blender Executable", "blender.exe"), ("Executable", "*.exe")]
        )
        if exe_path:
            self.blender_var.set(exe_path)

    def _get_worker_script_path(self):
        if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
            return os.path.join(sys._MEIPASS, "blender_worker.py")
        base_dir = os.path.dirname(os.path.abspath(__file__))
        return os.path.join(base_dir, "blender_worker.py")

    def _notify_completed_once(self):
        if self.completion_notified:
            return
        self.completion_notified = True
        self.is_running = False
        self.btn_start.configure(state="normal")
        self.btn_stop.configure(state="disabled")

        problems = self.final_result.get("problems", [])
        if problems:
            total = self.final_result.get("total", 0)
            lines = [f"- {p['file']}: {p['reason']}" for p in problems]
            self.append_log(f"=== ĐÃ CHẠY HẾT, {len(problems)}/{total} FILE CÓ VẤN ĐỀ ===")
            for line in lines:
                self.append_log(line)
            shown = lines[:10]
            if len(lines) > len(shown):
                shown.append(f"... và {len(lines) - len(shown)} file khác (xem khung log).")
            message = f"Có {len(problems)}/{total} file bị lỗi hoặc cần kiểm tra lại:\n\n" + "\n".join(shown)
        else:
            self.append_log("=== HOÀN TẤT TOÀN BỘ ===")

        self.root.lift()
        self.root.attributes("-topmost", True)
        if problems:
            messagebox.showwarning("Có file cần kiểm tra", message, parent=self.root)
        else:
            messagebox.showinfo("Hoàn thành", "Đã xử lý xong toàn bộ file STL!", parent=self.root)
        self.root.attributes("-topmost", False)
        self._open_merged_in_chitubox(problems)

    def _is_same_or_inside(self, path, parent):
        path, parent = (os.path.normcase(os.path.realpath(p)) for p in (path, parent))
        try:
            return os.path.commonpath([path, parent]) == parent
        except ValueError:  # khác ổ đĩa
            return False

    def _confirm_preview(self, tasks, done, out_dir, groups=(), check=False):
        """Bảng xem trước nơi xuất và chữ sẽ khắc.

        Trả về None nếu hủy, True nếu chạy và bỏ qua file đã xong, False nếu làm lại tất cả.
        """
        rows = []
        for in_path, out_path, filename, case_code, jaw_label, _base in tasks:
            warning = ", ".join(label_warnings(filename, case_code))
            rows.append((in_path, out_path, (os.path.relpath(out_path, out_dir), case_code, jaw_label, "", warning)))
        # File cần chú ý lên đầu, file đã xong xuống cuối
        rows.sort(key=lambda row: (row[1] in done, not row[2][4]))

        result = []
        skip_var = tk.BooleanVar(master=self.root, value=bool(done))
        dlg = tk.Toplevel(self.root, bg="#F3F5F8")
        dlg.title("Xem trước khi xử lý")
        dlg.geometry(f"820x500+{self.root.winfo_rootx() + 20}+{self.root.winfo_rooty() + 60}")
        dlg.minsize(640, 360)
        dlg.transient(self.root)

        lbl_warning = ttk.Label(
            dlg, foreground="#B91C1C", font=("Segoe UI", 9, "bold"), wraplength=780, justify="left"
        )
        lbl_summary = ttk.Label(dlg)
        lbl_summary.pack(anchor="w", padx=12, pady=(10, 4))
        if groups:
            names = [os.path.basename(g["out_path"]) for g in groups if not g["error"]]
            text = f"Sau đó gộp thành {len(names)} file: " + ", ".join(names[:6]) + (", ..." if len(names) > 6 else "")
            ttk.Label(dlg, text=text, wraplength=780, justify="left").pack(anchor="w", padx=12, pady=(0, 4))
            notes = [f"{os.path.basename(g['out_path'])}: {g['error']}" for g in groups if g["error"]]
            notes += [
                f"{os.path.basename(g['out_path'])}: không có {', '.join(g['missing'])}" for g in groups if g["missing"]
            ]
            if notes:
                ttk.Label(
                    dlg, text="\n".join(notes[:4] + (["..."] if len(notes) > 4 else [])),
                    foreground="#B91C1C", wraplength=780, justify="left"
                ).pack(anchor="w", padx=12, pady=(0, 4))

        def accept():
            result.append(skip_var.get())
            dlg.destroy()

        frm_btns = ttk.Frame(dlg)
        frm_btns.pack(side="bottom", fill="x", padx=12, pady=10)
        ttk.Button(frm_btns, text="Hủy", command=dlg.destroy).pack(side="right")
        btn_run = ttk.Button(frm_btns, style="Accent.TButton", command=accept)
        btn_run.pack(side="right", padx=(0, 6))
        if done:
            ttk.Checkbutton(
                frm_btns, text=f"Bỏ qua {len(done)} file đã xong (bỏ tích để làm lại, sẽ ghi đè)",
                variable=skip_var, command=lambda: refresh()
            ).pack(side="left")
        lbl_source = ttk.Label(dlg, text="Bấm vào một dòng để xem file gốc.", wraplength=780, justify="left")
        lbl_source.pack(side="bottom", anchor="w", padx=12, pady=(6, 0))

        frm_table = ttk.Frame(dlg)
        frm_table.pack(fill="both", expand=True, padx=12)
        tree = ttk.Treeview(
            frm_table, columns=("out", "left", "right", "status", "warning"), show="headings", selectmode="browse"
        )
        for col, title, width in (
            ("out", "Nơi xuất", 330), ("left", "Khắc trái", 70), ("right", "Khắc phải", 70),
            ("status", "Trạng thái", 130), ("warning", "Cần chú ý", 170)
        ):
            tree.heading(col, text=title, anchor="w")
            tree.column(col, width=width, anchor="w", stretch=col == "out")
        tree.tag_configure("warning", foreground="#B91C1C")
        tree.tag_configure("skipped", foreground="#9CA3AF")
        scr = ttk.Scrollbar(frm_table, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=scr.set)
        scr.pack(side="right", fill="y")
        tree.pack(side="left", fill="both", expand=True)

        sources = {}
        items = []
        for in_path, out_path, values in rows:
            item = tree.insert("", "end", values=values)
            sources[item] = in_path
            items.append((item, out_path, os.path.exists(out_path), values[4]))

        def refresh():
            to_run = warned = 0
            for item, out_path, exists, warning in items:
                if skip_var.get() and out_path in done:
                    status, tag = "Đã xong, bỏ qua", "skipped"
                else:
                    status, tag = ("Làm lại (ghi đè)" if exists else "Mới"), ("warning" if warning else "")
                    to_run += 1
                    warned += bool(warning)
                tree.set(item, "status", status)
                tree.item(item, tags=(tag,) if tag else ())

            lbl_summary.configure(text=f"{to_run} file sẽ được xử lý và xuất vào: {os.path.normpath(out_dir)}")
            btn_run.configure(text="Vẫn chạy" if warned else "Bắt đầu chạy", state="normal" if to_run or groups or check else "disabled")
            if warned:
                lbl_warning.configure(
                    text=f"{warned}/{to_run} file sẽ khắc chữ mặc định vì không đọc được mã (dòng màu đỏ).\n"
                         "Nên bấm Hủy, đổi tên thư mục ca cho có mã (ví dụ LX001) hoặc tên file "
                         "(ví dụ Processed_L_55) rồi chạy lại."
                )
                lbl_warning.pack(anchor="w", padx=12, pady=(10, 0), before=lbl_summary)
            else:
                lbl_warning.pack_forget()

        refresh()

        def show_source(_event):
            if tree.selection():
                lbl_source.configure(text=f"File gốc: {sources[tree.selection()[0]]}")

        tree.bind("<<TreeviewSelect>>", show_source)

        dlg.grab_set()
        self.root.wait_window(dlg)
        return result[0] if result else None

    def start_processing(self):
        if self.is_running:
            return

        in_dirs = list(self.input_dirs)
        out_dir = self.output_var.get().strip()
        blender_exe = self.blender_var.get().strip()
        worker_script = self._get_worker_script_path()

        if not in_dirs:
            messagebox.showwarning("Thiếu thông tin", "Vui lòng thêm ít nhất một thư mục đầu vào.", parent=self.root)
            return
        missing = [d for d in in_dirs if not os.path.isdir(d)]
        if missing:
            messagebox.showwarning(
                "Không tìm thấy thư mục",
                "Các thư mục đầu vào sau không còn tồn tại, vui lòng bỏ khỏi danh sách:\n\n" + "\n".join(missing),
                parent=self.root
            )
            return
        if not out_dir:
            messagebox.showwarning("Thiếu thông tin", "Vui lòng chọn thư mục đầu ra.", parent=self.root)
            return
        if any(self._is_same_or_inside(out_dir, d) or self._is_same_or_inside(d, out_dir) for d in in_dirs):
            messagebox.showwarning(
                "Thư mục đầu ra không hợp lệ",
                "Thư mục đầu vào và đầu ra không được trùng hoặc nằm bên trong nhau, "
                "vì có thể ghi đè file STL gốc.\n\nVui lòng chọn thư mục đầu ra khác.",
                parent=self.root
            )
            return
        if not os.path.isfile(blender_exe):
            messagebox.showerror("Không tìm thấy Blender", f"Không tìm thấy file:\n{blender_exe}", parent=self.root)
            return
        if not os.path.isfile(worker_script):
            messagebox.showerror("Thiếu file worker", f"Không tìm thấy file:\n{worker_script}", parent=self.root)
            return

        parsed_params = self._validate_and_collect_params()
        merge_options = self._collect_merge_options()
        check_options = self._collect_check_options()
        trimline_settings = self._collect_trimline_settings()
        if None in (parsed_params, merge_options, check_options, trimline_settings):
            return
        parsed_params.update(trimline_settings)

        tasks = discover_tasks(in_dirs, out_dir)
        stl_count = len(tasks)
        if stl_count == 0:
            messagebox.showinfo("Không có file phù hợp", "Không tìm thấy file .stl nào có chứa 'Processed' trong thư mục đầu vào.", parent=self.root)
            return

        self._save_config()
        done_file = os.path.join(os.path.dirname(self._config_file_path()), "processed_files.json")
        run_settings = {**parsed_params, "APP_VERSION": PROCESSING_VERSION}
        done = find_done(tasks, done_file, run_settings)
        groups = plan_merges(tasks, merge_options["STEPS"]) if merge_options else []
        skip_done = self._confirm_preview(tasks, done, out_dir, groups, bool(check_options))
        if skip_done is None:
            self.append_log("Đã hủy ở bước xem trước, chưa xử lý file nào.")
            return

        skipped = len(done) if skip_done else 0
        stl_count -= skipped

        os.makedirs(out_dir, exist_ok=True)
        self.run_started = time.time() - 1
        self.run_groups = groups
        self.finished_outputs = []
        self.progress_file = os.path.join(tempfile.gettempdir(), f"dental_prog_{uuid.uuid4().hex}.json")
        self.last_msg = ""
        self.is_running = True
        self.stop_requested = False
        self.completion_notified = False
        self.final_result = None
        self.btn_start.configure(state="disabled")
        self.btn_stop.configure(state="normal")
        total = stl_count + (skipped if check_options else 0) + len(groups)
        self.progressbar.configure(maximum=total, value=0)
        self.lbl_status.configure(text=f"Tiến độ: 0/{total} (0%)")

        self.txt_log.configure(state="normal")
        self.txt_log.delete("1.0", "end")
        self.txt_log.configure(state="disabled")
        for d in in_dirs:
            self.append_log(f"Đầu vào: {d}")
        self.append_log(f"Đầu ra: {out_dir}")
        self.append_log(f"Số file cần xử lý: {stl_count}" + (f" (bỏ qua {skipped} file đã xong)" if skipped else ""))
        self.append_log("Thông số: " + ", ".join(f"{k}={v}" for k, v in parsed_params.items()))

        run_headless = self.run_headless_var.get()
        want_sculpt = (not run_headless) and self.open_sculpt_var.get()

        if run_headless:
            self.append_log("Chế độ: Chạy ngầm (không mở giao diện Blender).")
        elif want_sculpt and self.reuse_blender_var.get() and self._is_blender_gui_running():
            want_sculpt = False
            self.append_log("Đã phát hiện Blender đang mở sẵn — sẽ không mở thêm cửa sổ mới.")

        env = os.environ.copy()
        env["DENTAL_INPUT_FOLDERS"] = json.dumps(in_dirs)
        env["DENTAL_OUTPUT_FOLDER"] = out_dir
        env["DENTAL_PROGRESS_FILE"] = self.progress_file
        env["DENTAL_MERGE_OPTIONS"] = json.dumps(merge_options)
        env["DENTAL_CHECK_OPTIONS"] = json.dumps(check_options)
        env["DENTAL_DONE_FILE"] = done_file
        env["DENTAL_SKIP_DONE"] = "1" if skip_done else "0"
        env["DENTAL_RUN_SETTINGS"] = json.dumps(run_settings)
        env["DENTAL_OPEN_SCULPT_UI"] = "1" if want_sculpt else "0"
        for k, v in parsed_params.items():
            env[f"DENTAL_{k}"] = v

        cmd = [blender_exe, "--background", "--python-exit-code", "1", "--python", worker_script]

        threading.Thread(target=self._run_process_thread, args=(cmd, env), daemon=True).start()
        self.root.after(200, self._poll_progress)

    def _run_process_thread(self, cmd, env):
        try:
            creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
            self.worker_proc = subprocess.Popen(
                cmd,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=creation_flags,
            )
            for line in self.worker_proc.stdout:
                clean = line.strip()
                if clean:
                    self.root.after(0, self.append_log, f"[Blender] {clean}")
            self.worker_proc.wait()
        except Exception as exc:
            self.root.after(0, self.append_log, f"[Lỗi] {exc}")
        finally:
            self.root.after(0, self._on_process_finished)

    def _poll_progress(self):
        if self.progress_file and os.path.isfile(self.progress_file):
            try:
                with open(self.progress_file, "r", encoding="utf-8") as f:
                    data = json.load(f)
                total = max(data.get("total", 0), 1)
                current = data.get("current", 0)
                pct = int(min(100, round((current / total) * 100)))
                msg = data.get("message", "")
                status = data.get("status", "running")

                self.finished_outputs = data.get("output_files") or self.finished_outputs
                self.progressbar.configure(maximum=total, value=current)
                self.lbl_status.configure(text=f"Tiến độ: {current}/{total} ({pct}%)")
                if msg and msg != self.last_msg:
                    self.last_msg = msg
                    self.append_log(msg)

                if status == "done" and not self.completion_notified:
                    self.final_result = data
                    self.progressbar.configure(value=total)
                    self.lbl_status.configure(text=f"Tiến độ: {total}/{total} (100%)")
                    self.root.after(50, self._notify_completed_once)
                    return
            except Exception:
                pass

        if self.is_running:
            self.root.after(200, self._poll_progress)

    def _on_process_finished(self):
        self._poll_progress()
        self.is_running = False
        self.btn_start.configure(state="normal")
        self.btn_stop.configure(state="disabled")

        if self.progress_file and os.path.isfile(self.progress_file):
            try:
                os.remove(self.progress_file)
            except OSError:
                pass

        if self.stop_requested:
            self.lbl_status.configure(text="Đã dừng")
            self.append_log("=== ĐÃ DỪNG TIẾN TRÌNH THEO YÊU CẦU ===")
            return

        # Chỉ coi là xong khi worker đã ghi trạng thái "done"; mã thoát 0 là chưa đủ.
        if self.final_result is not None:
            self._notify_completed_once()
        elif not self.completion_notified:
            self.lbl_status.configure(text="Có lỗi xảy ra")
            messagebox.showerror("Lỗi", "Quá trình xử lý gặp lỗi. Vui lòng xem chi tiết trong khung log.", parent=self.root)


if __name__ == "__main__":
    root = tk.Tk()
    app = DentalBatchApp(root)
    root.mainloop()
