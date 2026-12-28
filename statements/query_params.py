"""Query parameters that are safe to pass to PostgreSQL."""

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
