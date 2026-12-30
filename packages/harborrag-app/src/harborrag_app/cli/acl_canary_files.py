"""Manage canary files beneath a trusted local mount using directory descriptors.

Open each managed directory without following links, including on operations after
preflight. Replace changed files atomically so workers always read complete documents.
"""

from __future__ import annotations

import errno
import os
import re
import secrets
import shutil
import stat
from collections.abc import Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path

from harborrag_core.contracts.errors import HarborUnavailableError
from harborrag_core.security.canary_corpus import CANARY_CORPUS, CanaryDocument

CANARY_FOLDER = ".harborrag-acl-canary"
"""The hidden directory managed by the reset within the worker's mount."""
_FOLDER_MODE = 0o755
_FILE_MODE = 0o644
_PLAIN_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


def plain_name(name: str) -> str:
    """Validate a single non-hidden path component before any operation.

    Raises:
        ValueError: The name contains a separator, starts with a dot or is empty.
    """
    if _PLAIN_NAME.fullmatch(name) is None:
        raise ValueError("canary source keys and document names must each be a plain file name")
    return name


@contextmanager
def _report_errors(folder: Path, source: str | None = None) -> Iterator[None]:
    """Name the affected source and directory without exposing document names."""
    try:
        yield
    except OSError as failure:
        prefix = f"canary source {source}: " if source else ""
        reason = failure.strerror or "no reason given"
        raise HarborUnavailableError(
            f"{prefix}cannot write {folder} ({type(failure).__name__}: {reason}). "
            "Use writable folders containing only owned directories and regular files "
            "without links, then reset again"
        ) from failure


def _check_entry(metadata: os.stat_result) -> None:
    if metadata.st_uid != os.geteuid():
        raise PermissionError(errno.EPERM, "an entry belongs to another user")
    if stat.S_ISDIR(metadata.st_mode):
        return
    if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
        raise PermissionError(errno.EPERM, "links and special files are unsafe")


@contextmanager
def _directory(name: str | Path, parent: int | None = None) -> Iterator[int]:
    """Anchor the mount once, then open each managed component relative to its parent."""
    flags = os.O_RDONLY | os.O_DIRECTORY
    if parent is not None:
        flags |= os.O_NOFOLLOW
    descriptor = os.open(name, flags, dir_fd=parent)
    try:
        if parent is not None:
            _check_entry(os.fstat(descriptor))
        yield descriptor
    finally:
        os.close(descriptor)


@contextmanager
def _temporary(folder: int) -> Iterator[tuple[str, int]]:
    name = f".harborrag-{secrets.token_hex(16)}"
    descriptor = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=folder)
    try:
        yield name, descriptor
    finally:
        os.close(descriptor)
        with suppress(FileNotFoundError):
            os.unlink(name, dir_fd=folder)


def _expected_types(path: Path) -> dict[Path, int]:
    """Describe the paths the reset needs, leaving unnamed entries for reconciliation."""
    expected: dict[Path, int] = {}
    folders: dict[str, Path] = {}
    for source in (*CANARY_CORPUS.sources, *CANARY_CORPUS.extra_sources):
        project = CANARY_CORPUS.project(source.project_key)
        folder = path / project.tenant_id / source.key
        expected[folder.parent] = stat.S_IFDIR
        expected[folder] = stat.S_IFDIR
        folders[source.key] = folder
    for document in CANARY_CORPUS.documents:
        expected[folders[document.source_key] / document.name] = stat.S_IFREG
    return expected


def _check_tree(folder: int, path: Path, expected: Mapping[Path, int]) -> None:
    """Probe every directory without following a link or opening a special file."""
    with _report_errors(path):
        with _temporary(folder):
            pass
        for name in os.listdir(folder):
            metadata = os.stat(name, dir_fd=folder, follow_symlinks=False)
            _check_entry(metadata)
            entry = path / name
            if entry in expected and stat.S_IFMT(metadata.st_mode) != expected[entry]:
                raise OSError(errno.EINVAL, "a canary file and directory conflict")
            if stat.S_ISDIR(metadata.st_mode):
                with _directory(name, folder) as child:
                    _check_tree(child, entry, expected)


