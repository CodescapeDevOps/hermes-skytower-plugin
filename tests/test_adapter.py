"""Tests for the Skytower Relay gateway adapter."""
import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from gateway.config import Platform, PlatformConfig


def _make_config(**extra):
    return PlatformConfig(
        enabled=True,
        extra={
            "token": "testAgentId:testRawToken",
            "url": "http://localhost:4000",
            **extra,
        },
    )


def _make_adapter(**extra):
    from skytower_plugin.adapter import SkyTowerAdapter
    return SkyTowerAdapter(_make_config(**extra))


# ---------------------------------------------------------------------------
# Config loading
# ---------------------------------------------------------------------------

class TestSkyTowerConfig:
    def test_apply_env_overrides_sets_platform(self, monkeypatch):
        monkeypatch.setenv("SKYTOWER_TOKEN", "agentX:rawT0ken")
        monkeypatch.setenv("SKYTOWER_URL", "http://localhost:4000")
        from gateway.config import GatewayConfig, _apply_env_overrides

        config = GatewayConfig()
        _apply_env_overrides(config)
        assert Platform("skytower") in config.platforms
        sc = config.platforms[Platform("skytower")]
        assert sc.enabled is True
        assert sc.extra["token"] == "agentX:rawT0ken"
        assert sc.extra["url"] == "http://localhost:4000"

    def test_not_connected_without_url(self, monkeypatch):
        monkeypatch.setenv("SKYTOWER_TOKEN", "agentX:rawT0ken")
        monkeypatch.delenv("SKYTOWER_URL", raising=False)
        from gateway.config import GatewayConfig, _apply_env_overrides

        config = GatewayConfig()
        _apply_env_overrides(config)
        # Platform should not appear in connected_platforms without both vars
        assert Platform("skytower") not in config.get_connected_platforms()

    def test_not_connected_without_token(self, monkeypatch):
        monkeypatch.delenv("SKYTOWER_TOKEN", raising=False)
        monkeypatch.setenv("SKYTOWER_URL", "http://localhost:4000")
        from gateway.config import GatewayConfig, _apply_env_overrides

        config = GatewayConfig()
        _apply_env_overrides(config)
        assert Platform("skytower") not in config.get_connected_platforms()


# ---------------------------------------------------------------------------
# Adapter construction
# ---------------------------------------------------------------------------

class TestSkyTowerAdapterInit:
    def test_agent_id_parsed_from_token(self):
        adapter = _make_adapter()
        assert adapter._agent_id == "testAgentId"

    def test_token_stored(self):
        adapter = _make_adapter()
        assert adapter._token == "testAgentId:testRawToken"

    def test_relay_url_stored(self):
        adapter = _make_adapter()
        assert adapter._relay_url == "http://localhost:4000"

    def test_invalid_token_raises(self):
        from skytower_plugin.adapter import SkyTowerAdapter
        with pytest.raises(ValueError, match="agentId:rawToken"):
            SkyTowerAdapter(PlatformConfig(enabled=True, extra={"token": "badtoken", "url": "http://x"}))

    def test_missing_token_raises(self):
        from skytower_plugin.adapter import SkyTowerAdapter
        with pytest.raises(ValueError):
            SkyTowerAdapter(PlatformConfig(enabled=True, extra={"url": "http://x"}))


# ---------------------------------------------------------------------------
# Chat ID format
# ---------------------------------------------------------------------------

class TestChatIdFormat:
    def test_four_part_jid_with_conversation(self):
        chat_id = "skytower:testAgentId:7:3"
        parts = chat_id.split(":")
        assert parts[0] == "skytower"
        assert parts[1] == "testAgentId"
        assert parts[2] == "7"
        assert parts[3] == "3"

    def test_three_part_jid_without_conversation(self):
        chat_id = "skytower:testAgentId:7"
        parts = chat_id.split(":")
        assert len(parts) == 3
        assert parts[2] == "7"


# ---------------------------------------------------------------------------
# Inbound message handling
# ---------------------------------------------------------------------------

class TestHandleRelayMessage:
    @pytest.mark.asyncio
    async def test_ignores_inbound_direction(self):
        adapter = _make_adapter()
        adapter.handle_message = AsyncMock()
        await adapter._handle_relay_message({"direction": "inbound", "content": "ignored"})
        adapter.handle_message.assert_not_called()

    @pytest.mark.asyncio
    async def test_ignores_non_text_type(self):
        adapter = _make_adapter()
        adapter.handle_message = AsyncMock()
        await adapter._handle_relay_message({
            "direction": "outbound", "type": "image", "user_id": 7, "content": "ignored"
        })
        adapter.handle_message.assert_not_called()

    @pytest.mark.asyncio
    async def test_ignores_missing_user_id(self):
        adapter = _make_adapter()
        adapter.handle_message = AsyncMock()
        await adapter._handle_relay_message({
            "direction": "outbound", "type": "text", "content": "hello"
        })
        adapter.handle_message.assert_not_called()

    @pytest.mark.asyncio
    async def test_handles_valid_message(self):
        adapter = _make_adapter()
        adapter.handle_message = AsyncMock()
        await adapter._handle_relay_message({
            "direction": "outbound",
            "type": "text",
            "content": "안녕하세요",
            "user_id": 7,
            "user_name": "홍길동",
            "conversation_id": 3,
            "id": 42,
        })
        adapter.handle_message.assert_called_once()
        event = adapter.handle_message.call_args[0][0]
        assert event.text == "안녕하세요"
        assert event.source.chat_id == "skytower:testAgentId:7:3"
        assert event.source.user_id == "7"
        assert event.message_id == "42"

    @pytest.mark.asyncio
    async def test_chat_id_without_conversation(self):
        adapter = _make_adapter()
        adapter.handle_message = AsyncMock()
        await adapter._handle_relay_message({
            "direction": "outbound",
            "type": "text",
            "content": "hello",
            "user_id": 5,
        })
        event = adapter.handle_message.call_args[0][0]
        assert event.source.chat_id == "skytower:testAgentId:5"


# ---------------------------------------------------------------------------
# Outbound send
# ---------------------------------------------------------------------------

