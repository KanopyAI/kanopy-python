from __future__ import annotations

import io
import json
import re
import warnings

import httpx
import pytest

from kanopy import Kanopy, KanopyError, KanopyUploadError


def test_client_composes_versioned_base_url_and_authentication() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"id": "project-1", "name": "North"})

    with Kanopy(
        "kpy_test_secret",
        base_url="https://example.test/api/v1",
        transport=httpx.MockTransport(handler),
    ) as client:
        project = client.get_project("project-1")

    assert project["id"] == "project-1"
    assert str(requests[0].url) == "https://example.test/api/v1/projects/project-1"
    assert requests[0].headers["Authorization"] == "Bearer kpy_test_secret"


def test_cursor_page_preserves_contract_headers() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params["cursor"] == ""
        assert "skip" not in request.url.params
        return httpx.Response(
            200,
            json=[{"id": "job-1"}],
            headers={"X-Next-Cursor": "next-page", "X-Total-Count": "12"},
        )

    with Kanopy("key", transport=httpx.MockTransport(handler)) as client:
        page = client.list_jobs(cursor="", limit=100)

    assert page.items == [{"id": "job-1"}]
    assert page.next_cursor == "next-page"
    assert page.total_count == 12
    assert page.has_next


@pytest.mark.parametrize(
    ("iterator_name", "path"),
    [("iter_projects", "/api/v1/projects"), ("iter_jobs", "/api/v1/jobs")],
)
def test_iterators_walk_cursor_pages(iterator_name: str, path: str) -> None:
    cursors: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == path
        cursor = request.url.params["cursor"]
        cursors.append(cursor)
        if cursor == "":
            assert "skip_count" not in request.url.params
            return httpx.Response(
                200,
                json=[{"id": "first"}],
                headers={"X-Next-Cursor": "page-2", "X-Total-Count": "2"},
            )
        assert cursor == "page-2"
        if iterator_name == "iter_jobs":
            assert request.url.params["skip_count"] == "true"
        return httpx.Response(
            200,
            json=[{"id": "second"}],
            headers={"X-Total-Count": "2"},
        )

    with Kanopy("key", transport=httpx.MockTransport(handler)) as client:
        items = list(getattr(client, iterator_name)())

    assert items == [{"id": "first"}, {"id": "second"}]
    assert cursors == ["", "page-2"]


def test_iter_jobs_forwards_project_filter() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params["project_id"] == "project-1"
        return httpx.Response(200, json=[])

    with Kanopy("key", transport=httpx.MockTransport(handler)) as client:
        assert list(client.iter_jobs(project_id="project-1")) == []


def test_api_error_exposes_kanopy_error_fields() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            409,
            json={
                "error": "State conflict",
                "code": "conflict",
                "detail": {"status": "processing"},
                "request_id": "request-123",
            },
        )

    with (
        Kanopy("key", transport=httpx.MockTransport(handler)) as client,
        pytest.raises(KanopyError) as caught,
    ):
        client.cancel_job("job-1")

    error = caught.value
    assert str(error) == "State conflict"
    assert error.status_code == 409
    assert error.code == "conflict"
    assert error.detail == {"status": "processing"}
    assert error.request_id == "request-123"


def test_idempotent_reads_retry_transient_failures(monkeypatch) -> None:
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            return httpx.Response(503)
        return httpx.Response(200, json={"id": "project-1"})

    monkeypatch.setattr("kanopy.client.time.sleep", lambda _seconds: None)
    with Kanopy("key", transport=httpx.MockTransport(handler)) as client:
        assert client.get_project("project-1")["id"] == "project-1"

    assert attempts == 3


def test_unsafe_mutations_are_not_retried_without_idempotency_key(monkeypatch) -> None:
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(503)

    monkeypatch.setattr("kanopy.client.time.sleep", lambda _seconds: None)
    with (
        Kanopy("key", transport=httpx.MockTransport(handler)) as client,
        pytest.raises(KanopyError),
    ):
        client.create_project(name="No duplicate")

    assert attempts == 1


