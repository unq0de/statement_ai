---
layout: page
title: Account and Privacy Endpoints
permalink: /api-reference/account/
---

Export or delete everything stored about the logged-in user. Both endpoints require a login.

## Export personal data

```http
GET /api/auth/export/
Authorization: Bearer <access_token>
```

Returns the authenticated user's profile and every statement with its transactions as one JSON document. PDFs are not embedded; each statement has a `file_download_url` pointing to the protected download endpoint.

```bash
curl http://localhost:8001/api/auth/export/ \
  -H "Authorization: Bearer <access_token>"
```

`200 OK`:

```json
{
  "user": {
    "username": "alice",
    "email": "alice@example.com",
    "date_joined": "2026-11-03T12:00:00Z"
  },
  "statements": [
    {
      "id": 1,
      "uploaded_at": "2026-11-03T12:30:00Z",
      "processing_status": "completed",
      "is_processed": true,
      "skipped_transactions": 0,
      "ai_evaluation": "You had a stable month...",
      "transactions": [],
      "file_download_url": "/api/statements/1/file/"
    }
  ],
  "deleted_statements": [],
  "accounts": [],
  "own_names": [],
  "category_rules": [],
  "sessions": [],
  "audit_events": [],
  "api_usage": [],
  "gemini_usage": []
}
```

The export covers the profile, statements, bank accounts, own names, category rules, sessions, audit events and usage records. `gemini_usage` contains the requests to every AI provider; `provider` names it. It does not include password hashes or two-factor secrets. Limited to 5 exports per hour.

## Delete the account

```http
DELETE /api/auth/account/
Authorization: Bearer <access_token>
Content-Type: application/json
```

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `password` | string | Yes | The current account password. |
| `code` | string | With 2FA | A current TOTP code or an unused recovery code. Required when two-factor authentication is enabled. |

```bash
curl -X DELETE http://localhost:8001/api/auth/account/ \
  -H "Authorization: Bearer <access_token>" \
  -H "Content-Type: application/json" \
  -d '{"password":"StrongPass123!"}'
```

`200 OK`:

```json
{ "message": "Your account and all associated data were permanently deleted." }
```

`400` with `{"error": "Incorrect password."}` if the password is wrong, or `{"error": "A valid two-factor or recovery code is required."}`. Limited to 5 attempts per hour.

This deletes the user, all statements, all transactions and the stored PDF files, and it cannot be undone. Audit events and usage records are kept without a reference to the user until their own retention period ends.

## Related pages

- [API overview](index.md)
- [Authentication endpoints](authentication.md)
- [Statement endpoints](statements.md)
- [Security](../security/index.md)
