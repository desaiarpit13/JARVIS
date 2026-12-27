"""The floating orb window: painting and user interaction.

Everything is drawn with QPainter; there are no image assets. All sizes are
fractions of the orb radius, so changing ``config.ORB_SIZE`` rescales cleanly.
"""

import math

from PySide6.QtCore import (QEasingCurve, QPoint, QPointF, QPropertyAnimation,
                            QRectF, Qt, Signal)
from PySide6.QtGui import (QAction, QColor, QGuiApplication, QPainter, QPen,
                           QRadialGradient, QRegion)
from PySide6.QtWidgets import QApplication, QMenu, QMessageBox, QWidget

import config
from interface.animations import Animator
from interface.state import AssistantState, StateManager

WHITE = (235, 253, 255)


def _color(rgb, alpha: float = 1.0) -> QColor:
    return QColor(int(rgb[0]), int(rgb[1]), int(rgb[2]),
                  max(0, min(255, int(alpha * 255))))


class OrbWidget(QWidget):
    """Frameless, transparent, always-on-top orb."""

    clicked = Signal()   # left click that was not a drag
    moved = Signal()     # so the caption can follow

    def __init__(self, states: StateManager) -> None:
        super().__init__(None,
                         Qt.WindowType.FramelessWindowHint
                         | Qt.WindowType.WindowStaysOnTopHint
                         | Qt.WindowType.Tool)   # Tool = no taskbar button
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setWindowTitle(config.APP_NAME)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setFixedSize(config.ORB_SIZE, config.ORB_SIZE)
        # Corners outside the circle pass clicks through to the app beneath.
        self.setMask(QRegion(self.rect(), QRegion.RegionType.Ellipse))

        self._press_pos: QPoint | None = None
        self._drag_offset = QPoint()
        self._dragging = False
        self._hands_free_getter = None
        self._hands_free_setter = None

        self.animator = Animator(self)
        self.animator.frame.connect(self.update)
        states.state_changed.connect(self.animator.set_state)

        self._fade = QPropertyAnimation(self, b"windowOpacity", self)
        self._fade.setDuration(config.FADE_IN_MS)
        self._fade.setStartValue(0.0)
        self._fade.setEndValue(1.0)
        self._fade.setEasingCurve(QEasingCurve.Type.OutCubic)

    # ----- lifecycle -----------------------------------------------------

    def show_on_desktop(self) -> None:
        screen = QGuiApplication.primaryScreen()
        if screen is not None:
            area = screen.availableGeometry()
            self.move(area.right() - self.width() - config.SCREEN_MARGIN,
                      area.bottom() - self.height() - config.SCREEN_MARGIN)
        self.setWindowOpacity(0.0)
        self.show()
        self.activateWindow()   # so ESC works straight away
        self.animator.start()
        self._fade.start()

    def closeEvent(self, event) -> None:
        self.animator.stop()
        super().closeEvent(event)
        QApplication.quit()

    def moveEvent(self, event) -> None:
        super().moveEvent(event)
        self.moved.emit()

    # ----- interaction ---------------------------------------------------

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._press_pos = event.globalPosition().toPoint()
            self._drag_offset = self._press_pos - self.pos()
            self._dragging = False
            event.accept()

    def mouseMoveEvent(self, event) -> None:
        if self._press_pos is None:
            return
        pos = event.globalPosition().toPoint()
        # A small movement threshold separates a click from a drag.
        if (not self._dragging and (pos - self._press_pos).manhattanLength()
                >= QApplication.startDragDistance()):
            self._dragging = True
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
        if self._dragging:
            self.move(pos - self._drag_offset)

    def mouseReleaseEvent(self, event) -> None:
        if event.button() != Qt.MouseButton.LeftButton or self._press_pos is None:
            return
        if not self._dragging:
            self.clicked.emit()
        self._press_pos = None
        self._dragging = False
        self.unsetCursor()

    def mouseDoubleClickEvent(self, event) -> None:
        self.mousePressEvent(event)   # fast clicks still toggle each time

    def keyPressEvent(self, event) -> None:
        if event.key() == Qt.Key.Key_Escape:
            self.close()
        else:
            super().keyPressEvent(event)

    def contextMenuEvent(self, event) -> None:
        self._press_pos = None
        self.build_menu().exec(event.globalPos())

    def set_hands_free_toggle(self, getter, setter) -> None:
        """Connect a checkable 'Hands-free' toggle in the right-click menu."""
        self._hands_free_getter = getter
        self._hands_free_setter = setter

    def build_menu(self) -> QMenu:
        menu = QMenu(self)
        menu.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        menu.setStyleSheet(
            "QMenu{background:#08121f;color:#cfeff7;border:1px solid #0e5a73;"
            "padding:4px}"
            "QMenu::item{padding:6px 24px}"
            "QMenu::item:selected{background:#0e3d55}")
        if self._hands_free_getter is not None and self._hands_free_setter is not None:
            hf = QAction("Hands-free ('Hey Jarvis')", menu)
            hf.setCheckable(True)
            hf.setChecked(bool(self._hands_free_getter()))
            hf.toggled.connect(self._hands_free_setter)
            menu.addAction(hf)
            menu.addSeparator()
        settings = QAction("Settings", menu)
        settings.triggered.connect(self._show_settings_placeholder)
        leave = QAction("Exit", menu)
        leave.triggered.connect(self.close)
        menu.addAction(settings)
        menu.addSeparator()
        menu.addAction(leave)
        return menu

    def _show_settings_placeholder(self) -> None:
        box = QMessageBox(self)
        box.setWindowTitle(f"{config.APP_NAME} Settings")
        box.setText("Settings will arrive in a later phase.\n"
                    "For now, edit config.py.")
        box.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint)
        box.exec()

    # ----- painting ------------------------------------------------------

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        try:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            radius = min(self.width(), self.height()) / 2
            painter.translate(self.width() / 2, self.height() / 2)
            look, breath = self.animator.look, self.animator.breath

            self._draw_glow(painter, radius, look, breath)
            self._draw_backdrop(painter, radius)
            self._draw_ripples(painter, radius, look)
            self._draw_rings(painter, radius, look)
            self._draw_orbiters(painter, radius, look)
            self._draw_core(painter, radius, look, breath)
        finally:
            painter.end()

    def _disc(self, painter, r, gradient) -> None:
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(gradient)
        painter.drawEllipse(QPointF(0, 0), r, r)

    def _draw_glow(self, painter, radius, look, breath) -> None:
        strength = look.glow * (0.85 + 0.15 * breath)
        g = QRadialGradient(QPointF(0, 0), radius * 0.98)
        g.setColorAt(0.0, _color(look.primary, 0.45 * strength))
        g.setColorAt(0.45, _color(look.secondary, 0.34 * strength))
        g.setColorAt(0.75, _color(look.secondary, 0.11 * strength))
        g.setColorAt(1.0, _color(look.secondary, 0.0))
        self._disc(painter, radius * 0.98, g)

    def _draw_backdrop(self, painter, radius) -> None:
        # Soft dark disc so the rings stay readable over light windows.
        g = QRadialGradient(QPointF(0, 0), radius * 0.80)
        g.setColorAt(0.0, _color(config.DEEP_NAVY, 0.90))
        g.setColorAt(0.78, _color(config.DEEP_NAVY, 0.72))
        g.setColorAt(1.0, _color(config.DEEP_NAVY, 0.0))
        self._disc(painter, radius * 0.80, g)

    def _draw_ripples(self, painter, radius, look) -> None:
        if look.ripples < 0.01:
            return
        painter.setBrush(Qt.BrushStyle.NoBrush)
        for i in range(3):
            p = (self.animator.ripple_phase * 1.6 + i / 3) % 1.0
            r = radius * (0.36 + 0.60 * p)
            alpha = look.ripples * min(1.0, p * 5) * (1.0 - p) ** 0.7
            painter.setPen(QPen(_color(look.primary, alpha), 1.5 + 3.0 * (1 - p)))
            painter.drawEllipse(QPointF(0, 0), r, r)

    def _arcs(self, painter, r, angle, spans, color, width) -> None:
        """Draw arcs given as (start, length) in degrees, rotated by angle."""
        pen = QPen(color, width)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        rect = QRectF(-r, -r, r * 2, r * 2)
        for start, length in spans:
            painter.drawArc(rect, int((start - angle) * 16), int(length * 16))

    def _draw_rings(self, painter, radius, look) -> None:
        spin, inner = self.animator.spin_angle, self.animator.inner_angle

        # Outer segmented ring
        self._arcs(painter, radius * 0.70, spin,
                   ((0, 100), (130, 55), (215, 105)),
                   _color(look.primary, 0.75), 2.2)
        # Hairline full circle
        self._arcs(painter, radius * 0.63, 0, ((0, 360),),
                   _color(look.secondary, 0.55), 1.0)
        # Tick marks, counter-rotating
        painter.save()
        painter.rotate(-spin * 0.7)
        painter.setPen(QPen(_color(look.primary, 0.45), 1.4))
        for i in range(48):
            long_tick = i % 4 == 0
            painter.drawLine(QPointF(0, -radius * 0.55),
                             QPointF(0, -radius * (0.595 if long_tick else 0.575)))
            painter.rotate(7.5)
        painter.restore()
        # Inner arcs
        self._arcs(painter, radius * 0.47, inner, ((20, 120), (200, 70)),
                   _color(look.secondary, 0.95), 3.0)
        self._arcs(painter, radius * 0.41, -inner * 1.3, ((0, 60), (180, 60)),
                   _color(look.primary, 0.65), 1.5)

    def _draw_orbiters(self, painter, radius, look) -> None:
        if look.orbiters < 0.01:
            return
        painter.setPen(Qt.PenStyle.NoPen)
        for i in range(3):
            a = math.radians(self.animator.inner_angle * 1.4 + i * 120)
            painter.setBrush(_color(WHITE, look.orbiters))
            painter.drawEllipse(QPointF(math.cos(a) * radius * 0.47,
                                        math.sin(a) * radius * 0.47), 3.2, 3.2)

    def _draw_core(self, painter, radius, look, breath) -> None:
        r = radius * 0.29 * (1.0 + look.breath_amount * breath)

        halo = QRadialGradient(QPointF(0, 0), r * 1.45)
        halo.setColorAt(0.55, _color(look.primary, 0.55 * look.glow))
        halo.setColorAt(1.0, _color(look.primary, 0.0))
        self._disc(painter, r * 1.45, halo)

        sphere = QRadialGradient(QPointF(0, 0), r, QPointF(-r * 0.2, -r * 0.25))
        sphere.setColorAt(0.0, _color(WHITE))
        sphere.setColorAt(0.28, _color(look.primary))
        sphere.setColorAt(0.72, _color(look.secondary))
        sphere.setColorAt(1.0, _color(config.DEEP_NAVY, 0.95))
        self._disc(painter, r, sphere)

        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(_color(look.primary, 0.9), 1.4))
        painter.drawEllipse(QPointF(0, 0), r, r)
        painter.setPen(QPen(_color(WHITE, 0.30), 1.0))
        painter.drawEllipse(QPointF(0, 0), r * 0.62, r * 0.62)
