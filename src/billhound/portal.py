"""Phase 4: Managed Playwright portal cancellation adapter with live 2FA/CAPTCHA handoff."""

from __future__ import annotations

import json
import os
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Protocol

from .models import utc_now_iso
from .store import StateStore

CAPTCHA_SELECTORS = (
    "iframe[src*='recaptcha']",
    "iframe[src*='hcaptcha']",
    "iframe[src*='turnstile']",
    "[data-sitekey]",
)

MFA_SELECTORS = (
    "input[autocomplete='one-time-code']",
    "input[name*='otp' i]",
    "input[name*='2fa' i]",
    "input[name*='mfa' i]",
)


@dataclass
class PortalStep:
    action: str  # "goto", "click", "fill", "check_gate", "screenshot", "confirm_cancelled"
    target: str = ""
    value: str = ""
    gate_kind: str | None = None  # "sign_in", "mfa_code", "captcha", "final_confirm"
    instruction: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> PortalStep:
        return cls(**data)


@dataclass
class PortalPlaybook:
    merchant: str
    portal_url: str
    steps: list[PortalStep]

    @classmethod
    def from_file(cls, path: Path) -> PortalPlaybook:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return cls(
            merchant=str(raw["merchant"]),
            portal_url=str(raw["portal_url"]),
            steps=[PortalStep.from_dict(s) for s in raw["steps"]],
        )


@dataclass
class HandoffRequest:
    handoff_id: str
    session_id: str
    merchant: str
    kind: str  # "sign_in", "mfa_code", "captcha", "final_confirm"
    instruction: str
    current_url: str
    status: str = "waiting"  # "waiting", "resolved", "cancelled"
    screenshot_path: str | None = None
    resolution_note: str = ""
    created_at: str = field(default_factory=utc_now_iso)
    expires_at: str = field(
        default_factory=lambda: (datetime.now(timezone.utc) + timedelta(minutes=30)).isoformat()
    )
    resolved_at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> HandoffRequest:
        return cls(**data)


@dataclass
class PortalSession:
    session_id: str
    merchant: str
    playbook_path: str
    status: str  # "running", "waiting_for_human", "completed", "cancelled", "failed"
    current_step_index: int
    current_url: str
    driver_name: str
    pending_handoff_id: str | None = None
    artifacts: list[str] = field(default_factory=list)
    created_at: str = field(default_factory=utc_now_iso)
    updated_at: str = field(default_factory=utc_now_iso)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> PortalSession:
        return cls(**data)


class BrowserDriver(Protocol):
    name: str

    def open(self, start_url: str) -> None: ...
    def execute_step(self, step: PortalStep, artifacts_dir: Path) -> tuple[str | None, str | None]:
        """Execute one step. Returns (gate_kind_if_blocked, artifact_path_if_saved)."""
        ...
    def current_url(self) -> str: ...
    def close(self) -> None: ...


class SimulatedBrowserDriver:
    """Deterministic offline driver for safe local runs, demos, and automated tests."""

    name = "simulated"

    def __init__(self) -> None:
        self._url = ""
        self._step_counter = 0

    def open(self, start_url: str) -> None:
        self._url = start_url

    def execute_step(self, step: PortalStep, artifacts_dir: Path) -> tuple[str | None, str | None]:
        self._step_counter += 1
        artifacts_dir.mkdir(parents=True, exist_ok=True)

        if step.action == "goto":
            self._url = step.target
            return None, None
        if step.action == "check_gate":
            snap = artifacts_dir / f"gate_{self._step_counter}_{step.gate_kind or 'human'}.txt"
            snap.write_text(
                f"URL: {self._url}\nGATE: {step.gate_kind}\nINSTRUCTION: {step.instruction}\n",
                encoding="utf-8",
            )
            return (step.gate_kind or "final_confirm"), str(snap)
        if step.action == "screenshot":
            snap = artifacts_dir / f"shot_{self._step_counter}.txt"
            snap.write_text(f"Simulated screenshot of {self._url}\n", encoding="utf-8")
            return None, str(snap)
        if step.action == "confirm_cancelled":
            snap = artifacts_dir / f"confirmation_{self._step_counter}.txt"
            snap.write_text(f"Cancellation confirmed at {self._url}\n", encoding="utf-8")
            return None, str(snap)
        return None, None

    def current_url(self) -> str:
        return self._url

    def close(self) -> None:
        return None


