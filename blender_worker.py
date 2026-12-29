import os
import re
import json
import math
import time
import subprocess

try:
    import bpy
    import bmesh
    from mathutils import Vector, Matrix
except ImportError:
    # Giao diện import file này ngoài Blender để xem trước, chỉ dùng phần dò file và tách mã.
    bpy = None

# ==========================================
# 1. ĐỌC CẤU HÌNH TỪ BIẾN MÔI TRƯỜNG
# ==========================================
# Danh sách JSON các thư mục đầu vào
INPUT_FOLDERS = json.loads(os.environ.get("DENTAL_INPUT_FOLDERS") or r'["D:\\STL_Input"]')
OUTPUT_FOLDER = os.environ.get("DENTAL_OUTPUT_FOLDER", r"D:\STL_Output")
PROGRESS_FILE = os.environ.get("DENTAL_PROGRESS_FILE", "")
# Ghi nhớ file đã xong: nơi lưu, có bỏ qua chúng không, và thông số dùng để so sánh
DONE_FILE = os.environ.get("DENTAL_DONE_FILE", "")
SKIP_DONE = os.environ.get("DENTAL_SKIP_DONE", "0") == "1"
RUN_SETTINGS = json.loads(os.environ.get("DENTAL_RUN_SETTINGS") or "{}")
# Tùy chọn gộp nhiều step thành một file để in; rỗng là không gộp
MERGE_OPTIONS = json.loads(os.environ.get("DENTAL_MERGE_OPTIONS") or "{}")
# Ngưỡng đo độ lệch so với file gốc; rỗng là không đo
CHECK_OPTIONS = json.loads(os.environ.get("DENTAL_CHECK_OPTIONS") or "{}")
OPEN_SCULPT_UI = os.environ.get("DENTAL_OPEN_SCULPT_UI", "1") == "1"


def get_float_env(name, default):
    try:
        return float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return float(default)


def get_int_env(name, default):
    try:
        return int(float(os.environ.get(name, default)))
    except (TypeError, ValueError):
        return int(default)


DISTAL_MARGIN_MM = get_float_env("DENTAL_DISTAL_MARGIN_MM", 1.3)
VOXEL_SIZE_MM = get_float_env("DENTAL_VOXEL_SIZE_MM", 0.075)
SMOOTH_REPEAT = get_int_env("DENTAL_SMOOTH_REPEAT", 11)
GUM_SMOOTH_REPEAT = get_int_env("DENTAL_GUM_SMOOTH_REPEAT", 18)
TARGET_TRIANGLES = get_int_env("DENTAL_TARGET_TRIANGLES", 285000)

ENGRAVE_DEPTH_MM = get_float_env("DENTAL_ENGRAVE_DEPTH_MM", 0.35)
TEXT_SIZE_MM = get_float_env("DENTAL_TEXT_SIZE_MM", 5.0)
# Độ sâu rãnh đánh dấu đường cắt khay; 0 là không khắc
TRIMLINE_DEPTH_MM = get_float_env("DENTAL_TRIMLINE_DEPTH_MM", 0.0)


# ==========================================
# 2. TIỆN ÍCH TIẾN ĐỘ, DỌN SCENE & TÁCH MÃ
# ==========================================
def write_progress(current, total, message, status="running", output_files=None, problems=None):
    print(message, flush=True)
    if PROGRESS_FILE:
        payload = {
            "current": current,
            "total": total,
            "message": message,
            "status": status,
            "output_files": output_files or [],
            "problems": problems or []
        }
        tmp_path = PROGRESS_FILE + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)
        # Windows từ chối thay file khi giao diện đang mở để đọc, nên thử lại.
        for _ in range(40):
            try:
                os.replace(tmp_path, PROGRESS_FILE)
                return
            except PermissionError:
                time.sleep(0.05)
        # Mất một cập nhật trung gian thì không sao, mất trạng thái cuối thì phải báo lỗi.
        if status != "running":
            os.replace(tmp_path, PROGRESS_FILE)


def clear_scene():
    if bpy.context.active_object and bpy.context.active_object.mode != 'OBJECT':
        bpy.ops.object.mode_set(mode='OBJECT')
    for obj in list(bpy.data.objects):
        bpy.data.objects.remove(obj, do_unlink=True)
    for mesh in list(bpy.data.meshes):
        bpy.data.meshes.remove(mesh)
    for curve in list(bpy.data.curves):
        bpy.data.curves.remove(curve)


CASE_CODE_STRICT = re.compile(r'(?:^|[^A-Z0-9])([A-Z]{2}\d{3})(?:[^A-Z0-9]|$)')
CASE_CODE_LOOSE = re.compile(r'(?:^|[^A-Z0-9])([A-Z]{2,4}\d{2,5})(?:[^A-Z0-9]|$)')


def find_case_code(folder_name):
    name = folder_name.upper()
    match = CASE_CODE_STRICT.search(name) or CASE_CODE_LOOSE.search(name)
    return match.group(1) if match else None


def split_case_path(current_root, base_input_folder, base_is_case=False):
    """Trả về (tên thư mục ca, các thư mục con bên dưới nó).

    Bình thường ca là thư mục cấp đầu trong đầu vào. Nếu thư mục đó không có mã ca thì
    người dùng có thể đã chọn thẳng thư mục ca (hoặc sâu hơn), nên tìm ngược lên trên.
    base_is_case: khi không tìm được mã, coi chính thư mục đã chọn là thư mục ca.
    """
    rel_dir = os.path.relpath(current_root, base_input_folder)
    parts = [] if rel_dir == "." else rel_dir.split(os.sep)
    if parts and find_case_code(parts[0]):
        return parts[0], parts[1:]

    base_parts = os.path.abspath(base_input_folder).split(os.sep)
    for i in range(len(base_parts) - 1, -1, -1):
        if CASE_CODE_STRICT.search(base_parts[i].upper()):
            return base_parts[i], base_parts[i + 1:] + parts

    if base_is_case and base_parts[-1]:
        return base_parts[-1], parts
    return (parts[0], parts[1:]) if parts else (None, [])


def extract_case_code(current_root, base_input_folder, base_is_case=False):
    case_folder, _ = split_case_path(current_root, base_input_folder, base_is_case)
    if case_folder is None:
        case_folder = os.path.basename(os.path.abspath(base_input_folder))
    return find_case_code(case_folder) or "CASE"


JAW_WITH_NUMBER = re.compile(r'(?:^|[^A-Z0-9])(U|L|UPPER|LOWER)[\s_\-]*(\d{1,3})(?:[^A-Z0-9]|$)')


def parse_jaw_label(filename):
    name_no_ext = os.path.splitext(filename)[0].upper()
    match = JAW_WITH_NUMBER.search(name_no_ext)
    if match:
        jaw_raw = match.group(1)
        num_str = match.group(2)
        jaw_prefix = "U" if jaw_raw.startswith("U") else "L"
        return f"{jaw_prefix}{num_str}"

    if re.search(r'(?:^|[^A-Z])(U|UPPER)(?:[^A-Z]|$)', name_no_ext):
        return "U1"
    if re.search(r'(?:^|[^A-Z])(L|LOWER)(?:[^A-Z]|$)', name_no_ext):
        return "L1"
    return "M1"


