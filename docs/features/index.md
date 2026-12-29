---
layout: page
title: Features
permalink: /features/
---

This page describes everything Statement AI does, and what it deliberately leaves out. Exact requests and responses are in the [API reference](../api-reference/index.md); all numbers you can change are in [Configuration](../configuration/index.md).

## Statements

**Upload.** Users upload PDFs of up to 10 MB. The API checks the declared type, the content and the size before it stores anything. Oversized requests are refused before they are read.

**Background processing.** The upload is answered at once, and a worker does the slow part. Clients follow the status:

| Status | Meaning |
| --- | --- |
| `pending` | Waiting for a worker |
| `processing` | A worker is on it, including pauses between retries |
| `completed` | Transactions and summary are stored |
| `failed` | Given up; `error_code` says why, and the user can start it again |

**Retries.** Temporary problems such as timeouts or an overloaded AI are retried up to three times with growing pauses. Permanent errors fail at once, because repeating them would only cost money. A retry never creates duplicate transactions.

**Another try.** Users can have a failed statement processed again up to three times, without a new upload. Failed statements do not count towards the monthly limit.

**Duplicates.** The same file uploaded twice is recognized by its checksum. It is neither sent to the AI nor counted again; the API names the statement that already exists.

**Finding changes.** Apps that keep a copy of the data can ask for the statements that changed or were deleted since their last visit.

**Stuck jobs.** If a worker disappears, its job is delivered again. A statement that is still in processing after an hour, or waiting after a day, is marked as `failed` instead of hanging forever.

**Reading and deleting.** Users can list their statements, filter them by completion, sort them by upload time, open one with all its transactions, and download the original PDF. They can delete one statement or all of them. The PDF and the transactions are deleted with it.

## AI extraction

**What the AI extracts.** For each transaction: date, counterparty, description, signed amount, type and category. For each statement: a summary of at most three sentences and, if printed, the period, the balances, the currency and the bank. All texts are in English, whatever language the statement uses.

