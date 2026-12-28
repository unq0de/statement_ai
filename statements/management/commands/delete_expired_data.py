from datetime import timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand
from django.utils import timezone
from rest_framework_simplejwt.token_blacklist.models import OutstandingToken

from statements.models import (
    APIUsageRecord,
    AuditEvent,
    BankStatement,
    GeminiUsageRecord,
    TwoFactorLoginChallenge,
    UserSession,
)
from statements.signals import delete_stored_file

# Younger files may belong to an upload that is not committed yet.
ORPHAN_MIN_AGE = timedelta(days=1)


def _stored_files(storage, folder):
    try:
        folders, files = storage.listdir(folder)
    except FileNotFoundError:
        return
    for name in files:
        yield f'{folder}/{name}'
    for name in folders:
        yield from _stored_files(storage, f'{folder}/{name}')


def delete_orphaned_files(now):
    """Delete stored PDFs that no statement refers to."""
    storage = BankStatement._meta.get_field('file').storage
    count = 0
    for name in _stored_files(storage, 'statements'):
        if storage.get_modified_time(name) > now - ORPHAN_MIN_AGE:
            continue
        if not BankStatement.objects.filter(file=name).exists():
            delete_stored_file(storage, name)
            count += 1
    return count


class Command(BaseCommand):
    help = (
        'Deletes everything past its retention period: statements with their files, '
        'usage records, audit events, unconfirmed accounts, expired tokens and 2FA '
        'challenges, and files without a statement. Run daily by Celery beat.'
    )

    def handle(self, *args, **options):
        now = timezone.now()

        def older_than(days):
            return now - timedelta(days=days)

        usage_cutoff = older_than(settings.API_USAGE_RETENTION_DAYS)
        # Files of deleted statements are removed by a post_delete signal.
        expired = {
            'bank statement(s)': BankStatement.objects.filter(
                uploaded_at__lt=older_than(settings.DATA_RETENTION_DAYS)
            ),
            'API usage record(s)': APIUsageRecord.objects.filter(created_at__lt=usage_cutoff),
            'Gemini usage record(s)': GeminiUsageRecord.objects.filter(created_at__lt=usage_cutoff),
            'audit event(s)': AuditEvent.objects.filter(
                created_at__lt=older_than(settings.AUDIT_LOG_RETENTION_DAYS)
            ),
            'unconfirmed account(s)': get_user_model().objects.filter(
                is_active=False,
                security_settings__email_confirmation_pending=True,
                date_joined__lt=older_than(settings.UNCONFIRMED_ACCOUNT_RETENTION_DAYS),
            ),
            '2FA challenge(s)': TwoFactorLoginChallenge.objects.filter(expires_at__lt=now),
            'expired session(s)': UserSession.objects.filter(expires_at__lt=now),
            'expired token(s)': OutstandingToken.objects.filter(expires_at__lt=now),
        }

        results = []
        for label, queryset in expired.items():
            _, per_model = queryset.delete()
            results.append(f'{per_model.get(queryset.model._meta.label, 0)} {label}')
        results.append(f'{delete_orphaned_files(now)} orphaned file(s)')

        self.stdout.write(self.style.SUCCESS(f"Deleted {', '.join(results)}."))
