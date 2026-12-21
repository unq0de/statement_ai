import logging

from celery import shared_task
from django.contrib.auth import get_user_model

from .audit import record_audit_event
from .email_utils import send_password_reset, send_registration_confirmation
from .models import BankStatement
from .services import process_pdf_statement_with_gemini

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


@shared_task(
    bind=True,
    autoretry_for=(Exception,),
    retry_backoff=True,
    retry_jitter=True,
    retry_kwargs={'max_retries': 3},
)
def process_statement_task(self, statement_id):
    statement = BankStatement.objects.get(pk=statement_id)
    if statement.processing_status == 'completed':
        return

    BankStatement.objects.filter(pk=statement_id).update(
        processing_status='processing',
        processing_error='',
    )
    statement.refresh_from_db()
    record_audit_event(
        'statement.processing.started',
        actor=statement.user,
        target_type='statement',
        target_id=statement.pk,
        details={'retry_count': self.request.retries},
    )

    try:
        process_pdf_statement_with_gemini(statement)
    except Exception as error:
        logger.exception('Statement processing failed for statement %s.', statement_id)
        if self.request.retries >= self.max_retries:
            BankStatement.objects.filter(pk=statement_id).update(
                processing_status='failed',
                processing_error='The file could not be processed.',
                is_processed=False,
            )
            record_audit_event(
                'statement.processing.failed',
                actor=statement.user,
                target_type='statement',
                target_id=statement.pk,
                outcome='failure',
                details={
                    'retry_count': self.request.retries,
                    'error_type': type(error).__name__,
                },
            )
        raise

    BankStatement.objects.filter(pk=statement_id).update(
        processing_status='completed',
        processing_error='',
        is_processed=True,
    )
    record_audit_event(
        'statement.processing.completed',
        actor=statement.user,
        target_type='statement',
        target_id=statement.pk,
    )
