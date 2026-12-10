"""Extract the backend control calls reachable during Relax session teardown."""

from __future__ import annotations

import ast
from pathlib import Path

from projections import request, result  # ty: ignore[missing-module-member]  # SDK supplied by the CLI.

SERVICE = "relax/agentic/session/service.py"
RUNTIME = "relax/agentic/pipeline/runtime.py"
METHOD = (ast.FunctionDef, ast.AsyncFunctionDef)
root = Path(request.root)
entities = {}
relationships = {}


def evidence(file):
    return [{"kind": "source", "source": file}]


def add_node(key, label, kind, file, **data):
    entities[key] = {"label": label, "kind": kind, "data": data, "evidence": evidence(file)}


def add_edge(source, target, kind, file):
    relationships[f"{source}->{target}"] = {
        "from": source,
        "to": target,
        "kind": kind,
        "evidence": evidence(file),
    }


def methods_of_class(file, name):
    module = ast.parse((root / file).read_text(encoding="utf-8"))
    cls = next(node for node in module.body if isinstance(node, ast.ClassDef) and node.name == name)
    return {node.name: node for node in cls.body if isinstance(node, METHOD)}


def backend_entries(method):
    for node in ast.walk(method):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if ast.unparse(node.func.value) == "self._generation_backend":
                yield node.func.attr


def http_endpoint(call):
    verb = ast.unparse(call.func)
    if verb not in {"get", "post"} or not call.args:
        return None
    url = call.args[0]
    if not isinstance(url, ast.JoinedStr) or len(url.values) != 2:
        return None
    host, path = url.values
    if not isinstance(host, ast.FormattedValue) or not isinstance(path, ast.Constant):
        return None
    hosts = {"self._router_url": "Router", "url": "Worker"}
    recipient = hosts.get(ast.unparse(host.value))
    if recipient:
        return recipient, verb.upper(), path.value
    return None


def reachable_calls(entry, methods):
    pending = [entry]
    visited = set()
    while pending:
        name = pending.pop()
        if name in visited:
            continue
        visited.add(name)
        for node in ast.walk(methods[name]):
            if not isinstance(node, ast.Call):
                continue
            yield node
            func = node.func
            if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
                if func.value.id == "self" and func.attr in methods:
                    pending.append(func.attr)


service_tree = ast.parse((root / SERVICE).read_text(encoding="utf-8"))
cleanup = next(
    node for node in ast.walk(service_tree) if isinstance(node, METHOD) and node.name == "_cleanup_session_once"
)
methods = methods_of_class(RUNTIME, "SGLangBackendAdapter")
add_node("session", "Session cleanup", "caller", SERVICE, method=cleanup.name)
entries = sorted(set(backend_entries(cleanup)))
for name in entries:
    if name not in methods:
        raise ValueError(f"Could not resolve SGLangBackendAdapter.{name}")
    add_node("adapter", "SGLangBackendAdapter", "adapter", RUNTIME, methods=entries)
    add_edge("session", "adapter", "calls", SERVICE)
    for call in reachable_calls(name, methods):
        endpoint = http_endpoint(call)
        if not endpoint:
            continue
        host, verb, path = endpoint
        endpoint_id = f"{host}:{verb}:{path}"
        add_node(endpoint_id, path, f"{host} · {verb}", RUNTIME)
        add_edge("adapter", endpoint_id, "requests", RUNTIME)

result(entities=entities, relationships=relationships)
