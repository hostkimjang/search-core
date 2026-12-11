"""설정 주입형 모델 프로바이더 + 스크린 분류 판정.

출처: services/search_browser/solver.py(build_vlm_payload·extract_json·parse_verdict·
classify_screen·default_sender·probe_vlm_health) + works/2026-12-11/lab-google-solver/
vlm_client.py(reasoning 회수·장부 필드 규약).

프로바이더는 추상 인터페이스(ModelProvider)와 기본 어댑터(OpenAICompatProvider)로 나뉜다:
  - 설정 항목: 베이스 URL, 모델명, 선택 API 키, 타임아웃, 출력 예산(max_tokens), 온도,
    동시성, 재시도/백오프, 비전 가능 여부 플래그, 벤더별 추가 파라미터. 전부 환경 변수
    또는 호스트 주입으로 들어온다 — 엔드포인트·모델·임계값 하드코딩 0개(기본 URL도 빈 값).
  - 기본 전송은 표준 라이브러리 urllib(의존성 0). 호스트가 httpx 등 자체 전송을 쓰면
    transport 주입으로 교체한다(서명: payload, timeout_s, api_key, base_url -> 응답 dict).
  - 예산 계약(BudgetContract)은 호스트가 주입한다. 미주입이면 타임아웃 설정만 적용된다 —
    내부 기본 예산값은 예시일 뿐 호스트 계약을 대체하지 않는다.
  - reasoning 회수: content가 비고 reasoning_content가 있으면 그쪽을 쓴다(content_source
    표시). 출력 예산을 넉넉히 잡아야 하는 이유(vlm_client.py 교훈).
  - 헬스체크 게이트: /models 최소 프로브. HTTP 응답(4xx·5xx 포함)은 살아 있음으로 본다 —
    인증·설정 오류는 분류 판정(unknown)이 이미 안전히 처리하고, 예산을 태우는 실패는
    연결 실패·뻗은 응답뿐이다(관측된 예산 소모형 패턴의 사전 방지).
  - 비전 미지원 저하: config.vision이 False이면 이미지를 싣지 않고 DOM 휴리스틱으로 1차
    판정한다. 휴리스틱이 행동 유형을 확정하면(dom_heuristic_verdict), 체인은 예산을 태우지
    않고 즉시 PENDING 에스컬레이션으로 간다 — 크래시도 예산 소진도 없는 경로.
"""
from __future__ import annotations

import base64
import json
import logging
import math
import re
import time
import urllib.error
import urllib.request
from abc import ABC, abstractmethod
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Callable

from . import envutil

LOG = logging.getLogger("solverkit.classify")

VLM_TYPES = frozenset({"checkbox_v2", "grid", "audio", "text", "consent", "normal", "unknown"})
# 행동(클릭·입력)이 필요한 유형 — 비전 미지원 저하 경로에서는 셀/좌표를 확정할 수 없다.
VISION_ACTION_TYPES = frozenset({"checkbox_v2", "grid", "text"})

DEFAULT_SYSTEM_PROMPT = (
    "너는 웹 검색엔진의 차단 화면을 분류하는 이미지 분류기다. 주어진 스크린샷과 DOM 요약으로 "
    "차단 유형을 정해 JSON 한 개로만 답한다. JSON 이외의 텍스트를 출력하지 않는다. "
    '스키마: {"type": str, "confidence": number, "challenge_text": str?, "cells": int배열 쌍?, "reasoning": str}. '
    "type 값: checkbox_v2=reCAPTCHA v2 '나는 로봇이 아닙니다' 체크박스, grid=이미지 격자 선택 챌린지, "
    "audio=오디오 재생 챌린지, text=문구·숫자 입력 챌린지, consent=동의(쿠키) 화면, "
    "normal=차단 화면이 아님(정상 결과 페이지), unknown=판정 불가. "
    "confidence는 0.0~1.0 숫자. 격자형이면 선택할 셀의 [행,열] 정수 쌍을 cells에, "
    "문구형이면 보이는 챌린지 문구를 challenge_text에 넣는다."
)
_BT = "\x60"  # 백틱 문자 리터럴 회피용 별칭(정규식 조립에만 쓴다)
_FENCE = re.compile(_BT * 3 + r"(?:json)?\s*(\{.*?\})\s*" + _BT * 3, re.S)
_BRACE = re.compile(r"\{.*\}", re.S)
_DOM_LIMIT = 4000
_TEXT_LIMIT = 300

