#!/usr/bin/env python3
"""
extractor.py — Swift AST extractor for SwiftKG.

Uses tree-sitter to parse ``.swift`` files and emit NodeSpec / EdgeSpec objects
for the KGModule build pipeline.

Node kinds:
  module      — every indexed source file
  class       — class declaration
  struct      — struct declaration
  enum        — enum declaration
  protocol    — protocol declaration
  actor       — actor declaration
  extension   — extension declaration
  function    — free function (file scope, or nested in a namespace-like scope)
  method      — function / initializer / deinitializer / subscript inside a type
  property    — stored or computed property, and file-scope `let` / `var`
  typealias   — type alias (and `associatedtype` inside a protocol)
  symbol      — unresolved import or call stub

Edge relations:
  CONTAINS    — module→type/function, type→member
  IMPORTS     — module→`sym:<Module>` (Swift imports name modules, not files)
  CALLS       — function/method/property→function/method/type-initializer,
                whether called or passed by name (``Button(action: submit)``)
  INHERITS    — class/actor→superclass
  CONFORMS    — type/extension→protocol
  EXTENDS     — extension→extended type

Two passes, and why
-------------------
Swift writes superclass inheritance and protocol conformance with identical
syntax (``: Base, Proto``), so a declaration alone never says which it is.
Pass 1 builds a repo-wide symbol table of declared type names and their kinds;
pass 2 resolves each inheritance specifier against it — a protocol target
yields CONFORMS, a class or actor target yields INHERITS — and falls back to
the language rule (only a class or actor has a superclass, written first) when
the target is external and therefore unresolvable.

The table pays for itself twice. Swift has no per-file imports *within* a
module: every file in a target sees every other file's declarations. So calls
and type references resolve across the whole repository, where a single-file
walker could only resolve within one file.

The cost is parsing each file twice rather than holding every tree in memory
at once; tree-sitter parses far faster than a large repo's trees fit in RAM.

Author: Eric G. Suchanek, PhD
"""

from __future__ import annotations

import re
from collections import ChainMap
from collections.abc import Iterator
from pathlib import Path
from typing import Any, NamedTuple

from kg_utils.extractor import KGExtractor
from kg_utils.specs import EdgeSpec, NodeSpec

try:
    import tree_sitter_swift as _tss
    from tree_sitter import Language, Parser

    # tree_sitter_swift 0.7.x's `language()` returns the grammar as an int
    # rather than the PyCapsule newer bindings hand back, so `Language()`
    # takes its deprecated overload. There is no other entry point in that
    # release; drop the suppression when tree-sitter-swift ships a capsule.
    _SWIFT_LANGUAGE = Language(_tss.language())  # ty: ignore[deprecated]
    _HAS_TREE_SITTER = True
except Exception:  # noqa: BLE001
    _HAS_TREE_SITTER = False

__all__ = [
    "SwiftCodeExtractor",
    "SymbolTable",
    "SKIP_DIRS",
    "SWIFT_EXTENSIONS",
]

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

#: Directories never indexed. Beyond the usual VCS/venv noise these are the
#: Swift-ecosystem build and dependency sinks: SwiftPM's ``.build`` and
#: ``.swiftpm``, Xcode's ``DerivedData`` and per-user state, and the vendored
#: trees CocoaPods and Carthage check in.
SKIP_DIRS: frozenset[str] = frozenset(
    {
        ".build",
        ".swiftpm",
        "DerivedData",
        "Pods",
        "Carthage",
        "Checkouts",
        "xcuserdata",
        ".git",
        ".svn",
        "__pycache__",
        ".venv",
        "venv",
        "node_modules",
        "fastlane",
        "vendor",
        ".swiftkg",
        ".pycodekg",
        ".dockg",
        ".agentkg",
        ".tscodekg",
    }
)

#: Directory *suffixes* skipped at every depth. Xcode project and workspace
#: bundles are directories, not files, and the `.swift` files inside them are
#: generated stubs rather than source.
SKIP_DIR_SUFFIXES: tuple[str, ...] = (".xcodeproj", ".xcworkspace", ".xcassets", ".framework")

SWIFT_EXTENSIONS: frozenset[str] = frozenset({".swift"})

_KIND_PREFIX: dict[str, str] = {
    "module": "mod",
    "class": "cls",
    "struct": "struct",
    "enum": "enum",
    "protocol": "proto",
    "actor": "actor",
    "extension": "ext",
    "function": "fn",
    "method": "meth",
    "property": "prop",
    "typealias": "type",
    "symbol": "sym",
}

#: ``class_declaration`` is overloaded in the Swift grammar: it covers class,
#: struct, enum, actor *and* extension, distinguished only by the
#: ``declaration_kind`` field. Matching on node type alone files every struct,
#: enum, actor and extension in a repo as a class.
_DECLARATION_KIND_TO_NODE_KIND: dict[str, str] = {
    "class": "class",
    "struct": "struct",
    "enum": "enum",
    "actor": "actor",
    "extension": "extension",
    "protocol": "protocol",
}

#: Type-like declarations that own a body of members.
_TYPE_DECL_NODES = frozenset({"class_declaration", "protocol_declaration"})

_BODY_NODES = frozenset({"class_body", "enum_class_body", "protocol_body"})

#: Member declarations found inside a type body.
_FUNCTION_MEMBERS = frozenset(
    {
        "function_declaration",
        "protocol_function_declaration",
        "init_declaration",
        "deinit_declaration",
        "subscript_declaration",
    }
)

_PROPERTY_MEMBERS = frozenset({"property_declaration", "protocol_property_declaration"})

_TYPEALIAS_MEMBERS = frozenset({"typealias_declaration", "associatedtype_declaration"})

#: Node kinds a name in the symbol table may resolve to.
_TYPE_KINDS = frozenset({"class", "struct", "enum", "protocol", "actor"})

#: Only these can sit at the head of an inheritance clause as a superclass.
_SUPERCLASS_KINDS = frozenset({"class", "actor"})

#: Types that can back an enum's raw value.  An enum writes its raw type in
#: exactly the position a superclass or first conformance occupies -- `enum
#: Sections: Int` and `class Client: Codable` are the same syntax -- so without
#: this the raw type is filed as a CONFORMS edge to `Int`, which is not a
#: protocol and not a conformance.
#:
#: Swift accepts any `ExpressibleBy*Literal` type as a raw value, which cannot
#: be decided from syntax alone.  These are the literal-backed standard-library
#: types, which is what raw values are in practice; anything else still falls
#: through to conformance, the right answer for `enum E: Error`.
_RAW_VALUE_TYPES: frozenset[str] = frozenset(
    {
        "Character",
        "Double",
        "Float",
        "Float32",
        "Float64",
        "Int",
        "Int8",
        "Int16",
        "Int32",
        "Int64",
        "String",
        "UInt",
        "UInt8",
        "UInt16",
        "UInt32",
        "UInt64",
    }
)

#: Protocols from the standard library and Apple's frameworks, which appear in
#: inheritance clauses constantly and are never declared in the repository
#: being indexed — so the symbol table cannot classify them.
#:
#: Without this, the position heuristic files `class ViewModel:
#: ObservableObject` as INHERITS, inventing a superclass for a class that has
#: none. That is not a rare miss: `ObservableObject`, `Codable`, `Error` and
#: `Sendable` are among the most common first specifiers on a Swift class.
#:
#: Deliberately limited to names that are unambiguously protocols and stable
#: across releases. It is a floor, not a database: anything absent still falls
#: through to the positional heuristic, which is correct for real superclasses.
_KNOWN_EXTERNAL_PROTOCOLS: frozenset[str] = frozenset(
    {
        # Swift standard library
        "AnyObject",
        "Actor",
        "CaseIterable",
        "Codable",
        "Comparable",
        "CustomDebugStringConvertible",
        "CustomStringConvertible",
        "Decodable",
        "Encodable",
        "Equatable",
        "Error",
        "ExpressibleByArrayLiteral",
        "ExpressibleByStringLiteral",
        "Hashable",
        "Identifiable",
        "Iterator",
        "LocalizedError",
        "RawRepresentable",
        "Sendable",
        "Sequence",
        "Collection",
        # Combine / SwiftUI / Observation
        "ObservableObject",
        "Observable",
        "Publisher",
        "Subscriber",
        "View",
        "App",
        "Scene",
        "ViewModifier",
        "Shape",
        "PreviewProvider",
        "EnvironmentKey",
        "PreferenceKey",
        "Transferable",
        # Foundation / ObjC runtime
        "NSObjectProtocol",
        "NSCopying",
        "NSCoding",
        "NSSecureCoding",
        "URLSessionDelegate",
        "URLSessionTaskDelegate",
        # UIKit / AppKit delegates and data sources
        "UIApplicationDelegate",
        "UISceneDelegate",
        "UITableViewDelegate",
        "UITableViewDataSource",
        "UICollectionViewDelegate",
        "UICollectionViewDataSource",
        "UITextFieldDelegate",
        "UIScrollViewDelegate",
        "NSApplicationDelegate",
    }
)

_IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_node_id(kind: str, rel_path: str, qualname: str = "") -> str:
    """Build a stable node ID of the form ``<prefix>:<rel_path>:<qualname>``."""
    prefix = _KIND_PREFIX.get(kind, kind[:3])
    if qualname:
        return f"{prefix}:{rel_path}:{qualname}"
    return f"{prefix}:{rel_path}"


def _node_text(node: Any, source: bytes) -> str:
    return source[node.start_byte : node.end_byte].decode("utf-8", errors="replace")


def _lineno(node: Any) -> int:
    """1-based start line."""
    return node.start_point[0] + 1


def _end_lineno(node: Any) -> int:
    """1-based end line."""
    return node.end_point[0] + 1


def _base_type_name(text: str) -> str:
    """Reduce a written type to the bare name used as a symbol-table key.

    ``Storage<Data>`` → ``Storage``; ``Swift.Array`` → ``Array``;
    ``[String: T]`` → ``""`` (a structural type names nothing).
    """
    text = text.strip()
    if not text:
        return ""
    text = text.split("<", 1)[0].strip()
    text = text.split(".")[-1].strip()
    text = text.rstrip("?!").strip()
    return text if _IDENTIFIER_RE.match(text) else ""


def _clean_doc_line(line: str) -> str:
    """Strip a doc-comment line's leader (``///``, ``*``) and surrounding space."""
    line = line.strip()
    if line.startswith("///"):
        line = line[3:]
    elif line.startswith("//"):
        line = line[2:]
    elif line.startswith("*"):
        line = line[1:]
    return line.strip()


def _doc_from_multiline(text: str) -> str:
    """Extract the body of a ``/** … */`` or ``/// …`` block comment."""
    inner = text.strip()
    if inner.startswith("/**"):
        inner = inner[3:]
    elif inner.startswith("/*"):
        inner = inner[2:]
    if inner.endswith("*/"):
        inner = inner[:-2]
    lines = [_clean_doc_line(ln) for ln in inner.splitlines()]
    return " ".join(ln for ln in lines if ln)


def _extract_doc(node: Any, source: bytes) -> str:
    """Return the doc comment immediately preceding ``node``.

    Swift spells doc comments two ways and both appear in real code: a run of
    consecutive ``///`` line comments (separate ``comment`` siblings, which is
    why this walks backwards rather than reading one), and a single
    ``/** … */`` block (one ``multiline_comment`` sibling).
    """
    parent = node.parent
    if parent is None:
        return ""

    children = list(parent.children)
    idx = next((i for i, c in enumerate(children) if c.id == node.id), -1)
    if idx <= 0:
        return ""

    # A `/** … */` block is a single sibling.
    prev = children[idx - 1]
    if prev.type == "multiline_comment":
        text = _node_text(prev, source)
        return _doc_from_multiline(text) if text.strip().startswith("/**") else ""

    # A `///` doc comment is a run of consecutive `comment` siblings.
    collected: list[str] = []
    cursor = idx - 1
    while cursor >= 0 and children[cursor].type == "comment":
        text = _node_text(children[cursor], source).strip()
        if not text.startswith("///"):
            break
        collected.append(_clean_doc_line(text))
        cursor -= 1

    collected.reverse()
    return " ".join(ln for ln in collected if ln)


def _declaration_kind(node: Any, source: bytes) -> str:
    """Map a declaration node to a SwiftKG node kind.

    Reads the ``declaration_kind`` field, which is the only thing separating a
    struct from a class from an extension in this grammar.
    """
    field = node.child_by_field_name("declaration_kind")
    if field is not None:
        return _DECLARATION_KIND_TO_NODE_KIND.get(_node_text(field, source).strip(), "class")
    if node.type == "protocol_declaration":
        return "protocol"
    return "class"


def _declared_name(node: Any, source: bytes) -> str:
    """Return the declared type name for a type-like declaration.

    An ``extension``'s ``name`` field is a ``user_type`` rather than a
    ``type_identifier``, so this reduces whatever it finds to a bare name.
    """
    name_node = node.child_by_field_name("name")
    if name_node is None:
        return ""
    return _base_type_name(_node_text(name_node, source))


def _member_names(node: Any, source: bytes) -> list[str]:
    """Return every name a property declaration binds.

    `let a: Int, b: Int` is one `property_declaration` with two `pattern`
    fields, so reading only the first silently drops the rest.
    """
    names: list[str] = []
    for child in node.children:
        if child.type != "pattern":
            continue
        bound = child.child_by_field_name("bound_identifier")
        text = _node_text(bound if bound is not None else child, source).strip()
        if _IDENTIFIER_RE.match(text):
            names.append(text)
    if names:
        return names
    single = _member_name(node, source)
    return [single] if single and _IDENTIFIER_RE.match(single) else []


def _member_name(node: Any, source: bytes) -> str:
    """Return the declared name of a member declaration.

    ``function_declaration`` carries two ``name`` fields — the function name
    and the return type — and ``child_by_field_name`` returns the first, which
    is what we want. ``subscript_declaration`` carries *only* the return-type
    ``name``, so it is named literally instead.
    """
    if node.type == "subscript_declaration":
        return "subscript"
    if node.type == "deinit_declaration":
        return "deinit"
    if node.type == "init_declaration":
        return "init"

    name_node = node.child_by_field_name("name")
    if name_node is None:
        return ""

    if name_node.type == "pattern":
        bound = name_node.child_by_field_name("bound_identifier")
        if bound is not None:
            return _node_text(bound, source).strip()
        return _node_text(name_node, source).strip()

    return _node_text(name_node, source).strip()


def _property_code(node: Any, name: str, source: bytes) -> list[Any]:
    """Return the nodes holding the code that belongs to one declared property.

    ``let a = f(), b = g()`` is one declaration, so each name takes only the
    value written after it.
    """
    code: list[Any] = []
    owner = name
    for index, child in enumerate(node.children):
        if child.type == "pattern":
            owner = _bound_name(child, source) or name
        elif owner == name and (
            child.type == "willset_didset_block"
            or node.field_name_for_child(index) in ("value", "computed_value")
        ):
            code.append(child)
    return code


def _is_override(node: Any) -> bool:
    """Return True if a declaration carries the ``override`` modifier."""
    modifiers = next((c for c in node.children if c.type == "modifiers"), None)
    return modifiers is not None and any(
        c.type == "member_modifier" and c.text == b"override" for c in modifiers.children
    )


#: Swift access levels, ordered least to most visible. `internal` is the
#: language default and is what an unmodified declaration gets.
_VISIBILITY_LEVELS = ("private", "fileprivate", "internal", "package", "public", "open")


def _declared_visibility(node: Any, source: bytes) -> str | None:
    """Return the access level written on a declaration, or ``None`` if absent."""
    modifiers = next((c for c in node.children if c.type == "modifiers"), None)
    if modifiers is None:
        return None
    for child in modifiers.children:
        if child.type == "visibility_modifier":
            level = _node_text(child, source).strip()
            if level in _VISIBILITY_LEVELS:
                return level
    return None


def _visibility(node: Any, source: bytes, inherited: str | None = None) -> str:
    """Return a declaration's effective Swift access level.

    Swift states visibility with a keyword, so this is a fact about the code
    rather than the naming convention (a `_` prefix) that the Python and
    JavaScript modules have to infer it from.

    ``inherited`` carries the two cases where Swift's default is *not*
    ``internal``, and both are common enough that ignoring them mis-reports a
    large share of a real codebase's public surface:

    * **`public extension`** gives its members public access by default, so an
      unmodified `func` inside one is public. (A `public class` does *not*
      work this way — its members still default to internal, which is why this
      is passed in per scope rather than inherited by every type.)
    * **A protocol requirement** has the protocol's own access level; there is
      no way to write a different one.

    An explicit modifier on the member always wins.

    :param node: The declaration node.
    :param source: File bytes.
    :param inherited: Access level the enclosing scope confers on members that
        declare none, or ``None`` for Swift's plain ``internal`` default.
    :return: One of :data:`_VISIBILITY_LEVELS`.
    """
    declared = _declared_visibility(node, source)
    if declared is not None:
        return declared
    return inherited or "internal"


