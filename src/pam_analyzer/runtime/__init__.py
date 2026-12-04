"""Facilities the other services use: TaskRunner for background work, Notifier for messages. Imports only QtCore from PySide6."""

from .activity import Activity
from .notifier import Notifier
from .task import Task, TaskCancelled, TaskContext
from .task_runner import MAX_THREADS, TaskRunner
from .task_scope import TaskScope

__all__ = [
    "MAX_THREADS",
    "Activity",
    "Notifier",
    "Task",
    "TaskCancelled",
    "TaskContext",
    "TaskRunner",
    "TaskScope",
]
