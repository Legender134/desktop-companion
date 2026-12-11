from dataclasses import replace
from threading import Event, get_ident
from unittest.mock import Mock
import wave

import pytest
from PySide6.QtCore import QEvent
from PySide6.QtGui import QColor, QImage

from app_support import _controller
from pack_support import body_layer, dynamic_manifest, write_manifest
from shiyi_desktop_pet import animation_catalog as catalog_module
from shiyi_desktop_pet import app as app_module
from shiyi_desktop_pet.menu_controller import MenuCommand
from shiyi_desktop_pet.pet_registry import PetRegistry
from shiyi_desktop_pet.render_resources import DecodeBudgetExceeded
from shiyi_desktop_pet.settings import AppSettings


@pytest.fixture
def wide_playback(qapp, qtbot, tmp_path, monkeypatch):
    manifest = dynamic_manifest("widePlayback")
    manifest["pixelRatio"] = 2
    atlases = manifest["atlases"]
    atlases["character"] = {
        "path": "idle0.webp", "rowStrips": [f"idle{i}.webp" for i in range(4)],
        "cellWidth": 16, "cellHeight": 16,
    }
    for key, count in (("spellA", 30), ("spellB", 9)):
        strips = [f"{key}{i}.webp" for i in range((count + 5) // 6)]
        atlases[key] = {"path": strips[0], "rowStrips": strips, "cellWidth": 24, "cellHeight": 16}
        manifest["actions"][key] = {
            "label": key, "role": "interaction", "frameCount": count, "frameMs": 17,
            "layers": [{**body_layer(0), "atlas": key, "anchorX": 12, "anchorY": 16}],
            "audio": "spell.wav",
        }
        manifest["forms"]["default"]["interactionActions"].append(key)
    rest = manifest["actions"]["rest"]
    rest.update(frameCount=8, frameMs=17)
    for action in manifest["actions"].values():
        for layer in action.get("layers", ()):
            layer.update(anchorX=8, anchorY=16)

    directory = write_manifest(tmp_path, manifest)
    for atlas_id, atlas in atlases.items():
        cols = 8 if atlas_id == "character" else 6
        image = QImage(atlas["cellWidth"] * cols, 16, QImage.Format.Format_RGBA8888)
        for row, filename in enumerate(atlas["rowStrips"]):
            image.fill(QColor(70, 40 * row, 130))
            image.setPixelColor(0, 0, QColor(0, 0, 0, 0))
            assert image.save(str(directory / filename), "WEBP", 100)
    with wave.open(str(directory / "spell.wav"), "wb") as wav:
        wav.setparams((1, 2, 8000, 0, "NONE", ""))
        wav.writeframes(bytes(160))

    shared = app_module.SharedRenderResources
    monkeypatch.setattr(app_module, "SharedRenderResources", lambda: shared(strip_workers=4))
    controller, *_ = _controller(
        qapp, pet_registry=PetRegistry(tmp_path, None),
        settings=AppSettings(pet_id=manifest["id"], gaze_enabled=False, sound_enabled=True),
    )
    pet = controller.primary_instance
    for key in ("spellA", "spellB"):
        # The add-on merge supplies this bit. The tiny local pack isolates playback scheduling.
        pet.catalog._action_map[key] = replace(pet.catalog.definition(key), wide_canvas=True)
    clock = [1000]
    monkeypatch.setattr(controller, "_now_ms", lambda: clock[0])
    try:
        controller.start()
        pet.animation_timer.stop()
        yield pet, clock
    finally:
        controller.shutdown()


def test_parallel_opening_requires_every_pose_and_keeps_idle_and_audio_order(wide_playback, qtbot, monkeypatch):
    pet, clock = wide_playback
    catalog = pet.catalog
    events = [Event() for _ in range(4)]
    release_last = Event()
    release_others = Event()
    decode = catalog.decode_strip_batch
    timeline = []
    gui = get_ident()
    # Existing frame zero alone must never opt out of the runway transaction.
    first = next(iter(catalog.decode_strip_batch("spellA", "spellA", 0, 100, 1.0, use_canonical_mirror=True)))
    pet._preloader.surface_cache.put(first[0], 100, 1.0, first[2], frame=first[1])

    def decode_row(action, atlas, row, *args, **kwargs):
        if action == "spellA" and row < 4:
            events[row].set()
            assert (release_last if row == 3 else release_others).wait(5)
        return decode(action, atlas, row, *args, **kwargs)

    def warm(path):
        assert get_ident() == gui
        timeline.append(("warm", path.name))

    def start_audio(*args, **kwargs):
        assert pet.window.current_frame.identity[1:4:2] == ("spellA", 0)
        timeline.append(("audio", pet.timeline.started_ms))

    monkeypatch.setattr(catalog, "decode_strip_batch", decode_row)
    monkeypatch.setattr(pet._audio_player, "preload", warm)
    monkeypatch.setattr(pet.host.sfx_arbitrator, "play_sfx", start_audio)
    try:
        pet.trigger_action("spellA")
        assert pet._pending_wide_opening()
        assert all(event.wait(2) for event in events)
        before = pet.window.current_frame.identity
        clock[0] += 40
        pet._animation_tick(surface_arrived=True)
        assert pet.window.current_frame.identity[1] == "rest"
        assert before != pet.window.current_frame.identity
        assert pet._active_strip_action == ("spellA", None)
        release_others.set()
        opening_keys = [catalog.strip_surface_key("spellA", i) for i in range(18)]
        qtbot.waitUntil(lambda: pet._preloader.are_frames_cached(opening_keys, 100, 1.0))
        assert pet._pending_wide_opening()
        assert timeline == [("warm", "spell.wav")]
    finally:
        release_others.set()
        release_last.set()
    qtbot.waitUntil(lambda: pet._pending_transaction is None)
    assert pet.window.current_frame.identity[1:4:2] == ("spellA", 0)
    assert pet.timeline.action == "spellA"
    assert timeline == [("warm", "spell.wav"), ("audio", 1040)]


def test_wide_retrigger_rejects_superseded_aba_occurrence_and_releases_pins(wide_playback, qtbot, monkeypatch):
    pet, _ = wide_playback
    requested = []
    original = pet._preloader.request_opening_strip_batches
    audio = Mock(return_value=None)
    monkeypatch.setattr(pet.host.sfx_arbitrator, "play_sfx", audio)
    release = Event()
    decode = pet.catalog.decode_strip_batch

    def blocked(*args, **kwargs):
        assert release.wait(5)
        return decode(*args, **kwargs)

    def record(batches, payload, *args, **kwargs):
        requested.append((payload, len(batches)))
        return original(batches, payload, *args, **kwargs)

    monkeypatch.setattr(pet.catalog, "decode_strip_batch", blocked)
    monkeypatch.setattr(pet._preloader, "request_opening_strip_batches", record)
    try:
        for action in ("spellA", "spellB", "spellA"):
            pet.trigger_action(action)
        assert [length for _, length in requested] == [4, 2, 4]
        first, middle, last = (payload for payload, _ in requested)
        assert first.token < middle.token < last.token
        for stale in (first, middle):
            pet._on_preload_finished(pet._preloader.generation, stale, None)
        assert pet._pending_transaction is last
        audio.assert_not_called()
    finally:
        release.set()
    qtbot.waitUntil(lambda: pet._pending_transaction is None)
    assert pet.timeline.action == "spellA"
    audio.assert_called_once()
    pet.window.hide()
    assert pet.host.render_resources.surface_cache.planned_stream_bytes == 0


@pytest.mark.parametrize("interruption", ["form", "showcase", "reload", "hide", "scale", "dpr", "close"])
def test_opening_releases_pins_and_rejects_completion_on_context_change(wide_playback, monkeypatch, interruption):
    pet, _ = wide_playback
    release = Event()
    decode = pet.catalog.decode_strip_batch
    audio = Mock(return_value=None)
    monkeypatch.setattr(pet.host.sfx_arbitrator, "play_sfx", audio)

    def block(action, *args, **kwargs):
        if action == "spellA":
            assert release.wait(5)
        return decode(action, *args, **kwargs)

    monkeypatch.setattr(pet.catalog, "decode_strip_batch", block)
    try:
        pet.trigger_action("spellA")
        pending = pet._pending_transaction
        assert pending is not None and pet._preloader.has_opening_reservation(pending)
        if interruption == "form":
            pet._request_form(pet.stable_form_id)
        elif interruption == "showcase":
            pet.start_showcase()
        elif interruption == "reload":
            pet.release_pack_media(Mock())
        elif interruption == "hide":
            pet.window.hide()
        elif interruption == "scale":
            pet._dispatch_menu_command(MenuCommand("scale", value=150))
        elif interruption == "dpr":
            monkeypatch.setattr(pet.window, "devicePixelRatioF", lambda: 2.0)
            pet.window.event(QEvent(QEvent.Type.DevicePixelRatioChange))
        else:
            pet.begin_close()
        pet._on_preload_finished(pet._preloader.generation, pending, None)
        assert pet._pending_transaction is not pending
        assert not pet._preloader.has_opening_reservation(pending)
        assert pet.window.current_frame is None or pet.window.current_frame.identity[1] != "spellA"
        audio.assert_not_called()
    finally:
        release.set()


def test_denied_opening_budget_never_dispatches_rows_or_changes_the_pose(wide_playback, qtbot, monkeypatch):
    pet, _ = wide_playback
    old = pet.window.current_frame
    decode = Mock(wraps=pet.catalog.decode_strip_batch)
    monkeypatch.setattr(pet.catalog, "decode_strip_batch", decode)
    monkeypatch.setattr(pet._preloader.surface_cache, "reserve_stream_plan", lambda *args, **kwargs: False)
    pet.trigger_action("spellA")
    qtbot.waitUntil(lambda: pet._pending_transaction is None)
    assert pet.window.current_frame is old
    assert pet.host.render_resources.surface_cache.planned_stream_bytes == 0
    assert all(call.args[0] != "spellA" for call in decode.call_args_list)


def test_short_remapped_opening_requires_only_valid_cells_and_commits_transparent_frame_zero(wide_playback, qtbot):
    pet, _ = wide_playback
    catalog = pet.catalog
    original = catalog.definition("spellB")
    frame_map = (None, 0, 1, 1, 6, 7, None, 8, 8)
    catalog._action_map["spellB"] = replace(original, layers=(replace(original.layers[0], frame_map=frame_map),))
    pet.trigger_action("spellB")
    qtbot.waitUntil(lambda: pet._pending_transaction is None)
    assert pet.timeline.action == "spellB"
    assert pet.window.current_frame.identity == catalog.frame_request_key("spellB", 0)
    keys = tuple(catalog.strip_surface_key("spellB", i) for i, index in enumerate(frame_map) if index is not None)
    assert pet._preloader.are_frames_cached(keys, 100, 1.0)


@pytest.mark.parametrize("frame_count", [9, 30])
def test_remap_opening_gates_on_fifth_source_row_and_reserves_only_opening_cells(
    wide_playback, qtbot, monkeypatch, frame_count,
):
    pet, _ = wide_playback
    catalog = pet.catalog
    original = catalog.definition("spellA")
    lead_in = (0, 6, 12, 18, 24)
    opening_count = min(24, frame_count)
    frame_map = tuple(lead_in[index % len(lead_in)] for index in range(opening_count))
    if frame_count > opening_count:
        frame_map += (1, 7, 13, 19, 25, 2)
    catalog._action_map["spellA"] = replace(
        original, spec=replace(original.spec, frame_count=frame_count),
        layers=(replace(original.layers[0], frame_map=frame_map),),
    )

    fifth_started, release_fifth = Event(), Event()
    requested = []
    open_rows = pet._preloader.request_opening_strip_batches
    decode = catalog.decode_strip_batch

    def blocked(action, atlas, row, *args, **kwargs):
        if action == "spellA" and row == 4:
            fifth_started.set()
            assert release_fifth.wait(5)
        return decode(action, atlas, row, *args, **kwargs)

    def record(batches, *args, **kwargs):
        requested.extend(tuple(options["frame_identities"]) for _, _, options in batches)
        return open_rows(batches, *args, **kwargs)

    monkeypatch.setattr(catalog, "decode_strip_batch", blocked)
    monkeypatch.setattr(pet._preloader, "request_opening_strip_batches", record)
    keys = tuple(catalog.strip_surface_key("spellA", index) for index in range(5))
    try:
        pet.trigger_action("spellA")
        assert requested == [(key,) for key in keys]
        assert fifth_started.wait(2)
        qtbot.waitUntil(lambda: pet._preloader.are_frames_cached(keys[:4], 100, 1.0))
        assert pet._pending_wide_opening()
        assert pet.window.current_frame.identity[1] == "rest"
        assert not pet._preloader.are_frames_cached(keys, 100, 1.0)
        for index in range(opening_count, frame_count):
            late_key = catalog.strip_surface_key("spellA", index)
            assert pet._preloader.cached_frame(late_key, 100, 1.0) is None
    finally:
        release_fifth.set()
    qtbot.waitUntil(lambda: pet._pending_transaction is None)
    assert pet.timeline.action == "spellA"
    assert pet.window.current_frame.identity == catalog.frame_request_key("spellA", 0)


def test_rolling_horizon_expands_from_six_to_eight_rows_with_queue_latency(wide_playback):
    pet, _ = wide_playback
    preloader = pet._preloader
    assert preloader.strip_horizon_rows(100) == 6
    for latency, rows in ((400, 6), (500, 7), (600, 8), (1200, 8)):
        with preloader._condition:
            preloader._strip_latencies.clear()
            preloader._strip_latencies.extend([latency] * 10)
        assert preloader.strip_horizon_rows(100) == rows


def test_refill_runs_after_presentation_and_coalesces_drop_of_stale_work(wide_playback, qapp, monkeypatch):
    pet, _ = wide_playback
    decode = pet.catalog.decode_strip_batch
    for row in range(2):
        for key, frame, image in decode("spellA", "spellA", row, 100, 1.0, use_canonical_mirror=True):
            pet._preloader.surface_cache.put(key, 100, 1.0, image, frame=frame)
    observed = []

    def refill(action, index, *args, **kwargs):
        assert not pet.window.presentation_active
        observed.append((action, index, pet.window.current_frame.identity[3]))

    monkeypatch.setattr(pet, "_queue_strip_batches", refill)
    with pet.window.presentation_tick():
        assert pet._show_action_frame("spellA", 0)
        assert pet._show_action_frame("spellA", 1)
        assert not observed
    assert not observed
    qapp.processEvents()
    assert observed == [("spellA", 0, 1)]
    with pet.window.presentation_tick():
        assert pet._show_action_frame("spellA", 6)
    pet._cancel_playback_preload(resume_pacing=False)
    qapp.processEvents()
    assert observed == [("spellA", 0, 1)]


def test_strip_fallback_advances_only_within_two_authored_poses_and_leaves_exact_watch(wide_playback, monkeypatch):
    pet, _ = wide_playback
    install = {}
    for key, frame, image in pet.catalog.decode_strip_batch("spellA", "spellA", 0, 100, 1.0, use_canonical_mirror=True):
        install[frame.identity[3]] = (key, frame, image)
    for index in (0, 2, 3):
        key, frame, image = install[index]
        pet._preloader.surface_cache.put(key, 100, 1.0, image, frame=frame)
    monkeypatch.setattr(pet, "_queue_strip_batches", Mock())
    assert pet._show_action_frame("spellA", 0)
    assert pet._show_action_frame("spellA", 5) is False
    assert pet.window.current_frame.identity[1:4:2] == ("spellA", 3)
    assert pet._stream_request[0] == pet.catalog.strip_surface_key("spellA", 5)
    assert pet._fallback_presentation_count == 1
    assert pet._show_action_frame("spellA", 5) is False
    assert pet._show_action_frame("spellA", 8) is False
    assert pet._fallback_presentation_count == 1
    assert pet.window.current_frame.identity[3] == 3
    key, frame, image = install[5]
    pet._preloader.surface_cache.put(key, 100, 1.0, image, frame=frame)
    assert pet._show_action_frame("spellA", 5)
    assert pet.window.current_frame.identity[3] == 5


def test_strip_fallback_cannot_advance_a_pose_from_an_old_loop(wide_playback, monkeypatch):
    pet, clock = wide_playback
    definition = pet.catalog.definition("spellA")
    pet.catalog._action_map["spellA"] = replace(definition, spec=replace(definition.spec, loops=None))
    for key, frame, image in pet.catalog.decode_strip_batch("spellA", "spellA", 0, 100, 1.0, use_canonical_mirror=True):
        if frame.identity[3] in {0, 2}:
            pet._preloader.surface_cache.put(key, 100, 1.0, image, frame=frame)
    monkeypatch.setattr(pet, "_queue_strip_batches", Mock())
    pet.timeline.start("spellA", clock[0])
    assert pet._show_action_frame("spellA", 0, loop=True)
    clock[0] += pet.catalog.spec("spellA").cycle_ms
    assert pet._show_action_frame("spellA", 3, loop=True) is False
    assert pet.window.current_frame.identity[3] == 0
    assert pet._fallback_presentation_count == 0


def test_dpr_miss_keeps_pixels_while_worker_rehydrates_and_hide_rejects_stale_refresh(
    wide_playback, qtbot, monkeypatch,
):
    pet, _ = wide_playback
    old = pet.window.current_frame
    gui = get_ident()
    started, release = Event(), Event()
    render = pet.catalog.preload_frame
    render_threads = []
    ratio = [2.0]
    monkeypatch.setattr(pet.window, "devicePixelRatioF", lambda: ratio[0])

    def rehydrate(*args, **kwargs):
        render_threads.append(get_ident())
        started.set()
        assert release.wait(5)
        return render(*args, **kwargs)

    monkeypatch.setattr(pet.catalog, "preload_frame", rehydrate)
    try:
        pet.window.event(QEvent(QEvent.Type.DevicePixelRatioChange))
        assert pet.window.current_frame is old
        assert pet.window._scaled_image.devicePixelRatio() == 1.0
        stale = pet._dpr_refresh
        assert stale is not None and started.wait(2)
        assert all(thread != gui for thread in render_threads)
        pet.window.hide()
        assert pet._dpr_refresh is None
        assert not pet._finish_dpr_refresh(stale)
        assert not pet.animation_timer.isActive() and not pet.gaze_timer.isActive()
    finally:
        release.set()
    pet.window.show()
    qtbot.waitUntil(lambda: pet.window._scaled_image.devicePixelRatio() == 2.0)
    assert pet.window.current_frame.identity == old.identity


def test_oversized_wide_dpr_refresh_retires_and_preserves_pixels_and_pacing(wide_playback, qtbot, monkeypatch):
    pet, clock = wide_playback
    pet.trigger_action("spellA")
    qtbot.waitUntil(lambda: pet.timeline.action == "spellA")
    old_frame = pet.window.current_frame
    old_surface = pet.window._scaled_image
    monkeypatch.setattr(catalog_module, "_SURFACE_CACHE_BYTES", 1024)
    monkeypatch.setattr(pet.window, "devicePixelRatioF", lambda: 2.0)
    with pytest.raises(DecodeBudgetExceeded, match="exceeds the render budget"):
        pet.catalog.decode_strip_batch("spellA", "spellA", 0, 100, 2.0)

    pet.window.event(QEvent(QEvent.Type.DevicePixelRatioChange))
    assert pet._dpr_refresh is not None
    qtbot.waitUntil(lambda: pet._dpr_refresh is None)
    assert pet.window.current_frame is old_frame
    assert pet.window._scaled_image is old_surface
    assert pet.animation_timer.isActive()
    # The failed row can still have remembered errors for other exact cells.
    later_cell = pet.catalog.strip_surface_key("spellA", 1)
    assert pet._ready_surface(later_cell, 100, 2.0, False) is None
    assert pet._show_action_frame("spellA", 2) is False
    clock[0] += pet.catalog.spec("spellA").cycle_ms
    pet._animation_tick(surface_arrived=True)
    assert pet.timeline.action == "rest"


def test_wide_dpr_watches_before_dispatch_and_accepts_an_uncached_transient(wide_playback, qtbot, monkeypatch):
    pet, _ = wide_playback
    pet.trigger_action("spellA")
    qtbot.waitUntil(lambda: pet.timeline.action == "spellA")
    exact = pet.catalog.strip_surface_key("spellA", 0)
    monkeypatch.setattr(pet.window, "devicePixelRatioF", lambda: 2.0)
    monkeypatch.setattr(pet._preloader.surface_cache, "put", lambda *args, **kwargs: False)
    request = pet._request_strip_row
    watched_during_dispatch = []

    def verify_watch(*args, **kwargs):
        watched_during_dispatch.append(pet._preloader._watched_frame)
        return request(*args, **kwargs)

    monkeypatch.setattr(pet, "_request_strip_row", verify_watch)
    pet.window.event(QEvent(QEvent.Type.DevicePixelRatioChange))
    watched, = watched_during_dispatch
    assert watched[0] == (exact, 100, 2000, False)
    qtbot.waitUntil(lambda: pet._dpr_refresh is None)
    assert pet.window.current_frame.identity[1:4:2] == ("spellA", 0)
    assert pet.window._scaled_image.devicePixelRatio() == 2.0
    assert pet._preloader.cached_frame(exact, 100, 2.0) is None


def test_new_scale_preview_retires_dpr_refresh_while_previewing(wide_playback, monkeypatch):
    pet, _ = wide_playback
    pet.preview_scale(120)
    started, release = Event(), Event()
    preload = pet.catalog.preload_frame
    monkeypatch.setattr(pet.window, "devicePixelRatioF", lambda: 2.0)

    def blocked(*args, **kwargs):
        started.set()
        assert release.wait(5)
        return preload(*args, **kwargs)

    monkeypatch.setattr(pet.catalog, "preload_frame", blocked)
    try:
        pet.window.event(QEvent(QEvent.Type.DevicePixelRatioChange))
        stale = pet._dpr_refresh
        assert stale is not None and started.wait(2)
        pet.preview_scale(130)
        assert pet._dpr_refresh is None
        assert not pet._finish_dpr_refresh(stale)
        assert pet.window.scale_percent == 130
        assert pet.animation_timer.isActive()
    finally:
        release.set()


def test_hidden_pet_skips_visual_work_then_seeks_without_retiring_explicit_audio(wide_playback, qtbot, monkeypatch):
    pet, clock = wide_playback
    monkeypatch.setattr(pet._audio_player, "play", Mock(return_value=True))
    pet.trigger_action("spellA")
    qtbot.waitUntil(lambda: pet._pending_transaction is None)
    assert pet.timeline.action == "spellA"
    handle = pet._sfx_handle
    assert handle is not None
    prior_audio = Mock()
    monkeypatch.setattr(pet, "_stop_action_audio", prior_audio)
    pet.window.hide()
    assert pet._visual_playback_suspended()
    assert not pet.animation_timer.isActive()
    assert not pet.gaze_timer.isActive()
    assert not prior_audio.called
    assert pet._sfx_handle is handle
    opening = pet.window.current_frame
    selected = Mock(wraps=pet._show_action_frame)
    monkeypatch.setattr(pet, "_show_action_frame", selected)
    clock[0] += 6 * 17
    pet._animation_tick()
    pet._gaze_tick()
    assert not selected.called
    assert pet.window.current_frame is opening
    pet.window.show()
    qtbot.waitUntil(lambda: pet.window.current_frame.identity[1:4:2] == ("spellA", 6))
    assert not prior_audio.called
    assert pet._sfx_handle is handle
