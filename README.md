# every-travel

Multi-modal travel route optimizer: combines trains, buses, flights and ground transfers, explores
alternative origins and hubs (e.g. Paris → Casablanca via Lille), and returns a Pareto set of options
by cost, duration and transfer risk.

Status: skeleton. Search, Pareto filtering and self-transfer rules work end to end on a mock
provider; no real data source is wired yet. See [ARCHITECTURE.md](ARCHITECTURE.md).

## Quick start (Python 3.12+, [uv](https://docs.astral.sh/uv/))

```powershell
uv sync
uv run every-travel PAR CAS 2027-01-15
uv run pytest -q
```

## Layout

- `src/every_travel/`: domain models, provider interface, mock provider, search engine, CLI.
- `tests/`: unit tests (no network).
- `tools/gemini-mcp/`: local MCP server that gives Claude Code a Gemini second opinion. See its README.
- `ARCHITECTURE.md`: decisions, data-source reality, Gemini's input.
- `CLAUDE.md`: working rules for Claude Code in this repo.
