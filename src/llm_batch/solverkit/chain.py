"""해결 루프 — 감지->캡처->분류->재시도->기록->에스컬레이션 체인.

출처: services/search_browser/solver.py(solve_challenge·_solve_with_actor·_act_by_state·
capture_challenge_evidence·SolverSettings·SolverRuntime·SolveOutcome·default_search_url).

체인 구조(원본과 동일):
  0. 예산 계약: 남은 예산 = min(기본 예산, 데드라인-현재-여유). 예산이 없으면 개입 안 함(noop)
     — 호스트의 기존 시간 계약을 건드리지 않는다.
  1. 헬스체크 게이트(VLM을 실제로 부르는 구성에서만): 확인 실패는 예산을 태우지 않는 즉시
     PENDING 에스컬레이션(reason=vlm_unavailable).
  2. 캡처: 위젯 국소+전 화면 스크린샷+DOM 서브트리(하나 실패하면 있는 만큼만 쓴다).
  3. 분류: 미구성=unknown("llm not configured"); 비전 미지원=DOM 휴리스틱(저하 경로);
     정상=프로바이더 호출->판정 파싱. 실패·빈 응답·시간초과는 unknown으로 강등된다 —
     분류 실패가 호스트 작업을 실패시키지 않는다.
  4. 유형별 분기: audio=즉시 미지원(로컬 ASR 미배치, 무한 시도 금지);
     미구성/확정 불가 unknown=에스컬레이션(FAILED);
     저하된 판정(degraded) 중 행동 유형 또는 unknown=즉시 PENDING(예산 미소진);
     행동 유형+actor_* 토큰 승인=행동기 라운드 루프(예산·max_rounds 안에서);
     그 외=지터 자동 재시도 1회(새로고침+재판정) -> 통과면 SOLVED, 아니면 FAILED/PENDING.
  5. 기록: 포렌식 와이어(고정 7필드: attempts·duration_ms·passed·vlm_type·confidence·
     profile·exit_id) 사전 + 선택적으로 attempts 장부 행(랩 규약 — ledger 모듈).

클릭 권한: 액션 화이트리스트 기본값은 구조 단계(capture/classify/retry/record/escalate).
클릭·입력을 수반하는 actor_* 토큰은 명시적으로 켜야 실행된다(기본 off — 보안 노트).
"""
from __future__ import annotations

import logging
import random
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable
from urllib.parse import urlencode

from . import classify as vlm
from . import detect
from . import tiles as tile_select
from .actions import (VendorLimitedError, act_checkbox, act_grid, act_text, checkbox_box,
                      find_text_input, find_tile_elements, refresh_via_dom)
from .classify import (OpenAICompatProvider, ProviderConfig, VlmVerdict, build_vlm_payload,
                       dom_heuristic_verdict, parse_verdict)
from .ledger import attempt_record
from .policy import (AUDIO_UNSUPPORTED, DEFAULT_ACTIONS, FAILED, GATE_VLM_UNAVAILABLE, PENDING,
                     SOLVED, BudgetExceeded, BudgetPacer, actions_from_env, health_gate,
                     health_timeout_s)
from .profiles import ProfileConfig, profile_from_env, warmup_tier_for

LOG = logging.getLogger("solverkit.chain")

# 규칙 계층이 챌린지로 확정한 차단 유형만 해결 루프에 넣는다(consent wall·selector_miss는별 경로).
SOLVER_CATEGORIES = frozenset({"captcha_sorry", "captcha_widget", "captcha_text"})

ACTOR_TOKENS = {
    "checkbox_v2": "actor_checkbox",
    "image_grid": "actor_grid",
    "grid": "actor_grid",
    "text_input": "actor_text",
    "text": "actor_text",
}


def _env_float(name: str, default: float, legacy: tuple[str, ...] = ()) -> float:
    from . import envutil
    return envutil.env_float(name, default, legacy=legacy)


def _env_bool(name: str, default: bool, legacy: tuple[str, ...] = ()) -> bool:
    from . import envutil
    return envutil.env_bool(name, default, legacy=legacy)


