"""Read literal Relax registration sites without importing the examined checkout."""

from __future__ import annotations

import ast
import sys
from pathlib import Path

from projections import request, result  # ty: ignore[missing-module-member]  # SDK supplied by the CLI.


def value(node):
    try:
        return ast.literal_eval(node)
    except (ValueError, TypeError):
        # Retain the declared expression without evaluating it.
        return {"expression": ast.unparse(node)}


def keywords(call, fields):
    return {
        kw.arg: ast.unparse(kw.value) if kw.arg in {"type", "dtype"} else value(kw.value)
        for kw in call.keywords
        if kw.arg in fields
    }


def cli(module):
    """Resolve static parser.add_argument, reset_arg, and local named flag wrappers."""
    fields = {"action", "choices", "default", "required", "type"}
    # Local helper(parser, name) -> reset_arg(parser, name, ...).
    wrappers = {}
    for fn in module.body:
        if isinstance(fn, ast.FunctionDef) and len(fn.args.args) >= 2:
            flag = fn.args.args[1].arg
            for call in ast.walk(fn):
                if not isinstance(call, ast.Call):
                    continue
                registrar = ast.unparse(call.func)
                if registrar not in {"parser.add_argument", "reset_arg"}:
                    continue
                args = call.args if registrar == "parser.add_argument" else call.args[1:]
                if args and isinstance(args[0], ast.Name) and args[0].id == flag:
                    wrappers[fn.name] = keywords(call, fields)

    declarations = {}
    for call in sorted((n for n in ast.walk(module) if isinstance(n, ast.Call)), key=lambda n: n.lineno):
        name = ast.unparse(call.func)
        if name == "parser.add_argument":
            args = call.args
        elif name == "reset_arg" or name in wrappers:
            args = call.args[1:2]
        else:
            continue
        flags = [
            a.value
            for a in args
            if isinstance(a, ast.Constant) and isinstance(a.value, str) and a.value.startswith("-")
        ]
        if not flags:
            continue
        primary = next((flag for flag in flags if flag.startswith("--")), flags[0])
        data = {**wrappers.get(name, {}), **keywords(call, fields)}
        if name == "reset_arg" and primary in declarations:
            # Relax's helper only overrides the default on an already registered action.
            data = declarations[primary][0] | {k: v for k, v in data.items() if k == "default"}
        if aliases := sorted(set(flags) - {primary}):
            data["aliases"] = aliases
        declarations[primary] = data, call.lineno
    return declarations


def env(module):
    registry = next(node for node in module.body if isinstance(node, ast.ClassDef) and node.name == "Envs")
    descriptor = next(node for node in module.body if isinstance(node, ast.ClassDef) and node.name == "EnvProperty")
    init = next(node for node in descriptor.body if isinstance(node, ast.FunctionDef) and node.name == "__init__")
    defaults = {
        arg.arg: value(v) for arg, v in zip(reversed(init.args.args), reversed(init.args.defaults), strict=False)
    }
    defaults.update(
        {arg.arg: value(v) for arg, v in zip(init.args.kwonlyargs, init.args.kw_defaults, strict=True) if v}
    )
    declarations = {}
    for node in registry.body:
        if not isinstance(node, (ast.Assign, ast.AnnAssign)):
            continue
        call = node.value
        if not isinstance(call, ast.Call) or ast.unparse(call.func) != "EnvProperty":
            continue
        args = dict(zip(("env", "dtype", "default"), (value(arg) for arg in call.args), strict=False))
        if len(call.args) >= 2:
            args["dtype"] = ast.unparse(call.args[1])
        args.update(keywords(call, {"env", "dtype", "default", "propagate"}))
        record = defaults | args
        declarations[record["env"]] = (
            {
                "type": record["dtype"],
                "default": record["default"],
                "propagate": record["propagate"],
            },
            call.lineno,
        )
    return declarations


if __name__ == "__main__":
    kind = sys.argv[1]
    source = {"cli": "relax/utils/arguments.py", "env": "relax/utils/env.py"}[kind]
    file = Path(request.root) / source
    records = (cli if kind == "cli" else env)(ast.parse(file.read_text())) if file.exists() else {}
    result(
        entities={
            key: {
                "kind": kind,
                "label": key,
                "data": data,
                "evidence": [{"kind": "source", "source": source, "location": {"line": line}}],
            }
            for key, (data, line) in records.items()
        },
        relationships={},
    )
