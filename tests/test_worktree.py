"""작업 방마다 작업 폴더 (skytower ADR 0022) — worktree.py 와 어댑터 연결.

worktree.py 는 임시 폴더의 진짜 git 저장소로 돌린다. 원격 ``https://github.com/acme/web.git`` 은 ``url.<path>.insteadOf`` 로
옆의 bare 저장소를 가리켜, 원격 주소는 GitHub 모양이면서 fetch·push 는 네트워크 없이 된다.
"""
import os
import shutil
import subprocess
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from gateway.config import PlatformConfig

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")

REMOTE = "https://github.com/acme/web.git"
GIT_ENV = {
    **os.environ,
    "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
    "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com",
    "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never",
}


def git(cwd, *args, check=True):
    proc = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, env=GIT_ENV)
    if check and proc.returncode != 0:
        raise AssertionError(f"git {' '.join(args)}: {proc.stderr}")
    return proc


def clone_as_github(origin: Path, dest: Path, remote: str = REMOTE) -> Path:
    git(dest.parent, "clone", "-q", origin.as_posix(), dest.name)
    git(dest, "remote", "set-url", "origin", remote)
    git(dest, "config", f"url.{origin.as_posix()}.insteadOf", remote)
    return dest


@pytest.fixture
def origin(tmp_path):
    seed = tmp_path / "seed"
    seed.mkdir()
    git(seed, "init", "-q", "-b", "main")
    (seed / "README.md").write_text("hello\n", encoding="utf-8")
    git(seed, "add", "README.md")
    git(seed, "commit", "-q", "-m", "first")
    bare = tmp_path / "origin.git"
    git(tmp_path, "clone", "-q", "--bare", seed.as_posix(), bare.name)
    return bare


@pytest.fixture
def base(tmp_path, origin):
    """프로젝트 작업 폴더 = acme/web 의 클론."""
    return clone_as_github(origin, tmp_path / "proj")


@pytest.fixture
def wt():
    from skytower_plugin import worktree
    return worktree


def spec(branch="issue-1-login", source="issue", repo="acme/web", number=1):
    return {"repo": repo, "branch": branch, "source": source, "number": number}


# ── worktree.py ─────────────────────────────────────────────────────────

