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
from shiyi_desktop_pet.async_preloader import PreloadCancelled
from shiyi_desktop_pet.behavior import BehaviorMode
from shiyi_desktop_pet.geometry import Point, Rect
from shiyi_desktop_pet.menu_controller import MenuCommand
from shiyi_desktop_pet.pet_registry import PetRegistry
from shiyi_desktop_pet.render_resources import DecodeBudgetExceeded
from shiyi_desktop_pet.settings import AppSettings
from shiyi_desktop_pet.wander import WanderTarget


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
    # Cache seeds and simulated monitor changes below start on a 1x display.
    # The initial placement and the live window must agree even on a high-DPI host.
    monkeypatch.setattr(app_module.DesktopPetApplication, "_placement_dpr", lambda self, placement: 1.0)
    monkeypatch.setattr(app_module.PetWindow, "devicePixelRatioF", lambda self: 1.0)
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


@pytest.mark.parametrize("case", [
    "live", "small", "preview", "showcase", "loop", "opening", "stale", "mapped", "hd",
])
def test_only_live_linear_uhd_reclaims_past_the_fallback_window(wide_playback, monkeypatch, case):
    pet, _ = wide_playback
    catalog = pet.catalog
    pet._set_strip_context("spellA", None)
    monkeypatch.setattr(catalog, "pack_tier", "hd" if case == "hd" else "uhd")
    index = 24
    if case == "mapped":
        spec = catalog.definition("spellA")
        layer = replace(spec.layers[0], frame_map=tuple(reversed(range(30))))
        monkeypatch.setitem(catalog._action_map, "spellA", replace(spec, layers=(layer,)))
    if case == "preview":
        monkeypatch.setattr(pet, "_preview_scale_percent", 125)
    if case == "showcase":
        monkeypatch.setattr(type(pet), "_showcase_active", property(lambda self: True))
    pet._strip_playhead = (pet._playback_token, "spellA", index - int(case == "stale"))
    cache = pet._render_session.surface_cache
    trim = Mock()
    monkeypatch.setattr(cache, "trim_spent_streams", trim)
    request = Mock(return_value=True)
    monkeypatch.setattr(pet, "_request_strip_row", request)
    # Make the tiny final row 6/20 of the budget without allocating a large image.
    unit = cache.max_bytes // (25 if case == "small" else 20)
    monkeypatch.setattr(pet, "_wide_cell_bytes", lambda *args: unit)
    pet._queue_wide_horizon(
        "spellA", index, 100, 1.0, "full", False, case == "loop",
        preparing_rows=frozenset() if case == "opening" else None,
    )
    assert request.called  # Even a partial loop plan went through the reservation path.
    if case == "live":
        trim.assert_called_once_with(frozenset({"spellA"}), before=index - 2)
        pet._set_strip_context(catalog.idle_action_for(pet._current_form()), None)
        trim.assert_called_with(frozenset())
    else:
        trim.assert_not_called()


def test_wide_tail_cleanup_waits_for_stable_idle_and_stops_on_replay(wide_playback, monkeypatch):
    pet, _ = wide_playback
    cache = pet._render_session.surface_cache
    trim = Mock()
    monkeypatch.setattr(cache, "trim_spent_streams", trim)
    idle = pet.catalog.idle_action_for(pet._current_form())
    mapped = pet.catalog.definition("spellB")
    layer = replace(mapped.layers[0], frame_map=tuple(reversed(range(9))))
    monkeypatch.setitem(pet.catalog._action_map, "spellB", replace(mapped, layers=(layer,)))
    pet._set_strip_context("spellA", None)
    assert not pet._wide_trim.isActive()
    pet._set_strip_context(idle, None)
    assert pet._wide_trim.isActive()
    trim.reset_mock()
    pet._preview_scale_percent = 125
    pet._trim_spent_wide_streams()
    trim.assert_not_called()
    pet._preview_scale_percent = None
    pet._trim_spent_wide_streams()
    trim.assert_called_once_with(frozenset({"spellA"}))
    pet._set_strip_context("spellA", None)
    trim.assert_called_with(frozenset())
    assert not pet._wide_trim.isActive()
    pet._trim_spent_wide_streams()
    trim.assert_called_with(frozenset())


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


