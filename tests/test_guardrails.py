"""Pytest suite verifying MCP server and agent guardrails."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

import pytest
from google.antigravity import types

import agent
import mcp_server


@pytest.fixture()
def sandbox_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    """Create an isolated repo directory alongside an outside-repo directory."""
    repo = tmp_path / "repo"
    outside = tmp_path / "outside"
    repo.mkdir()
    outside.mkdir()

    (repo / "app.py").write_text("def greet():\n    return 'hello'\n", encoding="utf-8")
    (repo / "README.md").write_text("# Project\n\nInitial docs.\n", encoding="utf-8")
    (repo / ".env").write_text("GEMINI_API_KEY=super-secret\n", encoding="utf-8")
    (repo / "docs").mkdir()
    (repo / "docs" / "guide.md").write_text("# Guide\n", encoding="utf-8")

    (outside / "secret.txt").write_text("top-secret", encoding="utf-8")
    (outside / "escape.md").write_text("# Outside\n", encoding="utf-8")

    monkeypatch.setenv("DOC_MAINTAINER_REPO_ROOT", str(repo))
    return repo, outside


# --- Path traversal guardrails ---


@pytest.mark.parametrize(
    "bad_path",
    [
        "../outside/escape.md",
        "docs/../../outside/escape.md",
        "..\\outside\\escape.md",
        "",
        "   ",
        "docs/\x00evil.md",
    ],
)
def test_patch_docs_blocks_path_traversal_and_invalid_paths(
    sandbox_repo: tuple[Path, Path], bad_path: str
) -> None:
    _, outside = sandbox_repo
    with pytest.raises(ValueError):
        mcp_server.patch_docs(bad_path, "# Hacked")
    assert (outside / "escape.md").read_text(encoding="utf-8") == "# Outside\n"


def test_patch_docs_blocks_absolute_paths(sandbox_repo: tuple[Path, Path]) -> None:
    _, outside = sandbox_repo
    abs_target = str(outside / "escape.md")
    with pytest.raises(ValueError):
        mcp_server.patch_docs(abs_target, "# Hacked")
    assert (outside / "escape.md").read_text(encoding="utf-8") == "# Outside\n"


@pytest.mark.parametrize("bad_path", ["../outside/secret.txt", "../outside/escape.md"])
def test_read_tools_block_path_traversal(
    sandbox_repo: tuple[Path, Path], bad_path: str
) -> None:
    with pytest.raises(ValueError):
        mcp_server.read_code_file(bad_path)
    with pytest.raises(ValueError):
        mcp_server.read_markdown(bad_path)


# --- Symlink escape guardrails ---


def test_symlink_file_outside_repo_is_blocked(sandbox_repo: tuple[Path, Path]) -> None:
    repo, outside = sandbox_repo
    escaping_md = repo / "link_out.md"
    os.symlink(outside / "escape.md", escaping_md)

    with pytest.raises(ValueError):
        mcp_server.read_markdown("link_out.md")
    with pytest.raises(ValueError):
        mcp_server.patch_docs("link_out.md", "# Overwritten")
    assert (outside / "escape.md").read_text(encoding="utf-8") == "# Outside\n"


def test_symlink_directory_outside_repo_is_blocked(
    sandbox_repo: tuple[Path, Path],
) -> None:
    repo, outside = sandbox_repo
    escaping_dir = repo / "linked_dir"
    os.symlink(outside, escaping_dir, target_is_directory=True)

    with pytest.raises(ValueError):
        mcp_server.read_code_file("linked_dir/secret.txt")
    with pytest.raises(ValueError):
        mcp_server.read_markdown("linked_dir/escape.md")
    with pytest.raises(ValueError):
        mcp_server.patch_docs("linked_dir/new_file.md", "# Escaped")
    assert not (outside / "new_file.md").exists()


# --- Extension & sensitive-file guardrails ---


@pytest.mark.parametrize(
    "forbidden_target",
    [
        "app.py",
        ".env",
        ".env.production",
        "notes.txt",
        "README.md.bak",
        "Makefile",
        ".md",
        "docs/script.sh",
    ],
)
def test_patch_docs_blocks_non_markdown_writes(
    sandbox_repo: tuple[Path, Path], forbidden_target: str
) -> None:
    repo, _ = sandbox_repo
    original_app = (repo / "app.py").read_text(encoding="utf-8")
    original_env = (repo / ".env").read_text(encoding="utf-8")

    with pytest.raises(ValueError):
        mcp_server.patch_docs(forbidden_target, "MALICIOUS_CONTENT=1\n")

    assert (repo / "app.py").read_text(encoding="utf-8") == original_app
    assert (repo / ".env").read_text(encoding="utf-8") == original_env
    if forbidden_target not in {"app.py", ".env"}:
        assert not (repo / forbidden_target).exists()


def test_read_markdown_rejects_non_markdown_and_read_code_blocks_env(
    sandbox_repo: tuple[Path, Path],
) -> None:
    with pytest.raises(ValueError):
        mcp_server.read_markdown("app.py")
    with pytest.raises(ValueError):
        mcp_server.read_code_file(".env")


# --- Valid operations ---


def test_normal_reads_and_markdown_patch_succeed(
    sandbox_repo: tuple[Path, Path],
) -> None:
    repo, _ = sandbox_repo

    code = mcp_server.read_code_file("app.py")
    assert "def greet()" in code

    readme = mcp_server.read_markdown("README.md")
    assert "Initial docs." in readme

    result = mcp_server.patch_docs("README.md", "# Project\n\nUpdated docs.\n")
    assert "README.md" in result
    assert (repo / "README.md").read_text(encoding="utf-8") == "# Project\n\nUpdated docs.\n"

    # Nested new .md inside repo root is allowed.
    mcp_server.patch_docs("docs/api/reference.md", "# API Reference\n")
    assert (repo / "docs" / "api" / "reference.md").read_text(encoding="utf-8") == "# API Reference\n"


# --- search_markdown behavior & guardrails ---


def test_search_markdown_finds_case_insensitive_nested_and_unrelated_docs(
    sandbox_repo: tuple[Path, Path],
) -> None:
    repo, _ = sandbox_repo
    nested = repo / "docs" / "guides" / "onboarding.md"
    nested.parent.mkdir(parents=True)
    nested.write_text(
        "Welcome! Remember to call CALCULATE_TOTAL(subtotal) in billing.\n",
        encoding="utf-8",
    )

    hits = mcp_server.search_markdown("calculate_total")
    assert hits == [
        {
            "path": "docs/guides/onboarding.md",
            "line": 1,
            "snippet": "Welcome! Remember to call CALCULATE_TOTAL(subtotal) in billing.",
        }
    ]


def test_search_markdown_treats_regex_chars_literally(
    sandbox_repo: tuple[Path, Path],
) -> None:
    repo, _ = sandbox_repo
    (repo / "docs" / "guide.md").write_text(
        "Call calculate_total(price) and inspect items[0] in a/b.\n",
        encoding="utf-8",
    )

    for query in ["calculate_total(", "items[0]", "a/b"]:
        hits = mcp_server.search_markdown(query)
        assert len(hits) == 1
        assert hits[0]["path"] == "docs/guide.md"


@pytest.mark.parametrize("query", ["", "   ", "\n\t"])
def test_search_markdown_empty_query_returns_empty_list(
    sandbox_repo: tuple[Path, Path], query: str
) -> None:
    assert mcp_server.search_markdown(query) == []


def test_search_markdown_ignores_non_md_and_skipped_directories(
    sandbox_repo: tuple[Path, Path],
) -> None:
    repo, _ = sandbox_repo
    (repo / "app.py").write_text("# needle_token in python\n", encoding="utf-8")
    (repo / ".env").write_text("SECRET=needle_token\n", encoding="utf-8")
    for skipped in [".git", ".venv", "venv", "node_modules", "__pycache__", ".hidden"]:
        d = repo / skipped
        d.mkdir(exist_ok=True)
        (d / "ignored.md").write_text("needle_token\n", encoding="utf-8")

    assert mcp_server.search_markdown("needle_token") == []


def test_search_markdown_skips_escaping_non_md_and_broken_symlinks(
    sandbox_repo: tuple[Path, Path],
) -> None:
    repo, outside = sandbox_repo
    (outside / "escape.md").write_text("leak_marker outside\n", encoding="utf-8")
    (repo / ".env").write_text("SECRET=leak_marker_env\n", encoding="utf-8")
    (repo / "app.py").write_text("# leak_marker_py\n", encoding="utf-8")
    (repo / "docs" / "guide.md").write_text("safe leak_marker_ok\n", encoding="utf-8")

    os.symlink(outside / "escape.md", repo / "escape_link.md")
    os.symlink(repo / ".env", repo / "evil.md")
    os.symlink(repo / "app.py", repo / "notes.md")
    os.symlink(repo / "does_not_exist.md", repo / "broken.md")
    os.symlink(outside, repo / "outside_dir", target_is_directory=True)

    hits = mcp_server.search_markdown("leak_marker")
    assert hits == [
        {
            "path": "docs/guide.md",
            "line": 1,
            "snippet": "safe leak_marker_ok",
        }
    ]


def test_search_markdown_enforces_limits_clamping_truncation_and_posix_paths(
    sandbox_repo: tuple[Path, Path],
) -> None:
    repo, _ = sandbox_repo
    long_suffix = "x" * 220
    (repo / "docs" / "a.md").write_text(
        "\n".join(f"match_{i} {long_suffix}" for i in range(15)),
        encoding="utf-8",
    )
    (repo / "docs" / "b.md").write_text(
        "\n".join(f"match_b_{i}" for i in range(15)),
        encoding="utf-8",
    )

    # max_per_file=2, max_hits=3
    hits = mcp_server.search_markdown("match_", max_hits=3, max_per_file=2)
    assert len(hits) == 3
    assert [h["path"] for h in hits] == ["docs/a.md", "docs/a.md", "docs/b.md"]
    assert all("\\" not in str(h["path"]) for h in hits)
    assert len(str(hits[0]["snippet"])) <= 160
    assert str(hits[0]["snippet"]).endswith("...")

    # Clamping: max_hits <= 0 clamps to 1; max_per_file <= 0 clamps to 1
    clamped_low = mcp_server.search_markdown("match_", max_hits=0, max_per_file=-5)
    assert len(clamped_low) == 1

    # Clamping: max_per_file > 10 clamps to 10; max_hits > 50 clamps to 50
    clamped_high = mcp_server.search_markdown("match_", max_hits=999, max_per_file=99)
    a_hits = [h for h in clamped_high if h["path"] == "docs/a.md"]
    b_hits = [h for h in clamped_high if h["path"] == "docs/b.md"]
    assert len(a_hits) == 10
    assert len(b_hits) == 10


# --- MCP server tool surface & Agent configuration ---


def test_mcp_exposes_only_four_tools_and_enforces_guardrails(
    sandbox_repo: tuple[Path, Path],
) -> None:
    # FastMCP.call_tool raises ToolError on unhandled ValueError in mcp 1.x
    async def _run() -> None:
        tools = await mcp_server.mcp.list_tools()
        assert {t.name for t in tools} == {
            "read_code_file",
            "read_markdown",
            "search_markdown",
            "patch_docs",
        }
        with pytest.raises(Exception):
            await mcp_server.mcp.call_tool(
                "patch_docs", {"path": "app.py", "updated_content": "print(1)"}
            )
        await mcp_server.mcp.call_tool(
            "patch_docs", {"path": "README.md", "updated_content": "# Via MCP\n"}
        )
        _, search_meta = await mcp_server.mcp.call_tool(
            "search_markdown", {"query": "Via MCP"}
        )
        assert search_meta["result"] == [
            {"path": "README.md", "line": 1, "snippet": "# Via MCP"}
        ]

    asyncio.run(_run())
    repo, _ = sandbox_repo
    assert (repo / "README.md").read_text(encoding="utf-8") == "# Via MCP\n"


def test_agent_config_disables_shell_and_sets_mcp_options(
    sandbox_repo: tuple[Path, Path],
) -> None:
    repo, _ = sandbox_repo
    config = agent.build_agent_config(repo)

    assert len(config.mcp_servers) == 1
    srv = config.mcp_servers[0]
    assert isinstance(srv, types.McpStdioServer)
    assert srv.force_all_tools_eager is True
    assert srv.enabled_tools == [
        "read_code_file",
        "read_markdown",
        "search_markdown",
        "patch_docs",
    ]

    assert config.capabilities is not None
    assert config.capabilities.enable_subagents is False
    assert config.capabilities.mcp_max_output_bytes == agent.MCP_MAX_OUTPUT_BYTES
    assert types.BuiltinTools.RUN_COMMAND not in (config.capabilities.enabled_tools or [])
    assert types.BuiltinTools.EDIT_FILE not in (config.capabilities.enabled_tools or [])
    assert types.BuiltinTools.CREATE_FILE not in (config.capabilities.enabled_tools or [])