@dataclass(frozen=True)
class SolverSettings:
    """해결 루프 설정 — 동작 스위치·예산·재시도 지터·액션 화이트리스트·프로바이더 구성."""
    enabled: bool
    budget_s: float
    retry_jitter_s: float
    actions: frozenset = frozenset(DEFAULT_ACTIONS)
    unknown_actions: tuple = ()
    provider: ProviderConfig = field(default_factory=ProviderConfig)

    @classmethod
    def from_env(cls) -> "SolverSettings":
        actions, unknown = actions_from_env()
        return cls(enabled=_env_bool("SOLVER_ENABLED", False, legacy=("BROWSER_SOLVER_ENABLED",)),
                   budget_s=max(0.0, _env_float("SOLVER_BUDGET_S", 20.0,
                                                legacy=("BROWSER_SOLVER_BUDGET_S",))),
                   retry_jitter_s=max(0.0, _env_float("SOLVER_RETRY_JITTER_S", 1.5,
                                                      legacy=("BROWSER_SOLVER_RETRY_JITTER_S",))),
                   actions=actions, unknown_actions=unknown,
                   provider=ProviderConfig.from_env())

    @property
    def configured(self) -> bool:
        return self.provider.configured


@dataclass
class ChallengeEvidence:
    widget_png: bytes | None = None
    full_png: bytes | None = None
    dom_subtree: str = ""


@dataclass
class ProbeStateRef:
    """체인이 소비하는 판정 신호 별칭(실체는 detect.ProbeState — 호스트가 같은 모양만 주면 된다)."""
    blocked_reason: str | None
    rows: int
    explicit_no_results: bool
    http_status: int | None
    url: str


ProbeState = detect.ProbeState


@dataclass
class SolveOutcome:
    category: str | None      # 최종 인시던트 block_type. None이면 루프가 개입하지 않았다.
    cleared: bool             # 재시도 후 차단이 풀리고 결과 노드(또는 명시적 무결과)가 HTTP 200과 함께 확인됨.
    solver: dict | None       # 포렌식 와이어(고정 7필드). 개입하지 않았으면 None.
    widget_png: bytes | None  # 위젯 국소 스크린샷(호스트가 증빙 저장 시 사용).
    verdict: VlmVerdict | None = None
    gate: str | None = None   # 헬스체크 게이트 발동 사유(예: vlm_unavailable). 아니면 None.


_DOM_LIMIT = 4000
_TEXT_LIMIT = 300


def _truncate(value: str | None, limit: int) -> str:
    return (value or "")[:limit]


def capture_challenge_evidence(page: Any, captcha_selector: str) -> ChallengeEvidence:
    """위젯 국소 스크린샷+전 화면 스크린샷+DOM 서브트리. 하나가 실패하면 있는 만큼만 쓴다."""
    evidence = ChallengeEvidence()
    widget = None
    try:
        widget = page.query_selector(captcha_selector)
    except Exception:  # noqa: BLE001
        widget = None
    if widget is not None:
        try:
            evidence.dom_subtree = _truncate(widget.inner_html(), _DOM_LIMIT)
        except Exception:  # noqa: BLE001
            try:
                evidence.dom_subtree = _truncate(
                    page.evaluate("(sel) => { const el = document.querySelector(sel); return el ? el.outerHTML : ''; }",
                                  captcha_selector), _DOM_LIMIT)
            except Exception:  # noqa: BLE001
                pass
        try:
            evidence.widget_png = widget.screenshot(type="png", timeout=5000)
        except Exception:  # noqa: BLE001
            try:
                box = widget.bounding_box()
                if box and box.get("width") and box.get("height"):
                    evidence.widget_png = page.screenshot(
                        type="png", timeout=5000,
                        clip={"x": max(0, int(box["x"])), "y": max(0, int(box["y"])),
                              "width": int(box["width"]), "height": int(box["height"])})
            except Exception:  # noqa: BLE001
                pass
    if evidence.full_png is None:
        try:
            evidence.full_png = page.screenshot(type="png", full_page=False, timeout=5000)
        except Exception:  # noqa: BLE001
            pass
    return evidence


def default_search_url(engine: str = "google") -> Callable[[str], str]:
    """웜업 질의 URL 공장(실험실 search_url과 같은 패턴). 호스트는 자체 url_for를 주입한다."""

    def url_for(query: str) -> str:
        return ("https://www." + engine + ".com/search?"
                + urlencode({"q": query, "num": 10, "pws": 0, "udm": 14, "hl": "en"}))

    return url_for