class PlaywrightDriver:
    """Optional live Playwright driver supporting local Chromium or managed CDP grids (Browserbase/Steel)."""

    name = "playwright"

    def __init__(self, cdp_url: str | None = None, headless: bool = True) -> None:
        self.cdp_url = cdp_url or os.getenv("BILLHOUND_CDP_URL")
        self.headless = headless
        self._pw: Any = None
        self._browser: Any = None
        self._page: Any = None
        self._step_counter = 0

    def open(self, start_url: str) -> None:
        try:
            from playwright.sync_api import sync_playwright  # type: ignore[import-not-found]
        except ImportError as exc:
            raise RuntimeError(
                "Playwright is not installed. Install optional browser support with: "
                "pip install 'billhound[browser]' && playwright install chromium"
            ) from exc

        self._pw = sync_playwright().start()
        if self.cdp_url:
            self._browser = self._pw.chromium.connect_over_cdp(self.cdp_url)
            context = self._browser.contexts[0] if self._browser.contexts else self._browser.new_context()
            self._page = context.new_page()
        else:
            self._browser = self._pw.chromium.launch(headless=self.headless)
            self._page = self._browser.new_page()
        self._page.goto(start_url, wait_until="domcontentloaded", timeout=30000)

    def _detect_live_gate(self) -> str | None:
        for sel in CAPTCHA_SELECTORS:
            if self._page.locator(sel).count() > 0:
                return "captcha"
        for sel in MFA_SELECTORS:
            if self._page.locator(sel).count() > 0:
                return "mfa_code"
        return None

    def execute_step(self, step: PortalStep, artifacts_dir: Path) -> tuple[str | None, str | None]:
        self._step_counter += 1
        artifacts_dir.mkdir(parents=True, exist_ok=True)

        # Always check for CAPTCHA / 2FA before interacting — never attempt to bypass.
        detected = self._detect_live_gate()
        if detected:
            shot = artifacts_dir / f"gate_{self._step_counter}_{detected}.png"
            self._page.screenshot(path=str(shot))
            return detected, str(shot)

        if step.action == "check_gate":
            shot = artifacts_dir / f"gate_{self._step_counter}_{step.gate_kind or 'human'}.png"
            self._page.screenshot(path=str(shot))
            return (step.gate_kind or "final_confirm"), str(shot)
        if step.action == "goto":
            self._page.goto(step.target, wait_until="domcontentloaded", timeout=30000)
            return None, None
        if step.action == "click":
            self._page.locator(step.target).first.click(timeout=15000)
            return None, None
        if step.action == "fill":
            self._page.locator(step.target).first.fill(step.value, timeout=15000)
            return None, None
        if step.action in {"screenshot", "confirm_cancelled"}:
            shot = artifacts_dir / f"{step.action}_{self._step_counter}.png"
            self._page.screenshot(path=str(shot))
            return None, str(shot)
        return None, None

    def current_url(self) -> str:
        return str(self._page.url) if self._page else ""

    def close(self) -> None:
        if self._browser:
            self._browser.close()
        if self._pw:
            self._pw.stop()


