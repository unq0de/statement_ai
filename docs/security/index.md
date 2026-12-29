---
layout: page
title: Security and Privacy
permalink: /security/
---

This page describes how Statement AI protects financial data, and where the limits are. It is not a compliance statement or legal advice.

## What is stored, and where

| Data | Location | Notes |
| --- | --- | --- |
| Refresh tokens | PostgreSQL | Only their ID and expiry, for revocation. |
| Sessions | PostgreSQL | Device name (sent by the client, or the `User-Agent`), last use and expiry. No IP address. |
| Users and passwords | PostgreSQL | Django's default password hashing. |
| Statements, transactions, AI evaluations | PostgreSQL | Plain text columns. The application adds no field-level encryption. |
| Uploaded PDFs | `media/` volume (`media_data` in Compose) | Stored unencrypted by the application under `statements/YYYY/MM/` with random names. The original filename is not kept. |
| TOTP secrets | PostgreSQL | Encrypted with Fernet using `TWO_FACTOR_ENCRYPTION_KEY`. |
| Recovery codes and login challenges | PostgreSQL | Only hashes are stored: HMAC-SHA256 for recovery codes, SHA-256 for challenges. |
| API usage, AI usage, audit events | PostgreSQL | No request bodies, query strings, IP addresses or PDF content. |
| Rate-limit and failed-login counters | Redis cache | Keyed by HMAC digests, not by raw IP addresses, usernames or emails. |

Encryption of the database and of the media volume at rest is up to your infrastructure.

## Account numbers

The AI reports the IBAN of a statement and, if printed, of the other side of each transaction. The API checks them, keeps an HMAC-SHA256 with `ACCOUNT_NUMBER_KEY` and, for own accounts, the last four characters, and drops the rest. A plain hash would not be enough, because valid IBANs can be tried one by one. The hash also contains the user ID, so equal numbers of different users cannot be linked.

IBANs in texts from the AI, such as `payee_payer` and `description`, and in names entered by the user are shortened to their last four characters before they are stored. This includes numbers that look like an IBAN but have a wrong checksum, because the AI may misread a digit. Other references of the same form may therefore be shortened too. Transactions stored before this rule existed are not changed, and the uploaded PDFs still contain the full numbers.

## Data isolation

Every `BankStatement` belongs to one Django user, and every `Transaction` belongs to a statement. The API views filter by the authenticated user before returning or deleting anything. Requesting someone else's statement or transaction returns `404`, the same as a missing one.

## Authentication and authorization

Every endpoint requires a valid JWT unless it is explicitly public (registration, confirmation, resend, login, 2FA login, refresh, password reset). A missing or invalid token returns `401 Unauthorized`.

Tokens can be revoked. A password change or reset invalidates all existing tokens and logins that still wait for a second factor. Enabling or disabling 2FA and logging out everywhere also invalidate all tokens, through an `auth_version` claim that is checked on every request. Each refresh token is replaced when it is used and keeps working for another 60 seconds, so that a lost answer does not log the user out. This grace period ends at once when the session does. The refresh endpoint applies the same checks and also refuses inactive or deleted users.

New accounts are inactive until the email address is confirmed. Accounts that an administrator disabled cannot use the confirmation flow to come back. One email address can belong to only one active account. Confirmation and password-reset links use different token types, are single-use, and expire after `PASSWORD_RESET_TIMEOUT` seconds (one hour by default). Their `uid` and `token` travel in the URL fragment, so browsers do not send them in HTTP requests or referrer headers.

Emails are sent by the worker. Response times therefore do not reveal whether an address is registered, and no usable token passes through Redis. Registration does reveal whether a *username* is taken.

Users can log in with their username or their email address. An unknown address goes through the same single password check as a wrong password and gets the same answer. New usernames cannot contain `@`, so nobody can register the email address of another person as a username. Older usernames with `@` still work, unless they equal the email address of another active account: then the owner of the address is meant, and the other user logs in with their own email address. The admin login accepts only the username.

Password confirmation is required to delete an account and to start, disable or re-key two-factor authentication. With 2FA enabled, deleting the account also needs a code.

## Admin

The Django admin can reach every account. It is off by default when `DEBUG=0`. Its login has the same failure limits as the API login, is audited, and asks for the second factor if the account has 2FA enabled. Admins enroll through the API like any other user. 2FA is not forced, so enable it for every admin account.

## Optional two-factor authentication

Users can enroll in TOTP with an authenticator app. Enrollment needs the account password and a code from the app. TOTP secrets are encrypted at rest. Set a stable `TWO_FACTOR_ENCRYPTION_KEY` in production: if it is omitted, the key is derived from `SECRET_KEY`, and rotating `SECRET_KEY` would make enrolled devices unusable.

For an enrolled user, a correct password returns a single-use challenge (five minutes by default) instead of tokens. A TOTP code or an unused recovery code is required to complete the login. Details:

