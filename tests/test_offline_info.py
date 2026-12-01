"""End-to-end tests against Info manuals written in the layout makeinfo produces.

The fixtures follow the Texinfo manual's "Info Format Specification": a preamble with
START-INFO-DIR-ENTRY lines, nodes after ``\\x1f\\n`` separators with ``File:/Node:/Next:/Prev:/Up:``
header lines, menus, ``*note`` cross-references (short, labelled, to another manual, DEL-quoted,
across a line break), an index node marked ``\\x00\\x08[index\\x00\\x08]`` with ``(line N)`` on the
next line and terms holding colons, an image directive, a tag table whose positions point at each
node's separator (as makeinfo writes them) with anchors, and a Local Variables ``coding:``. A split
manual has an indirect table and gzip-compressed subfiles. Set ``OFFLINE_INFO_REAL`` to Info files
or folders (separated by the OS path separator) to also run the test against real manuals.
"""
import bz2
import gzip
import hashlib
import importlib
import json
import lzma
import os
import socket
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SEP = b"\x1f\n"
DEL = "\x7f"


def build(name, nodes, *, anchors=(), coding="utf-8", encoding="utf-8", dir_entry=None, split_at=None):
    """An Info manual: *nodes* are (header, body) pairs. Returns {file name: bytes}.

    Tag-table positions point at each node's separator, as makeinfo writes them; anchors are
    (anchor name, node index, text the anchor sits at). With *split_at*, nodes from that index on
    go to a second subfile and the main file gets an indirect table.
    """
    preamble = f"This is {name}.info, produced by a test.\n\n"
    if dir_entry:
        preamble += f"INFO-DIR-SECTION Test\nSTART-INFO-DIR-ENTRY\n{dir_entry}\nEND-INFO-DIR-ENTRY\n\n"
    chunks = [b""] if split_at is None else [f"This is {name}.info-1.\n\n".encode(), f"This is {name}.info-2.\n\n".encode()]
    starts, bodies = [], []
    for number, (header, body) in enumerate(nodes):
        part = 0 if split_at is None or number < split_at else 1
        offset = sum(len(c) for c in chunks[:part]) + len(chunks[part])
        starts.append(offset)
        node = (header + "\n\n" + body + "\n").encode(encoding)
        bodies.append(node)
        chunks[part] += SEP + node
    tags = ["Tag Table:"] + ([] if split_at is None else ["(Indirect)"])
    for number, (header, _body) in enumerate(nodes):
        node_name = header.split("Node: ", 1)[1].split(",")[0].strip(DEL) if "Node: " in header else "?"
        if header.split("Node: ", 1)[1].startswith(DEL):
            node_name = header.split("Node: ", 1)[1][1:].split(DEL)[0]
        tags.append(f"Node: {node_name}{DEL}{starts[number] + (0 if split_at is not None else len(preamble.encode(encoding)))}")
        for anchor, at_node, at_text in anchors:
            if at_node == number:
                inside = len(SEP) + bodies[number].index(at_text.encode(encoding))
                base = starts[number] + (0 if split_at is not None else len(preamble.encode(encoding)))
                tags.append(f"Ref: {anchor}{DEL}{base + inside}")
    tail = SEP + ("\n".join(tags) + "\n").encode(encoding) + SEP + b"End Tag Table\n"
    if coding:
        tail += SEP + f"Local Variables:\ncoding: {coding}\nEnd:\n".encode()
    head = preamble.encode(encoding)
    if split_at is None:
        return {f"{name}.info": head + chunks[0] + tail}
    indirect = SEP + f"Indirect:\n{name}.info-1: {len(chunks[0].split(SEP, 1)[0])}\n{name}.info-2: {len(chunks[0]) + len(chunks[1].split(SEP, 1)[0])}\n".encode()
    return {f"{name}.info": head + indirect + tail, f"{name}.info-1": chunks[0], f"{name}.info-2": chunks[1]}


def H(name, file="tools.info", next_=None, prev=None, up="Top"):
    header = f"File: {file},  Node: {name}"
    if next_:
        header += f",  Next: {next_}"
    if prev:
        header += f",  Prev: {prev}"
    if up:
        header += f",  Up: {up}"
    return header


LONG_BODY = "\n".join(f"Paragraph line {i}: " + " ".join(["word"] * 10) for i in range(120))

