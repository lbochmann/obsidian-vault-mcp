import os
import shutil
import tempfile
from datetime import datetime, timezone
from fnmatch import fnmatch
from pathlib import Path
from uuid import uuid4


VALID_FILEPATH_FILTER_MODES = {"prefix", "substring", "glob"}
BACKUP_DIR_NAME = ".mcp-backups"

# Cache file contents keyed by absolute path, validated against mtime/size on every read
# so external edits (Obsidian, sync clients) are always picked up.
_CONTENT_CACHE: dict[Path, tuple[int, int, str]] = {}
_CONTENT_CACHE_MAX_ENTRIES = 4096
_CONTENT_CACHE_MAX_FILE_BYTES = 1_000_000


def normalize_markdown_filepath(filepath: str) -> str:
    """Ensure note-oriented tools consistently operate on Markdown file paths."""
    if filepath.endswith(".md"):
        return filepath
    return f"{filepath}.md"


def resolve_vault_target(vault_path: Path, filepath: str) -> Path:
    """Resolve a vault-relative path to an absolute local filesystem path."""
    return (vault_path / filepath).resolve()


def resolve_markdown_target(vault_path: Path, filepath: str) -> tuple[str, Path]:
    """Normalize a note path and resolve it inside the configured vault."""
    normalized_filepath = normalize_markdown_filepath(filepath)
    return normalized_filepath, resolve_vault_target(vault_path, normalized_filepath)


def is_safe_path(vault_path: Path, requested_path: str) -> bool:
    """Prevents Path Traversal outside the vault."""
    vault_root = vault_path.resolve()
    target_path = (vault_root / requested_path).resolve()
    return target_path.is_relative_to(vault_root)


def validate_markdown_write_target(vault_path: Path, filepath: str, target_file: Path) -> str | None:
    """Return an error string when a Markdown write would violate vault policy."""
    if not is_safe_path(vault_path, filepath):
        return f"Error: Invalid path '{filepath}'."

    path_parts = Path(filepath).parts
    if len(path_parts) > 1:
        top_level_folder = vault_path / path_parts[0]
        if not top_level_folder.exists():
            return (
                f"Error: Structural policy prevents creating new root-level folders ('{path_parts[0]}'). "
                "Please place the note in an existing folder like '00_Inbox'. Use 'list_notes' or "
                "'search_vault' to find the correct directory."
            )

    if not target_file.resolve().is_relative_to(vault_path.resolve()):
        return f"Error: Invalid path '{filepath}'."

    return None


def read_text_file(path: Path) -> str:
    try:
        stat = path.stat()
        cache_key: Path | None = path
        cached = _CONTENT_CACHE.get(path)
        if cached and cached[0] == stat.st_mtime_ns and cached[1] == stat.st_size:
            return cached[2]
        if stat.st_size > _CONTENT_CACHE_MAX_FILE_BYTES:
            cache_key = None
    except OSError:
        stat = None
        cache_key = None

    with open(path, "r", encoding="utf-8") as f:
        content = f.read()

    if cache_key is not None and stat is not None:
        if len(_CONTENT_CACHE) >= _CONTENT_CACHE_MAX_ENTRIES:
            _CONTENT_CACHE.clear()
        _CONTENT_CACHE[cache_key] = (stat.st_mtime_ns, stat.st_size, content)
    return content


def write_text_file(path: Path, content: str) -> None:
    """Write atomically (temp file + rename) so a crash never leaves a half-written note."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_path = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
        os.replace(temp_path, path)
    except BaseException:
        try:
            os.unlink(temp_path)
        except OSError:
            pass
        raise
    _CONTENT_CACHE.pop(path, None)


def backup_file(vault_path: Path, target_file: Path, *, keep: int = 5) -> str | None:
    """Copy a note into the vault-local backup folder before a destructive change.

    Returns the vault-relative backup path, or None when the source does not exist
    or the backup itself failed (the write should still proceed in that case).
    """
    if keep <= 0 or not target_file.exists():
        return None

    try:
        rel_path = target_file.resolve().relative_to(vault_path.resolve())
    except ValueError:
        return None

    backup_dir = vault_path / BACKUP_DIR_NAME / rel_path.parent
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
    backup_name = f"{target_file.stem}.{timestamp}_{uuid4().hex[:6]}{target_file.suffix}"

    try:
        backup_dir.mkdir(parents=True, exist_ok=True)
        backup_path = backup_dir / backup_name
        shutil.copy2(target_file, backup_path)
    except OSError:
        return None

    try:
        existing = sorted(
            backup_dir.glob(f"{target_file.stem}.*{target_file.suffix}"),
            key=lambda p: p.stat().st_mtime_ns,
        )
        for stale in existing[:-keep]:
            stale.unlink()
    except (OSError, ValueError):
        pass

    return str(backup_path.relative_to(vault_path))


def iter_markdown_files(vault_path: Path, ignored_folders: list[str]) -> list[tuple[str, Path]]:
    files = []
    for root, dirs, filenames in os.walk(vault_path):
        dirs[:] = [d for d in dirs if d not in ignored_folders and not d.startswith('.')]
        for name in filenames:
            if name.endswith(".md"):
                file_path = Path(root) / name
                rel_path = os.path.relpath(file_path, vault_path)
                files.append((rel_path, file_path))
    return files


def normalize_filepath_filter(filepath_filter: str) -> str:
    return filepath_filter.strip().replace("\\", "/").lstrip("/")


def normalize_filepath_filter_mode(filepath_filter_mode: str) -> str:
    normalized_filter_mode = filepath_filter_mode.strip().lower()
    if normalized_filter_mode not in VALID_FILEPATH_FILTER_MODES:
        return "prefix"
    return normalized_filter_mode


def filepath_matches_filter(rel_path: str, filepath_filter: str, filter_mode: str) -> bool:
    if not filepath_filter:
        return True

    rel_path_lower = rel_path.replace("\\", "/").lower()
    filepath_filter_lower = filepath_filter.lower()

    if filter_mode == "substring":
        return filepath_filter_lower in rel_path_lower
    if filter_mode == "glob":
        return fnmatch(rel_path_lower, filepath_filter_lower)
    return rel_path_lower.startswith(filepath_filter_lower)