def _inheritance_targets(node: Any, source: bytes) -> list[str]:
    """Return the bare names in a declaration's inheritance clause, in order."""
    names: list[str] = []
    for child in node.children:
        if child.type != "inheritance_specifier":
            continue
        target = child.child_by_field_name("inherits_from")
        text = _node_text(target if target is not None else child, source)
        name = _base_type_name(text)
        if name:
            names.append(name)
    return names


def _is_subscript_access(call_node: Any, source: bytes) -> bool:
    """Return True for ``items[id]``, which the grammar parses as a call.

    Treating it as one wires every stored collection into the CALLS graph as a
    callee.
    """
    suffix = call_node.children[-1]
    return suffix.type == "call_suffix" and _node_text(suffix, source).lstrip().startswith("[")


def _without_operators(node: Any) -> Any:
    """Return the operand a call or member access applies to.

    The grammar binds an operator tighter than the call after it: ``!ready()``
    is a call whose head is ``!ready``, and ``a * b.size()`` one whose receiver
    is ``a * b``.  Parentheses in the source are a ``tuple_expression``, so an
    operator found here never applies to the result.  An implicit member
    (``.shared``) is a ``prefix_expression`` too, and stays as it is, since
    what it belongs to is not written.
    """
    while True:
        if node.type == "prefix_expression" and node.children[0].type != ".":
            operand = node.child_by_field_name("target")
        else:
            operand = node.child_by_field_name("rhs")
        if operand is None:
            return node
        node = operand


def _navigation_member(node: Any, source: bytes) -> str:
    """Return ``c`` for the ``navigation_expression`` ``a.b.c``, or ``""``."""
    suffix = node.child_by_field_name("suffix")
    member = suffix.child_by_field_name("suffix") if suffix is not None else None
    text = _node_text(member, source).strip() if member is not None else ""
    return text if _IDENTIFIER_RE.match(text) else ""


def _written_type(node: Any, source: bytes) -> str:
    """Return the nominal type a type node names, e.g. ``Cart.View`` for ``Cart.View?``.

    Optionality, ``some`` and ``any`` are dropped because a member call reads
    the same through them.  Anything that is not one named type (an array, a
    tuple, a function, a composition) yields ``""``.
    """
    if node.type == "type_annotation":
        node = node.child_by_field_name("name")
    while node is not None and node.type in ("optional_type", "opaque_type", "existential_type"):
        node = node.child_by_field_name("wrapped") or next(iter(node.named_children), None)
    if node is None or node.type != "user_type":
        return ""
    return ".".join(_node_text(c, source) for c in node.children if c.type == "type_identifier")


def _declared_value_types(node: Any, source: bytes) -> dict[str, str]:
    """Map each name a function or property declares to the type it yields.

    For a function that is its return type.  For a property it is the
    annotation, the type in ``@Environment(Type.self)``, or the type an
    initializer call names (``= Scanner()``).  A type that is not written down
    is ``""``: the name is known, its type is not.

    :param node: A function or property declaration node.
    :param source: File bytes.
    :return: Name to written type.
    """
    if node.type not in _PROPERTY_MEMBERS:
        result = node.children_by_field_name("name")[1:]
        return {_member_name(node, source): _written_type(result[0], source) if result else ""}

    environment = ""
    modifiers = next((c for c in node.children if c.type == "modifiers"), None)
    for attribute in modifiers.children if modifiers is not None else ():
        match = re.match(r"@Environment\(\s*([\w.]+)\.self\s*\)", _node_text(attribute, source))
        if match:
            environment = match.group(1)

    types = dict.fromkeys(_member_names(node, source), environment)
    name = ""
    for child in node.children:
        if child.type == "pattern":
            name = _bound_name(child, source)
        elif child.type == "type_annotation" and name in types:
            types[name] = _written_type(child, source)
        elif child.type == "call_expression" and types.get(name) == "":
            # Only an uppercase head is a type; `= makeScanner()` says nothing.
            head = _node_text(child.children[0], source)
            if re.fullmatch(r"[A-Z]\w*(\.[A-Z]\w*)*", head):
                types[name] = head
    return types


def _bound_name(pattern: Any, source: bytes) -> str:
    """Return the single name a ``pattern`` binds, or ``""`` for a tuple or enum case."""
    bound = pattern.child_by_field_name("bound_identifier")
    return _node_text(bound, source) if bound is not None else ""


def _trailing_closure(node: Any) -> Any | None:
    """Return the closure an expression ends with, if it is a call that has one."""
    while node.type in ("try_expression", "await_expression"):
        node = node.child_by_field_name("expr")
    if node.type != "call_expression":
        return None
    return next((c for c in node.children[-1].children if c.type == "lambda_literal"), None)


def _pattern_names(pattern: Any, source: bytes) -> Iterator[str]:
    """Yield every name a pattern binds.

    An identifier after a dot is an enum case being matched (``.play``), not a
    name being bound.
    """
    previous = ""
    for child in pattern.children:
        if child.type == "pattern":
            yield from _pattern_names(child, source)
        elif child.type == "simple_identifier" and previous != ".":
            yield _node_text(child, source)
        previous = child.type


# ---------------------------------------------------------------------------
# File discovery
# ---------------------------------------------------------------------------


def _skip_directory(name: str, excludes: frozenset[str] | set[str]) -> bool:
    if name in excludes:
        return True
    return any(name.endswith(suffix) for suffix in SKIP_DIR_SUFFIXES)


def find_swift_files(
    repo_root: Path,
    include: set[str] | None = None,
    exclude: set[str] | None = None,
) -> list[Path]:
    """Walk ``repo_root`` and return every indexable Swift source file.

    :param repo_root: Repository root to walk.
    :param include: Top-level directory names to include (empty = all).
    :param exclude: Extra directory names to exclude at every depth.
    :return: Sorted list of absolute paths.
    """
    include = include or set()
    all_excludes = SKIP_DIRS | (exclude or set())
    result: list[Path] = []

    def _walk(directory: Path, depth: int) -> None:
        try:
            entries = sorted(directory.iterdir())
        except (PermissionError, OSError):
            return
        for entry in entries:
            if entry.is_dir():
                if entry.name.startswith("."):
                    continue
                if _skip_directory(entry.name, all_excludes):
                    continue
                if depth == 0 and include and entry.name not in include:
                    continue
                _walk(entry, depth + 1)
            elif entry.is_file() and entry.suffix in SWIFT_EXTENSIONS:
                result.append(entry)

    _walk(repo_root, depth=0)
    return result


def local_spm_targets(repo_root: Path) -> set[str]:
    """Return module names that look like local SwiftPM targets.

    An ``import`` names a module, never a file, so imports cannot resolve to
    nodes the way TypeScript's path imports do. What *can* be recovered without
    building the package is whether the imported module is first-party: SwiftPM
    lays targets out as ``Sources/<Target>/`` and ``Tests/<Target>/``. The
    answer rides along in IMPORTS edge metadata rather than inventing a node
    kind for something the graph cannot fully model.
    """
    targets: set[str] = set()
    for root_name in ("Sources", "Tests", "Source"):
        root = repo_root / root_name
        if not root.is_dir():
            continue
        try:
            for entry in root.iterdir():
                if entry.is_dir() and not entry.name.startswith("."):
                    targets.add(entry.name)
        except OSError:
            continue
    return targets


# ---------------------------------------------------------------------------
# Symbol table (pass 1)
# ---------------------------------------------------------------------------


