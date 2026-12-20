# /// script
# requires-python = ">=3.11"
# ///
"""Run the pinned, unchanged Yardstick tests using DuckDB's native evaluator.

`prepare` changes only the native runner's REQUIRE subject binding. `run` uses
that runner for every SQLLogicTest and unittest for every upstream test module.
No SQL, expected result, or test source is translated by this driver.
"""

import argparse
import hashlib
import importlib.util
import inspect
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

MANIFEST = Path(__file__).resolve().parents[1] / "test/yardstick_upstream.json"
REQUIRE_ANCHOR = "\tstring param = StringUtil::Lower(params[0]);\n\t// os specific stuff"
REQUIRE_ALIAS = (
    "\tstring param = StringUtil::Lower(params[0]);\n"
    '\tif (param == "yardstick") {\n\t\tparam = "sqlctx";\n\t}\n'
    "\t// os specific stuff"
)


def manifest():
    return json.loads(MANIFEST.read_text())


def sha256(path):
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def record_headers(path):
    """Inventory SLT record locations; DuckDB alone evaluates their contents."""
    records = []
    boundary = True
    for line_number, line in enumerate(path.read_text().splitlines(), 1):
        if not line.strip():
            boundary = True
            continue
        if line.lstrip().startswith("#"):
            continue
        if boundary:
            kind = line.split()[0]
            if kind in ("statement", "query"):
                records.append({"line": line_number, "kind": kind})
            boundary = False
    return records


def verify_fixtures(upstream, specification):
    errors = {}
    for name, expected in specification["files"].items():
        path = upstream / name
        if not path.is_file():
            errors[name] = "missing upstream artifact"
        elif sha256(path) != expected["sha256"]:
            errors[name] = "upstream artifact checksum differs from the pinned source"
        elif name.endswith(".test") and len(record_headers(path)) != expected["records"]:
            errors[name] = "SQLLogicTest record inventory differs from the manifest"
        elif name.endswith(".py") and not is_python_helper(path, expected) and expected.get("tests", 0) < 1:
            errors[name] = "Python test modules must have a positive test count"
    actual_files = {
        str(path.relative_to(upstream))
        for path in (upstream / "test").rglob("*")
        if path.is_file() and "__pycache__" not in path.parts
    }
    for extra in sorted(actual_files - specification["files"].keys()):
        errors[extra] = "unmanifested upstream artifact; update the pin and full inventory together"
    return errors


def is_python_helper(path, expected):
    return (
        path.suffix == ".py"
        and not path.name.startswith("test_")
        and expected.get("helper")
        and "tests" not in expected
    )


def prepare(args):
    specification = manifest()
    errors = verify_fixtures(args.upstream, specification)
    if errors:
        raise RuntimeError(json.dumps(errors, indent=2))
    # An upstream git archive has only the checksum-verified fixtures.
    revisions = [(args.duckdb_source, specification["duckdb_revision"])]
    if (args.upstream / ".git").exists():
        revisions.append((args.upstream, specification["revision"]))
    for root, expected in revisions:
        revision = subprocess.check_output(["git", "-C", str(root), "rev-parse", "HEAD"], text=True).strip()
        if revision != expected:
            raise RuntimeError(f"Expected {root} at {expected}, found {revision}")
    relative = "test/sqlite/sqllogic_test_runner.cpp"
    original = subprocess.check_output(["git", "-C", str(args.duckdb_source), "show", f"HEAD:{relative}"], text=True)
    if original.count(REQUIRE_ANCHOR) != 1:
        raise RuntimeError("Native REQUIRE boundary changed; review the runner adaptation")
    adapted = original.replace(REQUIRE_ANCHOR, REQUIRE_ALIAS, 1)
    path = args.duckdb_source / relative
    current = path.read_text()
    if current not in (original, adapted):
        raise RuntimeError("Refusing to overwrite other native SQLLogicTest runner changes")
    path.write_text(adapted)
    print(f"Verified {len(specification['files'])} unchanged artifacts; bound REQUIRE yardstick to sqlctx")


def invoke(command, environment, log, timeout):
    process = subprocess.Popen(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        env=environment,
        start_new_session=True,
    )
    timed_out = False
    try:
        output, _ = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        if os.name == "posix":
            os.killpg(process.pid, signal.SIGKILL)
        else:
            process.kill()
        output, _ = process.communicate()
    log.write_text(output)
    return process.returncode, output, timed_out


