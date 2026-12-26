# SPDX-License-Identifier: AGPL-3.0-only
"""view_url.py — journal.html's query string <-> a Query and a start position.

| param      | value                                   | default    |
|------------|-----------------------------------------|------------|
| channel    | a channel's number, all, unsorted       | default    |
| prio       | emerg..debug or 0..7: that and above    | debug (all)|
| level      | emerg..debug or 0..7: that one alone;   | none       |
|            | repeated: any of them; not with prio    |            |
| boot       | all: every boot of every machine; this  | all        |
| filtered   | 1, 0: the pick list applies             | 1 with picks, else 0 |
| pick       | unit:V, ident:V, facility:N, FIELD:V    | none       |
|            | (repeated)                              |            |
| exclude    | as pick (repeated)                      | none       |
| since      | time: ISO 8601, or unix seconds         | no bound   |
| until      | time                                    | no bound   |
| at         | time: open at that line, marked         | the tail   |
| cursor     | journal cursor: open at that entry, marked | the tail |
| top        | time: open at that line, unmarked       | the tail   |
| q          | search the message, case-insensitive;   | none       |
|            | repeated: a line any one of them finds  |            |
| re         | 1: q is a regex                         | 0          |
| match      | any, all: a line every q finds          | any        |

BUILT IN all: every line of every boot; unsorted: those no mark_sorted channel matches; default:
        all but the lines of noise channels.
CHANNEL  its rules AND the URL's filter; boot= and since= replace its own, an empty since= lifts it.
        Written back: channel= and what differs from it.

AT/TOP  at= and cursor= point at a line for whoever follows the link; the page
        writes top= for its own position, which a reload restores unmarked.

TIME  ISO 8601 with an offset or Z; without one it is UTC. Written back as UTC
      ISO with milliseconds. Unix seconds may carry a fraction. -30m, -24h, -7d: back from now.
FIELD any journal field by its name, an app's own too (PROJECT_DIR:/home/x); written back as given.
BAD   an unknown param or value raises ValueError naming it.
"""

from __future__ import annotations

import re
import time
from datetime import datetime, timezone
from typing import Callable, Mapping, Sequence
from urllib.parse import parse_qs, parse_qsl, quote, urlencode

from journalist.source import (
    ALL_PRIORITIES, BUILT_IN_CHANNELS, DEFAULT_LINES, MARKER_LEVELS, PRIORITY_NAMES, Channel, Marker, Priorities, Query, Rule, compile_grep_pattern, compose_channel_name,
    read_channel_id,
)

PICK_FIELDS = {
    "unit": "_SYSTEMD_UNIT",
    "ident": "SYSLOG_IDENTIFIER",
    "facility": "SYSLOG_FACILITY",
}
_PICK_NAMES = {field: name for name, field in PICK_FIELDS.items()}
JOURNAL_FIELD_NAME = re.compile(r"_?[A-Z][A-Z0-9_]{0,63}")
_UNIX_TIME = re.compile(r"\d+(\.\d+)?")
_BACK_FROM_NOW = re.compile(r"-(\d+)([mhd])")
_UNIT_SECONDS = {
    "m": 60,
    "h": 3600,
    "d": 86400,
}
VIEW_COLUMNS = ("time", "prio", "ident", "pid", "unit", "msg")
RULE_PARAMS = {
    "prio",
    "level",
    "pick",
    "exclude",
    "q",
    "re",
    "match",
}
_PARAM_NAMES = RULE_PARAMS | {
    "channel",
    "boot",
    "filtered",
    "since",
    "until",
    "at",
    "cursor",
    "top",
}


def parse_time(text: str) -> int:
    """µs since the epoch."""
    if _UNIX_TIME.fullmatch(text):
        return round(float(text) * 1_000_000)
    if back := _BACK_FROM_NOW.fullmatch(text):
        return time.time_ns() // 1000 - int(back[1]) * _UNIT_SECONDS[back[2]] * 1_000_000
    moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return round(moment.timestamp() * 1_000_000)