class TestSend:
    @pytest.mark.asyncio
    async def test_send_with_conversation_id(self):
        adapter = _make_adapter()
        adapter._sio = AsyncMock()
        adapter._sio.connected = True

        result = await adapter.send("skytower:testAgentId:7:3", "Hello!")

        adapter._sio.emit.assert_called_once_with("message_done", {
            "content": "Hello!",
            "type": "text",
            "target_conversation_id": 3,
        })
        assert result.success is True

    @pytest.mark.asyncio
    async def test_send_without_conversation_id(self):
        adapter = _make_adapter()
        adapter._sio = AsyncMock()
        adapter._sio.connected = True

        result = await adapter.send("skytower:testAgentId:7", "Hello!")

        adapter._sio.emit.assert_called_once_with("message_done", {
            "content": "Hello!",
            "type": "text",
            "target_user_id": 7,
        })
        assert result.success is True

    @pytest.mark.asyncio
    async def test_send_returns_error_when_not_connected(self):
        adapter = _make_adapter()
        adapter._sio = None

        result = await adapter.send("skytower:testAgentId:7:3", "Hello!")
        assert result.success is False
        assert "Not connected" in result.error

    @pytest.mark.asyncio
    async def test_send_handles_emit_exception(self):
        adapter = _make_adapter()
        adapter._sio = AsyncMock()
        adapter._sio.connected = True
        adapter._sio.emit.side_effect = RuntimeError("network error")

        result = await adapter.send("skytower:testAgentId:7:3", "Hello!")
        assert result.success is False
        assert "network error" in result.error


# ---------------------------------------------------------------------------
# Streaming extras
# ---------------------------------------------------------------------------

class TestStreamingExtras:
    @pytest.mark.asyncio
    async def test_send_chunk_with_explicit_chat_id(self):
        adapter = _make_adapter()
        adapter._sio = AsyncMock()
        adapter._sio.connected = True

        await adapter.send_chunk("partial text", chat_id="skytower:testAgentId:7:3")
        adapter._sio.emit.assert_called_once_with(
            "message_chunk", {"text": "partial text", "target_conversation_id": 3}
        )

    @pytest.mark.asyncio
    async def test_send_thinking_chunk_with_explicit_chat_id(self):
        adapter = _make_adapter()
        adapter._sio = AsyncMock()
        adapter._sio.connected = True

        await adapter.send_thinking_chunk("reasoning...", chat_id="skytower:testAgentId:7:3")
        adapter._sio.emit.assert_called_once_with(
            "thinking_chunk", {"text": "reasoning...", "target_conversation_id": 3}
        )

    @pytest.mark.asyncio
    async def test_untargeted_chunks_are_dropped(self):
        # 대상을 모르는 청크를 그냥 보내면 relay 가 이 에이전트를 보는 모든 화면에
        # 뿌린다. 보내지 않는 쪽이 낫다.
        adapter = _make_adapter()
        adapter._sio = AsyncMock()
        adapter._sio.connected = True

        await adapter.send_chunk("partial text")
        await adapter.send_thinking_chunk("reasoning...")
        adapter._sio.emit.assert_not_called()

    @pytest.mark.asyncio
    async def test_send_notification(self):
        adapter = _make_adapter()
        adapter._sio = AsyncMock()
        adapter._sio.connected = True

        await adapter.send_notification("Title", "Body text", level="warning")
        adapter._sio.emit.assert_called_once_with(
            "notify", {"level": "warning", "title": "Title", "body": "Body text"}
        )

    @pytest.mark.asyncio
    async def test_chunk_silently_skipped_when_disconnected(self):
        adapter = _make_adapter()
        adapter._sio = None
        # Should not raise
        await adapter.send_chunk("text")
        await adapter.send_thinking_chunk("text")


# ---------------------------------------------------------------------------
# get_chat_info
# ---------------------------------------------------------------------------

class TestGetChatInfo:
    @pytest.mark.asyncio
    async def test_returns_dm_info(self):
        adapter = _make_adapter()
        info = await adapter.get_chat_info("skytower:testAgentId:42:1")
        assert info["type"] == "dm"
        assert info["platform"] == "skytower"
        assert "42" in info["name"]

    @pytest.mark.asyncio
    async def test_send_typing_is_noop(self):
        adapter = _make_adapter()
        adapter._sio = AsyncMock()
        # Should not raise and should not emit
        await adapter.send_typing("skytower:testAgentId:7:3")
        adapter._sio.emit.assert_not_called()


# ---------------------------------------------------------------------------
# Manifest: python_dependencies
# ---------------------------------------------------------------------------

class TestManifestDependencies:
    def test_declares_socketio_with_asyncio_client(self):
        """hermes update 가 환경을 다시 만들 때 socketio 가 빠지지 않게 manifest 에 선언돼 있어야 한다."""
        from pathlib import Path
        from packaging.requirements import Requirement
        from hermes_cli.plugins_manifest import parse_manifest_file
        import skytower_plugin as pkg

        plugin_dir = Path(pkg.__file__).parent
        manifest = parse_manifest_file(plugin_dir / "plugin.yaml", plugin_dir, "user", "")
        reqs = {Requirement(s).name: Requirement(s) for s in manifest.python_dependencies}
        socketio = reqs["python-socketio"]
        assert "asyncio_client" in socketio.extras  # AsyncClient 는 aiohttp 가 필요하다
        assert not socketio.specifier.contains("6.0")  # 메이저 업그레이드는 막는다
        assert socketio.specifier.contains("5.16.2")


# ---------------------------------------------------------------------------
# YAML config bridging (channel_skill_bindings / default_skill / channel_names)
# ---------------------------------------------------------------------------

class TestApplyYamlConfig:
    def test_seeds_known_keys(self):
        from skytower_plugin.adapter import _apply_yaml_config

        seeded = _apply_yaml_config({}, {
            "token": "a:b",
            "url": "http://x",
            "default_skill": "my-skill",
            "channel_skill_bindings": [{"id": "42", "skill": "coding-assistant"}],
            "channel_names": {"42": "코딩 채널"},
        })
        assert seeded == {
            "default_skill": "my-skill",
            "channel_skill_bindings": [{"id": "42", "skill": "coding-assistant"}],
            "channel_names": {"42": "코딩 채널"},
        }

    def test_returns_none_when_no_relevant_keys(self):
        from skytower_plugin.adapter import _apply_yaml_config

        assert _apply_yaml_config({}, {"token": "a:b", "url": "http://x"}) is None


