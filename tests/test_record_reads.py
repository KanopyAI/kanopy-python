"""Reading results as records: inventory iterators, inventory export, frames."""

from __future__ import annotations

import httpx
import pytest

from kanopy import Kanopy, KanopyError
from kanopy.client import MAX_PAGE_CHANGED_RETRIES

BASE_URL = "https://example.test/api/v1"
FRAME_PATH = "/api/jobs/job-1/asset/frames_for_reconstruction/frame_000722.jpg"
SIGNED_URL = "https://storage.example.test/frame.jpg?X-Amz-Signature=abc"


def _no_storage_requests(request: httpx.Request) -> httpx.Response:
    raise AssertionError(f"unexpected storage request {request.url}")


def _never_called(request: httpx.Request) -> httpx.Response:
    raise AssertionError(f"unexpected API request {request.url}")


def _client(handler, storage=_no_storage_requests, **options) -> Kanopy:
    return Kanopy(
        "kpy_test_secret",
        base_url=BASE_URL,
        transport=httpx.MockTransport(handler),
        upload_transport=httpx.MockTransport(storage),
        **options,
    )


def _refusal(status: int, code: str, retry_after: str | None = None) -> httpx.Response:
    headers = {"Retry-After": retry_after} if retry_after is not None else {}
    return httpx.Response(status, headers=headers, json={"code": code, "error": code})


# Inventory iterators


@pytest.mark.parametrize("kind", ["trees", "poles"])
def test_tree_and_pole_iterators_follow_cursors_within_one_job(kind: str) -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.params["cursor"] == "":
            return httpx.Response(
                200,
                json={kind: [{"id": "a"}, {"id": "b"}], "total": -1},
                headers={"X-Next-Cursor": "page-2"},
            )
        return httpx.Response(200, json={kind: [{"id": "c"}], "total": -1})

    with _client(handler) as client:
        records = list(
            getattr(client, f"iter_project_{kind}")(
                "project-1", job_id="job-1", include_frames=True, search=None
            )
        )

    assert [record["id"] for record in records] == ["a", "b", "c"]
    assert [request.url.path for request in requests] == [
        f"/api/v1/projects/project-1/{kind}"
    ] * 2
    assert [request.url.params["cursor"] for request in requests] == ["", "page-2"]
    for request in requests:
        assert request.url.params["limit"] == "500"
        assert request.url.params["job_id"] == "job-1"
        assert request.url.params["include_frames"] == "true"
        # Cursor paging never mixes with a position; unset filters are left out.
        assert "skip" not in request.url.params
        assert "search" not in request.url.params


def test_oversized_page_keeps_its_cursor_and_halves_the_limit() -> None:
    asked: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        cursor, limit = request.url.params["cursor"], request.url.params["limit"]
        asked.append((cursor, limit))
        if cursor == "":
            return httpx.Response(
                200, json={"trees": [{"id": "a"}]}, headers={"X-Next-Cursor": "c2"}
            )
        if cursor == "c2" and limit == "500":
            return _refusal(413, "bulk_inventory_payload_size")
        if cursor == "c2" and limit == "250":
            return _refusal(413, "bulk_inventory_query_work")
        if cursor == "c2":
            return httpx.Response(
                200, json={"trees": [{"id": "b"}]}, headers={"X-Next-Cursor": "c3"}
            )
        return httpx.Response(200, json={"trees": [{"id": "c"}]})

    with _client(handler) as client:
        records = list(client.iter_project_trees("project-1"))

    assert [record["id"] for record in records] == ["a", "b", "c"]
    # Never back to the first page; the smaller page size is kept afterwards.
    assert asked == [
        ("", "500"),
        ("c2", "500"),
        ("c2", "250"),
        ("c2", "125"),
        ("c3", "125"),
    ]


def test_single_record_that_is_still_too_large_is_reported() -> None:
    limits: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        limits.append(request.url.params["limit"])
        return _refusal(413, "bulk_inventory_payload_size")

    with _client(handler) as client, pytest.raises(KanopyError) as error:
        list(client.iter_project_poles("project-1", limit=4, include_all_frames=True))

    assert error.value.status_code == 413
    assert error.value.code == "bulk_inventory_payload_size"
    assert limits == ["4", "2", "1"]


