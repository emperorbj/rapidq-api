# PRD: Distributed Background Job Processing Platform

**Level:** Advanced | **Est. duration:** 6–8 weeks | **Status:** Draft v2 (AWS stack)

> Platform decisions (Lambda Function URL, Neon, SQS, S3, EventBridge Scheduler, IAM, Sentry) are defined in `00-shared-aws-stack.md`.

## 1. Overview
A lightweight "jobs-as-a-service" platform. Users create projects, get API keys, submit jobs over HTTP, and independently scalable workers execute them with retries, scheduling, priorities, dead-letter queues and a monitoring dashboard.

## 2. Problem Statement
Applications need to run slow or heavy work (emails, CSV imports, PDF generation) without blocking HTTP requests, and need reliability: failed work must be retried, observable and recoverable.

## 3. Goals / Non-Goals
**Goals**
- Demonstrate async architecture, fault tolerance and worker scaling.
- API and workers deploy and scale independently.
- At-least-once delivery with visibility into every job.

**Non-Goals**
- Exactly-once semantics.
- Multi-region replication.
- Running arbitrary user code (workers run **built-in job handlers** only, which avoids sandboxing risks).

## 4. Personas
| Persona | Need |
|---|---|
| App developer | Submit jobs, check status, get results |
| Project owner | Manage keys, view metrics, retry dead jobs |
| Platform operator | Monitor worker health and queue depth |

## 5. Functional Requirements
### 5.1 Projects & Auth
- FR-1 (P0) Register/login; create projects.
- FR-2 (P0) Generate/revoke project API keys (hashed at rest).
- FR-3 (P1) Per-project rate limit (Postgres-backed counters, since Function URLs have no throttling) and max concurrent jobs per project.

### 5.2 Job Submission
- FR-4 (P0) `POST /v1/jobs` with `type`, `payload`, `priority`, `max_attempts`, `timeout`.
- FR-5 (P0) Job states: `QUEUED → ACTIVE → COMPLETED | FAILED | RETRYING | DEAD | CANCELLED`.
- FR-6 (P0) Priorities (`critical`, `high`, `normal`, `low`), implemented as **two SQS lanes per worker type** (`<type>-high` for critical/high, `<type>-standard` for normal/low), because SQS has no native priority. High lanes get larger maximum concurrency.
- FR-7 (P1) Delayed jobs (`run_at`): up to 15 minutes uses SQS `DelaySeconds`; longer delays create an **EventBridge one-time schedule** that sends the message to the queue and deletes itself.
- FR-8 (P1) Recurring jobs via cron expression, backed by one **EventBridge Scheduler** schedule per recurring job (created, updated and deleted through the API).
- FR-9 (P1) Idempotency/dedup key per job.
- FR-10 (P1) Bulk submission (up to N jobs per request).

### 5.3 Execution
- FR-11 (P0) Workers are **Lambda functions fed by SQS event source mappings**; concurrency is set per worker type with the mapping's maximum concurrency and reserved concurrency.
- FR-12 (P0) Retries with exponential backoff + jitter.
- FR-13 (P0) Dead-letter queue after max attempts; manual re-queue endpoint.
- FR-14 (P0) Job timeout (always below the Lambda timeout, maximum 15 min); stalled-job recovery when an invocation dies, using SQS redelivery after the visibility timeout plus a maintenance sweep of `ACTIVE` jobs whose `locked_until` has passed.
- FR-14a (P0) Work longer than one invocation is **chunked with checkpoints**: the handler stops before the time limit, saves progress to Postgres, and enqueues a continuation message (used by `bulk_import_data`, `send_bulk_email`, large `process_csv`).
- FR-15 (P0) Cancellation of queued jobs; cooperative cancellation of active ones.
- FR-16 (P1) Worker registry derived from **invocation records** (function name, version, request ID, started/finished) with `last_seen` per worker type. Lambda has no long-lived process, so classic heartbeats are replaced by this plus a `locked_until` extension for jobs running longer than a minute.
- FR-17 (P1) Time-aware execution: handlers check the remaining invocation time and checkpoint or stop cleanly before the timeout.