def format_time(us: int) -> str:
    return datetime.fromtimestamp(us / 1_000_000, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def parse_pick(text: str) -> tuple[str, str]:
    name, sep, value = text.partition(":")
    if sep and name in PICK_FIELDS:
        return PICK_FIELDS[name], value
    if sep and JOURNAL_FIELD_NAME.fullmatch(name):
        return name, value
    raise ValueError(f"journal URL: pick/exclude {text!r} is not unit:, ident:, facility: or a journal FIELD:")


def parse_priority(name: str, text: str) -> int:
    """name: the param it is of."""
    if text in PRIORITY_NAMES:
        return PRIORITY_NAMES.index(text)
    if text in {str(level) for level in range(len(PRIORITY_NAMES))}:
        return int(text)
    raise ValueError(f"journal URL: {name} {text!r} is not emerg..debug or 0..7")


def read_priorities(params: Mapping[str, Sequence[str]]) -> Priorities:
    """prio=: it and above; level=, repeated: those named, alone."""
    if "level" not in params:
        return range(parse_priority("prio", read_single_param(params, "prio", "debug")) + 1)
    if "prio" in params:
        raise ValueError("journal URL: prio and level are alternatives")
    return frozenset(
        parse_priority("level", text)
        for text in params["level"]
    )


def check_grep(text: str, regex: bool) -> str:
    try:
        compile_grep_pattern(text, regex)
    except re.error as exc:
        raise ValueError(f"journal URL: q {text!r} is not a regex: {exc}") from exc
    return text


def read_single_param(params: Mapping[str, Sequence[str]], name: str, default: str) -> str:
    values = params.get(name, [default])
    if len(values) != 1:
        raise ValueError(f"journal URL: {name} given {len(values)} times")
    return values[0]


def parse_columns(text: str) -> tuple[str, ...]:
    """cols='s names, in their order."""
    names = tuple(name for name in text.split(",") if name)
    for name in names:
        if name not in VIEW_COLUMNS and not re.fullmatch(r"[A-Z0-9_]+", name):
            raise ValueError(f"view.md: cols {name!r} is not one of {','.join(VIEW_COLUMNS)} nor a journal field name, A-Z 0-9 _")
    return names


def read_rule(params: Mapping[str, Sequence[str]]) -> Rule:
    """The filter among a view's params: RULE_PARAMS."""
    regex = read_single_param(params, "re", "0") == "1"
    greps = {
        check_grep(grep, regex)
        for grep in params.get("q", ())
        if grep
    }
    match = read_single_param(params, "match", "any")
    if match not in ("any", "all"):
        raise ValueError(f"journal URL: match {match!r} is not any or all")
    return Rule(
        priorities=read_priorities(params),
        picks=frozenset(map(parse_pick, params.get("pick", []))),
        excludes=frozenset(map(parse_pick, params.get("exclude", []))),
        greps=tuple(sorted(greps)),
        grep_regex=regex,
        match_all=match == "all" and len(greps) > 1,
    )


def rule_from_query_string(text: str) -> Rule:
    return rule_from_params(parse_qs(text, keep_blank_values=True, strict_parsing=False))


def rule_from_params(params: Mapping[str, Sequence[str]]) -> Rule:
    """A channel's rule. ValueError: a param that filters nothing (boot=, at=), or no term at all."""
    if unknown := set(params) - RULE_PARAMS:
        raise ValueError(f"channel rule: {sorted(unknown)} not of a rule's params {sorted(RULE_PARAMS)}")
    rule = read_rule(params)
    if not rule_to_query_string(rule):
        raise ValueError(f"channel rule: no term of {sorted(RULE_PARAMS)}, every line would match")
    return rule


def from_query_string(text: str, read_channel: Callable[[int], Channel]) -> tuple[Query, str]:
    return from_params(parse_qs(text, keep_blank_values=True, strict_parsing=False), read_channel)


def from_params(params: Mapping[str, Sequence[str]], read_channel: Callable[[int], Channel]) -> tuple[Query, str]:
    """read_channel: a channel= number's Channel. Each name's values, in URL order, to (the Query, the ScrollNinja start: "t:<µs>",
    "c:<cursor>", "p:<µs>" unmarked, or "")."""
    if unknown := set(params) - _PARAM_NAMES:
        raise ValueError(f"journal URL: unknown params {sorted(unknown)}")
    name = read_single_param(params, "channel", "") or "default"
    if name not in BUILT_IN_CHANNELS and not re.fullmatch(r"[1-9]\d{0,8}", name):
        raise ValueError(f"journal URL: channel {name!r} is not a channel's number, nor one of {', '.join(BUILT_IN_CHANNELS)}")
    channel = read_channel(read_channel_id(name))
    boot = read_single_param(params, "boot", "this" if channel.this_boot else "all")
    filtered = read_single_param(params, "filtered", "1" if params.get("pick") else "0")
    if boot not in ("this", "all") or filtered not in ("0", "1"):
        raise ValueError(f"journal URL: boot={boot!r} filtered={filtered!r}")
    since, until = read_single_param(params, "since", ""), read_single_param(params, "until", "")
    since_us = parse_time(since) if since else 0 if "since" in params else channel.since_us
    until_us = parse_time(until) if until else 0
    rule = read_rule(params)
    query = Query(
        priorities=rule.priorities,
        this_boot=boot == "this",
        picks=rule.picks,
        excludes=rule.excludes,
        filtered=filtered == "1",
        since_us=since_us,
        until_us=until_us,
        greps=rule.greps,
        grep_regex=rule.grep_regex,
        match_all=rule.match_all,
        channel=channel,
    )

    at = read_single_param(params, "at", "")
    cursor = read_single_param(params, "cursor", "")
    top = read_single_param(params, "top", "")
    if sum(map(bool, (at, cursor, top))) > 1:
        raise ValueError("journal URL: at, cursor and top are alternatives")
    if at:
        start = f"t:{parse_time(at)}"
    elif cursor:
        start = f"c:{cursor}"
    else:
        start = f"p:{parse_time(top)}" if top else ""
    return query, start


def list_source_params(view: Query | Rule) -> list[tuple[str, str]]:
    return [
        *(("pick", f"{_PICK_NAMES.get(f, f)}:{v}") for f, v in sorted(view.picks)),
        *(("exclude", f"{_PICK_NAMES.get(f, f)}:{v}") for f, v in sorted(view.excludes)),
    ]


def list_text_params(view: Query | Rule) -> list[tuple[str, str]]:
    params = [("q", grep) for grep in view.greps]
    if view.grep_regex:
        params.append(("re", "1"))
    if view.match_all:
        params.append(("match", "all"))
    return params


def list_priority_params(view: Query | Rule) -> list[tuple[str, str]]:
    match view.priorities:
        case range():
            return [("prio", PRIORITY_NAMES[view.priorities[-1]])] if view.priorities != ALL_PRIORITIES else []
        case frozenset():
            return [("level", PRIORITY_NAMES[level]) for level in sorted(view.priorities)]


def rule_to_query_string(rule: Rule) -> str:
    """"" for a rule of no term: re= alone is none."""
    terms = list_priority_params(rule) + list_source_params(rule)
    return urlencode(terms + list_text_params(rule)) if terms or rule.greps else ""


def rule_to_text_line(rule: Rule) -> str:
    """Its params for a person to edit, escaped only where a URL's reading of them needs it."""
    return "&".join(
        name + "=" + re.sub(r"[%&+\x00-\x1f\x7f]", lambda char: quote(char[0]), value)
        for name, value in parse_qsl(rule_to_query_string(rule))
    )


def marker_from_params(params: Mapping[str, Sequence[str]]) -> Marker:
    """level=, the marker's, and a rule's other params."""
    terms = {name: values for name, values in params.items() if name != "level"}
    return check_marker(read_single_param(params, "level", ""), rule_from_params(terms))


def marker_from_text_line(text: str) -> Marker:
    """"err q=failed": its level, then its rule."""
    level, _, terms = text.strip().partition(" ")
    return check_marker(level, rule_from_query_string(terms.strip()))


def check_marker(level: str, rule: Rule) -> Marker:
    if level not in MARKER_LEVELS:
        raise ValueError(f"marker level {level!r} is not one of {', '.join(MARKER_LEVELS)}")
    return Marker(level, rule)


def marker_to_text_line(marker: Marker) -> str:
    return f"{marker.level} {rule_to_text_line(marker.rule)}"


def to_query_string(query: Query) -> str:
    """The canonical form; defaults, a channel's own settings among them, are left out."""
    channel = query.channel
    params = [("channel", compose_channel_name(channel.id))] if channel.id != DEFAULT_LINES else []
    params += list_priority_params(query)
    if query.this_boot != channel.this_boot:
        params.append(("boot", "this" if query.this_boot else "all"))
    if query.filtered != bool(query.picks):
        params.append(("filtered", "1" if query.filtered else "0"))
    params += list_source_params(query)
    if query.since_us != channel.since_us:
        since = format_time(query.since_us) if query.since_us else ""
        params.append(("since", since))
    if query.until_us:
        params.append(("until", format_time(query.until_us)))
    params += list_text_params(query)
    return urlencode(params)
