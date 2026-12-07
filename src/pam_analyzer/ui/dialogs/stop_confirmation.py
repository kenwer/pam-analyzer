from PySide6.QtWidgets import QMessageBox, QWidget


def confirm_stop(parent: QWidget, action: str, text: str) -> bool:
    """Ask whether to stop running work for action, e.g. "Quit". "Keep running" is the default."""
    box = QMessageBox(parent)
    box.setIcon(QMessageBox.Icon.Question)
    box.setWindowTitle(f"{action}?")
    box.setText(text)
    action_btn = box.addButton(action, QMessageBox.ButtonRole.DestructiveRole)
    keep_btn = box.addButton("Keep running", QMessageBox.ButtonRole.RejectRole)
    box.setDefaultButton(keep_btn)
    box.exec()
    return box.clickedButton() is action_btn
