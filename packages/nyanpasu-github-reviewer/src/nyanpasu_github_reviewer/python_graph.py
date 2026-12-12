"""File-only Projections extractor for dependencies within Python source trees."""

from __future__ import annotations

import ast
from fnmatch import fnmatchcase
from importlib.util import resolve_name
from pathlib import Path


def _modules(files, roots, paths):
    roots = sorted(map(Path, roots), key=lambda root: len(root.parts), reverse=True)
    modules = {}
    for file in files:
        if not file.endswith(".py") or not any(fnmatchcase(file, pattern) for pattern in paths):
            continue
        path = Path(file)
        root = next((root for root in roots if path.is_relative_to(root)), None)
        if root is None:
            continue
        parts = path.relative_to(root).with_suffix("").parts
        if parts[-1] == "__init__":
            parts = parts[:-1]
        if not parts or not all(part.isidentifier() for part in parts):
            continue
        module = ".".join(parts)
        if module in modules:
            raise ValueError(f"duplicate Python module {module}: {modules[module]} and {file}")
        modules[module] = file
    return modules


def _imports(node, package):
    """Yield local name, fully qualified binding and the imported module candidate."""
    if isinstance(node, ast.Import):
        for alias in node.names:
            first = alias.name.split(".")[0]
            yield alias.asname or first, alias.name if alias.asname else first, alias.name
    else:
        target = node.module or ""
        if node.level:
            if node.level > len(package.split(".")) or not package:
                return
            target = resolve_name("." * node.level + target, package)
        for alias in node.names:
            yield alias.asname or alias.name, f"{target}.{alias.name}", target


def _qualified(node, bindings):
    attributes = []
    while isinstance(node, ast.Attribute):
        attributes.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name) and (target := bindings.get(node.id)):
        return ".".join([target, *reversed(attributes)])
    return None


class _ImportVisitor(ast.NodeVisitor):
    def __init__(self, package):
        self.package = package
        self.imports = []

    def visit_If(self, node):
        test = node.test
        if (isinstance(test, ast.Name) and test.id == "TYPE_CHECKING") or (
            isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"
        ):
            for statement in node.orelse:
                self.visit(statement)
            return
        self.generic_visit(node)

    def visit_Import(self, node):
        for _, target, module in _imports(node, self.package):
            candidate = module if isinstance(node, ast.Import) else target
            self.imports.append((candidate, module, node.lineno))

    visit_ImportFrom = visit_Import


class _Scope(_ImportVisitor):
    """Collect one lexical scope before resolving uses, including local shadowing."""

    def __init__(self, package):
        super().__init__(package)
        self.bindings = {}
        self.calls = []
        self.children = []

    def visit_Import(self, node):
        for name, target, _ in _imports(node, self.package):
            if self.bindings.setdefault(name, target) != target:
                self.bindings[name] = None

    visit_ImportFrom = visit_Import

    def visit_Name(self, node):
        if isinstance(node.ctx, (ast.Store, ast.Del)):
            self.bindings[node.id] = None

    def visit_ExceptHandler(self, node):
        if node.name:
            self.bindings[node.name] = None
        self.generic_visit(node)

    def visit_FunctionDef(self, node):
        self.bindings[node.name] = None
        self.children.append(node)

    visit_AsyncFunctionDef = visit_FunctionDef
    visit_ClassDef = visit_FunctionDef

    def visit_Call(self, node):
        self.calls.append(node)
        self.generic_visit(node)

    # These expressions introduce their own bindings. Omit ambiguous call sites.
    def visit_Lambda(self, node):
        pass

    visit_ListComp = visit_Lambda
    visit_SetComp = visit_Lambda
    visit_DictComp = visit_Lambda
    visit_GeneratorExp = visit_Lambda


def _references(node, caller, package, outer, symbols, calls):
    scope = _Scope(package)
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        for arg in ast.iter_child_nodes(node.args):
            if isinstance(arg, ast.arg):
                scope.bindings[arg.arg] = None
    for statement in node.body:
        scope.visit(statement)
    bindings = outer | scope.bindings
    for call in scope.calls:
        if target := _qualified(call.func, bindings):
            calls.append((caller, target, "calls", call.lineno))
    for child in scope.children:
        name = f"{caller}.{child.name}"
        symbols[name] = child
        if isinstance(child, ast.ClassDef):
            for base in child.bases:
                expr = base.value if isinstance(base, ast.Subscript) else base
                if target := _qualified(expr, bindings):
                    calls.append((name, target, "inherits", base.lineno))
        # A method closes over the surrounding function or module, never the class namespace.
        inherited = outer if isinstance(node, ast.ClassDef) else bindings
        _references(child, name, package, inherited, symbols, calls)


def _evidence(file, line=None):
    source = {"kind": "source", "source": file}
    if line is not None:
        source["location"] = {"line": line}
    return [source]


def _package(module, file):
    return module if file.endswith("/__init__.py") else module.rpartition(".")[0]


def extract(root, files, *, paths, roots, ignore, graph):
    all_modules = _modules(files, roots, paths)
    modules = {name: path for name, path in all_modules.items() if not any(fnmatchcase(name, pat) for pat in ignore)}
    entities = {}
    edges = {}
    definitions = {}
    references = []
    for module, file in modules.items():
        path = root / file
        if path.is_symlink():
            raise ValueError(f"Python source is a symlink: {file}")
        tree = ast.parse(path.read_bytes(), filename=file)
        package = _package(module, file)
        entities[module] = {
            "kind": module.rpartition(".")[0] or "module",
            "label": module.split(".")[-1],
            "evidence": _evidence(file),
        }
        if graph == "python-imports":
            scope = _ImportVisitor(package)
            scope.visit(tree)
            for candidate, imported, line in scope.imports:
                target = candidate if candidate in all_modules else imported
                if target not in modules or target == module:
                    continue
                if package and package == _package(target, modules[target]):
                    continue
                edges.setdefault((module, target, "imports"), (file, line))
        else:
            symbols, calls = {}, []
            _references(tree, module, package, {}, symbols, calls)
            for name, node in symbols.items():
                # The animated graph truncates long labels. Keep the method name on its own line.
                parent, _, label = name.rpartition(".")
                entities[name] = {
                    "kind": ".".join(parent.split(".")[-2:]),
                    "label": label,
                    "evidence": _evidence(file, node.lineno),
                }
                if node in tree.body:
                    definitions[name] = (module, "inherits" if isinstance(node, ast.ClassDef) else "calls")
            references.extend((module, *call) for call in calls)

    for module, caller, target, kind, line in references:
        if target not in definitions:
            continue
        owner, target_kind = definitions[target]
        if owner == module or kind != target_kind:
            continue
        edges.setdefault((caller, target, kind), (modules[module], line))

    return entities, {
        f"{kind}:{source}->{target}": {"from": source, "to": target, "kind": kind, "evidence": _evidence(file, line)}
        for (source, target, kind), (file, line) in edges.items()
    }


if __name__ == "__main__":
    from projections import request, result  # ty: ignore[import-not-found]

    entities, relationships = extract(Path(request.root), request.files(), **request.inputs)
    result(entities=entities, relationships=relationships)
