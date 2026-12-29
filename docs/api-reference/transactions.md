---
layout: page
title: Transaction Endpoints
permalink: /api-reference/transactions/
---

The transactions that the AI extracted from the user's statements, and the corrections the user makes. Every endpoint requires a login. Transactions disappear when their statement is deleted.

## List transactions

```http
GET /api/transactions/
Authorization: Bearer <access_token>
```

Returns transactions across all of the user's statements page by page.

| Query parameter | Description |
| --- | --- |
| `statement_id` | Only transactions of this statement. Must be an integer, otherwise `400`. |
| `date_from`, `date_to` | Booking dates as `YYYY-MM-DD`, both inclusive. |
| `account_id` | Only transactions of this [account](accounts.md). Must be an integer, otherwise `400`. |
| `page`, `page_size` | Page number and size. 50 entries by default, at most 200. |
| `own_transfer` | `true` or `false`. Only, or without, [transfers between own accounts](#transfers-between-own-accounts). |
| `transfer_suggested` | `true` or `false`. Only transactions that have, or do not have, a suggested partner. |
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
      "category_edited": false,
      "category_unsure": false,
      "own_transfer": false,
      "own_transfer_source": null,
      "matched_transaction_id": null,
      "suggested_match_ids": []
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
| `own_transfer` | boolean or null | The user's decision. See [below](#transfers-between-own-accounts). |
| `matched_transaction_id` | integer or null | The other side of the transfer. |

```json
{ "category": "Shopping & Retail", "apply_to_payee": true }
```

`200 OK` with the changed transaction. `400` for an unknown category or when nothing is changed.

With `apply_to_payee`, all of the user's transactions with the same `payee_payer` get the category, and a rule is saved for statements processed later. Upper and lower case and extra spaces make no difference; otherwise the name must be the same. Transactions for which the user chose a different category one by one keep it. Using it again for the same payee replaces the rule. `400` if the transaction has no payee.

Sending a `category` also sets `category_unsure` to `false`, even if it is the category the transaction already has. That is how a user confirms it. With `apply_to_payee`, this includes every transaction the rule covers.

Rules and corrected or confirmed categories also serve as [examples for the AI](../features/index.md#transactions) when the next statement is read.

Corrections are kept when a statement is processed again.

## Transfers between own accounts

Moving money from one own account to another is neither spending nor income. The API marks such transactions with `own_transfer`, so clients can leave them out of totals. The first rule that applies decides:

| Rule | `own_transfer` | `own_transfer_source` |
| --- | --- | --- |
| The user decided | as decided | `user` |
| The printed IBAN of the other side belongs to one of the user's [accounts](accounts.md) | `true` | `account_number` |
| The payee is a [confirmed own name](#own-names) | `true` | `confirmed_name` |
| Same amount, opposite sign, two different own accounts, at most 3 days apart | `false`, only a suggestion | `null` |
| Anything else | `false` | `null` |

`matched_transaction_id` is the transaction on the other account, if there is one. When one side names the account of the other, both sides are marked, even if only one shows a number. If several transactions could be the other side, none is chosen and all are suggested. A transaction belongs to at most one pair.

`suggested_match_ids` lists possible partners. Card payments, cash withdrawals and fees are never suggested, and neither are transactions of statements without an account.

The user decides with `PATCH /api/transactions/<id>/`:

| Body | Effect |
| --- | --- |
| `{"matched_transaction_id": 31}` | Accepts a suggestion, or connects any two transactions. Both become transfers. |
| `{"own_transfer": false}` | Rejects it. The transaction is never suggested or marked again. |
| `{"own_transfer": true}` | A transfer, even without a known partner. |
| `{"own_transfer": null}` or `{"matched_transaction_id": null}` | Withdraws the decision, for both sides of a pair. The rules above apply again. |

The two transactions must have opposite signs and belong to different accounts, otherwise `400`. `409` with `"code": "already_matched"` if the user has already connected the other transaction with a different one.

Everything is recalculated when a statement is processed or deleted and when accounts or own names change.

## Own names

Banks do not always print the IBAN of the other side. If the user confirms the name under which they appear there, transactions with this `payee_payer` count as transfers. Upper and lower case and extra spaces make no difference.

```http
GET /api/own-names/
POST /api/own-names/
DELETE /api/own-names/<id>/
Authorization: Bearer <access_token>
```

`POST` takes `{"name": "Alice Example"}` and returns `201 Created`:

```json
{ "id": 1, "name": "Alice Example", "created_at": "2026-11-03T14:47:12Z" }
```

`409` with `{"code": "duplicate_name", "own_name_id": 1}` if the name is already confirmed. `GET` returns the names page by page. `DELETE` answers `{"message": "The name has been deleted."}`.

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
| `category_unsure` | boolean | `true` if the AI does not know the merchant or two categories fit about equally well. `false` once a rule applies or the user chooses or confirms the category. Always `false` for transactions stored before this field existed. |
| `own_transfer` | boolean | A transfer between the user's own accounts. |
| `own_transfer_source` | string or null | `user`, `account_number` or `confirmed_name`. |
| `matched_transaction_id` | integer or null | The other side of the transfer. |
| `suggested_match_ids` | array of integers | Possible other sides, for the user to decide. |

**Transaction types:** `INCOME`, `TRANSFER_OUT`, `TRANSFER_IN`, `DIRECT_DEBIT`, `STANDING_ORDER`, `CARD_PAYMENT`, `ATM_WITHDRAWAL`, `FEE_CHARGE`.

**Categories:** `Housing & Utilities`, `Groceries & Food`, `Dining Out & Cafes`, `Transportation`, `Shopping & Retail`, `Subscriptions & Media`, `Health & Medical`, `Financial & Insurance`, `Salary & Main Income`, `Secondary Income`, `Transfers & P2P`, `Education & Childcare`, `Travel & Vacations`, `Cash & ATM`, `Miscellaneous & Other`.

Both lists are enforced when the AI answer is stored: an unknown category becomes `Miscellaneous & Other`, and a row with an unknown type is skipped and counted in the statement's `skipped_transactions`.

## Related pages

- [API overview](index.md)
- [Statement endpoints](statements.md)
- [Account and privacy endpoints](account.md)
