# Parro 운영 가이드 (한국어)

이 문서는 Parro로 행사를 준비하고 진행하는 운영자/주최자를 위한 실무 절차입니다.
모든 명령, 환경 변수, 포트는 저장소의 실제 코드와 설정 파일(`README.md`,
`docs/OPERATIONS.md`, `docs/VALIDATION.md`, `docker-compose*.yml`, `.env*.example`,
`deploy/`, `backend/`, `frontend/`)을 기준으로 작성했습니다. 영어 원문 문서와 내용이
다르면 원문과 코드가 우선합니다.

> **현재 알려진 제한**
>
> - 이 가이드는 **현장 수락(field acceptance)을 주장하지 않습니다.** 공개 HTTPS,
>   실제 모바일 기기, 공용망 ICE/TURN, 3방×150명 수용량은 아직 증거가 필요합니다.
> - 저장 음성 실측(실제 OpenAI, 합성 음성 3개를 3방 동시 송출, 로컬 루프백):
>   발화 종료 기준 첫 자막 **p50 8.2초 / p95 15.8초**(n=3), 번역 음성 재생 시작(추정)
>   **p50 10.8초 / p95 17.3초**(n=6, 표본이 작아 p95≈최댓값). 목표 2–4초에 **미달**합니다(보장 아님, 개선 과제).
> - 한 발화 안의 영어/한국어 전환(code-switch): Whisper가 한 언어만 받아 적던 결함을
>   수정했습니다(빠진 음성 구간만 재전사, 청크당 STT 최대 4회). 수정 후 실측에서
>   3개 방 모두 기대한 언어 순서(en-ko-en, ko-en, en-ko)와 자막을 확인했습니다.
>   단, 사람 목소리·실제 마이크가 아닌 **macOS 합성 음성** 결과이며, 이후 추가된
>   보조 재전사 안전장치(비음성 구간 필터·중복 제거·실패 시 주 전사로 후퇴·시간 제한)는
>   오프라인 테스트로만 확인했고 실측은 다시 하지 않았습니다.
> - 로컬 부하: 3방×150명×1800초를 이 개발용 노트북(M1 Pro)에서 실행하면 연결 단계에서
>   명시적으로 실패합니다(`listener_setup_watchdog_exceeded`). 3방×20명은 60명 동시 수신을
>   약 227초 유지한 뒤 `steady_receiver_receipts_missing`로 실패했습니다. 호스트 부하 평균이
>   10코어에 약 34였던 측정으로 보아 CPU 포화가 원인으로 **추정**됩니다. **전용 부하 서버(SFU와 부하 생성기 분리)** 가 필요합니다.

---

## 1. 개요

- **역할 3가지**
  - **주최자(Organizer, 관리자)**: `/organizer/`에서 로그인해 행사·방·초대·질문·통역 제어를 관리합니다.
  - **연사(Speaker, 발표자)**: 주최자가 발급한 초대 링크(`/speaker/?room=…#invite=…`)로 들어와 행사 안의 발표 방을 고르고 마이크를 연결합니다.
  - **청중(Audience, 참가자)**: 계정 없이 공개 링크/QR(`/audience/?event=…[&room=…]`)로 들어와 언어를 고르면 발표 내용을 **실시간 자막**으로 봅니다. 음성 듣기는 선택입니다. 닉네임은 질문할 때만 필요합니다.
- **방(Room)**: 행사마다 방 이름과 개수를 정할 수 있습니다. 운영 목표 구성은 **방 3개**(동시 3개 세션)입니다. 방 ID와 QR 링크는 연사가 바뀌어도 유지됩니다.
- **실시간 자막(기본 기능)**: 서버가 연사 음성을 받아 단어 단위 시각과 언어(en/ko)를 판별하고, 청중이 고른 언어로 자막을 보냅니다. 같은 언어로 말한 구간은 원문, 다른 언어 구간은 번역입니다. "원문 함께 보기"로 번역 아래에 원문을 같이 볼 수 있고, "전체 화면"은 행사장 스크린 송출용 큰 글씨 모드입니다. 자막은 새 줄이 아래에 붙고 자동으로 따라 내려가며, 위로 스크롤하면 이전 자막을 읽을 수 있습니다(위로 올려 읽는 동안은 자동으로 내려가지 않고, 맨 아래로 내리면 다시 따라갑니다). "전체 화면"은 아이폰처럼 브라우저 전체 화면을 지원하지 않는 기기에서는 자막 영역이 화면 전체를 덮는 방식으로 열리고, ✕로 닫습니다. "가−/가+"로 글자 크기를 바꾸면 이 브라우저에 저장됩니다. 말하는 중인 문장은 옅게 표시되다가 같은 자리에서 확정 자막으로 진해집니다. 주최자/연사 화면에서도 자막 언어를 골라 볼 수 있습니다.
- **음성 통역(선택)**: 같은 결과를 영어/한국어 두 오디오 프로그램으로도 LiveKit에 송출합니다. 청중은 "음성으로도 듣기 (선택)"에서 켭니다.
- **원음 + 번역 음성 순서**: 청중이 고른 언어와 같은 언어로 말한 구간은 **원음**을, 다른 언어 구간은 **번역 합성 음성**을 들려줍니다. 나중 원음 구간이 앞선 번역보다 먼저 재생되지 않도록 언어별 순서가 보장됩니다.
- **초대 링크 ≠ 제어 권한**: 연사 초대는 마이크 연결 권한만 줍니다. 통역 시작/정지 제어권은 주최자에게 있으며, 주최자가 명시적으로 연사에게 **위임**해야 합니다. 연사 접근은 관리자 접근도 아닙니다.
- 녹음, 음성 질문, 일정 관리, 영어/한국어 외 언어는 범위 밖입니다.

## 2. 로컬 실행

### 2.1 환경 파일과 관리자 계정

```bash
cp .env.example .env
cd backend
uv sync --extra dev
uv run python -m app.admin
```

- `app.admin`은 비밀번호(10자 이상)를 두 번 입력받고 `PARRO_ADMIN_PASSWORD_HASH='...'` 한 줄을 출력합니다.
- `.env`에 `PARRO_ADMIN_USERNAME`을 정하고, 출력된 줄을 **작은따옴표 그대로** 붙여 넣습니다(Argon2 해시의 `$`를 Compose가 해석하지 않도록).
- 관리자를 더 두려면 `uv run python -m app.admin --extra-username <아이디>`로 `PARRO_EXTRA_ADMINS='아이디:해시'` 한 줄을 만들어 붙여 넣습니다. 여러 명이면 따옴표 안에서 `;`로 잇습니다(`'a:해시;b:해시'`). 계정마다 세션이 따로이며, 그 계정의 줄을 지우거나 비밀번호를 바꾸면 그 계정의 세션만 끊깁니다.
- 기본 비밀번호, 회원가입, "첫 방문자 관리자"는 없습니다. 값이 없으면 서비스는 관리자 설정 필요 안내와 함께 닫힌 상태로 뜹니다.

