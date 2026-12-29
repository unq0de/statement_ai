"""Reads statements with Mistral instead of Google Gemini.

Two requests: text recognition turns the PDF into text, then a chat model turns
the text into data. Mistral also accepts the PDF in the chat request, but then
answers even if it could not read the file, and would have to make things up.

https://docs.mistral.ai/api
"""

import base64
import re
import time

import httpx2
from django.conf import settings

from .extraction import (
    RESPONSE_SCHEMA,
    SYSTEM_INSTRUCTION,
    USER_INSTRUCTION,
    StatementProcessingError,
    TemporaryProcessingError,
    looks_encrypted,
    record_ai_usage,
)

IMAGE_PLACEHOLDER = re.compile(r'!\[[^\]]*\]\([^)]*\)')


class RequestRefused(StatementProcessingError):
    """Mistral considers the request itself invalid (HTTP 400)."""


def request_extraction(statement, pdf_bytes, examples=None):
    """Return the raw answer, like the Gemini request does."""
    if not settings.MISTRAL_API_KEY:
        raise StatementProcessingError('MISTRAL_API_KEY is not configured.', 'ai_unavailable')

    deadline = time.monotonic() + settings.AI_TIMEOUT_SECONDS
    with _get_client() as client:
        text = _recognize_text(client, statement, pdf_bytes, deadline)
        return _extract_data(client, statement, text, examples, deadline)


def _get_client():
    return httpx2.Client(
        base_url=settings.MISTRAL_BASE_URL,
        headers={'Authorization': f'Bearer {settings.MISTRAL_API_KEY.strip()}'},
    )


def _recognize_text(client, statement, pdf_bytes, deadline):
    encoded = base64.b64encode(pdf_bytes).decode()
    try:
        answer = _post(client, statement, '/v1/ocr', deadline, {
            'model': settings.MISTRAL_OCR_MODEL,
            'document': {
                'type': 'document_url',
                'document_url': f'data:application/pdf;base64,{encoded}',
            },
            'include_image_base64': False,
            'include_blocks': True,
        })
    except RequestRefused as error:
        if looks_encrypted(pdf_bytes):
            raise StatementProcessingError('The PDF is encrypted.', 'password_protected') from error
        raise

    pages = answer.get('pages')
    if not isinstance(pages, list):
        raise StatementProcessingError('Mistral returned no pages.', 'invalid_ai_answer')
    texts = [text for page in pages if (text := _page_text(page))]
    if not texts:
        code = 'password_protected' if looks_encrypted(pdf_bytes) else 'not_a_statement'
        raise StatementProcessingError('The PDF contains no readable text.', code)
    return '\n\n'.join(texts)


def _page_text(page):
    # For blank pages Mistral can invent text. They are the ones without blocks.
    if not isinstance(page, dict) or page.get('blocks') == []:
        return ''
    markdown = page.get('markdown')
    return IMAGE_PLACEHOLDER.sub('', markdown).strip() if isinstance(markdown, str) else ''


def _extract_data(client, statement, text, examples, deadline):
    content = f'{USER_INSTRUCTION}\n\n{text}'
    if examples:
        content = [{'type': 'text', 'text': part} for part in (examples, content)]
    answer = _post(client, statement, '/v1/chat/completions', deadline, {
        'model': settings.MISTRAL_MODEL,
        'temperature': 0,
        'top_p': 1,  # Some models refuse a temperature of 0 without it.
        'messages': [
            {'role': 'system', 'content': SYSTEM_INSTRUCTION},
            {'role': 'user', 'content': content},
        ],
        'response_format': {
            'type': 'json_schema',
            'json_schema': {
                'name': 'bank_statement', 'strict': True, 'schema': _strict_schema(RESPONSE_SCHEMA),
            },
        },
    })
    try:
        choice = answer['choices'][0]
        content = choice['message']['content']
        finish_reason = choice.get('finish_reason')
    except (KeyError, IndexError, TypeError, AttributeError) as error:
        raise StatementProcessingError(
            'Mistral returned an unexpected structure.', 'invalid_ai_answer'
        ) from error
    if finish_reason == 'error':
        raise TemporaryProcessingError('Mistral stopped with an error.', 'ai_unavailable')
    # A cut-off answer would silently lack transactions.
    if finish_reason not in (None, 'stop'):
        raise StatementProcessingError('The answer of Mistral is incomplete.', 'invalid_ai_answer')
    if isinstance(content, list):  # Models that think first return several parts.
        content = ''.join(
            part.get('text') or ''
            for part in content
            if isinstance(part, dict) and part.get('type') == 'text'
        )
    return content if isinstance(content, str) else ''


def _strict_schema(schema):
    """The same schema in the form that Mistral's own SDK produces."""
    if not isinstance(schema, dict):
        return schema
    result = {key: value for key, value in schema.items() if key != 'format'}
    if isinstance(schema.get('type'), list):
        result['anyOf'] = [{'type': name} for name in result.pop('type')]
    if 'properties' in schema:
        result['properties'] = {
            name: _strict_schema(value) for name, value in schema['properties'].items()
        }
        result['additionalProperties'] = False
    if 'items' in schema:
        result['items'] = _strict_schema(schema['items'])
    return result


def _post(client, statement, path, deadline, body):
    """Send one request and save its usage. Both requests share one deadline."""
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TemporaryProcessingError('Mistral took too long.', 'timeout')

    started_at = time.monotonic()
    try:
        response = client.post(path, json=body, timeout=remaining)
        if not response.is_success:
            raise _error_for(path, response)
        answer = response.json()
        if not isinstance(answer, dict):
            raise ValueError('not an object')
    except Exception as error:
        record_ai_usage(
            statement, 'mistral', body['model'], started_at,
            error_type=getattr(error, 'summary', type(error).__name__),
        )
        if isinstance(error, httpx2.TransportError):
            code = 'timeout' if isinstance(error, httpx2.TimeoutException) else 'ai_unavailable'
            raise TemporaryProcessingError(type(error).__name__, code) from error
        if isinstance(error, ValueError):
            raise StatementProcessingError('Mistral did not return JSON.', 'invalid_ai_answer') from error
        raise

    usage = answer.get('usage') or answer.get('usage_info')
    usage = usage if isinstance(usage, dict) else {}
    record_ai_usage(
        statement, 'mistral', body['model'], started_at,
        prompt_tokens=usage.get('prompt_tokens'),
        completion_tokens=usage.get('completion_tokens'),
        total_tokens=usage.get('total_tokens'),
        pages=usage.get('pages_processed'),
    )
    return answer


def _error_for(path, response):
    """Only the numbers are used. The message may quote the statement."""
    status = response.status_code
    try:
        number = int(response.json()['code'])
    except (ValueError, KeyError, TypeError):
        number = None
    summary = f'HTTP {status}' + (f', code {number}' if number is not None else '')

    if status == 429 or status >= 500:
        kind, code = TemporaryProcessingError, 'timeout' if status == 504 else 'ai_unavailable'
    else:
        kind, code = RequestRefused if status == 400 else StatementProcessingError, 'ai_unavailable'
    error = kind(f'Mistral refused {path}: {summary}.', code)
    error.summary = summary
    return error
