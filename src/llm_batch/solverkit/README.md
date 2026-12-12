# solver-kit

검색 서비스와 배치 작업에서 차단 신호를 분류하고, 재시도 상태와 모델 호출 기록을 관리하는 Python 패키지입니다. Search Core는 이 디렉터리를 `llm_batch.solverkit`으로 불러옵니다. 다른 프로젝트에서는 같은 소스를 `solverkit`으로 설치할 수 있습니다.

## 다른 프로젝트에서 사용하기

Python 3.12 이상에서 Search Core 저장소 루트를 기준으로 실행합니다. 기본 설치에는 표준 라이브러리만 필요합니다.

```powershell
python -m pip install ./src/llm_batch/solverkit
python -c "from solverkit import SolverSettings; print(SolverSettings.from_env().enabled)"
```

런타임 설정이 없으면 위 명령은 `False`를 출력합니다. 호스트에 이미 `src/solverkit` 사본이 있다면 어떤 버전을 불러오는지 `python -c "import solverkit; print(solverkit.__file__)"`로 먼저 확인하세요. 같은 프로세스에서는 하나의 패키지 경로를 사용하세요.

## 구성 요소

| 역할 | 모듈 |
| --- | --- |
| 페이지 상태와 차단 유형 판정 | `host`, `detect`, `normalize` |
| 모델 설정, 연결 확인, 응답 분류 | `envutil`, `classify` |
| 시간 제한, 재시도, 보류 판정 | `policy`, `chain` |
| 선택적 브라우저 연동 | `adapters.playwright_page`, `profiles`, `motion`, `actions`, `pixels`, `tiles` |
| 경로 상태 저장, JSONL 기록, 배치 작업 | `persist`, `ledger`, `queue` |

패키지를 설치해도 검색 서비스나 브라우저는 시작되지 않습니다. 브리지의 차단 게이트는 기본적으로 꺼져 있으며, 페이지 객체를 제공하지 않으면 브라우저 동작을 실행하지 않습니다.

## 배치 예제

저장소의 `examples/batch_worker.py`는 각 줄에 고유한 `id`와 `messages`가 있는 UTF-8 JSONL 파일을 읽습니다. 다음은 한 줄짜리 입력입니다.

```json
{"id":"book-001","messages":[{"role":"user","content":"다음 제목의 앞뒤 공백을 지워 주세요.  봄날  "}],"purpose":"title"}
```

실행 환경에 `SOLVERKIT_LLM_BASE_URL`과 `SOLVERKIT_LLM_MODEL`을 설정하세요. 인증이 필요하면 `SOLVERKIT_LLM_API_KEY`를 사용합니다. 키트 설정이 비어 있으면 각각 `LLM_BASE_URL`, `LLM_MODEL`, `LLM_API_KEY`를 확인합니다.

```powershell
python examples/batch_worker.py jobs.jsonl out/records out/state.json
```

이 예제는 설정한 모델 서버로 입력을 전송합니다. 호출 기록은 `out/records`에, 성공한 ID는 `out/state.json`에 저장합니다. 다시 실행하면 완료한 ID는 건너뜁니다. 원문 응답이 필요한 호출자는 `BatchRunner.run_offline()`이 반환하는 각 결과의 `content`를 저장하세요.

## 테스트

저장소 루트에서 `python -m pip install "pytest>=8"`을 실행한 뒤 `python -m pytest -q tests/solverkit`으로 확인합니다. 기본 테스트는 가짜 페이지와 모델 응답을 사용합니다. 실제 모델과 브라우저를 사용하는 선택 테스트 두 건은 기본 실행에서 제외합니다.
