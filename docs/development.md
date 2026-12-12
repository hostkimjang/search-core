# 검색 코어 개발 계획

현재 구현과 검색 경로는 [검색 아키텍처](architecture.md), 기본 실행 방법은 [README](../README.md)에서 확인할 수 있다.

## 완료 조건

- [x] 검색 브리지와 OpenSERP 어댑터를 원본 파서 없이 불러올 수 있게 분리한다.
- [x] 고정 SearXNG 이미지, 설정, 네이버 상세 URL 패치를 독립 Compose에서 사용한다.
- [x] 브라우저가 차단 상태를 보고하면 준비 경로에서 제외하고, 다른 검색 경로가 준비됐을 때 전체 상태가 유지되는지 검증한다.
- [x] 솔버 스택(차단 감지·게이트 영속화·정규화·장부)을 브리지 재시도·차단 취급 계층에 접목하고 기본 off 불변을 검증한다.
- [x] [Google 검색 구현과 공용 키트](google-core-impl.md)의 모듈을 별도 패키지로 빌드하고 설치한 뒤 독립 테스트를 실행한다.
- [ ] 실제 업스트림을 대상으로 SearXNG와 OpenSERP의 동일 질의 결과를 비교한다. 현재 OpenSERP는 파일럿으로 둔다.
- [ ] 원본 파서에서 검색 주소와 본문 수집 주소를 분리하고, 실제 입력으로 검색 완료 판정과 결과를 대조한다.

## 검색 품질과 실패 복구

준비 상태 수정 다음에는 호스트에서 `SEARCHXNG_URLS`만 지정했을 때도 원하는 SearXNG 주소가 선택되도록 검색·준비 상태·`site:` 폴백의 설정을 점검한다. 이어 OpenSERP API의 504와 브리지 읽기 타임아웃을 따로 기록하고, OpenSERP 결과를 받았어도 요청 건수 제한으로 최종 응답에서 빠진 상황을 식별한다.

1. OpenSERP에서 유효한 Google 결과를 받을 수 있을 때 같은 네트워크의 SearXNG `google cse`와 상위 10개 고유 URL을 비교한다. 공식 상세 적중, 제한 응답, 결과 수, 요청 수와 지연을 질의별로 기록한다.
2. 네이버 검색에서 지식 패널과 정상 0건을 보여 주는 최소 HTML 예시를 확보한다. 제목과 상세 URL을 갖춘 패널, 명시적 0건, 파서가 인식하지 못한 응답을 각각 검증한다.
3. 현재 프로세스별 엔진 예산을 여러 브리지에서 공유할 수 있게 한다. 같은 업스트림 엔진을 쓰는 어댑터의 전송을 같은 예산에 합산하고, 제한된 엔진이 다른 엔진의 완료를 막지 않는지 검증한다.
4. 재시작 후 검색 결과를 복구해야 할 때 영속 큐를 추가한다. 질의·엔진·페이지·언어·어댑터 범위를 키로 사용하고, 성공한 작업의 결과와 완료 상태를 함께 기록한다.

## 원본 파서 연결

원본 파서는 같은 브리지 주소로 `/mcp/search`와 `/mcp/fetch`를 호출한다. 독립 검색 브리지를 연결하려면 원본 파서가 두 주소를 각각 설정할 수 있어야 한다. 전환 시에는 같은 입력에서 검색 결과, 필수 엔진 실패와 부분 결과, 본문 수집 경로를 함께 확인한다.

## 독립 실행 검증

2026-12-13에 Python 3.11과 3.12에서 각각 `python -B -m pytest -q`로 232개 테스트가 통과했다. 브리지와 기존 서비스 테스트 118개, [공용 키트 테스트](../tests/solverkit) 114개다. 호스트에서 건너뛴 네이버 파서 테스트 3개는 아래의 고정 이미지에서 모두 통과했다. 실제 모델이나 브라우저를 사용하는 선택 테스트 2개는 제외했다.

Python 3.12에서는 소스 배포본으로 wheel을 빌드한 뒤 새 가상 환경에 설치했다. 설치한 패키지로 키트 테스트 114개와 웹소설 파서의 브라우저 브리지 테스트 19개가 모두 통과했다. [배치 예제](../examples/batch_worker.py)에 같은 작업을 두 번 입력했을 때 모의 서버는 요청을 한 번만 받았다.