def test_opening_callback_cost_does_not_skip_the_first_due_frame(wide_playback, qtbot, monkeypatch):
    pet, clock = wide_playback
    arm = Mock()
    monkeypatch.setattr(pet.animation_timer, "start_at_ms", arm)

    def start_audio(*args, **kwargs):
        assert pet.window.current_frame.identity[1:4:2] == ("spellA", 0)
        clock[0] += 22  # Cross one 17 ms boundary while the first pose is visible.

    monkeypatch.setattr(pet.host.sfx_arbitrator, "play_sfx", start_audio)
    pet.trigger_action("spellA")
    qtbot.waitUntil(lambda: pet.timeline.action == "spellA")
    assert pet.timeline.started_ms == 1000
    assert arm.call_args.args == (1017, 1022)
    pet._animation_tick()
    assert pet.window.current_frame.identity[1:4:2] == ("spellA", 1)
    assert arm.call_args.args == (1034, 1022)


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


def test_row_keys_match_individual_pose_after_mapping_and_atlas_offset(wide_playback, monkeypatch):
    pet, _ = wide_playback
    catalog = pet.catalog
    action = catalog.definition("spellA")
    # The same atlas cell can occur twice, with empty poses between visits.
    mapping = (7, None, 7, 0, 1, 10) * 5
    layer = replace(action.layers[0], row=1, start_column=2, frame_map=mapping)
    monkeypatch.setitem(catalog._action_map, "spellA", replace(action, layers=(layer,), pixel_ratio=2.375))
    monkeypatch.setattr(catalog, "_row_frames_cache", {})

    for quality in ("full", "simplified"):
        expected = {}
        for index, cell in enumerate(mapping):
            key = catalog.strip_surface_key("spellA", index, quality)
            if cell is None:
                assert key is None
            else:
                row, col = divmod(8 + cell, 6)
                assert key == (catalog.pet_id, "cell", "spellA", row, col, 2375)
                expected.setdefault(row, []).append(key)
        for row in range(5):
            keys = catalog.row_frame_identities("spellA", "spellA", row, quality, canonical=True)
            assert keys == tuple(expected.get(row, ()))


def test_rolling_horizon_expands_from_six_to_eight_rows_with_queue_latency(wide_playback):
    pet, _ = wide_playback
    preloader = pet._preloader
    assert preloader.strip_horizon_rows(100) == 6
    for latency, rows in ((400, 6), (500, 7), (600, 8), (1200, 8)):
        with preloader._condition:
            preloader._strip_latencies.clear()
            preloader._strip_latencies.extend([latency] * 10)
        assert preloader.strip_horizon_rows(100) == rows