**Fixed lists.** There are 15 categories and 8 transaction types, so results can be compared and grouped. Both lists are in the [transaction reference](../api-reference/transactions.md#transaction-fields).

**Doubtful categories.** The AI marks a transaction with `category_unsure` if it does not know the merchant or if two categories fit about equally well. Apps can then ask the user to choose or confirm the category.

**Checked answers.** Every row is checked before it is stored. A row without a valid date, amount or type is skipped, and the statement reports how many were skipped in `skipped_transactions`. An unknown category becomes `Miscellaneous & Other`. Amounts are stored as exact decimals.

**Check of the balances.** If the statement shows an opening and a closing balance, the API checks whether the transactions add up to the difference. `balance_matches` tells the user whether anything is missing.

**Protection against hidden instructions.** The AI is told to treat the document as data and to ignore instructions inside it. This lowers the risk but cannot rule it out, so clients should [treat AI texts as untrusted](../security/index.md#input-validation-and-ai-output).

**Choice of AI.** Google Gemini or Mistral, for the whole server. Mistral is used through its EU endpoint. If the chosen provider fails, the statement fails; it is never sent to the other one. The models, the timeout and a monthly upload limit per user can be [configured](../configuration/index.md#ai) as well.

AI output can be wrong even when it passes all checks. Compare it with the original before you rely on it.

## Transactions

Transactions from all statements are available in one list. It can be:

- limited to one statement, one account, one category or a range of dates
- searched by text in description, counterparty and category
- sorted by date or amount, in both directions
- read page by page, with up to 200 entries per page

Users can correct the category of a transaction, for this one or for every transaction of the same payee. In the second case the API remembers the choice for future statements. The AI never overwrites a category the user has chosen.

**Learning from corrections.** With each new statement, the AI receives up to 100 of the user's own decisions as examples: first the saved rules, then single corrections, the newest first. This helps it with other spellings of the same merchant. Payees in `Transfers & P2P` are left out, because they are mostly private persons. Saved rules are still applied afterwards and always win over the AI. See [what is sent](../security/index.md#third-party-data-transfer).

## Bank accounts

Users can have several bank accounts. The API recognizes the account of a statement by its IBAN and creates unknown accounts by itself. Users can rename accounts, add them by hand, assign statements themselves, and filter statements and transactions by account. Deleting an account keeps its statements. Only the last four characters of the number are kept.

**Transfers between own accounts.** Money moved from one own account to another is not spending. The API recognizes this by the printed IBAN of the other side or by a name the user confirmed as their own, and connects both sides. Transactions that only have the same amount and a similar date are suggested; the user decides, and the decision is final. See the [rules](../api-reference/transactions.md#transfers-between-own-accounts).

## Accounts and security

**Registration.** New accounts must confirm their email address. The link works once and expires after an hour. Users can request a new one. Accounts that are never confirmed are deleted after a week.

**Login.** Users log in with their username or their email address. A login returns a short-lived access token and a refresh token that is replaced every time it is used. A login lasts until it is unused for 30 days. If the answer to a refresh gets lost, it can be repeated for a minute. Users can see on which devices they are logged in, and end one session or all of them. A password reset, and turning 2FA on or off, also ends all sessions.

**Passwords.** By default a password needs 12 characters and one special character, and must not be common, only digits, or similar to the username or email. Every rule can be configured. If the rules become stricter, users with a weaker password are asked to reset it at the next login.

**Password reset.** Users get a one-time link by email. The answer is the same whether or not the address is registered.

**Two-factor authentication.** Users can add an authenticator app and receive ten recovery codes that work once each. The secrets are stored encrypted. Operators can turn the feature off.

**Protection against abuse.** Every endpoint has a [rate limit](../configuration/index.md#rate-limits), with stricter ones for logins, emails and uploads. Repeated wrong passwords or codes block further attempts for a while, also when they come from many addresses.

**Separation of users.** Users only ever see their own data. Someone else's statement looks exactly like one that does not exist.

## Privacy

**Export.** Users can download their profile, statements, transactions, audit events and usage records as one JSON document. It contains a download path for every PDF.

**Account deletion.** Users can delete their account with everything in it. This needs the password and, with 2FA, a code.

**Automatic deletion.** A daily job deletes statements, usage records, audit events and unconfirmed accounts when their retention period ends. It also removes expired tokens and files that no longer belong to a statement. All periods can be [configured](../configuration/index.md#retention-and-usage-records).

**File names.** PDFs are stored under random names, because original names often contain personal data. They are only available through the download endpoint, after a login.

## Operations

**Audit log.** Security events and data changes are recorded, from logins to downloads and deletions. Events cannot be edited in the admin.

**Usage records.** One record per API request (route, status, duration, size) and one per request to the AI (provider, model, tokens or pages, duration, error type). They contain no request bodies, search terms or IP addresses, and can be turned off.

**Admin.** A Django admin shows these records. Outside development it is off until you enable it. Its login has a rate limit and asks for the second factor of accounts that use 2FA.

**Health check.** `/health/` tells load balancers and containers whether the database and the cache are reachable.

**Safe production start.** With `DEBUG=0` the application does not start with missing or publicly known secrets. HTTPS redirects, HSTS and secure cookies are on by default. See [Production checks](../configuration/index.md#production-checks).

**Database.** It runs with the included PostgreSQL container or with a hosted Supabase database.

**Email.** Messages go out through your SMTP server as plain text, with HTML as an option. The worker retries them if the server is unavailable.

## What it does not do

- It does not read PDFs locally. Every file is sent in full to Google Gemini or Mistral.
- It does not calculate totals, averages or budgets.
- It does not let users create or delete single transactions, or change their date, amount or text.
- It recognizes duplicates only if the files are identical. Two different PDFs of the same month become two statements.
- It has no endpoint to change a username, email address or password while logged in. A password is changed through the reset email.
- It does not scan files for malware.
- It has no web interface.

## Related pages

- [Getting started](../getting-started/index.md)
- [Building a client](../client-guide/index.md)
- [API reference](../api-reference/index.md)
- [Security and privacy](../security/index.md)
- [Architecture](../architecture/index.md)
