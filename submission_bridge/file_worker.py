"""Read and update student files after the bridge drops to the student's UID."""

import json
import os
import stat
import sys
from pathlib import PurePosixPath

import nbformat


MAX_NOTEBOOK_BYTES = 2_000_000
MAX_NOTEBOOKS = 50
MAX_SUBMISSION_BYTES = 10_000_000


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
                    notebooks[relative] = None

        visit(root, "")
        if not notebooks:
            raise ValueError("Submission contains no notebooks")
        return notebooks
    finally:
        os.close(root)


def main():
    request = json.load(sys.stdin)
    if request["operation"] == "snapshot":
        result = snapshot(request["path"], request["timestamp"])
        json.dump(result, sys.stdout)
    else:
        raise ValueError("Unknown file operation")


if __name__ == "__main__":
    main()
