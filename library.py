"""Read GNU Info manuals: the compiled form of Texinfo documentation in /usr/share/info.

The format follows the "Info Format Specification" appendix of the Texinfo manual; where it leaves
room ("in the event of conflicts between this definition and actual practice, practice wins"),
this module does what the standalone ``info`` reader does (texinfo's info/scan.c).

A manual is one file (``coreutils.info``) or a main file with an indirect table naming its
subfiles (``make.info`` + ``make.info-1``, ``make.info-2``), each possibly compressed. Nodes start
after a separator (``\\x1f`` and a newline, optionally with form feeds) with a header line such as
``File: grep.info,  Node: Usage,  Next: Performance,  Prev: Invoking,  Up: Top``. Index nodes carry
the ``\\x00\\x08[index\\x00\\x08]`` marker and list ``* entry: node. (line N)`` items.

Nodes are found by scanning for separators, not by trusting the tag table's byte positions, which
the specification says may be off; the tag table is read only for anchors. Everything here is
local and read-only. Files are read per call; nothing is cached, so one profile's ``paths`` never
serve another's.
"""
from __future__ import annotations

import bz2
import codecs
import gzip
import lzma
import re
import time
import unicodedata
import zlib
from pathlib import Path
from typing import Any

DEFAULT_MAX_CHARS = 12_000
MAX_CHARS_LIMIT = 100_000
MAX_MANUAL_BYTES = 128 * 1024 * 1024  # all files of one manual, unpacked
MAX_LINKS = 100
SEARCH_SECONDS = 60.0

_COMPRESSED = (".gz", ".bz2", ".xz", ".lzma", ".zst")
_MANUAL_RE = re.compile(r"^(?P<id>.+?)\.info(?P<z>\.gz|\.bz2|\.xz|\.lzma|\.zst)?$")
_PART_RE = re.compile(r"^(?P<id>.+?)\.info-\d+(?:\.gz|\.bz2|\.xz|\.lzma|\.zst)?$")
_SEPARATOR = re.compile(rb"\x0c?\x1f\x0c?\r?\n")
_INDEX_TAG = "\x00\x08[index\x00\x08]"
_TAG_RE = re.compile(r"\x00\x08\[(?P<body>.*?)\x00\x08\]", re.S)
_IMAGE_ATTR = re.compile(r'(src|alt|text)="((?:[^"\\]|\\.)*)"')
_HEADER_FIELD = re.compile(r"(?i)(File|Node|Prev|Previous|Next|Up):")
_WS_RE = re.compile(r"\s+")
_LINE_RE = re.compile(r"[ \t]*(?:\r?\n\s*)?\(line\s+(\d+)\)")
_XREF_RE = re.compile(r"\*note(?=[ \t\r\n])", re.I)
_UNDERLINE = re.compile(r"^[*=\-.]{3,}$")


class SettingsError(ValueError):
    """This plugin's settings cannot be used as written."""


class LookupFailed(ValueError):
    """A manual or node the model asked for does not exist or cannot be read."""


def configured_paths(value: Any) -> list[Path]:
    """Validate ``settings.paths``: Info files and/or folders holding them."""
    if value in (None, ""):
        return []
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list) or not all(isinstance(p, str) and p.strip() for p in value):
        raise SettingsError("settings.paths must be a list of Info files or folders holding them")
    return [Path(p.strip()).expanduser() for p in value]


def max_chars(value: Any) -> int:
    if value in (None, ""):
        return DEFAULT_MAX_CHARS
    if not isinstance(value, int) or isinstance(value, bool) or not 1_000 <= value <= MAX_CHARS_LIMIT:
        raise SettingsError(f"settings.max_chars must be an integer from 1000 to {MAX_CHARS_LIMIT}")
    return value


# --- Finding manuals -------------------------------------------------------------------------------

def _manual_id(path: Path) -> str | None:
    match = _MANUAL_RE.match(path.name)
    return match.group("id") if match else None


