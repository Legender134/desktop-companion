import json
import sys
from types import SimpleNamespace

import pytest

from tools import benchmark_wide_pacing as bench
from shiyi_desktop_pet._pet_manifest import _load_manifest


def test_drain_rejects_retained_strip_storage():
    quiet = dict.fromkeys(bench._DRAIN_FIELDS, 0)
    assert bench._drained(quiet)
    assert bench._drained(dict(quiet, spare_strip_bytes=0))
    assert not bench._drained(dict(quiet, spare_strip_bytes=4096))


def test_real_load_counts_an_opening_stall_even_when_next_sample_is_several_seconds_late(monkeypatch):
    from shiyi_desktop_pet.models import AnimationSpec
    from tools import benchmark_real_load as real

    spec = AnimationSpec(0, 120, 0, 1, frame_durations=(17, 16, 17) * 40)
    trial = bench._Trial("effect", spec.frame_count, spec.cycle_ms)
    trial.submitted = [bench._Pose(0, True, 50), bench._Pose(98, True, 4_222_000_050)]
    desktop = [bench._Pose(0, True, 100), bench._Pose(98, True, 4_238_000_100)]
    reports = {}
    monkeypatch.setattr(real.wide, "_emit", lambda event, **fields: reports.update({event: fields}))
    real._report(trial, SimpleNamespace(observations=lambda: desktop), "cold", action_spec=spec)
    for channel in ("submitted", "desktop"):
        result = reports["trial"][channel]
        assert result["first_second_skips"] == 0  # No second sample in the original window.
        assert result["opening_second"] == {"expected": 60, "exact": 1, "missed": 59}
    assert "action_spec" not in reports["trial"]


def test_opening_second_uses_authored_boundaries_and_distinct_exact_poses():
    from shiyi_desktop_pet.models import AnimationSpec
    from tools import benchmark_real_load as real

    spec = AnimationSpec(0, 5, 0, 1, frame_durations=(100, 300, 599, 1, 80))
    samples = [bench._Pose(0, True, 17), bench._Pose(0, True, 18), bench._Pose(1, False, 20),
               bench._Pose(2, True, 400_000_017), bench._Pose(4, True, 999_999_999),
               bench._Pose(3, True, 1_000_000_017)]
    assert real._opening_second(samples, spec) == {"expected": 4, "exact": 2, "missed": 2}
    short = AnimationSpec(0, 3, 70, 1)
    assert real._opening_second([], short) == {"expected": 3, "exact": 0, "missed": 3}


def test_wait_until_rechecks_a_transient_frame_before_returning(qapp):
    # A queued paint can supersede the GPU frame between poll() and exec() returning.
    states = iter([False, True, False, True, True])
    assert bench._wait_until(lambda: next(states), 2_000, interval_ms=1)
    assert next(states, None) is None


@pytest.mark.parametrize("outcome", ["ready", "timeout", "error"])
def test_wait_until_stops_polling_even_if_timer_is_retained(qapp, monkeypatch, outcome):
    timer = bench.QTimer()
    monkeypatch.setattr(bench, "QTimer", lambda: timer)
    now = 0
    monkeypatch.setattr(bench, "perf_counter_ns", lambda: now)

    def predicate():
        nonlocal now
        if not timer.isActive():
            return False
        if outcome == "error":
            raise ValueError("failed observation")
        now += 1_000_000
        return outcome == "ready"

    try:
        if outcome == "error":
            with pytest.raises(ValueError, match="failed observation"):
                bench._wait_until(predicate, 5, interval_ms=1)
        else:
            assert bench._wait_until(predicate, 5, interval_ms=1) is (outcome == "ready")
        assert not timer.isActive()
    finally:
        timer.stop()


