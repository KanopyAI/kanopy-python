"""Synchronous client for the Kanopy Developer API."""

from __future__ import annotations

import csv
import io
import json
import math
import os
import random
import re
import time
import warnings
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import ExitStack
from os import PathLike
from pathlib import Path
from typing import Any, BinaryIO, Literal
from uuid import UUID, uuid4
from xml.sax.saxutils import escape

import httpx
from typing_extensions import Self

from ._version import __version__
from .errors import KanopyError, KanopyUploadError
from .models import Page

DEFAULT_BASE_URL = "https://app.kanopy-ai.com/api/v1"
# Default number of additional attempts; max_retries=0 disables API retries.
MAX_RATE_LIMIT_RETRIES = 2
MAX_RETRY_AFTER_SECONDS = 120.0
DEFAULT_MULTIPART_PART_SIZE = 64 * 1024 * 1024
MIN_MULTIPART_PART_SIZE = 5 * 1024 * 1024
MAX_MULTIPART_PARTS = 10_000
MAX_MULTIPART_PART_SIZE = 5 * 1024 * 1024 * 1024
MAX_MULTIPART_OBJECT_SIZE = 5 * 1024 * 1024 * 1024 * 1024
MAX_BUFFERED_PART_SIZE = 256 * 1024 * 1024
MAX_MULTIPART_BUFFER_MEMORY = 512 * 1024 * 1024
RETRYABLE_STATUS_CODES = frozenset({408, 425, 429, 500, 502, 503, 504})
RETRYABLE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
JsonObject = dict[str, Any]
ProgressCallback = Callable[[int, int], None]
VALID_CAPTURE_DEVICES = frozenset({"drone", "action_cam", "phone"})
FLIGHT_LOG_SUFFIXES = frozenset({".csv", ".txt", ".gpx"})
# Frame ``imagePath`` links use the public job asset operation
# (GET /jobs/{job_id}/asset/{asset_path}), usually via its legacy /api alias.
JOB_ASSET_PATH = re.compile(r"/api(?:/v1)?/jobs/[^/]+/asset/.+")
# Largest page each inventory collection accepts.
INVENTORY_PAGE_LIMITS: dict[str, int] = {"trees": 500, "poles": 500, "spans": 1000}
# Consecutive "page changed while reading" answers tolerated for one page.
MAX_PAGE_CHANGED_RETRIES = 5
INVENTORY_EXPORT_FORMAT = "inventory-json"
DEFAULT_EXPORT_POLL_SECONDS = 2.0
# An inventory export is built in the background over the whole project.
INVENTORY_EXPORT_POLL_SECONDS = 10.0

# Public contract operations used by this first SDK surface. Contract tests
# verify both the method/path and stable OpenAPI operation ID.
SDK_OPERATIONS: dict[str, tuple[str, str, str]] = {
    "get_identity": ("get", "/auth/me", "me"),
    "get_my_usage": ("get", "/auth/me/usage", "get_my_usage"),
    "get_my_organization": ("get", "/auth/me/organization", "get_my_organization"),
    "list_organizations": (
        "get",
        "/auth/organizations",
        "list_accessible_organizations",
    ),
    "create_organization": (
        "post",
        "/auth/organizations",
        "create_utility_organization",
    ),
    "list_organization_members": (
        "get",
        "/auth/organizations/{organization_id}/members",
        "list_organization_members",
    ),
    "invite_organization_member": (
        "post",
        "/auth/organizations/{organization_id}/invites",
        "invite_organization_member",
    ),
    "update_organization_member": (
        "patch",
        "/auth/organizations/{organization_id}/members/{user_id}",
        "update_organization_member",
    ),
    "remove_organization_member": (
        "delete",
        "/auth/organizations/{organization_id}/members/{user_id}",
        "remove_organization_member",
    ),
    "list_projects": ("get", "/projects", "list_projects"),
    "create_project": ("post", "/projects", "create_project"),
    "get_project": ("get", "/projects/{project_id}", "get_project"),
    "update_project": ("patch", "/projects/{project_id}", "update_project"),
    "delete_project": ("delete", "/projects/{project_id}", "delete_project"),
    "archive_project": ("post", "/projects/{project_id}/archive", "archive_project"),
    "unarchive_project": (
        "post",
        "/projects/{project_id}/unarchive",
        "unarchive_project",
    ),
    "get_feedback_taxonomy": ("get", "/feedback/taxonomy", "get_feedback_taxonomy"),
    "submit_project_feedback": (
        "post",
        "/projects/{project_id}/feedback",
        "submit_feedback",
    ),
    "list_project_feedback": (
        "get",
        "/projects/{project_id}/feedback",
        "list_project_feedback",
    ),
    "get_project_feedback": (
        "get",
        "/projects/{project_id}/feedback/{feedback_id}",
        "get_project_feedback",
    ),
    "list_jobs": ("get", "/jobs", "list_jobs"),
    "list_project_jobs": ("get", "/projects/{project_id}/jobs", "list_project_jobs"),
    "create_job": ("post", "/jobs", "create_job"),
    "get_job": ("get", "/jobs/{job_id}", "get_job"),
    "update_job": ("patch", "/jobs/{job_id}", "update_job"),
    "delete_job": ("delete", "/jobs/{job_id}", "delete_job"),
    "cancel_job": ("post", "/jobs/{job_id}/cancel", "cancel_job"),
    "upload_heartbeat": ("post", "/jobs/upload-heartbeat", "upload_heartbeat"),
    "upload": ("post", "/upload", "upload"),
    "init_presigned_multipart_upload": (
        "post",
        "/upload/init-presigned-multipart",
        "init_presigned_multipart_upload",
    ),
    "presign_multipart_part": (
        "post",
        "/upload/presign-part",
        "presign_multipart_part",
    ),
    "complete_presigned_multipart_upload": (
        "post",
        "/upload/complete-presigned-multipart",
        "complete_presigned_multipart_upload",
    ),
    "abort_presigned_multipart_upload": (
        "post",
        "/upload/abort-presigned-multipart",
        "abort_presigned_multipart_upload",
    ),
    "list_project_trees": ("get", "/projects/{project_id}/trees", "list_project_trees"),
    "get_project_tree": (
        "get",
        "/projects/{project_id}/trees/{tree_id}",
        "get_project_tree",
    ),
    "list_project_poles": ("get", "/projects/{project_id}/poles", "list_project_poles"),
    "list_project_spans": ("get", "/projects/{project_id}/spans", "list_project_spans"),
    "get_project_object_counts": (
        "get",
        "/projects/{project_id}/object-counts",
        "get_project_object_counts",
    ),
    "download_audit_events": (
        "get",
        "/audit-events/export",
        "export_audit_events",
    ),
    "create_project_export": (
        "post",
        "/projects/{project_id}/exports",
        "create_project_export",
    ),
    "get_project_export": (
        "get",
        "/projects/{project_id}/exports/{export_id}",
        "get_project_export",
    ),
    "list_job_outputs": (
        "get",
        "/jobs/{job_id}/outputs",
        "list_job_output_catalog",
    ),
    "download_job_output": (
        "get",
        "/jobs/{job_id}/outputs/{output_id}",
        "download_job_output",
    ),
    "download_job_table": (
        "get",
        "/jobs/{job_id}/tables/{table}",
        "download_job_table",
    ),
    "download_job_folder": (
        "get",
        "/jobs/{job_id}/folder-zip",
        "download_job_folder_zip",
    ),
    "get_job_asset": (
        "get",
        "/jobs/{job_id}/asset/{asset_path}",
        "get_job_asset",
    ),
    "download_project_folder": (
        "get",
        "/projects/{project_id}/folder-zip",
        "download_project_folder_zip",
    ),
}


