"""Tests for OTLP export resilience: outage circuit breaker, tracked batching, and CloudWatch EMF alarms."""

from __future__ import annotations

import json
import logging
import warnings
from typing import TYPE_CHECKING

from opentelemetry._logs import LogRecord
from opentelemetry.context import Context, get_value
from opentelemetry.instrumentation.utils import _SUPPRESS_INSTRUMENTATION_KEY
from opentelemetry.sdk._logs import LoggerProvider, LoggingHandler, ReadWriteLogRecord
from opentelemetry.sdk._logs.export import (
    InMemoryLogRecordExporter,
    LogRecordExportResult,
)
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SpanExportResult
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from i_dot_ai_utilities.observability import _emf
from i_dot_ai_utilities.observability.__tests__.conftest import ControllableLogExporter, FakeClock

if TYPE_CHECKING:
    from collections.abc import Sequence

    import pytest
    from opentelemetry.sdk._logs import ReadableLogRecord
from i_dot_ai_utilities.observability._emf import (
    EMF_EVENT_NAME,
    EMF_METRIC_NAME,
    EMF_NAMESPACE,
    RateLimitedFailureSignal,
)
from i_dot_ai_utilities.observability._export import (
    ExportCircuitBreaker,
    FailureReportingExporter,
    FailureReportingSpanExporter,
    LambdaLogRecordProcessor,
    LambdaSpanProcessor,
)
from i_dot_ai_utilities.observability._lambda import emit_lambda_export_failure, flush_lambda_logs


class TestExportCircuitBreaker:
    """Process-local breaker skips synchronous Lambda flushes for a cooldown window after an outage."""

    def test_opens_on_failure_and_closes_once_cooldown_window_elapses(self) -> None:
        clock = FakeClock()
        breaker = ExportCircuitBreaker(open_seconds=30.0, clock=clock)
        assert not breaker.is_open()

        breaker.record_failure()
        assert breaker.is_open()

        clock.advance(29.9)
        assert breaker.is_open()

        clock.advance(0.2)
        assert not breaker.is_open()

    def test_closes_immediately_on_successful_export(self) -> None:
        clock = FakeClock()
        breaker = ExportCircuitBreaker(open_seconds=30.0, clock=clock)
        breaker.record_failure()
        assert breaker.is_open()

        breaker.record_success()
        assert not breaker.is_open()


