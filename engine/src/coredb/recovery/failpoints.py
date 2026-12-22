"""Named no-op hooks for crash-injection tests."""
from __future__ import annotations

import os
from typing import Callable, Dict


_HOOKS: Dict[str, Callable[[], None]] = {}


def register(name: str, hook: Callable[[], None]) -> None:
    _HOOKS[name] = hook


def unregister(name: str) -> None:
    _HOOKS.pop(name, None)


def clear() -> None:
    _HOOKS.clear()


def fire(name: str) -> None:
    hook = _HOOKS.get(name)
    if hook is not None:
        hook()


def exit_hook(name: str) -> Callable[[], None]:
    def hook() -> None:
        os._exit(99)

    return hook
