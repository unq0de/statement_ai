import uuid

from django.contrib.auth.models import User
from django.db import models
from django.utils import timezone


def statement_upload_path(instance, filename):
    """Random name: original names often contain a person's name or IBAN."""
    return f'statements/{timezone.now():%Y/%m}/{uuid.uuid4().hex}.pdf'


class Account(models.Model):
    """A bank account of the user. The full number is never stored."""

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='bank_accounts')
    name = models.CharField(max_length=100)
    last4 = models.CharField(max_length=4, blank=True, null=True)
    # See account_numbers.hash_iban(). Null for accounts added without a number.
    number_hash = models.CharField(max_length=64, blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['user', 'number_hash'], name='unique_account_number_per_user'),
        ]


class BankStatementQuerySet(models.QuerySet):
    def update(self, **kwargs):
        """Clients find changed statements by `updated_at`, so every change
        moves it. Without arguments only the time is updated."""
        kwargs.setdefault('updated_at', timezone.now())
        return super().update(**kwargs)


class BankStatement(models.Model):
    PROCESSING_STATUS_CHOICES = [
        ('pending', 'Pending'),
        ('processing', 'Processing'),
        ('completed', 'Completed'),
        ('failed', 'Failed'),
    ]

    ERROR_CODE_CHOICES = [
        ('not_a_statement', 'Not a bank statement'),
        ('password_protected', 'Password protected'),
        ('ai_unavailable', 'AI unavailable'),
        ('timeout', 'Timeout'),
        ('invalid_ai_answer', 'Invalid AI answer'),
        ('internal_error', 'Internal error'),
    ]

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='statements')
    account = models.ForeignKey(
        Account, on_delete=models.SET_NULL, blank=True, null=True, related_name='statements'
    )
    # The user chose the account (or none), so it is not assigned automatically.
    account_edited = models.BooleanField(default=False)
    file = models.FileField(upload_to=statement_upload_path)
    uploaded_at = models.DateTimeField(auto_now_add=True)
    # Also changes with the transactions of the statement.
    updated_at = models.DateTimeField(default=timezone.now, editable=False)
    processing_status = models.CharField(
        max_length=16,
        choices=PROCESSING_STATUS_CHOICES,
        default='pending',
    )
    processing_error = models.TextField(blank=True, default='')
    error_code = models.CharField(max_length=32, choices=ERROR_CODE_CHOICES, blank=True, null=True)
    queued_at = models.DateTimeField(blank=True, null=True)
    processing_started_at = models.DateTimeField(blank=True, null=True)
    # Retries requested by the user, not the automatic ones of the worker.
    retry_count = models.PositiveSmallIntegerField(default=0)
    # Null for files from before duplicates were recognized.
    file_sha256 = models.CharField(max_length=64, blank=True, null=True)
    # The month whose limit this statement uses. Null once it was given back.
    counted_month = models.DateField(blank=True, null=True)
    is_processed = models.BooleanField(default=False)
    # Rows in the AI answer that were unusable and therefore left out.
    skipped_transactions = models.PositiveIntegerField(default=0)
    ai_evaluation = models.TextField(blank=True, null=True)
    # Printed on the statement. Null if it is missing there or unusable.
    period_start = models.DateField(blank=True, null=True)
    period_end = models.DateField(blank=True, null=True)
    opening_balance = models.DecimalField(max_digits=12, decimal_places=2, blank=True, null=True)
    closing_balance = models.DecimalField(max_digits=12, decimal_places=2, blank=True, null=True)
    currency = models.CharField(max_length=3, blank=True, null=True)
    bank_name = models.CharField(max_length=100, blank=True, null=True)
    # Whether the transactions explain the difference between the balances.
    # Null if a balance is missing.
    balance_matches = models.BooleanField(blank=True, null=True)

    objects = BankStatementQuerySet.as_manager()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['user', 'file_sha256'], name='unique_file_per_user'),
        ]
        indexes = [models.Index(fields=['user', 'updated_at'])]

    def __str__(self):
        return f"Statement ({self.user.username}) - {self.uploaded_at.strftime('%Y-%m-%d %H:%M')}"

    def save(self, *args, update_fields=None, **kwargs):
        self.updated_at = timezone.now()
        if update_fields is not None:
            update_fields = {*update_fields, 'updated_at'}
        super().save(*args, update_fields=update_fields, **kwargs)