def label_warnings(filename, case_code):
    """Các nhãn khắc phải dùng giá trị mặc định vì không đọc được từ tên thư mục/tên file."""
    warnings = []
    if case_code == "CASE":
        warnings.append("Không có mã ca")
    if not JAW_WITH_NUMBER.search(os.path.splitext(filename)[0].upper()):
        unknown_jaw = parse_jaw_label(filename) == "M1"
        warnings.append("Không rõ hàm trên/dưới" if unknown_jaw else "Không có số bước")
    return warnings


def build_clean_output_dir(current_root, base_input_folder, base_output_folder, base_is_case=False):
    """Chỉ giữ thư mục ca và thư mục step 01, 02, 03..."""
    case_folder, sub_parts = split_case_path(current_root, base_input_folder, base_is_case)
    if case_folder is None:
        return base_output_folder

    step_folder = None
    for part in sub_parts:
        clean_part = part.strip()
        if re.fullmatch(r"\d{2}", clean_part):
            step_folder = clean_part
            break
        m_step = re.match(r"^(?:step[\s_\-]*)?(\d{2})(?:[\s_\-].*)?$", clean_part, re.IGNORECASE)
        if m_step:
            step_folder = m_step.group(1)
            break

    if step_folder:
        return os.path.join(base_output_folder, case_folder, step_folder)
    return os.path.join(base_output_folder, case_folder)


def resolve_output_collisions(tasks, base_output_folder, include_base_name):
    """Thêm tên thư mục con vào các file bị trùng đường dẫn đầu ra để không ghi đè nhau."""
    counts = {}
    for task in tasks:
        key = os.path.normcase(task[1])
        counts[key] = counts.get(key, 0) + 1

    used = {key for key, count in counts.items() if count == 1}
    resolved = []
    for in_path, out_path, *rest in tasks:
        if counts[os.path.normcase(out_path)] > 1:
            base_input_folder = rest[-1]
            in_parts = os.path.relpath(os.path.dirname(in_path), base_input_folder).split(os.sep)
            if include_base_name:
                in_parts.insert(0, os.path.basename(os.path.abspath(base_input_folder)) or ".")
            kept_parts = os.path.relpath(os.path.dirname(out_path), base_output_folder).split(os.sep)
            dropped = [p for p in in_parts if p != "." and p not in kept_parts]
            stem, ext = os.path.splitext(out_path)
            if dropped:
                stem += "__" + "_".join(dropped)
            out_path = stem + ext
            n = 2
            while os.path.normcase(out_path) in used:
                out_path = f"{stem}_{n}{ext}"
                n += 1
            used.add(os.path.normcase(out_path))
        resolved.append((in_path, out_path, *rest))
    return resolved


def discover_tasks(input_folders, base_output_folder):
    # Chọn nhiều thư mục nghĩa là chọn từng ca, nên ca không có mã vẫn giữ tên thư mục đã chọn.
    multiple = len(input_folders) > 1
    tasks = []
    seen = set()
    for base in input_folders:
        for root, dirs, files in os.walk(base):
            dirs.sort()
            for f in sorted(files):
                lower_f = f.lower()
                if not (lower_f.endswith(".stl") and "processed" in lower_f):
                    continue
                in_path = os.path.join(root, f)
                key = os.path.normcase(os.path.realpath(in_path))
                if key in seen:  # các thư mục đã chọn có thể lồng nhau
                    continue
                seen.add(key)

                out_dir = build_clean_output_dir(root, base, base_output_folder, multiple)
                out_path = os.path.join(out_dir, f)
                case_code = extract_case_code(root, base, multiple)
                jaw_label = parse_jaw_label(f)

                tasks.append((in_path, out_path, f, case_code, jaw_label, base))
    return resolve_output_collisions(tasks, base_output_folder, multiple)


def _path_key(path):
    return os.path.normcase(os.path.abspath(path))