2026-12-11에 솔버 스택 접목(차단 게이트)을 추가했다. 감지 규칙은 저장소 엔진(bing·네이버)에 맞게 일반화했고 구글 /sorry/ 규칙은 프리셋으로 보존했으며, 차단 신호는 엔진별 설정 가능하게 열었다. 기본 off이며 기본 off 불변은 모의 HTTP 통합 시험으로 고정했다. 호스트 테스트는 121개 중 118개가 통과했다(SearXNG 이미지가 필요한 네이버 파서 테스트 3개는 이 실행에서 건너뜀). [게이트 단위 시험](../tests/test_solver_gate.py) · [접목 통합 시험](../tests/test_bridge_solver_graft.py)

2026-11-25에 별도 Compose 프로젝트로 기본 구성을 빌드하고 기동했다. 브리지 `19333/readyz`에서 `status: ok`, `searxng: true`를 확인했다. SearXNG `19400/healthz`는 HTTP 200, 브리지에 빈 검색어를 보낸 요청은 HTTP 400을 반환했다. 호스트 테스트 70개와 고정 이미지의 네이버 파서 테스트 3개가 통과했다. 브라우저·WARP·OpenSERP는 Compose 설정을 검사했다.

2026-11-24에 `/readyz`와 `/healthz/deep`의 브라우저 준비 상태 판정을 수정했다. 브라우저 상태 응답이 HTTP 200이고 JSON 객체의 `status`가 `ok`일 때만 `headless_search=true`로 표시한다. `blocked`, 알 수 없거나 누락된 상태, 잘못된 JSON, 통신 실패는 준비 상태에서 제외한다. SearXNG 또는 설정으로 허용한 직접 검색 경로가 준비되면 전체 상태는 `ok`다. 모든 경로가 준비되지 않았을 때 두 API는 기존과 같이 HTTP 200과 본문의 `status: degraded`를 반환한다.

수정 전에 두 API에서 차단·비정상 응답을 준비 완료로 처리하는 문제를 재현했다. 수정 후 `python -B -m unittest discover -s tests`에서 73개 중 70개가 통과했다. SearXNG 이미지가 필요한 네이버 파서 테스트 3개는 이 실행에서 건너뛰었다. 준비 상태 회귀는 모의 HTTP 응답으로 검증했다. [API 회귀 테스트](../tests/test_bridge_http_api.py)

2026-11-23에 모의 HTTP 검색·CLI·Compose 구성 테스트 68개와 SearXNG 고정 이미지의 네이버 파서 테스트 3개가 통과했다. 브리지와 SearXNG를 별도 Compose 프로젝트에서 실행해 브리지 `19333/healthz`와 `19333/readyz`, SearXNG `19400/healthz`의 HTTP 200과 `readyz`의 SearXNG 연결 상태를 확인했다. 호스트 포트 리스너 PID는 둘 다 `3904`였고 Docker VM의 SearXNG PID는 `66968`, 브리지 PID는 `67203`이었다. 실행 로그와 정리 결과는 로컬 `out/search-core-verify-472672ab/PROCESS.json`에 있다.

WARP, 브라우저, OpenSERP는 Compose 설정을 확인했다. 이 구성들의 기동과 실제 업스트림 검색은 독립 저장소에서 아직 검증하지 않았다.

## 네이버 파서 테스트

저장소 루트에서 `python tools/search_core.py env`로 `.env`를 준비한 뒤 PowerShell에서 실행한다. Compose가 선택한 SearXNG 이미지에 저장소의 네이버 엔진과 테스트 파일을 읽기 전용으로 마운트한다. 테스트는 고정 이미지의 Python 환경에서 HTML 예시를 파싱하며, 네트워크 없이 실행한다.

```powershell
$image = docker compose config --images searchxng
$patch = (Resolve-Path docker/search-core/searxng/engines/naver.py).Path
$test = (Resolve-Path tests/test_searxng_naver_parser.py).Path
docker run --rm --network none --env PYTHONPATH=/usr/local/searxng `
  --env PYTHONPYCACHEPREFIX=/tmp/searxng-pycache `
  --entrypoint /usr/local/searxng/.venv/bin/python `
  --mount "type=bind,source=$patch,target=/usr/local/searxng/searx/engines/naver.py,readonly" `
  --mount "type=bind,source=$test,target=/tmp/test_searxng_naver_parser.py,readonly" `
  $image -B /tmp/test_searxng_naver_parser.py -v
```
