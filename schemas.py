"""Tool schemas the model reads."""

INFO_LIST = {
    "name": "info_list",
    "description": (
        "List the GNU Info manuals (the documentation of GNU tools such as coreutils, grep, sed, "
        "bash, make, gawk or Emacs, as installed in /usr/share/info) the user has on this machine. "
        "Returns each manual's id, title, short description, number of nodes and index entries. "
        "Works without internet access."
    ),
    "parameters": {"type": "object", "properties": {}},
}

INFO_SEARCH = {
    "name": "info_search",
    "description": (
        "Search the user's offline GNU Info manuals. scope 'index' (default) looks up the manuals' "
        "own index entries and node names, like the info reader's index search: the best way to "
        "find where an option, command, function or concept is documented. scope 'text' searches "
        "the full text of every node. Every word of the query must appear; case and accents are "
        "ignored. Each result gives the manual and node (and for index entries the line) to pass "
        "to info_read."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "Words to look for, e.g. 'sort -k' or 'recursive'."},
            "manual": {
                "type": "string",
                "description": "Search only this manual id (from info_list). Default: every configured manual.",
            },
            "scope": {
                "type": "string",
                "enum": ["index", "text"],
                "description": "index (default): index entries and node names; text: the full text of nodes.",
            },
            "limit": {
                "type": "integer",
                "description": "Maximum number of results (1-50, default 10); total gives the full count.",
                "minimum": 1,
                "maximum": 50,
            },
        },
        "required": ["query"],
    },
}

INFO_READ = {
    "name": "info_read",
    "description": (
        "Read a node of an offline GNU Info manual as plain text, with its up, next and prev "
        "nodes, its menu and its cross-references (each with the manual and node to read next). "
        "node may also be an anchor or '(manual)Node', as cross-references give it. Pass line "
        "from an info_search index result to start where the entry is documented. Long nodes come "
        "in parts: pass the returned next_offset as offset to read on."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "manual": {"type": "string", "description": "Manual id from info_list or info_search."},
            "node": {"type": "string", "description": "Node or anchor name, e.g. 'Top' or 'sort invocation'."},
            "line": {
                "type": "integer",
                "description": "Start at this line of the node (an index entry's line). Ignored when offset is given.",
                "minimum": 1,
            },
            "offset": {
                "type": "integer",
                "description": "Character offset into the node's text, from a previous next_offset.",
                "minimum": 0,
            },
        },
        "required": ["manual", "node"],
    },
}