def test_upload_queues_processing_without_manual_submit() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/api/v1/jobs":
            return httpx.Response(201, json={"id": "job-1", "status": "uploading"})
        return httpx.Response(201, json={"job_id": "job-1", "status": "pending"})

    video = io.BytesIO(b"video")
    video.name = "flight.mp4"
    metadata = io.BytesIO(b"metadata")
    metadata.name = "flight.csv"

    with Kanopy("key", transport=httpx.MockTransport(handler)) as client:
        result = client.upload(
            video,
            metadata=metadata,
            capture_device="drone",
            project_id="project-1",
            title="Flight 1",
            upload_request_id="flight-1",
            line_clearance=True,
        )

    assert result == {"job_id": "job-1", "status": "pending"}
    assert [request.url.path for request in requests] == [
        "/api/v1/jobs",
        "/api/v1/upload",
    ]
    assert json.loads(requests[0].content)["upload_request_id"] == "flight-1"
    body = requests[1].content
    assert b'form-data; name="job_id"' in body
    assert b"job-1" in body
    assert b'form-data; name="project_uuid"' in body
    assert b"project-1" in body
    assert b'filename="flight.mp4"' in body
    assert b'form-data; name="capture_device"' in body
    assert b"drone" in body


def test_upload_validates_declared_capture_device_sidecars() -> None:
    video = io.BytesIO(b"video")
    video.name = "flight.mp4"
    srt = io.BytesIO(b"subtitle telemetry")
    srt.name = "flight.srt"

    with Kanopy(
        "key", transport=httpx.MockTransport(lambda request: httpx.Response(500))
    ) as client:
        with pytest.raises(ValueError, match=r"require a \.csv, \.txt or \.gpx"):
            client.upload(video, capture_device="drone")
        with pytest.raises(ValueError, match="unsupported: flight.srt"):
            client.upload(video, metadata=srt, capture_device="drone")
        with pytest.raises(ValueError, match="capture_device must be one of"):
            client.upload(video, capture_device="gopro")


def test_wait_for_job_stops_at_terminal_status() -> None:
    statuses = iter(["pending", "processing", "completed"])

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"id": "job-1", "status": next(statuses)})

    with Kanopy("key", transport=httpx.MockTransport(handler)) as client:
        job = client.wait_for_job("job-1", timeout=1, poll_interval=0)

    assert job["status"] == "completed"


def test_download_streams_to_destination(tmp_path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"tree_id,risk\n1,high\n")

    destination = tmp_path / "trees.csv"
    with Kanopy("key", transport=httpx.MockTransport(handler)) as client:
        result = client.download_job_table("job-1", "trees", destination)

    assert result == destination
    assert destination.read_bytes() == b"tree_id,risk\n1,high\n"


def test_incomplete_download_does_not_replace_existing_destination(tmp_path) -> None:
    destination = tmp_path / "trees.csv"
    destination.write_bytes(b"previous complete export")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"short", headers={"Content-Length": "20"})

    with (
        Kanopy("key", transport=httpx.MockTransport(handler)) as client,
        pytest.raises(OSError, match="Incomplete download"),
    ):
        client.download_job_table("job-1", "trees", destination)

    assert destination.read_bytes() == b"previous complete export"
    assert not list(tmp_path.glob("*.part"))


