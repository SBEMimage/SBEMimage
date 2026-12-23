"""Tests for TCPRemote.py and its settings dialog"""

import socket
import threading
import pytest
from unittest.mock import MagicMock

from dialog.TCPSettingsDlg import TCPSettingsDlg
from TCPRemote import TCPRemote


@pytest.fixture
def server():
    with socket.create_server(('localhost', 0)) as server_socket:
        yield server_socket


def create_remote(port, timeout):
    return TCPRemote({'acq': {'tcp_host': 'localhost', 'tcp_port': str(port), 'tcp_timeout': str(timeout)}})


def test_server_without_reply_times_out(server):
    remote = create_remote(server.getsockname()[1], 1)
    with pytest.raises(TimeoutError):
        remote.send({})


@pytest.mark.parametrize('timeout', [0, 30])
def test_reply_is_received(server, timeout):
    def reply():
        connection, _ = server.accept()
        with connection:
            connection.recv(1024)
            connection.sendall(b'{"commands": []}\n')

    thread = threading.Thread(target=reply, daemon=True)
    thread.start()
    assert create_remote(server.getsockname()[1], timeout).send({'z_depth': 0}) == {'commands': []}
    thread.join()


def test_settings_dialog(qtbot):
    remote = create_remote(8888, 60)
    dialog = TCPSettingsDlg(remote, MagicMock())
    qtbot.addWidget(dialog)
    assert dialog.spinBox_timeout.value() == 60
    dialog.spinBox_timeout.setValue(120)
    dialog.accept()
    remote.save_to_cfg()
    assert remote.cfg['acq'] == {'tcp_host': 'localhost', 'tcp_port': '8888', 'tcp_timeout': '120'}
