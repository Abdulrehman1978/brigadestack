"""Temporary exact test accounting for the hosted #1767 canary."""

from __future__ import annotations

from argparse import ArgumentParser
from collections import Counter
from functools import cache
from hashlib import sha256
import json
import os
from pathlib import Path
import re

SCHEMA = 1
SHARDS = 4
WORKERS = 4
DIGEST = re.compile(r"[0-9a-f]{64}")


def digest(text: str) -> str:
    return sha256(text.encode("utf-8")).hexdigest()


def corpus_digest(hashes) -> str:
    return digest("\n".join(sorted(hashes)))


def require(condition, message: str) -> None:
    if not condition:
        raise ValueError(message)


def read_plan(path: Path) -> tuple[dict[str, int], str]:
    raw = path.read_bytes()
    rows = json.loads(raw)
    require(isinstance(rows, list) and bool(rows), "replace the file-to-shard placeholder with the fixed plan")
    result = {}
    for row in rows:
        require(isinstance(row, list) and len(row) == 2, "invalid map row")
        key, shard = row
        require(isinstance(key, str) and DIGEST.fullmatch(key), "invalid file path hash")
        require(key not in result and type(shard) is int and 0 <= shard < SHARDS, "duplicate path or invalid shard")
        result[key] = shard
    return result, sha256(raw).hexdigest()


def _run_identity() -> dict:
    return {name: os.environ.get(f"GITHUB_{name.upper()}") for name in ("sha", "run_id", "run_attempt")}


def read_json(path: Path) -> dict:
    data = json.loads(path.read_bytes())
    require(isinstance(data, dict) and data.get("schema") == SCHEMA, "invalid evidence schema")
    return data


def hashes(row: dict, field: str) -> set[str]:
    values = row[field]
    require(
        isinstance(values, list) and all(isinstance(value, str) and DIGEST.fullmatch(value) for value in values),
        f"invalid {field} hashes",
    )
    result = set(values)
    require(len(result) == len(values), f"duplicate {field} hashes")
    return result


def verify(directory: Path, arm: str, sha: str) -> dict:
    paths = sorted(directory.glob("shard-*.json"))
    require([p.name for p in paths] == [f"shard-{i}.json" for i in range(SHARDS)], "expected exactly shards 0 to 3")
    rows = [read_json(path) for path in paths]
    identity = _run_identity() | {"sha": sha}
    corpus = hashes(rows[0], "full")
    fallback = hashes(rows[0], "fallback_files")
    map_digest = rows[0]["map_sha256"]
    if arm == "duration":
        require(isinstance(map_digest, str) and DIGEST.fullmatch(map_digest), "missing duration map digest")
    else:
        require(map_digest is None and not fallback, "hash arm unexpectedly used duration assignment")
    union = set()
    shards = []
    for index, row in enumerate(rows):
        require(
            row["arm"] == arm
            and row["shard"] == index
            and row["workers"] == WORKERS
            and all(row[key] == value for key, value in identity.items()),
            "unexpected arm, shard, worker count or run identity",
        )
        require(hashes(row, "full") == corpus and bool(corpus), "full shard corpora differ or are empty")
        require(hashes(row, "fallback_files") == fallback and row["map_sha256"] == map_digest, "map evidence differs")
        selected = hashes(row, "selected")
        executed = hashes(row, "executed")
        require(selected == executed, "executed IDs differ from selected IDs")
        require(selected <= corpus, "selection includes IDs outside the corpus")
        require(not (union & selected), "shards overlap")
        union.update(selected)
        skips = row["setup_skipped"]
        require(type(skips) is int and 0 <= skips <= len(executed), "invalid setup skip count")
        shards.append(
            {"shard": index, "setup_skipped": skips, "items": len(executed), "sha256": corpus_digest(executed)}
        )
    require(union == corpus, "shard union does not cover the corpus")
    return {
        "schema": SCHEMA,
        **identity,
        "arm": arm,
        "corpus_items": len(corpus),
        "corpus_sha256": corpus_digest(corpus),
        "map_sha256": map_digest,
        "fallback_file_count": len(fallback),
        "shards": shards,
    }