def test_download_project_export_waits_then_fetches_presigned_url(tmp_path) -> None:
    polls = iter(["running", "completed"])
    api_requests: list[httpx.Request] = []
    storage_requests: list[httpx.Request] = []

    def api_handler(request: httpx.Request) -> httpx.Response:
        api_requests.append(request)
        if request.method == "POST":
            return httpx.Response(200, json={"id": "export-1", "status": "queued"})
        status = next(polls)
        return httpx.Response(
            200,
            json={
                "id": "export-1",
                "status": status,
                "download_url": (
                    "https://storage.test/project.zip"
                    if status == "completed"
                    else None
                ),
            },
        )

    def storage_handler(request: httpx.Request) -> httpx.Response:
        assert "X-Kanopy-Organization-Id" not in request.headers
        storage_requests.append(request)
        return httpx.Response(200, content=b"project archive")

    destination = tmp_path / "project.zip"
    with Kanopy(
        "key",
        organization_id="00000000-0000-4000-8000-000000000002",
        transport=httpx.MockTransport(api_handler),
        upload_transport=httpx.MockTransport(storage_handler),
    ) as client:
        result = client.download_project_export(
            "project-1", destination, timeout=1, poll_interval=0
        )

    assert result == destination
    assert destination.read_bytes() == b"project archive"
    assert [request.method for request in api_requests] == ["POST", "GET", "GET"]
    assert storage_requests[0].headers.get("Authorization") is None


def test_download_audit_events_maps_staff_and_date_filters(tmp_path) -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, content=b"created_at,action\n")

    destination = tmp_path / "staff-access.csv"
    with Kanopy("key", transport=httpx.MockTransport(handler)) as client:
        client.download_audit_events(
            destination,
            staff_only=True,
            start="2026-07-01T00:00:00Z",
            end="2026-08-01T00:00:00Z",
        )

    params = requests[0].url.params
    assert params["actor_is_staff"] == "true"
    assert params["from"] == "2026-07-01T00:00:00Z"
    assert params["to"] == "2026-08-01T00:00:00Z"


