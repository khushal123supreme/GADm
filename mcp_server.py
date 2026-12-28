"""Guardrailed stdio MCP server for the Autonomous Doc Maintainer.

Exposes ONLY four tools over stdio:
- read_code_file(path): Read-only access to source files inside the repo root.
- read_markdown(path): Read-only access to .md files inside the repo root.
- search_markdown(query, max_hits=20, max_per_file=3): Read-only literal search across .md files inside the repo root.
- patch_docs(path, updated_content): Write access strictly allowlisted to .md files inside the repo root.
"""

from __future__ import annotations

import os
from pathlib import Path

from mcp.server.fastmcp import FastMCP

mcp = FastMCP("doc-maintainer")

BLOCKED_CODE_DIRS = {".git", ".venv", "venv", "node_modules"}
BLOCKED_CODE_FILES = {".env"}
SKIP_SEARCH_DIRS = {".git", ".venv", "venv", "node_modules", "__pycache__"}
MAX_SNIPPET_CHARS = 160


def get_repo_root() -> Path:
    """Return the resolved repository root directory."""
    raw_root = os.environ.get("DOC_MAINTAINER_REPO_ROOT") or os.getcwd()
    return Path(raw_root).resolve()


def _is_sensitive_code_path(parts: tuple[str, ...], filename: str) -> bool:
    """Return True if a path targets git internals or secret env files."""
    lower_parts = {part.lower() for part in parts}
    if lower_parts & BLOCKED_CODE_DIRS:
        return True
    lower_name = filename.lower()
    return lower_name in BLOCKED_CODE_FILES or lower_name.startswith(".env.")


def _validate_markdown_name(candidate: Path) -> None:
    """Ensure the target filename is a non-empty .md file."""
    if candidate.suffix.lower() != ".md" or candidate.name.lower() == ".md":
        raise ValueError(
            f"Access denied: '{candidate.as_posix()}' is not a valid .md file."
        )


def _ensure_no_escaping_symlinks(repo_root: Path, candidate: Path) -> None:
    """Walk existing path components and reject any symlink escaping repo_root."""
    current = repo_root
    for part in candidate.parts:
        current = current / part
        if current.is_symlink():
            target = current.resolve(strict=False)
            if not target.is_relative_to(repo_root):
                raise ValueError(
                    f"Access denied: symlink '{current}' resolves outside the repository root."
                )


def _resolve_safe_path(
    raw_path: str,
    *,
    require_markdown: bool = False,
    for_write: bool = False,
) -> Path:
    """Validate and resolve a repo-relative path against traversal and symlink escapes."""
    if not raw_path or not raw_path.strip() or "\x00" in raw_path:
        raise ValueError("Invalid path: path must be a non-empty relative path.")

    normalized_input = raw_path.strip().replace("\\", "/")
    candidate = Path(normalized_input)

    if candidate.is_absolute() or normalized_input.startswith("/") or ":" in candidate.drive:
        raise ValueError(f"Access denied: absolute paths are not allowed ('{raw_path}').")

    if ".." in candidate.parts:
        raise ValueError(f"Access denied: path traversal is not allowed ('{raw_path}').")

    if require_markdown:
        _validate_markdown_name(candidate)

    repo_root = get_repo_root()
    _ensure_no_escaping_symlinks(repo_root, candidate)

    unvalidated = repo_root / candidate
    if for_write and unvalidated.is_symlink():
        raise ValueError(f"Access denied: cannot write through symlink ('{raw_path}').")

    resolved = unvalidated.resolve(strict=False)
    if resolved == repo_root or not resolved.is_relative_to(repo_root):
        raise ValueError(
            f"Access denied: '{raw_path}' resolves outside the repository root."
        )

    return resolved


@mcp.tool()
def read_code_file(path: str) -> str:
    """Read a source file inside the repository root (read-only)."""
    resolved = _resolve_safe_path(path, require_markdown=False, for_write=False)
    rel_parts = resolved.relative_to(get_repo_root()).parts
    if _is_sensitive_code_path(rel_parts[:-1], resolved.name):
        raise ValueError(f"Access denied: '{path}' is a protected path.")
    if not resolved.exists() or not resolved.is_file():
        raise FileNotFoundError(f"Source file not found: '{path}'.")
    return resolved.read_text(encoding="utf-8", errors="replace")


