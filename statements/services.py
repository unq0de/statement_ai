import json
import logging
import re
import time
from datetime import date
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

import httpx2
from celery.exceptions import SoftTimeLimitExceeded
from django.conf import settings
from django.db import transaction as db_transaction
from google import genai as google_genai
from google.genai import errors as genai_errors
from google.genai import types

from . import mistral
from .account_numbers import hash_iban, mask_ibans, normalize_iban
from .accounts import account_for_iban
from .categories import carry_over_decisions, load_examples, load_rules, normalize_name
from .extraction import (
    ALLOWED_CATEGORIES,
    ALLOWED_TYPES,
    DEFAULT_CATEGORY,
    RESPONSE_SCHEMA,
    SYSTEM_INSTRUCTION,
    USER_INSTRUCTION,
    ProcessingError,
    StatementProcessingError,
    TemporaryProcessingError,
    looks_encrypted,
    record_ai_usage,
)
from .models import BankStatement, Transaction
from .transfers import recalculate_transfers, statements_connected_to
from .usage import lock_user

logger = logging.getLogger(__name__)

MAX_EVALUATION_LENGTH = 2000
MAX_DESCRIPTION_LENGTH = 1000
MAX_PAYEE_LENGTH = Transaction._meta.get_field('payee_payer').max_length
MAX_BANK_NAME_LENGTH = BankStatement._meta.get_field('bank_name').max_length
MAX_AMOUNT = Decimal('9999999999.99')  # Transaction.amount: 12 digits, 2 decimals.


def error_code_for(error):
    if isinstance(error, ProcessingError):
        return error.code
    if isinstance(error, (TimeoutError, httpx2.TimeoutException, SoftTimeLimitExceeded)):
        return 'timeout'
    if isinstance(error, genai_errors.APIError):
        return 'timeout' if error.code == 504 else 'ai_unavailable'
    if isinstance(error, httpx2.TransportError):
        return 'ai_unavailable'
    return 'internal_error'


def _get_gemini_client():
    if not settings.GEMINI_API_KEY:
        raise StatementProcessingError('GEMINI_API_KEY is not configured.', 'ai_unavailable')

    return google_genai.Client(
        api_key=settings.GEMINI_API_KEY,
        # Milliseconds. Without a timeout a hanging request blocks a worker forever.
        http_options=types.HttpOptions(timeout=settings.AI_TIMEOUT_SECONDS * 1000),
    )


def _request_extraction(statement):
    """Send the PDF to the configured AI and return its raw answer.

    There is deliberately no fallback to the other provider: whoever chose one
    for data protection must not end up at the other after a failure.
    """
    with statement.file.open('rb') as pdf:
        pdf_bytes = pdf.read()
    examples = _examples_as_json(statement.user_id)
    if settings.AI_PROVIDER == 'mistral':
        return mistral.request_extraction(statement, pdf_bytes, examples)
    return _request_gemini(statement, pdf_bytes, examples)


def _examples_as_json(user_id):
    """The part of the request described in SYSTEM_INSTRUCTION, or None."""
    examples = load_examples(user_id)
    return json.dumps({'category_examples': examples}, ensure_ascii=False) if examples else None


def _request_gemini(statement, pdf_bytes, examples):
    client = _get_gemini_client()
    model_name = settings.GEMINI_MODEL
    started_at = time.monotonic()
    try:
        response = client.models.generate_content(
            model=model_name,
            contents=[
                types.Part.from_bytes(data=pdf_bytes, mime_type='application/pdf'),
                *([examples] if examples else []),
                USER_INSTRUCTION,
            ],
            config=types.GenerateContentConfig(
                system_instruction=SYSTEM_INSTRUCTION,
                response_mime_type='application/json',
                response_json_schema=RESPONSE_SCHEMA,
                temperature=0,
            ),
        )
    except Exception as error:
        record_ai_usage(statement, 'gemini', model_name, started_at, error_type=type(error).__name__)
        temporary = isinstance(error, (httpx2.TransportError, genai_errors.ServerError)) or (
            isinstance(error, genai_errors.ClientError) and error.code == 429
        )
        if temporary:
            raise TemporaryProcessingError(type(error).__name__, error_code_for(error)) from error
        refused = isinstance(error, genai_errors.ClientError) and error.code == 400
        if refused and looks_encrypted(pdf_bytes):
            raise StatementProcessingError('The PDF is encrypted.', 'password_protected') from error
        raise

    usage = getattr(response, 'usage_metadata', None)
    record_ai_usage(
        statement, 'gemini', model_name, started_at,
        prompt_tokens=getattr(usage, 'prompt_token_count', None),
        completion_tokens=getattr(usage, 'candidates_token_count', None),
        total_tokens=getattr(usage, 'total_token_count', None),
    )
    return getattr(response, 'text', None) or ''


def _parse_answer(text):
    text = text.strip().removeprefix('```json').removeprefix('```').removesuffix('```')
    try:
        # Decimal keeps amounts exact; float would round large values.
        data = json.loads(text, parse_float=Decimal)
    except ValueError as error:
        raise StatementProcessingError('The AI did not return JSON.', 'invalid_ai_answer') from error

    if isinstance(data, dict) and data.get('is_bank_statement') is False:
        raise StatementProcessingError('The document is not a bank statement.', 'not_a_statement')
    if not isinstance(data, dict) or not isinstance(data.get('transactions'), list):
        raise StatementProcessingError('The AI returned an unexpected structure.', 'invalid_ai_answer')
    return data


