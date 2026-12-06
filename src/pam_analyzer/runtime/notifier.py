from PySide6.QtCore import QObject, Signal


class Notifier(QObject):
    """The channel services post transient status messages, refusals and errors through.

    MainWindow shows message in the status bar, info (a refused command) as an
    info toast and error as an error toast. How long each stays is presentation,
    so the window decides it. Post from the UI thread only.
    """

    message = Signal(str)
    info = Signal(str, str)  # title, text
    error = Signal(str, str)  # title, text

    def post_message(self, text: str) -> None:
        self.message.emit(text)

    def post_info(self, title: str, text: str) -> None:
        self.info.emit(title, text)

    def post_error(self, title: str, text: str) -> None:
        self.error.emit(title, text)
