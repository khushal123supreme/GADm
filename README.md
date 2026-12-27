# Guardrailed Autonomous Doc Maintainer

An autonomous documentation maintainer built with the `google-antigravity` SDK and a locked-down `stdio` MCP server. It inspects a `git diff`, reads affected code and Markdown files, and updates only outdated `.md` documentation—without exposing any shell execution or arbitrary file-write tools to the model.

## Project Structure

- `mcp_server.py` — Stdio `FastMCP` server exposing **only** 3 tools:
  - `read_code_file(path)`: read-only access to source files inside `DOC_MAINTAINER_REPO_ROOT` (blocks `.env` and `.git/`).
  - `read_markdown(path)`: read-only access to `.md` files inside `DOC_MAINTAINER_REPO_ROOT`.
  - `patch_docs(path, updated_content)`: strictly allowlisted to `.md` files inside `DOC_MAINTAINER_REPO_ROOT` (blocks `../` traversal, absolute paths, symlinks escaping the repo, and non-`.md` files).
- `agent.py` — `google-antigravity` runner (`LocalAgentConfig` + `types.McpStdioServer`) with `force_all_tools_eager=True`, elevated `mcp_max_output_bytes`, `policy.deny_all()`, and no shell or built-in edit tools.
- `tests/test_guardrails.py` — `pytest` suite covering path traversal, symlink escapes, blocked `.py`/`.env` writes, valid `.md` updates, MCP tool exposure, and agent config lock-down.
- `.github/workflows/doc-sync.yml` — GitHub Actions workflow triggered on code changes that opens a PR instead of pushing to `main`.

## Local Setup

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate
# macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
```

Run the guardrail tests:

```bash
pytest
```

Run the agent locally against a git diff:

```bash
export GEMINI_API_KEY="your-api-key"
git diff HEAD~1 > changes.diff
python agent.py --repo-root . --diff-file changes.diff
```

Validate agent config without calling the API:

```bash
python agent.py --dry-run-config
```

## GitHub Actions Setup

1. Add `GEMINI_API_KEY` to **Settings -> Secrets and variables -> Actions**.
2. Ensure **Settings -> Actions -> General -> Workflow permissions** allows **Read and write permissions** and **Allow GitHub Actions to create and approve pull requests**.
