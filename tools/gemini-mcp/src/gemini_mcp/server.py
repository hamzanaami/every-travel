"""MCP server exposing Gemini as an advisory second opinion.

Run over stdio (what Claude Code expects):  uv run gemini-mcp
"""

from __future__ import annotations

import logging
import sys

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from .advisor import Advisor, AdvisorError
from .config import ConfigError, Settings, load_env_file

# stdout carries the MCP protocol; logs must go to stderr.
logging.basicConfig(stream=sys.stderr, level=logging.INFO, format="%(levelname)s gemini-mcp: %(message)s")
log = logging.getLogger("gemini_mcp")

mcp = MCPServer(
    "gemini-advisor",
    instructions=(
        "Advisory second opinions from Google Gemini. Its output is advice, not a decision. "
        "Send concise summaries and relevant snippets only; never send secrets or whole repositories. "
        "Verify factual claims about libraries/APIs against official docs before acting."
    ),
)

_advisor: Advisor | None = None


def get_advisor() -> Advisor:
    """Build the advisor lazily so the server starts (and can report config errors) without a key."""
    global _advisor
    if _advisor is None:
        try:
            _advisor = Advisor(Settings.from_env())
        except ConfigError as exc:
            raise ToolError(str(exc)) from exc
    return _advisor


def set_advisor(advisor: Advisor | None) -> None:
    """Test hook: inject an advisor with a fake Gemini client."""
    global _advisor
    _advisor = advisor


@mcp.tool()
async def ask_gemini(question: str, context: str = "") -> str:
    """Ask Gemini for an architecture or design second opinion.

    Args:
        question: The decision or question, stated concisely.
        context: Relevant summary and code snippets only. Never secrets, .env contents, or a whole repo.
    """
    try:
        return await get_advisor().ask(question, context)
    except AdvisorError as exc:
        log.warning("ask_gemini failed: %s", exc)
        raise ToolError(str(exc)) from exc


@mcp.tool()
async def review_code(diff: str, focus: str = "") -> str:
    """Ask Gemini to critique a real unified diff (output of `git diff`).

    Args:
        diff: The actual unified diff, not a description of it.
        focus: Optional areas to focus on, e.g. "error handling" or "Pareto pruning correctness".
    """
    try:
        return await get_advisor().review(diff, focus)
    except AdvisorError as exc:
        log.warning("review_code failed: %s", exc)
        raise ToolError(str(exc)) from exc


def main() -> None:
    env_file = load_env_file()
    if env_file:
        log.info("loaded settings from %s", env_file)
    mcp.run("stdio")


if __name__ == "__main__":
    main()
