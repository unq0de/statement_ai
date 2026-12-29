import logging
from functools import partial

from django.contrib.auth.models import User
from django.db import transaction
from django.db.models.signals import post_delete, post_save, pre_save
from django.dispatch import receiver
from rest_framework_simplejwt.token_blacklist.models import OutstandingToken

from .models import (
    BankStatement,
    DeletedStatement,
    TwoFactorLoginChallenge,
    UserSecuritySettings,
)
from .sessions import end_all_sessions

logger = logging.getLogger(__name__)


def delete_stored_file(storage, name):
    try:
        storage.delete(name)
    except Exception:
        # The daily cleanup removes files without a database row.
        logger.exception('Could not delete the stored file %s.', name)


@receiver(post_delete, sender=BankStatement)
def delete_statement_file(sender, instance, **kwargs):
    """Runs for every deletion, including cascades and the admin."""
    if instance.file:
        transaction.on_commit(partial(delete_stored_file, instance.file.storage, instance.file.name))


@receiver(post_delete, sender=BankStatement)
def remember_deleted_statement(sender, instance, origin, **kwargs):
    # Not when the whole account is deleted: nobody is left to be told.
    if getattr(origin, 'model', type(origin)) is BankStatement:
        DeletedStatement.objects.create(user_id=instance.user_id, statement_id=instance.pk)


@receiver(pre_save, sender=OutstandingToken)
def drop_raw_refresh_token(sender, instance, **kwargs):
    """Never store usable refresh tokens.

    Revocation only needs the token ID (`jti`). Keeping the signed token too
    would let anyone who can read the table log in as every active user.
    """
    instance.token = ''


@receiver(post_save, sender=User)
def end_sessions_after_password_change(sender, instance, created, **kwargs):
    """The tokens are already invalid by then; this clears the list of sessions
    and stops logins that got past the old password and wait for a second factor.

    Django keeps the raw password on the instance only while it saves a new one.
    """
    if not created and instance._password is not None:
        end_all_sessions(instance)
        TwoFactorLoginChallenge.objects.filter(user=instance).delete()


@receiver(post_save, sender=User)
def end_email_confirmation(sender, instance, created, **kwargs):
    """An account that was active once can only be disabled deliberately.

    Covers accounts activated by an administrator, who bypasses the
    confirmation view.
    """
    if instance.is_active and not created:
        UserSecuritySettings.objects.filter(user=instance, email_confirmation_pending=True).update(
            email_confirmation_pending=False
        )
