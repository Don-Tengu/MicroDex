import asyncio
import sys

import pytest
from microdex import constants
from microdex.client import ScriptedModelClient
from microdex.runtime.thread_manager import ThreadManager
from microdex.sandboxing.seatbelt import SandboxUnavailable
from microdex.schemas import ModelOutcome, ToolCall

pytestmark = pytest.mark.core

ADD_PATCH = """*** Begin Patch
*** Add File: created.txt
+hello
*** End Patch
"""

UPDATE_PATCH = """*** Begin Patch
*** Update File: hello.py
@@
-print("bad")
+print("good")
*** End Patch
"""

DELETE_PATCH = """*** Begin Patch
*** Delete File: created.txt
*** End Patch
"""


def test_session_requires_a_supported_sandbox(tmp_path):
    if sys.platform == "darwin":
        pytest.skip("checks unsupported platforms")
    manager = ThreadManager(ScriptedModelClient([]))
    with pytest.raises(SandboxUnavailable):
        asyncio.run(manager.create_thread(tmp_path))


@pytest.fixture
def execute_tool(tmp_path):
    if sys.platform != "darwin":
        pytest.skip("requires Seatbelt")

    async def run(name, arguments):
        call = ToolCall(id="call-1", name=name, arguments=arguments)
        client = ScriptedModelClient([ModelOutcome(tool_calls=[call]), ModelOutcome(text="done")])
        manager = ThreadManager(client)
        thread = await manager.create_thread(tmp_path)
        try:
            await thread.start_turn("use the tool")
            while True:
                event = await asyncio.wait_for(thread.next_event(), timeout=15)
                if event["kind"] == "tool_end":
                    assert event["tool_call_id"] == call.id
                    return {"ok": event["ok"], "output": event["text"]}
                assert event["kind"] not in {"error", "turn_completed"}, event
        finally:
            await manager.shutdown_all()

    return lambda name, arguments: asyncio.run(run(name, arguments))


def test_read_file_returns_the_text(tmp_path, execute_tool):
    (tmp_path / "a.txt").write_text("hello\n", encoding="utf-8")
    result = execute_tool("read_file", {"path": "a.txt"})
    assert result == {"ok": True, "output": "hello\n"}


def test_missing_file_is_a_tool_error(tmp_path, execute_tool):
    result = execute_tool("read_file", {"path": "missing.txt"})
    assert result["ok"] is False
    assert "missing.txt" in result["output"]


def test_invalid_arguments_are_a_tool_error(tmp_path, execute_tool):
    result = execute_tool("read_file", {})
    assert result["ok"] is False


def test_unknown_tool_is_a_tool_error(tmp_path, execute_tool):
    result = execute_tool("web_search", {})
    assert result["ok"] is False


def test_rg_finds_a_line_and_treats_no_match_as_success(tmp_path, execute_tool):
    (tmp_path / "notes.txt").write_text("microdex-needle\n", encoding="utf-8")
    found = execute_tool("rg", {"pattern": "microdex-needle"})
    assert found["ok"] is True
    assert "notes.txt" in found["output"]
    assert "microdex-needle" in found["output"]
    missing = execute_tool("rg", {"pattern": "nowhere-token"})
    assert missing["ok"] is True
    assert "nowhere-token" not in missing["output"]


def test_apply_patch_add_update_and_delete(tmp_path, execute_tool):
    added = execute_tool("apply_patch", {"patch": ADD_PATCH})
    assert added["ok"] is True
    assert (tmp_path / "created.txt").read_text(encoding="utf-8") == "hello\n"

    (tmp_path / "hello.py").write_text('print("bad")\n', encoding="utf-8")
    updated = execute_tool("apply_patch", {"patch": UPDATE_PATCH})
    assert updated["ok"] is True
    assert (tmp_path / "hello.py").read_text(encoding="utf-8") == 'print("good")\n'

    removed = execute_tool("apply_patch", {"patch": DELETE_PATCH})
    assert removed["ok"] is True
    assert not (tmp_path / "created.txt").exists()


def test_apply_patch_mismatch_does_not_write(tmp_path, execute_tool):
    target = tmp_path / "hello.py"
    target.write_text('print("other")\n', encoding="utf-8")
    result = execute_tool("apply_patch", {"patch": UPDATE_PATCH})
    assert result["ok"] is False
    assert target.read_text(encoding="utf-8") == 'print("other")\n'


def test_exec_command_runs_in_cwd_and_keeps_stderr(tmp_path, execute_tool):
    result = execute_tool("exec_command", {"cmd": "printf out; printf err >&2"})
    assert result == {"ok": True, "output": "outerr"}


def test_exec_command_nonzero_is_a_tool_error(tmp_path, execute_tool):
    result = execute_tool("exec_command", {"cmd": "exit 3"})
    assert result["ok"] is False


def test_exec_command_uses_the_timeout_constant(tmp_path, execute_tool, monkeypatch):
    monkeypatch.setattr(constants, "EXEC_TIMEOUT_SECONDS", 0.2)
    result = execute_tool("exec_command", {"cmd": "sleep 5"})
    assert result["ok"] is False
    assert "timeout" in result["output"].lower()


def test_exec_command_uses_the_output_cap(tmp_path, execute_tool, monkeypatch):
    monkeypatch.setattr(constants, "EXEC_OUTPUT_CAP_BYTES", 4)
    result = execute_tool("exec_command", {"cmd": "printf abcdefghij"})
    assert result == {"ok": True, "output": "abcd" + constants.TRUNCATION_MARKER}
