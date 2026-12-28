"""Guardrailed Autonomous Doc Maintainer agent runner.

Uses the google-antigravity SDK (LocalAgentConfig + types.McpStdioServer) with
no shell execution or built-in file editing tools exposed. All code/doc reads
and .md writes go through the guardrailed stdio MCP server.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
from pathlib import Path

from google.antigravity import Agent, LocalAgentConfig, types
from google.antigravity.hooks import policy

IGNORED_DIRS = {".git", ".venv", "venv", "node_modules", "__pycache__", ".pytest_cache"}
MCP_MAX_OUTPUT_BYTES = 262_144  # 256 KiB so full files return inline without VIEW_FILE.
DEFAULT_MODEL = "gemini-2.5-flash"

SYSTEM_INSTRUCTIONS = """\
You are an autonomous documentation maintainer.

You receive a git diff of code changes and a list of existing Markdown files in the repository.
Your ONLY available file tools come from the `doc_maintainer` MCP server:
- `read_code_file(path)`: inspect changed or related source files.
- `search_markdown(query, max_hits=20, max_per_file=3)`: literal case-insensitive search across `.md` files in the repository.
- `read_markdown(path)`: inspect existing `.md` documentation files.
- `patch_docs(path, updated_content)`: write updated content to `.md` files only.

