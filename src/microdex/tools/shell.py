"""Prepare a shell invocation; ToolOrchestrator owns dispatch and supervision."""


def shell_argv(command: str) -> list[str]:
    return ["/bin/sh", "-c", command]
