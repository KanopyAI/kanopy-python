# Kanopy Python SDK

`kanopy-ai` is the Python client for Kanopy's infrastructure inspection API.
It covers the core integration workflow: create a project, upload footage,
monitor processing, read the resulting trees, poles and spans as records, and
download files.

## License and service boundary

The client library in this repository is licensed under the Apache License,
Version 2.0. Copyright 2026 Kanopy AI, Inc.

The license applies to the SDK source code only. It does not grant access to
the Kanopy API or rights in Kanopy's hosted service, backend implementation,
models, processing systems, customer data, trade names, or trademarks. API
access requires credentials issued by Kanopy and remains subject to the
applicable customer agreement and service terms.

Applications that merely use the SDK through its interfaces remain separable
works under Apache-2.0. Utilities retain their independently developed
applications and data; Kanopy retains its SDK, platform, and pre-existing
intellectual property.

## Install

```bash
pip install kanopy-ai
```

## Quick start

```python
from kanopy import Kanopy

with Kanopy(api_key="kpy_live_...") as kanopy:
    project = kanopy.create_project(
        name="North corridor",
        description="Q3 inspection",
    )
    upload = kanopy.upload(
        "flight.mp4",
        metadata="flight.csv",
        capture_device="drone",
        project_id=project["id"],
        title="North corridor flight 01",
        upload_request_id="north-corridor-flight-01",
    )

    # Reconstruction is queued automatically when the upload completes.
    job = kanopy.wait_for_job(upload["job_id"], timeout=60 * 60)
    trees = list(kanopy.iter_project_trees(project["id"], job_id=job["id"]))
```

The default base URL is `https://app.kanopy-ai.com/api/v1`. For staging or
local development, pass `base_url=` when constructing `Kanopy`.

## Connect a local MCP client

Give an AI assistant read-only access to one organization's inspection data
through the Model Context Protocol (MCP). For example, ask the assistant to
summarize the North corridor project, rank five spans by critical tree count,
and identify any gaps in survey coverage.

Use Python 3.11 or later for the optional server. From a checkout of this
repository, install it in a dedicated environment and print the interpreter path.

```bash
python3 -m venv .venv
.venv/bin/python -m pip install '.[mcp]'
.venv/bin/python -c "import sys; print(sys.executable)"
```

For a published release that includes the server, install
`'kanopy-ai[mcp]>=0.12.0'` in place of `'.[mcp]'`. The base SDK still
supports Python 3.10 and does not install MCP.

Configure a **local stdio server** in your MCP client. In clients that use
`mcpServers`, replace the command below with the printed path.

```json
{
  "mcpServers": {
    "kanopy": {
      "command": "/absolute/path/to/.venv/bin/python",
      "args": ["-m", "kanopy.mcp"]
    }
  }
}
```

Use the client's secret settings or a local launcher to pass these environment
variables to the server process. Keep keys out of prompts and shared files.

| Variable | Purpose |
| --- | --- |
| `KANOPY_API_KEY` | Required. Use a dedicated key restricted to the intended organization with only `resources:read`. |
| `KANOPY_ORGANIZATION_ID` | Optional organization UUID. Set it for a supervised utility. If omitted, the server looks up the key's home organization at startup. |
| `KANOPY_BASE_URL` | Optional trusted Kanopy API root. Defaults to `https://app.kanopy-ai.com/api/v1`. Use HTTPS ending in `/api/v1`. Plain HTTP is limited to loopback for development. |

The server runs as the key's identity. A signed-in browser session does not
supply permissions. Anyone with access to this server can read what its tools
expose for that key, so keep it private and use a separate process for each
organization. The API checks permissions on every request. Revoking access
cannot remove results already sent to the client or its model provider.