def native_verdict(output, returncode, expected_records, fixture):
    events = [json.loads(match) for match in re.findall(r"\[TEST_EVENT\] (\{[^\n]*\})", output)]
    begins = [event for event in events if event.get("event") == "begin"]
    ends = [event for event in events if event.get("event") == "end"]
    if len(begins) != 1 or len(ends) != 1:
        return {
            "status": "error",
            "reason": "native runner did not execute exactly one complete artifact",
            "events": events,
        }
    terminal = ends[0]
    passed, failed, skipped = (terminal.get(key, 0) for key in ("passes", "fails", "skip-mode"))
    result = {
        "status": "passed",
        "passed": passed,
        "failed": failed,
        "skipped": skipped,
        "not_run": max(0, expected_records - passed - failed - skipped),
        "native_terminal": terminal,
    }
    if Path(begins[0]["name"]).resolve() != fixture.resolve() or begins[0]["name"] != terminal.get("name"):
        result.update(status="error", reason="native runner executed a different artifact")
    elif returncode or terminal.get("status") != "ok" or failed:
        result.update(status="failed", reason=terminal.get("data", "native runner failed"))
    elif skipped or terminal.get("partial-skip-reasons") or passed != expected_records:
        result.update(status="failed", reason="missing or skipped SQLLogicTest records")
    return result


def run_sql_file(args, relative, expected, environment, scratch):
    fixture = args.upstream / relative
    selector = scratch / "selection.txt"
    selector.write_text(str(fixture) + "\n")
    log = args.output_dir / (Path(relative).name + ".log")
    command = [
        str(args.runner),
        "--test-dir",
        str(args.upstream),
        "-f",
        str(selector),
        "--emit-test-events",
        "--temp-dir-root",
        str(scratch / "native"),
        "--temp-dir-destroy",
        "always",
    ]
    code, output, timed_out = invoke(command, environment, log, args.timeout)
    result = native_verdict(output, code, expected["records"], fixture)
    if timed_out:
        result.update(status="timeout", reason=f"exceeded {args.timeout} seconds")
    result.update(file=relative, expected_records=expected["records"], log=str(log), returncode=code)
    locator = result.get("native_terminal", {}).get("data", "")
    match = re.search(r"\.test:(\d+)", locator)
    if match:
        line = int(match.group(1))
        prior = [record for record in record_headers(fixture) if record["line"] <= line]
        if prior:
            result["first_failed_record"] = {"number": len(prior), **prior[-1]}
    return result


class RecordingResult(unittest.TextTestResult):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.records = []

    def startTest(self, test):  # noqa: N802 - unittest callback
        super().startTest(test)
        method = getattr(test, test._testMethodName)
        self.records.append({"name": test.id(), "line": inspect.getsourcelines(method)[1], "status": "running"})

    def record_result(self, test, status, **details):
        if not self.records or self.records[-1]["name"] != test.id():
            # setUpClass errors/skips have no preceding startTest call.
            self.records.append({"name": test.id()})
        self.records[-1].update(status=status, **details)

    def addSuccess(self, test):  # noqa: N802 - unittest callback
        self.record_result(test, "passed")
        super().addSuccess(test)

    def addError(self, test, error):  # noqa: N802 - unittest callback
        self.record_result(test, "error")
        super().addError(test, error)

    def addFailure(self, test, error):  # noqa: N802 - unittest callback
        self.record_result(test, "failed")
        super().addFailure(test, error)

    def addSkip(self, test, reason):  # noqa: N802 - unittest callback
        self.record_result(test, "skipped", reason=reason)
        super().addSkip(test, reason)

    def addExpectedFailure(self, test, error):  # noqa: N802 - unittest callback
        self.record_result(test, "expected failure")
        super().addExpectedFailure(test, error)

    def addUnexpectedSuccess(self, test):  # noqa: N802 - unittest callback
        self.record_result(test, "unexpected success")
        super().addUnexpectedSuccess(test)


def python_file(args):
    # Each test module runs in a fresh process. Give sibling imports the same
    # search path as a direct invocation of the upstream file.
    sys.path.insert(0, str(args.file.parent))
    spec = importlib.util.spec_from_file_location("yardstick_upstream_tests", args.file)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    suite = unittest.defaultTestLoader.loadTestsFromModule(module)
    result = unittest.TextTestRunner(verbosity=2, resultclass=RecordingResult).run(suite)
    # unittest treats an expected failure as a successful run. The upstream
    # gate requires each test method to pass without exceptions or exclusions.
    failed = len(result.failures) + len(result.errors) + len(result.expectedFailures) + len(result.unexpectedSuccesses)
    report = {
        "status": "failed" if failed or result.skipped else "passed",
        "tests_run": result.testsRun,
        "skipped": len(result.skipped),
        "failed": failed,
        "records": result.records,
    }
    args.report.write_text(json.dumps(report, indent=2) + "\n")
    return 0 if report["status"] == "passed" else 1


