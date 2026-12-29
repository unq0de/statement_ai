---
layout: page
title: Building a Client
permalink: /client-guide/
---

This guide shows how to connect your own app or website to Statement AI, from registration to a list of transactions. It explains the order of the calls and what users should see. Every field and error is in the [API reference](../api-reference/index.md).

The examples are plain JavaScript for a browser, without any library. Together they form a small working client. The same steps apply to every other language.

## Before you start

1. Have the API running, for example with [Getting started](../getting-started/index.md).
2. If your client is a website, add its address to [`CORS_ALLOWED_ORIGINS`](../configuration/index.md#core), such as `https://app.example.com`. With `DEBUG=1`, every website is allowed.
3. Plan two pages that are opened from emails: one confirms an email address, the other sets a new password. Put their addresses in [`REGISTRATION_CONFIRMATION_URL` and `PASSWORD_RESET_URL`](../configuration/index.md#email).

## Step 1: Send requests

All other steps use these functions. `api()` adds the access token, renews it when it has expired, and turns every error answer into an exception with a `code`.

```js
const API = "http://localhost:8001/api";
let tokens = null; // { access, refresh }
let refreshing = null;

function send(path, { method = "GET", body, auth = true } = {}) {
  const headers = {};
  if (auth) headers.Authorization = `Bearer ${tokens.access}`;
  if (body && !(body instanceof FormData)) {
    headers["Content-Type"] = "application/json";
    body = JSON.stringify(body);
  }
  return fetch(API + path, { method, headers, body });
}

async function read(response) {
  const data = await response.json();
  if (response.ok) return data;
  throw Object.assign(new Error(data.code), { code: data.code, status: response.status, data });
}

async function api(path, options = {}) {
  let response = await send(path, options);
  if (response.status === 401 && options.auth !== false) {
    await refresh();
    response = await send(path, options);
  }
  return read(response);
}

// Requests that fail at the same moment share one refresh.
function refresh() {
  refreshing ??= send("/auth/refresh/", { method: "POST", body: { refresh: tokens.refresh }, auth: false })
    .then(read)
    .then((answer) => { tokens = answer; })
    .finally(() => { refreshing = null; });
  return refreshing;
}
```

Three rules matter here:

- **Store both tokens after every refresh.** Each refresh returns a new refresh token, and the old one soon stops working.
- **Send no `Authorization` header to public endpoints.** In the examples this is `auth: false`.
- **Only a `401` from the refresh means that the user must log in again.** After a network error, `429` or `503`, keep the tokens and try later.

Anyone who has the refresh token can use the account. In a mobile app, keep it in the secure storage of the system. In a browser, every script on your page can read what your code can read, so load no scripts you do not trust.

## Step 2: Register and confirm the email address

```js
function register(username, email, password) {
  return api("/auth/register/", { method: "POST", body: { username, email, password }, auth: false });
}
```

Then tell the user to look for an email. If a field is not accepted, the answer names it: `{"password": ["This password is too common."], "code": "invalid_input"}`. Show these messages next to the field.

The link in the email opens your confirmation page. The two values are behind the `#`, so read them in the browser:

```js
async function confirmEmail() {
  const values = new URLSearchParams(location.hash.slice(1));
  history.replaceState(null, "", location.pathname); // Remove the token from the address bar.
  return api("/auth/register/confirm/", {
    method: "POST",
    body: { uid: values.get("uid"), token: values.get("token") },
    auth: false,
  });
}
```

If this fails with `invalid_link`, the link was used before or is too old. Offer to [send a new one](../api-reference/authentication.md#resend-the-confirmation-email).

The page for a new password works in the same way: read both values, ask for the password and send all three to [`/auth/password-reset/confirm/`](../api-reference/authentication.md#confirm-a-password-reset).

## Step 3: Log in

Users can type their username or their email address; send either one as `username`. If the account uses two-factor authentication, the first answer contains a challenge instead of tokens:

```js
async function logIn(username, password, askForCode) {
  let answer = await api("/auth/login/", { method: "POST", body: { username, password }, auth: false });
  if (answer.mfa_required) {
    const code = await askForCode();
    answer = await api("/auth/login/2fa/", {
      method: "POST",
      body: { challenge: answer.challenge, code },
      auth: false,
    });
  }
  tokens = { access: answer.access, refresh: answer.refresh };
  return answer.username;
}
```

`askForCode` is your own function that shows an input field. Also offer a field for a recovery code, and send that as `recovery_code` instead of `code`. A mobile app should send a `device_name` with the request that completes the login, so the user recognizes it in the [list of sessions](../api-reference/authentication.md#list-sessions).

| `code` | What to tell the user |
| --- | --- |
| `no_active_account` | The login data is wrong, or the email address is not confirmed yet. The API does not say which. |
| `password_reset_required` | The password no longer meets the rules. Offer a password reset. |
| `invalid_two_factor_challenge` | The code is wrong or too old. They can try again with the same challenge a few times, then they have to log in again. |
| `rate_limited` | Too many attempts. Wait before the next one. |

## Step 4: Upload a statement and wait for it

The upload is answered at once, and the AI needs longer. So ask for the status until it is final:

```js
async function uploadStatement(file) {
  const body = new FormData();
  body.append("file", file, "statement.pdf");
  const { statement_id } = await api("/statements/upload/", { method: "POST", body });
  return waitForStatement(statement_id);
}

async function waitForStatement(id) {
  for (;;) {
    const status = await api(`/statements/${id}/status/`);
    if (["completed", "failed"].includes(status.processing_status)) return status;
    await new Promise((resolve) => setTimeout(resolve, 3000));
  }
}
```

A user may send [120 requests per minute](../configuration/index.md#rate-limits), so one every three seconds is fine. A statement can take several minutes. Let the user leave the page; the worker continues without the client, and `GET /api/statements/` shows the status later.

- **`duplicate_statement`:** the user already has this file. The answer contains its `statement_id`, so you can open that one.
- **`monthly_limit_reached`:** show how much is left with [`GET /api/usage/`](../api-reference/statements.md#monthly-usage) before the user picks a file.
- **`failed`:** the [`error_code`](../api-reference/statements.md#check-processing-status) says whether another try helps. If it does, offer a button that calls [`/retry/`](../api-reference/statements.md#process-a-failed-statement-again) and wait again.

## Step 5: Show the transactions

```js
async function loadTransactions(statementId) {
  const all = [];
  for (let page = 1; ; page += 1) {
    const answer = await api(`/transactions/?statement_id=${statementId}&page_size=200&page=${page}`);
    all.push(...answer.results);
    if (!answer.next) return all;
  }
}

function spending(transactions) {
  const cents = transactions
    .filter((item) => !item.own_transfer)
    .map((item) => Math.round(Number(item.amount) * 100))
    .filter((amount) => amount < 0);
  return cents.reduce((sum, amount) => sum + amount, 0) / 100;
}
```

The API does not calculate totals, so your client does. Keep in mind:

- **Leave out `own_transfer`.** Otherwise money moved between two own accounts counts as spending and as income.
- **Calculate in cents or with a decimal type.** `amount` is a string because decimal numbers such as `0.1` are not exact in most languages.
- **Do not add up different currencies.** The [statement](../api-reference/statements.md#statement-fields) has the `currency`, the transaction does not.
- **Say when something is missing.** This is the case if `skipped_transactions` is above `0` or `balance_matches` is `false`. Offer the original PDF for comparison.
- **Treat texts as untrusted.** `payee_payer`, `description`, `ai_evaluation` and `bank_name` come from the PDF and the AI. Insert them as text, for example with `textContent`, never as HTML.

## Step 6: Let the user correct the result

```js
function setCategory(transaction, category, forAllOfThisPayee) {
  return api(`/transactions/${transaction.id}/`, {
    method: "PATCH",
    body: { category, apply_to_payee: forAllOfThisPayee },
  });
}
```

- If `category_unsure` is `true`, ask the user. Sending the same category again confirms it.
- `apply_to_payee` also changes other transactions, so load the list again afterwards. It needs a `payee_payer` that is not empty.
- If `suggested_match_ids` is not empty, ask whether both belong to one transfer between own accounts. Send the answer as described under [Transfers between own accounts](../api-reference/transactions.md#transfers-between-own-accounts).

The more users correct, the better the next statements are [categorized](../features/index.md#transactions).

## Step 7: Keep a copy up to date

A client that stores the data itself does not have to load everything every time. It asks for the statements that changed or were deleted since the last visit. The steps are under [Find changes](../api-reference/statements.md#find-changes).

Do not use the `id` of a transaction as a permanent key: it changes when the statement is processed again.

## Handle errors

Decide by `code`, not by the text, because texts can change. The [list of codes](../api-reference/index.md#errors) is complete.

| Answer | What the client should do |
| --- | --- |
| `400` | Show the messages next to the fields. Do not repeat the same request. |
| `401` | Refresh once, then ask for the login. |
| `404` | The item is gone. Remove it from the screen. |
| `409` | It already exists or is in another state. Load it again. |
| `429` | Wait for the seconds in the `Retry-After` header. |
| `500`, `503`, no answer | Try again later, with growing pauses. After an upload, look into the list of statements first. |

## Offer users control over their data

Users expect to find these in the settings of an app. Each one is a single request:

- [devices that are logged in](../api-reference/authentication.md#list-sessions), and logout from all of them
- [two-factor authentication](../api-reference/authentication.md#start-2fa-setup): show `otpauth_url` as a QR code, then the recovery codes once
- [export of all data](../api-reference/account.md#export-personal-data)
- [deletion of the account](../api-reference/account.md#delete-the-account)

Turning 2FA on or off ends all sessions, so continue with the login afterwards.

## Related pages

- [API reference](../api-reference/index.md)
- [Features](../features/index.md)
- [Configuration](../configuration/index.md)
- [Troubleshooting](../troubleshooting/index.md)
