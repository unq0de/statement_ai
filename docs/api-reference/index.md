---
layout: page
title: API Reference
permalink: /api-reference/
---

This page covers what applies to every request. The endpoints themselves are described on five pages:

- [Authentication](authentication.md): registration, login, 2FA, logout, sessions, password reset
- [Statements](statements.md): upload, status, retry, monthly usage, list, download, delete, AI evaluations
- [Transactions](transactions.md): list, search, read and correct, own transfers, category rules
- [Bank accounts](accounts.md): list, add, rename and delete
- [Account and privacy](account.md): data export and account deletion

There is no OpenAPI specification; these pages are the reference. If you are connecting an app for the first time, start with [Building a client](../client-guide/index.md), which shows the order of the calls.

## Base URL and format

- Base URL with Docker Compose: `http://localhost:8001/api/`
- Format: JSON, except the upload endpoint, which uses `multipart/form-data`
- Authentication: JWT bearer token
- Paths end with a slash, and there is no version in the path

## Authentication

A login returns an `access` and a `refresh` token. Send the access token with every protected request:

```http
Authorization: Bearer <access_token>
```

| Token | Lifetime |
| --- | --- |
| Access token | 15 minutes |
| Refresh token | 30 days (`REFRESH_TOKEN_LIFETIME_DAYS`), replaced at every refresh |

When the access token expires, call `POST /api/auth/refresh/`. It returns a new access token **and a new refresh token**; the old refresh token stops working after 60 seconds, so store both. Tokens stop working earlier if the user ends the session, logs out everywhere, changes or resets the password, or enables or disables two-factor authentication. A request without a valid token to a protected endpoint returns `401 Unauthorized`.

