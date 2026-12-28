"""A minimal ACP peer for the service subprocess and native history tests."""

from __future__ import annotations

import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path


def send(**message):
    print(json.dumps({"jsonrpc": "2.0", **message}), flush=True)


def receive():
    message = json.loads(input())
    assert message["jsonrpc"] == "2.0"
    return message


def request(method, result):
    message = receive()
    assert message["method"] == method
    send(id=message["id"], result=result)
    return message["params"]


def main():
    session, *args = sys.argv[1:]
    control = os.environ["NYANPASU_CONTROL_FILE"]
    assert Path(control).is_file()
    assert os.environ["GEMINI_API_KEY"] == "provided" and "NYANPASU__SERVER__TOKEN" not in os.environ
    log = Path.home() / ".gemini/antigravity-cli/brain" / session / ".system_generated/logs/transcript_full.jsonl"
    log.parent.mkdir(parents=True, exist_ok=True)
    assert request("initialize", {"protocolVersion": 1})["protocolVersion"] == 1
    if log.exists():
        assert args == ["--sandbox", "acp"]
        params = request("session/resume", {"sessionId": session})
        assert params["sessionId"] == session
    else:
        assert args[:3] == ["--sandbox", "acp", "--add-dir"] and args[4] == "--agent"
        agent = Path(args[3]) / ".agents/agents" / args[5] / "agent.md"
        instructions = agent.read_text()
        assert instructions.startswith(f"---\nname: {args[5]}\n")
        header, _, body = instructions.partition("\n---\n")
        assert "tools: [read_file, edit_file, write_file, run_command, manage_task, search_web]" in header.splitlines()
        assert body.count("Nyanpasu task control") == 1
        assert "role 0" in body and control not in instructions
        params = request("session/new", {"sessionId": session})
    assert params["cwd"] == str(Path.cwd()) and params["mcpServers"] == []
    for key, value in (("model", "local"), ("thought_level", "high")):
        assert request("session/set_config_option", {}) == {"sessionId": session, "configId": key, "value": value}

    prompt = receive()
    assert prompt["method"] == "session/prompt" and prompt["params"]["sessionId"] == session
    text = prompt["params"]["prompt"][0]["text"]
    assert "Nyanpasu task control" not in text and "role " not in text and control not in text
    send(id=1, method="session/request_permission", params={"sessionId": session})
    assert receive()["result"]["outcome"]["outcome"] == "cancelled"

    index = len(log.read_bytes().splitlines()) if log.exists() else 0
    with log.open("a") as stream:
        for step in [
            {
                "type": "USER_INPUT",
                "step_index": index,
                "content": f"<USER_REQUEST>\n{text}\n</USER_REQUEST>\n<ADDITIONAL_METADATA>",
            },
            {
                "type": "PLANNER_RESPONSE",
                "step_index": index + 1,
                "content": "done",
                "model": "gemini-4-neon-high",
                "input_tokens": 40,
                "cache_read_tokens": 5,
                "output_tokens": 3,
            },
        ]:
            stream.write(json.dumps({**step, "created_at": datetime.now(UTC).isoformat(), "status": "DONE"}) + "\n")
    for identity, chunk in [("progress", "checking"), ("final", "do"), ("final", "ne")]:
        update = {
            "sessionUpdate": "agent_message_chunk",
            "messageId": identity,
            "content": {"type": "text", "text": chunk},
        }
        send(method="session/update", params={"sessionId": session, "update": update})
    send(id=prompt["id"], result={"stopReason": "end_turn"})
    assert not sys.stdin.read()


if __name__ == "__main__":
    main()
