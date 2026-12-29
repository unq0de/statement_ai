import binascii
import hmac

from django.conf import settings
from django.contrib.auth.models import User
from django.contrib.auth.password_validation import validate_password
from django.contrib.auth.tokens import default_token_generator
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import IntegrityError, transaction
from django.utils.encoding import force_str
from django.utils.http import urlsafe_base64_decode
from rest_framework import serializers
from rest_framework.exceptions import AuthenticationFailed
from rest_framework_simplejwt.exceptions import InvalidToken, TokenError
from rest_framework_simplejwt.serializers import TokenObtainPairSerializer, TokenRefreshSerializer
from rest_framework_simplejwt.settings import api_settings as jwt_api_settings
from rest_framework_simplejwt.utils import get_md5_hash_password

from .account_numbers import mask_ibans, normalize_iban
from .audit import record_audit_event
from .authentication import resolve_username
from .models import (
    Account,
    BankStatement,
    CategoryRule,
    OwnName,
    Transaction,
    UserSecuritySettings,
    UserSession,
)
from .query_params import MAX_ID
from .services import ALLOWED_CATEGORIES
from .sessions import (
    DEVICE_NAME_LENGTH,
    SESSION_CLAIM,
    SessionRefreshToken,
    continue_session,
    start_session,
)
from .throttles import clear_failed_logins, record_failed_login
from .tokens import email_confirmation_token_generator
from .two_factor import create_login_challenge, get_security_settings, issue_token_pair
from .usage import lock_user


class UserRegistrationSerializer(serializers.ModelSerializer):
    email = serializers.EmailField(
        required=True, allow_blank=False, max_length=User._meta.get_field('email').max_length
    )
    password = serializers.CharField(write_only=True, trim_whitespace=False)

    class Meta:
        model = User
        fields = ['username', 'email', 'password']

    def validate_username(self, value):
        # Check the form that is stored. It can be longer or already taken.
        value = User.normalize_username(value)
        self.fields['username'].run_validators(value)
        # Otherwise someone could take the email address of another person.
        if '@' in value:
            raise serializers.ValidationError('The username must not contain "@".')
        return value

    def validate_password(self, value):
        attributes = {
            name: self.initial_data.get(name, '')
            for name in ('username', 'email')
        }
        user = User(**{
            name: attribute
            for name, attribute in attributes.items()
            if isinstance(attribute, str)
        })
        validate_password(value, user=user)
        return value

    def create(self, validated_data):
        with transaction.atomic():
            try:
                with transaction.atomic():
                    user = User.objects.create_user(
                        username=validated_data['username'],
                        email=validated_data['email'],
                        password=validated_data['password'],
                        is_active=False,
                    )
            except IntegrityError:  # Someone else took the name at the same moment.
                message = User._meta.get_field('username').error_messages['unique']
                raise serializers.ValidationError({'username': [message]}, code='unique') from None
            UserSecuritySettings.objects.create(user=user, email_confirmation_pending=True)
            record_audit_event(
                'auth.registration.created',
                request=self.context.get('request'),
                actor=user,
                target_type='user',
                target_id=user.pk,
            )
        return user


class RegistrationConfirmSerializer(serializers.Serializer):
    uid = serializers.CharField(write_only=True)
    token = serializers.CharField(write_only=True)

    def validate(self, attrs):
        invalid_link = serializers.ValidationError({
            'token': ['This email confirmation link is invalid or expired.']
        }, code='invalid_link')

        try:
            user_id = force_str(urlsafe_base64_decode(attrs['uid']))
            user = User.objects.get(
                pk=user_id,
                is_active=False,
                security_settings__email_confirmation_pending=True,
            )
        except (
            User.DoesNotExist,
            TypeError,
            ValueError,
            OverflowError,
            UnicodeDecodeError,
            binascii.Error,
        ):
            raise invalid_link from None

        if not email_confirmation_token_generator.check_token(user, attrs['token']):
            raise invalid_link

        attrs['user'] = user
        return attrs


