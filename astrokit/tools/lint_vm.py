"""Static checker for Space Race onboard VM scripts (/docs/flight-vm).

    python3 tools/lint_vm.py flight_sw/ascent.py            # entry: step
    python3 tools/lint_vm.py site.py step_site
    python3 tools/lint_vm.py --strict flight_sw/ascent.py   # warnings fail too

ERRORS are things the docs say are compile errors (400 compile_error, $0) or
hard limits. WARNINGS are constructs the docs neither allow nor forbid
(keyword arguments, tuples, comprehensions, list methods, ...). Find out
which of those the VM accepts with a deliberately broken-in-one-way script on
the flight stand: compile errors cost nothing.
"""
import ast
import sys

MAX_SOURCE_BYTES = 24576
MAX_COLLECTION = 256

# Builtins & constants listed in the VM spec
VM_BUILTINS = {
    "abs", "fabs", "sqrt", "sin", "cos", "tan", "asin", "acos", "atan",
    "atan2", "hypot", "exp", "log", "log10", "pow", "floor", "ceil", "round",
    "radians", "degrees", "clamp", "min", "max", "sum", "len", "int",
    "float", "bool", "isnan", "isinf", "range",
}
MATH_ATTRS = {"pi", "e", "tau"}
# Methods the spec names explicitly
KNOWN_METHODS = {"get"}

FORBIDDEN = {
    ast.Lambda: "lambda", ast.ClassDef: "class", ast.Try: "try/except/finally",
    ast.With: "with", ast.Global: "global", ast.Nonlocal: "nonlocal",
    ast.Delete: "del", ast.Assert: "assert", ast.Yield: "yield",
    ast.YieldFrom: "yield from", ast.AsyncFunctionDef: "async def",
    ast.Await: "await", ast.AsyncFor: "async for", ast.AsyncWith: "async with",
    ast.Raise: "raise (no exceptions in the VM)",
}
if hasattr(ast, "TryStar"):
    FORBIDDEN[ast.TryStar] = "try/except*"

UNVERIFIED = {
    ast.ListComp: "list comprehension", ast.DictComp: "dict comprehension",
    ast.SetComp: "set comprehension", ast.GeneratorExp: "generator expression",
    ast.JoinedStr: "f-string",
    ast.Starred: "*unpacking", ast.Slice: "slicing", ast.NamedExpr: ":=",
    ast.Match: "match statement" if hasattr(ast, "Match") else None,
}
UNVERIFIED = {k: v for k, v in UNVERIFIED.items() if v}
# Not in the grammar list, but the official cookbook scripts use them, so
# they are accepted: tuples / tuple unpacking (ascent_skeleton.py returns and
# unpacks a 3-tuple) and math.<builtin> (it calls math.sqrt).


def _defined_names(tree):
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef):
            names.add(node.name)
            a = node.args
            for arg in a.posonlyargs + a.args + a.kwonlyargs:
                names.add(arg.arg)
            if a.vararg:
                names.add(a.vararg.arg)
            if a.kwarg:
                names.add(a.kwarg.arg)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            names.add(node.id)
        elif isinstance(node, ast.Import):
            for al in node.names:
                names.add(al.asname or al.name)
    return names