### 2.2 Docker Compose 실행

저장소 루트에서:

```bash
docker compose up --build -d
```

브라우저에서 **http://localhost:43173/** 를 엽니다(루트는 `/organizer/`로 이동).

| 서비스 | 호스트 포트 | `.env` 변수 |
| --- | --- | --- |
| 웹사이트 | 43173 | `PARRO_WEB_PORT` |
| API 진단 | 43800 | `PARRO_API_PORT` |
| LiveKit HTTP/WS | 43780 | `PARRO_LIVEKIT_PORT` |
| RTC TCP | 43781 | `PARRO_RTC_TCP_PORT` |
| RTC UDP | 43782 | `PARRO_RTC_UDP_PORT` |

- 상태 확인: `curl http://localhost:43800/healthz`(프로세스 응답), `curl http://localhost:43800/readyz`(자격 증명 설정 여부, 제공자 정상 여부가 아님).
- 브라우저는 같은 출처의 `/api`만 호출합니다. 별도 공개 API URL을 설정하지 마십시오.
- 개발 Compose는 운영용 HTTPS 배포가 아닙니다(개발용 LiveKit 키 `devkey`/`secret` 사용).

### 2.3 OpenAI 키와 비용 주의

- 음성 통역과 질문 번역에는 `.env`의 `OPENAI_API_KEY`가 필요합니다. 키가 없으면 "번역/통역 불가"로 명시되며 가짜 번역은 만들지 않습니다.
- **키를 넣는 순간 통역을 시작한 음성과 질문 텍스트가 외부 AI 제공자로 전송되고 비용이 발생합니다.** 시험 중에는 통역을 필요한 만큼만 시작하십시오.
- 개발 셸이나 테스트에서 실제 키를 물려받지 않도록, 오프라인 확인은 항상 키를 비우고 실행합니다:

```bash
cd backend
OPENAI_API_KEY= GEMINI_API_KEY= PARRO_RUN_LIVE_PROVIDER_TESTS=0 PARRO_RUN_LIVE_AUDIO=0 \
PARRO_LOAD_LIVE_PROVIDER_AUTHORIZED=0 PARRO_LOAD_LIVE_AUTHORIZED=0 \
  uv run --extra dev pytest -q
```

## 3. 행사 준비

1. **로그인**: `/organizer/`에서 관리자 계정으로 로그인합니다.
2. **행사/세션(방) 생성**: "새 행사 만들기"에서 행사 이름과 방을 정합니다(`+ 방 추가`, 기본 이름은 수정/삭제 가능). 기존 행사는 목록에서 다시 엽니다. 선택한 행사/방은 URL에 남아 새로고침해도 유지됩니다.
   - 연사가 바뀐다고 방을 새로 만들지 마십시오. 방 ID와 QR이 바뀌어 청중 링크가 깨집니다.
3. **QR·참가 링크**: "참가 링크와 QR"에서
   - **행사 QR**(`/audience/?event=<토큰>`): 청중이 방을 고릅니다.
   - **방 QR**(`/audience/?event=<토큰>&room=<방 ID>`): 해당 방으로 바로 입장합니다.
   - 각 QR 아래 **QR 이미지 저장** 버튼으로 인쇄용 PNG(1024px, 파일명 `<행사명> [방 이름] QR.png`)를 내려받아 포스터나 슬라이드에 넣을 수 있습니다.
   - QR 생성이 실패하면 링크를 복사해 공유할 수 있습니다.
4. **연사 초대**: 방을 고르고 "발표자 초대"를 발급합니다. 링크(`/speaker/?room=<방 ID>#invite=<비밀값>`)는 **발급 화면에서 한 번만** 보이므로 연사에게 안전하게 전달합니다.
   - 이 링크를 청중 QR로 절대 공유하지 마십시오.
   - 재발급/회수하면 이전 초대와 그 초대로 만든 연사 세션이 즉시 무효가 됩니다.
   - 초대는 발급한 방이 속한 **행사 전체**에 유효합니다. 방이 둘 이상이면 연사 화면의 **발표 방** 카드에서 다른 방으로 옮길 수 있습니다. 옮기면 이전 방의 마이크 연결과 연사 세션은 끝나고, 새 방 전용 세션이 발급됩니다. 이미 다른 연사가 마이크를 잡은 방으로는 옮겨도 마이크를 연결할 수 없습니다.
5. **용어집(선택)**: 행사 화면의 "용어집"에 한 줄에 하나씩 적고 **용어집 저장**을 누릅니다. 행사의 모든 방 자막에 적용됩니다.
   - `Airflow`처럼 용어만 적으면 번역하지 않고 그대로 둡니다(제품명·사람 이름).
   - `DAG = 대그`처럼 적으면 그 번역으로 고정합니다(양방향).
   - 용어는 음성 인식에도 힌트로 전달되어 받아쓰기가 정확해집니다. 진행 중에 바꿔도 **다음 발화부터** 반영되며 통역을 다시 시작할 필요는 없습니다. 최대 200개, 각 100자.
   - **청중 기능**: 행사 화면의 체크박스로 행사 전체(모든 방)에 대해 켜고 끕니다. 누르는 즉시 저장되고 청중 화면에는 몇 초 안에 반영됩니다. 자막은 항상 켜져 있습니다.
     - **음성으로 듣기**를 끄면 청중 화면에서 듣기 기능이 통째로 사라지고 이미 듣던 음성도 멈춥니다. 음성 합성(TTS)을 아예 하지 않으므로 그만큼 OpenAI 비용이 줄어듭니다. 진행 중에 바꾸면 **다음 발화부터** 적용됩니다.
     - **질문 받기**를 끄면 청중 화면의 질문 입력과 발표자 화면의 질문 목록이 통째로 사라집니다(안내 문구도 남기지 않음, 서버도 새 질문을 거부). 이미 받은 질문은 주최자 화면에 그대로 남고, 다시 켜면 발표자에게도 다시 보입니다.