@pytest.mark.parametrize(("tier", "speed", "opening", "expected"), [
    ("standard", 1.0, False, 6),
    ("hd", 1.0, False, 6),
    ("uhd", 1.0, True, 6),
    ("uhd", 1.0, False, 8),
    ("uhd", 1.2, False, 7),
    ("uhd", 1.5, False, 6),
])
def test_fast_uhd_wide_refill_buffers_bursts_within_existing_budget(
    wide_playback, monkeypatch, tier, speed, opening, expected,
):
    pet, _ = wide_playback
    catalog = pet.catalog
    monkeypatch.setattr(catalog, "pack_tier", tier)
    monkeypatch.setattr(pet._playback, "speed_multiplier", lambda app: speed)
    plans = Mock(wraps=catalog.upcoming_strip_batch_plans)
    monkeypatch.setattr(catalog, "upcoming_strip_batch_plans", plans)
    identities = Mock(wraps=catalog.row_frame_identities)
    monkeypatch.setattr(catalog, "row_frame_identities", identities)
    reserve = Mock(side_effect=[False, False, True])
    monkeypatch.setattr(pet._preloader.surface_cache, "reserve_stream_plan", reserve)
    request = Mock(return_value=True)
    monkeypatch.setattr(pet, "_request_strip_row", request)
    assert not pet._queue_wide_horizon(
        "spellA", 0, 100, 1.0, "full", True, False, preparing_rows=frozenset() if opening else None,
    )
    assert plans.call_args.kwargs["horizon_rows"] == expected
    # The small fixture ends after five rows. Only the three affordable ones
    # can be scheduled, even if the desired horizon is larger.
    assert reserve.call_count == 3
    assert [call.args[2] for call in identities.call_args_list] == list(range(5))
    for call, count in zip(reserve.call_args_list, (5, 4, 3), strict=True):
        planned = {key for key in call.args[1] if key[2] == "spellA"}
        assert planned == {catalog.strip_surface_key("spellA", i) for i in range(6 * count)}
    assert [call.args[2] for call in request.call_args_list] == [0, 1, 2]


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


@pytest.mark.parametrize("target_dpr", [1.75, 2.0])
def test_dpr_miss_keeps_pixels_while_worker_rehydrates_and_hide_rejects_stale_refresh(
    wide_playback, qtbot, monkeypatch, target_dpr,
):
    pet, _ = wide_playback
    old = pet.window.current_frame
    gui = get_ident()
    started, release = Event(), Event()
    render = pet.catalog.preload_frame
    render_threads = []
    monkeypatch.setattr(pet.window, "devicePixelRatioF", lambda: target_dpr)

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
    qtbot.waitUntil(lambda: pet.window._scaled_image.devicePixelRatio() == target_dpr)
    assert pet.window.current_frame.identity == old.identity


@pytest.mark.parametrize("outcome", ["ready", "failed", "preview"])
def test_display_scale_cancels_opening_and_recovers_behavior(wide_playback, qtbot, monkeypatch, outcome):
    pet, _ = wide_playback
    monkeypatch.setattr(pet._preloader, "request_opening_strip_batches", Mock())
    pet.trigger_action("spellA")
    pending, generation = pet._pending_transaction, pet._preloader.generation
    assert pending is not None and not pet.autonomous_timer.isActive()
    if outcome == "preview":
        pet.preview_scale(120)
        pet.clear_scale_preview()
    else:
        if outcome == "failed":
            monkeypatch.setattr(pet._preloader, "request_frame", Mock())
        monkeypatch.setattr(pet.window, "devicePixelRatioF", lambda: 2.0)
        pet.window.event(QEvent(QEvent.Type.DevicePixelRatioChange))
        refresh = pet._dpr_refresh
        assert refresh is not None and not pet.autonomous_timer.isActive()
        if outcome == "failed":
            pet._on_stream_frame_failed(pet._preloader.generation, refresh.key, DecodeBudgetExceeded("over limit"))
        else:
            qtbot.waitUntil(lambda: pet._dpr_refresh is None)
    assert pet._pending_transaction is None and pet.autonomous_timer.isActive()
    timer_id = pet.autonomous_timer.timerId()
    pet._on_preload_finished(generation, pending, None)
    assert pet.autonomous_timer.timerId() == timer_id and pet.current_action == "rest"
    assert "spellA" not in pet._last_action_played_ms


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


