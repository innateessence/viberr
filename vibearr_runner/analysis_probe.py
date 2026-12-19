"""Package and check fixed numerical formulas against inert pinned source."""

import ast
from functools import partial
import json
import keyword
from pathlib import Path
import re
import unittest


PROBE_FIELDS = {"function", "control", "args", "error"}
MAX_SUBJECT_BYTES = 64 * 1024
MAX_PROBE_BYTES = 4096
UNSUPPORTED = "No supported calculator formula matches the pinned line."
ENCODING_COOKIE = re.compile(r"^[ \t\f]*#.*?coding[:=][ \t]*([-\w.]+)", re.ASCII)


class AnalysisContractError(ValueError):
    """An invalid analysis document with a message safe to display."""


def _number(value):
    return type(value) in (int, float) and abs(value) <= 10**9


def _argument_shape(values):
    if not isinstance(values, list):
        return None
    if len(values) == 1 and isinstance(values[0], list):
        if len(values[0]) <= 32 and all(_number(value) for value in values[0]):
            return "list"
    if len(values) == 2 and all(_number(value) for value in values):
        return "pair"
    return None


def validate_probe(probe):
    message = "A crash probe requires a named numerical function and bounded matching input shapes."
    if not isinstance(probe, dict) or set(probe) != PROBE_FIELDS:
        raise AnalysisContractError(message)
    function = probe["function"]
    if (
        not isinstance(function, str)
        or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,63}", function)
        or function.startswith("__")
        or keyword.iskeyword(function)
        or probe["error"] not in ("ZeroDivisionError", "IndexError")
    ):
        raise AnalysisContractError(message)
    control, args = probe["control"], probe["args"]
    shape = _argument_shape(control)
    if shape is None or _argument_shape(args) != shape or control == args:
        raise AnalysisContractError(message)
    return dict(probe)


def probe_source(report, content):
    from vibearr_executor.artifacts import pack
    from vibearr_executor.contracts import canonical

    from .analysis_contract import validate_analysis_path

    message = (
        "An offline calculator check requires a pinned, non-sensitive crash finding."
    )
    finding = report.get("finding") if isinstance(report, dict) else None
    if (
        not isinstance(finding, dict)
        or finding.get("kind") != "crash"
        or finding.get("sensitive") is not False
    ):
        raise AnalysisContractError(message)
    path = validate_analysis_path(finding.get("path"))
    line = finding.get("line")
    if type(line) is not int or not 1 <= line <= MAX_SUBJECT_BYTES:
        raise AnalysisContractError(message)
    probe = validate_probe(finding.get("probe"))
    if not isinstance(content, str) or not 0 < len(content) <= MAX_SUBJECT_BYTES:
        raise AnalysisContractError(message)
    try:
        subject = content.encode("utf-8")
    except UnicodeError:
        raise AnalysisContractError(message) from None
    data = canonical({"path": path, "line": line, **probe})
    if len(subject) > MAX_SUBJECT_BYTES or len(data) > MAX_PROBE_BYTES:
        raise AnalysisContractError(message)
    return pack(
        {
            "subject.txt": (0o644, subject),
            "probe.json": (0o644, data),
            "tests/test_vibearr_probe.py": (0o644, Path(__file__).read_bytes()),
        }
    )


def _mean(values):
    return sum(values) / len(values)


def _edge(index, values):
    return values[index]


def _ratio(numerator, denominator):
    return numerator / denominator


def _without_docstring(body):
    match body:
        case [ast.Expr(value=ast.Constant(value=str())), *statements]:
            return statements
    return body


def _single_return(definition):
    args = definition.args
    parameters = [entry.arg for entry in args.args]
    if (
        definition.name in {"sum", "len"}
        or definition.name.startswith("__")
        or definition.decorator_list
        or definition.type_params
        or definition.returns is not None
        or args.posonlyargs
        or args.kwonlyargs
        or args.vararg is not None
        or args.kwarg is not None
        or args.defaults
        or len(parameters) != len(set(parameters))
        or {"sum", "len", "__debug__"}.intersection(parameters)
        or any(entry.annotation is not None for entry in args.args)
    ):
        return None
    match _without_docstring(definition.body):
        case [ast.Return(value=expression, lineno=first, end_lineno=last)] if (
            first == last
        ):
            return parameters, expression, first
    return None