def _main_of_part(path: Path) -> Path | None:
    """The main file of a split manual's subfile ``x.info-2.gz`` (``x.info``, compressed or not)."""
    match = _PART_RE.match(path.name)
    if not match:
        return None
    base = match.group("id") + ".info"
    return next((path.with_name(base + z) for z in ("", *_COMPRESSED) if path.with_name(base + z).is_file()), None)


def _candidates(folder: Path) -> list[Path]:
    """Manual files in *folder* and its direct subfolders (``dir`` and subfiles excluded)."""
    found: list[Path] = []
    try:
        children = sorted(folder.iterdir())
    except OSError:
        return found
    for child in children:
        if child.is_file() and _manual_id(child):
            found.append(child)
        elif child.is_dir() and not child.name.startswith("."):
            try:
                found.extend(sorted(p for p in child.iterdir() if p.is_file() and _manual_id(p)))
            except OSError:
                continue
    return found


def discover(paths: list[Path]) -> tuple[dict[str, Path], list[str]]:
    """Map manual id (``coreutils`` for ``coreutils.info.gz``) to its main file, plus problems found.

    A path is a manual file (a subfile stands for its main file), or a folder scanned with its
    direct subfolders for ``*.info`` files, compressed or not. Ids must be unique: a second manual
    with the same name elsewhere is skipped and reported.
    """
    manuals: dict[str, Path] = {}
    problems: list[str] = []
    for path in paths:
        if path.is_file():
            main = path if _manual_id(path) or not _PART_RE.match(path.name) else _main_of_part(path)
            if main is None:
                problems.append(f"{path}: a split manual's subfile without its main file next to it")
                continue
            candidates = [main]
        elif path.is_dir():
            candidates = _candidates(path)
            if not candidates:
                problems.append(f"{path}: no .info files in this folder or its subfolders")
        else:
            problems.append(f"{path}: no such file or folder")
            continue
        for main in candidates:
            manual = _manual_id(main) or main.name.split(".")[0]
            if manual in manuals:
                problems.append(f"{main}: skipped, manual {manual!r} is already {manuals[manual]}")
                continue
            manuals[manual] = main
    return manuals, problems


# --- Reading files ---------------------------------------------------------------------------------

def _unpack(path: Path, budget: int) -> bytes:
    """*path*'s bytes, decompressed by its suffix, refused past *budget* bytes."""
    suffix = path.suffix.lower()
    try:
        if suffix == ".gz":
            opener = gzip.open
        elif suffix == ".bz2":
            opener = bz2.open
        elif suffix in (".xz", ".lzma"):
            opener = lzma.open
        elif suffix == ".zst":
            try:
                from compression import zstd  # Python 3.14+
            except ImportError:
                raise LookupFailed(f"{path.name}: zstd-compressed manuals need Python 3.14 or later") from None
            opener = zstd.open
        else:
            if path.stat().st_size > budget:
                raise LookupFailed(f"{path.name}: larger than {MAX_MANUAL_BYTES // (1024 * 1024)} MB, not read")
            return path.read_bytes()
        with opener(path, "rb") as handle:
            data = handle.read(budget + 1)
    except (OSError, EOFError, zlib.error, lzma.LZMAError) as exc:
        raise LookupFailed(f"{path.name}: cannot be unpacked: {exc}") from None
    if len(data) > budget:
        raise LookupFailed(f"{path.name}: larger than {MAX_MANUAL_BYTES // (1024 * 1024)} MB unpacked, not read")
    return data


def _sections(data: bytes) -> list[tuple[int, int, int]]:
    """(separator, start, end) byte positions of each separator and the text after it."""
    found = list(_SEPARATOR.finditer(data))
    return [(match.start(), match.end(), found[i + 1].start() if i + 1 < len(found) else len(data))
            for i, match in enumerate(found)]


def _keyword(section: bytes) -> str:
    return section.lstrip(b"\x0c\r\n")[:20].split(b"\n", 1)[0].strip().lower().decode("latin-1")


def _subfile(main: Path, name: str) -> Path:
    if not name or "/" in name or "\\" in name or name in (".", "..") or name.startswith("."):
        raise LookupFailed(f"{main.name}: refuses subfile {name!r} outside the manual's folder")
    for candidate in [main.with_name(name)] + [main.with_name(name + z) for z in _COMPRESSED]:
        if candidate.is_file():
            return candidate
    raise LookupFailed(f"{main.name}: its subfile {name} is missing")


