# meat-mcp

Live monitor + MCP server for the [Combustion Inc Predictive Thermometer](https://combustion.inc).

> v0.1 status: pre-release. README, installation guide, and first-cook walkthrough land with U7. Implementation in progress.

## What it does

Gives Claude (or any MCP client) live access to your Combustion thermometer:

- Pull current state on demand: `how's the brisket?` returns temps, prediction, time-to-ready.
- Push alerts at milestones: ntfy / webhook / native macOS notifications when alarms trip or the cook is N minutes from done.
- Set the target temperature from Claude when you opt in (`allow_writes`).

It runs as two processes: a long-running daemon that holds the Bluetooth connection (so it survives Claude restarts), and a thin stdio MCP server spawned per Claude session.

## Status

Pre-release. See [`CHANGELOG.md`](CHANGELOG.md) and [`docs/plans/`](docs/plans/) for current scope.

## License

MIT — see [`LICENSE`](LICENSE).
