"""Skytower Relay platform adapter.

Connects Hermes to the Skytower Relay Server via Socket.IO.

Authentication: agentId:rawToken (issued by Relay Server /api/agents/register)
Protocol: Socket.IO (WebSocket with polling fallback)

Per-user Home Channel
---------------------
각 유저가 /sethome 명령으로 자신의 홈 채널을 지정합니다.
설정은 ~/.hermes/skytower_home_channels.json 에 유저별로 저장됩니다.

Skill Bindings
--------------
config.yaml에서 채널(conversation_id)별로 스킬을 자동 바인딩할 수 있습니다.
새 세션 시작 시 SKILL.md 전문이 자동으로 주입됩니다.

예시 (config.yaml):
  platforms:
    skytower:
      token: "agentId:rawToken"
      url: "https://relay.example.com"
      default_skill: "my-skill"          # 모든 대화의 기본 스킬
      channel_skill_bindings:            # 대화방별 스킬 바인딩
        - id: "42"                       # conversation_id
          skill: "coding-assistant"
        - id: "99"
          skills: ["research", "writer"] # 복수 스킬
      channel_prompts:                   # 대화방별 ephemeral 시스템 프롬프트
        "42": "You are a senior backend engineer."
      channel_names:                     # 대화방 표시명 (session context용)
        "42": "코딩 채널"
"""

import asyncio
import base64
import contextvars
import json
import logging
import mimetypes
import os
import platform
import re
import shutil
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path as _Path
from typing import Any, Dict, List, Optional


from gateway.config import Platform, PlatformConfig
from gateway.platforms.base import (
    BasePlatformAdapter,
    MessageEvent,
    MessageType,
    SendResult,
    cache_image_from_bytes,
)
from .skytower_files import FileAccessHandler
from .skytower_terminal import TerminalHandler

# 프로젝트 작업 폴더 confinement 는 부가 기능이다. 파일이 빠진 채 배포됐거나 이 hermes 버전과
# 안 맞아 import 가 실패해도 접속(어댑터 등록)까지 막지는 않는다 — 경고만 남기고 제한 없이 돈다.
try:
    from . import confinement
except Exception as _confinement_exc:  # pragma: no cover - 배포 환경 차이
    confinement = None
    logging.getLogger(__name__).warning("skytower: confinement unavailable, running without folder limits: %s", _confinement_exc)

# 턴 사용량·맥락 크기 보고(usage_report.py)도 부가 기능이다. 없으면 사용량 없이 메시지만 간다.
try:
    from . import usage_report
except Exception as _usage_exc:  # pragma: no cover - 배포 환경 차이
    usage_report = None
    logging.getLogger(__name__).warning("skytower: usage report unavailable, replies go without usage: %s", _usage_exc)

# 에이전트의 git 이 인증 창에서 멈추지 않게 하는 막기(git_guard.py)도 부가 기능이다. 없으면 막기 없이 돈다.
try:
    from . import git_guard
except Exception as _git_guard_exc:  # pragma: no cover - 배포 환경 차이
    git_guard = None
    logging.getLogger(__name__).warning("skytower: git prompt guard unavailable: %s", _git_guard_exc)

# 작업 방마다 작업 폴더(worktree.py, skytower ADR 0022)도 부가 기능이다. 없으면 하트비트에 알리지 않고, relay 는 공용 폴더를 쓴다.
try:
    from . import worktree as room_worktree
except Exception as _worktree_exc:  # pragma: no cover - 배포 환경 차이
    room_worktree = None
    logging.getLogger(__name__).warning("skytower: room worktrees unavailable: %s", _worktree_exc)

logger = logging.getLogger(__name__)

# 첫 메시지에서 worktree 를 만드는 상한 (큰 저장소는 체크아웃이 오래 걸린다). git 명령마다 따로 상한이 있다.
_WORKTREE_ENSURE_TIMEOUT = 180

# 본문 앞쪽의 @멘션들. 제목을 만들 때 떼어 낸다 (relay 의 즉시 제목과 같은 규칙).
_LEADING_MENTIONS = re.compile(r"^(?:@\S+\s*)+")


def _extract_reply_to(data: dict) -> tuple[Optional[str], Optional[str]]:
    """relay payload의 ``reply_to`` 요약에서 (message_id, text)를 꺼낸다.

    Relay 서버는 사용자가 특정 메시지에 답글을 달면
    ``reply_to: {id, direction, type, user_name, content}`` 를 동봉한다.
    gateway는 MessageEvent.reply_to_message_id / reply_to_text 가 채워지면
    프롬프트 앞에 ``[Replying to: "..."]`` 를 주입한다.
    """
    ref = data.get("reply_to")
    if not isinstance(ref, dict):
        return None, None
    ref_id = ref.get("id")
    if ref_id in (None, ""):
        return None, None
    return str(ref_id), (ref.get("content") or "")


def _thread_id(data: dict) -> Optional[str]:
    """relay payload 의 ``thread_root_id`` 를 세션 키용 스레드 식별자로 바꾼다.

    Relay 는 스레드 안의 메시지에만 이 값을 채운다. build_session_key 가
    thread_id 를 세션 키에 넣으므로, 이 값을 넘기면 스레드마다 히스토리가
    갈린다. 기본은 넘기지 않아 스레드도 대화방 맥락을 그대로 이어받는다.
    """
    raw = data.get("thread_root_id")
    return None if raw in (None, "") else f"t{raw}"


# hermes 가 승인 대기 중 그대로 승인/거부로 받아들이는 한 단어 답 (gateway/run_busy.py
# _PLAINTEXT_APPROVAL_WORDS 와 같게). 앞에 스레드 맥락을 붙이면 승인이 아니라 지시 수정으로
# 처리되어 "Dangerous command requires approval" 이 끝없이 반복된다.
_BARE_REPLIES = frozenset({
    "approve", "yes", "ok", "okay", "confirm", "y", "👍",
    "deny", "no", "reject", "cancel", "n", "👎",
    "always", "approve always", "always approve", "session", "approve session", "session approve",
})


def _is_control_reply(text: str) -> bool:
    """승인/거부 한 단어이거나 슬래시 명령이면 참 — 이런 메시지에는 스레드 맥락을 붙이지 않는다."""
    t = (text or "").strip()
    return t.startswith("/") or t.lower() in _BARE_REPLIES


def _with_thread_context(text: str, root: dict) -> str:
    """스레드 답글 앞에 루트 글 전문을 붙인다.

    Relay 는 스레드 안의 메시지에 ``thread_root`` 로 루트 글을 실어 보낸다.
    세션에 루트가 남아 있지 않아도 (오래된 글, 세션 초기화, thread_sessions)
    무엇에 대한 답인지 알 수 있도록 본문에 넣는다. 500자 포인터로는
    "이 글을 정리해줘" 같은 요청을 처리할 수 없다.
    """
    body = (root.get("content") or "").strip()
    if root.get("direction") == "inbound":
        who = "당신(에이전트)이 쓴 글"
    else:
        who = f"{root.get('user_name') or '사용자'}가 쓴 글"
    note = " · 긴 글이라 앞부분만" if root.get("truncated") else ""
    return (
        f"[스레드 답글] 아래는 다음 글에 달린 스레드 안의 메시지입니다. "
        f"\"이 글\", \"위 포스트\" 는 이 원문을 가리킵니다.\n"
        f"--- 원문 ({who}{note}) ---\n{body}\n--- 스레드 메시지 ---\n{text}"
    )


def _with_peer_context(text: str, peers: list) -> str:
    """한 방에 에이전트 여럿 (skytower ADR 0006): 이 에이전트가 보지 못한 그동안의 대화를 본문 앞에 붙인다.

    relay 는 다른 에이전트의 답을 메시지로 보내지 않는다. 대신 이 에이전트가 마지막으로 본 메시지 이후에
    같은 스레드에서 오간 것(다른 에이전트의 답, 다른 에이전트에게 간 사람 메시지)을 ``peer_context`` 로 싣는다.
    세션에는 없는 내용이라 본문에 넣되, "참고만 하고 답하지 말 것" 을 분명히 한다.
    """
    lines = []
    for p in peers:
        if not isinstance(p, dict):
            continue
        body = (p.get("content") or "").strip()
        if not body:
            continue
        if p.get("direction") == "inbound":
            who = f"{p.get('agent_name') or '다른 에이전트'}(에이전트)"
        else:
            who = p.get("user_name") or "사용자"
        note = " (앞부분만)" if p.get("truncated") else ""
        lines.append(f"[{who}]{note} {body}")
    if not lines:
        return text
    return (
        "[그동안 오간 대화] 아래는 당신이 받지 않은 사이에 같은 자리에서 오간 메시지입니다. "
        "참고만 하고 여기에 답하지 마세요. 답할 것은 맨 아래 \"지금 온 메시지\" 입니다.\n"
        + "\n".join(lines)
        + f"\n--- 지금 온 메시지 ---\n{text}"
    )


def _shared_chat_id(agent_id: str, conv_id: str) -> str:
    """공유 프로젝트 방의 chat_id. 사용자 id 를 넣지 않아 방 하나가 세션 하나가 된다.

    개인 방은 ``skytower:{agentId}:{userId}:{convId}`` 로 사람마다 세션이 갈리지만,
    공유 방에서는 동료들이 나눈 대화를 에이전트가 한 히스토리로 읽어야 한다.
    """
    return f"skytower:{agent_id}:conv:{conv_id}"


def _parse_chat_id(chat_id: str) -> tuple[Optional[int], Optional[int]]:
    """chat_id → (user_id, conversation_id). 공유 방(``:conv:``) 은 user_id 가 None."""
    parts = chat_id.split(":")
    try:
        if len(parts) > 3 and parts[2] == "conv":
            return None, int(parts[3])
        user_id = int(parts[2]) if len(parts) > 2 else None
        conversation_id = int(parts[3]) if len(parts) > 3 else None
        return user_id, conversation_id
    except (ValueError, IndexError):
        return None, None


