---
layout: page
title: Statement Endpoints
permalink: /api-reference/statements/
---

Upload, follow, read and delete the bank statements of the logged-in user. Every endpoint requires a login. A statement that does not exist or belongs to someone else returns `404`.

## Upload a statement

```http
POST /api/statements/upload/
Authorization: Bearer <access_token>
Content-Type: multipart/form-data
```

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `file` | file | Yes | A PDF of at most 10 MB. The field name `document` is accepted as an alternative. |

```bash
curl -X POST http://localhost:8001/api/statements/upload/ \
  -H "Authorization: Bearer <access_token>" \
  -F "file=@/path/to/statement.pdf"
```

`202 Accepted`:

```json
{
  "message": "Bank statement accepted for processing.",
  "statement_id": 1,
  "processing_status": "pending",
  "status_url": "/api/statements/1/status/"
}
```

The statement is stored and queued but not processed yet. Poll `status_url`.

Validation runs in this order, and the first failure wins:

1. A `file` or `document` part is present.
2. The declared content type is `application/pdf`, `application/octet-stream` or `binary/octet-stream`.
3. The content looks like a PDF: it starts with `%PDF`, or the filename ends in `.pdf` and `%PDF` appears in the first 2 KB. Empty files fail.
4. The size is at most 10 MB.

