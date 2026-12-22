import io
import json
from dataclasses import replace
from http.client import BadStatusLine, HTTPMessage, IncompleteRead
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request

import pytest

from afterimage_mage_worker.client import APIError, WorkerClient, _NoRedirectHandler
from afterimage_mage_worker.contracts import FailureCode

from test_contracts import lease_payload


class Response(io.BytesIO):
    def __init__(self, body: bytes, status: int = 200) -> None:
        super().__init__(body)
        self.status = status
        self.headers: dict[str, str] = {}

    def __enter__(self) -> "Response":
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()


def test_lease_uses_worker_bearer_without_exposing_it(tmp_path: Path) -> None:
    token_path = tmp_path / "token"
    token_path.write_text(f"aft_worker_{'w' * 43}\n")
    requests: list[Request] = []

    def opener(request: Request, *, timeout: float) -> Response:
        requests.append(request)
        return Response(json.dumps(lease_payload()).encode())

    client = WorkerClient("https://afterimage.example", token_path, opener=opener)
    lease = client.lease("dgx-spark")

    assert lease is not None
    assert requests[0].full_url.endswith("/v1/internal/gpu-jobs/lease")
    assert requests[0].get_header("Authorization") == f"Bearer aft_worker_{'w' * 43}"
    assert requests[0].get_header("User-agent") == "afterimage-mage-worker/0.1.0"


def test_download_validates_declared_size(tmp_path: Path) -> None:
    token_path = tmp_path / "token"
    token_path.write_text(f"aft_worker_{'w' * 43}")
    requests: list[Request] = []

    def opener(request: Request, timeout: float) -> Response:
        requests.append(request)
        return Response(b"four")

    client = WorkerClient("https://afterimage.example", token_path, opener=opener)
    lease = WorkerClient.parse_lease_payload(lease_payload())
    with pytest.raises(APIError, match="size_mismatch"):
        client.download(lease, tmp_path / "source.mov")
    assert requests[0].get_header("User-agent") == "afterimage-mage-worker/0.1.0"


def test_transport_rejects_redirects() -> None:
    request = Request(
        "https://afterimage.example/v1/internal/gpu-jobs/lease",
        headers={"Authorization": f"Bearer aft_worker_{'w' * 43}"},
        method="POST",
    )
    redirected = _NoRedirectHandler().redirect_request(
        request,
        None,
        302,
        "Found",
        HTTPMessage(),
        "https://attacker.example/collect",
    )
    assert redirected is None


def test_download_rejects_media_from_another_origin(tmp_path: Path) -> None:
    token_path = tmp_path / "token"
    token_path.write_text(f"aft_worker_{'w' * 43}")
    opened = False

    def opener(request: Request, timeout: float) -> Response:
        nonlocal opened
        opened = True
        return Response(b"five!")

    lease = WorkerClient.parse_lease_payload(lease_payload())
    lease = replace(
        lease,
        media=replace(lease.media, url="https://storage.example/private-token"),
    )
    client = WorkerClient("https://afterimage.example", token_path, opener=opener)
    with pytest.raises(APIError, match="download_origin_invalid"):
        client.download(lease, tmp_path / "source.mov")
    assert opened is False


def test_http_error_redacts_urls_and_tokens(tmp_path: Path) -> None:
    token = f"aft_worker_{'s' * 43}"
    token_path = tmp_path / "token"
    token_path.write_text(token)

    def opener(request: Request, timeout: float) -> Response:
        raise HTTPError(request.full_url, 503, "unavailable", {}, None)

    client = WorkerClient("https://afterimage.example", token_path, opener=opener)
    with pytest.raises(APIError) as raised:
        client.fail("job-1", "l" * 43, FailureCode.INFERENCE_FAILED)
    message = str(raised.value)
    assert token not in message
    assert "https://" not in message


def test_derivative_upload_streams_bounded_chunks(tmp_path: Path) -> None:
    token_path = tmp_path / "token"
    token_path.write_text(f"aft_worker_{'w' * 43}")
    derivative = tmp_path / "clip.mp4"
    derivative.write_bytes(b"x" * (2 * 1024 * 1024 + 7))
    chunk_sizes: list[int] = []

    def opener(request: Request, *, timeout: float) -> Response:
        body = request.data
        assert body is not None and not isinstance(body, bytes)
        chunk_sizes.extend(len(chunk) for chunk in body)
        return Response(b"{}")

    lease = replace(
        WorkerClient.parse_lease_payload(lease_payload()),
        kind="clip",
        request={"derivativeId": "derivative-1", "startMs": 0, "endMs": 1000},
        analysis=None,
    )
    client = WorkerClient("https://afterimage.example", token_path, opener=opener)
    client.upload_derivative(lease, derivative, "video/mp4")
    assert sum(chunk_sizes) == derivative.stat().st_size
    assert max(chunk_sizes) <= 1024 * 1024


@pytest.mark.parametrize(
    "base_url",
    [
        "https://afterimage.example?foo=bar",
        "https://afterimage.example?",
        "https://afterimage.example#fragment",
        "https://afterimage.example#",
        "https://afterimage.example;param=1",
        "https://afterimage.example/api?foo=bar",
        "https://afterimage.example/api#frag",
        "https://afterimage.example /v1",
        "https://afterimage.example\r\n/api",
        "https://[",
    ],
)
def test_client_rejects_base_url_with_query_fragment_params_or_control_chars(
    tmp_path: Path,
    base_url: str,
) -> None:
    token_path = tmp_path / "token"
    token_path.write_text(f"aft_worker_{'w' * 43}")
    with pytest.raises(ValueError, match="api_base_url_invalid"):
        WorkerClient(base_url, token_path)