class SymbolTable:
    """Repo-wide index of declared names, built by the extractor's first pass.

    Swift has no per-file imports within a module, so a name declared anywhere
    in the repository is visible everywhere in it. That makes a repo-wide table
    the correct resolution scope — not an approximation of one.

    Every lookup returns a match only when it is *unambiguous*. A name declared
    twice resolves to nothing rather than to an arbitrary one of them, so an
    unresolved reference becomes an honest ``sym:`` stub instead of a
    confidently wrong edge.
    """

    def __init__(self) -> None:
        #: qualified type name → list of (kind, node_id).  A type declared at
        #: file scope is keyed by its bare name; a nested one by
        #: "Outer.Inner", because that is the only name it answers to from
        #: outside ``Outer``.
        self.types: dict[str, list[tuple[str, str]]] = {}
        #: free function name → list of node_id
        self.functions: dict[str, list[str]] = {}
        #: bare method name → list of node_id
        self.methods: dict[str, list[str]] = {}
        #: "Outer.Type.member" -> list of node_id
        self.qualified: dict[str, list[str]] = {}
        #: the same keys, plus bare file-scope names -> the types written for
        #: that member's value, each with the scope it was written in
        self.value_types: dict[str, set[tuple[str, tuple[str, ...]]]] = {}
        #: qualified type name -> (base, scope) for each inheritance specifier
        self.bases: dict[str, list[tuple[str, tuple[str, ...]]]] = {}

    # -- population -----------------------------------------------------

    def add_type(self, qualname: str, kind: str, node_id: str) -> None:
        """Register a type under its *qualified* name.

        :param qualname: Dotted path from file scope, e.g. ``PathMonitor.Result``.
            A nested type is deliberately not registered under its bare name --
            see :meth:`_scoped_names`.
        """
        self.types.setdefault(qualname, []).append((kind, node_id))

    def add_function(self, name: str, node_id: str) -> None:
        self.functions.setdefault(name, []).append(node_id)

    def add_method(self, owner: str, name: str, node_id: str) -> None:
        self.methods.setdefault(name, []).append(node_id)
        if owner:
            self.qualified.setdefault(f"{owner}.{name}", []).append(node_id)

    def add_value_type(self, owner: str, name: str, written: str) -> None:
        """Record the type ``owner.name`` yields; ``owner`` is ``""`` at file scope."""
        key = f"{owner}.{name}" if owner else name
        scope = tuple(owner.split(".")) if owner else ()
        self.value_types.setdefault(key, set()).add((written, scope))

    def add_bases(self, owner: str, bases: list[str], scope: tuple[str, ...]) -> None:
        self.bases.setdefault(owner, []).extend((base, scope) for base in bases)

    # -- lookup ---------------------------------------------------------

    @staticmethod
    def _scoped_names(name: str, scope: tuple[str, ...]) -> list[str]:
        """Return the keys to try for ``name``, innermost enclosing scope first.

        Swift resolves a type name outward through the enclosing scopes before
        reaching file scope, and a nested type is *not* visible by its bare
        name from outside the type that declares it.  So ``Result`` written
        inside ``PathMonitor`` tries ``PathMonitor.Result`` first and bare
        ``Result`` last, while ``Result`` written at file scope tries only the
        bare name -- and therefore misses a nested declaration, which is the
        correct answer.  Without this, a uniquely-named nested type captures
        every same-named reference in the repository, including references to
        a standard-library type of that name.

        :param name: Type name as written.  Already-qualified names are used
            as-is.
        :param scope: Enclosing type names, outermost first.
        """
        if "." in name or not scope:
            return [name]
        nested = [".".join((*scope[:depth], name)) for depth in range(len(scope), 0, -1)]
        return [*nested, name]

    def type_kind(self, name: str, scope: tuple[str, ...] = ()) -> str | None:
        """Return the declared kind of ``name``, or ``None`` if unknown/ambiguous.

        :param scope: Enclosing type names, so a nested declaration can shadow
            an outer one exactly as it does in Swift.
        """
        for key in self._scoped_names(name, scope):
            entries = self.types.get(key)
            if not entries:
                continue
            kinds = {kind for kind, _ in entries}
            return kinds.pop() if len(kinds) == 1 else None
        return None

    def type_id(self, name: str, scope: tuple[str, ...] = ()) -> str | None:
        """Return the node ID declaring ``name``, or ``None`` if unknown/ambiguous.

        :param scope: Enclosing type names, so a nested declaration can shadow
            an outer one exactly as it does in Swift.
        """
        for key in self._scoped_names(name, scope):
            entries = self.types.get(key)
            if not entries:
                continue
            return entries[0][1] if len(entries) == 1 else None
        return None

    def type_key(self, name: str, scope: tuple[str, ...] = ()) -> str:
        """Return the qualified name ``name`` refers to from ``scope``.

        A name the repository does not declare is returned as written, because
        an ``extension Color`` still gives ``Color`` first-party members.
        """
        for key in self._scoped_names(name, scope):
            if key in self.types:
                return key
        return name

    def lineage(self, type_name: str) -> Iterator[str]:
        """Yield ``type_name``, then every base it inherits from, nearest first."""
        queue, seen = [type_name], set()
        while queue:
            key = queue.pop(0)
            if key in seen:
                continue
            seen.add(key)
            yield key
            queue.extend(self.type_key(base, scope) for base, scope in self.bases.get(key, ()))

    def members(self, type_name: str, name: str) -> list[str]:
        """Return the node IDs ``type_name.name`` may mean, nearest declaration first."""
        for key in self.lineage(type_name):
            if found := self.qualified.get(f"{key}.{name}"):
                return found
        return []

    def value_type(self, type_name: str, name: str) -> str | None:
        """Return the qualified type of ``type_name.name``, or ``None`` if not certain.

        :param type_name: Qualified owner, or ``""`` for a file-scope name.
        """
        owners = self.lineage(type_name) if type_name else [""]
        for owner in owners:
            written = self.value_types.get(f"{owner}.{name}" if owner else name)
            if not written:
                continue
            if len(written) > 1:
                return None
            text, scope = next(iter(written))
            if text == "Self":
                return type_name
            return self.type_key(text, scope) if text else None
        return None

    def resolve_member(self, type_name: str, callee: str) -> str | None:
        """Resolve a call to ``type_name.callee``.

        ``var open`` and ``func open(_:)`` can share a name, and it is the
        function that is called.
        """
        found = self.members(type_name, callee)
        return self._unique([i for i in found if not i.startswith("prop:")] or found)

    def resolve_call(self, callee: str, scope: tuple[str, ...]) -> str | None:
        """Resolve a call with no receiver, or ``None`` when it cannot be pinned down.

        Tried in order of confidence: a member of an enclosing type, a free
        function, an initializer call on a known type, and finally a
        repo-unique method name.

        :param callee: Name being called.
        :param scope: Enclosing type names, outermost first.
        """
        for depth in range(len(scope), 0, -1):
            owner = ".".join(scope[:depth])
            if self.members(owner, callee):
                return self.resolve_member(owner, callee)

        hit = self._unique(self.functions.get(callee))
        if hit:
            return hit

        # `Point(x: 1, y: 2)` is an initializer call, which in Swift is
        # written exactly like a function call on the type's own name.
        return self.type_id(callee, scope) or self._unique(self.methods.get(callee))

    def resolve_reference(self, name: str, scope: tuple[str, ...]) -> str | None:
        """Resolve a bare name used as a value to the function it names, if it is one.

        Stricter than :meth:`resolve_call`, because most bare names are not
        functions: a member of an enclosing type must be a method, and a free
        function counts only where no property we cannot see could hide it.
        """
        for depth in range(len(scope), 0, -1):
            if found := self.members(".".join(scope[:depth]), name):
                return self.as_function(found)
        owner = ".".join(scope)
        if owner and any(
            key not in self.types and key not in _KNOWN_EXTERNAL_PROTOCOLS
            for key in self.lineage(owner)
        ):
            return None
        return self._unique(self.functions.get(name))

    def as_function(self, candidates: list[str]) -> str | None:
        """Return the one candidate if it is a function or method, not a property."""
        hit = self._unique(candidates)
        return hit if hit and hit.startswith(("fn:", "meth:")) else None

    @staticmethod
    def _unique(candidates: list[str] | None) -> str | None:
        """Return the one node all ``candidates`` name; overloads share a node."""
        return candidates[0] if candidates and len(set(candidates)) == 1 else None


# ---------------------------------------------------------------------------
# Call scanner
# ---------------------------------------------------------------------------

#: Nodes whose declarations are not visible after them.
_BLOCK_NODES = frozenset(
    {
        "statements",
        "lambda_literal",
        "if_statement",
        "while_statement",
        "for_statement",
        "switch_entry",
        "catch_block",
        "computed_setter",
        "willset_clause",
        "didset_clause",
        "function_declaration",
        "class_declaration",
    }
)

#: Names Swift declares without writing them.
_IMPLICIT_NAMES: dict[str, str] = {
    "catch_block": "error",
    "computed_setter": "newValue",
    "willset_clause": "newValue",
    "didset_clause": "oldValue",
}

#: Wrappers an expression's type reads straight through.
_TRANSPARENT_FIELDS: dict[str, str] = {
    "try_expression": "expr",
    "await_expression": "expr",
    "postfix_expression": "target",
    "tuple_expression": "value",
}


class _Binding(NamedTuple):
    """A step of the walk at which names come into scope.

    :param names: The names declared.
    :param value: The expression giving a single name its value, if any.
    :param type: Qualified type when it is annotated.
    """

    names: list[str]
    value: Any | None = None
    type: str | None = None


