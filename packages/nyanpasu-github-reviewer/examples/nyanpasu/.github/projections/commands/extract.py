"""Extract visible commands on Nyanpasu's top-level Typer app without importing it."""

from __future__ import annotations

import ast
import tomllib
from pathlib import Path

from projections import request, result  # ty: ignore[missing-module-member]  # SDK supplied by the CLI.

SOURCE = "src/nyanpasu/__main__.py"


def commands(root):
    manifest = root / "pyproject.toml"
    if not manifest.exists():
        return {}
    scripts = tomllib.loads(manifest.read_text()).get("project", {}).get("scripts", {})
    executables = [name for name, target in scripts.items() if target == "nyanpasu.__main__:app"]
    if not executables:
        return {}
    entities = {}
    for fn in ast.parse((root / SOURCE).read_text()).body:
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for call in fn.decorator_list:
            if not isinstance(call, ast.Call) or ast.unparse(call.func) != "app.command":
                continue
            options = {kw.arg: kw.value for kw in call.keywords}
            if None in options:
                raise ValueError(f"Cannot resolve dynamic command registration at {SOURCE}:{call.lineno}")
            if "hidden" in options and ast.literal_eval(options["hidden"]):
                continue
            explicit = call.args[0] if call.args else options.get("name")
            name = (ast.literal_eval(explicit) if explicit else None) or fn.name.lower().replace("_", "-")
            for executable in executables:
                label = f"{executable} {name}"
                entities[label] = {
                    "kind": "command",
                    "label": label,
                    "evidence": [{"kind": "source", "source": SOURCE, "location": {"line": call.lineno}}],
                }
    return entities


if __name__ == "__main__":
    result(entities=commands(Path(request.root)), relationships={})