def check_canary_folder(host_root: Path) -> None:
    """Check the existing tree or prove the mount can accept its first canary directory.

    Raises:
        HarborUnavailableError: A directory is unwritable or an entry is unsafe.
    """
    if not shutil.rmtree.avoids_symlink_attacks:
        raise HarborUnavailableError("canary reset needs safe directory-relative file operations")
    path = host_root / CANARY_FOLDER
    with _report_errors(host_root), _directory(host_root) as root:
        try:
            os.stat(CANARY_FOLDER, dir_fd=root, follow_symlinks=False)
        except FileNotFoundError:
            with _temporary(root):
                return
        with _report_errors(path), _directory(CANARY_FOLDER, root) as folder:
            _check_tree(folder, path, _expected_types(path))


def _unchanged(folder: int, name: str, data: bytes) -> bool:
    try:
        descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
    except FileNotFoundError:
        return False
    with os.fdopen(descriptor, "rb") as handle:
        metadata = os.fstat(descriptor)
        _check_entry(metadata)
        if handle.read(len(data) + 1) != data:
            return False
        if stat.S_IMODE(metadata.st_mode) != _FILE_MODE:
            os.fchmod(descriptor, _FILE_MODE)
        return True


def _write(folder: int, document: CanaryDocument) -> bool:
    name = plain_name(document.name)
    data = document.text.encode()
    if _unchanged(folder, name, data):
        return False
    with _temporary(folder) as (temporary, descriptor):
        with os.fdopen(descriptor, "wb", closefd=False) as handle:
            handle.write(data)
        os.fchmod(descriptor, _FILE_MODE)
        os.replace(temporary, name, src_dir_fd=folder, dst_dir_fd=folder)
    return True


@dataclass(frozen=True)
class CanaryFiles:
    """Files of a single source beneath the worker mount.

    Attributes:
        root: Trusted host directory mounted by the workers.
        tenant: Corpus test tenant.
        source: Connection name within the tenant.
    """

    root: Path
    tenant: str
    source: str

    @property
    def relative(self) -> Path:
        """Return the validated folder relative to the mount."""
        return Path(CANARY_FOLDER, plain_name(self.tenant), plain_name(self.source))

    @contextmanager
    def _open(self) -> Iterator[int]:
        path = self.root / self.relative
        with _report_errors(path, self.source), ExitStack() as stack:
            current = stack.enter_context(_directory(self.root))
            for part in self.relative.parts:
                with suppress(FileExistsError):
                    os.mkdir(part, _FOLDER_MODE, dir_fd=current)
                current = stack.enter_context(_directory(part, current))
                if stat.S_IMODE(os.fstat(current).st_mode) != _FOLDER_MODE:
                    os.fchmod(current, _FOLDER_MODE)
            yield current

    def prepare(self) -> None:
        """Create readable directories and verify ownership and writability."""
        with self._open() as folder:
            with _temporary(folder):
                pass
            for name in os.listdir(folder):
                _check_entry(os.stat(name, dir_fd=folder, follow_symlinks=False))

    def reconcile(self, documents: Sequence[CanaryDocument]) -> int:
        """Write the requested documents, remove unnamed entries and count changed files."""
        names = {plain_name(document.name) for document in documents}
        with self._open() as folder:
            entries = {
                name: os.stat(name, dir_fd=folder, follow_symlinks=False)
                for name in os.listdir(folder)
            }
            for metadata in entries.values():
                _check_entry(metadata)
            written = sum(_write(folder, document) for document in documents)
            for name in entries.keys() - names:
                if stat.S_ISDIR(entries[name].st_mode):
                    shutil.rmtree(name, dir_fd=folder)
                else:
                    os.unlink(name, dir_fd=folder)
            return written

    def remove(self) -> None:
        """Remove the source directory once its purge is accepted, tolerating missing directories."""
        path = self.root / self.relative
        with _report_errors(path, self.source), suppress(FileNotFoundError), ExitStack() as stack:
            parent = stack.enter_context(_directory(self.root))
            for part in self.relative.parent.parts:
                parent = stack.enter_context(_directory(part, parent))
            with _directory(self.source, parent):
                shutil.rmtree(self.source, dir_fd=parent)
