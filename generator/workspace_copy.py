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


def is_virtualenv(path: Path) -> bool:
    try:
        return (path / "pyvenv.cfg").is_file()
    except OSError:
        return False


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
        for entry in iterator:
            entries += 1
            try:
                if entry.is_dir(follow_symlinks=False):
                    if exclude_virtualenvs and is_virtualenv(Path(entry.path)):
                        continue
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
        raise StorageFailure(code, str(relative)) from error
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
    for entry in entries:
        child_relative = relative / entry.name
        child_destination = destination / entry.name
        try:
            if entry.is_symlink():
                os.symlink(os.readlink(entry.path), child_destination)
                report.symlinks += 1
            elif entry.is_dir(follow_symlinks=False):
                child_source = Path(entry.path)
                if exclude_virtualenvs and is_virtualenv(child_source):
                    report.excluded_virtualenvs.append(
                        {"path": str(child_relative), **read_virtualenv(child_source)}
                    )
                    continue
                _copy_directory(child_source, child_destination, child_relative, report, exclude_virtualenvs)
            elif entry.is_file(follow_symlinks=False):
                shutil.copy2(entry.path, child_destination, follow_symlinks=False)
                size = entry.stat(follow_symlinks=False).st_size
                report.files += 1
                report.bytes += size
                report_progress(1, size)
            else:
                report.skipped_special_files.append(str(child_relative))
        except FileNotFoundError:
            report.vanished.append(str(child_relative))
        except OSError as error:
            _record_error(report, child_relative, error)
    try:
        shutil.copystat(source, destination, follow_symlinks=False)
    except OSError as error:
        if storage_failure_code(error):
            _record_error(report, relative, error)
    report.directories += 1


def copy_tree(source: Path, destination: Path, exclude_virtualenvs: bool = True) -> CopyReport:
    """Copy ``source`` to the new directory ``destination`` and describe what was skipped."""
    report = CopyReport()
    _copy_directory(source, destination, Path("."), report, exclude_virtualenvs)
    if not destination.is_dir():
        raise OSError(errno.EIO, "archive destination was not created", str(destination))
    write_archive_notes(destination, report)
    collector = REPORTS.get()
    if collector is not None:
        collector.append(report)
    return report


def write_archive_notes(destination: Path, report: CopyReport) -> None:
    """Leave a package list per skipped virtualenv and a manifest of the copy."""
    for venv in report.excluded_virtualenvs:
        requirements = destination / f"{venv['path']}.requirements.txt"
        venv["requirements"] = None
        if requirements.exists() or requirements.is_symlink() or not requirements.parent.is_dir():
            continue
        lines = [
            f"# Packages of the virtualenv '{venv['path']}' (Python {venv['python'] or 'unknown'}).",
            "# The virtualenv itself was not archived. Recreate it with:",
            f"#   python3 -m venv {venv['path']} && {venv['path']}/bin/pip install -r {requirements.name}",
            *venv["packages"],
        ]
        requirements.write_text("\n".join(lines) + "\n", encoding="utf-8")
        venv["requirements"] = str(Path(venv["path"]).parent / requirements.name)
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
        if candidate.name.startswith(prefix) and not candidate.is_symlink():
            if candidate.is_dir():
                shutil.rmtree(candidate, ignore_errors=True)
            else:
                candidate.unlink(missing_ok=True)


def partial_path(destination: Path, token: str) -> Path:
    return destination.with_name(f".{destination.name}.partial-{token}")


ProgressCallback = Callable[[int, int], None]


def prune_virtualenvs(root: Path) -> CopyReport:
    """Replace virtualenvs below an already-moved archive with their package lists."""
    report = CopyReport()
    stack = [(root, Path("."))]
    while stack:
        current, relative = stack.pop()
        try:
            entries = list(os.scandir(current))
        except OSError as error:
            if storage_failure_code(error):
                raise StorageFailure(storage_failure_code(error), str(relative)) from error
            continue
        for entry in entries:
            if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
                continue
            child = Path(entry.path)
            child_relative = relative / entry.name
            if is_virtualenv(child):
                report.excluded_virtualenvs.append({"path": str(child_relative), **read_virtualenv(child)})
                shutil.rmtree(child, ignore_errors=True)
            else:
                stack.append((child, child_relative))
    if report.excluded_virtualenvs:
        write_archive_notes(root, report)
    return report
