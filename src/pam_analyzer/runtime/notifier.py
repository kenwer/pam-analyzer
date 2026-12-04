from PySide6.QtCore import QObject, Signal


class Notifier(QObject):
    """The channel services post transient status messages and errors through.

    MainWindow shows message in the status bar and error as a toast. How long
    either stays is presentation, so the window decides it. Post from the UI
    thread only.
    """

    message = Signal(str)
    error = Signal(str, str)  # title, text

    def post_message(self, text: str) -> None:
        self.message.emit(text)

    def post_error(self, title: str, text: str) -> None:
        self.error.emit(title, text)
