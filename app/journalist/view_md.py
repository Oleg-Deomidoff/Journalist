# SPDX-License-Identifier: AGPL-3.0-only
"""view_md.py — GET /view.md: the lines the page's query string names, as a Markdown document.

PARAMS   the page's, and refresh=N: a Refresh: N header.
LINES    the tail, or around at=/cursor=/top=: 1000 lines, a worker's own Reader;
         q= through the shared searches.
FORMAT   heading: host, params, time read; the URL; every param, empty ones bare; lines,
         each with its fields=; cols=: a TSV table of the columns named, in that order.
         help=1: each param's note; else compact.
"""

from __future__ import annotations

import re
from dataclasses import replace
from typing import TYPE_CHECKING, Callable, Collection, Mapping, Sequence
from urllib.parse import parse_qs, urlencode

from systemd import journal

from gannet.vdom.server.scroll_ninja import Line, Seek, Tail, Window
from gannet.websocket.file_reply import PageClient
from journalist.ram_index import RamIndex
from journalist.source import MERGE_FLAGS, ONE_LINE, PRIORITY_NAMES, BUILT_IN_NAMES, Channel, Query, apply_query, needs_line_jumps, open_search_view, plan_candidates, read_raw_text, read_whole_window
from journalist.view_url import VIEW_COLUMNS, format_time, from_params, parse_columns, rule_to_query_string

if TYPE_CHECKING:  # census.py and channels.py stay out of a view without a store
    from journalist.channels import ChannelsDB


def split_refresh(params: Mapping[str, Sequence[str]]) -> tuple[dict[str, Sequence[str]], int]:
    """(the params without refresh=, its seconds; 0 none). ValueError: not one positive integer."""
    refresh = params.get("refresh", ())
    if len(refresh) > 1 or (refresh and not re.fullmatch(r"[1-9]\d*", refresh[0])):
        raise ValueError(f"view.md: refresh {list(refresh)!r} is not one positive number of seconds")
    rest = {name: values for name, values in params.items() if name != "refresh"}
    return rest, int(refresh[0]) if refresh else 0


def split_help(params: Mapping[str, Sequence[str]]) -> tuple[dict[str, Sequence[str]], bool]:
    """(the params without help=, whether the params' notes are written). ValueError: not one 0 or 1."""
    shown = params.get("help", ("0",))
    if len(shown) != 1 or shown[0] not in ("0", "1"):
        raise ValueError(f"view.md: help {list(shown)!r} is not one 0 or 1")
    rest = {name: values for name, values in params.items() if name != "help"}
    return rest, shown[0] == "1"


def split_fields(params: Mapping[str, Sequence[str]]) -> tuple[dict[str, Sequence[str]], tuple[str, ...]]:
    """(the params without fields=, its journal field names). ValueError: given twice, or a name
    not upper-case letters, digits and _."""
    csv = params.get("fields", ("",))
    names = tuple(name for name in csv[0].split(",") if name) if len(csv) == 1 else ()
    if len(csv) != 1 or not all(re.fullmatch(r"[A-Z0-9_]+", name) for name in names):
        raise ValueError(f"view.md: fields {list(csv)!r} is not one list of journal field names, A-Z 0-9 _")
    rest = {name: values for name, values in params.items() if name != "fields"}
    return rest, names


def split_open(params: Mapping[str, Sequence[str]], pages: Collection[str]) -> tuple[dict[str, Sequence[str]], str]:
    """(the params without open=, its page; "" the lines). ValueError: not one of the pages, or beside another param."""
    if "open" not in params:
        return dict(params), ""
    rest = {name: values for name, values in params.items() if name != "open"}
    if len(params["open"]) != 1 or params["open"][0] not in pages:
        raise ValueError(f"view.md: open {list(params['open'])!r} is not one of {', '.join(pages)}")
    if rest:
        raise ValueError(f"view.md: open= takes refresh= alone, not {', '.join(rest)}")
    return rest, params["open"][0]


def read_page_address(text: str, read_channel: Callable[[int], Channel]) -> tuple[Query, str, str]:
    """The page's query string: (the Query, the ScrollNinja start, the dashboard). ValueError: as split_open, from_params."""
    params, page = split_open(parse_qs(text, keep_blank_values=True), ("channels", "squares"))
    query, start = from_params(params, read_channel)
    return query, start, page or "log"