def test_dcomp_observation_counts_only_presented_poses_once(qtbot, monkeypatch):
    window = bench._ObservedWindow(None, sampler=None, backend="raster")
    qtbot.addWidget(window)
    window.trial = bench._Trial("idle", 2, 33)
    window._current_frame = SimpleNamespace(identity=("pet", "idle", "full", 0, ()))
    monkeypatch.setattr(bench.PetWindow, "hardware_accelerated", True)
    monkeypatch.setattr(bench.PetWindow, "video_hw_active", True)

    def present(widget, *, dcomp_checked):
        if dcomp_checked:
            widget._presented_serial = widget.surface_serial

    monkeypatch.setattr(bench.PetWindow, "_present_current_frame", present)
    window._present_current_frame()
    assert not window.trial.submitted
    window._present_current_frame(dcomp_checked=True)
    window._present_current_frame(dcomp_checked=True)
    assert len(window.trial.submitted) == window.trial.video_submissions == 1


@pytest.mark.skipif(sys.platform != "win32", reason="D3D11 marker injection")
def test_video_marker_targets_drawn_backbuffer_and_leaves_constants_alone(monkeypatch):
    from shiyi_desktop_pet import _dcomp_presenter as dcomp, _video_shader

    ctx = object()
    calls = []
    window = SimpleNamespace(
        _dcomp=SimpleNamespace(_ctx=ctx), _observed_pose=lambda: 7, _exact=True,
        sampler=SimpleNamespace(mark=lambda *args: bench.QColor(100, 120, 140)),
        _scaled_image=bench.QImage(),
    )
    monkeypatch.setattr(dcomp, "_com_call", lambda pointer, method, result, types, *args: calls.append(args[0]))
    monkeypatch.setattr(_video_shader._VideoShader, "render", lambda *args, **kwargs: calls.append("draw"))
    with bench._dcomp_marker(lambda: window):
        dcomp._com_call(ctx, 48, None, (), "constant", 0, None, None, 0, 0)
        _video_shader._VideoShader.render(SimpleNamespace(_context=ctx), None, 0, "frame", (64, 64), (32, 32))
    assert calls == ["constant", "draw", "frame"]


def test_guard_counts_native_webp_reads_only_on_gui_thread(monkeypatch):
    from threading import Thread
    from shiyi_desktop_pet import _webp_decoder

    result = object()
    monkeypatch.setattr(_webp_decoder, "read_strip", lambda: result)
    with bench._observe_guards(set()) as (counters, _):
        worker = Thread(target=_webp_decoder.read_strip)
        worker.start()
        worker.join()
        assert not counters["gui_cold_decodes"]
        assert _webp_decoder.read_strip() is result
        assert counters["gui_cold_decodes"] == 1


def test_wide_benchmark_can_force_webp_in_its_private_profile(tmp_path):
    args = ["--mode", "windows", "--backend", "dcomp", "--synthetic-base", "--addon", str(tmp_path)]
    assert not bench._parse_args(args).webp_only
    assert bench._parse_args([*args, "--webp-only"]).webp_only


def test_metrics_count_exact_pose_identity_and_final_hold():
    trial = bench._Trial("spell", expected_poses=4, duration_ms=67)
    trial.triggered_ns = 2_000_000
    trial.start_ns = 10_000_000
    trial.end_ns = 80_000_000
    trial.selector_ns.extend([200_000, 1_100_000])
    trial.submit(0, True, 9_000_000)
    trial.submit(0, True, 12_000_000)
    trial.submit(1, False, 31_000_000)
    trial.submit(3, True, 59_000_000)

    metrics = trial.metrics(trial.submitted)

    assert metrics["opening_ms"] == 7
    assert metrics["exact_poses"] == 2
    assert metrics["fallback_poses"] == 1
    assert metrics["presented_poses"] == 3
    assert metrics["hold_max_ms"] == 28
    assert metrics["selector_p99_ms"] == 1.1
    # A skipped authored tail must still contribute the complete remaining hold.
    assert trial.metrics(trial.submitted[:1])["hold_max_ms"] == 71


def test_measured_gate_boundaries_and_nearest_rank():
    assert bench._nearest_rank(range(1, 101), 0.99) == 99
    metrics = {
        "hold_p95_ms": 20, "hold_p99_ms": 33.4, "hold_max_ms": 50,
        "first_frame": 0, "monotonic": True, "expected_poses": 960, "exact_poses": 951,
        "opening_ms": 700, "selector_p99_ms": 1.999,
    }
    assert bench._playback_gates(metrics) == []
    metrics["exact_poses"] -= 1
    metrics["selector_p99_ms"] = 2
    assert bench._playback_gates(metrics) == ["exact_poses", "selector_p99_ms"]