### 5.4 Job Type Catalog (built-in handlers)
Workers run **only these built-in handlers** (no arbitrary user code). Each job type has a JSON-schema-validated payload. Files are never sent inline: the payload carries storage keys (e.g., `input_key`), and the result returns `output_key` plus a short-lived download URL.

**A. Data & spreadsheets**
| Job type | What it does | Technology |
|---|---|---|
| `process_csv` | Reads, validates and summarizes CSV files | Pandas |
| `process_excel` | Reads Excel sheets, validates rows and types | OpenPyXL |
| `detect_missing_values` | Reports missing/blank values per column and row, with a cleaned-file option | Pandas |
| `import_data` | Imports a validated dataset into a target table | Pandas + SQLAlchemy |
| `bulk_import_data` | Chunked, resumable large imports with per-row error report | Pandas + SQLAlchemy (batched inserts) |
| `export_data` | Exports query results to CSV/XLSX/JSON | Pandas, OpenPyXL |

**B. Document & report generation**
| Job type | What it does | Technology |
|---|---|---|
| `generate_pdf_report` | Creates PDF reports from data and a template | ReportLab |
| `generate_invoice` | Generates invoice PDFs (line items, tax, totals) | ReportLab |
| `generate_receipt` | Generates payment receipts | ReportLab |
| `generate_excel_report` | Creates formatted Excel reports (formulas, styles, charts) | OpenPyXL |
| `generate_csv_report` | Creates CSV reports | Python `csv` |
| `generate_word_document` | Generates Word documents from templates and data | python-docx |
| `generate_offer_letter` | Generates employee offer letters from a template | python-docx (optional PDF output via `convert_document`) |
| `generate_employment_contract` | Generates employment contracts from a template | python-docx (optional PDF output via `convert_document`) |

**C. PDF & document processing**
| Job type | What it does | Technology |
|---|---|---|
| `merge_pdf` | Combines multiple PDFs in a given order | pypdf |
| `split_pdf` | Splits a PDF by page ranges or per page | pypdf |
| `compress_pdf` | Reduces PDF size (quality presets) | Ghostscript |
| `convert_document` | Converts supported documents (e.g., DOCX/XLSX/PPTX to PDF) | LibreOffice (headless) |
| `extract_document_text` | Extracts text from digital PDFs (page by page, with optional layout mode) | pdfplumber (MIT) |
| `extract_document_metadata` | Extracts page count, author, dates, producer | pypdf (BSD) |
| `validate_document` | Checks real file type (magic bytes), size, and required fields | Python + python-magic |
| `archive_documents` | Bundles files into a ZIP archive | Python `zipfile` |

**D. Image processing**
| Job type | What it does | Technology |
|---|---|---|
| `resize_image` | Resizes images (fit/fill, max dimensions) | Pillow |
| `compress_image` | Reduces image file size (quality setting) | Pillow |
| `convert_image` | Converts between JPG, PNG, WebP | Pillow |
| `generate_thumbnail` | Creates thumbnails at preset sizes | Pillow |

**E. Messaging**
| Job type | What it does | Technology |
|---|---|---|
| `send_bulk_email` | Sends emails to many recipients in throttled batches, with per-recipient status. A single email is a batch of one. | Resend / Brevo free tier (Ethereal in dev) |