def split_columns(params: Mapping[str, Sequence[str]]) -> tuple[dict[str, Sequence[str]], tuple[str, ...]]:
    """(the params without cols=, its column names in their order; () the default line). ValueError:
    given twice, beside fields=, or a name neither in VIEW_COLUMNS nor a journal field's."""
    csv = params.get("cols", ("",))
    if len(csv) != 1:
        raise ValueError(f"view.md: cols given {len(csv)} times")
    names = parse_columns(csv[0])
    if names and any(params.get("fields", ())):
        raise ValueError("view.md: cols= and fields= together: name the fields in cols=")
    rest = {name: values for name, values in params.items() if name != "cols"}
    return rest, names


def read_view_window(index: RamIndex | None, query: Query, start: str, fields: tuple[str, ...],
                     channels_db: ChannelsDB | None = None, client: PageClient = PageClient()) -> Window:
    """The view's lines, read whole: a blocking read, for a worker. Each line's attrs gain the
    fields' values, read again at its cursor; "" where the entry has none."""
    search = open_search_view(index, plan_candidates(query))
    uses_jumps = channels_db is not None and needs_line_jumps(query)
    line_jumps = channels_db.open_line_jumps(query.channel) if uses_jumps else None
    reader = journal.Reader(MERGE_FLAGS)
    try:
        apply_query(reader, query)
        request = Seek(query, start, 1000) if start else Tail(query, 1000)
        window = read_whole_window(reader, request, search, line_jumps, client)
        if not fields:
            return window

        lines = []
        for line in window.lines:
            reader.seek_cursor(line.cursor)
            reader._next()
            raw = reader._get_all()
            attrs = dict(line.attrs)
            attrs.update(
                (name, (read_raw_text(raw, name) or "").translate(ONE_LINE))
                for name in fields
            )
            lines.append(Line(line.cursor, attrs))
        return replace(window, lines=tuple(lines))
    finally:
        reader.close()
        if search is not None:
            search.close()
        if line_jumps is not None:
            line_jumps.close()


PARAM_NOTES = (
    ("channel", "a channel's number: its lines and settings; the other params narrow it, boot=, since= and cols= replace its own"),
    ("prio", "emerg..debug or 0..7: that priority and above, in a channel by its markers; empty: all"),
    ("level", "emerg..debug or 0..7: that priority alone, in a channel by its markers; repeated: any of them; not with prio="),
    ("boot", "all or this; empty: all, every boot of every machine"),
    ("pick", "unit:NAME, ident:NAME, facility:N or any journal FIELD:VALUE (PROJECT_DIR:/home/x); repeated: one field any value, fields all"),
    ("exclude", "as pick: lines left out"),
    ("since", "a time: ISO 8601, unix seconds, or back from now: -30m, -24h, -7d"),
    ("until", "a time"),
    ("q", "text in the message, case-insensitive; repeated: any of them"),
    ("re", "1: q is a regex"),
    ("match", "all: every q in the line; any, the default: one of them"),
    ("at", "a time: the lines around it, its line marked ▶"),
    ("cursor", "a journal cursor: as at"),
    ("top", "a time: as at, no line marked"),
    ("refresh", "seconds: reloaded every N"),
    ("fields", "NAME,NAME: each line ends with | NAME=value; names: systemd.journal-fields(7) or an app's own, e.g. _PID,_COMM,_EXE,TASK_ID"),
    ("cols", f"NAME,NAME: only these columns, in this order, tab-separated under a row of their names; names: {','.join(VIEW_COLUMNS)} or any journal field, e.g. time,_HOSTNAME,unit,_PID,msg; not with fields="),
    ("open", "manual: how to query and every column there is; census: the journal's statistics; channels: every channel with its counts; with refresh= alone"),
    ("help", "1: these notes; 0, the default: compact"),
)


def list_param_notes(params: Mapping[str, Sequence[str]]) -> list[str]:
    """Every param a line, an absent one bare, each with its note."""
    return [
        "Params, an empty one not applied:",
        "",
        *(
            f"{name}={value}".ljust(24) + f"  {note}"
            for name, note in PARAM_NOTES
            for value in params.get(name) or ("",)
        ),
    ]