# 비전 미지원 시 DOM 휴리스틱 마커(보수적 — 확신 없으면 unknown으로 남긴다).
_DOM_CONSENT_MARKERS = ("consent.google.com", "before you continue", "accept all", "쿠키 동의")
_DOM_WIDGET_MARKERS = ("recaptcha", "hcaptcha", "turnstile", "captcha-form", "challenges.cloudflare.com")
_DOM_GRID_MARKERS = ("rc-imageselect", "imageselect", "tile")
# 입력창 판정: <input> 태그 + 문구형 타입 속성(따옴표 형태Variants 모두 허용).
_DOM_TEXT_INPUT_MARKERS = ("type='text'", 'type="text"', "type=text", "type=none")


def _truncate(value: str | None, limit: int) -> str:
    return (value or "")[:limit]


@dataclass(frozen=True)
class ProviderConfig:
    """프로바이더 설정 — 전부 주입형. 기본값은 예시일 뿐이며 호스트 계약/환경 변수로 덮인다."""
    base_url: str = ""
    model: str = ""
    api_key: str | None = None
    timeout_s: float = 30.0          # 호출당 시간초과 예시 — 호스트 예산 계약이 더 강하다
    max_tokens: int = 8192           # 출력 예산 예시 — 넉넉게(reasoning 소진으로 content가 비는 함정)
    temperature: float = 0.1
    concurrency: int = 4             # 배치 판정 동시 워커 수
    retry_attempts: int = 0          # 전송 실패 시 추가 시도 수(0=재시도 없음)
    retry_backoff_s: float = 1.0     # 지수 백오프 밑변(초)
    vision: bool = True              # 비전 가능 여부 플래그 — False면 DOM 휴리스틱/PENDING 저하 경로
    extra_params: dict = field(default_factory=dict)  # 벤더별 추가 필드(예: vLLM chat_template_kwargs)

    @property
    def configured(self) -> bool:
        return bool(self.base_url and self.model)

    @classmethod
    def from_env(cls, *, legacy_base: tuple[str, ...] = ("LLM_BASE_URL",),
                 legacy_model: tuple[str, ...] = ("LLM_MODEL",),
                 legacy_key: tuple[str, ...] = ("LLM_API_KEY",)) -> "ProviderConfig":
        extra: dict = {}
        extra_raw = envutil.env_str("PROVIDER_EXTRA", "")
        if extra_raw:
            try:
                loaded = json.loads(extra_raw)
                if isinstance(loaded, dict):
                    extra = loaded
            except ValueError:
                LOG.warning("SOLVERKIT_PROVIDER_EXTRA is not a JSON object — ignored")
        return cls(base_url=envutil.env_str("LLM_BASE_URL", "", legacy=legacy_base),
                   model=envutil.env_str("LLM_MODEL", "", legacy=legacy_model),
                   api_key=(envutil.env_str("LLM_API_KEY", "", legacy=legacy_key) or None),
                   timeout_s=max(1.0, envutil.env_float("VLM_TIMEOUT_S", 30.0,
                                       legacy=("BROWSER_SOLVER_VLM_TIMEOUT_S",))),
                   max_tokens=max(256, envutil.env_int("MAX_TOKENS", 8192,
                                         legacy=("BROWSER_SOLVER_MAX_TOKENS",))),
                   temperature=envutil.env_float("TEMPERATURE", 0.1),
                   concurrency=max(1, envutil.env_int("CONCURRENCY", 4)),
                   retry_attempts=max(0, envutil.env_int("RETRY_ATTEMPTS", 0)),
                   retry_backoff_s=max(0.0, envutil.env_float("RETRY_BACKOFF_S", 1.0)),
                   vision=envutil.env_bool("VISION", True),
                   extra_params=extra)


@dataclass
class ChatResult:
    """호출 하나의 결과. error가 Non-None이면 호출 실패 — 호스트는 이를 unknown으로 강등한다."""
    content: str = ""
    content_source: str = "content"   # content | reasoning_content
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    reasoning_tokens: int | None = None
    latency_s: float | None = None
    finish_reason: str | None = None
    error: str | None = None
    attempts: int = 1


