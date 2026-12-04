"""Validate and inspect the dedicated Git worktree for an authorized repair."""

from __future__ import annotations

from pathlib import Path
import os
import subprocess
from typing import Optional


REVIEW_MODE = "review"
FIX_MODE = "review-and-fix"


def add_review_mode_arguments(parser) -> None:
    parser.add_argument("--mode", choices=(REVIEW_MODE, FIX_MODE), default=REVIEW_MODE)
    parser.add_argument("--write-path", action="append", default=[],
                        help="File relative to --cd that the reviewer may edit (repeatable)")


def worktree_env(env: dict) -> dict:
    """Keep the peer's Git commands bound to its worktree and default index."""
    return {key: value for key, value in env.items() if not key.startswith("GIT_")}


def _is_within(path: Path, directory: Path) -> bool:
    """Match the directory by filesystem identity, even for a new child path."""
    try:
        directory_stat = directory.stat()
    except (FileNotFoundError, NotADirectoryError):
        # A registered worktree may be missing from disk.
        return path == directory or directory in path.parents

    for candidate in (path, *path.parents):
        try:
            if os.path.samestat(candidate.stat(), directory_stat):
                return True
        except (FileNotFoundError, NotADirectoryError):
            continue
    return False


class ReviewFix:
    def __init__(self, cd: str, write_paths: list, gate_paths: list, add_dirs: Optional[list] = None) -> None:
        self.worktree = Path(cd).resolve()
        if Path(os.fsdecode(self.git("rev-parse", "--show-toplevel").rstrip(b"\r\n"))).resolve() != self.worktree:
            raise ValueError("review-and-fix requires --cd to be the root of a dedicated Git worktree")
        git_dir = self._git_path("--git-dir")
        common_dir = self._git_path("--git-common-dir")
        if (git_dir == common_dir or git_dir.parent != common_dir / "worktrees"
                or self.git("rev-parse", "--abbrev-ref", "HEAD").strip() != b"HEAD"):
            raise ValueError("review-and-fix requires a dedicated detached Git linked worktree")
        self.lock_marker = str(git_dir / "cross-agent-review-fix")
        for item in gate_paths:
            if item is None:
                continue
            path = Path(item).resolve()
            if _is_within(path, self.worktree) or _is_within(path, common_dir):
                raise ValueError("gate state and report paths must be outside the reviewer worktree and Git metadata")
        other_worktrees = self._other_worktrees()
        for raw_dir in add_dirs or []:
            if not isinstance(raw_dir, str) or not raw_dir.strip():
                continue
            candidate_dir = Path(raw_dir)
            dir_path = (self.worktree / candidate_dir).resolve() if not candidate_dir.is_absolute() else candidate_dir.resolve()
            if _is_within(dir_path, common_dir) or _is_within(common_dir, dir_path):
                raise ValueError("--add-dir must not overlap Git metadata in review-and-fix mode")
            for other_wt in other_worktrees:
                if _is_within(dir_path, other_wt) or _is_within(other_wt, dir_path):
                    raise ValueError("--add-dir must not overlap the primary checkout or another worktree in review-and-fix mode")
        if not write_paths:
            raise ValueError("review-and-fix requires at least one --write-path")
        self.write_paths = set()
        for raw in write_paths:
            if not isinstance(raw, str) or not raw or any(ord(char) < 32 or ord(char) == 127 for char in raw):
                raise ValueError("--write-path must name a file without control characters")
            if raw.endswith(("/", "\\")):
                raise ValueError("--write-path must name a file path, not a directory")
            relative = Path(raw)
            if (relative.is_absolute() or not relative.parts or ".." in relative.parts
                    or any(part.casefold() == ".git" for part in relative.parts)):
                raise ValueError("--write-path must name a file relative to the reviewer worktree")
            current = self.worktree
            for idx, part in enumerate(relative.parts):
                candidate = current / part
                if candidate.is_symlink():
                    raise ValueError("--write-path must name a regular file path without symlinks")
                if candidate.exists():
                    if part not in os.listdir(current):
                        raise ValueError("--write-path case must match existing worktree paths")
                    if idx < len(relative.parts) - 1 and not candidate.is_dir():
                        raise ValueError("--write-path must name a regular file path without non-directory parents")
                else:
                    break
                current = candidate
            path = self.worktree / relative
            if path.is_symlink() or path.resolve() != path or (path.exists() and not path.is_file()):
                raise ValueError("--write-path must name a regular file path without symlinks")
            self.write_paths.add(relative.as_posix())
        self.base_commit = self.head()

    def _other_worktrees(self) -> list:
        output = self.git("worktree", "list", "--porcelain")
        others = []
        for raw_line in output.split(b"\n"):
            line = raw_line.rstrip(b"\r")
            if line.startswith(b"worktree "):
                wt_path = Path(os.fsdecode(line[len(b"worktree "):])).resolve()
                if wt_path != self.worktree:
                    others.append(wt_path)
        return others

    def git(self, *args: str) -> bytes:
        # Do not let an inherited Git override point checks at the primary index.
        env = worktree_env(os.environ)
        env.update(GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0")
        try:
            result = subprocess.run(
                ["git", "-C", str(self.worktree), *args],
                env=env, capture_output=True, check=True, timeout=10,
            )
        except (subprocess.SubprocessError, OSError) as exc:
            raise ValueError(f"unable to inspect the reviewer worktree using git {args[0]}") from exc
        return result.stdout

    def _git_path(self, flag: str) -> Path:
        output = self.git("rev-parse", flag)
        return (self.worktree / os.fsdecode(output.rstrip(b"\r\n"))).resolve()

    def head(self) -> str:
        return self.git("rev-parse", "--verify", "HEAD").decode("ascii").strip()

    def _changes(self) -> dict:
        output = self.git(
            "status", "--porcelain=v1", "-z", "--untracked-files=all", "--no-renames",
            "--ignore-submodules=none",
        )
        return {os.fsdecode(line[3:]): line[:2] for line in output.split(b"\0") if line}

    def check_baseline(self) -> None:
        if (self.head() != self.base_commit or self._changes()
                or self.git("rev-parse", "--abbrev-ref", "HEAD").strip() != b"HEAD"):
            raise ValueError("review-and-fix requires a clean, detached worktree at the reviewed snapshot")

    def inspect(self) -> tuple:
        changes = self._changes()
        summary = {
            "worktree": str(self.worktree),
            "base_commit": self.base_commit,
            "changed_paths": sorted(changes),
        }
        issue = None
        if (self.head() != self.base_commit
                or self.git("rev-parse", "--abbrev-ref", "HEAD").strip() != b"HEAD"):
            issue = "reviewer changed Git HEAD or attached the worktree to a branch"
        elif any(status != b"??" and (status[:1] != b" " or status[1:2] == b"A") for status in changes.values()):
            issue = "reviewer changed the Git index"
        else:
            outside = set(changes) - self.write_paths
            for file in set(changes) & self.write_paths:
                path = self.worktree / file
                if path.is_symlink() or path.resolve() != path or (path.exists() and not path.is_file()):
                    outside.add(file)
            if outside:
                issue = "reviewer changed paths outside the authorized file scope"
        return summary, issue

    @property
    def binding(self) -> dict:
        return {"mode": FIX_MODE, "worktree": str(self.worktree), "base_commit": self.base_commit,
                "write_paths": sorted(self.write_paths)}


def resolve_review_fix(
    mode: str,
    cd: Optional[str],
    write_paths: Optional[list],
    gate_paths: list,
    add_dirs: Optional[list] = None,
) -> Optional[ReviewFix]:
    if mode == REVIEW_MODE:
        if write_paths:
            raise ValueError("--write-path requires --mode review-and-fix")
        return None
    if mode != FIX_MODE or not cd:
        raise ValueError("review-and-fix requires an explicit --cd for the reviewer worktree")
    return ReviewFix(cd, write_paths or [], gate_paths, add_dirs=add_dirs)