def test_changed_page_is_read_again_from_the_same_position(monkeypatch) -> None:
    sleeps: list[float] = []
    asked: list[str] = []
    changed = iter([True, True, False])

    def handler(request: httpx.Request) -> httpx.Response:
        cursor = request.url.params["cursor"]
        asked.append(cursor)
        if cursor == "":
            return httpx.Response(
                200, json={"trees": [{"id": "a"}]}, headers={"X-Next-Cursor": "c2"}
            )
        if next(changed):
            return _refusal(409, "bulk_inventory_page_changed", retry_after="1")
        return httpx.Response(200, json={"trees": [{"id": "b"}]})

    monkeypatch.setattr("kanopy.client.time.sleep", sleeps.append)
    # The iterator keeps its position even when the caller owns API retries.
    with _client(handler, max_retries=0) as client:
        records = list(client.iter_project_trees("project-1"))

    assert [record["id"] for record in records] == ["a", "b"]
    assert asked == ["", "c2", "c2", "c2"]
    assert sleeps == [1.0, 1.0]


def test_page_that_keeps_changing_is_reported(monkeypatch) -> None:
    attempts: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        attempts.append(request)
        return _refusal(409, "bulk_inventory_page_changed", retry_after="1")

    monkeypatch.setattr("kanopy.client.time.sleep", lambda _seconds: None)
    with _client(handler) as client, pytest.raises(KanopyError) as error:
        list(client.iter_project_spans("project-1"))

    assert error.value.code == "bulk_inventory_page_changed"
    assert len(attempts) == MAX_PAGE_CHANGED_RETRIES + 1


def test_other_conflicts_are_not_retried(monkeypatch) -> None:
    attempts: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        attempts.append(request)
        return _refusal(409, "circuit_overview_changed")

    monkeypatch.setattr("kanopy.client.time.sleep", lambda _seconds: None)
    with _client(handler) as client, pytest.raises(KanopyError):
        list(client.iter_project_spans("project-1"))

    assert len(attempts) == 1


def test_rate_limited_page_waits_and_resumes_at_the_same_cursor(monkeypatch) -> None:
    sleeps: list[float] = []
    asked: list[str] = []
    limited = iter([True, False])

    def handler(request: httpx.Request) -> httpx.Response:
        cursor = request.url.params["cursor"]
        asked.append(cursor)
        if cursor == "":
            return httpx.Response(
                200, json={"poles": [{"id": "a"}]}, headers={"X-Next-Cursor": "c2"}
            )
        if next(limited):
            return _refusal(429, "bulk_inventory_rate", retry_after="7")
        return httpx.Response(200, json={"poles": [{"id": "b"}]})

    monkeypatch.setattr("kanopy.client.time.sleep", sleeps.append)
    with _client(handler) as client:
        records = list(client.iter_project_poles("project-1"))

    assert [record["id"] for record in records] == ["a", "b"]
    assert asked == ["", "c2", "c2"]
    assert sleeps == [7.0]


