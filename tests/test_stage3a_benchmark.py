import json
from types import SimpleNamespace

import pytest

from tools import benchmark_wide_pacing as bench
from shiyi_desktop_pet._pet_manifest import _load_manifest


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


def test_synthetic_base_has_authored_form_idle_rows_and_transformation_compatibility(tmp_path):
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
