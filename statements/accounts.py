"""The user's own bank accounts."""

from .account_numbers import hash_iban
from .models import Account


def account_for_iban(user_id, iban):
    """The account with this number. Created if the user does not have it yet.

    Needs `lock_user`, so parallel statements do not create it twice.
    """
    account, _ = Account.objects.get_or_create(
        user_id=user_id,
        number_hash=hash_iban(user_id, iban),
        defaults={'last4': iban[-4:], 'name': f'Account {iban[-4:]}'},
    )
    return account