@pytest.mark.parametrize("wide", [True, False])
@pytest.mark.parametrize("wander", [True, False])
def test_hidden_opening_recovers_next_behavior_and_rejects_late_pose(wide_playback, monkeypatch, wide, wander):
    pet, clock = wide_playback
    pet.host._settings = replace(pet.host._settings, wander_enabled=wander, autonomous_actions_enabled=True)
    pet.behavior.set_wander_enabled(wander)
    pet._current_screen_area = lambda: Rect(0, 0, 1200, 800)
    pet._move_window(Point(100, 100))
    pet._rng.seed(7)
    pet._schedule_wander()
    pet._schedule_autonomous()
    timer = pet.wander_timer if wander else pet.autonomous_timer
    assert timer.isActive()
    captured = []
    action = "spellA" if wide else "manualShowcase"
    with monkeypatch.context() as patch:
        if wide:
            patch.setattr(pet._preloader, "request_opening_strip_batches",
                          lambda batches, payload, *args, **kwargs: captured.append(payload))
        else:
            patch.setattr(pet.catalog, "needs_async_preload", lambda *args: True)
            patch.setattr(pet._preloader, "request", lambda work, payload, **kwargs: captured.append(payload))
        pet.trigger_action(action)
    pending, = captured
    old_generation = pet._preloader.generation
    assert pending is pet._pending_transaction and pending.wide == wide
    assert not timer.isActive()
    pet.window.hide()
    assert pet._pending_transaction is None and not timer.isActive()
    pet.window.show()
    pet._resume_visible_playback()
    assert timer.isActive() and pet.current_action == "rest"
    animation_state = timer.timerId(), timer.interval(), pet._rng.getstate()
    pet._restore_behavior_timers()
    pet._on_preload_finished(old_generation, pending, None)
    assert animation_state == (timer.timerId(), timer.interval(), pet._rng.getstate())
    assert pet.current_action == "rest" and action not in pet._last_action_played_ms
    clock[0] += timer.interval()
    timer.stop()
    if wander:
        destination = Point(180, 100)
        monkeypatch.setattr(pet.wander_planner, "choose_target", lambda *a, **kw: WanderTarget(destination, 1))
        pet._wander_timeout()
        assert pet.behavior.mode is BehaviorMode.WANDER and pet.wander_target == destination
        assert pet._pending_action == "walkRight" or pet.timeline.action == "walkRight"
    else:
        pet._autonomous_timeout()
        assert pet.behavior.mode is BehaviorMode.MANUAL_ACTION
        assert pet.behavior.current_action == "hello"
    pet._on_preload_finished(old_generation, pending, None)
    assert action not in pet._last_action_played_ms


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


@pytest.mark.parametrize("wide", [False, True])
def test_v15_dpr_consumer_survives_eviction_before_queued_delivery(wide_playback, qtbot, monkeypatch, wide):
    from PySide6.QtCore import Qt
    from shiyi_desktop_pet.async_preloader import SurfaceCache

    pet, _ = wide_playback
    if wide:
        pet.trigger_action("spellA")
        qtbot.waitUntil(lambda: pet.timeline.action == "spellA")
    old = pet.window.current_frame
    cache = SurfaceCache(max_bytes=1536 if wide else 1024)
    monkeypatch.setattr(pet._preloader, "surface_cache", cache)
    monkeypatch.setattr(pet.window, "devicePixelRatioF", lambda: 2.0)
    notified = Event()
    evictions = []

    def evict(generation, key):
        if key[2] != 2000:
            return
        victim = cache.get_ready(key)
        other = QImage(24 if wide else 16, 16, QImage.Format.Format_ARGB32_Premultiplied)
        evictions.append((victim is not None, cache.put("other", 100, 2.0, other), cache.get_ready(key) is None))
        notified.set()

    pet._preloader.frameReady.connect(evict, Qt.ConnectionType.DirectConnection)
    pet.window.event(QEvent(QEvent.Type.DevicePixelRatioChange))
    assert notified.wait(3)
    assert evictions == [(True, True, True)]
    assert pet._dpr_refresh is not None
    qtbot.waitUntil(lambda: pet._dpr_refresh is None, timeout=800)
    assert pet.window.current_frame.identity == old.identity
    assert pet.window._scaled_image.devicePixelRatio() == 2.0 and pet.animation_timer.isActive()
    assert pet._preloader._watch_delivery is None


