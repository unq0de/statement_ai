---
layout: page
title: Authentication Endpoints
permalink: /api-reference/authentication/
---

Registration, login, two-factor authentication, logout and password reset. Conventions, error formats and status codes are on the [API overview](index.md).

## Register

```http
POST /api/auth/register/
Content-Type: application/json
```

Creates an inactive account and emails a confirmation link. No login required.

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `username` | string | Yes | Unique, at most 150 characters: letters, digits and `.`, `+`, `-`, `_`. No `@`. |
| `email` | string | Yes | A valid address of at most 254 characters. |
| `password` | string | Yes | Must satisfy the password policy. |

```bash
curl -X POST http://localhost:8001/api/auth/register/ \
  -H "Content-Type: application/json" \
  -d '{"username":"alice","email":"alice@example.com","password":"StrongPass123!"}'
```

`201 Created`:

```json
{
  "username": "alice",
  "email": "alice@example.com"
}
```

Special forms of letters and digits in the username are stored as normal ones, for example `x²` as `x2`. The answer shows the stored form; both work at login.

Errors: `400` with field errors for a taken or invalid username, a rejected password or a missing field, and `429` after five registrations per hour from one IP address or three confirmation emails per hour to one address.

If the address already belongs to an active account, the response is the same but no email is sent.

```json
{ "password": ["This password is too common."] }
```

The password policy is configurable; by default it requires 12 characters, rejects common, all-numeric and username-like passwords, and requires one punctuation mark or symbol. See [Configuration](../configuration/index.md).

The email contains a link to `REGISTRATION_CONFIRMATION_URL`, a page of your own application, with `uid` and `token` in the URL fragment: `https://app.example.com/confirm-email/#uid=MQ&token=...`. The response is `201` even if the email could not be sent; the user can request a new one.

## Confirm registration

```http
POST /api/auth/register/confirm/
Content-Type: application/json
```

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `uid` | string | Yes | From the email link. |
| `token` | string | Yes | From the email link. |

```json
{ "uid": "MQ", "token": "<one_time_token>" }
```

`200 OK`:

```json
{ "message": "Your email address has been confirmed. You can now log in." }
```

`400` for an invalid, expired or already used link, and when another active account already uses the address. The `code` is always `invalid_link`; the message is in `token` or in `error`. A link is valid for one hour by default (`PASSWORD_RESET_TIMEOUT`).

## Resend the confirmation email

```http
POST /api/auth/register/resend-confirmation/
Content-Type: application/json
```

Body: `{"email": "alice@example.com"}`. Always returns `200 OK` with `{"message": "If an unconfirmed account uses that email, a confirmation email has been sent."}`, whether or not a matching unconfirmed account exists. Accounts disabled by an administrator get no email. Limited to 3 emails per hour per address and 10 requests per hour per IP address.

## Log in

```http
POST /api/auth/login/
Content-Type: application/json
```

```json
{ "username": "alice", "password": "StrongPass123!", "device_name": "Alice's phone" }
```

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `username` | string | Yes | The username or the email address of the account. Upper and lower case make no difference in the email address, but do in the username. |
| `password` | string | Yes | |
| `device_name` | string | No | See below. |

