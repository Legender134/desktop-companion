import sys

import pytest
from PySide6.QtCore import QPoint, QRect, QSize, Qt
from PySide6.QtGui import QColor, QImage

from shiyi_desktop_pet.settings import AppSettings, CURRENT_SCHEMA_VERSION, SettingsStore
from shiyi_desktop_pet.ui import theme
from shiyi_desktop_pet.ui.icons import _STROKES, glyph, icon
from shiyi_desktop_pet.ui.placement import place_popover_near_pet, work_area_for
from shiyi_desktop_pet.ui.previews import PetPreviewStore, dominant_color


def solid(width, height, color):
    image = QImage(width, height, QImage.Format.Format_RGBA8888)
    image.fill(QColor(color))
    return image


@pytest.mark.parametrize(("pet", "form", "color"), [
    ("songyu", "default", "#4FD1C5"), ("songyu", "bell", "#AE93FA"),
    ("songyu", "guzheng", "#DFB072"), ("nangongwan", "moonlitRooftop", "#E8B87D"),
    ("ziling", "default", "#C084FC"), ("ziling", "whiteForm", "#95B8D8"),
    ("ziling", "lanternFarewell", "#E6B37A"), ("ziling", "tiannan", "#72B9A6"),
    ("ziling", "amethystDance", "#D98BCB"),
    ("shiyi", "default", "#F59E0B"),
])
def test_form_accents_and_readable_controls(qapp, pet, form, color):
    for mode in ("dark", "light"):
        t = theme.make_theme(mode, pet, form)
        assert t.raw_accent == color
        for background in (t.tint, t.canvas, t.panel, t.elevated):
            assert theme.contrast(t.accent, background) >= 4.5
            assert theme.contrast(t.muted, background) >= 4.5
        assert theme.contrast(t.on_accent, t.accent) >= 4.5


@pytest.mark.parametrize("color", ["#fffef0", "#45cd34", "#1400ac", "#808080"])
def test_third_party_accent_ignores_transparent_edges_and_keeps_contrast(qapp, color):
    image = solid(25, 25, "transparent")
    for x in range(5, 20):
        for y in range(5, 20):
            image.setPixelColor(x, y, QColor(color))
    sampled = dominant_color(image)
    if color == "#45cd34":
        assert 80 <= QColor(sampled).hue() <= 145
    if color == "#808080":
        assert sampled == "#68c4ae"
    for mode in ("dark", "light"):
        t = theme.make_theme(mode, "custom", "new", sampled)
        assert t.raw_accent == sampled
        assert theme.contrast(t.accent, t.tint) >= 4.5


def test_system_and_high_contrast_override(qapp, monkeypatch):
    class Hints:
        def accessibility(self):
            return self
        def contrastPreference(self):
            return self.contrast
        def colorScheme(self):
            return self.scheme

    hints = Hints()
    monkeypatch.setattr(theme, "platform_hints", lambda: hints)
    hints.contrast = Qt.ContrastPreference.NoPreference
    for scheme in (Qt.ColorScheme.Dark, Qt.ColorScheme.Light):
        hints.scheme = scheme
        assert theme.make_theme("system", "shiyi", "default").dark == (scheme == Qt.ColorScheme.Dark)
    hints.contrast = Qt.ContrastPreference.HighContrast
    t = theme.make_theme("dark", "shiyi", "default")
    assert t.high_contrast and t.canvas == qapp.palette().window().color().name()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows appearance preferences")
def test_unknown_qt_scheme_reads_windows_preference(qapp, monkeypatch):
    import winreg
    class Unknown:
        def colorScheme(self):
            return Qt.ColorScheme.Unknown
    from contextlib import nullcontext
    monkeypatch.setattr(theme, "platform_hints", lambda: Unknown())
    monkeypatch.setattr(winreg, "OpenKey", lambda *_: nullcontext(1))
    for flag in (0, 1):
        monkeypatch.setattr(winreg, "QueryValueEx", lambda *_: (flag, 4))
        assert theme.system_is_dark() == (flag == 0)


