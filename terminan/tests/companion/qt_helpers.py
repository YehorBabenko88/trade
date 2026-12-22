"""Shared Qt polling helpers for companion UI tests."""
import asyncio
import time


def pump(app, predicate, timeout=5):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app.processEvents()
        if predicate():
            return
        time.sleep(.01)
    assert predicate(), 'Qt state did not settle'


async def until(app, predicate, timeout=10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app.processEvents()
        if predicate():
            return
        await asyncio.sleep(.01)
    assert predicate(), 'state did not settle'
