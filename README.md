# every-travel

Multi-modal travel route optimizer: combines trains, buses, flights and ground transfers, explores
alternative origins and hubs (e.g. Paris → Casablanca via Lille), and returns a Pareto set of options
by cost, duration and transfer risk.

- `tools/gemini-mcp/`: local MCP server that gives Claude Code a Gemini second opinion. See its README.
- `CLAUDE.md`: working rules for Claude Code in this repo.