| Tool | What you can ask |
| --- | --- |
| `list_projects` | Which projects are visible, and are policy changes still being applied? |
| `list_jobs`, `get_job_status` | Which survey jobs are in this project? Is a job still processing or already published? |
| `summarize_inventory` | How many trees fall in each clearance band, how many poles are there by type, and how much line was surveyed? |
| `query_trees`, `query_poles`, `query_spans` | Which assets match a filter or rank highest by a metric such as risk score or encroaching tree count? |

Start with `list_projects` and use its IDs. Page sizes default to 10 and are
capped at 50. Continue with the same filters and `skip=next_skip` until
`next_skip` is null. A job filter selects observed assets. Assessments can come
from a different job, and overlapping job totals can double-count assets.
For a project summary omit `job_id`. The summary uses three live reads, so
data may change between calls. Check `totals.complete` and
`unsynced_job_count` before interpreting span metrics or rankings.

The server exposes no upload, export, user management or other write tools.
It opens no listening port and does not retry failed API requests.

## Large video uploads

Use `upload_large` for production inspection footage. It creates an idempotent
multipart session, uploads parts directly to object storage, retries each
failed part with a fresh presigned URL, and queues reconstruction when all
parts are complete:

```python
def report_progress(sent: int, total: int) -> None:
    print(f"{sent / total:.0%}")

upload = kanopy.upload_large(
    "large-flight.mp4",
    metadata="flight.txt",
    project_id=project["id"],
    title="North corridor flight 02",
    upload_request_id="north-corridor-flight-02",
    capture_device="drone",
    line_clearance=True,
    progress=report_progress,
)
```

The default uses 64 MiB parts, four parallel workers, and three attempts per
part. `part_size`, `max_workers`, and `part_retries` are configurable. Memory
is bounded to 512 MiB across workers and each buffered part is capped at 256
MiB. Failed transfers explicitly abort their storage upload instead of waiting
for server cleanup.

Idempotent reads automatically retry transient network failures and HTTP
408/425/429/5xx responses with capped exponential backoff and jitter. Mutating
requests are never retried unless they carry an idempotency key. Downloads are
written to a temporary file, length-checked when available, and atomically
renamed so a partial response cannot replace a valid export.

API reads use two additional attempts by default (three attempts total). Pass
`max_retries=0` when your application owns rate limiting and retries:

```python
with Kanopy(api_key="kpy_live_...", max_retries=0) as kanopy:
    project = kanopy.get_project(project_id)
```

`max_retries` must be a non-negative integer and applies per client to API
requests, including authenticated report-image reads. It controls retries for
transport failures and HTTP 408, 425, 429, 500, 502, 503 and 504. Each retry wait
is capped at 120 seconds; that is not a total call timeout. With zero retries,
the first HTTP error or transport exception reaches your application immediately
after the request fails; report-image failures still omit the image with a warning.
This option does not add retries to streamed downloads
or storage image fetches, or disable polling. Multipart part transfers have a
separate `upload_large(..., part_retries=1)` option for one attempt per part;
the default is three attempts. Mutating API requests without an idempotency key
are still never automatically retried.

`upload_large` sends the original source bytes without client-side compression.
For declared `drone` and `action_cam` uploads it requests background server
preparation by default: Kanopy validates and localizes the original, normalizes
GPS, and extracts reconstruction frames at the configured processing rate. It
does not create a compressed replacement for the source. Pass
`server_side_upload_prep=False` only when an integration must retain the legacy
synchronous completion path.

## Video and GPS inputs

Declare `capture_device` so the SDK can validate the upload before transferring
a large video:

| Capture device | Video | GPS/metadata contract |
| --- | --- | --- |
| `drone` | Original inspection video | One or more `.csv`, `.txt` or `.gpx` flight logs are required. Encrypted DJI `.txt` logs are converted server-side. A `.gpx` log must contain track points (`<trkpt>`) with a time. |
| `action_cam` | Original GoPro/action-camera MP4 | A separate flight log is optional. Kanopy can extract embedded GoPro GPMF GPS; do not transcode the source before upload. |
| `phone` | Original phone video | GPS is optional; provide canonical `gps_track.json` when georeferencing is required. |

