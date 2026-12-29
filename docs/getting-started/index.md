---
layout: page
title: Getting Started
permalink: /getting-started/
---

This guide takes you from an empty folder to your first processed bank statement on your own computer. You need:

- Docker with Docker Compose
- Git, `curl` and Python 3 in a terminal (Linux, macOS or WSL)
- a Gemini API key from [Google AI Studio](https://aistudio.google.com/apikey), or a Mistral API key, see [AI](../configuration/index.md#ai)

You do not need a real bank statement; step 4 creates a test PDF.

## Step 1: Get the code and configure it

```bash
git clone https://github.com/unq0de/statement_ai.git
cd statement_ai
cp .env.example .env
chmod 600 .env
```

Open `.env` and set these four values:

| Variable | Value |
| --- | --- |
| `SECRET_KEY` | output of `python3 -c "import secrets; print(secrets.token_urlsafe(50))"` |
| `DEBUG` | `1`, for local use only |
| `GEMINI_API_KEY` | your key. For Mistral set `AI_PROVIDER=mistral` and `MISTRAL_API_KEY` instead |
| `POSTGRES_PASSWORD` | any password you choose |

With `DEBUG=1`, emails are written to a log instead of being sent, so you need no mail server.

## Step 2: Start it

```bash
docker compose -f docker-compose.yml -f docker-compose.dev.yml up -d --build
```

The first start takes a few minutes. Then check it:

```bash
curl http://localhost:8001/health/
```

```json
{"status": "ok"}
```

If you get something else, see [Troubleshooting](../troubleshooting/index.md#docker-compose-fails-to-start).

## Step 3: Create a user and log in

Register:

```bash
curl -X POST http://localhost:8001/api/auth/register/ \
  -H "Content-Type: application/json" \
  -d '{"username":"alice","email":"alice@example.com","password":"Correct-Horse-77"}'
```

A new account must confirm its email address first. Locally, the email is in the worker log. This prints the two values from its link:

```bash
docker compose logs worker | grep -o "uid=[^ ]*" | tail -n 1
```

```text
uid=MQ&token=d2kq8f-0c5a...
```

Send both values back:

```bash
curl -X POST http://localhost:8001/api/auth/register/confirm/ \
  -H "Content-Type: application/json" \
  -d '{"uid":"MQ","token":"d2kq8f-0c5a..."}'
```

Log in and keep the access token in a variable. The email address works as `username`, too:

```bash
TOKEN=$(curl -s -X POST http://localhost:8001/api/auth/login/ \
  -H "Content-Type: application/json" \
  -d '{"username":"alice","password":"Correct-Horse-77"}' \
  | python3 -c "import json, sys; print(json.load(sys.stdin)['access'])")
```

The token is valid for 15 minutes. If a later command answers `401`, run this one again.

## Step 4: Upload a statement

Create test PDFs with invented data, then upload one:

```bash
python3 tools/generate_test_statement_pdfs.py

curl -X POST http://localhost:8001/api/statements/upload/ \
  -H "Authorization: Bearer $TOKEN" \
  -F "file=@testdata/statement_valid_1.pdf"
```

```json
{
  "message": "Bank statement accepted for processing.",
  "statement_id": 1,
  "processing_status": "pending",
  "status_url": "/api/statements/1/status/"
}
```

The worker now sends the PDF to the AI in the background.

## Step 5: Read the result

Ask for the status until `processing_status` is `completed`. Use the `statement_id` from your upload:

```bash
curl http://localhost:8001/api/statements/1/status/ \
  -H "Authorization: Bearer $TOKEN"
```

Then read the transactions:

```bash
curl http://localhost:8001/api/transactions/ \
  -H "Authorization: Bearer $TOKEN"
```

```json
{
  "count": 5,
  "next": null,
  "previous": null,
  "results": [
    {
      "id": 5,
      "date": "2026-10-17",
      "payee_payer": "Transfer",
      "description": "Incoming transfer",
      "amount": "200.00",
      "transaction_type": "TRANSFER_IN",
      "category": "Transfers & P2P"
    }
  ]
}
```

The example shows one of the five entries. The texts and categories come from the AI, so yours can differ. If the status is `failed`, the reason is in `docker compose logs worker`; see [Troubleshooting](../troubleshooting/index.md#a-statement-ends-up-failed).

## Step 6: Correct a category

Take the `id` of a transaction from the answer above, here `5`, and choose one of the [categories](../api-reference/transactions.md#transaction-fields):

```bash
curl -X PATCH http://localhost:8001/api/transactions/5/ \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"category":"Secondary Income","apply_to_payee":true}'
```

With `apply_to_payee`, all transactions of this payee get the category, and so will future ones.

## Optional: open the admin

```bash
docker compose exec web python manage.py createsuperuser
```

Then log in at `http://localhost:8001/admin/` to see usage records and the audit log.

## Stop it

```bash
docker compose down
```

Your data is kept for the next start. `docker compose down -v` also deletes the database and all uploaded files.

## Next steps

- [Building a client](../client-guide/index.md): connect your own app or website
- [Features](../features/index.md): everything the API can do
- [API reference](../api-reference/index.md): every endpoint
- [Deployment](../deployment/index.md): what to do before real users come