# ---------------------------------------------------------------------------
# check_skytower_requirements
# ---------------------------------------------------------------------------

class TestRequirementsCheck:
    def test_returns_true_when_socketio_available(self):
        from skytower_plugin.adapter import check_skytower_requirements
        with patch.dict("sys.modules", {"socketio": MagicMock()}):
            assert check_skytower_requirements() is True

    def test_returns_false_when_socketio_missing(self, monkeypatch):
        import sys
        from skytower_plugin.adapter import check_skytower_requirements
        # None in sys.modules makes ``import socketio`` raise ImportError even when installed.
        monkeypatch.setitem(sys.modules, "socketio", None)
        assert check_skytower_requirements() is False


# ---------------------------------------------------------------------------
# Reply (답글) support
# ---------------------------------------------------------------------------

class TestReplyTo:
    @pytest.mark.asyncio
    async def test_reply_to_mapped_into_event(self):
        adapter = _make_adapter()
        adapter.handle_message = AsyncMock()
        await adapter._handle_relay_message({
            "direction": "outbound",
            "type": "text",
            "content": "이거 다시 설명해줘",
            "user_id": 7,
            "conversation_id": 3,
            "id": 43,
            "reply_to": {
                "id": 40,
                "direction": "inbound",
                "type": "text",
                "user_name": None,
                "content": "첫 번째 방법은 캐시를 쓰는 것입니다.",
            },
        })
        event = adapter.handle_message.call_args[0][0]
        assert event.reply_to_message_id == "40"
        assert event.reply_to_text == "첫 번째 방법은 캐시를 쓰는 것입니다."

    @pytest.mark.asyncio
    async def test_reply_to_absent_leaves_event_fields_empty(self):
        adapter = _make_adapter()
        adapter.handle_message = AsyncMock()
        await adapter._handle_relay_message({
            "direction": "outbound",
            "type": "text",
            "content": "hello",
            "user_id": 7,
            "conversation_id": 3,
            "id": 44,
        })
        event = adapter.handle_message.call_args[0][0]
        assert event.reply_to_message_id is None
        assert event.reply_to_text is None

    @pytest.mark.asyncio
    async def test_malformed_reply_to_is_ignored(self):
        adapter = _make_adapter()
        adapter.handle_message = AsyncMock()
        await adapter._handle_relay_message({
            "direction": "outbound",
            "type": "text",
            "content": "hello",
            "user_id": 7,
            "id": 45,
            "reply_to": "not-a-dict",
        })
        event = adapter.handle_message.call_args[0][0]
        assert event.reply_to_message_id is None

    @pytest.mark.asyncio
    async def test_send_includes_reply_to_id(self):
        adapter = _make_adapter()
        adapter._sio = AsyncMock()
        adapter._sio.connected = True

        result = await adapter.send("skytower:testAgentId:7:3", "답변입니다", reply_to="43")

        adapter._sio.emit.assert_called_once_with("message_done", {
            "content": "답변입니다",
            "type": "text",
            "target_conversation_id": 3,
            "reply_to_id": 43,
        })
        assert result.success is True

    @pytest.mark.asyncio
    async def test_send_drops_non_numeric_reply_to(self):
        adapter = _make_adapter()
        adapter._sio = AsyncMock()
        adapter._sio.connected = True

        await adapter.send("skytower:testAgentId:7:3", "답변입니다", reply_to="abc")

        payload = adapter._sio.emit.call_args[0][1]
        assert "reply_to_id" not in payload


# ---------------------------------------------------------------------------
# Thread (스레드) support
# ---------------------------------------------------------------------------

class TestThreads:
    @pytest.mark.asyncio
    async def test_thread_id_omitted_by_default(self):
        adapter = _make_adapter()
        adapter.handle_message = AsyncMock()
        await adapter._handle_relay_message({
            "direction": "outbound", "type": "text", "content": "스레드 안에서",
            "user_id": 7, "conversation_id": 3, "id": 50, "thread_root_id": 40,
        })
        event = adapter.handle_message.call_args[0][0]
        assert event.source.thread_id is None

    @pytest.mark.asyncio
    async def test_thread_id_used_when_enabled(self):
        adapter = _make_adapter(thread_sessions=True)
        adapter.handle_message = AsyncMock()
        await adapter._handle_relay_message({
            "direction": "outbound", "type": "text", "content": "스레드 안에서",
            "user_id": 7, "conversation_id": 3, "id": 50, "thread_root_id": 40,
        })
        event = adapter.handle_message.call_args[0][0]
        assert event.source.thread_id == "t40"

    @pytest.mark.asyncio
    async def test_no_thread_id_outside_a_thread(self):
        adapter = _make_adapter(thread_sessions=True)
        adapter.handle_message = AsyncMock()
        await adapter._handle_relay_message({
            "direction": "outbound", "type": "text", "content": "본문에서",
            "user_id": 7, "conversation_id": 3, "id": 51,
        })
        event = adapter.handle_message.call_args[0][0]
        assert event.source.thread_id is None

    @pytest.mark.asyncio
    async def test_send_chunk_targets_the_current_conversation(self):
        adapter = _make_adapter()
        adapter.handle_message = AsyncMock()
        await adapter._handle_relay_message({
            "direction": "outbound", "type": "text", "content": "안녕",
            "user_id": 7, "conversation_id": 3, "id": 52,
        })
        adapter._sio = AsyncMock()
        adapter._sio.connected = True

        await adapter.send_chunk("부분 응답")

        adapter._sio.emit.assert_called_once_with("message_chunk", {
            "text": "부분 응답",
            "target_conversation_id": 3,
        })

    @pytest.mark.asyncio
    async def test_send_chunk_without_a_known_conversation(self):
        adapter = _make_adapter()
        adapter._sio = AsyncMock()
        adapter._sio.connected = True

        await adapter.send_chunk("부분 응답")

        adapter._sio.emit.assert_not_called()

    @pytest.mark.asyncio
    async def test_parallel_sessions_keep_their_own_chunk_target(self):
        """방 A 가 스트리밍하는 중에 방 B 메시지가 와도 A 의 청크는 A 로 간다 (skytower#11)."""
        import asyncio

        adapter = _make_adapter()
        adapter._sio = AsyncMock()
        adapter._sio.connected = True
        started = asyncio.Event()
        release = asyncio.Event()
        tasks = []

        async def slow_turn(event):
            # gateway 처럼 세션 처리를 별도 task 로 띄운다 (컨텍스트 복사)
            async def run():
                started.set()
                await release.wait()
                await adapter.send_chunk("A 의 청크")
            tasks.append(asyncio.create_task(run()))

        adapter.handle_message = slow_turn
        await adapter._handle_relay_message({
            "direction": "outbound", "type": "text", "content": "A",
            "user_id": 7, "conversation_id": 100, "id": 1,
        })
        await started.wait()
        # A 가 아직 돌고 있는데 B 메시지가 온다
        adapter.handle_message = AsyncMock()
        await adapter._handle_relay_message({
            "direction": "outbound", "type": "text", "content": "B",
            "user_id": 8, "conversation_id": 200, "id": 2,
        })
        release.set()
        await asyncio.gather(*tasks)

        adapter._sio.emit.assert_called_once_with("message_chunk", {
            "text": "A 의 청크",
            "target_conversation_id": 100,
        })


