"""
test_orphans.py -- live Swift code that must not be reported as orphaned.

Each test writes real Swift source, runs the real extractor and analyzer over
it, and reads back either the CALLS graph or the orphan list.  The shapes are
the ones found in knowledge_press (kgrag fleet item 124).  The
negative controls matter as much as the positives: a missing edge must not be
traded for a wrong one, and dead code must still be reported.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from rich.console import Console

from swift_kg.extractor import _HAS_TREE_SITTER
from swift_kg.kg import SwiftKG
from swift_kg.swiftkg_thorough_analysis import SwiftKGAnalyzer

pytestmark = pytest.mark.skipif(not _HAS_TREE_SITTER, reason="tree-sitter-swift not installed")


class Analyzed:
    """The call pairs and orphan names of one analyzed Swift repository."""

    def __init__(self, kg: SwiftKG) -> None:
        analyzer = SwiftKGAnalyzer(kg, console=Console(quiet=True))
        analyzer.run_analysis()
        self.orphans = {f.node_id.rsplit(":", 1)[-1] for f in analyzer.orphaned_functions}
        self.coderank = {
            i.rsplit(":", 1)[-1]: score for i, score in analyzer.coderank_scores.items()
        }
        self.public_apis = {a.node_id.rsplit(":", 1)[-1]: a.fan_in for a in analyzer.public_apis}
        #: Direct CALLS edges only; a ``sym:`` target comes out as its bare name.
        self.calls = {
            (src.rsplit(":", 1)[-1], dst.rsplit(":", 1)[-1])
            for src, dst in kg.store.con.execute("SELECT src, dst FROM edges WHERE rel = 'CALLS'")
        }


@pytest.fixture
def analyze(tmp_path: Path):
    """Return a function that analyzes Swift sources given as ``path=source``."""

    def _analyze(source: str = "", **files: str) -> Analyzed:
        repo = tmp_path / "repo"
        for name, text in {"Main": source, **files}.items():
            path = repo / f"{name.replace('__', '/')}.swift"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        kg = SwiftKG(
            repo_root=repo, db_path=tmp_path / "g.sqlite", vectors_path=tmp_path / "v.sqlite"
        )
        kg.build_graph(wipe=True)
        try:
            return Analyzed(kg)
        finally:
            kg.close()

    return _analyze


# Two types share each method name, so a bare-name match can never resolve it.
_HOSTS = """
final class Host {
    func load() {}
    func idle() {}
}
final class Other {
    func load() {}
    func idle() {}
}
"""


class TestWitnessesAndOverrides:
    """Cause 1: the caller is the language or a framework, not repository code."""

    def test_operator_is_not_an_orphan(self, analyze) -> None:
        got = analyze(
            "struct Item {\n    static func == (a: Item, b: Item) -> Bool { true }\n"
            "    func spare() {}\n}\n"
        )
        assert got.orphans == {"Item.spare"}

    def test_override_is_not_an_orphan(self, analyze) -> None:
        got = analyze(
            "final class Canvas: UIView {\n"
            "    override func touchesBegan(_ t: Set<UITouch>, with e: UIEvent?) {}\n"
            "    func spare() {}\n}\n"
        )
        assert got.orphans == {"Canvas.spare"}

    def test_first_party_witness_is_not_an_orphan_but_its_dead_requirement_is(
        self, analyze
    ) -> None:
        got = analyze(
            "protocol Speaker { func speak() }\nprotocol LoudSpeaker: Speaker {}\n"
            "struct System: LoudSpeaker {\n    func speak() {}\n    func spare() {}\n}\n"
        )
        assert got.orphans == {"Speaker.speak", "System.spare"}

    def test_witness_whose_conformance_is_in_an_extension(self, analyze) -> None:
        got = analyze(
            "protocol Speaker { func speak() }\nfunc go(_ s: any Speaker) { s.speak() }\n"
            "func start(_ s: System) { go(s) }\n"
            "final class System {\n    func speak() {}\n    func spare() {}\n}\n"
            "extension System: Speaker {}\n"
        )
        assert got.orphans == {"System.spare", "start"}

    def test_known_external_protocol_witness(self, analyze) -> None:
        got = analyze(
            "struct Deco: ButtonStyle {\n    func makeBody(configuration: Configuration) {}\n"
            "    func spare() {}\n}\n"
            "final class Viewer: NSObject, MTKViewDelegate {\n"
            "    func mtkView(_ v: MTKView, drawableSizeWillChange s: CGSize) {}\n"
            "    func draw(in v: MTKView) {}\n    func spareToo() {}\n}\n"
        )
        assert got.orphans == {"Deco.spare", "Viewer.spareToo"}

    def test_same_name_without_the_conformance_is_still_an_orphan(self, analyze) -> None:
        got = analyze("struct Plain {\n    func makeBody() {}\n    func mtkView() {}\n}\n")
        assert got.orphans == {"Plain.makeBody", "Plain.mtkView"}


class TestTypedReceivers:
    """Causes 2 and 5: the receiver's declared type names the callee."""

    @pytest.mark.parametrize(
        "declaration",
        [
            "let host: Host",
            "var host: Host?",
            "@Environment(Host.self) private var host",
            "@State private var host = Host()",
            "@Binding var host: Host",
        ],
    )
    def test_property_type_resolves_a_call_in_a_closure(self, analyze, declaration: str) -> None:
        call = "host?.load()" if "?" in declaration else "host.load()"
        got = analyze(
            f"struct Page: View {{\n    {declaration}\n"
            f"    var body: some View {{ Group {{}}.task {{ await {call} }} }}\n}}\n",
            Hosts=_HOSTS,
        )
        assert ("Page.body", "Host.load") in got.calls
        assert got.orphans == {"Host.idle", "Other.load", "Other.idle"}

    def test_receiver_shapes(self, analyze) -> None:
        """Parameters, locals, chains, statics, nested types and bindings."""
        got = analyze(
            "final class Model {\n    static let shared = Model()\n    let host: Host\n"
            "    func make() -> Host { host }\n}\n"
            "enum Box { struct Host { func load() {} } }\n"
            "struct Page {\n    let model: Model\n    var spare: Host?\n"
            "    func parameter(_ h: Host) { h.load() }\n"
            "    func local() { let h = Host(); h.load() }\n"
            "    func chain() { self.model.host.load() }\n"
            "    func shared() { Model.shared.host.load() }\n"
            "    func returned() { model.make().load() }\n"
            "    func bound() { if let spare { spare.load() } }\n"
            "    func guarded() { guard let h = spare else { return }; h.load() }\n"
            "    func nested(_ h: Box.Host) { h.load() }\n}\n",
            Hosts=_HOSTS,
        )
        for name in ("parameter", "local", "chain", "shared", "returned", "bound", "guarded"):
            assert (f"Page.{name}", "Host.load") in got.calls, name
        assert ("Page.nested", "Box.Host.load") in got.calls

    def test_shadowed_property_does_not_lend_its_type(self, analyze) -> None:
        """A parameter, local, loop or closure name hides the typed property."""
        got = analyze(
            "struct Page {\n    let host: Host\n"
            "    func parameter(host: Other) { host.load() }\n"
            "    func unknown() { let host = mystery(); host.load() }\n"
            "    func loop() { for host in others { host.load() } }\n"
            "    func closure() { others.forEach { host in host.load() } }\n"
            "    func pattern() { switch x { case .a(let host): host.load() } }\n"
            "    func after() { do { let host = mystery() }; host.load() }\n}\n",
            Hosts=_HOSTS,
        )
        assert ("Page.parameter", "Other.load") in got.calls
        assert {src for src, dst in got.calls if dst == "Host.load"} == {"Page.after"}

    def test_a_local_may_be_named_after_the_method_that_fills_it(self, analyze) -> None:
        """``let input = input()`` calls the method; the local starts after it."""
        got = analyze(
            "struct Page {\n    func run() {\n        let input = input()\n"
            "        if let extra = extra(input) { use(extra) }\n"
            "        if let more = try? await more() { use(more) }\n    }\n"
            "    func input() -> Int { 1 }\n    func extra(_ i: Int) -> Int? { i }\n"
            "    func more() async throws -> Int { 1 }\n}\n"
        )
        assert got.orphans == {"Page.run"}

    def test_a_block_parsed_as_a_trailing_closure_sees_its_binding(self, analyze) -> None:
        """The grammar reads ``if let a = await b() { ... }`` as a call with a closure."""
        got = analyze(
            "struct Page {\n    let host: Host\n    let maker: Mystery\n    func run() async {\n"
            "        if let host = try? await maker.make() { host.load() }\n    }\n}\n",
            Hosts=_HOSTS,
        )
        assert "Host.load" not in {dst for _, dst in got.calls}

    def test_bindings_take_effect_in_order(self, analyze) -> None:
        """A condition sees the ones before it, and ``else`` sees none of them."""
        got = analyze(
            "struct Box { let host: Host }\nstruct Decoy { let host: Other }\n"
            "struct Page {\n    let box: Decoy\n    let spare: Box?\n    let host: Host\n"
            "    let other: Other?\n"
            "    func order() { if let box = spare, let h = box.host { h.load() } }\n"
            "    func otherwise() { if let host = other { } else { host.idle() } }\n"
            "    func loop() { for host in host.idle() { host.load() } }\n}\n",
            Hosts=_HOSTS,
        )
        assert ("Page.order", "Host.load") in got.calls
        assert ("Page.otherwise", "Host.idle") in got.calls
        assert ("Page.loop", "Host.idle") in got.calls
        assert "Other.load" not in {dst for _, dst in got.calls}
        assert "Other.idle" not in {dst for _, dst in got.calls}

    def test_a_chain_is_typed_from_its_head(self, analyze) -> None:
        """``export.host`` is not this type's own ``host``."""
        got = analyze(
            "struct Page {\n    let host: Host\n    let export: Mystery\n"
            "    func run() { export.host.load(); export.make().idle() }\n    func idle() {}\n}\n",
            Hosts=_HOSTS,
        )
        assert ("Page.run", "load") in got.calls
        assert not {dst for src, dst in got.calls if src == "Page.run"} & {"Host.load", "Page.idle"}

    def test_types_sharing_a_bare_name_are_kept_apart(self, analyze) -> None:
        got = analyze(
            "enum A { struct Row { func go() {} } }\nenum B { struct Row { func go() {} } }\n"
            "struct Page {\n    let row: B.Row\n    func run() { row.go() }\n}\n"
        )
        assert ("Page.run", "B.Row.go") in got.calls
        assert "A.Row.go" in got.orphans

    def test_overloads_share_one_node_and_resolve_to_it(self, analyze) -> None:
        got = analyze(
            "final class Deck {\n    func show(card: Int) {}\n    func show(name: String) {}\n}\n"
            "struct Other { func show() {} }\n"
            "struct Page {\n    let deck: Deck\n    func run() { deck.show(card: 1) }\n}\n"
        )
        assert ("Page.run", "Deck.show") in got.calls
        assert "Other.show" in got.orphans

    def test_a_call_means_the_method_not_the_property_of_the_same_name(self, analyze) -> None:
        got = analyze(
            "final class Deck {\n    var open: Int?\n    func open(card: Int) {}\n}\n"
            "struct Other { func open() {} }\n"
            "struct Page {\n    let deck: Deck\n    func run() { deck.open(card: 1) }\n"
            "    func read() { show(deck.open) }\n}\n"
        )
        assert ("Page.run", "Deck.open") in got.calls
        assert got.orphans == {"Other.open", "Page.run", "Page.read"}
        assert ("Page.read", "Deck.open") not in got.calls

    def test_member_inherited_from_a_first_party_base(self, analyze) -> None:
        got = analyze(
            "class Base { func load() {} }\nfinal class Child: Base {}\n"
            "struct Page {\n    let child: Child\n    func run() { child.load() }\n}\n",
            Hosts=_HOSTS,
        )
        assert ("Page.run", "Base.load") in got.calls