@dataclass
class VlmVerdict:
    """검증된 분류 판정. degraded는 비전 미지원 저하 경로로 만들어졌음을 뜻한다."""
    vlm_type: str = "unknown"
    confidence: float | None = None
    challenge_text: str | None = None
    reason: str = ""
    detail: dict = field(default_factory=dict)
    degraded: bool = False


class ModelProvider(ABC):
    """호스트가 교체할 수 있는 모델 서버 인터페이스. 기본 구현: OpenAICompatProvider."""

    def __init__(self, config: ProviderConfig) -> None:
        self.config = config

    @property
    def configured(self) -> bool:
        return self.config.configured

    @property
    def vision(self) -> bool:
        return self.config.vision

    @abstractmethod
    def chat(self, messages: list, *, purpose: str, timeout_s: float | None = None,
             budget: Any | None = None) -> ChatResult:
        """메시지 하나(멀티모달 컨텐트 블록 포함)를 보내고 ChatResult를 받는다. 예외를 던지지 않는다."""

    def probe(self, *, timeout_s: float | None = None) -> tuple[bool, str]:
        return probe_vlm_health(self.config, timeout_s=timeout_s)


def default_transport(payload: dict, timeout_s: float, api_key: str | None, base_url: str) -> dict:
    """검증된 urllib 전송(단발, 의존성 0). 응답 본문 dict를 돌려준다(사용량 메타 보존)."""
    url = (base_url or "").rstrip("/")
    if not url.endswith("/chat/completions"):
        url += "/chat/completions"
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = "Bearer " + api_key
    request = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), headers=headers)
    with urllib.request.urlopen(request, timeout=timeout_s) as response:
        return json.loads(response.read().decode("utf-8"))


def default_sender(payload: dict, timeout_s: float, api_key: str | None, base_url: str) -> str:
    """텍스트 수준 전송(단발) — 저수준 경로(classify_screen) 호환. reasoning 회수 포함."""
    body = default_transport(payload, timeout_s, api_key, base_url)
    content, _source = _content_of(body)
    return content


def _content_of(body: dict) -> tuple[str, str]:
    """응답 본문에서 (content, 출처)를 회수한다. content가 비고 reasoning_content가 있으면 그쪽."""
    choice = (body.get("choices") or [{}])[0]
    message = choice.get("message") or {}
    content = message.get("content") or ""
    source = "content"
    if not content.strip() and message.get("reasoning_content"):
        content = message["reasoning_content"]  # 예산 소진 폴백: reasoning 말미에서 회수
        source = "reasoning_content"
    return (content if isinstance(content, str) else ""), source


