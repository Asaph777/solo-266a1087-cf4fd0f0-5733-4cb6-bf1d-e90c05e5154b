import json

import pytest

from archive_app import create_app, db


@pytest.fixture()
def app(tmp_path):
    db.configure(None)
    application = create_app(
        {
            "TESTING": True,
            "ARCHIVE_DB": str(tmp_path / "trace.sqlite3"),
            "SECRET_KEY": "test",
        }
    )
    yield application
    db.configure(None)


@pytest.fixture()
def client(app):
    return app.test_client()


def publish(client, publish_no, rows):
    payload = {"publish_no": publish_no, "rows": rows}
    resp = client.post(
        "/publish", data=json.dumps(payload), content_type="application/json"
    )
    assert resp.status_code == 201, resp.get_data(as_text=True)


def row(line_no, old, new, evidence=None):
    return {
        "line_no": str(line_no),
        "old_name": old,
        "new_name": new,
        "evidence": evidence or [["E-" + str(line_no)]],
    }


def trace(client, names, old_name, json_mode=True):
    if json_mode:
        return client.post(
            "/trace",
            data=json.dumps({"publish_no": names, "old_name": old_name}),
            content_type="application/json",
        )
    return client.post(
        "/trace", data={"publish_no": names, "old_name": old_name}
    )


def body(resp):
    return json.loads(resp.get_data(as_text=True))


def chain_names(chain):
    return [step["new_name"] for step in chain]


def test_single_chain_is_indexable(client):
    publish(client, "V1", [row(1, "北平", "北京")])
    publish(client, "V2", [row(1, "北京", "京兆")])
    resp = trace(client, ["V2", "V1"], "北平")
    assert resp.status_code == 200
    data = body(resp)
    assert data["usable_source"] is True
    assert data["indexable"] is True
    assert data["index_name"] == "京兆"
    assert [t["name"] for t in data["terminals"]] == ["京兆"]
    chain = data["terminals"][0]["chain"]
    assert [(s["publish_no"], s["line_no"], s["old_name"], s["new_name"]) for s in chain] == [
        ("V1", "1", "北平", "北京"),
        ("V2", "1", "北京", "京兆"),
    ]


def test_versions_are_ordered_by_release_not_by_request_order(client):
    publish(client, "V1", [row(1, "A", "B")])
    publish(client, "V2", [row(1, "B", "C")])
    data = body(trace(client, ["V2", "V1"], "A"))
    assert data["publish_nos"] == ["V1", "V2"]
    assert data["indexable"] is True


def test_older_version_is_not_used_again_later(client):
    # The older version maps A->B; it must not be consulted for B from V2.
    publish(client, "V1", [row(1, "A", "B"), row(2, "B", "C")])
    publish(client, "V2", [row(1, "A", "B")])
    data = body(trace(client, ["V1", "V2"], "A"))
    chain = data["terminals"][0]["chain"]
    assert chain == [
        {
            "publish_no": "V1",
            "line_no": "1",
            "old_name": "A",
            "new_name": "B",
            "group_no": 1,
            "evidence": ["E-1"],
        }
    ]
    assert data["terminals"][0]["name"] == "B"
    assert data["indexable"] is True


def test_two_terminal_names_are_not_indexable(client):
    publish(
        client,
        "V1",
        [row(1, "A", "B"), row(2, "A", "C")],
    )
    data = body(trace(client, ["V1"], "A"))
    assert data["indexable"] is False
    assert sorted(t["name"] for t in data["terminals"]) == ["B", "C"]
    for terminal in data["terminals"]:
        assert len(terminal["chain"]) == 1


def test_cycle_is_reported_separately_with_chain_from_start(client):
    publish(client, "V1", [row(1, "A", "B")])
    publish(client, "V2", [row(1, "B", "C")])
    publish(client, "V3", [row(1, "C", "B")])
    data = body(trace(client, ["V1", "V2", "V3"], "A"))
    assert data["indexable"] is False
    assert data["terminals"] == []
    assert data["has_cycle"] is True
    assert len(data["cycles"]) == 1
    cycle = data["cycles"][0]
    assert cycle["name"] == "B"
    assert [(s["publish_no"], s["old_name"], s["new_name"]) for s in cycle["chain"]] == [
        ("V1", "A", "B"),
        ("V2", "B", "C"),
        ("V3", "C", "B"),
    ]