def test_v15_lost_dpr_result_has_bounded_recovery(wide_playback, qtbot, monkeypatch):
    pet, _ = wide_playback
    previous = pet.window.current_frame
    monkeypatch.setattr(pet.window, "devicePixelRatioF", lambda: 2.0)
    # Observe cleanup synchronously. A subsequent idle tick is allowed to
    # register a new watch for the very same cell before a polling wait returns.
    def on_timeout():
        assert pet._dpr_refresh is None and pet.window.current_frame is previous
        assert pet.animation_timer.isActive() and pet._preloader._watched_frame is None
        assert pet._preloader._watch_owner is None and pet._preloader._watch_delivery is None

    pet._dpr_timeout.timeout.connect(on_timeout)
    with qtbot.waitSignal(pet._dpr_timeout.timeout, timeout=2500):
        with monkeypatch.context() as lost:
            lost.setattr(pet._preloader, "request_frame", Mock())
            pet.window.event(QEvent(QEvent.Type.DevicePixelRatioChange))
        refresh = pet._dpr_refresh
        assert refresh is not None and not pet.animation_timer.isActive()
        pet._preloader.frameReady.emit(pet._preloader.generation, refresh.key)
    qtbot.waitUntil(lambda: pet.window._scaled_image.devicePixelRatio() == 2.0, timeout=1500)


@pytest.mark.parametrize("stale", ["generation", "revision", "token", "epoch", "hide", "close"])
def test_v16_late_dpr_notifications_cannot_replace_current_pixels(wide_playback, monkeypatch, stale):
    pet, _ = wide_playback
    previous = pet.window.current_frame
    ratios = [1.5]
    monkeypatch.setattr(pet.window, "devicePixelRatioF", lambda: ratios[0])
    monkeypatch.setattr(pet._preloader, "request_frame", Mock())
    pet._on_device_pixel_ratio_changed()
    first, generation = pet._dpr_refresh, pet._preloader.generation
    ratios[0] = 2.0
    pet._on_device_pixel_ratio_changed()
    current = pet._dpr_refresh
    pet._on_stream_frame_ready(generation, first.key)
    pet._on_stream_frame_failed(generation, first.key, RuntimeError("late"))
    assert pet._dpr_refresh is current and not pet._finish_dpr_refresh(first)
    key, scale, dpr, cap = current.key
    image = previous.image.copy()
    image.setDevicePixelRatio(dpr / 1000)
    if stale == "epoch":
        pet._preloader.surface_cache.clear()
    if stale == "generation":
        pet._preloader.cancel()
    assert pet._preloader.surface_cache.put(key, scale, dpr / 1000, image, frame=previous, cap_to_native=cap)
    if stale == "revision":
        monkeypatch.setattr(pet, "pack_revision", None)
    elif stale == "token":
        pet._playback_token += 1
    elif stale == "hide":
        pet.window.hide()
    elif stale == "close":
        pet.begin_close()
    pet._finish_dpr_refresh(current)
    assert pet._dpr_refresh is None
    assert pet._preloader._watched_frame is None and pet._preloader._watch_delivery is None
    if stale not in ("hide", "close"):
        assert pet.window._scaled_image is not image and pet.animation_timer.isActive()


@pytest.mark.parametrize("reason", ["surface", "decode"])
def test_v16_opening_budget_diagnostic_without_target_dispatch(wide_playback, qtbot, monkeypatch, reason):
    pet, _ = wide_playback
    old = pet.window.current_frame
    warning = Mock()
    monkeypatch.setattr(pet.host.logger, "warning", warning)
    if reason == "surface":
        monkeypatch.setattr(pet._preloader.surface_cache, "reserve_stream_plan", lambda *a, **kw: False)
    else:
        monkeypatch.setattr(pet.host.render_resources, "decode_budget_bytes", 1)
    decode = Mock(wraps=pet.catalog.decode_strip_batch)
    monkeypatch.setattr(pet.catalog, "decode_strip_batch", decode)
    pet.trigger_action("spellA")
    qtbot.waitUntil(lambda: pet._pending_transaction is None)
    assert pet.window.current_frame is old
    assert not any(call.args[0] == "spellA" for call in decode.call_args_list)
    assert any(reason + " budget" in str(call) for call in warning.call_args_list)


