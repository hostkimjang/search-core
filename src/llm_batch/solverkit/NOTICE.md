# 외부 코드 고지

이 키트는 vulnforge 검색 브라우저 솔버 스택(`services/search_browser/*`,
`services/search_bridge/gate_store.py`)과 실험실 자산(`works/2026-12-11/lab-google-solver/`/)에서
로직을 복사-적용해 재구성한 것이다. 원본은 vulnforge 저장소에 있고, 키트와의 차이(의존성 분리·
하드코딩 제거·비전 저하 경로·큐 모드)는 보고서 `works/2026-12-11/report-solver-kit.md`에 매핑되어 있다.

파생 로직의 원저작(보드 신선도·픽셀 체크박스·벤더 판정 규칙):

- CaptchaKraken — LGPL-3.0-only. 원본 위치: `works/2026-12-11/lab-google-solver/vendor/CaptchaKraken`
  - `keyframes.py` region-diff 게이트, `board_painted.py` 빈 패널 금지, `find_grid.py` 셀 상태
  - `tool_calls/find_checkbox.py` 평탄 각형 체크박스 탐색 임계값(우리는 순수 파이썬 재구현)
  - `verdicts.py` 벤더 판정 매핑(429->blocked, userverify/reload 신호)
  재구현 차이: numpy/scipy/PIL 대신 해시+기하 "동등 신호"와 zlib PNG 디코더를 썼다(의존성 0 유지).
  모폴로지 닫힘·볼록 껍질·면적 순서 정리 등 일부 내부 절차는 생략하고 동등 판정 규칙으로 대체했다.

선택 의존성(핵심 패키지는 표준 라이브러리만):

- Playwright(Apache-2.0): 행동기 페이지 어댑터 예제(`solverkit/adapters/playwright_page.py`)의 대상.
  키트 본체는 플레이라이트를 import하지 않는다(구조적 타입 — 어떤 드라이버에도 직접 의존 0).
- 원본 서비스의 위장 브라우저(CloakBrowser, MIT)와 패치 Chromium 바이너리는 키트에 포함되지
  않는다 — 페이지 구현(위장 여부 포함)은 호스트가 제공한다.