class Kanopy:
    """Client for Kanopy projects, inspections, inventory, and exports."""

    def __init__(
        self,
        api_key: str,
        *,
        base_url: str = DEFAULT_BASE_URL,
        organization_id: str | UUID | None = None,
        timeout: float | httpx.Timeout = 30.0,
        transport: httpx.BaseTransport | None = None,
        upload_transport: httpx.BaseTransport | None = None,
        upload_timeout: float | httpx.Timeout = 300.0,
        max_retries: int = MAX_RATE_LIMIT_RETRIES,
    ) -> None:
        if not api_key.strip():
            raise ValueError("api_key must not be empty")
        if isinstance(max_retries, bool) or not isinstance(max_retries, int):
            raise TypeError("max_retries must be a non-negative integer")
        if max_retries < 0:
            raise ValueError("max_retries must be a non-negative integer")
        self._max_retries = max_retries
        # Fixed per client, avoiding mutable tenant context during concurrent
        # uploads. The storage client below never receives API credentials or
        # organization headers.
        organization_headers = {}
        if organization_id is not None:
            organization_headers["X-Kanopy-Organization-Id"] = str(
                UUID(str(organization_id))
            )
        normalized_base_url = base_url.rstrip("/") + "/"
        self._client = httpx.Client(
            base_url=normalized_base_url,
            timeout=timeout,
            transport=transport,
            follow_redirects=False,
            headers={
                **organization_headers,
                "Authorization": f"Bearer {api_key}",
                "Accept": "application/json",
                "User-Agent": f"kanopy-ai-python/{__version__}",
            },
        )
        self._upload_client = httpx.Client(
            timeout=upload_timeout,
            transport=upload_transport,
            follow_redirects=False,
        )

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def close(self) -> None:
        self._client.close()
        self._upload_client.close()

    def _request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        normalized_method = method.upper()
        headers = kwargs.get("headers") or {}
        retryable = normalized_method in RETRYABLE_METHODS or any(
            str(name).lower() == "idempotency-key" for name in headers
        )
        for attempt in range(self._max_retries + 1):
            try:
                response = self._client.request(method, path.lstrip("/"), **kwargs)
            except httpx.TransportError:
                if not retryable or attempt >= self._max_retries:
                    raise
                time.sleep(self._backoff_seconds(attempt))
                continue
            if (
                retryable
                and response.status_code in RETRYABLE_STATUS_CODES
                and attempt < self._max_retries
            ):
                time.sleep(self._retry_after_seconds(response, attempt))
                continue
            if response.is_error:
                raise KanopyError.from_response(response)
            return response
        raise KanopyError.from_response(response)

    @staticmethod
    def _retry_after_seconds(response: httpx.Response, attempt: int) -> float:
        """Honor the server's Retry-After, falling back to capped backoff."""
        raw = response.headers.get("Retry-After")
        try:
            seconds = (
                float(raw) if raw is not None else Kanopy._backoff_seconds(attempt)
            )
        except ValueError:
            seconds = Kanopy._backoff_seconds(attempt)
        return max(0.0, min(seconds, MAX_RETRY_AFTER_SECONDS))

    @staticmethod
    def _backoff_seconds(attempt: int) -> float:
        # Saturate before exponentiation even with a very large retry budget.
        if attempt >= math.ceil(math.log2(MAX_RETRY_AFTER_SECONDS)):
            return MAX_RETRY_AFTER_SECONDS
        return min(
            MAX_RETRY_AFTER_SECONDS, (1.0 * 2**attempt) + random.uniform(0.0, 0.5)
        )

    def _json(self, method: str, path: str, **kwargs: Any) -> Any:
        response = self._request(method, path, **kwargs)
        if response.status_code == 204 or not response.content:
            return None
        return response.json()

    @staticmethod
    def _object(value: Any) -> JsonObject:
        if not isinstance(value, dict):
            raise TypeError("Kanopy API returned an object with an unexpected shape")
        return value

    @staticmethod
    def _page(response: httpx.Response) -> Page[JsonObject]:
        value = response.json()
        if not isinstance(value, list) or not all(
            isinstance(item, dict) for item in value
        ):
            raise TypeError("Kanopy API returned a collection with an unexpected shape")
        total_raw = response.headers.get("X-Total-Count")
        total = int(total_raw) if total_raw is not None else None
        return Page(
            items=value,
            next_cursor=response.headers.get("X-Next-Cursor"),
            total_count=total,
        )

    @staticmethod
    def _pagination_params(*, skip: int, limit: int, cursor: str | None) -> JsonObject:
        params: JsonObject = {"limit": limit}
        if cursor is None:
            params["skip"] = skip
        else:
            params["cursor"] = cursor
        return params

    # Identity

    def get_identity(self) -> JsonObject:
        return self._object(self._json("GET", "/auth/me"))

    def get_my_usage(self) -> JsonObject:
        return self._object(self._json("GET", "/auth/me/usage"))

    def get_my_organization(self) -> JsonObject:
        return self._object(self._json("GET", "/auth/me/organization"))

    # Organizations

    @staticmethod
    def _objects(value: Any) -> list[JsonObject]:
        if not isinstance(value, list) or any(
            not isinstance(item, dict) for item in value
        ):
            raise ValueError("Expected a list of objects from Kanopy API")
        return value

    def list_organizations(self) -> list[JsonObject]:
        """List a contractor's currently accessible organizations within key scope."""
        return self._objects(self._json("GET", "/auth/organizations"))

    def create_organization(self, name: str) -> JsonObject:
        """Create a supervised utility; requires organizations:create and capacity.

        Restricted-subset keys cannot create organizations. A successful create
        adds a live grant and is visible to keys following all organization access.
        """
        return self._object(
            self._json("POST", "/auth/organizations", json={"name": name})
        )

    def list_organization_members(self, organization_id: str) -> list[JsonObject]:
        org_id = UUID(str(organization_id))
        return self._objects(self._json("GET", f"/auth/organizations/{org_id}/members"))

    def invite_organization_member(
        self,
        organization_id: str,
        *,
        email: str | None = None,
        role: Literal["member", "admin"] = "member",
        expires_in_days: int = 7,
    ) -> JsonObject:
        """Invite a member or admin within Kanopy's per-organization user limit."""
        org_id = UUID(str(organization_id))
        payload = {
            "email_hint": email,
            "expires_in_days": expires_in_days,
            "target_member_role": role,
            "max_uses": 1,
        }
        return self._object(
            self._json("POST", f"/auth/organizations/{org_id}/invites", json=payload)
        )

    def update_organization_member(
        self, organization_id: str, user_id: str, *, role: str
    ) -> JsonObject:
        """Update a role within the organization, preserving its last administrator."""
        org_id, member_id = UUID(str(organization_id)), UUID(str(user_id))
        return self._object(
            self._json(
                "PATCH",
                f"/auth/organizations/{org_id}/members/{member_id}",
                json={"role": role},
            )
        )

    def remove_organization_member(self, organization_id: str, user_id: str) -> None:
        org_id, member_id = UUID(str(organization_id)), UUID(str(user_id))
        self._request("DELETE", f"/auth/organizations/{org_id}/members/{member_id}")

    # Projects

    def list_projects(
        self, *, skip: int = 0, limit: int = 50, cursor: str | None = None
    ) -> Page[JsonObject]:
        response = self._request(
            "GET",
            "/projects",
            params=self._pagination_params(skip=skip, limit=limit, cursor=cursor),
        )
        return self._page(response)

    def iter_projects(self, *, limit: int = 100) -> Iterator[JsonObject]:
        """Yield every accessible project using stable cursor pagination."""
        cursor = ""
        seen_cursors: set[str] = set()
        while True:
            page = self.list_projects(cursor=cursor, limit=limit)
            yield from page.items
            if not page.next_cursor:
                return
            if page.next_cursor in seen_cursors:
                raise RuntimeError("Kanopy API returned a repeated project cursor")
            seen_cursors.add(page.next_cursor)
            cursor = page.next_cursor

    def create_project(
        self, *, name: str, description: str | None = None
    ) -> JsonObject:
        payload: JsonObject = {"name": name}
        if description is not None:
            payload["description"] = description
        return self._object(self._json("POST", "/projects", json=payload))

    def get_project(self, project_id: str) -> JsonObject:
        return self._object(self._json("GET", f"/projects/{project_id}"))

    def update_project(self, project_id: str, **changes: Any) -> JsonObject:
        return self._object(
            self._json("PATCH", f"/projects/{project_id}", json=changes)
        )

    def delete_project(self, project_id: str) -> None:
        self._json("DELETE", f"/projects/{project_id}")

    def archive_project(self, project_id: str) -> JsonObject:
        return self._object(self._json("POST", f"/projects/{project_id}/archive"))

    def unarchive_project(self, project_id: str) -> JsonObject:
        return self._object(self._json("POST", f"/projects/{project_id}/unarchive"))

    # Feedback

    def get_feedback_taxonomy(self) -> JsonObject:
        """Return the supported feedback categories and problem types."""
        return self._object(self._json("GET", "/feedback/taxonomy"))

    def submit_project_feedback(
        self,
        project_id: str,
        *,
        request_id: str | UUID,
        category: str,
        problem_type: str,
        note: str,
        asset_type: str | None = None,
        asset_id: str | None = None,
        job_id: str | None = None,
        observation_id: str | None = None,
        instance_id: int | None = None,
        chunk_index: int | None = None,
        source: str = "api",
        expected_value: str | None = None,
    ) -> JsonObject:
        """Submit feedback; reuse the same request_id UUID when retrying.

        POST is not automatically retried. Keep the request ID and payload
        together so an application retry cannot create a duplicate report.
        """
        payload = {
            "request_id": str(UUID(str(request_id))),
            "category": category,
            "problem_type": problem_type,
            "note": note,
            "source": source,
            "asset_type": asset_type,
            "asset_id": asset_id,
            "job_id": job_id,
            "observation_id": observation_id,
            "instance_id": instance_id,
            "chunk_index": chunk_index,
            "expected_value": expected_value,
        }
        return self._object(
            self._json(
                "POST",
                f"/projects/{project_id}/feedback",
                json={
                    key: value for key, value in payload.items() if value is not None
                },
            )
        )

    def list_project_feedback(
        self,
        project_id: str,
        *,
        asset_id: str | None = None,
        job_id: str | None = None,
        status: str | None = None,
        category: str | None = None,
        limit: int = 50,
        cursor: str | None = None,
    ) -> Page[JsonObject]:
        """List your own project feedback, using the body's next_cursor."""
        params = {
            "asset_id": asset_id,
            "job_id": job_id,
            "status": status,
            "category": category,
            "limit": limit,
            "cursor": cursor,
        }
        payload = self._object(
            self._json(
                "GET",
                f"/projects/{project_id}/feedback",
                params={
                    key: value for key, value in params.items() if value is not None
                },
            )
        )
        next_cursor = payload.get("next_cursor")
        if next_cursor is not None and not isinstance(next_cursor, str):
            raise TypeError("Kanopy API returned an invalid feedback cursor")
        return Page(items=self._objects(payload.get("items")), next_cursor=next_cursor)

    def get_project_feedback(self, project_id: str, feedback_id: str) -> JsonObject:
        """Retrieve one of your feedback reports in an accessible project."""
        return self._object(
            self._json("GET", f"/projects/{project_id}/feedback/{feedback_id}")
        )

    # Jobs

    def list_jobs(
        self,
        *,
        skip: int = 0,
        limit: int = 50,
        cursor: str | None = None,
        project_id: str | None = None,
        skip_count: bool = False,
    ) -> Page[JsonObject]:
        params = self._pagination_params(skip=skip, limit=limit, cursor=cursor)
        if project_id is not None:
            params["project_id"] = project_id
        if skip_count:
            params["skip_count"] = True
        return self._page(self._request("GET", "/jobs", params=params))

    def iter_jobs(
        self, *, limit: int = 100, project_id: str | None = None
    ) -> Iterator[JsonObject]:
        """Yield every accessible job using stable cursor pagination."""
        cursor = ""
        seen_cursors: set[str] = set()
        while True:
            page = self.list_jobs(
                cursor=cursor,
                limit=limit,
                project_id=project_id,
                skip_count=bool(cursor),
            )
            yield from page.items
            if not page.next_cursor:
                return
            if page.next_cursor in seen_cursors:
                raise RuntimeError("Kanopy API returned a repeated job cursor")
            seen_cursors.add(page.next_cursor)
            cursor = page.next_cursor

    def list_project_jobs(
        self, project_id: str, *, skip: int = 0, limit: int = 50
    ) -> Page[JsonObject]:
        params = {"skip": skip, "limit": limit}
        return self._page(
            self._request("GET", f"/projects/{project_id}/jobs", params=params)
        )

    def create_job(
        self,
        *,
        title: str,
        project_id: str | None = None,
        upload_request_id: str | None = None,
        **options: Any,
    ) -> JsonObject:
        payload: JsonObject = {"title": title, **options}
        if project_id is not None:
            payload["project_uuid"] = project_id
        if upload_request_id is not None:
            payload["upload_request_id"] = upload_request_id
        return self._object(self._json("POST", "/jobs", json=payload))

    def get_job(self, job_id: str) -> JsonObject:
        return self._object(self._json("GET", f"/jobs/{job_id}"))

    def update_job(self, job_id: str, **changes: Any) -> JsonObject:
        return self._object(self._json("PATCH", f"/jobs/{job_id}", json=changes))

    def delete_job(self, job_id: str) -> None:
        self._json("DELETE", f"/jobs/{job_id}")

    def cancel_job(self, job_id: str) -> JsonObject:
        return self._object(self._json("POST", f"/jobs/{job_id}/cancel"))

    def upload_heartbeat(self, job_ids: Sequence[str]) -> JsonObject:
        """Renew the hold on jobs that are reserved but not yet uploading.

        A job created ahead of its upload is held for 30 minutes; if no video
        data has arrived by then it is treated as abandoned and deleted. A
        script that reserves jobs for a batch up front and uploads them one at
        a time will outlive that hold, and the jobs still waiting are deleted
        mid-run. Call this every few minutes with the ids still waiting.

        Jobs whose upload has already begun need no heartbeat. The returned
        ``missing`` ids no longer exist and cannot be revived — re-create the
        job to retry that video.
        """
        return self._object(
            self._json(
                "POST",
                "/jobs/upload-heartbeat",
                json={"job_ids": [str(job_id) for job_id in job_ids]},
            )
        )

    def wait_for_job(
        self,
        job_id: str,
        *,
        timeout: float = 3600,
        poll_interval: float = 5,
        terminal_statuses: Iterable[str] = ("completed", "failed", "canceled"),
    ) -> JsonObject:
        terminal = {status.lower() for status in terminal_statuses}
        deadline = time.monotonic() + timeout
        while True:
            job = self.get_job(job_id)
            if str(job.get("status", "")).lower() in terminal:
                return job
            if time.monotonic() >= deadline:
                raise TimeoutError(f"Timed out waiting for Kanopy job {job_id}")
            time.sleep(min(poll_interval, max(0.0, deadline - time.monotonic())))

    # Upload

    def upload(
        self,
        video: str | PathLike[str] | BinaryIO,
        *,
        metadata: str | PathLike[str] | BinaryIO | None = None,
        metadata_files: Sequence[str | PathLike[str] | BinaryIO] = (),
        gps_track: str | PathLike[str] | BinaryIO | None = None,
        capture_device: str | None = None,
        project_id: str | None = None,
        title: str | None = None,
        job_id: str | None = None,
        upload_request_id: str | None = None,
        **fields: Any,
    ) -> JsonObject:
        self._validate_upload_sidecars(
            capture_device=capture_device,
            metadata=metadata,
            metadata_files=metadata_files,
        )
        data: dict[str, str] = {
            key: str(value).lower() if isinstance(value, bool) else str(value)
            for key, value in fields.items()
            if value is not None
        }
        if upload_request_id is not None and job_id is None:
            if title is None:
                raise ValueError(
                    "title is required when upload_request_id creates an idempotent job"
                )
            created = self.create_job(
                title=title,
                project_id=project_id,
                upload_request_id=upload_request_id,
            )
            job_id = str(created["id"])

        if job_id is not None:
            data["job_id"] = job_id
        if project_id is not None:
            data["project_uuid"] = project_id
        if title is not None:
            data["title"] = title
        if capture_device is not None:
            data["capture_device"] = capture_device

        with ExitStack() as stack:
            video_name, video_file = self._open_upload(video, stack)
            files: list[tuple[str, tuple[str, BinaryIO, str]]] = [
                ("video", (video_name, video_file, "video/mp4"))
            ]
            if metadata is not None:
                metadata_name, metadata_file = self._open_upload(metadata, stack)
                files.append(
                    (
                        "metadata",
                        (metadata_name, metadata_file, "application/octet-stream"),
                    )
                )
            for item in metadata_files:
                name, file_obj = self._open_upload(item, stack)
                files.append(
                    ("metadata_files", (name, file_obj, "application/octet-stream"))
                )
            if gps_track is not None:
                name, file_obj = self._open_upload(gps_track, stack)
                files.append(("gps_track_file", (name, file_obj, "application/json")))
            return self._object(self._json("POST", "/upload", data=data, files=files))

    def init_presigned_multipart_upload(self, **job_options: Any) -> JsonObject:
        """Create or resume a Kanopy multipart upload session."""
        return self._object(
            self._json("POST", "/upload/init-presigned-multipart", json=job_options)
        )

    def presign_multipart_part(
        self,
        *,
        job_id: str,
        s3_key: str,
        upload_id: str,
        part_number: int,
    ) -> JsonObject:
        return self._object(
            self._json(
                "POST",
                "/upload/presign-part",
                json={
                    "job_id": job_id,
                    "s3_key": s3_key,
                    "upload_id": upload_id,
                    "part_number": part_number,
                },
            )
        )

    def complete_presigned_multipart_upload(
        self,
        *,
        job_id: str,
        s3_key: str,
        upload_id: str,
        parts: Sequence[Mapping[str, Any]],
        metadata: str | PathLike[str] | BinaryIO | None = None,
        metadata_files: Sequence[str | PathLike[str] | BinaryIO] = (),
        gps_track: str | PathLike[str] | BinaryIO | None = None,
        original_filename: str | None = None,
        completion_fields: Mapping[str, Any] | None = None,
    ) -> JsonObject:
        """Finalize uploaded S3 parts and automatically queue processing."""
        data: dict[str, str] = {
            "job_id": job_id,
            "s3_key": s3_key,
            "upload_id": upload_id,
            "parts_json": json.dumps(list(parts)),
        }
        for key, value in (completion_fields or {}).items():
            if value is None:
                continue
            if isinstance(value, (dict, list)):
                data[key] = json.dumps(value)
            elif isinstance(value, bool):
                data[key] = str(value).lower()
            else:
                data[key] = str(value)
        if original_filename is not None:
            data["original_filename"] = original_filename

        with ExitStack() as stack:
            # This endpoint declares File parameters, so force multipart even
            # when no sidecars are present. httpx otherwise sends urlencoded
            # form data, which does not match the published request contract.
            files: list[tuple[str, Any]] = [
                (key, (None, value)) for key, value in data.items()
            ]
            if metadata is not None:
                name, file_obj = self._open_upload(metadata, stack)
                files.append(("metadata", (name, file_obj, "application/octet-stream")))
            for item in metadata_files:
                name, file_obj = self._open_upload(item, stack)
                files.append(
                    ("metadata_files", (name, file_obj, "application/octet-stream"))
                )
            if gps_track is not None:
                name, file_obj = self._open_upload(gps_track, stack)
                files.append(("gps_track_file", (name, file_obj, "application/json")))
            return self._object(
                self._json(
                    "POST",
                    "/upload/complete-presigned-multipart",
                    files=files,
                )
            )

    def abort_presigned_multipart_upload(
        self, *, job_id: str, s3_key: str, upload_id: str
    ) -> None:
        self._json(
            "POST",
            "/upload/abort-presigned-multipart",
            json={"job_id": job_id, "s3_key": s3_key, "upload_id": upload_id},
        )

    def upload_multipart(
        self,
        video: str | PathLike[str],
        *,
        metadata: str | PathLike[str] | BinaryIO | None = None,
        metadata_files: Sequence[str | PathLike[str] | BinaryIO] = (),
        gps_track: str | PathLike[str] | BinaryIO | None = None,
        capture_device: str | None = None,
        server_side_upload_prep: bool | None = None,
        project_id: str | None = None,
        title: str | None = None,
        upload_request_id: str | None = None,
        content_type: str = "video/mp4",
        part_size: int = DEFAULT_MULTIPART_PART_SIZE,
        max_workers: int = 4,
        part_retries: int = 3,
        progress: ProgressCallback | None = None,
        completion_fields: Mapping[str, Any] | None = None,
        **job_options: Any,
    ) -> JsonObject:
        """Upload a large video directly to storage and queue reconstruction.

        ``job_options`` maps to the remaining public multipart-init fields,
        including circuit, voltage, and clearance settings. Declared drone
        uploads require a CSV, TXT or GPX flight log. Untrimmed drone and action-camera
        uploads request background server preparation by default; pass
        ``server_side_upload_prep=False`` to retain synchronous finalization.
        """
        self._validate_upload_sidecars(
            capture_device=capture_device,
            metadata=metadata,
            metadata_files=metadata_files,
        )
        if server_side_upload_prep is True and capture_device not in {
            "drone",
            "action_cam",
        }:
            raise ValueError(
                "server_side_upload_prep is supported for declared drone and "
                "action_cam uploads"
            )
        path = Path(video)
        total_size = path.stat().st_size
        if total_size <= 0:
            raise ValueError("video must not be empty")
        if total_size > MAX_MULTIPART_OBJECT_SIZE:
            raise ValueError("video exceeds the 5 TiB multipart object limit")
        if part_size < MIN_MULTIPART_PART_SIZE:
            raise ValueError(
                f"part_size must be at least {MIN_MULTIPART_PART_SIZE} bytes (5 MiB)"
            )
        if part_size > MAX_MULTIPART_PART_SIZE:
            raise ValueError("part_size must not exceed 5 GiB")
        if part_size > MAX_BUFFERED_PART_SIZE:
            raise ValueError(
                "part_size must not exceed 256 MiB in the buffered uploader"
            )
        if max_workers < 1 or max_workers > 32:
            raise ValueError("max_workers must be in the range 1..32")
        if part_retries < 1:
            raise ValueError("part_retries must be at least 1")

        required_part_size = math.ceil(total_size / MAX_MULTIPART_PARTS)
        effective_part_size = max(part_size, required_part_size)
        if effective_part_size > MAX_BUFFERED_PART_SIZE:
            raise ValueError(
                "video requires multipart parts larger than the SDK's 256 MiB memory bound"
            )
        part_count = math.ceil(total_size / effective_part_size)

        init_options = dict(job_options)
        init_options["title"] = title or path.stem
        init_options["content_type"] = content_type
        init_options["content_length"] = total_size
        if project_id is not None:
            init_options["project_uuid"] = project_id
        if upload_request_id is not None:
            init_options["upload_request_id"] = upload_request_id
        if capture_device is not None:
            init_options["capture_device"] = capture_device
        initialized = self.init_presigned_multipart_upload(**init_options)
        job_id = str(initialized["job_id"])
        s3_key = str(initialized["s3_key"])
        upload_id = str(initialized["upload_id"])

        uploaded: list[dict[str, Any]] = []
        transferred = 0
        bounded_workers = min(
            max_workers,
            part_count,
            max(1, MAX_MULTIPART_BUFFER_MEMORY // effective_part_size),
        )
        try:
            with ThreadPoolExecutor(max_workers=bounded_workers) as executor:
                futures = {
                    executor.submit(
                        self._upload_part,
                        path,
                        offset=(part_number - 1) * effective_part_size,
                        size=min(
                            effective_part_size,
                            total_size - (part_number - 1) * effective_part_size,
                        ),
                        job_id=job_id,
                        s3_key=s3_key,
                        upload_id=upload_id,
                        part_number=part_number,
                        attempts=part_retries,
                    ): part_number
                    for part_number in range(1, part_count + 1)
                }
                for future in as_completed(futures):
                    part, byte_count = future.result()
                    uploaded.append(part)
                    transferred += byte_count
                    if progress is not None:
                        progress(transferred, total_size)
        except Exception:
            try:
                self.abort_presigned_multipart_upload(
                    job_id=job_id, s3_key=s3_key, upload_id=upload_id
                )
            # Cleanup is best-effort and must never mask the original part failure,
            # including failures raised by a custom HTTP transport.
            except Exception as abort_error:  # noqa: BLE001
                warnings.warn(
                    f"Multipart upload cleanup failed: {type(abort_error).__name__}",
                    RuntimeWarning,
                    stacklevel=2,
                )
            raise

        uploaded.sort(key=lambda part: int(part["PartNumber"]))
        effective_completion_fields = dict(completion_fields or {})
        use_server_prep = server_side_upload_prep
        if use_server_prep is None:
            use_server_prep = capture_device in {"drone", "action_cam"}
        if use_server_prep:
            raw_config = effective_completion_fields.get("transcode_config")
            if isinstance(raw_config, str):
                try:
                    parsed_config = json.loads(raw_config)
                except json.JSONDecodeError:
                    parsed_config = {}
            elif isinstance(raw_config, Mapping):
                parsed_config = dict(raw_config)
            else:
                parsed_config = {}
            parsed_config.update(
                {
                    "clientTranscodeSkipped": True,
                    "serverSideUploadPrepRequested": True,
                    "sourceVideoPreserved": True,
                }
            )
            effective_completion_fields["transcode_config"] = parsed_config

        return self.complete_presigned_multipart_upload(
            job_id=job_id,
            s3_key=s3_key,
            upload_id=upload_id,
            parts=uploaded,
            metadata=metadata,
            metadata_files=metadata_files,
            gps_track=gps_track,
            original_filename=path.name,
            completion_fields=effective_completion_fields,
        )

    def upload_large(self, video: str | PathLike[str], **kwargs: Any) -> JsonObject:
        """Friendly alias for :meth:`upload_multipart`."""
        return self.upload_multipart(video, **kwargs)

    def _upload_part(
        self,
        path: Path,
        *,
        offset: int,
        size: int,
        job_id: str,
        s3_key: str,
        upload_id: str,
        part_number: int,
        attempts: int,
    ) -> tuple[dict[str, Any], int]:
        with path.open("rb") as source:
            source.seek(offset)
            content = source.read(size)
        if len(content) != size:
            raise KanopyUploadError(
                f"Unable to read multipart upload part {part_number}",
                part_number=part_number,
            )

        last_status: int | None = None
        last_message = "upload failed"
        for attempt in range(1, attempts + 1):
            signed = self.presign_multipart_part(
                job_id=job_id,
                s3_key=s3_key,
                upload_id=upload_id,
                part_number=part_number,
            )
            try:
                response = self._upload_client.put(str(signed["url"]), content=content)
                last_status = response.status_code
                etag = response.headers.get("ETag")
                if response.is_success and etag:
                    return {"PartNumber": part_number, "ETag": etag}, size
                last_message = (
                    f"storage returned HTTP {response.status_code}"
                    if not response.is_success
                    else "storage response did not include an ETag"
                )
            except httpx.HTTPError as exc:
                last_message = str(exc)
            if attempt < attempts:
                time.sleep(0.5 * (2 ** (attempt - 1)))

        raise KanopyUploadError(
            f"Multipart part {part_number} failed after {attempts} attempt(s): {last_message}",
            part_number=part_number,
            status_code=last_status,
        )

    @staticmethod
    def _open_upload(
        value: str | PathLike[str] | BinaryIO, stack: ExitStack
    ) -> tuple[str, BinaryIO]:
        if isinstance(value, (str, PathLike)):
            path = Path(value)
            return path.name, stack.enter_context(path.open("rb"))
        name = Path(str(getattr(value, "name", "upload.bin"))).name
        if hasattr(value, "seek"):
            value.seek(0)
        return name, value

    @staticmethod
    def _upload_name(value: str | PathLike[str] | BinaryIO) -> str:
        if isinstance(value, (str, PathLike)):
            return Path(value).name
        return Path(str(getattr(value, "name", "upload.bin"))).name

    @classmethod
    def _validate_upload_sidecars(
        cls,
        *,
        capture_device: str | None,
        metadata: str | PathLike[str] | BinaryIO | None,
        metadata_files: Sequence[str | PathLike[str] | BinaryIO],
    ) -> None:
        if capture_device is not None and capture_device not in VALID_CAPTURE_DEVICES:
            allowed = ", ".join(sorted(VALID_CAPTURE_DEVICES))
            raise ValueError(f"capture_device must be one of: {allowed}")

        sidecars = ([metadata] if metadata is not None else []) + list(metadata_files)
        if capture_device == "drone" and not sidecars:
            raise ValueError("drone uploads require a .csv, .txt or .gpx flight log")
        if capture_device == "drone":
            unsupported = [
                cls._upload_name(item)
                for item in sidecars
                if Path(cls._upload_name(item)).suffix.lower()
                not in FLIGHT_LOG_SUFFIXES
            ]
            if unsupported:
                raise ValueError(
                    "drone flight logs must use .csv, .txt or .gpx; unsupported: "
                    + ", ".join(unsupported)
                )

    # Inventory

    def _inventory(self, kind: str, project_id: str, **filters: Any) -> JsonObject:
        params = {key: value for key, value in filters.items() if value is not None}
        return self._object(
            self._json("GET", f"/projects/{project_id}/{kind}", params=params)
        )

    def list_project_trees(self, project_id: str, **filters: Any) -> JsonObject:
        return self._inventory("trees", project_id, **filters)

    def get_project_tree(
        self,
        project_id: str,
        tree_id: str,
        *,
        include_observations: bool = False,
        include_frames: bool = False,
        include_all_frames: bool = False,
        include_veg_analyses: bool = False,
        include_camera_poses: bool = False,
    ) -> JsonObject:
        return self._object(
            self._json(
                "GET",
                f"/projects/{project_id}/trees/{tree_id}",
                params={
                    "include_observations": include_observations,
                    "include_frames": include_frames,
                    "include_all_frames": include_all_frames,
                    "include_veg_analyses": include_veg_analyses,
                    "include_camera_poses": include_camera_poses,
                },
            )
        )

    def list_project_poles(self, project_id: str, **filters: Any) -> JsonObject:
        return self._inventory("poles", project_id, **filters)

    def list_project_spans(self, project_id: str, **filters: Any) -> JsonObject:
        return self._inventory("spans", project_id, **filters)

    def iter_project_trees(
        self,
        project_id: str,
        *,
        job_id: str | UUID | None = None,
        limit: int = INVENTORY_PAGE_LIMITS["trees"],
        **filters: Any,
    ) -> Iterator[JsonObject]:
        """Yield every tree record of a project, or of one job with ``job_id``.

        ``filters`` are the collection's other query parameters, for example
        ``include_frames=True``. Pages are read by cursor in a fixed order, so
        ``sort`` is not accepted. A page the API refuses as too large (HTTP
        413) is asked for again from the same position with half the
        ``limit``, and a page that changed while it was read (HTTP 409
        ``bulk_inventory_page_changed``) is read again; the scan never goes
        back to the first page.
        """
        return self._iter_inventory("trees", project_id, job_id, limit, filters)

    def iter_project_poles(
        self,
        project_id: str,
        *,
        job_id: str | UUID | None = None,
        limit: int = INVENTORY_PAGE_LIMITS["poles"],
        **filters: Any,
    ) -> Iterator[JsonObject]:
        """Yield every pole record; see :meth:`iter_project_trees`."""
        return self._iter_inventory("poles", project_id, job_id, limit, filters)

    def iter_project_spans(
        self,
        project_id: str,
        *,
        job_id: str | UUID | None = None,
        limit: int = INVENTORY_PAGE_LIMITS["spans"],
        **filters: Any,
    ) -> Iterator[JsonObject]:
        """Yield every span record; see :meth:`iter_project_trees`.

        Spans are read by position (``skip``) because the span collection does
        not answer with a cursor while a job's span summaries are still being
        prepared. ``sort`` and ``sort_dir`` are accepted.
        """
        return self._iter_inventory("spans", project_id, job_id, limit, filters)

    def _iter_inventory(
        self,
        kind: str,
        project_id: str,
        job_id: str | UUID | None,
        limit: int,
        filters: Mapping[str, Any],
    ) -> Iterator[JsonObject]:
        # Checked here, not in the generator, so a bad call fails where it is
        # made and not at the first next().
        maximum = INVENTORY_PAGE_LIMITS[kind]
        if isinstance(limit, bool) or not isinstance(limit, int):
            raise TypeError("limit must be an integer")
        if not 1 <= limit <= maximum:
            raise ValueError(f"limit must be in the range 1..{maximum} for {kind}")
        by_cursor = kind != "spans"
        owned = {"skip", "cursor", "skip_count", "count_only"}
        if by_cursor:
            owned |= {"sort", "sort_dir"}
        refused = sorted(owned.intersection(filters))
        if refused:
            raise ValueError(
                f"iter_project_{kind} controls paging itself; remove "
                f"{', '.join(refused)} or call list_project_{kind}"
            )
        params = {key: value for key, value in filters.items() if value is not None}
        if job_id is not None:
            params["job_id"] = str(job_id)
        return self._inventory_records(
            kind, project_id, params, limit=limit, by_cursor=by_cursor
        )

    def _inventory_records(
        self,
        kind: str,
        project_id: str,
        params: JsonObject,
        *,
        limit: int,
        by_cursor: bool,
    ) -> Iterator[JsonObject]:
        cursor = ""
        seen_cursors: set[str] = set()
        skip = 0
        changed = 0
        while True:
            page: JsonObject = {**params, "limit": limit}
            if by_cursor:
                page["cursor"] = cursor
            else:
                page["skip"] = skip
                if skip:
                    # The count is only needed once.
                    page["skip_count"] = True
            try:
                response = self._request(
                    "GET", f"/projects/{project_id}/{kind}", params=page
                )
            except KanopyError as error:
                if error.status_code == 413 and limit > 1:
                    # Too much data for one page: same position, smaller page.
                    limit //= 2
                    continue
                if (
                    error.status_code == 409
                    and error.code == "bulk_inventory_page_changed"
                    and changed < MAX_PAGE_CHANGED_RETRIES
                ):
                    # The data changed during the read: same page again.
                    time.sleep(
                        self._retry_after_seconds(error.response, changed)
                        if error.response is not None
                        else self._backoff_seconds(changed)
                    )
                    changed += 1
                    continue
                raise
            changed = 0
            rows = self._object(response.json()).get(kind)
            if not isinstance(rows, list) or not all(
                isinstance(row, dict) for row in rows
            ):
                raise TypeError(f"Kanopy API returned {kind} with an unexpected shape")
            yield from rows
            if by_cursor:
                next_cursor = response.headers.get("X-Next-Cursor")
                if not next_cursor:
                    return
                if next_cursor in seen_cursors:
                    raise RuntimeError(f"Kanopy API returned a repeated {kind} cursor")
                seen_cursors.add(next_cursor)
                cursor = next_cursor
            else:
                if len(rows) < limit:
                    return
                skip += len(rows)

    def get_project_object_counts(
        self, project_id: str, *, job_ids: Sequence[str] = ()
    ) -> JsonObject:
        params = [("job_ids", job_id) for job_id in job_ids]
        return self._object(
            self._json("GET", f"/projects/{project_id}/object-counts", params=params)
        )

    # Exports and downloads

    def create_project_export(
        self,
        project_id: str,
        *,
        format: str | None = None,
        fields: str | Iterable[str] | None = None,
    ) -> JsonObject:
        """Start, or reuse, a background export of a whole project.

        Without ``format`` the export is the file package (per-job folders).
        ``format="inventory-json"`` builds a ZIP holding ``manifest.json`` and
        ``trees.jsonl``, ``poles.jsonl`` and ``spans.jsonl``: one record per
        line, in the shape the inventory reads return. For that format
        ``fields`` selects optional detail: any of ``observations``,
        ``observation_frames``, ``frames``, ``all_frames``, ``veg_analyses``
        and ``camera_poses`` (a comma-separated string or a list), or
        ``"compact"`` for none. Leaving it out includes all of them.

        This request is not retried, and each API key can make a limited
        number of export requests per hour. Poll the returned export with
        :meth:`wait_for_project_export` rather than sending it again.
        """
        params: JsonObject = {}
        if format is not None:
            params["format"] = format
        if fields is not None:
            if format != INVENTORY_EXPORT_FORMAT:
                raise ValueError(
                    f'fields applies only to format="{INVENTORY_EXPORT_FORMAT}"'
                )
            selected = fields if isinstance(fields, str) else ",".join(fields)
            if not selected.strip():
                raise ValueError('fields must name a field group or be "compact"')
            params["fields"] = selected
        return self._object(
            self._json("POST", f"/projects/{project_id}/exports", params=params or None)
        )

    def get_project_export(self, project_id: str, export_id: str) -> JsonObject:
        return self._object(
            self._json("GET", f"/projects/{project_id}/exports/{export_id}")
        )

    def wait_for_project_export(
        self,
        project_id: str,
        export_id: str,
        *,
        timeout: float = 1800.0,
        poll_interval: float | None = None,
    ) -> JsonObject:
        """Poll an asynchronous project export until it completes or fails.

        Without ``poll_interval`` an inventory export is polled every 10
        seconds and a file package every 2 seconds.
        """
        deadline = time.monotonic() + timeout
        while True:
            export = self.get_project_export(project_id, export_id)
            status = str(export.get("status", "")).lower()
            if status == "completed":
                return export
            if status == "failed":
                detail = export.get("error") or "Project export failed"
                raise KanopyError(str(detail), status_code=409, code="export_failed")
            if time.monotonic() >= deadline:
                raise TimeoutError(
                    f"Project export {export_id} did not complete within {timeout:g}s"
                )
            if poll_interval is not None:
                time.sleep(poll_interval)
            elif export.get("format") == INVENTORY_EXPORT_FORMAT:
                time.sleep(INVENTORY_EXPORT_POLL_SECONDS)
            else:
                time.sleep(DEFAULT_EXPORT_POLL_SECONDS)

    def download_project_export(
        self,
        project_id: str,
        destination: str | PathLike[str],
        *,
        timeout: float = 1800.0,
        poll_interval: float | None = None,
        format: str | None = None,
        fields: str | Iterable[str] | None = None,
    ) -> Path:
        """Build, wait for, and download a whole-project export.

        ``format`` and ``fields`` are passed to :meth:`create_project_export`.
        The finished file is fetched from its signed storage link without the
        API key.
        """
        if poll_interval is None and format == INVENTORY_EXPORT_FORMAT:
            poll_interval = INVENTORY_EXPORT_POLL_SECONDS
        created = self.create_project_export(project_id, format=format, fields=fields)
        export_id = str(created["id"])
        export = (
            created
            if str(created.get("status", "")).lower() == "completed"
            else self.wait_for_project_export(
                project_id,
                export_id,
                timeout=timeout,
                poll_interval=poll_interval,
            )
        )
        download_url = export.get("download_url")
        if not download_url:
            raise KanopyError(
                f"Completed project export {export_id} did not include a download URL",
                status_code=502,
                code="missing_download_url",
            )
        return self._download_url(str(download_url), destination)

    def list_job_outputs(self, job_id: str) -> list[JsonObject]:
        """List everything a job produced.

        Each entry carries a stable ``id`` for :meth:`download_job_output`, a
        ``kind``, a ``format`` and a ``version`` token that only changes when
        the bytes change. A job that has produced nothing yet returns an empty
        list rather than raising.
        """
        payload = self._object(self._json("GET", f"/jobs/{job_id}/outputs"))
        outputs = payload.get("outputs")
        return list(outputs) if isinstance(outputs, list) else []

    def download_job_output(
        self, job_id: str, output_id: str, destination: str | PathLike[str]
    ) -> Path:
        """Download one output listed by :meth:`list_job_outputs`."""
        return self._download(f"/jobs/{job_id}/outputs/{output_id}", destination)

    def download_job_table(
        self, job_id: str, table: str, destination: str | PathLike[str]
    ) -> Path:
        return self._download(f"/jobs/{job_id}/tables/{table}", destination)

    def download_project_table(
        self,
        project_id: str,
        table: str,
        destination: str | PathLike[str],
        *,
        format: str = "csv",
        job_id: str | None = None,
    ) -> Path:
        """Download project analytics in the formats offered by the platform UI.

        Trees support CSV, JSON, KML, and GeoJSON. Poles and spans support CSV
        and JSON. Pass ``job_id`` to limit the project-level inventory to one job.
        """
        normalized_table = table.strip().lower()
        normalized_format = format.strip().lower()
        allowed = {
            "trees": {"csv", "json", "kml", "geojson"},
            "poles": {"csv", "json"},
            "spans": {"csv", "json"},
        }
        if normalized_table not in allowed:
            raise ValueError("table must be one of: trees, poles, spans")
        if normalized_format not in allowed[normalized_table]:
            choices = ", ".join(sorted(allowed[normalized_table]))
            raise ValueError(f"{normalized_table} format must be one of: {choices}")

        rows = self._all_inventory_items(normalized_table, project_id, job_id=job_id)
        if normalized_format == "csv":
            content = self._inventory_csv(rows)
        elif normalized_format == "json":
            content = json.dumps(
                {"project_id": project_id, normalized_table: rows},
                indent=2,
                default=str,
            ).encode("utf-8")
        elif normalized_format == "geojson":
            content = self._trees_geojson(project_id, rows)
        else:
            content = self._trees_kml(project_id, rows)

        target = Path(destination)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
        return target

    def download_tree_report(
        self,
        project_id: str,
        tree_id: str,
        destination: str | PathLike[str],
    ) -> Path:
        """Generate a portable tree-analysis PDF from customer-safe API data."""
        tree = self.get_project_tree(
            project_id,
            tree_id,
            include_observations=True,
            include_frames=True,
            include_all_frames=True,
            include_veg_analyses=True,
        )
        return self._analysis_pdf("Tree", tree, destination)

    def download_pole_report(
        self,
        project_id: str,
        pole_id: str,
        destination: str | PathLike[str],
    ) -> Path:
        """Generate a portable pole-analysis PDF from customer-safe API data."""
        payload = self._inventory(
            "poles",
            project_id,
            pole_id=pole_id,
            limit=1,
            include_observations=True,
            include_frames=True,
            include_all_frames=True,
        )
        poles = payload.get("poles")
        if not isinstance(poles, list) or not poles:
            raise KanopyError("Pole not found", status_code=404, code="not_found")
        pole = self._object(poles[0])
        return self._analysis_pdf("Pole", pole, destination)

    def get_job_asset(self, image_path: str) -> bytes:
        """Return one job file, such as an evidence frame, as bytes.

        ``image_path`` is the ``imagePath`` value of a tree or pole frame (read
        with ``include_frames=True``). The API key is sent only to the job
        asset operation on the configured API origin; a redirect to storage is
        followed without it, and so is any other link. A file in cold storage
        raises :class:`KanopyError` with status 409, a missing one 404.
        """
        response = self._job_asset_response(image_path)
        if not response.is_success:
            raise KanopyError(
                f"Asset storage returned HTTP {response.status_code}",
                status_code=response.status_code,
            )
        return response.content

    def download_job_asset(
        self, image_path: str, destination: str | PathLike[str]
    ) -> Path:
        """Save one job file, such as an evidence frame, to ``destination``.

        Takes the same ``image_path`` as :meth:`get_job_asset` and sends the
        API key under the same rule. The file is streamed and replaces
        ``destination`` only once it is complete.
        """
        resolved = self._job_asset_url(image_path)
        if self._is_job_asset_url(resolved):
            return self._download(str(resolved), destination)
        return self._download_url(str(resolved), destination, follow_redirects=True)

    def download_job_folder(
        self,
        job_id: str,
        destination: str | PathLike[str],
        *,
        include: str | None = None,
        point_cloud_epsg: int | None = None,
    ) -> Path:
        params = {"include": include, "point_cloud_epsg": point_cloud_epsg}
        return self._download(f"/jobs/{job_id}/folder-zip", destination, params=params)

    def download_project_folder(
        self, project_id: str, destination: str | PathLike[str]
    ) -> Path:
        return self._download(f"/projects/{project_id}/folder-zip", destination)

    def download_audit_events(
        self,
        destination: str | PathLike[str],
        *,
        action: str | None = None,
        actor_user_id: str | None = None,
        success: bool | None = None,
        staff_only: bool | None = None,
        start: str | None = None,
        end: str | None = None,
    ) -> Path:
        """Download the organization audit log (org admins only) as CSV."""
        return self._download(
            "/audit-events/export",
            destination,
            params={
                "action": action,
                "actor_user_id": actor_user_id,
                "success": success,
                "actor_is_staff": staff_only,
                "from": start,
                "to": end,
            },
        )

    def _download(
        self,
        path: str,
        destination: str | PathLike[str],
        *,
        params: Mapping[str, Any] | None = None,
    ) -> Path:
        filtered_params = (
            {key: value for key, value in params.items() if value is not None}
            if params
            else None
        )
        target = Path(destination)
        with self._client.stream(
            "GET", path.lstrip("/"), params=filtered_params
        ) as response:
            if response.is_redirect:
                # Outputs stored in object storage answer with a short-lived
                # presigned URL. Follow it on the credential-free client so the
                # API key is never sent to the storage host.
                location = response.headers.get("location")
                response.read()
                if not location:
                    raise KanopyError(
                        "Download redirect was missing a Location header",
                        status_code=response.status_code,
                    )
            else:
                if response.is_error:
                    response.read()
                    raise KanopyError.from_response(response)
                return self._write_download_atomically(response, target)
        return self._download_url(location, target)

    def _download_url(
        self,
        url: str,
        destination: str | PathLike[str],
        *,
        follow_redirects: bool = False,
    ) -> Path:
        """Stream an absolute, pre-signed storage URL without API credentials."""
        target = Path(destination)
        with self._upload_client.stream(
            "GET", url, follow_redirects=follow_redirects
        ) as response:
            if not response.is_success:
                response.read()
                raise KanopyError(
                    f"Export storage returned HTTP {response.status_code}",
                    status_code=response.status_code,
                )
            return self._write_download_atomically(response, target)

    @staticmethod
    def _write_download_atomically(response: httpx.Response, target: Path) -> Path:
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_name(f".{target.name}.{uuid4().hex}.part")
        written = 0
        try:
            with temporary.open("wb") as output:
                for chunk in response.iter_bytes():
                    output.write(chunk)
                    written += len(chunk)
                output.flush()
                os.fsync(output.fileno())
            raw_length = response.headers.get("Content-Length")
            if raw_length is not None and int(raw_length) != written:
                raise OSError(
                    f"Incomplete download: expected {raw_length} bytes, received {written}"
                )
            os.replace(temporary, target)
            return target
        except Exception:
            temporary.unlink(missing_ok=True)
            raise

    def _all_inventory_items(
        self, kind: str, project_id: str, *, job_id: str | None
    ) -> list[JsonObject]:
        key = kind
        rows: list[JsonObject] = []
        skip = 0
        limit = 500
        while True:
            params: JsonObject = {"skip": skip, "limit": limit}
            if job_id is not None:
                params["job_id"] = job_id
            payload = self._object(
                self._json("GET", f"/projects/{project_id}/{kind}", params=params)
            )
            page = payload.get(key)
            if not isinstance(page, list) or not all(
                isinstance(item, dict) for item in page
            ):
                raise TypeError(f"Kanopy API returned {kind} with an unexpected shape")
            rows.extend(page)
            total = payload.get("total")
            if len(page) < limit or (isinstance(total, int) and len(rows) >= total):
                return rows
            skip += len(page)

    @staticmethod
    def _inventory_csv(rows: Sequence[JsonObject]) -> bytes:
        if not rows:
            return b""
        columns = list(rows[0])
        for row in rows[1:]:
            columns.extend(key for key in row if key not in columns)
        output = io.StringIO(newline="")
        writer = csv.DictWriter(output, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow(
                {
                    key: (
                        json.dumps(value, separators=(",", ":"), default=str)
                        if isinstance(value, (dict, list))
                        else value
                    )
                    for key, value in row.items()
                }
            )
        return output.getvalue().encode("utf-8")

    @staticmethod
    def _trees_geojson(project_id: str, rows: Sequence[JsonObject]) -> bytes:
        features = []
        for row in rows:
            latitude = row.get("latitude")
            longitude = row.get("longitude")
            if not isinstance(latitude, (int, float)) or not isinstance(
                longitude, (int, float)
            ):
                continue
            properties = {
                key: value
                for key, value in row.items()
                if key not in {"latitude", "longitude"}
            }
            features.append(
                {
                    "type": "Feature",
                    "geometry": {
                        "type": "Point",
                        "coordinates": [longitude, latitude],
                    },
                    "properties": properties,
                }
            )
        return json.dumps(
            {
                "type": "FeatureCollection",
                "name": f"kanopy-trees-{project_id}",
                "features": features,
            },
            indent=2,
            default=str,
        ).encode()

    @staticmethod
    def _trees_kml(project_id: str, rows: Sequence[JsonObject]) -> bytes:
        placemarks: list[str] = []
        for row in rows:
            latitude = row.get("latitude")
            longitude = row.get("longitude")
            if not isinstance(latitude, (int, float)) or not isinstance(
                longitude, (int, float)
            ):
                continue
            tree_id = escape(str(row.get("tree_id") or "Tree"))
            description = escape(
                json.dumps(
                    {
                        "risk_level": row.get("risk_level"),
                        "risk_score": row.get("risk_score"),
                        "minimum_clearance_m": row.get("min_absolute_distance_m"),
                        "encroachment": row.get("encroachment"),
                    },
                    separators=(",", ":"),
                    default=str,
                )
            )
            altitude = row.get("altitude")
            coordinate = f"{longitude},{latitude}"
            if isinstance(altitude, (int, float)):
                coordinate += f",{altitude}"
            placemarks.append(
                "<Placemark>"
                f"<name>{tree_id}</name>"
                f"<description>{description}</description>"
                f"<Point><coordinates>{coordinate}</coordinates></Point>"
                "</Placemark>"
            )
        body = "".join(placemarks)
        return (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<kml xmlns="http://www.opengis.net/kml/2.2"><Document>'
            f"<name>{escape(f'Kanopy trees {project_id}')}</name>{body}"
            "</Document></kml>"
        ).encode()

    def _analysis_pdf(
        self, subject: str, record: JsonObject, destination: str | PathLike[str]
    ) -> Path:
        from reportlab.lib import colors
        from reportlab.lib.pagesizes import letter
        from reportlab.lib.styles import getSampleStyleSheet
        from reportlab.lib.units import inch
        from reportlab.platypus import (
            Image,
            PageBreak,
            Paragraph,
            SimpleDocTemplate,
            Spacer,
            Table,
            TableStyle,
        )

        target = Path(destination)
        target.parent.mkdir(parents=True, exist_ok=True)
        styles = getSampleStyleSheet()
        subject_id = record.get(f"{subject.lower()}_id") or "unknown"
        story: list[Any] = [
            Paragraph(f"Kanopy {escape(subject)} analysis", styles["Title"]),
            Paragraph(
                f"{escape(subject)} ID: {escape(str(subject_id))}",
                styles["Heading2"],
            ),
            Spacer(1, 0.15 * inch),
        ]

        preferred = (
            "risk_level",
            "risk_score",
            "status",
            "worked",
            "latitude",
            "longitude",
            "altitude",
            "height_m",
            "radius_m",
            "min_absolute_distance_m",
            "min_lateral_clearance_m",
            "encroachment",
            "fall_in_risk",
            "pruning_hull_volume_m3",
            "tree_hull_volume_m3",
            "assessment_as_of",
        )
        rows = [["Metric", "Value"]]
        for key in preferred:
            if key in record and record[key] is not None:
                rows.append(
                    [key.replace("_", " ").title(), self._report_value(record[key])]
                )
        table = Table(rows, colWidths=[2.4 * inch, 4.5 * inch], repeatRows=1)
        table.setStyle(
            TableStyle(
                [
                    ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#14532d")),
                    ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                    ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                    (
                        "GRID",
                        (0, 0),
                        (-1, -1),
                        0.25,
                        colors.HexColor("#cbd5e1"),
                    ),
                    ("VALIGN", (0, 0), (-1, -1), "TOP"),
                    (
                        "ROWBACKGROUNDS",
                        (0, 1),
                        (-1, -1),
                        [colors.white, colors.HexColor("#f8fafc")],
                    ),
                    ("LEFTPADDING", (0, 0), (-1, -1), 7),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 7),
                    ("TOPPADDING", (0, 0), (-1, -1), 6),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
                ]
            )
        )
        story.extend([table, Spacer(1, 0.2 * inch)])

        analyses = record.get("veg_analyses") or record.get("ai_analyses") or []
        if analyses:
            analysis_text = escape(
                json.dumps(analyses, indent=2, default=str)[:6000]
            ).replace("\n", "<br/>")
            story.extend(
                [
                    Paragraph("AI analysis", styles["Heading2"]),
                    Paragraph(analysis_text, styles["Code"]),
                    Spacer(1, 0.2 * inch),
                ]
            )

        frames = record.get("all_frames") or record.get("frames") or []
        embedded = 0
        for frame in frames:
            if not isinstance(frame, dict):
                continue
            image_url = frame.get("imagePath") or frame.get("image_url")
            if not image_url:
                continue
            image_bytes = self._fetch_report_asset(str(image_url))
            if image_bytes is None:
                continue
            if embedded == 0:
                story.extend(
                    [PageBreak(), Paragraph("Inspection imagery", styles["Heading2"])]
                )
            story.append(
                Image(
                    io.BytesIO(image_bytes),
                    width=6.8 * inch,
                    height=3.825 * inch,
                    kind="proportional",
                )
            )
            caption = (
                frame.get("frameName") or frame.get("frame_name") or frame.get("jobId")
            )
            if caption:
                story.append(Paragraph(escape(str(caption)), styles["Italic"]))
            story.append(Spacer(1, 0.15 * inch))
            embedded += 1
            if embedded >= 6:
                break

        document = SimpleDocTemplate(
            str(target),
            pagesize=letter,
            title=f"Kanopy {subject} analysis {subject_id}",
            author="Kanopy AI",
            leftMargin=0.6 * inch,
            rightMargin=0.6 * inch,
            topMargin=0.6 * inch,
            bottomMargin=0.6 * inch,
        )
        document.build(story)
        return target

    @staticmethod
    def _report_value(value: Any) -> str:
        if isinstance(value, bool):
            return "Yes" if value else "No"
        if isinstance(value, float):
            return f"{value:.4f}".rstrip("0").rstrip(".")
        return str(value)

    def _fetch_report_asset(self, url: str) -> bytes | None:
        """Fetch report imagery, sending the API key only to the job asset API.

        Frame ``imagePath`` values link to the documented job asset operation
        on the API origin, which authenticates with the API key like any other
        API call. Any other URL a payload contains is fetched on the
        credential-free client: forwarding the customer's credential to
        whatever host or route a payload names would be credential replay.
        Storage redirects from the asset operation are followed without the
        key, as downloads do.
        """
        try:
            response = self._job_asset_response(url)
        except KanopyError as error:
            status_code = error.status_code
        except httpx.HTTPError:
            warnings.warn(
                "Report image could not be fetched; the generated report will omit it.",
                stacklevel=2,
            )
            return None
        else:
            if response.is_success:
                return response.content
            status_code = response.status_code
        warnings.warn(
            f"Report image could not be fetched (HTTP {status_code}); "
            "the generated report will omit it.",
            stacklevel=2,
        )
        return None

    def _job_asset_url(self, url: str) -> httpx.URL:
        # Join relative paths against the API origin. httpx's base-URL merge
        # would instead append "/api/jobs/..." to the "/api/v1/" base path.
        return httpx.URL(str(self._client.base_url)).join(url)

    def _job_asset_response(self, url: str) -> httpx.Response:
        resolved = self._job_asset_url(url)
        if not self._is_job_asset_url(resolved):
            return self._upload_client.get(resolved, follow_redirects=True)
        response = self._request("GET", str(resolved))
        if response.is_redirect:
            location_header = response.headers.get("location")
            if not location_header:
                raise KanopyError(
                    "Job asset redirect was missing a Location header",
                    status_code=response.status_code,
                )
            location = resolved.join(location_header)
            return self._upload_client.get(location, follow_redirects=True)
        return response

    def _is_job_asset_url(self, url: httpx.URL) -> bool:
        api = self._client.base_url
        return (
            (url.scheme, url.host, url.port) == (api.scheme, api.host, api.port)
            and JOB_ASSET_PATH.fullmatch(url.path) is not None
            and not {".", ".."}.intersection(url.path.split("/"))
        )
