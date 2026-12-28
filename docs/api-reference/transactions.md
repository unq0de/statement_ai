---
layout: page
title: Transaction Endpoints
permalink: /api-reference/transactions/
---

The transactions that Gemini extracted from the user's statements, and the corrections the user makes. Every endpoint requires a login. Transactions disappear when their statement is deleted.

## List transactions

```http
GET /api/transactions/
Authorization: Bearer <access_token>
```

Returns transactions across all of the user's statements page by page.

| Query parameter | Description |
| --- | --- |
| `statement_id` | Only transactions of this statement. Must be an integer, otherwise `400`. |
| `account_id` | Only transactions of this [account](accounts.md). Must be an integer, otherwise `400`. |
| `page`, `page_size` | Page number and size. 50 entries by default, at most 200. |
| `category` | Case-insensitive exact match, for example `Groceries & Food` (URL-encode it). |
| `q` | Case-insensitive substring search over `description`, `payee_payer` and `category`. |
| `ordering` | `date`, `-date`, `amount` or `-amount`. Default `-date`. Other values fall back to the default. |

Filters combine with AND.

```bash
curl -G http://localhost:8001/api/transactions/ \
  -H "Authorization: Bearer <access_token>" \
  --data-urlencode "category=Groceries & Food" \
  --data-urlencode "ordering=amount"
```

`200 OK`:

```json
{
  "count": 1,
  "next": null,
  "previous": null,
  "results": [
    {
      "id": 12,
      "statement_id": 1,
      "account_id": 2,
      "date": "2026-10-05",
      "payee_payer": "Supermarket",
      "description": "Weekly groceries",
      "amount": "-65.40",
      "transaction_type": "CARD_PAYMENT",
      "category": "Groceries & Food",
      "category_edited": false
    }
  ]
}
```

## Retrieve one transaction

```http
GET /api/transactions/<id>/
Authorization: Bearer <access_token>
```

Returns one transaction in the shape above. `404` if it does not exist or belongs to another user.

## Correct a transaction

```http
PATCH /api/transactions/<id>/
Authorization: Bearer <access_token>
Content-Type: application/json
```

| Field | Type | Notes |
| --- | --- | --- |
| `category` | string | One of the [categories](#transaction-fields). |
| `apply_to_payee` | boolean | Default `false`. Only together with `category`. |

```json
{ "category": "Shopping & Retail", "apply_to_payee": true }
```

`200 OK` with the changed transaction. `400` for an unknown category or when nothing is changed.

With `apply_to_payee`, all of the user's transactions with the same `payee_payer` get the category, and a rule is saved for statements processed later. Upper and lower case and extra spaces make no difference; otherwise the name must be the same. Transactions for which the user chose a different category one by one keep it. Using it again for the same payee replaces the rule. `400` if the transaction has no payee.

Corrections are kept when a statement is processed again.

## Category rules

```http
GET /api/category-rules/
Authorization: Bearer <access_token>
```

Returns the saved rules page by page.

```json
{ "id": 3, "payee": "Supermarket", "category": "Groceries & Food", "created_at": "2026-11-03T14:47:12Z" }
```

```http
DELETE /api/category-rules/<id>/
Authorization: Bearer <access_token>
```

`200 OK`: `{"message": "The rule has been deleted."}`. Categories that the rule has already set stay as they are.

## Transaction fields

| Field | Type | Description |
| --- | --- | --- |
| `id` | integer | Primary key. Changes when the statement is processed again. |
| `statement_id` | integer | The statement it comes from. |
| `account_id` | integer or null | The account of that statement. |
| `date` | string | Booking date, `YYYY-MM-DD`. |
| `payee_payer` | string | Counterparty name. May be empty. |
| `description` | string | Short English description of the booking. |
| `amount` | string | Decimal with two places. Negative for outgoing money, positive for incoming. |
| `transaction_type` | string | One of the values below. |
| `category` | string | One of the categories below. |
| `category_edited` | boolean | `true` if the user chose the category for this transaction. |

**Transaction types:** `INCOME`, `TRANSFER_OUT`, `TRANSFER_IN`, `DIRECT_DEBIT`, `STANDING_ORDER`, `CARD_PAYMENT`, `ATM_WITHDRAWAL`, `FEE_CHARGE`.

**Categories:** `Housing & Utilities`, `Groceries & Food`, `Dining Out & Cafes`, `Transportation`, `Shopping & Retail`, `Subscriptions & Media`, `Health & Medical`, `Financial & Insurance`, `Salary & Main Income`, `Secondary Income`, `Transfers & P2P`, `Education & Childcare`, `Travel & Vacations`, `Cash & ATM`, `Miscellaneous & Other`.

Both lists are enforced when the AI answer is stored: an unknown category becomes `Miscellaneous & Other`, and a row with an unknown type is skipped and counted in the statement's `skipped_transactions`.

## Related pages

- [API overview](index.md)
- [Statement endpoints](statements.md)
- [Account and privacy endpoints](account.md)
