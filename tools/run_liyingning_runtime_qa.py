from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from PIL import Image, ImageDraw
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication

from shiyi_desktop_pet.animation_catalog import AnimationCatalog
from shiyi_desktop_pet.app import (
    DesktopPetApplication,
    _configured_action_duration_ms,
    run_self_test,
)
from shiyi_desktop_pet.settings import AppSettings, SettingsStore
from shiyi_desktop_pet.startup import StartupManager


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUTPUT = ROOT / "tmp" / "liyingning-runtime-qa"
DEFAULT_ACTIONS = ("idle", "moveRight", "moveLeft", "salute", "drawSaber")
ACTION_LABELS = {
    "idle": "Idle",
    "moveRight": "Walk right",
    "moveLeft": "Walk left",
    "salute": "Empty-hand salute",
    "drawSaber": "Draw ice saber",
}


class _MemoryRunKey:
    def read(self, _name: str) -> str | None:
        return None

    def write(self, _name: str, _value: str) -> None:
        return None

    def delete(self, _name: str) -> None:
        return None


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("actions", nargs="*", default=list(DEFAULT_ACTIONS))
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--samples", type=int, default=12)
    parser.add_argument("--self-test", action="store_true")
    return parser.parse_args(argv)


def write_contact_sheet(
    output: Path,
    actions: tuple[str, ...],
    sample_count: int,
    *,
    background: tuple[int, int, int],
    suffix: str,
) -> None:
    columns = 4
    first_frame_path = output / actions[0] / "runtime-00.png"
    with Image.open(first_frame_path) as first_frame:
        frame_width, frame_height = first_frame.size
    label_width, row_height = 150, frame_height + 20
    sheet = Image.new(
        "RGB",
        (label_width + columns * frame_width, len(actions) * row_height),
        background,
    )
    draw = ImageDraw.Draw(sheet)
    text_color = (238, 240, 245) if sum(background) < 384 else (30, 35, 44)
    sample_indexes = [
        round((sample_count - 1) * column / max(1, columns - 1))
        for column in range(columns)
    ]
    for row, action in enumerate(actions):
        top = row * row_height
        draw.text((10, top + 94), ACTION_LABELS.get(action, action), fill=text_color)
        for column, sample_index in enumerate(sample_indexes):
            frame_path = output / action / f"runtime-{sample_index:02d}.png"
            with Image.open(frame_path) as frame_source:
                frame = frame_source.convert("RGBA")
            panel = Image.new("RGBA", frame.size, (*background, 255))
            panel.alpha_composite(frame)
            sheet.paste(panel.convert("RGB"), (label_width + column * frame_width, top))
    sheet.save(output / f"runtime-contact-sheet-{suffix}.jpg", quality=94)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.self_test:
        report = run_self_test(lambda: AnimationCatalog.load_pet("liyingning"))
        print(json.dumps(report, ensure_ascii=False, separators=(",", ":")))
        return 0
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    settings_store = SettingsStore(output / "settings.ini")
    settings_store.save(
        AppSettings(
            pet_id="liyingning",
            wander_enabled=False,
            gaze_enabled=False,
            autonomous_actions_enabled=False,
            hover_digits_enabled=False,
            always_on_top=True,
            relative_x=0.62,
            relative_y=0.42,
        )
    )

    application = QApplication.instance() or QApplication([sys.argv[0]])
    application.setQuitOnLastWindowClosed(False)
    controller = DesktopPetApplication(
        application,
        settings_store=settings_store,
        startup_manager=StartupManager(_MemoryRunKey(), Path(sys.executable)),
        catalog_factory=lambda: AnimationCatalog.load_pet("liyingning"),
        qa_window=True,
    )
    controller.start()
    controller.window.move(1240, 360)
    controller.window.raise_()

    actions = tuple(args.actions)
    unknown = [action for action in actions if action not in controller.catalog.action_ids]
    if unknown:
        raise ValueError(f"unknown action ids: {unknown}")

    report: dict[str, object] = {"actions": {}, "sampleCount": args.samples}

    def action_duration_ms(action: str) -> int:
        spec = controller.catalog.spec(action)
        if spec.loops is None:
            if spec.frame_durations:
                return sum(spec.frame_durations)
            return spec.frame_count * spec.frame_ms
        return _configured_action_duration_ms(spec)

    def capture(action: str, sample_index: int) -> None:
        action_dir = output / action
        action_dir.mkdir(parents=True, exist_ok=True)
        image_path = action_dir / f"runtime-{sample_index:02d}.png"
        if not controller.window.grab().save(str(image_path), "PNG"):
            raise RuntimeError(f"could not capture {image_path}")

    def finish() -> None:
        controller.shutdown()
        (output / "runtime-report.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        write_contact_sheet(
            output,
            actions,
            args.samples,
            background=(245, 246, 248),
            suffix="light",
        )
        write_contact_sheet(
            output,
            actions,
            args.samples,
            background=(26, 31, 39),
            suffix="dark",
        )
        application.quit()

    def play(index: int) -> None:
        if index >= len(actions):
            QTimer.singleShot(300, finish)
            return
        action = actions[index]
        duration_ms = action_duration_ms(action)
        action_dir = output / action
        action_dir.mkdir(parents=True, exist_ok=True)
        for old_capture in action_dir.glob("runtime-*.png"):
            old_capture.unlink()
        controller.trigger_action(action)
        offsets = [
            round(duration_ms * sample / max(1, args.samples - 1))
            for sample in range(args.samples)
        ]
        report["actions"][action] = {
            "durationMs": duration_ms,
            "sampleOffsetsMs": offsets,
        }
        for sample_index, offset_ms in enumerate(offsets):
            QTimer.singleShot(
                min(offset_ms, max(0, duration_ms - 20)),
                lambda action=action, sample_index=sample_index: capture(
                    action, sample_index
                ),
            )
        QTimer.singleShot(duration_ms + 350, lambda: play(index + 1))

    QTimer.singleShot(500, lambda: play(0))
    try:
        return int(application.exec())
    finally:
        controller.shutdown()


if __name__ == "__main__":
    raise SystemExit(main())
