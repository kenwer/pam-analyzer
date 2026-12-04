from enum import Enum


class TaskScope(Enum):
    """Which lifetime a task or activity belongs to."""

    PROJECT = "project"  # stopped when the open project is left
    APP = "app"  # survives a project switch, only quitting stops it
