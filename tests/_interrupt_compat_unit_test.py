#!/usr/bin/env python3
"""Stop/Cancel reaches async gates on ComfyUI 0.48+ (per-prompt interrupts).

ComfyUI 0.48 runs prompts as tasks on one worker loop. While an async node
(Review Gate, SelfLift Seed Hunt) awaits, its prompt releases the executor
turn, and ``PromptExecutor.interrupt(prompt_id)`` only records
``run.interrupted = True`` without setting the global interrupt flag. These
tests use mock ComfyUI modules; no real ComfyUI install is touched.
"""
import asyncio
import contextvars
import importlib.util
from pathlib import Path
import sys
import types
import unittest

ROOT = Path(__file__).resolve().parents[1]


class InterruptProcessingException(Exception):
    pass


def install_mock_comfy(global_flag):
    model_management = types.ModuleType("comfy.model_management")
    model_management.InterruptProcessingException = InterruptProcessingException

    def throw_exception_if_processing_interrupted():
        if global_flag["value"]:
            global_flag["value"] = False
            raise InterruptProcessingException()

    model_management.throw_exception_if_processing_interrupted = (
        throw_exception_if_processing_interrupted)
    comfy = types.ModuleType("comfy")
    comfy.model_management = model_management
    utils = types.ModuleType("comfy_execution.utils")
    utils.current_prompt_id = contextvars.ContextVar(
        "current_prompt_id", default=None)
    utils.get_executing_context = lambda: None
    comfy_execution = types.ModuleType("comfy_execution")
    comfy_execution.utils = utils
    sys.modules.update({
        "comfy": comfy,
        "comfy.model_management": model_management,
        "comfy_execution": comfy_execution,
        "comfy_execution.utils": utils,
    })
    return utils


class Run:
    def __init__(self, prompt_id):
        self.prompt_id = prompt_id
        self.interrupted = False


class Executor:
    """Mirror of ComfyUI 0.48 PromptExecutor.interrupt semantics."""

    def __init__(self, global_flag):
        self.runs = []
        self.turn_holder = None
        self.global_flag = global_flag

    def interrupt(self, prompt_id=None):
        for run in self.runs:
            if prompt_id is None or run.prompt_id == prompt_id:
                run.interrupted = True
                if run is self.turn_holder:
                    self.global_flag["value"] = True


def load_module(executor):
    server_module = types.ModuleType("server")

    class PromptServer:
        instance = types.SimpleNamespace(
            prompt_queue=types.SimpleNamespace(
                interrupt_prompt=executor.interrupt))

    server_module.PromptServer = PromptServer
    sys.modules["server"] = server_module
    spec = importlib.util.spec_from_file_location(
        "h3_interrupt_compat_under_test", ROOT / "interrupt_compat.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class InterruptCompatTest(unittest.TestCase):
    def setUp(self):
        self.flag = {"value": False}
        self.utils = install_mock_comfy(self.flag)
        self.executor = Executor(self.flag)
        self.compat = load_module(self.executor)

    def test_blocked_async_run_sees_targeted_cancel(self):
        run = Run("prompt-a")
        self.executor.runs.append(run)
        token = self.utils.current_prompt_id.set("prompt-a")
        try:
            self.compat.throw_if_interrupted()  # nothing requested yet
            # The gate is waiting, so this run is not the turn holder.
            self.executor.interrupt("prompt-a")
            self.assertFalse(self.flag["value"])
            with self.assertRaises(InterruptProcessingException):
                self.compat.throw_if_interrupted()
        finally:
            self.utils.current_prompt_id.reset(token)

    def test_global_stop_reaches_blocked_async_run(self):
        self.executor.runs.append(Run("prompt-a"))
        token = self.utils.current_prompt_id.set("prompt-a")
        try:
            self.executor.interrupt(None)
            with self.assertRaises(InterruptProcessingException):
                self.compat.throw_if_interrupted()
        finally:
            self.utils.current_prompt_id.reset(token)

    def test_other_prompt_cancel_does_not_leak(self):
        self.executor.runs.extend([Run("prompt-a"), Run("prompt-b")])
        token = self.utils.current_prompt_id.set("prompt-a")
        try:
            self.executor.interrupt("prompt-b")
            self.compat.throw_if_interrupted()
        finally:
            self.utils.current_prompt_id.reset(token)

    def test_turn_holder_global_flag_still_honored(self):
        run = Run("prompt-a")
        self.executor.runs.append(run)
        self.executor.turn_holder = run
        token = self.utils.current_prompt_id.set("prompt-a")
        try:
            self.executor.interrupt("prompt-a")
            self.assertTrue(self.flag["value"])
            with self.assertRaises(InterruptProcessingException):
                self.compat.throw_if_interrupted()
        finally:
            self.utils.current_prompt_id.reset(token)

    def test_older_comfyui_without_runs_uses_global_flag(self):
        # ComfyUI <= 0.47: interrupt_prompt is a plain function, no runs.
        sys.modules["server"].PromptServer.instance.prompt_queue = (
            types.SimpleNamespace(interrupt_prompt=None))
        self.compat.throw_if_interrupted()
        self.flag["value"] = True
        with self.assertRaises(InterruptProcessingException):
            self.compat.throw_if_interrupted()

    def test_async_wait_task_observes_cancel(self):
        run = Run("prompt-a")
        self.executor.runs.append(run)

        async def gate():
            # Task created inside the prompt context, as ComfyUI does.
            while True:
                self.compat.throw_if_interrupted()
                await asyncio.sleep(0.01)

        async def scenario():
            self.utils.current_prompt_id.set("prompt-a")
            task = asyncio.create_task(gate())
            await asyncio.sleep(0.03)
            self.executor.interrupt("prompt-a")
            with self.assertRaises(InterruptProcessingException):
                await asyncio.wait_for(task, 1.0)

        asyncio.run(scenario())


if __name__ == "__main__":
    unittest.main()