def _fixed_formula(parameters, expression):
    match expression:
        case ast.BinOp(
            left=ast.Call(
                func=ast.Name(id="sum"), args=[ast.Name(id=total)], keywords=[]
            ),
            op=ast.Div(),
            right=ast.Call(
                func=ast.Name(id="len"), args=[ast.Name(id=count)], keywords=[]
            ),
        ) if (
            parameters == [total] == [count]
        ):
            return _mean, ZeroDivisionError
        case ast.Subscript(
            value=ast.Name(id=name), slice=ast.Constant(value=index)
        ) if (parameters == [name] and type(index) is int and index == 0):
            return partial(_edge, 0), IndexError
        case ast.Subscript(
            value=ast.Name(id=name),
            slice=ast.UnaryOp(op=ast.USub(), operand=ast.Constant(value=index)),
        ) if (
            parameters == [name] and type(index) is int and index == 1
        ):
            return partial(_edge, -1), IndexError
        case ast.BinOp(
            left=ast.Name(id=numerator), op=ast.Div(), right=ast.Name(id=denominator)
        ) if parameters == [numerator, denominator]:
            return _ratio, ZeroDivisionError
    return None


def _calculator(source, function, line, shape):
    # Only these AST shapes select fixed calculator functions. The module stays inert.
    result = None
    names = set()
    for definition in _without_docstring(ast.parse(source).body):
        if not isinstance(definition, ast.FunctionDef) or definition.name in names:
            return None
        names.add(definition.name)
        returned = _single_return(definition)
        if returned is None:
            return None
        parameters, expression, return_line = returned
        matched = _fixed_formula(parameters, expression)
        if matched is None:
            return None
        expected_shape = "list" if len(parameters) == 1 else "pair"
        if (
            definition.name == function
            and return_line == line
            and shape == expected_shape
        ):
            result = matched
    return result


def _read_bounded(path, limit):
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    if not data or len(data) > limit:
        raise AnalysisContractError(UNSUPPORTED)
    return data


def _subject_text(path):
    source = _read_bounded(path, MAX_SUBJECT_BYTES).decode("utf-8")
    for line in source.replace("\r\n", "\n").replace("\r", "\n").split("\n", 2)[:2]:
        cookie = ENCODING_COOKIE.match(line)
        if cookie and cookie[1].lower().replace("_", "-") not in {"utf-8", "utf8"}:
            raise AnalysisContractError(UNSUPPORTED)
    return source


class CalculatorProbe(unittest.TestCase):
    def test_reproduces_cited_failure(self):
        root = Path(__file__).parent.parent
        try:
            document = json.loads(_read_bounded(root / "probe.json", MAX_PROBE_BYTES))
            if (
                not isinstance(document, dict)
                or set(document) != PROBE_FIELDS | {"path", "line"}
                or type(document["line"]) is not int
                or not isinstance(document["path"], str)
            ):
                raise AnalysisContractError(UNSUPPORTED)
            probe = validate_probe({key: document[key] for key in PROBE_FIELDS})
            source = _subject_text(root / "subject.txt")
            matched = _calculator(
                source,
                probe["function"],
                document["line"],
                _argument_shape(probe["control"]),
            )
        except (OSError, SyntaxError, ValueError, RecursionError):
            raise self.failureException(UNSUPPORTED) from None
        if matched is None:
            self.fail(UNSUPPORTED)
        calculation, error = matched
        self.assertEqual(
            error.__name__, probe["error"], "The cited calculator exception differs."
        )
        try:
            calculation(*probe["control"])
        except (IndexError, ZeroDivisionError):
            raise self.failureException(
                "The calculator control input failed."
            ) from None
        for _ in range(2):
            with self.assertRaises(error):
                calculation(*probe["args"])
