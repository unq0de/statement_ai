---
layout: page
title: Bank Account Endpoints
permalink: /api-reference/accounts/
---

The user's own bank accounts. Every endpoint requires a login. An account that does not exist or belongs to someone else returns `404`.

If a statement shows its IBAN in full, the API assigns the statement to the matching account, or creates one named after the last four characters, such as `Account 3000`. Without a complete IBAN the statement has no account until the user [assigns one](statements.md#assign-an-account).

The full number is never stored, logged or returned. See [Security](../security/index.md#account-numbers).

## List accounts

```http
GET /api/accounts/
Authorization: Bearer <access_token>
```

Returns the accounts page by page.

```json
{ "id": 2, "name": "Account 3000", "last4": "3000", "created_at": "2026-11-03T14:47:12Z" }
```

`last4` is `null` for an account that was added without a number.

## Retrieve one account

```http
GET /api/accounts/<id>/
Authorization: Bearer <access_token>
```

Returns one account in the shape above.

## Add an account

```http
POST /api/accounts/
Authorization: Bearer <access_token>
Content-Type: application/json
```

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `name` | string | Yes | At most 100 characters. |
| `iban` | string | No | Write-only. Lets the API recognize the account, also in transfers from other accounts before the first statement is uploaded. |

`201 Created` with the account. `400` for an invalid IBAN. `409` with `{"code": "duplicate_account", "account_id": 2}` if the user already has an account with this number.

## Change an account

```http
PATCH /api/accounts/<id>/
Authorization: Bearer <access_token>
Content-Type: application/json
```

Accepts `name` and `iban`, both optional, and returns the account. The errors are the same as when adding one.

## Delete an account

```http
DELETE /api/accounts/<id>/
Authorization: Bearer <access_token>
```

`200 OK`: `{"message": "The account has been deleted. Its statements were kept."}`. Its statements and transactions stay and have no account afterwards. If a later statement shows the same IBAN, the account is created again.

## Related pages

- [API overview](index.md)
- [Statement endpoints](statements.md)
- [Transaction endpoints](transactions.md)
