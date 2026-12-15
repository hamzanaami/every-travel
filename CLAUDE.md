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

### Gemini quota (free tier): spend requests sparingly

- Limits are per model: **5 requests/minute** and **20 requests/day** (the daily quota resets around
  midnight Pacific time). The configured model is `GEMINI_MODEL` in `.env`; do not change it unless the
  developer asks. `gemini-3.7-flash` appears to share `gemini-3.8-flash`'s quota (alias).
- Aim for **at most ~3 Gemini calls per work session** and one call per decision; use the second allowed
  exchange only when the first answer is wrong or incomplete on a point that changes the decision.
- Batch: put all open questions for a decision into one well-prepared `ask_gemini` call rather than
  several small ones. Prefer one `review_code` on the final diff over reviewing every intermediate step.
- Don't consult Gemini for small fixes, docs-only changes, or questions answerable from the code or
  official docs.
- The MCP server retries 429/5xx up to 3 times, so one failing call can cost up to 4 requests. On a
  daily-quota 429 (`RESOURCE_EXHAUSTED` per day), stop calling Gemini for the day: record the owed
  consultation in `suivi.md` and continue, or write a brief the developer can paste into Gemini's web app.
- Record each consultation (question, verdict, adopted/rejected) in `ARCHITECTURE.md` so it never has to be
  asked twice.

## General

- Never commit secrets. `.env` is git-ignored; only `.env.example` is committed.
- Run the tests before declaring a task done.
  - Core package (repo root): `uv run pytest -q`
  - Gemini MCP server: `uv run --directory tools/gemini-mcp pytest -q`
- Elapsed time between datetimes always goes through `models.elapsed()` (UTC), never `b - a`
  directly: same-tzinfo subtraction in Python ignores DST.
- Design decisions and their rationale live in `ARCHITECTURE.md`; update it when one changes.
