# hermes-skytower-plugin

[Hermes Agent](https://github.com/NousResearch/hermes-agent)용 Skytower 채널 플러그인입니다.
Skytower Relay 서버에 Socket.IO로 접속해 Skytower 웹 클라이언트와 Hermes 에이전트 사이의 메시지를 중계합니다.

이 플러그인은 Hermes 코어를 수정하지 않는 순수 플러그인입니다. Hermes의 사용자 플러그인 디렉토리(`~/.hermes/plugins/`)에 설치되며 `hermes plugins install`, `hermes plugins update`로 관리합니다.

## 요구 사항

- 공식 Hermes Agent가 설치되어 있어야 합니다. 플러그인 레지스트리 API(`platform_hint`, `standalone_sender_fn`, `env_enablement_fn`)를 쓰므로 2026년 9월 이후 버전이 필요합니다.
- `git` (플러그인 설치에 Hermes가 git clone을 사용합니다)
- Python 패키지 `python-socketio[asyncio_client]` (설치 스크립트가 넣어 줍니다)

Hermes Agent가 없다면 먼저 설치하세요.

```bash
# Linux / macOS / WSL2
curl -fsSL https://hermes-agent.nousresearch.com/install.sh | bash
```

```powershell
# Windows
iex (irm https://hermes-agent.nousresearch.com/install.ps1)
```

설치가 끝나면 새 터미널을 열거나 `source ~/.bashrc`(zsh 는 `~/.zshrc`)로 셸을 다시 읽은 뒤 다음 단계로 넘어갑니다. Windows 는 새 PowerShell 창을 엽니다. 공식 설치 주소는 [Hermes README](https://github.com/NousResearch/hermes-agent#quick-install) 를 따릅니다. CMD 래퍼(`install.cmd`)는 공식 주소에 없어 `install-skytower.cmd` 안내는 GitHub 의 `scripts/install.cmd` 를 그대로 씁니다.

## 설치

### 스크립트로 설치 (권장)

Skytower 서버 URL만 주면 됩니다. 토큰이 없으면 서버에 새 에이전트를 등록할지 묻고, 등록하면 토큰을 저장한 뒤 웹 앱에 입력할 **페어링 코드**를 보여 줍니다.

**Linux / macOS**

```bash
curl -fsSL https://raw.githubusercontent.com/CodescapeDevOps/hermes-skytower-plugin/main/scripts/install-skytower.sh \
  | bash -s -- --url "https://relay.example.com"
```

**Windows (PowerShell)**

```powershell
$env:SKYTOWER_URL = "https://relay.example.com"
iex (irm https://raw.githubusercontent.com/CodescapeDevOps/hermes-skytower-plugin/main/scripts/install-skytower.ps1)
```

**Windows (CMD)**

```bat
set SKYTOWER_URL=https://relay.example.com
curl -fsSL https://raw.githubusercontent.com/CodescapeDevOps/hermes-skytower-plugin/main/scripts/install-skytower.cmd -o install-skytower.cmd && install-skytower.cmd && del install-skytower.cmd
```

설치가 끝나면 이렇게 나옵니다. 코드를 웹 앱 좌측 상단 에이전트 추가 버튼에 입력하면 에이전트가 내 계정에 연결됩니다.

```
새 에이전트 토큰 (다시 볼 수 없습니다 — 안전한 곳에 보관하세요):
  AbC123xyz:Qw3...
Skytower 웹 앱과 연결:
  페어링 코드: K7Q2MX   (10분 유효, 1회)
```

**토큰 처리 규칙**

| 상황 | 동작 |
|---|---|
| `--token`(`SKYTOWER_TOKEN`)을 줌 | 그 토큰을 씀 |
| `~/.hermes/.env`에 이미 `SKYTOWER_TOKEN`이 있음 | 그대로 재사용 — 다시 실행해도 새 에이전트를 만들지 않음 |
| 둘 다 없음, 터미널에서 실행 | 자동 등록할지(Y/n)와 에이전트 이름을 물음. `n`이면 토큰을 직접 입력 |
| 둘 다 없음, 터미널 없음(CI 등) | `--register`가 있어야 등록. 없으면 토큰 없이 끝남 |

| bash 옵션 | PowerShell / CMD 환경 변수 | 설명 |
|---|---|---|
| `--url URL` | `SKYTOWER_URL` | Skytower 서버 URL |
| `--token TOKEN` | `SKYTOWER_TOKEN` | 이미 있는 토큰 (`agentId:rawToken`) |
| `--register` / `--no-register` | `SKYTOWER_REGISTER=1` / `0` | 토큰이 없을 때 묻지 않고 등록 / 등록하지 않음 |
| `--agent-name NAME` | `SKYTOWER_AGENT_NAME` | 새 에이전트 이름. 기본값 `Hermes Agent (<호스트 이름>)` |

```bash
# 묻지 않고 등록 (CI, 프로비저닝 스크립트)
curl -fsSL .../install-skytower.sh | bash -s -- --url "https://relay.example.com" --register --agent-name "build-server"

# 이미 토큰이 있을 때
curl -fsSL .../install-skytower.sh | bash -s -- --token "agentId:rawToken" --url "https://relay.example.com"
```

토큰은 서버에 해시로만 저장되어 다시 볼 수 없습니다. 잃어버리면 새로 등록하고 다시 페어링해야 합니다.

스크립트가 하는 일은 다음과 같습니다.

1. `hermes plugins install CodescapeDevOps/hermes-skytower-plugin/skytower` 실행 (이미 있으면 갱신 — Hermes 가 `--yes-deps` 를 지원하면 `install --force --yes-deps`, 아니면 `hermes plugins update`)
2. `python-socketio` 설치 (PM 관리 설치에서는 Hermes가 활성화 시 직접 설치)
3. `hermes plugins enable skytower-platform`
4. 토큰 확보 — 기존 값 재사용, 없으면 자동 등록(`POST /api/agents/register`) 또는 직접 입력
5. `~/.hermes/.env`에 `SKYTOWER_TOKEN`, `SKYTOWER_URL` 기록
6. 새로 등록했으면 페어링 코드 발급(`POST /api/agents/pairing-code`)
7. Hermes가 실제로 쓰는 Python에서 플러그인 import 확인

### 수동 설치

```bash
hermes plugins install CodescapeDevOps/hermes-skytower-plugin/skytower
pip install "python-socketio[asyncio_client]>=5.11,<6"   # Hermes venv 안에서
hermes plugins enable skytower-platform
```

토큰이 없으면 서버에 에이전트를 등록해 받습니다. 응답의 `token`이 토큰입니다.

```bash
curl -fsSL -X POST https://relay.example.com/api/agents/register \
  -H "Content-Type: application/json" -d '{"name":"My Hermes Agent"}'
```

그 다음 `~/.hermes/.env`에 토큰과 URL을 적습니다.

```env
SKYTOWER_TOKEN=agentId:rawToken
SKYTOWER_URL=https://relay.example.com
SKYTOWER_ALLOW_ALL_USERS=true
SKYTOWER_PRINT_PAIR_CODE=0
```

### 특정 버전으로 고정

운영 서버에서는 태그로 고정하는 것을 권합니다. 스크립트는 태그를 커밋 SHA로 바꿔 `hermes plugins install --ref`에 넘깁니다.

```bash
curl -fsSL .../install-skytower.sh | bash -s -- --ref v1.1.0
```

고정된 플러그인은 `hermes plugins update`로 바뀌지 않습니다. 버전을 올리려면 다른 `--ref`로 다시 설치하세요.

## 환경 변수

| 변수 | 필수 | 설명 |
|---|---|---|
| `SKYTOWER_TOKEN` | 예 | 에이전트 토큰. `agentId:rawToken` 형식 |
| `SKYTOWER_URL` | 예 | Relay 서버 URL. 끝에 `/` 없이 |
| `SKYTOWER_ALLOW_ALL_USERS` | 아니오 | `true`면 모든 Skytower 사용자 허용. 설치 스크립트 기본값 `true` |
| `SKYTOWER_ALLOWED_USERS` | 아니오 | 허용할 사용자 ID 목록(쉼표 구분). 허용 목록이 있으면 미인가 DM은 조용히 무시됩니다 |
| `SKYTOWER_PRINT_PAIR_CODE` | 아니오 | 접속 시 페어링 코드를 터미널에 출력. `1` 출력, `0` 숨김 |
| `SKYTOWER_GIT_PROMPT_GUARD` | 아니오 | 에이전트의 git 이 인증 창을 띄우지 않고 바로 실패하게 합니다 (기본 켜짐). `0` 이면 끔. [에이전트의 git 인증](#에이전트의-git-인증) 참고 |
| `SKYTOWER_WORKTREE` | 아니오 | 이슈 방마다 작업 폴더 안에 git worktree 를 따로 둡니다 (기본 켜짐). `0` 이면 이슈 방도 공용 작업 폴더를 씁니다. [이슈 방마다 작업 폴더](#이슈-방마다-작업-폴더-git-worktree) 참고 |

`config.yaml`의 `platforms.skytower` 아래에 토큰과 URL, 대화방별 스킬 바인딩(`channel_skill_bindings`, `default_skill`), 대화방 프롬프트(`channel_prompts`), 표시명(`channel_names`)을 둘 수도 있습니다. 예시는 [skytower/adapter.py](skytower/adapter.py) 머리말에 있습니다.

## 하트비트와 PC 자원 현황

접속 직후와 30초마다 Relay 에 `heartbeat` 를 보냅니다. 기존 `cpu` · `mem` · `disk` (퍼센트) 에 더해 `host` 객체로
에이전트 PC 의 자원 현황을 싣습니다 — 호스트 이름, OS, 아키텍처, CPU 모델·코어 수·사용량, 메모리 사용/총량, 홈 폴더가
있는 디스크 사용/총량, GPU 이름·사용률·VRAM (`nvidia-smi` 가 있을 때만; 없으면 빈 목록이고 10분 동안 다시 묻지 않습니다).
Relay 는 이 값을 에이전트 metadata 에 merge 하고 Skytower 웹의 에이전트 설정 화면 "로컬 환경" 카드가 보여 줍니다
(skytower #75). 수집은 전부 best-effort 라 못 구한 값은 `null` 입니다.

## 답에 싣는 사용량과 맥락 크기

Relay 가 `relay:capabilities` 로 `usage_detail: true` 를 알리면, 답(`message_done`)과 스트리밍 답의 마지막 편집
(`message_edit`, `finalize: true`)에 그 방 세션이 지난번 메시지 뒤로 쓴 토큰과 지금 맥락 크기를 싣습니다.

```jsonc
"usage":   { "input_tokens": 104, "cache_read_tokens": 1262750, "cache_write_tokens": 217837,
             "output_tokens": 16943, "api_calls": 35, "model": "claude-opus-5-5", "cache_ttl": "5m" },
"context": { "tokens": 152300, "window": 1000000 }
```

- hermes 의 `post_api_request` 훅으로 API 호출마다 세션 몫에 쌓고, 메시지를 보낼 때 꺼내 비웁니다. 한 턴이 여러
  메시지로 나가도 메시지마다 "그때까지의 몫" 만 실려서 합이 맞습니다. 보내기에 실패하면 다음 메시지에 실립니다.
- `context.tokens` 는 마지막 호출이 보낸 양(새 입력 + 캐시 읽기 + 캐시 쓰기)입니다. `cache_ttl` 은 `prompt_caching.cache_ttl`
  (`auto` 면 hermes 가 이 플랫폼에 고르는 값), 모르면 `null` 입니다.
- 토큰은 종류별로 그대로 보냅니다. 비용에 맞춘 환산과 월 한도는 Relay 가 합니다 (skytower ADR 0016).
- 백그라운드 검토(background_review)는 같은 세션 id 로 돌아서 그 호출도 쌓이고 다음 메시지에 실립니다.
- 크론 작업은 Skytower 메시지가 아니라 여기 잡히지 않습니다.

## 그림·파일 보내기

에이전트가 만든 그림·영상·음성·파일(답 안의 `MEDIA:<경로>`)을 방에 보냅니다. Relay 가 `relay:capabilities` 로
`attachments: true` 를 알리면, 파일을 Relay 에 올리고(`POST /api/agents/attachments`, 에이전트 토큰) 돌려받은 경로를
답(`message_done`)의 `file_path` 에 실어 보냅니다. 캡션과 첨부가 한 메시지가 되고, 파일을 Relay 가 보관하므로 이 PC 가
꺼져 있어도 방에서 보입니다 (skytower #201).

Relay 가 구버전이거나 올리기에 실패하면(크기 한도 초과 등) 전처럼 "전달하지 못했다"는 안내만 나갑니다. 실패 사유는
게이트웨이 로그에 남고, PC 의 파일 경로는 대화로 나가지 않습니다.

에이전트가 그림을 `MEDIA:` 대신 답 본문에 `![설명](/home/me/out/a.png)` 처럼 적어도 같은 방식으로 보냅니다. 이 PC 에 있는
그림 파일(png·jpg·gif·webp·svg, 절대 경로나 `~`)이면 Relay 에 올리고 본문에서는 그 문법을 뺍니다. 첫 그림은 그 답에 붙고,
나머지는 뒤따르는 메시지로 갑니다(한 답에 5개까지). 웹 주소의 그림, 상대 경로, 올리지 못한 그림은 본문에 그대로 남습니다.

## 에이전트의 git 인증

에이전트 PC 에는 로그인 창을 누를 사람이 없습니다. 그래서 에이전트가 실행한 git 이 자격 증명을 물어야 하면, 창을
띄우고 기다리지 않고 바로 실패합니다. 그러면 에이전트가 "이 PC 에서 로그인을 한 번 해 달라" 고 안내합니다.
Skytower 가 인증을 대신 주지는 않습니다. PC 에 이미 저장된 인증(Git Credential Manager, `gh auth setup-git`, SSH 키)은
그대로 씁니다.

**PC 주인이 한 번 할 일** — 에이전트(게이트웨이)를 돌리는 그 OS 계정으로:

```bash
gh auth login        # GitHub 로그인
gh auth setup-git    # git 이 gh 의 인증을 쓰게 한다
```

또는 그 계정의 터미널에서 비공개 저장소에 `git pull` 을 한 번 직접 해서 Git Credential Manager 에 로그인해 둡니다.

**인증의 범위를 좁혀 두기 (권장)**

여기 저장한 인증은 그 OS 계정에서 도는 git 이 모두 씁니다. 에이전트도 `gh auth token` 이나 `git credential fill` 로 토큰을
꺼낼 수 있습니다. Hermes 는 터미널 출력에 나온 토큰(`ghp_` · `gho_` · `github_pat_` 등)을 가리지만, 토큰을 파일에 쓰거나
다른 명령에 넘기는 것까지 막지는 못합니다. 그래서 토큰이 할 수 있는 일을 처음부터 좁혀 둡니다.

1. 브라우저 로그인 대신 **fine-grained personal access token** 을 씁니다.
   - 브라우저로 로그인한 `gh auth login` 의 토큰은 그 GitHub 계정이 접근하는 모든 저장소에 쓸 수 있고, 만료가 없습니다.
   - 만드는 곳: GitHub → Settings → Developer settings → Personal access tokens → Fine-grained tokens
     - Repository access: 에이전트가 다룰 저장소만 고릅니다.
     - Permissions: `Contents` 읽기·쓰기. 에이전트가 PR 도 만들면 `Pull requests` 읽기·쓰기, 워크플로 파일을 고치면
       `Workflows` 읽기·쓰기를 더합니다.
     - Expiration: 짧게 둡니다 (예: 90일). 만료되면 같은 방법으로 새 토큰을 넣습니다.
     - 조직의 저장소는 조직이 fine-grained token 을 허용해야 하고, 조직 관리자의 승인이 필요할 수 있습니다.
   - 넣는 법: `gh auth login` → GitHub.com → HTTPS → "Paste an authentication token" 에 붙여 넣고, 이어서 `gh auth setup-git`.
     토큰을 파일로 남기지 않아도 됩니다.
2. 저장소의 기본 브랜치(main)에 브랜치 보호 규칙을 겁니다. 에이전트가 잘못 push 해도 main 은 PR 로만 바뀝니다.
3. 공유 프로젝트 방에는 명령 권한을 꼭 필요할 때만 엽니다. 열면 그 방 사람의 지시로 에이전트가 PC 주인의 인증으로 push 할 수 있습니다.
4. 가능하면 에이전트를 사람이 쓰지 않는 별도 OS 계정으로 돌립니다. `gh auth setup-git` 은 그 계정에서 github.com 에 쓰는
   git 인증을 gh 로 바꾸므로, 같은 계정에서 사람이 쓰는 git 도 이 좁힌 토큰을 쓰게 됩니다.

Skytower 가 GitHub 토큰을 보관했다가 에이전트에 건네주는 방식은 검토 뒤 하지 않기로 했습니다 (skytower #167).
서버가 모든 소유자의 토큰을 쥐게 되고, 토큰이 PC 로 나가면 에이전트가 꺼낼 수 있다는 위험은 그 방식으로도 남기 때문입니다.

**플러그인이 하는 일**

- 어댑터가 Relay 에 붙을 때 게이트웨이 프로세스 환경에 넣습니다. 에이전트의 터미널 명령은 이 환경을 물려받습니다.

  | 이름 | 값 | 하는 일 |
  |---|---|---|
  | `GIT_TERMINAL_PROMPT` | `0` | git 이 터미널에서 사용자 이름·비밀번호를 묻지 않습니다 |
  | `GCM_INTERACTIVE` | `never` | Git Credential Manager 가 로그인 창을 띄우지 않습니다. 저장된 인증은 씁니다 |
  | `GIT_ASKPASS` · `SSH_ASKPASS` | 빈 값 | 묻는 도우미를 부르지 않습니다. 원래 값이 있으면 그대로 둡니다 |

- 바뀌는 것은 게이트웨이 프로세스와 그 자식뿐입니다. 같은 PC 에서 사람이 여는 터미널의 git 은 예전처럼 로그인 창을 씁니다.
  같은 게이트웨이에 붙은 다른 플랫폼(텔레그램 등)의 세션에도 적용됩니다.
- git 이 인증 때문에 실패하면(`could not read Username`, `Authentication failed`, `Repository not found`,
  `Permission denied (publickey)` 등) 출력 끝에 에이전트가 읽을 안내를 붙입니다. 다시 시도하지 말 것, 채팅으로 토큰을
  받지 말 것, PC 주인에게 위 로그인을 부탁할 것. 종료 코드와 출력의 나머지는 그대로입니다.
- 웹 터미널은 사람이 직접 입력하는 터미널이라 위 값을 넣지 않습니다. 대신 `GCM_GUI_PROMPT=0` 을 넣어, Git Credential
  Manager 가 에이전트 PC 화면의 창 대신 터미널 안에서 묻게 합니다. 웹 터미널에서 로그인을 한 번 해 둘 수도 있습니다.
- 사람이 화면을 보며 같은 게이트웨이를 쓰는 등 창이 필요하면 `SKYTOWER_GIT_PROMPT_GUARD=0` 을 넣고 게이트웨이를 재시작합니다.

## 이슈 방마다 작업 폴더 (git worktree)

Skytower 에서 GitHub 이슈·PR 로 시작한 공유 프로젝트 방은 그 방만의 git worktree 에서 일합니다 (skytower ADR 0022).
같은 프로젝트에서 이슈 둘을 동시에 해도 브랜치와 파일이 섞이지 않습니다.

```
D:\proj\                              ← 프로젝트 작업 폴더 (기본 폴더, main)
D:\proj\.worktrees\issue-169-room-worktree\   ← #169 방 (브랜치 issue-169-room-worktree)
D:\proj\.worktrees\issue-170\                 ← #170 방 (한글 제목이면 issue-<번호>)
D:\proj\.worktrees\feat-login\                ← head 가 feat/login 인 PR 방
```

- 플러그인이 하트비트에 `capabilities.worktree` 를 알리면, Relay 가 그 방의 메시지에 저장소와 브랜치를 싣습니다.
  방의 첫 메시지에서 플러그인이 worktree 를 만들고, 그 뒤로는 그 폴더가 방의 작업 폴더입니다 (에이전트의 도구 제한,
  Skytower 웹의 파일 보관함과 웹 터미널 모두).
- 저장소는 작업 폴더 자체이거나 바로 아래 폴더의 클론 중 원격 주소가 그 GitHub 저장소인 것을 씁니다.
  작업 폴더가 저장소의 하위 폴더이거나 클론을 못 찾으면 지금처럼 공용 작업 폴더를 씁니다.
- 새 이슈 브랜치는 `git fetch` 뒤 원격의 기본 브랜치에서 추적 없이 만듭니다. fetch 가 실패하면 PC 에 있던 것으로
  만들고 웹에 알립니다. PR 방은 원격의 그 브랜치를 추적합니다. 포크에서 온 PR 은 공용 폴더를 씁니다.
- `.worktrees/` 는 기본 폴더의 `.git/info/exclude` 에 더해 `git status` 에 나오지 않게 합니다.
- 같은 브랜치를 원하는 방(지웠다가 다시 시작한 방, 그 이슈의 PR 방)은 같은 폴더를 이어 씁니다.
  그 브랜치가 기본 폴더에 체크아웃돼 있으면 만들지 않고, 방에 "다른 브랜치로 바꾼 뒤 다시 보내라" 고 답합니다.
  만들지 못하면 그 메시지는 에이전트에게 넘기지 않습니다 — 공용 폴더에서 일하면 다른 방과 섞이기 때문입니다.
- 방이나 프로젝트를 지워 그 폴더를 쓰는 방이 없어지면 Relay 가 지우라고 합니다. 바뀐 파일이 있으면 지우지 않고 남겨,
  같은 이슈를 다시 시작하면 이어 씁니다. 브랜치는 지우지 않습니다.
- 격리 터미널: bwrap 은 공통 git 폴더(`<저장소>/.git`)도 묶어 worktree 에서 git 이 됩니다. docker·WSL 격리 터미널에서는
  `.git` 파일의 절대 경로가 상자 안에서 맞지 않아 git 이 되지 않습니다 (첫 줄에 안내).
- 끄려면 `SKYTOWER_WORKTREE=0` 을 넣고 게이트웨이를 재시작합니다.

## 게이트웨이 시작

```bash
hermes gateway            # 한 번 실행
hermes gateway install    # systemd / Windows 서비스로 등록
```

접속이 되면 로그에 `✓ skytower connected`와 `SkyTower connected: <url> (agentId=...)`가 찍힙니다.

## 채팅 명령어

| 명령어 | 설명 |
|---|---|
| `/chatid` | 현재 대화의 JID 확인 |
| `/sethome` | 현재 대화를 홈 채널로 설정 |
| `/skills` | 사용 가능한 스킬 목록 |
| `/paircode` | 친구 추가 코드 발급 (10분 유효, 1회 사용) |

## 업데이트

```bash
hermes plugins update skytower-platform
hermes gateway restart
```

Hermes 자체는 평소대로 `hermes update`로 갱신합니다. 플러그인이 Hermes 저장소 밖에 있어서 업데이트와 충돌하지 않습니다.

최신 Hermes는 켜져 있는 플러그인을 갱신할 때 Python 의존성(`python-socketio`) 설치에 동의하는지 묻습니다. 터미널에서는 `y`로 답하면 됩니다. SSH 자동화처럼 답할 수 없는 곳에서는 `Reinstall declined: dependency install skipped (non-interactive)`로 거절되므로, 동의를 미리 주고 다시 설치합니다. 설치 스크립트를 다시 실행해도 같은 방법으로 갱신됩니다.

```bash
hermes plugins install CodescapeDevOps/hermes-skytower-plugin/skytower --force --yes-deps
```

## 문제 해결

**플러그인이 로드되지 않을 때**

```bash
hermes plugins list        # skytower-platform 이 enabled 인지
hermes plugins doctor
```

`python-socketio`가 없다는 경고가 나오면 Hermes venv에 설치하세요. PM 관리 설치에서는 `hermes pm install`이 `plugin.yaml`의 `python_dependencies`를 반영합니다.

**접속이 되지 않을 때**

1. `SKYTOWER_URL`이 맞는지, 끝에 `/`가 없는지 확인합니다.
2. `SKYTOWER_TOKEN`이 `agentId:rawToken` 형식인지 확인합니다.
3. 로그에서 `skytower error:` 줄을 찾습니다. `unexpected keyword argument`류 오류는 Hermes와 플러그인의 버전이 어긋난 것이므로 둘 다 최신으로 올립니다.

**접속은 되는데 응답이 없을 때**

허용 목록(`SKYTOWER_ALLOWED_USERS`)이 설정되어 있으면 목록 밖 사용자의 메시지는 로그 없이 무시됩니다. 확인용으로 `SKYTOWER_ALLOW_ALL_USERS=true`를 잠시 켜 보세요.

## 저장소 구조

```
skytower/               플러그인 본체 (이 디렉토리가 ~/.hermes/plugins/skytower-platform 에 설치됨)
  plugin.yaml           매니페스트: 이름, 의존성, 환경 변수
  __init__.py           register(ctx) 진입점
  adapter.py            SkyTowerAdapter — Socket.IO 접속, 메시지 중계, 스트리밍, 스레드, 공유 방, 페르소나 두 겹
  confinement.py        공유 프로젝트 방의 도구 호출을 소유자가 연 범위(파일·명령 권한, 작업 폴더) 안으로 제한하는 훅
  usage_report.py       API 호출마다 토큰을 세션 몫에 쌓아 답에 싣는 훅 (usage · context)
  git_guard.py          에이전트의 git 이 인증 창 대신 바로 실패하게 하는 환경과, 실패 출력에 안내를 붙이는 훅
  worktree.py           이슈 방마다 작업 폴더 안에 git worktree 를 만들고·이어 쓰고·지운다 (skytower ADR 0022)
  skytower_files.py     웹 UI 파일 브라우저용 file:* 이벤트 핸들러
scripts/                설치 스크립트 (bash, PowerShell, CMD)
tests/                  pytest 스위트. upstream hermes-agent 체크아웃이 필요
.github/workflows/      upstream main에 대고 매일 테스트하는 CI
docs/                   설계 배경 문서
```

## 개발

### 테스트

테스트는 upstream Hermes 소스를 import합니다. 체크아웃 위치를 `HERMES_AGENT_SRC`로 알려주거나, 이 저장소 옆에 `hermes-agent/`로 두면 자동으로 찾습니다.

macOS·Linux:

```bash
# upstream 체크아웃과 그 개발 환경 준비 (한 번만)
git clone https://github.com/NousResearch/hermes-agent.git ../hermes-agent
(cd ../hermes-agent && uv sync --frozen --python 3.14 --group dev && uv pip install --python .venv/bin/python "python-socketio[asyncio_client]>=5.11,<6")

# 린트와 테스트 실행
../hermes-agent/.venv/bin/python -m ruff check skytower tests
HERMES_AGENT_SRC=../hermes-agent ../hermes-agent/.venv/bin/python -m pytest -q
```

Windows (PowerShell):

```powershell
# upstream 체크아웃과 그 개발 환경 준비 (한 번만)
git clone https://github.com/NousResearch/hermes-agent.git ..\hermes-agent
Push-Location ..\hermes-agent
uv sync --frozen --python 3.14 --group dev
uv pip install --python .venv\Scripts\python.exe "python-socketio[asyncio_client]>=5.11,<6"
Pop-Location

# 린트와 테스트 실행 (hermes-agent 가 옆에 있으면 HERMES_AGENT_SRC 없이도 찾는다)
..\hermes-agent\.venv\Scripts\python.exe -m ruff check skytower tests
..\hermes-agent\.venv\Scripts\python.exe -m pytest -q
```

Windows 에서는 POSIX 전용 테스트 2개가 건너뛰어진다 (`skipped`).

주의할 점:

- 테스트는 PATH 의 `python` 이 아니라 위처럼 hermes-agent 의 `.venv` python 으로 돌린다. 다른 python 에는 `python-socketio` 가 없을 수 있다. 그러면 플러그인이 등록되지 않고 `test_apply_env_overrides_sets_platform` 이 실패한다.
- 셸에 다른 가상환경이 켜져 있으면(`VIRTUAL_ENV`), `uv pip install` 은 그 환경에 설치한다. 그래서 위 명령은 `--python` 으로 대상을 정해 둔다.
- `uv sync` 는 `uv.lock` 에 없는 패키지를 지운다. `uv sync` 를 다시 돌렸으면 `python-socketio` 도 다시 설치한다.
- 옆의 `hermes-agent` 가 upstream main 보다 오래됐으면, 새 upstream API 를 쓰는 테스트가 ImportError 로 실패한다 (예: `AUTO_CACHE_TTL`). 최신으로 맞추려면 hermes-agent 에서 `git pull` 하고 위 준비 명령을 다시 돌린다.

테스트 하네스(`tests/conftest.py`)는 임시 `HERMES_HOME`에 플러그인을 복사하고 활성화한 뒤 upstream의 실제 플러그인 탐색으로 로드합니다. 운영 환경과 같은 경로를 타므로 레지스트리 등록 문제를 테스트에서 잡을 수 있습니다.

### 로컬에서 설치해 보기

저장소 안에서 설치 스크립트를 실행하면 GitHub 대신 작업 트리를 `~/.hermes/plugins/skytower-platform`에 복사합니다.

```bash
bash scripts/install-skytower.sh
hermes gateway
```

Windows PowerShell 5.1에서 파일을 직접 실행하면 BOM 없는 UTF-8을 ANSI로 읽어 한글 때문에 구문 오류가 납니다. PowerShell 7을 쓰거나 아래처럼 UTF-8로 읽어 실행하세요. `irm | iex` 설치 경로는 영향이 없습니다.

```powershell
iex (Get-Content -Raw -Encoding UTF8 scripts\install-skytower.ps1)
```

### CI

`.github/workflows/ci.yml`은 push, PR, 그리고 매일 03:00 UTC에 NousResearch/hermes-agent의 main을 받아 테스트와 upstream 플러그인 스캐너를 돌립니다. upstream이 어댑터 API를 바꾸면 운영 서버가 아니라 여기서 먼저 빨간불이 켜집니다.

### 릴리스

1. `skytower/plugin.yaml`의 `version`을 올립니다.
2. 태그를 만듭니다: `git tag v1.1.0 && git push origin v1.1.0`
3. 운영 서버는 `--ref v1.1.0`으로 설치하거나, 고정하지 않았다면 `hermes plugins update skytower-platform`으로 받습니다.

## 라이선스

Apache License 2.0. [LICENSE](LICENSE)를 참고하세요.