class OpenAICompatProvider(ModelProvider):
    """기본 어댑터: OpenAI 호환 /chat/completions. 전송·수면은 주입 가능(시험은 스텁 주입)."""

    def __init__(self, config: ProviderConfig, *, ledger: Any | None = None,
                 transport: Callable[[dict, float, str | None, str], dict] | None = None,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        super().__init__(config)
        self._ledger = ledger
        self._transport = transport or default_transport
        self._sleep = sleep

    # — 저수준: 페이로드 하나를 보내고 응답 본문을 받는다(재시도 없음) —
    def send_once(self, payload: dict, timeout_s: float) -> dict:
        return self._transport(payload, timeout_s, self.config.api_key, self.config.base_url)

    def chat(self, messages: list, *, purpose: str, timeout_s: float | None = None,
             budget: Any | None = None) -> ChatResult:
        cfg = self.config
        payload: dict[str, Any] = {"model": cfg.model, "messages": messages,
                                   "max_tokens": cfg.max_tokens, "temperature": cfg.temperature,
                                   "stream": False}
        payload.update(cfg.extra_params)
        timeout = cfg.timeout_s if timeout_s is None else float(timeout_s)
        if budget is not None:
            remaining = _finite_remaining(budget)
            if remaining is not None:
                timeout = max(1.0, min(timeout, remaining))
        started = time.monotonic()
        last_error = ""
        attempts = 0
        body: dict | None = None
        while True:
            attempts += 1
            try:
                body = self.send_once(payload, timeout)
                break
            except Exception as exc:  # noqa: BLE001 — 전송 실패는 재시도 후 최종적으로 error로 강등
                last_error = ("%s: %s" % (type(exc).__name__, exc))[:200]
                if attempts > max(0, cfg.retry_attempts):
                    break
                backoff = cfg.retry_backoff_s * (2 ** (attempts - 1))
                remaining = _finite_remaining(budget)
                if remaining is not None and remaining <= backoff:
                    break  # 백오프가 예산을 넘긴다 — 소진 없이 포기
                self._sleep(backoff)
        latency = time.monotonic() - started
        if body is None:
            self._record(purpose, cfg.model, latency_s=latency, error=last_error, attempts=attempts)
            return ChatResult(error=last_error, latency_s=round(latency, 2), attempts=attempts)
        content, source = _content_of(body)
        choice = (body.get("choices") or [{}])[0]
        usage = body.get("usage") or {}
        details = usage.get("completion_tokens_details") or {}
        result = ChatResult(content=content, content_source=source,
                            prompt_tokens=usage.get("prompt_tokens"),
                            completion_tokens=usage.get("completion_tokens"),
                            reasoning_tokens=details.get("reasoning_tokens"),
                            latency_s=round(latency, 2), finish_reason=choice.get("finish_reason"),
                            attempts=attempts)
        self._record(purpose, cfg.model, result)
        return result

    def chat_many(self, items: list, *, concurrency: int | None = None) -> list[ChatResult]:
        """동일 프로바이더에 대한 다중 chat 호출을 제한 동시로 병렬화한다.

        항목: {"messages": [...], "purpose": str, "timeout_s": float|None}.
        로컬 vLLM은 배치 서빙이라 실행 시간이 늘지 않고 스루풋만 올라간다(호스트 간격 규율은
        브라우저 요청 쪽에서 적용 — 랩 profiles.py 교훈).
        """
        if not items:
            return []
        workers = max(1, min(int(concurrency or self.config.concurrency), len(items)))

        def one(item: dict) -> ChatResult:
            return self.chat(item.get("messages") or [], purpose=item.get("purpose") or "batch",
                             timeout_s=item.get("timeout_s"))

        if len(items) == 1:
            return [one(items[0])]
        with ThreadPoolExecutor(max_workers=workers) as pool:
            return list(pool.map(one, items))

    def judge_sender(self, budget: Any | None = None) -> Callable[[str, bytes | None, str], str]:
        """타일 판정 등의 수송(프롬프트, 이미지, 용도 -> 텍스트). 호출당 시간초과를 예산 안으로 압축."""

        def send(prompt: str, image: bytes | None, purpose: str) -> str:
            payload = build_judge_payload(prompt, image, self.config)
            timeout = self.config.timeout_s
            remaining = _finite_remaining(budget)
            if remaining is not None:
                timeout = max(2.0, min(timeout, remaining * 0.5))
            result = self.chat(payload.get("messages") or [], purpose=purpose, timeout_s=timeout)
            if result.error:
                raise RuntimeError(result.error)  # 호출자(tiles)는 예외를 변형 누락으로 흡수한다
            return result.content

        return send

    # — 내부 —
    def _record(self, purpose: str, model: str, result: ChatResult | None = None, *,
                latency_s: float | None = None, error: str | None = None, attempts: int = 1) -> None:
        if self._ledger is None:
            return
        try:
            from .ledger import vlm_record  # 순환참조 회피(장부는 선택 의존)
            if error is not None:
                row = vlm_record(purpose=purpose, model=model, error=error)
            else:
                row = vlm_record(purpose=purpose, model=model,
                                 prompt_tokens=result.prompt_tokens,
                                 completion_tokens=result.completion_tokens,
                                 reasoning_tokens=result.reasoning_tokens,
                                 latency_s=result.latency_s, finish_reason=result.finish_reason,
                                 content=result.content, content_source=result.content_source)
            self._ledger.append_vlm(row)
        except Exception:  # noqa: BLE001 — 장부 실패가 호출을 실패시키지 않는다
            LOG.warning("ledger append failed purpose=%s", purpose, exc_info=True)


def _finite_remaining(budget: Any | None) -> float | None:
    """예산 계약에서 유한 잔여를 회수한다. 미주입·무한·오류는 None(압축 생략)."""
    if budget is None:
        return None
    try:
        remaining = float(budget.remaining())
    except Exception:  # noqa: BLE001
        return None
    if math.isnan(remaining) or math.isinf(remaining):
        return None
    return remaining


def build_vlm_payload(images: list, dom_subtree: str, config: ProviderConfig, *,
                      system_prompt: str = DEFAULT_SYSTEM_PROMPT,
                      include_images: bool | None = None) -> dict:
    """OpenAI 호환 /chat/completions 청크. 이미지는 데이터 URL, DOM 요약은 길이 제한을 둔다.

    include_images 미지정 시 config.vision을 따른다 — 비전 미지원 백엔드에서는 텍스트만 나간다.
    """
    if include_images is None:
        include_images = config.vision
    content: list[dict[str, Any]] = [{
        "type": "text",
        "text": "전 화면 스크린샷과 위젯 국소 스크린샷, DOM 요약을 분석해 분류 JSON을 답하라."
                + (("\nDOM 요약:\n" + _truncate(dom_subtree, _DOM_LIMIT)) if dom_subtree else "")}]
    if include_images:
        for png in [p for p in images if p][:2]:
            content.append({"type": "image_url",
                            "image_url": {"url": "data:image/png;base64," + base64.b64encode(png).decode("ascii")}})
    return {"model": config.model,
            "messages": [{"role": "system", "content": system_prompt},
                         {"role": "user", "content": content}],
            "max_tokens": config.max_tokens, "temperature": config.temperature, "stream": False}


def build_judge_payload(prompt: str, image_png: bytes | None, config: ProviderConfig) -> dict:
    """타일 판정 등의 단일 이미지/단일 프롬프트 페이로드 — 분류 훅과 동일 클라이언트 경로."""
    content: list[dict[str, Any]] = [{"type": "text", "text": prompt}]
    if image_png and config.vision:
        content.append({"type": "image_url",
                        "image_url": {"url": "data:image/png;base64," + base64.b64encode(image_png).decode("ascii")}})
    return {"model": config.model, "messages": [{"role": "user", "content": content}],
            "max_tokens": config.max_tokens, "temperature": config.temperature, "stream": False}


def extract_json(body: str) -> dict | None:
    """펜스드 JSON을 먼저, 없으면 마지막 중괄호 구간을 시도한다(vlm_client.py와 동일 규칙)."""
    for pattern in (_FENCE, _BRACE):
        match = pattern.search(body or "")
        if not match:
            continue
        candidate = match.group(1) if pattern is _FENCE else match.group(0)
        try:
            value = json.loads(candidate)
        except (ValueError, TypeError):
            continue
        if isinstance(value, dict):
            return value
    return None


def parse_verdict(body: str) -> VlmVerdict:
    """VLM 응답 텍스트를 검증된 판정으로. 빈 content·불완전 JSON·이상 유형은 모두 unknown."""
    if not (body or "").strip():
        return VlmVerdict(reason="empty content")
    obj = extract_json(body)
    if obj is None:
        return VlmVerdict(reason="incomplete json")
    raw_type = obj.get("type")
    if not isinstance(raw_type, str) or raw_type.strip().lower() not in VLM_TYPES:
        return VlmVerdict(reason="unrecognized type")
    confidence = obj.get("confidence")
    if isinstance(confidence, bool) or not isinstance(confidence, (int, float)):
        confidence = None
    else:
        confidence = max(0.0, min(1.0, float(confidence)))
    detail: dict[str, Any] = {}
    cells = obj.get("cells")
    if isinstance(cells, list) and len(cells) <= 64:
        detail["cells"] = cells
    text = obj.get("challenge_text")
    challenge_text = _truncate(text if isinstance(text, str) else None, _TEXT_LIMIT) or None
    for key in ("checkbox_rel_box", "input_field_rel_box", "submit_rel_box"):
        value = obj.get(key)
        if isinstance(value, dict):
            box = {k: value.get(k) for k in ("x", "y", "w", "h") if isinstance(value.get(k), (int, float))}
            if box:
                detail[key] = box
    xy = obj.get("checkbox_xy_rel")
    if (isinstance(xy, list) and len(xy) == 2
            and all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in xy)):
        detail["checkbox_xy_rel"] = [float(xy[0]), float(xy[1])]
    answer = obj.get("answer_text")
    if isinstance(answer, str) and answer.strip():
        detail["answer_text"] = answer[:200]
    return VlmVerdict(vlm_type=raw_type.strip().lower(), confidence=confidence,
                      challenge_text=challenge_text, reason="ok", detail=detail)


