"""Copy engine for workspace archives.

The archive copy skips Python virtual environments (they are re-creatable from
their package list), keeps going past files that cannot be copied, and stops
the whole operation on storage-level errors, because every later student would
fail the same way.
"""
import contextvars
import errno
import json
import os
import re
import stat
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

ARCHIVE_MANIFEST = ".jcode-archive.json"
MANIFEST_LIST_LIMIT = 200

_STORAGE_ERRNOS = {
    errno.ENOSPC: "no_space",
    errno.EDQUOT: "no_space",
    errno.EROFS: "read_only_storage",
    errno.ESTALE: "stale_storage_handle",
    errno.EIO: "storage_io_error",
}
for _name in ("ENOTCONN", "ETIMEDOUT", "EHOSTDOWN", "EHOSTUNREACH", "ENETDOWN", "ENETUNREACH", "ENOLINK"):
    if hasattr(errno, _name):
        _STORAGE_ERRNOS[getattr(errno, _name)] = "storage_unreachable"


class StorageFailure(Exception):
    """A storage-level failure that would repeat for every remaining student."""

    def __init__(self, code: str, detail: str = ""):
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail


def storage_failure_code(error: OSError) -> Optional[str]:
    return _STORAGE_ERRNOS.get(error.errno)


# Set per student by the batch runner so the copy can report progress and
# confirm it still owns the operation lease before publishing a result.
PROGRESS: contextvars.ContextVar = contextvars.ContextVar("workspace_copy_progress", default=None)
FENCE: contextvars.ContextVar = contextvars.ContextVar("workspace_copy_fence", default=None)
REPORTS: contextvars.ContextVar = contextvars.ContextVar("workspace_copy_reports", default=None)


def report_progress(files: int = 0, size: int = 0) -> None:
    callback = PROGRESS.get()
    if callback is not None:
        callback(files, size)


def check_fence() -> None:
    fence = FENCE.get()
    if fence is not None:
        fence()


@dataclass
class CopyReport:
    files: int = 0
    bytes: int = 0
    symlinks: int = 0
    directories: int = 0
    excluded_virtualenvs: List[Dict] = field(default_factory=list)
    skipped_special_files: List[str] = field(default_factory=list)
    vanished: List[str] = field(default_factory=list)
    failed: List[Dict[str, str]] = field(default_factory=list)

    @property
    def partial(self) -> bool:
        return bool(self.failed)

    def manifest(self) -> Dict:
        return {
            "version": 1,
            "created_at": int(time.time()),
            "copied_files": self.files,
            "copied_bytes": self.bytes,
            "excluded_virtualenvs": [
                {key: value for key, value in venv.items() if key != "packages"}
                for venv in self.excluded_virtualenvs
            ],
            "skipped_special_files": self.skipped_special_files[:MANIFEST_LIST_LIMIT],
            "vanished_files": len(self.vanished),
            "failed_files": self.failed[:MANIFEST_LIST_LIMIT],
            "failed_file_count": len(self.failed),
            "partial": self.partial,
        }


VENV_MARKER = "pyvenv.cfg"
ROOT_VENV_NOTE = "jcode-venv.requirements.txt"
ACTIVITY_EVERY = 1000
LARGE_FILE_BYTES = 256 * 1024 ** 2
COPY_CHUNK_BYTES = 8 * 1024 ** 2


def is_virtualenv(path: Path) -> bool:
    try:
        return (path / VENV_MARKER).is_file()
    except OSError:
        return False


_INTERPRETER_DIR = re.compile(r"python[0-9]+(\.[0-9]+)?t?")


def _only_python_children(directory: Path) -> bool:
    """True when ``directory`` holds only interpreter directories (python3.12, site-packages)."""
    try:
        entries = list(os.scandir(directory))
    except OSError:
        return False
    return all(
        entry.is_dir(follow_symlinks=False)
        and (_INTERPRETER_DIR.fullmatch(entry.name) or entry.name in ("site", "site-packages"))
        for entry in entries
    )