class PortalRunner:
    """Orchestrates portal cancellation sessions with pause/resume human handoffs."""

    def __init__(self, store: StateStore) -> None:
        self.store = store
        self.sessions_path = store.state_dir / "portal_sessions.json"
        self.handoffs_path = store.state_dir / "handoffs.json"
        self.artifacts_dir = store.state_dir / "portal_artifacts"

    def _load_sessions(self) -> list[PortalSession]:
        if not self.sessions_path.exists():
            return []
        raw = json.loads(self.sessions_path.read_text(encoding="utf-8"))
        return [PortalSession.from_dict(item) for item in raw]

    def _save_sessions(self, sessions: list[PortalSession]) -> None:
        self.sessions_path.write_text(
            json.dumps([s.to_dict() for s in sessions], indent=2),
            encoding="utf-8",
        )

    def _load_handoffs(self) -> list[HandoffRequest]:
        if not self.handoffs_path.exists():
            return []
        raw = json.loads(self.handoffs_path.read_text(encoding="utf-8"))
        return [HandoffRequest.from_dict(item) for item in raw]

    def _save_handoffs(self, handoffs: list[HandoffRequest]) -> None:
        self.handoffs_path.write_text(
            json.dumps([h.to_dict() for h in handoffs], indent=2),
            encoding="utf-8",
        )

    def list_sessions(self) -> list[PortalSession]:
        return self._load_sessions()

    def list_handoffs(self, status: str | None = None) -> list[HandoffRequest]:
        items = self._load_handoffs()
        if status is None:
            return items
        return [h for h in items if h.status == status]

    def start_session(
        self,
        playbook_path: Path,
        driver: BrowserDriver | None = None,
    ) -> tuple[PortalSession, HandoffRequest | None]:
        playbook = PortalPlaybook.from_file(playbook_path)
        drv = driver or SimulatedBrowserDriver()
        session = PortalSession(
            session_id=f"ps_{uuid.uuid4().hex[:8]}",
            merchant=playbook.merchant,
            playbook_path=str(playbook_path.resolve()),
            status="running",
            current_step_index=0,
            current_url=playbook.portal_url,
            driver_name=drv.name,
        )
        sessions = self._load_sessions()
        sessions.append(session)
        self._save_sessions(sessions)
        self.store.log_event(
            event="portal_session_started",
            merchant=playbook.merchant,
            detail=f"Started portal cancellation session {session.session_id} using {drv.name} driver",
        )
        return self._advance(session.session_id, playbook, drv)

    def _advance(
        self,
        session_id: str,
        playbook: PortalPlaybook,
        driver: BrowserDriver,
    ) -> tuple[PortalSession, HandoffRequest | None]:
        sessions = self._load_sessions()
        session = next(s for s in sessions if s.session_id == session_id)
        session_artifacts = self.artifacts_dir / session.session_id

        driver.open(session.current_url or playbook.portal_url)
        try:
            while session.current_step_index < len(playbook.steps):
                step = playbook.steps[session.current_step_index]
                gate_kind, artifact = driver.execute_step(step, session_artifacts)
                session.current_url = driver.current_url()
                if artifact:
                    session.artifacts.append(artifact)

                if gate_kind:
                    handoff = HandoffRequest(
                        handoff_id=f"ho_{uuid.uuid4().hex[:8]}",
                        session_id=session.session_id,
                        merchant=session.merchant,
                        kind=gate_kind,
                        instruction=step.instruction or f"Complete {gate_kind} step on {session.current_url}",
                        current_url=session.current_url,
                        screenshot_path=artifact,
                    )
                    handoffs = self._load_handoffs()
                    handoffs.append(handoff)
                    self._save_handoffs(handoffs)

                    session.status = "waiting_for_human"
                    session.pending_handoff_id = handoff.handoff_id
                    session.updated_at = utc_now_iso()
                    self._save_sessions(sessions)
                    self.store.log_event(
                        event="portal_handoff_requested",
                        merchant=session.merchant,
                        detail=(
                            f"Paused session {session.session_id} at step {session.current_step_index} "
                            f"for human {gate_kind} handoff ({handoff.handoff_id})"
                        ),
                    )
                    return session, handoff

                session.current_step_index += 1
                session.updated_at = utc_now_iso()

            session.status = "completed"
            session.pending_handoff_id = None
            session.updated_at = utc_now_iso()
            self._save_sessions(sessions)
            self.store.log_event(
                event="portal_session_completed",
                merchant=session.merchant,
                detail=f"Completed portal cancellation session {session.session_id} for {session.merchant}",
            )
            return session, None
        finally:
            driver.close()

    def resolve_handoff(
        self,
        handoff_id: str,
        note: str = "",
        cancel: bool = False,
        driver: BrowserDriver | None = None,
    ) -> tuple[PortalSession, HandoffRequest | None]:
        handoffs = self._load_handoffs()
        handoff = next((h for h in handoffs if h.handoff_id == handoff_id), None)
        if handoff is None:
            raise KeyError(f"Handoff not found: {handoff_id}")
        if handoff.status != "waiting":
            raise ValueError(f"Handoff {handoff_id} is already '{handoff.status}'.")

        handoff.status = "cancelled" if cancel else "resolved"
        handoff.resolution_note = note
        handoff.resolved_at = utc_now_iso()
        self._save_handoffs(handoffs)

        sessions = self._load_sessions()
        session = next(s for s in sessions if s.session_id == handoff.session_id)

        if cancel:
            session.status = "cancelled"
            session.pending_handoff_id = None
            session.updated_at = utc_now_iso()
            self._save_sessions(sessions)
            self.store.log_event(
                event="portal_handoff_cancelled",
                merchant=session.merchant,
                detail=f"Human cancelled handoff {handoff_id}; session {session.session_id} stopped",
            )
            return session, None

        # Advance past the completed gate step and continue the playbook
        session.current_step_index += 1
        session.status = "running"
        session.pending_handoff_id = None
        session.updated_at = utc_now_iso()
        self._save_sessions(sessions)
        self.store.log_event(
            event="portal_handoff_resolved",
            merchant=session.merchant,
            detail=f"Human resolved {handoff.kind} handoff {handoff_id}: {note or 'confirmed'}",
        )

        playbook = PortalPlaybook.from_file(Path(session.playbook_path))
        drv = driver or SimulatedBrowserDriver()
        return self._advance(session.session_id, playbook, drv)
