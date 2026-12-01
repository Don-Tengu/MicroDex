"""The long-lived runtime around the LangGraph turn loop."""

from microdex.runtime.protocol import Interrupt, Shutdown, TurnInput

__all__ = [
    "Interrupt",
    "MicrodexThread",
    "Shutdown",
    "ThreadManager",
    "TurnInput",
]


def __getattr__(name: str):
    """Keep runtime primitives importable without compiling the agent graph."""

    if name == "MicrodexThread":
        from microdex.runtime.thread import MicrodexThread

        return MicrodexThread
    if name == "ThreadManager":
        from microdex.runtime.thread_manager import ThreadManager

        return ThreadManager
    raise AttributeError(name)
