"""작업 방마다 작업 폴더 — 이슈에서 시작한 공유 방의 git worktree (skytower ADR 0022, docs/plans/2026-12-room-worktree.md).

relay 는 이슈·PR 방의 메시지에 ``worktree: {repo, branch, source, number}`` 와 ``project.base_workdir`` (배정의 작업 폴더)를
싣는다. 어댑터는 Hermes 에 넘기기 전에 ``ensure`` 로 그 방의 worktree 를 만들거나 이어 쓰고, 그 폴더를 방의 작업 폴더로 쓴다.
relay 가 지우라고 하면(``worktree:remove``) ``remove`` 가 처리한다.

  - 저장소 찾기: 작업 폴더 자체가 저장소 최상위이거나, 바로 아래 폴더의 클론 중 원격 주소가 ``owner/name`` 과 맞는 것.
    작업 폴더가 저장소의 하위 폴더면 쓰지 않는다 (worktree 가 소유자가 연 범위 밖에 생긴다).
  - 위치: ``<저장소>/.worktrees/<브랜치의 / 를 - 로>``. 공통 git 폴더의 ``info/exclude`` 에 ``/.worktrees/`` 를 더한다.
  - 이어 쓰기: 그 브랜치가 ``.worktrees/`` 아래 worktree 에 있으면 그 폴더. 기본 폴더 등 다른 곳에 체크아웃돼 있으면 실패.
    로컬 브랜치만 있으면 그 브랜치로 만든다. 없으면 새 브랜치 — 이슈는 원격 기본 브랜치에서 (추적 없이), PR 은 원격의 그 브랜치를 추적.
  - 지우기: ``.worktrees/`` 아래이고, worktree 목록에 있고, 바뀐 파일이 없을 때만. 브랜치는 남긴다. ``--force`` 는 쓰지 않는다.

git 은 셸 없이 부르고 묻지 않게 한다 (``GIT_TERMINAL_PROMPT=0``·``GCM_INTERACTIVE=never`` — skytower #168 과 같은 값).
relay 와 주고받는 경로는 relay 가 보낸 ``base_workdir`` 와 같은 표기로 바꾼다. WSL 처럼 이 PC 의 표기가 다를 수 있는데,
relay 는 그 표기로 "배정의 작업 폴더 안인가" 를 본다.
"""

from __future__ import annotations

import logging
import os
import re
import subprocess
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

SWITCH_ENV = "SKYTOWER_WORKTREE"
_OFF_VALUES = ("0", "false", "no", "off")
WORKTREES_DIR = ".worktrees"
EXCLUDE_LINE = "/.worktrees/"

GIT_TIMEOUT = 15
FETCH_TIMEOUT = 30
ADD_TIMEOUT = 120
MAX_CHILDREN = 200
MAX_MESSAGE = 400

_REPO = re.compile(r"^[\w.-]+/[\w.-]+$")
_SOURCES = ("issue", "pr")

try:
    from .confinement import to_local_path
except Exception:  # pragma: no cover - confinement 없이 배포된 경우
    def to_local_path(workdir: str) -> str:  # type: ignore[misc]
        return (workdir or "").strip()


def enabled(environ: Optional[Dict[str, str]] = None) -> bool:
    env = os.environ if environ is None else environ
    return (env.get(SWITCH_ENV) or "").strip().lower() not in _OFF_VALUES


@dataclass
class Outcome:
    """``ensure`` 의 결과. ``state`` 는 ready · unsupported · failed (relay 의 worktree:status 와 같다)."""

    state: str
    branch: str
    code: Optional[str] = None
    message: Optional[str] = None
    path: Optional[str] = None        # relay 표기
    repo_dir: Optional[str] = None    # relay 표기
    local_path: Optional[str] = None  # 이 PC 의 경로
    reused: Optional[str] = None      # none · worktree · branch
    base: Optional[str] = None
    base_stale: bool = False

    def status(self, conversation_id: int) -> Dict[str, Any]:
        out: Dict[str, Any] = {"conversation_id": conversation_id, "state": self.state, "branch": self.branch}
        if self.state == "ready":
            out.update(path=self.path, repo_dir=self.repo_dir, reused=self.reused, base=self.base, base_stale=self.base_stale)
        else:
            out.update(code=self.code, message=(self.message or "")[:MAX_MESSAGE])
        return out