class DeletedStatement(models.Model):
    """Lets clients notice that a statement is gone. Written by a signal."""

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='deleted_statements')
    statement_id = models.BigIntegerField()
    deleted_at = models.DateTimeField(default=timezone.now)

    class Meta:
        indexes = [models.Index(fields=['user', 'deleted_at'])]


class MonthlyUploadCount(models.Model):
    """Statements per calendar month, without failed ones. Survives the deletion
    of statements, so deleting them does not reset the monthly limit."""

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='monthly_upload_counts')
    month = models.DateField()
    count = models.PositiveIntegerField(default=0)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['user', 'month'], name='unique_upload_count_per_month'),
        ]


class TransactionQuerySet(models.QuerySet):
    def for_api(self):
        """Load what TransactionSerializer needs without a query per row.

        In the order of the statement. PostgreSQL has none of its own and would
        move changed rows to the end.
        """
        return self.order_by('pk').select_related('statement').prefetch_related(
            models.Prefetch('suggested_matches', queryset=Transaction.objects.only('id').order_by('id'))
        )


class Transaction(models.Model):
    TYPE_CHOICES = [
        ('INCOME', 'Income'),
        ('TRANSFER_OUT', 'Transfer Out'),
        ('TRANSFER_IN', 'Transfer In'),
        ('DIRECT_DEBIT', 'Direct Debit'),
        ('STANDING_ORDER', 'Standing Order'),
        ('CARD_PAYMENT', 'Card Payment'),
        ('ATM_WITHDRAWAL', 'ATM Withdrawal'),
        ('FEE_CHARGE', 'Fee/Charge'),
    ]
    OWN_TRANSFER_SOURCE_CHOICES = [
        ('user', 'User'),
        ('account_number', 'Account number'),
        ('confirmed_name', 'Confirmed name'),
    ]

    statement = models.ForeignKey(BankStatement, on_delete=models.CASCADE, related_name='transactions')
    date = models.DateField()
    payee_payer = models.CharField(max_length=255, blank=True, default='')
    description = models.TextField()
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    transaction_type = models.CharField(max_length=20, choices=TYPE_CHOICES)
    category = models.CharField(max_length=60, default='Uncategorized')
    # Chosen by the user for this transaction, not by the AI or a rule.
    category_edited = models.BooleanField(default=False)
    # The AI had doubts, and neither a rule nor the user has decided since.
    category_unsure = models.BooleanField(default=False)
    # See account_numbers.hash_iban(). Null if no number is printed.
    counterparty_hash = models.CharField(max_length=64, blank=True, null=True)
    # The next five are set by transfers.py. The source 'user' marks a decision
    # that is never changed automatically, also when own_transfer is False.
    own_transfer = models.BooleanField(default=False)
    own_transfer_source = models.CharField(
        max_length=16, choices=OWN_TRANSFER_SOURCE_CHOICES, blank=True, null=True
    )
    matched_transaction = models.OneToOneField(
        'self', on_delete=models.SET_NULL, blank=True, null=True, related_name='+'
    )
    # The user connected this pair. Unlike a pair found automatically it is never
    # taken apart again.
    match_confirmed = models.BooleanField(default=False)
    suggested_matches = models.ManyToManyField('self', blank=True)

    objects = TransactionQuerySet.as_manager()

    def __str__(self):
        return f"{self.date} | {self.category} | ${self.amount} ({self.transaction_type})"

    @property
    def has_user_decision(self):
        return self.category_edited or self.own_transfer_source == 'user'

    def copy_user_decisions_to(self, other):
        if self.category_edited:
            other.category = self.category
            other.category_edited = True
            other.category_unsure = False
        if self.own_transfer_source == 'user':
            other.own_transfer = self.own_transfer
            other.own_transfer_source = 'user'
            other.matched_transaction_id = self.matched_transaction_id
            other.match_confirmed = self.match_confirmed


class OwnName(models.Model):
    """A name the user confirmed as their own, so payments to it are transfers."""

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='own_names')
    name = models.CharField(max_length=255)
    # See categories.normalize_name().
    name_key = models.CharField(max_length=255)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['user', 'name_key'], name='unique_own_name_per_user'),
        ]


class CategoryRule(models.Model):
    """The category the user wants for every transaction with this payee."""

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='category_rules')
    payee = models.CharField(max_length=255)
    # See categories.normalize_name().
    payee_key = models.CharField(max_length=255)
    category = models.CharField(max_length=60)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['user', 'payee_key'], name='unique_category_rule_per_payee'),
        ]