class TestEnsure:
    def test_new_issue_worktree(self, wt, base):
        out = wt.ensure(str(base), spec())
        assert out.state == "ready", out
        assert (out.reused, out.base, out.base_stale) == ("none", "origin/main", False)
        assert out.path == str(base / ".worktrees" / "issue-1-login")
        assert out.repo_dir == str(base)
        assert os.path.isdir(out.local_path)
        assert git(out.local_path, "branch", "--show-current").stdout.strip() == "issue-1-login"
        # 추적 없이 만든다 — origin/main 을 upstream 으로 잡지 않는다
        assert git(base, "rev-parse", "--abbrev-ref", "issue-1-login@{upstream}", check=False).returncode != 0
        # 기본 폴더의 git status 에 .worktrees/ 가 나오지 않는다
        assert git(base, "status", "--porcelain").stdout == ""
        assert "/.worktrees/" in (base / ".git" / "info" / "exclude").read_text(encoding="utf-8")

    def test_again_reuses_the_folder(self, wt, base):
        first = wt.ensure(str(base), spec())
        again = wt.ensure(str(base), spec())
        assert (again.state, again.reused) == ("ready", "worktree")
        assert os.path.normcase(again.local_path) == os.path.normcase(first.local_path)
        exclude = (base / ".git" / "info" / "exclude").read_text(encoding="utf-8")
        assert exclude.count("/.worktrees/") == 1

    def test_branch_in_the_base_folder_fails(self, wt, base):
        git(base, "switch", "-q", "-c", "issue-2")
        out = wt.ensure(str(base), spec("issue-2"))
        assert (out.state, out.code) == ("failed", "branch_in_use")
        assert "issue-2" in out.message

    def test_folder_in_the_way_fails(self, wt, base):
        blocker = base / ".worktrees" / "issue-3"
        blocker.mkdir(parents=True)
        (blocker / "notes.txt").write_text("mine", encoding="utf-8")
        out = wt.ensure(str(base), spec("issue-3"))
        assert (out.state, out.code) == ("failed", "path_exists")
        assert (blocker / "notes.txt").exists(), "the folder is left alone"

    @pytest.mark.parametrize("bad", [
        spec("-x"), spec("a..b"), spec("a b"), spec(repo="not-a-repo"), spec(source="branch"), spec(""), {}, None,
    ])
    def test_bad_requests_fail(self, wt, base, bad):
        out = wt.ensure(str(base), bad)
        assert (out.state, out.code) == ("failed", "invalid_request")

    def test_unsupported_work_folders(self, wt, base, tmp_path):
        assert wt.ensure(str(tmp_path / "nope"), spec()).code == "work_folder_missing"
        (base / "src").mkdir()
        assert wt.ensure(str(base / "src"), spec()).code == "work_folder_inside_repo"
        assert wt.ensure(str(base), spec(repo="acme/other")).code == "repo_not_found"
        (tmp_path / "plain").mkdir()
        out = wt.ensure(str(tmp_path / "plain"), spec())
        assert (out.state, out.code) == ("unsupported", "repo_not_found")
        assert wt.ensure("", spec()).code == "no_work_folder"

    def test_finds_the_clone_below_the_work_folder(self, wt, origin, tmp_path):
        work = tmp_path / "work"
        work.mkdir()
        clone_as_github(origin, work / "another", remote="https://github.com/acme/other.git")
        clone_as_github(origin, work / "web")
        (work / "notes").mkdir()
        out = wt.ensure(str(work), spec())
        assert out.state == "ready", out
        assert out.repo_dir == str(work / "web")
        assert out.path == str(work / "web" / ".worktrees" / "issue-1-login")

    def test_fetch_failure_uses_what_the_pc_has(self, wt, base, tmp_path):
        # 원격은 여전히 acme/web 모양이지만 닿지 않는다
        git(base, "remote", "set-url", "origin", (tmp_path / "missing" / "acme" / "web.git").as_uri())
        out = wt.ensure(str(base), spec())
        assert (out.state, out.base, out.base_stale) == ("ready", "origin/main", True)

    def test_pr_branch_tracks_the_remote(self, wt, base):
        git(base, "switch", "-q", "-c", "feat/ship")
        (base / "ship.txt").write_text("ship\n", encoding="utf-8")
        git(base, "add", "ship.txt")
        git(base, "commit", "-q", "-m", "ship")
        git(base, "push", "-q", "origin", "feat/ship")
        git(base, "switch", "-q", "main")
        git(base, "branch", "-q", "-D", "feat/ship")
        git(base, "update-ref", "-d", "refs/remotes/origin/feat/ship")
        out = wt.ensure(str(base), spec("feat/ship", source="pr"))
        assert out.state == "ready", out
        assert out.path == str(base / ".worktrees" / "feat-ship")
        assert (out.reused, out.base, out.base_stale) == ("none", "origin/feat/ship", False)
        assert git(base, "rev-parse", "--abbrev-ref", "feat/ship@{upstream}").stdout.strip() == "origin/feat/ship"
        assert (Path(out.local_path) / "ship.txt").exists()

    def test_pr_branch_missing_on_the_remote_fails(self, wt, base):
        out = wt.ensure(str(base), spec("feat/none", source="pr"))
        assert (out.state, out.code) == ("failed", "base_not_found")


class TestRemove:
    def test_clean_worktree_is_removed_and_the_branch_kept(self, wt, base):
        out = wt.ensure(str(base), spec())
        assert wt.remove(out.repo_dir, out.path) == {"ok": True}
        assert not os.path.exists(out.local_path)
        assert git(base, "show-ref", "--verify", "--quiet", "refs/heads/issue-1-login", check=False).returncode == 0
        # 다시 시작하면 남은 브랜치로 만든다
        again = wt.ensure(str(base), spec())
        assert (again.state, again.reused) == ("ready", "branch")

    def test_dirty_worktree_is_kept(self, wt, base):
        out = wt.ensure(str(base), spec())
        (Path(out.local_path) / "draft.txt").write_text("wip", encoding="utf-8")
        (Path(out.local_path) / "README.md").write_text("changed\n", encoding="utf-8")
        assert wt.remove(out.repo_dir, out.path) == {"ok": False, "code": "dirty", "dirty_count": 2}
        assert os.path.isdir(out.local_path)

    def test_only_folders_under_worktrees(self, wt, base):
        assert wt.remove(str(base), str(base))["code"] == "refused"
        assert wt.remove(str(base), str(base / "src"))["code"] == "refused"
        assert wt.remove(str(base), str(base / ".worktrees" / ".." / "src"))["code"] == "refused"
        assert wt.remove(None, str(base))["code"] == "invalid_request"

    def test_not_a_worktree(self, wt, base, tmp_path):
        (base / ".worktrees" / "plain").mkdir(parents=True)
        assert wt.remove(str(base), str(base / ".worktrees" / "plain"))["code"] == "not_worktree"
        assert wt.remove(str(tmp_path / "gone"), str(tmp_path / "gone" / ".worktrees" / "x"))["code"] == "not_worktree"