def test_span_iterator_pages_by_position_and_counts_once() -> None:
    requests: list[httpx.Request] = []
    pages = {
        ("0", "4"): [{"id": 1}, {"id": 2}, {"id": 3}, {"id": 4}],
        ("4", "2"): [{"id": 5}, {"id": 6}],
        ("6", "2"): [{"id": 7}],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        key = (request.url.params["skip"], request.url.params["limit"])
        if key == ("4", "4"):
            return _refusal(413, "bulk_inventory_payload_size")
        return httpx.Response(200, json={"spans": pages[key], "total": 7})

    with _client(handler) as client:
        records = list(
            client.iter_project_spans(
                "project-1", job_id="job-1", limit=4, sort="tvd", sort_dir="desc"
            )
        )

    assert [record["id"] for record in records] == [1, 2, 3, 4, 5, 6, 7]
    asked = [
        (request.url.params["skip"], request.url.params["limit"])
        for request in requests
    ]
    assert asked == [("0", "4"), ("4", "4"), ("4", "2"), ("6", "2")]
    assert "skip_count" not in requests[0].url.params
    for request in requests[1:]:
        assert request.url.params["skip_count"] == "true"
    for request in requests:
        assert "cursor" not in request.url.params
        assert request.url.params["job_id"] == "job-1"
        assert request.url.params["sort"] == "tvd"


def test_span_iterator_uses_the_largest_page_by_default() -> None:
    limits: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        limits.append(request.url.params["limit"])
        return httpx.Response(200, json={"spans": [], "total": 0})

    with _client(handler) as client:
        assert list(client.iter_project_spans("project-1")) == []

    assert limits == ["1000"]


@pytest.mark.parametrize(
    ("kind", "options", "error"),
    [
        ("trees", {"limit": 501}, ValueError),
        ("poles", {"limit": 0}, ValueError),
        ("spans", {"limit": 1001}, ValueError),
        ("trees", {"limit": True}, TypeError),
        ("trees", {"cursor": "abc"}, ValueError),
        ("poles", {"skip": 10}, ValueError),
        ("spans", {"skip_count": True}, ValueError),
        ("trees", {"count_only": True}, ValueError),
        ("trees", {"sort": "risk_score"}, ValueError),
        ("poles", {"sort_dir": "desc"}, ValueError),
    ],
)
def test_iterators_reject_paging_arguments_when_called(kind, options, error) -> None:
    with _client(_never_called) as client, pytest.raises(error):
        # No next(): the call itself must fail.
        getattr(client, f"iter_project_{kind}")("project-1", **options)


def test_repeated_cursor_stops_the_scan() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json={"trees": [{"id": "a"}]}, headers={"X-Next-Cursor": "same"}
        )

    with _client(handler) as client, pytest.raises(RuntimeError, match="repeated"):
        list(client.iter_project_trees("project-1"))


def test_iterator_rejects_an_unexpected_collection_shape() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"items": []})

    with _client(handler) as client, pytest.raises(TypeError, match="trees"):
        list(client.iter_project_trees("project-1"))


# Inventory export


def test_package_export_request_is_unchanged() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"id": "export-1", "status": "queued"})

    with _client(handler) as client:
        client.create_project_export("project-1")

    assert requests[0].method == "POST"
    assert str(requests[0].url) == f"{BASE_URL}/projects/project-1/exports"


@pytest.mark.parametrize(
    ("fields", "sent"),
    [
        (None, None),
        ("compact", "compact"),
        ("frames,veg_analyses", "frames,veg_analyses"),
        (["observations", "frames"], "observations,frames"),
    ],
)
def test_inventory_export_sends_format_and_fields(fields, sent) -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            json={"id": "export-1", "status": "queued", "format": "inventory-json"},
        )

    with _client(handler) as client:
        export = client.create_project_export(
            "project-1", format="inventory-json", fields=fields
        )

    assert export["id"] == "export-1"
    assert requests[0].url.path == "/api/v1/projects/project-1/exports"
    assert requests[0].url.params["format"] == "inventory-json"
    assert requests[0].url.params.get("fields") == sent


@pytest.mark.parametrize(
    "options",
    [
        {"fields": "compact"},
        {"format": "package", "fields": "frames"},
        {"format": "inventory-json", "fields": ""},
        {"format": "inventory-json", "fields": []},
    ],
)
def test_invalid_export_options_do_not_spend_an_export_request(options) -> None:
    with _client(_never_called) as client, pytest.raises(ValueError):
        client.create_project_export("project-1", **options)


def test_export_creation_is_not_retried_when_limited(monkeypatch) -> None:
    attempts: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        attempts.append(request)
        return _refusal(429, "rate_limited", retry_after="60")

    monkeypatch.setattr("kanopy.client.time.sleep", lambda _seconds: None)
    with _client(handler) as client, pytest.raises(KanopyError) as error:
        client.create_project_export("project-1", format="inventory-json")

    assert error.value.status_code == 429
    assert len(attempts) == 1


def _export_api(api_requests: list[httpx.Request], *, export_format: str | None):
    polls = iter(["running", "running", "completed"])

    def handler(request: httpx.Request) -> httpx.Response:
        api_requests.append(request)
        row = {"id": "export-1", "status": "queued"}
        if export_format is not None:
            row["format"] = export_format
        if request.method == "GET":
            row["status"] = next(polls)
            if row["status"] == "completed":
                row["download_url"] = SIGNED_URL
        return httpx.Response(200, json=row)

    return handler