class Node:
    """A node: its name, where its separator sits (the position tag tables give), where its text
    (header line first) starts, the raw text and the header's fields."""

    __slots__ = ("name", "position", "start", "raw", "fields")

    def __init__(self, name: str, position: int, start: int, raw: bytes, fields: dict[str, str]):
        self.name, self.position, self.start, self.raw, self.fields = name, position, start, raw, fields


class Manual:
    """One Info manual read in full for one call."""

    def __init__(self, manual_id: str, main: Path):
        self.id, self.main = manual_id, main
        data = _unpack(main, MAX_MANUAL_BYTES)
        sections = [(s, e) for _sep, s, e in _sections(data)]
        self.preamble = data[: _SEPARATOR.search(data).start()] if _SEPARATOR.search(data) else data
        indirect: list[tuple[str, int]] = []
        tags: list[tuple[str, str, int]] = []
        self.encoding = "utf-8"
        coding_given = False
        content: list[tuple[int, bytes]] = []  # (position in the manual's coordinates, file bytes)
        for start, end in sections:
            section = data[start:end]
            keyword = _keyword(section)
            if keyword.startswith("indirect:"):
                for line in section.split(b"\n")[1:]:
                    name, sep, position = line.decode("latin-1").rpartition(":")
                    if sep and name.strip() and position.strip().isdigit():
                        indirect.append((name.strip(), int(position)))
            elif keyword.startswith("tag table:"):
                for line in section.split(b"\n")[1:]:
                    kind, sep, rest = line.partition(b": ")
                    if sep and kind.strip() in (b"Node", b"Ref") and b"\x7f" in rest:
                        name, _sep, position = rest.rpartition(b"\x7f")
                        if position.strip().isdigit():
                            tags.append((kind.strip().decode(), name.decode("utf-8", "replace"), int(position)))
            elif keyword.startswith("local variables:"):
                found = re.search(rb"(?m)^coding:\s*(\S+)", section)
                if found:
                    try:
                        self.encoding = codecs.lookup(found.group(1).decode("ascii", "replace")).name
                        coding_given = True
                    except LookupError:
                        pass
        self.coding_given = coding_given
        self.subfiles = len(indirect)
        if indirect:
            budget = MAX_MANUAL_BYTES - len(data)
            position = 0
            for name, _declared in indirect:
                part = _unpack(_subfile(main, name), budget)
                budget -= len(part)
                content.append((position, part))
                position += len(part)
        else:
            content.append((0, data))
        self.nodes: list[Node] = []
        for base, part in content:
            for separator, start, end in _sections(part):
                section = part[start:end]
                header = section.split(b"\n", 1)[0]
                fields = self._fields(header)
                if "node" in fields:
                    self.nodes.append(Node(fields["node"], base + separator, base + start, section, fields))
        if not self.nodes:
            raise LookupFailed(f"{main.name}: no Info nodes (not an Info file, or a split manual without subfiles)")
        self.tags = tags  # in tag-table order: an anchor belongs to the Node tag before it

    # -- text -----------------------------------------------------------------------------------

    def decode(self, raw: bytes) -> str:
        if self.coding_given:
            return raw.decode(self.encoding, "replace")
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            return raw.decode("latin-1")

    def _fields(self, header: bytes) -> dict[str, str]:
        return parse_header(self.decode(header))

    def title(self) -> str | None:
        top = self.node("Top")
        if top is None:
            return None
        lines = self.decode(top.raw).split("\n")[1:]
        for line, under in zip(lines, lines[1:]):
            if line.strip() and _UNDERLINE.match(under.strip()) and len(under.strip()) >= len(line.strip()) // 2:
                return line.strip()
        return None

    def dir_entries(self) -> list[dict[str, str]]:
        text = self.decode(self.preamble)
        entries: list[dict[str, str]] = []
        for block in re.findall(r"START-INFO-DIR-ENTRY\n(.*?)END-INFO-DIR-ENTRY", text, re.S):
            for line in block.split("\n"):
                found = re.match(r"\*\s*(?P<label>[^:]+):\s*(?P<target>\([^)]*\)[^.]*\.?)?\s*(?P<text>.*)", line)
                if found:
                    entries.append({"entry": found.group("label").strip(), "description": found.group("text").strip()})
        return entries

    # -- lookup ---------------------------------------------------------------------------------

    def node(self, name: str) -> Node | None:
        """A node by name: exactly, then ignoring case and runs of whitespace (as ``info`` falls back)."""
        for candidate in self.nodes:
            if candidate.name == name:
                return candidate
        folded = _WS_RE.sub(" ", name).strip().casefold()
        for candidate in self.nodes:
            if _WS_RE.sub(" ", candidate.name).strip().casefold() == folded:
                return candidate
        return None

    def locate(self, name: str) -> tuple[Node, int | None]:
        """A node or anchor by name, and the node line (1-based, header included) an anchor sits on."""
        node = self.node(name)
        if node is not None:
            return node, None
        folded = _WS_RE.sub(" ", name).strip().casefold()
        found = next((i for i, (kind, tag, _p) in enumerate(self.tags) if kind == "Ref" and tag == name), None)
        if found is None:
            found = next((i for i, (kind, tag, _p) in enumerate(self.tags)
                          if kind == "Ref" and _WS_RE.sub(" ", tag).strip().casefold() == folded), None)
        if found is not None:
            # As info/nodes.c does: the anchor is in the node whose Node tag precedes it in the tag
            # table, at the anchor's distance from that tag. Both positions come from the same
            # table, so an offset error they share (split manuals have them) cancels out.
            anchor_position = self.tags[found][2]
            for kind, tag, position in reversed(self.tags[:found]):
                if kind == "Node":
                    holder = self.node(tag)
                    if holder is not None:
                        inside = max(anchor_position - position - (holder.start - holder.position), 0)
                        inside = min(inside, max(len(holder.raw) - 1, 0))
                        return holder, holder.raw[:inside].count(b"\n") + 1
                    break
        raise LookupFailed(f"manual {self.id!r} has no node or anchor {name!r}")

    def is_index(self, node: Node) -> bool:
        return _INDEX_TAG.encode() in node.raw