@dataclass
class SolverRuntime:
    """런타임 묶음: 프로파일/셀렉터/웜업 URL/통과 훅/난수원.

    넘기지 않으면 solve_challenge가 환경 변수 기본(b 프로파일, builtin 셀렉터)으로 만든다.
    on_pass는 행동 단계 통과 시에만 불린다 — 호스트가 세션 영속화를 여기에 연결한다(플래그 뒤).
    """
    profile: ProfileConfig = field(default_factory=ProfileConfig)
    selector: tile_select.TileSelector | None = None
    selector_name: str = "builtin"
    url_for: Callable[[str], str] | None = None
    on_pass: Callable[[dict], None] | None = None
    rng: random.Random | None = None

    @classmethod
    def from_env(cls, *, url_for: Callable[[str], str] | None = None,
                 on_pass: Callable[[dict], None] | None = None) -> "SolverRuntime":
        from . import envutil
        return cls(profile=profile_from_env(),
                   selector_name=envutil.env_str("SELECTOR", "builtin",
                                                 legacy=("BROWSER_SOLVER_SELECTOR",)),
                   url_for=url_for, on_pass=on_pass, rng=random.Random())


def _act_by_state(page: Any, verdict: VlmVerdict, *, selector: tile_select.TileSelector,
                  pacer: BudgetPacer, profile: ProfileConfig, rng: random.Random,
                  actions: frozenset, rnd: int, aid: str) -> str:
    """상태 주도 디스패치: 페이지의 현재 챌린지로 행동을 고른다(체크박스->격자 전환 추적)."""
    detail = verdict.detail or {}
    tile_els = find_tile_elements(page)
    if tile_els and "actor_grid" in actions:
        selection = selector.select(page, tile_els, instruction_hint=str(detail.get("instruction_text") or ""),
                                    aid=aid, rnd=rnd, pacer=pacer, rng=rng)
        if selection.cells and selection.submitted_mode != "no_submit":
            return act_grid(page, selection.cells, tile_els, pacer=pacer, profile=profile, rng=rng)
        refreshed = refresh_via_dom(page)
        if refreshed:
            pacer.wait_range(1.5, 3.0, rng=rng)
        return "grid_hold:" + selection.submitted_mode + ("+refresh" if refreshed else "+stuck")
    if "actor_checkbox" in actions and checkbox_box(page) is not None:
        return act_checkbox(page, detail, pacer=pacer, profile=profile, rng=rng)
    if "actor_text" in actions and find_text_input(page) is not None:
        return act_text(page, detail, pacer=pacer, profile=profile, rng=rng)
    if "actor_checkbox" in actions:
        # 앵커·입력창 없이 위젯 프레임만 있을 때 — VLM 상대 좌표 폴백 경로(act_checkbox 내부).
        return act_checkbox(page, detail, pacer=pacer, profile=profile, rng=rng)
    return "no_action"