class TestPropertyBodies:
    """Cause 3: every place a property's code can live, at any depth."""

    def test_call_nested_deeper_than_forty_levels(self, analyze) -> None:
        nest = 15
        body = "VStack { " * nest + "toggle()" + " }" * nest
        got = analyze(
            f"struct Page: View {{\n    var body: some View {{ {body} }}\n"
            "    func toggle() {}\n    func spare() {}\n}\n"
        )
        assert ("Page.body", "Page.toggle") in got.calls
        assert got.orphans == {"Page.spare"}

    def test_stored_property_initializer(self, analyze) -> None:
        got = analyze(
            "final class Model {\n    static let ink = rgb()\n    let a = one(), b = two()\n"
            "    lazy var voice: Voice = { let v = Voice(); v.go = { [weak self] in self?.hush() }; "
            "return v }()\n"
            "    static func rgb() -> Int { 1 }\n    static func one() -> Int { 1 }\n"
            "    static func two() -> Int { 1 }\n    func hush() {}\n    func spare() {}\n}\n"
        )
        assert ("Model.voice", "Model.hush") in got.calls
        assert ("Model.a", "Model.one") in got.calls
        assert ("Model.a", "Model.two") not in got.calls, "each name owns its own initializer"
        assert got.orphans == {"Model.spare"}

    def test_operator_before_a_call(self, analyze) -> None:
        """The grammar binds an operator to the callee, not to the call."""
        got = analyze(
            "struct Page {\n    let host: Host\n    let other: Other\n"
            "    func run() { if !ready() || !host.load() {} }\n"
            "    func sum() { let x = 2 * size() + other.idle() }\n"
            "    func grouped() { (other + host).idle() }\n"
            "    func ready() -> Bool { true }\n    func size() -> Int { 1 }\n}\n",
            Hosts=_HOSTS,
        )
        assert {
            ("Page.run", "Page.ready"),
            ("Page.run", "Host.load"),
            ("Page.sum", "Page.size"),
            ("Page.sum", "Other.idle"),
        } <= got.calls
        assert "Host.idle" not in {dst for _, dst in got.calls}, "the sum's type is not written"

    def test_property_observer_and_subscript(self, analyze) -> None:
        got = analyze(
            "final class Model {\n    var top: Int? { didSet { moved() } }\n"
            "    subscript(i: Int) -> Int { look(i) }\n"
            "    func moved() {}\n    func look(_ i: Int) -> Int { i }\n}\n"
        )
        assert got.orphans == set()