TOOLS_NODES = [
    (H("Top", next_="Sorting", up="(dir)"), "GNU Test Tools\n**************\n\nThis manual documents the test tools.\n\n"
     "* Menu:\n\n* Sorting::            Sorting lines.\n* Keys: Sort keys.     Choosing fields.\n"
     "* Other manual: (grep)Usage.   Read elsewhere.\n* Concept Index::"),
    (H("Sorting", next_="Sort keys", prev="Top"),
     "'sort' sorts lines.  *Note Sort keys::, for fields, and *note the grep\nmanual: (grep)Usage. for searching.\n"
     "See also *note Tricky: " + DEL + "Odd: name. here, too" + DEL + ".\n\n"
     "line 7 -k option text\n\x00\x08[image src=\"tree.png\" alt=\"A sorting tree\"\x00\x08]\n"),
    (H("Sort keys", next_=DEL + "Odd: name. here, too" + DEL, prev="Sorting"),
     "Use '-k POS1[,POS2]' to choose fields.\n\nKEY ANCHOR is here.\nQ\nafter Q\n\n" + LONG_BODY),
    (H(DEL + "Odd: name. here, too" + DEL, next_="Concept Index", prev="Sort keys"), "A node whose name holds a period and a comma."),
    (H("Concept Index", prev=DEL + "Odd: name. here, too" + DEL), "\x00\x08[index\x00\x08]\n* Menu:\n\n"
     "* -k:                                    Sort keys.            (line 3)\n"
     "* sorting lines:                         Sorting.              (line 7)\n"
     "* sorting lines <1>:                     Sort keys.            (line 9)\n"
     "* key: field: ranges:                    Sort keys.\n                                                        (line 3)\n"
     "* odd node:                              " + DEL + "Odd: name. here, too" + DEL + ".   (line 3)\n"
     "* café:                                  Sorting.              (line 3)"),
]


@pytest.fixture(scope="module")
def library_dir(tmp_path_factory):
    root = tmp_path_factory.mktemp("info")
    files = build("tools", TOOLS_NODES, anchors=[("key-anchor", 2, "KEY ANCHOR"), ("q-anchor", 2, "Q\nafter")],
                  dir_entry="* Tools: (tools).               Test tools for sorting.")
    (root / "tools.info.gz").write_bytes(gzip.compress(files["tools.info"]))
    grep_nodes = [(H("Top", file="grep.info", next_="Usage", up="(dir)"), "grep\n****\n\n* Menu:\n\n* Usage::"),
                  (H("Usage", file="grep.info", prev="Top"), "Search with grep.  *Note (tools)Sorting::.")]
    sub = root / "more"
    sub.mkdir()
    (sub / "grep.info.bz2").write_bytes(bz2.compress(build("grep", grep_nodes)["grep.info"]))
    latin = [(H("Top", file="latin.info", up="(dir)"), "Łódź\n****\n\nZażółć gęślą jaźń.")]
    (root / "latin.info.xz").write_bytes(lzma.compress(build("latin", latin, coding="iso-8859-2", encoding="iso-8859-2")["latin.info"]))
    split_nodes = [(H("Top", file="big.info", next_="Second", up="(dir)"), "Big manual\n**********\n\n* Menu:\n\n* Second::\n* Third::"),
                   (H("Second", file="big.info", next_="Third", prev="Top"), "Second node.\nMARK two"),
                   (H("Third", file="big.info", prev="Second"), "Third node, in the second subfile.\nMARK three")]
    for file_name, data in build("big", split_nodes, anchors=[("mark-three", 2, "MARK three")], split_at=2).items():
        (root / (file_name + ".gz")).write_bytes(gzip.compress(data))
    (root / "dir").write_text("This is the dir file.\n")
    (root / "notes.txt").write_text("not a manual")
    return root


@pytest.fixture(scope="module")
def plugin():
    sys.path.insert(0, str(ROOT.parent))
    try:
        return importlib.import_module(ROOT.name)
    finally:
        sys.path.remove(str(ROOT.parent))


class _Ctx:
    """The slice of Hermes's PluginContext this plugin uses."""

    def __init__(self, settings):
        self.settings, self.tools = settings, {}

    def get_config(self, key, default=None):
        return self.settings.get(key, default)

    def register_tool(self, **kw):
        self.tools[kw["name"]] = kw


def _tools(plugin, settings):
    ctx = _Ctx(settings)
    plugin.register(ctx)
    return ctx.tools


def _run(tool, args):
    return json.loads(tool["handler"](args))


@pytest.fixture
def tools(plugin, library_dir):
    return _tools(plugin, {"paths": [str(library_dir)]})


def _search(tools, **args):
    return _run(tools["info_search"], args)


def _read(tools, **args):
    return _run(tools["info_read"], args)