class _CallScanner:
    """Find what one body calls, or passes by name, and resolve each target.

    Walks the body in source order carrying the names in scope: a parameter or
    local hides a member of the same name exactly where Swift says it does.
    That is what makes the declared type of ``host`` safe to use for
    ``host.load()``.  Only written types are read; nothing is inferred, so an
    unknown receiver stays unknown.

    :param source: File bytes.
    :param symbols: The completed symbol table.
    :param scope: Enclosing type names, outermost first.
    :param enclosing_super: The enclosing type's superclass as written, or ``""``.
    """

    def __init__(
        self, source: bytes, symbols: SymbolTable, scope: tuple[str, ...], enclosing_super: str
    ) -> None:
        self.source = source
        self.symbols = symbols
        self.scope = scope
        self.enclosing_super = enclosing_super
        self._misparsed_blocks: dict[int, _Binding] = {}

    def targets(self, roots: list[Any]) -> Iterator[str]:
        """Yield a node ID, or a ``sym:`` stub, for every call under ``roots``.

        Uses an explicit stack: SwiftUI bodies nest far deeper than they look,
        and a recursion guard would silently drop the innermost calls.

        :param roots: Parameters first, then the nodes holding code.
        """
        env: ChainMap[str, str | None] = ChainMap()
        stack: list[tuple[Any, ChainMap[str, str | None]]] = [(n, env) for n in reversed(roots)]
        while stack:
            node, env = stack.pop()
            if isinstance(node, _Binding):
                self._bind(node, env, env)
                continue
            if node.type == "else" and node.parent.type == "if_statement":
                env.maps[0].clear()  # `if let` names end with the first block
            if node.type == "call_expression":
                target = self._call_target(node, env)
                if target:
                    yield target
            elif node.type in ("value_argument", "selector_expression"):
                target = self._reference_target(node, env)
                if target:
                    yield target
            if node.type == "function_declaration":
                env[_member_name(node, self.source)] = None
            if node.type in _BLOCK_NODES:
                outer, env = env, env.new_child()
                if binding := self._misparsed_blocks.get(node.id):
                    self._bind(binding, env, outer)
                if node.type in _IMPLICIT_NAMES:
                    env[_IMPLICIT_NAMES[node.type]] = None
            stack.extend((step, env) for step in reversed(self._steps(node)))

    # ------------------------------------------------------------------
    # Names in scope
    # ------------------------------------------------------------------

    def _steps(self, node: Any) -> list[Any]:
        """Return a node's children, with a :class:`_Binding` where each name takes effect.

        ``let a = f(a)`` calls ``f`` with the outer ``a``, so a name is bound
        only after its value has been visited.
        """
        if node.type in ("parameter", "lambda_parameter", "capture_list_item"):
            return [*node.children, *self._parameter_bindings(node)]
        if node.type == "pattern":
            return node.children  # the declaration holding it does the binding

        steps: list[Any] = []
        pending: _Binding | None = None
        typed = False  # annotated, or destructured so that no value types it
        previous = ""
        for index, child in enumerate(node.children):
            if child.type == "pattern":
                name = (
                    _bound_name(child, self.source) if node.type == "property_declaration" else ""
                )
                pending = _Binding([name] if name else list(_pattern_names(child, self.source)))
                typed = not name
            elif node.field_name_for_child(index) == "bound_identifier":
                # `if let host` with no value rebinds the name it shadows.
                # `let self` changes nothing.
                name = _node_text(child, self.source)
                pending = _Binding([name], value=child) if name != "self" else None
                typed = False
            elif child.type == "type_annotation" and pending:
                pending = _Binding(pending.names, type=self._annotated(child))
                typed = True
            elif previous == "=" and pending:
                if not typed:
                    pending = _Binding(pending.names, value=child)
                # `if let a = await b() { ... }` parses with the block as a
                # trailing closure of the value, so the name starts there.
                block = _trailing_closure(child)
                if block is not None and node.type != "property_declaration":
                    self._misparsed_blocks[block.id] = pending
                steps += [child, pending]
                pending, previous = None, child.type
                continue
            elif pending and child.type in (",", "else", "statements", "where_clause"):
                steps.append(pending)
                pending = None
            steps.append(child)
            previous = child.type
        return [*steps, pending] if pending else steps

    def _parameter_bindings(self, node: Any) -> list[_Binding]:
        names = node.children_by_field_name("name")
        value = node.child_by_field_name("value")
        if not names or (node.type == "capture_list_item" and value is None):
            return []  # `[weak host]` is the same `host`; only `[h = host]` declares one
        written = self._annotated(names[1]) if len(names) > 1 else None
        return [_Binding([_node_text(names[0], self.source)], value, written)]

    def _bind(
        self,
        binding: _Binding,
        env: ChainMap[str, str | None],
        value_env: ChainMap[str, str | None],
    ) -> None:
        """Bring a binding's names into ``env``, typing its value in ``value_env``."""
        bound = binding.type
        if bound is None and binding.value is not None:
            bound = self._type_of(binding.value, value_env)
        env.update(dict.fromkeys(binding.names, bound))

    def _annotated(self, node: Any) -> str | None:
        written = _written_type(node, self.source)
        return self.symbols.type_key(written, self.scope) if written else None

    # ------------------------------------------------------------------
    # Types
    # ------------------------------------------------------------------

    def _type_of(self, node: Any, env: ChainMap[str, str | None]) -> str | None:
        """Return the qualified type of an expression, or ``None`` if it is not written down."""
        if node.type == "self_expression":
            return ".".join(self.scope) or None
        if node.type == "super_expression":
            return self.symbols.type_key(self.enclosing_super, self.scope) or None
        if node.type == "simple_identifier":
            return self._type_of_name(_node_text(node, self.source), env)
        if node.type == "navigation_expression":
            owner = self._receiver_type(node, env)
            member = _navigation_member(node, self.source)
            if not owner or not member:
                return None
            if member == "self":
                return owner
            nested = f"{owner}.{member}"
            return (
                nested if nested in self.symbols.types else self.symbols.value_type(owner, member)
            )
        if node.type == "call_expression":
            # `Host()` has the type it names; `model.make()` its return type.
            if _is_subscript_access(node, self.source):
                return None
            return self._type_of(node.children[0], env)
        if node.type == "constructor_expression":
            return self._annotated(node.child_by_field_name("constructed_type"))
        if node.type == "as_expression":
            return self._annotated(node.child_by_field_name("name"))
        inner = node.child_by_field_name(_TRANSPARENT_FIELDS.get(node.type, ""))
        return self._type_of(inner, env) if inner is not None else None

    def _receiver_type(self, navigation: Any, env: ChainMap[str, str | None]) -> str | None:
        """Return the type of ``a`` in the ``navigation_expression`` ``a.b``."""
        return self._type_of(_without_operators(navigation.child_by_field_name("target")), env)

    def _type_of_name(self, name: str, env: ChainMap[str, str | None]) -> str | None:
        if name in ("self", "Self"):
            return ".".join(self.scope) or None
        if name in env:
            return env[name]
        for depth in range(len(self.scope), 0, -1):
            owner = ".".join(self.scope[:depth])
            if self.symbols.members(owner, name):
                return self.symbols.value_type(owner, name)
        if name in self.symbols.value_types:
            return self.symbols.value_type("", name)
        return self.symbols.type_key(name, self.scope) if name[:1].isupper() else None

    # ------------------------------------------------------------------
    # Targets
    # ------------------------------------------------------------------

    def _call_target(self, node: Any, env: ChainMap[str, str | None]) -> str | None:
        """Return what a call expression calls, or ``None`` if it names no declaration.

        ``call_expression`` has no ``function`` field: its first child is a
        ``simple_identifier`` or a ``navigation_expression``.
        """
        if _is_subscript_access(node, self.source):
            return None
        head = _without_operators(node.children[0])
        if head.type == "simple_identifier":
            callee = _node_text(head, self.source)
            if callee in env or callee.startswith("$"):
                # A closure held in a local or parameter, or a closure
                # parameter (`$0()`).  It names no declaration, so a stub
                # would stand for nothing.
                return None
            return self.symbols.resolve_call(callee, self.scope) or f"sym:{callee}"
        if head.type == "navigation_expression":
            callee = _navigation_member(head, self.source)
            if not callee:
                return None
            receiver = self._receiver_type(head, env)
            hit = self.symbols.resolve_member(receiver, callee) if receiver else None
            return hit or f"sym:{callee}"
        return None

    def _reference_target(self, node: Any, env: ChainMap[str, str | None]) -> str | None:
        """Return the function a call argument or ``#selector`` names, or ``None``.

        Most arguments are ordinary values, so a name that is not certainly a
        first-party function yields nothing, not a stub.
        """
        if node.type == "selector_expression":
            value = next(iter(node.named_children), None)
        else:
            value = node.child_by_field_name("value")
        if value is None:
            return None
        if value.type == "simple_identifier":
            name = _node_text(value, self.source)
            return None if name in env else self.symbols.resolve_reference(name, self.scope)
        if value.type == "navigation_expression":
            owner = self._receiver_type(value, env)
            name = _navigation_member(value, self.source)
            return self.symbols.as_function(self.symbols.members(owner, name)) if owner else None
        return None


