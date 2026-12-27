"""Guardrailed stdio MCP server for the Autonomous Doc Maintainer.

Exposes ONLY three tools over stdio:
- read_code_file(path): Read-only access to source files inside the repo root.
- read_markdown(path): Read-only access to .md files inside the repo root.
- patch_docs(path, updated_content): Write access strictly allowlisted to .md files inside the repo root.
"""

from __future__ import annotations

import os
from pathlib import Path

from mcp.server.fastmcp import FastMCP

mcp = FastMCP("doc-maintainer")

BLOCKED_CODE_DIRS = {".git", ".venv", "venv", "node_modules"}
BLOCKED_CODE_FILES = {".env"}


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