def test_registers_exactly_the_declared_tools(plugin):
    manifest = (ROOT / "plugin.yaml").read_text()
    registered = _tools(plugin, {})
    declared = [line.strip()[2:] for line in manifest.split("provides_tools:")[1].split("config_schema:")[0].splitlines()
                if line.strip().startswith("- ")]
    assert sorted(registered) == sorted(declared) == ["info_list", "info_read", "info_search"]
    for name, tool in registered.items():
        assert tool["schema"]["name"] == name and tool["toolset"] == "offline_info"


def test_tools_are_offered_only_while_paths_are_configured(plugin, library_dir):
    assert not _tools(plugin, {})["info_read"]["check_fn"]()
    assert _tools(plugin, {"paths": [str(library_dir)]})["info_read"]["check_fn"]()
    assert "no Info paths" in _run(_tools(plugin, {})["info_list"], {})["error"]


def test_list_reads_title_dir_entry_and_counts(tools, library_dir):
    listed = {m["id"]: m for m in _run(tools["info_list"], {})["manuals"]}
    assert set(listed) == {"tools", "grep", "latin", "big"}  # dir and notes.txt are not manuals
    assert listed["tools"] == {"id": "tools", "title": "GNU Test Tools", "description": "Test tools for sorting.",
                               "nodes": 5, "index_entries": 6, "path": str(library_dir / "tools.info.gz")}
    assert listed["big"]["subfiles"] == 2 and listed["big"]["nodes"] == 3
    assert listed["latin"]["title"] == "Łódź"  # Latin-2, from coding: iso-8859-2; read as Latin-1 it is "£ód¼"


def test_header_fields_and_del_quoted_names(tools):
    page = _read(tools, manual="tools", node="Sort keys")
    assert (page["up"], page["next"], page["prev"]) == ("Top", "Odd: name. here, too", "Sorting")
    odd = _read(tools, manual="tools", node="Odd: name. here, too")
    assert odd["node"] == "Odd: name. here, too" and odd["text"].startswith("A node whose name")


def test_menu_entries_short_labelled_and_in_another_manual(tools):
    menu = _read(tools, manual="tools", node="Top")["menu"]
    assert menu == [{"label": "Sorting", "node": "Sorting"}, {"label": "Keys", "node": "Sort keys"},
                    {"label": "Other manual", "node": "Usage", "manual": "grep"},
                    {"label": "Concept Index", "node": "Concept Index"}]


def test_cross_references_in_every_form(tools):
    refs = _read(tools, manual="tools", node="Sorting")["references"]
    assert refs == [{"label": "Sort keys", "node": "Sort keys"},
                    {"label": "the grep manual", "node": "Usage", "manual": "grep"},
                    {"label": "Tricky", "node": "Odd: name. here, too"}]


def test_text_drops_info_directives_and_keeps_image_alt(tools):
    text = _read(tools, manual="tools", node="Sorting")["text"]
    assert "[image: A sorting tree]" in text and "\x00" not in text and DEL not in text
    index = _read(tools, manual="tools", node="Concept Index")
    assert "\x00" not in index["text"] and "[index" not in index["text"]


def test_index_entries_keep_colons_line_numbers_and_quoted_targets(tools):
    menu = _read(tools, manual="tools", node="Concept Index")["menu"]
    assert {"label": "key: field: ranges", "node": "Sort keys", "line": 3} in menu  # (line N) on the next line
    assert {"label": "odd node", "node": "Odd: name. here, too", "line": 3} in menu
    assert {"label": "-k", "node": "Sort keys", "line": 3} in menu


def test_index_search_ranks_exact_then_prefix_then_words_spread_over_entry_and_node(tools):
    found = _search(tools, query="sorting lines")["results"]
    assert [(r["entry"], r["node"], r["line"]) for r in found if r["kind"] == "index"][:2] == [
        ("sorting lines", "Sorting", 7), ("sorting lines <1>", "Sort keys", 9)]
    spread = _search(tools, query="sort keys -k")["results"]
    assert {"manual": "tools", "kind": "index", "entry": "-k", "node": "Sort keys", "line": 3} in spread
    assert _search(tools, query="sort keys")["results"][0] == {"manual": "tools", "kind": "node", "node": "Sort keys"}
    assert _search(tools, query="CAFE")["results"][0]["entry"] == "café"  # case and accents ignored


def test_text_search_and_limits(tools):
    result = _search(tools, query="second subfile", scope="text")
    assert result["results"] == [{"manual": "big", "kind": "text", "node": "Third",
                                  "snippet": "Third node, in the second subfile. MARK three"}]
    assert _search(tools, query="node", scope="text", limit=1)["total"] > 1