def _solve_with_actor(page: Any, *, verdict: VlmVerdict, settings: SolverSettings, runtime: SolverRuntime,
                      base: dict, evidence: ChallengeEvidence, profile: str | None, started: float,
                      attempt_deadline: float, clock: Callable[[], float], sleep: Callable[[float], None],
                      rng: random.Random | None, probe: Callable[[int | None], ProbeState],
                      provider: OpenAICompatProvider | None) -> SolveOutcome:
    """행동기 단계: actor_* 토큰 승인 후 상태 주도 디스패치 라운드 루프.

    루프 전체가 attempt_deadline 예산 안에 있다: 대기는 BudgetPacer로 압축되고 소진 시
    PENDING으로 정상 복귀한다(호스트의 다음 길이게 우회 — 시간 계약 불변). 통과 시 on_pass
    훅을 부르고 SOLVED를 반환한다. 행동 태그·선택 요약은 로그로만 남는다(와이어 필드는 고정
    7개 유지). 벤더 제한(429)은 VendorLimitedError로 같은 에스컬레이션 계약에 합류한다.
    """
    widget_png = evidence.widget_png
    profile_cfg = runtime.profile
    rng = rng or random.Random()
    pacer = BudgetPacer(attempt_deadline, clock=clock, sleep=sleep)
    provider = provider or OpenAICompatProvider(settings.provider)
    selector = runtime.selector or tile_select.make_tile_selector(
        runtime.selector_name, provider.judge_sender(pacer), profile=profile_cfg,
        workers=provider.config.concurrency)
    url_for = runtime.url_for or default_search_url()
    aid = re.sub(r"[^a-z0-9_-]+", "-", (profile or "anon").lower())[:48] or "anon"
    state_out = {"rounds": 0, "cleared": False, "pending": False, "actions": [], "selection": None}

    # 웜업(b 프로파일 필수 요소 — 자동 티어가 예산으로 full/cheap/none 결정; 운영 예산에선 통상 cheap).
    try:
        tier = warmup_tier_for(profile_cfg, max(0.0, attempt_deadline - clock()))
        if tier == "full":
            from . import motion
            done = motion.warmup_searches(page, url_for, pacer=pacer, profile=profile_cfg, rng=rng)
            LOG.info("solver actor warmup=full done=%d aid=%s", done, aid)
        elif tier == "cheap":
            from . import motion
            performed = motion.cheap_warmup(page, pacer, profile_cfg, rng)
            LOG.info("solver actor warmup=cheap performed=%s aid=%s", performed, aid)
    except BudgetExceeded:
        state_out["pending"] = True
    except Exception as exc:  # noqa: BLE001 — 웜업 실패는 챌린지를 멈추지 않는다
        LOG.warning("solver actor warmup failed: %s: %s", type(exc).__name__, exc)

    while not state_out["pending"] and state_out["rounds"] < profile_cfg.max_rounds:
        state_out["rounds"] += 1
        try:
            tag = _act_by_state(page, verdict, selector=selector, pacer=pacer, profile=profile_cfg,
                                rng=rng, actions=settings.actions, rnd=state_out["rounds"], aid=aid)
            state_out["actions"].append(tag)
            LOG.info("solver actor round=%d action=%s aid=%s", state_out["rounds"], tag, aid)
            if not pacer.wait_range(2.5, 5.0, rng=rng, share=0.6):
                state_out["pending"] = True
                break
            measured = probe(None)
            if detect.results_present(measured):
                state_out["cleared"] = True
                break
        except (BudgetExceeded, VendorLimitedError):
            state_out["pending"] = True
            break
        except Exception as exc:  # noqa: BLE001 — 행동 실패는 시도 실패로 계상하고 다음 라운드(상한은 max_rounds)
            LOG.warning("solver actor round error: %s: %s", type(exc).__name__, exc)
            state_out["actions"].append("round_error")
    duration_ms = int((clock() - started) * 1000)
    solver = {**base, "attempts": state_out["rounds"], "duration_ms": duration_ms,
              "passed": state_out["cleared"]}
    if state_out["cleared"]:
        if callable(runtime.on_pass):
            try:
                runtime.on_pass({"attempts": state_out["rounds"], "duration_ms": duration_ms,
                                 "vlm_type": verdict.vlm_type, "profile": profile})
            except Exception:  # noqa: BLE001 — 영속화 실패가 해결 결과를 바꾸지 않는다
                LOG.warning("solver on_pass hook failed", exc_info=True)
        return SolveOutcome(SOLVED, True, solver, widget_png, verdict)
    category = PENDING if state_out["pending"] else FAILED
    LOG.info("solver actor summary aid=%s rounds=%d category=%s actions=%s",
             aid, state_out["rounds"], category, state_out["actions"])
    return SolveOutcome(category, False, solver, widget_png, verdict)


