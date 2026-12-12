# Google 검색 구현과 공용 키트

2026년 12월 11일에 진행한 Google 검색 작업 네 단계에서 공용 코드로 옮긴 부분을 정리했습니다. [solver-kit](../src/llm_batch/solverkit/README.md)은 Search Core와 웹소설 파서가 공유할 수 있는 단위입니다. 원본 서비스의 실행 환경, 요청 기록과 브라우저 세션은 포함하지 않습니다.

| 원본 작업 | Search Core에 반영된 부분 | 회귀 테스트 |
| --- | --- | --- |
| `google-core-impl` | [차단 감지](../src/llm_batch/solverkit/detect.py), [분류](../src/llm_batch/solverkit/classify.py), [처리 흐름](../src/llm_batch/solverkit/chain.py), [경로 상태 저장](../src/llm_batch/solverkit/persist.py) | [처리 결과](../tests/solverkit/test_chain.py), [재시작 복구](../tests/solverkit/test_persist.py) |
| `google-core-impl2` | [브라우저 동작](../src/llm_batch/solverkit/actions.py), [프로필](../src/llm_batch/solverkit/profiles.py), [세션 인덱스](../src/llm_batch/solverkit/persist.py) | [프로필](../tests/solverkit/test_profiles.py), [기본 권한과 시간 제한](../tests/solverkit/test_policy.py) |
| `google-core-impl3` | [화면 변경 판정](../src/llm_batch/solverkit/tiles.py), [이미지 처리](../src/llm_batch/solverkit/pixels.py), 브라우저 응답 판정 | [화면 변경](../tests/solverkit/test_tiles.py), [이미지 처리](../tests/solverkit/test_pixels.py) |
| `google-core-harden` | [차단 유형 표준화](../src/llm_batch/solverkit/normalize.py), [모델 연결 확인](../src/llm_batch/solverkit/policy.py), [브리지 게이트](../src/llm_batch/mcp_bridge/solver_gate.py) | [정규화](../tests/solverkit/test_normalize.py), [게이트](../tests/test_solver_gate.py), [검색 API](../tests/test_bridge_solver_graft.py) |

## 브리지에서 사용하는 범위

기본 설정에서는 기존 검색 경로와 응답 형식이 유지됩니다. 게이트를 켜면 브리지는 SearXNG와 브라우저가 보고한 차단 상태를 엔진과 엔드포인트별로 기록합니다. `/readyz`의 `solver` 필드는 진단용이며 전체 준비 상태를 바꾸지 않습니다. [검색 아키텍처](architecture.md#차단-게이트와-솔버-스택)에서 상태 저장과 설정을 확인할 수 있습니다.

기본 Compose의 브리지는 브라우저 페이지 객체를 받지 않습니다. 따라서 게이트를 켜도 실제 페이지에서 분류와 동작을 수행하는 단계는 실행되지 않습니다. 세션 인덱스의 저장과 조회를 제공하며, 다른 프로세스에서 해당 세션을 다시 여는 일은 호스트가 담당합니다.

## 웹소설 파서와 함께 쓸 때

원본 파서가 자체 `src/solverkit` 사본을 사용하면 Search Core를 갱신해도 그 사본은 그대로입니다. 파서의 브라우저 연동과 Search Core의 검색 브리지는 각각 별도로 동작합니다. 공용 패키지의 설치 방법과 배치 예제는 [키트 안내](../src/llm_batch/solverkit/README.md)에 있습니다.

파서에서 독립 검색 서비스를 호출할 때는 [검색과 본문 수집 주소](development.md#원본-파서-연결)를 구분해야 합니다. 검색은 `POST /mcp/search`를 사용하고, 본문 수집은 기존 파서의 `/mcp/fetch` 경로를 유지합니다.