def _load_done(done_file):
    try:
        with open(done_file, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_done(done_file, records):
    os.makedirs(os.path.dirname(os.path.abspath(done_file)), exist_ok=True)
    tmp_path = done_file + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(records, f, ensure_ascii=False, indent=1)
    os.replace(tmp_path, done_file)


def task_signature(task, settings):
    """Mọi thứ ảnh hưởng tới kết quả; khác đi thì phải làm lại file."""
    in_path, _out_path, _filename, case_code, jaw_label, _base = task
    info = os.stat(in_path)
    try:  # xóa gai và khắc rãnh đều dựa vào đường cắt khay
        line = os.stat(trimline_path(in_path))
        trimline = [line.st_size, line.st_mtime_ns]
    except OSError:
        trimline = None
    return {
        "source": _path_key(in_path),
        "size": info.st_size,
        "mtime_ns": info.st_mtime_ns,
        "trimline": trimline,
        "labels": [case_code, jaw_label],
        "settings": settings,
    }


def mark_done(done_file, task, signature):
    records = _load_done(done_file)
    records[_path_key(task[1])] = signature
    _save_done(done_file, records)


def forget_done(done_file, task):
    records = _load_done(done_file)
    if records.pop(_path_key(task[1]), None) is not None:
        _save_done(done_file, records)


def find_done(tasks, done_file, settings):
    """Các đường dẫn đầu ra đã xong. Không so nội dung đầu ra để giữ file đã chỉnh tay."""
    records = _load_done(done_file)
    done = set()
    for task in tasks:
        record = records.get(_path_key(task[1]))
        try:
            if record and os.path.getsize(task[1]) > 0 and record == task_signature(task, settings):
                done.add(task[1])
        except OSError:
            pass
    return done


MERGE_FOLDER = "Gop"
MERGE_GAP_MM = 3.0


def merge_case_name(case_folder, case_code):
    """Mã ca kèm ngày theo tên thư mục ca, ví dụ 'NGUYEN VAN A LX001-0812' -> 'LX001-0812'."""
    match = re.search(re.escape(case_code) + r"\s*[-_]\s*(\d+)", case_folder.upper())
    return f"{case_code}-{match.group(1)}" if match else case_code


def plan_merges(tasks, steps_per_file):
    """Chia các file của từng ca thành nhóm steps_per_file step liên tiếp.

    Mỗi nhóm: out_path, members [(task, cột, hàng)], missing (hàm bị thiếu), error (lý do không gộp được).
    """
    cases = {}
    for task in tasks:
        out_dir = os.path.dirname(task[1])
        step_folder = os.path.basename(out_dir)
        has_step_folder = bool(re.fullmatch(r"\d{2}", step_folder))
        case_dir = os.path.dirname(out_dir) if has_step_folder else out_dir

        numbered = JAW_WITH_NUMBER.search(os.path.splitext(task[2])[0].upper())
        step = int(numbered.group(2)) if numbered else int(step_folder) if has_step_folder else None
        cases.setdefault((case_dir, task[3]), []).append((step, task[4][0], task))

    groups = []
    for (case_dir, case_code), items in cases.items():
        merge_dir = os.path.join(case_dir, MERGE_FOLDER)
        case_name = merge_case_name(os.path.basename(case_dir), case_code)
        usable = [i for i in items if i[0] is not None and i[1] in "UL"]
        jaws = [j for j in "UL" if any(i[1] == j for i in usable)]
        steps = sorted({i[0] for i in usable})
        for start in range(0, len(steps), steps_per_file):
            chunk = steps[start:start + steps_per_file]
            label = "".join(f"{s:02d}" for s in chunk)  # 55, 56, 57 -> 555657

            members, missing, error = [], [], None
            for column, step in enumerate(chunk):
                for row, jaw in enumerate(jaws):
                    found = [t for s, j, t in usable if (s, j) == (step, jaw)]
                    members.extend((t, column, row) for t in found)
                    if not found:
                        missing.append(f"{jaw}{step}")
                    elif len(found) > 1:
                        error = f"Chưa gộp: có {len(found)} file cùng là {jaw}{step}"
            groups.append({
                "out_path": os.path.join(merge_dir, f"{case_name}_{label}.stl"),
                "members": members, "missing": missing, "error": error,
            })

        unusable = [t[2] for s, j, t in items if s is None or j not in "UL"]
        if unusable:
            groups.append({
                "out_path": os.path.join(merge_dir, f"{case_name}.stl"), "members": [], "missing": [],
                "error": "Chưa gộp vì không rõ hàm hoặc số step: " + ", ".join(unusable),
            })
    return groups


def merge_models(placed, out_path, options):
    """Xếp các file STL [(đường dẫn, cột, hàng)] lên bàn in và ghi thành một file.

    Mọi mẫu được xoay về cùng hướng (đế xuống dưới, răng cửa phía trước), nghiêng cho răng cửa
    ở phía cao rồi nâng lên. Trả về cảnh báo nếu vượt khổ in, ngược lại None.
    """
    import numpy as np  # có sẵn trong Blender; giao diện không dùng tới hàm này

    record = np.dtype([("normal", "<f4", 3), ("verts", "<f4", (3, 3)), ("attr", "<u2")])
    angle = math.radians(options["ANGLE_DEG"])
    cos_a, sin_a = math.cos(angle), math.sin(angle)
    # Quay quanh trục X: phía trước (y nhỏ) được nâng lên
    tilt = np.array([[1, 0, 0], [0, cos_a, sin_a], [0, -sin_a, cos_a]])

    models = []
    for path, column, row in placed:
        with open(path, "rb") as f:
            f.seek(80)
            count = int(np.fromfile(f, "<u4", 1)[0])
            tris = np.fromfile(f, record, count)
        if count == 0 or len(tris) != count:
            raise ValueError(f"File STL hỏng: {os.path.basename(path)}")
        verts = tris["verts"].astype(np.float64)

        # Mặt phẳng đế là phía có nhiều đỉnh nằm sát biên hơn, giống lúc cắt đế
        z = verts[:, :, 2]
        turn = np.eye(3)
        if np.count_nonzero(z <= z.min() + 0.5) < np.count_nonzero(z >= z.max() - 0.5):
            turn = np.diag([1.0, -1.0, -1.0])
        verts = verts @ turn.T

        normals = np.cross(verts[:, 1] - verts[:, 0], verts[:, 2] - verts[:, 0])
        lengths = np.linalg.norm(normals, axis=1)
        centers = verts.mean(axis=1)
        z_min, z_max = verts[:, :, 2].min(), verts[:, :, 2].max()
        crown = centers[(normals[:, 2] > 0.65 * lengths) & (centers[:, 2] >= z_min + 0.45 * (z_max - z_min))]
        if len(crown) == 0:
            raise ValueError(f"Không nhận ra mặt nhai: {os.path.basename(path)}")
        x_mid = (crown[:, 0].min() + crown[:, 0].max()) / 2
        y_min, y_max = crown[:, 1].min(), crown[:, 1].max()
        middle = crown[np.abs(crown[:, 0] - x_mid) < 4.0]
        if len(middle) and middle[:, 1].mean() > (y_min + y_max) / 2:
            half_turn = np.diag([-1.0, -1.0, 1.0])
            verts, turn = verts @ half_turn.T, half_turn @ turn

        verts = verts @ tilt.T
        tris["normal"] = tris["normal"] @ (tilt @ turn).T
        low, high = verts.min(axis=(0, 1)), verts.max(axis=(0, 1))
        lift = options["LIFT_MM"] if options["ANGLE_DEG"] > 0 else 0.0
        verts -= [(low[0] + high[0]) / 2, (low[1] + high[1]) / 2, low[2] - lift]
        models.append((tris, verts, high - low, column, row))

    cell_w = max(m[2][0] for m in models) + MERGE_GAP_MM
    cell_d = max(m[2][1] for m in models) + MERGE_GAP_MM
    # Nhiều step hơn bề rộng bàn in thì xuống hàng
    per_row = max(1, int((options["PLATE_W_MM"] + MERGE_GAP_MM) // cell_w))
    rows = max(m[4] for m in models) + 1
    for _tris, verts, _size, column, row in models:
        verts += [(column % per_row) * cell_w, -(row + rows * (column // per_row)) * cell_d, 0.0]

    low = np.min([m[1].min(axis=(0, 1)) for m in models], axis=0)
    high = np.max([m[1].max(axis=(0, 1)) for m in models], axis=0)
    shift = [(low[0] + high[0]) / 2, (low[1] + high[1]) / 2, 0.0]

    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    tmp_path = out_path + ".tmp"
    with open(tmp_path, "wb") as f:
        f.write(b"Dental STL Batch Processor".ljust(80, b" "))
        f.write(np.array([sum(len(m[0]) for m in models)], "<u4").tobytes())
        for tris, verts, _size, _column, _row in models:
            tris["verts"] = verts - shift
            f.write(tris.tobytes())
    os.replace(tmp_path, out_path)

    width, depth = high[0] - low[0], high[1] - low[1]
    if width > options["PLATE_W_MM"] or depth > options["PLATE_D_MM"]:
        return (
            f"Vượt khổ in: cần {width:.0f} x {depth:.0f} mm, "
            f"bàn in {options['PLATE_W_MM']:.0f} x {options['PLATE_D_MM']:.0f} mm"
        )
    return None


def rate_deviation(stats, limits):
    if stats["over_bad"] > limits["BAD_PCT"]:
        return "Không đạt"
    if stats["over_good"] > limits["GOOD_PCT"]:
        return "Cần kiểm tra"
    return "Đạt"


def trimline_path(source_path):
    """File đường cắt khay đi kèm Processed_L_55.stl là Trimline_L_55.pts cùng thư mục."""
    folder, name = os.path.split(source_path)
    stem = re.sub("processed", "Trimline", os.path.splitext(name)[0], flags=re.IGNORECASE)
    return os.path.join(folder, stem + ".pts")


def read_trimline(source_path):
    """Các điểm của đường cắt khay đi kèm file Processed_*.stl, rỗng nếu không có."""
    try:
        with open(trimline_path(source_path), "r", encoding="utf-8", errors="replace") as f:
            rows = [line.split() for line in f.read().split("END", 1)[-1].splitlines()]
        return [tuple(float(x) for x in row[:3]) for row in rows if len(row) >= 3]
    except (OSError, ValueError):
        return []


# Phần chiều cao tính từ đế được coi là lợi khi làm mịn và khi xóa gai
GUM_HEIGHT_RATIO = 0.42


def remove_gum_spikes(obj, trimline):
    """Ép phẳng các gai nhọn do lỗi lưới ở vùng lợi; trả về (số gai đã xóa, số gai để lại ở vùng răng).

    Dưới đường cắt khay, gai nhô từ 0,3 mm đã bị xóa. Phía trên đường cắt, khay ôm cả lợi lẫn răng nên chỉ xóa
    gai nhô từ 1 mm nằm trong vùng lợi: răng và gờ đính có lưới mịn, chỗ gập ở đó không nhô tới mức này.
    Gai lớn ở cao độ của răng chỉ được đếm để cảnh báo.
    """
    from mathutils.kdtree import KDTree
    tree = KDTree(len(trimline))
    for i, point in enumerate(trimline):
        tree.insert(point, i)
    tree.balance()

    bm = bmesh.new()
    bm.from_mesh(obj.data)
    heights = [v.co.z for v in bm.verts]
    low, high = min(heights), max(heights)
    base_below = sum(z <= low + 0.5 for z in heights) >= sum(z >= high - 0.5 for z in heights)
    up, base = (1.0, low) if base_below else (-1.0, high)

    def below_trimline(v):
        return bool(trimline) and (tree.find(v.co)[0].z - v.co.z) * up >= 0.5

    def is_spike(v):
        if (v.co.z - base) * up < 0.8 or v.is_boundary or not v.link_faces:
            return False
        around = [e.other_vert(v).co for e in v.link_edges]
        height = (v.co - sum(around, Vector()) / len(around)).length
        if height < 0.3 or (height < 1.0 and not below_trimline(v)):
            return False
        # Đỉnh gai có các mặt gập ngược hơn 120 độ; góc vuông ở hai đầu hàm chỉ khoảng 90 độ
        normals = [f.normal for f in v.link_faces]
        return min(a.dot(b) for a in normals for b in normals) < -0.5

    found = {v for v in bm.verts if is_spike(v)}
    gum_height = GUM_HEIGHT_RATIO * (high - low)
    spikes = {v for v in found if (v.co.z - base) * up <= gum_height or below_trimline(v)}
    fixed, left = len(_islands(spikes)), len(_islands(found - spikes))

    for _ in range(200 if spikes else 0):
        for v in spikes:
            around = [e.other_vert(v).co for e in v.link_edges]
            v.co = sum(around, Vector()) / len(around)
    if spikes:
        bm.to_mesh(obj.data)
        obj.data.update()
    bm.free()
    return fixed, left


def _islands(verts):
    """Chia tập đỉnh thành các nhóm nối với nhau bằng cạnh."""
    pending, groups = set(verts), []
    while pending:
        group = [pending.pop()]
        for v in group:  # danh sách dài thêm trong lúc duyệt
            for edge in v.link_edges:
                other = edge.other_vert(v)
                if other in pending:
                    pending.remove(other)
                    group.append(other)
        groups.append(group)
    return groups


def remove_fragments(obj, max_size=0.5):
    """Xóa các mảnh lưới rời nhỏ hơn max_size mm, trả về số mảnh. Mảnh lớn hơn có thể là chi tiết thật nên giữ lại."""
    bm = bmesh.new()
    bm.from_mesh(obj.data)
    tiny = []
    for group in _islands(bm.verts):
        sizes = [max(v.co[i] for v in group) - min(v.co[i] for v in group) for i in range(3)]
        if max(sizes) < max_size:
            tiny.append(group)
    if tiny:
        bmesh.ops.delete(bm, geom=[v for group in tiny for v in group], context='VERTS')
        bm.to_mesh(obj.data)
        obj.data.update()
    bm.free()
    return len(tiny)


GROOVE_RADIUS_MM = 0.3


def engrave_trimline(obj, trimline, depth):
    """Ấn một rãnh mảnh vào bề mặt dọc theo đường cắt khay (vòng khép kín) để cắt tay theo."""
    from mathutils.kdtree import KDTree
    points = [Vector(p) for p in trimline]
    dense = []
    for a, b in zip(points, points[1:] + points[:1]):
        pieces = max(1, math.ceil((b - a).length / 0.05))
        dense.extend(a.lerp(b, i / pieces) for i in range(pieces))
    tree = KDTree(len(dense))
    for i, point in enumerate(dense):
        tree.insert(point, i)
    tree.balance()

    world = obj.matrix_world
    to_local = world.inverted().to_3x3()
    moves = []
    for v in obj.data.vertices:
        distance = tree.find(world @ v.co)[2]
        if distance < GROOVE_RADIUS_MM:
            normal = (world.to_3x3() @ v.normal).normalized()
            moves.append((v, to_local @ (normal * (depth * (1.0 - (distance / GROOVE_RADIUS_MM) ** 2)))))
    for v, offset in moves:
        v.co -= offset
    obj.data.update()
    return len(moves)


def _load_bvh(path):
    from mathutils.bvhtree import BVHTree
    clear_scene()
    bpy.ops.wm.stl_import(filepath=path)
    obj = next(o for o in bpy.context.scene.objects if o.type == 'MESH')
    bpy.context.view_layer.update()
    return obj, BVHTree.FromObject(obj, bpy.context.evaluated_depsgraph_get())


def _is_inside(bvh, point):
    """Điểm nằm trong khối đặc? Đếm số lần tia đi ra trừ đi vào, lấy đa số của 3 hướng."""
    votes = 0
    for direction in ((0.31, 0.22, 0.93), (-0.43, 0.57, 0.70), (0.52, -0.61, 0.60)):
        ray = Vector(direction).normalized()
        origin, crossings = point.copy(), 0
        for _ in range(100):
            hit, normal, _index, _distance = bvh.ray_cast(origin, ray)
            if hit is None:
                break
            crossings += 1 if normal.dot(ray) > 0 else -1
            origin = hit + ray * 1e-4
        votes += crossings > 0
    return votes >= 2


def measure_deviation(source_path, processed_path, good_mm, bad_mm, groove=False):
    """Phần trăm số điểm trên file gốc lệch quá good_mm và bad_mm so với mẫu đã xử lý.

    Chỉ tính phần khay ôm (phía răng của đường cắt khay; không có Trimline thì lấy từ 45% chiều cao).
    Mặt khuất do các răng lồng vào nhau bên trong lưới gốc không được tính.
    """
    from mathutils.kdtree import KDTree

    _processed, processed_bvh = _load_bvh(processed_path)
    source, source_bvh = _load_bvh(source_path)
    vertices = source.data.vertices
    heights = [v.co.z for v in vertices]
    low, high = min(heights), max(heights)
    base_below = sum(z <= low + 0.5 for z in heights) >= sum(z >= high - 0.5 for z in heights)
    up = 1.0 if base_below else -1.0

    trimline = read_trimline(source_path)
    if trimline:
        tree = KDTree(len(trimline))
        for i, point in enumerate(trimline):
            tree.insert(point, i)
        tree.balance()
        # Có khắc đường cắt thì bỏ dải sát đường cắt: rãnh đó là cố ý
        margin = GROOVE_RADIUS_MM + 0.3 if groove else 0.0
        covered = []
        for v in vertices:
            nearest, _index, distance = tree.find(v.co)
            if v.co.z * up >= nearest.z * up and distance >= margin:
                covered.append(v)
    else:
        limit = low + 0.45 * (high - low) if base_below else high - 0.45 * (high - low)
        covered = [v for v in vertices if v.co.z * up >= limit * up]

    count = len(covered)
    over_good = over_bad = 0
    for v in covered:
        distance = processed_bvh.find_nearest(v.co)[3]
        if distance <= good_mm:
            continue
        if _is_inside(source_bvh, v.co + v.normal * 0.02):
            count -= 1
            continue
        over_good += 1
        over_bad += distance > bad_mm
    if count <= 0:
        raise ValueError("không có điểm nào để đo")
    return {
        "over_good": 100.0 * over_good / count,
        "over_bad": 100.0 * over_bad / count,
        "has_trimline": bool(trimline),
    }


def check_deviation(task):
    """Đo một file; trả về (dòng ghi log, lý do cần xem lại hoặc None, xếp loại)."""
    try:
        stats = measure_deviation(
            task[0], task[1], CHECK_OPTIONS["GOOD_MM"], CHECK_OPTIONS["BAD_MM"], groove=TRIMLINE_DEPTH_MM > 0
        )
    except Exception as exc:
        reason = f"Không đo được độ lệch: {exc}"
        return reason, reason, "Không đo được"
    rating = rate_deviation(stats, CHECK_OPTIONS)
    text = (
        f"Độ lệch: {rating} ({stats['over_good']:.1f}% điểm lệch quá {CHECK_OPTIONS['GOOD_MM']:g} mm, "
        f"{stats['over_bad']:.1f}% quá {CHECK_OPTIONS['BAD_MM']:g} mm)"
    )
    if not stats["has_trimline"]:
        text += " - không có file Trimline, đo theo chiều cao"
    return text, None if rating == "Đạt" else text, rating


def render_preview(stl_path, image_path, angle_deg):
    """Ảnh xem nhanh: phía trên là mặt răng, phía dưới là mặt đế có chữ khắc (cùng thứ tự cột)."""
    clear_scene()
    bpy.ops.wm.stl_import(filepath=stl_path)
    top = next(o for o in bpy.context.scene.objects if o.type == 'MESH')
    base = top.copy()
    scene = bpy.context.scene
    scene.collection.objects.link(base)
    # Bỏ góc nghiêng rồi lật quanh trục X để mặt đế hướng thẳng lên camera
    base.rotation_euler = (math.pi + math.radians(angle_deg), 0.0, 0.0)
    bpy.context.view_layer.update()

    def box(obj):
        corners = [obj.matrix_world @ Vector(c) for c in obj.bound_box]
        return [(min(c[i] for c in corners), max(c[i] for c in corners)) for i in range(3)]

    base.location.y += box(top)[1][0] - 8.0 - box(base)[1][1]
    bpy.context.view_layer.update()
    boxes = (box(top), box(base))
    (x0, x1), (y0, y1), (_, z1) = [(min(b[i][0] for b in boxes), max(b[i][1] for b in boxes)) for i in range(3)]
    width, height = x1 - x0 + 10.0, y1 - y0 + 10.0

    camera_data = bpy.data.cameras.new("Preview")
    camera = bpy.data.objects.new("Preview", camera_data)
    scene.collection.objects.link(camera)
    camera_data.type = 'ORTHO'
    camera_data.ortho_scale = max(width, height)
    camera_data.clip_end = 2000.0
    camera.location = ((x0 + x1) / 2, (y0 + y1) / 2, z1 + 500.0)
    scene.camera = camera

    scale = 1800.0 / max(width, height)
    scene.render.resolution_x, scene.render.resolution_y = int(width * scale), int(height * scale)
    scene.render.resolution_percentage = 100
    scene.render.engine = 'BLENDER_WORKBENCH'
    scene.display.shading.light = 'STUDIO'
    scene.display.shading.show_cavity = True
    scene.display.shading.cavity_type = 'BOTH'
    scene.render.image_settings.file_format = 'PNG'
    scene.render.filepath = image_path
    bpy.ops.render.render(write_still=True)


def create_3d_text_cutter(text_str, center_xy, local_base_z, occlusal_dir, molar_dir, max_width, text_size=5.0, depth=0.35):
    if not text_str:
        return None

    bpy.ops.object.text_add(location=(0, 0, 0))
    txt_obj = bpy.context.active_object
    txt_obj.data.body = text_str
    txt_obj.data.align_x = 'CENTER'
    txt_obj.data.align_y = 'CENTER'
    txt_obj.data.size = text_size
    txt_obj.data.extrude = depth + 1.5
    txt_obj.data.space_character = 1.05

    bpy.context.view_layer.update()

    if txt_obj.dimensions.x > max_width and txt_obj.dimensions.x > 0:
        scale_factor = max_width / txt_obj.dimensions.x
        txt_obj.scale = (scale_factor, scale_factor, 1.0)
        bpy.context.view_layer.update()

    bpy.ops.object.convert(target='MESH')
    mesh_obj = bpy.context.active_object

    if occlusal_dir > 0:
        if molar_dir > 0:
            mesh_obj.rotation_euler = (math.pi, 0.0, 0.0)
        else:
            mesh_obj.rotation_euler = (0.0, math.pi, 0.0)
    else:
        if molar_dir > 0:
            mesh_obj.rotation_euler = (0.0, 0.0, 0.0)
        else:
            mesh_obj.rotation_euler = (0.0, 0.0, math.pi)

    bpy.context.view_layer.update()

    bbox_world = [mesh_obj.matrix_world @ Vector(corner) for corner in mesh_obj.bound_box]
    cur_cx = sum(v.x for v in bbox_world) / 8.0
    cur_cy = sum(v.y for v in bbox_world) / 8.0
    cur_min_z = min(v.z for v in bbox_world)
    cur_max_z = max(v.z for v in bbox_world)

    dx = center_xy[0] - cur_cx
    dy = center_xy[1] - cur_cy
    if occlusal_dir > 0:
        dz = (local_base_z + depth) - cur_max_z
    else:
        dz = (local_base_z - depth) - cur_min_z

    mesh_obj.location += Vector((dx, dy, dz))
    bpy.context.view_layer.update()
    return mesh_obj


# ==========================================
# 3. THUẬT TOÁN CẮT BO TRÒN ĐẾ (TRÁNH CẮT VÀO RĂNG), KHẮC SỐ & LÀM MỊN LỢI
# ==========================================
def trim_and_smooth_arch(
    obj,
    left_label,
    right_label,
    distal_margin=1.3,
    voxel_size=0.075,
    smooth_repeat=11,
    gum_smooth_repeat=18,
    target_tris=285000,
    step_log=None,
    trimline=(),
    trimline_depth=0.0
):
    """Trả về None nếu cắt và khắc đầy đủ, ngược lại trả về lý do cần kiểm tra lại."""
    def log_step(msg):
        if step_log:
            step_log(msg)

    bpy.context.view_layer.objects.active = obj
    obj.select_set(True)
    bpy.ops.object.transform_apply(location=False, rotation=True, scale=True)

    depsgraph = bpy.context.evaluated_depsgraph_get()
    eval_obj = obj.evaluated_get(depsgraph)
    mesh = eval_obj.to_mesh()
    mat = obj.matrix_world

    if not mesh.vertices:
        eval_obj.to_mesh_clear()
        return "Mesh rỗng"

    verts = [mat @ v.co for v in mesh.vertices]
    min_z = min(v.z for v in verts)
    max_z = max(v.z for v in verts)
    z_span = max_z - min_z

    bot_flat_count = sum(1 for v in verts if v.z <= min_z + 0.5)
    top_flat_count = sum(1 for v in verts if v.z >= max_z - 0.5)
    occlusal_dir = 1.0 if bot_flat_count >= top_flat_count else -1.0
    base_z = min_z if occlusal_dir > 0 else max_z

    # Hạ độ cao khối cắt xuống vùng đế/lợi (tránh cắt phạm vào thân răng phía trên)
    base_cut_limit_z = (min_z + z_span * 0.35) if occlusal_dir > 0 else (max_z - z_span * 0.35)
    base_cut_height = max(1.0, abs(base_cut_limit_z - base_z)) + 1.5
    if occlusal_dir > 0:
        base_cut_z_center = base_z - 0.75 + base_cut_height * 0.5
    else:
        base_cut_z_center = base_z + 0.75 - base_cut_height * 0.5

    crown_points = []
    for poly in mesh.polygons:
        n_world = (mat.to_3x3() @ poly.normal).normalized()
        c_world = mat @ poly.center
        if n_world.z * occlusal_dir > 0.65:
            if (occlusal_dir > 0 and c_world.z >= min_z + z_span * 0.45) or \
               (occlusal_dir < 0 and c_world.z <= max_z - z_span * 0.45):
                crown_points.append(c_world)

    eval_obj.to_mesh_clear()

    if len(crown_points) < 20:
        log_step("   -> Cảnh báo: Không đủ điểm mặt nhai, bỏ qua bước cắt/khắc.")
        return "Chưa cắt/khắc: không đủ điểm mặt nhai"

    min_x = min(v.x for v in crown_points)
    max_x = max(v.x for v in crown_points)
    center_x = (min_x + max_x) * 0.5

    min_y = min(v.y for v in crown_points)
    max_y = max(v.y for v in crown_points)
    y_span = max_y - min_y

    mid_strip = [v.y for v in crown_points if abs(v.x - center_x) < 4.0]
    incisor_y = sum(mid_strip) / len(mid_strip) if mid_strip else min_y
    molar_dir = 1.0 if abs(incisor_y - min_y) < abs(incisor_y - max_y) else -1.0

    sides_crown = [
        [v for v in crown_points if v.x < center_x],
        [v for v in crown_points if v.x >= center_x]
    ]
    sides_all = [
        [v for v in verts if v.x < center_x],
        [v for v in verts if v.x >= center_x]
    ]

    cut_centers = []

    log_step("   -> Đang cắt bo tròn phần đế phía sau (giữ nguyên răng)...")
    for idx in range(2):
        side_pts = sides_crown[idx]
        side_full = sides_all[idx]
        if not side_pts:
            continue

        if molar_dir > 0:
            rear_pts = [v for v in side_pts if v.y >= min_y + y_span * 0.70]
            if not rear_pts:
                continue
            y_sorted = sorted(v.y for v in rear_pts)
            distal_y = y_sorted[int(len(y_sorted) * 0.99)]
        else:
            rear_pts = [v for v in side_pts if v.y <= max_y - y_span * 0.70]
            if not rear_pts:
                continue
            y_sorted = sorted(v.y for v in rear_pts)
            distal_y = y_sorted[int(len(y_sorted) * 0.01)]

        slice_y = distal_y - molar_dir * 5.0
        gum_slice_x = [v.x for v in side_full if abs(v.y - slice_y) < 1.5]

        if len(gum_slice_x) >= 10:
            gum_min_x = min(gum_slice_x)
            gum_max_x = max(gum_slice_x)
            molar_center_x = (gum_min_x + gum_max_x) * 0.5
            auto_radius = (gum_max_x - gum_min_x) * 0.5
        else:
            end_tooth_pts = [v for v in rear_pts if abs(v.y - distal_y) <= 7.0]
            molar_center_x = sum(v.x for v in end_tooth_pts) / len(end_tooth_pts)
            auto_radius = 6.8

        molar_center_y = distal_y - molar_dir * (auto_radius - distal_margin)
        cut_centers.append((molar_center_x, molar_center_y, auto_radius))

        box_w = auto_radius * 4.5
        box_d = y_span * 0.7

        bm_box = bmesh.new()
        bmesh.ops.create_cube(bm_box, size=1.0)
        box_mesh = bpy.data.meshes.new(f"TrimBox_{idx}")
        bm_box.to_mesh(box_mesh)
        bm_box.free()

        box_obj = bpy.data.objects.new(f"TrimBox_{idx}", box_mesh)
        bpy.context.collection.objects.link(box_obj)
        box_obj.scale = (box_w, box_d, base_cut_height)
        box_obj.location = (molar_center_x, molar_center_y + molar_dir * (box_d * 0.5), base_cut_z_center)

        bm_cyl = bmesh.new()
        bmesh.ops.create_cone(
            bm_cyl,
            cap_ends=True,
            cap_tris=False,
            segments=128,
            radius1=auto_radius,
            radius2=auto_radius,
            depth=base_cut_height + 4.0,
            matrix=Matrix.Translation((molar_center_x, molar_center_y, base_cut_z_center))
        )
        cyl_mesh = bpy.data.meshes.new(f"ProtectCyl_{idx}")
        bm_cyl.to_mesh(cyl_mesh)
        bm_cyl.free()

        cyl_obj = bpy.data.objects.new(f"ProtectCyl_{idx}", cyl_mesh)
        bpy.context.collection.objects.link(cyl_obj)
        bpy.context.view_layer.update()

        mod_sub = box_obj.modifiers.new(name="HollowOut", type='BOOLEAN')
        mod_sub.operation = 'DIFFERENCE'
        mod_sub.object = cyl_obj
        mod_sub.solver = 'EXACT'
        bpy.context.view_layer.objects.active = box_obj
        bpy.ops.object.modifier_apply(modifier=mod_sub.name)

        bpy.data.objects.remove(cyl_obj, do_unlink=True)
        bpy.data.meshes.remove(cyl_mesh)

        mod_cut = obj.modifiers.new(name=f"CutDistal_{idx}", type='BOOLEAN')
        mod_cut.operation = 'DIFFERENCE'
        mod_cut.object = box_obj
        mod_cut.solver = 'EXACT'
        bpy.context.view_layer.objects.active = obj
        bpy.ops.object.modifier_apply(modifier=mod_cut.name)

        bpy.data.objects.remove(box_obj, do_unlink=True)
        bpy.data.meshes.remove(box_mesh)

    if len(cut_centers) == 2:
        if (occlusal_dir > 0 and molar_dir > 0) or (occlusal_dir < 0 and molar_dir < 0):
            heel_left = cut_centers[0]
            heel_right = cut_centers[1]
        else:
            heel_left = cut_centers[1]
            heel_right = cut_centers[0]

        heel_configs = [
            (left_label, heel_left),
            (right_label, heel_right)
        ]

        base_verts = [v for v in verts if abs(v.z - base_z) <= 0.45]

        for label_idx, (txt_str, (hx, hy, hrad)) in enumerate(heel_configs):
            if not txt_str:
                continue

            text_y = hy - molar_dir * 3.5
            local_base_pts = [
                v for v in base_verts
                if abs(v.y - text_y) <= 2.5 and abs(v.x - hx) <= hrad * 1.6
            ]

            if len(local_base_pts) >= 6:
                b_min_x = min(v.x for v in local_base_pts)
                b_max_x = max(v.x for v in local_base_pts)
                real_center_x = (b_min_x + b_max_x) * 0.5
                real_max_w = max(4.0, (b_max_x - b_min_x) - 3.2)

                z_vals = sorted(v.z for v in local_base_pts)
                if occlusal_dir > 0:
                    local_base_z = z_vals[int(len(z_vals) * 0.1)]
                else:
                    local_base_z = z_vals[int(len(z_vals) * 0.9)]
            else:
                real_center_x = hx
                real_max_w = hrad * 1.4
                local_base_z = base_z

            txt_cutter = create_3d_text_cutter(
                text_str=txt_str,
                center_xy=(real_center_x, text_y),
                local_base_z=local_base_z,
                occlusal_dir=occlusal_dir,
                molar_dir=molar_dir,
                max_width=real_max_w,
                text_size=TEXT_SIZE_MM,
                depth=ENGRAVE_DEPTH_MM
            )

            if txt_cutter:
                mod_txt = obj.modifiers.new(name=f"Engrave_{label_idx}", type='BOOLEAN')
                mod_txt.operation = 'DIFFERENCE'
                mod_txt.object = txt_cutter
                mod_txt.solver = 'EXACT'
                bpy.context.view_layer.objects.active = obj
                bpy.ops.object.modifier_apply(modifier=mod_txt.name)

                txt_mesh = txt_cutter.data
                bpy.data.objects.remove(txt_cutter, do_unlink=True)
                bpy.data.meshes.remove(txt_mesh)

        log_step(f"   -> Đã khắc đáy: Trái='{left_label}' | Phải='{right_label}'")

    if cut_centers and voxel_size > 0:
        log_step("   -> Đang Remesh Voxel & làm mịn...")
        remesh_mod = obj.modifiers.new(name="CleanVoxel", type='REMESH')
        remesh_mod.mode = 'VOXEL'
        remesh_mod.voxel_size = voxel_size
        remesh_mod.use_smooth_shade = False
        bpy.context.view_layer.objects.active = obj
        bpy.ops.object.modifier_apply(modifier=remesh_mod.name)

        if smooth_repeat > 0:
            cs_mod = obj.modifiers.new(name="DeVoxelSmooth", type='CORRECTIVE_SMOOTH')
            cs_mod.factor = 0.6
            cs_mod.iterations = smooth_repeat
            cs_mod.smooth_type = 'LENGTH_WEIGHTED'
            cs_mod.use_only_smooth = True
            bpy.context.view_layer.objects.active = obj
            bpy.ops.object.modifier_apply(modifier=cs_mod.name)

        if gum_smooth_repeat > 0:
            bpy.context.view_layer.objects.active = obj
            obj.select_set(True)
            bpy.ops.object.mode_set(mode='EDIT')
            bpy.ops.mesh.select_mode(type="VERT")
            bpy.ops.mesh.select_all(action='DESELECT')

            bm = bmesh.from_edit_mesh(obj.data)
            gum_z_low = min_z + 0.8 if occlusal_dir > 0 else max_z - z_span * GUM_HEIGHT_RATIO
            gum_z_high = min_z + z_span * GUM_HEIGHT_RATIO if occlusal_dir > 0 else max_z - 0.8

            for v in bm.verts:
                v_world = obj.matrix_world @ v.co
                if gum_z_low <= v_world.z <= gum_z_high:
                    v.select = True
                else:
                    for (cx, cy, rad) in cut_centers:
                        if (molar_dir > 0 and v_world.y >= cy) or \
                           (molar_dir < 0 and v_world.y <= cy):
                            dist_xy = math.hypot(v_world.x - cx, v_world.y - cy)
                            if abs(dist_xy - rad) <= 1.2 and abs(v_world.z - base_z) > 0.8:
                                v.select = True

            bm.select_flush(True)
            bmesh.update_edit_mesh(obj.data)

            bpy.ops.mesh.vertices_smooth(factor=0.65, repeat=gum_smooth_repeat)
            bpy.ops.object.mode_set(mode='OBJECT')

    # Khắc sau khi làm mịn để rãnh không bị làm mờ
    if trimline and trimline_depth > 0:
        engrave_trimline(obj, trimline, trimline_depth)
        log_step(f"   -> Đã khắc đường cắt khay, sâu {trimline_depth:g} mm")

    if target_tris > 0:
        current_tris = sum(len(p.vertices) - 2 for p in obj.data.polygons)
        if current_tris > target_tris:
            log_step(f"   -> Đang tối ưu lưới ({current_tris} -> ~{target_tris} tam giác)...")
            ratio = target_tris / current_tris
            dec_mod = obj.modifiers.new(name="OptimizeSize", type='DECIMATE')
            dec_mod.decimate_type = 'COLLAPSE'
            dec_mod.ratio = ratio
            dec_mod.use_collapse_triangulate = True
            bpy.context.view_layer.objects.active = obj
            bpy.ops.object.modifier_apply(modifier=dec_mod.name)

    remove_fragments(obj)

    if len(cut_centers) < 2:
        return f"Chỉ cắt được {len(cut_centers)}/2 bên, chưa khắc mã"
    return None


# ==========================================
# 4. MỞ SCULPTING & CHẠY HÀNG LOẠT
# ==========================================
def attach_script_to_text_editor_and_sculpt(script_path):
    try:
        if "Sculpt" in bpy.data.workspaces:
            bpy.context.window.workspace = bpy.data.workspaces["Sculpt"]

        text_name = os.path.basename(script_path)
        txt_block = bpy.data.texts.get(text_name) or bpy.data.texts.new(text_name)
        with open(script_path, "r", encoding="utf-8") as f:
            txt_block.from_string(f.read())

        for area in bpy.context.screen.areas:
            if area.type == 'TEXT_EDITOR':
                area.spaces.active.text = txt_block
                break
    except Exception as exc:
        print(f"Không thể tự động mở Sculpting UI: {exc}", flush=True)


def batch_process_stl():
    os.makedirs(OUTPUT_FOLDER, exist_ok=True)
    tasks = discover_tasks(INPUT_FOLDERS, OUTPUT_FOLDER)
    all_tasks = tasks
    groups = plan_merges(tasks, MERGE_OPTIONS["STEPS"]) if MERGE_OPTIONS else []
    if DONE_FILE and SKIP_DONE:
        done = find_done(tasks, DONE_FILE, RUN_SETTINGS)
        tasks = [t for t in tasks if t[1] not in done]
    # File bỏ qua vẫn được đo lại, vì có thể đã chỉnh tay hoặc đổi ngưỡng
    skipped = [t for t in all_tasks if t not in tasks] if CHECK_OPTIONS else []
    total = len(tasks) + len(skipped) + len(groups)

    if total == 0:
        write_progress(0, 0, "Không có file 'Processed' .stl nào cần xử lý!", status="error")
        return

    write_progress(0, total, f"Có {len(tasks)} file STL cần xử lý, {len(groups)} file cần gộp. Bắt đầu...", status="running")
    exported_list = []
    failed_count = 0
    problems = []
    good_outputs = set()
    ratings = {}

    for idx, task in enumerate(tasks, 1):
        in_path, out_path, filename, left_label, right_label, base = task
        rel_in_path = os.path.relpath(in_path, os.path.dirname(os.path.abspath(base)))
        write_progress(
            idx - 1, total,
            f"[{idx}/{total}] Đang xử lý: {filename} | Mã ca: {left_label} | Hàm: {right_label}",
            status="running",
            output_files=exported_list
        )
        try:
            clear_scene()
            os.makedirs(os.path.dirname(out_path), exist_ok=True)
            signature = task_signature(task, RUN_SETTINGS)

            bpy.ops.wm.stl_import(filepath=in_path)
            imported_objs = [o for o in bpy.context.scene.objects if o.type == 'MESH']

            if imported_objs:
                obj = imported_objs[0]
                trimline = read_trimline(in_path)
                spikes, spikes_left = remove_gum_spikes(obj, trimline)
                warning = trim_and_smooth_arch(
                    obj=obj,
                    left_label=left_label,
                    right_label=right_label,
                    distal_margin=DISTAL_MARGIN_MM,
                    voxel_size=VOXEL_SIZE_MM,
                    smooth_repeat=SMOOTH_REPEAT,
                    gum_smooth_repeat=GUM_SMOOTH_REPEAT,
                    target_tris=TARGET_TRIANGLES,
                    step_log=lambda m: write_progress(idx - 1, total, m, status="running", output_files=exported_list),
                    trimline=trimline,
                    trimline_depth=TRIMLINE_DEPTH_MM
                )

                bpy.ops.object.select_all(action='DESELECT')
                obj.select_set(True)
                bpy.context.view_layer.objects.active = obj

                # Xóa ghi nhớ trước khi ghi đè, để nếu bị dừng giữa chừng thì file dở không bị coi là xong.
                if DONE_FILE:
                    forget_done(DONE_FILE, task)
                old_mtime = os.stat(out_path).st_mtime_ns if os.path.exists(out_path) else None
                bpy.ops.wm.stl_export(filepath=out_path, export_selected_objects=True, ascii_format=False)
                if os.stat(out_path).st_mtime_ns == old_mtime:
                    raise RuntimeError("Không ghi đè được file đầu ra (đang bị khóa hoặc chỉ đọc)")
                size_mb = os.path.getsize(out_path) / (1024 * 1024)
                msg = f"[{idx}/{total}] Hoàn tất: {out_path} ({size_mb:.2f} MB)"
                if spikes:
                    msg += f" | Đã xóa {spikes} gai ở vùng lợi"
                exported_list.append(out_path)
                if warning:
                    problems.append({"file": rel_in_path, "reason": warning})
                    msg = f"[{idx}/{total}] CẦN KIỂM TRA: {out_path} - {warning}"
                else:
                    good_outputs.add(out_path)
                    reasons = []
                    no_line = TRIMLINE_DEPTH_MM > 0 and not trimline
                    if no_line:
                        reasons.append("Chưa khắc đường cắt: không có file Trimline")
                        msg += f" | {reasons[-1]}"
                    if spikes_left:
                        reasons.append(f"Có {spikes_left} gai ở vùng răng, tool không tự sửa: cần xem lại mẫu")
                        msg += f" | {reasons[-1]}"
                    try:
                        # Thiếu đường cắt thì không ghi nhớ, để lần sau làm lại khi đã có file Trimline
                        if DONE_FILE and not no_line:
                            mark_done(DONE_FILE, task, signature)
                    except OSError as exc:
                        print(f"Không ghi nhớ được file đã xong, lần sau sẽ làm lại: {exc}", flush=True)
                    if CHECK_OPTIONS:
                        text, reason, ratings[out_path] = check_deviation(task)
                        msg += f" | {text}"
                        if reason:
                            reasons.append(reason)
                    if reasons:
                        problems.append({"file": rel_in_path, "reason": "; ".join(reasons)})
                write_progress(idx, total, msg, status="running", output_files=exported_list)
            else:
                failed_count += 1
                problems.append({"file": rel_in_path, "reason": "Không có mesh trong file"})
                write_progress(idx, total, f"[{idx}/{total}] Cảnh báo: Không có mesh trong {filename}", status="running", output_files=exported_list)
        except Exception as item_err:
            failed_count += 1
            problems.append({"file": rel_in_path, "reason": f"Lỗi: {str(item_err).strip()}"})
            write_progress(idx, total, f"[{idx}/{total}] Lỗi file {filename}: {item_err}", status="running", output_files=exported_list)

    for idx, task in enumerate(skipped, len(tasks) + 1):
        text, reason, ratings[task[1]] = check_deviation(task)
        if reason:
            rel_in_path = os.path.relpath(task[0], os.path.dirname(os.path.abspath(task[5])))
            problems.append({"file": rel_in_path, "reason": reason})
        write_progress(idx, total, f"[{idx}/{total}] Đã xong từ trước: {task[2]} | {text}", output_files=exported_list)

    if groups and DONE_FILE and SKIP_DONE:
        good_outputs |= find_done(all_tasks, DONE_FILE, RUN_SETTINGS)
    for idx, group in enumerate(groups, len(tasks) + len(skipped) + 1):
        name = os.path.relpath(group["out_path"], OUTPUT_FOLDER)
        write_progress(idx - 1, total, f"[{idx}/{total}] Đang gộp: {name}", output_files=exported_list)
        bad = [t[2] for t, _, _ in group["members"] if t[1] not in good_outputs]
        reason = group["error"] or ("Chưa gộp vì file lỗi hoặc chưa cắt được: " + ", ".join(bad) if bad else None)
        created = False
        if not reason:
            try:
                reason = merge_models([(t[1], c, r) for t, c, r in group["members"]], group["out_path"], MERGE_OPTIONS)
                created = True
            except Exception as merge_err:
                reason = f"Lỗi khi gộp: {merge_err}"
        if created:
            image_path = os.path.splitext(group["out_path"])[0] + ".png"
            try:
                if os.path.exists(image_path):  # không để ảnh cũ đi kèm file gộp mới
                    os.remove(image_path)
                render_preview(group["out_path"], image_path, MERGE_OPTIONS["ANGLE_DEG"])
            except Exception as image_err:
                print(f"Không tạo được ảnh xem nhanh: {image_err}", flush=True)
            failed = [t[2] for t, _, _ in group["members"] if ratings.get(t[1]) == "Không đạt"]
            if failed:
                reason = "; ".join(filter(None, [reason, "Đã gộp nhưng có file không đạt độ lệch: " + ", ".join(failed)]))
        if reason:
            failed_count += not created
            # File gộp của lần chạy trước không còn khớp với các file lẻ
            if not created and os.path.exists(group["out_path"]):
                reason += " (file gộp đang có là bản cũ, không nên in)"
            problems.append({"file": name, "reason": reason})
            msg = f"[{idx}/{total}] CẦN KIỂM TRA: {name} - {reason}"
        else:
            msg = f"[{idx}/{total}] Đã gộp {len(group['members'])} hàm: {name}"
            if group["missing"]:
                msg += f" (không có {', '.join(group['missing'])})"
        write_progress(idx, total, msg, output_files=exported_list)

    if OPEN_SCULPT_UI and exported_list and bpy.app.background:
        latest_stl = exported_list[-1]
        gui_cmd = [
            bpy.app.binary_path,
            "--python-expr",
            (
                "import bpy, os; "
                "bpy.ops.object.select_all(action='SELECT'); bpy.ops.object.delete(); "
                f"bpy.ops.wm.stl_import(filepath={latest_stl!r}); "
                "ws = bpy.data.workspaces.get('Sculpt'); "
                "(setattr(bpy.context.window, 'workspace', ws) if ws else None); "
                f"p = {os.path.abspath(__file__)!r}; "
                "tb = bpy.data.texts.get(os.path.basename(p)) or bpy.data.texts.new(os.path.basename(p)); "
                "tb.from_string(open(p, encoding='utf-8').read()); "
                "[setattr(a.spaces.active, 'text', tb) for a in bpy.context.screen.areas if a.type == 'TEXT_EDITOR']"
            )
        ]
        subprocess.Popen(gui_cmd)
    elif OPEN_SCULPT_UI and exported_list:
        clear_scene()
        bpy.ops.wm.stl_import(filepath=exported_list[-1])
        attach_script_to_text_editor_and_sculpt(__file__)

    final_msg = f"ĐÃ CHẠY HẾT! Thành công: {total - len(problems)}/{total}"
    if failed_count:
        final_msg += f" | Lỗi/Bỏ qua: {failed_count}"
    if len(problems) > failed_count:
        final_msg += f" | Cần kiểm tra: {len(problems) - failed_count}"
    write_progress(total, total, final_msg, status="done", output_files=exported_list, problems=problems)


if __name__ == "__main__":
    try:
        batch_process_stl()
    except Exception as e:
        write_progress(0, 0, f"Lỗi khi chạy Blender: {e}", status="error")
        raise