@mcp.tool()
def read_markdown(path: str) -> str:
    """Read a .md documentation file inside the repository root (read-only)."""
    resolved = _resolve_safe_path(path, require_markdown=True, for_write=False)
    if not resolved.exists() or not resolved.is_file():
        raise FileNotFoundError(f"Markdown file not found: '{path}'.")
    return resolved.read_text(encoding="utf-8")


def _truncate_snippet(line: str, limit: int = MAX_SNIPPET_CHARS) -> str:
    """Normalize and bound a matching line snippet to at most `limit` characters."""
    stripped = line.strip()
    if len(stripped) <= limit:
        return stripped
    return stripped[: limit - 3] + "..."


def _iter_safe_markdown_files(repo_root: Path) -> list[tuple[str, Path]]:
    """Collect (posix_rel_path, resolved_path) pairs for safe .md files in sorted order."""
    candidates: list[tuple[str, Path]] = []
    for root, dirs, files in os.walk(repo_root, followlinks=False):
        dirs[:] = sorted(
            d
            for d in dirs
            if not d.startswith(".")
            and d not in SKIP_SEARCH_DIRS
            and not (Path(root) / d).is_symlink()
        )
        for name in sorted(files):
            candidate = Path(root) / name
            if candidate.suffix.lower() != ".md" or candidate.name.lower() == ".md":
                continue
            rel_posix = candidate.relative_to(repo_root).as_posix()
            try:
                resolved = _resolve_safe_path(
                    rel_posix, require_markdown=True, for_write=False
                )
                _validate_markdown_name(resolved)
                rel_resolved = resolved.relative_to(repo_root)
                if _is_sensitive_code_path(rel_resolved.parts[:-1], resolved.name):
                    continue
                if not resolved.exists() or not resolved.is_file():
                    continue
            except (ValueError, OSError):
                continue
            candidates.append((rel_posix, resolved))

    candidates.sort(key=lambda item: item[0])
    return candidates


@mcp.tool()
def search_markdown(
    query: str, max_hits: int = 20, max_per_file: int = 3
) -> list[dict[str, int | str]]:
    """Search .md files inside the repo root using literal case-insensitive matching."""
    if not query or not query.strip():
        return []

    clamped_max_hits = max(1, min(int(max_hits), 50))
    clamped_max_per_file = max(1, min(int(max_per_file), 10))
    needle = query.lower()
    repo_root = get_repo_root()

    hits: list[dict[str, int | str]] = []
    for rel_posix, resolved in _iter_safe_markdown_files(repo_root):
        try:
            text = resolved.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue

        file_hits = 0
        for line_no, line in enumerate(text.splitlines(), start=1):
            if needle in line.lower():
                hits.append(
                    {
                        "path": rel_posix,
                        "line": line_no,
                        "snippet": _truncate_snippet(line),
                    }
                )
                file_hits += 1
                if file_hits >= clamped_max_per_file or len(hits) >= clamped_max_hits:
                    break
        if len(hits) >= clamped_max_hits:
            break

    return hits


@mcp.tool()
def patch_docs(path: str, updated_content: str) -> str:
    """Update or create a .md documentation file inside the repository root."""
    resolved = _resolve_safe_path(path, require_markdown=True, for_write=True)
    if resolved.exists() and resolved.is_dir():
        raise ValueError(f"Access denied: '{path}' is a directory.")

    repo_root = get_repo_root()
    resolved.parent.mkdir(parents=True, exist_ok=True)
    # Re-verify parent directory after creation to guard against race/symlink escapes.
    if not resolved.parent.resolve().is_relative_to(repo_root):
        raise ValueError(f"Access denied: '{path}' parent escapes repository root.")

    resolved.write_text(updated_content, encoding="utf-8")
    rel_path = resolved.relative_to(repo_root).as_posix()
    line_count = len(updated_content.splitlines())
    return f"Updated '{rel_path}' ({len(updated_content.encode('utf-8'))} bytes, {line_count} lines)."


if __name__ == "__main__":
    mcp.run()