6. **청중 언어 선택**: 방이 하나뿐인 행사는 방 선택 없이 바로 언어 선택이 나옵니다. 청중은 영어/한국어 중 하나를 고르면 바로 **실시간 자막** 영역이 보입니다. 통역이 시작되기 전에는 "통역이 시작되면 … 자막으로 표시됩니다" 안내가 나오고, 첫 자막은 발화 후 몇 초 뒤에 나타납니다. 음성도 듣고 싶으면 "음성으로도 듣기 (선택)"의 **듣기 / Listen · 재생 허용**을 누릅니다(자동 재생이 막히면 다시 누름). 방/언어를 바꾸면 이전 재생은 즉시 멈추므로 필요하면 다시 듣기를 누릅니다.
7. **고지**: 질문 텍스트와(통역 시작 시) 발표 음성이 외부 AI 제공자에게 전송된다는 점을 참가자에게 사전에 알립니다. 화면에도 같은 안내가 표시됩니다.

## 4. 진행 중 운영

### 4.1 소스 연결(claim) → 시작 → 위임/회수

1. 연사가 **마이크 연결 / Connect microphone**을 누르고 권한을 허용하면 그 방의 음성 소스를 차지(claim)합니다. 방당 활성 소스는 하나입니다.
2. 운영 화면의 "수신된 마이크 입력" 샘플 수가 늘어나는지 확인합니다. 이는 PCM 전달만 뜻하며 AI 출력 성공은 아닙니다.
3. 주최자가 **통역 시작 / Start interpretation**을 누릅니다(소스가 준비되어야 활성화).
4. 연사가 직접 시작/정지하게 하려면 **발표자에게 제어 위임**을 누릅니다.
5. **제어권 회수**로 주최자에게 되돌립니다. 회수해도 유효한 연사 마이크는 유지됩니다. 주최자가 제어 중일 때 같은 버튼은 "제어권 갱신"입니다.
6. 연사를 교체할 때는 새 초대를 발급(또는 기존 초대 회수)합니다. 이전 연사의 마이크와 권한이 종료됩니다.

상태 표시는 서로 다른 것을 뜻합니다: `제어`, `운영 요청(시작/정지)`, `마이크 연결`, `AI`(provider 상태), `Media`(송출 상태), `상태 연결`. 소켓 연결만으로 "실시간 통역 중"이라고 판단하지 마십시오.

### 4.2 오디오만 실패할 때 — 자막 유지

- TTS 또는 미디어 송출만 실패하면 해당 언어가 `Media: degraded`가 되고 그 구간은 음성 공백(gap)이 되지만, **이미 확정된 자막은 계속 표시**됩니다.
- 이후 송출이 성공하면 그 언어의 degraded 상태는 자동으로 해제됩니다.
- 청중에게는 "음성이 잠시 끊겨도 자막은 계속된다"고 안내합니다.

### 4.3 STT(전사) 전체 실패

- 발화 하나의 전사·번역이 실패하면 그 발화만 건너뛰고(자막 자리에 빈 구간 표시) 통역은 계속됩니다. Whisper가 단어 시각을 겹치거나 순서가 어긋나게 돌려주는 경우는 시각을 앞뒤가 맞도록 보정해 그대로 자막으로 씁니다. 단어 시각·언어 표시처럼 그 발화 내용 자체의 문제(`invalid_timestamps`, `invalid_words`, `invalid_language_labels`, `empty_language_group`)는 아무리 반복돼도 통역을 멈추지 않습니다.
- 제공자 요청 실패·시간 초과가 연속 3번 나면 제공자를 쓸 수 없다고 보고 멈춥니다. 이때(주 전사 기준이며, 빠진 언어 구간을 보충하는 보조 재전사가 실패·생략되면 주 전사 결과만 쓰고 계속하며, 보조 재전사의 실패·생략·일부 단어 제외 건수는 `GET /api/rooms/{room_id}/state` 응답의 `recovery_degraded` 값으로 확인할 수 있습니다. 이 값은 현재 마이크 연결 동안의 이벤트 누적 수(한 청크가 2건을 더할 수 있음)이며 새 마이크 연결을 열면 0부터 다시 셉니다. 화면에는 표시되지 않습니다) 방이 `AI: error`, `Media: stopped`, 오류 `interpretation_failed`로 바뀌고 소스가 해제됩니다. 화면에 "연결/권한을 확인하고 다시 시도하세요" 경고가 뜹니다.
- 새 자막이 생성되는 척하지 않습니다. 연사 마이크를 다시 연결하고 주최자가 **통역 시작**을 다시 누릅니다.
- 처리 적체가 한도를 넘으면 `audio_backlog_limit` 오류로 같은 방식으로 멈춥니다.

### 4.4 재연결

- 네트워크 재연결은 제한된 횟수만 자동 재시도합니다.
- 소스가 만료되면 연사가 마이크를 다시 연결하고 운영자가 다시 시작해야 합니다.
- 자막은 연결이 복구되면 자동으로 이어집니다. 음성을 켠 청중은 재생이 멈추면 **듣기**를 다시 누릅니다. 접근 권한 만료/회수 시 "방 접근 권한이 만료되거나 회수되었습니다" 메시지가 나옵니다.

### 4.5 질문(Q&A)

- 질문 원문은 번역 전에 먼저 저장되므로 제공자 실패로 사라지지 않습니다. 영어/한국어 번역 상태가 따로 표시되고, 재시작 후 대기 작업이 복구됩니다.
- 숨기기는 주최자만 할 수 있습니다. 목록은 2초마다 자동 갱신됩니다.

## 5. 운영 배포 (HTTPS 단일 서버)

`docker-compose.production.yml`은 개발 스택과 별개인 단일 서버 배포입니다. 빌드된
프런트엔드를 Caddy(`deploy/Caddyfile`)가 HTTPS로 제공하고, API와 LiveKit 시그널링은
내부 전용이며, RTC 포트와 LiveKit 내장 TURN을 명시적으로 엽니다. 설정을 채웠다는
사실이 DNS·인증서·ICE·모바일 재생이 동작한다는 증거는 아닙니다.

### 5.1 도메인과 DNS

세 도메인을 서버의 **실제 공인 IP**로 지정합니다(Docker 내부 IP 금지).

| 변수 | 용도 |
| --- | --- |
| `PARRO_APP_DOMAIN` | 웹/API(Caddy, `/api/*` → backend) |
| `PARRO_MEDIA_DOMAIN` | LiveKit WSS(Caddy → `livekit:7880`) |
| `PARRO_TURN_DOMAIN` | LiveKit 내장 TURN(TLS 인증서 필요) |