class DeviceNameField(serializers.CharField):
    """Shown in the list of sessions. Without it the User-Agent is used."""

    def __init__(self, **kwargs):
        super().__init__(
            write_only=True, required=False, allow_blank=True, max_length=DEVICE_NAME_LENGTH, **kwargs
        )


class RateLimitedTokenObtainPairSerializer(TokenObtainPairSerializer):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Spaces are valid password characters; the reset form keeps them too.
        self.fields['password'].trim_whitespace = False
        self.fields['device_name'] = DeviceNameField()

    def validate(self, attrs):
        request = self.context.get('request')
        username = attrs.get('username', '')  # Or an email address.

        try:
            # Only checks the credentials. Tokens are issued below, once it is
            # clear that this login needs no second factor.
            super(TokenObtainPairSerializer, self).validate(
                {**attrs, 'username': resolve_username(username)}
            )
        except AuthenticationFailed:
            record_failed_login(request, username)
            record_audit_event(
                'auth.login.failed',
                request=request,
                outcome='failure',
            )
            raise

        try:
            validate_password(attrs.get('password', ''), user=self.user)
        except DjangoValidationError:
            clear_failed_logins(request, username)
            record_audit_event(
                'auth.login.rejected_weak_password',
                request=request,
                actor=self.user,
                target_type='user',
                target_id=self.user.pk,
                outcome='failure',
            )
            raise AuthenticationFailed(
                'Your password does not meet the current security requirements. '
                'Request a password reset to continue.',
                code='password_reset_required',
            ) from None

        clear_failed_logins(request, username)
        security_settings = get_security_settings(self.user)
        if settings.TWO_FACTOR_ENABLED and security_settings.two_factor_enabled:
            challenge = create_login_challenge(
                self.user, security_settings.auth_version
            )
            record_audit_event(
                'auth.login.mfa_required',
                request=request,
                actor=self.user,
                target_type='user',
                target_id=self.user.pk,
            )
            return {
                'mfa_required': True,
                'challenge': challenge,
                'expires_in': settings.TWO_FACTOR_CHALLENGE_TIMEOUT_SECONDS,
            }

        record_audit_event(
            'auth.login.succeeded',
            request=request,
            actor=self.user,
            target_type='user',
            target_id=self.user.pk,
        )
        session = start_session(self.user, request, attrs.get('device_name', ''))
        return {
            **issue_token_pair(self.user, security_settings.auth_version, session),
            'username': self.user.get_username(),
        }


class PasswordRevokingTokenRefreshSerializer(TokenRefreshSerializer):
    token_class = SessionRefreshToken

    def validate(self, attrs):
        try:
            refresh = self.token_class(attrs['refresh'])
            user_id = refresh.payload.get(jwt_api_settings.USER_ID_CLAIM)
            user = User.objects.get(pk=user_id, is_active=True)
        except (TokenError, User.DoesNotExist, TypeError, ValueError) as error:
            raise InvalidToken('Token is invalid or expired.') from error

        token_password_hash = refresh.payload.get(
            jwt_api_settings.REVOKE_TOKEN_CLAIM, ''
        )
        current_password_hash = get_md5_hash_password(user.password)
        if not hmac.compare_digest(token_password_hash, current_password_hash):
            raise InvalidToken('Token is invalid or expired.')

        security_settings = get_security_settings(user, create=False)
        current_version = security_settings.auth_version if security_settings else 0
        try:
            token_version = int(refresh.payload.get('auth_version', 0))
        except (TypeError, ValueError) as error:
            raise InvalidToken('Token is invalid or expired.') from error
        if token_version != current_version:
            raise InvalidToken('Token is invalid or expired.')

        with transaction.atomic():
            lock_user(user)
            if SESSION_CLAIM in refresh.payload:
                session = continue_session(user, refresh.payload[SESSION_CLAIM])
                if session is None:
                    raise InvalidToken('Token is invalid or expired.')
            else:  # Issued before sessions existed.
                session = start_session(user, self.context.get('request'))
            refresh.blacklist()
            return issue_token_pair(user, current_version, session)