# --- Parsing the text constructs -----------------------------------------------------------------

def _value(text: str, position: int, terminators: str) -> tuple[str, int]:
    """A node specification at *position*: optional ``(file)``, then a DEL-quoted name or text up to
    one of *terminators*. Returns the specification and the position after it."""
    start = position
    if position < len(text) and text[position] == "(":
        depth, i = 0, position
        while i < len(text):
            if text[i] == "(":
                depth += 1
            elif text[i] == ")":
                depth -= 1
                if depth == 0:
                    break
            elif text[i] == "\n":
                break
            i += 1
        if i < len(text) and text[i] == ")":
            position = i + 1
    if position < len(text) and text[position] == "\x7f":
        close = text.find("\x7f", position + 1)
        if close >= 0:
            return text[start:close + 1], close + 1
    end = position
    while end < len(text) and text[end] not in terminators:
        end += 1
    return text[start:end], end


def parse_header(header: str) -> dict[str, str]:
    """``File: x.info,  Node: Name,  Next: N,  Prev: P,  Up: U`` as a dict (keys lower-case)."""
    fields: dict[str, str] = {}
    position = 0
    while position < len(header):
        while position < len(header) and header[position] in " \t":
            position += 1
        found = _HEADER_FIELD.match(header, position)
        key = None
        if found:
            key = found.group(1).lower()
            key = "prev" if key == "previous" else key
            position = found.end()
            while position < len(header) and header[position] in " \t":
                position += 1
        value, position = _value(header, position, "\n\r\t,")
        if key:
            fields[key] = _unquote(value).strip()
        if position >= len(header) or header[position] in "\r\n":
            break
        position += 1
    return fields


def _unquote(spec: str) -> str:
    return spec.replace("\x7f", "")