@pytest.mark.parametrize("format", ["csv", "json", "kml", "geojson"])
def test_download_project_tree_formats(tmp_path, format: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params["limit"] == "500"
        return httpx.Response(
            200,
            json={
                "trees": [
                    {
                        "tree_id": "tree-1",
                        "latitude": 41.5,
                        "longitude": -87.6,
                        "risk_level": "High",
                        "job_ids": ["job-1"],
                    }
                ],
                "total": 1,
                "skip": 0,
                "limit": 500,
            },
        )

    destination = tmp_path / f"trees.{format}"
    with Kanopy("key", transport=httpx.MockTransport(handler)) as client:
        client.download_project_table("project-1", "trees", destination, format=format)

    content = destination.read_text()
    assert "tree-1" in content
    if format == "geojson":
        assert json.loads(content)["features"][0]["geometry"]["coordinates"] == [
            -87.6,
            41.5,
        ]
    if format == "kml":
        assert "<coordinates>-87.6,41.5</coordinates>" in content


def test_download_project_table_rejects_ui_unsupported_format(tmp_path) -> None:
    with Kanopy("key") as client, pytest.raises(ValueError, match="poles format"):
        client.download_project_table(
            "project-1", "poles", tmp_path / "poles.kml", format="kml"
        )


def test_download_tree_report_generates_pdf_from_public_record(tmp_path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params["include_all_frames"] == "true"
        assert request.url.params["include_veg_analyses"] == "true"
        return httpx.Response(
            200,
            json={
                "tree_id": "tree-1",
                "status": "active",
                "risk_level": "High",
                "risk_score": 82.5,
                "latitude": 41.5,
                "longitude": -87.6,
                "min_absolute_distance_m": 1.2,
                "veg_analyses": [{"summary": "Priority pruning recommended"}],
                "frames": [],
                "all_frames": [],
            },
        )

    destination = tmp_path / "tree-analysis.pdf"
    with Kanopy("key", transport=httpx.MockTransport(handler)) as client:
        result = client.download_tree_report("project-1", "tree-1", destination)

    assert result == destination
    assert destination.read_bytes().startswith(b"%PDF-")


FRAME_ASSET_PATH = (
    "/api/jobs/job-1/asset/frames_for_reconstruction/frame_000722.jpg?proxy=true"
)


def _jpeg() -> bytes:
    from PIL import Image

    output = io.BytesIO()
    Image.new("RGB", (32, 18), (20, 120, 40)).save(output, format="JPEG")
    return output.getvalue()


def _report_record(image_path: str) -> dict:
    frame = {"jobId": "job-1", "frameIndex": 722, "imagePath": image_path}
    return {"id": "asset-1", "frames": [frame], "all_frames": [frame]}


def _report_api(image_path: str, asset_handler=None):
    """Serve the tree/pole record, then delegate image requests."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/projects/project-1/trees/tree-1":
            return httpx.Response(200, json=_report_record(image_path))
        if request.url.path == "/api/v1/projects/project-1/poles":
            return httpx.Response(200, json={"poles": [_report_record(image_path)]})
        assert asset_handler is not None, f"unexpected API request {request.url}"
        return asset_handler(request)

    return handler


def _download_report(client: Kanopy, report: str, destination) -> bytes:
    if report == "tree":
        client.download_tree_report("project-1", "tree-1", destination)
    else:
        client.download_pole_report("project-1", "pole-1", destination)
    return destination.read_bytes()


def _embedded_images(pdf: bytes) -> int:
    return len(re.findall(rb"/Subtype\s*/Image", pdf))


def _no_storage_requests(request: httpx.Request) -> httpx.Response:
    raise AssertionError(f"unexpected storage request {request.url}")


@pytest.mark.parametrize("report", ["tree", "pole"])
def test_report_embeds_frame_from_job_asset_api_with_key(tmp_path, report) -> None:
    image = _jpeg()
    asset_requests: list[httpx.Request] = []

    def asset_handler(request: httpx.Request) -> httpx.Response:
        asset_requests.append(request)
        return httpx.Response(
            200, content=image, headers={"Content-Type": "image/jpeg"}
        )

    with (
        warnings.catch_warnings(),
        Kanopy(
            "kpy_test_secret",
            base_url="https://example.test/api/v1",
            transport=httpx.MockTransport(_report_api(FRAME_ASSET_PATH, asset_handler)),
            upload_transport=httpx.MockTransport(_no_storage_requests),
        ) as client,
    ):
        warnings.simplefilter("error")
        pdf = _download_report(client, report, tmp_path / "report.pdf")

    assert _embedded_images(pdf) == 1
    # The documented frame link is joined to the API origin, not appended to
    # the /api/v1 base path, and authenticates like any other API call.
    assert [str(request.url) for request in asset_requests] == [
        f"https://example.test{FRAME_ASSET_PATH}"
    ]
    assert asset_requests[0].headers["Authorization"] == "Bearer kpy_test_secret"


def test_report_follows_asset_storage_redirect_without_credentials(tmp_path) -> None:
    image = _jpeg()
    storage_requests: list[httpx.Request] = []
    signed_url = "https://storage.example.test/frame.jpg?X-Amz-Signature=abc"

    def asset_handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == "Bearer kpy_test_secret"
        return httpx.Response(302, headers={"Location": signed_url})

    def storage_handler(request: httpx.Request) -> httpx.Response:
        storage_requests.append(request)
        return httpx.Response(200, content=image)

    with Kanopy(
        "kpy_test_secret",
        base_url="https://example.test/api/v1",
        organization_id="00000000-0000-0000-0000-000000000001",
        transport=httpx.MockTransport(_report_api(FRAME_ASSET_PATH, asset_handler)),
        upload_transport=httpx.MockTransport(storage_handler),
    ) as client:
        pdf = _download_report(client, "tree", tmp_path / "report.pdf")

    assert _embedded_images(pdf) == 1
    assert [str(request.url) for request in storage_requests] == [signed_url]
    assert "Authorization" not in storage_requests[0].headers
    assert "X-Kanopy-Organization-Id" not in storage_requests[0].headers


@pytest.mark.parametrize(
    "image_path",
    [
        "https://cdn.example.test/api/jobs/job-1/asset/frame.jpg",
        "http://example.test/api/jobs/job-1/asset/frame.jpg",
        "https://example.test:8443/api/jobs/job-1/asset/frame.jpg",
        "/api/v1/auth/me",
        "/api/jobs/job-1/outputs/output-1",
        "/api/jobs/job-1/asset/%2e%2e/%2e%2e/auth/me",
    ],
)
def test_report_never_sends_key_outside_job_asset_api(tmp_path, image_path) -> None:
    image = _jpeg()
    storage_requests: list[httpx.Request] = []

    def storage_handler(request: httpx.Request) -> httpx.Response:
        storage_requests.append(request)
        return httpx.Response(200, content=image)

    with Kanopy(
        "kpy_test_secret",
        base_url="https://example.test/api/v1",
        transport=httpx.MockTransport(_report_api(image_path)),
        upload_transport=httpx.MockTransport(storage_handler),
    ) as client:
        pdf = _download_report(client, "tree", tmp_path / "report.pdf")

    assert _embedded_images(pdf) == 1
    assert len(storage_requests) == 1
    assert "Authorization" not in storage_requests[0].headers


@pytest.mark.parametrize("report", ["tree", "pole"])
@pytest.mark.parametrize(
    ("status_code", "headers"),
    [(404, {}), (302, {}), (302, {"Location": ""})],
)
def test_report_omits_unavailable_frame_with_warning(
    tmp_path, report, status_code, headers
) -> None:
    def asset_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status_code, headers=headers)

    with (
        pytest.warns(UserWarning, match=rf"HTTP {status_code}"),
        Kanopy(
            "key",
            base_url="https://example.test/api/v1",
            transport=httpx.MockTransport(_report_api(FRAME_ASSET_PATH, asset_handler)),
            upload_transport=httpx.MockTransport(_no_storage_requests),
        ) as client,
    ):
        pdf = _download_report(client, report, tmp_path / "report.pdf")

    assert pdf.startswith(b"%PDF-")
    assert _embedded_images(pdf) == 0


def test_large_upload_sends_ordered_parts_and_queues_job(tmp_path) -> None:
    video = tmp_path / "large-flight.mp4"
    video.write_bytes(b"a" * (5 * 1024 * 1024) + b"tail")
    api_requests: list[httpx.Request] = []
    storage_requests: list[httpx.Request] = []
    progress: list[tuple[int, int]] = []

    def api_handler(request: httpx.Request) -> httpx.Response:
        api_requests.append(request)
        if request.url.path.endswith("/init-presigned-multipart"):
            payload = json.loads(request.content)
            assert payload["project_uuid"] == "project-1"
            assert payload["upload_request_id"] == "flight-large-1"
            assert payload["content_length"] == video.stat().st_size
            assert payload["capture_device"] == "action_cam"
            return httpx.Response(
                201,
                json={
                    "job_id": "job-1",
                    "s3_key": "tenants/org/jobs/job-1/video.mp4",
                    "upload_id": "upload-1",
                    "content_type": "video/mp4",
                },
            )
        if request.url.path.endswith("/presign-part"):
            part_number = json.loads(request.content)["part_number"]
            return httpx.Response(
                200,
                json={
                    "url": f"https://storage.test/parts/{part_number}",
                    "part_number": part_number,
                },
            )
        if request.url.path.endswith("/complete-presigned-multipart"):
            assert b'form-data; name="parts_json"' in request.content
            first = request.content.index(b'"PartNumber": 1')
            second = request.content.index(b'"PartNumber": 2')
            assert first < second
            assert b'form-data; name="transcode_config"' in request.content
            assert b"serverSideUploadPrepRequested" in request.content
            assert b"sourceVideoPreserved" in request.content
            return httpx.Response(200, json={"job_id": "job-1", "status": "pending"})
        raise AssertionError(f"Unexpected API request: {request.url}")

    def storage_handler(request: httpx.Request) -> httpx.Response:
        storage_requests.append(request)
        part_number = int(request.url.path.rsplit("/", 1)[-1])
        return httpx.Response(200, headers={"ETag": f'"etag-{part_number}"'})

    with Kanopy(
        "key",
        transport=httpx.MockTransport(api_handler),
        upload_transport=httpx.MockTransport(storage_handler),
    ) as client:
        result = client.upload_large(
            video,
            project_id="project-1",
            title="Large flight",
            upload_request_id="flight-large-1",
            capture_device="action_cam",
            part_size=5 * 1024 * 1024,
            max_workers=2,
            part_retries=1,
            progress=lambda sent, total: progress.append((sent, total)),
        )

    assert result == {"job_id": "job-1", "status": "pending"}
    assert sorted(len(request.content) for request in storage_requests) == [
        4,
        5 * 1024 * 1024,
    ]
    assert progress[-1] == (video.stat().st_size, video.stat().st_size)
    assert not any(request.url.path.endswith("/submit") for request in api_requests)


@pytest.mark.parametrize("log_name", ["flight.gpx", "FLIGHT.GPX", "Flight.Gpx"])
def test_drone_upload_accepts_gpx_flight_log(log_name: str) -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/api/v1/jobs":
            return httpx.Response(201, json={"id": "job-1", "status": "uploading"})
        return httpx.Response(201, json={"job_id": "job-1", "status": "pending"})

    video = io.BytesIO(b"video")
    video.name = "flight.mp4"
    track = io.BytesIO(b"<gpx></gpx>")
    track.name = log_name

    with Kanopy("key", transport=httpx.MockTransport(handler)) as client:
        result = client.upload(
            video,
            metadata=track,
            capture_device="drone",
            project_id="project-1",
            title="GPX flight",
            upload_request_id="flight-gpx-1",
        )

    assert result == {"job_id": "job-1", "status": "pending"}
    assert f'filename="{log_name}"'.encode() in requests[-1].content

    # The same check guards direct-to-storage uploads and extra log files.
    Kanopy._validate_upload_sidecars(
        capture_device="drone", metadata=None, metadata_files=[log_name]
    )
    with pytest.raises(
        ValueError,
        match=r"must use \.csv, \.txt or \.gpx; unsupported: flight\.srt",
    ):
        Kanopy._validate_upload_sidecars(
            capture_device="drone",
            metadata=log_name,
            metadata_files=["flight.srt"],
        )


def test_large_drone_upload_requires_supported_flight_log(tmp_path) -> None:
    video = tmp_path / "flight.mp4"
    video.write_bytes(b"video")
    srt = tmp_path / "flight.srt"
    srt.write_text("telemetry")

    with Kanopy(
        "key", transport=httpx.MockTransport(lambda request: httpx.Response(500))
    ) as client:
        with pytest.raises(ValueError, match=r"require a \.csv, \.txt or \.gpx"):
            client.upload_large(video, capture_device="drone")
        with pytest.raises(ValueError, match="unsupported: flight.srt"):
            client.upload_large(video, metadata=srt, capture_device="drone")


def test_large_phone_upload_does_not_request_server_prep_by_default(tmp_path) -> None:
    video = tmp_path / "phone.mp4"
    video.write_bytes(b"video")
    completion_bodies: list[bytes] = []

    def api_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/init-presigned-multipart"):
            return httpx.Response(
                201,
                json={
                    "job_id": "job-1",
                    "s3_key": "video.mp4",
                    "upload_id": "upload-1",
                    "content_type": "video/mp4",
                },
            )
        if request.url.path.endswith("/presign-part"):
            return httpx.Response(
                200,
                json={"url": "https://storage.test/part", "part_number": 1},
            )
        completion_bodies.append(request.content)
        return httpx.Response(200, json={"job_id": "job-1", "status": "pending"})

    with Kanopy(
        "key",
        transport=httpx.MockTransport(api_handler),
        upload_transport=httpx.MockTransport(
            lambda request: httpx.Response(200, headers={"ETag": '"etag"'})
        ),
    ) as client:
        client.upload_large(
            video,
            capture_device="phone",
            part_size=5 * 1024 * 1024,
        )

    assert b"serverSideUploadPrepRequested" not in completion_bodies[0]


def test_large_upload_represigns_and_retries_failed_part(tmp_path, monkeypatch) -> None:
    video = tmp_path / "flight.mp4"
    video.write_bytes(b"video")
    presign_count = 0
    storage_count = 0

    def api_handler(request: httpx.Request) -> httpx.Response:
        nonlocal presign_count
        if request.url.path.endswith("/init-presigned-multipart"):
            return httpx.Response(
                201,
                json={
                    "job_id": "job-1",
                    "s3_key": "video.mp4",
                    "upload_id": "upload-1",
                    "content_type": "video/mp4",
                },
            )
        if request.url.path.endswith("/presign-part"):
            presign_count += 1
            return httpx.Response(
                200,
                json={
                    "url": f"https://storage.test/attempt/{presign_count}",
                    "part_number": 1,
                },
            )
        return httpx.Response(200, json={"job_id": "job-1", "status": "pending"})

    def storage_handler(request: httpx.Request) -> httpx.Response:
        nonlocal storage_count
        storage_count += 1
        if storage_count == 1:
            return httpx.Response(503)
        return httpx.Response(200, headers={"ETag": '"recovered"'})

    monkeypatch.setattr("kanopy.client.time.sleep", lambda _: None)
    with Kanopy(
        "key",
        transport=httpx.MockTransport(api_handler),
        upload_transport=httpx.MockTransport(storage_handler),
    ) as client:
        result = client.upload_large(
            video,
            part_size=5 * 1024 * 1024,
            max_workers=1,
            part_retries=2,
        )

    assert result["status"] == "pending"
    assert presign_count == 2
    assert storage_count == 2


def test_large_upload_rejects_invalid_part_size(tmp_path) -> None:
    video = tmp_path / "flight.mp4"
    video.write_bytes(b"video")

    with Kanopy(
        "key", transport=httpx.MockTransport(lambda request: httpx.Response(500))
    ) as client:
        with pytest.raises(ValueError, match="5 MiB"):
            client.upload_large(video, part_size=1024)

        with pytest.raises(ValueError, match="5 GiB"):
            client.upload_large(video, part_size=6 * 1024 * 1024 * 1024)


def test_large_upload_reports_part_failure(tmp_path) -> None:
    video = tmp_path / "flight.mp4"
    video.write_bytes(b"video")

    api_paths: list[str] = []

    def api_handler(request: httpx.Request) -> httpx.Response:
        api_paths.append(request.url.path)
        if request.url.path.endswith("/init-presigned-multipart"):
            return httpx.Response(
                201,
                json={
                    "job_id": "job-1",
                    "s3_key": "video.mp4",
                    "upload_id": "upload-1",
                    "content_type": "video/mp4",
                },
            )
        if request.url.path.endswith("/abort-presigned-multipart"):
            return httpx.Response(204)
        return httpx.Response(
            200,
            json={"url": "https://storage.test/part", "part_number": 1},
        )

    with (
        Kanopy(
            "key",
            transport=httpx.MockTransport(api_handler),
            upload_transport=httpx.MockTransport(lambda request: httpx.Response(500)),
        ) as client,
        pytest.raises(KanopyUploadError) as caught,
    ):
        client.upload_large(
            video,
            part_size=5 * 1024 * 1024,
            max_workers=1,
            part_retries=1,
        )

    assert caught.value.part_number == 1
    assert caught.value.status_code == 500
    assert api_paths[-1].endswith("/abort-presigned-multipart")


def test_list_job_outputs_returns_the_outputs_array() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/v1/jobs/job-1/outputs"
        return httpx.Response(
            200,
            json={
                "job_id": "job-1",
                "outputs": [
                    {
                        "id": "trees_table",
                        "kind": "trees_table",
                        "format": "csv",
                        "size_bytes": None,
                        "version": "2026-07-30T14:03:11",
                        "download_url": "https://api.test/api/v1/jobs/job-1/outputs/trees_table",
                    }
                ],
            },
        )

    with Kanopy("key", transport=httpx.MockTransport(handler)) as client:
        outputs = client.list_job_outputs("job-1")

    assert [output["id"] for output in outputs] == ["trees_table"]


def test_list_job_outputs_is_empty_for_a_job_with_no_results() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"job_id": "job-1", "outputs": []})

    with Kanopy("key", transport=httpx.MockTransport(handler)) as client:
        assert client.list_job_outputs("job-1") == []


def test_download_job_output_streams_inline_bytes(tmp_path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/v1/jobs/job-1/outputs/trees_table"
        return httpx.Response(200, content=b"tree_id,risk\n1,high\n")

    destination = tmp_path / "trees.csv"
    with Kanopy("key", transport=httpx.MockTransport(handler)) as client:
        result = client.download_job_output("job-1", "trees_table", destination)

    assert result == destination
    assert destination.read_bytes() == b"tree_id,risk\n1,high\n"


def test_download_job_output_follows_presigned_redirect_without_the_api_key(
    tmp_path,
) -> None:
    storage_requests: list[httpx.Request] = []

    def api_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            302, headers={"location": "https://storage.test/merged.ply?sig=abc"}
        )

    def storage_handler(request: httpx.Request) -> httpx.Response:
        storage_requests.append(request)
        return httpx.Response(200, content=b"ply bytes")

    destination = tmp_path / "merged.ply"
    with Kanopy(
        "key",
        transport=httpx.MockTransport(api_handler),
        upload_transport=httpx.MockTransport(storage_handler),
    ) as client:
        result = client.download_job_output("job-1", "merged_point_cloud", destination)

    assert result == destination
    assert destination.read_bytes() == b"ply bytes"
    # The bearer token must never reach the storage host.
    assert "authorization" not in {key.lower() for key in storage_requests[0].headers}


def test_contractor_client_targets_organization_and_manages_directory() -> None:
    org_id = "00000000-0000-4000-8000-000000000002"
    user_id = "00000000-0000-4000-8000-000000000003"
    requests = []

    def handler(request):
        requests.append(request)
        assert request.headers["X-Kanopy-Organization-Id"] == org_id
        if request.method == "GET":
            return httpx.Response(200, json=[{"id": org_id}])
        if request.method == "DELETE":
            return httpx.Response(204)
        return httpx.Response(201, json={"id": org_id})

    with Kanopy(
        "shared-contractor-key",
        organization_id=org_id,
        transport=httpx.MockTransport(handler),
    ) as client:
        assert client.list_organizations() == [{"id": org_id}]
        client.create_organization("Utility")
        client.list_projects()
        client.list_organization_members(org_id)
        client.invite_organization_member(org_id, email="crew@example.test")
        client.update_organization_member(org_id, user_id, role="member")
        client.remove_organization_member(org_id, user_id)
    assert [(r.method, r.url.path) for r in requests] == [
        ("GET", "/api/v1/auth/organizations"),
        ("POST", "/api/v1/auth/organizations"),
        ("GET", "/api/v1/projects"),
        ("GET", f"/api/v1/auth/organizations/{org_id}/members"),
        ("POST", f"/api/v1/auth/organizations/{org_id}/invites"),
        ("PATCH", f"/api/v1/auth/organizations/{org_id}/members/{user_id}"),
        ("DELETE", f"/api/v1/auth/organizations/{org_id}/members/{user_id}"),
    ]
    assert json.loads(requests[1].content) == {"name": "Utility"}
    assert json.loads(requests[4].content)["email_hint"] == "crew@example.test"
    assert json.loads(requests[4].content)["target_member_role"] == "member"


def test_invalid_organization_context_fails_before_sending_request() -> None:
    with pytest.raises(ValueError):
        Kanopy("key", organization_id="not-an-organization-id")


def test_contractor_can_request_administrator_invitation() -> None:
    org_id = "00000000-0000-4000-8000-000000000002"

    def handler(request):
        assert json.loads(request.content)["target_member_role"] == "admin"
        return httpx.Response(201, json={"id": "invite"})

    with Kanopy("key", transport=httpx.MockTransport(handler)) as client:
        assert client.invite_organization_member(org_id, role="admin")["id"] == "invite"