### 5.2 `.env.production`

```bash
cp .env.production.example .env.production
chmod 600 .env.production
```

필수 변수(누락 시 Compose/엔트리포인트가 거부):
`PARRO_APP_DOMAIN`, `PARRO_MEDIA_DOMAIN`, `PARRO_TURN_DOMAIN`, `ACME_EMAIL`,
`PARRO_PUBLIC_URL`(브라우저에 보이는 정확한 HTTPS 앱 출처, 비표준 포트 포함),
`PARRO_LIVEKIT_PUBLIC_URL`(정확한 WSS 미디어 출처), `PARRO_PUBLIC_IP`,
`PARRO_SQLITE_VOLUME`(이미 존재하는 볼륨), `PARRO_TURN_CERT_DIRECTORY`,
`PARRO_ADMIN_USERNAME`, `PARRO_ADMIN_PASSWORD_HASH`(작은따옴표 유지),
`OPENAI_API_KEY`, `LIVEKIT_API_KEY`, `LIVEKIT_API_SECRET`(32바이트 이상 고유 난수,
개발용 `secret` 재사용 금지).

포트 변수(기본값): `PARRO_HTTP_PORT=43080`, `PARRO_HTTPS_PORT=43443`,
`PARRO_RTC_TCP_PORT=43781`, `PARRO_RTC_UDP_PORT=43782`, `PARRO_TURN_UDP_PORT=43784`,
`PARRO_TURN_TLS_PORT=43785`.

### 5.3 방화벽/포트

| 포트 | 프로토콜 | 용도 |
| --- | --- | --- |
| `PARRO_HTTP_PORT`(43080) | TCP | Caddy HTTP |
| `PARRO_HTTPS_PORT`(43443) | TCP+UDP | Caddy HTTPS(HTTP/3 포함) |
| `PARRO_RTC_TCP_PORT`(43781) | TCP | WebRTC TCP |
| `PARRO_RTC_UDP_PORT`(43782) | UDP | WebRTC UDP |
| `PARRO_TURN_UDP_PORT`(43784) | UDP | TURN UDP |
| `PARRO_TURN_TLS_PORT`(43785) | TCP | TURN TLS |

- 외부에 광고하는 번호와 리스닝 번호를 같게 유지합니다.
- 443만 허용하는 네트워크에서는 비표준 포트의 TURN TLS가 실패할 수 있습니다. 443 전용 구성에는 별도 공인 IP 또는 검증된 L4 TLS 라우팅이 필요합니다(Caddy HTTP 프록시는 TURN을 프록시하지 못함).

### 5.4 인증서

- **웹/미디어(Caddy)**: ACME 자동 발급. 이를 위해 공인 **80 또는 443**이 해당 리스너로 포워딩되어야 합니다. 43080/43443만 열면 ACME가 동작하지 않습니다. 포워딩이 불가하면 호스트 80/443에 직접 바인딩하고 두 공개 출처를 함께 수정합니다.
- **TURN**: Caddy가 `PARRO_TURN_DOMAIN` 인증서도 발급·갱신하지만(이 도메인은 404만 응답) LiveKit은 Caddy 저장소를 읽지 않습니다. 첫 기동 뒤 `sh deploy/sync-turn-cert.sh`로 `PARRO_TURN_CERT_DIRECTORY`(미리 만든 700 디렉터리)에 `fullchain.pem`, `privkey.pem`을 복사하고 LiveKit을 재시작합니다. 첫 복사 전에는 LiveKit이 인증서가 없어 재시작을 반복하는 것이 정상입니다. 갱신을 따라가도록 매일 cron으로 실행합니다(바뀌었을 때만 LiveKit 재시작). 예: `17 4 * * * cd ~/parro && sh deploy/sync-turn-cert.sh`.
- 세 도메인은 서로 달라야 합니다(같으면 백엔드가 기동을 거부).

### 5.5 배포 순서

1. SQLite 백업 API로 기존 DB를 백업하고 무결성과 행사/방/질문 수를 확인합니다.
2. 같은 호스트라면 개발 스택의 backend/frontend/livekit을 멈춥니다(RTC 포트 충돌, 한 볼륨에 두 소유자 금지). 컨테이너 정지는 볼륨을 지우지 않습니다. `down -v`는 절대 사용하지 않습니다.

```bash
docker compose --env-file .env.production -f docker-compose.production.yml config --quiet
docker compose --env-file .env.production -f docker-compose.production.yml build
docker compose -f docker-compose.yml stop backend frontend livekit
docker compose --env-file .env.production -f docker-compose.production.yml up -d
```

3. 공개 주최자 화면, 인증된 변경 요청, 루트 리디렉션, 오디오 워클릿, Secure 쿠키, 마이크 권한, 미디어 WSS를 각각 확인합니다.
4. 브라우저 WebRTC 진단으로 Wi-Fi와 셀룰러에서 선택된 ICE 쌍을 기록하고, UDP 직결을 막은 상태에서 TURN 폴백을 확인합니다.

## 6. 검증

검증 결과는 종류별로 분리해 기록합니다: mock / 실제 제공자 / 브라우저 에뮬레이션 / 실제 기기. 서로 대체할 수 없습니다.

### 6a. 저장 음성 검증 (`backend/tests/stored_voice.py`)

실제 앱(임시 SQLite, 127.0.0.1 임시 포트)을 프로세스 안에서 띄우고, 저장된 WAV 3개를
방 3개에 브라우저와 같은 2048샘플 프레임으로 흘려보낸 뒤 각 방의 영어/한국어 청중
자막·타임라인과 네이티브 LiveKit 디코딩 오디오를 기록합니다.

**모드**

| | mock (기본) | live |
| --- | --- | --- |
| 제공자 | 결정적 transcript 기반 가짜 인터프리터, 네트워크 호출 없음, 앱의 OpenAI 키는 비움 | 실제 `OpenAITimedInterpreter` |
| 승인 | 불필요. `--max-provider-calls`를 주면 거부 | `PARRO_STORED_VOICE_LIVE_AUTHORIZED=1` + 비어 있지 않은 `OPENAI_API_KEY` 필수 |
| 예산 | 0 | `--max-provider-calls` 1–200, SDK 재시도까지 모든 HTTP 시도를 하나의 하드 예산으로 계산하고 소진 시 전송 전 거부 |

**입력 규칙**

