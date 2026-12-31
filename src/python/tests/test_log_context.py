################################################################################
# MIT License
#
# Copyright (c) 2021 IBM
#
# Permission is hereby granted, free of charge, to any person obtaining a copy
# of this software and associated documentation files (the "Software"), to deal
# in the Software without restriction, including without limitation the rights
# to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
# copies of the Software, and to permit persons to whom the Software is
# furnished to do so, subject to the following conditions:
#
# The above copyright notice and this permission notice shall be included in all
# copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
# FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
# AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
# LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
# OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
# SOFTWARE.
################################################################################
"""Regression tests for request-scoped log metadata."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
import io
import json
import logging
import threading

import pytest

import alog


@pytest.fixture
def capture():
    stream = io.StringIO()
    alog.configure(
        default_level="info",
        filters="REQUEST_FILTER:debug",
        formatter="json",
        handler_generator=lambda: logging.StreamHandler(stream),
    )
    return stream, alog.use_channel("REQUEST_TEST")


def records(stream):
    return [json.loads(line) for line in stream.getvalue().splitlines()]


def test_nested_context_and_exception(capture):
    stream, channel = capture
    channel.info("before")
    with alog.log_context(trace_id="outer", tenant="one"):
        channel.info("outer")
        with pytest.raises(RuntimeError):
            with alog.log_context(trace_id="inner", step=2):
                channel.info("inner")
                raise RuntimeError("test")
        channel.info("restored")
    channel.info("after")
    before, outer, inner, restored, after = records(stream)
    assert "trace_id" not in before and "trace_id" not in after
    assert outer["trace_id"] == restored["trace_id"] == "outer"
    assert inner["trace_id"] == "inner"
    assert inner["tenant"] == "one" and inner["step"] == 2
    assert "step" not in restored


def test_filtered_channel_and_message_precedence(capture):
    stream, channel = capture
    with alog.log_context(trace_id="scope"):
        channel.info({"message": "explicit", "trace_id": "message"})
        alog.use_channel("REQUEST_FILTER").debug("<REQ123I>", "value %s", 7)
    explicit, coded = records(stream)
    assert explicit["trace_id"] == "message"
    assert coded["trace_id"] == "scope"
    assert coded["message"] == "value 7"
    assert coded["log_code"] == "<REQ123I>"
    assert coded["level"] == "debug"
    assert "args" not in coded


def test_reserved_metadata_is_ignored_and_warned(capture):
    stream, channel = capture
    native = vars(logging.LogRecord("", logging.INFO, "", 0, "", (), None))
    reserved = {key: "rejected-value" for key in native}
    reserved.update(
        asctime="rejected-value",
        message="rejected-value",
        level="rejected-value",
        taskName="rejected-value",
        _alog_context="rejected-value",
    )
    with alog.log_context(trace_id="parent"):
        with alog.log_context(**reserved, operation="lookup"):
            channel.info("request")
        channel.info("restored")
    warning, request, restored = records(stream)
    assert warning["level"] == "warning"
    assert "levelname" in warning["message"]
    assert "args" in warning["message"]
    assert "rejected-value" not in warning["message"]
    assert request["message"] == "request"
    assert request["level"] == "info"
    assert request["trace_id"] == "parent"
    assert request["operation"] == "lookup"
    assert all(request.get(key) != "rejected-value" for key in reserved)
    assert "levelname" not in request and "pathname" not in request
    assert restored["trace_id"] == "parent"
    assert "operation" not in restored


def test_nested_threads(capture):
    stream, channel = capture

    def child():
        channel.info("child")
        grandchild = threading.Thread(
            target=alog.bind_log_context(lambda: channel.info("grandchild"))
        )
        grandchild.start()
        grandchild.join()

    with alog.log_context(trace_id="request"):
        thread = threading.Thread(target=alog.bind_log_context(child))
        thread.start()
        thread.join()
    assert [r["trace_id"] for r in records(stream)] == ["request", "request"]


def test_worker_pool_reuse_and_exception(capture):
    stream, channel = capture
    barrier = threading.Barrier(2)

    def work(label):
        barrier.wait(timeout=5)
        channel.info(label)
        if label == "one":
            raise RuntimeError("worker test")

    with ThreadPoolExecutor(max_workers=2) as pool:
        with alog.log_context(trace_id="first"):
            first = pool.submit(alog.bind_log_context(work), "one")
        with alog.log_context(trace_id="second"):
            second = pool.submit(alog.bind_log_context(work), "two")
        with pytest.raises(RuntimeError):
            first.result(timeout=5)
        second.result(timeout=5)
        barrier = threading.Barrier(2)
        clean = [pool.submit(work, "clean") for _ in range(2)]
        for future in clean:
            future.result(timeout=5)
    by_message = {r["message"]: r for r in records(stream)}
    assert by_message["one"]["trace_id"] == "first"
    assert by_message["two"]["trace_id"] == "second"
    assert all("trace_id" not in r for r in records(stream) if r["message"] == "clean")


def test_bound_call_restores_worker_context(capture):
    stream, channel = capture
    with alog.log_context(trace_id="captured"):
        bound = alog.bind_log_context(lambda: channel.info("bound"))
    with alog.log_context(trace_id="worker"):
        bound()
        channel.info("restored")
    assert [r["trace_id"] for r in records(stream)] == ["captured", "worker"]


def test_async_task_isolation(capture):
    stream, channel = capture

    async def request(trace_id):
        with alog.log_context(trace_id=trace_id):
            await asyncio.sleep(0)
            channel.info(trace_id)

    async def main():
        await asyncio.gather(request("first"), request("second"))

    asyncio.run(main())
    assert {r["message"]: r["trace_id"] for r in records(stream)} == {
        "first": "first",
        "second": "second",
    }


@pytest.mark.parametrize("include_metadata", [True, False])
def test_pretty_metadata(include_metadata):
    stream = io.StringIO()
    alog.configure(
        default_level="info",
        formatter=alog.AlogPrettyFormatter(include_metadata=include_metadata),
        handler_generator=lambda: logging.StreamHandler(stream),
    )
    channel = alog.use_channel("REQUEST_TEST")
    message = {"message": "structured", "trace_id": "explicit"}
    with alog.log_context(trace_id="scope"):
        channel.info("plain")
        channel.info(message)
    channel.info("outside")
    plain, structured, outside = stream.getvalue().splitlines()
    assert ('"trace_id": "scope"' in plain) is include_metadata
    assert ('"trace_id": "explicit"' in structured) is include_metadata
    assert "trace_id" not in outside
    assert message == {"message": "structured", "trace_id": "explicit"}


def test_record_context_survives_deferred_formatting(capture):
    captured = []

    class DeferredHandler(logging.Handler):
        def emit(self, record):
            captured.append(record)

    alog.configure(
        default_level="info", formatter="json", handler_generator=DeferredHandler
    )
    channel = alog.use_channel("REQUEST_TEST")
    channel.info("unscoped")
    with alog.log_context(trace_id="original"):
        channel.info("deferred")
    with alog.log_context(trace_id="unrelated"):
        formatter = alog.AlogJsonFormatter()
        unscoped = json.loads(formatter.format(captured[0]))
        scoped = json.loads(formatter.format(captured[1]))
        unsnapshotted = logging.LogRecord(
            "direct", logging.INFO, "", 0, "direct", (), None
        )
        direct = json.loads(formatter.format(unsnapshotted))
    assert "trace_id" not in unscoped
    assert scoped["trace_id"] == "original"
    assert direct["trace_id"] == "unrelated"
