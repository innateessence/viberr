"""Portable image checks and separate, mandatory deployment boundary qualification."""

import argparse
import json
import io
import contextlib
import multiprocessing
import os
import tempfile
import threading
import unittest
from pathlib import Path

import vibearr_runner


def portable_suite():
    loader = unittest.TestLoader()
    suite = loader.discover(
        str(Path(vibearr_runner.__file__).parent),
        pattern="test_*.py",
        top_level_dir=str(Path(__file__).parent.parent),
    )
    for path in sorted(
        (Path(vibearr_runner.__file__).parent / "acceptance").glob("test_*.py")
    ):
        suite.addTest(
            loader.loadTestsFromName("vibearr_runner.acceptance." + path.stem)
        )
    return suite


def module_partitions(suite):
    modules = {}

    def collect(tests):
        for test in tests:
            if isinstance(test, unittest.TestSuite):
                collect(test)
            else:
                modules.setdefault(type(test).__module__, []).append(test)

    collect(suite)
    ranked = sorted(modules, key=lambda name: (len(modules[name]), name), reverse=True)
    first = set(ranked[::2])
    partitions = (unittest.TestSuite(), unittest.TestSuite())
    for name, tests in modules.items():
        partitions[0 if name in first else 1].addTests(tests)
    return partitions


def partition_inventory(partitions):
    return tuple(tuple(test.id() for test in suite) for suite in partitions)


def run_portable(suite, output):
    with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
        result = unittest.TextTestRunner(stream=output, verbosity=2).run(suite)
    return 0 if result.wasSuccessful() else 1


def run_worker(partitions, expected, output):
    if partition_inventory(partitions) != expected:
        print(
            "Portable verification worker discovered a different test inventory.",
            file=output,
        )
        return 1
    return run_portable(partitions[1], output)


def verify_child(directory, output, expected):
    def stop_when_parent_exits():
        # The installed verifier can be killed by its enclosing test deadline.
        multiprocessing.parent_process().join()
        os._exit(1)

    threading.Thread(target=stop_when_parent_exits, daemon=True).start()
    os.chdir(directory)
    with output.open("w", encoding="utf-8") as stream:
        partitions = module_partitions(portable_suite())
        raise SystemExit(run_worker(partitions, expected, stream))


def verify_parallel():
    partitions = module_partitions(portable_suite())
    expected = partition_inventory(partitions)
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        parent_dir, child_dir = root / "parent", root / "child"
        parent_dir.mkdir()
        child_dir.mkdir()
        child_output = root / "child.log"
        process = multiprocessing.get_context("spawn").Process(
            target=verify_child, args=(child_dir, child_output, expected)
        )
        process.start()
        try:
            output = io.StringIO()
            with contextlib.chdir(parent_dir):
                status = run_portable(partitions[0], output)
            process.join()
            child_status = process.exitcode
        finally:
            if process.exitcode is None:
                process.terminate()
                process.join()
            process.close()
        print(output.getvalue())
        if not child_output.is_file():
            return 1
        print(child_output.read_text(encoding="utf-8"))
        return 0 if status == 0 and child_status == 0 else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--boundary", action="store_true")
    mode.add_argument(
        "--parallel",
        action="store_true",
        help="Run all portable tests across two processes.",
    )
    parser.add_argument("--evidence", type=Path)
    args = parser.parse_args()
    if args.boundary:
        from vibearr_executor.client import Client
        from vibearr_executor.contracts import canonical

        report = Client.from_environment().capabilities()
        if (
            report.get("schema_version") != 1
            or report.get("runtime") != "compact-worker-v1"
            or report.get("protocol_version") != 2
            or report.get("qualification_version") != 1
            or report.get("qualified") is not True
        ):
            raise RuntimeError(
                "Qualify the current dedicated Docker worker boot before verifying readiness."
            )
        if args.evidence:
            args.evidence.write_bytes(canonical(report) + b"\n")
        print(
            json.dumps(
                {
                    "runtime": "compact-worker-v1",
                    "qualified": True,
                    "binding_digest": report["binding_digest"],
                    "native_agent_ready": False,
                },
                sort_keys=True,
            )
        )
        return 0
    if args.parallel:
        return verify_parallel()
    output = io.StringIO()
    status = run_portable(portable_suite(), output)
    print(output.getvalue())
    return status


if __name__ == "__main__":
    raise SystemExit(main())