class TwoFactorSetupSerializer(serializers.Serializer):
    password = serializers.CharField(write_only=True, trim_whitespace=False)


class TwoFactorCodeSerializer(serializers.Serializer):
    code = serializers.CharField(write_only=True, min_length=6, max_length=6)


class TwoFactorDisableSerializer(TwoFactorCodeSerializer):
    password = serializers.CharField(write_only=True, trim_whitespace=False)


class TwoFactorLoginSerializer(serializers.Serializer):
    challenge = serializers.CharField(write_only=True, max_length=128)
    code = serializers.CharField(write_only=True, required=False, max_length=16)
    recovery_code = serializers.CharField(
        write_only=True, required=False, max_length=32
    )
    device_name = DeviceNameField()

    def validate(self, attrs):
        if bool(attrs.get('code')) == bool(attrs.get('recovery_code')):
            raise serializers.ValidationError(
                'Provide exactly one of code or recovery_code.'
            )
        return attrs


class PasswordResetRequestSerializer(serializers.Serializer):
    email = serializers.EmailField()


class PasswordResetConfirmSerializer(serializers.Serializer):
    uid = serializers.CharField(write_only=True)
    token = serializers.CharField(write_only=True)
    new_password = serializers.CharField(write_only=True, trim_whitespace=False)

    def validate(self, attrs):
        invalid_link = serializers.ValidationError({
            'token': ['This password reset link is invalid or expired.']
        }, code='invalid_link')

        try:
            user_id = force_str(urlsafe_base64_decode(attrs['uid']))
            user = User.objects.get(pk=user_id, is_active=True)
        except (
            User.DoesNotExist,
            TypeError,
            ValueError,
            OverflowError,
            UnicodeDecodeError,
            binascii.Error,
        ):
            raise invalid_link from None

        if not default_token_generator.check_token(user, attrs['token']):
            raise invalid_link

        try:
            validate_password(attrs['new_password'], user=user)
        except DjangoValidationError as error:
            raise serializers.ValidationError({'new_password': error.messages}) from error

        attrs['user'] = user
        return attrs


class LogoutSerializer(serializers.Serializer):
    refresh = serializers.CharField(write_only=True, required=False)
    all = serializers.BooleanField(write_only=True, default=False)

    def validate(self, attrs):
        if bool(attrs.get('refresh')) == attrs['all']:
            raise serializers.ValidationError('Provide exactly one of refresh or all.')
        return attrs


class UserSessionSerializer(serializers.ModelSerializer):
    # True for the session that sent this request.
    current = serializers.SerializerMethodField()

    class Meta:
        model = UserSession
        fields = ['id', 'device_name', 'created_at', 'last_used_at', 'current']
        read_only_fields = fields

    def get_current(self, session) -> bool:
        token = getattr(self.context.get('request'), 'auth', None)
        return token is not None and token.get(SESSION_CLAIM) == session.pk


class AccountDeleteSerializer(serializers.Serializer):
    password = serializers.CharField(write_only=True, trim_whitespace=False)
    # TOTP or recovery code. Required when two-factor authentication is enabled.
    code = serializers.CharField(write_only=True, required=False, max_length=32)


class AccountSerializer(serializers.ModelSerializer):
    # Only used to recognize the account. Never stored or returned in full.
    iban = serializers.CharField(write_only=True, required=False, max_length=64)

    class Meta:
        model = Account
        fields = ['id', 'name', 'last4', 'iban', 'created_at']
        read_only_fields = ['id', 'last4', 'created_at']

    def validate_name(self, value):
        return mask_ibans(value)

    def validate_iban(self, value):
        iban = normalize_iban(value)
        if iban is None:
            raise serializers.ValidationError('This is not a valid IBAN.')
        return iban


