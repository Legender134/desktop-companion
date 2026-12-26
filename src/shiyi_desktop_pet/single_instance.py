"""Windows single-instance ownership and newline-delimited local IPC."""

from __future__ import annotations

import ctypes
import logging
import sys
import time
from collections.abc import Callable

from PySide6.QtCore import QCoreApplication, QEventLoop, QMetaObject, QObject, QTimer, Signal
from PySide6.QtNetwork import QLocalServer, QLocalSocket


MUTEX_NAME = r"Local\DesktopCompanion.Singleton.v2"
SERVER_NAME = "DesktopCompanion.IPC.v2"
ERROR_ALREADY_EXISTS = 183
_VALID_COMMANDS = frozenset({"activate", "quit"})
_MAX_BUFFER_BYTES = 4_096
_MAX_OPEN_SOCKETS = 64
_LOGGER = logging.getLogger(__name__)


class _WindowsMutex:
    """Own a named Win32 mutex without waiting on another process."""

    def __init__(self, name: str) -> None:
        if sys.platform != "win32":
            raise OSError("the desktop application is supported only on Windows")

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self._release = kernel32.ReleaseMutex
        self._release.argtypes = (ctypes.c_void_p,)
        self._release.restype = ctypes.c_int
        self._close = kernel32.CloseHandle
        self._close.argtypes = (ctypes.c_void_p,)
        self._close.restype = ctypes.c_int
        create = kernel32.CreateMutexW
        create.argtypes = (ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p)
        create.restype = ctypes.c_void_p

        ctypes.set_last_error(0)
        self._handle = create(None, True, name)
        if not self._handle:
            raise ctypes.WinError(ctypes.get_last_error())
        self.already_exists = ctypes.get_last_error() == ERROR_ALREADY_EXISTS
        self._owns_mutex = not self.already_exists

    def close(self) -> None:
        handle = self._handle
        if handle is None:
            return
        self._handle = None
        if self._owns_mutex:
            self._release(handle)
        self._close(handle)


