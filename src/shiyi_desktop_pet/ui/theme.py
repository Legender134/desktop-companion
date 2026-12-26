"""Local palettes, accessible accent ink and Windows appearance integration."""

from dataclasses import dataclass
from functools import lru_cache
import ctypes
import os
from pathlib import Path
import sys

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QFontDatabase, QGuiApplication, QPalette


PET_ACCENTS = {
    "nangongwan3d": {"default": "#B577A9"},
    "songyu": {"default": "#4FD1C5", "bell": "#AE93FA", "guzheng": "#DFB072"},
    "nangongwan": {"default": "#7AA2F7", "moonlitRooftop": "#E8B87D"},
    "ziling": {
        "default": "#C084FC",
        "whiteForm": "#95B8D8",
        "lanternFarewell": "#E6B37A",
        "tiannan": "#72B9A6",
        "amethystDance": "#D98BCB",
    },
    "shiyi": {"default": "#F59E0B"},
}
THEME_OPTIONS = (("system", "跟随系统"), ("dark", "松烟深"), ("light", "月白浅"))


def blend(base: str, tint: str, amount: float) -> str:
    a, b = QColor(base), QColor(tint)
    return QColor(*(round(i + (j - i) * amount)
                    for i, j in zip(a.getRgb()[:3], b.getRgb()[:3]))).name()


def _luminance(color: str) -> float:
    rgb = [n / 255 for n in QColor(color).getRgb()[:3]]
    linear = [v / 12.92 if v <= .04045 else ((v + .055) / 1.055) ** 2.4 for v in rgb]
    return sum(a*b for a, b in zip(linear, (.2126, .7152, .0722)))


def contrast(a: str, b: str) -> float:
    high, low = sorted((_luminance(a), _luminance(b)), reverse=True)
    return (high + .05) / (low + .05)


def accessible_ink(color: str, surface: str) -> str:
    end = max(("#000000", "#ffffff"), key=lambda c: contrast(c, surface))
    for step in range(21):
        candidate = blend(color, end, step / 20)
        if contrast(candidate, surface) >= 4.5:
            return candidate
    return end


def accessible_fill(color: str, surface: str) -> str:
    """Pick the brightest shade from color toward dark ink with >= 3.0 UI contrast on light surfaces."""
    end = max(("#000000", "#ffffff"), key=lambda c: contrast(c, surface))
    for step in range(21):
        candidate = blend(color, end, step / 20)
        if contrast(candidate, surface) >= 3.0:
            return candidate
    return end


def platform_hints():
    # Keep the PySide parent wrapper alive for its borrowed accessibility object.
    app = QGuiApplication.instance()
    if not hasattr(app, "_companion_style_hints"):
        app._companion_style_hints = app.styleHints()
    return app._companion_style_hints


def prepare_surface_fonts():
    # The Windows offscreen QPA backend has no platform font database. Use
    # installed fonts for the same typography as the native Windows backend.
    if (sys.platform == "win32" and QGuiApplication.platformName() == "offscreen"
            and not QFontDatabase.families()):
        folder = Path(os.environ.get("SystemRoot", "C:/Windows")) / "Fonts"
        for name in ("msyh.ttc", "msyhbd.ttc", "simsun.ttc"):
            QFontDatabase.addApplicationFont(str(folder / name))


def system_is_dark() -> bool:
    hints = platform_hints()
    scheme = hints.colorScheme()
    if scheme != Qt.ColorScheme.Unknown:
        return scheme == Qt.ColorScheme.Dark
    if sys.platform == "win32":
        import winreg
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                                r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize") as key:
                return not winreg.QueryValueEx(key, "AppsUseLightTheme")[0]
        except OSError:
            pass
    return QGuiApplication.palette().window().color().lightness() < 128


def reduced_motion() -> bool:
    if sys.platform == "win32":
        enabled = ctypes.c_int()
        try:
            if ctypes.windll.user32.SystemParametersInfoW(0x1042, 0, ctypes.byref(enabled), 0):
                return not bool(enabled.value)
        except (AttributeError, OSError):
            pass
    return False


@dataclass(frozen=True, slots=True)
class Theme:
    dark: bool
    high_contrast: bool
    canvas: str
    panel: str
    elevated: str
    line: str
    text: str
    muted: str
    raw_accent: str
    accent: str
    tint: str
    on_accent: str
    accent_fill: str
    on_accent_fill: str
    disabled_text: str
    disabled_tint: str
    warning: str
    danger_fg: str
    danger_bg: str
    danger_line: str
    armed_fg: str
    armed_bg: str
    armed_line: str
    warning_bg: str
    warning_line: str
    success: str
    info: str
    error: str


# Status-label tones. Each maps to a QLabel[role=...] rule in stylesheet().
STATUS_TONES = ("success", "info", "warning", "error")