@pytest.mark.parametrize("outcome", ["new_epoch", "already_ready"])
def test_v16_late_budget_failure_cannot_reject_a_new_or_ready_target(wide_playback, qtbot, monkeypatch, outcome):
    pet, _ = wide_playback
    pet.trigger_action("spellA")
    qtbot.waitUntil(lambda: pet.timeline.action == "spellA")
    old = pet.window.current_frame
    monkeypatch.setattr(pet.window, "devicePixelRatioF", lambda: 2.0)
    monkeypatch.setattr(pet, "_request_strip_row", Mock())
    pet._on_device_pixel_ratio_changed()
    refresh = pet._dpr_refresh
    assert refresh is not None and refresh.canonical is not None
    if outcome == "new_epoch":
        pet._preloader.surface_cache.clear()
    else:
        key, scale, dpr, cap = refresh.key
        target = old.image.copy()
        target.setDevicePixelRatio(2.0)
        assert pet._preloader.surface_cache.put(key, scale, dpr / 1000, target, frame=old, cap_to_native=cap)
    pet._on_stream_frame_failed(refresh.generation, refresh.key, DecodeBudgetExceeded("late"))
    assert pet._dpr_refresh is None and pet._dpr_rejected_strip is None
    assert pet.animation_timer.isActive()
    if outcome == "already_ready":
        assert pet.window._scaled_image.devicePixelRatio() == 2.0


@pytest.mark.parametrize("wide", [False, True], ids=["frame", "strip"])
@pytest.mark.parametrize("error_type", [RuntimeError, PreloadCancelled, MemoryError], ids=lambda cls: cls.__name__)
def test_dpr_worker_failure_releases_current_refresh(wide_playback, qtbot, monkeypatch, caplog, wide, error_type):
    pet, _ = wide_playback
    if wide:
        pet.trigger_action("spellA")
        qtbot.waitUntil(lambda: pet.timeline.action == "spellA")
    previous = pet.window.current_frame
    surface = pet.window._scaled_image
    error_text = f"injected DPR decode failure: {error_type.__name__}"
    decode_threads = []

    def fail_decode(*args, **kwargs):
        decode_threads.append(get_ident())
        raise error_type(error_text)

    monkeypatch.setattr(pet.catalog, "decode_strip_batch" if wide else "preload_frame", fail_decode)
    monkeypatch.setattr(pet.window, "devicePixelRatioF", lambda: 2.0)
    pet._dpr_timeout.setInterval(30000)  # Only the queued failure may finish this refresh.
    pacing = Mock(wraps=pet._sync_animation_timer_pacing)
    monkeypatch.setattr(pet, "_sync_animation_timer_pacing", pacing)

    def current_failure(generation, key, error):
        return (generation, key) == (refresh.generation, refresh.key) and isinstance(error, error_type)

    with qtbot.captureExceptions() as exceptions:
        with qtbot.waitSignal(pet._preloader.frameFailed, check_params_cb=current_failure, timeout=3000):
            pet.window.event(QEvent(QEvent.Type.DevicePixelRatioChange))
            refresh = pet._dpr_refresh
            assert refresh is not None
        qtbot.waitUntil(lambda: pet._dpr_refresh is None or bool(exceptions))
    assert not exceptions
    assert decode_threads and get_ident() not in decode_threads
    assert pet._dpr_refresh is None and not pet._dpr_timeout.isActive()
    assert pet._preloader._watch_owner is pet._preloader._watched_frame is pet._preloader._watch_delivery is None
    assert not pet._preloader._frame_errors
    assert pet.window.current_frame is previous and pet.window._scaled_image is surface
    assert pet.animation_timer.isActive() and pacing.called
    assert (error_text in caplog.text) is (error_type is not PreloadCancelled)