Send no `Authorization` header to the public endpoints, which are marked with "No" in the [overview](#endpoint-overview). Most of them also answer `401` if the header contains an expired or revoked token.

## Conventions

**Ownership.** Statements and transactions are always filtered to the authenticated user. Requesting another user's resource returns `404`, exactly like a missing one.

**Pagination.** `GET /api/statements/` and `GET /api/transactions/` return pages: `{"count": 120, "next": "<url>", "previous": null, "results": [...]}`. A page has 50 entries. Use `page` to move and `page_size` (at most 200) to change the size.

**Dates.** Timestamps are ISO 8601 in UTC, booking dates are `YYYY-MM-DD`.

**Amounts.** `amount` is a decimal serialized as a string with two decimal places, for example `"-65.40"`.

**Methods.** Other HTTP methods on the routes below return `405 Method Not Allowed`. Transactions cannot be created or deleted individually.

## Errors

Every error answer under `/api/` has a `code` for programs. The rest is for people, and its shape depends on where the error originates:

| Source | Shape | Example |
| --- | --- | --- |
| Statement AI and rate limits | `{"error": "message"}` | `{"error": "Rate limit exceeded.", "code": "rate_limited"}` |
| Missing login, or resource not found | `{"detail": "message"}` | `{"detail": "Authentication credentials were not provided.", "code": "not_authenticated"}` |
| Invalid or expired token | `{"detail": "...", "code": "token_not_valid"}`, sometimes with `messages` | `{"detail": "Token is invalid or expired.", "code": "token_not_valid"}` |
| Invalid input | field name mapped to a list of messages | `{"password": ["This password is too common."], "code": "invalid_input"}` |
| Unexpected server error | `{"error": "message"}` with status `500` | `{"error": "An unexpected server error occurred.", "code": "server_error"}` |

| `code` | Status | Meaning |
| --- | --- | --- |
| `invalid_input` | 400 | A field or query parameter is missing or invalid. |
| `parse_error`, `bad_request` | 400 | The request could not be read. |
| `invalid_link` | 400 | A confirmation or reset link is invalid or expired. |
| `invalid_refresh_token` | 400 | Logout with an unusable refresh token. |
| `wrong_password`, `two_factor_code_required` | 400 | The confirmation of a sensitive change failed. |
| `invalid_two_factor_code`, `two_factor_setup_expired`, `two_factor_setup_invalid`, `two_factor_not_enabled`, `two_factor_unverifiable` | 400 | Problems with two-factor setup. |
| `no_file`, `unsupported_file_type`, `invalid_pdf`, `file_too_large` | 400 | The upload was refused. |
| `updated_since_too_old` | 400 | Load all statements again, see [Find changes](statements.md#find-changes). |
| `not_authenticated`, `token_not_valid` | 401 | No token, or an invalid one. |
| `no_active_account`, `password_reset_required`, `invalid_two_factor_challenge` | 401 | The login failed. |
| `not_found` | 404 | It does not exist or belongs to someone else. |
| `two_factor_unavailable` | 404 | The operator has turned 2FA off. |
| `method_not_allowed` | 405 | |
| `duplicate_statement`, `duplicate_account`, `duplicate_name` | 409 | It already exists. The answer contains its ID. |
| `statement_not_failed`, `retry_limit_reached`, `already_matched`, `two_factor_already_enabled` | 409 | Not possible in the current state. |
| `request_too_large` | 413 | |
| `unsupported_media_type` | 415 | |
| `rate_limited`, `monthly_limit_reached` | 429 | Wait for the time in `Retry-After`. |
| `server_error` | 500 | |
| `storage_failed`, `queue_failed` | 503 | The upload could not be stored or queued. |

There is one exception: if a request field that is itself called `code` is invalid (the two-factor code), `code` holds the list of messages for this field. Read a list as `invalid_input`.

Why the processing of a statement failed is not an error answer; see its [`error_code`](statements.md#check-processing-status).

Server errors never contain internal details; those are only in the log.

## Status codes

| Status | Meaning |
| --- | --- |
| `200` | Success |
| `201` | User, bank account or own name created |
| `202` | Statement accepted for background processing |
| `400` | Validation failed or input was rejected |
| `401` | Missing, invalid, expired or revoked token; wrong credentials |
| `404` | Not found, not yours, or the feature is unavailable (2FA turned off) |
| `405` | Method not allowed on this route |
| `409` | Conflict: 2FA is already enabled, the file, bank account or name already exists, the transaction is already matched, or the statement cannot be processed again |
| `413` | The request body is too large (11 MB for uploads, 1 MB for everything else) |
| `429` | A rate limit or the monthly processing limit was reached. The response has a `Retry-After` header. |
| `500` | Unexpected server error |
| `503` | An upload could not be stored or queued; or `/health/` found an unreachable dependency |

## Rate limits

Requests over a limit receive `429 Too Many Requests`, an `error` field and a `Retry-After` header in seconds. Websites in [`CORS_ALLOWED_ORIGINS`](../configuration/index.md#core) can read this header, too. Quotas use fixed windows. The full table, including per-endpoint limits and the failed-login cooldown, is on the [Configuration](../configuration/index.md#rate-limits) page.

## Endpoint overview

| Method | Path | Auth | Description |
| --- | --- | --- | --- |
| `POST` | `/api/auth/register/` | No | Create an inactive account and send a confirmation email |
| `POST` | `/api/auth/register/confirm/` | No | Activate an account |
| `POST` | `/api/auth/register/resend-confirmation/` | No | Resend the confirmation email |
| `POST` | `/api/auth/login/` | No | Log in with username or email and receive tokens, or a 2FA challenge |
| `POST` | `/api/auth/login/2fa/` | No | Complete a 2FA login with a TOTP or recovery code |
| `POST` | `/api/auth/refresh/` | No | Exchange a refresh token for a new token pair |
| `POST` | `/api/auth/logout/` | Yes | End this session or all sessions |
| `GET` | `/api/auth/sessions/` | Yes | List active sessions |
| `DELETE` | `/api/auth/sessions/<id>/` | Yes | End one session |
| `POST` | `/api/auth/password-reset/` | No | Request a password reset email |
| `POST` | `/api/auth/password-reset/confirm/` | No | Set a new password with a reset token |
| `GET` | `/api/auth/2fa/` | Yes | Check 2FA status |
| `POST` | `/api/auth/2fa/setup/` | Yes | Start TOTP enrollment |
| `POST` | `/api/auth/2fa/enable/` | Yes | Confirm enrollment with a code |
| `POST` | `/api/auth/2fa/disable/` | Yes | Turn 2FA off |
| `POST` | `/api/auth/2fa/recovery-codes/` | Yes | Replace the recovery codes |
| `GET` | `/api/auth/export/` | Yes | Export personal data as JSON |
| `DELETE` | `/api/auth/account/` | Yes | Delete the account and all its data |
| `POST` | `/api/statements/upload/` | Yes | Upload a PDF and queue it for processing |
| `GET` | `/api/statements/` | Yes | List statements |
| `GET` | `/api/statements/<id>/` | Yes | Retrieve one statement with its transactions |
| `GET` | `/api/statements/<id>/status/` | Yes | Check processing status |
| `POST` | `/api/statements/<id>/retry/` | Yes | Process a failed statement again |
| `GET` | `/api/usage/` | Yes | Monthly limit and current usage |
| `GET` | `/api/statements/<id>/file/` | Yes | Download the original PDF |
| `DELETE` | `/api/statements/<id>/` | Yes | Delete one statement |
| `DELETE` | `/api/statements/delete-all/` | Yes | Delete all of the user's statements |
| `GET` | `/api/statements/analytics/` | Yes | AI evaluations of processed statements |
| `PATCH` | `/api/statements/<id>/` | Yes | Assign a statement to an account |
| `GET`, `POST` | `/api/accounts/` | Yes | List or add bank accounts |
| `GET`, `PATCH`, `DELETE` | `/api/accounts/<id>/` | Yes | Read, change or delete a bank account |
| `GET` | `/api/transactions/` | Yes | List, filter and search transactions |
| `GET` | `/api/transactions/<id>/` | Yes | Retrieve one transaction |
| `PATCH` | `/api/transactions/<id>/` | Yes | Correct the category, decide about transfers |
| `GET`, `POST` | `/api/own-names/` | Yes | List or confirm own names |
| `DELETE` | `/api/own-names/<id>/` | Yes | Delete an own name |
| `GET` | `/api/category-rules/` | Yes | List category rules |
| `DELETE` | `/api/category-rules/<id>/` | Yes | Delete a category rule |
| `GET` | `/health/` | No | Health probe for the database and cache. Outside `/api/`, so no authentication, rate limits or usage tracking. `200` with `{"status": "ok"}` when healthy, `503` otherwise |

## Related pages

- [Getting started](../getting-started/index.md)
- [Building a client](../client-guide/index.md)
- [Features](../features/index.md)
- [Configuration](../configuration/index.md)