def test_withdrawn_rows_are_skipped_and_groups_ordered_by_registration(client):
    publish(
        client,
        "V1",
        [
            row(1, "A", "B", [["X-1", "X-2"], ["Y-1"]]),
        ],
    )
    client.post("/withdraw", data={"archive_no": "X-2"})
    data = body(trace(client, ["V1"], "A"))
    step = data["terminals"][0]["chain"][0]
    assert step["group_no"] == 2
    assert step["evidence"] == ["Y-1"]

    # Withdraw the remaining group: no usable source any more.
    client.post("/withdraw", data={"archive_no": "Y-1"})
    data = body(trace(client, ["V1"], "A"))
    assert data["usable_source"] is False
    assert data["terminals"] == []
    assert "无可用出处" in data["message"]


def test_empty_and_unchanged_names_are_skipped(client):
    publish(
        client,
        "V1",
        [
            row(1, "", "B"),
            row(2, "A", "A"),
            row(3, "A", " "),
        ],
    )
    data = body(trace(client, ["V1"], "A"))
    assert data["usable_source"] is False
    assert "无可用出处" in data["message"]

    # The unused rows still download as usual.
    csv_text = client.get("/download/V1.csv").get_data(as_text=True)
    assert "A,A" in csv_text


def test_unknown_name_reports_no_source(client):
    publish(client, "V1", [row(1, "A", "B")])
    data = body(trace(client, ["V1"], "不存在"))
    assert data["usable_source"] is False
    assert data["terminals"] == []
    assert data["cycles"] == []
    assert data["indexable"] is False


def test_missing_inputs_are_rejected(client):
    publish(client, "V1", [row(1, "A", "B")])
    assert trace(client, ["V1"], "").status_code == 400
    assert trace(client, [], "A").status_code == 400
    resp = trace(client, ["NOPE"], "A")
    assert resp.status_code == 400
    assert "NOPE" in body(resp)["error"]


def test_withdrawal_during_trace_does_not_change_its_result(client, monkeypatch):
    publish(client, "V1", [row(1, "A", "B", [["X-1"], ["Y-1"]])])

    from archive_app import trace as trace_module

    real_first_groups = trace_module._first_complete_groups
    fired = {"done": False}

    def withdraw_then_read(conn, entry_ids, cutoff):
        # Simulates a cataloguer withdrawing while this trace already runs.
        if not fired["done"]:
            fired["done"] = True
            with db.get_conn() as other:
                other.execute("BEGIN IMMEDIATE")
                other.execute(
                    "INSERT INTO withdrawals (archive_no, withdrawn_at) VALUES ('X-1', 'now')"
                )
                other.execute("COMMIT")
        return real_first_groups(conn, entry_ids, cutoff)

    monkeypatch.setattr(trace_module, "_first_complete_groups", withdraw_then_read)
    data = body(trace(client, ["V1"], "A"))
    step = data["terminals"][0]["chain"][0]
    assert step["evidence"] == ["X-1"]  # the pre-trace snapshot still applies

    # A trace started afterwards uses the updated withdrawal register.
    data_after = body(trace(client, ["V1"], "A"))
    step_after = data_after["terminals"][0]["chain"][0]
    assert step_after["evidence"] == ["Y-1"]


def test_trace_reads_only_the_names_it_reaches(client, monkeypatch):
    publish(client, "V1", [row(1, "A", "B")])
    publish(client, "V2", [row(1, "B", "C"), row(2, "X", "Y"), row(3, "P", "Q")])

    from archive_app import trace as trace_module

    seen = []
    real_connect = db.connect

    class CursorProxy:
        def __init__(self, inner, sql):
            self.inner = inner
            self.sql = sql

        def fetchmany(self, size=-1):
            return self.inner.fetchmany(size)

        def fetchone(self):
            return self.inner.fetchone()

        def fetchall(self):
            return self.inner.fetchall()

        def __iter__(self):
            return iter(self.inner)

    class ConnProxy:
        def __init__(self, inner):
            self.inner = inner

        def execute(self, sql, args=()):
            cur = self.inner.execute(sql, args)
            if "FROM entries e" in sql:
                seen.append((sql, args))
            return CursorProxy(cur, sql)

        def close(self):
            return self.inner.close()

        def __getattr__(self, name):
            return getattr(self.inner, name)

    monkeypatch.setattr(trace_module.db, "connect", lambda path=None: ConnProxy(real_connect(path)))
    data = body(trace(client, ["V1", "V2"], "A"))
    assert data["index_name"] == "C"

    # Old names looked up: A (start) and B (reached).  C is reached too, but no
    # selected version is newer than the record that produced it, so there is
    # nothing to query.  The final page of each name returns no rows.
    looked_up = list(dict.fromkeys(args[0] for _sql, args in seen))
    assert looked_up == ["A", "B"]
    # Every entry query filters on exactly one old name and never selects all rows.
    for sql, _args in seen:
        assert "e.old_name = ?" in sql
        assert "ORDER BY e.id" in sql
        assert "LIMIT" in sql


