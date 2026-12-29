import os
import re
import shutil
import tempfile
import zipfile
from flask import Flask, abort, jsonify, render_template, request, send_file, send_from_directory

app = Flask(__name__)
UPLOAD_FOLDER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "uploads")
os.makedirs(UPLOAD_FOLDER, exist_ok=True)

app.config.update(
    UPLOAD_FOLDER=UPLOAD_FOLDER,
    MAX_CONTENT_LENGTH=2 * 1024 * 1024 * 1024  # 2 GB
)

# ---------- Вспомогательные функции ----------

def safe_join(base, *paths):
    base = os.path.abspath(base)
    final = os.path.abspath(os.path.join(base, *paths))
    if final != base and not final.startswith(base + os.sep):
        raise ValueError("Недопустимый путь")
    return final

def safe_filename(filename):
    """Очищает имя файла от опасных символов, сохраняя кириллицу и пробелы."""
    name = os.path.basename(filename)
    name = re.sub(r"[^\w\s.\-]", "", name, flags=re.UNICODE).strip()
    return name if name not in ("", ".", "..") else ""

def clean_relative_path(relative_path):
    """Разбивает путь на безопасные компоненты с поддержкой кириллицы."""
    parts = [safe_filename(p) for p in relative_path.replace("\\", "/").split("/")]
    return [p for p in parts if p]

def save_uploaded_file(file):
    if not file or not file.filename:
        return False
    parts = clean_relative_path(file.filename)
    if not parts:
        return False

    dest = safe_join(app.config["UPLOAD_FOLDER"], *parts)
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    file.save(dest)
    return True

def extract_zip(archive_file):
    archive_name = safe_filename(archive_file.filename)
    if not archive_name.lower().endswith(".zip"):
        raise ValueError("поддерживаются только .zip")

    folder_name = os.path.splitext(archive_name)[0] or "archive"
    target_dir = safe_join(app.config["UPLOAD_FOLDER"], folder_name)
    os.makedirs(target_dir, exist_ok=True)

    count = 0
    with zipfile.ZipFile(archive_file) as zf:
        for member in zf.infolist():
            # Исправляем кодировку кириллицы (актуально для архивов, созданных в Windows)
            raw_name = member.filename
            if not (member.flag_bits & 0x800):
                try:
                    raw_name = raw_name.encode("cp437").decode("cp866")
                except (UnicodeEncodeError, UnicodeDecodeError):
                    pass

            parts = clean_relative_path(raw_name)
            if not parts:
                continue

            member_path = safe_join(target_dir, *parts)
            if member.is_dir():
                os.makedirs(member_path, exist_ok=True)
            else:
                os.makedirs(os.path.dirname(member_path), exist_ok=True)
                with zf.open(member) as src, open(member_path, "wb") as dst:
                    shutil.copyfileobj(src, dst)
                count += 1
    return count

def build_tree(path, recursive=True):
    root = app.config["UPLOAD_FOLDER"]
    name = "uploads" if path == root else os.path.basename(path)
    node = {
        "name": name,
        "path": os.path.relpath(path, root),
        "type": "directory",
        "children": []
    }

    for entry in sorted(os.listdir(path)):
        full = os.path.join(path, entry)
        if os.path.isdir(full):
            child = build_tree(full, recursive) if recursive else {
                "name": entry, "path": os.path.relpath(full, root), "type": "directory"
            }
            node["children"].append(child)
        else:
            node["children"].append({
                "name": entry,
                "path": os.path.relpath(full, root),
                "type": "file",
                "size": os.path.getsize(full),
            })
    return node

def send_as_zip(path):
    arcname = os.path.basename(path)
    tmp = tempfile.SpooledTemporaryFile(max_size=10 * 1024 * 1024)

    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as zf:
        if os.path.isfile(path):
            zf.write(path, arcname=arcname)
        else:
            for root, _, files in os.walk(path):
                for fname in files:
                    full = os.path.join(root, fname)
                    rel = os.path.relpath(full, path)
                    zf.write(full, arcname=os.path.join(arcname, rel))

    tmp.seek(0)
    return send_file(tmp, mimetype="application/zip", as_attachment=True, download_name=f"{arcname}.zip")

# ---------- Эндпоинты ----------

@app.route("/upload", methods=["POST"])
def upload():
    files = request.files.getlist("folder") + request.files.getlist("files")
    archives = [a for a in request.files.getlist("archive") if a.filename]
    auto_extract = request.args.get("extract") == "1"

    if not files and not archives:
        return jsonify({"error": "Не передано ни одного файла"}), 400

    saved_files, saved_archives, errors = 0, 0, []

    for f in files:
        try:
            if auto_extract and f.filename.lower().endswith(".zip"):
                saved_files += extract_zip(f)
                saved_archives += 1
            else:
                saved_files += int(save_uploaded_file(f))
        except Exception as e:
            errors.append(f"{f.filename}: {e}")

    for a in archives:
        try:
            saved_files += extract_zip(a)
            saved_archives += 1
        except Exception as e:
            errors.append(f"{a.filename}: {e}")

    return jsonify({
        "status": "ok",
        "saved_files": saved_files,
        "saved_archives": saved_archives,
        "errors": errors,
    }), 201

@app.route("/files", methods=["GET"])
def list_files():
    is_tree = request.args.get("tree") == "1"
    tree = build_tree(app.config["UPLOAD_FOLDER"], recursive=is_tree)
    return jsonify(tree if is_tree else {"items": tree["children"]})

@app.route("/download/<path:name>", methods=["GET"])
def download(name):
    try:
        target = safe_join(app.config["UPLOAD_FOLDER"], name)
    except ValueError:
        abort(400)

    if not os.path.exists(target):
        abort(404)

    if os.path.isfile(target) and request.args.get("format") != "zip":
        return send_from_directory(os.path.dirname(target), os.path.basename(target), as_attachment=True)

    return send_as_zip(target)

@app.route("/", methods=["GET"])
def index():
    return render_template("index.html")

@app.errorhandler(413)
def too_large(e):
    return jsonify({"error": "Превышен лимит размера запроса"}), 413

@app.errorhandler(404)
def not_found(e):
    return jsonify({"error": "Не найдено"}), 404

if __name__ == "__main__":
    app.run(debug=True, host="0.0.0.0", port=5000)