**Catalog rules**
- FR-23a (P0) Unknown job types are rejected at submission with a 422.
- FR-23b (P0) Each job type declares: payload schema, queue, default timeout, default `max_attempts`, and whether it is idempotent.
- FR-23c (P0) Handlers must be idempotent or write output to a deterministic key (`{project}/{job_id}/output.ext`) so retries do not create duplicates.
- FR-23d (P1) Per-job-type payload size and input file size limits (e.g., 25 MB input files).
- FR-23e (P1) Outputs auto-expire (e.g., 7 days) via the maintenance worker.
- FR-23f (P1) Template-based generators (`generate_*`) read templates from project storage; a small set of default templates ships with the platform.
- FR-23g (P1) Pipelines: a job can declare a follow-up job (e.g., `generate_offer_letter` then `convert_document` then `send_bulk_email`).

#### Queues and worker types
Each worker type is **one Lambda function** (same codebase, different handler set), consuming its own pair of SQS queues (`-high`, `-standard`) with a dead-letter queue.

| Worker type (Lambda) | Queues | Job types | Max concurrency | Memory | Function timeout | Notes |
|---|---|---|---|---|---|---|
| **Data worker** | `data-*` | `process_csv`, `process_excel`, `detect_missing_values`, `import_data`, `bulk_import_data`, `export_data` | 2 | 1–2 GB | 14 min | Stream and chunk; continuation jobs for large files |
| **Report worker** | `reports-*` | all `generate_*` jobs | 3 | 1 GB | 5 min | Templates cached in `/tmp` |
| **Document worker** | `documents-*` | `merge_pdf`, `split_pdf`, `extract_document_text`, `extract_document_metadata`, `validate_document`, `archive_documents` | 3 | 1 GB | 5 min | Pure-Python libraries, zip deployment |
| **Heavy document worker** | `heavy-*` | `compress_pdf`, `convert_document` | 1–2 | 3–4 GB | 10 min | **Container image** with Ghostscript + LibreOffice; set `HOME=/tmp` for LibreOffice |
| **Image worker** | `images-*` | `resize_image`, `compress_image`, `convert_image`, `generate_thumbnail` | 4 | 1 GB | 2 min | Cap pixel dimensions (decompression bombs) |
| **Email worker** | `email-*` | `send_bulk_email` | 1 | 256–512 MB | 5 min | Sends a batch of recipients per invocation, checkpoints, then enqueues a continuation; throttled to provider limits |
| **Scheduler** | none | enqueues delayed and recurring jobs | n/a | n/a | n/a | **EventBridge Scheduler** replaces a scheduler worker (one-time and cron schedules deliver straight to SQS) |
| **Maintenance worker** | none (invoked by schedule) | stalled-job recovery, outbox re-enqueue, output/log cleanup, schedule drift repair | 1 | 512 MB | 5 min | Triggered every 5 minutes by EventBridge Scheduler |

- FR-23h (P0) One codebase and a shared handler registry; each worker type is deployed as its own Lambda function with its own IAM role.
- FR-23i (P1) The dashboard shows queue depth (SQS queue attributes), DLQ size and invocation stats per worker type.
- FR-23j (P0) Heavy and image/PDF handlers read inputs from and write outputs to **S3** under `{project}/{job_id}/`, using only the prefixes their IAM role allows.

### 5.5 Monitoring
- FR-18 (P0) Job status/history API with filters and pagination.
- FR-19 (P0) Job logs and attempt history (error message, stack, duration).
- FR-20 (P1) Metrics: throughput, failure rate, avg duration, queue depth.
- FR-21 (P1) Dashboard (simple React/HTMX or Bull Board-style UI) with live queue depth and DLQ view.
- FR-22 (P2) Webhook callback on job completion/failure.

## 6. Non-Functional Requirements
- **Reliability:** no job lost on API or worker crash (persist to Postgres before enqueueing; use outbox pattern).
- **Scalability:** workers horizontally scalable; no in-memory state.
- **Observability:** structured logs with `job_id`, `project_id`, `attempt`.
- **Security:** key hashing, payload size limit (e.g., 256 KB), per-project isolation.

