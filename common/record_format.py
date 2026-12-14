"""Fixed-width 115-character record layout, identical to the Go simulator."""
from datetime import datetime

RECORD_LENGTH = 115

# (field name, start, end) using 0-based slices, end exclusive
FIELDS = [
    ("seq",             0,   8),
    ("channel",         8,  10),
    ("param_name",     10,  25),
    ("reading",        25,  41),
    ("quality",        41,  43),
    ("timestamp",      43,  54),
    ("monitoring_type", 54, 64),
    ("monitoring_id",  64,  84),
    ("parameter_id",   84, 100),
    ("analyser_id",   100, 115),
]


def format_record(seq_id: int, channel_no: str, param_name: str, value, status: str,
                  ts: datetime, monitoring_type: str, station_id: str,
                  param_id: str, analyser_id: str) -> str:
    reading = " " * 16 if value is None else f"{value:016.2f}"   # blank, never zero, for no data
    line = (
        f"{seq_id % 100_000_000:08d}"
        f"{channel_no:<2.2s}"
        f"{param_name:<15.15s}"
        f"{reading}"
        f"{status:<2.2s}"
        f"{int(ts.timestamp()):<11d}"
        f"{monitoring_type:<10.10s}"
        f"{station_id:<20.20s}"
        f"{param_id:<16.16s}"
        f"{analyser_id:<15.15s}"
    )
    if len(line) != RECORD_LENGTH:
        raise ValueError(f"record length {len(line)} != {RECORD_LENGTH}")
    return line


def parse_record(line: str) -> dict:
    if len(line) != RECORD_LENGTH:
        raise ValueError(f"record length {len(line)} != {RECORD_LENGTH}")
    return {name: line[start:end] for name, start, end in FIELDS}