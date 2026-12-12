# Release Notes -- v0.6.1

> Released: 2026-12-11

SwiftKG 0.6.1 stops `swiftkg analyze` from listing live Swift code as orphaned.
On Knowledge Press, a SwiftUI and Metal app, the list drops from 185
declarations to 26, and to 22 with the tree-sitter-swift 0.7.4 grammar that a
new install gets. The call graph behind it is more complete and has fewer wrong
edges, so `callers`, `query` and the rankings improve with it.

## What changed

**Calls on typed values resolve.** SwiftKG now reads the type written for a
property, parameter, local or function result, and sends the call to that
type's method. It still infers nothing: when the type is not written down, the
call stays an unresolved `sym:` stub rather than a guess.

**Calls that were missed are found.** Long SwiftUI bodies no longer lose their
innermost calls. Initial values of stored properties, property observers and
subscripts are scanned, and so are calls behind an operator or a force unwrap.
A function passed by name, as in `Button(action: submit)`, counts as used.

**Some code never has a visible caller.** Overrides, operators and methods that
satisfy a protocol are called by the runtime or through the protocol, so they
are no longer reported. The conformance has to be in the source, so dead code
with a familiar name is still listed.

**The Public API table leaves out tests**, and `analyze` ranks with the same
edges `rank_nodes` already used.

## Upgrading

Rebuild each Swift graph with `swiftkg build` to get the new edges; until then
an existing graph keeps its old ones. The API, the CLI and the MCP tools are
unchanged. The orphan list is still a list of candidates:
[docs/Analyze.md](https://github.com/Flux-Frontiers/swift_kg/blob/main/docs/Analyze.md)
names the uses it cannot see.

---

_Full changelog: [CHANGELOG.md](CHANGELOG.md)_
