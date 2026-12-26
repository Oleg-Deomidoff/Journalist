# SPDX-License-Identifier: AGPL-3.0-only
"""open_md.py — the open= pages: about the endpoint and the journal, not its lines.

manual   how to query the endpoint, for a reader who knows nothing of it: params, output, columns.
         The same text on every machine but for the address it was opened by, and the line on
         AgentWorkflow.md: only where that page is.
census   the journal's statistics: lines per priority, boot, unit, identifier, facility, field.

SOURCE   the census's Counts alone: neither page reads the journal. The count starts with the
         process: until it is done the one saved last is shown, with its time; with none saved,
         the unfinished one, saying how far it is.
TABLES   rows under a row of names, tab-separated, as cols= writes them.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable

from journalist.census import Counts, FieldCount
from journalist.journalist import star_variable_parts
from journalist.source import FACILITY_NAMES, ONE_LINE, PRIORITY_NAMES
from journalist.view_md import PARAM_NOTES
from journalist.view_url import format_time
from journalist.workflow_md import WORKFLOW_TEMPLATE

COLUMN_NOTES = {
    "MESSAGE": "the text; msg is it on one line",
    "MESSAGE_ID": "id of a known kind of message (journalctl --catalog)",
    "PRIORITY": "0 emerg .. 7 debug; prio is its name",
    "SYSLOG_IDENTIFIER": "the program's name for itself; ident",
    "SYSLOG_FACILITY": "syslog facility number",
    "SYSLOG_PID": "pid the program gave syslog",
    "CODE_FILE": "source file that logged",
    "CODE_LINE": "source line that logged",
    "CODE_FUNC": "function that logged",
    "ERRNO": "the error number of the failure",
    "UNIT": "system unit a systemd message is about",
    "USER_UNIT": "user unit a systemd message is about",
    "CONTAINER_NAME": "podman/docker container",
    "_PID": "process id; pid",
    "_UID": "user id of the process",
    "_GID": "group id of the process",
    "_COMM": "process name",
    "_EXE": "path of the executable",
    "_CMDLINE": "command line",
    "_SYSTEMD_UNIT": "system unit of the process; unit",
    "_SYSTEMD_USER_UNIT": "user unit of the process: what runs under user@UID.service",
    "_SYSTEMD_SLICE": "slice of the process",
    "_SYSTEMD_CGROUP": "control group path",
    "_SYSTEMD_INVOCATION_ID": "one run of a unit: pick it to see that run alone",
    "_BOOT_ID": "one boot of one machine",
    "_MACHINE_ID": "machine id",
    "_HOSTNAME": "the machine the line comes from",
    "_TRANSPORT": "how it came: journal, stdout, syslog, kernel, audit, driver",
    "_SOURCE_REALTIME_TIMESTAMP": "time the sender gave, unix microseconds",
}


def describe_count_state(counts: Counts) -> str:
    """The sentence on how complete they are."""
    if counts.progress == 1.0:
        return "The census has counted every line of the journal and counts new ones as they come."
    if counts.from_store:
        return (f"NOT COMPLETE: the lines since the last count are being read, {counts.progress:.0%} of the journal's time span "
                "is done; all older lines are in. It takes some seconds: read this page again then.")
    return (f"NOT COMPLETE: the census has counted {counts.progress:.0%} of the journal's time span, newest first; "
            "the numbers are too low and rare columns may be missing; what is listed can be queried now. "
            "The count starts with the server and takes up to a few minutes: read this page again then.")


def compose_table(names: tuple[str, ...], rows: Iterable[tuple[object, ...]]) -> list[str]:
    table = ["\t".join(names)]
    for row in rows:
        table.append("\t".join(str(cell).translate(ONE_LINE) for cell in row))
    return [*table, ""]


def render_manual(url: str) -> str:
    params = "\n".join(
        f"- `{name}=` {note}"
        for name, note in PARAM_NOTES
    )
    columns = "\n".join(compose_table(("column", "meaning"), COLUMN_NOTES.items()))
    base = url.removesuffix("/view.md")
    facilities = ", ".join(f"{number} {name}" for number, name in FACILITY_NAMES.items())
    workflow = f"\n- {base}/AgentWorkflow.md : an agent's work order: how to go from a log line to a fix, and the channels not fixed yet." if WORKFLOW_TEMPLATE.is_file() else ""
    return f"""# Manual of Journalist's view.md