def run_python_file(args, relative, expected, environment, scratch):
    report = scratch / "python.json"
    log = args.output_dir / (Path(relative).name + ".log")
    command = [sys.executable, str(Path(__file__).resolve()), "python-file", str(args.upstream / relative), str(report)]
    code, _, timed_out = invoke(command, environment, log, args.timeout)
    result = json.loads(report.read_text()) if report.is_file() else {"status": "error", "reason": "no unittest result"}
    if result.get("tests_run") != expected["tests"] or result.get("skipped") or code:
        result.update(status="failed", reason="upstream Python tests failed, were missing, or were skipped")
    if timed_out:
        result.update(status="timeout", reason=f"exceeded {args.timeout} seconds")
    result.update(file=relative, expected_tests=expected["tests"], log=str(log), returncode=code)
    return result


def verify_extension(runner, repository, extension):
    # With autoload disabled, the pinned test/unittest resolves REQUIRE from
    # DUCKDB_BUILD_DIRECTORY/repository, independently of our command line.
    if repository.resolve() != (runner.resolve().parent.parent / "repository").resolve():
        raise RuntimeError("Use the repository from the same runner build as test/unittest")
    candidates = list(repository.rglob("sqlctx.duckdb_extension"))
    if len(candidates) != 1 or sha256(candidates[0]) != sha256(extension):
        raise RuntimeError("Runner repository must contain exactly the supplied SQLCtx extension binary")
    if list(repository.rglob("yardstick.duckdb_extension*")):
        raise RuntimeError("Runner repository contains the standalone Yardstick extension")


def run(args):
    specification = manifest()
    args.output_dir.mkdir(parents=True, exist_ok=True)
    errors = verify_fixtures(args.upstream, specification)
    verify_extension(args.runner, args.runner_repository, args.extension)
    environment = {key: value for key, value in os.environ.items() if not key.startswith("DUCKDB_TEST_")}
    environment.pop("LOCAL_EXTENSION_REPO", None)
    environment.update(
        YARDSTICK_NATIVE_PEG="1",
        YARDSTICK_DUCKDB_CLI=str(args.binary),
        YARDSTICK_EXTENSION=str(args.extension),
        YARDSTICK_GRAMMAR_TEST_EXTENSION=str(args.grammar_extension),
        YARDSTICK_DUCKLAKE_EXTENSION=str(args.ducklake_extension),
        PYTHONDONTWRITEBYTECODE="1",
    )
    results = []
    for relative, expected in specification["files"].items():
        if not relative.endswith((".test", ".py")) or is_python_helper(Path(relative), expected):
            continue
        if relative in errors:
            result = {"file": relative, "status": "error", "reason": errors[relative]}
        elif relative.endswith(".py") and any(name.startswith("test/python/") for name in errors):
            result = {"file": relative, "status": "error", "reason": "Python fixture verification failed"}
        else:
            with tempfile.TemporaryDirectory(prefix="case-", dir=args.output_dir) as directory:
                scratch = Path(directory)
                environment["TMPDIR"] = str(scratch)
                try:
                    execute = run_sql_file if relative.endswith(".test") else run_python_file
                    result = execute(args, relative, expected, environment, scratch)
                except Exception as error:
                    result = {"file": relative, "status": "error", "reason": str(error)}
        results.append(result)
        print(f"{result['status']}: {relative}", flush=True)
    # Check again after execution; a test run may never silently alter fixtures.
    errors.update(verify_fixtures(args.upstream, specification))
    passed = not errors and all(result["status"] == "passed" for result in results)
    summary = {
        "revision": specification["revision"],
        "runner": str(args.runner),
        "extension_sha256": sha256(args.extension),
        "fixture_errors": errors,
        "status": "passed" if passed else "failed",
        "artifacts": results,
    }
    (args.output_dir / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    print(
        f"{summary['status']}: {sum(row['status'] == 'passed' for row in results)}/{len(results)} upstream test files"
    )
    return 0 if passed else 1


def absolute(value):
    return Path(value).resolve()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="operation", required=True)
    prepare_parser = commands.add_parser("prepare", help="verify fixtures and bind native REQUIRE to SQLCtx")
    prepare_parser.add_argument("--upstream", type=absolute, required=True)
    prepare_parser.add_argument("--duckdb-source", type=absolute, required=True)
    run_parser = commands.add_parser("run", help="execute every upstream artifact, failing on omissions and skips")
    for argument in (
        "upstream",
        "runner",
        "runner-repository",
        "binary",
        "extension",
        "grammar-extension",
        "ducklake-extension",
        "output-dir",
    ):
        run_parser.add_argument(f"--{argument}", type=absolute, required=True)
    run_parser.add_argument("--timeout", type=int, default=180)
    python_parser = commands.add_parser("python-file", help=argparse.SUPPRESS)
    python_parser.add_argument("file", type=absolute)
    python_parser.add_argument("report", type=absolute)
    args = parser.parse_args()
    if args.operation == "prepare":
        prepare(args)
        return 0
    return run(args) if args.operation == "run" else python_file(args)


if __name__ == "__main__":
    raise SystemExit(main())