class GitError(Exception):
    def __init__(self, args: List[str], returncode: int, stderr: str):
        self.returncode = returncode
        self.stderr = (stderr or "").strip()
        super().__init__(f"git {' '.join(args)} failed ({returncode}): {self.stderr[-300:]}")


# ── git ──────────────────────────────────────────────────────────────────

def _git_env() -> Dict[str, str]:
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GCM_INTERACTIVE"] = "never"
    env.setdefault("GIT_ASKPASS", "")
    env.setdefault("SSH_ASKPASS", "")
    return env


def _git(cwd: str, *args: str, timeout: int = GIT_TIMEOUT, check: bool = True) -> subprocess.CompletedProcess:
    argv = ["git", "-C", cwd, *args]
    kwargs: Dict[str, Any] = {}
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    proc = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8", errors="replace",
                          timeout=timeout, env=_git_env(), stdin=subprocess.DEVNULL, **kwargs)
    if check and proc.returncode != 0:
        raise GitError(list(args), proc.returncode, proc.stderr)
    return proc


def _norm(p: str) -> str:
    return os.path.normcase(os.path.normpath(p))


def _same(a: str, b: str) -> bool:
    return _norm(a) == _norm(b)


def _strictly_inside(base: str, p: str) -> bool:
    b = _norm(base).rstrip(os.sep)
    t = _norm(p)
    return t.startswith(b + os.sep)


def _toplevel(d: str) -> Optional[str]:
    proc = _git(d, "rev-parse", "--show-toplevel", check=False)
    top = proc.stdout.strip()
    return os.path.normpath(top) if proc.returncode == 0 and top else None


def url_matches(url: str, repo: str) -> bool:
    """원격 주소가 ``owner/name`` 저장소인가. https·ssh·scp 모양, 대소문자·끝의 ``.git``·``/`` 는 보지 않는다."""
    u = (url or "").strip().lower().rstrip("/")
    if u.endswith(".git"):
        u = u[:-4]
    r = repo.lower()
    return u.endswith("/" + r) or u.endswith(":" + r)


def _remote_for(repo_dir: str, repo: str) -> Optional[str]:
    proc = _git(repo_dir, "config", "--get-regexp", r"^remote\..*\.url$", check=False)
    for line in proc.stdout.splitlines():
        key, _, url = line.strip().partition(" ")
        if key.startswith("remote.") and key.endswith(".url") and url_matches(url, repo):
            return key[len("remote."):-len(".url")]
    return None


def find_repo(local_base: str, repo: str) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    """작업 폴더에서 ``repo`` 의 클론을 찾는다. (저장소 폴더, 원격 이름, 못 찾은 까닭 코드)."""
    if not os.path.isdir(local_base):
        return None, None, "work_folder_missing"
    top = _toplevel(local_base)
    if top:
        if not _same(top, local_base):
            return None, None, "work_folder_inside_repo"
        remote = _remote_for(local_base, repo)
        return (os.path.normpath(local_base), remote, None) if remote else (None, None, "repo_not_found")
    try:
        names = sorted(os.listdir(local_base))[:MAX_CHILDREN]
    except OSError:
        return None, None, "work_folder_missing"
    for name in names:
        child = os.path.join(local_base, name)
        if not os.path.isdir(child) or not os.path.exists(os.path.join(child, ".git")):
            continue
        top = _toplevel(child)
        if not top or not _same(top, child):
            continue
        remote = _remote_for(child, repo)
        if remote:
            return os.path.normpath(child), remote, None
    return None, None, "repo_not_found"