def test_search_stops_after_its_time_budget(plugin, library_dir):
    library = sys.modules[f"{ROOT.name}.library"]
    manuals, problems = library.discover([library_dir])
    ticks = iter(range(0, 10_000, 100))
    result = library.search(manuals, problems, "node", None, "text", 10, clock=lambda: next(ticks))
    assert "stopped_early" in result


def test_read_from_an_index_line_counts_the_header_as_line_one(tools):
    page = _read(tools, manual="tools", node="Sorting", line=7)
    assert page["text"].startswith("line 7 -k option text")
    past = _read(tools, manual="tools", node="Sorting", line=999)  # a stale index line: the node's last line
    assert past["text"].startswith("[image: A sorting tree]")


def test_anchors_open_their_node_at_the_anchor(tools):
    page = _read(tools, manual="tools", node="key-anchor")
    assert (page["node"], page["anchor"]) == ("Sort keys", "key-anchor") and page["text"].startswith("KEY ANCHOR")
    # An anchor on a one-character line: the separator's own bytes must not push it to the next line.
    assert _read(tools, manual="tools", node="q-anchor")["text"].startswith("Q\nafter Q")


def test_split_manuals_read_every_subfile_and_their_anchors(tools):
    assert _read(tools, manual="big", node="Third")["text"].startswith("Third node, in the second subfile.")
    page = _read(tools, manual="big", node="mark-three")
    assert page["node"] == "Third" and page["text"].startswith("MARK three")


def test_cross_manual_targets_and_loose_node_names(tools):
    page = _read(tools, manual="tools", node="(grep)Usage")
    assert (page["manual"], page["node"]) == ("grep", "Usage")
    assert _read(tools, manual="grep", node="(tools)")["node"] == "Top"
    assert _read(tools, manual="tools", node="sort   KEYS")["node"] == "Sort keys"


def test_long_nodes_are_read_in_parts_that_join_up(plugin, library_dir):
    tools = _tools(plugin, {"paths": [str(library_dir)], "max_chars": 1000})
    parts, offset = [], None
    while True:
        page = _read(tools, manual="tools", node="Sort keys", **({} if offset is None else {"offset": offset}))
        parts.append(page["text"])
        if "next_offset" not in page:
            break
        offset = page["next_offset"]
    whole = "".join(parts)
    assert len(parts) > 3 and LONG_BODY in whole and whole.startswith("Use '-k POS1[,POS2]'")
    assert "past the end" in _read(tools, manual="tools", node="Sort keys", offset=10**6)["error"]


@pytest.mark.parametrize("tool, args, message", [
    ("info_search", {}, "query is required"),
    ("info_search", {"query": "x", "scope": "all"}, "scope must be"),
    ("info_search", {"query": "x", "limit": 0}, "limit must be"),
    ("info_search", {"query": "x", "manual": " "}, "manual must be"),
    ("info_search", {"query": "x", "manual": "nope"}, "no manual 'nope'"),
    ("info_read", {"node": "Top"}, "manual is required"),
    ("info_read", {"manual": "tools"}, "node is required"),
    ("info_read", {"manual": "tools", "node": "Top", "line": 0}, "line must be"),
    ("info_read", {"manual": "tools", "node": "Top", "offset": True}, "offset must be"),
    ("info_read", {"manual": "tools", "node": "Nowhere"}, "has no node or anchor 'Nowhere'"),
])
def test_bad_arguments_are_reported_not_raised(tools, tool, args, message):
    assert message in _run(tools[tool], args)["error"]


@pytest.mark.parametrize("settings, message", [
    ({"paths": 5}, "settings.paths must be"),
    ({"paths": ["/tmp"], "max_chars": 10}, "settings.max_chars must be"),
])
def test_invalid_settings_are_reported(plugin, settings, message):
    assert message in _run(_tools(plugin, settings)["info_list"], {})["error"]