class TestHelpers:
    @pytest.mark.parametrize("url", [
        "https://github.com/acme/web.git", "https://github.com/Acme/Web", "git@github.com:acme/web.git",
        "ssh://git@github.com/acme/web.git", "https://github.com/acme/web/",
    ])
    def test_url_matches(self, wt, url):
        assert wt.url_matches(url, "acme/web")

    @pytest.mark.parametrize("url", ["https://github.com/acme/webapp.git", "https://github.com/other/web.git", ""])
    def test_url_does_not_match(self, wt, url):
        assert not wt.url_matches(url, "acme/web")

    def test_relay_path_keeps_the_relay_notation(self, wt, tmp_path):
        local = tmp_path / "proj"
        inner = local / ".worktrees" / "issue-1"
        assert wt.relay_path("D:/work/acme", str(local), str(inner)) == "D:/work/acme/.worktrees/issue-1"
        assert wt.relay_path("D:\\work\\acme\\", str(local), str(inner)) == "D:\\work\\acme\\.worktrees\\issue-1"
        assert wt.relay_path("/home/u/acme/", str(local), str(local)) == "/home/u/acme"

    def test_folder_name(self, wt):
        assert wt.folder_name("feat/ship/it") == "feat-ship-it"

    def test_common_git_dir(self, wt, base):
        out = wt.ensure(str(base), spec())
        assert os.path.normcase(wt.common_git_dir(out.local_path)) == os.path.normcase(str(base / ".git"))
        assert wt.common_git_dir(str(base)) is None

    def test_switch(self, wt):
        assert wt.enabled({})
        assert not wt.enabled({"SKYTOWER_WORKTREE": "0"})
        assert not wt.enabled({"SKYTOWER_WORKTREE": "off"})

    def test_status_payload(self, wt):
        ready = wt.Outcome("ready", "b", path="D:/p/.worktrees/b", repo_dir="D:/p", local_path="x", reused="none", base="origin/main")
        assert ready.status(40) == {"conversation_id": 40, "state": "ready", "branch": "b", "path": "D:/p/.worktrees/b",
                                    "repo_dir": "D:/p", "reused": "none", "base": "origin/main", "base_stale": False}
        failed = wt.Outcome("failed", "b", "branch_in_use", "x" * 1000)
        assert failed.status(40) == {"conversation_id": 40, "state": "failed", "branch": "b", "code": "branch_in_use", "message": "x" * 400}


# ── 어댑터 ───────────────────────────────────────────────────────────────

def _make_adapter():
    from skytower_plugin.adapter import SkyTowerAdapter
    return SkyTowerAdapter(PlatformConfig(enabled=True, extra={"token": "testAgentId:testRawToken", "url": "http://localhost:4000"}))


def _payload(**over):
    base = {
        "direction": "outbound", "type": "text", "content": "@Hermes 시작", "user_id": 7, "user_name": "Alice",
        "conversation_id": 40, "id": 90, "shared": True, "mentioned": True, "mention_only": True,
        "project": {"id": 12, "name": "Acme", "kind": "shared", "workdir": "D:/work/acme", "base_workdir": "D:/work/acme",
                    "persona": "", "permissions": {"chat": True, "files": True, "commands": True}},
        "participants": [{"id": 7, "name": "Alice"}],
        "worktree": {"repo": "acme/web", "branch": "issue-5-login", "source": "issue", "number": 5},
    }
    base.update(over)
    return base