def virtualenv_managed_entries(path: Path) -> frozenset:
    """Names directly below ``path`` that the virtualenv tooling owns.

    Empty unless ``path`` is a virtualenv. Only the marker, the interpreter
    scripts and the installed packages are listed: anything else a student keeps
    inside the virtualenv directory (code, data, notes) is copied like any file.
    """
    if not is_virtualenv(path):
        return frozenset()
    managed = {VENV_MARKER}
    for name in ("bin", "Scripts"):
        candidate = path / name
        try:
            if (candidate.is_dir() and not candidate.is_symlink()
                    and any((candidate / script).is_file()
                            for script in ("activate", "activate.bat", "Activate.ps1"))):
                managed.add(name)
        except OSError:
            continue
    for name in ("lib", "lib64", "Lib", "include", "Include"):
        candidate = path / name
        try:
            if candidate.is_symlink():
                if os.readlink(candidate) in ("lib", "./lib"):
                    managed.add(name)
            elif candidate.is_dir() and _only_python_children(candidate):
                managed.add(name)
        except OSError:
            continue
    return frozenset(managed)


def report_activity(counter: List[int]) -> None:
    """Count one unit of slow, file-less work and signal liveness every ACTIVITY_EVERY units."""
    counter[0] += 1
    if counter[0] % ACTIVITY_EVERY == 0:
        report_progress(0, 0)


def _delete_bottom_up(path: Path, counter: List[int]) -> None:
    for current, directories, files in os.walk(path, topdown=False):
        for name in files:
            try:
                os.unlink(os.path.join(current, name))
            except OSError:
                pass
            report_activity(counter)
        for name in directories:
            child = os.path.join(current, name)
            try:
                if os.path.islink(child):
                    os.unlink(child)
                else:
                    os.rmdir(child)
            except OSError:
                pass
            report_activity(counter)
    try:
        os.rmdir(path)
    except OSError:
        pass


def _restore_owner_access(path: Path, counter: List[int]) -> None:
    """Give every directory below ``path`` back owner rwx (students can chmod their own folders)."""
    stack = [str(path)]
    while stack:
        current = stack.pop()
        try:
            mode = os.lstat(current).st_mode
            if stat.S_ISDIR(mode) and (mode & 0o700) != 0o700:
                os.chmod(current, stat.S_IMODE(mode) | 0o700)
            entries = list(os.scandir(current))
        except OSError:
            continue
        for entry in entries:
            report_activity(counter)
            if entry.is_dir(follow_symlinks=False):
                stack.append(entry.path)


def remove_tree(path: Path) -> bool:
    """Delete ``path`` bottom-up while reporting liveness; True when it is gone."""
    counter = [0]
    if path.is_symlink() or not path.is_dir():
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            return False
        return True
    _delete_bottom_up(path, counter)
    if os.path.lexists(path):
        _restore_owner_access(path, counter)
        _delete_bottom_up(path, counter)
    return not os.path.lexists(path)


def _dist_name_version(stem: str) -> Optional[Tuple[str, str]]:
    # "name-version" with any "-" inside the name or version escaped to "_".
    name, separator, version = stem.partition("-")
    if not separator or not name or not version:
        return None
    return name, version.split("-py", 1)[0]


def read_virtualenv(path: Path) -> Dict:
    """Return the Python version and installed distributions of a virtualenv."""
    python = ""
    try:
        for line in (path / "pyvenv.cfg").read_text(encoding="utf-8", errors="replace").splitlines():
            key, _, value = line.partition("=")
            if key.strip() in ("version", "version_info") and not python:
                python = value.strip()
    except OSError:
        pass
    packages = set()
    for site_packages in path.glob("lib*/python*/site-packages"):
        try:
            entries = list(os.scandir(site_packages))
        except OSError:
            continue
        for entry in entries:
            for suffix in (".dist-info", ".egg-info"):
                if entry.name.endswith(suffix):
                    parsed = _dist_name_version(entry.name[: -len(suffix)])
                    if parsed:
                        packages.add(f"{parsed[0]}=={parsed[1]}")
    return {"python": python, "packages": sorted(packages, key=str.lower)}


