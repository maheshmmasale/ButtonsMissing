"""Python-subset VM: static linter (FLIGHT_VM_SPEC section 1) + local runner exposing VM builtins.

The local runner executes the same source in CPython with the VM's builtin namespace (clamp, sqrt, ...),
so programs can be dispersion-tested for $0 before the $2,000 HITL stand.
"""
from __future__ import annotations

import ast
import math

MAX_SOURCE_BYTES = 24_576
FORBIDDEN_NODES = (ast.Lambda, ast.ClassDef, ast.Try, ast.With, ast.Global, ast.Nonlocal, ast.Delete,
                   ast.Assert, ast.Yield, ast.YieldFrom, ast.AsyncFunctionDef, ast.Await, ast.ListComp,
                   ast.DictComp, ast.SetComp, ast.GeneratorExp, ast.Starred)
FORBIDDEN_OPS = (ast.Is, ast.IsNot)
FORBIDDEN_AUG = (ast.FloorDiv, ast.Mod, ast.Pow)
if hasattr(ast, "TryStar"):
    FORBIDDEN_NODES = FORBIDDEN_NODES + (ast.TryStar,)


def lint_vm_source(src: str, expected_entry: str = "step") -> list[str]:
    errs: list[str] = []
    n = len(src.encode("utf-8"))
    if n > MAX_SOURCE_BYTES:
        errs.append(f"Source exceeds 24,576 bytes ({n} B)")
    try:
        tree = ast.parse(src)
    except SyntaxError as exc:
        return [f"SyntaxError line {exc.lineno}: {exc.msg}"]
    if not any(isinstance(x, ast.FunctionDef) and x.name == expected_entry for x in tree.body):
        errs.append(f"Missing top-level entry point: def {expected_entry}(telem, mem):")
    for node in ast.walk(tree):
        line = getattr(node, "lineno", "?")
        if isinstance(node, FORBIDDEN_NODES):
            errs.append(f"Line {line}: unsupported VM syntax {type(node).__name__}")
        elif isinstance(node, ast.Compare) and any(isinstance(op, FORBIDDEN_OPS) for op in node.ops):
            errs.append(f"Line {line}: use == None / != None instead of is / is not")
        elif isinstance(node, ast.AugAssign) and isinstance(node.op, FORBIDDEN_AUG):
            errs.append(f"Line {line}: augmented {type(node.op).__name__} not supported")
        elif isinstance(node, ast.Import) and any(a.name != "math" for a in node.names):
            errs.append(f"Line {line}: only 'import math' is permitted")
        elif isinstance(node, ast.ImportFrom):
            errs.append(f"Line {line}: 'from ... import' not permitted; use 'import math'")
    return errs


def _clamp(x, lo, hi):
    return lo if x < lo else hi if x > hi else x


VM_BUILTINS = {
    "abs": abs, "fabs": math.fabs, "sqrt": math.sqrt, "sin": math.sin, "cos": math.cos, "tan": math.tan,
    "asin": math.asin, "acos": math.acos, "atan": math.atan, "atan2": math.atan2, "hypot": math.hypot,
    "exp": math.exp, "log": math.log, "log10": math.log10, "pow": pow, "floor": math.floor, "ceil": math.ceil,
    "round": round, "radians": math.radians, "degrees": math.degrees, "clamp": _clamp, "min": min, "max": max,
    "sum": sum, "len": len, "int": int, "float": float, "bool": bool, "isnan": math.isnan, "isinf": math.isinf,
    "range": range, "dict": dict, "list": list, "str": str, "__import__": __import__,
}


def load_program(src: str, entry: str = "step"):
    errs = lint_vm_source(src, entry)
    if errs:
        raise ValueError("VM lint failed: " + "; ".join(errs))
    ns: dict = {"__builtins__": VM_BUILTINS}
    exec(compile(src, f"<vm:{entry}>", "exec"), ns)  # noqa: S102 - our own versioned flight code
    return ns[entry]