class APIUsageRecord(models.Model):
    user = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
        related_name='api_usage_records',
    )
    endpoint = models.CharField(max_length=255)
    method = models.CharField(max_length=10)
    status_code = models.PositiveSmallIntegerField()
    duration_ms = models.PositiveIntegerField()
    request_size_bytes = models.PositiveBigIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['user', 'created_at']),
            models.Index(fields=['endpoint', 'created_at']),
        ]


class GeminiUsageRecord(models.Model):
    """One request to an AI provider. The name is from before there were several."""

    PROVIDER_CHOICES = [
        ('gemini', 'Google Gemini'),
        ('mistral', 'Mistral'),
    ]
    STATUS_CHOICES = [
        ('succeeded', 'Succeeded'),
        ('failed', 'Failed'),
    ]

    user = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
        related_name='gemini_usage_records',
    )
    statement = models.ForeignKey(
        BankStatement,
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
        related_name='gemini_usage_records',
    )
    provider = models.CharField(max_length=16, choices=PROVIDER_CHOICES, default='gemini')
    model_name = models.CharField(max_length=100)
    status = models.CharField(max_length=16, choices=STATUS_CHOICES)
    prompt_tokens = models.PositiveIntegerField(blank=True, null=True)
    completion_tokens = models.PositiveIntegerField(blank=True, null=True)
    total_tokens = models.PositiveIntegerField(blank=True, null=True)
    # Mistral bills text recognition by page instead of by token.
    pages = models.PositiveIntegerField(blank=True, null=True)
    duration_ms = models.PositiveIntegerField()
    error_type = models.CharField(max_length=100, blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        verbose_name = 'AI usage record'
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['user', 'created_at']),
            models.Index(fields=['status', 'created_at']),
        ]


class AuditEvent(models.Model):
    OUTCOME_CHOICES = [
        ('success', 'Success'),
        ('failure', 'Failure'),
    ]

    actor = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
        related_name='audit_events',
    )
    event_type = models.CharField(max_length=80)
    outcome = models.CharField(
        max_length=12,
        choices=OUTCOME_CHOICES,
        default='success',
    )
    target_type = models.CharField(max_length=80, blank=True, default='')
    target_id = models.CharField(max_length=64, blank=True, default='')
    request_method = models.CharField(max_length=10, blank=True, default='')
    request_route = models.CharField(max_length=255, blank=True, default='')
    details = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['actor', 'created_at']),
            models.Index(fields=['event_type', 'created_at']),
        ]


class UserSecuritySettings(models.Model):
    user = models.OneToOneField(
        User,
        on_delete=models.CASCADE,
        related_name='security_settings',
    )
    # True only between registration and email confirmation. An inactive user
    # without this flag was disabled by an administrator and must not be able
    # to reactivate the account through the confirmation flow.
    email_confirmation_pending = models.BooleanField(default=False)
    two_factor_enabled = models.BooleanField(default=False)
    encrypted_totp_secret = models.TextField(blank=True, default='')
    encrypted_pending_totp_secret = models.TextField(blank=True, default='')
    pending_totp_expires_at = models.DateTimeField(blank=True, null=True)
    last_totp_counter = models.BigIntegerField(blank=True, null=True)
    auth_version = models.PositiveIntegerField(default=0)
    updated_at = models.DateTimeField(auto_now=True)


class UserSession(models.Model):
    """One login on one device. Its tokens carry the ID and end with the row."""

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='login_sessions')
    device_name = models.CharField(max_length=100, blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)
    # Set at login and at every token refresh, not at every request.
    last_used_at = models.DateTimeField(default=timezone.now)
    expires_at = models.DateTimeField(db_index=True)


class TwoFactorRecoveryCode(models.Model):
    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name='two_factor_recovery_codes',
    )
    code_hash = models.CharField(max_length=64, unique=True)
    used_at = models.DateTimeField(blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [models.Index(fields=['user', 'used_at'])]


class TwoFactorLoginChallenge(models.Model):
    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name='two_factor_login_challenges',
    )
    challenge_hash = models.CharField(max_length=64, unique=True)
    auth_version = models.PositiveIntegerField()
    expires_at = models.DateTimeField(db_index=True)
    failed_attempts = models.PositiveSmallIntegerField(default=0)
    consumed_at = models.DateTimeField(blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [models.Index(fields=['user', 'expires_at'])]