def test_inventory_export_download_polls_slowly_and_fetches_without_key(
    tmp_path, monkeypatch
) -> None:
    api_requests: list[httpx.Request] = []
    storage_requests: list[httpx.Request] = []
    sleeps: list[float] = []

    def storage(request: httpx.Request) -> httpx.Response:
        storage_requests.append(request)
        return httpx.Response(200, content=b"inventory archive")

    monkeypatch.setattr("kanopy.client.time.sleep", sleeps.append)
    destination = tmp_path / "inventory.zip"
    # An export row that does not name its format still gets the slow default.
    with _client(
        _export_api(api_requests, export_format=None),
        storage,
        organization_id="00000000-0000-4000-8000-000000000002",
    ) as client:
        result = client.download_project_export(
            "project-1",
            destination,
            format="inventory-json",
            fields=["frames", "veg_analyses"],
        )

    assert result == destination
    assert destination.read_bytes() == b"inventory archive"
    assert [request.method for request in api_requests] == ["POST", "GET", "GET", "GET"]
    assert api_requests[0].url.params["format"] == "inventory-json"
    assert api_requests[0].url.params["fields"] == "frames,veg_analyses"
    assert not api_requests[1].url.params
    assert sleeps == [10.0, 10.0]
    assert [str(request.url) for request in storage_requests] == [SIGNED_URL]
    assert "Authorization" not in storage_requests[0].headers
    assert "X-Kanopy-Organization-Id" not in storage_requests[0].headers


@pytest.mark.parametrize(
    ("export_format", "poll_interval", "expected"),
    [
        ("package", None, 2.0),
        (None, None, 2.0),
        ("inventory-json", None, 10.0),
        ("inventory-json", 0.5, 0.5),
        ("package", 30, 30),
    ],
)
def test_export_wait_picks_its_interval_from_the_export(
    monkeypatch, export_format, poll_interval, expected
) -> None:
    sleeps: list[float] = []
    monkeypatch.setattr("kanopy.client.time.sleep", sleeps.append)
    with _client(_export_api([], export_format=export_format)) as client:
        export = client.wait_for_project_export(
            "project-1", "export-1", poll_interval=poll_interval
        )

    assert export["status"] == "completed"
    assert sleeps == [expected, expected]


def test_package_export_download_keeps_its_interval(tmp_path, monkeypatch) -> None:
    api_requests: list[httpx.Request] = []
    sleeps: list[float] = []

    def storage(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"package")

    monkeypatch.setattr("kanopy.client.time.sleep", sleeps.append)
    with _client(_export_api(api_requests, export_format="package"), storage) as client:
        client.download_project_export("project-1", tmp_path / "project.zip")

    assert not api_requests[0].url.params
    assert sleeps == [2.0, 2.0]


# Evidence frames


@pytest.mark.parametrize(
    ("image_path", "requested"),
    [
        (FRAME_PATH, f"https://example.test{FRAME_PATH}"),
        (f"https://example.test{FRAME_PATH}", f"https://example.test{FRAME_PATH}"),
        (
            "/api/v1/jobs/job-1/asset/thumbnail.jpg",
            "https://example.test/api/v1/jobs/job-1/asset/thumbnail.jpg",
        ),
    ],
)
def test_job_asset_is_read_from_the_api_origin_with_the_key(
    image_path, requested
) -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, content=b"jpeg bytes")

    with _client(handler) as client:
        assert client.get_job_asset(image_path) == b"jpeg bytes"

    # Joined to the API origin, not appended to the /api/v1 base path.
    assert [str(request.url) for request in requests] == [requested]
    assert requests[0].headers["Authorization"] == "Bearer kpy_test_secret"


