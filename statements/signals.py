import logging
from functools import partial

from django.db import transaction
from django.db.models.signals import post_delete, pre_save
from django.dispatch import receiver
from rest_framework_simplejwt.token_blacklist.models import OutstandingToken

from .models import BankStatement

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


@receiver(pre_save, sender=OutstandingToken)
def drop_raw_refresh_token(sender, instance, **kwargs):
    """Never store usable refresh tokens.

    Revocation only needs the token ID (`jti`). Keeping the signed token too
    would let anyone who can read the table log in as every active user.
    """
    instance.token = ''
