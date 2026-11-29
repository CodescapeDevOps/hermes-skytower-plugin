"""공유 프로젝트 방의 도구 제한: 작업 폴더 confinement + 소유자가 정한 권한 (skytower workspace-projects, ADR 0019).

공유 프로젝트 방에서 relay 는 ``project.workdir`` 와 ``project.permissions`` ({files, commands, …})를 실어 보낸다.
에이전트는 소유자의 PC 에서 돌므로, 방 사람들의 요청으로 하는 도구 호출을 소유자가 연 범위 안에 둔다.
hermes 의 ``terminal.cwd`` 는 게이트웨이 전역이라 세션 단위로 강제할 수 없으므로 플러그인 훅으로 한다.

  1. 어댑터가 메시지를 받을 때 세션 키 → 방 정책(작업 폴더·권한)을 기억한다 (``remember``).
  2. ``pre_gateway_dispatch`` 훅에서 세션 스토어 핸들을 붙잡고, 세션 키 → 세션 id 를
     미리 매핑한다 (기존 세션). 새 세션은 첫 도구 호출 때 역으로 찾는다.
  3. ``pre_tool_call`` 훅에서 먼저 권한을 본다 (``check_permission``):
       - ``commands`` 켬: 모든 도구 (작업 폴더 검사는 그대로).
       - ``commands`` 끔: 소유자 PC·계정에 닿지 않는 도구(``SAFE_TOOLS``)만. ``files`` 가 켜져 있으면 파일 읽기
         도구(``FILE_READ_TOOLS``)도. 그 밖(터미널·코드·파일 쓰기·브라우저·컴퓨터 제어·MCP·메모리·처음 보는 도구)은 막는다.
       - 작업 폴더가 있으면 하위 에이전트·예약 작업(``SPAWN_TOOLS``)도 막는다 — 새 세션에서 돌아 이 훅이 잡지 못한다.
     그다음 작업 폴더가 있으면 파일·터미널·코드 실행 도구의 경로를 검사해 폴더 밖이면 막고, 세션 cwd 를 고정한다.
  개인 방(공유 아님)과 명령이 켜지고 폴더가 없는 공유 방은 정책을 두지 않는다 — 아무것도 막지 않는다.

한계: 터미널 명령과 코드는 정적 검사다. 절대 경로·``~``·``..`` 로 나가는 토큰은 잡지만
``$(pwd)/..`` 같은 동적 경로는 못 잡는다. 진짜 격리는 docker 백엔드로 작업 폴더만 마운트하는
것이고, 이 훅은 그 전까지의 안전망이다.
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class RoomPolicy:
    """공유 방 하나의 도구 제한. workdir 가 None 이면 폴더 제한 없음."""

    workdir: Optional[str] = None
    files: bool = True
    commands: bool = True

    @property
    def restricted(self) -> bool:
        return bool(self.workdir) or not self.commands


# 세션 키(``agent:main:skytower:group:...``) → 방 정책. 어댑터가 채운다.
_policy_by_session_key: Dict[str, RoomPolicy] = {}
# 세션 id(agent.session_id / task_id) → 방 정책. 훅이 채운다.
_policy_by_session_id: Dict[str, RoomPolicy] = {}
# 도구 호출 시 세션 id 로 세션 키를 찾기 위한 스토어 핸들 (pre_gateway_dispatch 가 준다).
_session_store: Any = None

# 경로 인자를 가진 파일 도구 → 인자 이름
_PATH_TOOLS = {
    "read_file": "path", "write_file": "path", "patch": "path", "search_files": "path",
    "list_dir": "path", "delete_file": "path",
}
_WRITE_TOOLS = {"write_file", "patch", "delete_file"}

# ── 권한별 도구 (ADR 0019) ──
# 명령 실행이 꺼진 공유 방에서도 쓰는 도구: 소유자 PC 의 파일·프로세스·계정에 닿지 않는다.
# 처음 보는 도구는 여기 없으므로 막힌다 (명령 실행이 켜져 있어야 쓴다).
SAFE_TOOLS = frozenset({
    "clarify", "todo_list", "web_search", "web_extract", "x_search",
    "skills_list", "skill_view", "react_to_message", "show_tip",
    "image_generate", "text_to_speech",
})
# 파일 읽기 허용이면 더 쓰는 도구. 경로는 작업 폴더 검사도 받는다.
FILE_READ_TOOLS = frozenset({"read_file", "search_files", "list_dir"})
# 그림·영상 보기: URL 이나 방에 올라온 첨부(hermes 의 이미지·영상 캐시)는 언제나, 로컬 경로는 파일 읽기 허용일 때만.
MEDIA_TOOLS = {"vision_analyze": "image_url", "video_analyze": "video_url"}
# 새 세션에서 도는 일 — 이 훅의 세션 매핑에 걸리지 않아 작업 폴더·권한 밖에서 돈다.
SPAWN_TOOLS = frozenset({"delegate_task", "cronjob_manage"})

_WIN_DRIVE_RE = re.compile(r"^([A-Za-z]):[\\/]")
_MNT_DRIVE_RE = re.compile(r"^/mnt/([a-z])(/|$)")
# 명령·코드 안에서 경로처럼 보이는 토큰
# ``:`` 뒤(URL 의 ``https://``, ``host:/path``)와 단어 뒤(``a/b``, 날짜 ``2026/09``)는 경로로 안 본다.
# ``..\x`` 처럼 백슬래시 상대 경로(PowerShell)도 경로로 본다.
_PATH_TOKEN_RE = re.compile(
    r"""(?<![\w@:/])((?:[A-Za-z]:[\\/]|/(?!/)|~(?=[/\s"']|$)|\.\.?[\\/])[^\s"'`;|&<>()]*)"""
)


# ── 경로 정규화 ────────────────────────────────────────────────────────────

def canonical(path: str) -> str:
    """OS·표기 차이를 지운 비교용 형태. ``D:\\work\\Acme`` 와 ``/mnt/d/work/acme`` 가 같아진다.

    WSL 에이전트가 Windows 경로로 적힌 작업 폴더를 받는 경우가 흔해서(관리자는 Windows 에서
    설정한다) 드라이브 문자 표기는 ``/mnt/<x>/`` 로 통일한다. 대소문자는 무시한다.
    """
    p = (path or "").strip().replace("\\", "/")
    m = _WIN_DRIVE_RE.match(p)
    if m:
        p = f"/mnt/{m.group(1).lower()}/{p[3:]}"
    p = re.sub(r"/{2,}", "/", p)
    # ``..`` / ``.`` 접기 (절대 경로 기준)
    parts: list[str] = []
    for seg in p.split("/"):
        if seg in ("", "."):
            continue
        if seg == "..":
            if parts:
                parts.pop()
            continue
        parts.append(seg)
    return "/" + "/".join(parts).lower() if p.startswith("/") else "/".join(parts).lower()


def within(workdir: str, path: str) -> bool:
    """``path`` 가 ``workdir`` 안(같은 폴더 포함)인가. 둘 다 canonical 로 비교."""
    base = canonical(workdir)
    target = canonical(path)
    if not base:
        return True
    return target == base or target.startswith(base + "/")


def to_local_path(workdir: str) -> str:
    """이 호스트에서 실제로 쓸 수 있는 작업 폴더 경로. WSL/리눅스에서 Windows 표기를 받으면
    ``/mnt/<x>/...`` 로, Windows 에서 ``/mnt/<x>/`` 를 받으면 드라이브 표기로 바꾼다."""
    p = (workdir or "").strip()
    if not p:
        return p
    if os.name != "nt":
        m = _WIN_DRIVE_RE.match(p)
        if m:
            rest = p[3:].replace("\\", "/")
            return f"/mnt/{m.group(1).lower()}/{rest}"
        return p.replace("\\", "/")
    m = _MNT_DRIVE_RE.match(p.replace("\\", "/"))
    if m:
        rest = p.replace("\\", "/")[len(m.group(0)):]
        return f"{m.group(1).upper()}:/{rest}"
    return p


def _resolve_against(cwd: Optional[str], path: str) -> str:
    """상대 경로를 세션 cwd(없으면 그대로)에 붙인다. ``~`` 는 홈으로."""
    p = (path or "").strip()
    if not p:
        return p
    if p.startswith("~"):
        return os.path.expanduser(p)
    if _WIN_DRIVE_RE.match(p) or p.startswith("/"):
        return p
    if cwd:
        return f"{cwd.rstrip('/').rstrip(chr(92))}/{p}"
    return p


# ── 세션 ↔ 방 정책 ───────────────────────────────────────────────────────

def policy_from(workdir: Optional[str], permissions: Any = None) -> RoomPolicy:
    """relay 가 실어 보낸 값으로 정책을 만든다. permissions 가 None 이면 권한 제한 없음(폴더만).
    공유 방인데 permissions 가 dict 가 아니면 relay 의 기본값(파일·명령 끔)으로 본다 — 모르는 것은 닫는다."""
    wd = workdir.strip() if isinstance(workdir, str) and workdir.strip() else None
    if permissions is None:
        return RoomPolicy(workdir=wd)
    perms = permissions if isinstance(permissions, dict) else {}
    return RoomPolicy(workdir=wd, files=bool(perms.get("files")), commands=bool(perms.get("commands")))


def remember(session_key: str, workdir: Optional[str], permissions: Any = None) -> None:
    """어댑터가 메시지마다 부른다. 개인 방은 (key, None, None) — 정책을 지운다.
    공유 방은 permissions 에 ``project.permissions`` 를 넘긴다. 막을 것이 없는 정책은 두지 않는다."""
    if not session_key:
        return
    policy = policy_from(workdir, permissions)
    if policy.restricted:
        _policy_by_session_key[session_key] = policy
    else:
        _policy_by_session_key.pop(session_key, None)


def policy_for(session_id: str = "", task_id: str = "") -> Optional[RoomPolicy]:
    """도구 호출 시점의 세션 id/task id 로 방 정책을 찾는다."""
    for sid in (session_id, task_id):
        if sid and sid in _policy_by_session_id:
            return _policy_by_session_id[sid]
    store = _session_store
    if store is None:
        return None
    for sid in (session_id, task_id):
        if not sid:
            continue
        try:
            entry = store.lookup_by_session_id(sid)
        except Exception:  # pragma: no cover - 스토어 구현 차이
            entry = None
        key = getattr(entry, "session_key", None)
        if key and key in _policy_by_session_key:
            policy = _policy_by_session_key[key]
            _policy_by_session_id[sid] = policy
            return policy
        if key:
            _policy_by_session_id.pop(sid, None)
    return None


def workdir_for(session_id: str = "", task_id: str = "") -> Optional[str]:
    """도구 호출 시점의 세션 id/task id 로 작업 폴더를 찾는다."""
    policy = policy_for(session_id=session_id, task_id=task_id)
    return policy.workdir if policy else None


def _pin_cwd(task_id: str, workdir: str) -> None:
    """세션의 터미널 cwd 를 작업 폴더로. 이미 안에 있으면 그대로 둔다."""
    try:
        from tools.terminal_tool import get_session_cwd, register_task_env_overrides
    except Exception:  # pragma: no cover
        return
    local = to_local_path(workdir)
    current = get_session_cwd(task_id)
    if current and within(workdir, current):
        return
    if os.path.isdir(local):
        register_task_env_overrides(task_id, {"cwd": local})
        logger.info("skytower confinement: cwd pinned task=%s cwd=%s", task_id, local)
    else:
        logger.warning("skytower confinement: workdir %s not found on this host (cwd not pinned)", local)


def _session_cwd(task_id: str, workdir: str) -> str:
    try:
        from tools.terminal_tool import get_session_cwd
        return get_session_cwd(task_id) or to_local_path(workdir)
    except Exception:  # pragma: no cover
        return to_local_path(workdir)


# ── 훅 ────────────────────────────────────────────────────────────────────

def on_pre_gateway_dispatch(event: Any = None, gateway: Any = None, session_store: Any = None, **_: Any) -> None:
    """세션 스토어를 붙잡고, 이 이벤트의 세션 키 → 세션 id 를 미리 매핑한다."""
    global _session_store
    if session_store is not None:
        _session_store = session_store
    source = getattr(event, "source", None)
    platform = getattr(getattr(source, "platform", None), "value", None)
    if platform != "skytower" or gateway is None:
        return None
    try:
        from gateway.config import Platform
        adapter = getattr(gateway, "adapters", {}).get(Platform("skytower"))
        key = adapter._event_session_key(event) if adapter else None
        sid = session_store.peek_session_id(key) if (session_store and key) else None
    except Exception as exc:  # pragma: no cover - 방어
        logger.debug("skytower confinement: pre-map failed: %s", exc)
        return None
    if not sid:
        return None
    policy = _policy_by_session_key.get(key)
    if policy:
        _policy_by_session_id[sid] = policy
    else:
        _policy_by_session_id.pop(sid, None)
    return None


def _deny(workdir: str, what: str) -> Dict[str, str]:
    return {
        "action": "block",
        "message": (
            f"이 프로젝트에서는 작업 폴더 `{workdir}` 밖에 접근할 수 없습니다: {what}. "
            f"작업 폴더 안의 경로만 사용하세요. (This project is confined to `{workdir}`.)"
        ),
    }


def _deny_permission(tool_name: str, need: str) -> Dict[str, str]:
    what = {"files": "파일 읽기", "commands": "명령 실행"}[need]
    return {
        "action": "block",
        "message": (
            f"이 프로젝트 방에서는 에이전트 소유자가 '{what}'을(를) 허용하지 않아 `{tool_name}` 을(를) 쓸 수 없습니다. "
            "대화와 웹 검색으로 돕고, 꼭 필요하면 소유자에게 프로젝트 설정에서 허용해 달라고 안내하세요. "
            f"(`{tool_name}` is disabled in this shared room: the agent owner has not allowed {need}.)"
        ),
    }


def _deny_spawn(tool_name: str, workdir: str) -> Dict[str, str]:
    return {
        "action": "block",
        "message": (
            f"작업 폴더 `{workdir}` 가 정해진 프로젝트 방에서는 `{tool_name}` 을(를) 쓸 수 없습니다 — "
            "하위 에이전트와 예약 작업은 작업 폴더 제한 밖에서 돕니다. 이 대화에서 직접 하세요. "
            f"(`{tool_name}` would run outside the `{workdir}` confinement.)"
        ),
    }


def _is_url(value: Any) -> bool:
    return isinstance(value, str) and value.strip().lower().startswith(("http://", "https://", "data:"))


def _media_cache_dirs() -> list[str]:
    """방에 올라온 그림·영상이 저장되는 hermes 캐시 (어댑터의 cache_image_from_bytes 등)."""
    try:
        from gateway.platforms import base as _base
        return [str(d) for d in (getattr(_base, "IMAGE_CACHE_DIR", None), getattr(_base, "VIDEO_CACHE_DIR", None)) if d]
    except Exception:  # pragma: no cover - 배포 환경 차이
        return []


def _is_room_media(value: Any) -> bool:
    """URL 이거나 hermes 미디어 캐시 안의 파일 — 방 사람이 올린 첨부라 소유자 PC 의 자료가 아니다."""
    if _is_url(value):
        return True
    if not isinstance(value, str) or not value.strip():
        return False
    path = os.path.expanduser(value.strip())
    return any(within(root, path) for root in _media_cache_dirs())


def check_permission(tool_name: str, args: Optional[Dict[str, Any]], policy: RoomPolicy) -> Optional[Dict[str, str]]:
    """방 권한으로 이 도구를 쓸 수 있는가 (ADR 0019). 막아야 하면 block 딕셔너리, 아니면 None.
    경로가 작업 폴더 안인지는 따로 ``check_tool_call`` 이 본다."""
    args = args or {}
    if policy.workdir and tool_name in SPAWN_TOOLS:
        return _deny_spawn(tool_name, policy.workdir)
    if policy.commands or tool_name in SAFE_TOOLS:
        return None
    if tool_name in MEDIA_TOOLS:
        if _is_room_media(args.get(MEDIA_TOOLS[tool_name])) or policy.files:
            return None
        return _deny_permission(tool_name, "files")
    if tool_name in FILE_READ_TOOLS:
        return None if policy.files else _deny_permission(tool_name, "files")
    return _deny_permission(tool_name, "commands")


def _offending_tokens(text: str, cwd: str, workdir: str) -> list[str]:
    """명령·코드 안에서 작업 폴더 밖을 가리키는 경로 토큰."""
    bad: list[str] = []
    for m in _PATH_TOKEN_RE.finditer(text or ""):
        tok = m.group(1).rstrip(".,:")
        if not tok or tok in ("/", "./", "../"):
            if tok == "../" and not within(workdir, _resolve_against(cwd, "..")):
                bad.append(tok)
            continue
        resolved = _resolve_against(cwd, tok)
        if not within(workdir, resolved):
            bad.append(tok)
    return bad


def check_tool_call(tool_name: str, args: Optional[Dict[str, Any]], *, workdir: str, cwd: str) -> Optional[Dict[str, str]]:
    """도구 하나의 인자를 검사한다. 막아야 하면 block 딕셔너리, 아니면 None."""
    args = args or {}
    if tool_name in _PATH_TOOLS:
        raw = args.get(_PATH_TOOLS[tool_name])
        path = raw if isinstance(raw, str) and raw.strip() else "."
        resolved = _resolve_against(cwd, path)
        if not within(workdir, resolved):
            return _deny(workdir, f"{tool_name} {path}")
        return None
    if tool_name == "terminal":
        wd = args.get("workdir")
        if isinstance(wd, str) and wd.strip() and not within(workdir, _resolve_against(cwd, wd)):
            return _deny(workdir, f"workdir {wd}")
        cmd = args.get("command")
        if isinstance(cmd, str):
            bad = _offending_tokens(cmd, cwd, workdir)
            if bad:
                return _deny(workdir, "명령의 경로 " + ", ".join(bad[:3]))
        return None
    if tool_name == "execute_code":
        code = args.get("code")
        if isinstance(code, str):
            bad = _offending_tokens(code, cwd, workdir)
            if bad:
                return _deny(workdir, "코드의 경로 " + ", ".join(bad[:3]))
        return None
    if tool_name in MEDIA_TOOLS:
        # 그림·영상 보기의 로컬 경로도 작업 폴더 안이어야 한다. URL·방 첨부(캐시)는 소유자 PC 의 자료가 아니다.
        raw = args.get(MEDIA_TOOLS[tool_name])
        if isinstance(raw, str) and raw.strip() and not _is_room_media(raw):
            if not within(workdir, _resolve_against(cwd, raw.strip())):
                return _deny(workdir, f"{tool_name} {raw.strip()}")
        return None
    return None


def on_pre_tool_call(tool_name: str = "", args: Any = None, task_id: str = "", session_id: str = "", **_: Any) -> Optional[Dict[str, str]]:
    """정책이 걸린 공유 방 세션이면 권한을 보고, 작업 폴더가 있으면 경로를 검사하고 cwd 를 고정한다.

    hermes 는 훅이 예외를 내면 도구를 그대로 돌린다. 정책이 걸린 세션에서 검사 중 예외가 나면 막는다 — 모르는 것은 닫는다.
    """
    policy = policy_for(session_id=session_id, task_id=task_id)
    if policy is None:
        return None
    tid = task_id or session_id
    a = args if isinstance(args, dict) else None
    try:
        verdict = check_permission(tool_name, a, policy)
        if verdict is None and policy.workdir:
            _pin_cwd(tid, policy.workdir)
            verdict = check_tool_call(tool_name, a, workdir=policy.workdir, cwd=_session_cwd(tid, policy.workdir))
    except Exception as exc:  # pragma: no cover - 방어
        logger.warning("skytower confinement: check failed for %s task=%s: %s", tool_name, tid, exc)
        verdict = {"action": "block", "message": f"이 프로젝트 방의 도구 제한을 확인하지 못해 `{tool_name}` 을(를) 막았습니다. 다시 시도하세요."}
    if verdict:
        logger.info("skytower confinement: blocked %s task=%s (%s)", tool_name, tid, verdict["message"][:80])
    return verdict


def register_hooks(ctx: Any) -> None:
    ctx.register_hook("pre_gateway_dispatch", on_pre_gateway_dispatch)
    ctx.register_hook("pre_tool_call", on_pre_tool_call)
