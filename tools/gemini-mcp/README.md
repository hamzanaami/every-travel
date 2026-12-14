# gemini-mcp

Local MCP server (stdio) that gives Claude Code an advisory second opinion from Gemini.

| Tool | Arguments | Use |
|---|---|---|
| `ask_gemini` | `question`, `context` (optional) | Architecture/design second opinion |
| `review_code` | `diff`, `focus` (optional) | Critique of a real unified diff |

Built on the official `mcp` Python SDK (v2, `MCPServer`) and `google-genai` (`client.aio.models.generate_content`).

## Configuration (environment variables only)

| Variable | Required | Default |
|---|---|---|
| `GEMINI_API_KEY` | yes | none |
| `GEMINI_MODEL` | yes | none |
| `GEMINI_TIMEOUT_SECONDS` | no | 90 (per attempt) |
| `GEMINI_MAX_RETRIES` | no | 3 (on 408/429/5xx, with backoff) |
| `GEMINI_MAX_INPUT_CHARS` | no | 60000 per argument |

If a `.env` file exists in the working directory or any parent (the repo root), it is loaded into
the environment without overriding variables that are already set. Copy `.env.example` at the repo root.

Guards: inputs over the size limit, or that look like they contain secrets (including the Gemini key itself),
are refused before anything is sent. `review_code` refuses text that is not a unified diff.
Errors (bad key, unknown model, quota/rate limits, timeouts, network) come back as readable MCP tool errors.

## Commands (run from the repo root)

```powershell
uv run --directory tools/gemini-mcp pytest -q            # mocked tests, no key needed
uv run --directory tools/gemini-mcp gemini-mcp-smoke     # real call: needs a key in .env
claude mcp add --transport stdio gemini -- uv run --directory "$PWD\tools\gemini-mcp" gemini-mcp
claude mcp list                                          # should show: gemini ... Connected
```