def lint(source, entry="step", filename="<vm>"):
    """Return (errors, warnings), each a list of 'line N: message'."""
    errs, warns = [], []

    def err(node, msg):
        errs.append("line %d: %s" % (getattr(node, "lineno", 0), msg))

    def warn(node, msg):
        warns.append("line %d: %s" % (getattr(node, "lineno", 0), msg))

    size = len(source.encode("utf-8"))
    if size > MAX_SOURCE_BYTES:
        errs.append("source is %d bytes, max %d" % (size, MAX_SOURCE_BYTES))
    try:
        tree = ast.parse(source, filename)
    except SyntaxError as exc:
        return ["line %s: syntax error: %s" % (exc.lineno, exc.msg)], []

    entries = [n for n in tree.body
               if isinstance(n, ast.FunctionDef) and n.name == entry]
    if not entries:
        errs.append("missing top-level entry point: def %s(telem, mem):"
                    % entry)
    elif len(entries[0].args.args) != 2:
        err(entries[0], "%s must take exactly (telem, mem)" % entry)

    defined = _defined_names(tree)
    allowed_names = defined | VM_BUILTINS | {"math", "None", "True", "False"}

    for node in ast.walk(tree):
        for typ, what in FORBIDDEN.items():
            if isinstance(node, typ):
                err(node, "%s is not supported by the VM" % what)
        for typ, what in UNVERIFIED.items():
            if isinstance(node, typ):
                warn(node, "%s: not listed in the VM grammar" % what)
        if isinstance(node, ast.Import):
            for al in node.names:
                if al.name != "math":
                    err(node, "only 'import math' is allowed (got %s)"
                        % al.name)
                elif al.asname:
                    warn(node, "'import math as %s' is unverified" % al.asname)
        elif isinstance(node, ast.ImportFrom):
            err(node, "'from ... import' is not allowed; use 'import math'")
        elif isinstance(node, ast.Compare):
            if any(isinstance(op, (ast.Is, ast.IsNot)) for op in node.ops):
                err(node, "is / is not: use == None / != None")
        elif isinstance(node, ast.AugAssign):
            if isinstance(node.op, (ast.FloorDiv, ast.Mod, ast.Pow)):
                err(node, "augmented //=, %=, **= are not supported")
            elif not isinstance(node.op, (ast.Add, ast.Sub, ast.Mult,
                                          ast.Div)):
                warn(node, "augmented %s is unverified"
                     % type(node.op).__name__)
        elif isinstance(node, (ast.While, ast.For)) and node.orelse:
            warn(node, "loop else-clause is unverified")
        elif isinstance(node, ast.For):
            it = node.iter
            if not isinstance(node.target, ast.Name):
                warn(node, "for-loop target unpacking is unverified")
            if isinstance(it, ast.Call) and isinstance(it.func, ast.Name) \
                    and it.func.id not in ("range",):
                warn(node, "for over %s(...) is unverified (range/list only)"
                     % it.func.id)
        elif isinstance(node, ast.FunctionDef):
            a = node.args
            if a.defaults or a.kw_defaults:
                warn(node, "default argument values in %s() are unverified"
                     % node.name)
            if a.vararg or a.kwarg or a.kwonlyargs or a.posonlyargs:
                warn(node, "*args/**kwargs/keyword-only args in %s() are "
                     "unverified" % node.name)
            if node.decorator_list:
                err(node, "decorators are not supported")
        elif isinstance(node, ast.Call):
            if node.keywords:
                warn(node, "keyword arguments in calls are unverified")
        elif isinstance(node, ast.Attribute):
            base = node.value
            if isinstance(base, ast.Name) and base.id == "math":
                if node.attr not in MATH_ATTRS and node.attr not in VM_BUILTINS:
                    err(node, "math.%s is not a VM builtin" % node.attr)
            elif node.attr not in KNOWN_METHODS:
                warn(node, ".%s: only d.get(k, default) is listed" % node.attr)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            if node.id not in allowed_names:
                err(node, "%s is not defined and not a VM builtin" % node.id)
        elif isinstance(node, (ast.List, ast.Dict)):
            n = len(node.elts) if isinstance(node, ast.List) else \
                len(node.keys)
            if n > MAX_COLLECTION:
                err(node, "literal with %d items (max %d)"
                    % (n, MAX_COLLECTION))
        elif isinstance(node, ast.Set):
            err(node, "set literal: sets are not a VM type")
        elif isinstance(node, ast.Constant) and isinstance(node.value, bytes):
            err(node, "bytes are not a VM type")

    # The flight VM's lexer rejects string literals that span lines (live:
    # "script compile error: line 70: unterminated string literal" on a
    # multi-line docstring). Single-line triple-quoted strings are fine.
    import io, tokenize
    try:
        for tok in tokenize.generate_tokens(io.StringIO(source).readline):
            if tok.type == tokenize.STRING and tok.end[0] != tok.start[0]:
                errs.append("line %d: multi-line string literal (the VM lexer "
                            "rejects it; use # comments)" % tok.start[0])
    except (tokenize.TokenError, IndentationError):
        pass

    errs.sort(key=lambda s: int(s.split()[1].rstrip(":")) if
              s.startswith("line") else 0)
    warns.sort(key=lambda s: int(s.split()[1].rstrip(":")))
    return errs, warns


def main(argv):
    strict = "--strict" in argv
    args = [a for a in argv if a != "--strict"]
    if not args:
        print(__doc__)
        return 2
    path = args[0]
    entry = args[1] if len(args) > 1 else "step"
    with open(path) as fh:
        errs, warns = lint(fh.read(), entry, path)
    for e in errs:
        print("VM LINT ERROR:  ", e)
    for w in warns:
        print("VM LINT WARNING:", w)
    if errs or (strict and warns):
        return 1
    print("OK: %s passes the VM checks (%d warning%s)"
          % (path, len(warns), "" if len(warns) == 1 else "s"))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
