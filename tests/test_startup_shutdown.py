"""Exercise the app's shutdown paths after the startup atlas is evicted."""

from unittest.mock import Mock

import pytest

from shiyi_desktop_pet import _animation_atlas
from shiyi_desktop_pet.settings import AppSettings

from app_support import _controller


@pytest.mark.parametrize("request_quit", (False, True), ids=("direct", "quit-request"))
def test_ziling_shutdown_hides_before_teardown_without_decoding_atlases(qapp, monkeypatch, request_quit):
    app, store, _, hooks, trays = _controller(qapp, settings=AppSettings(pet_id="ziling"))
    try:
        app.start()
        command = app.multiform.request_form("whiteForm", now_ms=0, hold_form=True, switch_mode="instant")
        app._play_form_request(command, instant=True)
        assert app.multiform.engaged and app.multiform.current_form == "whiteForm"
        assert app.catalog.definition("whiteIdle").layers[0].atlas_id == "main"

        app.catalog.clear_frame_cache()
        cache = app.catalog._atlas_cache
        cache._image("main2")
        cache._image("main3")
        assert "main3" in cache._images and "main" not in cache._images
        assert cache._pixel_count <= _animation_atlas._ATLAS_CACHE_PIXELS
        assert not app.catalog._rendered_frame_cache

        def unexpected_decode(atlas, dimensions):
            pytest.fail(f"shutdown tried to decode atlas {atlas.key}")

        monkeypatch.setattr(_animation_atlas, "_decode_atlas_image", unexpected_decode)
        timers = (
            app.animation_timer, app.gaze_timer, app.wander_timer, app.autonomous_timer,
            app._audio_warmup, app._preview_warmup,
        )
        for timer in timers:
            timer.start()

        save_position = app._save_window_position
        visible_during_position_save = []

        def record_position():
            visible_during_position_save.append(app.window.isVisible())
            save_position()

        def assert_hidden():
            assert not app.window.isVisible() and trays[0].hidden
            assert all(not timer.isActive() for timer in timers)

        save_settings = store.save

        def save_while_hidden(settings):
            assert_hidden()
            save_settings(settings)

        monkeypatch.setattr(store, "save", save_while_hidden)
        quit_loop = Mock(side_effect=assert_hidden)
        close_popover = Mock(wraps=app.ui.close_popover)
        cancel = Mock(wraps=app._hard_cancel_runtime)
        stop_audio = Mock(wraps=app._audio_player.stop)
        clear_audio = Mock(wraps=app._audio_player.clear_cache)
        preload_audio = Mock()
        warm_preview = Mock(wraps=app._pet_snapshot.previews.warm_next)
        monkeypatch.setattr(qapp, "quit", quit_loop)
        monkeypatch.setattr(app.ui, "close_popover", close_popover)
        monkeypatch.setattr(app, "_save_window_position", record_position)
        monkeypatch.setattr(app, "_hard_cancel_runtime", cancel)
        monkeypatch.setattr(app._audio_player, "stop", stop_audio)
        monkeypatch.setattr(app._audio_player, "clear_cache", clear_audio)
        monkeypatch.setattr(app._audio_player, "preload", preload_audio)
        monkeypatch.setattr(app._pet_snapshot.previews, "warm_next", warm_preview)

        if request_quit:
            app.request_quit()
            quit_loop.assert_called_once_with()
            cancel.assert_not_called()
            assert not hooks[0].stopped and not store.saved
            assert close_popover.called and stop_audio.called

        app.shutdown()
        assert_hidden()
        assert visible_during_position_save == [True]
        assert hooks[0].stopped and len(store.saved) == 1
        assert close_popover.called and stop_audio.called
        cancel.assert_called_once_with(show_cleanup=False)
        clear_audio.assert_called_once_with()
        assert not cache._images

        app._audio_warmup.timeout.emit()
        app._preview_warmup.timeout.emit()
        preload_audio.assert_not_called()
        warm_preview.assert_not_called()
        app.shutdown()
        clear_audio.assert_called_once_with()
    finally:
        app.shutdown()
