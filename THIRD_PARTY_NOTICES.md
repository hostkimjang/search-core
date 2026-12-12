# 외부 코드 출처

`docker/search-core/searxng/engines/naver.py`는 SearXNG `cf3c20177`의 네이버 검색 엔진을 수정한 파일입니다. 검색 카드에서 제목을 감싼 상세 링크를 선택하도록 바꿨으며 원본의 AGPL-3.0-or-later를 유지합니다. [원본 코드](https://github.com/searxng/searxng/blob/cf3c20177/searx/engines/naver.py) · [라이선스 원문](LICENSES/AGPL-3.0-or-later.txt)

검색 브리지, 브라우저 검색, 검색 코어 운영 도구의 출처는 [llm_novel_dc_coommunity_parser](https://github.com/hostkimjang/llm_novel_dc_coommunity_parser)입니다. 독립 저장소의 첫 버전은 원본 `main`의 `016def7f6` 이후 로컬 검색 개선을 포함한 작업본에서 분리했습니다.

`src/llm_batch/solverkit/`은 vulnforge 검색 브라우저에서 공용 코드를 분리한 패키지입니다. 일부 화면 판정 규칙은 [CaptchaKraken](https://github.com/CaptchaKraken/CaptchaKraken) (Copyright © 2026 CaptchaKraken LLC, LGPL-3.0-only)에서 유래했습니다. [변경 내용과 고지](src/llm_batch/solverkit/NOTICE.md) · [LGPL 3.0](src/llm_batch/solverkit/LICENSES/LGPL-3.0-only.txt) · [GPL 3.0](src/llm_batch/solverkit/LICENSES/GPL-3.0-only.txt)
