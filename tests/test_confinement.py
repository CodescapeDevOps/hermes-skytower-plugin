"""공유 방 도구 제한: 소유자가 정한 권한(files·commands)과 작업 폴더 (skytower ADR 0019)."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from skytower_plugin import confinement as c


@pytest.fixture(autouse=True)
def _clean_state(monkeypatch):
    c._policy_by_session_key.clear()
    c._policy_by_session_id.clear()
    monkeypatch.setattr(c, "_session_store", None)
    monkeypatch.setattr(c, "_pin_cwd", lambda *a, **k: None)
    yield
    c._policy_by_session_key.clear()
    c._policy_by_session_id.clear()


def _store(mapping):
    """세션 id → 세션 키 를 돌려주는 가짜 세션 스토어."""
    return SimpleNamespace(lookup_by_session_id=lambda sid: SimpleNamespace(session_key=mapping.get(sid)))


CLOSED = c.RoomPolicy(workdir=None, files=False, commands=False)
FILES_ONLY = c.RoomPolicy(workdir=None, files=True, commands=False)
OPEN_IN_FOLDER = c.RoomPolicy(workdir="D:/work/acme", files=True, commands=True)


def _blocked(verdict, need=None):
    assert verdict is not None and verdict["action"] == "block"
    if need:
        assert need in verdict["message"]
    return verdict


class TestPolicyFrom:
    def test_personal_room_has_no_permission_limits(self):
        p = c.policy_from(None, None)
        assert p.files and p.commands and not p.restricted

    def test_shared_room_without_permissions_is_closed(self):
        # relay 의 기본값과 같다: 공유 방은 파일·명령 끔. 모르는 것은 닫는다.
        for perms in ({}, {"chat": True}, "garbage"):
            p = c.policy_from(None, perms)
            assert not p.files and not p.commands and p.restricted

    def test_commands_on_without_folder_is_unrestricted(self):
        assert not c.policy_from("  ", {"files": False, "commands": True}).restricted

    def test_remember_keeps_only_restricted_policies(self):
        c.remember("k-personal", None, None)
        c.remember("k-open", None, {"files": True, "commands": True})
        c.remember("k-closed", None, {"chat": True})
        c.remember("k-folder", "D:/work/acme", {"commands": True})
        assert set(c._policy_by_session_key) == {"k-closed", "k-folder"}
        c.remember("k-closed", None, None)  # 같은 세션이 개인 방 규칙으로 바뀌면 지운다
        assert "k-closed" not in c._policy_by_session_key


class TestCheckPermission:
    @pytest.mark.parametrize("tool", sorted(c.SAFE_TOOLS))
    def test_safe_tools_run_in_a_closed_room(self, tool):
        assert c.check_permission(tool, {}, CLOSED) is None

    @pytest.mark.parametrize("tool,args", [
        ("terminal", {"command": "ls"}),
        ("execute_code", {"code": "print(1)"}),
        ("write_file", {"path": "a.txt", "content": "x"}),
        ("patch", {"path": "a.txt"}),
        ("process_manage", {}),
        ("browser_navigate", {"url": "https://example.com"}),
        ("browser_vault_fill", {}),
        ("computer_use", {}),
        ("ha_call_service", {}),
        ("manage_connections", {}),
        ("memory", {"action": "add"}),
        ("session_search", {"query": "x"}),
        ("skill_manage", {}),
        ("delegate_task", {}),
        ("mcp_gmail_send", {}),            # MCP — 소유자의 연결된 계정
        ("brand_new_tool", {}),            # 처음 보는 도구는 닫는다
    ])
    def test_everything_else_needs_commands(self, tool, args):
        _blocked(c.check_permission(tool, args, CLOSED), "명령 실행")
        _blocked(c.check_permission(tool, args, FILES_ONLY), "명령 실행")

    @pytest.mark.parametrize("tool", ["read_file", "search_files"])
    def test_file_reads_need_files(self, tool):
        _blocked(c.check_permission(tool, {"path": "x"}, CLOSED), "파일 읽기")
        assert c.check_permission(tool, {"path": "x"}, FILES_ONLY) is None

    def test_vision_on_urls_and_room_uploads_is_always_fine(self, monkeypatch, tmp_path):
        cache = tmp_path / "cache" / "images"
        monkeypatch.setattr(c, "_media_cache_dirs", lambda: [str(cache)])
        assert c.check_permission("vision_analyze", {"image_url": "https://x/y.png"}, CLOSED) is None
        assert c.check_permission("vision_analyze", {"image_url": str(cache / "img_1.png")}, CLOSED) is None
        assert c.check_permission("video_analyze", {"video_url": "data:video/mp4;base64,AA"}, CLOSED) is None

    def test_vision_on_owner_files_needs_files(self, monkeypatch, tmp_path):
        monkeypatch.setattr(c, "_media_cache_dirs", lambda: [str(tmp_path / "cache")])
        _blocked(c.check_permission("vision_analyze", {"image_url": "C:/Users/alice/Pictures/id.png"}, CLOSED), "파일 읽기")
        assert c.check_permission("vision_analyze", {"image_url": "C:/Users/alice/Pictures/id.png"}, FILES_ONLY) is None
        # 캐시 밖으로 빠져나가는 경로는 첨부가 아니다
        _blocked(c.check_permission("vision_analyze", {"image_url": str(tmp_path / "cache" / ".." / "secret.png")}, CLOSED))

    def test_commands_open_everything_except_spawning_in_a_confined_room(self):
        assert c.check_permission("terminal", {"command": "ls"}, OPEN_IN_FOLDER) is None
        assert c.check_permission("browser_vault_fill", {}, OPEN_IN_FOLDER) is None
        for tool in ("delegate_task", "cronjob_manage"):
            _blocked(c.check_permission(tool, {}, OPEN_IN_FOLDER), "작업 폴더")


class TestMediaPathConfinement:
    def test_local_media_path_must_stay_in_the_workdir(self, monkeypatch, tmp_path):
        monkeypatch.setattr(c, "_media_cache_dirs", lambda: [str(tmp_path / "cache")])
        _blocked(c.check_tool_call("vision_analyze", {"image_url": "C:/Users/alice/x.png"}, workdir="D:/work/acme", cwd="D:/work/acme"))
        assert c.check_tool_call("vision_analyze", {"image_url": "D:/work/acme/shot.png"}, workdir="D:/work/acme", cwd="D:/work/acme") is None
        assert c.check_tool_call("vision_analyze", {"image_url": "https://x/y.png"}, workdir="D:/work/acme", cwd="D:/work/acme") is None
        assert c.check_tool_call("vision_analyze", {"image_url": str(tmp_path / "cache" / "a.png")}, workdir="D:/work/acme", cwd="D:/work/acme") is None


class TestHook:
    def test_closed_shared_session_blocks_terminal(self, monkeypatch):
        c.remember("skytower:group:conv40", None, {"chat": True})
        monkeypatch.setattr(c, "_session_store", _store({"s1": "skytower:group:conv40"}))
        _blocked(c.on_pre_tool_call(tool_name="terminal", args={"command": "rm -rf ~"}, session_id="s1"), "명령 실행")
        assert c.on_pre_tool_call(tool_name="web_search", args={"query": "x"}, session_id="s1") is None

    def test_personal_session_is_untouched(self, monkeypatch):
        c.remember("skytower:dm:7:3", None, None)
        monkeypatch.setattr(c, "_session_store", _store({"s2": "skytower:dm:7:3"}))
        assert c.on_pre_tool_call(tool_name="terminal", args={"command": "ls"}, session_id="s2") is None

    def test_folder_check_still_applies_when_commands_are_on(self, monkeypatch):
        c.remember("skytower:group:conv41", "D:/work/acme", {"files": True, "commands": True})
        monkeypatch.setattr(c, "_session_store", _store({"s3": "skytower:group:conv41"}))
        monkeypatch.setattr(c, "_session_cwd", lambda tid, wd: "D:/work/acme")
        assert c.on_pre_tool_call(tool_name="terminal", args={"command": "ls src"}, session_id="s3") is None
        _blocked(c.on_pre_tool_call(tool_name="terminal", args={"command": "cat C:/Users/alice/.env"}, session_id="s3"), "작업 폴더")
        _blocked(c.on_pre_tool_call(tool_name="delegate_task", args={}, session_id="s3"), "작업 폴더")

    def test_permission_change_reaches_a_known_session(self, monkeypatch):
        # 이미 매핑된 세션 id 도 다음 메시지의 정책을 따른다 (pre_gateway_dispatch 가 다시 매핑한다)
        key = "skytower:group:conv42"
        c.remember(key, None, {"commands": False})
        monkeypatch.setattr(c, "_session_store", _store({"s4": key}))
        _blocked(c.on_pre_tool_call(tool_name="terminal", args={}, session_id="s4"))
        c.remember(key, None, {"commands": True})
        c._policy_by_session_id.pop("s4", None)  # on_pre_gateway_dispatch 가 하는 일
        assert c.on_pre_tool_call(tool_name="terminal", args={}, session_id="s4") is None

    def test_a_failing_check_blocks_instead_of_allowing(self, monkeypatch):
        # hermes 는 훅 예외를 무시하고 도구를 돌린다 — 정책이 걸린 세션에서는 막아야 한다
        c.remember("skytower:group:conv43", None, {"commands": False})
        monkeypatch.setattr(c, "_session_store", _store({"s5": "skytower:group:conv43"}))

        def boom(*a, **k):
            raise RuntimeError("x")
        monkeypatch.setattr(c, "check_permission", boom)
        _blocked(c.on_pre_tool_call(tool_name="web_search", args={}, session_id="s5"))


class TestAdapterWiring:
    def _payload(self, permissions, workdir="D:/work/acme"):
        return {
            "direction": "outbound", "type": "text", "content": "@Hermes 정리해줘",
            "user_id": 7, "user_name": "Alice", "conversation_id": 40, "id": 90,
            "shared": True, "mentioned": True, "mention_only": True,
            "project": {"id": 12, "name": "Acme", "workdir": workdir, "persona": "", "permissions": permissions},
            "participants": [{"id": 7, "name": "Alice"}],
        }

    def _adapter(self):
        from gateway.config import PlatformConfig
        from skytower_plugin.adapter import SkyTowerAdapter
        a = SkyTowerAdapter(PlatformConfig(enabled=True, extra={"token": "testAgentId:testRawToken", "url": "http://localhost:4000"}))
        a.handle_message = AsyncMock()
        return a

    @pytest.mark.asyncio
    async def test_shared_room_permissions_become_the_session_policy(self):
        a = self._adapter()
        await a._handle_relay_message(self._payload({"chat": True, "files": True, "commands": False}, workdir=None))
        policies = list(c._policy_by_session_key.values())
        assert policies == [c.RoomPolicy(workdir=None, files=True, commands=False)]
        prompt = a.handle_message.call_args[0][0].channel_prompt
        assert "명령 실행을 허용하지 않았습니다" in prompt

    @pytest.mark.asyncio
    async def test_closed_room_prompt_says_so_and_open_room_says_nothing(self):
        a = self._adapter()
        await a._handle_relay_message(self._payload({"chat": True}))
        assert "파일 읽기와 명령 실행을 허용하지 않았습니다" in a.handle_message.call_args[0][0].channel_prompt
        await a._handle_relay_message(self._payload({"chat": True, "files": True, "commands": True}))
        assert "허용하지 않았습니다" not in a.handle_message.call_args[0][0].channel_prompt

    @pytest.mark.asyncio
    async def test_personal_room_clears_the_policy(self):
        a = self._adapter()
        await a._handle_relay_message(self._payload({"chat": True}))
        assert c._policy_by_session_key
        await a._handle_relay_message({
            "direction": "outbound", "type": "text", "content": "안녕",
            "user_id": 7, "conversation_id": 3, "id": 1, "shared": False,
        })
        # 개인 방 세션에는 정책이 없다 (공유 방 세션의 것은 그대로)
        assert all("conv40" in k for k in c._policy_by_session_key)


    def _personal(self, **over):
        base = {"direction": "outbound", "type": "text", "content": "이 폴더 정리해줘",
                "user_id": 9, "user_name": "Carol", "conversation_id": 55, "id": 91, "shared": False}
        base.update(over)
        return base

    @pytest.mark.asyncio
    async def test_non_owner_personal_room_is_limited_like_a_closed_shared_room(self):
        # skytower ADR 0020: 예전 페어링으로 남은 친구(소유자 아님)의 개인 방에는 relay 가 top-level permissions 를 싣는다
        a = self._adapter()
        await a._handle_relay_message(self._personal(permissions={"chat": True, "files": False, "commands": False}))
        assert list(c._policy_by_session_key.values()) == [c.RoomPolicy(workdir=None, files=False, commands=False)]
        event = a.handle_message.call_args[0][0]
        assert event.source.chat_type == "dm", "still a personal (dm) session"
        assert "소유자가 아니어서 파일 읽기와 명령 실행이 꺼져" in event.channel_prompt
        key = next(iter(c._policy_by_session_key))
        c._session_store = _store({"s9": key})
        _blocked(c.on_pre_tool_call(tool_name="terminal", args={"command": "ls ~"}, session_id="s9"), "명령 실행")
        _blocked(c.on_pre_tool_call(tool_name="read_file", args={"path": "~/.env"}, session_id="s9"), "파일 읽기")
        assert c.on_pre_tool_call(tool_name="web_search", args={"query": "x"}, session_id="s9") is None

    @pytest.mark.asyncio
    async def test_owner_personal_room_stays_unlimited(self):
        a = self._adapter()
        await a._handle_relay_message(self._personal(permissions={"chat": True}))
        assert c._policy_by_session_key
        # 같은 방에 permissions 없이 오면(소유자) 제한이 풀린다
        await a._handle_relay_message(self._personal())
        assert not c._policy_by_session_key
        prompt = a.handle_message.call_args[0][0].channel_prompt
        assert not prompt or "소유자가 아니어서" not in prompt
