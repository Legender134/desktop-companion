from uuid import uuid4

from PySide6.QtCore import QCoreApplication, QEvent, QTimer
from PySide6.QtNetwork import QLocalSocket

from shiyi_desktop_pet import single_instance
from shiyi_desktop_pet.single_instance import MUTEX_NAME, SERVER_NAME, SingleInstanceGuard


def test_v2_uses_an_independent_product_instance_identity():
    assert MUTEX_NAME == r"Local\DesktopCompanion.Singleton.v2"
    assert SERVER_NAME == "DesktopCompanion.IPC.v2"


def test_second_guard_sends_activate_to_first(qtbot):
    instance_name = f"DesktopCompanion.Test.{uuid4().hex}"
    first = SingleInstanceGuard(instance_name)
    assert first.acquire()

    with qtbot.waitSignal(first.command_received) as signal:
        second = SingleInstanceGuard(instance_name)
        assert not second.acquire(command="activate")

    assert signal.args == ["activate"]
    second.close()
    first.close()


def test_second_guard_sends_quit_and_owner_close_is_idempotent(qtbot):
    instance_name = f"DesktopCompanion.Test.{uuid4().hex}"
    first = SingleInstanceGuard(instance_name)
    assert first.acquire()

    with qtbot.waitSignal(first.command_received) as signal:
        second = SingleInstanceGuard(instance_name)
        assert not second.acquire(command="quit")

    assert signal.args == ["quit"]
    second.close()
    first.close()
    first.close()


def test_guard_rejects_unknown_command():
    instance_name = f"DesktopCompanion.Test.{uuid4().hex}"
    guard = SingleInstanceGuard(instance_name)
    try:
        with __import__("pytest").raises(ValueError):
            guard.acquire(command="digits")
    finally:
        guard.close()


def test_guard_validation_owner_properties_and_missing_peer():
    with __import__("pytest").raises(ValueError):
        SingleInstanceGuard("")
    with __import__("pytest").raises(ValueError):
        SingleInstanceGuard("test", timeout_ms=0)

    instance_name = f"DesktopCompanion.Test.{uuid4().hex}"
    owner = SingleInstanceGuard(instance_name)
    try:
        assert not owner.is_owner
        assert owner.acquire()
        assert owner.is_owner
        assert owner.acquire()
    finally:
        owner.close()

    class ExistingMutex:
        already_exists = True

        def __init__(self):
            self.closed = False

        def close(self):
            self.closed = True

    missing = ExistingMutex()
    peer = SingleInstanceGuard(
        f"DesktopCompanion.Test.{uuid4().hex}",
        timeout_ms=10,
        mutex_factory=lambda name: missing,
    )
    assert not peer.acquire()
    assert peer.last_delivery_succeeded is False
    assert missing.closed


def test_existing_mutex_retries_until_delayed_server_listens(qtbot):
    instance_name = f"DesktopCompanion.Test.{uuid4().hex}"

    class Mutex:
        def __init__(self, already_exists):
            self.already_exists = already_exists
            self.closed = False

        def close(self):
            self.closed = True

    owner_mutex = Mutex(False)
    sender_mutex = Mutex(True)
    owner = SingleInstanceGuard(
        instance_name,
        mutex_factory=lambda name: owner_mutex,
    )
    sender = SingleInstanceGuard(
        instance_name,
        timeout_ms=1_000,
        mutex_factory=lambda name: sender_mutex,
    )

    QTimer.singleShot(50, owner.acquire)
    try:
        with qtbot.waitSignal(owner.command_received, timeout=2_000) as signal:
            assert not sender.acquire(command="activate")
        assert signal.args == ["activate"]
        assert sender.last_delivery_succeeded is True
        assert sender_mutex.closed
    finally:
        sender.close()
        owner.close()