- TOTP codes are accepted within one 30-second step either side of the current one, and a code that has been used once is never accepted again.
- A challenge is burned after `TWO_FACTOR_MAX_CHALLENGE_ATTEMPTS` wrong codes.
- At most 10 wrong codes per account and hour are accepted, across all challenges.
- Recovery codes are stored as keyed hashes (`RECOVERY_CODE_KEY`) and work once.
- Setup, disable, recovery-code replacement and challenge verification are rate-limited and audited.

`TWO_FACTOR_ENABLED=0` turns the feature off for the whole deployment. By default it is on, and users stay on password-only login until they enroll. The API does not render QR codes; the client should render `otpauth_url` and show recovery codes only once.

## Passwords

Passwords are stored with Django's default hashing. The [password rules](../configuration/index.md#authentication-and-passwords) also apply to existing accounts: a user whose correct password no longer meets them must reset it before logging in. Only someone who enters the correct password sees that message.

Requests for a password reset or a new confirmation email get the same answer whether or not an account matches.

## Rate limiting

Every request under `/api/` is rate-limited before authentication and permission checks. Global and per-endpoint quotas use atomic fixed-window counters in the Django cache. Requests carrying a valid, unexpired access token are counted per user; all others per IP address. Failed logins are counted per IP address and username, and repeated failures trigger a cooldown. Attempts with the email address count for the username of the account, so using both gives no extra guesses. This has a side effect: someone who triggers the cooldown with an email address and then tries a username can see whether both belong to the same account. A second counter covers all addresses together, which stops distributed guessing. The price is that someone who knows a username can lock its owner out for up to an hour. All limits are listed under [Configuration](../configuration/index.md#rate-limits).

Operational notes:

- `REDIS_URL` is required when `DEBUG=0`. Without it, startup fails instead of silently using a per-process cache.
- Compose runs Redis without key eviction (`noeviction`), so memory pressure cannot silently reset counters. Monitor its memory use. If the cache is unreachable, requests fail rather than bypassing the limits.
- `NUM_PROXIES` defaults to `0`: the connection's remote address is used and `X-Forwarded-For` is ignored. Behind a trusted reverse proxy, set it to the exact number of trusted proxy hops, and make sure the proxy removes client-supplied forwarding headers. Do not expose the application directly while trusting forwarded addresses.

## File handling

Oversized requests are rejected before they are read. Uploads are checked for content type, file signature and size before they are stored. PDFs are saved in the media directory and tied to the owner. The authenticated download endpoint is the only way to retrieve a file, and it checks ownership. Files are not scanned for malware.

Whenever a statement is deleted, by the user, with the account, in the admin or by the cleanup, a signal removes the file after the database commit. The daily cleanup removes files that were left behind.

## Input validation and AI output

Request bodies are validated by DRF serializers. Every row of the reply is validated before it is stored: date, amount, type and category must be valid, and texts are cut to a maximum length. Unusable rows are counted in `skipped_transactions`.

A PDF can contain hidden text that tries to give the AI instructions. The request tells the AI to treat the document and the examples of earlier categories as data only, but no prompt can guarantee that. Clients must treat `ai_evaluation`, `payee_payer` and `description` as untrusted text.

## Third-party data transfer

Every uploaded PDF is sent in full to the provider in `AI_PROVIDER`, and never to the other one, not even when a request fails. Whoever operates the service for real users is responsible for a legal basis, a data processing agreement with the provider, and a plan whose data-use terms fit the data. Choosing a European provider helps with this but does not replace it.

Along with the PDF, the provider receives up to 100 payees with the category the user chose for them, from category rules and corrected transactions. They come only from the owner of the statement and may stem from other statements. Payees in `Transfers & P2P` are left out, so that names of private persons are not sent needlessly. A private person whom the user put in another category, such as a landlord, is included. IBANs are shortened, and amounts, dates and descriptions are not part of the examples.

**Google Gemini.** Google's terms differ between paid and free usage; read the [Gemini API Additional Terms of Service](https://ai.google.dev/gemini-api/terms) instead of relying on a summary here. As a rule, do not use a free-tier key with real financial data.

**Mistral.** A French company. Check these points, as of December 2026:

- **Location:** only `https://api.eu.mistral.ai`, the default here, promises to process requests in EU and EFTA countries. `https://api.mistral.ai` does not commit to a location. Account and billing data may still be handled elsewhere. See [Regional inference](https://docs.mistral.ai/inference/regional-inference).
- **Training:** API requests may be used to improve Mistral's services until you [opt out](https://help.mistral.ai/en/articles/455207) in the Admin Panel under **Privacy**.
- **Storage:** by default Mistral may keep requests for a while, for example to detect abuse. [Zero data retention](https://docs.mistral.ai/admin/monitor-comply/zero-data-retention) must be requested and approved. This API only uses endpoints that support it, but it does not cover preview models.
- **Contract:** the [Data Processing Addendum](https://legal.mistral.ai/terms/data-processing-addendum).

The database is a separate question. With Supabase, the region of the project decides where statements and transactions are stored.

## Audit log and usage records

Every `AuditEvent` has a time, the user, a type, the outcome and the ID of what was changed. These types exist:

| Types | What is recorded |
| --- | --- |
| `auth.registration.*`, `auth.registration_confirmation.*` | Registration, requested links, confirmation and failed confirmation |
| `auth.login.*`, `auth.logout`, `auth.session.ended` | Success, failure, rejected weak password, requested and failed second factor, logout, ended session |
| `auth.password_reset.*` | Requested, completed, failed |
| `auth.two_factor.*` | Setup, enabling, disabling, new recovery codes, and failed attempts of each |
| `statement.*` | Upload accepted or refused by the monthly limit, processing and its result, another try, assigned account, download, deletion |
| `transaction.updated`, `category_rule.deleted` | Corrections, with the names of the changed fields but not their values |
| `account_record.*`, `own_name.*` | Bank accounts and own names added, changed or deleted |
| `data.exported`, `account.deleted`, `account.delete.rejected` | Export and account deletion |
| `api.rate_limit.exceeded` | The first refused request of each time window |

In Django admin, audit events cannot be added, changed or deleted by hand. API usage and AI usage records can be browsed and filtered but not added or edited. Usage tracking can be turned off with `API_USAGE_TRACKING_ENABLED=0`; audit events are always recorded.

## Retention and erasure

The cleanup command `delete_expired_data` is started daily by the `beat` container and run by the worker. It deletes:

| What | When |
| --- | --- |
| Bank statements, with their PDFs and transactions | older than `DATA_RETENTION_DAYS`, measured from `uploaded_at` |
| API usage records and AI usage records | older than `API_USAGE_RETENTION_DAYS` |
| Audit events | older than `AUDIT_LOG_RETENTION_DAYS` |
| IDs of deleted statements | older than 365 days |
| 2FA login challenges, sessions and refresh-token records | expired |
| Accounts that never confirmed their email | older than `UNCONFIRMED_ACCOUNT_RETENTION_DAYS` |
| Stored PDFs without a statement | older than one day |

Users can also erase data themselves. `DELETE /api/statements/<id>/` and `/api/statements/delete-all/` remove statements, and `DELETE /api/auth/account/` removes the user, statements, transactions and PDFs. Account deletion is a hard delete, not a soft delete. Usage records and audit events survive it with the user reference set to null.

`GET /api/auth/export/` returns the user's profile, statements, bank accounts, own names, category rules, sessions, audit events and usage records as JSON, which supports access and portability requests. It does not include password hashes or 2FA secrets.

## Supabase

Supabase can make tables in the `public` schema available through its Data API to anyone who has the project's publishable (`anon`) key. Django creates its tables without row-level security. Newer Supabase defaults no longer expose new tables automatically, but do not rely on that: check it. Statement AI only uses the direct PostgreSQL connection, so close that second door:

1. In the Supabase dashboard, open the overview of the **Data API** integration and turn the Data API off. Supabase describes this under [Securing your API](https://supabase.com/docs/guides/api/securing-your-api).
2. If another application needs the Data API, enable row-level security instead. Run this in the SQL editor, and again after updates that add tables:

```sql
do $$ declare t record; begin
  for t in select tablename from pg_tables where schemaname = 'public' loop
    execute format('alter table public.%I enable row level security', t.tablename);
  end loop;
end $$;
```

Without policies, this blocks the public API completely. Django keeps working, because its database user owns the tables. Test it on a copy first if you connect with a different user.

To check, this query must return no rows, unless the Data API is off:

```sql
select tablename from pg_tables where schemaname = 'public' and not rowsecurity;
```

## Known limitations

- The Compose setup serves the API with gunicorn over plain HTTP; TLS termination is left to a reverse proxy in front of it.
- Statements, transactions and PDFs are not encrypted by the application.
- A stolen refresh token can be used for as long as the session lives. The user can see and end sessions, but there is no automatic detection of reuse.
- Two-factor authentication cannot be made mandatory, not even for admins.
- Uploaded files are not scanned for malware.

## Before you go live

- Work through the [deployment checklist](../deployment/index.md#checklist).
- [Replace](../deployment/index.md#replace-a-key) `GEMINI_API_KEY`, `MISTRAL_API_KEY` and `SECRET_KEY` if they may have been exposed.
- Have an independent penetration test done before real customers use the service.

## Related pages

- [Features](../features/index.md)
- [Configuration](../configuration/index.md)
- [Deployment](../deployment/index.md)
- [Troubleshooting](../troubleshooting/index.md)