| Status | Body | Cause |
| --- | --- | --- |
| `400` | `{"error": "No file uploaded (field 'file' is required)."}` | No file part. |
| `400` | `{"error": "Only PDF files are allowed."}` | Content type not accepted. |
| `400` | `{"error": "Uploaded file is not a valid PDF."}` | Content check failed. |
| `400` | `{"error": "File too large (max. 10 MB)."}` | Over the size limit. |
| `401` | `{"detail": "..."}` | Missing or invalid token. |
| `409` | `{"error": "This file has already been uploaded.", "code": "duplicate_statement", "statement_id": 1}` | The same file already belongs to a statement of the user. Nothing is processed or counted. If that statement failed, [process it again](#process-a-failed-statement-again). |
| `413` | `{"error": "Request body too large."}` | The request is larger than 11 MB. |
| `429` | `{"error": "Rate limit exceeded."}` | More than 20 uploads in an hour. |
| `429` | `{"error": "Monthly statement processing limit reached.", "limit": 20, "used": 20}` | `GEMINI_MONTHLY_LIMIT_PER_USER` reached. `Retry-After` counts down to the start of next month. |
| `503` | `{"error": "The file could not be stored for processing."}` | Storing the file failed. |
| `503` | `{"error": "Processing could not be queued.", "statement_id": 1, "processing_status": "failed"}` | The file was stored but the job could not be queued, for example because Redis is down. The statement stays as `failed`. |

The monthly limit counts accepted uploads per calendar month (UTC). Deleting a statement does not free up quota. A statement that finally fails is given back, and `GET /api/usage/` shows the current state. Two files count as the same only if every byte is equal; a statement downloaded twice from the bank can differ. The content type is whatever the client declares; the content check in step 3 is what actually guards against non-PDF data.

## Check processing status

```http
GET /api/statements/<id>/status/
Authorization: Bearer <access_token>
```

```json
{
  "statement_id": 1,
  "processing_status": "completed",
  "is_processed": true,
  "skipped_transactions": 0,
  "error": null,
  "error_code": null,
  "ai_evaluation": "You had a stable month..."
}
```

| `processing_status` | Meaning |
| --- | --- |
| `pending` | Accepted and queued, not picked up yet. |
| `processing` | A worker is working on it. This also stays set between automatic retries. |
| `completed` | Transactions and `ai_evaluation` are stored. |
| `failed` | Gave up. `error` is a message for people, `error_code` one of the values below. |

| `error_code` | Meaning | Does another try help? |
| --- | --- | --- |
| `not_a_statement` | The PDF is not a bank or card statement. | No |
| `password_protected` | The PDF is encrypted and Gemini could not open it. | No, upload a version without a password |
| `ai_unavailable` | Gemini refused the request or could not be reached. | Usually, later |
| `timeout` | Processing took too long. | Usually |
| `invalid_ai_answer` | The answer from Gemini was unusable. | Sometimes |
| `internal_error` | A problem on the server, for example with the queue or the storage. | Usually |

`error_code` is `null` unless the status is `failed`. It is also `null` for statements that failed before this field existed.

If `skipped_transactions` is above `0`, Gemini returned that many rows without a usable date, amount or type. They are missing from the result, so tell the user that it is incomplete.

The real exception is only in the worker log and in the Gemini usage record, never in the API response.

## Process a failed statement again

```http
POST /api/statements/<id>/retry/
Authorization: Bearer <access_token>
```

Queues the stored file again. No body. `202 Accepted` with the same fields as an upload. The statement counts towards the monthly limit again, unless it fails again.

| Status | Body | Cause |
| --- | --- | --- |
| `409` | `{"error": "...", "code": "statement_not_failed"}` | The statement is not `failed`. |
| `409` | `{"error": "...", "code": "retry_limit_reached"}` | It has been retried 3 times. Delete it and upload the file again. |
| `429` | as for an upload | The monthly limit is reached. |
| `503` | as for an upload | The job could not be queued. This does not use up a retry. |

## Monthly usage

```http
GET /api/usage/
Authorization: Bearer <access_token>
```

```json
{ "limit": 50, "used": 12, "remaining": 38, "resets_at": "2026-12-01T00:00:00Z" }
```

`limit` and `remaining` are `null` if the operator has set no limit.

## List statements

```http
GET /api/statements/
Authorization: Bearer <access_token>
```

| Query parameter | Values | Default | Description |
| --- | --- | --- | --- |
| `processed` | `1`, `true`, `yes`, `on` for true; any other value is false | none | Filters on `is_processed`. |
| `account_id` | integer | none | Only statements of this [account](accounts.md). |
| `page`, `page_size` | integers | `1`, `50` | At most 200 entries per page. |
| `ordering` | `uploaded_at`, `-uploaded_at` | `-uploaded_at` | Other values fall back to the default. |

```bash
curl "http://localhost:8001/api/statements/?processed=true" \
  -H "Authorization: Bearer <access_token>"
```

`200 OK`. The list leaves out the transactions; get them from the detail endpoint or `GET /api/transactions/?statement_id=<id>`.

```json
{
  "count": 1,
  "next": null,
  "previous": null,
  "results": [
    {
      "id": 1,
      "account_id": 2,
      "uploaded_at": "2026-11-03T14:47:12Z",
      "updated_at": "2026-11-03T14:47:58Z",
      "processing_status": "completed",
      "error_code": null,
      "is_processed": true,
      "skipped_transactions": 0,
      "ai_evaluation": "You had a stable month...",
      "period_start": "2026-10-01",
      "period_end": "2026-10-31",
      "opening_balance": "1520.00",
      "closing_balance": "1311.45",
      "balance_matches": true,
      "currency": "EUR",
      "bank_name": "Example Bank"
    }
  ]
}
```

## Retrieve one statement

```http
GET /api/statements/<id>/
Authorization: Bearer <access_token>
```

Returns the fields of a list item plus `transactions`, an array of all [transactions](transactions.md#transaction-fields) of the statement.

## Download the original PDF

```http
GET /api/statements/<id>/file/
Authorization: Bearer <access_token>
```

Streams the original file as an attachment named `statement-<id>.pdf`. The original filename is not stored. Returns `404` if the statement is not the caller's or has no file.

```bash
curl -OJ http://localhost:8001/api/statements/1/file/ \
  -H "Authorization: Bearer <access_token>"
```

## Assign an account

```http
PATCH /api/statements/<id>/
Authorization: Bearer <access_token>
Content-Type: application/json
```

Body: `{"account_id": 2}`, or `{"account_id": null}` for no [account](accounts.md). Returns the statement. The choice is kept when the statement is processed again. `404` if the statement or the account does not exist or belongs to someone else.

## Delete one statement

```http
DELETE /api/statements/<id>/
Authorization: Bearer <access_token>
```

Deletes the statement, its transactions and its stored PDF.

```json
{ "message": "Bank statement and all related transactions were deleted successfully." }
```

## Delete all statements

```http
DELETE /api/statements/delete-all/
Authorization: Bearer <access_token>
```

Deletes every statement of the user, with transactions and PDFs. It cannot be undone.

```json
{ "message": "7 bank statement(s) and all related transactions were deleted successfully." }
```

## Analytics

```http
GET /api/statements/analytics/
Authorization: Bearer <access_token>
```

Returns the AI evaluation of every completed statement that has one.

```json
{
  "evaluations": [
    { "id": 1, "evaluation": "You had a stable month..." }
  ]
}
```

Nothing is aggregated and no ordering is applied. Statements that are pending, failed or have an empty evaluation are left out.

## Statement fields

| Field | Type | Description |
| --- | --- | --- |
| `id` | integer | |
| `account_id` | integer or null | The [account](accounts.md) it belongs to. |
| `uploaded_at` | datetime, UTC | Also the basis for the retention cleanup. |
| `updated_at` | datetime, UTC | Last change of the statement or of one of its transactions. |
| `processing_status` | string | `pending`, `processing`, `completed` or `failed`. |
| `error_code` | string or null | Why processing failed. See [the values](#check-processing-status). |
| `is_processed` | boolean | `true` once processing finished successfully. |
| `skipped_transactions` | integer | Rows Gemini returned that could not be used. |
| `ai_evaluation` | string or null | Written by the AI, at most 2000 characters. It is based on the uploaded PDF, so treat it as untrusted text: escape it and do not turn links in it into clickable ones. |
| `period_start`, `period_end` | date or null | The period printed on the statement. |
| `opening_balance`, `closing_balance` | string or null | The printed balances, as decimals with two places. Negative if the account is overdrawn. |
| `balance_matches` | boolean or null | `true` if the opening balance plus all transactions gives the closing balance. `false` means that something was missed or misread. `null` if a balance is missing. |
| `currency` | string or null | Three-letter code, for example `EUR`. |
| `bank_name` | string or null | Name of the bank. Untrusted text, like `ai_evaluation`. |
| `transactions` | array | Detail endpoint only. See the [transaction fields](transactions.md#transaction-fields). |

Values that are not printed, or that Gemini returned in an unusable form, are `null`. This includes all statements processed before these fields existed.

## Related pages

- [API overview](index.md)
- [Transaction endpoints](transactions.md)
- [Account and privacy endpoints](account.md)
- [Architecture](../architecture/index.md#statement-processing)
