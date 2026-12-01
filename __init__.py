"""Offline Info manuals for Hermes: search and read the GNU Info manuals on this machine.

Configure ``plugins.entries.offline-info.settings.paths`` with Info files or folders holding them,
such as ``/usr/share/info`` (see README.md). The plugin registers three fixed tools,
``info_list``, ``info_search`` and ``info_read``. They are offered to the model only while at
least one path is configured. Everything is read locally with the standard library; nothing goes
over the network.
"""
from __future__ import annotations

import json
import logging

from . import library, schemas

logger = logging.getLogger(__name__)

TOOLSET = "offline_info"


def _json(payload) -> str:
    return json.dumps(payload, ensure_ascii=False)


def _error(message: str) -> str:
    return _json({"error": message})


def _text(args: dict, key: str):
    value = args.get(key)
    if not isinstance(value, str) or not value.strip():
        return None
    return value.strip()


def _count(args: dict, key: str, low: int):
    value = args.get(key)
    if value is None:
        return None, None
    if not isinstance(value, int) or isinstance(value, bool) or value < low:
        return None, _error(f"{key} must be an integer of at least {low}")
    return value, None


def register(ctx):
    def settings():
        paths = library.configured_paths(ctx.get_config("paths", default=[]))
        if not paths:
            raise library.SettingsError(
                "no Info paths are configured (plugins.entries.offline-info.settings.paths)")
        return paths, library.max_chars(ctx.get_config("max_chars", default=None))

    def manuals():
        paths, limit_chars = settings()
        found, problems = library.discover(paths)
        return found, problems, limit_chars

    def run(name, work):
        try:
            return _json(work())
        except (library.SettingsError, library.LookupFailed) as exc:
            return _error(str(exc))
        except Exception as exc:
            logger.warning("%s failed: %s", name, exc)
            return _error(f"{name} failed: {exc}")

    def list_manuals(args: dict, **kwargs) -> str:
        def work():
            found, problems, _ = manuals()
            return library.list_manuals(found, problems)
        return run("info_list", work)

    def search(args: dict, **kwargs) -> str:
        query = _text(args, "query")
        if query is None:
            return _error("query is required")
        manual = None
        if args.get("manual") is not None:
            manual = _text(args, "manual")
            if manual is None:
                return _error("manual must be a manual id from info_list")
        scope = args.get("scope") or "index"
        if scope not in ("index", "text"):
            return _error("scope must be index or text")
        limit = args.get("limit", 10)
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 50:
            return _error("limit must be an integer from 1 to 50")

        def work():
            found, problems, _ = manuals()
            return library.search(found, problems, query, manual, scope, limit)
        return run("info_search", work)

    def read(args: dict, **kwargs) -> str:
        manual, node = _text(args, "manual"), _text(args, "node")
        if manual is None:
            return _error("manual is required (a manual id from info_list)")
        if node is None:
            return _error("node is required (a node name, such as Top)")
        line, problem = _count(args, "line", 1)
        if problem:
            return problem
        offset, problem = _count(args, "offset", 0)
        if problem:
            return problem

        def work():
            found, _problems, limit_chars = manuals()
            return library.read(found, manual, node, line, offset, limit_chars)
        return run("info_read", work)

    def available() -> bool:
        try:
            return bool(settings()[0])
        except library.SettingsError:
            return False

    for name, schema, handler, description in (
        ("info_list", schemas.INFO_LIST, list_manuals, "List offline GNU Info manuals"),
        ("info_search", schemas.INFO_SEARCH, search, "Search offline GNU Info manuals"),
        ("info_read", schemas.INFO_READ, read, "Read a node of an offline GNU Info manual"),
    ):
        ctx.register_tool(name=name, toolset=TOOLSET, schema=schema, handler=handler,
                          check_fn=available, description=description)