def _project_prompt(project: Optional[dict], participants: Optional[list]) -> Optional[str]:
    """relay 가 실어 보낸 프로젝트 맥락을 채널 프롬프트 문장으로 만든다.

    페르소나는 프로젝트 리더가 적은 그대로, 작업 폴더는 지시문으로 넣는다.
    (hermes 의 terminal.cwd 는 게이트웨이 전역이라 세션별로 강제할 수 없다.
    폴더 제한의 강제는 relay 쪽 파일 접근 범위 제한(P4)으로 한다.)
    """
    if not isinstance(project, dict):
        return None
    lines: List[str] = []
    name = (project.get("name") or "").strip()
    if name:
        lines.append(f'당신은 프로젝트 "{name}" 의 공유 대화방에 참여한 에이전트입니다.')
    persona = (project.get("persona") or "").strip()
    if persona:
        lines.append(persona)
    workdir = (project.get("workdir") or "").strip()
    if workdir:
        lines.append(f"이 프로젝트의 작업 폴더는 `{workdir}` 입니다. 파일 작업은 이 폴더 안에서만 하세요.")
    # 소유자가 이 방에 연 범위 (ADR 0019). 도구는 confinement 훅이 실제로 막고, 여기서는 시도하지 않도록 미리 알린다.
    perms = project.get("permissions") if isinstance(project.get("permissions"), dict) else {}
    if not perms.get("commands"):
        if perms.get("files"):
            lines.append("이 방에서는 에이전트 소유자가 명령 실행을 허용하지 않았습니다. 파일 읽기와 웹 검색은 할 수 있지만, "
                         "명령·코드 실행과 파일 쓰기는 할 수 없습니다. 필요하면 소유자에게 허용을 요청하라고 안내하세요.")
        else:
            lines.append("이 방에서는 에이전트 소유자가 파일 읽기와 명령 실행을 허용하지 않았습니다. 대화와 웹 검색으로만 돕고, "
                         "소유자 PC 의 파일을 읽거나 명령을 실행하지 마세요. 필요하면 소유자에게 허용을 요청하라고 안내하세요.")
    names = [str(p.get("name")) for p in (participants or []) if isinstance(p, dict) and p.get("name")]
    if names:
        lines.append("참여자: " + ", ".join(names) + ". 메시지 앞의 [이름] 이 화자입니다.")
    return "\n".join(lines) or None


def _worktree_prompt(outcome: Any) -> Optional[str]:
    """이 방이 자기 git worktree 에서 일하면 그 브랜치를 지키라고 알린다 (skytower ADR 0022). 방마다 같은 문장이라 캐시가 산다."""
    if outcome is None or getattr(outcome, "state", None) != "ready" or not getattr(outcome, "branch", None):
        return None
    return (f"이 방은 이 이슈 전용 git worktree(브랜치 `{outcome.branch}`)에서 일합니다. 위 작업 폴더가 그 worktree 입니다. "
            "이 브랜치에서 커밋하고, 다른 브랜치로 바꾸지 마세요 (git checkout·switch 로 브랜치를 옮기지 않기). "
            "같은 저장소의 다른 이슈 방은 다른 폴더와 브랜치를 씁니다.")


def _personal_permissions_prompt(permissions: Any) -> Optional[str]:
    """개인 방인데 relay 가 permissions 를 실어 보냈으면(에이전트 소유자가 아닌 사람, skytower ADR 0020) 그 한계를 알린다.
    도구는 confinement 훅이 실제로 막는다. permissions 가 없으면(소유자) 아무것도 붙이지 않는다."""
    if not isinstance(permissions, dict) or permissions.get("commands"):
        return None
    if permissions.get("files"):
        return ("이 대화 상대는 에이전트 소유자가 아니어서 명령 실행이 꺼져 있습니다. 파일 읽기와 웹 검색은 할 수 있지만 "
                "명령·코드 실행과 파일 쓰기는 할 수 없습니다.")
    return ("이 대화 상대는 에이전트 소유자가 아니어서 파일 읽기와 명령 실행이 꺼져 있습니다. 대화와 웹 검색으로만 돕고, "
            "이 PC 의 파일을 읽거나 명령을 실행하지 마세요. 함께 작업하려면 소유자에게 친구 초대를 요청하라고 안내하세요.")


def _work_item_prompt(work_items: Any) -> Optional[str]:
    """이슈에서 시작한 방이면 그 GitHub 이슈·PR 을 알린다 (skytower 작업 3단계, docs/plans/2026-11-tasks-github.md).

    relay 가 맥락에 ``work_items: [{provider, repo, type, number, title, url}]`` 를 싣는다. 개인 방에도 온다.
    본문과 최근 댓글은 방의 첫 메시지에 첨부로 한 번 오고, 이 겹은 매 메시지에 같은 문장으로 붙는다
    (값이 같으면 프롬프트 앞부분이 같아 캐시가 산다). 없거나 모양이 틀리면 아무것도 붙이지 않는다.
    """
    if not isinstance(work_items, list):
        return None
    items = [w for w in work_items
             if isinstance(w, dict) and str(w.get("repo") or "").strip() and str(w.get("number") or "").isdigit()]
    if not items:
        return None

    def ref(w: dict) -> str:
        return f"{str(w['repo']).strip()}#{w['number']}"

    def describe(w: dict) -> str:
        title = str(w.get("title") or "").strip()
        url = str(w.get("url") or "").strip()
        return f"GitHub {ref(w)}" + (f" 「{title}」" if title else "") + (f"({url})" if url else "")

    lines: List[str] = []
    if len(items) == 1:
        lines.append(f"이 방은 {describe(items[0])} 을 처리하는 방입니다.")
    else:
        lines.append("이 방은 아래 GitHub 작업을 처리하는 방입니다.")
        lines.extend(f"- {'PR' if w.get('type') == 'pr' else '이슈'} {describe(w)}" for w in items)
    # 브랜치·커밋 규칙은 이슈 기준이다. PR 만 있으면 그 PR 에서 이어 작업한다.
    issue = next((w for w in items if w.get("type") != "pr"), None)
    if issue:
        lines.append(f"브랜치를 만들면 `issue-{issue['number']}-…` 으로 짓고, 커밋 메시지와 PR 설명에 `Fixes {ref(issue)}` 을 넣으세요.")
    return "\n".join(lines)


def _join_prompt_layers(*layers: Optional[str]) -> Optional[str]:
    """비어 있지 않은 겹을 빈 줄 하나로 잇는다. 순서가 곧 우선순위다 — 뒤가 앞을 덮는다."""
    parts = [str(layer).strip() for layer in layers if layer and str(layer).strip()]
    return "\n\n".join(parts) or None


_PERSONA_CHANGED_NOTICE = (
    "※ 이 방의 성격·역할 설명이 방금 갱신되었습니다. 이전 대화에서 따르던 설명보다 위의 설명을 따르세요."
)


def _reply_to_id(reply_to: Optional[str]) -> Optional[int]:
    """send(reply_to=...) 로 넘어온 사용자 메시지 id를 relay의 정수 id로 변환한다."""
    if reply_to in (None, ""):
        return None
    try:
        return int(reply_to)
    except (TypeError, ValueError):
        return None

_HOME_CHANNELS_FILE = "skytower_home_channels.json"


# ---------------------------------------------------------------------------
# Per-user home channel persistence
# ---------------------------------------------------------------------------

def _home_channels_path() -> _Path:
    from hermes_constants import get_hermes_home
    return get_hermes_home() / _HOME_CHANNELS_FILE


def _load_home_channels() -> Dict[str, str]:
    try:
        return json.loads(_home_channels_path().read_text())
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return {}


def _save_home_channels(mapping: Dict[str, str]) -> None:
    try:
        _home_channels_path().write_text(
            json.dumps(mapping, ensure_ascii=False, indent=2)
        )
    except OSError as e:
        logger.warning("Failed to save home channels: %s", e)


# ---------------------------------------------------------------------------
# Requirements check
# ---------------------------------------------------------------------------

def check_skytower_requirements() -> bool:
    try:
        import socketio  # noqa: F401
        return True
    except ImportError:
        return False


def _is_connected(cfg: PlatformConfig) -> bool:
    token = cfg.extra.get("token") or os.getenv("SKYTOWER_TOKEN", "")
    url = cfg.extra.get("url") or os.getenv("SKYTOWER_URL", "")
    return bool(token and url)


def _env_enablement_fn() -> Optional[Dict[str, Any]]:
    """Seed PlatformConfig.extra from env vars so the gateway can auto-enable."""
    token = os.getenv("SKYTOWER_TOKEN", "")
    url = os.getenv("SKYTOWER_URL", "")
    if token and url:
        return {"token": token, "url": url}
    return None


def _apply_yaml_config(yaml_cfg: dict, skytower_cfg: dict) -> Optional[dict]:
    """Seed ``PlatformConfig.extra`` from ``platforms.skytower`` YAML keys.

    Implements the ``apply_yaml_config_fn`` contract (#24836).

    The shared YAML→extra bridging loop in ``load_gateway_config()`` only
    forwards ``channel_skill_bindings`` for Discord/Slack, and has no entry
    at all for ``default_skill`` / ``channel_names`` — both of which the
    Skytower adapter reads from ``config.extra`` (see module docstring for
    the documented config.yaml shape). Without this hook those settings are
    silently dropped and channel-skill bindings, the default skill, and
    channel display names never reach the adapter.
    """
    seeded: Dict[str, Any] = {}
    if "channel_skill_bindings" in skytower_cfg:
        seeded["channel_skill_bindings"] = skytower_cfg["channel_skill_bindings"]
    if "default_skill" in skytower_cfg:
        seeded["default_skill"] = skytower_cfg["default_skill"]
    if "channel_names" in skytower_cfg:
        seeded["channel_names"] = skytower_cfg["channel_names"]
    return seeded or None


# ---------------------------------------------------------------------------
# Adapter
# ---------------------------------------------------------------------------

