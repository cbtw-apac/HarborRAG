"""Local file source type: a directory or file on the worker's file system."""

from __future__ import annotations

import os
import posixpath
from collections.abc import Mapping
from pathlib import Path, PurePosixPath
from typing import Any, Literal

from pydantic import Field

from .common import NoCredentials, NoTuning
from .fields import PathText, StrictModel, widget
from .spec import AuthMethodSpec, Capabilities, FieldIssue, Setup, SourceTypeSpec

LOCAL_SOURCE_ROOT_VARIABLE = "HARBORRAG_LOCAL_SOURCE_ROOT"

# A container path such as "/data/sources" is always POSIX-absolute. On a
# POSIX host, ``Path`` already agrees ("/..." is absolute there too), so the
# existing resolve()-based check (which also catches a symlink escape) stays
# exactly as it was. Only on a non-POSIX host (a Windows CLI re-validating an
# already-stored connection) does ``Path`` disagree: ``WindowsPath("/data/
# sources").is_absolute()`` is False, since Windows absolute paths need a
# drive letter or UNC prefix. That mismatch is what this module works around,
# and only there: a single leading "/" is the tell that a value is a container
# path, but it is only treated as one on a host that cannot parse it correctly
# natively, so every POSIX host (including CI and every test fixture, whose
# tmp_path is also POSIX-absolute) keeps its original behaviour unchanged. A
# leading "//" is excluded: that is a native Windows UNC path ("//server/
# share/..."), which ``WindowsPath`` already parses as absolute correctly, and
# forcing it through POSIX parsing would compare it against a UNC root that
# ``Path`` resolved on its own, each with no shared notion of "relative to".
# Lexical-only parsing cannot follow symlinks to catch an escape; the worker's
# own file reads are the real backstop for that (see
# harborrag_adapters.connectors.local.secure_read).
_NATIVE_POSIX = os.name == "posix"


def _is_container_path(value: str) -> bool:
    return not _NATIVE_POSIX and value.startswith("/") and not value.startswith("//")


def local_source_root(environ: Mapping[str, str] | None = None) -> Path | PurePosixPath | None:
    """The directory local connections must stay inside, when the install sets one.

    Read only from ``HARBORRAG_LOCAL_SOURCE_ROOT``; ``LOCAL_SOURCE_PATH`` names a
    host or connectors.yaml path and never sets the root.
    """
    env = os.environ if environ is None else environ
    value = env.get(LOCAL_SOURCE_ROOT_VARIABLE)
    if not value:
        return None
    if _is_container_path(value):
        return PurePosixPath(posixpath.normpath(value))
    return Path(value).expanduser().resolve()


def local_source_issues(config: Mapping[str, Any]) -> list[FieldIssue]:
    """Refuse a ``source_path`` outside the configured root, or relative while one is set."""
    root = local_source_root()
    if root is None or not isinstance(config.get("source_path"), str):
        return []
    value = config["source_path"]
    if _is_container_path(value):
        path = PurePosixPath(posixpath.normpath(value))
        if not isinstance(root, PurePosixPath) or not path.is_relative_to(root):
            return [FieldIssue("config.source_path", f"must be inside {root}")]
        return []
    path = Path(value).expanduser()
    if not path.is_absolute():
        return [FieldIssue("config.source_path", "must be an absolute path")]
    if not path.resolve().is_relative_to(root):
        return [FieldIssue("config.source_path", f"must be inside {root}")]
    return []


def local_source_api_issues(config: Mapping[str, Any]) -> list[FieldIssue]:
    """Refuse an API write of a local connection while the install sets no root.

    Without a root, any path the workers can read would be accepted, such as
    their own secrets; the CLI and ``connectors.yaml`` stay open to operators.
    """
    if local_source_root() is not None:
        return []
    return [
        FieldIssue(
            "config.source_path",
            f"set {LOCAL_SOURCE_ROOT_VARIABLE} on the API and workers to add local "
            "connections through the API",
        )
    ]


class LocalFileSyncConfig(StrictModel):
    """What to sync from the file system."""

    source_path: PathText = Field(
        min_length=1,
        description="Absolute path as the worker sees it, inside the install's local source root",
        examples=["/data/sources"],
        json_schema_extra=widget("path"),
    )
    allowed_extensions: list[str] = Field(
        default_factory=list,
        description=(
            "File types to keep, such as pdf; left out, common document and image types; "
            "[] keeps every type"
        ),
    )
    excluded_extensions: list[str] = Field(default_factory=list, description="File types to drop")
    include_paths: list[PathText] = Field(
        default_factory=list, description="Paths under source_path to read; empty reads all"
    )
    exclude_paths: list[PathText] = Field(default_factory=list, description="Paths to skip")
    include_globs: list[PathText] = Field(
        default_factory=list, description="Glob patterns to read, such as **/*.pdf"
    )
    exclude_globs: list[PathText] = Field(default_factory=list, description="Glob patterns to skip")
    excluded_dir_names: list[PathText] | None = Field(default=None, description="Folders to skip")
    include_hidden: bool = Field(default=False, description="Include hidden files and folders")
    follow_symlinks: bool = Field(default=False, description="Follow links inside the path")
    max_depth: int | None = Field(default=None, ge=0, description="Folder depth limit")
    max_file_size_bytes: int | None = Field(
        default=None, ge=0, description="Largest file to read, in bytes; left out, 20 MiB"
    )
    checksum_mode: Literal["none", "stat", "sha256"] = Field(
        default="stat", description="How file changes are detected"
    )
    fail_on_error: bool = Field(default=False, description="Stop the run on the first item error")


LOCAL_FILE = SourceTypeSpec(
    source_type="local_file",
    name="Local files",
    category="files",
    provider="local",
    auth_methods=(AuthMethodSpec("none", "No authentication", NoCredentials),),
    config_model=LocalFileSyncConfig,
    tuning_model=NoTuning,
    capabilities=Capabilities(incremental=True, attachments=False),
    aliases=("local", "local_files", "filesystem", "files"),
    build_check=False,
    policy=local_source_issues,
    api_policy=local_source_api_issues,
    setups=(
        Setup(
            "folder",
            "Local files",
            "none",
            "Read a folder the workers can see, inside HARBORRAG_LOCAL_SOURCE_ROOT when it is set",
        ),
    ),
)
