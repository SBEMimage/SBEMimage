from qtpy.QtCore import Qt
from qtpy.QtWidgets import QDialog
from qtpy.uic import loadUi

import utils


class TCPSettingsDlg(QDialog):
    """Specify the host, port and timeout for TCP requests during acquisition.
    Currently only used for remote control through the Napari SBEMViewer plugin.
    """

    def __init__(self, tcp_remote, acq):
        super().__init__()
        loadUi('gui/tcp_settings_dlg.ui', self)
        self.tcp_remote = tcp_remote
        self.acq = acq
        self.setWindowModality(Qt.ApplicationModal)
        self.setWindowIcon(utils.get_window_icon())
        self.setFixedSize(self.size())
        self.lineEdit_host.setText(self.tcp_remote.host)
        self.spinBox_port.setValue(self.tcp_remote.port)
        self.spinBox_timeout.setValue(self.tcp_remote.timeout)
        self.pushButton_testConnection.clicked.connect(self._on_test_connection)
        self.show()

    def _on_test_connection(self):
        success, error_msg = self.acq.run_tcp_exchange()
        if not success:
            utils.log_error('CTRL', error_msg)

    def accept(self):
        self.tcp_remote.host = self.lineEdit_host.text()
        self.tcp_remote.port = self.spinBox_port.value()
        self.tcp_remote.timeout = self.spinBox_timeout.value()
        super().accept()
