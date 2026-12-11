# 검색 아키텍처

Search Core는 검색어를 받아 결과의 제목, URL, 검색 요약을 반환합니다. 독립 브리지가 제공하는 검색 API는 `POST /mcp/search`입니다. 기존 웹소설 파서의 `/mcp/fetch` 호출은 본문 수집을 담당하는 별도 서비스로 연결해야 합니다. [원본 파서 연결 조건](development.md#원본-파서-연결)

## 구성도

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/search-architecture-dark.png">
  <img src="assets/search-architecture.png" alt="호출자가 검색 브리지를 거쳐 SearXNG의 Bing·네이버 검색을 사용한다. 브라우저는 Google과 네이버에, 별도 OpenSERP 실험은 Google에 연결한다.">
</picture>

[HTML 구성도](assets/search-architecture.html) · [기본 Compose 설정](../compose.yml)

그림은 기본 Compose의 요청과 선택 수집기 경로를 보여 줍니다. 화살표는 요청 방향입니다. WARP를 적용하면 [검색 백엔드의 네트워크 경로](#warp-네트워크)가 바뀝니다.

## 기본 검색 흐름

1. 호출자가 브리지에 `POST /mcp/search`로 검색어 `query`를 보냅니다. 결과 개수 `num_results`와 검색 용도 `purpose`는 생략할 수 있습니다.
2. 브리지는 SearXNG의 `GET /search`에 질의와 엔진 목록을 전달하고 JSON 응답을 받습니다. 기본 Compose의 언어는 `ko-KR`, 기본·폴백 엔진은 `bing,naver`입니다. SearXNG 이미지는 태그와 digest로 고정하며, 설정 파일과 네이버 엔진 패치를 읽기 전용으로 마운트합니다. 네이버 패치는 일반 검색 카드에서 제목에 연결된 URL을 먼저 선택합니다.
3. 브리지는 SearXNG에 일시 오류가 났거나 빈 결과가 재시도 조건에 해당할 때 첫 페이지부터 다시 요청합니다. 필터를 통과한 결과가 요청 수보다 적으면 다음 페이지도 조회할 수 있습니다. 기본 Compose에서는 시도당 최대 2페이지를 요청하고, 첫 페이지부터 다시 요청하는 재시도는 최대 1회입니다. 뒤 페이지에서 오류가 나면 앞서 받은 결과를 보존합니다.
4. 한글 질의에는 `purpose`를 참고해 관련성이 낮은 결과를 걸러냅니다. 브리지는 중복을 정리하고 요청한 개수만큼 반환합니다. `total`은 개수 제한을 적용하기 전, 필터와 중복 제거를 통과한 결과 수입니다.

검색 처리와 응답은 [브리지 서버](../src/llm_batch/mcp_bridge/server.py), SearXNG 설정과 URL 추출은 [설정 파일](../docker/search-core/searxng/settings.yml)과 [네이버 엔진](../docker/search-core/searxng/engines/naver.py)에서 확인할 수 있습니다.

### 선택 엔진의 요청 예산

브리지는 `MCP_SEARCH_OPTIONAL_ENGINES`에 지정한 엔진의 요청 예산과 쿨다운을 프로세스 메모리에서 관리합니다. 추가 페이지와 재시도를 포함해 전송할 때마다 엔진별 예산을 차감합니다. 예산을 다 썼거나 쿨다운 중이면 해당 엔진을 이번 전송에서 제외합니다. `MCP_SEARCH_OPTIONAL_BUCKET=0`이면 쿨다운만 적용합니다. 선택 엔진의 오류는 별도 필드에 기록하며 `degraded` 판정에는 반영하지 않습니다.

### 차단 게이트와 솔버 스택

`SOLVERKIT_SOLVER_ENABLED=1`(레거시 `BROWSER_SOLVER_ENABLED` 폴백)일 때만 동작한다(기본 off — 꺼져 있으면 위 재시도·차단 취급이 그대로다). 이식 키트 `src/llm_batch/solverkit/`(vulnforge 검색 브라우저 솔버 스택, 표준 라이브러리 전용 — 출처는 [외부 코드 출처](../THIRD_PARTY_NOTICES.md)) 위에서 `src/llm_batch/mcp_bridge/solver_gate.py`가 브리지 호스트 계약을 조립한다.

- **감지(엔진별 설정 가능)**: 키트 감지 규칙의 엔진 일반화. 구글 `/sorry/` 규칙은 프리셋으로 보존하고, bing·네이버 문구 마커는 브라우저 서비스 `GOOGLE_BLOCK_MARKERS` 계열에서 보수적 기본값을 물렸다. `MCP_SOLVER_BLOCK_SIGNALS`(JSON)로 엔진별 확장·교체한다. 관측 지점: SearXNG `unresponsive_engines`, 엔드포인트 HTTP 403·429, 빈 결과+스로틀 의심(소프트), 브라우저 폴백의 `blocked` 보고(`block_path=browser`).
- **게이트**: 엔진·엔드포인트 길별 상태(strikes·blocked·circuit — 키트 `LiveRouteState` 모양). 강신호는 지수 백오프 쿨다운(상한 클램프)을 열고, 연속 실패가 쌓이면 서킷을 열어 만료 후 프로브 1회를 허용한다(성공하면 닫힘, 실패하면 재오픈). 차단 중이면 해당 엔진·엔드포인트를 전송에서 빼고 `search_dispatches[].solver_dropped`에 남기며, 다 막히면 우회한다(가용성 우선). 결과를 낸 엔진은 카운터를 리셋한다.
- **영속화**: `MCP_SOLVER_GATE_STATE`(SQLite WAL)에 시계 변환(mono↔wall)된 상태를 저장해 재시작 후에도 쿨다운 잔여·서킷·스트라이크가 연속된다(만료 항목은 버리고 상한으로 클램프). 쓰기 실패는 경고 후 메모리 전용으로 강등되며 다음 주기에 재시도한다. 검색 종료 시 주기 flush, 프로세스 종료 시 최종 저장.
- **정규화·장부**: 차단 기록은 `normalized_block`/`block_path` 축으로 환원된다 — 같은 차단이 searxng·browser 경로에서 각각 관측돼도 공통 축으로 모이고(키트 매핑 표의 사본을 bing·naver 축으로 확장), 미확인 유형은 `other`로 둔다. `MCP_SOLVER_LEDGER_DIR`에 랩 규약 `attempts.jsonl`/`vlm_calls.jsonl`이 기록된다(게이트 판정은 `mode=solver_gate`, 체인 시도는 `mode=solver`, VLM 호출은 프로젝트 표준 필드).
- **VLM·체인(선택)**: 분류 프로바이더는 `SOLVERKIT_LLM_BASE_URL`/`SOLVERKIT_LLM_MODEL` 등으로 주입한다(레거시 `LLM_*` 폴백 — 키트 규약). 페이지 표면(`server.SOLVER_PAGE_FACTORY`)이 주입된 경우에만 차단 경로를 먼저 화면 신호로 확인한다 — 정상이면 낡은 신호로 보고 리셋하고, 챌린지 계열이면 해결 체인을 부른다. 예산 계약은 브리지가 요청 데드라인에서 주입하고, 헬스체크 게이트(VLM `/models` 프로브) 실패는 예산 미소진 PENDING 에스컬레이션으로 돌려준다. 기본 배포에는 페이지 표면이 없어 감지·게이트·기록·에스컬레이션 구조 단계만 돈다. 행동기(클릭·입력)는 액션 화이트리스트 `actor_*` 토큰 뒤에 있으며 기본 off다.
- **준비 상태 정합**: `/readyz`는 켜졌을 때만 `solver` 필드(길별 상태·저장소 강등·VLM 건강 마지막 값)를 노출하고 전체 `ok`/`degraded` 판정을 뒤집지 않는다 — 선택 엔진 오류 처리 원칙과 같은 계열이다(준비 상태의 브라우저 건강 신호 규율, 커밋 142b76e).

| 환경 변수 | 역할 | 기본값 |
| --- | --- | --- |
| `SOLVERKIT_SOLVER_ENABLED` | 마스터 스위치(레거시 `BROWSER_SOLVER_ENABLED` 폴백) | off |
| `SOLVERKIT_LLM_BASE_URL` · `SOLVERKIT_LLM_MODEL` · `SOLVERKIT_LLM_API_KEY` | VLM 분류 프로바이더(레거시 `LLM_*` 폴백) | 미설정(에스컬레이션) |
| `SOLVERKIT_VISION` | 비전 미지원 시 DOM 휴리스틱 저하 경로 | 1 |
| `SOLVERKIT_ACTIONS` | 액션 화이트리스트(`actor_*` 클릭 권한은 명시적 활성화) | 구조 5종 |
| `MCP_SOLVER_GATE_STATE` | 게이트 상태 SQLite 경로(재시작 복원) | 빈 값(메모리 전용) |
| `MCP_SOLVER_LEDGER_DIR` | 장부 디렉터리(JSONL) | 빈 값(기록 없음) |
| `MCP_SOLVER_BLOCK_SIGNALS` | 엔진별 차단 신호 확장(JSON) | 프리셋 |
| `MCP_SOLVER_COOLDOWN_SEC` · `MCP_SOLVER_COOLDOWN_MAX_SEC` | 쿨다운 밑변·상한(초) | 900 · 7200 |
| `MCP_SOLVER_STRIKE_THRESHOLD` | 소프트 스로틀 에스컬레이션 임계(강신호는 첫 신호부터 쿨다운) | 2 |
| `MCP_SOLVER_CIRCUIT_FAILS` | 서킷 오픈 연속 실패 수 | 3 |

롤백: `.env`의 `SOLVERKIT_SOLVER_ENABLED`를 비운다(완전 no-op — 기존 재시도·백오프·보조 엔진 예산 코드가 그대로다).

## 선택 수집기와 네트워크

### 브라우저 폴백

`browser` 프로필과 `HEADLESS_SEARCH_ENABLED=1`을 함께 사용합니다. 브리지는 한글 질의에서 결과가 적거나 공식 플랫폼 결과가 빠지는 등 폴백 조건을 충족할 때 `browser-search:8765/search`를 호출할 수 있습니다. 브라우저 서비스는 기본 순서인 Google(`cloak`), 네이버(`naver`) 중 먼저 유효한 결과를 얻은 경로의 결과를 반환합니다. [브라우저 서비스](../src/llm_batch/browser_search/server.py)

### OpenSERP 비교 경로

`MCP_OPENSERP_GOOGLE_URL`에는 브리지 컨테이너가 접근할 수 있는 OpenSERP의 HTTP(S) 기본 주소를 경로 없이 지정합니다. 두 Compose 프로젝트는 각각 네트워크를 만들고, OpenSERP의 `127.0.0.1:19490`은 호스트에서 쓰는 포트입니다. 두 컨테이너를 같은 네트워크에 연결했다면 브리지 설정에는 그 네트워크에서 접근하는 서비스 주소와 내부 포트 `7000`을 사용합니다.

브리지는 SearXNG 엔진 목록에서 `google`과 `google cse`를 제외합니다. SearXNG 검색을 마치면 OpenSERP의 `GET /google/search`를 호출하고 두 수집기의 결과를 번갈아 합칩니다. OpenSERP 요청에도 별도 예산과 시간 제한을 적용합니다. 이 구성을 켜면 브라우저 폴백을 건너뜁니다. OpenSERP는 비교용이며 준비 상태 검사 대상에서 제외됩니다. [OpenSERP 어댑터](../src/llm_batch/mcp_bridge/openserp.py) · [실험용 Compose](../docker/search-core/openserp.compose.yml)

### WARP 네트워크

`compose.warp.yml`을 적용하면 SearXNG와 선택형 브라우저가 WARP의 네트워크를 공유합니다. 브리지는 Compose 기본 네트워크에서 `http://warp:8080`과 `http://warp:8765/search`로 연결합니다. 호스트에 공개하는 포트는 브리지 `19334`, SearXNG `19401`입니다. 검색 백엔드는 WARP가 정상 연결된 뒤 시작합니다. 기동 이후 연결이 끊긴 상태에서도 브리지는 검색 요청을 보낼 수 있습니다. [WARP Compose 설정](../compose.warp.yml)

직접 HTTP 검색 폴백과 공개 SearXNG 인스턴스 탐색은 기본·WARP Compose에서 모두 꺼져 있습니다. WARP 구성에서는 OpenSERP도 꺼집니다.

## 상태 및 검색 실패 확인

| 경로 | 확인할 값 |
| --- | --- |
| `GET /healthz` | 브리지 프로세스가 응답하면 `status: ok`를 반환합니다. Compose 헬스체크도 이 경로를 사용합니다. |
| `GET /readyz`, `GET /healthz/deep` | SearXNG, 브라우저, 직접 검색 가운데 준비된 경로가 있으면 `status: ok`입니다. 세 경로가 모두 준비되지 않아도 HTTP 200을 반환하므로 본문에서 `status: degraded`를 확인합니다. |
| `POST /mcp/search` | 빈 검색어에는 HTTP 400을 반환합니다. 기본 Compose에서 업스트림 실패는 응답 본문의 진단 필드로 확인합니다. `MCP_SEARCH_SOFT_FAIL=0`이면 브리지가 첫 페이지를 수집하는 중 처리한 예외에 HTTP 502를 반환할 수 있습니다. |

`/readyz`는 SearXNG의 헬스 응답이 HTTP 200인지를 확인합니다. 브라우저는 HTTP 200과 JSON 본문의 `status: ok`를 모두 요구합니다. 직접 검색의 준비 상태는 별도 설정으로 판정합니다.

| 검색 응답 필드 | 해석 |
| --- | --- |
| `degraded`, `partial` | 최종 SearXNG 수집 상태에 필수 엔진 오류(`unresponsive_engines`)나 수집 오류가 남으면 `degraded`가 참입니다. 이때 반환할 결과가 한 건 이상 있으면 `partial`도 참입니다. |
| `search_dispatches` | SearXNG와 OpenSERP 요청별 수집기, 페이지·시도, 전송한 엔진과 보류·오류 정보를 담습니다. |
| `optional_unresponsive_engines`, `optional_engines_skipped` | 선택 엔진에서 발생한 오류와 예산·쿨다운 등으로 전송하지 않은 사유를 확인합니다. |
| `lang_filter_reasons`, `headless_reason`, `headless_error` | 한글 질의 필터가 결과를 제외한 이유와 브라우저 폴백의 조건·오류를 확인합니다. |

## 코드 위치

| 경로 | 역할 |
| --- | --- |
| [`src/llm_batch/mcp_bridge/`](../src/llm_batch/mcp_bridge) | 검색 API, SearXNG 요청, 검색 결과 필터, OpenSERP 어댑터 |
| [`src/llm_batch/browser_search/`](../src/llm_batch/browser_search) | 브라우저 검색과 결과 파싱 |
| [`docker/search-core/`](../docker/search-core), [`docker/warp/`](../docker/warp) | SearXNG 설정과 네이버 패치, OpenSERP 실험, WARP 이미지 |
| [`tools/search_core.py`](../tools/search_core.py), [`tests/`](../tests) | 실행 설정과 이미지 점검 도구, API·파서·Compose 테스트 |
