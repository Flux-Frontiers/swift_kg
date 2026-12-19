"""
cli/main.py — SwiftKG CLI entry point.

Usage::

    swiftkg init --repo /path/to/swift-repo
    swiftkg build --repo /path/to/swift-repo
    swiftkg query "networking layer"
    swiftkg pack "error handling" --hop 2
    swiftkg analyze /path/to/swift-repo
    swiftkg snapshot save --repo /path/to/swift-repo
    swiftkg install-hooks --repo /path/to/swift-repo
    swiftkg mcp --repo /path/to/swift-repo
"""

from __future__ import annotations

import click
from kg_utils.mcp import add_mcp_command

from swift_kg.cli.cmd_analyze import analyze
from swift_kg.cli.cmd_bridges import bridges
from swift_kg.cli.cmd_build import build, build_index, build_sqlite, update
from swift_kg.cli.cmd_centrality import centrality
from swift_kg.cli.cmd_explain import explain
from swift_kg.cli.cmd_framework_nodes import framework_nodes
from swift_kg.cli.cmd_hooks import install_hooks
from swift_kg.cli.cmd_init import init
from swift_kg.cli.cmd_mcp import build_server
from swift_kg.cli.cmd_model import download_model
from swift_kg.cli.cmd_query import pack, query
from swift_kg.cli.cmd_snapshot import snapshot
from swift_kg.cli.cmd_viz import viz, viz3d, viz_timeline


@click.group()
@click.version_option(package_name="swift-kg")
def cli() -> None:
    """SwiftKG — knowledge graph for Swift codebases."""


cli.add_command(init)
cli.add_command(build)
cli.add_command(update)
cli.add_command(build_sqlite)
cli.add_command(build_index)
cli.add_command(query)
cli.add_command(pack)
cli.add_command(analyze)
cli.add_command(explain)
cli.add_command(centrality)
cli.add_command(bridges)
cli.add_command(framework_nodes)
cli.add_command(snapshot)
cli.add_command(viz)
cli.add_command(viz3d)
cli.add_command(viz_timeline, name="viz-timeline")
cli.add_command(install_hooks)
cli.add_command(download_model)
#: The standard ``mcp`` command; registering it does not import ``mcp``.
# package= is explicit: an editable install maps no import name to its
# distribution, so kg_utils cannot find it for --write-plugin.
mcp_command = add_mcp_command(cli, build_server, package="swift-kg")