class TestLambdaLogRecordProcessor:
    """Bounded deque Lambda processor suppresses self-instrumentation, tracks failures, and caps outage flushes."""

    def test_records_failed_status_and_raised_exceptions_and_suppresses_instrumentation(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("OTEL_BLRP_MAX_QUEUE_SIZE", "not-an-int")
        monkeypatch.setenv("OTEL_BLRP_MAX_EXPORT_BATCH_SIZE", "0")
        suppression_flags: list[bool] = []

        class _CheckingExporter(ControllableLogExporter):
            def export(self, batch: Sequence[ReadableLogRecord]) -> LogRecordExportResult:
                suppression_flags.append(bool(get_value(_SUPPRESS_INSTRUMENTATION_KEY)))
                return super().export(batch)

        clock = FakeClock()
        breaker = ExportCircuitBreaker(open_seconds=30.0, clock=clock)
        delegate = _CheckingExporter(result=LogRecordExportResult.FAILURE)
        processor = LambdaLogRecordProcessor(delegate, breaker)

        processor.on_emit(ReadWriteLogRecord(LogRecord(body="m1")))
        assert processor.has_pending is True
        assert processor.force_flush() is False
        assert suppression_flags == [True]
        assert breaker.is_open()
        assert processor.consume_export_failure() is True
        assert processor.consume_export_failure() is False

        breaker.record_success()
        delegate.raise_on_export = True
        processor.on_emit(ReadWriteLogRecord(LogRecord(body="m2")))
        assert processor.force_flush() is False
        assert breaker.is_open()
        assert processor.consume_export_failure() is True

        processor.shutdown()
        processor.shutdown()  # idempotent
        assert delegate.shutdown_called is True
        processor.on_emit(ReadWriteLogRecord(LogRecord(body="ignored-after-shutdown")))
        assert processor.has_pending is False
        assert processor.force_flush() is False

    def test_buffers_records_in_fifo_order_preserving_trace_ids_while_breaker_is_open_and_flushes_after_cooldown(
        self,
    ) -> None:
        """Buffered records clear ``Context()`` to avoid pinning spans in memory while keeping hex IDs and order."""
        tracer = TracerProvider().get_tracer("test.breaker.fifo")
        clock = FakeClock()
        breaker = ExportCircuitBreaker(open_seconds=30.0, clock=clock)
        delegate = ControllableLogExporter(result=LogRecordExportResult.SUCCESS)
        processor = LambdaLogRecordProcessor(delegate, breaker)
        provider = LoggerProvider()
        provider.add_log_record_processor(processor)

        with warnings.catch_warnings():
            warnings.filterwarnings("ignore", category=DeprecationWarning)
            handler = LoggingHandler(level=logging.NOTSET, logger_provider=provider)

        test_logger = logging.getLogger("test.breaker.fifo")
        test_logger.setLevel(logging.INFO)
        test_logger.propagate = False
        test_logger.addHandler(handler)
        try:
            breaker.record_failure()
            with tracer.start_as_current_span("invocation") as span:
                expected_tid = span.get_span_context().trace_id
                expected_sid = span.get_span_context().span_id
                test_logger.info("msg-1")
                test_logger.info("msg-2")

            assert delegate.batches == []
            assert processor.force_flush() is False
            assert all(rec.log_record.context == Context() for rec in processor._queue)  # noqa: SLF001

            clock.advance(30.1)
            assert processor.force_flush() is True
            assert len(delegate.batches) == 1
            exported = delegate.batches[0]
            assert [rec.log_record.body for rec in exported] == ["msg-1", "msg-2"]
            assert [rec.log_record.trace_id for rec in exported] == [expected_tid, expected_tid]
            assert [rec.log_record.span_id for rec in exported] == [expected_sid, expected_sid]
        finally:
            test_logger.removeHandler(handler)
            processor.shutdown()

    def test_drops_oldest_records_when_bounded_queue_fills(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("OTEL_BLRP_MAX_QUEUE_SIZE", "2")
        monkeypatch.setenv("OTEL_BLRP_MAX_EXPORT_BATCH_SIZE", "5")
        clock = FakeClock()
        breaker = ExportCircuitBreaker(open_seconds=30.0, clock=clock)
        delegate = ControllableLogExporter(result=LogRecordExportResult.SUCCESS)
        processor = LambdaLogRecordProcessor(delegate, breaker)
        provider = LoggerProvider()
        provider.add_log_record_processor(processor)

        with warnings.catch_warnings():
            warnings.filterwarnings("ignore", category=DeprecationWarning)
            handler = LoggingHandler(level=logging.NOTSET, logger_provider=provider)

        test_logger = logging.getLogger("test.breaker.eviction")
        test_logger.setLevel(logging.INFO)
        test_logger.propagate = False
        test_logger.addHandler(handler)
        try:
            breaker.record_failure()
            test_logger.info("msg-1")
            test_logger.info("msg-2")
            test_logger.info("msg-3")

            clock.advance(30.1)
            assert processor.force_flush() is True
            assert [rec.log_record.body for rec in delegate.batches[0]] == ["msg-2", "msg-3"]
        finally:
            test_logger.removeHandler(handler)
            processor.shutdown()

    def test_aborts_remaining_queued_batches_after_first_failed_export(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Once one batch fails, remaining queued batches fail immediately instead of multiplying timeouts."""
        monkeypatch.setenv("OTEL_BLRP_MAX_EXPORT_BATCH_SIZE", "2")
        breaker = ExportCircuitBreaker(open_seconds=30.0, clock=FakeClock())
        delegate = ControllableLogExporter(result=LogRecordExportResult.FAILURE)
        processor = LambdaLogRecordProcessor(delegate, breaker)
        provider = LoggerProvider()
        provider.add_log_record_processor(processor)

        with warnings.catch_warnings():
            warnings.filterwarnings("ignore", category=DeprecationWarning)
            handler = LoggingHandler(level=logging.NOTSET, logger_provider=provider)

        test_logger = logging.getLogger("test.outage")
        test_logger.setLevel(logging.INFO)
        test_logger.propagate = False
        test_logger.addHandler(handler)
        failures: list[str] = []
        try:
            for idx in range(6):
                test_logger.info("record-%d", idx)

            flushed = flush_lambda_logs(
                None,
                processor=processor,
                breaker=breaker,
                failure_emitter=failures.append,
            )
            assert flushed is False
            assert len(delegate.batches) == 1
            assert breaker.is_open()
            assert failures == ["export_failure"]
        finally:
            test_logger.removeHandler(handler)
            processor.shutdown()

    def test_force_flush_enforces_deadline_across_multi_batch_drain(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Multi-batch drains stop once timeout_millis elapses and keep unsent records queued."""
        monkeypatch.setenv("OTEL_BLRP_MAX_EXPORT_BATCH_SIZE", "2")
        clock = FakeClock(10.0)
        breaker = ExportCircuitBreaker(open_seconds=30.0, clock=clock)

        class _SlowBatchExporter(ControllableLogExporter):
            def export(self, batch: Sequence[ReadableLogRecord]) -> LogRecordExportResult:
                clock.advance(0.6)
                return super().export(batch)

        delegate = _SlowBatchExporter(result=LogRecordExportResult.SUCCESS)
        processor = LambdaLogRecordProcessor(delegate, breaker, clock=clock)
        try:
            for idx in range(6):
                processor.on_emit(ReadWriteLogRecord(LogRecord(body=f"record-{idx}")))

            # 1000 ms budget allows batch 1 (0.6s) and batch 2 (1.2s total), then stops before batch 3.
            assert processor.force_flush(timeout_millis=1000) is False
            assert len(delegate.batches) == 2
            assert processor.has_pending is True

            # Remaining records drain on the next flush.
            assert processor.force_flush(timeout_millis=1000) is True
            assert len(delegate.batches) == 3
            assert processor.has_pending is False
        finally:
            processor.shutdown()


class _FailingSpanExporter(InMemorySpanExporter):
    def export(self, _spans: object) -> SpanExportResult:  # type: ignore[override]
        return SpanExportResult.FAILURE


class TestLambdaSpanProcessor:
    """Spans queue until the invocation ends and share the log processor's breaker and flush rules."""

    def test_queues_finished_spans_and_drains_them_in_fifo_order_on_force_flush(self) -> None:
        exporter = InMemorySpanExporter()
        processor = LambdaSpanProcessor(exporter, ExportCircuitBreaker())
        provider = TracerProvider()
        provider.add_span_processor(processor)
        tracer = provider.get_tracer(__name__)

        for name in ("first", "second"):
            with tracer.start_as_current_span(name):
                pass
        assert processor.has_pending is True
        assert exporter.get_finished_spans() == ()

        assert provider.force_flush(1000) is True
        assert [span.name for span in exporter.get_finished_spans()] == ["first", "second"]
        assert processor.has_pending is False

    def test_failed_export_records_failure_and_opens_shared_breaker(self) -> None:
        breaker = ExportCircuitBreaker()
        processor = LambdaSpanProcessor(_FailingSpanExporter(), breaker)
        provider = TracerProvider()
        provider.add_span_processor(processor)
        with provider.get_tracer(__name__).start_as_current_span("span"):
            pass

        assert processor.force_flush(1000) is False
        assert processor.consume_export_failure() is True
        assert breaker.is_open() is True

    def test_drops_spans_and_refuses_flush_after_shutdown(self) -> None:
        processor = LambdaSpanProcessor(InMemorySpanExporter(), ExportCircuitBreaker())
        provider = TracerProvider()
        provider.add_span_processor(processor)
        processor.shutdown()
        with provider.get_tracer(__name__).start_as_current_span("span"):
            pass

        assert processor.has_pending is False
        assert processor.force_flush(1000) is False


class TestFailureReportingExporter:
    """Container runtimes wrap the background exporter so failed batches trigger the EMF signal."""

    def test_invokes_failure_callback_when_delegate_raises_and_stays_silent_on_success(self) -> None:
        reasons: list[str] = []

        class _RaisingExporter(InMemoryLogRecordExporter):
            def export(self, _batch: object) -> LogRecordExportResult:  # type: ignore[override]
                raise RuntimeError

        assert FailureReportingExporter(_RaisingExporter(), reasons.append).export([]) is LogRecordExportResult.FAILURE
        assert FailureReportingExporter(InMemoryLogRecordExporter(), reasons.append).export([]) is (
            LogRecordExportResult.SUCCESS
        )
        assert reasons == ["export_failure"]

    def test_invokes_failure_callback_when_delegate_returns_failure_status_and_delegates_lifecycle(self) -> None:
        reasons: list[str] = []
        delegate = ControllableLogExporter(result=LogRecordExportResult.FAILURE, flush_result=False)
        exporter = FailureReportingExporter(delegate, reasons.append)

        assert exporter.export([]) is LogRecordExportResult.FAILURE
        assert reasons == ["export_failure"]
        assert exporter.force_flush() is False
        exporter.shutdown()
        assert delegate.shutdown_called is True

    def test_span_exporter_invokes_failure_callback_on_failure_status_and_raised_exceptions(self) -> None:
        reasons: list[str] = []

        class _RaisingSpanExporter(InMemorySpanExporter):
            def export(self, _spans: object) -> SpanExportResult:  # type: ignore[override]
                raise RuntimeError

        assert FailureReportingSpanExporter(_RaisingSpanExporter(), reasons.append).export([]) is (
            SpanExportResult.FAILURE
        )
        assert FailureReportingSpanExporter(_FailingSpanExporter(), reasons.append).export([]) is (
            SpanExportResult.FAILURE
        )
        assert FailureReportingSpanExporter(InMemorySpanExporter(), reasons.append).export([]) is (
            SpanExportResult.SUCCESS
        )
        assert reasons == ["export_failure", "export_failure"]

    def test_recycles_http_transport_when_max_connection_age_elapses_and_after_fork(self) -> None:
        clock = FakeClock(100.0)
        closed_count = 0

        class _FakeTransport:
            @staticmethod
            def close() -> None:
                nonlocal closed_count
                closed_count += 1

        class _FakeClient:
            _transport = _FakeTransport()

        delegate = ControllableLogExporter(result=LogRecordExportResult.SUCCESS)
        delegate._client = _FakeClient()  # type: ignore[attr-defined] # noqa: SLF001
        exporter = FailureReportingExporter(
            delegate,
            lambda _reason: None,
            max_connection_age_seconds=300.0,
            clock=clock,
        )

        assert exporter.export([]) is LogRecordExportResult.SUCCESS
        assert closed_count == 0

        clock.advance(299.0)
        assert exporter.export([]) is LogRecordExportResult.SUCCESS
        assert closed_count == 0

        clock.advance(1.0)
        assert exporter.export([]) is LogRecordExportResult.SUCCESS
        assert closed_count == 1

        exporter._reset_after_fork()  # noqa: SLF001
        assert closed_count == 2


class TestCloudWatchEmfSignals:
    """Failed exports write sanitised CloudWatch EMF JSON lines to stdout so alarms fire during outages."""

    def test_lambda_failure_signal_writes_single_cloudwatch_emf_warning_line(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setenv("AWS_LAMBDA_FUNCTION_NAME", "core-auth-api-authorise-token")
        emit_lambda_export_failure("export_failure")

        captured = capsys.readouterr()
        lines = [line for line in captured.out.splitlines() if line.strip()]
        assert len(lines) == 1
        assert captured.err == ""

        payload = json.loads(lines[0])
        assert payload["level"] == "WARNING"
        assert payload["event"] == EMF_EVENT_NAME
        assert payload["reason"] == "export_failure"
        assert payload["FunctionName"] == "core-auth-api-authorise-token"
        assert payload[EMF_METRIC_NAME] == 1

        cw = payload["_aws"]["CloudWatchMetrics"][0]
        assert cw["Namespace"] == EMF_NAMESPACE
        assert cw["Dimensions"] == [["FunctionName"]]
        assert cw["Metrics"] == [{"Name": EMF_METRIC_NAME, "Unit": "Count"}]

    def test_container_failure_signal_rate_limits_repeated_failures_within_window(
        self,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """Background container exports can fail every second; rate-limiting prevents stdout flooding."""
        signal_ = RateLimitedFailureSignal(dimension="ServiceName", value="svc", interval_seconds=60)
        signal_("export_failure")
        signal_("export_failure")

        lines = capsys.readouterr().out.splitlines()
        assert len(lines) == 1
        assert json.loads(lines[0])["ServiceName"] == "svc"

    def test_container_failure_signal_emits_again_once_interval_elapses(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        clock = FakeClock(100.0)
        monkeypatch.setattr(_emf.time, "monotonic", clock)
        signal_ = RateLimitedFailureSignal(dimension="ServiceName", value="svc", interval_seconds=60.0)

        signal_("export_failure")
        clock.advance(59.9)
        signal_("export_failure")
        clock.advance(0.2)
        signal_("export_failure")

        lines = capsys.readouterr().out.splitlines()
        assert len(lines) == 2
        assert [json.loads(line)["reason"] for line in lines] == ["export_failure", "export_failure"]

    def test_container_failure_signal_resets_lock_after_fork(self, capsys: pytest.CaptureFixture[str]) -> None:
        signal_ = RateLimitedFailureSignal(dimension="ServiceName", value="svc", interval_seconds=60.0)
        # Simulate parent holding _lock at fork time; child's reset replaces the lock so it does not deadlock.
        assert signal_._lock.acquire(blocking=False) is True  # noqa: SLF001
        signal_._reset_after_fork()  # noqa: SLF001
        signal_("export_failure")
        lines = capsys.readouterr().out.splitlines()
        assert len(lines) == 1
