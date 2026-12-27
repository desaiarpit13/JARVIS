"""Animation engine.

Each state is described by a ``Profile`` (plain numbers). On a state change the
``Animator`` eases from the current values to the new profile, so the orb never
jumps. Phases and angles are accumulated frame by frame, which keeps motion
continuous even while speeds are changing.

To refine a placeholder state, edit its profile here. To add a new visual
effect, add a field to ``Profile`` and draw it in ``orb.py``.
"""

import math
from dataclasses import dataclass, fields

from PySide6.QtCore import (QEasingCurve, QElapsedTimer, QObject, Qt, QTimer,
                            QVariantAnimation, Signal)

import config
from interface.state import AssistantState


@dataclass
class Profile:
    """Visual parameters for one state."""

    primary: tuple          # main glow colour (r, g, b)
    secondary: tuple        # depth colour (r, g, b)
    breath_period: float    # seconds per breathing cycle
    breath_amount: float    # core size change, as a fraction
    glow: float             # outer glow strength, 0..1
    spin: float             # outer ring speed, degrees per second
    inner_spin: float       # inner element speed, degrees per second
    ripples: float = 0.0    # expanding ring visibility, 0..1
    orbiters: float = 0.0   # orbiting inner dots visibility, 0..1 (THINKING)
    rhythm: float = 0.0     # voice-like pulse strength, 0..1 (SPEAKING)


PROFILES = {
    AssistantState.IDLE: Profile(
        config.CYAN, config.ELECTRIC_BLUE,
        breath_period=4.5, breath_amount=0.07, glow=0.55,
        spin=10, inner_spin=-16),
    AssistantState.LISTENING: Profile(
        config.CYAN, config.ELECTRIC_BLUE,
        breath_period=1.3, breath_amount=0.12, glow=0.95,
        spin=38, inner_spin=-60, ripples=1.0),
    # --- Basic placeholders for later phases ---
    AssistantState.THINKING: Profile(
        config.CYAN, config.ELECTRIC_BLUE,
        breath_period=2.2, breath_amount=0.04, glow=0.7,
        spin=24, inner_spin=210, orbiters=1.0),
    AssistantState.SPEAKING: Profile(
        config.CYAN, config.ELECTRIC_BLUE,
        breath_period=2.0, breath_amount=0.03, glow=0.85,
        spin=18, inner_spin=-30, rhythm=1.0),
    AssistantState.ERROR: Profile(
        config.WARNING_RED, config.DARK_RED,
        breath_period=1.1, breath_amount=0.05, glow=1.0,
        spin=4, inner_spin=-4),
}


def _mix(a, b, t):
    if isinstance(a, tuple):
        return tuple(x + (y - x) * t for x, y in zip(a, b))
    return a + (b - a) * t


def _blend(start: Profile, end: Profile, t: float) -> Profile:
    return Profile(**{f.name: _mix(getattr(start, f.name), getattr(end, f.name), t)
                      for f in fields(Profile)})


class Animator(QObject):
    """Drives the frame clock and exposes the values the orb paints."""

    frame = Signal()

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._start = self._target = PROFILES[AssistantState.IDLE]
        self.look = self._target          # blended profile used for painting

        self.breath_phase = 0.0           # radians
        self.spin_angle = 0.0             # degrees
        self.inner_angle = 0.0            # degrees
        self.ripple_phase = 0.0           # 0..1
        self.time = 0.0                   # seconds since start

        self._transition = QVariantAnimation(self)
        self._transition.setStartValue(0.0)
        self._transition.setEndValue(1.0)
        self._transition.setDuration(config.TRANSITION_MS)
        self._transition.setEasingCurve(QEasingCurve.Type.InOutCubic)
        self._transition.valueChanged.connect(self._on_transition)

        # One timer on the GUI thread; no background threads.
        self._clock = QElapsedTimer()
        self._timer = QTimer(self)
        self._timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._timer.timeout.connect(self._tick)

    def start(self) -> None:
        self._clock.start()
        self._timer.start(1000 // config.FPS_IDLE)

    def stop(self) -> None:
        self._timer.stop()
        self._transition.stop()

    def set_state(self, state: AssistantState) -> None:
        self._transition.stop()
        self._start, self._target = self.look, PROFILES[state]
        fps = config.FPS_IDLE if state is AssistantState.IDLE else config.FPS_ACTIVE
        self._timer.setInterval(1000 // fps)
        self._transition.start()

    def _on_transition(self, t: float) -> None:
        self.look = _blend(self._start, self._target, t)

    def _tick(self) -> None:
        # Cap dt so the orb does not leap after the PC wakes from sleep.
        dt = min(self._clock.restart() / 1000.0, 0.1)
        look = self.look
        self.time += dt
        self.breath_phase = (self.breath_phase
                             + dt * math.tau / look.breath_period) % math.tau
        self.spin_angle = (self.spin_angle + dt * look.spin) % 360
        self.inner_angle = (self.inner_angle + dt * look.inner_spin) % 360
        self.ripple_phase = (self.ripple_phase + dt * 0.55) % 1.0
        self.frame.emit()

    @property
    def breath(self) -> float:
        """Current pulse in the range -1..1, including the speaking rhythm."""
        calm = math.sin(self.breath_phase)
        voice = 0.6 * math.sin(self.time * 11.0) + 0.4 * math.sin(self.time * 17.3)
        return calm + (voice - calm) * self.look.rhythm