# ---------------------------------------------------------------------------
# Per-file walker
# ---------------------------------------------------------------------------


class _FileWalker:
    """Walk one parsed Swift file, emitting NodeSpec / EdgeSpec objects.

    Runs in one of two modes. In ``collect_only`` mode it populates the shared
    :class:`SymbolTable` and emits nothing; otherwise it emits the graph,
    resolving references against the now-complete table.
    """

    def __init__(
        self,
        rel_path: str,
        source: bytes,
        tree: Any,
        symbols: SymbolTable,
        *,
        collect_only: bool,
        spm_targets: frozenset[str] = frozenset(),
    ) -> None:
        self.rel_path = rel_path
        self.source = source
        self.root = tree.root_node
        self.symbols = symbols
        self.collect_only = collect_only
        self.spm_targets = spm_targets
        self._mod_id = _make_node_id("module", rel_path)
        self._emitted: list[NodeSpec | EdgeSpec] = []
        #: Extension IDs already issued for this file, for disambiguation.
        self._extension_ids: set[str] = set()

    # ------------------------------------------------------------------
    # Entry point
    # ------------------------------------------------------------------

    def walk(self) -> list[NodeSpec | EdgeSpec]:
        self._emitted = []
        if not self.collect_only:
            self._emit_module()
        self._walk_scope(
            self.root,
            owner_id=self._mod_id,
            scope=(),
            enclosing_type="",
            enclosing_super="",
            member_visibility=None,
        )
        return self._emitted

    # ------------------------------------------------------------------
    # Emission helpers
    # ------------------------------------------------------------------

    def _emit(self, item: NodeSpec | EdgeSpec) -> None:
        if not self.collect_only:
            self._emitted.append(item)

    def _emit_module(self) -> None:
        self._emitted.append(
            NodeSpec(
                node_id=self._mod_id,
                kind="module",
                name=Path(self.rel_path).name,
                qualname=self.rel_path,
                source_path=self.rel_path,
                lineno=1,
                end_lineno=self.root.end_point[0] + 1,
                docstring=self._file_doc(),
            )
        )

    def _file_doc(self) -> str:
        """Return the file's leading doc comment, if it has one."""
        for child in self.root.children:
            if child.type == "multiline_comment":
                text = _node_text(child, self.source)
                return _doc_from_multiline(text) if text.strip().startswith("/**") else ""
            if child.type == "comment":
                collected: list[str] = []
                for sibling in self.root.children:
                    if sibling.type != "comment":
                        break
                    collected.append(_clean_doc_line(_node_text(sibling, self.source)))
                return " ".join(ln for ln in collected if ln)
            if child.type != "shebang_line":
                break
        return ""

    # ------------------------------------------------------------------
    # Scope walker
    # ------------------------------------------------------------------

    def _walk_scope(
        self,
        node: Any,
        *,
        owner_id: str,
        scope: tuple[str, ...],
        enclosing_type: str,
        enclosing_super: str,
        member_visibility: str | None,
    ) -> None:
        """Recurse through a scope, dispatching on declaration node type.

        ``scope`` is the chain of enclosing type names, which is what makes
        ``Service.Inner.deep`` come out qualified rather than flat.
        """
        for child in node.children:
            t = child.type

            if t == "import_declaration":
                self._handle_import(child)

            elif t in _TYPE_DECL_NODES:
                self._handle_type_declaration(
                    child, owner_id=owner_id, scope=scope, member_visibility=member_visibility
                )

            elif t in _FUNCTION_MEMBERS:
                self._handle_callable(
                    child,
                    owner_id=owner_id,
                    scope=scope,
                    enclosing_type=enclosing_type,
                    enclosing_super=enclosing_super,
                    member_visibility=member_visibility,
                )

            elif t in _PROPERTY_MEMBERS:
                self._handle_property(
                    child,
                    owner_id=owner_id,
                    scope=scope,
                    enclosing_type=enclosing_type,
                    enclosing_super=enclosing_super,
                    member_visibility=member_visibility,
                )

            elif t in _TYPEALIAS_MEMBERS:
                self._handle_typealias(
                    child, owner_id=owner_id, scope=scope, member_visibility=member_visibility
                )

            elif t == "enum_entry":
                self._handle_enum_entry(child, owner_id=owner_id, scope=scope)

            else:
                # `#if DEBUG` guarded declarations stay top-level siblings of a
                # `directive` node, and `statements` wraps file-scope code, so
                # recursing through unrecognised nodes reaches both.
                self._walk_scope(
                    child,
                    owner_id=owner_id,
                    scope=scope,
                    enclosing_type=enclosing_type,
                    enclosing_super=enclosing_super,
                    member_visibility=member_visibility,
                )

    # ------------------------------------------------------------------
    # Imports
    # ------------------------------------------------------------------

    def _handle_import(self, node: Any) -> None:
        target = node.child_by_field_name("module") or next(
            (c for c in node.children if c.type in ("identifier", "simple_identifier")), None
        )
        if target is None:
            return
        # `import struct Foundation.Data` names a submodule path; the first
        # component is the module.
        raw = _node_text(target, self.source).strip()
        module_name = raw.split(".")[0].strip()
        if not _IDENTIFIER_RE.match(module_name):
            return
        self._emit(
            EdgeSpec(
                source_id=self._mod_id,
                target_id=f"sym:{module_name}",
                relation="IMPORTS",
                metadata={"local": module_name in self.spm_targets},
            )
        )

    # ------------------------------------------------------------------
    # Type declarations
    # ------------------------------------------------------------------

    def _handle_type_declaration(
        self,
        node: Any,
        *,
        owner_id: str,
        scope: tuple[str, ...],
        member_visibility: str | None,
    ) -> None:
        kind = _declaration_kind(node, self.source)
        name = _declared_name(node, self.source)
        if not name:
            return

        if kind == "extension":
            self._handle_extension(
                node, name=name, owner_id=owner_id, member_visibility=member_visibility
            )
            return

        qualname = ".".join((*scope, name))
        node_id = _make_node_id(kind, self.rel_path, qualname)

        if self.collect_only:
            self.symbols.add_type(qualname, kind, node_id)
            self.symbols.add_bases(qualname, _inheritance_targets(node, self.source), scope)
        else:
            self._emitted.append(
                NodeSpec(
                    node_id=node_id,
                    kind=kind,
                    name=name,
                    qualname=qualname,
                    source_path=self.rel_path,
                    lineno=_lineno(node),
                    end_lineno=_end_lineno(node),
                    docstring=_extract_doc(node, self.source),
                    metadata={
                        "declaration_kind": kind,
                        "visibility": _visibility(node, self.source, member_visibility),
                    },
                )
            )
            self._emitted.append(
                EdgeSpec(source_id=owner_id, target_id=node_id, relation="CONTAINS")
            )
            self._emit_inheritance(node, subject_id=node_id, subject_kind=kind, scope=scope)

        # A protocol requirement has the protocol's own access level and cannot
        # declare a different one. Every other type's members default to
        # `internal` regardless of the type's own level, so nothing is inherited.
        own_visibility = _visibility(node, self.source, member_visibility)
        self._walk_body(
            node,
            owner_id=node_id,
            scope=(*scope, name),
            enclosing_type=qualname,
            enclosing_super=self._superclass_of(node, kind, scope),
            member_visibility=own_visibility if kind == "protocol" else None,
        )

    def _extension_node_id(self, node: Any, name: str) -> str:
        """Return a unique node ID for one extension.

        Swift allows any number of extensions on the same type in the same
        file, and it is idiomatic to write one per conformance. Keying on the
        extended type alone collides, and the collision is silent: the store
        upserts by node ID, so the second extension overwrites the first and
        the graph simply loses one.

        The conformance list is the discriminator, because it is both stable
        under edits elsewhere in the file and how the extension is actually
        referred to -- "the Codable extension". A bare `extension Point {}`
        has nothing to name it by, so a repeat falls back to its start line.

        :param node: The extension declaration node.
        :param name: Bare name of the extended type.
        :return: A node ID unique within this file.
        """
        bases = _inheritance_targets(node, self.source)
        qualname = f"{name}+{'+'.join(bases)}" if bases else name
        node_id = _make_node_id("extension", self.rel_path, qualname)
        if node_id in self._extension_ids:
            node_id = _make_node_id("extension", self.rel_path, f"{qualname}@{_lineno(node)}")
        self._extension_ids.add(node_id)
        return node_id

    def _handle_extension(
        self, node: Any, *, name: str, owner_id: str, member_visibility: str | None
    ) -> None:
        """Emit an extension as its own node, with members qualified under the extended type.

        Extensions are a unit of authorship in Swift, not a syntactic wrapper:
        a conformance is routinely declared in an extension in a different file
        from the type it extends. Folding the members into the type would lose
        where the code actually lives, so the extension gets a node and an
        EXTENDS edge, while its members are still qualified as ``Type.member``
        so they read as members of the type.
        """
        node_id = self._extension_node_id(node, name)
        # `extension ForestTree.Book` extends the nested type, whose members
        # answer to its full path.
        extended = _written_type(node.child_by_field_name("name"), self.source) or name

        if self.collect_only:
            self.symbols.add_bases(extended, _inheritance_targets(node, self.source), ())
        else:
            self._emitted.append(
                NodeSpec(
                    node_id=node_id,
                    kind="extension",
                    name=name,
                    qualname=name,
                    source_path=self.rel_path,
                    lineno=_lineno(node),
                    end_lineno=_end_lineno(node),
                    docstring=_extract_doc(node, self.source),
                    metadata={
                        "declaration_kind": "extension",
                        "extends": name,
                        "visibility": _visibility(node, self.source, member_visibility),
                    },
                )
            )
            self._emitted.append(
                EdgeSpec(source_id=self._mod_id, target_id=node_id, relation="CONTAINS")
            )
            target_id = self.symbols.type_id(name) or f"sym:{name}"
            self._emitted.append(
                EdgeSpec(source_id=node_id, target_id=target_id, relation="EXTENDS")
            )
            # Everything in an extension's inheritance clause is a protocol:
            # extensions add conformance, never a superclass.
            for base in _inheritance_targets(node, self.source):
                base_id = self.symbols.type_id(base) or f"sym:{base}"
                self._emitted.append(
                    EdgeSpec(source_id=node_id, target_id=base_id, relation="CONFORMS")
                )

        # `public extension` gives its members public access by default -- a
        # very common idiom, and the one place Swift's default is not
        # `internal`. `public class` does *not* work this way.
        self._walk_body(
            node,
            owner_id=node_id,
            scope=(name,),
            enclosing_type=extended,
            # An extension cannot override, so `super` has no meaning in its body.
            enclosing_super="",
            member_visibility=_declared_visibility(node, self.source),
        )

    def _walk_body(
        self,
        node: Any,
        *,
        owner_id: str,
        scope: tuple[str, ...],
        enclosing_type: str,
        enclosing_super: str,
        member_visibility: str | None,
    ) -> None:
        body = node.child_by_field_name("body")
        if body is None:
            body = next((c for c in node.children if c.type in _BODY_NODES), None)
        if body is None:
            return
        self._walk_scope(
            body,
            owner_id=owner_id,
            scope=scope,
            enclosing_type=enclosing_type,
            enclosing_super=enclosing_super,
            member_visibility=member_visibility,
        )

    def _emit_inheritance(
        self,
        node: Any,
        *,
        subject_id: str,
        subject_kind: str,
        scope: tuple[str, ...] = (),
    ) -> None:
        """Split an inheritance clause into INHERITS and CONFORMS edges.

        Swift gives no syntactic signal, so this asks the symbol table what the
        target actually is. When the target is external and unresolvable, it
        falls back to the language rule: only a class or actor may have a
        superclass, and the superclass must be written first.

        :param scope: Enclosing type names, used to resolve the clause from the
            declaration's own scope outward.
        """
        for position, base in enumerate(_inheritance_targets(node, self.source)):
            if position == 0 and subject_kind == "enum" and base in _RAW_VALUE_TYPES:
                # `enum Sections: Int` declares a raw value, not a conformance.
                continue

            target_kind = self.symbols.type_kind(base, scope)
            target_id = self.symbols.type_id(base, scope) or f"sym:{base}"

            if target_kind == "protocol" or base in _KNOWN_EXTERNAL_PROTOCOLS:
                relation = "CONFORMS"
            elif target_kind in _SUPERCLASS_KINDS:
                relation = "INHERITS"
            elif target_kind is not None:
                # A struct or enum can never be inherited from.
                relation = "CONFORMS"
            elif position == 0 and subject_kind in _SUPERCLASS_KINDS:
                relation = "INHERITS"
            else:
                relation = "CONFORMS"

            self._emitted.append(
                EdgeSpec(source_id=subject_id, target_id=target_id, relation=relation)
            )

    # ------------------------------------------------------------------
    # Callables
    # ------------------------------------------------------------------

    def _handle_callable(
        self,
        node: Any,
        *,
        owner_id: str,
        scope: tuple[str, ...],
        enclosing_type: str,
        enclosing_super: str,
        member_visibility: str | None,
    ) -> None:
        name = _member_name(node, self.source)
        if not name:
            return

        kind = "method" if scope else "function"
        qualname = ".".join((*scope, name))
        node_id = _make_node_id(kind, self.rel_path, qualname)

        if self.collect_only:
            if kind == "function":
                self.symbols.add_function(name, node_id)
            else:
                self.symbols.add_method(enclosing_type, name, node_id)
            for declared, written in _declared_value_types(node, self.source).items():
                self.symbols.add_value_type(enclosing_type, declared, written)
            return

        self._emitted.append(
            NodeSpec(
                node_id=node_id,
                kind=kind,
                name=name,
                qualname=qualname,
                source_path=self.rel_path,
                lineno=_lineno(node),
                end_lineno=_end_lineno(node),
                docstring=_extract_doc(node, self.source),
                metadata={
                    "declaration": node.type,
                    "visibility": _visibility(node, self.source, member_visibility),
                    **({"override": True} if _is_override(node) else {}),
                },
            )
        )
        self._emitted.append(EdgeSpec(source_id=owner_id, target_id=node_id, relation="CONTAINS"))
        # Parameters come first: they are in scope for the whole body. A
        # subscript's body is an unnamed `computed_property` child.
        self._emit_calls(
            [
                c
                for c in node.children
                if c.type in ("parameter", "function_body", "computed_property")
            ],
            source_id=node_id,
            enclosing_type=enclosing_type,
            enclosing_super=enclosing_super,
        )

    def _handle_property(
        self,
        node: Any,
        *,
        owner_id: str,
        scope: tuple[str, ...],
        enclosing_type: str,
        enclosing_super: str,
        member_visibility: str | None,
    ) -> None:
        names = _member_names(node, self.source)
        if not names:
            return
        if self.collect_only:
            for declared, written in _declared_value_types(node, self.source).items():
                self.symbols.add_value_type(enclosing_type, declared, written)
        for name in names:
            self._emit_property(
                node,
                name=name,
                owner_id=owner_id,
                scope=scope,
                enclosing_type=enclosing_type,
                enclosing_super=enclosing_super,
                member_visibility=member_visibility,
            )

    def _emit_property(
        self,
        node: Any,
        *,
        name: str,
        owner_id: str,
        scope: tuple[str, ...],
        enclosing_type: str,
        enclosing_super: str,
        member_visibility: str | None,
    ) -> None:
        qualname = ".".join((*scope, name))
        node_id = _make_node_id("property", self.rel_path, qualname)

        if self.collect_only:
            if scope:
                self.symbols.add_method(enclosing_type, name, node_id)
            return

        self._emitted.append(
            NodeSpec(
                node_id=node_id,
                kind="property",
                name=name,
                qualname=qualname,
                source_path=self.rel_path,
                lineno=_lineno(node),
                end_lineno=_end_lineno(node),
                docstring=_extract_doc(node, self.source),
                metadata={
                    "declaration": node.type,
                    "visibility": _visibility(node, self.source, member_visibility),
                },
            )
        )
        self._emitted.append(EdgeSpec(source_id=owner_id, target_id=node_id, relation="CONTAINS"))
        # A property's code is its computed body, its observers, or the value
        # it starts with.
        self._emit_calls(
            _property_code(node, name, self.source),
            source_id=node_id,
            enclosing_type=enclosing_type,
            enclosing_super=enclosing_super,
        )

    def _handle_typealias(
        self,
        node: Any,
        *,
        owner_id: str,
        scope: tuple[str, ...],
        member_visibility: str | None,
    ) -> None:
        name = _member_name(node, self.source)
        if not name or not _IDENTIFIER_RE.match(name):
            return

        qualname = ".".join((*scope, name))
        node_id = _make_node_id("typealias", self.rel_path, qualname)

        if self.collect_only:
            return

        self._emitted.append(
            NodeSpec(
                node_id=node_id,
                kind="typealias",
                name=name,
                qualname=qualname,
                source_path=self.rel_path,
                lineno=_lineno(node),
                end_lineno=_end_lineno(node),
                docstring=_extract_doc(node, self.source),
                metadata={
                    "declaration": node.type,
                    "visibility": _visibility(node, self.source, member_visibility),
                },
            )
        )
        self._emitted.append(EdgeSpec(source_id=owner_id, target_id=node_id, relation="CONTAINS"))

    def _handle_enum_entry(self, node: Any, *, owner_id: str, scope: tuple[str, ...]) -> None:
        """Record an enum case as a property node.

        Cases are the enum's API surface — an exhaustive `switch` is written
        against them — so they are worth indexing, and `property` is the kind
        that already means "named value member" in this schema.
        """
        name = _member_name(node, self.source)
        if not name or not _IDENTIFIER_RE.match(name):
            return

        qualname = ".".join((*scope, name))
        node_id = _make_node_id("property", self.rel_path, qualname)

        if self.collect_only:
            return

        self._emitted.append(
            NodeSpec(
                node_id=node_id,
                kind="property",
                name=name,
                qualname=qualname,
                source_path=self.rel_path,
                lineno=_lineno(node),
                end_lineno=_end_lineno(node),
                docstring=_extract_doc(node, self.source),
                metadata={"declaration": "enum_entry", "visibility": "public"},
            )
        )
        self._emitted.append(EdgeSpec(source_id=owner_id, target_id=node_id, relation="CONTAINS"))

    # ------------------------------------------------------------------
    # Superclass lookup
    # ------------------------------------------------------------------

    def _superclass_of(self, node: Any, kind: str, scope: tuple[str, ...] = ()) -> str:
        """Return the name of a declaration's superclass, or ``""`` if it has none.

        :param scope: Enclosing type names, resolved outward as Swift does.
        """
        if kind not in _SUPERCLASS_KINDS:
            return ""
        for position, base in enumerate(_inheritance_targets(node, self.source)):
            if base in _KNOWN_EXTERNAL_PROTOCOLS:
                continue
            target_kind = self.symbols.type_kind(base, scope)
            if target_kind in _SUPERCLASS_KINDS:
                return base
            if target_kind is None and position == 0:
                return base
        return ""

    # ------------------------------------------------------------------
    # Calls
    # ------------------------------------------------------------------

    def _emit_calls(
        self, roots: list[Any], *, source_id: str, enclosing_type: str, enclosing_super: str
    ) -> None:
        """Emit one CALLS edge per distinct target called or passed by name.

        :param roots: Parameters first, then the nodes holding the code.
        """
        scope = tuple(enclosing_type.split(".")) if enclosing_type else ()
        scanner = _CallScanner(self.source, self.symbols, scope, enclosing_super)
        for target_id in dict.fromkeys(scanner.targets(roots)):
            if target_id != source_id:
                self._emitted.append(
                    EdgeSpec(source_id=source_id, target_id=target_id, relation="CALLS")
                )


