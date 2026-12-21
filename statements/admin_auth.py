from django import forms
from django.conf import settings
from django.contrib.admin.forms import AdminAuthenticationForm
from django.core.exceptions import ValidationError

from .audit import record_audit_event
from .throttles import (
    clear_failed_logins,
    login_retry_after,
    record_failed_login,
    two_factor_failures,
)
from .two_factor import requires_second_factor, verify_second_factor


class TwoFactorAdminAuthenticationForm(AdminAuthenticationForm):
    """Admin login with the same protection as the API login."""

    code = forms.CharField(
        label='Two-factor or recovery code (if enabled)',
        required=False,
        max_length=32,
        widget=forms.TextInput(attrs={'autocomplete': 'one-time-code'}),
    )

    def clean(self):
        username = self.cleaned_data.get('username')
        if login_retry_after(self.request, username) is not None:
            raise ValidationError('Too many failed logins. Try again later.', code='throttled')

        try:
            cleaned_data = super().clean()
        except ValidationError:
            record_failed_login(self.request, username)
            self._audit('admin.login.failed', 'failure')
            raise

        user = self.get_user()
        if user is not None and requires_second_factor(user):
            failures = two_factor_failures(user)
            blocked = failures.retry_after() is not None
            if blocked or not verify_second_factor(user, cleaned_data.get('code')):
                if not blocked:
                    failures.record()
                self.user_cache = None
                self._audit('admin.login.mfa_failed', 'failure', user)
                raise ValidationError(
                    'Enter a valid two-factor or recovery code.', code='invalid_second_factor'
                )

        if user is not None:
            clear_failed_logins(self.request, username)
            self._audit('admin.login.succeeded', 'success', user)
        return cleaned_data

    def _audit(self, event_type, outcome, user=None):
        record_audit_event(
            event_type,
            request=self.request,
            actor=user,
            target_type='user' if user else '',
            target_id=user.pk if user else '',
            outcome=outcome,
            details={'two_factor_available': settings.TWO_FACTOR_ENABLED},
        )
