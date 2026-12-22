"""Optional system-tray integration for the desktop pet."""

from __future__ import annotations

import math
from collections.abc import Callable
from time import monotonic

from PySide6.QtCore import QObject, QPoint
from PySide6.QtGui import QIcon, QImage, QPainter, QPixmap
from PySide6.QtWidgets import QMenu, QSystemTrayIcon, QWidget

from .menu_controller import MenuController
from .product import PRODUCT_NAME
from .resource_locator import resource_path
from .ui.previews import _ink_bounds


def _icon_from_companion_image(image: QImage) -> QIcon:
    if image.isNull() or not image.hasAlphaChannel():
        return QIcon()
    rgba = image.convertToFormat(QImage.Format.Format_RGBA8888)
    bounds = _ink_bounds(rgba)
    if bounds.isEmpty():
        return QIcon()
    square_size = math.ceil(max(bounds.width(), bounds.height()) / 0.84)
    canvas = QImage(square_size, square_size, QImage.Format.Format_ARGB32_Premultiplied)
    canvas.fill(0)
    painter = QPainter(canvas)
    try:
        painter.drawImage(
            QPoint((square_size - bounds.width()) // 2, (square_size - bounds.height()) // 2),
            image,
            bounds,
        )
    finally:
        painter.end()
    return QIcon(QPixmap.fromImage(canvas))


class TrayController(QObject):
    """Own a tray icon when supported and degrade to safe no-ops otherwise."""

    def __init__(
        self,
        pet_window: QWidget | None,
        menu_controller: MenuController,
        icon: QIcon | None = None,
        parent: QObject | None = None,
        *,
        menu: QMenu | None = None,
        on_activate: Callable[[], None] | None = None,
    ) -> None:
        super().__init__(parent)
        self._pet_window = pet_window
        self._on_activate = on_activate
        self._last_trigger_at = 0.0
        self.menu = menu if menu is not None else menu_controller.create_menu()
        self.available = bool(QSystemTrayIcon.isSystemTrayAvailable())
        self.tray_icon: QSystemTrayIcon | None = None

        if not self.available:
            return

        tray_icon = icon
        if tray_icon is None or tray_icon.isNull():
            tray_icon = QIcon(str(resource_path("app.ico")))
        self.tray_icon = QSystemTrayIcon(tray_icon, self)
        self.tray_icon.setToolTip(PRODUCT_NAME)
        self.tray_icon.setContextMenu(self.menu)
        self.tray_icon.activated.connect(self._activated)

    def show(self) -> bool:
        if self.tray_icon is None:
            return False
        self.tray_icon.show()
        return True

    def hide(self) -> None:
        self.menu.close()
        if self.tray_icon is not None:
            self.tray_icon.hide()

    def show_message(self, title: str, message: str, milliseconds: int = 10_000) -> bool:
        if self.tray_icon is None:
            return False
        self.tray_icon.showMessage(title, message, msecs=milliseconds)
        return True

    def set_companion_icon(self, image: QImage, display_name: str) -> bool:
        if self.tray_icon is None:
            return False
        if image.isNull() and not display_name:
            self.tray_icon.setIcon(QIcon(str(resource_path("app.ico"))))
            self.tray_icon.setToolTip(PRODUCT_NAME)
            return True
        icon = _icon_from_companion_image(image)
        if icon.isNull():
            return False
        self.tray_icon.setIcon(icon)
        self.tray_icon.setToolTip(f"{PRODUCT_NAME} · {display_name}")
        return True

    def _activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason == QSystemTrayIcon.ActivationReason.Trigger:
            self._last_trigger_at = monotonic()
        elif reason == QSystemTrayIcon.ActivationReason.DoubleClick:
            if monotonic() - self._last_trigger_at < 0.4:
                return
        else:
            return
        if self._on_activate is not None:
            self._on_activate()
        elif self._pet_window is not None:
            self._pet_window.show()
            self._pet_window.raise_()
            self._pet_window.activateWindow()