# ---------------------------------------------------------------------------
# Symbol stubs
# ---------------------------------------------------------------------------


def _stub_nodes(stub_relations: dict[str, set[str]]) -> Iterator[NodeSpec]:
    """Emit one ``symbol`` node per distinct ``sym:`` target an edge points at.

    Emitted once for the whole repository rather than once per file, because a
    stub is one node standing for one unresolved name and the same name is
    referenced from many files.

    Without these the graph carries edges whose target no row defines, and
    ``GraphStore.resolve_symbols`` -- which reads ``kind = 'symbol'`` rows -- has
    nothing to match first-party definitions against.

    :param stub_relations: Stub node ID mapped to the relations referencing it.
    :return: One :class:`NodeSpec` per stub, in sorted ID order.
    """
    for stub_id in sorted(stub_relations):
        name = stub_id.split(":", 1)[1]
        yield NodeSpec(
            node_id=stub_id,
            kind="symbol",
            name=name,
            qualname=name,
            # A stub stands for a name declared elsewhere -- in another module,
            # or in a framework with no source in this repository at all.
            source_path="",
            metadata={"referenced_by": sorted(stub_relations[stub_id])},
        )


# ---------------------------------------------------------------------------
# SwiftCodeExtractor
# ---------------------------------------------------------------------------


