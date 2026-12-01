"""首轮自动归纳标题及持久化；所有模型调用均为本地替身。"""

import json

import pytest
from fake_llm import FakeLLM

from zzhclaw.coding.session import Session


class TitleLLM(FakeLLM):
    def __init__(self, title="修复登录接口", script=("回答一", "回答二")):
        super().__init__(script)
        self.title = title
        self.title_inputs = []

    def generate_title(self, user_input):
        self.title_inputs.append(user_input)
        if isinstance(self.title, Exception):
            raise self.title
        return self.title


def test_title_uses_first_input_only_and_survives_reload(make_agent, session_manager):
    llm = TitleLLM()
    agent = make_agent(llm=llm)
    notifications = []
    assert agent.run("请修复登录接口的异常", on_title=notifications.append) == "回答一"
    session = session_manager.current_session
    assert session.name == "修复登录接口"
    assert session.auto_title_pending is False
    assert agent.list_sessions()[0]["name"] == "修复登录接口"
    assert agent.load_session(session.id)
    agent.run("再添加测试", on_title=notifications.append)
    assert notifications == ["修复登录接口"]
    assert llm.title_inputs == ["请修复登录接口的异常"]
    assert session_manager.current_session.name == "修复登录接口"


def test_manual_title_is_preserved(make_agent):
    llm = TitleLLM()
    agent = make_agent(llm=llm)
    agent.new_session("手动标题")
    agent.run("第一个需求")
    assert agent.session_manager.current_session.name == "手动标题"
    assert llm.title_inputs == []


@pytest.mark.parametrize(
    "title", ["", " \n ", RuntimeError("title service unavailable")]
)
def test_failed_or_empty_title_falls_back_without_blocking_reply(make_agent, title):
    llm = TitleLLM(title)
    agent = make_agent(llm=llm)
    assert agent.run("修复接口\n 并添加测试") == "回答一"
    assert agent.session_manager.current_session.name == "修复接口 并添加测试"
    agent.run("第二轮")
    assert len(llm.title_inputs) == 1


def test_title_normalization_and_new_session_reset(make_agent):
    llm = TitleLLM('"' + "很长的标题" * 20 + '"')
    agent = make_agent(llm=llm)
    agent.run("任务一")
    assert len(agent.session_manager.current_session.name) == 24
    agent.new_session()
    agent.run("任务二")
    assert llm.title_inputs == ["任务一", "任务二"]


def test_legacy_session_name_is_preserved(make_agent, session_manager):
    old = session_manager.create_session().to_dict()
    old.pop("auto_title_pending")
    old["name"] = "会话 2025-01-01 12:00"
    session_manager.current_session = Session.from_dict(old)
    llm = TitleLLM()
    agent = make_agent(llm=llm)
    agent.run("恢复旧对话")
    assert session_manager.current_session.name == old["name"]
    assert llm.title_inputs == []


def test_new_unnamed_session_saved_before_first_message_can_still_be_named(
    make_agent, session_manager
):
    session = session_manager.create_session()
    session_manager.save_session()
    session_manager.load_session(session.id)
    agent = make_agent(llm=TitleLLM())
    agent.run("登录有问题")
    assert session_manager.current_session.name == "修复登录接口"


def test_title_does_not_enter_conversation_or_repeat_on_fork(
    make_agent, session_manager
):
    llm = TitleLLM()
    agent = make_agent(llm=llm, system_prompt=None)
    agent.run("需求")
    assert [
        m.role for m in session_manager.current_session.current_branch.messages
    ] == ["user", "assistant"]
    agent.fork_branch(1, "另一种方案")
    agent.run("换个实现")
    assert llm.title_inputs == ["需求"]


def test_eval_can_disable_title_generation(make_agent):
    llm = TitleLLM()
    agent = make_agent(llm=llm, auto_title=False)
    agent.run("固定 benchmark")
    assert llm.title_inputs == []
    assert agent.session_manager.current_session.name.startswith("会话 ")


