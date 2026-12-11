"""Build local per-second service observations from a verified GAIA trace archive."""

import argparse
import re
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq
from pyarrow import csv

MEMBER = re.compile(r"trace/trace_table_([a-z0-9]+)_2021-07\.csv")
COLUMNS = ("service_name", "start_time", "end_time", "status_code", "message")


def aggregate_batch(batch, service):
    table = pa.Table.from_batches([batch])
    if (
        pc.any(pc.not_equal(table["service_name"], service)).as_py()
        or table["service_name"].null_count
    ):
        raise ValueError("Trace member service does not match its name")
    mask = pc.starts_with(table["message"], "request call function ")
    calls = table.filter(mask)
    elapsed = pc.subtract(
        pc.cast(calls["end_time"], pa.int64()), pc.cast(calls["start_time"], pa.int64())
    )
    if elapsed.null_count or pc.any(pc.less(elapsed, 0)).as_py() or calls["status_code"].null_count:
        raise ValueError("Invalid request timing or status")
    tick = pc.divide(pc.cast(calls["start_time"], pa.int64()), 1_000_000)
    error = pc.cast(pc.greater_equal(calls["status_code"], 400), pa.int64())
    return (
        pa.table({"time": tick, "duration": elapsed, "error": error})
        .group_by("time", use_threads=False)
        .aggregate([("duration", "sum"), ("duration", "count"), ("error", "sum")])
    )


def build_service(archive, member, output):
    service = MEMBER.fullmatch(member).group(1)
    partials = []
    with zipfile.ZipFile(archive) as bundle, bundle.open(member) as source:
        reader = csv.open_csv(
            source,
            read_options=csv.ReadOptions(block_size=4 * 1024**2),
            convert_options=csv.ConvertOptions(
                include_columns=list(COLUMNS),
                column_types={
                    "service_name": pa.string(),
                    "start_time": pa.timestamp("us"),
                    "end_time": pa.timestamp("us"),
                    "status_code": pa.int32(),
                    "message": pa.string(),
                },
            ),
            parse_options=csv.ParseOptions(newlines_in_values=True),
        )
        for batch in reader:
            partials.append(aggregate_batch(batch, service))
    if not partials:
        raise ValueError("No trace observations")
    aggregate = (
        pa.concat_tables(partials)
        .group_by("time", use_threads=False)
        .aggregate([("duration_sum", "sum"), ("duration_count", "sum"), ("error_sum", "sum")])
        .rename_columns(["time", "duration_us", "requests", "errors"])
        .sort_by("time")
    )
    with (output / f"{service}.parquet").open("xb") as stream:
        pq.write_table(aggregate, stream)
    return service, pc.sum(aggregate["requests"]).as_py()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    with zipfile.ZipFile(args.archive) as archive:
        members = sorted(name for name in archive.namelist() if MEMBER.fullmatch(name))
    if len(members) != 10 or len(set(members)) != 10:
        raise ValueError("Unexpected GAIA trace inventory")
    args.output.mkdir(mode=0o700)
    with ThreadPoolExecutor(max_workers=4) as pool:
        for service, count in pool.map(
            lambda name: build_service(args.archive, name, args.output), members
        ):
            print(service, count, flush=True)


if __name__ == "__main__":
    main()