def _semantic_colors(dark: bool) -> dict[str, str]:
    if dark:
        return dict(danger_fg="#ffb4ab", danger_bg="#3a2224", danger_line="#7a3b40",
                    armed_fg="#fff5f4", armed_bg="#8c2d32", armed_line="#ff8980",
                    warning="#efc582", warning_bg="#2b2b25", warning_line="#766346",
                    success="#8fd6a6", info="#9cc9e8", error="#ffb4ab")
    return dict(danger_fg="#a62626", danger_bg="#fcebea", danger_line="#e0a8a5",
                armed_fg="#ffffff", armed_bg="#b4232a", armed_line="#8a181e",
                warning="#835112", warning_bg="#f8efe0", warning_line="#c49c66",
                success="#2f6b3f", info="#2d5f86", error="#a62626")


def make_theme(mode: str, pet_id: str, form: str, sampled: str = "#68c4ae") -> Theme:
    colors = PET_ACCENTS.get(pet_id, {})
    raw = colors.get(form, colors.get("default", sampled))
    hints = platform_hints().accessibility()
    if hints.contrastPreference() == Qt.ContrastPreference.HighContrast:
        pal = QGuiApplication.palette()
        def role(which):
            return pal.color(which).name()
        r = QPalette.ColorRole
        return _high_contrast_theme(role(r.Window), role(r.WindowText), role(r.Highlight),
                                    role(r.Button), role(r.HighlightedText))
    dark = system_is_dark() if mode == "system" else mode == "dark"
    return resolve_theme(dark, raw)


@lru_cache(maxsize=16)
def _high_contrast_theme(bg, fg, hl, button, highlighted_text):
    dark = _luminance(bg) < .3
    colors = _semantic_colors(dark)
    colors.update(danger_line=colors["danger_fg"], armed_line=colors["armed_fg"],
                  warning_line=colors["warning"])
    return Theme(dark, True, bg, bg, button, fg, fg, fg,
                 hl, accessible_ink(hl, bg), bg, highlighted_text,
                 hl, highlighted_text, fg, bg, **colors)


@lru_cache(maxsize=128)
def resolve_theme(dark: bool, raw: str) -> Theme:
    """Cache only resolved inputs so system and palette changes stay live."""
    if dark:
        canvas, panel, raised, line = "#161e20", "#1d282b", "#273336", "#394549"
        text, muted = "#edf3ef", "#adbfbd"
    else:
        canvas, panel, raised, line = "#f5f3ed", "#fffdf8", "#ebe9e1", "#d6d6cb"
        text, muted = "#23332f", "#52635d"
    tint = blend(raised, raw, .12 if dark else .16)
    ink = accessible_ink(raw, tint)
    on_ink = max(("#101c1b", "#ffffff"), key=lambda c: contrast(c, ink))
    if dark:
        fill, on_fill = ink, on_ink
    else:
        fill = accessible_fill(raw, panel)
        on_fill = max(("#101c1b", "#ffffff"), key=lambda c: contrast(c, fill))
        if contrast(on_fill, fill) < 4.5:
            fill, on_fill = ink, on_ink
    disabled_text = blend(panel, muted, .52)
    disabled_tint = blend(panel, raw, .08 if dark else .10)
    return Theme(dark, False, canvas, panel, raised, line, text, muted, raw, ink, tint, on_ink,
                 fill, on_fill, disabled_text, disabled_tint, **_semantic_colors(dark))


def apply_native_frame(widget, theme: Theme) -> None:
    if sys.platform != "win32" or QGuiApplication.platformName() != "windows":
        return
    try:
        setter = ctypes.windll.dwmapi.DwmSetWindowAttribute
        handle = ctypes.c_void_p(int(widget.winId()))
        # Dark caption, rounded corners and a COLORREF border on supported builds.
        rgb = QColor(theme.line)
        border = rgb.red() | (rgb.green() << 8) | (rgb.blue() << 16)
        for attribute, value in ((20, int(theme.dark)), (33, 0 if theme.high_contrast else 2),
                                 (34, 0xffffffff if theme.high_contrast else border)):
            data = ctypes.c_uint32(value)
            setter(handle, attribute, ctypes.byref(data), ctypes.sizeof(data))
    except (AttributeError, OSError):
        pass


def combo_box_stylesheet(t: Theme) -> str:
    return f"""
    QComboBox {{ color: {t.text}; background-color: {t.canvas}; border: 1px solid {t.line};
        border-radius: 6px; padding: 4px 6px; selection-background-color: {t.accent};
        selection-color: {t.on_accent}; }}
    QComboBox:hover {{ border-color: {t.muted}; }}
    QComboBox:focus {{ border-color: {t.accent}; }}
    QComboBox:disabled {{ color: {t.muted}; background-color: {t.elevated}; border-color: {t.line}; }}
    QComboBox QAbstractItemView {{ color: {t.text}; background-color: {t.panel};
        border: 1px solid {t.line}; selection-background-color: {t.accent};
        selection-color: {t.on_accent}; }}
    """