## 7. Architecture
```
Client ─► Lambda Function URL (API) ─► Neon PostgreSQL (source of truth, outbox)
                 │
                 └─► SQS lanes per worker type (`<type>-high`, `<type>-standard`, DLQ)
                              │
                              ▼
                   Worker Lambdas (data, reports, documents, heavy, images, email)
                      ├─ read/write files in S3
                      └─ record attempts and results in Postgres

EventBridge Scheduler ─► (one-time `at()` and recurring `cron()`) ─► SQS queues
EventBridge Scheduler ─► Maintenance Lambda (every 5 min)
Dashboard (static) ─► API (metrics, job list, queue depth)
All functions ─► Sentry; each function has its own IAM role
```
**Key design decision:** Postgres is the source of truth; SQS is a delivery mechanism. A maintenance Lambda re-enqueues jobs stuck in `QUEUED` with no queue entry (outbox pattern) and recovers expired `ACTIVE` jobs.

## 8. Data Model (core tables)
- `users`, `projects`, `api_keys`
- `jobs` (id, project_id, type, payload JSONB, priority, status, attempts, max_attempts, run_at, locked_by, locked_until, result JSONB, created_at, completed_at)
- `job_attempts` (job_id, attempt_no, started_at, finished_at, error, worker_id)
- `worker_invocations` (id, worker_type, function_version, request_id, job_id, started_at, finished_at, outcome)
- `schedules` (project_id, cron, job_template, eventbridge_schedule_name, enabled)

## 9. API Surface (summary)
| Method | Endpoint | Purpose |
|---|---|---|
| POST | `/v1/projects` | Create project |
| POST | `/v1/jobs` | Submit job |
| GET | `/v1/jobs/:id` | Status/result |
| GET | `/v1/jobs` | List/filter |
| POST | `/v1/jobs/:id/cancel` | Cancel |
| POST | `/v1/jobs/:id/retry` | Retry dead job |
| POST | `/v1/schedules` | Recurring job |
| GET | `/v1/metrics` | Project metrics |
| GET | `/v1/workers` | Worker status |

## 10. AWS Stack
See `00-shared-aws-stack.md` for rules, limits and costs.

| Concern | Service | Notes |
|---|---|---|
| API hosting | **AWS Lambda Function URL** (no API Gateway) | FastAPI or Express via the AWS Lambda Web Adapter; reserved concurrency set |
| Workers | **AWS Lambda** (zip for light types, container image for `heavy`) | Triggered by SQS event source mappings with partial batch failure reporting |
| Database | **Neon PostgreSQL** | Pooled URL at runtime, direct URL for migrations; pool size 1 |
| Queue | **Amazon SQS** | Standard queues, two priority lanes per worker type, a DLQ each |
| File storage | **Amazon S3** | Inputs, outputs, templates; outputs auto-expire via lifecycle rules |
| Scheduling | **EventBridge Scheduler** | Recurring jobs, delayed jobs beyond 15 min, maintenance sweep |
| Permissions | **AWS IAM** | One role per worker type and for API, maintenance, scheduler, CI |
| Monitoring | **Sentry** + CloudWatch Logs | Tag `job_id`, `project_id`, `job_type`, `attempt`; no payload contents |
| Processing libraries | Pandas, OpenPyXL, ReportLab, python-docx, pypdf, pdfplumber, Pillow, python-magic | Permissively licensed; PyMuPDF avoided because it is AGPL. ReportLab's open-source edition is BSD-licensed. |
| System tools | Ghostscript, LibreOffice (headless) | Inside the `heavy` container image |
| Dashboard | Static single-page app | Any static host, or an S3 bucket |
| IaC / CI | AWS SAM (suggested), GitHub Actions + OIDC | |
| Local dev | Docker Compose: Postgres, ElasticMQ, MinIO, worker containers | Scale locally by running more worker containers |

> Lambda replaces long-running worker processes. There are no always-on servers, so a "scale test" means raising the maximum concurrency on a worker type.