def estimate_tree(source: Path, exclude_virtualenvs: bool = True) -> Tuple[int, int]:
    """Bytes and entries a copy of ``source`` would need, skipping virtualenvs."""
    total_bytes = 0
    entries = 1
    counter = [0]
    stack = [source]
    while stack:
        current = stack.pop()
        try:
            iterator = list(os.scandir(current))
        except FileNotFoundError:
            continue
        except OSError as error:
            code = storage_failure_code(error)
            if code:
                raise StorageFailure(code, "estimate") from error
            continue
        managed = virtualenv_managed_entries(current) if exclude_virtualenvs else frozenset()
        for entry in iterator:
            if entry.name in managed:
                continue
            entries += 1
            report_activity(counter)
            try:
                if entry.is_dir(follow_symlinks=False):
                    stack.append(Path(entry.path))
                elif entry.is_file(follow_symlinks=False):
                    total_bytes += entry.stat(follow_symlinks=False).st_size
            except FileNotFoundError:
                continue
            except OSError as error:
                code = storage_failure_code(error)
                if code:
                    raise StorageFailure(code, "estimate") from error
    return total_bytes, entries


def ensure_capacity(destination: Path, required_bytes: int, required_entries: int) -> None:
    """Fail before copying when the destination volume cannot hold the copy."""
    probe = destination
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    try:
        stats = os.statvfs(probe)
    except OSError as error:
        code = storage_failure_code(error)
        if code:
            raise StorageFailure(code, "statvfs") from error
        raise
    size = stats.f_blocks * stats.f_frsize
    free = stats.f_bavail * stats.f_frsize
    margin = max(
        int(os.getenv("WORKSPACE_ARCHIVE_FREE_MARGIN_BYTES", str(2 * 1024 ** 3))),
        int(size * float(os.getenv("WORKSPACE_ARCHIVE_FREE_MARGIN_RATIO", "0.05"))),
    )
    if free - margin < required_bytes:
        raise StorageFailure(
            "insufficient_space",
            f"need={required_bytes} free={free} margin={margin}",
        )
    if stats.f_files and stats.f_favail < required_entries + 1000:
        raise StorageFailure("insufficient_inodes", f"need={required_entries} free={stats.f_favail}")


def _record_error(report: CopyReport, relative: Path, error: OSError) -> None:
    code = storage_failure_code(error)
    if code:
        # No path in the detail: it ends up in logs and API answers.
        raise StorageFailure(code, "copy") from error
    report.failed.append({"path": str(relative), "error": error.strerror or type(error).__name__})


def _copy_directory(source: Path, destination: Path, relative: Path, report: CopyReport,
                    exclude_virtualenvs: bool) -> None:
    try:
        os.mkdir(destination)
    except OSError as error:
        _record_error(report, relative, error)
        return
    try:
        entries = sorted(os.scandir(source), key=lambda item: item.name)
    except FileNotFoundError:
        report.vanished.append(str(relative))
        return
    except OSError as error:
        _record_error(report, relative, error)
        return
    managed = virtualenv_managed_entries(source) if exclude_virtualenvs else frozenset()
    if managed:
        report.excluded_virtualenvs.append({"path": str(relative), **read_virtualenv(source)})
    for entry in entries:
        if entry.name in managed:
            continue
        child_relative = relative / entry.name
        child_destination = destination / entry.name
        try:
            if entry.is_symlink():
                os.symlink(os.readlink(entry.path), child_destination)
                report.symlinks += 1
            elif entry.is_dir(follow_symlinks=False):
                _copy_directory(Path(entry.path), child_destination, child_relative, report, exclude_virtualenvs)
            elif entry.is_file(follow_symlinks=False):
                size = _copy_file(entry.path, child_destination, entry.stat(follow_symlinks=False).st_size)
                report.files += 1
                report.bytes += size
            else:
                report.skipped_special_files.append(str(child_relative))
        except FileNotFoundError:
            _discard_failed_entry(entry, child_destination)
            report.vanished.append(str(child_relative))
        except OSError as error:
            _discard_failed_entry(entry, child_destination)
            _record_error(report, child_relative, error)
    try:
        shutil.copystat(source, destination, follow_symlinks=False)
    except OSError as error:
        if storage_failure_code(error):
            _record_error(report, relative, error)
    report.directories += 1


