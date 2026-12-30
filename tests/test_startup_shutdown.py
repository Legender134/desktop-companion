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


@pytest.mark.parametrize("request_quit", (False, True))
def test_shutdown_signals_decode_workers_before_window_release(qapp, monkeypatch, request_quit):
    app, *_ = _controller(qapp)
    monkeypatch.setattr(qapp, "quit", Mock())
    resources = app.render_resources
    release = app.window.release_render_buffers
    signalled = []

    def release_window():
        signalled.append((resources._ordinary._closed, resources._strips._closed))
        release()

    monkeypatch.setattr(app.window, "release_render_buffers", release_window)
    try:
        app.start()
        if request_quit:
            app.request_quit()
        app.shutdown()
        assert signalled == [(True, True)]
        assert app._shutdown_complete
    finally:
        app.shutdown()


@pytest.mark.parametrize("phase", ["begin_close", "finish_close"])
def test_v17_pet_failure_isolated_and_only_unfinished_close_retried(qapp, monkeypatch, phase):
    app, store, _, hooks, _ = _controller(qapp)
    first = app.primary_instance
    second = app.spawn_pet(first.pet_id, instance_id="p_a2")
    app.start()
    store.saved.clear()
    successful = Mock(wraps=getattr(second, phase))
    monkeypatch.setattr(second, phase, successful)
    original = getattr(first, phase)
    attempts = []

    def fail_once(*args, **kwargs):
        attempts.append(True)
        if len(attempts) == 1:
            raise RuntimeError("first pet")
        return original(*args, **kwargs)

    monkeypatch.setattr(first, phase, fail_once)
    try:
        app.shutdown()
        assert hooks[0].stopped and successful.call_count == 1
        assert not app._shutdown_complete and not first.window.isVisible()
        app.shutdown()
        app.shutdown()
        assert app._shutdown_complete and len(attempts) == 2
        assert successful.call_count == 1 and len(store.saved) == 1
    finally:
        app.shutdown()


@pytest.mark.parametrize("target,method", [
    ("ai_conversation", "shutdown"), ("wallpaper_sync", "shutdown"), ("ui", "shutdown"),
    ("music", "release_media"), ("tray", "hide"), ("updater", "shutdown"),
    ("feedback_client", "shutdown"), ("hd_packs", "shutdown"), ("pet_store", "shutdown"),
    ("addon_packs", "shutdown"), ("music_packs", "shutdown"), ("storage_migration", "stop"),
    ("storage_usage_cache", "stop"), ("wallpapers", "shutdown"), ("render_resources", "shutdown"),
    ("wallpaper_sync", "wait_for_shutdown"), ("render_resources", "wait_for_workers"),
])
def test_v17_shutdown_service_failures_are_independent(qapp, monkeypatch, target, method):
    app, store, _, hooks, _ = _controller(qapp)
    service = getattr(app, target)
    original = getattr(service, method)
    fault = Mock(side_effect=RuntimeError("injected cleanup failure"))
    stop = Mock(wraps=hooks[0].stop)
    monkeypatch.setattr(hooks[0], "stop", stop)
    try:
        with monkeypatch.context() as patch:
            patch.setattr(service, method, fault)
            app.shutdown()
            assert not app._shutdown_complete and app._shutdown_pending
            assert fault.called and stop.call_count == 1
            assert not app.window.isVisible()
        retry = Mock(wraps=original)
        monkeypatch.setattr(service, method, retry)
        app.shutdown()
        assert app._shutdown_complete and not app._shutdown_pending
        assert retry.call_count == stop.call_count == len(store.saved) == 1
    finally:
        app.shutdown()


def test_v17_request_quit_survives_hide_failure_and_reentry(qapp, monkeypatch):
    app, store, _, hooks, _ = _controller(qapp)
    quit_app = Mock()
    monkeypatch.setattr(qapp, "quit", quit_app)
    try:
        with monkeypatch.context() as patch:
            patch.setattr(app, "_hide_for_shutdown", Mock(side_effect=RuntimeError("hide")))
            app.request_quit()
            quit_app.assert_called_once()
        monkeypatch.setattr(app.ui, "shutdown", app.shutdown)
        app.shutdown()
        assert hooks[0].stopped and len(store.saved) == 1
    finally:
        app.shutdown()


