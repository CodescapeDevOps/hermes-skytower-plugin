"""git_guard: 에이전트의 git 이 인증 창에서 멈추지 않게 하는 환경과 실패 안내 훅 (skytower #168)."""
import sys
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from gateway.config import PlatformConfig
from skytower_plugin import git_guard as gg

GUARD_NAMES = {"GIT_TERMINAL_PROMPT", "GCM_INTERACTIVE", "GIT_ASKPASS", "SSH_ASKPASS"}


@pytest.fixture(autouse=True)
def _reset_active(monkeypatch):
    monkeypatch.setattr(gg, "_active", False)
    yield


# ---------------------------------------------------------------------------
# 환경 넣기
# ---------------------------------------------------------------------------

class TestApplyEnv:
    def test_sets_all_values(self):
        env = {"PATH": "/bin"}
        changed = gg.apply_env(env)
        assert set(changed) == GUARD_NAMES
        assert env["GIT_TERMINAL_PROMPT"] == "0"
        assert env["GCM_INTERACTIVE"] == "never"
        assert env["GIT_ASKPASS"] == "" and env["SSH_ASKPASS"] == ""
        assert env["PATH"] == "/bin"
        assert gg.is_active()

    def test_existing_askpass_kept(self):
        env = {"GIT_ASKPASS": "/usr/local/bin/token-helper", "SSH_ASKPASS": "/usr/bin/ksshaskpass"}
        changed = gg.apply_env(env)
        assert env["GIT_ASKPASS"] == "/usr/local/bin/token-helper"
        assert env["SSH_ASKPASS"] == "/usr/bin/ksshaskpass"
        assert set(changed) == {"GIT_TERMINAL_PROMPT", "GCM_INTERACTIVE"}

    def test_prompt_values_overridden(self):
        env = {"GIT_TERMINAL_PROMPT": "1", "GCM_INTERACTIVE": "always"}
        gg.apply_env(env)
        assert env["GIT_TERMINAL_PROMPT"] == "0"
        assert env["GCM_INTERACTIVE"] == "never"

    @pytest.mark.parametrize("value", ["0", "false", "No", " off "])
    def test_switch_off_changes_nothing(self, value):
        env = {"SKYTOWER_GIT_PROMPT_GUARD": value}
        assert gg.apply_env(env) == []
        assert env == {"SKYTOWER_GIT_PROMPT_GUARD": value}
        assert not gg.is_active()

    @pytest.mark.parametrize("value", ["", "1", "true"])
    def test_switch_on_values(self, value):
        env = {"SKYTOWER_GIT_PROMPT_GUARD": value}
        assert set(gg.apply_env(env)) == GUARD_NAMES

    def test_idempotent(self):
        env = {}
        gg.apply_env(env)
        snapshot = dict(env)
        assert gg.apply_env(env) == []
        assert env == snapshot
        assert gg.is_active()


# ---------------------------------------------------------------------------
# 실패 안내 훅
# ---------------------------------------------------------------------------

AUTH_OUTPUTS = [
    "fatal: could not read Username for 'https://github.com': terminal prompts disabled",
    "fatal: could not read Password for 'https://x@github.com': No such device or address",
    "fatal: Cannot prompt because user interactivity has been disabled.",
    "remote: Invalid username or password.\nfatal: Authentication failed for 'https://github.com/o/r.git/'",
    "remote: HTTP Basic: Access denied\nfatal: Authentication failed for 'https://gitlab.com/o/r.git/'",
    "error: unable to get password from user",
    "fatal: unable to access 'https://github.com/o/r.git/': The requested URL returned error: 403",
    "git@github.com: Permission denied (publickey).\nfatal: Could not read from remote repository.",
    "Host key verification failed.\nfatal: Could not read from remote repository.",
    "remote: Repository not found.\nfatal: repository 'https://github.com/o/private.git/' not found",
]


def _hook(command="git pull", output="", returncode=128):
    return gg.on_transform_terminal_output(
        command=command, output=output, returncode=returncode,
        task_id="t1", env_type="local", tool_call_id="c1")