class TestSharedRooms:
    """공유 프로젝트 방: relay 가 shared=true 와 project / participants 를 실어 보낸다."""

    def _shared_payload(self, **over):
        base = {
            "direction": "outbound", "type": "text", "content": "@Hermes 정리해줘",
            "user_id": 7, "user_name": "Alice", "conversation_id": 40, "id": 90,
            "shared": True, "mentioned": True, "mention_only": True,
            "project": {"id": 12, "name": "Acme", "workdir": "D:/work/acme",
                        "persona": "너는 Acme 팀 비서다", "permissions": {"chat": True}},
            "participants": [{"id": 7, "name": "Alice"}, {"id": 8, "name": "Bob"}],
        }
        base.update(over)
        return base

    @pytest.mark.asyncio
    async def test_shared_room_is_a_group_session_without_user_in_chat_id(self):
        adapter = _make_adapter()
        adapter.handle_message = AsyncMock()
        await adapter._handle_relay_message(self._shared_payload())
        event = adapter.handle_message.call_args[0][0]
        assert event.source.chat_id == "skytower:testAgentId:conv:40"
        assert event.source.chat_type == "group"
        assert event.source.user_id == "7"
        assert event.source.user_name == "Alice"
        assert event.source.chat_name == "Acme"

    @pytest.mark.asyncio
    async def test_shared_room_session_is_shared_across_users(self):
        from gateway.session import build_session_key

        adapter = _make_adapter()
        adapter.handle_message = AsyncMock()
        await adapter._handle_relay_message(self._shared_payload(user_id=7, user_name="Alice"))
        a = adapter.handle_message.call_args[0][0].source
        await adapter._handle_relay_message(self._shared_payload(user_id=8, user_name="Bob"))
        b = adapter.handle_message.call_args[0][0].source
        # 게이트웨이는 전역 config.group_sessions_per_user(기본 True) 로 키를 만든다.
        # 그 기본값에서도 두 사람의 키가 같아야 하고, 키에 사용자 id 가 없어야 한다.
        ka = build_session_key(a, group_sessions_per_user=True)
        kb = build_session_key(b, group_sessions_per_user=True)
        assert ka == kb
        assert not ka.endswith(":7") and not ka.endswith(":8")
        assert a.thread_id == "conv40"
        assert ka == build_session_key(a, group_sessions_per_user=False), "adapter-side and gateway-side keys agree"

    @pytest.mark.asyncio
    async def test_shared_room_thread_session_keeps_real_thread_id(self):
        # thread_sessions 를 켜면 실제 스레드 id 가 우선한다 (그 세션도 사용자별로 안 갈린다)
        from gateway.session import build_session_key

        adapter = _make_adapter(thread_sessions=True)
        adapter.handle_message = AsyncMock()
        await adapter._handle_relay_message(self._shared_payload(thread_root_id=5283))
        src = adapter.handle_message.call_args[0][0].source
        assert src.thread_id == "t5283"
        assert not build_session_key(src, group_sessions_per_user=True).endswith(":7")

    @pytest.mark.asyncio
    async def test_personal_rooms_still_split_by_user(self):
        from gateway.session import build_session_key

        adapter = _make_adapter()
        adapter.handle_message = AsyncMock()
        for uid in (7, 8):
            await adapter._handle_relay_message({
                "direction": "outbound", "type": "text", "content": "hi",
                "user_id": uid, "conversation_id": 3, "id": uid,
            })
        keys = {build_session_key(c[0][0].source) for c in adapter.handle_message.call_args_list}
        assert len(keys) == 2

    @pytest.mark.asyncio
    async def test_project_context_becomes_channel_prompt(self):
        adapter = _make_adapter()
        adapter.handle_message = AsyncMock()
        await adapter._handle_relay_message(self._shared_payload())
        prompt = adapter.handle_message.call_args[0][0].channel_prompt
        assert '프로젝트 "Acme"' in prompt
        assert "너는 Acme 팀 비서다" in prompt
        assert "D:/work/acme" in prompt
        assert "Alice, Bob" in prompt

    @pytest.mark.asyncio
    async def test_project_prompt_is_prepended_to_configured_channel_prompt(self):
        adapter = _make_adapter(channel_prompts={"40": "항상 한국어로"})
        adapter.handle_message = AsyncMock()
        await adapter._handle_relay_message(self._shared_payload())
        prompt = adapter.handle_message.call_args[0][0].channel_prompt
        assert prompt.startswith('당신은 프로젝트 "Acme"')
        assert prompt.endswith("항상 한국어로")

    @pytest.mark.asyncio
    async def test_agent_persona_comes_before_project_role(self):
        # 기본 성격(모든 방) → 역할(이 방) → 설정의 channel_prompts 순. 뒤가 앞을 덮는다.
        adapter = _make_adapter(channel_prompts={"40": "항상 한국어로"})
        adapter.handle_message = AsyncMock()
        await adapter._handle_relay_message(self._shared_payload(agent_persona="모르면 모른다고 말한다"))
        prompt = adapter.handle_message.call_args[0][0].channel_prompt
        assert prompt.startswith("모르면 모른다고 말한다")
        assert prompt.index("모르면") < prompt.index('프로젝트 "Acme"') < prompt.index("너는 Acme 팀 비서다") < prompt.index("항상 한국어로")
        assert "갱신되었습니다" not in prompt, "first message in a room is not a change"

    @pytest.mark.asyncio
    async def test_agent_persona_applies_in_personal_room(self):
        # 개인 방에는 project 가 없지만 기본 성격은 온다 (relay 가 shared:false 와 함께 싣는다).
        adapter = _make_adapter()
        adapter.handle_message = AsyncMock()
        await adapter._handle_relay_message({
            "direction": "outbound", "type": "text", "content": "안녕",
            "user_id": 7, "conversation_id": 3, "id": 1, "shared": False,
            "agent_persona": "한국어로 짧게 답한다",
        })
        event = adapter.handle_message.call_args[0][0]
        assert event.channel_prompt == "한국어로 짧게 답한다"
        assert event.source.chat_type == "dm"

    @pytest.mark.asyncio
    async def test_empty_agent_persona_adds_nothing(self):
        adapter = _make_adapter()
        adapter.handle_message = AsyncMock()
        await adapter._handle_relay_message({
            "direction": "outbound", "type": "text", "content": "안녕",
            "user_id": 7, "conversation_id": 3, "id": 1, "shared": False, "agent_persona": "  ",
        })
        assert adapter.handle_message.call_args[0][0].channel_prompt is None

    @pytest.mark.asyncio
    async def test_persona_change_is_announced_once(self):
        # 같은 방에서 값이 바뀐 그 턴에만 "갱신되었다" 한 줄. 같은 값이 이어지면 프롬프트는 그대로다
        # (프리픽스가 같아야 LLM 프롬프트 캐시가 산다).
        adapter = _make_adapter()
        adapter.handle_message = AsyncMock()
        prompts = []
        for persona in ("A", "A", "B", "B"):
            await adapter._handle_relay_message(self._shared_payload(agent_persona=persona))
            prompts.append(adapter.handle_message.call_args[0][0].channel_prompt)
        assert prompts[0] == prompts[1]
        assert "갱신되었습니다" not in prompts[1]
        assert prompts[2].startswith("B") and prompts[2].endswith("따르세요.")
        assert "갱신되었습니다" not in prompts[3] and prompts[3].startswith("B")

    @pytest.mark.asyncio
    async def test_participant_change_is_not_a_persona_change(self):
        adapter = _make_adapter()
        adapter.handle_message = AsyncMock()
        await adapter._handle_relay_message(self._shared_payload(agent_persona="A"))
        await adapter._handle_relay_message(self._shared_payload(agent_persona="A", participants=[{"id": 7, "name": "Alice"}]))
        assert "갱신되었습니다" not in adapter.handle_message.call_args[0][0].channel_prompt

    @pytest.mark.asyncio
    async def test_persona_change_tracked_per_room(self):
        adapter = _make_adapter()
        adapter.handle_message = AsyncMock()
        await adapter._handle_relay_message(self._shared_payload(agent_persona="A", conversation_id=40))
        await adapter._handle_relay_message(self._shared_payload(agent_persona="B", conversation_id=41))
        assert "갱신되었습니다" not in adapter.handle_message.call_args[0][0].channel_prompt, "a different room is not a change"

    # ── 이슈에서 시작한 방 (skytower 작업 3단계) ──
    _ISSUE = {"provider": "github", "repo": "acme/web", "type": "issue", "number": 123,
              "title": "로그인 버그", "url": "https://github.com/acme/web/issues/123"}

    @pytest.mark.asyncio
    async def test_work_item_layer_comes_after_project_prompt(self):
        adapter = _make_adapter(channel_prompts={"40": "항상 한국어로"})
        adapter.handle_message = AsyncMock()
        await adapter._handle_relay_message(self._shared_payload(work_items=[self._ISSUE]))
        prompt = adapter.handle_message.call_args[0][0].channel_prompt
        assert "이 방은 GitHub acme/web#123 「로그인 버그」(https://github.com/acme/web/issues/123) 을 처리하는 방입니다." in prompt
        assert "`issue-123-…`" in prompt and "`Fixes acme/web#123`" in prompt
        assert prompt.index("너는 Acme 팀 비서다") < prompt.index("acme/web#123") < prompt.index("항상 한국어로")

    @pytest.mark.asyncio
    async def test_work_item_layer_in_personal_room(self):
        adapter = _make_adapter()
        adapter.handle_message = AsyncMock()
        await adapter._handle_relay_message({
            "direction": "outbound", "type": "text", "content": "시작해 줘",
            "user_id": 7, "conversation_id": 3, "id": 1, "shared": False,
            "agent_persona": "한국어로 짧게 답한다", "work_items": [self._ISSUE],
        })
        prompt = adapter.handle_message.call_args[0][0].channel_prompt
        assert prompt.startswith("한국어로 짧게 답한다")
        assert "GitHub acme/web#123" in prompt

    @pytest.mark.asyncio
    async def test_work_item_layer_is_stable_across_messages(self):
        # 같은 방의 같은 항목이면 매 메시지 같은 문장 — 프롬프트 캐시가 산다
        adapter = _make_adapter()
        adapter.handle_message = AsyncMock()
        prompts = []
        for _ in range(2):
            await adapter._handle_relay_message(self._shared_payload(work_items=[self._ISSUE]))
            prompts.append(adapter.handle_message.call_args[0][0].channel_prompt)
        assert prompts[0] == prompts[1]

    def test_work_item_prompt_lists_several_and_skips_branch_rule_for_pr_only(self):
        from skytower_plugin.adapter import _work_item_prompt
        pr = {"repo": "acme/web", "type": "pr", "number": 130, "title": "로그인 고침", "url": "https://github.com/acme/web/pull/130"}
        both = _work_item_prompt([self._ISSUE, pr])
        assert both.startswith("이 방은 아래 GitHub 작업을 처리하는 방입니다.")
        assert "- 이슈 GitHub acme/web#123" in both and "- PR GitHub acme/web#130" in both
        assert "`Fixes acme/web#123`" in both, "the branch rule follows the issue"
        only_pr = _work_item_prompt([pr])
        assert only_pr == "이 방은 GitHub acme/web#130 「로그인 고침」(https://github.com/acme/web/pull/130) 을 처리하는 방입니다."

    def test_bad_work_items_add_nothing(self):
        from skytower_plugin.adapter import _work_item_prompt
        assert _work_item_prompt(None) is None
        assert _work_item_prompt("acme/web#1") is None
        assert _work_item_prompt([]) is None
        assert _work_item_prompt([{"repo": "", "number": 1}, {"repo": "acme/web", "number": "x"}, "junk"]) is None

    @pytest.mark.asyncio
    async def test_unmentioned_shared_message_is_dropped(self):
        adapter = _make_adapter()
        adapter.handle_message = AsyncMock()
        await adapter._handle_relay_message(self._shared_payload(mentioned=False, content="점심 뭐 먹지"))
        adapter.handle_message.assert_not_called()

    @pytest.mark.asyncio
    async def test_unmentioned_message_is_delivered_when_mention_only_is_off(self):
        # 조직 워크스페이스의 1:1 방(direct)과 "멘션 없이 응답" 방: relay 는 mention_only=false 로 전달한다.
        # mentioned=false 라고 버리면 relay 는 전달했다고 하는데 에이전트는 영영 답하지 않는다.
        adapter = _make_adapter()
        adapter.handle_message = AsyncMock()
        await adapter._handle_relay_message(self._shared_payload(mentioned=False, mention_only=False, content="현재 작업 폴더 알려줘"))
        adapter.handle_message.assert_called_once()
        assert adapter.handle_message.call_args.args[0].text == "현재 작업 폴더 알려줘"

    @pytest.mark.asyncio
    async def test_unmentioned_message_without_mention_only_field_is_delivered(self):
        # 옛 relay 가 mention_only 를 싣지 않으면 relay 의 게이팅을 믿고 받는다 (버리는 쪽이 더 나쁘다).
        adapter = _make_adapter()
        adapter.handle_message = AsyncMock()
        payload = self._shared_payload(mentioned=False, content="안녕")
        del payload["mention_only"]
        await adapter._handle_relay_message(payload)
        adapter.handle_message.assert_called_once()

    @pytest.mark.asyncio
    async def test_replies_and_chunks_target_the_room(self):
        adapter = _make_adapter()
        adapter._sio = AsyncMock()
        adapter._sio.connected = True
        adapter._relay_capabilities = {}

        await adapter.send("skytower:testAgentId:conv:40", "답")
        adapter._sio.emit.assert_called_with(
            "message_done", {"content": "답", "type": "text", "target_conversation_id": 40}
        )
        await adapter.send_chunk("부분", chat_id="skytower:testAgentId:conv:40")
        adapter._sio.emit.assert_called_with("message_chunk", {"text": "부분", "target_conversation_id": 40})

    @pytest.mark.asyncio
    async def test_get_chat_info_for_a_room(self):
        adapter = _make_adapter()
        info = await adapter.get_chat_info("skytower:testAgentId:conv:40")
        assert info["type"] == "group"
        assert "40" in info["name"]

    def test_parse_chat_id(self):
        from skytower_plugin.adapter import _parse_chat_id

        assert _parse_chat_id("skytower:a:7:3") == (7, 3)
        assert _parse_chat_id("skytower:a:7") == (7, None)
        assert _parse_chat_id("skytower:a:conv:40") == (None, 40)
        assert _parse_chat_id("garbage") == (None, None)


