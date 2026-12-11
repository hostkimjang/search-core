"""solver-kit — 검색 챌린지 솔버 스택 이식 키트.

vulnforge의 검색 브라우저 솔버 스택(감지->캡처->분류->재시도->기록->에스컬레이션)을 다른
저장소·프로젝트에 복사-적용하기 위한 자기완결 패키지다. 의존성은 표준 라이브러리뿐이고
(httpx·playwright는 선택적 어댑터에서만), 호스트 저장소 코드를 import하지 않는다 —
solverkit/ 디렉터리 통째로 들고가면 된다.

모듈 지도(출처 매핑 상세는 README.md와 보고서 report-solver-kit.md):
    host       호스트 인터페이스(스크린샷/DOM/페이지 동작/예산 계약/설정) + 스텁
    detect     차단 감지 규칙(URL·위젯·문구 신호)
    classify   설정 주입형 모델 프로바이더(기본: OpenAI 호환 chat/completions)
    profiles   행동 프로파일·웜업 티어·환경 변수 오버라이드
    motion     속도 곡선 모션·가변 대기·휴먼 클릭·웜업 모션
    pixels     체크박스 픽셀 폴백(PNG 디코딩 + 평탄 각형 탐색)
    actions    유형별 행동(체크박스 위치 체인·격자 제출·문구 입력) + 벤더 판정 읽기
    tiles      격자 타일 선택기(배너 가드·교차검증·임계·신선도·폴백)
    policy     예산 페이서·에스컬레이션 상태·액션 화이트리스트·헬스체크 게이트
    chain      해결 루프(감지->캡처->분류->재시도->기록->에스컬레이션)
    persist    상태 영속화 패턴(게이트 상태 SQLite + 세션 인덱스 JSON)
    normalize  분류 정규화 매핑 표(normalized_block/block_path)
    ledger     장부 기록 형식(attempts/vlm_calls JSONL) + 집계
    queue      배치 큐/오프라인 모드(동시 워커·멱등 기록)

보안 원칙: 행동기(actor_*)는 액션 화이트리스트로만 켠다(기본 off). 무한 재시도는 없다 —
예산 페이서·max_rounds·헬스체크 게이트·벤더 제한 에스컬레이션이 전부 경계를 만든다.
"""
from . import (actions, chain, classify, detect, envutil, ledger, motion, normalize, persist,
               pixels, policy, profiles, queue, tiles)
from .actions import (VERDICT_ACCEPTED, VERDICT_BLOCKED, VERDICT_NEW_CHALLENGE, VERDICT_REJECTED,
                      VendorLimitedError, act_checkbox, act_grid, act_text, locate_checkbox,
                      read_verdict)
from .chain import (ChallengeEvidence, SolveOutcome, SolverRuntime, SolverSettings,
                    capture_challenge_evidence, default_search_url, solve_challenge)
from .classify import (ChatResult, ModelProvider, OpenAICompatProvider, ProviderConfig, VlmVerdict,
                       build_vlm_payload, classify_screen, dom_heuristic_verdict, extract_json,
                       parse_verdict, probe_vlm_health)
from .detect import ProbeState, block_reason, probe_page, results_present
from .host import (BudgetFromDeadline, KitSettings, PageHost, StubElement, StubFrame, StubPage,
                   StubResponse)
from .ledger import JsonlLedger, attempt_record, vlm_record
from .motion import (cheap_warmup, human_click, move_path, pointer_warmup, scroll_history,
                   variable_dwell, warmup_searches)
from .pixels import crop_is_tick_box, find_checkbox_in_pixels, png_to_rgb, rgb_to_png
from .normalize import BLOCK_PATHS, NORMALIZED_BLOCKS, apply_normalization, block_path, normalize_block
from .persist import (CircuitLive, GateStore, LiveRouteState, SessionLedger, save_passed_session,
                      serialize_routes, restore_routes, token_fingerprint)
from .policy import (ACTOR_ACTIONS, AUDIO_UNSUPPORTED, DEFAULT_ACTIONS, FAILED, GATE_VLM_UNAVAILABLE, PENDING,
                     SOLVED, BudgetExceeded, BudgetPacer, actions_from_env, health_gate,
                     parse_actions)
from .profiles import PRESETS, ProfileConfig, profile_from_env, warmup_tier_for
from .queue import BatchRunner, QueueItem, QueueResult, items_from_jsonl
from .tiles import (BoardFreshnessTracker, BuiltinTileSelector, CropTracker, FreshnessReport,
                    TileSelection, TileSelector, guard_instruction, make_tile_selector)

__version__ = "0.1.0"

__all__ = [
    # 설정·호스트
    "KitSettings", "PageHost", "BudgetFromDeadline", "StubPage", "StubElement", "StubFrame",
    "StubResponse", "envutil",
    # 감지·정규화·장부
    "block_reason", "probe_page", "results_present", "ProbeState", "detect",
    "normalize_block", "block_path", "apply_normalization", "NORMALIZED_BLOCKS", "BLOCK_PATHS",
    "normalize", "JsonlLedger", "vlm_record", "attempt_record", "ledger",
    # 프로바이더·분류
    "ProviderConfig", "ModelProvider", "OpenAICompatProvider", "ChatResult", "VlmVerdict",
    "build_vlm_payload", "classify_screen", "parse_verdict", "extract_json", "probe_vlm_health",
    "dom_heuristic_verdict", "classify",
    # 정책·행동
    "BudgetPacer", "BudgetExceeded", "DEFAULT_ACTIONS", "ACTOR_ACTIONS", "parse_actions",
    "actions_from_env", "health_gate", "policy",
    "ProfileConfig", "PRESETS", "profile_from_env", "warmup_tier_for", "profiles",
    "move_path", "human_click", "variable_dwell", "pointer_warmup", "scroll_history",
    "warmup_searches", "cheap_warmup", "motion",
    "locate_checkbox", "act_checkbox", "act_grid", "act_text", "read_verdict", "VendorLimitedError",
    "VERDICT_ACCEPTED", "VERDICT_REJECTED", "VERDICT_NEW_CHALLENGE", "VERDICT_BLOCKED", "actions",
    "png_to_rgb", "find_checkbox_in_pixels", "crop_is_tick_box", "rgb_to_png", "pixels",
    # 타일·체인
    "TileSelection", "TileSelector", "BuiltinTileSelector", "make_tile_selector", "CropTracker",
    "BoardFreshnessTracker", "FreshnessReport", "guard_instruction", "tiles",
    "solve_challenge", "SolverSettings", "SolverRuntime", "SolveOutcome", "ChallengeEvidence",
    "capture_challenge_evidence", "default_search_url", "SOLVED", "FAILED", "PENDING",
    "AUDIO_UNSUPPORTED", "GATE_VLM_UNAVAILABLE", "chain",
    # 영속화·큐
    "GateStore", "LiveRouteState", "CircuitLive", "serialize_routes", "restore_routes",
    "SessionLedger", "save_passed_session", "token_fingerprint", "persist",
    "BatchRunner", "QueueItem", "QueueResult", "items_from_jsonl", "queue",
]
