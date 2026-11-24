"""Rename tracing (更名追查).

A cataloguer picks several publications (release order) and one old name, and
asks whether that old name can be attributed to a single present-day name.

Tracing is deliberately narrow: every lookup is an indexed ``old_name`` query
limited to the selected publications.  Only the rows belonging to names the
trace actually reaches, and only their evidence, are read; a publication is
never scanned and no rename path is discovered by walking every row.

When a trace starts it fixes two things:

* the selected publications, ordered by publication time, and
* the withdrawal cut-off (the highest withdrawal id visible at that moment).

Every evidence group is judged against that cut-off, so withdrawals registered
while the trace runs never change this result.  A later trace reads the newer
withdrawal register.

A record is usable when its old and new names are non-empty and different and
when at least one evidence group is complete (none of its archive numbers
withdrawn at the cut-off).  The first complete group in registration order is
the one a step cites.  From a record in version *i* the trace continues with
the new name looked up as an old name in versions after *i* only.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from . import db

ENTRY_BATCH = 200
EVIDENCE_BATCH = 200
MAX_VERSIONS = 500
MAX_NAME_LENGTH = 500

PUBLISH_KEYS = (
    "publish_no",
    "publish_nos",
    "publishNo",
    "publishNos",
    "versions",
    "releases",
    "发布号",
    "版本",
    "版本号",
)
OLD_NAME_KEYS = ("old_name", "oldName", "name", "旧名", "旧地名")

_ENTRY_SQL = """
SELECT e.id          AS id,
       e.publish_no  AS publish_no,
       e.line_no     AS line_no,
       e.old_name    AS old_name,
       e.new_name    AS new_name
FROM entries e
WHERE e.old_name = ?
  AND e.publish_no IN ({placeholders})
  AND e.old_name <> ''
  AND e.new_name <> ''
  AND e.old_name <> e.new_name
  AND e.id > ?
ORDER BY e.id
LIMIT ?
"""

_EVIDENCE_SQL = """
SELECT ev.entry_id   AS entry_id,
       ev.group_no   AS group_no,
       ev.pos        AS pos,
       ev.archive_no AS archive_no,
       CASE WHEN w.id IS NULL THEN 0 ELSE 1 END AS withdrawn
FROM evidence ev
LEFT JOIN withdrawals w
       ON w.archive_no = ev.archive_no AND w.id <= ?