def split_target(spec: str) -> tuple[str | None, str]:
    """``(manual)Node`` as (manual, node); ``(manual)`` alone means its Top node."""
    spec = _WS_RE.sub(" ", _unquote(spec)).strip()
    if spec.startswith("("):
        close = spec.find(")")
        if close > 0:
            manual = spec[1:close].strip()
            for suffix in (".info", *[".info" + z for z in _COMPRESSED]):
                if manual.endswith(suffix):
                    manual = manual[: -len(suffix)]
            return manual or None, spec[close + 1:].strip() or "Top"
    return None, spec


def _menu_target(text: str, position: int) -> tuple[str, int]:
    """A menu entry's target after its label's colon, as ``info`` reads it: ``(file)``, then up to
    ``". "`` or a period ending the line, else up to ``,``, ``.``, tab or newline."""
    while position < len(text) and text[position] in " \t":
        position += 1
    start = position
    if text.startswith("(", position):
        close = text.find(")", position, text.find("\n", position) if "\n" in text[position:] else len(text))
        if close > 0:
            position = close + 1
            while position < len(text) and text[position] == " ":
                position += 1
    if position < len(text) and text[position] == "\x7f":
        close = text.find("\x7f", position + 1)
        if close >= 0:
            return text[start:close + 1], close + 1
    line_end = text.find("\n", position)
    line_end = len(text) if line_end < 0 else line_end
    stop = text.find(". ", position, line_end)
    if stop < 0 and line_end > position and text[line_end - 1] == ".":
        stop = line_end - 1
    if stop < 0:
        stop = position
        while stop < len(text) and text[stop] not in ",.\t\n":
            stop += 1
    return text[start:stop], stop


def _last_colon(line: str) -> int:
    """The last colon of *line* outside DEL-quoted names (makeinfo quotes a node name holding one)."""
    last, quoted = -1, False
    for i, char in enumerate(line):
        if char == "\x7f":
            quoted = not quoted
        elif char == ":" and not quoted:
            last = i
    return last


def menu(text: str, index: bool) -> list[dict[str, Any]]:
    """The menu entries of a node's text (after its ``* Menu:`` line)."""
    begin = text.find("\n* Menu:")
    if begin < 0:
        return []
    entries: list[dict[str, Any]] = []
    for found in re.finditer(r"\n\* ", text[begin + 1:]):
        position = begin + 1 + found.end()
        line_end = text.find("\n", position)
        line_end = len(text) if line_end < 0 else line_end
        line = text[position:line_end]
        if line.startswith("Menu:"):
            continue
        if index and not line.startswith("\x7f"):
            colon = _last_colon(line)  # index terms may hold colons: up to the last one on the line
            if colon < 0:
                continue
            label = line[:colon]
            after = position + colon + 1
        else:
            if line.startswith("\x7f"):
                close = line.find("\x7f", 1)
                if close < 0 or not line[close + 1:].startswith(":"):
                    continue
                label, after = line[: close + 1], position + close + 2
            else:
                lead = 0
                if line.startswith("("):
                    close = line.find(")")
                    lead = close + 1 if close > 0 else 0
                colon = line.find(":", lead)
                if colon < 0:
                    continue
                label, after = line[:colon], position + colon + 1
        if text.startswith(":", after):
            target, end = label, after + 1
        else:
            target, end = _menu_target(text, after)
        manual, node = split_target(target)
        entry: dict[str, Any] = {"label": _WS_RE.sub(" ", _unquote(label)).strip(), "node": node}
        if manual:
            entry["manual"] = manual
        line_number = _LINE_RE.match(text, end + 1 if text.startswith(".", end) else end)
        if line_number:
            entry["line"] = int(line_number.group(1))
        if entry["label"] and entry["node"]:
            entries.append(entry)
    return entries