`device_name` is at most 100 characters, and appears in the [list of sessions](#list-sessions). Without it the `User-Agent` header is used.

`200 OK`:

```json
{
  "refresh": "<refresh_token>",
  "access": "<access_token>",
  "username": "alice"
}
```

`username` is always the username of the account, even if the email address was sent.

If the account has two-factor authentication enabled, no tokens are issued. The response is a challenge instead:

```json
{
  "mfa_required": true,
  "challenge": "<one_time_challenge>",
  "expires_in": 300
}
```

| Status | `code` | Cause |
| --- | --- | --- |
| `400` | `invalid_input` | A field is missing or empty. |
| `401` | `no_active_account` | Wrong credentials, or the account has not been confirmed yet. |
| `401` | `password_reset_required` | The password is correct but no longer meets the current policy. The message tells the user to request a password reset. This does not count as a failed attempt. |
| `429` | `rate_limited` | The login rate limit, or the failed-attempt cooldown (5 failures per IP address and username, then 15 minutes; or 30 failures per username from all addresses within an hour). A successful login resets the first counter. Attempts with the username and with the email address count together. |

## Complete a 2FA login

```http
POST /api/auth/login/2fa/
Content-Type: application/json
```

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `challenge` | string | Yes | From the login response. |
| `code` | string | One of | Six-digit TOTP code. |
| `recovery_code` | string | One of | A recovery code such as `A1B2C3D4-E5F6A7B8`. Works once. |
| `device_name` | string | No | As for the login. Send it here, because the session starts with this request. |

Send exactly one of `code` or `recovery_code`; sending both or neither returns `400`.

```json
{ "challenge": "<one_time_challenge>", "code": "123456" }
```

`200 OK` returns `{"refresh": "...", "access": "...", "username": "alice"}`.

`401` with the code `invalid_two_factor_challenge` covers an unknown, expired, used or exhausted challenge as well as a wrong code. After `TWO_FACTOR_MAX_CHALLENGE_ATTEMPTS` wrong codes the challenge is burned and the user must log in again. `404` if `TWO_FACTOR_ENABLED=0`. `429` after 10 wrong codes for one account within an hour.

## Refresh a token

```http
POST /api/auth/refresh/
Content-Type: application/json
```

```json
{ "refresh": "<refresh_token>" }
```

`200 OK` returns `{"access": "<new_access_token>", "refresh": "<new_refresh_token>"}`. Store the new refresh token and use it next time.

The old refresh token keeps working for 60 seconds. If the answer gets lost, repeat the request with the same token within that time. After that the old token is refused.

Every refresh extends the login by `REFRESH_TOKEN_LIFETIME_DAYS` (30 days by default). `401` with the code `token_not_valid` if the token was replaced more than 60 seconds ago, its session was ended, is expired or malformed, belongs to an inactive or deleted user, was issued before a password change, or predates a 2FA enable or disable.

## Log out

```http
POST /api/auth/logout/
Authorization: Bearer <access_token>
Content-Type: application/json
```

Send exactly one of these bodies:

| Body | Effect |
| --- | --- |
| `{"refresh": "<refresh_token>"}` | Ends the session of this token immediately, including its access tokens. |
| `{"all": true}` | Ends every session of the account immediately, including access tokens. |

`200 OK`: `{"message": "You have been logged out."}`. `400` with `invalid_refresh_token` if the refresh token is invalid or belongs to someone else.

## List sessions

```http
GET /api/auth/sessions/
Authorization: Bearer <access_token>
```

Every login starts a session. Returns the active ones [page by page](index.md#conventions), most recently used first.

```json
{
  "count": 1,
  "next": null,
  "previous": null,
  "results": [
    {
      "id": 7,
      "device_name": "Alice's phone",
      "created_at": "2026-11-03T12:00:00Z",
      "last_used_at": "2026-11-05T08:15:00Z",
      "current": true
    }
  ]
}
```

`last_used_at` is the last login or token refresh, so it can be up to 15 minutes behind. `current` marks the session that sent the request. `device_name` comes from the client: treat it as untrusted text.

## End a session

```http
DELETE /api/auth/sessions/<id>/
Authorization: Bearer <access_token>
```

Ends one session immediately, including its access tokens. `200 OK`: `{"message": "The session has been ended."}`. `404` if it does not exist or belongs to someone else.

## Request a password reset

```http
POST /api/auth/password-reset/
Content-Type: application/json
```

Body: `{"email": "alice@example.com"}`. Always returns `200 OK` with `{"message": "If an active account uses that email, reset instructions have been sent."}`.

An email is sent only if an active account uses the address. It contains a link to `PASSWORD_RESET_URL` with `uid` and `token` in the URL fragment. The client should read them and remove the fragment from the address bar before loading third-party resources. If `PASSWORD_RESET_URL` is empty, the email contains the `uid` and `token` values directly. Limits: 5 requests per hour per IP address and 3 emails per hour per address.

## Confirm a password reset

```http
POST /api/auth/password-reset/confirm/
Content-Type: application/json
```

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `uid` | string | Yes | From the email. |
| `token` | string | Yes | From the email. |
| `new_password` | string | Yes | Checked against the password policy. |

`200 OK`: `{"message": "Your password has been reset. Please log in again."}`.

`400` with `invalid_link` for an invalid or expired link, or with `invalid_input` for a password that fails validation (`{"new_password": [...]}`). The token expires after one hour by default and works once. A successful reset invalidates all existing access and refresh tokens, and 2FA challenges that are still open.

## Two-factor status

```http
GET /api/auth/2fa/
Authorization: Bearer <access_token>
```

```json
{ "enabled": false, "recovery_codes_remaining": 0 }
```

## Start 2FA setup

```http
POST /api/auth/2fa/setup/
Authorization: Bearer <access_token>
Content-Type: application/json
```

Body: `{"password": "StrongPass123!"}`.

`200 OK`:

```json
{
  "secret": "JBSWY3DPEHPK3PXP",
  "otpauth_url": "otpauth://totp/Statement%20AI:alice%40example.com?secret=JBSWY3DPEHPK3PXP&issuer=Statement%20AI",
  "expires_in": 600
}
```

The secret is pending for `expires_in` seconds, which is twice the challenge timeout. The client can render `otpauth_url` as a QR code. Errors: `400` with `wrong_password`, `409` with `two_factor_already_enabled`, and `404` with `two_factor_unavailable` if the operator has turned the feature off.

## Enable 2FA

```http
POST /api/auth/2fa/enable/
Authorization: Bearer <access_token>
Content-Type: application/json
```

Body: `{"code": "123456"}`, exactly six characters, taken from the authenticator app.

`200 OK`:

```json
{
  "message": "Two-factor authentication is enabled.",
  "recovery_codes": ["A1B2C3D4-E5F6A7B8", "..."]
}
```

Recovery codes are returned only here and when they are regenerated; the server keeps only hashes. `400` with `two_factor_setup_expired` if setup was never started or has expired, or with `invalid_two_factor_code` if the code is wrong. Enabling 2FA changes the user's `auth_version`, so the tokens you hold stop working. Log in again.

## Disable 2FA

```http
POST /api/auth/2fa/disable/
Authorization: Bearer <access_token>
Content-Type: application/json
```

```json
{ "password": "StrongPass123!", "code": "123456" }
```

Needs the password and a current TOTP code; recovery codes are not accepted here. `200 OK`: `{"message": "Two-factor authentication is disabled. Please log in again."}`. Existing tokens are invalidated and the recovery codes are deleted. `400` with `wrong_password`, `invalid_two_factor_code` or `two_factor_not_enabled`. A code works only once, so wait for the next one if you have just used it to log in.

## Replace recovery codes

```http
POST /api/auth/2fa/recovery-codes/
Authorization: Bearer <access_token>
Content-Type: application/json
```

Same body and errors as disable. Replaces all recovery codes, so older ones stop working, and returns `{"recovery_codes": [...]}`. Existing tokens stay valid.

## Related pages

- [API overview](index.md)
- [Building a client](../client-guide/index.md)
- [Statement endpoints](statements.md)
- [Account and privacy endpoints](account.md)