def main() -> int:
    parser = ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    verify_command = commands.add_parser("verify")
    verify_command.add_argument("directory", type=Path)
    verify_command.add_argument("arm", choices=("hash", "duration"))
    verify_command.add_argument("sha")
    verify_command.add_argument("output", type=Path)
    compare = commands.add_parser("compare")
    compare.add_argument("hash_summary", type=Path)
    compare.add_argument("duration_summary", type=Path)
    args = parser.parse_args()
    try:
        if args.command == "verify":
            summary = verify(args.directory, args.arm, args.sha)
            args.output.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
            print(f"canary evidence: verified {summary['corpus_items']} items exactly once across {SHARDS} shards")
        else:
            baseline = read_json(args.hash_summary)
            duration = read_json(args.duration_summary)
            require(baseline["arm"] == "hash" and duration["arm"] == "duration", "unexpected arm")
            require(baseline["sha"] == duration["sha"], "comparison heads differ")
            require(
                all(baseline[key] == duration[key] for key in ("corpus_items", "corpus_sha256")),
                "comparison corpora differ",
            )
            print(f"canary evidence: both arms verified the same {baseline['corpus_items']} items")
    except (KeyError, OSError, TypeError, ValueError) as error:
        parser.exit(1, f"canary evidence failed: {error}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


# The evidence reader uses only the standard library, including on ci-gate.
if __name__ != "__main__":
    import pytest
    import ci_pytest_shard


def pytest_addoption(parser):
    group = parser.getgroup("canary-1767")
    group.addoption("--ci-1767-arm", choices=("hash", "duration"))
    group.addoption("--ci-1767-map", type=Path)
    group.addoption("--ci-1767-evidence", type=Path)


def pytest_configure(config):
    try:
        evidence = Evidence(config)
    except (OSError, ValueError) as error:
        raise pytest.UsageError(f"canary evidence: {error}") from None
    config.pluginmanager.register(evidence, "canary-1767-evidence")


class Evidence:
    def __init__(self, config):
        self.arm = config.getoption("ci_1767_arm")
        self.path = config.getoption("ci_1767_evidence")
        self.shard = config.getoption("ci_shard_index")
        self.is_worker = hasattr(config, "workerinput")
        self.plan = {}
        self.plan_digest = None
        self.expected_workers = set()
        self.selected_by_worker = {}
        self.worker_records = {}
        self.worker_errors = set()
        self.executed = Counter()
        self.setup_skipped = 0

        require(self.arm in {"hash", "duration"} and self.path is not None, "arm and evidence file are required")
        require(config.getoption("ci_shard_count") == SHARDS, "canary requires four outer shards")
        if not self.is_worker:
            require(config.getoption("numprocesses") == WORKERS, "expected four xdist workers")
            self.path.unlink(missing_ok=True)
        if self.arm == "duration":
            plan_path = config.getoption("ci_1767_map")
            require(plan_path is not None, "duration arm needs a fixed map")
            self.plan, self.plan_digest = read_plan(plan_path)

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_collection_modifyitems(self, session, config, items):
        full = [digest(item.nodeid) for item in items]
        fallback = set()
        original_assign = ci_pytest_shard.shard_for_nodeid
        if self.arm == "duration":

            @cache
            def assign_file(path):
                file = path.relative_to(config.rootpath).as_posix()
                key = digest(file)
                if key in self.plan:
                    return self.plan[key]
                fallback.add(key)
                return original_assign(file, SHARDS)

            assignments = {item.nodeid: assign_file(item.path) for item in items}

            def assign(nodeid, count):
                require(count == SHARDS, "unexpected shard count")
                return assignments[nodeid]

            ci_pytest_shard.shard_for_nodeid = assign
        try:
            result = yield
        finally:
            if self.arm == "duration":
                ci_pytest_shard.shard_for_nodeid = original_assign
        # Check xdist's final selected collection independently at the controller.
        if self.is_worker:
            config.workeroutput["ci_1767"] = {
                "full_order_sha256": digest("\n".join(full)),
                "full_count": len(full),
                "selected": [digest(item.nodeid) for item in session.items],
                "fallback": sorted(fallback),
                "map_sha256": self.plan_digest,
            }
            if config.workerinput["workerid"] == "gw0":
                config.workeroutput["ci_1767"]["full"] = full
        return result

    @pytest.hookimpl(optionalhook=True)
    def pytest_xdist_node_collection_finished(self, node, ids):
        name = node.gateway.id
        if name in self.selected_by_worker:
            self.worker_errors.add("duplicate worker collection callback")
        self.selected_by_worker[name] = [digest(item) for item in ids]

    @pytest.hookimpl(optionalhook=True)
    def pytest_configure_node(self, node):
        name = node.gateway.id
        if name in self.expected_workers:
            self.worker_errors.add("duplicate worker start")
        self.expected_workers.add(name)

    @pytest.hookimpl(optionalhook=True)
    def pytest_testnodedown(self, node, error):
        name = node.gateway.id
        if name in self.worker_records:
            self.worker_errors.add("duplicate worker completion")
        if error:
            self.worker_errors.add("xdist worker failed")
        self.worker_records[name] = getattr(node, "workeroutput", {}).get("ci_1767")

    def pytest_runtest_logreport(self, report):
        if not self.is_worker and report.when == "setup":
            self.executed[digest(report.nodeid)] += 1
            self.setup_skipped += int(report.skipped)

    @pytest.hookimpl(trylast=True)
    def pytest_sessionfinish(self, session):
        if self.is_worker:
            return
        try:
            payload = self.payload()
        except ValueError as error:
            reporter = session.config.pluginmanager.get_plugin("terminalreporter")
            if reporter is not None:
                reporter.write_line(f"\ncanary evidence failed: {error}")
            session.exitstatus = pytest.ExitCode.TESTS_FAILED
            return
        self.path.write_text(json.dumps(payload, separators=(",", ":")) + "\n", encoding="utf-8")

    def payload(self):
        require(not self.worker_errors, ", ".join(sorted(self.worker_errors)))
        require(len(self.expected_workers) == WORKERS, "expected four xdist workers")
        require(
            self.worker_records.keys() == self.selected_by_worker.keys() == self.expected_workers
            and all(self.worker_records.values()),
            "missing worker collection evidence",
        )
        records = list(self.worker_records.values())
        reference = self.worker_records.get("gw0", {})
        require("full" in reference, "missing reference worker corpus")
        full = reference["full"]
        selected = reference["selected"]
        fallback = reference["fallback"]
        ordered_digest = digest("\n".join(full))
        require(
            all(
                record["full_count"] == len(full) and record["full_order_sha256"] == ordered_digest
                for record in records
            ),
            "full worker collections differ",
        )
        require(all(record["selected"] == selected for record in records), "selected worker collections differ")
        require(all(ids == selected for ids in self.selected_by_worker.values()), "xdist selected collection differs")
        require(
            all(record["fallback"] == fallback and record["map_sha256"] == self.plan_digest for record in records),
            "duration map or fallback files differ between workers",
        )
        require(bool(full) and len(full) == len(set(full)), "empty corpus or duplicate collected IDs")
        require(set(selected) <= set(full) and len(selected) == len(set(selected)), "invalid selected IDs")
        require(self.executed == Counter(selected), "controller setup reports differ from selection")

        return {
            "schema": SCHEMA,
            **_run_identity(),
            "arm": self.arm,
            "shard": self.shard,
            "workers": WORKERS,
            "full": sorted(full),
            "selected": sorted(selected),
            "executed": sorted(self.executed.elements()),
            "setup_skipped": self.setup_skipped,
            "map_sha256": self.plan_digest,
            "fallback_files": fallback,
        }
