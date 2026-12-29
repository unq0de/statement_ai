import logging
from datetime import timedelta

import httpx2
from celery import shared_task
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.db import OperationalError
from django.db.models import Q
from django.utils import timezone

from .audit import record_audit_event
from .email_utils import send_password_reset, send_registration_confirmation
from .models import BankStatement
from .services import (
    TemporaryProcessingError,
    error_code_for,
    process_pdf_statement,
)
from .usage import release_statement

logger = logging.getLogger(__name__)

# Mail tasks receive user IDs only. The links are created in the worker, so no
# usable token ever sits in the message broker.
EMAIL_TASK_OPTIONS = {
    'autoretry_for': (OSError,),  # Includes smtplib.SMTPException.
    'retry_backoff': 5,
    'retry_kwargs': {'max_retries': 3},
}


@shared_task(**EMAIL_TASK_OPTIONS)
def send_registration_confirmation_email_task(user_ids):
    users = get_user_model().objects
    for user in users.filter(
        pk__in=user_ids, is_active=False, security_settings__email_confirmation_pending=True
    ):
        # Do not bother the owner of an existing account with links that
        # cannot be used.
        if not users.filter(email__iexact=user.email, is_active=True).exists():
            send_registration_confirmation(user)


@shared_task(**EMAIL_TASK_OPTIONS)
def send_password_reset_email_task(user_id):
    user = get_user_model().objects.filter(pk=user_id, is_active=True).first()
    if user is not None:
        send_password_reset(user)


ERROR_MESSAGES = {
    'not_a_statement': 'The file is not a bank statement.',
    'password_protected': 'The file is protected with a password.',
    'timeout': 'Processing took too long. Please try again.',
}

# Anything else would fail again in the same way and only cost money.
TEMPORARY_ERRORS = (TemporaryProcessingError, httpx2.TransportError, OperationalError)


def _mark_failed(statement, event_type, message, code, details):
    # A lost job is delivered again, so another worker may have been successful.
    unfinished = BankStatement.objects.filter(pk=statement.pk).exclude(processing_status='completed')
    if not unfinished.update(
        processing_status='failed', processing_error=message, error_code=code, is_processed=False
    ):
        return
    release_statement(statement.pk)
    record_audit_event(
        event_type,
        actor=statement.user,
        target_type='statement',
        target_id=statement.pk,
        outcome='failure',
        details=details,
    )


@shared_task(
    bind=True,
    autoretry_for=TEMPORARY_ERRORS,
    retry_backoff=True,
    retry_jitter=True,
    retry_kwargs={'max_retries': 3},
    soft_time_limit=settings.AI_TIMEOUT_SECONDS + 60,
    time_limit=settings.AI_TIMEOUT_SECONDS + 120,
)
def process_statement_task(self, statement_id):
    statement = BankStatement.objects.filter(pk=statement_id).first()
    if statement is None or statement.processing_status == 'completed':
        return

    BankStatement.objects.filter(pk=statement_id).update(
        processing_status='processing',
        processing_error='',
        error_code=None,
        processing_started_at=timezone.now(),
    )
    record_audit_event(
        'statement.processing.started',
        actor=statement.user,
        target_type='statement',
        target_id=statement.pk,
        details={'retry_count': self.request.retries},
    )

    try:
        process_pdf_statement(statement)
    except Exception as error:
        if not BankStatement.objects.filter(pk=statement_id).exists():
            logger.info('Statement %s was deleted while it was processed.', statement_id)
            return

        logger.exception('Statement processing failed for statement %s.', statement_id)
        temporary = isinstance(error, TEMPORARY_ERRORS)
        if temporary and self.request.retries < self.max_retries:
            raise
        code = error_code_for(error)
        _mark_failed(
            statement,
            'statement.processing.failed',
            ERROR_MESSAGES.get(code, 'The file could not be processed.'),
            code,
            {
                'retry_count': self.request.retries,
                'error_type': type(error).__name__,
                'error_code': code,
            },
        )
        return

    BankStatement.objects.filter(pk=statement_id).update(
        processing_status='completed',
        processing_error='',
        error_code=None,
        is_processed=True,
    )
    record_audit_event(
        'statement.processing.completed',
        actor=statement.user,
        target_type='statement',
        target_id=statement.pk,
        details={'skipped_transactions': statement.skipped_transactions},
    )


@shared_task
def fail_stuck_statements_task():
    """Give up on statements whose worker or queue entry was lost."""
    now = timezone.now()
    stuck = BankStatement.objects.select_related('user').filter(
        Q(
            processing_status='processing',
            processing_started_at__lt=now - timedelta(minutes=settings.STUCK_STATEMENT_MINUTES),
        )
        | Q(processing_status='processing', processing_started_at__isnull=True)
        | Q(processing_status='pending', queued_at__lt=now - timedelta(days=1))
        | Q(
            processing_status='pending',
            queued_at__isnull=True,
            uploaded_at__lt=now - timedelta(days=1),
        )
    )
    for statement in stuck:
        _mark_failed(
            statement,
            'statement.processing.timed_out',
            ERROR_MESSAGES['timeout'],
            'timeout',
            {'previous_status': statement.processing_status},
        )


@shared_task
def delete_expired_data_task():
    call_command('delete_expired_data')
