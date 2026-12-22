"""Tests for structured JSON logging."""

import json
import logging

from epimemer.logging.structured import (
    JSONFormatter,
    ToolInvocationLog,
    log_tool_call,
    setup_logging,
)


class TestJSONFormatter:
    def test_outputs_valid_json(self):
        formatter = JSONFormatter()
        record = logging.LogRecord(
            name="test",
            level=logging.INFO,
            pathname="",
            lineno=0,
            msg="hello",
            args=(),
            exc_info=None,
        )
        output = formatter.format(record)
        parsed = json.loads(output)
        assert parsed["level"] == "INFO"
        assert parsed["message"] == "hello"
        assert "timestamp" in parsed

    def test_includes_structured_data(self):
        formatter = JSONFormatter()
        record = logging.LogRecord(
            name="test",
            level=logging.INFO,
            pathname="",
            lineno=0,
            msg="test",
            args=(),
            exc_info=None,
        )
        record.structured_data = {"tool": "epimemer.ingest", "latency_ms": 42.5}
        # Two servers opening the same graph can share a log file.
        record.process = 12345
        output = formatter.format(record)
        parsed = json.loads(output)
        assert parsed["process_id"] == 12345
        assert parsed["data"]["tool"] == "epimemer.ingest"
        assert parsed["data"]["latency_ms"] == 42.5


class TestToolInvocationLog:
    def test_model_validates(self):
        entry = ToolInvocationLog(
            tool_name="epimemer.search",
            input_summary="query=hello",
            output_summary="nodes=3",
            latency_ms=15.2,
            nodes_touched=3,
        )
        assert entry.tool_name == "epimemer.search"
        assert entry.latency_ms == 15.2
        assert entry.error is None

    def test_defaults(self):
        entry = ToolInvocationLog(tool_name="test")
        assert entry.input_summary == ""
        assert entry.timestamp is not None

    def test_no_llm_calls_field(self):
        assert "llm_calls" not in ToolInvocationLog.model_fields


class TestLogToolCall:
    def test_emits_to_logger(self):
        # Set up logging to capture output
        setup_logging(level="DEBUG")
        logger = logging.getLogger("epimemer.mcp")

        # Add a handler that captures records
        captured: list[logging.LogRecord] = []

        class CaptureHandler(logging.Handler):
            def emit(self, record):
                captured.append(record)

        handler = CaptureHandler()
        logger.addHandler(handler)

        try:
            entry = ToolInvocationLog(
                tool_name="epimemer.ingest",
                input_summary="content_length=100",
                output_summary="segments=2",
                latency_ms=50.0,
                nodes_touched=6,
            )
            log_tool_call(entry)

            assert len(captured) >= 1
            record = captured[-1]
            assert hasattr(record, "structured_data")
            assert record.structured_data["tool_name"] == "epimemer.ingest"
            assert record.structured_data["nodes_touched"] == 6
        finally:
            logger.removeHandler(handler)


def test_every_documented_log_level_still_records_an_error(tmp_path):
    """A level that filtered ERROR would hide the one message worth keeping.

    `EPIMEMER_LOG_LEVEL` takes the four names the README lists, and the line a
    server writes when it cannot start has to survive all of them.
    """
    logger = logging.getLogger("epimemer")
    handlers, level = logger.handlers[:], logger.level
    try:
        for name in ["DEBUG", "INFO", "WARNING", "ERROR"]:
            log_file = tmp_path / f"{name}.log"
            setup_logging(level=name, log_file=str(log_file))
            logging.getLogger("epimemer.mcp.server").error("Epimemer failed to start: %s", "why")

            # Read before closing anything: a FileHandler flushes each record as
            # it writes it, which is what lets a failing process be read after.
            assert "failed to start: why" in log_file.read_text(), f"{name} swallowed it"
    finally:
        for handler in logger.handlers:
            handler.close()
        logger.handlers[:] = handlers
        logger.setLevel(level)