def classify_screen(payload: dict, config: ProviderConfig, *,
                    sender: Callable[..., str] | None = None, timeout_s: float | None = None,
                    budget: Any | None = None) -> VlmVerdict:
    """저수준 분류 경로(페이로드 직접 제어). 전송은 주입받는다(시험은 가짜 전송).

    실패·시간초과·빈 응답은 모두 unknown으로 강등된다 — 분류 실패가 호스트 작업을 실패시키지 않는다.
    """
    send = sender
    if send is None:
        def send(payload_: dict, timeout_: float, key_: str | None, url_: str) -> str:
            return _content_of(default_transport(payload_, timeout_, key_, url_))[0]
    effective = timeout_s if timeout_s is not None else config.timeout_s
    remaining = _finite_remaining(budget)
    if remaining is not None:
        effective = max(1.0, min(effective, remaining))
    try:
        body = send(payload, effective, config.api_key, config.base_url)
    except Exception as exc:  # noqa: BLE001 — 분류 실패는 호스트 작업을 실패시키지 않는다
        return VlmVerdict(reason=("%s: %s" % (type(exc).__name__, exc))[:200])
    return parse_verdict(body)


def probe_vlm_health(config: ProviderConfig, *, timeout_s: float | None = None) -> tuple[bool, str]:
    """헬스체크 게이트: 설정된 엔드포인트를 /models 최소 프로브로 확인한다.

    미구성(base_url·model 비었음)이면 True — 게이트는 켠 솔버만 다루고 미설정은 기존
    'llm not configured' 에스컬레이션이 담당한다. HTTP 응답(4xx·5xx 포함)은 살아 있음으로 본다.
    반환값 (통과 여부, 사유 요약) — 실패 사유는 인시던트 상태와 로그에 남는다.
    """
    if not config.configured:
        return True, "not configured"
    base = config.base_url.rstrip("/")
    if base.endswith("/chat/completions"):
        base = base[: -len("/chat/completions")]
    request = urllib.request.Request(base + "/models", headers={"Accept": "application/json"})
    if config.api_key:
        request.add_header("Authorization", "Bearer " + config.api_key)
    limit = config.timeout_s if timeout_s is None else timeout_s
    try:
        with urllib.request.urlopen(request, timeout=max(0.25, min(limit, config.timeout_s))) as response:
            return True, "HTTP %s" % getattr(response, "status", "ok")
    except urllib.error.HTTPError as exc:
        return True, "HTTP %d" % exc.code  # 서버가 답했다는 뜻이다 — 인증·설정 문제는 분류 판정이 담당한다
    except Exception as exc:  # noqa: BLE001 — 연결 실패·시간초과·미해석 호스트 = 게이트 발동
        return False, ("%s: %s" % (type(exc).__name__, exc))[:160]


