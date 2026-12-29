import hashlib
import hmac
import math
import time

from django.conf import settings
from django.core.cache import cache
from rest_framework.exceptions import Throttled, ValidationError
from rest_framework.serializers import CharField
from rest_framework.throttling import BaseThrottle

from .audit import record_audit_event
from .authentication import resolve_username

# Failed logins for one username from one address. Logins with the email of an
# account count for its username.
FAILED_LOGIN_LIMIT = 5
FAILED_LOGIN_WINDOW_SECONDS = 15 * 60

# Failed logins for one username from all addresses together. High enough that
# a single attacker address (at most 20 failures per hour) cannot lock out the
# owner, low enough to stop guessing from many addresses.
ACCOUNT_FAILED_LOGIN_LIMIT = 30
ACCOUNT_FAILED_LOGIN_WINDOW_SECONDS = 60 * 60

# Wrong second factors for one account across all challenges and addresses.
# Only someone who knows the password can cause these.
TWO_FACTOR_FAILURE_LIMIT = 10
TWO_FACTOR_FAILURE_WINDOW_SECONDS = 60 * 60


def _digest(identity):
    """Keep addresses, usernames and emails out of the cache."""
    return hmac.new(
        str(settings.SECRET_KEY).encode(), identity.encode(), hashlib.sha256
    ).hexdigest()


def hit_rate_limit(scope, identity):
    """Count a request in the current fixed window of `scope`.

    Returns `(retry_after, first_block)`. `retry_after` is None while the
    request is within the limit. `first_block` is True only for the first
    rejected request of a window, so callers can log a flood once.
    """
    rule = settings.API_RATE_LIMITS[scope]
    now = time.time()
    window = math.floor(now / rule['window_seconds'])
    retry_after = max(1, math.ceil((window + 1) * rule['window_seconds'] - now))
    cache_key = f'api_rate_{scope}_{_digest(identity)}_{window}'

    if cache.add(cache_key, 1, timeout=retry_after + 1):
        count = 1
    else:
        try:
            count = cache.incr(cache_key)
        except ValueError:  # Expired between add() and incr().
            cache.add(cache_key, 1, timeout=retry_after + 1)
            count = 1

    if count <= rule['limit']:
        return None, False
    return retry_after, count == rule['limit'] + 1


def enforce_email_limit(request, scope, email):
    """Limit mail to one address, whatever format the request was sent in."""
    retry_after, first_block = hit_rate_limit(scope, f'email:{email.strip().casefold()}')
    if retry_after is None:
        return
    if first_block:
        record_audit_event(
            'api.rate_limit.exceeded',
            request=request,
            outcome='failure',
            details={'status_code': 429, 'scope': scope},
        )
    raise Throttled(wait=retry_after)


class FailureCounter:
    def __init__(self, scope, identity, limit, window_seconds):
        prefix = f'{scope}_{_digest(identity)}'
        self.count_key = f'{prefix}_count'
        self.started_key = f'{prefix}_started'
        self.limit = limit
        self.window_seconds = window_seconds

    def retry_after(self):
        """Seconds until the block ends, or None when not blocked."""
        if cache.get(self.count_key, 0) < self.limit:
            return None
        started = cache.get(self.started_key)
        if started is None:
            return self.window_seconds
        return max(1, math.ceil(self.window_seconds - (time.time() - started)))

    def record(self):
        if not cache.add(self.count_key, 1, timeout=self.window_seconds):
            try:
                cache.incr(self.count_key)
                return
            except ValueError:  # Expired between add() and incr().
                cache.add(self.count_key, 1, timeout=self.window_seconds)
        cache.set(self.started_key, time.time(), timeout=self.window_seconds)

    def clear(self):
        cache.delete_many((self.count_key, self.started_key))


def _login_counters(request, username):
    """Counters for (address + username) and for the username alone.

    `username` is the original input, see resolve_username().
    """
    if request is None or not isinstance(username, str) or not username.strip():
        return []

    name = resolve_username(username).casefold()
    counters = [
        FailureCounter(
            'login_failure_account',
            name,
            ACCOUNT_FAILED_LOGIN_LIMIT,
            ACCOUNT_FAILED_LOGIN_WINDOW_SECONDS,
        )
    ]
    client_ip = BaseThrottle().get_ident(request)
    if client_ip:
        counters.append(
            FailureCounter(
                'login_failure',
                f'{client_ip}\0{name}',
                FAILED_LOGIN_LIMIT,
                FAILED_LOGIN_WINDOW_SECONDS,
            )
        )
    return counters


def login_retry_after(request, username):
    waits = [counter.retry_after() for counter in _login_counters(request, username)]
    return max((wait for wait in waits if wait is not None), default=None)


def record_failed_login(request, username):
    for counter in _login_counters(request, username):
        counter.record()


def clear_failed_logins(request, username):
    # The account-wide counter is left to expire. Otherwise every login by the
    # owner would hand a distributed attacker a fresh set of guesses.
    for counter in _login_counters(request, username)[1:]:
        counter.clear()


def two_factor_failures(user):
    return FailureCounter(
        'two_factor_failure',
        str(user.pk),
        TWO_FACTOR_FAILURE_LIMIT,
        TWO_FACTOR_FAILURE_WINDOW_SECONDS,
    )


class FailedLoginThrottle(BaseThrottle):
    def allow_request(self, request, view):
        data = request.data
        try:
            # Read it like the login itself, which also accepts a number.
            username = CharField().run_validation(data.get('username') if hasattr(data, 'get') else None)
        except ValidationError:
            username = None  # The login refuses it without checking a password.
        self.wait_seconds = login_retry_after(request, username)
        return self.wait_seconds is None

    def wait(self):
        return self.wait_seconds