@pytest.mark.parametrize(
    ("selection", "children", "expected"),
    [
        ([], [0, 0, 0], 0),
        ([], [0, 2, 0], 2),
        ([], [1, 2, 0], 1),
        pytest.param([], [0, 0xC0000005, 0], 1, id="native-access-violation"),
        pytest.param(["--dpi", "175"], [-11], 1, id="signal-on-partial-run"),
        (["--dpi", "175"], [0], 2),
        (["--action", "ringInferno"], [2, 2, 2], 2),
    ],
)
def test_cli_exit_codes_are_based_on_complete_observations(monkeypatch, tmp_path, capsys,
                                                         selection, children, expected):
    exits = iter(children)
    seen_dpis = []

    def child(command, *, check, timeout):
        assert not check
        assert timeout == 240
        seen_dpis.append(int(command[-1]))
        return SimpleNamespace(returncode=next(exits))

    monkeypatch.setattr(bench.subprocess, "run", child)
    status = bench.main(["--mode", "surface", "--synthetic-base", "--addon", str(tmp_path), *selection])
    expected_dpis = [175] if selection[:1] == ["--dpi"] else [100, 175, 200]
    assert seen_dpis == expected_dpis
    assert status == expected
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == {0: "PASS", 1: "FAIL", 2: "INCONCLUSIVE"}[status]


@pytest.mark.parametrize("native_dpr", [1.0, 1.5, 1.75])
def test_windows_uses_effective_dpr_on_the_calibrated_monitor(monkeypatch, native_dpr):
    monkeypatch.setenv("QT_SCREEN_SCALE_FACTORS", "5")
    monkeypatch.setenv("QT_SCALE_FACTOR", "7")

    def hidden_probe(command, *, env, capture_output, text, timeout, check):
        assert env["QT_QPA_PLATFORM"] == "windows"
        assert env["QT_SCALE_FACTOR"] == "1.0"
        assert env["QT_SCALE_FACTOR_ROUNDING_POLICY"] == "PassThrough"
        assert "QT_SCREEN_SCALE_FACTORS" not in env
        assert "primaryScreen()" in command[-1] and ".show(" not in command[-1]
        assert capture_output and text and timeout == 15 and check
        return SimpleNamespace(stdout=str(native_dpr))

    monkeypatch.setattr(bench.subprocess, "run", hidden_probe)
    calibrated_dpr = bench._native_primary_dpr()
    for dpi in (100, 175, 200):
        environment = {}
        factor = bench._normalized_scale_factor(dpi, calibrated_dpr)
        bench._configure_qt_environment(environment, "windows", factor)
        assert float(environment["QT_SCALE_FACTOR"]) * native_dpr == pytest.approx(dpi / 100)


def test_synthetic_base_has_authored_form_idle_rows_and_transformation_compatibility(tmp_path, monkeypatch):
    path = bench._synthetic_base(tmp_path, {
        "petId": "nangongwan3d", "formAdditions": {"default": {}, "vermilion": {}, "luoyun": {}},
        "transformationAdditions": {"toVermilion": {}, "toLuoyun": {}},
    })
    definition = _load_manifest(json.loads(path.read_text(encoding="utf-8")), path, is_bundled=False)
    assert definition.pixel_ratio == 2
    assert [form.key for form in definition.forms] == ["default", "vermilion", "luoyun"]
    assert [(transition.key, transition.to_form) for transition in definition.transformations] == [
        ("toVermilion", "vermilion"), ("toLuoyun", "luoyun"),
    ]
    assert all(atlas.cell_width == 768 and atlas.cell_height == 992 and atlas.row_strips[0].is_file()
               for atlas in definition.atlases)
    monkeypatch.setattr(bench, "read_addon_metadata", lambda _: {"category": "wide-spells", "actions": bench._ACTIONS})
    monkeypatch.setattr(bench, "apply_addon_pack", lambda base, _: base)
    fixture = bench._load_fixture(path, tmp_path, tmp_path)
    assert fixture.is_hd_pack and fixture.pack_tier == "uhd"