A GET returns lines of the systemd journal as text (text/markdown, UTF-8). A GET only reads: it changes nothing.
Without params: the newest 1000 lines, every boot of every machine in the journal, merged by time.

- {url}?open=census : the journal's statistics: which units, identifiers, boots and priorities there are. Read it to learn the values to query.
- {url}?open=channels : the channels, saved views by importance, with their counts. Read it first to learn what matters here.
- {url}?help=1 : the lines, with a short note per param.{workflow}

## Examples

Errors and worse, this boot of the machine Journalist runs on:
{url}?boot=this&prio=err

One unit, your own columns:
{url}?pick=unit:sshd.service&cols=time,prio,_PID,msg

Two identifiers (either), without one unit, in a time range:
{url}?pick=ident:sshd&pick=ident:sudo&exclude=unit:cron.service&since=2026-12-01T00:00:00Z&until=2026-12-02T00:00:00Z

Text in the message, any of two:
{url}?q=timeout&q=connection+refused

A regex in the message:
{url}?re=1&q=fail(ed|ure)

What happened around a moment:
{url}?at=2026-12-01T12:00:00Z&cols=time,_HOSTNAME,unit,msg

Any journal field, by its exact value:
{url}?pick=_COMM:sshd&pick=_UID:0

## Params

{params}
- `filtered=` 0: the picks are in the URL but not applied; 1, the default with a pick: applied

Rules:
- Every param is optional and they narrow together. Only level=, pick=, exclude= and q= may be repeated.
- boot= defaults to all: every boot, and the lines other machines sent to this journal, merged by time. boot=this: the current boot of the machine Journalist runs on. One machine: pick=_HOSTNAME:NAME.
- pick= of one field: any of the values. Of different fields: all of them. The value is matched whole and case-sensitive: no wildcard, no part of a value.
- exclude= drops a line that has any of the values.
- prio=err is emerg, alert, crit and err; level=err is err alone, level=err&level=info those two. prio= or level=, not both. The names, from 0: {", ".join(PRIORITY_NAMES)}.
- facility:N takes the number: {facilities}.
- q= searches the message alone, not the other fields. re=1 makes every q= a Python regex, still case-insensitive.
- at=, cursor= and top= are alternatives: one at most. Each returns 1000 lines around its place, about a third before it. A cursor is the journal's __CURSOR (journalctl -o json).
- Times are ISO 8601 with Z or an offset; without one they are UTC. Unix seconds work too. since= and until= are inclusive.
- URL-encode the values: a space is + or %20, + is %2B, & is %26, # is %23, % is %25.
- An unknown param or a bad value is a 400 whose text names it.
- open= pages take refresh= and nothing else.

## Channels

A channel is a saved view: rules, a level (how much it matters) and settings. A line is in it when any of its rules matches; all terms of one rule have to match.

1. Look at a rule's lines first: a rule is the params prio=, level=, pick=, exclude=, q=, re= and match= of a view, and keeps exactly what that view shows, whatever its boot=.
2. Make the channel with a POST, the same params and a title=, a level= (their names: ?open=channels) and, if you want, boot=, since= (-24h stays relative) and cols=:

curl -d 'title=Disk errors&level=top-priority&prio=err&pick=ident:kernel&q=nvme' {base}/channel

In this POST and in a marker's, level= is the channel's or the marker's own. A rule of named priorities (level=info) goes in by step 3, or in the page's edit window.

3. Add another rule, an OR:

curl -d 'prio=err&pick=unit:smartd.service' {base}/channel/NUMBER/rule

4. Say what is good and what is bad in it, when the lines' own priority does not (a program that logs all as info). A marker is a level and a rule:

curl -d 'level=err&q=error on FC' {base}/channel/NUMBER/marker
curl -d 'level=good&q=sync finished' {base}/channel/NUMBER/marker

level= is good, or a priority: {", ".join(PRIORITY_NAMES)}. The first marker that matches a line gives its level, else its own priority is it. The channel's status, in ?open=channels and as its colour in the page, is the most severe level of the last 24 hours: emerg to err red, warning amber, the rest grey. A good line ends the warnings and errors before it: green until the next one. To quiet a harmless error: level=info. In the channel a line has its marker's level everywhere: channel= with prio=err shows the lines that made it red.

The reply shows the channel's newest lines and the other channels that hold them too. A new channel stays "not checked" until the owner looks at it.
A channel only observes: its lines stay in the unsorted count. mark_sorted=yes in the POST takes them out of it.
A view without channel= is the Default channel: the lines of channels at level noise are hidden from it, whatever their mark_sorted. {url}?channel=all shows every line of every boot, and nothing changes that.
{url}?channel=unsorted shows the lines no such channel matches: what is left to sort. It takes the same params as any view.
Give each rule a pick= when you can: it costs next to nothing. A regex without one is tried on every line of the journal.

## Notes on a channel: create, read, update, delete

A note is a title, a text and the time it was last written, with its writer. Read a channel's notes before you start; post what you learned about its lines.

| action | request | required |
|---|---|---|
| create | POST {base}/channel/CHANNEL/note | title, body, WRITER |
| read all, the newest first | GET {base}/channel/CHANNEL/notes | |
| read one | GET {base}/channel/CHANNEL/note/ID | |
| update | POST {base}/channel/CHANNEL/note/ID | title, body, WRITER |
| state of a fix | POST {base}/channel/CHANNEL/note/ID/state | state, WRITER; choice= with waiting, position= with approved |
| delete | DELETE {base}/channel/CHANNEL/note/ID | WRITER |
| history: every create, update and delete, deleted notes too | GET {base}/channel/CHANNEL/history | |

CHANNEL is a channel's number, or all, default, unsorted. ID is the number in the note's heading, `## Note ID: title`.

WRITER is four params, who writes and from where. All four are required on every create, update and delete; without one the request is a 400 and nothing is written:
- `user=` the login name you run as: `id -un`
- `host=` the machine you run on: `hostname`
- `model=` your exact model id, claude-opus-5-6 for example, not a family name; a person writes human
- `session=` the id of the session you write from, so its transcript can be found: $CLAUDE_CODE_SESSION_ID in Claude Code; a person, or a program with no session, writes none

Give the true values, your own: the owner traces a note back to where it was made by them. If you do not know one, find it out before you write; do not guess. A subagent gives its own model. The server adds the ip it sees; you cannot send it.

The text:
- `title=` one line, no tab
- `body=` line breaks and tabs allowed; Markdown is kept as you wrote it