class TestStatusThreadTarget:
    """스레드 안의 요청을 처리하는 동안 보내는 메시지(상태 포함)는 그 스레드를 달고 나간다."""

    @pytest.mark.asyncio
    async def test_send_carries_thread_of_the_message_being_processed(self):
        import asyncio

        adapter = _make_adapter()
        adapter._sio = AsyncMock(); adapter._sio.connected = True; adapter._relay_capabilities = {}
        sent = []

        async def turn(event):
            async def run():
                await adapter.send("skytower:testAgentId:7:3", "💻 Running npm install")
                await adapter.send("skytower:testAgentId:7:3", "끝", reply_to="9")
            sent.append(asyncio.create_task(run()))

        adapter.handle_message = turn
        await adapter._handle_relay_message({
            "direction": "outbound", "type": "text", "content": "설치해줘", "user_id": 7,
            "conversation_id": 3, "id": 9, "thread_root_id": 5,
            "thread_root": {"id": 5, "content": "루트", "direction": "outbound", "user_name": "홍길동"},
        })
        await asyncio.gather(*sent)
        payloads = [c.args[1] for c in adapter._sio.emit.call_args_list if c.args[0] == "message_done"]
        assert len(payloads) == 2
        assert all(p["target_thread_root_id"] == 5 and p["target_conversation_id"] == 3 for p in payloads)
        assert payloads[1]["reply_to_id"] == 9

    @pytest.mark.asyncio
    async def test_body_message_has_no_thread_target(self):
        import asyncio

        adapter = _make_adapter()
        adapter._sio = AsyncMock(); adapter._sio.connected = True; adapter._relay_capabilities = {}
        tasks = []

        async def turn(event):
            tasks.append(asyncio.create_task(adapter.send("skytower:testAgentId:7:3", "상태")))

        adapter.handle_message = turn
        await adapter._handle_relay_message({
            "direction": "outbound", "type": "text", "content": "본문 질문", "user_id": 7, "conversation_id": 3, "id": 10,
        })
        await asyncio.gather(*tasks)
        payload = adapter._sio.emit.call_args_list[-1].args[1]
        assert "target_thread_root_id" not in payload


