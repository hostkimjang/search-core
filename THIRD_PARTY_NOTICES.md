# 외부 코드 출처

`docker/search-core/searxng/engines/naver.py`는 SearXNG `cf3c20177`의 네이버 검색 엔진을 수정한 파일입니다. 검색 카드에서 제목을 감싼 상세 링크를 선택하도록 바꿨으며 원본의 AGPL-3.0-or-later를 유지합니다. [원본 코드](https://github.com/searxng/searxng/blob/cf3c20177/searx/engines/naver.py) · [라이선스 원문](LICENSES/AGPL-3.0-or-later.txt)

검색 브리지, 브라우저 검색, 검색 코어 운영 도구의 출처는 [llm_novel_dc_coommunity_parser](https://github.com/hostkimjang/llm_novel_dc_coommunity_parser)입니다. 독립 저장소의 첫 버전은 원본 `main`의 `016def7f6` 이후 로컬 검색 개선을 포함한 작업본에서 분리했습니다.
src/llm_batch/solverkit/는 vulnforge 검색 브라우저 솔버 스택에서 재구성한 이식 키트입니다. 보드 신선도·픽셀 체크박스·벤더 판정 규칙 등 파생 로직의 원저작은 CaptchaKraken(LGPL-3.0-only)이며, 고지 전문과 재구현 차이(순수 파이썬 PNG 디코딩·해시+기하 동등 신호)는 [solverkit/NOTICE.md](src/llm_batch/solverkit/NOTICE.md)에 있습니다. 키트는 표준 라이브러리만 사용하고 검색 브리지의 차단 게이트 계층에서 씁니다.