WHERE ev.entry_id IN ({placeholders})
ORDER BY ev.entry_id, ev.group_no, ev.pos
"""


class TraceInputError(ValueError):
    """The trace request cannot be run as supplied (nothing was read)."""


@dataclass
class TraceOutcome:
    old_name: str
    publish_nos: list[str]
    cutoff: int
    usable_source: bool
    terminals: list[dict] = field(default_factory=list)
    cycles: list[dict] = field(default_factory=list)
    indexable: bool = False
    index_name: str | None = None
    status: str = ""
    message: str = ""

    def as_dict(self) -> dict:
        return {
            "ok": True,
            "old_name": self.old_name,
            "publish_nos": list(self.publish_nos),
            "withdrawal_cutoff": self.cutoff,
            "usable_source": self.usable_source,
            "terminals": self.terminals,
            "cycles": self.cycles,
            "has_cycle": bool(self.cycles),
            "indexable": self.indexable,
            "index_name": self.index_name,
            "status": self.status,
            "message": self.message,
        }


def _dedupe(values) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for value in values:
        if value and value not in seen:
            seen.add(value)
            out.append(value)
    return out


def _placeholders(count: int) -> str:
    return ",".join("?" for _ in range(count))


def _resolve_versions(conn, publish_nos: list[str]) -> list[str]:
    """Return the requested publications in release order (oldest first)."""
    rows = conn.execute(
        f"SELECT publish_no, created_at, rowid AS rid FROM publications "
        f"WHERE publish_no IN ({_placeholders(len(publish_nos))})",
        tuple(publish_nos),
    ).fetchall()
    known = {row["publish_no"] for row in rows}
    missing = [publish_no for publish_no in publish_nos if publish_no not in known]
    if missing:
        raise TraceInputError("未找到发布号：" + "、".join(missing))
    # ``created_at`` is microsecond ISO text; rowid breaks exact ties in
    # registration order.
    rows = sorted(rows, key=lambda row: (row["created_at"], row["rid"]))
    return [row["publish_no"] for row in rows]


def _first_complete_groups(conn, entry_ids: list[int], cutoff: int) -> dict[int, dict]:
    """Map entry id -> its first complete evidence group, in registration order."""
    if not entry_ids:
        return {}

    result: dict[int, dict] = {}
    for start in range(0, len(entry_ids), EVIDENCE_BATCH):
        chunk = entry_ids[start : start + EVIDENCE_BATCH]
        cursor = conn.execute(
            _EVIDENCE_SQL.format(placeholders=_placeholders(len(chunk))),
            (cutoff, *chunk),
        )
        groups: dict[int, dict[int, list[tuple[str, bool]]]] = {}
        while True:
            rows = cursor.fetchmany(EVIDENCE_BATCH * 8)
            if not rows:
                break
            for row in rows:
                entry_groups = groups.setdefault(row["entry_id"], {})
                entry_groups.setdefault(row["group_no"], []).append(
                    (row["archive_no"], bool(row["withdrawn"]))
                )
        for entry_id, entry_groups in groups.items():
            for group_no in sorted(entry_groups):
                numbers = entry_groups[group_no]
                if all(not withdrawn for _no, withdrawn in numbers):
                    result[entry_id] = {
                        "group_no": group_no,
                        "evidence": [no for no, _withdrawn in numbers],
                    }
                    break
    return result


def _usable_records(
    conn,
    name: str,
    versions: list[str],
    version_index: dict[str, int],
    cutoff: int,
    min_index: int,
) -> list[dict]:
    """Usable records whose old name is *name* in versions >= min_index.

    Only rows carrying this exact old name are read.  Evidence is fetched for
    the candidate rows only, never for the publication as a whole.
    """
    allowed = [
        publish_no
        for publish_no in versions
        if version_index[publish_no] >= min_index
    ]
    if not allowed:
        return []

    records: list[dict] = []
    after_id = 0
    while True:
        rows = conn.execute(
            _ENTRY_SQL.format(placeholders=_placeholders(len(allowed))),
            (name, *allowed, after_id, ENTRY_BATCH),
        ).fetchmany(ENTRY_BATCH)
        if not rows:
            break
        ids = [row["id"] for row in rows]
        complete = _first_complete_groups(conn, ids, cutoff)
        for row in rows:
            group = complete.get(row["id"])
            if group is None:
                continue
            records.append(
                {
                    "entry_id": row["id"],
                    "publish_no": row["publish_no"],
                    "version_index": version_index[row["publish_no"]],
                    "line_no": row["line_no"],
                    "old_name": row["old_name"],
                    "new_name": row["new_name"],
                    "group_no": group["group_no"],
                    "evidence": group["evidence"],
                }
            )
        if len(rows) < ENTRY_BATCH:
            break
        after_id = ids[-1]

    records.sort(key=lambda rec: (rec["version_index"], rec["entry_id"]))

    # The same old->new pair may be registered in several selected versions.
    # The earliest registration is the informative one; keeping only it stops a
    # repeated pair from looking like a second, shorter branch.
    deduped: list[dict] = []
    seen: set[str] = set()
    for record in records:
        if record["new_name"] in seen:
            continue
        seen.add(record["new_name"])
        deduped.append(record)
    return deduped


def _step(record: dict) -> dict:
    return {
        "publish_no": record["publish_no"],
        "line_no": record["line_no"],
        "old_name": record["old_name"],
        "new_name": record["new_name"],
        "group_no": record["group_no"],
        "evidence": list(record["evidence"]),
        "version_index": record["version_index"],
    }


def _step_key(step: dict) -> tuple:
    return (step["publish_no"], step["line_no"], step["group_no"])


def _public_chain(chain: list[dict]) -> list[dict]:
    """Steps as shown to a cataloguer (internal version index removed)."""
    return [
        {key: value for key, value in step.items() if key != "version_index"}
        for step in chain
    ]


def _outcome(
    old_name: str,
    publish_nos: list[str],
    cutoff: int,
    terminals: dict[str, list[dict]],
    cycles: list[dict],
    usable_source: bool,
) -> TraceOutcome:
    names = list(terminals)
    has_cycle = bool(cycles)
    indexable = usable_source and len(names) == 1 and not has_cycle
    terminal_payload = [
        {"name": name, "chain": _public_chain(chain)}
        for name, chain in terminals.items()
    ]

    if not usable_source:
        status = "no_source"
        message = (
            f"无可用出处：所选版本中没有旧名「{old_name}」可用的更名记录"
            "（行已撤档，或名称为空、名称未变）。"
        )
    elif indexable:
        status = "indexable"
        message = (
            f"旧名「{old_name}」只有一个末端名「{names[0]}」且没有循环，"
            "可用于索引。"
        )
    elif has_cycle and not names:
        status = "cycle"
        message = (
            f"旧名「{old_name}」的追查出现循环，没有到达末端名，不能用于索引。"
        )
    elif has_cycle:
        status = "cycle"
        message = (
            f"旧名「{old_name}」可达 {len(names)} 个末端名并出现循环，"
            "不能用于索引。"
        )
    else:
        status = "ambiguous"
        message = (
            f"旧名「{old_name}」可达 {len(names)} 个末端名，不能用于索引。"
        )

    return TraceOutcome(
        old_name=old_name,
        publish_nos=list(publish_nos),
        cutoff=cutoff,
        usable_source=usable_source,
        terminals=terminal_payload,
        cycles=cycles,
        indexable=indexable,
        index_name=names[0] if indexable else None,
        status=status,
        message=message,
    )


def trace(old_name: str, publish_nos: list[str]) -> TraceOutcome:
    """Trace *old_name* through the selected publications.

    Raises :class:`TraceInputError` when the request itself is invalid.
    """
    old_name = (old_name or "").strip()
    if not old_name:
        raise TraceInputError("请填写旧名。")
    if len(old_name) > MAX_NAME_LENGTH:
        raise TraceInputError("旧名过长。")

    requested = _dedupe(
        (publish_no or "").strip()
        for publish_no in (publish_nos or [])
        if publish_no is not None
    )
    if not requested:
        raise TraceInputError("请至少选择一个发布号。")
    if len(requested) > MAX_VERSIONS:
        raise TraceInputError(f"一次最多选择 {MAX_VERSIONS} 个发布号。")

    conn = db.connect()
    try:
        # The cut-off is read once, before any catalogue data is read.  Every
        # later query in this trace judges evidence against this same value.
        cutoff = conn.execute(
            "SELECT COALESCE(MAX(id), 0) FROM withdrawals"
        ).fetchone()[0]
        versions = _resolve_versions(conn, requested)
        version_index = {publish_no: i for i, publish_no in enumerate(versions)}

        start_records = _usable_records(
            conn, old_name, versions, version_index, cutoff, min_index=0
        )

        # Every usable record for the requested name among the selected
        # versions is a starting branch.  A repeat of the same old->new pair
        # in a later version was collapsed to its earliest registration, so
        # each branch carries a distinct new name.  Later steps only move into
        # versions newer than the record that produced the name.
        roots = start_records
        if not roots:
            return _outcome(old_name, versions, cutoff, {}, [], False)

        terminals: dict[str, list[dict]] = {}
        cycles: list[dict] = []
        cycle_keys: set[tuple] = set()
        record_cache: dict[tuple[str, int], list[dict]] = {}
        expanded: set[tuple[str, int]] = set()
        reach_cache: dict[tuple[str, int], frozenset[str]] = {}

        def records_after(name: str, after_index: int) -> list[dict]:
            state = (name, after_index)
            if state not in record_cache:
                record_cache[state] = _usable_records(
                    conn,
                    name,
                    versions,
                    version_index,
                    cutoff,
                    min_index=after_index + 1,
                )
            return record_cache[state]

        def reach_names(state: tuple[str, int]) -> frozenset[str]:
            """Names reachable from *state*.

            The state graph is acyclic (every step moves to a newer version),
            so this memoised set is a summary of the reachable sub-graph, not an
            enumeration of rename paths.
            """
            if state in reach_cache:
                return reach_cache[state]
            names: set[str] = set()
            seen = {state}
            pending = [state]
            while pending:
                current = pending.pop()
                for record in records_after(*current):
                    names.add(record["new_name"])
                    child = (record["new_name"], record["version_index"])
                    if child not in seen:
                        seen.add(child)
                        pending.append(child)
            reach_cache[state] = frozenset(names)
            return reach_cache[state]

        def path_to(state: tuple[str, int], target: str) -> list[dict] | None:
            """One path of steps from *state* to a record producing *target*."""
            if target not in reach_names(state):
                return None
            steps: list[dict] = []
            stack = [{"records": records_after(*state), "index": 0, "owns": False}]
            while stack:
                frame = stack[-1]
                if frame["index"] >= len(frame["records"]):
                    stack.pop()
                    if frame["owns"]:
                        steps.pop()
                    continue
                record = frame["records"][frame["index"]]
                frame["index"] += 1
                if record["new_name"] == target:
                    return steps + [_step(record)]
                child = (record["new_name"], record["version_index"])
                if target in reach_names(child):
                    steps.append(_step(record))
                    stack.append(
                        {"records": records_after(*child), "index": 0, "owns": True}
                    )
            return None

        def add_cycle(chain: list[dict]) -> None:
            """Record a chain that loops back to a name already on it."""
            if not chain:
                return
            key = (
                chain[-1]["new_name"],
                tuple(_step_key(item) for item in chain),
            )
            if key in cycle_keys:
                return
            cycle_keys.add(key)
            cycles.append(
                {
                    "name": chain[-1]["new_name"],
                    "chain": _public_chain(chain),
                }
            )

        def close_loops(path_names: list[str], path_steps: list[dict]) -> None:
            """Add every loop that runs from *path_steps* back onto the path.

            Needed when the current name/version state was already expanded
            elsewhere: a loop may still close on this particular chain.
            """
            state = (path_names[-1], path_steps[-1]["version_index"])
            reached = reach_names(state)
            for name in path_names:
                if name not in reached:
                    continue
                steps = path_to(state, name)
                if steps:
                    add_cycle(list(path_steps) + steps)

        def walk_root(root: dict) -> None:
            # One explicit stack per starting branch: each frame is a name's
            # usable records not yet followed.  ``path_names`` holds the names
            # from the requested old name to the current step, so a record that
            # returns to one of them closes a loop.
            path_names = [old_name]
            path_steps: list[dict] = []
            stack: list[dict] = []

            root_step = _step(root)
            if root["new_name"] in path_names:  # unchanged names were filtered
                add_cycle([root_step])
                return

            state = (root["new_name"], root["version_index"])
            path_names.append(root["new_name"])
            path_steps.append(root_step)
            if state in expanded:
                close_loops(path_names, path_steps)
                return
            expanded.add(state)

            records = records_after(*state)
            if not records:
                terminals.setdefault(root["new_name"], list(path_steps))
            else:
                stack.append({"records": records, "index": 0})

            # A name/version state is expanded only once in the whole trace;
            # re-expansion cannot add a terminal (terminals are keyed by name)
            # and keeps the walk from enumerating rename paths.
            while stack:
                frame = stack[-1]
                if frame["index"] >= len(frame["records"]):
                    stack.pop()
                    path_steps.pop()
                    path_names.pop()
                    continue

                record = frame["records"][frame["index"]]
                frame["index"] += 1
                step = _step(record)

                if record["new_name"] in path_names:
                    add_cycle(list(path_steps) + [step])
                    continue

                path_names.append(record["new_name"])
                path_steps.append(step)

                state = (record["new_name"], record["version_index"])
                if state in expanded:
                    # Followed already elsewhere; only loops that close on this
                    # particular chain still need reporting.
                    close_loops(path_names, path_steps)
                    path_steps.pop()
                    path_names.pop()
                    continue
                expanded.add(state)

                records = records_after(*state)
                if not records:
                    terminals.setdefault(record["new_name"], list(path_steps))
                    path_steps.pop()
                    path_names.pop()
                else:
                    stack.append({"records": records, "index": 0})

        for root in roots:
            walk_root(root)

        return _outcome(old_name, versions, cutoff, terminals, cycles, True)
    finally:
        conn.close()


def _split_values(value) -> list[str]:
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        out: list[str] = []
        for item in value:
            out.extend(_split_values(item))
        return out
    text = str(value)
    for separator in ("\n", "\r", "，", ",", "；", ";"):
        text = text.replace(separator, "\n")
    return [part.strip() for part in text.split("\n") if part.strip()]


def collect_request_input(source) -> tuple[str, list[str]]:
    """Read the selected publications and the old name from a form/JSON source.

    Repeated ``publish_no`` fields are honoured; a key may also carry a comma or
    newline separated list.
    """
    if source is None:
        source = {}

    publish_values: list[str] = []
    for key in PUBLISH_KEYS:
        if key not in source:
            continue
        if hasattr(source, "getlist"):
            values = source.getlist(key)
        else:
            value = source.get(key)
            values = [] if value is None else [value]
        publish_values.extend(_split_values(values))

    old_name = ""
    for key in OLD_NAME_KEYS:
        if key not in source:
            continue
        value = source.get(key)
        if isinstance(value, (list, tuple)):
            value = value[0] if value else ""
        old_name = str(value or "").strip()
        if old_name:
            break

    return old_name, _dedupe(publish_values)