class TestAuthNote:
    @pytest.fixture(autouse=True)
    def _active(self, monkeypatch):
        monkeypatch.setattr(gg, "_active", True)

    @pytest.mark.parametrize("output", AUTH_OUTPUTS)
    def test_note_appended(self, output):
        out = _hook(output=output + "\n")
        assert out is not None
        assert out.startswith(output)
        assert out.endswith(gg.AUTH_NOTE)
        assert "gh auth login" in out and "gh auth setup-git" in out

    def test_compound_command(self):
        assert _hook(command="cd /work/repo && git fetch origin", output=AUTH_OUTPUTS[0]) is not None

    def test_success_untouched(self):
        assert _hook(output=AUTH_OUTPUTS[0], returncode=0) is None

    def test_running_background_process_untouched(self):
        assert _hook(output=AUTH_OUTPUTS[0], returncode=None) is None

    def test_non_git_command_untouched(self):
        assert _hook(command="curl -f https://example.com/x",
                     output="curl: (22) The requested URL returned error: 403", returncode=22) is None

    def test_word_containing_git_is_not_git(self):
        assert _hook(command="python digits.py", output="Authentication failed", returncode=1) is None

    def test_other_git_failure_untouched(self):
        assert _hook(output="CONFLICT (content): Merge conflict in a.txt", returncode=1) is None

    def test_not_appended_twice(self):
        once = _hook(output=AUTH_OUTPUTS[0])
        assert _hook(output=once) is None

    def test_inactive_process_untouched(self, monkeypatch):
        monkeypatch.setattr(gg, "_active", False)
        assert _hook(output=AUTH_OUTPUTS[0]) is None

    def test_odd_arguments_ignored(self):
        assert gg.on_transform_terminal_output(command=None, output=None, returncode=1) is None
        assert _hook(output=AUTH_OUTPUTS[0], returncode=True) is None


def test_register_adds_transform_hook():
    from skytower_plugin.adapter import register
    ctx = MagicMock()
    register(ctx)
    calls = {c.args[0]: c.args[1] for c in ctx.register_hook.call_args_list}
    assert calls.get("transform_terminal_output") is gg.on_transform_terminal_output


# ---------------------------------------------------------------------------
# 어댑터: connect() 가 막기를 켠다
# ---------------------------------------------------------------------------

def _make_adapter():
    from skytower_plugin.adapter import SkyTowerAdapter
    return SkyTowerAdapter(PlatformConfig(
        enabled=True, extra={"token": "testAgentId:testRawToken", "url": "http://localhost:4000"}))


def _fake_socketio():
    client = MagicMock()
    client.connect = AsyncMock(side_effect=ConnectionError("no relay in tests"))
    module = MagicMock()
    module.AsyncClient.return_value = client
    return module


class TestConnectAppliesGuard:
    @pytest.mark.asyncio
    async def test_connect_applies_guard(self):
        adapter = _make_adapter()
        with patch.dict(sys.modules, {"socketio": _fake_socketio()}), \
                patch.object(gg, "apply_env", return_value=["GIT_TERMINAL_PROMPT"]) as apply_env:
            assert await adapter.connect() is False
        apply_env.assert_called_once_with()

    @pytest.mark.asyncio
    async def test_guard_failure_does_not_block_connect(self):
        adapter = _make_adapter()
        fake = _fake_socketio()
        with patch.dict(sys.modules, {"socketio": fake}), \
                patch.object(gg, "apply_env", side_effect=RuntimeError("boom")):
            await adapter.connect()
        fake.AsyncClient.return_value.connect.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_no_url_skips_guard(self):
        from skytower_plugin.adapter import SkyTowerAdapter
        adapter = SkyTowerAdapter(PlatformConfig(enabled=True, extra={"token": "a:b"}))
        adapter._relay_url = ""
        with patch.object(gg, "apply_env") as apply_env:
            assert await adapter.connect() is False
        apply_env.assert_not_called()
