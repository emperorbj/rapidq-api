# rapidq

rapidq runs slow work in the background. Your app sends a job over HTTP and gets an answer straight away; a worker does the job, retries it if it fails, and keeps the result for you to collect.

It can process CSV and Excel files, read PDFs, generate reports, invoices and letters, edit images, and send email.

- [How it works](#how-it-works)
- [Quickstart: run your first job](#quickstart-run-your-first-job)
- [Working with files](#working-with-files)
- [Job types](#job-types)
- [API reference](#api-reference)
- [Limits](#limits)
- [Running it locally](#running-it-locally)
- [Deploying to AWS](#deploying-to-aws)

## How it works

```
Your app ──► API (Lambda) ──► Postgres (Neon)     the record of every job
                  │
                  └─────────► SQS queues ──► worker Lambdas ──► S3 (files)
                                             data · documents · images · email

Every 5 minutes: maintenance Lambda recovers stalled jobs and re-sends missed ones
```

Postgres is the source of truth. An SQS message only carries a job's ID, so a lost or repeated message can't lose a job or change its data.

A job moves through these statuses:

| Status | Meaning |
|---|---|
| `queued` | Waiting for a worker |
| `active` | Running now |
| `retrying` | Failed, and will run again at `run_at` |
| `completed` | Finished; see `result` |
| `failed` | Failed in a way that retrying can't fix, such as a corrupt file |
| `dead` | Failed on every allowed attempt |
| `cancelled` | Stopped by a cancel request |

## Quickstart: run your first job

You need `curl`. Set the address of the API first (use `http://localhost:8000` if you run it locally):

```bash
export RAPIDQ_URL=https://your-api-address
```

**1. Create an account.** You'll be emailed a 6-digit code.

```bash
curl -X POST "$RAPIDQ_URL/v1/auth/register" \
  -H 'Content-Type: application/json' \
  -d '{"email": "you@example.com", "password": "at-least-8-characters"}'
```

**2. Verify your email** with that code.

```bash
curl -X POST "$RAPIDQ_URL/v1/auth/verify-email" \
  -H 'Content-Type: application/json' \
  -d '{"email": "you@example.com", "code": "123456"}'
```

**3. Log in** and copy `data.access_token` from the reply. It lasts an hour by default.

```bash
curl -X POST "$RAPIDQ_URL/v1/auth/login" \
  -H 'Content-Type: application/json' \
  -d '{"email": "you@example.com", "password": "at-least-8-characters"}'

export TOKEN=paste-access-token-here
```

**4. Create a project** and copy its `data.id`.

```bash
curl -X POST "$RAPIDQ_URL/v1/projects" \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"name": "My first project"}'

export PROJECT_ID=paste-project-id-here
```

**5. Create an API key** and copy `data.key`. It is shown only once.

```bash
curl -X POST "$RAPIDQ_URL/v1/projects/$PROJECT_ID/api-keys" \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"name": "laptop"}'

export RAPIDQ_KEY=paste-key-here
```

**6. Submit a job** and copy its `data.id`.

```bash
curl -X POST "$RAPIDQ_URL/v1/jobs" \
  -H "X-API-Key: $RAPIDQ_KEY" -H 'Content-Type: application/json' \
  -d '{"type": "echo", "payload": {"message": "hello rapidq"}}'
```

**7. Check on it** until `status` is `completed`.

```bash
curl "$RAPIDQ_URL/v1/jobs/paste-job-id-here" -H "X-API-Key: $RAPIDQ_KEY"
```

### Two kinds of credentials

| Credential | Header | Used for |
|---|---|---|
| Login token | `Authorization: Bearer ...` | People: managing projects and API keys, and the dashboard |
| API key | `X-API-Key: ...` | Your code: jobs and files in one project |

Keep API keys on your server, never in a browser or mobile app. If one leaks, rotate or revoke it.

### Forgotten password

```bash
curl -X POST "$RAPIDQ_URL/v1/auth/forgot-password" \
  -H 'Content-Type: application/json' -d '{"email": "you@example.com"}'

curl -X POST "$RAPIDQ_URL/v1/auth/reset-password" \
  -H 'Content-Type: application/json' \
  -d '{"token": "code-from-the-email", "new_password": "a-new-password"}'
```

The emailed code works once and expires after 30 minutes. Resetting signs you out everywhere. API keys keep working, so revoke those separately if you think someone else had access.

## Working with files

Files go straight to S3 rather than through the API. You ask for an upload URL, send the file there, then pass its `key` to a job. This Python example profiles a CSV (`pip install requests`):

```python
import os
import time

import requests

API = os.environ["RAPIDQ_URL"]
HEADERS = {"X-API-Key": os.environ["RAPIDQ_KEY"]}


def call(method, path, **kwargs):
    response = requests.request(method, API + path, headers=HEADERS, timeout=30, **kwargs)
    response.raise_for_status()
    return response.json()


upload = call(
    "POST", "/v1/files", json={"filename": "sales.csv", "content_type": "text/csv"}
)["data"]
with open("sales.csv", "rb") as file:
    requests.post(
        upload["upload_url"], data=upload["upload_fields"], files={"file": file}, timeout=60
    ).raise_for_status()

job = call(
    "POST", "/v1/jobs", json={"type": "process_csv", "payload": {"input_key": upload["key"]}}
)["data"]

while job["status"] in ("queued", "active", "retrying"):
    time.sleep(2)
    job = call("GET", f"/v1/jobs/{job['id']}")

print(job["status"], job["result"])
```

When a job creates a file, its `result` contains the file's key. Swap the key for a download link that lasts 15 minutes:

```bash
curl -G "$RAPIDQ_URL/v1/files/download" \
  -H "X-API-Key: $RAPIDQ_KEY" --data-urlencode "key=paste-file-key-here"
```

## Job types

| Type | What it does |
|---|---|
| `echo` | Diagnostic job: waits sleep_seconds per step for `steps` steps, then returns the message (or fails if fail=true). |
| `process_csv` | Reads a CSV file, profiles every column and checks optional required columns and column types. |
| `process_excel` | Reads one sheet of an .xlsx workbook, profiles every column and checks optional required columns and column types. |
| `detect_missing_values` | Reports missing values per column and row in a CSV or .xlsx file, optionally writing a cleaned CSV. |
| `extract_document_text` | Extracts the text of a digital PDF page by page into a .txt file (scanned pages have no text; OCR is not included). |
| `extract_document_metadata` | Reads a PDF's page count, version, title, author, dates, producer and page size. |
| `generate_pdf_report` | Builds a PDF report from headings, paragraphs, tables and key-value blocks. |
| `generate_invoice` | Builds an invoice PDF; subtotal, tax and total are calculated from the line items. |
| `generate_receipt` | Builds a payment receipt PDF; totals are calculated from the line items. |
| `generate_excel_report` | Builds a formatted .xlsx workbook with optional SUM totals rows and charts. |
| `generate_csv_report` | Builds a CSV file from columns and rows, escaping cells that spreadsheets would run as formulas. |
| `generate_word_document` | Builds a .docx from blocks, or fills {{placeholders}} in a .docx template from project storage. |
| `generate_offer_letter` | Builds an offer letter .docx from a built-in template or a project template. |
| `generate_employment_contract` | Builds an employment contract .docx from a built-in sample template (needs legal review) or a project template. |
| `resize_image` | Resizes an image to fit within or fill a width x height box. |
| `compress_image` | Re-encodes an image at a lower quality, optionally capping its longest side. |
| `convert_image` | Converts an image between JPEG, PNG and WebP. |
| `generate_thumbnail` | Creates thumbnails at one or more sizes, optionally square-cropped. |
| `send_email` | Sends one email, with optional {{placeholders}} filled in. |
| `send_bulk_email` | Sends personalised emails to up to 1,000 recipients in throttled batches, with per-recipient status. |

Example payloads:

```json
{"type": "resize_image", "payload": {"input_key": "KEY", "width": 800}}
```

```json
{
  "type": "generate_invoice",
  "payload": {
    "number": "INV-001",
    "issue_date": "2026-12-23",
    "currency": "EUR",
    "seller": {"name": "Acme Ltd"},
    "buyer": {"name": "Jane Doe"},
    "items": [{"description": "Consulting", "quantity": 2, "unit_price": 150}]
  }
}
```

```json
{
  "type": "generate_pdf_report",
  "payload": {
    "title": "Monthly report",
    "blocks": [
      {"type": "heading", "text": "Summary"},
      {"type": "paragraph", "text": "Sales went up."},
      {"type": "table", "columns": ["Month", "Sales"], "rows": [["Nov", 120], ["Dec", 180]]}
    ]
  }
}
```

A wrong payload is rejected with a `422` that names the field. Every payload is defined in [catalog.py](src/rapidq/handlers/catalog.py).

Optional fields on any job:

| Field | Meaning |
|---|---|
| `priority` | `critical`, `high`, `normal` (default) or `low`. The first two use a faster queue |
| `run_at` | Earliest start time with a timezone, such as `2026-12-24T09:00:00Z`; up to 30 days ahead |
| `max_attempts` | 1 to 10 |
| `timeout_seconds` | Time allowed per attempt; the maximum depends on the job type |

## API reference

The running API has interactive docs at `/docs`.

| Endpoint | Credential | Purpose |
|---|---|---|
| `POST /v1/auth/register` | none | Create an account |
| `POST /v1/auth/verify-email` | none | Confirm your email |
| `POST /v1/auth/resend-verification` | none | Send a new code |
| `POST /v1/auth/login` | none | Get a login token |
| `POST /v1/auth/forgot-password` | none | Email a password reset code |
| `POST /v1/auth/reset-password` | none | Set a new password |
| `GET /v1/auth/me` | token | Your account |
| `POST`, `GET /v1/projects` | token | Create or list projects |
| `POST`, `GET /v1/projects/{id}/api-keys` | token | Create or list API keys |
| `DELETE /v1/projects/{id}/api-keys/{key_id}` | token | Revoke a key |
| `POST /v1/projects/{id}/api-keys/{key_id}/rotate` | token | Replace a key |
| `POST /v1/files` | API key | Get an upload URL |
| `GET /v1/files/download?key=` | API key | Get a download URL |
| `POST /v1/jobs` | API key | Submit a job |
| `GET /v1/jobs` | API key | List jobs; filter with `status`, `type`, `limit`, `cursor` |
| `GET /v1/jobs/{id}` | API key | One job, with its result and attempts |
| `POST /v1/jobs/{id}/cancel` | API key | Cancel a job |
| `POST /v1/jobs/{id}/retry` | API key | Run a `failed` or `dead` job again |
| `GET /v1/metrics` | API key | Project metrics |
| `GET /v1/workers` | either | Worker and queue status |

The dashboard uses the same job and metrics endpoints under `/v1/projects/{id}/`, with a login token.

## Limits

| What | Limit |
|---|---|
| Uploaded file | 25 MB |
| Job payload | 256 KB |
| Job submissions | 60 per minute per project |
| Jobs running at once | 5 per project; extra jobs wait |
| Emails | 100 per day per project |
| Login attempts | 20 per IP address and 60 per account, every 15 minutes |
| New accounts | 10 per hour per IP address |
| Verification and reset emails | 10 per IP address and 5 per account, every hour |

The project limits are defaults stored on each project. Going over a request limit returns `429` with a `Retry-After` header, in seconds.

## Running it locally

You need Python 3.13, [uv](https://docs.astral.sh/uv/), and a Postgres database.

```bash
uv sync
cp .env.example .env          # then fill it in; each setting is explained there
uv run alembic upgrade head   # create the tables
uv run fastapi dev src/rapidq/api/main.py
```

The API is now at http://localhost:8000. Submitting jobs also needs the AWS queues and bucket, and `AWS_PROFILE` set to a profile that can use them.

`.env.local` overrides `.env`, even where its value is blank. Without Brevo settings, emails are printed in the log instead of sent (in `development` only).

Before you commit:

```bash
uv run pytest         # needs TEST_DATABASE_URL; it DROPS ALL TABLES in that database
uv run ruff check src tests && uv run ruff format --check src tests
uv run mypy src tests
```

| Folder | Contents |
|---|---|
| `src/rapidq/api` | HTTP routes |
| `src/rapidq/services` | Business logic |
| `src/rapidq/handlers` | One function per job type, plus the job catalog |
| `src/rapidq/workers` | Claiming, retrying and recovering jobs |
| `src/rapidq/entrypoints` | The functions Lambda calls |
| `alembic/versions` | Database migrations |

## Deploying to AWS

The queues, bucket, four workers and maintenance function are assumed to exist already. These steps add the API as a Lambda function with a public HTTPS address. Run them in one terminal, from the project root.

### First deployment

**1. Set up the terminal.** Use an AWS profile that may create IAM roles and Lambda functions.

```bash
export AWS_PROFILE=your-profile AWS_REGION=eu-north-1 AWS_PAGER=
export ACCOUNT=$(aws sts get-caller-identity --query Account --output text)
export BUCKET=rapidq-files-$ACCOUNT
```

**2. Update the database.** This changes the database in `MIGRATION_DATABASE_URL` (or `DATABASE_URL` if that is empty). Always do this before deploying code that needs the new tables.

```bash
uv run alembic upgrade head
```

**3. Build the zip.**

```bash
make lambda-zip WORKER=api
```

**4. Create the API's role.** It may only send jobs, read queue sizes, and sign links to files.

```bash
aws iam create-role --role-name rapidq-api-role --assume-role-policy-document '{
  "Version": "2012-10-17",
  "Statement": [{"Effect": "Allow", "Principal": {"Service": "lambda.amazonaws.com"}, "Action": "sts:AssumeRole"}]
}'

aws iam attach-role-policy --role-name rapidq-api-role \
  --policy-arn arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole

aws iam put-role-policy --role-name rapidq-api-role --policy-name rapidq-api --policy-document '{
  "Version": "2012-10-17",
  "Statement": [
    {"Effect": "Allow", "Action": "sqs:SendMessage",
     "Resource": ["arn:aws:sqs:'$AWS_REGION':'$ACCOUNT':rapidq-*-high", "arn:aws:sqs:'$AWS_REGION':'$ACCOUNT':rapidq-*-standard"]},
    {"Effect": "Allow", "Action": "sqs:GetQueueAttributes",
     "Resource": "arn:aws:sqs:'$AWS_REGION':'$ACCOUNT':rapidq-*"},
    {"Effect": "Allow", "Action": ["s3:GetObject", "s3:PutObject"],
     "Resource": "arn:aws:s3:::'$BUCKET'/*"}
  ]
}'
```

**5. Write the settings** to `build/api-env.json`. `build/` is git-ignored, but the file holds secrets, so delete it after step 6.

```json
{
  "Variables": {
    "ENVIRONMENT": "production",
    "DATABASE_URL": "the pooled Neon URL",
    "JWT_SECRET_KEY": "a new secret, not your local one",
    "SQS_QUEUE_URL_PREFIX": "https://sqs.eu-north-1.amazonaws.com/ACCOUNT/rapidq-",
    "S3_BUCKET_NAME": "rapidq-files-ACCOUNT",
    "BREVO_API_KEY": "...",
    "BREVO_SENDER_EMAIL": "...",
    "SENTRY_DSN": "...",
    "CORS_ORIGINS": "[\"https://your-dashboard-address\"]"
  }
}
```

Generate the secret with `python3 -c "import secrets; print(secrets.token_urlsafe(48))"`. Use `[]` for `CORS_ORIGINS` if there is no dashboard yet. Don't set `AWS_PROFILE` or `AWS_REGION`; Lambda provides its own.

**6. Create the function,** then delete the settings file. If AWS says the role can't be assumed, wait 10 seconds and retry.

```bash
aws lambda create-function --function-name rapidq-api \
  --runtime python3.13 --architectures arm64 \
  --handler rapidq.entrypoints.api.handler \
  --role arn:aws:iam::${ACCOUNT}:role/rapidq-api-role \
  --memory-size 1024 --timeout 30 \
  --environment file://build/api-env.json \
  --zip-file fileb://build/rapidq-api.zip \
  --query FunctionArn

aws lambda wait function-active-v2 --function-name rapidq-api
rm build/api-env.json
```

**7. Cap how many copies can run,** which limits both cost and database connections.

```bash
aws lambda put-function-concurrency --function-name rapidq-api --reserved-concurrent-executions 20
```

**8. Give it a public address.** `NONE` means AWS doesn't check callers; the API checks tokens and keys itself. Both permissions are required.

```bash
aws lambda create-function-url-config --function-name rapidq-api --auth-type NONE

aws lambda add-permission --function-name rapidq-api --statement-id public-url \
  --action lambda:InvokeFunctionUrl --principal '*' --function-url-auth-type NONE

aws lambda add-permission --function-name rapidq-api --statement-id public-url-invoke \
  --action lambda:InvokeFunction --principal '*' --invoked-via-function-url
```

**9. Check it.** This should print `{"status":"ok"}`. Then run the whole [quickstart](#quickstart-run-your-first-job) against the new address, which also tests the database, email, queue and worker.

```bash
export RAPIDQ_URL=$(aws lambda get-function-url-config --function-name rapidq-api --query FunctionUrl --output text | sed 's:/$::')
curl "$RAPIDQ_URL/health"
```

If something fails, read the logs:

```bash
aws logs tail /aws/lambda/rapidq-api --since 10m
```

### Releasing a new version

```bash
uv run alembic upgrade head        # only if there are new migrations
make lambda-zip WORKER=api
aws lambda update-function-code --function-name rapidq-api \
  --zip-file fileb://build/rapidq-api.zip --query LastModified
```

Workers are released the same way: build with `WORKER=data`, `documents`, `images` or `email`, then update `rapidq-<type>-worker`. The maintenance function uses the `data` zip.

### Before opening it to everyone

- Add a CloudWatch alarm for messages in each `rapidq-*-dlq` queue, and for errors on each function.
- Set an AWS budget alert.
- When the dashboard has a real address, add it to `CORS_ORIGINS` and to the bucket's CORS rules, or browser uploads will fail.
- Use a separate Neon branch for development, so local work can't touch real users' data.