def test_web_title_update_and_manual_rename(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    import zzhclaw.web.server as server
    from zzhclaw.coding.session import SessionManager

    llm = TitleLLM()
    monkeypatch.setattr(server, "LLMClient", lambda: llm)
    monkeypatch.setattr(
        server, "SessionManager", lambda: SessionManager(str(tmp_path / "sessions"))
    )
    with TestClient(server.create_app()) as client:
        with client.websocket_connect("/ws") as ws:
            ws.send_json({"type": "chat", "message": "请修复登录接口"})
            received = []
            while not received or received[-1]["type"] != "assistant_message":
                received.append(ws.receive_json())
            title = next(
                event for event in received if event["type"] == "session_title"
            )
            assert title["name"] == "修复登录接口"
            assert client.get("/api/sessions").json()[0]["name"] == title["name"]
            assert client.get("/api/sessions").json()[0]["user_messages"] == 1
        created = client.post("/api/sessions", json={}).json()
        with client.websocket_connect("/ws") as ws:
            ws.send_json({"type": "load_session", "session_id": created["id"]})
            while ws.receive_json()["type"] != "session_loaded":
                pass
            assert (
                client.patch(
                    f"/api/sessions/{created['id']}", json={"name": "手动名称"}
                ).status_code
                == 200
            )
            ws.send_json({"type": "chat", "message": "另一个需求"})
            received = []
            while not received or received[-1]["type"] != "assistant_message":
                received.append(ws.receive_json())
            assert not any(event["type"] == "session_title" for event in received)
        assert llm.title_inputs == ["请修复登录接口"]
        saved = json.loads(
            (tmp_path / "sessions" / f"{created['id']}.json").read_text()
        )
        assert saved["name"] == "手动名称"


def test_tui_header_updates_after_automatic_title(
    tmp_path, monkeypatch, session_manager
):
    import asyncio

    import zzhclaw.tui.app as tui
    from zzhclaw.agent import Agent

    monkeypatch.setattr(tui, "LLMClient", lambda: TitleLLM())
    monkeypatch.setattr(
        tui, "Agent", lambda llm: Agent(llm=llm, session_manager=session_manager)
    )

    async def check():
        app = tui.ZzhClawApp()
        async with app.run_test() as pilot:
            await app.process_message("修复登录问题")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert "修复登录接口" in app.sub_title
            assert session_manager.list_sessions()[0]["name"] == "修复登录接口"

    asyncio.run(asyncio.wait_for(check(), timeout=10))


def test_web_keeps_manual_rename_made_while_title_request_is_pending(
    tmp_path, monkeypatch
):
    from threading import Event

    from fastapi.testclient import TestClient

    import zzhclaw.web.server as server
    from zzhclaw.coding.session import SessionManager

    started = Event()
    ready = Event()

    class DelayedTitle(TitleLLM):
        def generate_title(self, user_input):
            started.set()
            assert ready.wait(5)
            return super().generate_title(user_input)

    llm = DelayedTitle()
    monkeypatch.setattr(server, "LLMClient", lambda: llm)
    monkeypatch.setattr(
        server, "SessionManager", lambda: SessionManager(str(tmp_path / "sessions"))
    )
    with (
        TestClient(server.create_app()) as client,
        client.websocket_connect("/ws") as ws,
    ):
        assert ws.receive_json()["type"] == "permission_mode"
        ws.send_json({"type": "chat", "message": "生成标题时改名"})
        session_id = ws.receive_json()["session_id"]
        assert started.wait(5)
        try:
            assert ws.receive_json()["type"] == "chat_started"
            ws.send_json({"type": "new_session"})
            assert ws.receive_json()["content"] == "请等待当前回复完成。"
            ws.send_json({"type": "save_session"})
            assert ws.receive_json()["content"] == "请等待当前回复完成。"
            assert (
                client.patch(
                    f"/api/sessions/{session_id}", json={"name": "保留我的名称"}
                ).status_code
                == 200
            )
        finally:
            ready.set()
        events = []
        while not events or events[-1]["type"] != "assistant_message":
            events.append(ws.receive_json())
        assert not any(event["type"] == "session_title" for event in events)
        saved = client.get(f"/api/sessions/{session_id}/messages").json()
        assert saved["name"] == "保留我的名称"
        assert [msg["role"] for msg in saved["messages"]] == [
            "system",
            "user",
            "assistant",
        ]


def test_cli_session_list_renders_title_as_literal_text(capsys, make_agent):
    from zzhclaw.coding.cli.app import show_sessions

    agent = make_agent(llm=TitleLLM("修复 [/red]"))
    agent.run("任意输入")
    show_sessions(agent)
    assert "修复 [/red]" in capsys.readouterr().out


def test_automatic_title_drops_terminal_control_characters(make_agent):
    agent = make_agent(llm=TitleLLM("修复\x1b[2J 文件\x00"))
    agent.run("请求")
    assert agent.session_manager.current_session.name == "修复[2J 文件"


def test_open_web_tabs_share_the_first_generated_title(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    import zzhclaw.web.server as server
    from zzhclaw.coding.session import SessionManager

    llm = TitleLLM()
    monkeypatch.setattr(server, "LLMClient", lambda: llm)
    monkeypatch.setattr(
        server, "SessionManager", lambda: SessionManager(str(tmp_path / "sessions"))
    )
    with TestClient(server.create_app()) as client:
        session_id = client.post("/api/sessions", json={}).json()["id"]
        with client.websocket_connect("/ws") as a, client.websocket_connect("/ws") as b:
            for tab in (a, b):
                assert tab.receive_json()["type"] == "permission_mode"
                tab.send_json({"type": "load_session", "session_id": session_id})
                assert tab.receive_json()["type"] == "session_loaded"
            a.send_json({"type": "chat", "message": "第一个标签页"})
            while a.receive_json()["type"] != "assistant_message":
                pass
            b.send_json({"type": "chat", "message": "第二个标签页"})
            events = []
            while not events or events[-1]["type"] != "assistant_message":
                events.append(b.receive_json())
            assert not any(e["type"] == "session_title" for e in events)
            start = next(e for e in events if e["type"] == "chat_started")
            assert start["name"] == "修复登录接口"
            assert [m["content"] for m in start["messages"]] == [
                "第一个标签页",
                "回答一",
            ]
        session = client.get(f"/api/sessions/{session_id}/messages").json()
        assert session["name"] == "修复登录接口"
        assert [
            msg["content"] for msg in session["messages"] if msg["role"] == "user"
        ] == ["第一个标签页", "第二个标签页"]
        assert llm.title_inputs == ["第一个标签页"]


def test_manual_rename_after_disconnect_wins_over_pending_title(tmp_path, monkeypatch):
    from threading import Event

    from fastapi.testclient import TestClient

    import zzhclaw.web.server as server
    from zzhclaw.coding.session import SessionManager

    started, ready, saved = Event(), Event(), Event()

    class DelayedTitle(TitleLLM):
        def generate_title(self, user_input):
            started.set()
            assert ready.wait(5)
            return super().generate_title(user_input)

    class TrackedManager(SessionManager):
        def save_session(self, session=None):
            super().save_session(session)
            messages = (session or self.current_session).current_branch.messages
            if messages and messages[-1].role == "assistant":
                saved.set()

    monkeypatch.setattr(server, "LLMClient", DelayedTitle)
    monkeypatch.setattr(
        server, "SessionManager", lambda: TrackedManager(str(tmp_path / "sessions"))
    )
    with TestClient(server.create_app()) as client:
        try:
            with client.websocket_connect("/ws") as ws:
                assert ws.receive_json()["type"] == "permission_mode"
                ws.send_json({"type": "chat", "message": "标题生成中断开连接"})
                session_id = ws.receive_json()["session_id"]
                assert started.wait(5)
            assert (
                client.patch(
                    f"/api/sessions/{session_id}", json={"name": "改名成功"}
                ).status_code
                == 200
            )
        finally:
            ready.set()
        assert saved.wait(5)
        assert (
            client.get(f"/api/sessions/{session_id}/messages").json()["name"]
            == "改名成功"
        )


def test_implicitly_created_session_can_be_loaded_before_first_reply(
    tmp_path, monkeypatch
):
    from threading import Event

    from fastapi.testclient import TestClient

    import zzhclaw.web.server as server
    from zzhclaw.coding.session import SessionManager

    ready = Event()
    original = server.Agent.run

    def delayed_run(self, *args, **kwargs):
        assert ready.wait(5)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(server.Agent, "run", delayed_run)
    monkeypatch.setattr(server, "LLMClient", TitleLLM)
    monkeypatch.setattr(
        server, "SessionManager", lambda: SessionManager(str(tmp_path / "sessions"))
    )
    with (
        TestClient(server.create_app()) as client,
        client.websocket_connect("/ws") as old,
    ):
        old.receive_json()
        old.send_json({"type": "chat", "message": "刚开始的会话"})
        session_id = old.receive_json()["session_id"]
        assert old.receive_json()["type"] == "chat_started"
        try:
            with client.websocket_connect("/ws") as new:
                new.receive_json()
                new.send_json({"type": "load_session", "session_id": session_id})
                restored = new.receive_json()
                assert restored["type"] == "session_loaded"
                assert restored["session_id"] == session_id
        finally:
            ready.set()
        while old.receive_json()["type"] != "assistant_message":
            pass