Rules:
1. Inspect the git diff carefully and extract short literal changed identifiers (function names, class names, parameters, CLI flags, routes, config keys). Call `read_code_file` on changed source files if you need surrounding context.
2. Call `search_markdown` on those changed identifiers first to locate affected `.md` files (including docs with unrelated filenames), instead of blindly calling `read_markdown` on every `.md` file.
3. Also check `README.md` (if present) when public behavior, API signatures, or setup instructions change, to catch plain-English docs that do not repeat exact code symbols.
4. Call `read_markdown` only on matching/candidate `.md` files, and call `patch_docs` ONLY for documentation that is genuinely out of date, inaccurate, or missing newly added/changed behavior from the diff.
5. Preserve existing tone, formatting, and unrelated sections. Do NOT make cosmetic edits or touch up-to-date docs.
6. If no documentation updates are needed, explain briefly why and make no `patch_docs` calls.
"""


def list_markdown_files(repo_root: Path) -> list[str]:
    """Return sorted repo-relative paths of all .md files, skipping ignored directories."""
    docs: list[str] = []
    for root, dirs, files in os.walk(repo_root):
        dirs[:] = sorted(d for d in dirs if d not in IGNORED_DIRS)
        for name in sorted(files):
            if name.lower().endswith(".md"):
                rel = (Path(root) / name).relative_to(repo_root).as_posix()
                docs.append(rel)
    return docs


def build_agent_config(
    repo_root: Path,
    *,
    model: str | None = DEFAULT_MODEL,
    api_key: str | None = None,
) -> LocalAgentConfig:
    """Build a locked-down LocalAgentConfig with only the 4 MCP tools permitted."""
    resolved_root = repo_root.resolve()
    server_script = Path(__file__).resolve().with_name("mcp_server.py")

    mcp_server = types.McpStdioServer(
        name="doc_maintainer",
        command=sys.executable,
        args=[str(server_script)],
        env={
            "DOC_MAINTAINER_REPO_ROOT": str(resolved_root),
            "PYTHONUNBUFFERED": "1",
        },
        enabled_tools=["read_code_file", "read_markdown", "search_markdown", "patch_docs"],
        force_all_tools_eager=True,
    )

    capabilities = types.CapabilitiesConfig(
        enable_subagents=False,
        enabled_tools=[types.BuiltinTools.FINISH],
        mcp_max_output_bytes=MCP_MAX_OUTPUT_BYTES,
    )

    policies = [
        policy.deny_all(),
        policy.allow("finish"),
        policy.allow(mcp_server),
    ]

    kwargs: dict[str, object] = {
        "system_instructions": SYSTEM_INSTRUCTIONS,
        "mcp_servers": [mcp_server],
        "capabilities": capabilities,
        "policies": policies,
        "env": {"GODEBUG": os.environ.get("GODEBUG", "http2client=0")},
        "budget_config": types.BudgetConfig(
            max_model_calls=15,
            max_tool_calls=30,
        ),
    }
    if model:
        kwargs["model"] = model
    if api_key:
        kwargs["api_key"] = api_key

    return LocalAgentConfig(**kwargs)


def build_prompt(diff_text: str, markdown_files: list[str]) -> str:
    """Format the git diff and available markdown inventory into the agent prompt."""
    docs_listing = "\n".join(f"- {p}" for p in markdown_files) if markdown_files else "- (none found)"
    return (
        "Review the following `git diff` and update any outdated Markdown documentation.\n\n"
        f"Existing Markdown files:\n{docs_listing}\n\n"
        f"Git diff:\n```diff\n{diff_text.strip()}\n```\n"
    )


async def run_doc_sync(
    repo_root: Path,
    diff_text: str,
    *,
    model: str | None = DEFAULT_MODEL,
    stream_output: bool = True,
) -> str:
    """Run the doc maintainer agent on the provided diff and return its final summary."""
    config = build_agent_config(repo_root, model=model)
    markdown_files = list_markdown_files(repo_root.resolve())
    prompt = build_prompt(diff_text, markdown_files)

    if stream_output:
        print(f"[agent] Starting doc-sync for {repo_root.resolve()}...", flush=True)

    text_parts: list[str] = []
    async with Agent(config=config) as agent:
        response = await agent.chat(prompt)
        async for chunk in response.chunks:
            if isinstance(chunk, types.ToolCall):
                if stream_output:
                    arg_preview = {
                        k: (v if k != "updated_content" else f"<{len(str(v))} chars>")
                        for k, v in chunk.args.items()
                    }
                    print(f"[tool ->] {chunk.name}({arg_preview})", flush=True)
            elif isinstance(chunk, types.ToolResult):
                if stream_output:
                    status = f"error: {chunk.error}" if chunk.error else "ok"
                    print(f"[tool <-] {chunk.name}: {status}", flush=True)
            elif isinstance(chunk, types.Text):
                text_parts.append(chunk.text)
                if stream_output:
                    print(chunk.text, end="", flush=True)
        if stream_output and text_parts:
            print(flush=True)

    return "".join(text_parts)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run the Guardrailed Autonomous Doc Maintainer on a git diff."
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=Path("."),
        help="Path to the repository root (default: current directory).",
    )
    parser.add_argument(
        "--diff-file",
        type=Path,
        default=None,
        help="Path to a file containing `git diff` output. Reads stdin if omitted.",
    )
    parser.add_argument(
        "--model",
        type=str,
        default=DEFAULT_MODEL,
        help=f"Gemini model to use (default: {DEFAULT_MODEL}).",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=120,
        help="Maximum seconds to wait for the agent run (default: 120).",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Enable SDK INFO logging (including harness stderr diagnostics).",
    )
    parser.add_argument(
        "--dry-run-config",
        action="store_true",
        help="Validate agent configuration and exit without calling the Gemini API.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.verbose:
        logging.basicConfig(level=logging.INFO, format="[%(levelname)s] %(message)s")

    repo_root = args.repo_root.resolve()

    if args.dry_run_config:
        build_agent_config(repo_root, model=args.model)
        print("Agent configuration validated successfully.")
        return 0

    if not os.environ.get("GEMINI_API_KEY"):
        print(
            "Error: GEMINI_API_KEY environment variable is not set. "
            "Get a key at https://aistudio.google.com/app/api-keys",
            file=sys.stderr,
        )
        return 1

    if args.diff_file is not None:
        diff_text = args.diff_file.read_text(encoding="utf-8", errors="replace")
    else:
        diff_text = sys.stdin.read()

    if not diff_text.strip():
        print("Empty git diff; nothing to update.")
        return 0

    try:
        asyncio.run(
            asyncio.wait_for(
                run_doc_sync(repo_root, diff_text, model=args.model),
                timeout=args.timeout,
            )
        )
    except TimeoutError:
        print(
            f"\nError: Agent run timed out after {args.timeout}s. "
            "Re-run with --verbose to inspect harness logs.",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
