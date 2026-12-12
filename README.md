# Search Core

Search Core는 한국어 웹 검색 결과를 JSON으로 반환하는 검색 서비스입니다. 기본 구성에서는 SearXNG가 Bing과 네이버에서 결과를 모으고, 검색 브리지가 페이지 요청과 재시도를 관리한 뒤 필터링과 중복 제거를 거쳐 결과를 반환합니다. 네이버 검색 카드에서는 작품 상세 페이지처럼 제목에 연결된 URL을 우선합니다.

## 검색 흐름

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/search-architecture-dark.png">
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/search-architecture.png">
  <img src="docs/assets/search-architecture.png" alt="기본 요청은 호출자에서 검색 브리지와 SearXNG를 거쳐 Bing과 네이버로 향합니다. 브라우저 폴백은 Google과 네이버를 사용하며, 별도 OpenSERP 실험은 Google에 연결합니다.">
</picture>

[검색 아키텍처](docs/architecture.md)에서 재시도, 선택 수집기, 응답 진단 필드를 확인할 수 있습니다. 원본 웹소설 파서에 연결하려면 [연결 조건](docs/development.md#원본-파서-연결)을 참고하세요.

## 로컬 실행

Python 3.11 이상과 Docker Compose v2가 필요합니다. 아래 명령은 저장소 루트에서 PowerShell로 실행합니다.

```powershell
python tools/search_core.py env
docker compose up -d --build
Invoke-RestMethod -Uri 'http://127.0.0.1:19333/readyz'
```

`env`는 루트의 `.env`에 `SEARXNG_SECRET` 값이 없을 때만 채웁니다. `/readyz` 응답에서 `status`가 `ok`이고 `searxng`가 `true`이면 기본 검색 경로가 준비됐습니다. HTTP 200에서도 본문은 `degraded`일 수 있습니다. 기동 직후라면 잠시 뒤 다시 조회하세요. 계속 `degraded`이면 `docker compose logs searchxng mcp-bridge`로 로그를 확인합니다.

브리지 주소는 `http://127.0.0.1:19333`이고 SearXNG 웹 UI는 `http://127.0.0.1:19400`입니다. 종료할 때는 `docker compose down`을 실행합니다.

## 검색 API 호출

`POST /mcp/search`에 `query`를 JSON으로 보냅니다. `num_results`를 생략하면 최대 10개를 반환하며, 결과 필터가 용도를 참고하도록 `purpose`를 함께 보낼 수 있습니다.

```powershell
$body = @{ query = '웹소설'; num_results = 5 } | ConvertTo-Json
$search = Invoke-RestMethod -Method Post -Uri 'http://127.0.0.1:19333/mcp/search' -ContentType 'application/json; charset=utf-8' -Body $body
$search.results | Select-Object title, url, engine
```

결과가 적거나 비어 있으면 `degraded`, `partial`, `search_dispatches`를 함께 확인합니다. 기본 Compose에서는 Bing과 네이버를 사용합니다. 엔진을 바꾸려면 `.env`의 `MCP_SEARCH_ENGINES`와 `MCP_SEARCH_FALLBACK_ENGINES`에 이름을 쉼표로 구분해 적습니다. 예산과 쿨다운을 따로 적용할 엔진은 `MCP_SEARCH_OPTIONAL_ENGINES`에 지정합니다.

## 선택 구성

### 브라우저 폴백

`.env`에 `HEADLESS_SEARCH_ENABLED=1`을 추가하고 브라우저 프로필로 실행합니다. 브리지와 SearXNG의 호스트 포트는 기본 구성과 같습니다.

```powershell
docker compose --profile browser up -d --build
# 종료
docker compose --profile browser down
```

### Cloudflare WARP

Compose v2.24.4 이상과 특권 모드로 실행할 수 있는 Linux 컨테이너 환경이 필요합니다. 브리지는 `127.0.0.1:19334`, SearXNG는 `127.0.0.1:19401`에서 접근합니다.

```powershell
docker compose -f compose.yml -f compose.warp.yml up -d --build
# 종료
docker compose -f compose.yml -f compose.warp.yml down
```

WARP에서 브라우저도 사용하려면 `.env`에 `HEADLESS_SEARCH_ENABLED=1`을 넣고 두 명령에 모두 `--profile browser`를 추가합니다. WARP 헬스체크는 시작 순서를 제어합니다. 기동 이후 연결이 끊긴 상태에서도 브리지는 검색 요청을 보낼 수 있습니다.

### OpenSERP 비교 실험

OpenSERP 0.8.19는 Google 결과를 비교하는 별도 Compose 프로젝트입니다. 호스트에서는 기본 포트 `19490`으로 접근합니다.

```powershell
docker compose -f docker/search-core/openserp.compose.yml up -d --build
# 종료
docker compose -f docker/search-core/openserp.compose.yml down
```

실험용 브리지의 `MCP_OPENSERP_GOOGLE_URL`에 그 컨테이너에서 접근할 수 있는 OpenSERP 기본 URL을 지정하면 어댑터가 활성화됩니다. SearXNG의 `google cse`와 비교하려면 OpenSERP URL을 비운 별도 검색 구성에서 `google cse`를 호출합니다. [OpenSERP 동작과 제약](docs/architecture.md#openserp-비교-경로)

### 검색 차단 감지와 solver-kit

브리지는 기본적으로 기존 검색 경로를 사용합니다. `.env`에 `SOLVERKIT_SOLVER_ENABLED=1`을 추가하면 SearXNG의 엔진 정지, HTTP 403·429, 브라우저의 차단 보고를 경로별로 기록합니다. 다음 요청에서는 차단된 경로를 잠시 제외합니다. 모든 후보가 제외되면 기존 후보 목록을 유지합니다.

다른 프로젝트에서 패키지를 사용하려면 [solver-kit 설치와 배치 예제](src/llm_batch/solverkit/README.md)를 참고하세요. [Google 검색 구현 이력](docs/google-core-impl.md)에서 단계별 코드와 테스트, 웹소설 파서와 공유하는 범위를 확인할 수 있습니다.

```dotenv
# 상태와 기록 경로를 생략하면 메모리에서만 동작합니다.
SOLVERKIT_SOLVER_ENABLED=1
MCP_SOLVER_GATE_STATE=out/solver/gate-state.sqlite  # 재시작 후 차단 상태 복원(SQLite)
MCP_SOLVER_LEDGER_DIR=out/solver/ledger              # 차단 기록(JSONL)
```

`out/`는 로컬 경로 예시입니다. 컨테이너에서는 볼륨에 마운트한 경로(예: `/app/out/solver/...`)를 지정하세요. `/readyz`는 솔버가 켜졌을 때만 `solver` 필드를 노출하고 전체 `status` 판정은 건드리지 않습니다.

기본 Compose에서는 브라우저 페이지가 브리지에 전달되지 않으므로 게이트를 켜도 화면 분류나 자동 조작은 실행되지 않습니다. 게이트를 끄려면 `SOLVERKIT_SOLVER_ENABLED=0`으로 설정한 뒤 브리지를 다시 시작하세요.

동작 원리와 설정표는 [검색 아키텍처](docs/architecture.md#차단-게이트와-솔버-스택)에 있습니다.

## 테스트와 운영 도구

호스트 테스트 명령은 저장소 루트에서 실행합니다.

```powershell
python -m pip install -r requirements.txt
$env:PYTHONPATH = (Resolve-Path src).Path
python -B -m unittest discover -s tests
```

검색 API 테스트는 모의 응답을 사용하며 WARP 테스트는 Compose 설정을 렌더링해 검사합니다. 네이버 파서 테스트 3개는 SearXNG 런타임이 없는 환경에서 건너뜁니다. [고정 이미지에서 네이버 파서 테스트 실행](docs/development.md#네이버-파서-테스트)

위 명령은 게이트 단위 테스트와 브리지 통합 테스트를 포함합니다. 공용 키트까지 함께 검사하려면 `python -m pip install "pytest>=8"`을 실행한 뒤 `python -m pytest -q`를 사용하세요. 모델 서버와 브라우저가 필요한 선택 테스트는 기본 실행에서 제외합니다.

| 명령 | 확인 범위 |
| --- | --- |
| `python tools/search_core.py status` | 기본 Compose의 SearXNG 컨테이너, 고정 이미지, Docker Hub 태그를 조회합니다. |
| `python tools/search_core.py canary --url http://127.0.0.1:19400 --limit 3` | SearXNG에 질의를 직접 보내 실제 검색엔진별 결과를 확인합니다. |
| `python tools/search_core.py upgrade --no-promote` | 실행 중인 기본 Compose의 SearXNG와 별도 후보 컨테이너를 실제 질의로 비교합니다. 고정 이미지는 그대로 두고 `out/search_core_upgrades/`에 보고서를 저장합니다. |

후속 작업과 검증 기록은 [개발 계획](docs/development.md), 네이버 엔진의 출처와 라이선스는 [외부 코드 출처](THIRD_PARTY_NOTICES.md)에 있습니다.