class TestFunctionsPassedByName:
    """Cause 4: a named function handed to another call is used."""

    def test_passed_functions_get_an_edge(self, analyze) -> None:
        got = analyze(
            "func stamp(_ i: Int) -> Int { i }\n"
            "final class Page {\n    let host: Host\n"
            "    func run() {\n        xs.map(stamp)\n        xs.sort(by: Self.newest)\n"
            "        Button(action: submit)\n        Button(action: host.load)\n"
            "        Pinch(action: #selector(pinched))\n    }\n"
            "    static func newest(_ a: Int, _ b: Int) -> Bool { true }\n"
            "    func submit() {}\n    @objc func pinched() {}\n}\n",
            Hosts=_HOSTS,
        )
        for name in ("stamp", "Page.newest", "Page.submit", "Page.pinched", "Host.load"):
            assert ("Page.run", name) in got.calls, name

    def test_names_that_are_not_the_function_make_no_edge(self, analyze) -> None:
        """Labels, locals, parameters, properties, strings and unknown names."""
        got = analyze(
            "func title() {}\nfunc width() {}\nfunc color() {}\nfunc note() {}\nfunc size() {}\n"
            "struct Page {\n    let color: Int\n"
            "    func run(width: Int) {\n        let note = 1\n"
            '        Label(title: "title", width, color, note)\n        Mystery(unknown)\n    }\n}\n'
            "final class Canvas: NSView {\n    func run() { paint(size) }\n}\n"
        )
        assert {"title", "width", "color", "note", "size"} <= got.orphans
        assert "unknown" not in {dst for _, dst in got.calls}