For multiple drone logs, pass `metadata_files=[...]`. A canonical GPS track can
be supplied with `gps_track="gps_track.json"`. `.srt` subtitle files are not a
supported flight-log input.

GPX flight logs need `kanopy-ai` 0.11.0 or later and an API environment that
accepts GPX. An environment that does not yet accept it answers HTTP 400 after
the video has been transferred.

Omitting `capture_device` remains supported for compatibility with older SDK
integrations, but it skips client-side combination validation and does not opt
the upload into background server preparation. New integrations should always
declare it.

```python
# GoPro GPS is embedded in the original MP4.
upload = kanopy.upload_large(
    "GX010123.MP4",
    capture_device="action_cam",
    project_id=project["id"],
    title="North corridor action-camera run",
)
```

## Read results as records

Results are trees, poles and spans. Read them as JSON records one job at a
time; the iterators page for you and yield every record:

```python
with Kanopy(api_key="kpy_live_...", max_retries=8) as kanopy:
    trees = list(kanopy.iter_project_trees(project_id, job_id=job_id))
    poles = list(kanopy.iter_project_poles(project_id, job_id=job_id))
    spans = list(kanopy.iter_project_spans(project_id, job_id=job_id))
```

Each iterator asks for the largest page the API allows (500 trees or poles,
1,000 spans; pass `limit=` for less) and accepts the collection's other query
parameters as keyword arguments. Optional detail is left out unless you ask
for it:

| Parameter | Adds to each record |
| --- | --- |
| `include_observations` | Every observation of the tree or pole, in full |
| `include_frames` | Frame previews, each with an `imagePath` link to the image |
| `include_all_frames` | The complete list of frames the tree or pole appears in |
| `include_veg_analyses` | Vegetation analysis entries (trees) |
| `include_camera_poses` | Camera pose data for the best frames |

The iterators keep their position when the API pushes back:

- HTTP 413 means the page would be too large. The same page is requested again
  with half the `limit`, and the smaller size is kept for the rest of the read.
  If a single record is still too large, the error is raised: ask for fewer
  optional fields.
- HTTP 409 `bulk_inventory_page_changed` means the data changed during the
  read. The same page is read again after the wait the API names, up to five
  times in a row, whatever `max_retries` is.
- HTTP 429 and 503 name a wait in `Retry-After`. The client waits and retries
  up to `max_retries` times, so give a long read a larger budget than the
  default of two, as above. Once the budget is spent the error is raised and
  the read ends.

A read is never restarted from the first page. Trees and poles are paged by
cursor in a fixed order, so `sort` is not accepted there; spans are paged by
position and accept `sort` and `sort_dir`. Leave out `job_id` to read a whole
project, but the API limits how often one organization may page through a
whole project, so prefer one job at a time or the inventory export below.

`list_project_trees`, `list_project_poles` and `list_project_spans` return one
page as the API sends it (`{"trees": [...], "total": ...}`) when you need a
single page or one record with all its detail:

```python
tree = kanopy.get_project_tree(
    project_id, tree_id, include_observations=True, include_frames=True
)
pole = kanopy.list_project_poles(
    project_id, pole_id=pole_id, include_observations=True, include_frames=True
)["poles"][0]
```

### Keep your copy up to date

Read each job once, then again only when the job list shows that it changed.
A run with nothing changed costs one job-list request per 100 jobs and no
inventory read at all.

```python
READERS = {
    "trees": kanopy.iter_project_trees,
    "poles": kanopy.iter_project_poles,
    "spans": kanopy.iter_project_spans,
}


def refresh(project_id, seen, save):
    """Read only the jobs that are new or changed since the last run.

    seen maps job id -> marker from the previous run; keep it with your data.
    save(job_id, kind, records) replaces what you hold for that job and kind.
    """
    for job in kanopy.iter_jobs(project_id=project_id):
        marker = [
            job["status"],
            job.get("published_at"),
            job.get("updated_at"),
            job.get("risk_refreshed_at"),
        ]
        if job["status"] != "COMPLETED" or seen.get(job["id"]) == marker:
            continue  # still processing, or nothing changed: no inventory read
        for kind, read in READERS.items():
            save(job["id"], kind, list(read(project_id, job_id=job["id"])))
        seen[job["id"]] = marker
```

