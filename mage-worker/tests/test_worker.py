from http.client import BadStatusLine, IncompleteRead
import io
import json
from pathlib import Path
import threading
from urllib.error import HTTPError
from urllib.request import Request

import pytest

from afterimage_mage_worker.client import APIError, WorkerClient
from afterimage_mage_worker.contracts import (
    AnalysisResult,
    AnalysisSpec,
    Asset,
    FailureCode,
    JobLease,
    MediaGrant,
    TimeRange,
)
from afterimage_mage_worker.runtime import RuntimeFailure
from afterimage_mage_worker.worker import Heartbeat, run_one_job


def analysis_lease() -> JobLease:
    return JobLease(
        id="job-1",
        kind="analysis",
        lease_token="l" * 43,
        lease_expires_at="2026-07-28T12:15:00.000Z",
        asset=Asset(
            id="asset-1",
            content_type="video/quicktime",
            byte_size=5,
            duration_ms=4000,
            width=1920,
            height=1080,
            captured_at="2026-07-28T12:00:00.000Z",
        ),
        media=MediaGrant(
            url="https://afterimage.example/v1/media/private",
            expires_at="2026-07-28T12:10:00.000Z",
        ),
        request={},
        analysis=AnalysisSpec(
            model_id="microsoft/Mage-VL",
            model_revision="8484f3154beea3b563bee99e2fab2d6c8bb5d3f3",
            backend="frames",
        ),
    )


class Client:
    def __init__(self, heartbeat_result: bool = True) -> None:
        self.heartbeat_result = heartbeat_result
        self.submitted = False
        self.failed = False

    def heartbeat(self, lease: JobLease) -> bool:
        return self.heartbeat_result

    def download(self, lease: JobLease, destination: Path) -> None:
        destination.write_bytes(b"video")

    def submit_analysis(self, lease: JobLease, result: AnalysisResult) -> None:
        self.submitted = True

    def upload_derivative(self, lease: JobLease, path: Path, content_type: str) -> None:
        raise AssertionError("not a derivative job")

    def fail(self, job_id: str, lease_token: str, code: object) -> None:
        self.failed = True


class Runtime:
    def __init__(self) -> None:
        self.cancelled = False
        self.analyzed = False

    def analyze(self, source: Path, lease: JobLease) -> AnalysisResult:
        if self.cancelled:
            raise AssertionError("cancelled runtime was not prepared")
        self.analyzed = True
        return AnalysisResult(
            summary="a short memory",
            segments=(),
            analyzed_ranges=(TimeRange(start_ms=0, end_ms=4000),),
            coverage_mode="full",
        )

    def frame(self, source: Path, destination: Path, time_ms: int) -> None:
        raise AssertionError("not a frame job")

    def clip(self, source: Path, destination: Path, start_ms: int, end_ms: int) -> None:
        raise AssertionError("not a clip job")

    def cancel(self) -> None:
        self.cancelled = True

    def prepare(self) -> None:
        self.cancelled = False


def test_worker_removes_source_after_success(tmp_path: Path) -> None:
    client = Client()
    runtime = Runtime()
    run_one_job(client, runtime, analysis_lease(), tmp_path)
    assert client.submitted
    assert list(tmp_path.iterdir()) == []


def test_worker_cancels_when_heartbeat_reports_cancelled(tmp_path: Path) -> None:
    client = Client(heartbeat_result=False)
    runtime = Runtime()
    run_one_job(client, runtime, analysis_lease(), tmp_path)
    assert runtime.cancelled
    assert not runtime.analyzed
    assert list(tmp_path.iterdir()) == []


def test_worker_prepares_runtime_for_job_after_cancellation(tmp_path: Path) -> None:
    client = Client(heartbeat_result=False)
    runtime = Runtime()
    run_one_job(client, runtime, analysis_lease(), tmp_path)
    client.heartbeat_result = True
    run_one_job(client, runtime, analysis_lease(), tmp_path)
    assert client.submitted
    assert runtime.analyzed


@pytest.mark.parametrize(
    "error",
    [
        APIError("download_failed"),
        RuntimeFailure(FailureCode.DECODE_FAILED),
        RuntimeError("unexpected crash"),
    ],
)
def test_worker_skips_failure_report_after_heartbeat_loss(
    tmp_path: Path,
    error: Exception,
) -> None:
    cancelled = threading.Event()
    heartbeats = 0

    class TrackingRuntime(Runtime):
        def cancel(self) -> None:
            super().cancel()
            cancelled.set()

        def prepare(self) -> None:
            super().prepare()
            cancelled.clear()

    class FailingAfterLossClient(Client):
        def heartbeat(self, lease: JobLease) -> bool:
            nonlocal heartbeats
            heartbeats += 1
            return heartbeats == 1

        def download(self, lease: JobLease, destination: Path) -> None:
            assert cancelled.wait(timeout=2.0)
            raise error

    client = FailingAfterLossClient()
    runtime = TrackingRuntime()
    run_one_job(client, runtime, analysis_lease(), tmp_path, heartbeat_interval=0.01)
    assert runtime.cancelled
    assert not client.failed
    assert not client.submitted
    assert list(tmp_path.iterdir()) == []


def test_worker_reports_failure_when_heartbeat_is_still_active(tmp_path: Path) -> None:
    reported: list[FailureCode] = []

    class FailingDownloadClient(Client):
        def download(self, lease: JobLease, destination: Path) -> None:
            raise APIError("download_failed")

        def fail(self, job_id: str, lease_token: str, code: object) -> None:
            super().fail(job_id, lease_token, code)
            assert isinstance(code, FailureCode)
            reported.append(code)

    client = FailingDownloadClient()
    runtime = Runtime()
    run_one_job(client, runtime, analysis_lease(), tmp_path, heartbeat_interval=60)
    assert reported == [FailureCode.DOWNLOAD_FAILED]
    assert list(tmp_path.iterdir()) == []


def test_heartbeat_survives_transient_http_and_read_errors(tmp_path: Path) -> None:
    token_path = tmp_path / "token"
    token_path.write_text(f"aft_worker_{'w' * 43}")
    attempts = 0
    cancelled = threading.Event()

    class BrokenBody:
        def __enter__(self) -> "BrokenBody":
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def read(self) -> bytes:
            raise IncompleteRead(b"{")

    class OkBody(io.BytesIO):
        def __enter__(self) -> "OkBody":
            return self

        def __exit__(self, *_args: object) -> None:
            self.close()

    def opener(request: Request, *, timeout: float) -> object:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise BadStatusLine("transient bad status line")
        if attempts == 2:
            return BrokenBody()
        if attempts == 3:
            return OkBody(json.dumps({"status": "leased"}).encode())
        raise HTTPError(request.full_url, 404, "not found", {}, None)

    class TrackingRuntime(Runtime):
        def cancel(self) -> None:
            super().cancel()
            cancelled.set()

    client = WorkerClient("https://afterimage.example", token_path, opener=opener)
    runtime = TrackingRuntime()
    heartbeat = Heartbeat(client, runtime, analysis_lease(), interval=0.01)
    heartbeat.start()
    try:
        assert cancelled.wait(timeout=2.0)
    finally:
        heartbeat.stop()
    assert attempts == 4
    assert heartbeat.cancelled.is_set()
    assert runtime.cancelled