class SkyTowerAdapter(BasePlatformAdapter):
    """Hermes platform adapter for Skytower Relay Server."""

    def __init__(self, config: PlatformConfig):
        super().__init__(config, Platform("skytower"))
        extra = config.extra or {}

        raw_token = extra.get("token") or os.getenv("SKYTOWER_TOKEN", "")
        if not raw_token or ":" not in raw_token:
            raise ValueError("SKYTOWER_TOKEN must be in 'agentId:rawToken' format")

        self._agent_id, _ = raw_token.split(":", 1)
        self._token = raw_token
        self._relay_url = extra.get("url") or os.getenv("SKYTOWER_URL", "")
        self._sio: Optional[Any] = None
        self._heartbeat_task: Optional[asyncio.Task] = None
        self._intentional_disconnect: bool = False
        # 에이전트 PC 자원 현황 (skytower #75). 변하지 않는 값은 첫 수집 때 한 번만 채운다.
        self._host_static: Optional[dict] = None
        # nvidia-smi 가 없거나 실패한 시각. 하트비트마다 실패 프로세스를 띄우지 않도록 10분 쉰다.
        self._gpu_probe_failed_at: float = 0.0

        self._home_channels: Dict[str, str] = _load_home_channels()
        self._file_handler: Optional[FileAccessHandler] = None
        # 웹 터미널 (skytower_terminal). 소켓은 connect() 에서 붙이고, 능력 조사 결과는 재접속해도 유지한다.
        self._terminal_handler = TerminalHandler(None)
        self._relay_capabilities: Dict[str, bool] = {}
        self._title_tasks: set = set()
        # gateway 는 send_chunk 에 chat_id 를 주지 않는다. 세션 task 는 메시지를
        # 받은 컨텍스트를 복사해 만들어지므로, ContextVar 에 넣어 두면 병렬 세션이
        # 있어도 각 task 가 자기 대화방을 본다. (전역 필드 하나로 두면 방 A 가
        # 스트리밍하는 중에 방 B 메시지가 오는 순간 A 의 청크가 B 로 샌다.)
        self._current_chat_id: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
            "skytower_current_chat_id", default=None
        )
        # 사용량 보고(usage_report.py): 지금 처리 중인 메시지의 세션 키. 같은 원리로 세션 task 안의
        # send/edit 가 자기 세션에 쌓인 몫을 꺼낸다. 컨텍스트 밖에서 불리면 방 → 세션 키 표를 본다.
        self._current_session_key: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
            "skytower_current_session_key", default=None
        )
        self._session_key_by_chat: Dict[str, str] = {}
        # 지금 처리 중인 메시지가 속한 스레드. 상태 메시지("💻 Running …")에는 reply_to 가 없어
        # relay 가 붙일 스레드를 추측해야 했고, 답을 먼저 보낸 뒤 이어지는 상태는 본문으로 샜다.
        # 같은 컨텍스트 복사 원리로 세션 task 안의 모든 send 가 이 스레드를 달고 나간다.
        # 방(chat_id)마다 마지막으로 적용한 (기본 성격, 역할) 의 지문. relay 는 캐시 없이 메시지마다
        # 두 값을 실어 보내므로, 여기서 지문이 같으면 프롬프트 프리픽스가 그대로라 LLM 프롬프트 캐시가
        # 유지되고, 다르면 그 턴에만 "갱신되었다" 한 줄을 붙여 긴 세션 중간의 변경을 따르게 한다.
        self._persona_seen: Dict[str, str] = {}
        self._current_thread_root: contextvars.ContextVar[Optional[int]] = contextvars.ContextVar(
            "skytower_current_thread_root", default=None
        )
        # 작업 방의 worktree (worktree.py): 방(conversation_id) → 마지막 결과, 방 → relay 에 마지막으로 알린 상태.
        # 만들기·지우기는 한 번에 하나만 (같은 브랜치를 원하는 방 둘이 동시에 와도 git 이 겹치지 않게).
        self._room_worktrees: Dict[str, Any] = {}
        self._worktree_reported: Dict[str, tuple] = {}
        self._worktree_lock = asyncio.Lock()
        # 공유 프로젝트 방은 chat_type="group" 이다. 어댑터 쪽 세션 키 계산이 게이트웨이와
        # 같은 결과를 내도록 extra 에도 적어 둔다 (실제 분리 해제는 _handle_relay_message 의
        # 방 단위 thread_id 가 한다 — 게이트웨이는 전역 설정을 보기 때문).
        if isinstance(self.config.extra, dict):
            self.config.extra.setdefault("group_sessions_per_user", False)

    # ── Per-user home channel ─────────────────────────────────────────────────

    def _get_user_home_conv(self, user_id: str) -> Optional[str]:
        return self._home_channels.get(user_id)

    def _set_user_home_conv(self, user_id: str, conv_id: str) -> None:
        self._home_channels[user_id] = conv_id
        _save_home_channels(self._home_channels)
        logger.info("Home channel set: user=%s → conv=%s", user_id, conv_id)

    # ── Connection ────────────────────────────────────────────────────────────

    @staticmethod
    def _apply_git_prompt_guard() -> None:
        """에이전트의 git 이 묻지 않고 바로 실패하게 게이트웨이 환경을 맞춘다 (git_guard.py). 실패해도 접속은 막지 않는다."""
        if git_guard is None:
            return
        try:
            changed = git_guard.apply_env()
            if not git_guard.is_active():
                logger.info("SkyTower: git prompt guard off (%s=0)", git_guard.SWITCH_ENV)
            elif changed:
                logger.info("SkyTower: git prompt guard on — set %s", ", ".join(changed))
        except Exception as exc:  # pragma: no cover - 방어
            logger.warning("SkyTower: git prompt guard not applied: %s", exc)

    async def connect(self, *, is_reconnect: bool = False) -> bool:
        if not self._relay_url:
            logger.error("SKYTOWER_URL is not set")
            return False

        # 다시 붙을 때도 부른다 (같은 값이면 바꾸지 않는다).
        self._apply_git_prompt_guard()

        import socketio

        self._sio = socketio.AsyncClient(
            reconnection=True,
            reconnection_delay=2,
            reconnection_delay_max=30,
        )
        # plugin-registered native handlers (upstream >= 2026-08); guarded so the plugin still runs on
        # older Hermes installs whose BasePlatformAdapter lacks _wire_plugin_handlers.
        _wire = getattr(self, "_wire_plugin_handlers", None)
        if _wire is not None:
            _wire(self._sio)

        @self._sio.event
        async def connect():
            self._intentional_disconnect = False
            self._relay_capabilities = {}
            # relay 가 다시 시작됐을 수 있다 — 다음 메시지에서 worktree 상태를 다시 알린다
            self._worktree_reported.clear()
            self._mark_connected()
            logger.info(
                "SkyTower connected: %s (agentId=%s)",
                self._relay_url, self._agent_id,
            )
            await self._sio.emit("heartbeat", await self._collect_metrics_async())
            if self._heartbeat_task is None or self._heartbeat_task.done():
                self._heartbeat_task = asyncio.create_task(self._heartbeat_loop())
            if os.getenv("SKYTOWER_PRINT_PAIR_CODE", "").lower() in ("1", "true", "yes"):
                await self._print_pairing_code()

        @self._sio.event
        async def disconnect():
            self._mark_disconnected()
            logger.warning("SkyTower disconnected")

        @self._sio.on("__disconnect_final")
        async def on_disconnect_final():
            if self._intentional_disconnect:
                return
            logger.warning(
                "SkyTower: socket.io gave up reconnecting — triggering gateway-level reconnect"
            )
            self._set_fatal_error(
                "disconnected", "SkyTower server disconnected", retryable=True
            )
            await self._notify_fatal_error()

        @self._sio.on("message")
        async def on_message(data: dict):
            await self._handle_relay_message(data)

        @self._sio.on("relay:capabilities")
        async def on_relay_capabilities(data: dict):
            if isinstance(data, dict):
                self._relay_capabilities = {
                    str(k): bool(v) for k, v in data.items()
                }
                logger.info("SkyTower relay capabilities: %s", self._relay_capabilities)

        # ── 파일시스템 접근 이벤트 ───────────────────────────────────────────

        self._file_handler = FileAccessHandler(self._sio)

        @self._sio.on("file:list")
        async def on_file_list(data: dict):
            try:
                await self._file_handler.handle_list(data)
            except Exception:
                logger.exception("file:list handler error — data=%s", data)

        @self._sio.on("file:read")
        async def on_file_read(data: dict):
            try:
                await self._file_handler.handle_read(data)
            except Exception:
                logger.exception("file:read handler error — data=%s", data)

        @self._sio.on("file:download")
        async def on_file_download(data: dict):
            asyncio.create_task(self._file_handler.handle_download(data))

        @self._sio.on("file:upload_start")
        async def on_file_upload_start(data: dict):
            try:
                await self._file_handler.handle_upload_start(data)
            except Exception:
                logger.exception("file:upload_start handler error — data=%s", data)

        @self._sio.on("file:upload_chunk")
        async def on_file_upload_chunk(data: dict):
            try:
                await self._file_handler.handle_upload_chunk(data)
            except Exception:
                logger.exception("file:upload_chunk handler error — data=%s", data)

        @self._sio.on("file:write")
        async def on_file_write(data: dict):
            try:
                await self._file_handler.handle_write(data)
            except Exception:
                logger.exception("file:write handler error — data=%s", data)

        @self._sio.on("file:delete")
        async def on_file_delete(data: dict):
            try:
                await self._file_handler.handle_delete(data)
            except Exception:
                logger.exception("file:delete handler error — data=%s", data)

        # ── 작업 방의 worktree 지우기 (skytower ADR 0022) — 돌려준 값이 ack 로 간다 ──

        @self._sio.on("worktree:remove")
        async def on_worktree_remove(data: dict):
            return await self._remove_room_worktree(data if isinstance(data, dict) else {})

        # ── 웹 터미널 (term:*) ───────────────────────────────────────────────

        self._terminal_handler.bind(self._sio)

        @self._sio.on("term:open")
        async def on_term_open(data: dict):
            try:
                await self._terminal_handler.handle_open(data)
            except Exception:
                logger.exception("term:open handler error — data=%s", data)

        @self._sio.on("term:input")
        async def on_term_input(data: dict):
            await self._terminal_handler.handle_input(data)

        @self._sio.on("term:resize")
        async def on_term_resize(data: dict):
            await self._terminal_handler.handle_resize(data)

        @self._sio.on("term:close")
        async def on_term_close(data: dict):
            await self._terminal_handler.handle_close(data)

        # ── 스킬 조회 이벤트 ──────────────────────────────────────────────────

        @self._sio.on("request:agent-skills")
        async def on_request_agent_skills(data: dict):
            await self._handle_agent_skills_request(data)

        try:
            await self._sio.connect(
                self._relay_url,
                auth={"token": self._token},
                transports=["websocket", "polling"],
                wait_timeout=10,
            )
        except Exception as e:
            logger.error("SkyTower connect error: %s", e)
            return False

        self._heartbeat_task = asyncio.create_task(self._heartbeat_loop())
        return True

    async def disconnect(self) -> None:
        self._intentional_disconnect = True
        self._running = False
        if self._heartbeat_task:
            self._heartbeat_task.cancel()
        try:
            await self._terminal_handler.close_all()
        except Exception as exc:
            logger.warning("terminal sessions not closed cleanly: %s", exc)
        if self._sio:
            await self._sio.disconnect()
        self._mark_disconnected()

    # ── Inbound routing ───────────────────────────────────────────────────────

    async def _handle_relay_message(self, data: dict) -> None:
        logger.debug("on_message received: direction=%r type=%r user_id=%r content=%r",
                     data.get("direction"), data.get("type"),
                     data.get("user_id"), str(data.get("content", ""))[:80])
        if data.get("direction") != "outbound":
            logger.warning("on_message dropped: direction=%r (expected 'outbound')", data.get("direction"))
            return

        msg_type = data.get("type", "text")
        file_content = data.get("file_content")

        if msg_type != "text" and not file_content:
            logger.warning("on_message dropped: type=%r with no file_content", msg_type)
            return

        user_id = data.get("user_id")
        if not user_id:
            logger.warning("on_message dropped: user_id missing")
            return

        user_str  = str(user_id)
        conv_str  = str(data["conversation_id"]) if data.get("conversation_id") else None
        user_name = data.get("user_name") or f"User {user_id}"
        content   = (data.get("content") or "").strip()

        if content == "/chatid":
            await self._handle_chatid(user_str, conv_str)
            return

        if content == "/sethome":
            if conv_str:
                await self._handle_sethome(user_str, conv_str)
            else:
                await self._reply_user(user_str, conv_str,
                    "❌ `/sethome`은 대화방 안에서만 사용할 수 있습니다.")
            return

        if content in ("/skills", "/skill-list"):
            await self._handle_skills_command(user_str, conv_str)
            return

        # ── file_content 처리 ─────────────────────────────────────────────────
        media_urls: List[str] = []
        media_types: List[str] = []
        message_type = MessageType.TEXT

        if file_content:
            content, media_urls, media_types, message_type = self._process_file_content(
                content, file_content, data
            )

        # 공유 프로젝트 방: relay 가 shared=true 와 project / participants 를 실어 보낸다.
        # 멘션 게이팅은 relay 가 한다 (mention_only 방에서만 멘션 없는 메시지를 거른다). 여기서는 그 결정을
        # 한 번 더 확인할 뿐, mention_only 가 꺼진 방(조직 워크스페이스의 1:1 방, "멘션 없이 응답" 설정)의
        # 멘션 없는 메시지는 그대로 받는다. 예전엔 mentioned=false 면 무조건 버려서, 그런 방의 메시지가
        # relay 는 전달했다고 하는데 에이전트는 영영 답하지 않았다 (skytower #57 보고).
        shared = bool(data.get("shared")) and bool(conv_str)
        if shared and data.get("mentioned") is False and data.get("mention_only"):
            logger.info("shared room message without mention dropped conv=%s (mention_only room)", conv_str)
            return

        # 이름 없이 만든 방의 첫 메시지면 relay 가 title_wanted 를 붙인다. 답을 늦추지 않도록
        # 제목은 따로 만들어 conversation_title 로 보낸다 (skytower ADR 0002).
        if data.get("title_wanted") and conv_str:
            self._spawn_conversation_title(conv_str, data.get("content") or "")

        # 이슈에서 시작한 공유 방 (skytower ADR 0022): Hermes 에 넘기기 전에 이 방의 git worktree 를 만들거나 이어 쓴다.
        # 준비되면 project.workdir 를 그 폴더로 바꿔 프롬프트·confinement 가 그 폴더를 쓴다. 만들지 못하면 넘기지 않고
        # 방에 까닭을 남긴다 — 조용히 공용 폴더로 돌아가면 다른 이슈 방과 브랜치·파일이 섞인다.
        room_wt = None
        if shared and isinstance(data.get("worktree"), dict):
            room_wt = await self._ensure_room_worktree(conv_str, data)
            if room_wt is not None and room_wt.state == "failed":
                await self._reply_worktree_failure(conv_str, data, room_wt)
                return
            if room_wt is not None and room_wt.state == "ready" and isinstance(data.get("project"), dict):
                data = {**data, "project": {**data["project"], "workdir": room_wt.path}}
            else:
                room_wt = None

        if shared:
            chat_id = _shared_chat_id(self._agent_id, conv_str)
        elif conv_str:
            chat_id = f"skytower:{self._agent_id}:{user_str}:{conv_str}"
        else:
            chat_id = f"skytower:{self._agent_id}:{user_str}"

        # ── 채널별 스킬 바인딩 & 프롬프트 해석 ──────────────────────────────
        from gateway.platforms.base import resolve_channel_skills, resolve_channel_prompt
        extra = self.config.extra or {}

        _lookup_id  = conv_str or user_str
        _parent_id  = user_str if conv_str else None

        auto_skill = resolve_channel_skills(extra, _lookup_id, _parent_id)
        if auto_skill is None:
            _default = (extra.get("default_skill") or "").strip()
            if _default:
                auto_skill = [_default]

        # 페르소나 두 겹 (skytower docs/hermes-skytower-adapter.md "페르소나 두 겹"):
        #   agent_persona    에이전트 기본 성격 — 모든 방에 같은 값, 개인 방에도 온다. "나는 누구인가"
        #   project.persona  그 공유 프로젝트에서의 역할 — 공유 방에만. "이 방에서 무엇을 하는가"
        # 그 뒤에 이 게이트웨이 설정의 channel_prompts. 뒤가 앞을 덮으므로 충돌하면 방에 가까운 쪽이 이긴다.
        agent_persona = (data.get("agent_persona") or "").strip() or None
        project_prompt = (_project_prompt(data.get("project"), data.get("participants")) if shared
                          else _personal_permissions_prompt(data.get("permissions")))
        # 이슈에서 시작한 방이면 그 이슈·PR (작업 3단계) — 프로젝트 겹 뒤, 설정의 channel_prompts 앞
        work_prompt = _work_item_prompt(data.get("work_items"))
        channel_prompt = _join_prompt_layers(
            agent_persona, project_prompt, _worktree_prompt(room_wt), work_prompt,
            resolve_channel_prompt(extra, _lookup_id, _parent_id),
        )
        # 지문은 성격·역할 본문만 본다 — 참여자가 바뀌어 project_prompt 가 달라진 것은 "역할 갱신" 이 아니다.
        _proj = data.get("project") if shared and isinstance(data.get("project"), dict) else {}
        notice = self._persona_change_notice(chat_id, agent_persona, (_proj.get("persona") or "").strip() or None)
        if notice:
            channel_prompt = _join_prompt_layers(channel_prompt, notice)

        channel_names: dict = extra.get("channel_names") or {}
        chat_topic: str | None = None
        if conv_str:
            chat_topic = channel_names.get(conv_str) or None

        self._current_chat_id.set(chat_id)
        _raw_root = data.get("thread_root_id")
        self._current_thread_root.set(int(_raw_root) if _raw_root not in (None, "") else None)

        # 스레드별 세션 분리는 설정으로 켠다. 켜면 스레드가 대화방 맥락을
        # 물려받지 않고 독립된 히스토리를 갖는다.
        thread_id = _thread_id(data) if extra.get("thread_sessions") else None
        # 공유 방은 방 하나 = 세션 하나여야 동료의 말을 같이 읽는다. 게이트웨이는 세션 키를
        # 만들 때 플랫폼 extra 가 아니라 전역 config.group_sessions_per_user(기본 True) 를
        # 보므로 extra 로는 못 막는다. 대신 build_session_key 가 thread_id 가 있으면
        # (thread_sessions_per_user 기본 False) 사용자 부분을 붙이지 않는 규칙을 쓴다:
        # 방 단위 thread_id 를 주면 전역 설정과 무관하게 사용자별 분리가 꺼진다.
        if shared and thread_id is None:
            thread_id = f"conv{conv_str}"

        project = data.get("project") if shared else None
        room_name = (project.get("name") if isinstance(project, dict) else None) or user_name
        source = self.build_source(
            chat_id=chat_id,
            chat_name=room_name if shared else user_name,
            chat_type="group" if shared else "dm",
            user_id=user_str,
            user_name=user_name,
            chat_topic=chat_topic,
            thread_id=thread_id,
        )
        reply_to_message_id, reply_to_text = _extract_reply_to(data)

        # 이 메시지가 돌 세션: 답을 보낼 때 그 세션에 쌓인 사용량을 꺼낸다 (usage_report.py).
        try:
            session_key = self._source_session_key(source)
        except Exception as exc:  # pragma: no cover - 방어
            session_key = None
            logger.debug("skytower: session key unavailable for usage report: %s", exc)
        if session_key:
            self._current_session_key.set(session_key)
            self._session_key_by_chat[chat_id] = session_key

        # 공유 프로젝트 방의 작업 폴더와 권한: 이 세션의 도구 호출을 소유자가 연 범위 안으로 제한한다
        # (confinement.py, ADR 0019). 공유 방에 permissions 가 없으면 파일·명령 끔으로 본다.
        # 개인 방은 보통 제한이 없지만, 에이전트 소유자가 아닌 사람의 개인 방에는 relay 가 top-level permissions
        # (파일·명령 끔)를 싣는다 (ADR 0020) — 그때는 같은 규칙으로 막는다. 없으면(소유자) 제한을 푼다.
        if confinement is not None:
            try:
                confinement.remember(
                    self._source_session_key(source),
                    (project or {}).get("workdir") if shared else None,
                    ((project or {}).get("permissions") or {}) if shared else data.get("permissions"),
                )
            except Exception as exc:
                logger.warning("skytower: confinement.remember failed (message still delivered): %s", exc)

        # 한 방에 여럿: 이 에이전트가 보지 못한 대화를 먼저 붙인다 (루트 전문이 그 바깥을 감싼다).
        peer_context = data.get("peer_context")
        if isinstance(peer_context, list) and peer_context and not _is_control_reply(content):
            content = _with_peer_context(content, peer_context)

        thread_root = data.get("thread_root")
        if (isinstance(thread_root, dict) and (thread_root.get("content") or "").strip()
                and not _is_control_reply(content)):
            content = _with_thread_context(content, thread_root)
            # relay 는 명시적 인용이 없을 때 reply_to 에 루트 요약을 채운다.
            # 전문을 이미 붙였으니 같은 글을 가리키는 포인터는 지운다.
            if reply_to_message_id is not None and str(thread_root.get("id")) == reply_to_message_id:
                reply_to_message_id = reply_to_text = None

        await self.handle_message(MessageEvent(
            text=content,
            message_type=message_type,
            source=source,
            message_id=str(data.get("id", "")),
            auto_skill=auto_skill,
            channel_prompt=channel_prompt,
            media_urls=media_urls,
            media_types=media_types,
            reply_to_message_id=reply_to_message_id,
            reply_to_text=reply_to_text,
        ))

    def _persona_change_notice(self, chat_id: str, agent_persona: Optional[str], project_persona: Optional[str]) -> Optional[str]:
        """이 방에서 (기본 성격, 역할) 이 지난 메시지와 달라졌으면 그 턴에만 붙일 한 줄을 돌려준다.

        처음 보는 방은 그냥 기록만 한다 — 세션 시작에 "갱신되었다" 를 붙이면 거짓말이다.
        """
        fingerprint = f"{agent_persona or ''}\x1f{project_persona or ''}"
        previous = self._persona_seen.get(chat_id)
        self._persona_seen[chat_id] = fingerprint
        if previous is None or previous == fingerprint:
            return None
        logger.info("persona layers changed for %s — notice appended for this turn", chat_id)
        return _PERSONA_CHANGED_NOTICE

    def _process_file_content(
        self,
        content: str,
        file_content: Dict[str, Any],
        data: Dict[str, Any],
    ) -> tuple:
        """file_content 필드를 처리하여 (content, media_urls, media_types, message_type)을 반환합니다."""
        media_urls: List[str] = []
        media_types: List[str] = []
        message_type = MessageType.TEXT
        fc_type = file_content.get("type")

        if fc_type == "image":
            mime = file_content.get("mimeType", "image/jpeg")
            raw_subtype = mime.split("/")[-1].lower() if "/" in mime else "jpeg"
            _ext_map = {"jpeg": ".jpg", "jpg": ".jpg", "png": ".png",
                        "gif": ".gif", "webp": ".webp", "bmp": ".bmp"}
            ext = _ext_map.get(raw_subtype, f".{raw_subtype}")
            try:
                raw_bytes = base64.b64decode(file_content["data"])
                cached_path = cache_image_from_bytes(raw_bytes, ext)
                media_urls.append(cached_path)
                media_types.append(mime)
                message_type = MessageType.PHOTO
                logger.info("file_content image cached: %s (%d bytes)", cached_path, len(raw_bytes))
            except Exception as e:
                logger.warning("Failed to cache file_content image: %s", e)
                file_name = data.get("file_name", "image")
                content = (content + f"\n\n[첨부 이미지: {file_name} — 처리 실패: {e}]").strip()

        elif fc_type == "text":
            text_data = file_content.get("data", "")
            file_name = data.get("file_name", "unnamed")
            truncated = file_content.get("truncated", False)
            truncation_note = " (처음 100KB만 표시)" if truncated else ""
            content = (
                content
                + f"\n\n[첨부 파일: {file_name}{truncation_note}]\n```\n{text_data}\n```"
            ).strip()

        elif fc_type == "file":
            size_bytes = file_content.get("size", 0)
            mime = file_content.get("mimeType", "unknown")
            file_name = data.get("file_name", "N/A")
            file_path = data.get("file_path", "N/A")
            size_kb = size_bytes / 1024
            content = (
                content
                + f"\n\n[첨부 파일]\n- 이름: {file_name}\n- 타입: {mime}"
                f"\n- 크기: {size_kb:.1f}KB\n- 경로: {file_path}"
            ).strip()

        else:
            logger.warning("Unknown file_content type: %r", fc_type)

        return content, media_urls, media_types, message_type

    # ── 대화방 제목 ───────────────────────────────────────────────────────────

    def _spawn_conversation_title(self, conv_id: str, text: str) -> None:
        task = asyncio.create_task(self._send_conversation_title(conv_id, text))
        # 끝나기 전에 가비지 컬렉션되지 않도록 붙잡아 둔다
        self._title_tasks.add(task)
        task.add_done_callback(self._title_tasks.discard)

    async def _send_conversation_title(self, conv_id: str, text: str) -> None:
        """hermes 제목 생성기(agent.title_generator)로 제목을 만들어 relay 에 보낸다.

        upstream 의 제목 콜백은 Telegram·Discord 에만 연결되어 있어 같은 함수를 직접 부른다 —
        같은 모델 설정(auxiliary.title_generation)과 안전장치를 그대로 쓴다. 실패하면 조용히
        넘어간다: relay 가 첫 줄로 붙인 임시 제목이 남는다.
        """
        try:
            from agent.title_generator import generate_title
        except ImportError:
            logger.debug("skytower: agent.title_generator unavailable — conversation title skipped")
            return
        # "@Hermes 로그인 버그 봐줘" 의 멘션은 제목감이 아니다
        text = _LEADING_MENTIONS.sub("", text.strip())
        if not text:
            return
        try:
            title = await asyncio.to_thread(generate_title, text)
        except Exception as exc:
            logger.warning("skytower: title generation failed conv=%s: %s", conv_id, exc)
            return
        if not title or not self._sio or not self._sio.connected:
            return
        try:
            await self._sio.emit("conversation_title", {"conversation_id": int(conv_id), "title": title})
            logger.info("skytower: conversation title conv=%s %r", conv_id, title)
        except Exception as exc:
            logger.warning("skytower: conversation_title emit failed conv=%s: %s", conv_id, exc)

    # ── 메시지 전송 헬퍼 ──────────────────────────────────────────────────────

    async def _reply_user(
        self, user_id: str, conv_id: Optional[str], text: str
    ) -> None:
        if not self._sio or not self._sio.connected:
            return
        payload: Dict[str, Any] = {"content": text, "type": "text"}
        if conv_id:
            payload["target_conversation_id"] = int(conv_id)
        else:
            payload["target_user_id"] = int(user_id)
        await self._sio.emit("message_done", payload)

    async def _reply_conv(self, conv_id: str, text: str) -> None:
        if self._sio and self._sio.connected:
            await self._sio.emit("message_done", {
                "content": text,
                "type": "text",
                "target_conversation_id": int(conv_id),
            })

    # ── 작업 방의 worktree (worktree.py, skytower ADR 0022) ──────────────────

    async def _ensure_room_worktree(self, conv_str: str, data: dict) -> Any:
        """이 방의 worktree 를 준비하고 결과(Outcome)를 relay 에 알린다. 기능이 꺼져 있으면 None (지금처럼 공용 폴더)."""
        if room_worktree is None or not room_worktree.enabled():
            return None
        spec = data.get("worktree") or {}
        project = data.get("project") if isinstance(data.get("project"), dict) else {}
        base = project.get("base_workdir") or project.get("workdir")
        branch = spec.get("branch") if isinstance(spec.get("branch"), str) else ""
        def usable(outcome: Any) -> bool:
            return (outcome is not None and outcome.state == "ready" and outcome.branch == branch
                    and bool(outcome.local_path) and os.path.isdir(outcome.local_path))

        cached = self._room_worktrees.get(conv_str)
        # 이미 준비된 폴더가 그대로 있으면 git 을 부르지 않는다 (메시지마다 오는 요청)
        if usable(cached):
            return cached
        async with self._worktree_lock:
            # 같은 방의 앞 메시지가 막 만들었으면 그것을 쓴다 (처음 만드는 동안 메시지가 또 온 경우)
            cached = self._room_worktrees.get(conv_str)
            if usable(cached):
                return cached
            # 처음 만들거나 실패 뒤 다시 할 때만 "준비 중" — 쓰지 않는 방(unsupported)은 조용히 다시 본다
            if cached is None or cached.state != "unsupported":
                await self._report_worktree(conv_str, room_worktree.Outcome("creating", branch))
            try:
                outcome = await asyncio.wait_for(asyncio.to_thread(room_worktree.ensure, base, spec),
                                                 timeout=_WORKTREE_ENSURE_TIMEOUT)
            except asyncio.TimeoutError:
                outcome = room_worktree.Outcome("failed", branch, "timeout", "작업 폴더를 준비하는 데 너무 오래 걸립니다.")
            except Exception as exc:  # pragma: no cover - 방어
                logger.exception("skytower worktree: ensure failed conv=%s", conv_str)
                outcome = room_worktree.Outcome("failed", branch, "plugin_error", f"플러그인 오류: {exc}")
            self._room_worktrees[conv_str] = outcome
        logger.info("skytower worktree: conv=%s state=%s branch=%s path=%s code=%s",
                    conv_str, outcome.state, outcome.branch, outcome.path, outcome.code)
        await self._report_worktree(conv_str, outcome)
        return outcome

    async def _report_worktree(self, conv_str: str, outcome: Any) -> None:
        """relay 에 worktree:status. 같은 상태를 거듭 알리지 않는다 (다시 붙으면 다시 알린다)."""
        if not self._sio or not self._sio.connected:
            return
        payload = outcome.status(int(conv_str))
        key = (payload.get("state"), payload.get("path"), payload.get("code"), payload.get("branch"))
        if self._worktree_reported.get(conv_str) == key:
            return
        self._worktree_reported[conv_str] = key
        try:
            ack = await self._sio.call("worktree:status", payload, timeout=5)
            if isinstance(ack, dict) and not ack.get("ok"):
                logger.warning("skytower worktree: relay ignored status conv=%s: %s", conv_str, ack.get("error"))
        except Exception as exc:
            self._worktree_reported.pop(conv_str, None)
            logger.debug("skytower worktree: status not sent conv=%s: %s", conv_str, exc)

    async def _reply_worktree_failure(self, conv_str: str, data: dict, outcome: Any) -> None:
        """worktree 를 만들지 못해 메시지를 넘기지 않았다고 방에 답한다. 그 사람 메시지에 대한 답으로 남겨 relay 의 대기열도 비운다."""
        if not self._sio or not self._sio.connected:
            return
        text = (f"⚠️ 이 방의 작업 폴더(git worktree, 브랜치 `{outcome.branch}`)를 준비하지 못해 이 메시지를 처리하지 않았습니다.\n\n"
                f"{outcome.message or outcome.code}\n\n고친 뒤 메시지를 다시 보내 주세요.")
        payload: Dict[str, Any] = {"content": text, "type": "text", "target_conversation_id": int(conv_str)}
        rid = _reply_to_id(str(data.get("id"))) if data.get("id") not in (None, "") else None
        if rid is not None:
            payload["reply_to_id"] = rid
        root = _reply_to_id(str(data.get("thread_root_id"))) if data.get("thread_root_id") not in (None, "") else None
        if root is not None:
            payload["target_thread_root_id"] = root
        try:
            await self._sio.emit("message_done", payload)
        except Exception as exc:  # pragma: no cover - 방어
            logger.warning("skytower worktree: failure reply not sent conv=%s: %s", conv_str, exc)

    async def _remove_room_worktree(self, data: dict) -> Dict[str, Any]:
        """relay 의 worktree:remove. 바뀐 파일이 있으면 지우지 않는다 (dirty). 지웠으면 그 폴더를 쓰던 캐시를 비운다."""
        if room_worktree is None:
            return {"ok": False, "code": "unsupported"}
        async with self._worktree_lock:
            try:
                res = await asyncio.to_thread(room_worktree.remove, data.get("repo_dir"), data.get("path"))
            except Exception as exc:  # pragma: no cover - 방어
                logger.exception("skytower worktree: remove failed")
                res = {"ok": False, "code": "git_error", "message": str(exc)}
        if res.get("ok") or res.get("code") == "not_worktree":
            for conv, outcome in list(self._room_worktrees.items()):
                if getattr(outcome, "path", None) == data.get("path"):
                    self._room_worktrees.pop(conv, None)
                    self._worktree_reported.pop(conv, None)
        logger.info("skytower worktree: remove path=%s → %s", data.get("path"), res)
        return res

    # ── /chatid ───────────────────────────────────────────────────────────────

    async def _handle_chatid(self, user_id: str, conv_id: Optional[str]) -> None:
        if conv_id:
            jid = f"skytower:{self._agent_id}:{user_id}:{conv_id}"
        else:
            jid = f"skytower:{self._agent_id}:{user_id}"

        text = (
            f"**현재 채팅방 JID**\n"
            f"`{jid}`\n\n"
            f"• Agent ID: `{self._agent_id}`\n"
            f"• User ID: `{user_id}`\n"
            f"• Conversation ID: `{conv_id or '없음'}`"
        )

        if self._sio and self._sio.connected:
            payload: Dict[str, Any] = {"content": text, "type": "text"}
            if conv_id:
                payload["target_conversation_id"] = int(conv_id)
            else:
                payload["target_user_id"] = int(user_id)
            await self._sio.emit("message_done", payload)

    # ── /skills ───────────────────────────────────────────────────────────────

    async def _handle_skills_command(self, user_id: str, conv_id: Optional[str]) -> None:
        try:
            from agent.skill_commands import scan_skill_commands
            skill_cmds = scan_skill_commands()

            if not skill_cmds:
                text = "📦 설치된 스킬이 없습니다.\n`hermes skills install <skill-name>`으로 스킬을 설치하세요."
            else:
                lines = ["**🧩 사용 가능한 스킬 목록**\n"]
                for cmd_key, info in sorted(skill_cmds.items()):
                    desc = info.get("description", "")
                    slug = cmd_key.lstrip("/")
                    if desc:
                        lines.append(f"• `/{slug}` — {desc}")
                    else:
                        lines.append(f"• `/{slug}`")
                lines.append(f"\n총 **{len(skill_cmds)}개** 스킬 설치됨")
                lines.append("스킬을 사용하려면 `/skill-name` 형식으로 입력하세요.")
                text = "\n".join(lines)
        except Exception as e:
            logger.warning("Failed to list skills: %s", e)
            text = "⚠️ 스킬 목록을 불러오는 중 오류가 발생했습니다."

        await self._reply_user(user_id, conv_id, text)

    # ── /sethome ──────────────────────────────────────────────────────────────

    async def _handle_sethome(self, user_id: str, conv_id: str) -> None:
        prev = self._get_user_home_conv(user_id)
        self._set_user_home_conv(user_id, conv_id)

        msg = "✅ 이 대화가 홈 채널로 설정됐습니다."
        if prev and prev != conv_id:
            msg += f"\n이전 홈 채널: Conv #{prev}"

        await self._reply_conv(conv_id, msg)

    # ── request:agent-skills ─────────────────────────────────────────────────

    async def _handle_agent_skills_request(self, data: dict) -> None:
        if not self._sio or not self._sio.connected:
            return
        request_id = data.get("requestId", "")
        logger.info("[skills] Responding to skills request: %s", request_id)
        try:
            from agent.skill_commands import scan_skill_commands
            skill_cmds = scan_skill_commands()
            skills = [
                {"command": cmd, "description": info.get("description", "")}
                for cmd, info in sorted(skill_cmds.items())
            ]
        except Exception as e:
            logger.warning("[skills] Failed to scan skill commands: %s", e)
            skills = []
        await self._sio.emit("agent:skills-response", {
            "requestId": request_id,
            "skills": skills,
            "metadata": {
                "agentType": "hermes",
                "agentName": "Hermes Agent",
                "version": "1.0.0",
            },
        })

    # ── Outbound (표준) ───────────────────────────────────────────────────────

    @staticmethod
    def _chat_id_targets(chat_id: str) -> Dict[str, int]:
        """chat_id(``skytower:agentId:userId[:convId]``)에서 relay 타겟 필드를 추출한다."""
        user_id, conversation_id = _parse_chat_id(chat_id)
        targets: Dict[str, int] = {}
        if conversation_id:
            targets["target_conversation_id"] = conversation_id
        elif user_id:
            targets["target_user_id"] = user_id
        return targets

    async def send(
        self,
        chat_id: str,
        content: str,
        reply_to: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> SendResult:
        # 본문의 `![설명](PC 의 그림 경로)` 는 relay 에 올려 첨부로 바꾼다 — 첫 그림은 이 답에, 나머지는 뒤따르는 메시지로
        content, attachments = await self._lift_local_images(content)
        result = await self._send_done(chat_id, content, reply_to, attachments[0] if attachments else None)
        for attachment in attachments[1:]:
            await self._send_done(chat_id, "", reply_to, attachment)
        return result

    async def _send_done(
        self,
        chat_id: str,
        content: str,
        reply_to: Optional[str] = None,
        attachment: Optional[Dict[str, str]] = None,
    ) -> SendResult:
        """message_done 하나를 보낸다. attachment 는 relay 에 올려 둔 첨부(file_path · file_name · mime_type)."""
        if not self._sio or not self._sio.connected:
            return SendResult(success=False, error="Not connected to Skytower Relay")

        payload: Dict[str, Any] = {"content": content, "type": "text"}
        if attachment:
            payload.update(attachment)
        payload.update(self._chat_id_targets(chat_id))
        # 어떤 사용자 메시지에 대한 답인지 relay에 남긴다 (message.reply_to_id)
        rid = _reply_to_id(reply_to)
        if rid is not None:
            payload["reply_to_id"] = rid
        # 처리 중인 메시지가 스레드 안이면 상태·답 모두 그 스레드로 (relay 의 target_thread_root_id)
        thread_root = self._current_thread_root.get()
        if thread_root is not None and "target_conversation_id" in payload:
            payload["target_thread_root_id"] = thread_root

        # 이 세션에서 지난번 메시지 뒤로 쓴 토큰과 지금 맥락 크기 (relay 가 usage_detail 을 알릴 때만)
        usage_key, usage_fields = self._take_usage(chat_id)
        payload.update(usage_fields)

        logger.info(
            "[REASONING_DEBUG] adapter.send -> message_done content_head=%r",
            content[:120],
        )

        try:
            if self._relay_capabilities.get("message_ack"):
                ack = await self._sio.call("message_done", payload, timeout=8)
                message_id = None
                if isinstance(ack, dict):
                    message_id = ack.get("message_id") or ack.get("id")
                return SendResult(
                    success=True,
                    message_id=str(message_id) if message_id else None,
                )

            await self._sio.emit("message_done", payload)
            return SendResult(success=True)
        except Exception as e:
            self._put_back_usage(usage_key, usage_fields)
            return SendResult(success=False, error=str(e))

    # ── 첨부 보내기 (skytower #201) ───────────────────────────────────────────
    #
    # 에이전트가 만든 그림·영상·파일을 relay 에 올리고(POST /api/agents/attachments), 돌려받은 경로를
    # message_done 의 file_path 에 실어 보낸다. 캡션과 첨부가 한 메시지가 되고, 파일이 relay 에 있어서
    # 이 PC 가 꺼져 있어도 방에서 보인다. relay 가 attachments 기능을 알리지 않거나(구버전) 올리기에
    # 실패하면 Hermes 기본 동작(전달 실패 안내)으로 돌아간다.

    _ATTACHMENT_UPLOAD_TIMEOUT = 120

    async def _upload_attachment(self, path: str, file_name: Optional[str] = None) -> Optional[Dict[str, str]]:
        """파일을 relay 에 올린다. message_done 에 실을 필드를, 올리지 못하면 None 을 돌려준다."""
        if not self._relay_capabilities.get("attachments"):
            logger.info("skytower: relay does not accept attachments — falling back")
            return None
        local = _Path(os.path.expanduser(str(path)))
        name = file_name or local.name
        mime = mimetypes.guess_type(name)[0] or mimetypes.guess_type(local.name)[0] or "application/octet-stream"
        try:
            data = await asyncio.to_thread(local.read_bytes)
            import httpx
            async with httpx.AsyncClient(timeout=self._ATTACHMENT_UPLOAD_TIMEOUT) as client:
                resp = await client.post(
                    f"{self._relay_url.rstrip('/')}/api/agents/attachments",
                    headers={"Authorization": f"Bearer {self._token}"},
                    files={"file": (name, data, mime)},
                )
            if resp.status_code != 201:
                logger.warning("skytower: attachment upload refused: %s %s", resp.status_code, resp.text[:200])
                return None
            stored = resp.json()
            if not stored.get("file_path"):
                logger.warning("skytower: attachment upload returned no file_path")
                return None
            return {
                "file_path": stored["file_path"],
                "file_name": stored.get("file_name") or name,
                "mime_type": stored.get("mime_type") or mime,
            }
        except Exception as exc:
            # 경로는 로그에만 남긴다 (대화로 나가면 PC 폴더 구조가 드러난다)
            logger.warning("skytower: attachment upload failed for %s: %s", local, exc)
            return None

    # 에이전트는 그림을 MEDIA: 대신 본문에 `![설명](/home/me/out/a.png)` 로 적기도 한다. 그대로 두면 웹은 이 PC 가
    # 켜져 있을 때만 그림을 받아 오고, svg 는 Hermes 가 그림으로 다루지도 않는다. 그런 그림을 relay 에 올리고
    # 본문에서는 그 문법을 뺀다. 올리지 못한 그림은 본문에 그대로 남는다 (웹이 PC 에서 받아 그린다).

    _LOCAL_IMAGE_MD = re.compile(r"!\[[^\]\n]*\]\(\s*<?([^)\n<>]+?)>?\s*\)")
    _LOCAL_IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg"})
    _LOCAL_IMAGE_LIMIT = 5

    @classmethod
    def _local_image_path(cls, target: str) -> Optional[_Path]:
        """그림 문법의 주소가 이 PC 에 있는 그림 파일이면 그 경로. 웹 주소·상대 경로·없는 파일은 None."""
        raw = target.strip()
        if re.match(r"^file:", raw, re.I):
            raw = re.sub(r"^file:(//)?", "", raw, flags=re.I)
            if re.match(r"^/[a-zA-Z]:[\\/]", raw):
                raw = raw[1:]
        elif re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]+:", raw) and not re.match(r"^[a-zA-Z]:[\\/]", raw):
            return None
        try:
            local = _Path(os.path.expanduser(raw))
            if local.suffix.lower() not in cls._LOCAL_IMAGE_EXTS or not local.is_absolute() or not local.is_file():
                return None
            return local
        except (OSError, ValueError):
            return None

    async def _lift_local_images(self, content: str) -> tuple:
        """``(그림 문법을 뺀 본문, [올린 첨부])``. 올린 것이 없으면 본문은 그대로다."""
        if not content or "![" not in content or not self._relay_capabilities.get("attachments"):
            return content, []
        attachments: List[Dict[str, str]] = []
        uploaded: Dict[str, bool] = {}
        for match in self._LOCAL_IMAGE_MD.finditer(content):
            target = match.group(1)
            if target in uploaded or len(attachments) >= self._LOCAL_IMAGE_LIMIT:
                continue
            local = self._local_image_path(target)
            if local is None:
                continue
            attachment = await self._upload_attachment(str(local))
            uploaded[target] = attachment is not None
            if attachment is not None:
                attachments.append(attachment)
        if not attachments:
            return content, []
        stripped = self._LOCAL_IMAGE_MD.sub(lambda m: "" if uploaded.get(m.group(1)) else m.group(0), content)
        stripped = re.sub(r"\n{3,}", "\n\n", stripped).strip()
        return stripped, attachments

    async def _send_attachment(
        self, chat_id: str, path: str, caption: Optional[str], reply_to: Optional[str],
        file_name: Optional[str] = None,
    ) -> Optional[SendResult]:
        """첨부 하나를 방에 보낸다. 올리지 못했으면 None (부르는 쪽이 기본 동작으로 돌아간다)."""
        attachment = await self._upload_attachment(path, file_name)
        if attachment is None:
            return None
        return await self._send_done(chat_id, caption or "", reply_to, attachment)

    async def send_image_file(
        self, chat_id: str, image_path: str, caption: Optional[str] = None,
        reply_to: Optional[str] = None, metadata: Optional[Dict[str, Any]] = None, **kwargs,
    ) -> SendResult:
        sent = await self._send_attachment(chat_id, image_path, caption, reply_to)
        if sent is not None:
            return sent
        return await super().send_image_file(chat_id, image_path, caption, reply_to, metadata, **kwargs)

    async def send_video(
        self, chat_id: str, video_path: str, caption: Optional[str] = None,
        reply_to: Optional[str] = None, metadata: Optional[Dict[str, Any]] = None, **kwargs,
    ) -> SendResult:
        sent = await self._send_attachment(chat_id, video_path, caption, reply_to)
        if sent is not None:
            return sent
        return await super().send_video(chat_id, video_path, caption, reply_to, metadata, **kwargs)

    async def send_voice(
        self, chat_id: str, audio_path: str, caption: Optional[str] = None,
        reply_to: Optional[str] = None, metadata: Optional[Dict[str, Any]] = None, **kwargs,
    ) -> SendResult:
        sent = await self._send_attachment(chat_id, audio_path, caption, reply_to)
        if sent is not None:
            return sent
        return await super().send_voice(chat_id, audio_path, caption, reply_to, metadata, **kwargs)

    async def send_document(
        self, chat_id: str, file_path: str, caption: Optional[str] = None,
        file_name: Optional[str] = None, reply_to: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None, **kwargs,
    ) -> SendResult:
        sent = await self._send_attachment(chat_id, file_path, caption, reply_to, file_name=file_name)
        if sent is not None:
            return sent
        return await super().send_document(chat_id, file_path, caption, file_name, reply_to, metadata, **kwargs)

    async def edit_message(
        self,
        chat_id: str,
        message_id: str,
        content: str,
        *,
        finalize: bool = False,
    ) -> SendResult:
        if not self._relay_capabilities.get("edit_message"):
            return await super().edit_message(chat_id, message_id, content, finalize=finalize)

        if not self._sio or not self._sio.connected:
            return SendResult(success=False, error="Not connected to Skytower Relay")

        # 스트리밍 답은 편집으로 끝난다. 마지막 편집에서 본문의 PC 그림을 올리고, 편집이 끝난 뒤 첨부 메시지로 잇는다.
        attachments: List[Dict[str, str]] = []
        if finalize:
            content, attachments = await self._lift_local_images(content)

        payload: Dict[str, Any] = {
            "message_id": message_id,
            "content": content,
            "finalize": finalize,
        }
        payload.update(self._chat_id_targets(chat_id))
        # 스트리밍 답의 마지막 편집에만 싣는다. 중간 편집은 내용만 바뀐다 (relay 는 finalize 일 때 더한다).
        usage_key, usage_fields = self._take_usage(chat_id) if finalize else (None, {})
        payload.update(usage_fields)

        logger.info(
            "[REASONING_DEBUG] adapter.edit_message -> message_edit content_head=%r finalize=%s",
            content[:120], finalize,
        )

        try:
            ack = await self._sio.call("message_edit", payload, timeout=8)
            success = ack.get("success", True) if isinstance(ack, dict) else True
            if not success:
                self._put_back_usage(usage_key, usage_fields)
            if success:
                for attachment in attachments:
                    await self._send_done(chat_id, "", None, attachment)
            return SendResult(success=bool(success), message_id=message_id)
        except Exception as e:
            self._put_back_usage(usage_key, usage_fields)
            return SendResult(success=False, error=str(e))

    # ── 사용량 보고 (usage_report.py) ─────────────────────────────────────────

    def _take_usage(self, chat_id: Optional[str]) -> tuple:
        """``(세션 키, payload 에 합칠 {"usage", "context"})``. 실을 것이 없으면 ``(None, {})``.

        세션 키는 이 메시지를 처리 중인 세션 task 의 것을 먼저 쓴다. 다른 방으로 보내는 send 이거나
        컨텍스트 밖이면 그 방에 마지막으로 온 메시지의 세션 키를 쓴다.
        """
        if usage_report is None or not self._relay_capabilities.get("usage_detail"):
            return None, {}
        key = None
        if chat_id and self._current_chat_id.get() == chat_id:
            key = self._current_session_key.get()
        if not key:
            key = self._session_key_by_chat.get(chat_id or "")
        fields = usage_report.take(key) if key else None
        return (key, fields) if fields else (None, {})

    @staticmethod
    def _put_back_usage(key: Optional[str], fields: Dict[str, Any]) -> None:
        """보내지 못한 몫은 다음 메시지에 실리도록 되돌린다."""
        if usage_report is not None and key and fields:
            usage_report.put_back(key, fields)

    async def send_typing(self, chat_id: str, metadata: Optional[Dict[str, Any]] = None) -> None:
        if not self._relay_capabilities.get("typing"):
            return
        if not self._sio or not self._sio.connected:
            return
        try:
            await self._sio.emit("typing", self._chat_id_targets(chat_id))
        except Exception:
            pass

    async def get_chat_info(self, chat_id: str) -> Dict[str, Any]:
        user_id, conversation_id = _parse_chat_id(chat_id)
        if user_id is None and conversation_id is not None:
            return {"name": f"SkyTower Room {conversation_id}", "type": "group", "platform": "skytower"}
        who = user_id if user_id is not None else "unknown"
        return {"name": f"SkyTower User {who}", "type": "dm", "platform": "skytower"}

    # ── 스트리밍 extras ───────────────────────────────────────────────────────

    def _chunk_targets(self, chat_id: Optional[str]) -> Optional[Dict[str, int]]:
        """청크의 대상. 인자가 없으면 현재 세션 컨텍스트에서 읽는다. 모르면 None."""
        chat_id = chat_id or self._current_chat_id.get()
        if not chat_id:
            return None
        return self._chat_id_targets(chat_id) or None

    async def send_chunk(self, text: str, chat_id: Optional[str] = None) -> None:
        # 대상을 붙여야 relay 가 그 대화방에만 청크를 보낸다. 대상을 모르면 엉뚱한
        # 방에 보내느니 버린다 — 이 에이전트를 보는 모든 화면에 남의 대화방 청크가
        # 흘러 들어가는 것보다 낫다.
        if not (self._sio and self._sio.connected):
            return
        targets = self._chunk_targets(chat_id)
        if targets is None:
            logger.warning("send_chunk dropped: no target conversation in this context")
            return
        try:
            await self._sio.emit("message_chunk", {"text": text, **targets})
        except Exception:
            pass

    async def send_thinking_chunk(self, text: str, chat_id: Optional[str] = None) -> None:
        """실시간 reasoning 스트리밍 — gateway hook이 있을 때 호출됨 (Option B).

        현재(Option C)는 gateway/run.py에 hook이 없으므로 호출되지 않는다.
        향후 upstream PR이 merge되면 gateway가 이 메서드를 직접 호출한다.
        """
        if not self._sio or not self._sio.connected:
            return
        targets = self._chunk_targets(chat_id)
        if targets is None:
            logger.warning("thinking_chunk dropped: no target conversation in this context")
            return
        try:
            await self._sio.emit("thinking_chunk", {"text": text, **targets})
        except Exception as e:
            logger.debug("thinking_chunk emit failed: %s", e)

    async def send_notification(
        self, title: str, body: str = "", level: str = "info"
    ) -> None:
        if self._sio and self._sio.connected:
            try:
                await self._sio.emit("notify", {"level": level, "title": title, "body": body})
            except Exception:
                pass

    # ── Heartbeat ─────────────────────────────────────────────────────────────

    async def _heartbeat_loop(self) -> None:
        while self._running:
            await asyncio.sleep(30)
            if self._sio and self._sio.connected:
                try:
                    await self._sio.emit("heartbeat", await self._collect_metrics_async())
                except Exception:
                    pass

    async def _collect_metrics_async(self) -> dict:
        """지표 수집을 스레드로 보낸다 — nvidia-smi 프로세스와 /proc 읽기가 이벤트 루프를 막지 않게."""
        try:
            return await asyncio.to_thread(self._collect_metrics)
        except Exception as exc:  # 수집이 실패해도 하트비트는 나가야 한다 (온라인 판정)
            logger.debug("skytower: metrics collection failed: %s", exc)
            return {"cpu": 0.0, "mem": 0.0, "disk": 0.0, "agent_type": "hermes"}

    def _collect_metrics(self) -> dict:
        """하트비트 페이로드. 기존 퍼센트 키(cpu/mem/disk/agent_type)는 그대로 두고 `host` 를 더한다 (skytower #75).

        relay 는 이 객체를 agents.metadata 에 merge 하고 agent_heartbeat 로 흘린다. 모르는 키를 버리지
        않으므로 relay·웹보다 먼저 배포해도 된다.
        """
        # 이 PC 가 지원하는 터미널 기능 (pty·guard 셸·격리 수단). 첫 조사만 느리고 그 뒤는 캐시.
        capabilities: Dict[str, Any] = {"terminal": self._terminal_handler.capabilities()}
        # 작업 방마다 worktree (ADR 0022). 이것이 있어야 relay 가 메시지에 worktree 를 싣는다. SKYTOWER_WORKTREE=0 이면 알리지 않는다.
        if room_worktree is not None and room_worktree.enabled():
            capabilities["worktree"] = {"version": 1}
        try:
            import psutil
        except ImportError:
            return {"cpu": 0.0, "mem": 0.0, "disk": 0.0, "agent_type": "hermes", "host": None, "capabilities": capabilities}

        if self._host_static is None:
            self._host_static = _collect_host_static(psutil)
        static = self._host_static

        cpu_percent = _safe(lambda: float(psutil.cpu_percent(interval=None)))
        mem = _safe(psutil.virtual_memory)
        disk_path = static.get("disk_path") or "/"
        disk = _safe(lambda: psutil.disk_usage(disk_path))
        freq = _safe(psutil.cpu_freq)

        host = {
            "hostname": static.get("hostname"),
            "os": static.get("os"),
            "arch": static.get("arch"),
            "python": static.get("python"),
            "cpu": {
                "model": static.get("cpu_model"),
                "cores_physical": static.get("cores_physical"),
                "cores_logical": static.get("cores_logical"),
                "percent": cpu_percent,
                "freq_mhz": round(freq.current) if freq is not None and getattr(freq, "current", None) else None,
            },
            "memory": {
                "total_bytes": int(mem.total) if mem is not None else None,
                "used_bytes": int(mem.total - mem.available) if mem is not None else None,
                "percent": float(mem.percent) if mem is not None else None,
            },
            "disk": {
                "path": disk_path,
                "total_bytes": int(disk.total) if disk is not None else None,
                "used_bytes": int(disk.used) if disk is not None else None,
                "percent": float(disk.percent) if disk is not None else None,
            },
            "gpus": self._collect_gpus(),
            "sampled_at": datetime.now(timezone.utc).isoformat(),
        }
        return {
            "cpu": cpu_percent if cpu_percent is not None else 0.0,
            "mem": host["memory"]["percent"] if host["memory"]["percent"] is not None else 0.0,
            "disk": host["disk"]["percent"] if host["disk"]["percent"] is not None else 0.0,
            "agent_type": "hermes",
            "host": host,
            "capabilities": capabilities,
        }

    _GPU_PROBE_RETRY_SECS = 10 * 60

    def _collect_gpus(self) -> list:
        """nvidia-smi 로 GPU 이름·사용률·VRAM. 없거나 실패하면 [] 이고 10분 동안 다시 묻지 않는다."""
        if self._gpu_probe_failed_at and time.monotonic() - self._gpu_probe_failed_at < self._GPU_PROBE_RETRY_SECS:
            return []
        text = _run_nvidia_smi()
        if text is None:
            self._gpu_probe_failed_at = time.monotonic()
            return []
        self._gpu_probe_failed_at = 0.0
        return _parse_nvidia_smi(text)

    # ── 온보딩 ────────────────────────────────────────────────────────────────

    async def _print_pairing_code(self) -> None:
        try:
            import httpx
            async with httpx.AsyncClient(timeout=10) as client:
                resp = await client.post(
                    f"{self._relay_url}/api/agents/pairing-code",
                    headers={"Authorization": f"Bearer {self._token}"},
                    json={"expiresMinutes": 10, "maxUses": 1},
                )
                resp.raise_for_status()
                data = resp.json()
            print("=" * 40)
            print(f"  친구 추가 코드: {data.get('code', 'N/A')}")
            print(f"  URL: {data.get('pairUrl', 'N/A')}")
            print("  유효시간: 10분")
            print("=" * 40)
        except Exception as e:
            logger.warning("Failed to fetch pairing code: %s", e)


