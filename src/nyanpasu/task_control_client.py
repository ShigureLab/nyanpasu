from __future__ import annotations

import json
import os
import socket
import sys
from pathlib import Path
from typing import Any

CONTROL_FILE_ENV = "NYANPASU_CONTROL_FILE"


def command() -> list[str]:
    return [str(Path(sys.executable).resolve()), "-I", "-S", str(Path(__file__).resolve())]


def call_control(control: Path, request: dict[str, Any]) -> Any:
    capability = json.loads(control.read_text())
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(60)
        client.connect(capability["socket"])
        client.sendall(json.dumps({**request, "token": capability["token"]}).encode() + b"\n")
        client.settimeout(capability["timeouts"].get(request.get("action"), 60))
        with client.makefile("rb") as reader:
            response = json.loads(reader.readline())
    if not response["ok"]:
        raise ValueError(response["error"])
    return response["result"]


def main() -> None:
    try:
        control = os.environ.get(CONTROL_FILE_ENV)
        if not control:
            raise ValueError("No active task control")
        source = sys.argv[1]
        raw = sys.stdin.read() if source == "-" else Path(source).read_text()
        print(json.dumps(call_control(Path(control), json.loads(raw)), ensure_ascii=False))
    except (ValueError, OSError) as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
