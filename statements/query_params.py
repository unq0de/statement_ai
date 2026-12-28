"""Query parameters that are safe to pass to PostgreSQL."""

from datetime import UTC, date, datetime

from rest_framework.exceptions import ValidationError

MAX_ID = 2**63 - 1


def query_value(request, name):
    value = request.query_params.get(name)
    if value and '\0' in value:
        raise ValidationError({name: ['Null characters are not allowed.']})
    return value


def query_id(request, name):
    value = query_value(request, name)
    if not value:
        return None
    if not value.isascii() or not value.isdigit() or int(value[:20]) > MAX_ID:
        raise ValidationError({name: ['A valid ID is required.']})
    return int(value)


def query_bool(request, name):
    value = request.query_params.get(name)
    return None if value is None else value.lower() in {'1', 'true', 'yes', 'on'}


def query_date(request, name):
    value = query_value(request, name)
    if not value:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise ValidationError({name: ['A date in the form YYYY-MM-DD is required.']}) from None


def query_datetime(request, name):
    """An ISO 8601 time. Without a time zone it is taken as UTC."""
    value = query_value(request, name)
    if not value:
        return None
    try:
        moment = datetime.fromisoformat(value)
        return moment.astimezone(UTC) if moment.tzinfo else moment.replace(tzinfo=UTC)
    except (ValueError, OverflowError):
        raise ValidationError(
            {name: ['An ISO 8601 time is required, for example 2026-11-03T14:47:12Z.']}
        ) from None
