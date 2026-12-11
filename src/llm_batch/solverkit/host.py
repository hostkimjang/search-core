"""호스트 인터페이스 — 호스트가 제공해야 할 것의 계약 + 설정 조립 + 시험용 스텁.

원본 솔버 스택이 Duck-typing으로 요구하는 페이지 표면을 여기에 명문화했다. 호스트 저장소는
아래 표를 만족하는 객체만 제공하면 키트 전체를 쓸 수 있다:

  페이지(page)   : url, viewport_size, frames, screenshot(...), query_selector(sel),
                   query_selector_all(sel), goto(url, ...), reload(...), wait_for_timeout(ms),
                   keyboard(type/press), mouse(move/down/up/wheel), evaluate(js, arg),
                   선택: inner_text(sel), context(new_page/cookies/storage_state),
                   선택: on/off("response", handler) — 벤더 판정 관찰(없으면 DOM 판단으로 저하)
  프레임(frame)  : url, query_selector(sel), query_selector_all(sel)
  요소(element)  : bounding_box(), screenshot(...), inner_html(), click(...), get_attribute(name)
  예산 계약      : remaining() -> float(초). 미주입이면 프로바이더 타임아웃 설정만 적용된다 —
                   내부 기본 예산값은 예시일 뿐 호스트 계약을 대체하지 않는다(BudgetFromDeadline 예제).
  설정          : KitSettings.from_env()(이 모듈) 또는 체인 SolverSettings.from_env().

클릭 권한: 액션 화이트리스트 기본 off — actor_* 토큰은 SOLVERKIT_ACTIONS(레거시
VULNFORGE_SOLVER_ACTIONS)에 명시해야 실행된다. 구조 단계(capture/classify/retry/record/
escalate)만 켜져 있으면 어떤 클릭도 입력도 일어나지 않는다.

어댑터 예제: adapters/playwright_page.py(플레이라이트 페이지 준수 검사·래핑·예산 계약),
그리고 이 모듈의 StubPage — 비브라우저 호스트나 단위 시험이 같은 표를 만족하는 최소 구현.
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Protocol, runtime_checkable

from . import envutil
from .classify import ProviderConfig
from .policy import DEFAULT_ACTIONS, actions_from_env

# 페이지가 제공해야 하는 메서드 표면(어댑터 작성자가 자기 대상을 점검할 때 쓴다).
PAGE_REQUIRED_ATTRS = ("url", "viewport_size", "frames", "screenshot", "query_selector",
                       "query_selector_all", "goto", "reload", "wait_for_timeout",
                       "keyboard", "mouse")
PAGE_OPTIONAL_ATTRS = ("evaluate", "inner_text", "context", "on", "off")


@runtime_checkable
class BudgetContract(Protocol):
    """호스트 예산 계약 — 남는 초를 돌려준다. 무한이면 math.inf를 써도 된다(압축 생략)."""

    def remaining(self) -> float: ...


@runtime_checkable
class ElementHost(Protocol):
    def bounding_box(self) -> dict | None: ...
    def screenshot(self, **kwargs: Any) -> bytes | None: ...
    def inner_html(self) -> str: ...
    def click(self, **kwargs: Any) -> Any: ...
    def get_attribute(self, name: str) -> str | None: ...


@runtime_checkable
class FrameHost(Protocol):
    url: str
    def query_selector(self, selector: str) -> Any: ...
    def query_selector_all(self, selector: str) -> list: ...


@runtime_checkable
class KeyboardHost(Protocol):
    def type(self, text: str, **kwargs: Any) -> Any: ...
    def press(self, key: str) -> Any: ...


@runtime_checkable
class MouseHost(Protocol):
    def move(self, x: float, y: float) -> Any: ...
    def down(self) -> Any: ...
    def up(self) -> Any: ...
    def wheel(self, dx: float, dy: float) -> Any: ...


@runtime_checkable
class ContextHost(Protocol):
    def new_page(self) -> Any: ...
    def cookies(self) -> list: ...
    def storage_state(self, **kwargs: Any) -> Any: ...


@runtime_checkable
class PageHost(Protocol):
    """호스트 페이지 계약. 플레이라이트 Page는 이미 만족한다(구조적 타입) — 어댑터는 검증만 담당."""
    url: str
    viewport_size: dict | None
    frames: list
    keyboard: KeyboardHost
    mouse: MouseHost

    def screenshot(self, **kwargs: Any) -> bytes | None: ...
    def query_selector(self, selector: str) -> Any: ...
    def query_selector_all(self, selector: str) -> list: ...
    def goto(self, url: str, **kwargs: Any) -> Any: ...
    def reload(self, **kwargs: Any) -> Any: ...
    def wait_for_timeout(self, ms: float) -> Any: ...


class BudgetFromDeadline:
    """예산 계약 예제 구현 — 데드라인(monotonic 기준)으로부터 잔여를 계산한다.

    호스트는 자기 시간 계약(예: 검색 길이게 예산)에서 이 모양의 객체를 만들어 체인/프로바이더에
    주입한다. 미주입 시 프로바이더는 타임아웃 설정만 사용하고, 체인은 데드라인 인자로 같은
    계약을 받는다(solve_challenge(deadline=...)).
    """

    def __init__(self, deadline: float | None, *, clock: Callable[[], float] = time.monotonic,
                 reserve_s: float = 0.0) -> None:
        self.deadline = deadline
        self._clock = clock
        self.reserve_s = max(0.0, float(reserve_s))

    def remaining(self) -> float:
        if self.deadline is None:
            return float("inf")
        return self.deadline - self.reserve_s - self._clock()


@dataclass(frozen=True)
class KitSettings:
    """호스트 설정 조립 — 환경 변수에서 한 번에 읽고 체인/큐/영속화 구성으로 나눈다."""
    enabled: bool = False
    budget_s: float = 20.0
    retry_jitter_s: float = 1.5
    actions: frozenset = frozenset(DEFAULT_ACTIONS)
    unknown_actions: tuple = ()
    provider: ProviderConfig = field(default_factory=ProviderConfig)
    persist_sessions: bool = False
    session_dir: str = ""
    ledger_dir: str = ""
    queue_state_path: str = ""

    @classmethod
    def from_env(cls) -> "KitSettings":
        actions, unknown = actions_from_env()
        return cls(
            enabled=envutil.env_bool("SOLVER_ENABLED", False, legacy=("BROWSER_SOLVER_ENABLED",)),
            budget_s=max(0.0, envutil.env_float("SOLVER_BUDGET_S", 20.0,
                                                legacy=("BROWSER_SOLVER_BUDGET_S",))),
            retry_jitter_s=max(0.0, envutil.env_float("SOLVER_RETRY_JITTER_S", 1.5,
                                                      legacy=("BROWSER_SOLVER_RETRY_JITTER_S",))),
            actions=actions, unknown_actions=unknown,
            provider=ProviderConfig.from_env(),
            persist_sessions=envutil.env_bool("PERSIST_SESSION", False,
                                              legacy=("BROWSER_SOLVER_PERSIST_SESSION",)),
            session_dir=envutil.env_str("SESSION_DIR", "", legacy=("BROWSER_SOLVER_SESSION_DIR",)),
            ledger_dir=envutil.env_str("LEDGER_DIR", ""),
            queue_state_path=envutil.env_str("QUEUE_STATE", ""),
        )

    @property
    def configured(self) -> bool:
        return self.provider.configured

    @property
    def actor_enabled(self) -> bool:
        """행동기(클릭·입력)가 켜져 있나 — 화이트리스트에 actor_* 토큰이 하나라도 있으면 켜짐."""
        from .policy import ACTOR_ACTIONS
        return bool(set(self.actions) & set(ACTOR_ACTIONS))

    def solver_settings(self) -> Any:
        """체인(SolverSettings) 구성으로 변환한다 — 지연 import로 모듈 결합을 끊는다."""
        from .chain import SolverSettings
        return SolverSettings(enabled=self.enabled, budget_s=self.budget_s,
                              retry_jitter_s=self.retry_jitter_s, actions=self.actions,
                              unknown_actions=self.unknown_actions, provider=self.provider)


# ——— 시험·비브라우저 호스트용 스텁(같은 표를 만족하는 최소 구현) ———
class StubMouse:
    def __init__(self) -> None:
        self.moves: list[tuple[float, float]] = []
        self.downs = 0
        self.ups = 0
        self.wheels: list[tuple[float, float]] = []

    def move(self, x: float, y: float) -> None:
        self.moves.append((float(x), float(y)))

    def down(self) -> None:
        self.downs += 1

    def up(self) -> None:
        self.ups += 1

    def wheel(self, dx: float, dy: float) -> None:
        self.wheels.append((float(dx), float(dy)))


class StubKeyboard:
    def __init__(self) -> None:
        self.typed: list[str] = []
        self.pressed: list[str] = []

    def type(self, text: str, **kwargs: Any) -> None:
        self.typed.append(text)

    def press(self, key: str) -> None:
        self.pressed.append(key)


class StubElement:
    def __init__(self, *, box: dict | None = None, html: str = "", png: bytes = b"",
                 attributes: dict | None = None) -> None:
        self._box = box
        self._html = html
        self._png = png
        self._attributes = dict(attributes or {})
        self.clicks = 0

    def bounding_box(self) -> dict | None:
        return dict(self._box) if self._box else None

    def screenshot(self, **kwargs: Any) -> bytes:
        return self._png

    def inner_html(self) -> str:
        return self._html

    def click(self, **kwargs: Any) -> None:
        self.clicks += 1

    def get_attribute(self, name: str) -> str | None:
        return self._attributes.get(name)


class StubFrame:
    def __init__(self, url: str = "", elements: dict[str, list] | None = None) -> None:
        self.url = url
        self._elements = dict(elements or {})

    def query_selector(self, selector: str) -> Any:
        got = self._elements.get(selector)
        return got[0] if got else None

    def query_selector_all(self, selector: str) -> list:
        return list(self._elements.get(selector) or [])


class StubContext:
    def __init__(self, page: "StubPage | None" = None) -> None:
        self.page = page
        self.cookies_list: list[dict] = []
        self.storage_state_calls: list[str] = []

    def new_page(self) -> "StubPage":
        fresh = StubPage(url="about:blank")
        fresh.context = self
        return fresh

    def cookies(self) -> list:
        return list(self.cookies_list)

    def storage_state(self, **kwargs: Any) -> dict:
        path = kwargs.get("path")
        if path:
            self.storage_state_calls.append(str(path))
            try:
                with open(str(path), "w", encoding="utf-8") as fh:
                    json.dump({"cookies": self.cookies_list, "origins": []}, fh)
            except OSError:
                pass
        return {"cookies": self.cookies_list, "origins": []}


class StubResponse:
    def __init__(self, url: str = "", status: int = 200, body: str = "") -> None:
        self.url = url
        self.status = status
        self._body = body

    def text(self) -> str:
        return self._body

    def body(self) -> str:
        return self._body


class StubPage:
    """비브라우저 호스트·단위 시험용 최소 페이지 스텁(PageHost 표 만족).

    스크린샷은 고정 바이트(또는 큐)를 돌려주고, 이벤트 구독(on/off)과 응답 발사(fire_response)를
    지원해 벤더 판정 관찰 경로까지 시험할 수 있게 한다.
    """

    def __init__(self, *, url: str = "about:blank", viewport: dict | None = None,
                 png: bytes = b"\x89PNG\r\n\x1a\n", elements: dict[str, list] | None = None,
                 frames: list | None = None, text: str = "") -> None:
        self.url = url
        self.viewport_size = viewport if viewport is not None else {"width": 1365.0, "height": 1800.0}
        self.frames = list(frames) if frames is not None else [StubFrame(url=url, elements=elements)]
        self.mouse = StubMouse()
        self.keyboard = StubKeyboard()
        self.context = StubContext(self)
        self.png = png
        self.text = text
        self.goto_calls: list[str] = []
        self.reload_calls = 0
        self.waits: list[float] = []
        self.reload_status = 200
        self.closed = False
        self._handlers: list[Callable[[Any], None]] = []
        self._elements = dict(elements or {})

    # — 스크린샷/DOM —
    def screenshot(self, **kwargs: Any) -> bytes:
        return self.png

    def query_selector(self, selector: str) -> Any:
        got = self._elements.get(selector)
        return got[0] if got else None

    def query_selector_all(self, selector: str) -> list:
        return list(self._elements.get(selector) or [])

    def inner_text(self, selector: str = "") -> str:
        return self.text

    def evaluate(self, script: str, arg: Any = None) -> str:
        return ""

    # — 페이지 동작 —
    def goto(self, url: str, **kwargs: Any) -> None:
        self.goto_calls.append(url)
        self.url = url

    def reload(self, **kwargs: Any) -> StubResponse:
        self.reload_calls += 1
        return StubResponse(url=self.url, status=self.reload_status)

    def wait_for_timeout(self, ms: float) -> None:
        self.waits.append(float(ms))

    def close(self) -> None:
        self.closed = True

    # — 이벤트(벤더 판정 관찰) —
    def on(self, event: str, handler: Callable[[Any], None]) -> None:
        if event == "response":
            self._handlers.append(handler)

    def off(self, event: str, handler: Callable[[Any], None]) -> None:
        if event == "response" and handler in self._handlers:
            self._handlers.remove(handler)

    def fire_response(self, response: StubResponse) -> None:
        for handler in list(self._handlers):
            handler(response)