def worktree_entries(repo_dir: str) -> List[Dict[str, str]]:
    """``git worktree list --porcelain`` → [{path, branch?, detached?}]. 첫 항목은 기본 폴더다."""
    proc = _git(repo_dir, "worktree", "list", "--porcelain")
    entries: List[Dict[str, str]] = []
    cur: Dict[str, str] = {}
    for line in proc.stdout.splitlines() + [""]:
        if not line.strip():
            if cur.get("path"):
                entries.append(cur)
            cur = {}
            continue
        key, _, value = line.partition(" ")
        if key == "worktree":
            cur["path"] = os.path.normpath(value)
        elif key == "branch":
            cur["branch"] = value
        elif key in ("detached", "bare", "locked", "prunable"):
            cur[key] = value or "1"
    return entries


def _has_ref(repo_dir: str, ref: str) -> bool:
    return _git(repo_dir, "show-ref", "--verify", "--quiet", ref, check=False).returncode == 0


def _branch_ok(repo_dir: str, branch: str) -> bool:
    if not branch or branch.startswith("-") or len(branch) > 200:
        return False
    return _git(repo_dir, "check-ref-format", "--branch", branch, check=False).returncode == 0


def folder_name(branch: str) -> str:
    return branch.replace("/", "-")


def _ensure_excluded(repo_dir: str) -> None:
    """기본 폴더의 git status·검색에 .worktrees/ 가 나오지 않게 공통 git 폴더의 info/exclude 에 한 줄 더한다."""
    common = _git(repo_dir, "rev-parse", "--git-common-dir").stdout.strip()
    if not common:
        return
    if not os.path.isabs(common):
        common = os.path.join(repo_dir, common)
    path = os.path.join(common, "info", "exclude")
    try:
        with open(path, encoding="utf-8") as fh:
            lines = fh.read().splitlines()
    except FileNotFoundError:
        lines = []
    if EXCLUDE_LINE in (ln.strip() for ln in lines):
        return
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        if lines and lines[-1] != "":
            fh.write("\n")
        fh.write("# skytower: 작업 방마다 작업 폴더 (git worktree)\n" + EXCLUDE_LINE + "\n")


def _fetch(repo_dir: str, remote: str, *refs: str) -> Tuple[bool, str]:
    try:
        proc = _git(repo_dir, "fetch", "--quiet", remote, *refs, timeout=FETCH_TIMEOUT, check=False)
    except subprocess.TimeoutExpired:
        return False, "시간 초과"
    if proc.returncode != 0:
        logger.info("skytower worktree: fetch %s failed in %s: %s", remote, repo_dir, proc.stderr.strip()[-200:])
    return proc.returncode == 0, proc.stderr.strip()[-200:]


def _default_base(repo_dir: str, remote: str) -> str:
    """새 이슈 브랜치를 딸 곳: <remote>/HEAD 가 가리키는 브랜치 → <remote>/main → <remote>/master → 기본 폴더의 HEAD."""
    proc = _git(repo_dir, "symbolic-ref", "--quiet", "--short", f"refs/remotes/{remote}/HEAD", check=False)
    head = proc.stdout.strip()
    if proc.returncode == 0 and head and _has_ref(repo_dir, f"refs/remotes/{head}"):
        return head
    for name in ("main", "master"):
        if _has_ref(repo_dir, f"refs/remotes/{remote}/{name}"):
            return f"{remote}/{name}"
    return "HEAD"


def relay_path(base_workdir: str, local_base: str, local_path: str) -> str:
    """이 PC 의 경로를 relay 가 보낸 ``base_workdir`` 의 표기로. 그 아래 상대 경로를 같은 구분자로 붙인다."""
    rel = os.path.relpath(local_path, local_base)
    stem = base_workdir.strip().rstrip("/\\")
    if rel == ".":
        return stem
    sep = "\\" if ("\\" in stem and "/" not in stem) else "/"
    return stem + sep + rel.replace("\\", "/").replace("/", sep)


# ── 만들기·이어 쓰기 ─────────────────────────────────────────────────────

