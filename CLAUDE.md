# every-travel: working rules

Multi-modal travel route optimizer (trains, buses, flights, ground transfers) that explores
alternative origins/hubs and returns a Pareto set of options instead of a single winner.

## Gemini second opinion (MCP server `gemini`, tools `ask_gemini` and `review_code`)

- Claude Code makes the final decision on every architecture or code choice. Gemini is advisory only.
- Before any significant architecture decision or large refactor, consult Gemini (`ask_gemini`) with a
  concise summary and the relevant snippets only. Never send the whole repo, secrets, or `.env` contents.
- For code review, send the actual diff (`git diff` output) to `review_code`, not a description.
- Max 2 exchanges with Gemini per decision.
- After consulting, briefly report: what Gemini suggested, where you agree/disagree and why, and what you decided.
- Verify any factual claim from Gemini about libraries/APIs against the official docs or the code before acting on it.

## General

- Never commit secrets. `.env` is git-ignored; only `.env.example` is committed.
- Run the tests before declaring a task done.
  - Core package (repo root): `uv run pytest -q`
  - Gemini MCP server: `uv run --directory tools/gemini-mcp pytest -q`
- Elapsed time between datetimes always goes through `models.elapsed()` (UTC), never `b - a`
  directly: same-tzinfo subtraction in Python ignores DST.
- Design decisions and their rationale live in `ARCHITECTURE.md`; update it when one changes.