class TestAdapter:
    @pytest.fixture
    def adapter(self, monkeypatch):
        import skytower_plugin.adapter as mod
        adapter = _make_adapter()
        adapter.handle_message = AsyncMock()
        adapter._sio = MagicMock()
        adapter._sio.connected = True
        adapter._sio.call = AsyncMock(return_value={"ok": True})
        adapter._sio.emit = AsyncMock()
        remembered = []
        monkeypatch.setattr(mod.confinement, "remember", lambda key, workdir, perms: remembered.append(workdir))
        adapter.remembered = remembered
        return adapter

    def _statuses(self, adapter):
        return [c.args[1] for c in adapter._sio.call.call_args_list if c.args[0] == "worktree:status"]

    def test_heartbeat_announces_the_capability(self, adapter, monkeypatch):
        assert adapter._collect_metrics()["capabilities"]["worktree"] == {"version": 1}
        monkeypatch.setenv("SKYTOWER_WORKTREE", "0")
        assert "worktree" not in adapter._collect_metrics()["capabilities"]

    @pytest.mark.asyncio
    async def test_ready_room_works_in_its_worktree(self, adapter, monkeypatch, tmp_path):
        import skytower_plugin.adapter as mod
        calls = []

        def fake_ensure(base_workdir, spec_):
            calls.append((base_workdir, spec_["branch"]))
            return mod.room_worktree.Outcome("ready", "issue-5-login", path="D:/work/acme/.worktrees/issue-5-login",
                                             repo_dir="D:/work/acme", local_path=str(tmp_path), reused="none", base="origin/main")
        monkeypatch.setattr(mod.room_worktree, "ensure", fake_ensure)
        await adapter._handle_relay_message(_payload())
        assert calls == [("D:/work/acme", "issue-5-login")]
        event = adapter.handle_message.call_args[0][0]
        assert "`D:/work/acme/.worktrees/issue-5-login`" in event.channel_prompt
        assert "브랜치 `issue-5-login`" in event.channel_prompt
        assert adapter.remembered == ["D:/work/acme/.worktrees/issue-5-login"]
        assert [s["state"] for s in self._statuses(adapter)] == ["creating", "ready"]
        assert self._statuses(adapter)[1]["path"] == "D:/work/acme/.worktrees/issue-5-login"

        # 다음 메시지: 폴더가 그대로면 git 을 부르지 않고, 같은 상태를 다시 알리지 않는다
        await adapter._handle_relay_message(_payload(id=91))
        assert len(calls) == 1
        assert len(self._statuses(adapter)) == 2
        assert adapter.remembered[-1] == "D:/work/acme/.worktrees/issue-5-login"

    @pytest.mark.asyncio
    async def test_two_messages_while_creating_run_git_once(self, adapter, monkeypatch, tmp_path):
        import asyncio
        import threading
        import skytower_plugin.adapter as mod
        calls = []
        gate = threading.Event()

        def slow_ensure(b, s):
            calls.append(b)
            gate.wait(5)
            return mod.room_worktree.Outcome("ready", "issue-5-login", path="D:/work/acme/.worktrees/issue-5-login",
                                             repo_dir="D:/work/acme", local_path=str(tmp_path), reused="none")
        monkeypatch.setattr(mod.room_worktree, "ensure", slow_ensure)
        first = asyncio.create_task(adapter._handle_relay_message(_payload()))
        second = asyncio.create_task(adapter._handle_relay_message(_payload(id=91)))
        await asyncio.sleep(0.05)
        gate.set()
        await asyncio.gather(first, second)
        assert len(calls) == 1
        assert adapter.handle_message.call_count == 2
        assert adapter.remembered == ["D:/work/acme/.worktrees/issue-5-login"] * 2

    @pytest.mark.asyncio
    async def test_failure_stops_the_message_and_answers_in_the_room(self, adapter, monkeypatch):
        import skytower_plugin.adapter as mod
        monkeypatch.setattr(mod.room_worktree, "ensure", lambda b, s: mod.room_worktree.Outcome(
            "failed", "issue-5-login", "branch_in_use", "브랜치 `issue-5-login` 가 `D:/work/acme` 에 체크아웃돼 있습니다."))
        await adapter._handle_relay_message(_payload(thread_root_id=88))
        adapter.handle_message.assert_not_called()
        assert adapter.remembered == []
        done = [c.args[1] for c in adapter._sio.emit.call_args_list if c.args[0] == "message_done"]
        assert len(done) == 1
        assert done[0]["target_conversation_id"] == 40
        assert done[0]["reply_to_id"] == 90
        assert done[0]["target_thread_root_id"] == 88
        assert "체크아웃돼 있습니다" in done[0]["content"]
        assert self._statuses(adapter)[-1] == {"conversation_id": 40, "state": "failed", "branch": "issue-5-login",
                                               "code": "branch_in_use", "message": "브랜치 `issue-5-login` 가 `D:/work/acme` 에 체크아웃돼 있습니다."}

    @pytest.mark.asyncio
    async def test_unsupported_keeps_the_shared_folder_quietly(self, adapter, monkeypatch):
        import skytower_plugin.adapter as mod
        calls = []

        def fake_ensure(b, s):
            calls.append(b)
            return mod.room_worktree.Outcome("unsupported", "issue-5-login", "repo_not_found", "클론을 찾지 못했습니다.")
        monkeypatch.setattr(mod.room_worktree, "ensure", fake_ensure)
        await adapter._handle_relay_message(_payload())
        await adapter._handle_relay_message(_payload(id=91))
        assert adapter.handle_message.call_count == 2
        assert adapter.remembered == ["D:/work/acme", "D:/work/acme"]
        assert "worktree(브랜치" not in adapter.handle_message.call_args[0][0].channel_prompt
        assert len(calls) == 2, "checked again on the next message"
        assert [s["state"] for s in self._statuses(adapter)] == ["creating", "unsupported"], "no repeated reports"

    @pytest.mark.asyncio
    async def test_no_request_no_worktree(self, adapter, monkeypatch):
        import skytower_plugin.adapter as mod
        monkeypatch.setattr(mod.room_worktree, "ensure", MagicMock(side_effect=AssertionError("not called")))
        await adapter._handle_relay_message(_payload(worktree=None))
        await adapter._handle_relay_message(_payload(shared=False, worktree={"repo": "acme/web", "branch": "x", "source": "issue"}))
        assert adapter.handle_message.call_count == 2
        monkeypatch.setenv("SKYTOWER_WORKTREE", "0")
        await adapter._handle_relay_message(_payload())
        assert adapter.handle_message.call_count == 3
        assert self._statuses(adapter) == []

    @pytest.mark.asyncio
    async def test_remove_clears_the_cache(self, adapter, monkeypatch, tmp_path):
        import skytower_plugin.adapter as mod
        monkeypatch.setattr(mod.room_worktree, "ensure", lambda b, s: mod.room_worktree.Outcome(
            "ready", "issue-5-login", path="D:/work/acme/.worktrees/issue-5-login", repo_dir="D:/work/acme",
            local_path=str(tmp_path), reused="none"))
        await adapter._handle_relay_message(_payload())
        assert "40" in adapter._room_worktrees
        monkeypatch.setattr(mod.room_worktree, "remove", lambda repo_dir, path: {"ok": True})
        res = await adapter._remove_room_worktree({"repo_dir": "D:/work/acme", "path": "D:/work/acme/.worktrees/issue-5-login"})
        assert res == {"ok": True}
        assert "40" not in adapter._room_worktrees
        monkeypatch.setattr(mod.room_worktree, "remove", lambda repo_dir, path: {"ok": False, "code": "dirty", "dirty_count": 1})
        assert (await adapter._remove_room_worktree({"repo_dir": "D:/w", "path": "D:/w/.worktrees/x"}))["code"] == "dirty"


class TestTerminal:
    def test_bwrap_binds_the_common_git_folder(self, wt, base):
        from skytower_plugin.skytower_terminal import TerminalHandler
        out = wt.ensure(str(base), spec())
        common = wt.common_git_dir(out.local_path)
        args = TerminalHandler._bwrap_args(out.local_path, "/home/u", [], True, [common])
        i = args.index(common)
        assert args[i - 1] == "--bind" and args[i + 1] == common
        assert args.index("--chdir") > i
        plain = TerminalHandler._bwrap_args(out.local_path, "/home/u", [], True)
        assert common not in plain