def solve_challenge(page: Any, *, probe: Callable[[int | None], ProbeState], captcha_selector: str,
                    profile: str | None = None, deadline: float | None = None,
                    settings: SolverSettings | None = None, clock: Callable[[], float] = time.monotonic,
                    sleep: Callable[[float], None] = time.sleep, rng: random.Random | None = None,
                    runtime: SolverRuntime | None = None,
                    health_probe: Callable[..., tuple[bool, str]] | None = None,
                    provider: OpenAICompatProvider | None = None,
                    ledger: Any | None = None, aid: str | None = None) -> SolveOutcome:
    """차단 화면 하나에 대한 해결 루프.

    반환값의 category는 인시던트에 기록할 최종 block_type이고, cleared가 참이면 호출자는
    결과 페이지에서 결과를 다시 추출한다. solver는 포렌식 와이어(고정 7필드) 형식의 사전이다.
    ledger를 넘기면 시도 하나당 attempts 행(랩 규약)이 추가 기록된다 — 기록 실패는 경고를
    남기고 넘어간다(해결 결과를 바꾸지 않는다).
    """
    settings = settings or SolverSettings.from_env()
    rnd = rng or random.Random()
    started = clock()
    noop = SolveOutcome(category=None, cleared=False, solver=None, widget_png=None)
    if not settings.enabled:
        return noop
    remaining_budget = settings.budget_s
    if deadline is not None:
        remaining_budget = min(remaining_budget, deadline - started - 3.0)
    if remaining_budget <= 0:
        return noop  # 예산이 없으면 기존 차단 유형을 유지한다(시간 계약)
    attempt_deadline = started + remaining_budget
    run_id = (aid or re.sub(r"[^a-z0-9_-]+", "-", (profile or "anon").lower())[:48] or "anon")

    if settings.unknown_actions:
        LOG.warning("solver actions ignores unknown tokens: %s", ", ".join(settings.unknown_actions))
    # 헬스체크 게이트: 분류 훅·행동기 경로 진입 전 엔드포인트를 짧게 확인한다. 실패 시 예산을
    # 태우지 않고 즉시 PENDING 에스컬레이션으로 복귀한다(reason=vlm_unavailable). 게이트는
    # VLM을 실제로 부르는 구성(설정됨+classify)에서만 돈다 — 재시도-only·미설정은 통과.
    if settings.configured and "classify" in settings.actions:
        ok, detail = health_gate(settings.provider, timeout_s=health_timeout_s(settings.provider),
                                 prober=health_probe)
        if not ok:
            LOG.warning("solver health gate: %s base=%s (%s)", GATE_VLM_UNAVAILABLE,
                        settings.provider.base_url, detail)
            verdict = VlmVerdict(reason=(GATE_VLM_UNAVAILABLE + ": " + detail)[:200])
            gate_solver = {"attempts": 0, "duration_ms": int((clock() - started) * 1000), "passed": False,
                           "vlm_type": "unknown", "confidence": None, "profile": profile, "exit_id": None}
            return SolveOutcome(PENDING, False, gate_solver, None, verdict, gate=GATE_VLM_UNAVAILABLE)
    if "capture" in settings.actions:
        evidence = capture_challenge_evidence(page, captcha_selector)
        images = [evidence.full_png, evidence.widget_png]
        dom_subtree = evidence.dom_subtree
    else:
        evidence = ChallengeEvidence()
        images = []
        dom_subtree = ""
    classify_skipped = settings.configured and "classify" not in settings.actions
    if not settings.configured:
        verdict = VlmVerdict(reason="llm not configured")
    elif classify_skipped:
        verdict = VlmVerdict(reason="classify action disabled")
    else:
        provider = provider or OpenAICompatProvider(settings.provider, ledger=ledger)
        if not provider.vision:
            # 비전 미지원 저하 경로: 이미지를 싣지 않고 DOM 휴리스틱으로 1차 판정한다.
            verdict = dom_heuristic_verdict(dom_subtree)
        else:
            payload = build_vlm_payload(images, dom_subtree, provider.config)
            vlm_timeout = max(1.0, min(provider.config.timeout_s, attempt_deadline - clock() - 2.0))
            pacer = BudgetPacer(attempt_deadline, clock=clock, sleep=sleep)
            result = provider.chat(payload.get("messages") or [],
                                   purpose="solve:%s:classify" % run_id,
                                   timeout_s=vlm_timeout, budget=pacer)
            if result.error:
                verdict = VlmVerdict(reason=("classify_error: " + result.error)[:200])
            else:
                verdict = parse_verdict(result.content)
    base = {"attempts": 0, "duration_ms": 0, "passed": False, "vlm_type": verdict.vlm_type,
            "confidence": verdict.confidence, "profile": profile, "exit_id": None}

    def finish(category: str, cleared: bool, solver: dict) -> SolveOutcome:
        outcome = SolveOutcome(category, cleared, solver, evidence.widget_png, verdict)
        if ledger is not None and "record" in settings.actions:
            try:
                outcome_label = "pass" if cleared else ("pending" if category == PENDING else "fail")
                ledger.append_attempt(attempt_record(
                    aid=run_id, mode="solver", outcome=outcome_label,
                    rounds=int(solver.get("attempts") or 0),
                    timeline=[{"round": 0, "type": verdict.vlm_type, "action": verdict.reason or "",
                               "confidence": verdict.confidence}],
                    duration_s=(clock() - started), initial={"blocked": True},
                    vlm_type=verdict.vlm_type, degraded=verdict.degraded, category=category))
            except Exception:  # noqa: BLE001 — 장부 실패가 해결 결과를 바꾸지 않는다
                LOG.warning("solver attempt ledger failed aid=%s", run_id, exc_info=True)
        return outcome

    if verdict.vlm_type == "audio":
        # 로컬 ASR 미배치: 즉시 미지원으로 끝낸다(무한 시도 금지).
        return finish(AUDIO_UNSUPPORTED, False, base)
    if verdict.degraded and (verdict.vlm_type in vlm.VISION_ACTION_TYPES or verdict.vlm_type == "unknown"):
        # 비전 미지원 저하: DOM 휴리스틱이 행동을 확정하지 못했거나 행동이 필요한 유형이다.
        # 예산을 태우지 않고 즉시 PENDING 에스컬레이션(크래시·소진 없는 경로 — 키트 요구 2).
        LOG.info("solver vision-degraded escalation aid=%s type=%s reason=%s",
                 run_id, verdict.vlm_type, verdict.reason)
        return finish(PENDING, False, base)
    if not settings.configured or (verdict.vlm_type == "unknown" and not classify_skipped):
        # unknown은 해결을 시도하지 않고 에스컬레이션한다.
        return finish(FAILED, False, base)

    actor_token = ACTOR_TOKENS.get(verdict.vlm_type)
    if actor_token and actor_token in settings.actions:
        # 행동기 단계: 액션 화이트리스트의 actor_* 토큰 뒤에 연결된다 — 체인 구조는 그대로이고
        # 행동 단계만 예산 안에서 돈다.
        return _solve_with_actor(page, verdict=verdict, settings=settings,
                                 runtime=runtime or SolverRuntime.from_env(), base=base,
                                 evidence=evidence, profile=profile, started=started,
                                 attempt_deadline=attempt_deadline, clock=clock, sleep=sleep,
                                 rng=rnd, probe=probe, provider=provider)

    # 행동기 부재 유형(체크박스·격자·문구·동의·정상): 지터가 있는 자동 재시도 1회.
    jitter = rnd.uniform(0.0, settings.retry_jitter_s) if settings.retry_jitter_s > 0 else 0.0
    if jitter >= attempt_deadline - clock():
        return finish(PENDING, False, {**base, "duration_ms": int((clock() - started) * 1000)})
    if jitter > 0:
        sleep(jitter)
    cleared = False
    if "retry" in settings.actions:
        try:
            reload_ms = max(1, int(min(15000, (attempt_deadline - clock()) * 1000)))
            response = page.reload(wait_until="domcontentloaded", timeout=reload_ms)
            page.wait_for_timeout(max(0, int(min(2500, (attempt_deadline - clock()) * 1000))))
            state = probe(getattr(response, "status", None))  # 재시도 후 HTTP 상태까지 확인
            cleared = detect.results_present(state)
        except Exception as exc:  # noqa: BLE001 — 재시도 실패는 시도 실패로 계상한다
            LOG.warning("solver retry failed: %s: %s", type(exc).__name__, exc)
    duration_ms = int((clock() - started) * 1000)
    solver = {**base, "attempts": 1 if "retry" in settings.actions else 0, "duration_ms": duration_ms,
              "passed": cleared}
    if cleared:
        return finish(SOLVED, True, solver)
    if deadline is not None and clock() >= min(attempt_deadline, deadline - 1.0):
        # 예산 초과 중간 상태: 호스트는 다음 길이게 우회한다(시간 계약 불변).
        return finish(PENDING, False, solver)
    return finish(FAILED, False, solver)
