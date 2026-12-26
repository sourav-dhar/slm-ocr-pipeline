"""Stand-ins for the ``parse`` function's handle and for a ``modal.FunctionCall``,
which answer as ``modal`` 1.7.1 does."""

from collections.abc import Callable
from dataclasses import dataclass, field


@dataclass
class Call:
    """A ``modal.FunctionCall``: ``get(timeout=0)`` raises what it holds, or
    answers ``None`` once the call has returned."""

    raises: BaseException | None = None
    asked: list[float] = field(default_factory=list[float])

    def get(self, timeout: float) -> object:
        self.asked.append(timeout)
        if self.raises is not None:
            raise self.raises
        return None


@dataclass
class Spawned:
    object_id: str


@dataclass
class Stats:
    backlog: int = 0
    num_running_inputs: int = 0


@dataclass
class Parse:
    """The ``parse`` function: ``spawn`` and ``get_current_stats``."""

    stats: Stats = field(default_factory=Stats)
    spawned: list[str] = field(default_factory=list[str])
    # Runs in `spawn`, before it answers: a parse that starts at once.
    on_spawn: Callable[[str], None] = lambda job_id: None

    def spawn(self, job_id: str, /) -> Spawned:
        self.spawned.append(job_id)
        self.on_spawn(job_id)
        return Spawned(f"fc-{job_id}")

    def get_current_stats(self) -> Stats:
        return self.stats