# ── 에이전트 PC 자원 현황 (skytower #75) ─────────────────────────────────────

def _safe(fn):
    """best-effort 수집: 실패하면 None."""
    try:
        return fn()
    except Exception:
        return None


def _cpu_model_name() -> Optional[str]:
    """CPU 모델명. Linux /proc/cpuinfo → macOS sysctl → Windows 레지스트리 → platform.processor()."""
    system = platform.system()
    try:
        if system == "Linux":
            with open("/proc/cpuinfo", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    if line.lower().startswith("model name"):
                        return line.split(":", 1)[1].strip() or None
        elif system == "Darwin":
            out = subprocess.run(["sysctl", "-n", "machdep.cpu.brand_string"], capture_output=True, text=True, timeout=2)
            if out.returncode == 0 and out.stdout.strip():
                return out.stdout.strip()
        elif system == "Windows":
            import winreg
            key = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DESCRIPTION\System\CentralProcessor\0")
            try:
                value, _ = winreg.QueryValueEx(key, "ProcessorNameString")
            finally:
                winreg.CloseKey(key)
            if str(value).strip():
                return " ".join(str(value).split())
    except Exception:
        pass
    return _safe(platform.processor) or None


def _os_label() -> Optional[str]:
    """사람이 읽는 OS 한 줄: "Linux 6.8.0 · Ubuntu 24.04", "Windows 11 (10.0.26200)", "macOS 15.1"."""
    system = platform.system()
    try:
        if system == "Linux":
            distro = None
            try:
                with open("/etc/os-release", encoding="utf-8", errors="replace") as fh:
                    for line in fh:
                        if line.startswith("PRETTY_NAME="):
                            distro = line.split("=", 1)[1].strip().strip('"')
                            break
            except Exception:
                distro = None
            kernel = platform.release()
            return f"Linux {kernel} · {distro}" if distro else f"Linux {kernel}"
        if system == "Darwin":
            ver = platform.mac_ver()[0]
            return f"macOS {ver}" if ver else "macOS"
        if system == "Windows":
            rel, ver = platform.release(), platform.version()
            # platform.release() 는 11 에서도 "10" 을 줄 수 있다. 빌드 22000 이상이면 11.
            try:
                if int(ver.split(".")[2]) >= 22000:
                    rel = "11"
            except Exception:
                pass
            return f"Windows {rel} ({ver})"
    except Exception:
        pass
    return _safe(platform.platform) or None


def _collect_host_static(psutil) -> dict:
    """바뀌지 않는 값. 어댑터가 첫 하트비트 때 한 번만 부른다."""
    home = str(_Path.home())
    disk_path = home
    try:
        psutil.disk_usage(disk_path)
    except Exception:
        disk_path = "/"
    return {
        "hostname": _safe(platform.node) or None,
        "os": _os_label(),
        "arch": _safe(platform.machine) or None,
        "python": _safe(platform.python_version),
        "cpu_model": _cpu_model_name(),
        "cores_physical": _safe(lambda: psutil.cpu_count(logical=False)),
        "cores_logical": _safe(lambda: psutil.cpu_count(logical=True)),
        "disk_path": disk_path,
    }


_NVIDIA_SMI_ARGS = ["--query-gpu=name,utilization.gpu,memory.total,memory.used", "--format=csv,noheader,nounits"]


def _run_nvidia_smi() -> Optional[str]:
    """nvidia-smi 출력 텍스트. 실행 파일이 없거나 실패·타임아웃이면 None (절대 예외를 내지 않는다)."""
    exe = shutil.which("nvidia-smi")
    if not exe:
        return None
    try:
        out = subprocess.run([exe, *_NVIDIA_SMI_ARGS], capture_output=True, text=True, timeout=2)
    except Exception:
        return None
    if out.returncode != 0:
        return None
    return out.stdout


def _parse_nvidia_smi(text: str) -> list:
    """`name, utilization.gpu, memory.total, memory.used` (단위 없음, MiB) CSV 줄들을 gpus 목록으로.

    값이 "[N/A]" 이거나 숫자가 아니면 그 필드만 None. 이름만 있어도 한 줄로 친다.
    """
    gpus = []
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        parts = [p.strip() for p in line.split(",")]
        name = parts[0] if parts and parts[0] else None
        if not name:
            continue

        def _num(i: int) -> Optional[float]:
            try:
                return float(parts[i])
            except (IndexError, ValueError):
                return None

        util, total_mib, used_mib = _num(1), _num(2), _num(3)
        gpus.append({
            "name": name,
            "utilization_percent": util,
            "memory_total_bytes": int(total_mib * 1024 * 1024) if total_mib is not None else None,
            "memory_used_bytes": int(used_mib * 1024 * 1024) if used_mib is not None else None,
        })
    return gpus


# System-prompt hint injected for platform="skytower" (consumed by agent.system_prompt.platform_hint
# via PlatformEntry.platform_hint — no core edit needed).
SKYTOWER_PLATFORM_HINT = (
    "You are chatting via Skytower, a web-based relay platform. "
    "Full Markdown rendering is supported — headings, bold, italic, code blocks, "
    "tables, and links all display correctly. "
    "Responses are streamed in real time as you generate them. "
    "Keep replies conversational and well-structured."
)


async def _standalone_send(pconfig, chat_id, message, *, thread_id=None, media_files=None, force_document=False):
    """Out-of-process delivery (``standalone_sender_fn``) via the Relay REST API.

    Used by send_message / cron when no live gateway adapter is available.
    chat_id 형식: skytower:{agentId}:{userId}:{conversationId}
    """
    from gateway.platforms._shared import send_error

    extra = getattr(pconfig, "extra", {}) or {}
    relay_url = extra.get("url") or os.getenv("SKYTOWER_URL", "")
    token = extra.get("token") or os.getenv("SKYTOWER_TOKEN", "")
    if not relay_url or not token:
        return send_error("Skytower SKYTOWER_URL or SKYTOWER_TOKEN not configured")

    parts = str(chat_id).split(":")
    try:
        conversation_id = int(parts[3]) if len(parts) > 3 else None
        user_id = int(parts[2]) if len(parts) > 2 else None
    except (ValueError, IndexError):
        return send_error(f"Invalid Skytower chat_id format: {chat_id}")
    if not conversation_id and not user_id:
        return send_error(f"Cannot determine target from chat_id: {chat_id}")

    payload: dict = {"content": message, "type": "text"}
    if conversation_id:
        payload["target_conversation_id"] = conversation_id
    else:
        payload["target_user_id"] = user_id

    try:
        import httpx
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.post(
                f"{relay_url.rstrip('/')}/api/messages",
                headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                json=payload,
            )
        if resp.status_code in (200, 201):
            data = resp.json() if resp.content else {}
            return {"success": True, "platform": "skytower", "chat_id": chat_id,
                    "message_id": str(data.get("id", ""))}
        return send_error(f"Skytower send failed: {resp.status_code} {resp.text[:200]}")
    except Exception as e:
        return send_error(f"Skytower send failed: {e}")


# ---------------------------------------------------------------------------
# Plugin entry point
# ---------------------------------------------------------------------------

def register(ctx) -> None:
    """Plugin entry point — called by the Hermes plugin system at gateway startup."""
    ctx.register_platform(
        name="skytower",
        label="Skytower",
        adapter_factory=lambda cfg: SkyTowerAdapter(cfg),
        check_fn=check_skytower_requirements,
        is_connected=_is_connected,
        env_enablement_fn=_env_enablement_fn,
        apply_yaml_config_fn=_apply_yaml_config,
        required_env=["SKYTOWER_TOKEN", "SKYTOWER_URL"],
        install_hint="run `hermes plugins enable skytower-platform` to install python-socketio "
                     "(older Hermes: pip install 'python-socketio[asyncio_client]>=5.11,<6')",
        allowed_users_env="SKYTOWER_ALLOWED_USERS",
        allow_all_env="SKYTOWER_ALLOW_ALL_USERS",
        emoji="🗼",
        platform_hint=SKYTOWER_PLATFORM_HINT,
        standalone_sender_fn=_standalone_send,
    )
    # 프로젝트 작업 폴더 confinement: 세션 매핑과 도구 호출 검사 훅.
    # 훅 등록이 실패해도 플랫폼 등록은 이미 끝났으므로 접속에는 영향이 없다.
    if confinement is not None:
        try:
            confinement.register_hooks(ctx)
        except Exception as exc:
            logging.getLogger(__name__).warning("skytower: confinement hooks not registered: %s", exc)
    # 턴 사용량·맥락 크기: API 호출마다 세션 몫에 쌓고, 답을 보낼 때 싣는다 (usage_report.py).
    if usage_report is not None:
        try:
            usage_report.register_hooks(ctx)
        except Exception as exc:
            logging.getLogger(__name__).warning("skytower: usage hooks not registered: %s", exc)
    # git 인증 실패에 안내 붙이기. 막기는 connect() 에서 켜고, 훅은 켜진 프로세스에서만 붙인다 (git_guard.py).
    if git_guard is not None:
        try:
            git_guard.register_hooks(ctx)
        except Exception as exc:
            logging.getLogger(__name__).warning("skytower: git guard hook not registered: %s", exc)
