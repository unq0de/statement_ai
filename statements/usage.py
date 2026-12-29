import hashlib

from django.conf import settings
from django.contrib.auth.models import User
from django.db import transaction
from django.db.models import F
from django.utils import timezone

from .models import BankStatement, MonthlyUploadCount


def get_current_month_window():
    current_time = timezone.localtime()
    month_start = current_time.replace(
        day=1, hour=0, minute=0, second=0, microsecond=0
    )
    if current_time.month == 12:
        next_month = month_start.replace(year=current_time.year + 1, month=1)
    else:
        next_month = month_start.replace(month=current_time.month + 1)
    return month_start, next_month


def file_sha256(file):
    digest = hashlib.sha256()
    for chunk in file.chunks():
        digest.update(chunk)
    file.seek(0)
    return digest.hexdigest()


class MonthlyLimitReached(Exception):
    def __init__(self, limit, used):
        super().__init__(limit, used)
        self.limit = limit
        self.used = used


def lock_user(user):
    """Serialize changes to the data of one user until the transaction ends.

    Accepts a user or an ID. Does nothing if the account was just deleted.

    `no_key` still lets others store rows that refer to the user. Otherwise they
    could wait for this transaction while it waits for them.
    """
    User.objects.select_for_update(no_key=True).filter(pk=getattr(user, 'pk', user)).first()


def count_statement(statement):
    """Count a statement for this month. Needs `lock_user`; does not save."""
    month = get_current_month_window()[0].date()
    usage, _ = MonthlyUploadCount.objects.get_or_create(user=statement.user, month=month)
    limit = settings.AI_MONTHLY_LIMIT_PER_USER
    if limit and usage.count >= limit:
        raise MonthlyLimitReached(limit, usage.count)
    MonthlyUploadCount.objects.filter(pk=usage.pk).update(count=F('count') + 1)
    statement.counted_month = month


def release_statement(statement_id):
    """Give back what a failed statement used. Safe to call more than once."""
    with transaction.atomic():
        statement = (
            BankStatement.objects.select_for_update()
            .filter(pk=statement_id, counted_month__isnull=False)
            .first()
        )
        if statement is None:
            return
        MonthlyUploadCount.objects.filter(
            user=statement.user_id, month=statement.counted_month, count__gt=0
        ).update(count=F('count') - 1)
        BankStatement.objects.filter(pk=statement_id).update(counted_month=None)


def get_monthly_usage(user):
    month_start, next_month = get_current_month_window()
    row = MonthlyUploadCount.objects.filter(user=user, month=month_start.date()).first()
    used = row.count if row else 0
    limit = settings.AI_MONTHLY_LIMIT_PER_USER or None
    return {
        'limit': limit,
        'used': used,
        'remaining': None if limit is None else max(0, limit - used),
        'resets_at': next_month,
    }
