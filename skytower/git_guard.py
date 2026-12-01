"""에이전트의 git 이 인증 창에서 멈추지 않게 한다 (skytower #168, docs/plans/2026-12-agent-git-prompt-guard.md).

에이전트 PC 의 ``git pull`` 이 Git Credential Manager(GCM) 로그인 창을 띄우면, 누를 사람이 없어 그 방의 에이전트가
무한히 멈춘다. 두 가지를 한다.

  1. ``apply_env()`` — 어댑터가 relay 에 붙을 때(``SkyTowerAdapter.connect``) 게이트웨이 프로세스 환경에 넣는다.
     Hermes 는 터미널 명령마다 ``os.environ`` 을 복사해 쓰므로(비밀값만 걸러 냄) 에이전트의 git 까지 간다.
     - ``GIT_TERMINAL_PROMPT=0``: git 이 터미널에서 사용자 이름·비밀번호를 묻지 않는다.
     - ``GCM_INTERACTIVE=never``: GCM 이 창을 띄우지 않는다 (GCM 은 위 값을 무시한다). 저장된 인증은 그대로 쓴다.
     - ``GIT_ASKPASS`` · ``SSH_ASKPASS`` 빈 값 (원래 값이 없을 때만): 묻는 도우미를 부르지 않는다.
       git 은 "설정됐지만 빈 값" 이면 ``core.askPass`` 로 넘어가지 않고 도우미를 건너뛴다.
     ``register()`` 가 아니라 ``connect()`` 에서 넣는다 — ``register()`` 는 사람이 창을 누를 수 있는 CLI 에서도 불린다.
     ``GIT_CONFIG_COUNT``/``GIT_CONFIG_KEY_n`` 은 쓰지 않는다. 에이전트가 KEY·TOKEN 이 든 환경변수를 지우면 COUNT 만
     남아 git 이 모든 명령을 거부한다 (Orca 의 사고 사례).
  2. ``on_transform_terminal_output`` — 막기가 켜진 프로세스에서 git 이 인증 때문에 실패하면, 출력 끝에 모델이 읽을
     안내를 붙인다: 다시 시도하지 말고, 채팅으로 토큰을 받지 말고, PC 주인에게 한 번 로그인하라고 알릴 것.

끄는 스위치: ``SKYTOWER_GIT_PROMPT_GUARD=0`` (사람이 화면을 보며 같은 게이트웨이를 쓰는 경우).
웹 터미널은 사람이 직접 입력하는 PTY 라 여기 값을 받지 않는다 (``skytower_terminal.scrub_env`` 의 통과 목록).
"""

from __future__ import annotations

import os
import re
from typing import Any, List, MutableMapping, Optional

SWITCH_ENV = "SKYTOWER_GIT_PROMPT_GUARD"
_OFF_VALUES = ("0", "false", "no", "off")

# 늘 넣는 값
_ALWAYS = (
    ("GIT_TERMINAL_PROMPT", "0"),
    ("GCM_INTERACTIVE", "never"),
)
# 원래 값이 없을 때만 빈 값으로 두는 것. 사용자가 둔 비대화형 도우미(토큰을 돌려주는 스크립트 등)는 살린다.
_IF_UNSET = ("GIT_ASKPASS", "SSH_ASKPASS")

# 이 프로세스에서 막기가 켜졌는지. 안내 훅은 켜진 프로세스(게이트웨이)에서만 붙인다 — CLI 에서는 사람이 창을 누를 수 있다.
_active = False

# 인증 실패 문구. Orca 1.4 의 분류(plugin-git-access-failure.js)를 따르고 GCM 문구를 더했다.
_AUTH_FAILURE = re.compile(
    r"could not read (?:Username|Password)"
    r"|terminal prompts disabled"
    r"|user interactivity has been disabled"
    r"|Authentication failed"
    r"|HTTP Basic: Access denied"
    r"|Invalid username or password"
    r"|unable to get password"
    r"|The requested URL returned error: 40[134]"
    r"|Permission denied \(publickey"
    r"|Host key verification failed"
    r"|Could not read from remote repository"
    r"|Repository not found"
    r"|repository '[^']*' not found",
    re.IGNORECASE,
)
_GIT_COMMAND = re.compile(r"\bgit\b")

NOTE_MARKER = "[Skytower: git authentication]"
# 모델이 읽는 문장이라 영어로 쓴다 (플랫폼 힌트와 같다).
AUTH_NOTE = (
    f"{NOTE_MARKER} git could not authenticate to the remote. Credential prompts and login windows are "
    "disabled on this agent PC because nobody is there to answer them. Do not retry this command or work "
    "around it with other credential tricks. Do not ask the user to paste a token or password into the "
    "chat, and do not put credentials into the remote URL. Tell the user that the owner of this PC must "
    "sign in to the git host once on this PC, under the account that runs the agent (for GitHub: "
    "`gh auth login`, then `gh auth setup-git`), or that the signed-in account cannot access this "
    "repository (check the URL and the account's access)."
)


def enabled(environ: Optional[MutableMapping[str, str]] = None) -> bool:
    env = os.environ if environ is None else environ
    return (env.get(SWITCH_ENV) or "").strip().lower() not in _OFF_VALUES


def is_active() -> bool:
    return _active


def apply_env(environ: Optional[MutableMapping[str, str]] = None) -> List[str]:
    """막기 값을 환경에 넣고, 바꾼 이름을 돌려준다. 다시 불러도 같다 (재접속)."""
    global _active
    env = os.environ if environ is None else environ
    if not enabled(env):
        _active = False
        return []
    changed: List[str] = []
    for name, value in _ALWAYS:
        if env.get(name) != value:
            env[name] = value
            changed.append(name)
    for name in _IF_UNSET:
        if name not in env:
            env[name] = ""
            changed.append(name)
    _active = True
    return changed


def is_auth_failure(command: str, output: str, returncode: Any) -> bool:
    if not isinstance(returncode, int) or isinstance(returncode, bool) or returncode == 0:
        return False  # 성공했거나 아직 도는 중(백그라운드 프로세스는 None)
    if not command or not output or not _GIT_COMMAND.search(command):
        return False
    return bool(_AUTH_FAILURE.search(output))


def on_transform_terminal_output(command: str = "", output: str = "", returncode: Any = None, **_kwargs: Any) -> Optional[str]:
    """``transform_terminal_output`` 훅. 붙일 때만 문자열을 돌려준다 (None 이면 Hermes 가 원래 출력을 쓴다).

    종료 코드와 출력의 나머지는 바꾸지 않는다. Hermes 는 이 뒤에 길이를 자르고(앞뒤를 남김) 비밀값을 가린다.
    """
    if not _active or not isinstance(output, str) or NOTE_MARKER in output:
        return None
    if not is_auth_failure(command if isinstance(command, str) else "", output, returncode):
        return None
    return output.rstrip("\n") + "\n\n" + AUTH_NOTE


def register_hooks(ctx: Any) -> None:
    ctx.register_hook("transform_terminal_output", on_transform_terminal_output)