- 정확히 3개의 **서로 다른** WAV(`--fixtures`)와 각각의 SHA-256(`--approved-sha256`). 한 번 읽은 바이트로 SHA와 PCM을 함께 고정합니다.
- 24 kHz, mono, signed 16-bit PCM WAV, **7.5초(180000 샘플) 이하**, 1 MiB 이하, 잘림 없는 RIFF.
- `--livekit-url`은 루프백 `ws://`만 허용, 환경 변수 `LIVEKIT_API_KEY`/`LIVEKIT_API_SECRET` 필수.
- `--report` 경로의 상위 디렉터리가 존재해야 합니다. `--timeout-seconds` 15–600(기본 120).
- `--transcript`(선택): `{"files": {"<파일명>": ["en:문장", "ko:문장", "en:문장"]}}` 형식, 64 KiB 이하. 주면 언어 순서 일치와 방 간 내용 격리(어휘 유사도)를 검사합니다.
- `--run`이 없으면 검증된 계획만 출력하고 아무것도 실행하지 않습니다.
- 앱 포트는 개발 스택 포트(43173/43800/43780–43782)를 피합니다.

**fixture 만들기 (macOS 예시)**

```bash
mkdir -p ~/parro-voice && cd ~/parro-voice
say -v Samantha -o a1.aiff "Welcome to the session."
say -v Yuna     -o a2.aiff "오늘 발표를 시작하겠습니다."
say -v Samantha -o a3.aiff "Let's look at the first slide."
ffmpeg -i a1.aiff -i a2.aiff -i a3.aiff \
  -filter_complex "[0:a][1:a][2:a]concat=n=3:v=0:a=1" \
  -ar 24000 -ac 1 -sample_fmt s16 fixture-a.wav
# 같은 방식으로 fixture-b.wav, fixture-c.wav (서로 다른 문장)
shasum -a 256 fixture-a.wav fixture-b.wav fixture-c.wav
```

길이가 7.5초를 넘지 않는지 확인합니다(예: `ffprobe -show_entries format=duration fixture-a.wav`).
합성 음성 fixture는 사람 화자나 실제 마이크 증거가 아닙니다. fixture 문장/PCM은 공개하지 않습니다.

**전용 루프백 LiveKit 컨테이너 (개발 스택과 분리)**

`<SIGNAL>`, `<TCP>`, `<UDP>`는 비어 있는 임의 루프백 포트(43173, 43800, 43780–43782 제외),
`<KEY>`/`<SECRET>`은 실행마다 새로 만든 난수입니다.

```bash
docker run --rm -d --name parro-voice-sfu \
  -p 127.0.0.1:<SIGNAL>:<SIGNAL>/tcp \
  -p 127.0.0.1:<TCP>:<TCP>/tcp \
  -p 127.0.0.1:<UDP>:<UDP>/udp \
  livekit/livekit-server:<고정한 태그 또는 @sha256 다이제스트> \
  --bind 0.0.0.0 --port <SIGNAL> --node-ip 127.0.0.1 \
  --keys "<KEY>: <SECRET>" \
  --config-body $'rtc:\n  tcp_port: <TCP>\n  udp_port: <UDP>\n  use_external_ip: false\nlogging:\n  level: error\n'
# 종료: docker rm -f parro-voice-sfu
```

**실행 (`backend/`에서)**

```bash
# mock: 비용 없음
OPENAI_API_KEY= GEMINI_API_KEY= LIVEKIT_API_KEY=<KEY> LIVEKIT_API_SECRET=<SECRET> \
  uv run --extra dev python -m tests.stored_voice --run \
  --fixtures ~/parro-voice/fixture-a.wav ~/parro-voice/fixture-b.wav ~/parro-voice/fixture-c.wav \
  --approved-sha256 <SHA_A> <SHA_B> <SHA_C> \
  --transcript ~/parro-voice/transcript.json \
  --livekit-url ws://127.0.0.1:<SIGNAL> --report ../artifacts/stored-voice-mock.json

# live: 별도 비용 승인 후에만. OPENAI_API_KEY는 셸 기록에 남지 않게 안전하게 주입
PARRO_STORED_VOICE_LIVE_AUTHORIZED=1 LIVEKIT_API_KEY=<KEY> LIVEKIT_API_SECRET=<SECRET> \
  uv run --extra dev python -m tests.stored_voice --run --provider-mode live --max-provider-calls <승인된 상한> \
  --fixtures ... --approved-sha256 ... --transcript ~/parro-voice/transcript.json \
  --livekit-url ws://127.0.0.1:<SIGNAL> --report ../artifacts/stored-voice-live.json
```

**보고서 읽기**: `success`, `expectations_met`, `failures`, `cleanup_failures`와 방별
`first_caption_seconds`(마지막 fixture 프레임 전송 종료 기준), 번역 오디오 재생 추정치,
제공자 호출 수를 확인합니다. 지연은 하나의 프로세스 시계 기준이며 런타임의 발화 종료
무음 구간(0.75초, 짧은 조각이면 1.5초)을 포함합니다. 스피커 가청성이나 입-귀 지연은 측정하지 않습니다.

### 6b. 실제 마이크/모바일 현장 체크리스트

- [ ] **동의**: 연사·참가자에게 음성/질문의 외부 AI 전송을 고지하고 동의를 받음. 녹화/녹음 계획이 있으면 별도 동의.
- [ ] **물리 마이크**: 실제 행사용 마이크/오디오 인터페이스로 연사 브라우저에서 권한 허용, "수신된 마이크 입력" 증가 확인.
- [ ] **스피커 가청성**: 청중 기기 실제 스피커/이어폰으로 영어·한국어 각각 들림, 음량 적정.
- [ ] **모바일 네트워크**: iOS/Android 각각 Wi-Fi와 셀룰러에서 듣기, 자동 재생 차단 시 재생 허용 동작, 선택된 ICE 쌍(직결/TURN) 기록.
- [ ] **발화 순서**: 영어→한국어→영어처럼 섞어 말했을 때 한국어 청중은 한국어 원음 + 영어 구간 번역을, 영어 청중은 반대를 **말한 순서대로** 듣는지 사람이 확인.
- [ ] **실패/복구**: 미디어 끊김 시 자막 유지, 연사 재연결, 제어권 위임/회수, 초대 회수 후 이전 연사 차단을 3개 방 모두에서 확인.
- [ ] **입-귀 지연 p50/p95 (수동 측정법)**: 연사 마이크 근처와 청중 기기 스피커 근처를 **하나의 외부 녹음기**(두 채널 또는 같은 공간)로 동시에 녹음합니다. 문장마다 연사 발화 시작(또는 종료) 시각과 청중 기기에서 해당 원음/번역 음성이 시작되는 시각의 차이를 파형에서 읽습니다. 최소 수십 개 발화를 모아 언어 방향별로 p50/p95를 계산합니다. 서버의 `server_processing_seconds`는 이 값을 대체하지 못합니다.

