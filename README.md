# Search Core

한국어 웹 검색을 제공하는 독립 검색 서비스입니다. SearXNG와 네이버 상세 링크 파서를 사용하며, 검색 브리지가 결과 중복 제거, 페이지별 재시도, 보조 엔진의 요청 예산과 쿨다운을 처리합니다. 기존 웹소설 검색에 쓰이던 공식 상세 링크 우선 처리와 결과 필터를 유지합니다.

## 실행

Python 3.11 이상과 Docker Compose v2가 필요합니다. 저장소 루트에서 다음 명령을 실행합니다.

```powershell
python tools/search_core.py env
docker compose up -d --build
curl.exe http://127.0.0.1:19333/readyz
```

`env`는 SearXNG 키를 담은 로컬 `.env`를 생성합니다. 브리지는 `127.0.0.1:19333`, SearXNG 웹 UI는 `127.0.0.1:19400`에서 접근할 수 있습니다. `/healthz`는 브리지 실행 상태를, `/readyz`는 검색 백엔드 준비 상태를 반환합니다. 종료할 때는 `docker compose down`을 실행합니다.

## 검색 API

`POST /mcp/search`에 `query`와 선택 필드 `num_results`, `purpose`를 보냅니다.

```powershell
$body = @{ query = 'SearXNG'; num_results = 5 } | ConvertTo-Json
Invoke-RestMethod -Method Post -Uri 'http://127.0.0.1:19333/mcp/search' -ContentType 'application/json; charset=utf-8' -Body $body
```

응답의 `results`는 검색 결과입니다. `degraded`는 엔진 오류나 응답 저하를, `partial`은 저하 상태에서 보존한 결과가 있음을 나타냅니다. `search_dispatches`에 페이지·시도별 수집기, 전송 엔진, 보류 사유와 오류가 기록됩니다. 결과가 비어 있을 때는 이 필드를 함께 확인합니다. 기본 검색엔진은 Bing과 Naver이며, `.env`의 `MCP_SEARCH_ENGINES`, `MCP_SEARCH_FALLBACK_ENGINES`, `MCP_SEARCH_OPTIONAL_ENGINES`에 쉼표로 구분한 엔진 이름을 설정할 수 있습니다.

## 선택 구성

- 브라우저 검색이 필요하면 `.env`에 `HEADLESS_SEARCH_ENABLED=1`을 추가하고 `docker compose --profile browser up -d --build`를 실행합니다.
- Cloudflare WARP 경유가 필요하면 `docker compose -f compose.yml -f compose.warp.yml up -d --build`로 실행합니다. 브리지는 `127.0.0.1:19334`, SearXNG는 `127.0.0.1:19401`을 사용합니다. Compose v2.24.4 이상과 특권 모드의 Linux 컨테이너가 필요합니다. WARP가 정상 연결된 뒤 SearXNG를 시작하며 이후 연결이 끊기면 검색을 차단하는 기능은 없습니다. 종료할 때는 같은 `-f` 옵션으로 `down`을 실행합니다.
- OpenSERP 0.8.19는 Google 수집기 비교용입니다. `docker compose -f docker/search-core/openserp.compose.yml up -d --build`로 `127.0.0.1:19490`에 띄울 수 있습니다. 브리지에서 시험하려면 `MCP_OPENSERP_GOOGLE_URL`에 컨테이너에서 접근 가능한 주소를 넣고 검색엔진 목록에 `google cse`를 추가합니다. 기준 브리지의 Google 설정은 그대로 두고 별도 실험에 사용합니다.
- SearXNG 버전과 컨테이너 상태는 `python tools/search_core.py status`로 확인합니다. `python tools/search_core.py canary --url http://127.0.0.1:19400 --limit 3`은 소량의 실제 질의를 보내며, `python tools/search_core.py upgrade --no-promote`는 현재 이미지와 후보를 비교합니다.

## 테스트

```powershell
python -m pip install -r requirements.txt
$env:PYTHONPATH = (Resolve-Path src).Path
python -B -m unittest discover -s tests
```

HTTP 계약 테스트는 모의 검색 결과를 사용합니다. 네이버 파서 테스트는 고정 SearXNG 이미지 안에서, WARP 구성 테스트는 Docker Compose가 있는 환경에서 실행합니다.

후속 작업과 파서 연결 조건은 [검색 코어 개발 계획](docs/development.md)에 있습니다. 네이버 엔진의 출처와 라이선스는 [외부 코드 출처](THIRD_PARTY_NOTICES.md)에서 확인할 수 있습니다.