Replacing a job's records as a whole also drops records that were deleted in
that job. A job that no longer appears in the list has left the project.

## Whole-project inventory export

For a first load or an occasional reconciliation, request an inventory export
instead of paging through the project. It is built once in the background and
downloaded directly from storage:

```python
import json
import zipfile

kanopy.download_project_export(
    project_id,
    "inventory.zip",
    format="inventory-json",
    fields=["frames", "veg_analyses"],
    timeout=60 * 60,
)

with zipfile.ZipFile("inventory.zip") as archive:
    with archive.open("trees.jsonl") as lines:
        trees = [json.loads(line) for line in lines]
```

The archive holds `manifest.json`, `trees.jsonl`, `poles.jsonl` and
`spans.jsonl`, one JSON record per line. Each record is the item the iterators
yield, so code written for one works for the other. `fields` names the
optional detail to include: any of `observations`, `observation_frames`,
`frames`, `all_frames`, `veg_analyses` and `camera_poses`, as a list or a
comma-separated string. `fields="compact"` includes none of them and leaving
`fields` out includes all of them. Build time follows the number of records
and the fields you ask for, so ask only for the fields you use.

`download_project_export` starts the export, polls it every 10 seconds
(`poll_interval=` changes that) and fetches the finished file from its signed
storage link without your API key. To run the steps yourself, use
`create_project_export(project_id, format="inventory-json", fields=...)`,
`wait_for_project_export` and the export's `download_url`.

A repeated request returns the same build only while the project's data is
unchanged, and for at most an hour after that build completed. Each API key
can make 10 export requests an hour, and the request that starts an export is
never retried by the SDK: poll the export you have instead of asking again.

## Evidence frames

Records link to their imagery instead of carrying it. With
`include_frames=True`, each frame of a tree or pole has an `imagePath`. Fetch
a frame when someone opens the record instead of copying every image in
advance:

```python
tree = kanopy.get_project_tree(project_id, tree_id, include_frames=True)
for frame in tree["frames"]:
    image = kanopy.get_job_asset(frame["imagePath"])  # bytes
    show(tree["tree_id"], frame, image)

# Or save it to a file.
kanopy.download_job_asset(frame["imagePath"], "frame.jpg")
```

The API key needs job data download access. It is sent only to the job asset
operation on the configured API origin; when the API answers with a redirect
to a short-lived storage link, that link is fetched without the key, and so is
any other link passed to these methods. A file that has moved to cold storage
raises `KanopyError` with status 409, a missing file 404. `get_job_asset`
retries its API request like other reads; `download_job_asset` streams to a
temporary file, replaces the destination only when complete, and is not retried.

## File downloads

Use files when you need the point clouds, camera poses or a portable copy of
the analytics tables. For trees, poles and spans as data, read records as
described above.

Everything operational that can be downloaded from the Kanopy platform is
available through the API and this SDK. A complete job package contains the
reconstruction and segmented point clouds, camera poses, trees/poles/spans
analytics, and summary. Merged PLY point clouds contain the shipped scalar
measurements as standard vertex properties.

To discover what a job produced rather than assuming a ZIP layout, list its
outputs. Each entry has a stable `id`, a `kind`, a `format`, and a `version`
token that only changes when the bytes change, so a synchronizing client can
skip work it has already done:

`size_bytes` is populated for stored files and is `None` for tables, camera
poses, and packages rendered on demand; downloading those assets is the first
time their final byte size is known.