class TestThreadContext:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("reply", ["yes", "Yes", " ok ", "approve", "no", "/approve", "/deny always", "👍"])
    async def test_approval_words_and_slash_commands_keep_bare_text(self, reply):
        # 스레드 안에서 친 "yes" 가 승인으로 먹으려면 원문 맥락을 붙이면 안 된다
        adapter = _make_adapter()
        adapter.handle_message = AsyncMock()
        await adapter._handle_relay_message({
            "direction": "outbound", "type": "text", "content": reply, "user_id": 7,
            "conversation_id": 3, "id": 9, "thread_root_id": 5,
            "thread_root": {"id": 5, "content": "git pull 해줘", "direction": "outbound", "user_name": "홍길동"},
        })
        assert adapter.handle_message.call_args[0][0].text == reply.strip()

    @pytest.mark.asyncio
    async def test_thread_root_is_prepended_to_the_message(self):
        adapter = _make_adapter()
        adapter.handle_message = AsyncMock()
        await adapter._handle_relay_message({
            "direction": "outbound", "type": "text", "content": "이 포스트를 정리해줘",
            "user_id": 7, "conversation_id": 3, "id": 60, "thread_root_id": 40,
            "reply_to": {"id": 40, "direction": "inbound", "type": "text", "user_name": None, "content": "각 단계별 칸반 카드"},
            "thread_root": {"id": 40, "direction": "inbound", "type": "text", "user_name": None,
                            "content": "각 단계별 칸반 카드를 작성했습니다. [1] 최신 AI 트렌드 정보 수집 ...", "truncated": False},
        })
        event = adapter.handle_message.call_args[0][0]
        assert "각 단계별 칸반 카드를 작성했습니다." in event.text
        assert event.text.rstrip().endswith("이 포스트를 정리해줘")
        assert "당신(에이전트)이 쓴 글" in event.text
        # 전문을 붙였으니 같은 글을 가리키는 포인터는 지운다
        assert event.reply_to_message_id is None
        assert event.reply_to_text is None

    @pytest.mark.asyncio
    async def test_explicit_quote_inside_a_thread_is_kept(self):
        adapter = _make_adapter()
        adapter.handle_message = AsyncMock()
        await adapter._handle_relay_message({
            "direction": "outbound", "type": "text", "content": "그 부분 다시",
            "user_id": 7, "conversation_id": 3, "id": 61, "thread_root_id": 40,
            "reply_to": {"id": 55, "direction": "inbound", "type": "text", "user_name": None, "content": "두 번째 방법은"},
            "thread_root": {"id": 40, "direction": "inbound", "type": "text", "user_name": None, "content": "루트 글", "truncated": False},
        })
        event = adapter.handle_message.call_args[0][0]
        assert "루트 글" in event.text
        assert event.reply_to_message_id == "55"
        assert event.reply_to_text == "두 번째 방법은"

    @pytest.mark.asyncio
    async def test_no_thread_root_leaves_text_untouched(self):
        adapter = _make_adapter()
        adapter.handle_message = AsyncMock()
        await adapter._handle_relay_message({
            "direction": "outbound", "type": "text", "content": "본문 메시지",
            "user_id": 7, "conversation_id": 3, "id": 62,
        })
        event = adapter.handle_message.call_args[0][0]
        assert event.text == "본문 메시지"


