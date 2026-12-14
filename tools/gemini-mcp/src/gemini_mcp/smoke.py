"""Manual smoke test against the real Gemini API: uv run gemini-mcp-smoke

Starts the real MCP server over stdio, lists its tools, and calls both of them.
Needs GEMINI_API_KEY and GEMINI_MODEL in the environment or a .env file.
"""

from __future__ import annotations

import asyncio
import os
import sys

from mcp import Client, StdioServerParameters

from .config import load_env_file

SAMPLE_DIFF = """\
diff --git a/calc.py b/calc.py
--- a/calc.py
+++ b/calc.py
@@ -1,2 +1,2 @@
 def average(xs):
-    return sum(xs) / len(xs)
+    return sum(xs) / (len(xs) - 1)
"""


async def run() -> int:
    load_env_file()
    params = StdioServerParameters(
        command=sys.executable, args=["-m", "gemini_mcp.server"], env=dict(os.environ)
    )
    async with Client(params) as client:
        tools = await client.list_tools()
        print("tools:", ", ".join(t.name for t in tools.tools))

        ask = await client.call_tool(
            "ask_gemini",
            {"question": "In one sentence: is a Pareto front a good way to present travel options by cost and duration?"},
        )
        print("\n--- ask_gemini (error=%s) ---" % ask.is_error)
        print(ask.content[0].text if ask.content else "(no content)")

        review = await client.call_tool("review_code", {"diff": SAMPLE_DIFF, "focus": "correctness"})
        print("\n--- review_code (error=%s) ---" % review.is_error)
        print(review.content[0].text if review.content else "(no content)")
        return 1 if (ask.is_error or review.is_error) else 0


def main() -> None:
    sys.exit(asyncio.run(run()))


if __name__ == "__main__":
    main()
