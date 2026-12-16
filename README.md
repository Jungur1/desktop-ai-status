# AI 작업 실시간 현황 (Desktop AI Status)

로컬 PC에서 동작하는 AI 요청함 감시자(`agy`, `claude-code`, `codex`, `qwen` 등)의 로그와 대기열을 **읽기 전용**으로 관찰해, 현재 작업·진행 단계·예상 소요 시간·완료/실패 이력을 한눈에 보여 주는 Windows 데스크톱 현황판입니다.

## 읽기 전용 구조

- 감시자 스크립트, 작업 스케줄러, 큐 설정, 요청함 파일 원본은 일절 수정하지 않습니다.
- 감시자 로그(`runs.log`, `watcher-*.log`, `runs/*-out.txt`)와 요청함 메타데이터만 증분·캐시 방식으로 읽습니다.
- GitHub 업데이트 확인 역시 공개 Releases API만 조회하며, 로컬 로그나 요청함 내용을 외부로 전송하지 않습니다. claude-code 한도 조회는 Anthropic 사용량 API에 로그인 토큰만 보냅니다.

## 요청 상태와 실행 로그

- 로그가 확인필요로 끝난 뒤 요청 파일을 실패로 변경하면 큐 배지와 이력에 실패를 표시합니다.
- 종료 로그가 늦어지는 동안 같은 요청 파일에 완료가 기록되면 진행 목록에서 완료 이력으로 옮깁니다. 재실행보다 앞선 분의 완료 기록은 무시합니다. 종료 로그가 도착하면 감시자가 기록한 실행 시간을 표시합니다.
- [Qwen 숨김 실행 예제](https://github.com/Jungur1/desktop-ai-status/tree/v1.6.9/extras/qwen)는 별도 감시자용입니다. 현황판 업데이트는 감시자를 변경하지 않습니다.

## 화면 크기에 따른 큐 표시

각 열은 높이에 맞춰 전체 카드, 요청명 포함 요약, 상태 요약 순으로 표시합니다. 요약을 클릭하면 실시간 상세 카드와 재개 버튼이 열립니다. 구분선을 위로 올려 공간이 더 좁아지면 큐 선택 메뉴를 사용하세요. 이력과 상세 로그는 마우스 휠이나 포커스 후 Page Up / Page Down으로 탐색합니다.

## 주요 기능

- **4열 엔진 보드 & 다중 큐 구분**: `agy (Q1~Q3)`, `claude-code (Q1~Q3)`, `codex (Q1~Q3)`, `qwen (로컬)` 큐 상태를 실시간 표시합니다.
- **Codex 열**: 전용 감시자(`~/inbox-watcher-codex`, Q1~Q3)의 로그(`logs/qN/runs.log`)를 큐별로 읽고, 로그에 없는 요청함 담당 기록(`담당: codex*` — Codex 앱에서 직접 처리한 건 등)과 Codex 세션 기록(`~/.codex/sessions`)도 해당 큐(요청은 담당 `codex-qN`, 세션은 작업 경로 `workspaceRoot/qN` 기준, 미확인 시 Q1) 카드에 붙여 보여 줍니다. `to: codex` 대기 건은 `큐:` 값(없으면 Q1)으로 나눠 대기열에 표시합니다.
- **엔진별 사용량 줄**: 각 열 머리글 아래에 사용량을 표시합니다.
  - Codex: 세션 기록의 `rate_limits`에서 5시간·주간 한도 사용률(%)과 초기화 시각, 오늘 토큰·세션 수 (80% 이상 주황, 한도 도달 빨강)
  - agy·claude-code: Codex와 같은 형식(`한도 5시간 N% · 주간 M%`, `초기화 …`, 80% 이상 주황·한도 도달 빨강)으로 표시합니다. 5분마다 백그라운드에서 agy는 `agy usage`의 Gemini 5시간·주간 잔여율을, claude-code는 Claude Code 로그인 정보(`~/.claude/.credentials.json`, 읽기만 함)로 `/usage`와 같은 Anthropic 사용량 API를 조회합니다. 조회 실패 시 1분 뒤부터 두 배씩(최대 15분, 429면 Retry-After 이상) 기다려 재시도하고, 마지막 성공값을 `data/limit_cache.json`에 남겨 업데이트·재시작 직후에도 바로 표시합니다. 그 값이 10분 넘게 묵으면 초기화 줄 끝에 `N분 전 조회`를 붙이고, 성공값이 아예 없으면 `한도 조회 실패: <이유>`를 보여 주며 아래 대체 경로를 씁니다.
  - 대체 경로(qwen 포함): 감시자 루트의 `rate_limits.json`(예 `{"primary":{"used_percent":42,"window_minutes":300,"resets_at":1800000000}}`, secondary 동일)이 있으면 같은 형식으로 표시하고, 없으면 한도 정보 없음. 아래에는 오늘 처리 건수·작업 시간·완료/확인/실패, 최근 5시간 안 한도 도달 메시지
- **예상 처리 시간·작업 시간 표시**: 완료 이력 평균을 바탕으로 진행 중 작업의 남은 시간과 대기열 순번별 예상 시작·완료 시각을 계산합니다.
- **Codex 이어받기** — 큐 카드 또는 작업 이력에서 이어받기를 누르면 해당 실행의 세션 ID로 `codex resume`을 엽니다. 진행 중에는 충돌 경고를 확인하세요. ID가 없는 기록은 비활성화됩니다.
- **세션 이어받기**: 작업 항목에서 바로 새 터미널을 열어 해당 CLI 세션을 이어받을 수 있습니다(UUID 검증 및 환경변수 기반 안전 전달).
- **저부하 최적화**:
  - 백그라운드 비동기 스캔으로 UI 스레드 블로킹 제거
  - 파일 수정 시각·크기·바이트 오프셋 기반 증분 파싱 및 단일 `os.scandir` 요청함 캐싱
  - 2초 고정 폴링 및 창 최소화 시 자동 일시정지
  - 바뀐 카드·테이블 행만 갱신하는 diff 렌더링 및 이력 표시량 상한(`historyLimit`, 기본 200건)
- **앱 내 안전 업데이트**:
  - GitHub Releases 최신 버전 확인 및 앱 내 다운로드·적용
  - SHA-256 무결성 검증(미일치·누락 시 실행 차단) 및 Zip-Slip 경로 검증
  - `config.json`·`data/` 사용자 설정·창 상태 보존 교체, 자동 숨김 재시작, 실패 시 이전 버전 자동 롤백

## 설치 및 실행

- 요구 사항: Windows 10/11, Python 3.11+ (표준 라이브러리 `tkinter`만 사용, 추가 패키지 불필요)
- 권장 설치 경로: `%LOCALAPPDATA%\Programs\DesktopAIStatus`

1. [GitHub Releases](https://github.com/Jungur1/desktop-ai-status/releases)에서 최신 `desktop-ai-status-vX.Y.Z.zip`과 `SHA256SUMS.txt`를 내려받습니다.
2. SHA-256 해시를 확인한 뒤 `%LOCALAPPDATA%\Programs\DesktopAIStatus`에 압축을 풉니다.
3. 필요하면 `config.example.json`을 `config.json`으로 복사해 `inboxDir`과 감시자 경로를 지정합니다(지정하지 않으면 기본 감시자 `config.json`에서 자동 탐색합니다).
4. 아래 명령 또는 바탕화면 바로가기로 실행합니다.

```powershell
pythonw.exe "%LOCALAPPDATA%\Programs\DesktopAIStatus\viewer.pyw"
```

CLI 동작 점검(GUI 창 없이 파싱 상태만 확인):

```powershell
python.exe "%LOCALAPPDATA%\Programs\DesktopAIStatus\viewer.pyw" --check
```

## 앱 내 업데이트

1. 앱 상단 우측의 **업데이트 확인** 버튼을 누르거나, 시작 시 하루 1회 자동 확인 결과를 기다립니다.
2. 새 버전 배너가 표시되면 **지금 업데이트**를 누릅니다.
3. 앱이 자동으로 `.zip`을 내려받아 SHA-256을 검증한 뒤 `config.json`과 `data/`를 보존하며 교체하고 재시작합니다.
4. 교체 도중 오류가 발생하면 백업본으로 자동 복구되며, 다음 실행 시 상단 배너에 결과가 표시됩니다.
## 업데이트 확인 인증

Windows 기본 설치 경로(%ProgramFiles%\GitHub CLI\gh.exe)의 GitHub CLI가 github.com에 로그인되어 있으면 인증된 API로 최신 릴리스를 조회합니다. gh auth status에서 keyring 저장을 확인하세요. 앱 설정이나 배포 파일에 토큰을 넣지 마세요. CLI가 없거나 조회에 실패하면 공개 API를 사용합니다.

시작 시 성공한 당일 결과를 재사용하며 수동 확인은 매번 새로 조회합니다. API 오류 시 공개 릴리스의 최신 태그를 확인하고 설치 전에 SHA256SUMS.txt로 ZIP을 검증합니다.

