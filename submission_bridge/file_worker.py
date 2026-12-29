"""Read and update student files after the bridge drops to the student's UID."""

import json
import os
import stat
import sys
import tempfile
from pathlib import Path, PurePosixPath

import nbformat


MAX_NOTEBOOK_BYTES = 2_000_000
MAX_NOTEBOOKS = 50
MAX_SUBMISSION_BYTES = 10_000_000


def validate_notebook(content):
    if not isinstance(content, str) or len(content.encode("utf-8")) > MAX_NOTEBOOK_BYTES:
        raise ValueError("Model notebook is not text or exceeds the size limit")
    try:
        notebook = json.loads(content)
        if not isinstance(notebook, dict) or notebook.get("nbformat") != 4:
            raise ValueError("Expected a version 4 notebook object")
        nbformat.validate(notebook)
    except (ValueError, KeyError, TypeError, nbformat.validator.NotebookValidationError) as exc:
        raise ValueError("Model returned invalid notebook JSON") from exc


def safe_parts(value):
    path = PurePosixPath(value)
    if path.is_absolute() or not path.parts or any(p in (".", "..") for p in path.parts):
        raise ValueError(f"Unsafe relative path: {value!r}")
    return path.parts


def open_directory(parent, name):
    return os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)


def open_owned_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    if os.fstat(fd).st_uid != os.getuid():
        os.close(fd)
        raise ValueError("Submission directory does not belong to the student")
    return fd


def read_file(directory, name, limit):
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            raise ValueError(f"Not a student-owned regular file: {name}")
        if info.st_size > limit:
            raise ValueError(f"File exceeds size limit: {name}")
        with os.fdopen(fd, "rb") as stream:
            fd = -1
            data = stream.read(limit + 1)
        if len(data) > limit:
            raise ValueError(f"File exceeds size limit: {name}")
        return data
    finally:
        if fd != -1:
            os.close(fd)


def snapshot(path, expected_timestamp):
    root = open_owned_directory(path)
    notebooks = {}
    total = 0
    try:
        timestamp = read_file(root, "timestamp.txt", 1024).decode("utf-8")
        secret = read_file(root, "submission_secret.txt", 256)
        if timestamp != expected_timestamp or len(secret) != 128:
            raise ValueError("Submission completion files are incomplete or inconsistent")
        if any(c not in b"0123456789abcdef" for c in secret):
            raise ValueError("Invalid submission completion file")

        def visit(directory, prefix):
            nonlocal total
            for name in sorted(os.listdir(directory)):
                info = os.stat(name, dir_fd=directory, follow_symlinks=False)
                relative = f"{prefix}/{name}" if prefix else name
                if stat.S_ISLNK(info.st_mode):
                    raise ValueError(f"Symlink in submission: {relative}")
                if stat.S_ISDIR(info.st_mode):
                    child = open_directory(directory, name)
                    try:
                        if os.fstat(child).st_uid != os.getuid():
                            raise ValueError(f"Directory is not student-owned: {relative}")
                        visit(child, relative)
                    finally:
                        os.close(child)
                elif name.endswith(".ipynb"):
                    raw = read_file(directory, name, MAX_NOTEBOOK_BYTES)
                    total += len(raw)
                    if total > MAX_SUBMISSION_BYTES or len(notebooks) >= MAX_NOTEBOOKS:
                        raise ValueError("Submission exceeds notebook count or size limit")
                    notebook = nbformat.reads(raw.decode("utf-8"), as_version=4)
                    nbformat.validate(notebook)
                    notebooks[relative] = [
                        {"cell_type": cell.cell_type, "source": cell.source}
                        for cell in notebook.cells if cell.cell_type in ("code", "markdown")
                    ]

        visit(root, "")
        if not notebooks:
            raise ValueError("Submission contains no notebooks")
        return notebooks
    finally:
        os.close(root)


def deliver(home, assignment_path, notebook_path, content):
    validate_notebook(content)
    data = content.encode("utf-8")
    parts = safe_parts(assignment_path) + safe_parts(notebook_path)
    directory = os.open(home, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in parts[:-1]:
            next_directory = open_directory(directory, part)
            os.close(directory)
            directory = next_directory
        name = parts[-1]
        original = os.stat(name, dir_fd=directory, follow_symlinks=False)
        if not stat.S_ISREG(original.st_mode) or original.st_uid != os.getuid():
            raise ValueError("Target is not a student-owned regular file")
        if not original.st_mode & stat.S_IWUSR:
            raise PermissionError("Target notebook is read-only")
        raw = read_file(directory, name, MAX_NOTEBOOK_BYTES)
        if raw == data:
            return
        # /proc/self/fd keeps the temporary file in the same directory for atomic rename.
        fd, temp_path = tempfile.mkstemp(prefix=".submission-notebook-", dir=f"/proc/self/fd/{directory}")
        temp_name = Path(temp_path).name
        try:
            with os.fdopen(fd, "wb") as stream:
                os.fchmod(stream.fileno(), stat.S_IMODE(original.st_mode))
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp_name, name, src_dir_fd=directory, dst_dir_fd=directory)
        finally:
            try:
                os.unlink(temp_name, dir_fd=directory)
            except FileNotFoundError:
                pass
    finally:
        os.close(directory)


def main():
    request = json.load(sys.stdin)
    if request["operation"] == "snapshot":
        result = snapshot(request["path"], request["timestamp"])
        json.dump(result, sys.stdout)
    elif request["operation"] == "deliver":
        deliver(
            request["home"], request["assignment_path"], request["notebook"],
            request["content"],
        )
    else:
        raise ValueError("Unknown file operation")


if __name__ == "__main__":
    main()