@pytest.mark.parametrize("fault", ["post", "unhook", "persistent"])
def test_v18_v19_real_hook_stop_retries_preserve_callback_and_disable_input(qapp, monkeypatch, fault):
    from time import monotonic
    from test_keyboard_hook import FakeKeyboardBackend, LowLevelKeyboardHook, HookLifecycleState

    backend = FakeKeyboardBackend(
        post_results=(False, True) if fault == "post" else None, post_result=fault != "persistent",
        unhook_results=(False, True) if fault == "unhook" else (True,),
    )
    hook = LowLevelKeyboardHook(lambda: True, backend_factory=lambda: backend)
    app, store, *_ = _controller(qapp, hook_factory=lambda *a, **kw: hook)
    app.start()
    worker = hook._thread
    try:
        start = monotonic()
        app.shutdown()
        assert monotonic() - start < 1.7
        assert not hook._input_snapshot.enabled and not hook._input_snapshot.routed_input.visible_hits
        if fault == "persistent":
            assert not app._shutdown_complete and "hook" in app._shutdown_pending
            assert 2 <= backend.post_calls <= 3 and backend.unhook_calls == 0
            assert hook._callback is backend.callback and worker.is_alive()
            backend.post_result = True
            app.shutdown()
        assert app._shutdown_complete and hook.state is HookLifecycleState.STOPPED
        assert hook._hook_handle is hook._callback is None and not worker.is_alive()
        app.shutdown()
        assert backend.unhook_calls == (2 if fault == "unhook" else 1)
        assert len(store.saved) == 1
    finally:
        backend.post_result = True
        backend.quit_requested.set()
        worker.join(2)
        hook.stop()
        app.shutdown()


def test_v20_late_worker_drain_rechecks_without_repeating_final_save(qapp, monkeypatch):
    app, store, _, hooks, _ = _controller(qapp)
    wait = app.render_resources.wait_for_workers
    deadlines = []

    def blocked(deadline):
        deadlines.append(deadline)
        return False if len(deadlines) == 1 else wait(deadline)

    monkeypatch.setattr(app.render_resources, "wait_for_workers", blocked)
    app.shutdown()
    assert hooks[0].stopped and not app._shutdown_complete
    app.shutdown()
    assert app._shutdown_complete and len(deadlines) == 2 and len(store.saved) == 1



@pytest.mark.parametrize("stage", ["voice", "preloader"])
def test_v17_incomplete_pet_cleanup_stops_timers_and_retries_only_failed_part(qapp, monkeypatch, stage):
    app, store, _, hooks, _ = _controller(qapp)
    pet = app.primary_instance
    app.start()
    target, method = (pet.voice, "close") if stage == "voice" else (pet._preloader, "shutdown")
    real = getattr(target, method)
    attempts = []

    def fail_once(*args, **kwargs):
        attempts.append(stage)
        if len(attempts) == 1:
            raise RuntimeError(stage)
        return real(*args, **kwargs)

    monkeypatch.setattr(target, method, fail_once)
    clear = Mock(wraps=pet._audio_player.clear_cache)
    monkeypatch.setattr(pet._audio_player, "clear_cache", clear)
    try:
        app.shutdown()
        assert not app._shutdown_complete and hooks[0].stopped
        assert not pet.animation_timer.isActive() and not pet.gaze_timer.isActive()
        assert clear.call_count == 1
        app.shutdown()
        assert app._shutdown_complete and len(attempts) == 2 and clear.call_count == 1
    finally:
        app.shutdown()


@pytest.mark.parametrize("fault", ["slow-save", "first-post-exhausts-budget", "persistent"])
def test_shutdown_hook_retries_with_slow_settings_save(qapp, monkeypatch, fault):
    from time import monotonic, sleep
    from shiyi_desktop_pet import app as app_module
    from test_keyboard_hook import FakeKeyboardBackend, HookLifecycleState, LowLevelKeyboardHook

    backend = FakeKeyboardBackend(post_results=(False, True) if fault != "persistent" else (False, False))
    hook = LowLevelKeyboardHook(lambda: True, backend_factory=lambda: backend)
    app, store, *_ = _controller(qapp, hook_factory=lambda *a, **kw: hook)
    app.start()
    worker = hook._thread
    elapsed = 0.0
    order = []
    save = store.save
    post = backend.post_quit

    def post_quit(thread_id):
        nonlocal elapsed
        order.append("post")
        assert not hook._input_snapshot.enabled and not hook._input_snapshot.routed_input.visible_hits
        result = post(thread_id)
        if fault == "first-post-exhausts-budget" and backend.post_calls == 1:
            elapsed += 1.1
        return result

    def save_settings(settings):
        nonlocal elapsed
        order.append("save")
        assert not app.window.isVisible()
        if fault == "slow-save":
            sleep(1.05)
        else:
            elapsed += 1.1  # Simulate a slow write for the other Hook outcomes.
        save(settings)

    monkeypatch.setattr(app_module, "monotonic", lambda: monotonic() + elapsed)
    monkeypatch.setattr(backend, "post_quit", post_quit)
    monkeypatch.setattr(store, "save", save_settings)
    try:
        start = monotonic()
        app.shutdown()
        assert monotonic() - start < 1.7
        assert order == ["post", "post", "save"]
        assert backend.post_calls == 2
        assert len(store.saved) == 1
        if fault == "persistent":
            assert not app._shutdown_complete and "hook" in app._shutdown_pending
            assert hook.state is HookLifecycleState.RUNNING and worker.is_alive() and not worker.daemon
        else:
            assert "hook" in app._shutdown_done and hook.state is HookLifecycleState.STOPPED
            assert not worker.is_alive() and backend.unhook_calls == 1
    finally:
        backend.post_results = None
        backend.quit_requested.set()
        worker.join(2)
        hook.stop()
        app.shutdown()