```python
for output in kanopy.list_job_outputs(job_id):
    if output["kind"] != "merged_point_cloud":
        continue
    if output["version"] == seen.get(output["id"]):
        continue
    kanopy.download_job_output(job_id, output["id"], f"{output['id']}.ply")
    seen[output["id"]] = output["version"]
```

A job that has not produced anything yet returns an empty list rather than
raising, so this is safe to call as soon as a `job.completed` webhook arrives.
Outputs stored in object storage are served through a short-lived presigned
URL, which the SDK follows without ever sending your API key to the storage
host.

```python
# Complete job, or only the export-ready point clouds in a chosen metre CRS.
kanopy.download_job_folder(job_id, "job-results.zip")
kanopy.download_job_folder(
    job_id,
    "point-clouds.zip",
    include="point_cloud",
    point_cloud_epsg=26916,
)

# One job analytics table.
kanopy.download_job_table(job_id, "trees", "trees.csv")

# Project analytics in platform-compatible portable formats.
kanopy.download_project_table(project_id, "trees", "trees.csv")
kanopy.download_project_table(project_id, "trees", "trees.json", format="json")
kanopy.download_project_table(project_id, "trees", "trees.kml", format="kml")
kanopy.download_project_table(
    project_id, "trees", "trees.geojson", format="geojson"
)
kanopy.download_project_table(project_id, "poles", "poles.csv")
kanopy.download_project_table(project_id, "spans", "spans.json", format="json")

# Portable detail reports, including available inspection imagery.
kanopy.download_tree_report(project_id, tree_id, "tree-analysis.pdf")
kanopy.download_pole_report(project_id, pole_id, "pole-analysis.pdf")
```

Reports embed up to six evidence frames, fetched from the job asset endpoint
named in each frame's `imagePath` with the same API key, so the key needs job
data download access. The key is sent only to that endpoint on the configured
API origin; storage redirects and any other image URLs are fetched without it.
A frame that cannot be fetched is left out with a warning.

For a small project, `download_project_folder` streams a complete project ZIP
directly. For large projects, the async helper creates or reuses a background
export of the file package, polls it, and downloads the resulting presigned
archive without sending the API credential to object storage:

```python
kanopy.download_project_export(
    project_id,
    "project-results.zip",
    timeout=60 * 60,
)
```

Organization administrators can also export the activity log or the
staff-access-only report:

```python
kanopy.download_audit_events("audit-events.csv")
kanopy.download_audit_events("staff-access.csv", staff_only=True)
```

Personal privacy archives are deliberately excluded from API-key access. They
remain available only through an interactive platform session with
re-authentication.

## Pagination

List methods return a `Page`. Offset pagination is used by default. For a full
scan, the iterator helpers handle keyset cursors automatically:

```python
for job in kanopy.iter_jobs(limit=100):
    print(job["id"], job["status"])
```

`iter_projects`, `iter_project_trees`, `iter_project_poles` and
`iter_project_spans` work the same way; see *Read results as records* for the
inventory iterators.

Pass `cursor=""` directly when you need page boundaries or pagination
metadata, then use `page.next_cursor`:

```python
page = kanopy.list_jobs(cursor="", limit=100)
while True:
    for job in page.items:
        print(job["id"], job["status"])
    if not page.next_cursor:
        break
    page = kanopy.list_jobs(cursor=page.next_cursor, limit=100)
```

## Project feedback

Use `get_feedback_taxonomy()` to discover supported categories and problem types.
Feedback methods use the client's API key and optional organization context;
listing and retrieving feedback returns your own reports in accessible projects.

```python
from uuid import uuid4

taxonomy = kanopy.get_feedback_taxonomy()
# Save this ID with your submission and reuse it with the same payload on retry.
request_id = uuid4()
report = kanopy.submit_project_feedback(
    project_id,
    request_id=request_id,
    category="other",
    problem_type="other",
    note="Please review the results for this project.",
)
report = kanopy.get_project_feedback(project_id, report["id"])

page = kanopy.list_project_feedback(project_id, status="open", limit=50)
while True:
    for report in page.items:
        print(report["id"], report["status"])
    if not page.has_next:
        break
    page = kanopy.list_project_feedback(
        project_id, status="open", limit=50, cursor=page.next_cursor
    )
```