class TestForceUnwrap:
    """Cause 6: ``x!.call()`` is a call on ``x``."""

    def test_call_through_a_force_unwrap(self, analyze) -> None:
        got = analyze(
            "struct Page {\n    var host: Host?\n    func run() { host!.load() }\n}\n", Hosts=_HOSTS
        )
        assert ("Page.run", "Host.load") in got.calls

    def test_a_force_unwrap_is_not_a_call_on_self(self, analyze) -> None:
        got = analyze("struct Page {\n    func run() { mystery!.load() }\n    func load() {}\n}\n")
        assert ("Page.run", "Page.load") not in got.calls


class TestPublicApiScope:
    """Cause 7: the Public API table follows CodeRank's test-path rule."""

    def test_test_callers_are_not_counted(self, analyze) -> None:
        got = analyze(
            "public struct Input {\n    public func began() {}\n    public func ended() {}\n}\n"
            "struct Page {\n    let input: Input\n    func run() { input.ended() }\n}\n",
            Tests__InputTests="public struct InputTests {\n    let input: Input\n"
            "    public func testIt() { input.began(); input.ended() }\n}\n",
        )
        assert got.public_apis["Input.began"] == 0
        assert got.public_apis["Input.ended"] == 1
        assert not [name for name in got.public_apis if name.startswith("InputTests")]

    def test_coderank_follows_a_resolved_stub(self, analyze) -> None:
        """The fan-in table is seeded by CodeRank, so it must see these callers."""
        got = analyze(
            "extension View {\n    func kpFont() -> Self { self }\n    func unused() -> Self { self }\n}\n"
            'struct Page: View {\n    var body: some View { Text("a").bold().kpFont() }\n}\n'
        )
        assert ("Page.body", "kpFont") in got.calls, "an untyped receiver leaves a stub"
        assert got.coderank["View.kpFont"] > got.coderank["View.unused"]


class TestDeadCodeIsStillReported:
    def test_names_that_only_look_used(self, analyze) -> None:
        """A label, a local and a conformance do not make a function live."""
        got = analyze(
            "struct Page: View, Equatable {\n    let host: Host\n"
            "    var body: some View { Row(refresh: 1) }\n"
            "    func refresh() {}\n"
            "    func draw(reset: () -> Void) { reset() }\n    func reset() {}\n"
            "    func caller() { draw { } }\n}\n",
            Hosts=_HOSTS,
        )
        assert {"Page.refresh", "Page.reset", "Page.caller", "Host.load"} <= got.orphans
