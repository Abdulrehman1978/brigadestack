#!/usr/bin/env python3
"""Compare cold and warm file crawls with a deterministic synthetic exporter.

Run from any directory: python3 engines/evidence-ledger/scripts/bench_cold_files.py
The baseline defaults to origin/main. Instrumentation is built in temporary
source copies and measures wall time spent inside the actual SQL resolver.
"""

import argparse
import io
import json
import os
import re
import shutil
import sqlite3
import statistics
import subprocess
import tarfile
import tempfile
import time
from pathlib import Path

ENGINE = Path(__file__).resolve().parents[1]
RELATION_TIMER = "benchmark-resolve-ns"
FILE_COUNT = 1000

EXPORTER = """#!/bin/sh
set -eu
printf 'start\n' >> "$BENCH_STARTS"
emit() {
    IFS= read -r record < "$1.record"
    printf '%s\n' "$record"
}
case "$2" in
    --file-list)
        while IFS= read -r file; do
            emit "$file"
            printf '{"schema":"%s","file":{"path":"%s","records_generated":1}}\n' "$BENCH_MARKER" "$file"
        done ;;
    *)
        emit "$2"
        printf '{"path":"%s","records":1}\n' "$2" >&2 ;;
esac
"""


def build(source: Path, binary: Path) -> None:
    importer = source / "internal/ingest/importer.go"
    code = importer.read_text()
    signature = "func resolveRelations(tx *sql.Tx) (int64, error) {"
    if code.count(signature) != 1:
        raise ValueError(f"cannot locate relation resolver in {importer}")
    timer = f"""
    started := time.Now()
    defer func() {{
        fmt.Fprintf(os.Stderr, "{RELATION_TIMER} %d\\n", time.Since(started).Nanoseconds())
    }}()
"""
    importer.write_text(code.replace(signature, signature + timer))
    subprocess.run(["go", "build", "-o", binary, "./cmd/brigade-evidence"], cwd=source, check=True)


def fixtures(root: Path, schema: str, with_relations: bool) -> None:
    root.mkdir()
    for index in range(FILE_COUNT):
        path = root / f"{index:04}.txt"
        text = f"Synthetic evidence file {index}\n"
        path.write_text(text)
        record = {
            "schema": schema,
            "source": {"kind": "files", "name": "files"},
            "collection": {"external_id": "benchmark", "kind": "files", "name": "benchmark"},
            "item": {"external_id": path.name, "kind": "file", "text": text},
            "raw": {"format": "text", "path": str(path)},
        }
        if with_relations:
            record["relations"] = [{"target_external_id": f"{(index + 1) % FILE_COUNT:04}.txt", "type": "references"}]
        path.with_suffix(".txt.record").write_text(json.dumps(record) + "\n")


def crawl(binary: Path, root: Path, env: dict[str, str]) -> tuple[float, float, dict]:
    start = time.perf_counter()
    result = subprocess.run(
        [binary, "crawl", "files", root, "--collection", "benchmark", "--json"],
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    elapsed = time.perf_counter() - start
    timings = re.findall(rf"^{RELATION_TIMER} (\d+)$", result.stderr, re.MULTILINE)
    return elapsed * 1000, sum(map(int, timings)) / 1_000_000, json.loads(result.stdout)


def trial(
    binary: Path, root: Path, home: Path, exporter: Path, marker: str, edges: int
) -> tuple[int, float, float, float]:
    home.mkdir()
    starts = home / "starts"
    env = os.environ | {
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(home / "config"),
        "XDG_DATA_HOME": str(home / "data"),
        "XDG_CACHE_HOME": str(home / "cache"),
        "PATH": str(exporter) + os.pathsep + os.environ["PATH"],
        "BENCH_STARTS": str(starts),
        "BENCH_MARKER": marker,
    }
    cold, resolve, result = crawl(binary, root, env)
    if result["files_parsed"] != FILE_COUNT or result["inserted_items"] != FILE_COUNT or resolve <= 0:
        raise ValueError(f"unexpected cold result: {result}")
    count = starts.read_bytes().count(b"\n")
    warm, _, result = crawl(binary, root, env)
    if result["files_skipped"] != FILE_COUNT or starts.read_bytes().count(b"\n") != count:
        raise ValueError(f"unexpected warm result: {result}")
    database = home / "data" / "brigade" / "evidence" / "evidence.db"
    with sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True) as connection:
        observed = connection.execute("select count(*), count(target_item_id) from relations").fetchone()
    if observed != (edges, edges):
        raise ValueError(f"expected {edges} resolved relations, got {observed}")
    return count, cold, resolve, warm


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", default="origin/main")
    args = parser.parse_args()
    repo = ENGINE.parents[1]
    baseline = subprocess.check_output(["git", "rev-parse", args.baseline], cwd=repo, text=True).strip()
    schema = (ENGINE / "internal/adapter/record.go").read_text().split('const SchemaV1 = "')[1].split('"')[0]
    marker = (
        (ENGINE / "internal/ingest/importer.go")
        .read_text()
        .split('const sourceScanSentinelSchema = "')[1]
        .split('"')[0]
    )
    with tempfile.TemporaryDirectory(prefix="evidence-crawl-bench-") as directory:
        work = Path(directory)
        before = subprocess.check_output(["git", "archive", baseline, str(ENGINE.relative_to(repo))], cwd=repo)
        base = work / "base"
        with tarfile.open(fileobj=io.BytesIO(before)) as archive:
            archive.extractall(base, filter="data")
        after = work / "current"
        shutil.copytree(ENGINE, after, ignore=shutil.ignore_patterns("bin", "__pycache__"))
        variants = {"Before": work / "before-bin", "After": work / "after-bin"}
        build(base / ENGINE.relative_to(repo), variants["Before"])
        build(after, variants["After"])
        exporter = work / "tools"
        exporter.mkdir()
        fake = exporter / "sourceharvest"
        fake.write_text(EXPORTER)
        fake.chmod(0o700)
        print(f"Baseline `{baseline}`, compared with the current working tree. Medians of 3 trials.", flush=True)
        print(
            "| Dataset | Revision | Exporter starts | Cold import (ms) | Relation resolution (ms) | Warm sweep (ms) |"
        )
        print("|---|---|---:|---:|---:|---:|", flush=True)
        for label, edges in (("1,000 files", 0), ("1,000 files + 1,000 relations", FILE_COUNT)):
            root = work / f"files-{edges}"
            fixtures(root, schema, bool(edges))
            samples: dict[str, list[tuple[int, float, float, float]]] = {name: [] for name in variants}
            for repeat in range(3):
                for name, binary in variants.items():
                    home = work / f"home-{edges}-{repeat}-{name}"
                    samples[name].append(trial(binary, root, home, exporter, marker, edges))
            for name, runs in samples.items():
                starts, cold, resolve, warm = map(statistics.median, zip(*runs, strict=True))
                print(f"| {label} | {name} | {starts:,} | {cold:,.2f} | {resolve:,.2f} | {warm:,.2f} |", flush=True)


if __name__ == "__main__":
    main()