def _discard_failed_entry(entry: os.DirEntry, destination: Path) -> None:
    """Never leave a truncated file behind under the name of one that failed to copy."""
    try:
        if entry.is_dir(follow_symlinks=False) and not entry.is_symlink():
            return
        if destination.is_symlink() or destination.is_file():
            destination.unlink()
    except OSError:
        pass


def _copy_file(source: str, destination: Path, size: int) -> int:
    """copy2, but large files go in chunks so a long copy still shows progress."""
    if size < LARGE_FILE_BYTES:
        shutil.copy2(source, destination, follow_symlinks=False)
        report_progress(1, size)
        return size
    copied = reported = 0
    buffer = bytearray(COPY_CHUNK_BYTES)
    view = memoryview(buffer)
    with open(source, "rb") as reader, open(destination, "wb") as writer:
        while True:
            count = reader.readinto(buffer)
            if not count:
                break
            writer.write(view[:count])
            copied += count
            if copied - reported >= 8 * COPY_CHUNK_BYTES:
                report_progress(0, copied - reported)
                reported = copied
    shutil.copystat(source, destination, follow_symlinks=False)
    report_progress(1, copied - reported)
    return copied


def copy_tree(source: Path, destination: Path, exclude_virtualenvs: bool = True) -> CopyReport:
    """Copy ``source`` to the new directory ``destination`` and describe what was skipped."""
    report = CopyReport()
    _copy_directory(source, destination, Path("."), report, exclude_virtualenvs)
    if not destination.is_dir():
        raise OSError(errno.EIO, "archive destination was not created", str(destination))
    # copystat mirrors a student's read-only folder; our notes and markers still go in.
    mode = os.lstat(destination).st_mode
    if (mode & 0o700) != 0o700:
        os.chmod(destination, stat.S_IMODE(mode) | 0o700)
    write_archive_notes(destination, report)
    collector = REPORTS.get()
    if collector is not None:
        collector.append(report)
    return report


def _write_note(path: Path, text: str) -> None:
    try:
        path.write_text(text, encoding="utf-8")
    except PermissionError:
        # The copied folder kept a student's read-only mode; we own it, so open it up.
        mode = os.lstat(path.parent).st_mode
        os.chmod(path.parent, stat.S_IMODE(mode) | 0o700)
        path.write_text(text, encoding="utf-8")


def write_archive_notes(destination: Path, report: CopyReport) -> None:
    """Leave a package list per skipped virtualenv and a manifest of the copy."""
    for venv in report.excluded_virtualenvs:
        at_root = venv["path"] in (".", "")
        requirements = (destination / ROOT_VENV_NOTE if at_root
                        else destination / f"{venv['path']}.requirements.txt")
        venv["requirements"] = None
        if requirements.exists() or requirements.is_symlink() or not requirements.parent.is_dir():
            continue
        target = "." if at_root else venv["path"]
        lines = [
            f"# Packages of the virtualenv '{target}' (Python {venv['python'] or 'unknown'}).",
            "# Its interpreter and installed packages were not archived; your own files in it were.",
            "# Recreate it with:",
            f"#   python3 -m venv {target} && {target}/bin/pip install -r {requirements.name}",
            *venv["packages"],
        ]
        try:
            _write_note(requirements, "\n".join(lines) + "\n")
        except OSError as error:
            if storage_failure_code(error):
                raise StorageFailure(storage_failure_code(error), "notes") from error
            continue  # the manifest still names the virtualenv
        venv["requirements"] = str(requirements.relative_to(destination))
        venv["package_count"] = len(venv["packages"])
    (destination / ARCHIVE_MANIFEST).write_text(
        json.dumps(report.manifest(), ensure_ascii=False, indent=2), encoding="utf-8"
    )