class TransactionSerializer(serializers.ModelSerializer):
    statement_id = serializers.IntegerField(read_only=True)
    account_id = serializers.IntegerField(source='statement.account_id', read_only=True, allow_null=True)
    matched_transaction_id = serializers.IntegerField(read_only=True, allow_null=True)
    suggested_match_ids = serializers.SerializerMethodField()

    class Meta:
        model = Transaction
        fields = [
            'id',
            'statement_id',
            'account_id',
            'date',
            'payee_payer',
            'description',
            'amount',
            'transaction_type',
            'category',
            'category_edited',
            'category_unsure',
            'own_transfer',
            'own_transfer_source',
            'matched_transaction_id',
            'suggested_match_ids',
        ]

    def get_suggested_match_ids(self, transaction) -> list[int]:
        return [match.pk for match in transaction.suggested_matches.all()]


class TransactionUpdateSerializer(serializers.Serializer):
    """Needs the transaction to change as `transaction` in the context."""

    category = serializers.ChoiceField(
        choices=ALLOWED_CATEGORIES, required=False,
        # The standard message repeats the input, which may not be valid Unicode.
        error_messages={'invalid_choice': 'This is not one of the categories.'},
    )
    # Also change the other transactions of the payee, now and in the future.
    apply_to_payee = serializers.BooleanField(default=False)
    # Null returns to the automatic rules.
    own_transfer = serializers.BooleanField(required=False, allow_null=True)
    matched_transaction_id = serializers.IntegerField(
        required=False, allow_null=True, min_value=1, max_value=MAX_ID
    )

    def validate(self, attrs):
        if not set(attrs) - {'apply_to_payee'}:
            raise serializers.ValidationError('Provide at least one field to change.')
        if attrs['apply_to_payee']:
            if 'category' not in attrs:
                raise serializers.ValidationError({'apply_to_payee': ['Only possible with a category.']})
            if not self.context['transaction'].payee_payer:
                raise serializers.ValidationError({'apply_to_payee': ['This transaction has no payee.']})
        if attrs.get('matched_transaction_id') is not None and not attrs.get('own_transfer', True):
            raise serializers.ValidationError(
                {'matched_transaction_id': ['Only possible for an own transfer.']}
            )
        return attrs


class OwnNameSerializer(serializers.ModelSerializer):
    class Meta:
        model = OwnName
        fields = ['id', 'name', 'created_at']
        read_only_fields = ['id', 'created_at']

    def validate_name(self, value):
        return mask_ibans(value)


class CategoryRuleSerializer(serializers.ModelSerializer):
    class Meta:
        model = CategoryRule
        fields = ['id', 'payee', 'category', 'created_at']
        read_only_fields = fields


class BankStatementListSerializer(serializers.ModelSerializer):
    account_id = serializers.IntegerField(read_only=True, allow_null=True)

    class Meta:
        model = BankStatement
        fields = [
            'id',
            'account_id',
            'uploaded_at',
            'updated_at',
            'processing_status',
            'error_code',
            'is_processed',
            'skipped_transactions',
            'ai_evaluation',
            'period_start',
            'period_end',
            'opening_balance',
            'closing_balance',
            'balance_matches',
            'currency',
            'bank_name',
        ]
        read_only_fields = fields


class BankStatementUpdateSerializer(serializers.Serializer):
    account_id = serializers.IntegerField(allow_null=True, min_value=1, max_value=MAX_ID)


class BankStatementSerializer(BankStatementListSerializer):
    transactions = TransactionSerializer(many=True, read_only=True)

    class Meta(BankStatementListSerializer.Meta):
        fields = [*BankStatementListSerializer.Meta.fields, 'transactions']
        read_only_fields = fields