- `state=` for a note that proposes a fix, in a create or in the state POST: waiting (for the owner's approval), approved, revise (the owner sent it back with a comment), blocked (no agent may do it), or empty, a plain note. A note that waits shows a raised hand on its channel in the page.
- `choice=` with state=waiting, required, 1 to 5 times: the actions the owner may pick, each a button there, one line of at most 100 characters that says what you will do. As few as you can; the first is the one you recommend. An update of a note that waits, or was decided on, gives them anew.
- `position=` with state=approved, required: the number of the choice taken. approved is the owner's word: the click in the page writes it. Write it yourself only after the owner approved that very text in your chat, and only by the state POST. An update of an approved note makes it waiting again.

The owner's decision in the page is a note too: `Owner on note ID: approved, choice N` or `Owner on note ID: revise`, with the comment, model human, session page.

A create and an update are application/x-www-form-urlencoded, at most 64 KiB. A delete gives WRITER in the URL's query: a DELETE's body is not read. There is no PUT, PATCH or JSON.

Create:

curl --data-urlencode 'title=What I found' --data-urlencode body@finding.md --data-urlencode "user=$(id -un)" --data-urlencode "host=$(hostname)" --data-urlencode 'model=YOUR-MODEL-ID' --data-urlencode "session=$CLAUDE_CODE_SESSION_ID" {base}/channel/CHANNEL/note

Update, every field given anew:

curl --data-urlencode 'title=What I found' --data-urlencode body@finding.md --data-urlencode "user=$(id -un)" --data-urlencode "host=$(hostname)" --data-urlencode 'model=YOUR-MODEL-ID' --data-urlencode "session=$CLAUDE_CODE_SESSION_ID" {base}/channel/CHANNEL/note/ID

Delete; -G puts the params in the URL:

curl -G -X DELETE --data-urlencode "user=$(id -un)" --data-urlencode "host=$(hostname)" --data-urlencode 'model=YOUR-MODEL-ID' --data-urlencode "session=$CLAUDE_CODE_SESSION_ID" {base}/channel/CHANNEL/note/ID

--data-urlencode keeps +, & and line breaks; body@finding.md takes the text from a file.

The reply is text/markdown: to a create, an update and a read of one, the note as stored, its writer beside its time (`writer not recorded`: an older note); to a delete, the notes left. A bad value, an unknown channel or note is a 400 whose text names it.

## What comes back

1. A heading with the host, the query and the time of the read; then the URL and the params not applied.
2. `Lines: N, <first time> to <last time>`, followed by `; earlier lines not shown` or `; later lines not shown` when the query matches more than was returned. `No lines.` when nothing matches.
3. The lines, oldest first, at most 1000, times in UTC:

`time priority ident[pid]: message`, and `time priority machine ident[pid]: message` where the journal holds more than one machine's lines

- fields=A,B adds ` | A=value | B=value` to the end of each line.
- cols=A,B replaces the line: a row of the column names, then a row per line, tab-separated, in your order. A value has no tab or line break: a tab becomes a space, a line break ` ⏎ `.
- A field the line does not have is empty.
- With at= or cursor= the line asked for is marked ▶ and the others are indented by two spaces.

More than 1000 lines match:
- Earlier ones: the same query with until=<first time shown>. Lines of that same millisecond may be repeated or missed: add one millisecond when you need every line, and drop the repeats.
- Later ones: the same query with top=<last time shown>. It returns the lines around that time, about a third of them before it: drop the repeats.
- Better: narrow it with prio=, pick=, since= and until=.

## Columns

The view's own, for cols=:

{chr(10).join(compose_table(("column", "meaning"), (
    ("time", "UTC, milliseconds"),
    ("prio", "the priority's name"),
    ("ident", "SYSLOG_IDENTIFIER, or _COMM without one"),
    ("pid", "_PID"),
    ("unit", "_SYSTEMD_UNIT"),
    ("msg", "MESSAGE on one line"),
)))}
The common journal fields, for cols=, fields=, pick=FIELD:VALUE and exclude=FIELD:VALUE. Any other field works too:
{url}?open=census lists every field this journal has, with its line count and an example.

{columns}"""


@dataclass
class ValueCount:
    """The lines of one value of a field, or of every value of one shape."""
    title: str
    values: int = 0
    lines: int = 0
    this_boot: int = 0
    errors: int = 0

    def add_lines(self, n: int, in_this_boot: bool, priority: int) -> None:
        self.lines += n
        self.this_boot += n if in_this_boot else 0
        self.errors += n if priority <= 3 else 0


def count_field_values(counts: Counts, field: str) -> list[ValueCount]:
    """Most lines first; 5 or more values of one shape (session-1.scope, session-2.scope) are one
    row, titled with the shape and its `*`."""
    shapes: dict[str, set[str]] = {}
    for value in counts.values[field]:
        shapes.setdefault(star_variable_parts(value), set()).add(value)
    titles = {
        value: shape if len(members) >= 5 and field != "SYSLOG_FACILITY" else value
        for shape, members in shapes.items()
        for value in members
    }

    rows: dict[str, ValueCount] = {}
    for title in titles.values():
        rows.setdefault(title, ValueCount(title)).values += 1
    for (boot, priority, name, value), n in counts.tally.items():
        if name == field:
            rows[titles[value]].add_lines(n, boot == counts.boot, priority)
    return sorted(rows.values(), key=lambda row: (-row.lines, row.title))


def compose_cut_table(names: tuple[str, ...], rows: list[tuple[object, ...]]) -> list[str]:
    """The first 300 rows, the rest as a number."""
    table = compose_table(names, rows[:300])
    if len(rows) > 300:
        table += [f"{len(rows) - 300} more rows not shown, fewer lines each.", ""]
    return table


def compose_value_table(counts: Counts, field: str, pick: str) -> list[str]:
    rows = [
        (row.lines, row.this_boot, row.errors, row.values, row.title)
        for row in count_field_values(counts, field)
    ]
    return compose_cut_table(("lines", "this_boot", "errors", "values", pick), rows)


def render_census(url: str, host: str, read_us: int, counts: Counts, count_state: str) -> str:
    priorities = [
        ValueCount(name)
        for name in PRIORITY_NAMES
    ]
    boots: dict[str, ValueCount] = {}
    for (boot, priority, field, _value), n in counts.tally.items():
        if not field:
            in_this_boot = boot == counts.boot
            priorities[priority].add_lines(n, in_this_boot, priority)
            boots.setdefault(boot, ValueCount(boot or "(none)")).add_lines(n, in_this_boot, priority)
    total = sum(row.lines for row in priorities)
    now = sum(row.this_boot for row in priorities)
    oldest = format_time(counts.oldest_us) if counts.oldest_us else "none"
    fields = dict(counts.fields)
    if counts.progress < 1.0:  # the known ones not met yet, with 0 lines
        fields = dict.fromkeys(COLUMN_NOTES, FieldCount(0, "")) | fields

    return "\n".join([
        f"# Census of the journal of {host}, read {format_time(read_us)}",
        "",
        f"How to query the lines: {url}?open=manual",
        "",
        count_state,
        "",
        f"Lines: {total}, this boot {now}. The oldest: {oldest}. Boots: {len(boots)}. This boot: {counts.boot}",
        "",
        "lines: every boot and machine. this_boot: this boot of this machine. errors: lines of err and worse.",
        "values: how many values the row holds. More than 1: the row is a shape, * its varying part; pick= takes one whole value, not the shape.",
        "",
        "## Priorities: prio=NAME, that and worse",
        "",
        *compose_table(
            ("lines", "this_boot", "prio"),
            [
                (row.lines, row.this_boot, row.title)
                for row in priorities
            ]
        ),
        "## Units: pick=unit:VALUE",
        "",
        *compose_value_table(counts, "_SYSTEMD_UNIT", "unit"),
        "## Identifiers: pick=ident:VALUE",
        "",
        *compose_value_table(counts, "SYSLOG_IDENTIFIER", "ident"),
        "## Facilities: pick=facility:NUMBER",
        "",
        *compose_table(
            ("lines", "this_boot", "errors", "facility", "name"),
            [
                (row.lines, row.this_boot, row.errors, row.title, FACILITY_NAMES.get(row.title, ""))
                for row in count_field_values(counts, "SYSLOG_FACILITY")
            ]
        ),
        "## Boots, every machine's: pick=_BOOT_ID:VALUE",
        "",
        *compose_cut_table(
            ("lines", "errors", "boot"),
            [
                (row.lines, row.errors, row.title)
                for row in sorted(boots.values(), key=lambda row: -row.lines)
            ]
        ),
        "## Journal fields: cols=NAME, fields=NAME, pick=NAME:VALUE",
        "",
        *compose_cut_table(
            ("lines", "field", "example"),
            [
                (field.lines, name, field.example)
                for name, field in sorted(fields.items(), key=lambda pair: (-pair[1].lines, pair[0]))
            ]
        ),
    ])


OPEN_PAGE_NAMES = ("manual", "census", "channels")