def list_params_compact(params: Mapping[str, Sequence[str]]) -> list[str]:
    """The absent params on one line: the heading holds the request's."""
    absent = ", ".join(
        f"{name}="
        for name, _ in PARAM_NOTES
        if name not in params and name != "help"
    )
    return [
        f"Not applied: {absent}",
        f"Add &cols=time,unit,_PID,msg for your own columns and order: {','.join(VIEW_COLUMNS)} or any journal field.",
        "Add &help=1 to print help. ?open=manual: how to query, every column. ?open=census: the journal's statistics. ?open=channels: the saved views.",
    ]


def list_channel_notes(channel: Channel) -> list[str]:
    """The channel a view is of, and each rule as the params that show its lines alone."""
    match BUILT_IN_NAMES.get(channel.id):
        case "all":
            return ["All: every line of every boot, no channel hides any.", ""]
        case "unsorted":
            return ["Unsorted: the lines no channel with mark_sorted matches.", ""]
        case "default":
            return ["Default: the lines of noise channels are hidden; channel=all shows them.", ""] if channel.exclude_rules else []
    checked = "" if channel.checked else ", not checked by the owner yet"
    marks = ", marks its lines sorted" if channel.mark_sorted else ""
    return [
        f"Channel {channel.id}: {channel.title}. Level: {channel.level}{checked}{marks}. A line is in it when any rule matches:",
        "",
        *(
            f"- {rule_to_query_string(rule)}"
            for rule in channel.rules
        ),
        "",
        *list_marker_notes(channel),
    ]


def list_marker_notes(channel: Channel) -> list[str]:
    if not channel.markers:
        return []
    return [
        "Its status markers: a line counts as of the level of the first that matches, else of its own priority.",
        "",
        *(
            f"- {marker.level}: {rule_to_query_string(marker.rule)}"
            for marker in channel.markers
        ),
        "",
    ]


def compose_text_line(line: Line, fields: tuple[str, ...], many_machines: bool) -> str:
    attrs = line.attrs
    pid = f"[{attrs['pid']}]" if attrs["pid"] else ""
    priority = PRIORITY_NAMES[int(attrs["prio"])]
    host = f"{attrs['host']} " if many_machines else ""
    extra = "".join(
        f" | {name}={attrs[name]}"
        for name in fields
    )
    return f"{format_time(int(attrs['ts']))} {priority:<7} {host}{attrs['ident']}{pid}: {attrs['msg']}{extra}"


def render_markdown(url: str, host: str, read_us: int, params: Mapping[str, Sequence[str]], listing: list[str],
                    window: Window, fields: tuple[str, ...], columns: tuple[str, ...], many_machines: bool) -> str:
    """url: the request's own, without its query; params: as the request gave them; listing:
    list_param_notes or list_params_compact of them; fields: the attrs read_view_window added; columns: split_columns' names;
    many_machines: the journal holds more than one's lines, each names its own."""
    view = urlencode(
        [
            (name, value)
            for name, values in params.items()
            for value in values
        ],
        safe=":,",
    )
    lines = [
        f"# Journal of {host}: {view or 'the tail, no filter'}, read {format_time(read_us)}",
        "",
        f"{url}?{view}" if view else url,
        "",
        *listing,
        "",
    ]

    if not window.lines:
        return "\n".join([*lines, "No lines.", ""])

    first, last = format_time(int(window.lines[0].attrs["ts"])), format_time(int(window.lines[-1].attrs["ts"]))
    span = f"Lines: {len(window.lines)}, {first} to {last}"
    if not window.at_head:
        span += "; earlier lines not shown"
    if not window.at_end:
        span += "; later lines not shown"
    lines += [span, ""]
    if columns:
        lines.append(("  " if window.focus else "") + "\t".join(columns))

    for line in window.lines:
        attrs = line.attrs
        mark = "▶ " if attrs.get("mark") == "1" else "  " if window.focus else ""
        if columns:
            cells = {
                **attrs,
                "time": format_time(int(attrs["ts"])),
                "prio": PRIORITY_NAMES[int(attrs["prio"])],
            }
            lines.append(mark + "\t".join(cells[name].translate(ONE_LINE) for name in columns))
            continue

        lines.append(mark + compose_text_line(line, fields, many_machines))
    return "\n".join([*lines, ""])
