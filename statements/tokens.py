from django.contrib.auth.tokens import PasswordResetTokenGenerator


class EmailConfirmationTokenGenerator(PasswordResetTokenGenerator):
    """Tokens that can only confirm a registration, never reset a password.

    `is_active` is part of the hash, so a link stops working once it was used.
    """

    key_salt = 'statements.tokens.EmailConfirmationTokenGenerator'

    def _make_hash_value(self, user, timestamp):
        return f'{super()._make_hash_value(user, timestamp)}{user.is_active}'


email_confirmation_token_generator = EmailConfirmationTokenGenerator()
