"""UI 配置跨线程生效、连接隔离，以及线程池复用后的上下文恢复。"""

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from threading import Barrier

import pytest
from fake_llm import FakeLLM, tool_call

from zzhclaw.agent import Agent
from zzhclaw.coding.session import SessionManager
from zzhclaw.coding.tools import (
    WorkspaceContext,
    get_cwd,
    get_sandbox,
    set_cwd,
    set_sandbox,
    use_workspace,
)


def test_nested_workspace_binding_restores_context_after_error(tmp_path):
    original = get_cwd(), get_sandbox()
    outer = WorkspaceContext(str(tmp_path), False)
    inner = WorkspaceContext(str(tmp_path / "inner"))
    with use_workspace(outer):
        with pytest.raises(RuntimeError, match="failed"):
            with use_workspace(inner):
                assert (get_cwd(), get_sandbox()) == (inner.cwd, True)
                raise RuntimeError("failed")
        assert (get_cwd(), get_sandbox()) == (outer.cwd, False)
    assert (get_cwd(), get_sandbox()) == original


def test_unbound_tools_do_not_share_mutable_defaults_with_to_thread(tmp_path):
    original = get_cwd(), get_sandbox()

    def worker():
        set_cwd(str(tmp_path))
        set_sandbox(False)
        return get_cwd(), get_sandbox()

    async def check():
        assert await asyncio.to_thread(worker) == (str(tmp_path), False)
        assert (get_cwd(), get_sandbox()) == original

    asyncio.run(check())


@pytest.mark.parametrize("sandbox", [True, False])
def test_agent_uses_own_workspace_and_restores_reused_worker(
    tmp_path, session_manager, sandbox
):
    project = tmp_path / "project"
    project.mkdir()
    (project / "marker.txt").write_text("agent project")
    outside = tmp_path / "outside.txt"
    llm = FakeLLM([
        tool_call("read_file", '{"path":"marker.txt"}'),
        tool_call("write_file", json.dumps({"path": str(outside), "content": "data"})),
        "done",
    ])
    agent = Agent(llm, session_manager, auto_title=False)
    with use_workspace(agent.workspace):
        set_cwd(str(project))
        set_sandbox(sandbox)

    with ThreadPoolExecutor(max_workers=1) as pool:
        pool.submit(set_cwd, str(tmp_path)).result()
        pool.submit(set_sandbox, not sandbox).result()
        assert pool.submit(agent.run, "read and write").result(timeout=5) == "done"
        assert pool.submit(lambda: (get_cwd(), get_sandbox())).result() == (
            str(tmp_path), not sandbox
        )

    results = [m.content for m in session_manager.current_session.current_branch.messages
               if m.role == "tool"]
    assert results[0] == "agent project"
    assert outside.exists() is (not sandbox)
    if sandbox:
        assert "写入被沙箱拒绝" in results[1]
    else:
        assert outside.read_text() == "data"


def test_agent_failure_restores_worker_workspace(tmp_path, session_manager):
    agent = Agent(FakeLLM([]), session_manager, auto_title=False)
    agent.workspace.cwd = str(tmp_path / "agent")
    with ThreadPoolExecutor(max_workers=1) as pool:
        pool.submit(set_cwd, str(tmp_path)).result()
        pool.submit(set_sandbox, False).result()
        with pytest.raises(RuntimeError):
            pool.submit(agent.run, "fail").result(timeout=5)
        assert pool.submit(lambda: (get_cwd(), get_sandbox())).result() == (
            str(tmp_path), False
        )


