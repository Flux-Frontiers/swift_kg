# SwiftKG cheat sheet

## Install

```bash
uv tool install swift-kg          # the global swiftkg command
uv tool upgrade swift-kg          # after a new release
pip install swift-kg              # library use only
```

Claude Code plugin (runs the global `swiftkg`):

```
/plugin marketplace add Flux-Frontiers/KGRAG
/plugin install swiftkg@flux-frontiers
```

## Build

```bash
swiftkg init --repo REPO          # model + graph + index + hook + snapshot
swiftkg build --repo REPO         # full rebuild (wipes) — correct after renames
swiftkg update --repo REPO        # incremental upsert — leaves phantom nodes
                                  #   behind for deleted or renamed symbols
swiftkg build-sqlite --repo REPO  # graph only
swiftkg build-index --repo REPO   # index only (graph must exist)
```

## Search

```bash
swiftkg query "networking layer"
swiftkg query "retry policy" -k 12 --hop 2 --rerank hybrid
swiftkg pack "request error handling" --hop 2 --out context.md
```

`--rerank` is `hybrid` (default), `semantic` or `legacy`.
Bounds: `-k` 1–100, `--hop` 0–5, `--max-nodes` 1–500, query ≤ 500 chars.

## Understand

```bash
swiftkg analyze REPO                       # 14-phase Markdown report
swiftkg analyze REPO -o report.md --write-centrality
swiftkg analyze REPO --include-dir Source   # match how the graph was built
swiftkg analyze REPO -j results.json -q     # JSON results, no progress
swiftkg explain NODE_ID --repo REPO
swiftkg centrality --db .swiftkg/graph.sqlite --top 25
swiftkg centrality --group-by module
swiftkg bridges --top 25                   # file-to-file coupling
swiftkg framework-nodes --top 25           # repo-defining hub files
```

## Snapshots

```bash
swiftkg snapshot save 0.2.0 --repo REPO --subject repo:my-app
swiftkg snapshot list
swiftkg snapshot show latest
swiftkg snapshot diff 0.1.0 0.2.0
swiftkg install-hooks --repo REPO
```

The hook is opt-in per commit: `SWIFTKG_SNAPSHOT=1 git commit …`, and
`SWIFTKG_SKIP_SNAPSHOT=1` forces it off.

## MCP

```bash
swiftkg mcp --repo REPO                    # stdio (default)
swiftkg mcp --repo REPO --transport streamable-http --port 8765
swiftkg mcp --repo REPO --manifest         # tool list as JSON, no graph needed
```

With the Claude Code plugin, each tool is named
`mcp__plugin_swiftkg_swiftkg__<tool>`, for example
`mcp__plugin_swiftkg_swiftkg__query`. Every tool and its parameters are
listed in `plugin/skills/swiftkg/references/tools.md`, which is generated
from the server.

## Node IDs

```
<prefix>:<path>:<qualname>

mod:Sources/Net/Client.swift                    file
cls:Sources/Net/Client.swift:HTTPClient         class
struct:Sources/Model/Point.swift:Point          struct
proto:Sources/Net/Client.swift:HTTPClienting    protocol
actor:Sources/Net/Pool.swift:ConnectionPool     actor
enum:Sources/Net/Client.swift:HTTPError         enum
ext:Sources/Model/Point.swift:Point             extension
fn:Sources/Util/Math.swift:magnitude            free function
meth:Sources/Net/Client.swift:HTTPClient.send   method
prop:Sources/Model/Point.swift:Point.x          property or enum case
type:Sources/Net/Client.swift:Handler           typealias
sym:Foundation                                  unresolved import or call
```

Nested types qualify through: `cls:…:Outer.Inner`, `meth:…:Outer.Inner.run`.
Extension members qualify under the extended type: `meth:…:Point.scaled`.
An extension's own ID carries its conformances (`ext:…:Point+Codable`), since
Swift allows several extensions on one type in one file; a bare
`extension Point {}` repeated in a file falls back to `Point@<line>`.

## Relations

| Relation | Meaning | Inverted with |
|---|---|---|
| `CONTAINS` | file → type, type → member | `callers(id, rel="CONTAINS")` |
| `IMPORTS` | file → `sym:<Module>` | `callers(id, rel="IMPORTS")` |
| `CALLS` | caller → callee or type initializer, called or passed by name | `callers(id)` |
| `INHERITS` | class/actor → superclass | subclasses of |
| `CONFORMS` | type/extension → protocol | conformers of |
| `EXTENDS` | extension → extended type | extensions of |

There is no `IMPLEMENTS` — Swift conformance covers it, and asking for it
raises rather than returning nothing.

## Python

```python
from swift_kg import SwiftKG

with SwiftKG(repo_root="REPO") as kg:
    kg.build(wipe=True)
    kg.query("networking layer", k=8)
    kg.pack("error handling").save("context.md")

    kg.conformers(protocol_id)   # who implements this protocol
    kg.subclasses(class_id)      # direct subclasses
    kg.extensions_of(type_id)    # extensions, wherever declared
    kg.callers(node_id, rel="CALLS")
```

`SwiftKG(repo_root="REPO", embedder=get_embedder())` uses an embedder that is
already loaded (`from kg_utils.embedder import get_embedder`), so several KGs
share one model.

## Config

```toml
[tool.swiftkg]
include = ["Sources"]   # top-level dirs to index (unset = all)
exclude = ["Vendor"]    # extra dirs to skip at every depth
```

Always skipped: `.build`, `.swiftpm`, `DerivedData`, `Pods`, `Carthage`,
`Checkouts`, `xcuserdata`, dot-directories, and `*.xcodeproj` /
`*.xcworkspace` / `*.xcassets` / `*.framework` bundles.
