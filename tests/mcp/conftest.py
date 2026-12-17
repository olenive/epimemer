"""Fixtures shared by the MCP server's tests."""

import logging
import os
from collections.abc import AsyncIterator, Iterator

import pytest

from epimemer.mcp.server import app_lifespan, mcp


@pytest.fixture
async def started_deps(monkeypatch, tmp_path) -> AsyncIterator[dict]:
    """What the real lifespan yields: the values a server reads once, at startup.

    In-memory storage, the mock embedding provider and visualization off, with
    every `EPIMEMER_` variable of the developer's shell removed first. The
    `epimemer` logger is given back afterwards, because `setup_logging` swaps
    its handlers for one writing into `tmp_path`.
    """
    # The two that name the settings files stay: they point at empty files,
    # and without them the developer's own would be read.
    for name in [key for key in os.environ if key.startswith("EPIMEMER_")]:
        if not name.endswith("_CONFIG"):
            monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("EPIMEMER_LOG_FILE", str(tmp_path / "epimemer.log"))
    monkeypatch.setenv("EPIMEMER_STORAGE_BACKEND", "memory")
    monkeypatch.setenv("EPIMEMER_EMBEDDING_PROVIDER", "mock")
    monkeypatch.setenv("EPIMEMER_VIZ_ENABLED", "false")
    logger = logging.getLogger("epimemer")
    handlers, level = logger.handlers[:], logger.level
    try:
        async with app_lifespan(mcp) as deps:
            yield deps
    finally:
        for handler in logger.handlers:
            handler.close()
        logger.handlers[:] = handlers
        logger.setLevel(level)


@pytest.fixture
def tool_log() -> Iterator[list[dict]]:
    """The structured entry of every tool call logged while the test runs."""
    entries: list[dict] = []
    handler = logging.Handler()
    handler.emit = lambda record: entries.append(record.structured_data)
    logger = logging.getLogger("epimemer.mcp")
    logger.addHandler(handler)
    try:
        yield entries
    finally:
        logger.removeHandler(handler)
