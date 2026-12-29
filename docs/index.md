---
layout: home
title: Statement AI
---

Statement AI is a REST API that reads bank statement PDFs with Google Gemini or Mistral. It stores every transaction with a date, amount, counterparty, type and category, and adds a short summary of each statement.

It is made for developers who want to build a budgeting app, a finance dashboard or a data pipeline without writing their own PDF extraction. There is no web interface.

**New here?** [Getting started](getting-started/index.md) takes you from an empty folder to your first processed statement.

## How it works

1. A user registers, confirms the email address and logs in.
2. The user uploads a PDF. The API checks it and answers at once with `202 Accepted`.
3. A background worker sends the PDF to the AI, checks the answer and stores the result.
4. The client asks for the status until the statement is `completed`.
5. The user reads the transactions, exports the data or deletes it.

## Find what you need

| I want to | Page |
| --- | --- |
| try it on my computer | [Getting started](getting-started/index.md) |
| know what it can do | [Features](features/index.md) |
| connect my own app or website | [Building a client](client-guide/index.md) |
| look up an endpoint | [API reference](api-reference/index.md) |
| look up a setting or a limit | [Configuration](configuration/index.md) |
| choose a database, update, or run it without Docker | [Installation](installation/index.md) |
| run it for real users, back it up or monitor it | [Deployment](deployment/index.md) |
| know how data is protected | [Security and privacy](security/index.md) |
| understand how it is built | [Architecture](architecture/index.md) |
| change the code | [Development](development/index.md) |
| solve a problem | [Troubleshooting](troubleshooting/index.md) |

## Before you use real bank statements

Every uploaded PDF is sent in full to the AI provider you choose, Google or Mistral. What they may do with it depends on your plan and settings there. Read [Third-party data transfer](security/index.md#third-party-data-transfer) first.

The source code is on [GitHub](https://github.com/unq0de/statement_ai) under the MIT license.