## 11. Milestones
1. **Wk 1** AWS account hardening (MFA, budget alert), SAM template, Neon, Sentry; auth, projects, API keys, DB schema.
2. **Wk 2** Job submission, outbox to SQS, one worker Lambda (SQS trigger), status updates.
3. **Wk 3** Retries, backoff, DLQ, timeouts, stalled recovery.
4. **Wk 4** Priority lanes, delayed and recurring jobs via EventBridge Scheduler, cancellation.
5. **Wk 5** Invocation records and worker registry, time-aware execution with continuation jobs, concurrency limits.
6. **Wk 6** Built-in handlers in order: data (CSV/Excel/import/export) → documents (merge/split/extract/validate/archive) → reports (`generate_*`) → images → email → heavy (`compress_pdf`, `convert_document`).
7. **Wk 7** Metrics + dashboard.
8. **Wk 8** Load testing, docs, deployment, demo.

## 12. Testing Strategy
- Unit: backoff calculator, state machine, cron next-run.
- Integration: submit → execute → complete; forced failure → retry → DLQ.
- **Chaos test:** force a Lambda timeout and a thrown error mid-job; assert the job is redelivered and completed, and a continuation job resumes from its checkpoint.
- Load test: 10,000 jobs at max concurrency 3, 5 and 10; record throughput, failure rate, Lambda GB-seconds and SQS requests used.
- Duplicate-execution test with dedup keys.
- Handler tests per job type with fixture files (golden outputs for generators, schema validation for bad payloads).
- Safety tests: oversized image (decompression bomb), corrupt PDF, renamed executable passed to `validate_document`, malformed CSV, empty Excel.
- Retry test for `send_bulk_email`: kill the worker mid-batch and assert no recipient receives a duplicate.

## 13. Success Metrics
- 0 lost jobs in chaos test (including duplicate SQS deliveries producing exactly one effect).
- Retry schedule matches configured backoff.
- Throughput benchmark published in README (jobs/sec per worker).
- Raising a worker type's max concurrency measurably increases throughput, until Neon connection limits become the bottleneck (documented).

## 14. Risks
| Risk | Mitigation |
|---|---|
| Lambda 15-minute limit | Chunked handlers with checkpoints and continuation jobs; job timeout below function timeout |
| SQS at-least-once causes duplicates | Idempotent handlers, deterministic output keys, dedup key in Postgres |
| Neon connection exhaustion at high concurrency | Pooled URL, pool size 1, SQS max concurrency, reserved concurrency |
| LibreOffice/Ghostscript on Lambda (image size, cold start, memory) | Isolated `heavy` queue at concurrency 1–2, 3–4 GB memory, file-size caps, document the cold-start cost |
| Free-tier overrun (Lambda GB-seconds, SQS requests) | AWS Budget alerts, reserved concurrency, long polling and batching, cost report in README |
| S3 not always free for new accounts | Lifecycle expiry on outputs, small sample files, budget alert |
| AGPL dependency creeping in (e.g., PyMuPDF) | Permissive licenses only; `pip-licenses` check in CI fails on AGPL/GPL |
| Malicious or malformed uploads reaching parsers | `validate_document` first, strict size/page/pixel limits, no macro execution, least-privilege IAM |
| Email provider free-tier caps | Throttling, daily quota tracking, dry-run mode in dev |
| Sentry quota (5k errors/month) | Group retries into one issue, filter expected failures, sample traces |

## 15. Portfolio Checklist
- [ ] Architecture diagram + "why Postgres is source of truth" + IAM role table
- [ ] Benchmark table and chaos-test write-up
- [ ] Screenshot/GIF of dashboard
- [ ] Scale demo: throughput at max concurrency 3/5/10 plus cost per 1,000 jobs
- [ ] Client SDK snippet (curl + JS/Python)
- [ ] Job type catalog table with example payloads in the README
- [ ] License table for all dependencies (permissive only), enforced in CI
- [ ] Sample pipeline demo (generate offer letter, convert to PDF, email it)
