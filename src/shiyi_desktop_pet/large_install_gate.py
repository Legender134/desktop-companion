"""Confirmation at the shared boundary before a pack download starts."""

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path, PurePath


DEFAULT_LARGE_INSTALL_BYTES = 200 * 1024**2


@dataclass(frozen=True)
class DeferredInstall:
    change_storage_and_retry: Callable[[Callable[[], object]], None]


type ConfirmLargeInstall = Callable[[Path, int | None, bool], bool | DeferredInstall]


@dataclass(frozen=True)
class InstallRequest[T]:
    root: Path
    entry: T
    download_bytes: int | None
    is_update: bool


def confirm_install_request[T](
    resolve: Callable[[], InstallRequest[T] | None],
    confirm: ConfirmLargeInstall | None,
    retry: Callable[[], object],
) -> InstallRequest[T] | None:
    request = resolve()
    if confirm is None:
        return request

    while request is not None:
        try:
            destination = request.root.resolve()
        except (OSError, RuntimeError):
            return None
        decision = confirm(request.root, request.download_bytes, request.is_update)
        if isinstance(decision, DeferredInstall):
            decision.change_storage_and_retry(retry)
            return None
        if not decision:
            return None
        # The modal processes Qt events. Catalog, destination and task state may have changed.
        current = resolve()
        if current == request:
            try:
                if current.root.resolve() == destination:
                    return current
            except (OSError, RuntimeError):
                return None
        request = current
    return None


def is_c_drive(path: PurePath) -> bool:
    return path.drive.casefold() == "c:"