### 6c. 3방 × 150명 × 1800초 부하 수락

앱 연동 부하는 **전용 프로세스**의 테스트 앱(`tests.load.app`, 매번 새 메모리 DB, 실제
인증/Origin/제어 라우트)과 드라이버(`tests.load.room_load`, 방마다 선택 언어 네이티브
RTC 수신기 + 자막)로 구성합니다. 실제 DB, 개발 SQLite, 다른 운영 앱과 함께 띄우지 마십시오.
6a와 같은 방식의 **전용 LiveKit**을 사용합니다.

**서버 (`backend/`, 별도 셸)**

필수 환경: 임시 `PARRO_ADMIN_USERNAME`/`PARRO_ADMIN_PASSWORD_HASH`(드라이버 비밀번호와 일치),
`PARRO_WEB_ORIGIN=http://127.0.0.1:8787`(`PARRO_PUBLIC_URL`은 비우거나 동일 값),
`PARRO_LOAD_PROVIDER_MODE=mock`, 8–64자 `PARRO_LOAD_RUN_ID`, `LIVEKIT_URL`,
`PARRO_LIVEKIT_PUBLIC_URL`, `LIVEKIT_API_KEY`, `LIVEKIT_API_SECRET`,
그리고 **`PARRO_LOAD_MAX_ACTIVE_SOURCE_SECONDS`를 1860–2100으로 명시**합니다.
기본값 1800은 기본 드라이버의 30+1800+30=1860초를 만족하지 못해 실패하며, 자동으로 늘지 않습니다.
이 상한은 방별 누적 소스 연결 시간입니다.

```bash
export PARRO_LOAD_ADMIN_PASSWORD='<임시 비밀번호 10자 이상>'   # 드라이버와 공유
eval "export $(printf '%s\n' "$PARRO_LOAD_ADMIN_PASSWORD" | uv run python -m app.admin --stdin)"
OPENAI_API_KEY= GEMINI_API_KEY= PARRO_ADMIN_USERNAME=loadadmin \
PARRO_WEB_ORIGIN=http://127.0.0.1:8787 PARRO_LOAD_PROVIDER_MODE=mock PARRO_LOAD_RUN_ID=<run-id> \
PARRO_LOAD_MAX_ACTIVE_SOURCE_SECONDS=1860 \
LIVEKIT_URL=ws://127.0.0.1:<SIGNAL> PARRO_LIVEKIT_PUBLIC_URL=ws://127.0.0.1:<SIGNAL> \
LIVEKIT_API_KEY=<KEY> LIVEKIT_API_SECRET=<SECRET> \
  uv run uvicorn tests.load.app:create_load_app_from_environment --factory \
  --host 127.0.0.1 --port 8787 --workers 1
```

**드라이버 (`backend/`, 다른 셸)**

환경: `PARRO_LOAD_ADMIN_USERNAME`, `PARRO_LOAD_ADMIN_PASSWORD`(인자/URL/로그에 넣지 않음),
`PARRO_LOAD_APPROVED_TARGET=http://127.0.0.1:8787`, `PARRO_LOAD_ALLOW_LOOPBACK=1`,
같은 `PARRO_LOAD_RUN_ID`, `PARRO_LOAD_APPROVED_MEDIA_URL=ws://127.0.0.1:<SIGNAL>`.
방 ID 3개는 관리자 인증 후 `GET /api/load-test/identity`의 `room_ids`에서만 얻습니다
(로그인 시 `Origin` 헤더, 조회 시 `Origin`, `X-Parro-Role: admin`, `X-CSRF-Token` 헤더 필요).

```bash
uv run --extra dev python -m tests.load.room_load --run \
  --base-url "$PARRO_LOAD_APPROVED_TARGET" \
  --rooms "$ROOM_ONE" "$ROOM_TWO" "$ROOM_THREE" \
  --provider-mode mock
```

- 기본값: 방당 150명(`--listeners-per-room` 1–150), 1800초(`--duration-seconds` 1–1800), warmup 30(1–240), drain 30(1–120, warmup+drain ≤300), RSS 2048 MiB(`--rss-limit-mb`), 수신 신선도 20초(`--receipt-window-seconds`). 처음에는 `--listeners-per-room 2 --duration-seconds 10`으로 작게 확인합니다.
- **mock**: 방별 톤(tone) 소스, 제공자 호출 0. 디코딩된 방/언어 식별과 자막/서버 타임라인을 검증합니다.
- **live**: 방마다 하나씩 **동시 업스트림 3개**(제공자 3곳이나 순차 3회가 아님). 서버 `PARRO_LOAD_LIVE_PROVIDER_AUTHORIZED=1` + `PARRO_LOAD_PROVIDER_MODE=live` + 승인된 `OPENAI_API_KEY` + `PARRO_LOAD_AUTHORIZED_AUDIO_FIXTURE`(절대 경로, 24 kHz mono S16 WAV, ≤7.5초/1 MiB), 드라이버 `PARRO_LOAD_LIVE_AUTHORIZED=1` + `PARRO_LOAD_APPROVED_AUDIO_SHA256` + 같은 `PARRO_LOAD_AUTHORIZED_AUDIO_FIXTURE` + `--provider-mode live`, 양쪽에 같은 `PARRO_LOAD_MAX_PROVIDER_CALLS`가 필요합니다.
- **예산**: 기본 0(live 비활성). 상한 65536은 권장값이 아닙니다. 1800초 EN/KO/EN 프로필은 warmup/재시도를 빼고도 약 5400건 요청이 필요할 수 있고, 코드 스위치 보조 재전사(청크당 STT 최대 3건 추가)까지 더하면 더 늘어날 수 있으며, 소진 시 명시적으로 실패합니다. 비용 승인 없이 live를 실행하지 마십시오.
- `--rss-limit-mb`는 수신자 워커 프로세스(기본 25명/워커) **각각의** 상한입니다(합계 아님). `connection_setup_seconds`에는 워커 기동·연결 대기열 시간이 포함됩니다.
- 보고서의 p50/p95는 연결 setup과 서버 대기/준비/재생 구간뿐입니다. 전송-수신(send-to-receipt)과 입-귀 지연은 `available: false`입니다. 같은 호스트 합성 부하는 공개 서버 수용량 증거가 아닙니다.