def references(text: str) -> list[dict[str, Any]]:
    """The cross-references (``*note label: (file)node.`` and ``*note node::``) in a node's text."""
    found: list[dict[str, Any]] = []
    for match in _XREF_RE.finditer(text):
        position = match.end()
        while position < len(text) and text[position] in " \t\r\n":
            position += 1
        label, after = _value(text, position, ":")
        if after >= len(text) or text[after] != ":" or label.count("\n") > 1:
            continue
        if text.startswith(":", after + 1):
            target = label
        else:
            position = after + 1
            while position < len(text) and text[position] in " \t\r\n":
                position += 1
            target, _end = _value(text, position, ",.")
            if target.count("\n") > 1:
                continue
        manual, node = split_target(target)
        entry: dict[str, Any] = {"label": _WS_RE.sub(" ", _unquote(label)).strip(), "node": node}
        if manual:
            entry["manual"] = manual
        if entry["node"]:
            found.append(entry)
    return found


def clean(text: str) -> str:
    """Node text as a reader shows it: Info's ``\\0\\b[...\\0\\b]`` directives replaced, DEL quotes gone."""
    def tag(found: re.Match) -> str:
        body = found.group("body")
        if body.startswith("index"):
            return ""
        if body.startswith("image"):
            attrs = {k: v.replace('\\"', '"').replace("\\\\", "\\") for k, v in _IMAGE_ATTR.findall(body)}
            if attrs.get("text"):
                return attrs["text"]
            return f"[image: {attrs.get('alt') or attrs.get('src') or 'image'}]"
        return ""
    return _TAG_RE.sub(tag, text).replace("\x7f", "")


# --- Tool operations -------------------------------------------------------------------------------

def _open_all(manuals: dict[str, Path], manual: str | None, problems: list[str]):
    if manual is not None:
        if manual not in manuals:
            raise LookupFailed(f"no manual {manual!r} is configured (known: {', '.join(manuals) or 'none'})")
        yield Manual(manual, manuals[manual])
        return
    for manual_id, path in manuals.items():
        try:
            yield Manual(manual_id, path)
        except LookupFailed as exc:
            problems.append(str(exc))


def list_manuals(manuals: dict[str, Path], problems: list[str]) -> dict[str, Any]:
    problems = list(problems)
    result = []
    for opened in _open_all(manuals, None, problems):
        index_entries = sum(len(menu(opened.decode(n.raw), True)) for n in opened.nodes if opened.is_index(n))
        info: dict[str, Any] = {"id": opened.id}
        title = opened.title()
        if title:
            info["title"] = title
        entries = opened.dir_entries()
        if entries:
            info["description"] = entries[0]["description"] or entries[0]["entry"]
        info.update({"nodes": len(opened.nodes), "index_entries": index_entries, "path": str(opened.main)})
        if opened.subfiles:
            info["subfiles"] = opened.subfiles
        result.append(info)
    payload: dict[str, Any] = {"manuals": result}
    if problems:
        payload["problems"] = problems
    return payload


def _fold(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text.casefold())
    return "".join(c for c in decomposed if not unicodedata.combining(c))


def _strip_count(term: str) -> str:
    return re.sub(r"\s+<\d+>$", "", term)  # makeinfo numbers repeated index terms: "foo <1>"


