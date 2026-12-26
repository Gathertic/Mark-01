"""Gemini Live voice-first: declarations, dispatch, power, greeting."""
import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from jarvis.core.events import Event, EventKind  # noqa: E402
from jarvis.server import live  # noqa: E402


class FakeTool:
    def __init__(self, name, description="d", parameters=None):
        self.name = name
        self.description = description
        self.parameters = parameters or {
            "type": "object",
            "properties": {
                "path": {"type": "string", "default": ".",
                         "description": "folder"},
                "count": {"type": "integer"},
                "mode": {"type": "string", "enum": ["a", "b"]},
                "items": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["path"],
            "additionalProperties": False,
        }


class FakeRegistry:
    def all_tools(self):
        return [FakeTool("list_dir"), FakeTool("write_file")]


def fake_cfg():
    return SimpleNamespace(
        voice=SimpleNamespace(live_model="gemini-live-1",
                              live_voice="Charon", auto_start=True),
        A=SimpleNamespace(persona="You are JARVIS."),
        model=SimpleNamespace(api_key=""),
    )


def test_sanitize_schema():
    out = live.sanitize_schema(FakeTool("x").parameters)
    assert out["type"] == "OBJECT"
    assert out["properties"]["path"]["type"] == "STRING"
    assert "default" not in out["properties"]["path"]
    assert "additionalProperties" not in out
    assert out["properties"]["items"]["items"]["type"] == "STRING"
    assert out["required"] == ["path"]


def test_declarations_include_system_power_and_tools():
    decls = live.function_declarations(FakeRegistry())
    names = [d["name"] for d in decls]
    assert names == ["system_power", "list_dir", "write_file"]
    assert decls[0]["parameters"]["properties"]["action"]["enum"] == [
        "off", "mic_off"]


def test_setup_has_tools_and_voice_first_persona():
    setup = live.build_setup(fake_cfg(), FakeRegistry())["setup"]
    decls = setup["tools"][0]["functionDeclarations"]
    assert len(decls) == 3
    persona = setup["systemInstruction"]["parts"][0]["text"]
    assert "NEVER ask him to type" in persona
    assert "command bar" in persona  # only in the never-say-it sense


def test_parse_tool_call():
    raw = json.dumps({"toolCall": {"functionCalls": [
        {"id": "1", "name": "list_dir", "args": {"path": "."}}]}})
    evs = live.parse_server_message(raw)
    assert evs[0]["type"] == "live_tool_call"
    assert evs[0]["calls"][0]["name"] == "list_dir"


def test_greeting_message():
    msg = live.greeting_message()
    assert msg["clientContent"]["turnComplete"] is True


class FakeOrchestrator:
    def __init__(self):
        self.calls = []

    async def _gen(self, name, args, call_id):
        self.calls.append((name, args, call_id))
        yield Event(EventKind.TOOL_PROPOSED, text="list_dir(path=.)",
                    payload={"tool": name, "permission": "safe",
                             "args": args})
        yield Event(EventKind.TOOL_RESULT, text="3 files",
                    payload={"tool": name, "ok": True, "duration_s": 0.1})

    def invoke_tool_events(self, name, args, call_id=None):
        return self._gen(name, args, call_id)


def test_dispatch_executes_tool_and_forwards_events():
    sent = []

    async def send(msg):
        sent.append(msg)

    orch = FakeOrchestrator()
    resp = asyncio.run(live.execute_live_tool_call(
        {"id": "fc1", "name": "list_dir", "args": {"path": "."}},
        orch, send, {}))
    assert orch.calls == [("list_dir", {"path": "."}, "fc1")]
    assert resp == {"id": "fc1", "name": "list_dir",
                    "response": {"result": "3 files", "ok": True}}
    assert [m["type"] for m in sent] == ["tool_proposed", "tool_result"]
    # toolResponse envelope shape per Live API docs
    env = live.tool_response_message([resp])
    assert env["toolResponse"]["functionResponses"][0]["id"] == "fc1"


def test_dispatch_system_power_off():
    sent = []

    async def send(msg):
        sent.append(msg)

    resp = asyncio.run(live.execute_live_tool_call(
        {"id": "fc2", "name": "system_power", "args": {"action": "off"}},
        FakeOrchestrator(), send, {}))
    assert sent == [{"type": "live_power", "action": "off"}]
    assert resp["response"]["ok"] is True
