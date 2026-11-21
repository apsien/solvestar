"""Stopping the worker (ADR-013): SIGTERM, as when a container is stopped, or SIGINT ends its
run, after which Temporal's worker lets running activities finish (its graceful shutdown)."""

import asyncio
import os
import signal

import pytest

from solvestar_worker.__main__ import stop_on_signals

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT])
async def test_a_stop_signal_ends_the_run(signum: signal.Signals) -> None:
    stop = stop_on_signals()
    try:
        assert not stop.is_set()
        os.kill(os.getpid(), signum)
        await asyncio.wait_for(stop.wait(), timeout=2)
    finally:
        loop = asyncio.get_running_loop()
        for handled in (signal.SIGTERM, signal.SIGINT):
            loop.remove_signal_handler(handled)
