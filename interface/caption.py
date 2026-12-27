"""A small text bubble beside the orb that shows what was heard."""

from PySide6.QtCore import QPoint, Qt, QTimer
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import QLabel, QVBoxLayout, QWidget

import config

_STYLE = ("QLabel{{background:rgba(6,16,30,225);color:{color};"
          "border:1px solid {border};border-radius:10px;"
          "padding:8px 12px;font-size:14px}}")


class Caption(QWidget):
    """Never takes focus or clicks, and hides itself after a while."""

    def __init__(self, orb: QWidget) -> None:
        super().__init__(None,
                         Qt.WindowType.FramelessWindowHint
                         | Qt.WindowType.WindowStaysOnTopHint
                         | Qt.WindowType.Tool
                         | Qt.WindowType.WindowTransparentForInput
                         | Qt.WindowType.WindowDoesNotAcceptFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.orb = orb
        self.label = QLabel(self)
        self.label.setTextFormat(Qt.TextFormat.PlainText)
        self.label.setWordWrap(True)
        self.label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.label)
        self._hide = QTimer(self)
        self._hide.setSingleShot(True)
        self._hide.timeout.connect(self.hide)

    def show_text(self, text: str, error: bool = False,
                  seconds: float | None = None) -> None:
        if not text:
            return
        self.label.setStyleSheet(_STYLE.format(
            color="#ffd5d8" if error else "#dff8ff",
            border="#c23a46" if error else "#0e7b9c"))
        self.label.setText(text)
        width = min(config.CAPTION_WIDTH,
                    self.label.fontMetrics().horizontalAdvance(text) + 48)
        width = max(width, 140)
        self.setFixedSize(width, self.label.heightForWidth(width))
        self.follow()
        self.show()
        if seconds is None:
            seconds = config.CAPTION_SECONDS * (2 if error else 1)
        self._hide.start(int(seconds * 1000))

    def follow(self) -> None:
        """Sit above the orb, or below it near the top of the screen."""
        orb = self.orb.frameGeometry()
        screen = (QGuiApplication.screenAt(orb.center())
                  or self.orb.screen()
                  or QGuiApplication.primaryScreen())
        if screen is None:
            return
        area = screen.availableGeometry()
        x = orb.center().x() - self.width() // 2
        y = orb.top() - self.height()
        if y < area.top():
            y = orb.bottom()
        x = max(area.left(), min(x, area.right() - self.width()))
        self.move(QPoint(x, y))
