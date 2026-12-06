"""Validate synthetic provenance and the exact database round trip before publication."""

from scripts.benchmarks.hosted_demo_test import digest, generate_batch, insert_rows, read_batch


def test_hosted_batch_round_trip_and_labels(pg_conn):
    batch = "simtest_validation"
    rows, incidents = generate_batch(batch)
    assert len(incidents) == 4
    transactions = rows["transactions"]
    assert len({r["posted_date"] for r in transactions}) == 400
    assert all(r["provenance"] == "simulated" and r["batch_id"] == batch for r in transactions)
    assert {r["outcome"] for r in rows["ops.retry_outcomes"]} == {"failed", "recovered"}
    ids = {r["transaction_id"] for r in transactions}
    for table, data in rows.items():
        if table != "transactions":
            assert all(r["transaction_id"] in ids for r in data)
        insert_rows(pg_conn, table, data)
        with pg_conn.transaction():
            actual = read_batch(pg_conn, table, list(data[0]), batch)
        assert len(actual) == len(data)
        assert digest(actual) == digest(data)
