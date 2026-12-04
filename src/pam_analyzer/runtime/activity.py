import weakref
from collections.abc import Callable

from .task_scope import TaskScope


class Activity:
    """A piece of work the user started and would want to be asked about before it stops.

    A registration handle from TaskRunner.begin_activity, owned by the service
    that began it. Prompts list activities, and the tab lock follows the
    exclusive one. Plain Python.
    """

    def __init__(
        self,
        label: str,
        scope: TaskScope,
        exclusive: bool,
        end: weakref.WeakMethod[Callable[[Activity], None]],
    ) -> None:
        self.label = label
        self.scope = scope
        self.exclusive = exclusive
        self._end = end
        self._ended = False

    def end(self) -> None:
        """Unregister the activity. UI thread only. A second call does nothing."""
        if self._ended:
            return
        self._ended = True
        if (end := self._end()) is not None:
            end(self)