### 6d. 초안 자막 지연 측정 (`backend/tests/draft_latency.py`)

합성 음성 강연 2개(`artifacts/g017-streaming-stt/corpus/`, 약 69초·60초, 23개 발화)를 실시간 속도로 재생하며 런타임과 같은 방식으로 발화를 나누고, 초안 방식들을 동시에 실제 OpenAI로 돌려 비교합니다. 유료 호출이므로 승인 후에만 실행합니다.

```bash
cd backend
PARRO_DRAFT_LATENCY_LIVE=1 uv run --offline python -m tests.draft_latency \
  ../artifacts/g017-streaming-stt/corpus ../artifacts/g017-streaming-stt/results.json
```

3회 측정 결과(합성 음성, 로컬 → OpenAI; 첫 초안 = 발화 시작부터 첫 텍스트까지, 오류율 = 발화가 끝난 순간 보이던 초안의 문자 오류율):

|방식|첫 초안 p50 / p95|발화 끝 오류율|요청 지연 p50|
|---|---|---|---|
|**전체 재인식, 일반 요청, gpt-4o-mini-transcribe (채택)**|0.89–1.01s / 1.11–1.16s|0.29–0.30|0.51–0.54s|
|전체 재인식, 일반 요청, gpt-4o-transcribe|0.96–1.07s / 1.36–1.56s|0.37–0.42|0.58–0.62s|
|전체 재인식, Realtime 세션, gpt-4o-mini-transcribe|1.25–1.38s / 1.69–2.35s|0.34–0.35|0.73–0.89s|
|전체 재인식, Realtime 세션, gpt-4o-transcribe|1.32–1.65s / 2.19–2.59s|0.43–0.46|0.88–1.03s|
|1초 구간 따로 인식 후 이어 붙이기 (이전 방식)|1.42–1.50s / 1.66–1.70s|0.40–0.43|0.44–0.47s|

- OpenAI Realtime 전사는 커밋한 오디오에 대해서만 결과를 주므로 진짜 실시간 부분 결과가 나오지 않았고, 커밋당 지연도 일반 요청보다 길었습니다. 그래서 채택하지 않았습니다.
- 오류율에는 발화 끝부분(마지막 0.5초 남짓)이 아직 초안에 반영되지 않은 몫이 포함됩니다. 그 부분은 확정 자막이 채웁니다.
- 합성 음성 결과이며 실제 사람 목소리·마이크·현장 소음에서는 다를 수 있습니다.

## 7. 비용·개인정보

- `.env`, `.env.production`, API 키, 관리자 비밀번호/해시, LiveKit 비밀값, 초대 비밀값을 **커밋하거나 로그·URL·스크린샷에 남기지 마십시오.** `.env.production`은 `0600` 권한으로 운영자만 읽게 합니다.
- 유료 제공자 호출은 항상 **opt-in**입니다: 레거시 스모크는 `PARRO_RUN_LIVE_PROVIDER_TESTS=1`, 합성 혼합 음성 프로브는 `PARRO_RUN_LIVE_AUDIO=1`, 저장 음성은 `PARRO_STORED_VOICE_LIVE_AUTHORIZED=1`, 부하는 `PARRO_LOAD_LIVE_PROVIDER_AUTHORIZED=1`/`PARRO_LOAD_LIVE_AUTHORIZED=1`. 이 플래그는 기술적 스위치일 뿐 비용 승인이 아니므로, 별도 승인 후에만 켭니다. 오프라인 확인은 2.3절처럼 키를 비우고 플래그를 0으로 둡니다.
- `artifacts/`의 보고서·트레이스·스크린샷에는 초대 링크 등 민감 정보가 들어 있을 수 있습니다. **로컬 비공개**로 보관하고 업로드/공유하지 마십시오.
- 질문/닉네임과 행사 메타데이터는 SQLite(`parro-sqlite` 볼륨, `/data/parro.db`)에 저장됩니다. 음성 녹음 기능은 없으며 오디오는 메모리에서만 처리됩니다.

## 8. 문제 해결 FAQ

**Q. 번역 품질이 아쉬워요.**
확정 자막은 문장마다 직전 발화 3개를 맥락으로 함께 보내 번역합니다(맥락 자체는 다시 번역하지 않음). 발표 주제의 고유명사·전문 용어가 틀리게 나오면 **용어집**(3장 5번)에 추가하세요. 용어집은 음성 인식에 힌트로도 전달되는데, 조용하거나 짧은 구간에서 음성 인식이 이 힌트 목록을 그대로 받아쓰는 일이 있습니다. 그래서 용어 여러 개가 용어집 순서대로 이어 나오거나 "Glossary"와 함께 나오는 부분, 같은 말(8단어 이하)이 세 번 이상 연달아 반복되는 부분은 자막에서 빼고 서버 로그에 `Dropped N hallucinated words`로 남깁니다. 용어집은 실제로 발표에 나오는 말만 짧게 유지하는 것이 좋습니다. 마이크를 입 가까이 두고 잡음을 줄이면 받아쓰기 오류가 줄어 번역도 좋아집니다. 더 높은 품질이 필요하면 `.env`의 `OPENAI_TRANSLATION_MODEL`을 더 큰 모델(예: `gpt-4.1-mini`, `gpt-4.1`)로 바꾸고 백엔드를 다시 시작하세요. 모델이 클수록 비용과 지연이 늘어납니다.

말하지 않을 때 이런 문구가 나오는 것은 기침·클릭·마이크 건드림 같은 짧은 소리나 팬·에어컨 소음이 발화로 잘려 음성 인식에 보내지기 때문입니다. 그래서 목소리가 0.15초 미만인 클릭·마이크 건드림은 아예 음성 인식에 보내지 않고(서버 로그 `Skipped a … utterance … (noise, not speech)`), 목소리가 1초 미만인 짧은 발화는 받아쓴 글자 수가 목소리 길이로 말할 수 있는 양(1초에 15자 + 4자)보다 많으면 지어낸 문장으로 보고 버립니다(서버 로그 `Dropped a N-letter transcript …`). "네", "와", "Yes" 같은 짧은 대답과 감탄사는 그대로 자막에 나옵니다. 또 목소리 판정 기준을 그 방의 평소 소음 수준보다 2.5배 큰 소리로 잡습니다. 소음 수준은 말 사이 쉬는 틈에 바로 내려가고 올라갈 때는 수십 초에 걸쳐 따라가므로, 새로 켠 에어컨처럼 갑자기 생긴 지속 소음은 처음 10초 남짓은 걸러지지 않을 수 있습니다. 기침처럼 0.15초를 넘는 소리는 음성 인식에 보내지지만, 이때 지어낸 긴 문장은 위의 글자 수 검사와 문구 목록으로 걸러집니다.