def test_download_removes_partial_file_on_size_mismatch(tmp_path: Path) -> None:
    token_path = tmp_path / "token"
    token_path.write_text(f"aft_worker_{'w' * 43}")
    lease = WorkerClient.parse_lease_payload(lease_payload())

    under_dest = tmp_path / "under.mov"
    client_under = WorkerClient(
        "https://afterimage.example",
        token_path,
        opener=lambda _req, *, timeout: Response(b"four"),
    )
    with pytest.raises(APIError, match="size_mismatch"):
        client_under.download(lease, under_dest)
    assert not under_dest.exists()

    over_dest = tmp_path / "over.mov"
    client_over = WorkerClient(
        "https://afterimage.example",
        token_path,
        opener=lambda _req, *, timeout: Response(b"six!!!"),
    )
    with pytest.raises(APIError, match="size_mismatch"):
        client_over.download(lease, over_dest)
    assert not over_dest.exists()


@pytest.mark.parametrize("error", [OSError("connection reset"), IncompleteRead(b"c")])
def test_download_removes_partial_file_on_stream_error(tmp_path: Path, error: Exception) -> None:
    token_path = tmp_path / "token"
    token_path.write_text(f"aft_worker_{'w' * 43}")
    lease = WorkerClient.parse_lease_payload(lease_payload())

    class BrokenStream:
        def __init__(self) -> None:
            self._calls = 0

        def __enter__(self) -> "BrokenStream":
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def read(self, _size: int) -> bytes:
            self._calls += 1
            if self._calls == 1:
                return b"ab"
            raise error

    stream_dest = tmp_path / "broken.mov"
    client_broken = WorkerClient(
        "https://afterimage.example",
        token_path,
        opener=lambda _req, *, timeout: BrokenStream(),
    )
    with pytest.raises(APIError, match="download_failed"):
        client_broken.download(lease, stream_dest)
    assert not stream_dest.exists()


def test_download_preserves_existing_file_on_open_error(tmp_path: Path) -> None:
    token_path = tmp_path / "token"
    token_path.write_text(f"aft_worker_{'w' * 43}")
    lease = WorkerClient.parse_lease_payload(lease_payload())
    existing_dest = tmp_path / "existing.mov"
    existing_dest.write_bytes(b"keep")

    def fail_open(request: Request, *, timeout: float) -> Response:
        raise HTTPError(request.full_url, 503, "unavailable", {}, None)

    client_http_err = WorkerClient("https://afterimage.example", token_path, opener=fail_open)
    with pytest.raises(APIError, match="download_failed"):
        client_http_err.download(lease, existing_dest)
    assert existing_dest.read_bytes() == b"keep"


@pytest.mark.parametrize("body", [b"four", b"six!!!"])
def test_download_preserves_size_error_when_unlink_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: bytes
) -> None:
    token_path = tmp_path / "token"
    token_path.write_text(f"aft_worker_{'w' * 43}")
    lease = WorkerClient.parse_lease_payload(lease_payload())
    destination = tmp_path / "partial.mov"
    client = WorkerClient(
        "https://afterimage.example",
        token_path,
        opener=lambda _req, *, timeout: Response(body),
    )

    def deny_unlink(path: Path, *, missing_ok: bool = False) -> None:
        assert path == destination
        raise PermissionError

    monkeypatch.setattr(Path, "unlink", deny_unlink)
    with pytest.raises(APIError, match="size_mismatch"):
        client.download(lease, destination)


def test_api_request_maps_http_exception_to_network_error(tmp_path: Path) -> None:
    token = f"aft_worker_{'w' * 43}"
    token_path = tmp_path / "token"
    token_path.write_text(token)

    def fail_opener(_request: Request, *, timeout: float) -> Response:
        raise BadStatusLine("malformed status line")

    client = WorkerClient("https://afterimage.example", token_path, opener=fail_opener)
    with pytest.raises(APIError, match="network_error") as raised:
        client.lease("dgx-spark")
    assert token not in str(raised.value)
    assert "https://" not in str(raised.value)


@pytest.mark.parametrize(
    "error",
    [
        IncompleteRead(b"{"),
        OSError("connection reset"),
        TimeoutError("read timed out"),
    ],
)
def test_json_response_maps_read_network_errors_to_network_error(
    tmp_path: Path,
    error: Exception,
) -> None:
    token_path = tmp_path / "token"
    token_path.write_text(f"aft_worker_{'w' * 43}")
    closed = False

    class BrokenJsonResponse:
        def __enter__(self) -> "BrokenJsonResponse":
            return self

        def __exit__(self, *_args: object) -> None:
            nonlocal closed
            closed = True

        def read(self) -> bytes:
            raise error

    client = WorkerClient(
        "https://afterimage.example",
        token_path,
        opener=lambda _req, *, timeout: BrokenJsonResponse(),
    )
    lease = WorkerClient.parse_lease_payload(lease_payload())
    with pytest.raises(APIError, match="network_error"):
        client.heartbeat(lease)
    assert closed is True