def test_job_asset_storage_redirect_is_followed_without_credentials() -> None:
    storage_requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == "Bearer kpy_test_secret"
        return httpx.Response(302, headers={"Location": SIGNED_URL})

    def storage(request: httpx.Request) -> httpx.Response:
        storage_requests.append(request)
        return httpx.Response(200, content=b"jpeg bytes")

    with _client(
        handler, storage, organization_id="00000000-0000-0000-0000-000000000001"
    ) as client:
        assert client.get_job_asset(FRAME_PATH) == b"jpeg bytes"

    assert [str(request.url) for request in storage_requests] == [SIGNED_URL]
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
def test_job_asset_never_sends_the_key_anywhere_else(tmp_path, image_path) -> None:
    storage_requests: list[httpx.Request] = []

    def storage(request: httpx.Request) -> httpx.Response:
        storage_requests.append(request)
        return httpx.Response(200, content=b"jpeg bytes")

    with _client(_never_called, storage) as client:
        assert client.get_job_asset(image_path) == b"jpeg bytes"
        saved = client.download_job_asset(image_path, tmp_path / "frame.jpg")

    assert saved.read_bytes() == b"jpeg bytes"
    assert len(storage_requests) == 2
    for request in storage_requests:
        assert "Authorization" not in request.headers


@pytest.mark.parametrize(
    ("status", "code"),
    [(404, "not_found"), (409, "asset_in_cold_storage"), (403, None)],
)
def test_unavailable_job_asset_raises(tmp_path, status, code) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json={"code": code, "error": "unavailable"})

    with _client(handler) as client:
        with pytest.raises(KanopyError) as fetched:
            client.get_job_asset(FRAME_PATH)
        with pytest.raises(KanopyError) as saved:
            client.download_job_asset(FRAME_PATH, tmp_path / "frame.jpg")

    for error in (fetched.value, saved.value):
        assert error.status_code == status
        assert error.code == code
    assert not (tmp_path / "frame.jpg").exists()


@pytest.mark.parametrize("headers", [{}, {"Location": ""}])
def test_job_asset_redirect_without_a_location_raises(tmp_path, headers) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers=headers)

    with _client(handler) as client:
        with pytest.raises(KanopyError, match="Location"):
            client.get_job_asset(FRAME_PATH)
        with pytest.raises(KanopyError, match="Location"):
            client.download_job_asset(FRAME_PATH, tmp_path / "frame.jpg")


def test_job_asset_storage_failure_raises(tmp_path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": SIGNED_URL})

    def storage(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, content=b"expired")

    with _client(handler, storage) as client:
        with pytest.raises(KanopyError) as fetched:
            client.get_job_asset(FRAME_PATH)
        with pytest.raises(KanopyError) as saved:
            client.download_job_asset(FRAME_PATH, tmp_path / "frame.jpg")

    assert fetched.value.status_code == 403
    assert saved.value.status_code == 403
    assert not (tmp_path / "frame.jpg").exists()


@pytest.mark.parametrize("status", [301, 302, 303, 304, 307, 308])
@pytest.mark.parametrize("image_path", [SIGNED_URL, FRAME_PATH])
def test_job_asset_storage_redirect_preserves_existing_file(
    tmp_path, status, image_path
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": SIGNED_URL})

    def storage(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, content=b"not an image")

    destination = tmp_path / "frame.jpg"
    destination.write_bytes(b"saved image")

    with _client(handler, storage) as client, pytest.raises(KanopyError) as error:
        client.download_job_asset(image_path, destination)

    assert error.value.status_code == status
    assert destination.read_bytes() == b"saved image"
    assert list(tmp_path.iterdir()) == [destination]


@pytest.mark.parametrize("redirected", [False, True])
def test_download_job_asset_writes_the_frame(tmp_path, redirected) -> None:
    api_requests: list[httpx.Request] = []
    storage_requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        api_requests.append(request)
        if redirected:
            return httpx.Response(302, headers={"Location": SIGNED_URL})
        return httpx.Response(200, content=b"jpeg bytes")

    def storage(request: httpx.Request) -> httpx.Response:
        storage_requests.append(request)
        return httpx.Response(200, content=b"jpeg bytes")

    destination = tmp_path / "frames" / "frame.jpg"
    with _client(handler, storage) as client:
        result = client.download_job_asset(FRAME_PATH, destination)

    assert result == destination
    assert destination.read_bytes() == b"jpeg bytes"
    assert [str(request.url) for request in api_requests] == [
        f"https://example.test{FRAME_PATH}"
    ]
    assert api_requests[0].headers["Authorization"] == "Bearer kpy_test_secret"
    assert len(storage_requests) == (1 if redirected else 0)
    for request in storage_requests:
        assert str(request.url) == SIGNED_URL
        assert "Authorization" not in request.headers