# ---------------------------------------------------------------------------
# Conversation titles (skytower #10)
# ---------------------------------------------------------------------------

class TestConversationTitle:
    """relay 가 title_wanted 를 붙인 첫 메시지에만 제목을 만들어 conversation_title 로 보낸다."""

    def _payload(self, **over):
        base = {
            "direction": "outbound", "type": "text", "content": "@Hermes 로그인 버튼이 모바일에서 안 눌려요",
            "user_id": 7, "conversation_id": 3, "id": 70, "title_wanted": True,
        }
        base.update(over)
        return base

    def _adapter(self):
        adapter = _make_adapter()
        adapter.handle_message = AsyncMock()
        adapter._sio = AsyncMock()
        adapter._sio.connected = True
        return adapter

    async def _run(self, adapter, payload, generate):
        with patch("agent.title_generator.generate_title", generate):
            await adapter._handle_relay_message(payload)
            for task in list(adapter._title_tasks):
                await task

    @pytest.mark.asyncio
    async def test_emits_generated_title(self):
        adapter = self._adapter()
        generate = MagicMock(return_value="Fix mobile login button")
        await self._run(adapter, self._payload(), generate)
        generate.assert_called_once_with("로그인 버튼이 모바일에서 안 눌려요")
        adapter._sio.emit.assert_any_call("conversation_title", {"conversation_id": 3, "title": "Fix mobile login button"})
        adapter.handle_message.assert_called_once()

    @pytest.mark.asyncio
    async def test_skipped_without_title_wanted(self):
        adapter = self._adapter()
        generate = MagicMock(return_value="Should not happen")
        await self._run(adapter, self._payload(title_wanted=None), generate)
        generate.assert_not_called()
        assert not any(c.args[0] == "conversation_title" for c in adapter._sio.emit.call_args_list)
        adapter.handle_message.assert_called_once()

    @pytest.mark.asyncio
    async def test_model_declines_or_fails_quietly(self):
        for generate in (MagicMock(return_value=None), MagicMock(side_effect=RuntimeError("provider down"))):
            adapter = self._adapter()
            await self._run(adapter, self._payload(), generate)
            generate.assert_called_once()
            assert not any(c.args[0] == "conversation_title" for c in adapter._sio.emit.call_args_list)
            adapter.handle_message.assert_called_once()

    @pytest.mark.asyncio
    async def test_mention_only_message_is_not_titled(self):
        adapter = self._adapter()
        generate = MagicMock(return_value="x")
        await self._run(adapter, self._payload(content="@Hermes"), generate)
        generate.assert_not_called()


# ---------------------------------------------------------------------------
# Host resource info in heartbeat (skytower #75)
# ---------------------------------------------------------------------------