def test_paths_name_files_or_subfiles_and_problems_are_reported(plugin, library_dir, tmp_path):
    (tmp_path / "copy").mkdir()
    (tmp_path / "copy" / "tools.info").write_bytes(build("tools", TOOLS_NODES[:1])["tools.info"])
    lonely = build("lonely", [(H("Top", up="(dir)"), "x"), (H("Two"), "y")], split_at=1)
    (tmp_path / "lonely.info").write_bytes(lonely["lonely.info"])  # subfiles missing
    (tmp_path / "evil.info").write_bytes(SEP + b"Indirect:\nnested/../../outside.info-1: 0\n" + SEP + b"Tag Table:\n(Indirect)\n")
    (tmp_path / "prose.info").write_text("Just some text, no nodes.\n")
    (tmp_path / "empty").mkdir()
    settings = {"paths": [str(library_dir / "big.info-2.gz"), str(library_dir), str(tmp_path / "copy"),
                          str(tmp_path / "lonely.info"), str(tmp_path / "evil.info"), str(tmp_path / "prose.info"),
                          str(tmp_path / "empty"), str(tmp_path / "missing")]}
    listed = _run(_tools(plugin, settings)["info_list"], {})
    assert [m["id"] for m in listed["manuals"]] == ["big", "latin", "grep", "tools"]
    problems = "\n".join(listed["problems"])
    for expected in ("manual 'big' is already", "manual 'tools' is already", "its subfile lonely.info-1 is missing",
                     "refuses subfile 'nested/../../outside.info-1'", "prose.info: no Info nodes", "empty: no .info files",
                     "missing: no such file or folder"):
        assert expected in problems


def test_a_manual_over_the_size_limit_is_refused(plugin, library_dir, monkeypatch):
    library = sys.modules[f"{ROOT.name}.library"]
    monkeypatch.setattr(library, "MAX_MANUAL_BYTES", 200)
    tools = _tools(plugin, {"paths": [str(library_dir)]})
    assert "larger than" in _read(tools, manual="tools", node="Top")["error"]


def test_zstd_manuals_need_python_3_14(plugin, tmp_path):
    try:
        from compression import zstd
    except ImportError:
        (tmp_path / "z.info.zst").write_bytes(b"\x28\xb5\x2f\xfd")
        tools = _tools(plugin, {"paths": [str(tmp_path)]})
        assert "need Python 3.14" in "\n".join(_run(tools["info_list"], {})["problems"])
        return
    (tmp_path / "z.info.zst").write_bytes(zstd.compress(build("z", [(H("Top", file="z.info", up="(dir)"), "Z\n*\n\nzstd text")])["z.info"]))
    tools = _tools(plugin, {"paths": [str(tmp_path)]})
    assert _read(tools, manual="z", node="Top")["text"].endswith("zstd text\n")


def _snapshot(folder: Path):
    return {p: (hashlib.sha256(p.read_bytes()).hexdigest(), p.stat().st_mtime_ns)
            for p in sorted(folder.rglob("*")) if p.is_file()}


def test_nothing_is_written(tools, library_dir):
    before = _snapshot(library_dir)
    _run(tools["info_list"], {})
    _search(tools, query="sort")
    _search(tools, query="node", scope="text")
    _read(tools, manual="big", node="mark-three")
    assert _snapshot(library_dir) == before


def test_nothing_goes_over_the_network(tools, monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("network access attempted")

    monkeypatch.setattr(socket, "socket", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    assert _run(tools["info_list"], {})["manuals"]
    assert _search(tools, query="sort")["results"]
    assert _read(tools, manual="tools", node="Top")["text"]


def test_real_world_manuals(plugin):
    paths = [p for p in os.environ.get("OFFLINE_INFO_REAL", "").split(os.pathsep) if p]
    if not paths:
        pytest.skip("set OFFLINE_INFO_REAL to Info files or folders to run against real manuals")
    library = sys.modules[f"{ROOT.name}.library"]
    tools = _tools(plugin, {"paths": paths})
    listed = _run(tools["info_list"], {})
    assert listed["manuals"] and "problems" not in listed, listed.get("problems")
    manuals, _ = library.discover([Path(p) for p in paths])
    for manual_id, path in manuals.items():
        manual = library.Manual(manual_id, path)
        for node in manual.nodes:
            page = _read(tools, manual=manual_id, node=node.name)
            assert "error" not in page, (manual_id, node.name, page)
            text = manual.decode(node.raw)
            links = library.menu(text, manual.is_index(node)) + library.references(text.partition("\n")[2])
            for link in links:
                if link.get("manual", manual_id) == manual_id:
                    manual.locate(link["node"])  # every link inside the manual resolves
        entries = [e for n in manual.nodes if manual.is_index(n) for e in library.menu(manual.decode(n.raw), True)]
        for entry in entries[:: max(len(entries) // 50, 1)]:
            found = _search(tools, query=library._strip_count(entry["label"]), manual=manual_id, limit=50)["results"]
            assert any(r.get("entry") == entry["label"] and r["node"] == entry["node"] for r in found), (manual_id, entry)