_UNSUPPORTED_MESSAGES = {
    "work_folder_missing": "작업 폴더 `{base}` 가 이 PC 에 없습니다.",
    "work_folder_inside_repo": "작업 폴더 `{base}` 가 git 저장소의 하위 폴더라 worktree 를 만들지 않습니다. 저장소 최상위를 작업 폴더로 하세요.",
    "repo_not_found": "작업 폴더 `{base}` (또는 바로 아래 폴더)에서 `{repo}` 저장소의 클론을 찾지 못했습니다.",
}


def ensure(base_workdir: str, spec: Dict[str, Any]) -> Outcome:
    """이 방의 worktree 를 만들거나 이어 쓴다. 이벤트 루프 밖(스레드)에서 부른다."""
    repo = spec.get("repo") if isinstance(spec, dict) else None
    branch = spec.get("branch") if isinstance(spec, dict) else None
    source = spec.get("source") if isinstance(spec, dict) else None
    branch = branch if isinstance(branch, str) else ""
    if not isinstance(repo, str) or not _REPO.match(repo) or not branch or source not in _SOURCES:
        return Outcome("failed", branch, "invalid_request", "relay 가 보낸 worktree 요청의 모양이 맞지 않습니다.")
    if not isinstance(base_workdir, str) or not base_workdir.strip():
        return Outcome("unsupported", branch, "no_work_folder", "이 방의 배정에 작업 폴더가 없습니다.")
    local_base = os.path.normpath(to_local_path(base_workdir))

    def ready(local_path: str, repo_dir: str, **kw: Any) -> Outcome:
        return Outcome("ready", branch, path=relay_path(base_workdir, local_base, local_path),
                       repo_dir=relay_path(base_workdir, local_base, repo_dir), local_path=os.path.normpath(local_path), **kw)

    try:
        repo_dir, remote, why = find_repo(local_base, repo)
        if not repo_dir or not remote:
            code = why or "repo_not_found"
            return Outcome("unsupported", branch, code, _UNSUPPORTED_MESSAGES[code].format(base=base_workdir, repo=repo))
        if not _branch_ok(repo_dir, branch):
            return Outcome("failed", branch, "invalid_request", f"`{branch}` 는 git 브랜치 이름으로 쓸 수 없습니다.")
        _git(repo_dir, "worktree", "prune", check=False)
        root = os.path.join(repo_dir, WORKTREES_DIR)
        target = os.path.join(root, folder_name(branch))

        for entry in worktree_entries(repo_dir):
            if entry.get("branch") != f"refs/heads/{branch}":
                continue
            if _strictly_inside(root, entry["path"]):
                return ready(entry["path"], repo_dir, reused="worktree")
            return Outcome("failed", branch, "branch_in_use",
                           f"브랜치 `{branch}` 가 `{entry['path']}` 에 체크아웃돼 있습니다. "
                           "PC 의 그 폴더에서 다른 브랜치로 바꾼 뒤 다시 보내세요.")
        if os.path.lexists(target):
            return Outcome("failed", branch, "path_exists",
                           f"`{target}` 폴더가 이미 있는데 브랜치 `{branch}` 의 worktree 가 아닙니다. "
                           "PC 에서 그 폴더를 옮기거나 지운 뒤 다시 보내세요.")
        _ensure_excluded(repo_dir)

        if _has_ref(repo_dir, f"refs/heads/{branch}"):
            _git(repo_dir, "worktree", "add", target, branch, timeout=ADD_TIMEOUT)
            return ready(target, repo_dir, reused="branch")

        if source == "pr":
            fetched, why_fetch = _fetch(repo_dir, remote, branch)
            ref = f"{remote}/{branch}"
            if not _has_ref(repo_dir, f"refs/remotes/{ref}"):
                return Outcome("failed", branch, "base_not_found",
                               f"원격 `{remote}` 에서 브랜치 `{branch}` 를 받지 못했습니다" + (f" ({why_fetch})" if why_fetch else "") + ".")
            _git(repo_dir, "worktree", "add", "--track", "-b", branch, target, ref, timeout=ADD_TIMEOUT)
            return ready(target, repo_dir, reused="none", base=ref, base_stale=not fetched)

        fetched, _ = _fetch(repo_dir, remote)
        base = _default_base(repo_dir, remote)
        # 추적 없이: 이슈 브랜치가 origin/main 을 upstream 으로 잡으면 push 설정에 따라 main 으로 갈 수 있다
        _git(repo_dir, "worktree", "add", "--no-track", "-b", branch, target, base, timeout=ADD_TIMEOUT)
        return ready(target, repo_dir, reused="none", base=base, base_stale=(not fetched) or base == "HEAD")
    except subprocess.TimeoutExpired:
        return Outcome("failed", branch, "timeout", "git 명령이 시간 안에 끝나지 않았습니다.")
    except FileNotFoundError:
        return Outcome("failed", branch, "git_missing", "이 PC 에서 git 을 찾지 못했습니다.")
    except GitError as exc:
        return Outcome("failed", branch, "git_error", f"git 명령이 실패했습니다: {exc.stderr[-300:] or exc}")
    except OSError as exc:
        return Outcome("failed", branch, "git_error", f"작업 폴더를 준비하지 못했습니다: {exc}")