def stylesheet(t: Theme) -> str:
    # System font family fallback is intentional for systems without YaHei.
    muted_line = blend(t.canvas, t.line, 0.55)
    return f"""
    QWidget {{ color: {t.text}; font-family: 'Microsoft YaHei UI', 'Microsoft YaHei', sans-serif; font-size: 13px; }}
    QWidget#hub, QWidget#page, QWidget#pageViewport {{ background: {t.canvas}; }}
    QWidget#rail, QFrame[role="surface"] {{ background: {t.panel}; }}
    QWidget#rail {{ border-right: 1px solid {t.line}; }}
    QFrame[role="surface"] {{ border: 1px solid {t.line}; border-radius: 10px; }}
    QFrame[role="segmentTrack"] {{ background: {t.canvas}; border: 1px solid {t.line}; border-radius: 7px; }}
    QFrame[role="segmentTrack"]:disabled {{ border-color: {muted_line}; }}
    QFrame#releaseBox {{ background: {t.canvas}; border: 1px solid {t.line}; border-radius: 8px; }}
    QLabel {{ background: transparent; border: none; }}
    QLabel[role="title"] {{ font-size: 23px; font-weight: 700; }}
    QLabel[role="name"] {{ font-size: 27px; font-family: 'SimSun', 'Microsoft YaHei UI'; font-weight: 700; }}
    QLabel[role="heading"] {{ font-size: 15px; font-weight: 700; }}
    QLabel[role="metric"] {{ font-size: 15px; font-weight: 700; }}
    QLabel[role="hudTitle"] {{ font-size: 13px; font-weight: 700; }}
    QLabel[role="hudMetric"] {{ font-size: 14px; font-weight: 700; }}
    QLabel[role="caption"] {{ color: {t.muted}; font-size: 12px; }}
    QLabel[role="tag"] {{ color: {t.accent}; background: {t.tint}; border-radius: 5px; padding: 2px 7px; font-size: 12px; }}
    QLabel[role="accent"] {{ color: {t.accent}; font-size: 12px; font-weight: 600; }}
    QLabel[role="warning"] {{ color: {t.warning}; }}
    QLabel[role="success"] {{ color: {t.success}; }}
    QLabel[role="info"] {{ color: {t.info}; }}
    QLabel[role="error"] {{ color: {t.error}; }}
    QLabel[whisperState="armed"] {{ color: {t.danger_fg}; background: {t.danger_bg}; font-size: 12px;
        padding: 2px 5px; border-radius: 4px; }}
    QFrame[role="rule"] {{ background: {t.line}; border: none; }}
    QPushButton {{ border: 1px solid transparent; border-radius: 6px; padding: 4px 8px; background: {t.elevated}; }}
    QPushButton:hover {{ background: {t.tint}; border-color: {t.line}; }}
    QPushButton:pressed, QPushButton:checked {{ background: {t.tint}; color: {t.accent}; border-color: {t.accent}; }}
    QPushButton[role="primary"] {{ background: {t.accent}; color: {t.on_accent}; font-weight: 600; }}
    QPushButton[role="primary"]:hover {{ border-color: {t.text}; }}
    QPushButton[role="quiet"], QPushButton[role="nav"] {{ background: transparent; }}
    QPushButton[role="quiet"]:hover, QPushButton[role="nav"]:hover {{ background: {t.elevated}; }}
    QPushButton[role="nav"] {{ text-align: left; padding: 9px 8px 9px 9px; border: 1px solid transparent;
        border-left: 3px solid transparent; border-radius: 6px; }}
    QPushButton[role="nav"]:checked {{ background: {t.tint}; color: {t.accent}; font-weight: 600;
        border: 1px solid transparent; border-left: 3px solid {t.accent}; }}
    QPushButton[role="nav"][compact="true"] {{ text-align: center; padding: 8px 4px; }}
    QPushButton[role="quiet"][compact="true"] {{ text-align: center; padding: 6px 4px; }}
    QPushButton[role="quiet"]:checked {{ background: {t.tint}; color: {t.accent}; border-color: {t.accent}; }}
    QPushButton[role="segment"] {{ background: transparent; border: 1px solid transparent; border-radius: 5px; padding: 4px 8px; }}
    QPushButton[role="segment"]:hover {{ background: {t.elevated}; border-color: transparent; }}
    QPushButton[role="segment"]:checked {{ background: {t.accent_fill}; color: {t.on_accent_fill}; font-weight: 600;
        border: 1px solid transparent; }}
    QPushButton[role="warningAction"] {{ color: {t.warning}; text-align: left; }}
    QPushButton[role="burstAudio"] {{ color: {t.muted}; background: {t.elevated}; font-size: 12px;
        text-align: left; padding: 2px 24px 2px 6px; }}
    QPushButton[role="burstAudio"]:hover, QPushButton[role="burstAudio"]:checked {{ color: {t.accent}; background: {t.tint}; }}
    QPushButton[role="resourcePill"] {{ color: {t.muted}; background: {t.elevated}; font-size: 12px; }}
    QPushButton[role="resourcePill"]:hover, QPushButton[role="resourcePill"]:checked {{ color: {t.accent}; background: {t.tint}; }}
    QPushButton:focus {{ border: 2px solid {t.accent}; }}
    QPushButton:checked:focus {{ border: 2px solid {t.text}; }}
    QPushButton[role="nav"]:focus {{ border: 1px solid {t.text}; border-left: 3px solid {t.accent}; }}
    QPushButton[role="segment"]:focus {{ border: 2px solid {t.text}; }}
    QPushButton:disabled {{ color: {t.disabled_text}; background: {t.canvas}; border-color: transparent; }}
    QPushButton:disabled:checked {{ color: {t.disabled_text}; background: {t.disabled_tint}; border-color: {muted_line}; }}
    QPushButton[role="segment"]:disabled {{ color: {t.disabled_text}; background: transparent; border-color: transparent; }}
    QPushButton[role="segment"]:disabled:checked {{ color: {t.disabled_text}; background: {t.disabled_tint};
        border: 1px solid {muted_line}; font-weight: 400; }}
    QPushButton[soundFlash="true"] {{ border-color: {t.warning}; background: {t.warning_bg}; }}
    QPushButton[armed="true"], QPushButton[armed="true"]:hover, QPushButton[armed="true"]:focus {{
        color: {t.armed_fg}; background: {t.armed_bg}; border: 1px solid {t.armed_line}; }}
    QScrollArea, QScrollArea > QWidget > QWidget {{ background: transparent; border: none; }}
    QScrollBar:vertical {{ width: 6px; background: transparent; margin: 2px 0; }}
    QScrollBar:vertical:hover {{ width: 10px; }}
    QScrollBar::handle:vertical {{ background: {t.line}; min-height: 20px; border-radius: 3px; }}
    QScrollBar::handle:vertical:hover {{ background: {t.muted}; }}
    QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0px; }}
    QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{ background: transparent; }}
    QMenu {{ background: {t.panel}; color: {t.text}; border: 1px solid {t.line}; border-radius: 9px; padding: 5px; }}
    QMenu::item {{ padding: 6px 24px 6px 10px; border-radius: 5px; }}
    QMenu::item:selected {{ background: {t.tint}; color: {t.accent}; }}
    QMenu::item:disabled {{ color: {t.muted}; }}
    QMenu::separator {{ height: 1px; background: {t.line}; margin: 4px 8px; }}
    {combo_box_stylesheet(t)}
    QLineEdit, QPlainTextEdit, QSpinBox {{ background: {t.canvas}; color: {t.text}; border: 1px solid {t.line};
        border-radius: 6px; padding: 6px 8px; selection-background-color: {t.accent};
        selection-color: {t.on_accent}; }}
    QLineEdit[role="infoField"] {{ background: {t.elevated}; color: {t.muted}; border: 1px solid {muted_line};
        padding: 4px 8px; }}
    QSpinBox {{ padding: 3px 6px; }}
    QLineEdit:focus, QPlainTextEdit:focus, QSpinBox:focus {{ border-color: {t.accent}; }}
    QLineEdit:disabled, QPlainTextEdit:disabled, QSpinBox:disabled {{ color: {t.disabled_text}; background: {t.elevated}; }}
    QSlider::groove:horizontal {{ height: 4px; border-radius: 2px; background: {t.line}; }}
    QSlider::sub-page:horizontal {{ background: {t.accent_fill}; border-radius: 2px; }}
    QSlider::handle:horizontal {{
        background: {t.accent_fill}; width: 12px; height: 12px; margin: -5px 0; border-radius: 7px;
        border: 1px solid {t.panel};
    }}
    QSlider::handle:horizontal:focus, QSlider::handle:horizontal:hover {{ border-color: {t.text}; }}
    QToolTip {{ background: {t.panel}; color: {t.text}; border: 1px solid {t.line};
        border-radius: 6px; padding: 6px 8px; font-size: 12px; }}
    QProgressBar {{ background: {t.canvas}; border: 1px solid {t.line}; border-radius: 5px;
        text-align: center; color: {t.text}; min-height: 16px; max-height: 16px; font-size: 12px; }}
    QProgressBar::chunk {{ background: {t.accent_fill}; border-radius: 4px; }}
    """