Submission requires a caller-generated UUID `request_id`; the SDK does not
automatically retry this POST. Reusing the ID on an application retry allows
the API to avoid duplicate reports after a lost response. Optional submission
fields include `asset_type`, `asset_id`, `job_id`, `observation_id`, `instance_id`,
`chunk_index`, `source` (default `"api"`), and `expected_value`. The API validates
category/problem combinations and access to the referenced assets.

Lists support `asset_id`, `job_id`, `status`, `category`, `limit`, and `cursor`.
The SDK converts the feedback response body's `items` and `next_cursor` into a
`Page`; `total_count` is unavailable. Preserve your filters when following cursors.

## Errors and request IDs

Non-successful API responses raise `KanopyError`. The exception exposes the
HTTP status, Kanopy error code, detail payload, and support request ID:

```python
from kanopy import KanopyError

try:
    kanopy.get_job("missing-id")
except KanopyError as exc:
    print(exc.status_code, exc.code, exc.request_id)
```

## Isolated local API smoke test

The smoke harness builds the current backend and runs the installed SDK against
a disposable Docker stack with Postgres, Redis, and MinIO. It uses real bearer
authentication, enables `API_KEY_CONTRACT_MODE=block`, performs a two-part
presigned upload, and removes all containers and volumes when it finishes.

```bash
./scripts/run_local_smoke.sh
```

The stack uses `localhost:18000` for the API and `localhost:19100` for MinIO so
it can run alongside the normal development Compose project.

The SDK keeps a reviewed copy of Kanopy's public OpenAPI schema under
`tests/fixtures/`. From the Kanopy development repository root, refresh that
copy after an intentional public API change with:

```bash
./scripts/sync_public_openapi.sh
```

### Contractor organizations

Create an **organization integration** key in Kanopy's API keys page. One key can
work across the contractor's own organization and its currently supervised
utilities. Only the contractor needs Kanopy API access enabled. Revoking a
supervision grant removes access immediately; a key never grants access to an
unrelated organization.

```python
import os
from kanopy import Kanopy

key = os.environ["KANOPY_API_KEY"]
with Kanopy(key) as contractor:
    organizations = contractor.list_organizations()
    utility = contractor.create_organization("North Utility")

with Kanopy(key, organization_id=utility["id"]) as utility_client:
    project = utility_client.create_project(name="North corridor")
    invite = utility_client.invite_organization_member(
        utility["id"], email="crew@example.com"
    )
    members = utility_client.list_organization_members(utility["id"])
```

`organization_id` sets `X-Kanopy-Organization-Id` on API requests. Use one client
context per target when working concurrently. Without it, collection requests
use the key owner's organization. Project/job resource URLs resolve their owning
organization; a supplied header must agree. Directory methods take the target
organization explicitly and must also agree with any configured header. The
header and API credential are never sent to presigned storage URLs.

Grant only the permissions required by the integration:

- `resources:read` / `resources:write` for resource discovery and uploads.
- `organizations:create` for new supervised utilities, within the contractor's
  Kanopy supervision limit. This requires a key following all accessible
  organizations; selected-subset keys cannot create organizations.
- `organization:manage` for member invitations, updates, and removals, respecting
  Kanopy's per-organization user limit and last-administrator protection. Use
  `role="admin"` to invite an administrator, as on the Organizations page.
- `webhooks:manage` / `audit:read` for the target organization's webhooks and audit log.

Organization-owned keys share a persistent integration identity, consume no user
seats, and survive employee offboarding. Owner-organization administrators can
rotate or revoke them. Personal keys remain tied to their creating user. The
identity and home organization endpoints (`get_identity`, `get_my_organization`)
always describe the key owner, regardless of the target context.