class TestHostMetrics:
    """하트비트에 에이전트 PC 자원 현황(host) 이 실린다. 기존 퍼센트 키는 그대로."""

    def test_parse_nvidia_smi_sample_line(self):
        from skytower_plugin.adapter import _parse_nvidia_smi
        gpus = _parse_nvidia_smi("NVIDIA GeForce RTX 4090, 12, 24564, 1024\n")
        assert gpus == [{
            "name": "NVIDIA GeForce RTX 4090",
            "utilization_percent": 12.0,
            "memory_total_bytes": 24564 * 1024 * 1024,
            "memory_used_bytes": 1024 * 1024 * 1024,
        }]

    def test_parse_nvidia_smi_multiple_and_na(self):
        from skytower_plugin.adapter import _parse_nvidia_smi
        gpus = _parse_nvidia_smi("GPU A, 5, 8192, 100\n\nGPU B, [N/A], [N/A], [N/A]\n")
        assert [g["name"] for g in gpus] == ["GPU A", "GPU B"]
        assert gpus[1]["utilization_percent"] is None and gpus[1]["memory_total_bytes"] is None
        assert _parse_nvidia_smi("") == []

    def test_metrics_shape_and_backward_compat(self):
        adapter = _make_adapter()
        with patch("skytower_plugin.adapter._run_nvidia_smi", return_value=None):
            payload = adapter._collect_metrics()
        for key in ("cpu", "mem", "disk", "agent_type"):
            assert key in payload
        assert payload["agent_type"] == "hermes"
        host = payload["host"]
        assert set(host) >= {"hostname", "os", "arch", "python", "cpu", "memory", "disk", "gpus", "sampled_at"}
        assert set(host["cpu"]) == {"model", "cores_physical", "cores_logical", "percent", "freq_mhz"}
        assert set(host["memory"]) == {"total_bytes", "used_bytes", "percent"}
        assert set(host["disk"]) == {"path", "total_bytes", "used_bytes", "percent"}
        assert host["memory"]["total_bytes"] > 0
        assert host["gpus"] == []
        assert host["sampled_at"].endswith("+00:00")
        # 정적 값은 한 번만 수집해 둔다
        assert adapter._host_static is not None and adapter._host_static["cpu_model"] == host["cpu"]["model"]

    def test_missing_nvidia_smi_is_quiet_and_not_retried(self):
        adapter = _make_adapter()
        with patch("skytower_plugin.adapter._run_nvidia_smi", return_value=None) as run:
            assert adapter._collect_gpus() == []
            assert adapter._collect_gpus() == []
            assert run.call_count == 1, "실패 뒤 10분 동안은 다시 띄우지 않는다"
        assert adapter._gpu_probe_failed_at > 0

    def test_gpu_rows_when_nvidia_smi_present(self):
        adapter = _make_adapter()
        with patch("skytower_plugin.adapter._run_nvidia_smi", return_value="NVIDIA RTX A6000, 40, 49140, 2048"):
            gpus = adapter._collect_gpus()
        assert gpus[0]["name"] == "NVIDIA RTX A6000" and gpus[0]["utilization_percent"] == 40.0
        assert adapter._gpu_probe_failed_at == 0.0

    @pytest.mark.asyncio
    async def test_async_collection_never_raises(self):
        adapter = _make_adapter()
        with patch.object(adapter, "_collect_metrics", side_effect=RuntimeError("boom")):
            payload = await adapter._collect_metrics_async()
        assert payload["agent_type"] == "hermes" and "host" not in payload


class TestPeerContext:
    """한 방에 에이전트 여럿 (skytower ADR 0006): relay 의 peer_context 를 본문 앞에 참고용으로 붙인다."""

    def test_formatter_lists_agents_and_people(self):
        from skytower_plugin.adapter import _with_peer_context
        out = _with_peer_context("지금까지 요약해줘", [
            {"direction": "inbound", "agent_name": "Bamsil", "content": "목차를 넣었습니다"},
            {"direction": "outbound", "user_name": "Bob", "content": "@밤실 마무리해", "truncated": True},
            {"direction": "inbound", "agent_name": None, "content": "   "},
        ])
        assert out.startswith("[그동안 오간 대화]")
        assert "[Bamsil(에이전트)] 목차를 넣었습니다" in out
        assert "[Bob] (앞부분만) @밤실 마무리해" in out
        assert out.endswith("--- 지금 온 메시지 ---\n지금까지 요약해줘")
        assert "참고만 하고" in out

    def test_formatter_without_usable_items_returns_text(self):
        from skytower_plugin.adapter import _with_peer_context
        assert _with_peer_context("hi", [{"direction": "inbound", "content": ""}, "junk"]) == "hi"

    @pytest.mark.asyncio
    async def test_relay_message_prepends_peer_context_inside_thread_root(self):
        adapter = _make_adapter()
        adapter.handle_message = AsyncMock()
        await adapter._handle_relay_message({
            "direction": "outbound", "type": "text", "content": "요약해줘", "user_id": 7,
            "conversation_id": 3, "id": 9, "thread_root_id": 5,
            "thread_root": {"id": 5, "content": "문서 정리", "direction": "outbound", "user_name": "홍길동"},
            "peer_context": [{"direction": "inbound", "agent_name": "Bamsil", "content": "목차를 넣었습니다"}],
        })
        text = adapter.handle_message.call_args[0][0].text
        assert text.startswith("[스레드 답글]"), "root context wraps the outside"
        assert "[그동안 오간 대화]" in text and "[Bamsil(에이전트)] 목차를 넣었습니다" in text
        assert text.endswith("--- 지금 온 메시지 ---\n요약해줘")

    @pytest.mark.asyncio
    async def test_control_replies_skip_peer_context(self):
        adapter = _make_adapter()
        adapter.handle_message = AsyncMock()
        await adapter._handle_relay_message({
            "direction": "outbound", "type": "text", "content": "/approve", "user_id": 7,
            "conversation_id": 3, "id": 9,
            "peer_context": [{"direction": "inbound", "agent_name": "Bamsil", "content": "x"}],
        })
        assert adapter.handle_message.call_args[0][0].text == "/approve"