def test_v22_reclaims_1000_local_sockets(qtbot):
    owner = SingleInstanceGuard(f"DesktopCompanion.Socket.Test.{uuid4().hex}")
    assert owner.acquire()
    server = owner._server
    baseline = len(server.findChildren(QLocalSocket))
    commands = []
    owner.command_received.connect(commands.append)
    try:
        for _ in range(1000):
            client = QLocalSocket()
            client.connectToServer(owner.server_name)
            assert client.waitForConnected(250)
            with qtbot.waitSignal(owner.command_received, timeout=1000):
                assert client.write(b"activate\n") == len(b"activate\n")
                client.flush()
            client.disconnectFromServer()
            QCoreApplication.processEvents()
        qtbot.waitUntil(lambda: len(commands) == 1000 and not owner._sockets, timeout=5000)
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        assert commands == ["activate"] * 1000
        assert len(server.findChildren(QLocalSocket)) == baseline
    finally:
        owner.close()


def test_ipc_ignores_invalid_and_truncated_frames_and_rejects_overflow(qtbot):
    owner = SingleInstanceGuard(f"DesktopCompanion.Socket.Test.{uuid4().hex}")
    assert owner.acquire()
    commands = []
    owner.command_received.connect(commands.append)

    def connect():
        client = QLocalSocket()
        client.connectToServer(owner.server_name)
        assert client.waitForConnected(250)
        qtbot.waitUntil(lambda: len(owner._sockets) == 1)
        return client

    def write(client, data):
        assert client.write(data) == len(data)
        client.flush()

    try:
        client = connect()
        write(client, b"typo\n\xff\nacti")
        qtbot.waitUntil(lambda: list(owner._buffers.values()) == [b"acti"])
        with qtbot.waitSignal(owner.command_received):
            write(client, b"vate\nqui")
        qtbot.waitUntil(lambda: list(owner._buffers.values()) == [b"qui"])
        client.disconnectFromServer()
        qtbot.waitUntil(lambda: not owner._sockets)
        assert commands == ["activate"]

        client = connect()
        write(client, b"x" * 4096)
        qtbot.waitUntil(lambda: [len(data) for data in owner._buffers.values()] == [4096])
        write(client, b"\nquit\n")
        qtbot.waitUntil(lambda: not owner._sockets)
        assert owner._buffers == {}
        assert commands == ["activate"]

        client = connect()
        write(client, b"truncated")
        qtbot.waitUntil(lambda: list(owner._buffers.values()) == [b"truncated"])
        owner.close()
        owner.close()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        assert owner._sockets == owner._buffers == {}
        assert owner.findChildren(QLocalSocket) == []
    finally:
        owner.close()


def test_ipc_bounds_incomplete_connections_and_accepts_again_after_disconnect(qtbot, monkeypatch):
    monkeypatch.setattr(single_instance, "_MAX_OPEN_SOCKETS", 2)
    owner = SingleInstanceGuard(f"DesktopCompanion.Socket.Test.{uuid4().hex}")
    assert owner.acquire()
    clients = []

    def connect():
        client = QLocalSocket()
        clients.append(client)
        client.connectToServer(owner.server_name)
        assert client.waitForConnected(250)
        return client

    try:
        first = connect()
        qtbot.waitUntil(lambda: len(owner._sockets) == 1)
        connect()
        qtbot.waitUntil(lambda: len(owner._sockets) == 2)
        excess = connect()
        qtbot.waitUntil(lambda: excess.state() == QLocalSocket.LocalSocketState.UnconnectedState)
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        assert len(owner._sockets) == len(owner.findChildren(QLocalSocket)) == 2

        first.disconnectFromServer()
        qtbot.waitUntil(lambda: len(owner._sockets) == 1)
        replacement = connect()
        with qtbot.waitSignal(owner.command_received) as event:
            assert replacement.write(b"activate\n") == len(b"activate\n")
            replacement.flush()
        assert event.args == ["activate"]
    finally:
        for client in clients:
            client.abort()
        owner.close()
