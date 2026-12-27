"""Assistant state management.

This is the single source of truth for what JARVIS is doing. Future modules
(wake word, speech, Ollama) only need to call ``StateManager.set_state``; the
orb reacts through the ``state_changed`` signal.
"""

from enum import Enum, auto

from PySide6.QtCore import QObject, Signal


class AssistantState(Enum):
    IDLE = auto()
    LISTENING = auto()
    THINKING = auto()
    SPEAKING = auto()
    ERROR = auto()


class StateManager(QObject):
    """Holds the current state and announces changes."""

    state_changed = Signal(object)  # AssistantState

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._state = AssistantState.IDLE

    @property
    def state(self) -> AssistantState:
        return self._state

    def set_state(self, state: AssistantState) -> None:
        if not isinstance(state, AssistantState):
            raise TypeError(f"Expected AssistantState, got {state!r}")
        if state is self._state:
            return
        self._state = state
        self.state_changed.emit(state)