@pytest.mark.parametrize("dpr", [1., 1.25, 2.])
def test_all_line_icons_have_ink_and_dpr_specific_cache(qapp, dpr):
    for name in _STROKES:
        pix = glyph(name, "#aabbcc", 20, dpr)
        assert pix.cacheKey() == glyph(name, "#aabbcc", 20, dpr).cacheKey()
        assert pix.size() == QSize(round(20*dpr), round(20*dpr))
        assert pix.devicePixelRatioF() == dpr
        rgba = pix.toImage().convertToFormat(QImage.Format.Format_RGBA8888)
        assert any(rgba.constBits()[3::4]) and rgba.pixelColor(0, 0).alpha() == 0
        requested = icon(name, "#aabbcc").pixmap(QSize(20, 20), dpr)
        assert requested.devicePixelRatioF() == dpr


def test_capture_trims_only_transparency_and_detaches_from_input():
    original = solid(300, 300, "transparent")
    for y in range(20, 280):
        for x in range(80, 200):
            original.setPixelColor(x, y, QColor("#ea3344" if y < 150 else "#2244cc"))
    store = PetPreviewStore()
    store.capture("new", original)
    store.capture("empty", QImage())
    store.capture("invisible", solid(20, 20, "transparent"))
    original.fill(0)
    preview = store.get("new")
    assert preview.figure.width() * preview.figure.height() <= 26_000
    assert abs(preview.figure.width()/preview.figure.height() - 120/260) < .01
    assert preview.figure.pixelColor(2, preview.figure.height()-1).blue() > 150
    assert preview.avatar.pixelColor(2, 20).red() > 150
    assert store.get("invisible") is store.get("empty") is None
    assert store.byte_count == preview.figure.sizeInBytes() + preview.avatar.sizeInBytes()


@pytest.mark.parametrize("area", [
    QRect(-1600, -120, 1530, 900), QRect(-1600, -64, 1600, 844),
    QRect(-1500, -120, 1500, 900), QRect(-1600, -120, 1600, 830),
])
def test_negative_work_area_and_taskbar_edges(area):
    body = QRect(area.right()-240, area.top()+60, 180, 220)
    pop = place_popover_near_pet(body, body.center(), QSize(326, 525), [area, QRect(0, 0, 1920, 1080)])
    assert area.contains(pop)
    assert pop.right() < body.left()
    assert not pop.intersects(body)


def test_mixed_dpi_gap_uses_largest_body_intersection_and_nearest_if_body_offscreen():
    screens = [QRect(-1200, 0, 1060, 760), QRect(0, 130, 1440, 900)]
    body = QRect(-180, 250, 300, 240)
    gap = QPoint(-62, 280)
    assert work_area_for(body, gap, screens) == screens[1]
    assert screens[1].contains(place_popover_near_pet(body, gap, QSize(326, 490), screens))
    assert work_area_for(QRect(-125, -100, 10, 10), QPoint(-130, 180), screens) == screens[0]


def test_small_work_area_reflows_height_and_uses_vertical_side_if_needed():
    area = QRect(0, 0, 420, 480)
    body = QRect(90, 36, 240, 110)
    pop = place_popover_near_pet(body, body.center(), QSize(326, 160), [area])
    assert pop.top() > body.bottom()
    assert area.contains(place_popover_near_pet(body, body.center(), QSize(600, 600), [area]))


def test_short_work_area_scrolls_in_the_space_below_the_pet():
    area, body = QRect(0, 0, 800, 480), QRect(180, 8, 440, 310)
    pop = place_popover_near_pet(body, body.center(), QSize(326, 450), [area])
    assert area.contains(pop) and pop.top() > body.bottom()
    assert 110 <= pop.height() < 450


@pytest.mark.parametrize("stored,expected", [("", "system"), ("ui_theme=light", "light"), ("ui_theme=garbage", "system")])
def test_schema_seven_ini_compatibility_and_theme_roundtrip(tmp_path, stored, expected):
    store = SettingsStore(tmp_path / "settings.ini")
    store.path.write_text(f"[settings]\nschema_version=7\npet_id=songyu\nscale_percent=125\n{stored}\n", encoding="utf-8")
    loaded = store.load()
    assert (loaded.pet_id, loaded.scale_percent, loaded.ui_theme) == ("songyu", 125, expected)
    for value in ("dark", "light", "system"):
        store.save(AppSettings(ui_theme=value))
        assert store.load().ui_theme == value
        assert store.load().schema_version == CURRENT_SCHEMA_VERSION == 11
