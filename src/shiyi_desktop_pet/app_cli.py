"""Desktop Companion command-line entry points and process lifecycle."""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import sys
from collections.abc import Callable
from contextlib import ExitStack
from pathlib import Path
from typing import TYPE_CHECKING

from PySide6.QtCore import QObject, qVersion
from PySide6.QtGui import QIcon, QImageReader
from PySide6.QtWidgets import QApplication, QMessageBox

from . import _webp_decoder
from ._qt_image_workers import verify_native_image_operations
from .animation_catalog import AnimationCatalog
from .keyboard_hook import LowLevelKeyboardHook
from .logging_setup import configure_logging, scoped_exception_hooks
from .pet_registry import PetRegistry
from .product import APP_IDENTIFIER, DEFAULT_PET_ID, PRODUCT_NAME, SETTINGS_DIRECTORY
from .resource_locator import resource_path, resource_root
from .secret_store import create_default_secret_store
from .settings import SettingsStore
from .single_instance import SingleInstanceGuard
from .startup import StartupManager, WinRegRunKey
from .tray_controller import TrayController

if TYPE_CHECKING:
    from .app import DesktopPetApplication


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog=APP_IDENTIFIER)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--self-test", action="store_true")
    modes.add_argument("--quit-existing", action="store_true")
    modes.add_argument("--startup", action="store_true")
    modes.add_argument("--qa-window", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--pets-dir", type=Path, default=None, help=argparse.SUPPRESS)
    parser.add_argument("--pet", type=str, default=None, help=argparse.SUPPRESS)
    return parser.parse_args(argv)


def run_self_test(
    catalog_factory: Callable[[], AnimationCatalog] | None = None,
) -> dict[str, object]:
    """Validate packaged resources, Qt image readers, and the native image bridge."""
    from ._dcomp_idle import native_idle_available
    from ._mf_video_decoder import native_sample_texture_available
    from ._video_shader import native_draw_available

    native_image_bridge = verify_native_image_operations()
    if catalog_factory is not None:
        catalogs = iter((catalog_factory(),))
    else:
        snapshot = PetRegistry(
            resource_root() / "pets",
            None,
        ).refresh()
        if snapshot.issues:
            raise ValueError(snapshot.issues[0].message)
        catalogs = map(AnimationCatalog.load_definition, snapshot.pets)
    pet_ids = []
    frame_counts = []
    primary_atlas = None
    for catalog in catalogs:
        catalog.validate_atlases()
        frame_count = 0
        for action in catalog.action_ids:
            for index in range(catalog.spec(action).frame_count):
                if catalog.rendered_frame(action, index).image.isNull():
                    raise ValueError(f"{catalog.pet_id} action {action} has an empty frame at {index}")
                frame_count += 1
        pet_ids.append(catalog.pet_id)
        frame_counts.append(frame_count)
        if primary_atlas is None or catalog.pet_id == DEFAULT_PET_ID:
            width, height = catalog.atlas_size
            primary_atlas = {"width": width, "height": height, "frames": frame_count}
        del catalog
    if primary_atlas is None:
        raise ValueError("no valid desktop-pet packs are available")
    formats = {bytes(item).lower() for item in QImageReader.supportedImageFormats()}
    # Even a PNG selection needs JPEG support to back up the Windows default wallpaper.
    return {
        "ok": all(count >= 4 for count in frame_counts) and {b"webp", b"jpeg"} <= formats,
        "qt": qVersion(),
        "atlas": primary_atlas,
        "webp_plugin": b"webp" in formats,
        "jpeg_plugin": b"jpeg" in formats,
        "native_qimage_bridge": native_image_bridge,
        "native_webp_decoder": _webp_decoder.verify(),
        "native_d3d11_sample": native_sample_texture_available(),
        "native_d3d11_draw": native_draw_available(),
        "native_d3d11_idle": native_idle_available(),
        "pets": pet_ids,
    }


def _default_data_root(environment_name: str) -> Path:
    value = os.environ.get(environment_name)
    if value:
        return Path(value)
    return Path.home() / "AppData" / ("Roaming" if environment_name == "APPDATA" else "Local")


def _default_settings_store() -> SettingsStore:
    return SettingsStore(_default_data_root("APPDATA") / SETTINGS_DIRECTORY / "settings.ini")


def _default_preview_cache_dir() -> Path:
    return _default_data_root("LOCALAPPDATA") / SETTINGS_DIRECTORY / "cache" / "previews"


def _default_startup_manager() -> StartupManager:
    return StartupManager(WinRegRunKey(), Path(sys.executable))


def _write_stdout(text: str) -> None:
    """Write JSON in console and PyInstaller windowed/inherited-pipe modes."""
    stream = sys.stdout
    if stream is not None:
        try:
            stream.write(text)
            stream.flush()
        except (OSError, ValueError):
            # A windowed executable started without redirected output can
            # inherit a placeholder stream whose Win32 handle is invalid.
            pass
        return
    data = text.encode("utf-8")
    if sys.platform == "win32":
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        get_std_handle = kernel32.GetStdHandle
        get_std_handle.argtypes = (ctypes.c_ulong,)
        get_std_handle.restype = ctypes.c_void_p
        write_file = kernel32.WriteFile
        write_file.argtypes = (
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_ulong,
            ctypes.POINTER(ctypes.c_ulong),
            ctypes.c_void_p,
        )
        write_file.restype = ctypes.c_int
        handle = get_std_handle(ctypes.c_ulong(-11).value)
        if handle not in (None, ctypes.c_void_p(-1).value):
            written = ctypes.c_ulong()
            buffer = ctypes.create_string_buffer(data)
            if write_file(handle, buffer, len(data), ctypes.byref(written), None):
                return
    try:
        os.write(1, data)
    except OSError:
        pass


def run_application(
    argv: list[str] | None = None,
    *,
    controller_factory: Callable[..., DesktopPetApplication],
    self_test: Callable[..., dict[str, object]],
    argument_parser: Callable[[list[str] | None], argparse.Namespace],
    qapp: QApplication | None = None,
    guard_factory: Callable[[], SingleInstanceGuard] = SingleInstanceGuard,
    catalog_factory: Callable[[], AnimationCatalog] | None = None,
    settings_store_factory: Callable[[], SettingsStore] = _default_settings_store,
    startup_manager_factory: Callable[[], StartupManager] = _default_startup_manager,
    hook_factory: Callable[..., object] = LowLevelKeyboardHook,
    tray_factory: Callable[..., object] = TrayController,
    critical_error: Callable[[str, str], object] | None = None,
    stdout_writer: Callable[[str], object] = _write_stdout,
    run_event_loop: bool = True,
) -> int:
    args = argument_parser(argv)
    if args.self_test:
        try:
            report = self_test(catalog_factory)
            stdout_writer(json.dumps(report, ensure_ascii=False, separators=(",", ":")) + "\n")
            return 0 if report["ok"] else 1
        except Exception as error:
            stdout_writer(
                json.dumps(
                    {"ok": False, "error": f"{type(error).__name__}: {error}"},
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
                + "\n"
            )
            return 1

    application = qapp or QApplication.instance() or QApplication([sys.argv[0]])
    application.setQuitOnLastWindowClosed(False)
    app_icon = QIcon(str(resource_path("app.ico")))
    if not app_icon.isNull():
        application.setWindowIcon(app_icon)
    guard = guard_factory()
    controller: DesktopPetApplication | None = None
    pending_command: str | None = None
    running = closing = False

    def receive_command(command: str) -> None:
        nonlocal pending_command
        if closing or command not in {"activate", "quit"}:
            return
        if running and controller is not None:
            controller.handle_ipc_command(command)
        elif command == "quit" or pending_command is None:
            pending_command = command

    with ExitStack() as cleanup:
        cleanup.callback(guard.close)
        if not args.quit_existing:
            connection = guard.command_received.connect(receive_command)
            cleanup.callback(QObject.disconnect, connection)
        acquired = guard.acquire(command="quit" if args.quit_existing else "activate")
        if args.quit_existing:
            if acquired:
                return 0
            if not guard.last_delivery_succeeded:
                return 2
            return 0 if guard.wait_for_release(timeout_sec=8.0) else 3
        if not acquired:
            return 2 if getattr(guard, "last_delivery_succeeded", None) is False else 0

        secret_store = create_default_secret_store()
        logger = configure_logging(_default_data_root("LOCALAPPDATA") / SETTINGS_DIRECTORY / "logs")
        dialog = critical_error or (
            lambda title, message: QMessageBox.critical(None, title, message)
        )
        try:
            custom_registry = (
                PetRegistry(
                    resource_root() / "pets",
                    args.pets_dir.resolve(),
                    preview_cache_dir=_default_preview_cache_dir(),
                    logger=logger,
                )
                if args.pets_dir is not None
                else None
            )
            controller = controller_factory(
                application,
                settings_store=settings_store_factory(),
                startup_manager=startup_manager_factory(),
                catalog_factory=catalog_factory,
                hook_factory=hook_factory,
                tray_factory=tray_factory,
                logger=logger,
                qa_window=args.qa_window,
                secret_store=secret_store,
                pet_registry=custom_registry,
                initial_pet_id=args.pet,
            )
        except Exception as error:
            logger.exception("Desktop-pet atlas or runtime construction failed")
            try:
                dialog(f"{PRODUCT_NAME}无法启动", f"资源加载失败：{error}")
            except Exception:
                logger.exception("Could not show startup failure dialog")
            return 1

        def shutdown_controller() -> None:
            nonlocal closing
            closing = True
            controller.shutdown()

        cleanup.callback(shutdown_controller)
        if pending_command == "quit":
            closing = True
            controller.handle_ipc_command("quit")
            return 0

        cleanup.enter_context(scoped_exception_hooks(
            logger,
            hook_supplier=lambda: controller.hook,
            tray_supplier=lambda: controller.tray,
        ))
        cleanup_error: BaseException | None = None

        def shutdown_on_quit() -> None:
            nonlocal closing, cleanup_error
            if closing:
                return
            closing = True
            try:
                cleanup.close()
            except BaseException as error:
                # Qt's signal trampoline cannot propagate an exception to exec().
                cleanup_error = error

        connection = application.aboutToQuit.connect(shutdown_on_quit)
        cleanup.callback(QObject.disconnect, connection)
        controller.start(startup=args.startup)
        if not closing and pending_command == "activate":
            controller.handle_ipc_command("activate")
        if not closing and pending_command == "quit":
            closing = True
            controller.handle_ipc_command("quit")
        result = 0
        if not closing and run_event_loop:
            running = True
            result = int(application.exec())
        if cleanup_error is not None:
            raise cleanup_error
        return result