def search(manuals: dict[str, Path], problems: list[str], query: str, manual: str | None, scope: str,
           limit: int, clock=time.monotonic) -> dict[str, Any]:
    """Index entries and node names (scope index), or node text (scope text), matching *query*."""
    problems = list(problems) if manual is None else []
    words = _fold(query).split()
    wanted = " ".join(words)
    hits: list[tuple[tuple, dict[str, Any]]] = []
    deadline = clock() + SEARCH_SECONDS
    stopped = False
    order = 0
    for opened in _open_all(manuals, manual, problems):
        for node in opened.nodes:
            order += 1
            if clock() > deadline:
                stopped = True
                break
            text = opened.decode(node.raw)
            if scope == "index":
                name = _fold(node.name)
                if all(w in name for w in words):
                    rank = 0 if name == wanted else 1 if name.startswith(wanted) else 2
                    hits.append(((rank, len(node.name), order), {"manual": opened.id, "kind": "node", "node": node.name}))
                if opened.is_index(node):
                    for entry in menu(text, True):
                        term = _fold(_strip_count(entry["label"]))
                        if all(w in term for w in words):
                            rank = 0 if term == wanted else 1 if term.startswith(wanted) else 2
                        elif all(w in term + " " + _fold(entry["node"]) for w in words):
                            rank = 3  # "sort -k": the entry "-k" in the node "sort invocation"
                        else:
                            rank = None
                        if rank is not None:
                            hit = {"manual": entry.get("manual", opened.id), "kind": "index",
                                   "entry": entry["label"], "node": entry["node"]}
                            if "line" in entry:
                                hit["line"] = entry["line"]
                            hits.append(((rank, len(term), order), hit))
            else:
                body = clean(text.split("\n", 1)[1] if "\n" in text else "")
                folded = _fold(body)
                if words and all(w in folded for w in words):
                    at = folded.find(words[0])
                    snippet = _WS_RE.sub(" ", body[max(at - 80, 0):at + 160]).strip()
                    hits.append(((folded.count(words[0]) * -1, order), {
                        "manual": opened.id, "kind": "text", "node": node.name, "snippet": snippet}))
        if stopped:
            break
    hits.sort(key=lambda item: item[0])
    seen: set[tuple] = set()
    results = []
    for _rank, hit in hits:
        signature = (hit["manual"], hit["kind"], hit.get("entry"), hit["node"], hit.get("line"))
        if signature in seen:
            continue
        seen.add(signature)
        results.append(hit)
    payload: dict[str, Any] = {"query": query, "scope": scope, "total": len(results), "results": results[:limit]}
    if stopped:
        payload["stopped_early"] = f"searched for {SEARCH_SECONDS:.0f} s; pass manual to narrow"
    if problems:
        payload["problems"] = problems
    return payload


def read(manuals: dict[str, Path], manual: str, node_name: str, line: int | None, offset: int | None,
         limit_chars: int) -> dict[str, Any]:
    """A node's text from *line* (1-based, the header line counted, as index entries count) or
    character *offset* on, up to *limit_chars*, with its navigation, menu and references."""
    named_manual, named_node = split_target(node_name)
    if named_manual and named_manual != manual:
        manual = named_manual
    if manual not in manuals:
        raise LookupFailed(f"no manual {manual!r} is configured (known: {', '.join(manuals) or 'none'})")
    opened = Manual(manual, manuals[manual])
    node, anchor_line = opened.locate(named_node)
    text = opened.decode(node.raw)
    header, _sep, body_raw = text.partition("\n")
    is_index = opened.is_index(node)
    body = clean(body_raw)
    lead = len(body) - len(body.lstrip("\n"))  # the blank line(s) after the header are not returned
    body = body[lead:]
    start_line = line if line is not None else anchor_line
    if offset is None:
        offset = 0
        # Node lines count from 1 at the header line, as index entries and info/session-cmd.c count.
        skip = (start_line or 0) - 2 - lead
        if skip > 0:
            lines = body.split("\n")
            last = max((i for i, text_line in enumerate(lines) if text_line.strip()), default=0)
            skip = min(skip, last)  # past the end (a stale index or anchor): the last line with text
            offset = len("\n".join(lines[:skip])) + 1 if skip else 0
    if offset > len(body) or (offset == len(body) and body):
        raise LookupFailed(f"offset {offset} is past the end of node {node.name!r} ({len(body)} characters)")
    piece = body[offset:offset + limit_chars]
    payload: dict[str, Any] = {"manual": manual, "node": node.name}
    for key in ("up", "next", "prev"):
        if node.fields.get(key):
            payload[key] = node.fields[key]
    if named_node != node.name and anchor_line is not None:
        payload["anchor"] = named_node
    payload["text"] = piece
    if offset:
        payload["offset"] = offset
    if offset + len(piece) < len(body):
        payload["next_offset"] = offset + len(piece)
    entries = menu(text, is_index)
    if entries:
        payload["menu"] = entries[:MAX_LINKS]
        if len(entries) > MAX_LINKS:
            payload["menu_total"] = len(entries)
    refs = references(body_raw)
    if refs:
        payload["references"] = refs[:MAX_LINKS]
    return payload
