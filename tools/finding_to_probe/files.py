"""Byte-level input validation and immutable source materialization."""
from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat
import subprocess
import unicodedata

PACKAGE = Path(__file__).resolve().parent
REPO = PACKAGE.parents[1]
DOCS = REPO / "docs/plans/finding-to-probe"


class Blocked(Exception):
    """Untrusted inputs or incomplete evidence. Reasons never contain source data."""


def require(condition, reason):
    if not condition:
        raise Blocked(reason)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                      allow_nan=False).encode()


def digest(value):
    return sha(canonical(value))


def decode(data, *, allow_metrics=False):
    def unique(pairs):
        result = dict(pairs)
        require(len(result) == len(pairs), "duplicate_key")
        return result

    def invalid(_):
        raise Blocked("nonfinite_number")

    def metric(token):
        value = float(token)
        require(math.isfinite(value), "nonfinite_number")
        return value

    return json.loads(data.decode("utf-8"), object_pairs_hook=unique, parse_constant=invalid,
                      parse_float=metric if allow_metrics else invalid)


def regular(path):
    info = path.lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "not_regular")
    require(path.name.casefold() != "rounds.json", "review_state_forbidden")
    return info


def read(path):
    regular(path)
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        st = os.fstat(stream.fileno())
        require(stat.S_ISREG(st.st_mode) and st.st_nlink == 1, "not_regular")
        data = stream.read()
    now = regular(path)
    require(os.path.samestat(st, now) and st.st_mtime_ns == now.st_mtime_ns
            and st.st_size == now.st_size == len(data), "source_changed")
    return data


def load(path):
    return decode(read(path))


def write(path, data):
    path.parent.mkdir(exist_ok=True, parents=True)
    # Library calls may inherit a permissive umask. Tree copies restore the recorded mode separately.
    with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as stream:
        stream.write(data)


def absolute(value):
    path = Path(value)
    require(path.is_absolute() and ".." not in path.parts and path.resolve() == path,
            "unsafe_path")
    return path


def relative(name):
    require(name and not any(c in name for c in "\\\0\r\n*?[]") and
            all(part not in ("", ".", "..") and part.casefold() not in (".git", "rounds.json")
                for part in name.split("/")), "unsafe_path")
    return name


def distinct(paths):
    seen = {}
    for name in paths:
        path = Path(relative(name))
        for part in (path, *path.parents):
            key = unicodedata.normalize("NFC", str(part)).casefold()
            require(seen.setdefault(key, part) == part, "path_collision")


def separate(*roots):
    for i, path in enumerate(roots):
        for other in roots[:i]:
            require(not path.is_relative_to(other) and not other.is_relative_to(path), "nested_paths")


def _copy(dest, name, data, mode):
    require(mode in (0o600, 0o644, 0o700, 0o755), "unsafe_mode")
    if dest is not None:
        write(dest / name, data)
        (dest / name).chmod(mode)
    return [mode, sha(data)]


def snapshot(root, dest=None):
    require(root.is_dir() and not root.is_symlink(), "missing_tree")
    result = {}

    def visit(directory):
        for path in directory.iterdir():
            name = relative(path.relative_to(root).as_posix())
            require(not path.is_symlink(), "symlink")
            if path.is_dir():
                visit(path)
            else:
                result[name] = _copy(dest, name, read(path), stat.S_IMODE(regular(path).st_mode))

    visit(root)
    distinct(result)
    return result


def git_tree(root, ref, dest=None):
    """Read committed objects only. No checkout, filters, hooks or lazy object fetching."""
    require(re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", ref), "bad_ref")

    def git(*args):
        return subprocess.check_output(
            ["git", "--no-replace-objects", "-C", str(root), *args], stderr=subprocess.DEVNULL,
            env={"PATH": os.defpath, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
                 "GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": ""}, timeout=30)

    require(git("cat-file", "-t", ref).strip() == b"commit", "not_commit")
    result = {}
    for entry in git("ls-tree", "-rz", ref).split(b"\0")[:-1]:
        meta, name = entry.decode().split("\t", 1)
        mode, kind, oid = meta.split()
        require(mode in ("100644", "100755") and kind == "blob", "not_blob")
        result[relative(name)] = _copy(dest, name, git("cat-file", "blob", oid), int(mode[-3:], 8))
    distinct(result)
    return result


def runner_hash():
    paths = [*PACKAGE.glob("*.py"), DOCS / "gate_spec.schema.json", DOCS / "gate_receipt.schema.json"]
    parent_init = PACKAGE.parent / "__init__.py"
    if parent_init.exists():
        paths.append(parent_init)
    return digest({p.relative_to(REPO).as_posix(): sha(read(p)) for p in paths})
