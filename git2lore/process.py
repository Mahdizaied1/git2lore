"""Timeout used by external Git and Lore commands."""

from contextlib import contextmanager
from contextvars import ContextVar

DEFAULT_TIMEOUT = 60
command_timeout = ContextVar("command_timeout", default=DEFAULT_TIMEOUT)


@contextmanager
def with_command_timeout(seconds):
    token = command_timeout.set(seconds)
    try:
        yield
    finally:
        command_timeout.reset(token)
