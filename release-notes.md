# Release Notes -- v0.8.0

> Released: 2026-12-29

SwiftKG now installs as a plugin in Codex as well as Claude Code, and saving a
snapshot of an unchanged graph says so instead of adding a copy.

## What changed

**The plugin installs in Codex.** The `swiftkg` plugin comes from the same
`flux-frontiers` marketplace that Claude Code uses, and starts the same MCP
server.

**Unchanged snapshots.** With kgmodule-utils 0.41 or later, nothing is saved
when the graph matches the last snapshot. `swiftkg snapshot save` then printed
`None` as the saved path; it and `swiftkg init` now say that nothing changed. An
unchanged graph is also recognized reliably. Before, the count of saved
snapshots was part of the comparison, so every save looked like a change.

## Upgrading

Upgrade with `uv tool upgrade swift-kg` or `pip install -U swift-kg`. The package
now requires kgmodule-utils 0.40.0 or later. Existing graphs need no rebuild.

---

_Full changelog: [CHANGELOG.md](CHANGELOG.md)_
