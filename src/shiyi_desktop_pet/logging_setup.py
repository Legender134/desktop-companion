"""Rotating application logs and last-resort Qt cleanup."""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from logging.handlers import RotatingFileHandler
from pathlib import Path
import sys
import threading

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication

from .diagnostic_redaction import RedactingFormatter
from .product import LOG_FILENAME

_LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"


def _report_file_error(_record: logging.LogRecord) -> None:
    # Handler.handleError prints the raw message, arguments and exception to stderr.
    if logging.raiseExceptions and sys.stderr is not None:
        try:
            sys.stderr.write("DesktopCompanion could not write a diagnostic log entry.\n")
        except (OSError, ValueError):
            pass


def _protect_file_handler(handler: logging.FileHandler) -> None:
    handler.handleError = _report_file_error
    if not isinstance(handler.formatter, RedactingFormatter):
        handler.setFormatter(RedactingFormatter(_LOG_FORMAT))


def configure_logging(log_dir: Path) -> logging.Logger:
    """Configure the package logger with a bounded UTF-8 rotating file."""
    directory = Path(log_dir)
    directory.mkdir(parents=True, exist_ok=True)
    log_path = (directory / LOG_FILENAME).resolve()
    logger = logging.getLogger("shiyi_desktop_pet")
    logger.setLevel(logging.INFO)
    logger.propagate = False

    handlers = tuple(logger.handlers)
    for handler in handlers:
        if isinstance(handler, logging.FileHandler):
            _protect_file_handler(handler)
    if any(
        isinstance(handler, RotatingFileHandler) and Path(handler.baseFilename) == log_path
        for handler in handlers
    ):
        return logger

    handler = RotatingFileHandler(
        log_path,
        maxBytes=1_048_576,
        backupCount=3,
        encoding="utf-8",
    )
    _protect_file_handler(handler)
    logger.addHandler(handler)
    return logger


def install_exception_hook(
    logger: logging.Logger,
    *,
    hook_supplier: Callable[[], object | None],
    tray_supplier: Callable[[], object | None],
) -> Callable[[type[BaseException], BaseException, object], None]:
    """Install an exception hook that logs, cleans native UI, and exits Qt."""

    def exception_hook(
        exception_type: type[BaseException],
        exception: BaseException,
        traceback: object,
    ) -> None:
        logger.critical(
            "Unhandled application exception",
            exc_info=(exception_type, exception, traceback),
        )
        try:
            hook = hook_supplier()
            if hook is not None:
                hook.stop()
        except Exception:
            logger.exception("Could not stop keyboard hook during exception cleanup")
        try:
            tray = tray_supplier()
            if tray is not None:
                tray.hide()
        except Exception:
            logger.exception("Could not hide tray icon during exception cleanup")
        if QApplication.instance() is not None:
            def quit_current_host() -> None:
                if sys.excepthook is exception_hook:
                    QApplication.quit()

            QTimer.singleShot(0, quit_current_host)

    def thread_exception_hook(args: threading.ExceptHookArgs) -> None:
        if args.exc_type is not SystemExit:
            # Qt cleanup belongs to the GUI thread. A failed worker is logged in place.
            logger.critical(
                "Unhandled thread exception",
                exc_info=(args.exc_type, args.exc_value, args.exc_traceback),
            )

    sys.excepthook = exception_hook
    threading.excepthook = thread_exception_hook
    return exception_hook


@contextmanager
def scoped_exception_hooks(
    logger: logging.Logger,
    *,
    hook_supplier: Callable[[], object | None],
    tray_supplier: Callable[[], object | None],
) -> Iterator[None]:
    previous = sys.excepthook, threading.excepthook
    exception_hook = install_exception_hook(logger, hook_supplier=hook_supplier, tray_supplier=tray_supplier)
    thread_hook = threading.excepthook
    try:
        yield
    finally:
        if sys.excepthook is exception_hook:
            sys.excepthook = previous[0]
        if threading.excepthook is thread_hook:
            threading.excepthook = previous[1]