음성 인식(Whisper)은 자막 달린 영상으로 학습되어, 무음·박수·음악 구간에서 "자막 제공", "배경음악", "시청해 주셔서 감사합니다", "Thank you for watching" 같은 영상 크레딧 문구를 지어내는 일이 있습니다. 이런 알려진 문구(일본어·중국어·독일어 크레딧 문구 포함)가 들어간 구간, `[Music]`·`(박수)`·`♪` 같은 효과음 표기, Whisper 스스로 무음으로 판정한 구간(무음 확률 0.6 초과이면서 평균 로그확률 −1.0 이하)은 자막에서 빼고 서버 로그에 `Dropped N words Whisper scored as silence or a known invented phrase`로 남깁니다. 구간 판정과 별개로, 받아쓴 문장 안에 이런 문구가 나오면 그 문구부터 문장 끝까지를 지웁니다("자막 제공 배달의민족"처럼 뒤에 붙는 후원사 이름까지). 같은 문장의 앞부분과 진짜 "감사합니다"는 지우지 않습니다. 목록에 없는 문구를 지어내면 막지 못하므로, 반복해서 보이는 문구는 알려 주시면 목록에 추가합니다.

**Q. 청중 화면에 자막이 안 나와요.**
발표자 화면에서는 **마이크 연결** 뒤에 마이크 입력 파형이 나타납니다. 말할 때 파형이 움직이고 "소리가 잘 들어오고 있습니다"가 보여야 정상이며, 3초 넘게 소리가 없으면 마이크 음소거나 장치 선택을 확인하라는 빨간 안내가 나옵니다(파형은 발표자 브라우저가 받는 소리이고, 서버 수신 여부는 주최자 화면의 수신 샘플 수로 확인합니다). 주최자 화면에서 `마이크 연결: 연결됨`, `운영 요청: 시작`, `AI`가 오류가 아닌지 확인합니다. 통역 시작 전에는 안내 문구만 보이는 것이 정상입니다. 말하는 동안에는 진행 중인 문장이 옅은 색 초안으로 보이고(말을 시작한 뒤 약 1초, 이후 0.5~1초마다 갱신), 문장이 끝나면 같은 자리에서 확정 자막(진한 색)으로 바뀝니다. 초안은 보조 기능이라 실패해도 확정 자막에는 영향이 없으며 `PARRO_DRAFT_CAPTIONS=0`으로 끌 수 있습니다(초안은 진행 중인 문장 전체를 반 초마다 다시 인식하므로 음성 인식 비용이 확정 자막의 몇 배 더 듭니다. 6d절 참고). `OPENAI_API_KEY`가 없으면 "통역 기능이 아직 설정되지 않았습니다"가 표시됩니다.

**Q. 음성 듣기를 켰는데 소리가 안 나요.**
듣기 버튼을 한 번 더 눌러 자동 재생을 허용합니다. `재생 / Playback` 상태, 방 상태의 `Media`, 주최자 화면의 `운영 요청: 시작` 여부를 확인합니다. 기기 무음 스위치/볼륨, 방·언어를 바꾼 뒤 다시 듣기를 눌렀는지 확인합니다. 로컬이면 LiveKit 포트(43780/43781/43782 UDP)가 열려 있는지 봅니다.

**Q. 자막만 나오고 음성은 안 나와요.**
미디어/TTS만 실패한 상태(`Media: degraded`)일 수 있으며 자막은 의도적으로 유지됩니다. 음성 재생은 실시간 길이만큼 걸리므로 발화가 계속 이어지면 밀린 구간의 음성은 건너뜁니다(자막은 모두 표시됨). 다음 송출이 성공하면 자동 해제됩니다. 계속되면 LiveKit/TURN 연결과 제공자 키를 확인합니다.

**Q. 마이크 권한이 안 떠요/거부됐어요.**
공개 배포는 반드시 HTTPS여야 브라우저가 마이크를 허용합니다(로컬 `localhost` 예외). 브라우저 사이트 설정에서 마이크 권한을 다시 허용하고 페이지를 새로 고친 뒤 **마이크 연결**을 다시 누릅니다. 운영 Caddy는 `Permissions-Policy: microphone=(self)`로 같은 출처만 허용합니다.

**Q. 일부 네트워크(회사망/셀룰러)에서만 안 들려요.**
UDP가 막힌 환경입니다. TURN 도메인 인증서(`fullchain.pem`/`privkey.pem`), `PARRO_TURN_UDP_PORT`/`PARRO_TURN_TLS_PORT` 방화벽, `PARRO_PUBLIC_IP`가 실제 공인 IP인지 확인합니다. 443만 허용하는 네트워크는 비표준 TURN TLS 포트를 막을 수 있습니다(5.3절).

**Q. 포트 충돌로 컨테이너가 안 떠요.**
`.env`에서 `PARRO_WEB_PORT`, `PARRO_API_PORT`, `PARRO_LIVEKIT_PORT`, `PARRO_RTC_TCP_PORT`, `PARRO_RTC_UDP_PORT`를 바꿉니다. 같은 호스트에서 개발 스택과 운영 스택을 동시에 띄우면 RTC 포트가 충돌하므로 한쪽을 멈춥니다.

**Q. 관리자 비밀번호를 잊었어요.**
`cd backend && uv run python -m app.admin`으로 새 해시를 만들어 서버의 `PARRO_ADMIN_PASSWORD_HASH`를 교체(작은따옴표 유지)하고, 개발 스택은 `docker compose up -d --force-recreate backend`로 backend를 다시 만듭니다. 기존 관리자 세션은 무효가 됩니다. 볼륨 삭제(`down -v`)로 해결하려 하지 마십시오 — 행사 데이터가 사라집니다.

**Q. 연사가 초대 링크로 들어왔는데 통역 시작 버튼이 없어요.**
정상입니다. 초대는 제어권을 주지 않습니다. 주최자가 시작하거나, 연사가 마이크를 연결한 뒤 **발표자에게 제어 위임**을 누릅니다.