def remove_stale_partials(destination: Path) -> None:
    """Delete leftovers of earlier interrupted copies of ``destination``."""
    parent = destination.parent
    if not parent.is_dir():
        return
    prefix = f".{destination.name}.partial"
    for candidate in parent.iterdir():
        if candidate.name.startswith(prefix):
            remove_tree(candidate)


def remove_moved_leftovers(source: Path) -> None:
    """Delete what an interrupted move left behind after its archive was published."""
    parent = source.parent
    if not parent.is_dir():
        return
    prefix = f".{source.name}.moved-"
    for candidate in parent.iterdir():
        if candidate.name.startswith(prefix) and not remove_tree(candidate):
            raise OSError(errno.EBUSY, "leftover of a moved source could not be removed")


def discard_moved_source(source: Path) -> None:
    """Take a moved source out of place at once, then delete it.

    The rename is atomic, so an interruption never leaves a half-deleted source
    where a retry would find it; the hidden leftover is removed by a later run.
    If the rename itself fails the source is deleted in place: a half-deleted
    source is still a subset of the published archive, so a retry finishes it.
    """
    trash = source.with_name(f".{source.name}.moved-{os.urandom(6).hex()}")
    try:
        source.rename(trash)
    except OSError:
        trash = source
    if not remove_tree(trash):
        # The archive is published; fail loudly so the leftover is retried, not forgotten.
        raise OSError(errno.EBUSY, "moved source could not be removed")


def is_complete_copy(source: Path, destination: Path, exclude_virtualenvs: bool = True) -> bool:
    """True when every file below ``source`` exists in ``destination`` with its size and mtime."""
    counter = [0]
    stack = [(source, destination)]
    while stack:
        current, target = stack.pop()
        try:
            entries = list(os.scandir(current))
        except FileNotFoundError:
            continue
        except OSError:
            return False
        managed = virtualenv_managed_entries(current) if exclude_virtualenvs else frozenset()
        for entry in entries:
            if entry.name in managed:
                continue
            report_activity(counter)
            copied = target / entry.name
            try:
                if entry.is_symlink():
                    if not copied.is_symlink():
                        return False
                elif entry.is_dir(follow_symlinks=False):
                    if copied.is_symlink() or not copied.is_dir():
                        return False
                    stack.append((Path(entry.path), copied))
                elif entry.is_file(follow_symlinks=False):
                    original = entry.stat(follow_symlinks=False)
                    duplicate = copied.lstat()
                    if (duplicate.st_size != original.st_size
                            or duplicate.st_mtime_ns // 10 ** 9 != original.st_mtime_ns // 10 ** 9):
                        return False
            except FileNotFoundError:
                if os.path.lexists(entry.path):
                    return False
            except OSError:
                return False
    return True


def partial_path(destination: Path, token: str) -> Path:
    return destination.with_name(f".{destination.name}.partial-{token}")


ProgressCallback = Callable[[int, int], None]


def prune_virtualenvs(root: Path) -> CopyReport:
    """Drop the tool-owned parts of virtualenvs below an already-moved archive.

    Same rule as the copy: the student's own files inside a virtualenv stay.
    """
    report = CopyReport()
    counter = [0]
    stack = [(root, Path("."))]
    while stack:
        current, relative = stack.pop()
        report_activity(counter)
        try:
            entries = list(os.scandir(current))
        except OSError as error:
            if storage_failure_code(error):
                raise StorageFailure(storage_failure_code(error), "prune") from error
            continue
        managed = virtualenv_managed_entries(current)
        if managed:
            report.excluded_virtualenvs.append({"path": str(relative), **read_virtualenv(current)})
        for entry in entries:
            if entry.name in managed:
                remove_tree(Path(entry.path))
            elif entry.is_dir(follow_symlinks=False) and not entry.is_symlink():
                stack.append((Path(entry.path), relative / entry.name))
    if report.excluded_virtualenvs:
        write_archive_notes(root, report)
    return report