# ── 지우기 ────────────────────────────────────────────────────────────────

def remove(repo_dir: Any, path: Any) -> Dict[str, Any]:
    """relay 의 ``worktree:remove``. 바뀐 파일이 있으면 지우지 않는다. ack 로 돌려줄 dict."""
    if not isinstance(repo_dir, str) or not repo_dir.strip() or not isinstance(path, str) or not path.strip():
        return {"ok": False, "code": "invalid_request"}
    repo_local = os.path.normpath(to_local_path(repo_dir))
    path_local = os.path.normpath(to_local_path(path))
    if not _strictly_inside(os.path.join(repo_local, WORKTREES_DIR), path_local):
        # 이 플러그인이 만든 자리(.worktrees/ 아래)가 아니면 손대지 않는다
        return {"ok": False, "code": "refused"}
    try:
        if not os.path.isdir(repo_local) or not _toplevel(repo_local):
            return {"ok": False, "code": "not_worktree"}
        _git(repo_local, "worktree", "prune", check=False)
        if not any(_same(e["path"], path_local) for e in worktree_entries(repo_local)[1:]):
            return {"ok": False, "code": "not_worktree"}
        changes = [ln for ln in _git(path_local, "status", "--porcelain", "--untracked-files=normal").stdout.splitlines() if ln.strip()]
        if changes:
            return {"ok": False, "code": "dirty", "dirty_count": len(changes)}
        _git(repo_local, "worktree", "remove", path_local, timeout=ADD_TIMEOUT)
        return {"ok": True}
    except subprocess.TimeoutExpired:
        return {"ok": False, "code": "git_error", "message": "시간 초과"}
    except FileNotFoundError:
        return {"ok": False, "code": "git_error", "message": "git 을 찾지 못했습니다"}
    except GitError as exc:
        return {"ok": False, "code": "git_error", "message": exc.stderr[-300:]}


def common_git_dir(worktree_dir: str) -> Optional[str]:
    """worktree 폴더면 그 ``.git`` 파일이 가리키는 공통 git 폴더(``<저장소>/.git``). 아니면 None. git 을 부르지 않는다.

    격리 터미널(bwrap)이 이 폴더도 묶어야 상자 안에서 git 이 돈다.
    """
    dot_git = os.path.join(worktree_dir, ".git")
    if not os.path.isfile(dot_git):
        return None
    try:
        with open(dot_git, encoding="utf-8") as fh:
            first = fh.readline().strip()
        if not first.startswith("gitdir:"):
            return None
        gitdir = first[len("gitdir:"):].strip()
        if not os.path.isabs(gitdir):
            gitdir = os.path.join(worktree_dir, gitdir)
        with open(os.path.join(gitdir, "commondir"), encoding="utf-8") as fh:
            common = fh.readline().strip()
        if not os.path.isabs(common):
            common = os.path.join(gitdir, common)
        common = os.path.normpath(common)
        return common if os.path.isdir(common) else None
    except OSError:
        return None