def dom_heuristic_verdict(dom_subtree: str) -> VlmVerdict:
    """비전 미지원 백엔드의 DOM 전용 1차 판정(저하 경로). 확신 없으면 unknown으로 남긴다.

    마커가 약해 행동 유형을 확정하지 못하면 체인이 예산을 태우지 않고 PENDING으로 보낸다
    (크래시·예산 소진 없는 경로 — 키트 요구 2).
    """
    low = (dom_subtree or "").lower()
    if not low.strip():
        return VlmVerdict(reason="vision_unsupported:empty_dom", degraded=True)
    if any(marker in low for marker in _DOM_CONSENT_MARKERS):
        return VlmVerdict(vlm_type="consent", confidence=0.5,
                          reason="vision_unsupported:dom_heuristic", degraded=True)
    if any(marker in low for marker in _DOM_WIDGET_MARKERS):
        if any(marker in low for marker in _DOM_GRID_MARKERS):
            return VlmVerdict(vlm_type="grid", confidence=0.5,
                              reason="vision_unsupported:dom_heuristic", degraded=True)
        if "<input" in low and any(marker in low for marker in _DOM_TEXT_INPUT_MARKERS):
            return VlmVerdict(vlm_type="text", confidence=0.4,
                              reason="vision_unsupported:dom_heuristic", degraded=True)
        return VlmVerdict(vlm_type="checkbox_v2", confidence=0.5,
                          reason="vision_unsupported:dom_heuristic", degraded=True)
    return VlmVerdict(reason="vision_unsupported:no_marker", degraded=True)