def test_web_connections_keep_workspace_and_sandbox_isolated(tmp_path, monkeypatch):
    import zzhclaw.web.server as server

    barrier = Barrier(2)
    projects = [tmp_path / "a", tmp_path / "b"]
    for project in projects:
        project.mkdir()
        (project / "marker.txt").write_text(project.name)

    class ConcurrentLLM(FakeLLM):
        def __init__(self):
            super().__init__([
                tool_call("read_file", '{"path":"marker.txt"}'),
                tool_call("write_file", '{"path":"result.txt","content":"local"}'),
                tool_call("write_file", '{"path":"../outside.txt","content":"allowed"}'),
                "done",
            ])
            self.first_request = True

        def chat_stream(self, messages, tools=None):
            if self.first_request:
                self.first_request = False
                barrier.wait(timeout=5)
            yield from super().chat_stream(messages, tools=tools)

    monkeypatch.setattr(server, "LLMClient", ConcurrentLLM)
    monkeypatch.setattr(server, "SessionManager", lambda: SessionManager(str(tmp_path / "sessions")))
    monkeypatch.setattr(server, "Agent", lambda llm, sm: Agent(
        llm, sm, permission_mode="auto", auto_title=False
    ))

    app = server.create_app()

    @asynccontextmanager
    async def connect():
        incoming, outgoing = asyncio.Queue(), asyncio.Queue()
        scope = {
            "type": "websocket", "path": "/ws", "headers": [],
            "query_string": b"", "scheme": "ws", "root_path": "",
            "server": ("testserver", 80), "client": ("testclient", 50000),
            "subprotocols": [],
        }

        async def send(message):
            await incoming.put({"type": "websocket.receive", "text": json.dumps(message)})

        async def receive():
            event = await asyncio.wait_for(outgoing.get(), timeout=5)
            assert event["type"] == "websocket.send", event
            return json.loads(event["text"])

        task = asyncio.create_task(app(scope, incoming.get, outgoing.put))
        await incoming.put({"type": "websocket.connect"})
        try:
            assert (await asyncio.wait_for(outgoing.get(), timeout=5))["type"] == "websocket.accept"
            yield send, receive
        finally:
            await incoming.put({"type": "websocket.disconnect", "code": 1000})
            await asyncio.wait_for(task, timeout=5)

    async def finish(receive):
        results = []
        finished = False
        while not finished or len(results) < 3:
            event = await receive()
            assert event["type"] != "error", event
            if event["type"] == "tool_result":
                results.append(event["result"])
            if event["type"] == "assistant_message":
                finished = True
        return results

    async def check():
        async with connect() as a, connect() as b:
            for (send, receive), project, sandbox in zip((a, b), projects, ("off", "on")):
                assert (await receive())["type"] == "permission_mode"
                await send({"type": "chat", "message": f"/cd {project}"})
                assert (await receive())["content"] == str(project)
                await send({"type": "chat", "message": f"/sandbox {sandbox}"})
                assert (await receive())["type"] == "system_message"
            for (send, receive), project, state in zip((a, b), projects, ("关闭", "开启")):
                await send({"type": "chat", "message": "/cd"})
                assert str(project) in (await receive())["content"]
                await send({"type": "chat", "message": "/sandbox"})
                assert state in (await receive())["content"]
            await a[0]({"type": "chat", "message": "check a"})
            await b[0]({"type": "chat", "message": "check b"})
            return await asyncio.gather(finish(a[1]), finish(b[1]))

    a_results, b_results = asyncio.run(asyncio.wait_for(check(), timeout=15))

    assert a_results[0] == "a"
    assert b_results[0] == "b"
    assert a_results[2].startswith("成功写入")
    assert "写入被沙箱拒绝" in b_results[2]
    assert all((project / "result.txt").read_text() == "local" for project in projects)
    assert (tmp_path / "outside.txt").read_text() == "allowed"


@pytest.mark.parametrize("sandbox", [True, False])
def test_tui_commands_reach_agent_worker(tmp_path, monkeypatch, session_manager, sandbox):
    from textual.widgets import Input
    import zzhclaw.tui.app as tui

    project = tmp_path / "project"
    project.mkdir()
    (project / "marker.txt").write_text("tui project")
    outside = tmp_path / "outside.txt"
    llm = FakeLLM([
        tool_call("read_file", '{"path":"marker.txt"}'),
        tool_call("write_file", json.dumps({"path": str(outside), "content": "data"})),
        "done",
    ])
    monkeypatch.setattr(tui, "LLMClient", lambda: llm)
    monkeypatch.setattr(tui, "Agent", lambda llm: Agent(
        llm, session_manager, permission_mode="auto", auto_title=False
    ))

    async def check():
        app = tui.ZzhClawApp()
        async with app.run_test() as pilot:
            input_widget = app.query_one("#user-input", Input)
            for message in (f"/cd {project}", f"/sandbox {'on' if sandbox else 'off'}", "check"):
                await app.on_input_submitted(Input.Submitted(input_widget, message))
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert app.agent.workspace.cwd == str(project)
            assert app.agent.workspace.sandbox is sandbox

    asyncio.run(asyncio.wait_for(check(), timeout=10))
    results = [m.content for m in session_manager.current_session.current_branch.messages
               if m.role == "tool"]
    assert results[0] == "tui project"
    assert outside.exists() is (not sandbox)
    if sandbox:
        assert "写入被沙箱拒绝" in results[1]
