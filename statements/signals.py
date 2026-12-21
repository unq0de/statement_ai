from django.db.models.signals import pre_save
from django.dispatch import receiver
from rest_framework_simplejwt.token_blacklist.models import OutstandingToken


@receiver(pre_save, sender=OutstandingToken)
def drop_raw_refresh_token(sender, instance, **kwargs):
    """Never store usable refresh tokens.

    Revocation only needs the token ID (`jti`). Keeping the signed token too
    would let anyone who can read the table log in as every active user.
    """
    instance.token = ''