def _clean_text(value, max_length):
    if not isinstance(value, str):
        return ''
    # PostgreSQL cannot store NUL characters or half of a surrogate pair. Mask
    # before cutting, because half an IBAN would no longer be recognized.
    value = value.replace('\0', '').encode(errors='ignore').decode()
    return mask_ibans(value).strip()[:max_length]


def _parse_amount(value):
    if isinstance(value, bool) or not isinstance(value, (int, float, str, Decimal)):
        raise ValueError('amount')
    try:
        amount = Decimal(str(value))
        if not amount.is_finite() or abs(amount) > MAX_AMOUNT:
            raise ValueError('amount')
        return amount.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    except InvalidOperation as error:
        raise ValueError('amount') from error


def _parse_date(value):
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError) as error:
        raise ValueError('date') from error


def _or_none(parse, value):
    try:
        return parse(value)
    except ValueError:
        return None


def _read_details(data):
    """Facts printed on the statement. Unusable values are dropped one by one."""
    start = _or_none(_parse_date, data.get('period_start'))
    end = _or_none(_parse_date, data.get('period_end'))
    if start and end and start > end:
        start = end = None
    currency = _clean_text(data.get('currency'), 10).upper()
    return {
        'period_start': start,
        'period_end': end,
        'opening_balance': _or_none(_parse_amount, data.get('opening_balance')),
        'closing_balance': _or_none(_parse_amount, data.get('closing_balance')),
        'currency': currency if re.fullmatch('[A-Z]{3}', currency) else None,
        'bank_name': _clean_text(data.get('bank_name'), MAX_BANK_NAME_LENGTH) or None,
    }


def _balance_matches(details, transactions):
    opening, closing = details['opening_balance'], details['closing_balance']
    if opening is None or closing is None:
        return None
    return opening + sum(row.amount for row in transactions) == closing


def _build_transaction(statement, row, rules):
    """Raise ValueError naming the field that makes the row unusable."""
    if not isinstance(row, dict):
        raise ValueError('row')
    booked_on = _parse_date(row.get('date'))

    transaction_type = row.get('transaction_type')
    if transaction_type not in ALLOWED_TYPES:
        raise ValueError('transaction_type')

    payee = _clean_text(row.get('payee_payer'), MAX_PAYEE_LENGTH)
    counterparty = normalize_iban(row.get('counterparty_iban'))
    category = row.get('category')
    if category not in ALLOWED_CATEGORIES:
        category = DEFAULT_CATEGORY
    rule = rules.get(normalize_name(payee)) if payee else None
    return Transaction(
        statement=statement,
        date=booked_on,
        amount=_parse_amount(row.get('amount')),
        payee_payer=payee,
        counterparty_hash=hash_iban(statement.user_id, counterparty) if counterparty else None,
        description=_clean_text(row.get('description'), MAX_DESCRIPTION_LENGTH),
        transaction_type=transaction_type,
        category=rule or category,
        category_unsure=rule is None and row.get('category_unsure') is True,
    )


def _build_transactions(statement, rows):
    rules = load_rules(statement.user_id)
    transactions = []
    for index, row in enumerate(rows):
        try:
            transactions.append(_build_transaction(statement, row, rules))
        except ValueError as error:
            # Name the field only. The values are the user's financial data.
            logger.warning(
                'Skipping transaction %d in statement %s: invalid %s.', index, statement.pk, error
            )
    return transactions


def _assign_account(statement, iban):
    if iban is None:
        return
    # The object was loaded before Gemini was asked. The user may have chosen an
    # account since then.
    unassigned = BankStatement.objects.filter(pk=statement.pk, account_edited=False)
    if unassigned.exists():
        unassigned.update(account=account_for_iban(statement.user_id, iban))


def process_pdf_statement(statement):
    """Extract the transactions of a statement with Gemini and store them.

    Rows that cannot be used are left out and counted in
    `skipped_transactions`, so the user can see that the result is incomplete.
    """
    data = _parse_answer(_request_extraction(statement))

    with db_transaction.atomic():
        # Rules and decisions of the user cannot change while they are applied.
        lock_user(statement.user_id)
        transactions = _build_transactions(statement, data['transactions'])
        carry_over_decisions(Transaction.objects.filter(statement=statement), transactions)
        connected = statements_connected_to(BankStatement.objects.filter(pk=statement.pk))
        Transaction.objects.filter(statement=statement).delete()
        statement.ai_evaluation = _clean_text(data.get('ai_evaluation'), MAX_EVALUATION_LENGTH)
        statement.skipped_transactions = len(data['transactions']) - len(transactions)
        statement.is_processed = True
        details = _read_details(data)
        details['balance_matches'] = _balance_matches(details, transactions)
        for name, value in details.items():
            setattr(statement, name, value)
        statement.save(
            update_fields=['ai_evaluation', 'skipped_transactions', 'is_processed', *details]
        )
        _assign_account(statement, normalize_iban(data.get('account_iban')))
        Transaction.objects.bulk_create(transactions)
        for row in transactions:
            if row.matched_transaction_id is not None:  # Carried over.
                Transaction.objects.filter(pk=row.matched_transaction_id).update(matched_transaction=row)
        BankStatement.objects.filter(pk__in=connected).update()
        recalculate_transfers(statement.user_id)

    return statement
