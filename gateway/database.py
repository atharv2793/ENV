"""PostgreSQL storage for minute records and batch log."""
from __future__ import annotations

from dataclasses import asdict

import psycopg

from gateway.decoder import MinuteReading

INSERT_MINUTE_SQL = """
INSERT INTO minute_readings
    (record_seq, batch_seq, station_id, monitoring_type, channel, parameter_code,
     parameter_id, analyser_id, minute_ts, value, unit, status_code, out_of_range, raw_record)
VALUES
    (%(record_seq)s, %(batch_seq)s, %(station_id)s, %(monitoring_type)s, %(channel)s, %(parameter_code)s,
     %(parameter_id)s, %(analyser_id)s, %(minute_ts)s, %(value)s, %(unit)s, %(status_code)s,
     %(out_of_range)s, %(raw_record)s)
ON CONFLICT (station_id, parameter_code, minute_ts) DO NOTHING;
"""


class Database:
    def __init__(self, dsn: str):
        self.conn = psycopg.connect(dsn)

    def insert_minutes(self, readings: list) -> int:
        if not readings:
            return 0
        rows = [asdict(r) for r in readings]
        with self.conn.cursor() as cur:
            cur.executemany(INSERT_MINUTE_SQL, rows)
        self.conn.commit()
        return len(rows)

    def log_batch(self, batch_seq: int, record_count: int) -> None:
        with self.conn.cursor() as cur:
            cur.execute(
                "INSERT INTO ingest_batches (batch_seq, record_count) VALUES (%s, %s)",
                (batch_seq, record_count),
            )
        self.conn.commit()

    def rollback(self) -> None:
        self.conn.rollback()