class SwiftCodeExtractor(KGExtractor):
    """KGExtractor backed by tree-sitter Swift AST parsing.

    Yields :class:`NodeSpec` and :class:`EdgeSpec` objects for every ``.swift``
    file under ``repo_path``, resolving inheritance, conformance and calls
    against a repo-wide symbol table built in a first pass.

    :param repo_path: Absolute path to the Swift repository.
    :param include: Top-level directory names to include (empty = all).
    :param exclude: Directory names to exclude at every depth.
    :param config: Optional domain config dict.
    """

    def __init__(
        self,
        repo_path: Path,
        *,
        include: set[str] | None = None,
        exclude: set[str] | None = None,
        config: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(repo_path, config)
        self._include: set[str] = include or set()
        self._exclude: set[str] = exclude or set()
        self.symbols = SymbolTable()

    # ------------------------------------------------------------------
    # KGExtractor protocol
    # ------------------------------------------------------------------

    def node_kinds(self) -> list[str]:
        return [
            "module",
            "class",
            "struct",
            "enum",
            "protocol",
            "actor",
            "extension",
            "function",
            "method",
            "property",
            "typealias",
            "symbol",
        ]

    def edge_kinds(self) -> list[str]:
        return [
            "CONTAINS",
            "IMPORTS",
            "CALLS",
            "INHERITS",
            "CONFORMS",
            "EXTENDS",
        ]

    def meaningful_node_kinds(self) -> list[str]:
        """Exclude ``symbol`` stubs from vector indexing and coverage metrics."""
        return [
            "module",
            "class",
            "struct",
            "enum",
            "protocol",
            "actor",
            "extension",
            "function",
            "method",
            "property",
            "typealias",
        ]

    def extract(self) -> Iterator[NodeSpec | EdgeSpec]:
        if not _HAS_TREE_SITTER:
            raise RuntimeError(
                "tree-sitter and tree-sitter-swift are required. "
                "Install with: pip install tree-sitter tree-sitter-swift"
            )

        files = find_swift_files(self.repo_path, self._include, self._exclude)
        spm_targets = frozenset(local_spm_targets(self.repo_path))

        # Pass 1 — build the symbol table. Nothing is emitted.
        for abs_path, rel_path, source, tree in self._parse_all(files):
            _FileWalker(
                rel_path,
                source,
                tree,
                self.symbols,
                collect_only=True,
                spm_targets=spm_targets,
            ).walk()
            del abs_path

        # Pass 2 — emit the graph, resolving against the completed table.
        stub_relations: dict[str, set[str]] = {}
        for abs_path, rel_path, source, tree in self._parse_all(files):
            for item in _FileWalker(
                rel_path,
                source,
                tree,
                self.symbols,
                collect_only=False,
                spm_targets=spm_targets,
            ).walk():
                if isinstance(item, EdgeSpec) and item.target_id.startswith("sym:"):
                    stub_relations.setdefault(item.target_id, set()).add(item.relation)
                yield item
            del abs_path

        yield from _stub_nodes(stub_relations)

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def _parse_all(self, files: list[Path]) -> Iterator[tuple[Path, str, bytes, Any]]:
        """Parse each file in turn, skipping any that cannot be read or parsed.

        Streams one tree at a time rather than retaining every tree between the
        two passes: a large Swift repository's trees do not comfortably fit in
        memory, and re-parsing is cheap by comparison.
        """
        parser = Parser(_SWIFT_LANGUAGE)
        for abs_path in files:
            try:
                rel_path = str(abs_path.relative_to(self.repo_path)).replace("\\", "/")
                source = abs_path.read_bytes()
                tree = parser.parse(source)
            except Exception:  # noqa: BLE001
                continue
            yield abs_path, rel_path, source, tree