def test_html_page_lists_terminals_and_cycles(client):
    publish(client, "V1", [row(1, "A", "B")])
    publish(client, "V2", [row(1, "B", "C")])
    resp = trace(client, ["V1", "V2"], "A", json_mode=False)
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)
    assert "末端名" in html
    assert "C" in html
    assert "可用于索引" in html
    assert "V2" in html  # publication number of the later step


def test_numeric_publish_no_and_form_list(client):
    publish(client, "2026", [row(1, "A", "B")])
    resp = client.post(
        "/trace?format=json",
        data={"publish_no": " 2026 \n", "old_name": "A"},
    )
    assert resp.status_code == 200
    assert body(resp)["indexable"] is True


def test_same_pair_registered_in_two_versions_does_not_split_the_chain(client):
    publish(client, "V1", [row(1, "A", "B")])
    publish(client, "V2", [row(1, "A", "B"), row(2, "B", "C")])
    data = body(trace(client, ["V1", "V2"], "A"))
    assert data["indexable"] is True
    assert chain_names(data["terminals"][0]["chain"]) == ["B", "C"]


def test_name_without_newer_record_is_a_terminal(client):
    publish(client, "V1", [row(1, "A", "B")])
    publish(client, "V2", [row(1, "C", "D")])
    data = body(trace(client, ["V1", "V2"], "A"))
    assert [t["name"] for t in data["terminals"]] == ["B"]
    assert data["indexable"] is True


def test_evidence_group_is_chosen_from_the_records_own_version(client):
    publish(client, "V1", [row(1, "A", "B", [["X-1"], ["Y-1"]])])
    publish(client, "V2", [row(1, "B", "C", [["Z-1"]])])
    client.post("/withdraw", data={"archive_no": "X-1"})
    data = body(trace(client, ["V1", "V2"], "A"))
    step = data["terminals"][0]["chain"][0]
    assert step["publish_no"] == "V1"
    assert step["group_no"] == 2
    assert step["evidence"] == ["Y-1"]


def test_old_name_lookup_uses_its_index(client):
    publish(client, "V1", [row(1, "A", "B")])
    from archive_app import trace as trace_module

    with db.get_conn() as conn:
        plan = conn.execute(
            "EXPLAIN QUERY PLAN " + trace_module._ENTRY_SQL.format(placeholders="?"),
            ("A", "V1", 0, 200),
        ).fetchall()
    detail = " ".join(str(row["detail"]) for row in plan)
    assert "idx_entries_old_name" in detail


def test_cycle_closing_only_on_a_later_branch_is_still_found(client):
    # Branch A->B reaches D.  Branch A->E reaches B (in V4), which would close a
    # loop through A->B->D->E->B.  The state for D is expanded from the first
    # branch, so a naive once-only walk could miss the loop on the second.
    publish(client, "V1", [row(1, "A", "B"), row(2, "A", "E")])
    publish(client, "V2", [row(1, "B", "D")])
    publish(client, "V3", [row(1, "D", "E")])
    publish(client, "V4", [row(1, "E", "B")])
    data = body(trace(client, ["V1", "V2", "V3", "V4"], "A"))
    assert data["has_cycle"] is True
    assert data["indexable"] is False
    cycled_names = {cycle["name"] for cycle in data["cycles"]}
    assert "B" in cycled_names
    for cycle in data["cycles"]:
        assert cycle["chain"][0]["old_name"] == "A"
        assert cycle["chain"][-1]["new_name"] == cycle["name"]


def test_same_old_name_in_two_versions_gives_separate_starts(client):
    publish(client, "V1", [row(1, "A", "B")])
    publish(client, "V2", [row(1, "A", "C")])
    data = body(trace(client, ["V1", "V2"], "A"))
    assert sorted(t["name"] for t in data["terminals"]) == ["B", "C"]
    assert data["indexable"] is False


def test_long_chain_is_walked_without_recursion_limits(client):
    count = 300
    for index in range(count):
        publish(
            client,
            f"V{index:03d}",
            [row(1, f"N{index}", f"N{index + 1}")],
        )
    data = body(trace(client, [f"V{i:03d}" for i in range(count)], "N0"))
    assert data["indexable"] is True
    assert data["terminals"][0]["name"] == f"N{count}"
    assert len(data["terminals"][0]["chain"]) == count


def test_trace_does_not_change_withdrawals_or_publications(client):
    publish(client, "V1", [row(1, "A", "B")])
    before = [w["archive_no"] for w in db.list_withdrawals()]
    body(trace(client, ["V1"], "A"))
    assert [w["archive_no"] for w in db.list_withdrawals()] == before
    assert db.publication_exists("V1")
