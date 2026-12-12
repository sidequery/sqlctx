"""Replay the pinned Apache Ossie Layer 2 SQL and Layer 3 JSON in DuckDB."""

import hashlib
import json
import os
import re
from collections import Counter
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

import duckdb
import pytest

ROOT = Path(__file__).resolve().parents[2] / "tests/ossie-fixtures/upstream/ba526df"
SUITE = ROOT / "compliance"
MANIFEST_HASH = "31a5e19b5ca1705a8d77509e6725ac4b81ac4ee5ec0ded681703f83649ebeb06"


@dataclass(frozen=True)
class Case:
    name: str
    seed: Path
    model: Path
    inline_model: str | None
    sql: str
    parameters: tuple[str, ...]
    expected: str


def cases():
    # This small reader handles the pinned OST commands only. The SQL in the
    # answer block illustrates a lowering. Only the table or error is normative.
    for path in sorted(SUITE.glob("*/*.ost")):
        script = path.read_text()
        dataset = re.search(r'^connect\("(\w+)"\);', script, re.M)[1]
        seed = path.parent / dataset / f"{dataset}.sql"
        model = path.parent / re.search(r'^modelFile\("\w+", "([^"]+)"\);', script, re.M)[1]
        inline = re.search(r'^modelInline\("\w+", \{_\|(.*?)\|_\}\);', script, re.M | re.S)
        # Run even the four cases marked skip for Apache's reference expander.
        commands = re.finditer(r"^execute(Expand|Lower)\((.*?)\);\n> (.*?)(?=^#|^execute|\Z)", script, re.M | re.S)
        for match in commands:
            kind, payload, expected = match.groups()
            inline_model = inline[1] if inline and inline.start() < match.start() else None
            if kind == "Lower":
                model_name, query = payload.split(",", 1)
                sql = "select * from sqlctx_ossie_query(?, ?)"
                parameters = (json.loads(model_name), query)
            else:
                sql, parameters = payload, ()
            line = script.count("\n", 0, match.start()) + 1
            name = f"{path.parent.name}/{path.stem}:{line}"
            yield Case(name, seed, model, inline_model, sql, parameters, expected)


CASES = list(cases())


def test_ossie_upstream_inventory():
    manifest = SUITE / "SHA256SUMS"
    assert hashlib.sha256(manifest.read_bytes()).hexdigest() == MANIFEST_HASH
    files = {ROOT / "LICENSE", ROOT / "NOTICE"}
    files.update(p for p in SUITE.rglob("*") if p.is_file() and p != manifest)
    for line in manifest.read_text().splitlines():
        digest, filename = line.split("  ")
        path = ROOT / filename
        files.remove(path)
        assert hashlib.sha256(path.read_bytes()).hexdigest() == digest, filename
    assert not files
    for layer, total, errors in [("query", 55, 4), ("wide_table", 53, 27)]:
        cases = [case for case in CASES if case.name.startswith(f"{layer}/")]
        assert len(cases) == total
        assert sum(case.expected.startswith("error:") for case in cases) == errors


def check_error(case, message):
    # Layer 2 does not prescribe text. Require the appropriate semantic
    # rejection, so an unresolved schema or an unrelated parse error cannot pass.
    if not case.parameters:
        if "cannot evaluate AGG" in case.expected:
            assert re.search("model .*not a relation", message, re.I)
        elif "as join keys" in case.expected:
            assert re.search("join.*measure", message, re.I)
        else:
            assert re.search("unevaluated measure", message, re.I)
        return

    # Layer 3 specifies the first applicable error code, and §8 requires
    # both ends of a failed path in diagnostics for rows 13, 14 and 16.
    code = case.expected.split(":")[1].strip()
    first = re.search(r"\bE_[A-Z_]+\b", message)
    assert first and first[0] == code, message
    if code in {"E_NO_PATH", "E_PARTIAL_DIMENSION_REACHABILITY", "E_UNSUPPORTED_FILTER_PATH"}:
        origin = re.search(r"(?:metric|anchor) ([\w.]+) does not reach", case.expected)[1]
        target = "filter" if code == "E_UNSUPPORTED_FILTER_PATH" else re.search(r"dimension ([\w.]+)", case.expected)[1]
        assert origin in message and target in message


def expected_cell(text):
    if not text:
        return None
    if re.fullmatch(r"-?\d+(?:\.\d+)?", text):
        return Decimal(text)
    return text


def actual_cell(value):
    if isinstance(value, float):
        return Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if isinstance(value, (Decimal, int)) or value is None:
        return value
    return str(value)


@pytest.mark.parametrize("case", CASES, ids=lambda case: case.name)
def test_ossie_upstream(case):
    extension = Path(os.environ["SQLCTX_DUCKDB_EXTENSION"]).resolve()
    with duckdb.connect(config={"allow_unsigned_extensions": "true", "threads": "2"}) as con:
        con.execute("load '" + str(extension).replace("'", "''") + "'")
        con.execute(case.seed.read_text())
        con.execute("select * from sqlctx_load_file(?)", [str(case.model)]).fetchall()
        if case.inline_model:
            con.execute("select * from sqlctx_load(?)", [case.inline_model]).fetchall()

        if case.expected.startswith("error:"):
            with pytest.raises((duckdb.BinderException, duckdb.InvalidInputException)) as exc:
                con.execute(case.sql, case.parameters).fetchall()
            check_error(case, str(exc.value).split("\nLINE ", 1)[0])
            return

        result = con.execute(case.sql, case.parameters)
        # Keep duplicate labels and their original positions, especially A25/A26.
        table = [
            [v.strip() for v in line[1:-1].split("|")] for line in case.expected.splitlines() if line.startswith("| ")
        ]
        assert [column[0].casefold() for column in result.description] == [name.casefold() for name in table[0]]
        actual = [tuple(map(actual_cell, row)) for row in result.fetchall()]
        expected = [tuple(map(expected_cell, row)) for row in table[1:]]
        if not case.parameters and "ORDER BY" in case.sql.upper():
            assert actual == expected
        else:
            assert Counter(actual) == Counter(expected)
