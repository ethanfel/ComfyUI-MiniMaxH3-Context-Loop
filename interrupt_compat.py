"""Honor ComfyUI Stop/Cancel inside long-running async node waits.

Up to ComfyUI 0.47 every interrupt set the global flag that
``comfy.model_management.throw_exception_if_processing_interrupted`` reads.

ComfyUI 0.48 runs prompts as tasks on one worker loop. While an async node
awaits (Review Gate, SelfLift Seed Hunt), its prompt releases the executor
turn, and ``PromptExecutor.interrupt(prompt_id)`` then only records
``run.interrupted = True``: the global flag is set only for the turn holder.
A gate that polls only the global flag therefore never sees Stop, the
targeted ``/api/jobs/{id}/cancel`` or Cancel & reroll.

``throw_if_interrupted`` checks both. Raising ``InterruptProcessingException``
from the async task lets the executor report a normal
``execution_interrupted`` once the prompt reclaims its turn.
"""
from __future__ import annotations

from typing import Any


def _current_prompt_id() -> str | None:
    try:
        from comfy_execution.utils import current_prompt_id
    except ImportError:
        current_prompt_id = None
    if current_prompt_id is not None:
        value = current_prompt_id.get()
        if value:
            return str(value)
    try:
        from comfy_execution.utils import get_executing_context
    except ImportError:
        return None
    context = get_executing_context()
    value = getattr(context, "prompt_id", None)
    return str(value) if value else None


def _prompt_executor() -> Any:
    """The PromptExecutor main.py wires into ``prompt_queue.interrupt_prompt``."""
    try:
        from server import PromptServer
    except ImportError:
        return None
    queue = getattr(getattr(PromptServer, "instance", None), "prompt_queue", None)
    hook = getattr(queue, "interrupt_prompt", None)
    return getattr(hook, "__self__", None)


def prompt_interrupt_requested() -> bool:
    """True when ComfyUI recorded an interrupt for the executing prompt."""
    prompt_id = _current_prompt_id()
    if not prompt_id:
        return False
    executor = _prompt_executor()
    for run in list(getattr(executor, "runs", None) or ()):
        if str(getattr(run, "prompt_id", "")) == prompt_id:
            return bool(getattr(run, "interrupted", False))
    return False


def throw_if_interrupted() -> None:
    """Raise ComfyUI's InterruptProcessingException on Stop/Cancel."""
    try:
        import comfy.model_management as model_management
    except ImportError:
        return
    check = getattr(
        model_management, "throw_exception_if_processing_interrupted", None)
    if callable(check):
        check()
    if prompt_interrupt_requested():
        raise model_management.InterruptProcessingException()