class SingleInstanceGuard(QObject):
    """Acquire application ownership or send a command to the current owner."""

    command_received = Signal(str)

    def __init__(
        self,
        instance_name: str = MUTEX_NAME,
        *,
        server_name: str | None = None,
        timeout_ms: int = 1_000,
        mutex_factory: Callable[[str], object] = _WindowsMutex,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        if not instance_name:
            raise ValueError("instance_name must not be empty")
        if timeout_ms <= 0:
            raise ValueError("timeout_ms must be positive")
        self.instance_name = instance_name
        self.server_name = server_name or (
            SERVER_NAME if instance_name == MUTEX_NAME else f"{instance_name}.IPC"
        )
        self.timeout_ms = timeout_ms
        self._mutex_factory = mutex_factory
        self._mutex: object | None = None
        self._server: QLocalServer | None = None
        self._sockets: dict[int, QLocalSocket] = {}
        self._buffers: dict[int, bytearray] = {}
        self._socket_connections: dict[int, tuple[QMetaObject.Connection, ...]] = {}
        self._owner = False
        self.last_delivery_succeeded: bool | None = None

    @property
    def is_owner(self) -> bool:
        return self._owner

    def acquire(self, command: str = "activate") -> bool:
        if command not in _VALID_COMMANDS:
            raise ValueError(f"unsupported IPC command: {command}")
        if self._owner:
            return True
        if self._mutex is not None:
            return False

        # A duplicate handle keeps the mutex alive even if the old owner
        # exits during IPC. Release it before trying to become the owner.
        for attempt in range(2):
            mutex = self._mutex_factory(self.instance_name)
            self._mutex = mutex
            if not getattr(mutex, "already_exists", False):
                break
            try:
                self.last_delivery_succeeded = self._send(command)
            finally:
                mutex.close()
                self._mutex = None
            if self.last_delivery_succeeded or command != "activate" or attempt:
                return False

        server = QLocalServer(self)
        self._server = server
        try:
            server.newConnection.connect(self._accept_connections)
            QLocalServer.removeServer(self.server_name)
            if not server.listen(self.server_name):
                raise OSError(f"could not listen on local IPC server: {server.errorString()}")
        except BaseException:
            self._server = None
            self._mutex = None
            try:
                server.close()
                server.deleteLater()
            finally:
                mutex.close()
            raise
        self._owner = True
        return True

    def wait_for_release(self, *, timeout_sec: float = 8.0) -> bool:
        """Wait until a fresh mutex can be created, without opening an IPC server."""
        deadline = time.monotonic() + timeout_sec
        while True:
            mutex = self._mutex_factory(self.instance_name)
            try:
                if not mutex.already_exists:
                    return True
            finally:
                mutex.close()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            self._wait_with_events(max(1, int(min(0.1, remaining) * 1_000)))

    def _send(self, command: str) -> bool:
        deadline = time.monotonic() + self.timeout_ms / 1000.0
        while True:
            remaining_ms = self._remaining_ms(deadline)
            if remaining_ms <= 0:
                _LOGGER.warning("Could not connect to the running desktop-pet instance")
                return False

            socket = QLocalSocket()
            socket.connectToServer(self.server_name)
            if socket.waitForConnected(min(50, remaining_ms)):
                return self._send_connected(socket, command, deadline)
            socket.abort()
            remaining_ms = self._remaining_ms(deadline)
            if remaining_ms > 0:
                self._wait_with_events(min(10, remaining_ms))

    def _send_connected(
        self,
        socket: QLocalSocket,
        command: str,
        deadline: float,
    ) -> bool:
        delivered = False
        try:
            if socket.write(f"{command}\n".encode("utf-8")) < 0:
                _LOGGER.warning("Could not deliver command to the desktop-pet instance")
                return False
            socket.flush()
            # This also makes two guards deterministic when exercised in one
            # process: the owner can accept and drain its local socket before
            # this short-lived sender is destroyed.
            while socket.bytesToWrite() and self._remaining_ms(deadline) > 0:
                QCoreApplication.processEvents()
                socket.flush()
                if socket.bytesToWrite():
                    self._wait_with_events(
                        min(5, self._remaining_ms(deadline))
                    )
            if socket.bytesToWrite():
                _LOGGER.warning("Could not flush command to the desktop-pet instance")
                return False
            delivered = True
            socket.disconnectFromServer()
            return True
        finally:
            if not delivered:
                socket.abort()

    @staticmethod
    def _remaining_ms(deadline: float) -> int:
        return max(0, int((deadline - time.monotonic()) * 1_000))

    @staticmethod
    def _wait_with_events(milliseconds: int) -> None:
        if milliseconds <= 0:
            return
        if QCoreApplication.instance() is None:
            time.sleep(milliseconds / 1_000.0)
            return
        loop = QEventLoop()
        QTimer.singleShot(milliseconds, loop.quit)
        loop.exec()

    def _accept_connections(self) -> None:
        server = self._server
        if server is None:
            return
        while self._server is server and server.hasPendingConnections():
            socket = server.nextPendingConnection()
            if socket is None:
                break
            key = id(socket)
            self._sockets[key] = socket
            if len(self._sockets) > _MAX_OPEN_SOCKETS:
                self._drop_socket(socket, abort=True)
                continue
            self._buffers[key] = bytearray()
            socket.setReadBufferSize(_MAX_BUFFER_BYTES + 1)
            self._socket_connections[key] = (
                socket.readyRead.connect(lambda current=socket: self._read_socket(current)),
                socket.disconnected.connect(lambda current=socket: self._finish_socket(current)),
                socket.errorOccurred.connect(lambda error, current=socket: self._socket_error(current, error)),
            )
            self._read_socket(socket)

    def _read_socket(self, socket: QLocalSocket) -> None:
        key = id(socket)
        buffer = self._buffers.get(key)
        if buffer is None:
            return
        if len(buffer) + socket.bytesAvailable() > _MAX_BUFFER_BYTES:
            self._drop_socket(socket, abort=True)
            return
        buffer.extend(bytes(socket.readAll()))
        while b"\n" in buffer:
            raw, _, remainder = buffer.partition(b"\n")
            buffer[:] = remainder
            try:
                command = raw.decode("utf-8", errors="strict")
            except UnicodeDecodeError:
                continue
            if command in _VALID_COMMANDS:
                self.command_received.emit(command)
                if self._buffers.get(key) is not buffer:
                    return  # A command handler can synchronously close the server.

    def _socket_error(self, socket: QLocalSocket, error: QLocalSocket.LocalSocketError) -> None:
        if error == QLocalSocket.LocalSocketError.PeerClosedError:
            self._finish_socket(socket)
        else:
            self._drop_socket(socket, abort=True)

    def _finish_socket(self, socket: QLocalSocket) -> None:
        try:
            self._read_socket(socket)
        finally:
            self._drop_socket(socket)

    def _drop_socket(self, socket: QLocalSocket, *, abort: bool = False) -> None:
        key = id(socket)
        if self._sockets.pop(key, None) is None:
            return
        self._buffers.pop(key, None)
        for connection in self._socket_connections.pop(key, ()):
            QObject.disconnect(connection)
        try:
            if abort:
                socket.abort()
        finally:
            socket.deleteLater()

    def close(self) -> None:
        server = self._server
        self._server = None
        mutex = self._mutex
        self._mutex = None
        self._owner = False
        try:
            for socket in tuple(self._sockets.values()):
                self._drop_socket(socket, abort=True)
        finally:
            try:
                if server is not None:
                    server.newConnection.disconnect(self._accept_connections)
                    server.close()
                    QLocalServer.removeServer(self.server_name)
                    server.deleteLater()
            finally:
                if mutex is not None:
                    mutex.close()
