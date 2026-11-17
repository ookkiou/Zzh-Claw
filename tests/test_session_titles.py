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
        assert (
            client.patch(
                f"/api/sessions/{created['id']}", json={"name": "手动名称"}
            ).status_code
            == 200
        )
        with client.websocket_connect("/ws") as ws:
            ws.send_json({"type": "load_session", "session_id": created["id"]})
            while ws.receive_json()["type"] != "session_loaded":
                pass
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
