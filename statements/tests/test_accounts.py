"""Security regression tests for accounts, login, tokens and the admin."""

import time
from datetime import timedelta
from threading import Event, Thread
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import pyotp
from django.contrib.auth import get_user_model
from django.contrib.auth.hashers import MD5PasswordHasher
from django.core import mail
from django.core.cache import cache
from django.core.management import call_command
from django.db import connection, transaction
from django.test import TestCase, TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken, OutstandingToken
from rest_framework_simplejwt.tokens import RefreshToken

from ..extraction import record_ai_usage
from ..models import AuditEvent, BankStatement, GeminiUsageRecord, UserSession
from ..two_factor import (
    create_login_challenge,
    encrypt_totp_secret,
    generate_recovery_codes,
    get_security_settings,
    issue_token_pair,
)
from ..usage import lock_user

User = get_user_model()
PASSWORD = 'StrongPass123!'
UNLIMITED = {'limit': 100_000, 'window_seconds': 3600}


def limits(**overrides):
    from django.conf import settings

    rules = {name: UNLIMITED for name in settings.API_RATE_LIMITS}
    for name, limit in overrides.items():
        rules[name] = {'limit': limit, 'window_seconds': 3600}
    return override_settings(API_RATE_LIMITS=rules)


class AccountTestCase(TestCase):
    def setUp(self):
        cache.clear()
        mail.outbox.clear()
        self.client = APIClient()
        self.user = User.objects.create_user('alice', 'alice@example.com', PASSWORD)

    def post(self, path, data, **kwargs):
        return self.client.post(path, data, format='json', **kwargs)

    def login(self, username='alice', password=PASSWORD, **kwargs):
        return self.post('/api/auth/login/', {'username': username, 'password': password}, **kwargs)

    def authenticate(self, **kwargs):
        response = self.login(**kwargs)
        self.assertEqual(response.status_code, 200, response.content)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {response.data['access']}")
        return response.data

    def register(self, username='carol', email='carol@example.com'):
        return self.post(
            '/api/auth/register/', {'username': username, 'email': email, 'password': PASSWORD}
        )

    def enable_two_factor(self, user=None):
        user = user or self.user
        secret = pyotp.random_base32()
        security = get_security_settings(user)
        security.two_factor_enabled = True
        security.encrypted_totp_secret = encrypt_totp_secret(secret)
        security.save()
        return secret

    @staticmethod
    def link_values(message):
        link = next(word for word in message.body.split() if 'token=' in word)
        query = parse_qs(urlsplit(link).fragment)
        return {'uid': query['uid'][0], 'token': query['token'][0]}


class RegistrationSecurityTests(AccountTestCase):
    def test_disabled_user_cannot_reactivate_account(self):
        self.user.is_active = False
        self.user.save()

        response = self.post(
            '/api/auth/register/resend-confirmation/', {'email': 'alice@example.com'}
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(mail.outbox, [])

    def test_user_disabled_after_confirmation_cannot_reuse_link(self):
        self.register()
        values = self.link_values(mail.outbox[0])
        self.assertEqual(self.post('/api/auth/register/confirm/', values).status_code, 200)
        User.objects.filter(username='carol').update(is_active=False)

        self.assertEqual(self.post('/api/auth/register/confirm/', values).status_code, 400)
        self.assertFalse(User.objects.get(username='carol').is_active)

    def test_manually_activated_then_disabled_user_cannot_reactivate(self):
        self.register()
        values = self.link_values(mail.outbox[0])
        user = User.objects.get(username='carol')
        for active in (True, False):
            user.is_active = active
            user.save()

        self.assertEqual(self.post('/api/auth/register/confirm/', values).status_code, 400)

    def test_confirmation_link_cannot_reset_password(self):
        self.register()
        values = self.link_values(mail.outbox[0])
        self.post('/api/auth/register/confirm/', values)

        response = self.post(
            '/api/auth/password-reset/confirm/', {**values, 'new_password': 'Another-Pass-987!'}
        )

        self.assertEqual(response.status_code, 400)

    def test_password_reset_token_cannot_confirm_registration(self):
        self.post('/api/auth/password-reset/', {'email': 'alice@example.com'})
        values = self.link_values(mail.outbox[0])
        self.user.is_active = False
        self.user.save()

        self.assertEqual(self.post('/api/auth/register/confirm/', values).status_code, 400)

    def test_second_account_with_active_email_cannot_be_confirmed(self):
        self.register('mallory', 'carol@example.com')
        self.register('carol', 'CAROL@example.com')
        first, second = (self.link_values(message) for message in mail.outbox)

        self.assertEqual(self.post('/api/auth/register/confirm/', first).status_code, 200)
        self.assertEqual(self.post('/api/auth/register/confirm/', second).status_code, 400)
        self.assertEqual(User.objects.filter(email__iexact='carol@example.com', is_active=True).count(), 1)

    def test_registering_a_taken_email_sends_no_mail_and_looks_the_same(self):
        response = self.register('mallory', 'ALICE@example.com')

        self.assertEqual(response.status_code, 201)
        self.assertEqual(mail.outbox, [])

    def test_earlier_registration_with_same_email_does_not_block_resend(self):
        self.register('mallory', 'carol@example.com')
        self.register('carol', 'carol@example.com')
        mail.outbox.clear()

        self.post('/api/auth/register/resend-confirmation/', {'email': 'carol@example.com'})

        self.assertTrue(any('carol' in message.body for message in mail.outbox))


    def test_new_usernames_cannot_look_like_an_email_address(self):
        response = self.register('victim@example.com', 'mallory@example.com')

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data['username'], ['The username must not contain "@".'])
        self.assertFalse(User.objects.filter(email='mallory@example.com').exists())


    def test_usernames_are_compared_in_the_form_in_which_they_are_stored(self):
        # Django stores usernames in the Unicode form NFKC: a full-width "a" becomes "a".
        for name in ('\uff41lice', '\ufdfa', 'x' * 149 + '\ufb03'):
            with self.subTest(name):
                self.assertEqual(self.register(name).status_code, 400)
        self.assertEqual(self.register('x\u00b2').data['username'], 'x2')
        User.objects.filter(username='x2').update(is_active=True)
        self.assertEqual(self.login('x\u00b2').status_code, 200)

    def test_same_username_at_the_same_time(self):
        # Both requests passed the check before either was stored.
        with patch('rest_framework.validators.UniqueValidator.__call__'):
            response = self.register('alice')
        self.assertEqual(response.status_code, 400)
        self.assertEqual([error.code for error in response.data['username']], ['unique'])

    def test_too_long_email_is_invalid_input_not_a_server_error(self):
        self.assertEqual(self.register(email='a' * 250 + '@example.com').status_code, 400)


class EmailLimitTests(AccountTestCase):
    def attempt(self, path, **kwargs):
        return [self.client.post(path, **kwargs).status_code for _ in range(2)]

    def test_email_limit_covers_every_request_format(self):
        path = '/api/auth/password-reset/'
        for kwargs in (
            {'data': {'email': 'alice@example.com'}, 'format': 'json'},
            {'data': {'email': 'alice@example.com'}, 'format': 'multipart'},
            {'data': {'email': 'alice@example.com', 'pad': 'x' * 5000}, 'format': 'json'},
            {'data': 'email=ALICE%40example.com', 'content_type': 'application/x-www-form-urlencoded'},
        ):
            cache.clear()
            with self.subTest(kwargs=str(kwargs)[:80]), limits(password_reset_email=1):
                self.assertEqual(self.attempt(path, **kwargs), [200, 429])

    def test_registration_is_limited_per_email_address(self):
        with limits(registration_confirmation_email=1):
            self.assertEqual(self.register('one', 'victim@example.com').status_code, 201)
            self.assertEqual(self.register('two', 'victim@example.com').status_code, 429)
        self.assertEqual(len(mail.outbox), 1)

    def test_emails_are_sent_by_the_worker_without_the_token(self):
        with patch('statements.tasks.send_password_reset_email_task.delay') as delay:
            self.post('/api/auth/password-reset/', {'email': 'alice@example.com'})
            self.post('/api/auth/password-reset/', {'email': 'nobody@example.com'})

        # Same amount of work for known and unknown addresses.
        self.assertEqual([call.args for call in delay.call_args_list], [(self.user.pk,), (None,)])

    def test_unreachable_broker_does_not_reveal_account(self):
        with patch('statements.tasks.send_password_reset_email_task.delay', side_effect=OSError):
            known = self.post('/api/auth/password-reset/', {'email': 'alice@example.com'})
            unknown = self.post('/api/auth/password-reset/', {'email': 'nobody@example.com'})

        self.assertEqual((known.status_code, known.data), (unknown.status_code, unknown.data))


class EmailLoginTests(AccountTestCase):
    def test_username_and_email_reach_the_same_account(self):
        for name in ('alice', ' alice ', 'alice@example.com', 'ALICE@Example.com', ' alice@example.com '):
            with self.subTest(name):
                response = self.login(name)
                self.assertEqual(response.status_code, 200, response.content)
                self.assertEqual(set(response.data), {'access', 'refresh', 'username'})
                self.assertEqual(response.data['username'], 'alice')

    def test_second_factor_is_still_required(self):
        secret = self.enable_two_factor()
        challenge = self.login('alice@example.com')
        self.assertEqual(set(challenge.data), {'mfa_required', 'challenge', 'expires_in'})

        response = self.post('/api/auth/login/2fa/', {
            'challenge': challenge.data['challenge'], 'code': pyotp.TOTP(secret).now(),
        })

        self.assertEqual(response.status_code, 200)
        self.assertEqual(set(response.data), {'access', 'refresh', 'username'})
        self.assertEqual(response.data['username'], 'alice')

    def test_failures_do_not_reveal_whether_the_account_exists(self):
        self.register('carol', 'carol@example.com')  # Never confirmed.
        encode, results = MD5PasswordHasher.encode, []
        for name, password in (
            ('alice@example.com', 'wrong'), ('nobody@example.com', 'wrong'), ('carol@example.com', PASSWORD),
        ):
            with (
                patch.object(MD5PasswordHasher, 'encode', autospec=True, side_effect=encode) as hashing,
                CaptureQueriesContext(connection) as queries,
            ):
                response = self.login(name, password)
            self.assertEqual(hashing.call_count, 1, name)  # One password check.
            results.append((response.status_code, response.data, len(queries)))

        self.assertEqual(results[0][0], 401)
        self.assertEqual(results[0][1]['code'], 'no_active_account')
        self.assertEqual(results[1:], [results[0]] * 2)

    def test_email_of_a_disabled_account_does_not_hide_the_active_one(self):
        User.objects.create_user('former', 'alice@example.com', 'Other-Pass-987!', is_active=False)
        self.assertEqual(self.login('alice@example.com').data['username'], 'alice')
        self.assertEqual(self.login('alice@example.com', 'Other-Pass-987!').status_code, 401)

    def test_existing_usernames_with_an_at_sign(self):
        User.objects.create_user('bob@work', 'bob@example.com', PASSWORD)
        User.objects.create_user('alice@example.com', 'mallory@example.com', 'Other-Pass-987!')

        self.assertEqual(self.login('bob@work').data['username'], 'bob@work')
        # The owner of an address comes before an account that is only named like it.
        self.assertEqual(self.login('alice@example.com').data['username'], 'alice')
        self.assertEqual(self.login('alice@example.com', 'Other-Pass-987!').status_code, 401)

    def test_unusable_characters_are_invalid_input_not_a_server_error(self):
        for name in ('a\\u0000', 'a\\u0000@example.com', '\\ud800', '\\ud800@example.com'):
            with self.subTest(name):
                response = self.client.post(
                    '/api/auth/login/', f'{{"username": "{name}", "password": "x"}}',
                    content_type='application/json',
                )
                self.assertEqual(response.status_code, 400)


class LoginProtectionTests(AccountTestCase):
    def test_username_and_email_share_the_failure_counters(self):
        names = ['alice', 'alice@example.com', ' ALICE@example.com ']
        for first, second in (names[:2], names[1::-1], names[1:]):
            with self.subTest(first=first, second=second), limits():
                cache.clear()
                codes = [self.login(name, 'wrong').status_code for name in [first, second, first, second, first]]
                self.assertEqual(codes, [401] * 5)
                self.assertEqual([self.login(name).status_code for name in names], [429] * 3)

    def test_username_sent_as_a_number_is_counted_too(self):
        User.objects.create_user('12345', 'number@example.com', PASSWORD)
        with limits():
            codes = [self.login(12345, 'wrong').status_code for _ in range(6)]
            self.assertEqual(codes, [401] * 5 + [429])
            self.assertEqual(self.login('12345').status_code, 429)

    def test_counter_for_all_addresses_is_shared_too(self):
        with limits(), patch('statements.throttles.ACCOUNT_FAILED_LOGIN_LIMIT', 6):
            for number in range(6):
                name = 'alice' if number % 2 else 'alice@example.com'
                self.login(name, 'wrong', REMOTE_ADDR=f'10.0.0.{number}')
            for name in ('alice', 'alice@example.com'):
                self.assertEqual(self.login(name, REMOTE_ADDR='10.0.1.1').status_code, 429)

    def test_login_with_email_clears_failures_of_the_username(self):
        with limits():
            for _ in range(4):
                self.login('alice', 'wrong')
            self.assertEqual(self.login('alice@example.com').status_code, 200)
            self.assertEqual([self.login('alice', 'wrong').status_code for _ in range(5)], [401] * 5)

    def test_usernames_like_a_foreign_email_keep_the_counters_apart(self):
        User.objects.create_user('alice@example.com', 'mallory@example.com', PASSWORD)
        with limits():
            for _ in range(5):
                self.login('mallory@example.com', 'wrong')
            self.assertEqual(self.login('mallory@example.com').status_code, 429)
            self.assertEqual(self.login('alice@example.com').status_code, 200)

    def test_password_guessing_is_capped_per_account_across_addresses(self):
        with limits(), patch('statements.throttles.ACCOUNT_FAILED_LOGIN_LIMIT', 6):
            for number in range(6):
                self.login(password='wrong', REMOTE_ADDR=f'10.0.0.{number}')

            self.assertEqual(self.login(REMOTE_ADDR='10.0.1.1').status_code, 429)

    def test_two_factor_guessing_is_capped_per_account(self):
        self.enable_two_factor()
        code = generate_recovery_codes(self.user)[0]
        version = get_security_settings(self.user).auth_version
        with limits(), patch('statements.throttles.TWO_FACTOR_FAILURE_LIMIT', 3):
            for _ in range(3):
                self.post('/api/auth/login/2fa/', {
                    'challenge': create_login_challenge(self.user, version), 'code': '000000',
                })
            response = self.post('/api/auth/login/2fa/', {
                'challenge': create_login_challenge(self.user, version), 'recovery_code': code,
            })

        self.assertEqual(response.status_code, 429)

    def test_two_factor_can_be_set_up_again_at_once(self):
        """The last used code belongs to the old secret and says nothing about the new one."""
        with limits():
            for _ in range(2):
                self.authenticate_with_token()
                secret = self.post('/api/auth/2fa/setup/', {'password': PASSWORD}).data['secret']
                code = pyotp.TOTP(secret).generate_otp(int(time.time() // 30) + 1)
                self.assertEqual(self.post('/api/auth/2fa/enable/', {'code': code}).status_code, 200)
                security = get_security_settings(self.user)
                security.two_factor_enabled = False  # As if disabled with an even later code.
                security.save()

    def test_new_password_ends_logins_that_wait_for_the_second_factor(self):
        secret = self.enable_two_factor()
        challenge = self.login().data['challenge']
        self.user.set_password('Another-Pass-987!')
        self.user.save()

        response = self.post('/api/auth/login/2fa/', {'challenge': challenge, 'code': pyotp.TOTP(secret).now()})

        self.assertEqual(response.status_code, 401)

    def test_non_ascii_digits_are_an_invalid_code_not_a_server_error(self):
        self.enable_two_factor()
        self.authenticate_with_token()

        response = self.post('/api/auth/2fa/disable/', {'password': PASSWORD, 'code': '١٢٣٤٥٦'})

        self.assertEqual(response.status_code, 400)

    def authenticate_with_token(self):
        pair = issue_token_pair(self.user, get_security_settings(self.user).auth_version)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {pair['access']}")
        return pair

    def test_wrong_password_on_two_factor_changes_is_audited(self):
        self.enable_two_factor()
        self.authenticate_with_token()
        for path, event in (
            ('/api/auth/2fa/disable/', 'auth.two_factor.disable_failed'),
            ('/api/auth/2fa/recovery-codes/', 'auth.two_factor.recovery_codes_failed'),
        ):
            with self.subTest(path=path):
                self.assertEqual(self.post(path, {'password': 'x', 'code': '000000'}).status_code, 400)
                self.assertTrue(AuditEvent.objects.filter(event_type=event, actor=self.user).exists())

    def test_password_with_outer_spaces_works_everywhere(self):
        password = ' Spaced-Pass-987! '
        with limits():
            self.post('/api/auth/password-reset/', {'email': 'alice@example.com'})
            response = self.post('/api/auth/password-reset/confirm/', {
                **self.link_values(mail.outbox[0]), 'new_password': password,
            })
            self.assertEqual(response.status_code, 200)
            self.authenticate(password=password)
            response = self.client.delete(
                '/api/auth/account/', {'password': password}, format='json'
            )
        self.assertEqual(response.status_code, 200)

    def test_account_deletion_password_guesses_are_limited(self):
        self.authenticate()
        codes = [
            self.client.delete('/api/auth/account/', {'password': 'x'}, format='json').status_code
            for _ in range(6)
        ]
        self.assertEqual(codes, [400] * 5 + [429])

    def test_account_deletion_requires_second_factor_when_enabled(self):
        secret = self.enable_two_factor()
        self.authenticate_with_token()

        response = self.client.delete('/api/auth/account/', {'password': PASSWORD}, format='json')
        self.assertEqual(response.status_code, 400)
        self.assertTrue(User.objects.filter(pk=self.user.pk).exists())

        response = self.client.delete(
            '/api/auth/account/',
            {'password': PASSWORD, 'code': pyotp.TOTP(secret).now()},
            format='json',
        )
        self.assertEqual(response.status_code, 200)


class TokenLifecycleTests(AccountTestCase):
    def refresh(self, token):
        return self.post('/api/auth/refresh/', {'refresh': token})

    def test_refresh_token_is_replaced_and_single_use(self):
        first = self.authenticate()['refresh']
        response = self.refresh(first)

        self.assertEqual(response.status_code, 200)
        self.assertNotEqual(response.data['refresh'], first)
        self.expire_grace_period()
        self.assertEqual(self.refresh(first).status_code, 401)
        self.assertEqual(self.refresh(response.data['refresh']).status_code, 200)

    def expire_grace_period(self):
        BlacklistedToken.objects.update(blacklisted_at=timezone.now() - timedelta(seconds=61))

    def test_repeating_a_refresh_after_a_lost_answer_keeps_the_user_logged_in(self):
        first = self.authenticate()['refresh']
        self.assertEqual(self.refresh(first).status_code, 200)  # The answer gets lost.

        repeated = self.refresh(first)

        self.assertEqual(repeated.status_code, 200)
        self.assertEqual(self.refresh(repeated.data['refresh']).status_code, 200)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {repeated.data['access']}")
        self.assertEqual(self.client.get('/api/auth/sessions/').data['count'], 1)

    def test_grace_period_never_survives_a_logout(self):
        for name, body in (('one', None), ('all', {'all': True})):
            with self.subTest(name):
                self.client.credentials()
                first = self.authenticate()['refresh']
                second = self.refresh(first).data['refresh']
                self.assertEqual(
                    self.post('/api/auth/logout/', body or {'refresh': second}).status_code, 200
                )
                self.client.credentials()
                self.assertEqual(self.refresh(first).status_code, 401)
                self.assertEqual(self.refresh(second).status_code, 401)

    def test_refresh_token_lasts_30_days_by_default(self):
        token = RefreshToken(self.authenticate()['refresh'])
        self.assertEqual(token['exp'] - token['iat'], 30 * 24 * 3600)

    def test_tokens_from_before_the_update_still_work(self):
        pair = issue_token_pair(self.user, get_security_settings(self.user).auth_version)
        response = self.refresh(pair['refresh'])

        self.assertEqual(response.status_code, 200)
        self.assertEqual(UserSession.objects.count(), 1)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {pair['access']}")
        self.assertEqual(self.client.get('/api/statements/').status_code, 200)

    def test_sessions_are_listed_with_device_and_can_be_ended(self):
        phone = self.post('/api/auth/login/', {
            'username': 'alice', 'password': PASSWORD, 'device_name': 'Phone',
        }).data
        self.authenticate(HTTP_USER_AGENT='Browser/1.0')

        sessions = self.client.get('/api/auth/sessions/').data['results']
        self.assertEqual(
            [(row['device_name'], row['current']) for row in sessions],
            [('Browser/1.0', True), ('Phone', False)],
        )
        self.assertTrue(all(row['last_used_at'] for row in sessions))
        url = f"/api/auth/sessions/{sessions[1]['id']}/"
        self.assertEqual(self.client.delete(url).status_code, 200)
        self.assertEqual(self.client.delete(url).status_code, 404)

        self.assertEqual(self.client.get('/api/statements/').status_code, 200)
        self.client.credentials()
        self.assertEqual(self.refresh(phone['refresh']).status_code, 401)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {phone['access']}")
        self.assertEqual(self.client.get('/api/statements/').status_code, 401)

    def test_sessions_of_other_users_are_not_found(self):
        User.objects.create_user('bob', 'bob@example.com', PASSWORD)
        self.login('bob')
        self.authenticate()

        self.assertEqual(self.client.get('/api/auth/sessions/').data['count'], 1)
        bobs = UserSession.objects.get(user__username='bob')
        self.assertEqual(self.client.delete(f'/api/auth/sessions/{bobs.pk}/').status_code, 404)
        self.assertTrue(UserSession.objects.filter(pk=bobs.pk).exists())

    def test_new_password_ends_every_session(self):
        first = self.authenticate()
        self.refresh(first['refresh'])
        self.post('/api/auth/password-reset/', {'email': 'alice@example.com'})
        self.client.credentials()
        response = self.post('/api/auth/password-reset/confirm/', {
            **self.link_values(mail.outbox[0]), 'new_password': 'Another-Pass-987!',
        })

        self.assertEqual(response.status_code, 200)
        self.assertFalse(UserSession.objects.exists())
        self.assertEqual(self.refresh(first['refresh']).status_code, 401)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {first['access']}")
        self.assertEqual(self.client.get('/api/statements/').status_code, 401)

    def test_login_that_needs_a_second_factor_starts_the_session_afterwards(self):
        secret = self.enable_two_factor()
        challenge = self.login().data['challenge']
        self.assertFalse(UserSession.objects.exists())
        self.assertFalse(OutstandingToken.objects.exists())

        response = self.post('/api/auth/login/2fa/', {
            'challenge': challenge, 'code': pyotp.TOTP(secret).now(), 'device_name': 'Phone',
        })

        self.assertEqual(response.status_code, 200)
        self.assertEqual(UserSession.objects.get().device_name, 'Phone')

    def test_expired_sessions_are_hidden_and_cleaned_up(self):
        self.login()
        UserSession.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
        self.authenticate()

        self.assertEqual(self.client.get('/api/auth/sessions/').data['count'], 1)
        call_command('delete_expired_data', verbosity=0)
        self.assertEqual(UserSession.objects.count(), 1)

    def test_logout_revokes_the_refresh_token(self):
        token = self.authenticate()['refresh']

        self.assertEqual(self.post('/api/auth/logout/', {'refresh': token}).status_code, 200)
        self.assertEqual(self.refresh(token).status_code, 401)

    def test_logout_everywhere_revokes_every_token(self):
        other = self.login().data
        self.authenticate()

        self.assertEqual(self.post('/api/auth/logout/', {'all': True}).status_code, 200)
        self.assertEqual(self.refresh(other['refresh']).status_code, 401)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {other['access']}")
        self.assertEqual(self.client.get('/api/statements/').status_code, 401)

    def test_logout_rejects_another_users_token(self):
        User.objects.create_user('bob', 'bob@example.com', PASSWORD)
        bobs = self.login('bob').data['refresh']
        self.authenticate()

        self.assertEqual(self.post('/api/auth/logout/', {'refresh': bobs}).status_code, 400)
        self.assertEqual(self.refresh(bobs).status_code, 200)

    def test_usable_refresh_tokens_are_not_stored_in_the_database(self):
        first = self.authenticate()['refresh']
        self.refresh(first)

        self.assertGreaterEqual(OutstandingToken.objects.count(), 2)
        self.assertEqual(set(OutstandingToken.objects.values_list('token', flat=True)), {''})


class ParallelRefreshTests(TransactionTestCase):
    def test_refresh_during_a_password_change_does_not_deadlock(self):
        cache.clear()
        user = User.objects.create_user('alice', 'alice@example.com', PASSWORD)
        login = APIClient().post('/api/auth/login/', {'username': 'alice', 'password': PASSWORD}).data
        locked, results = Event(), []

        def refresh():
            locked.wait(5)
            client = APIClient(raise_request_exception=False)
            results.append(client.post('/api/auth/refresh/', {'refresh': login['refresh']}).status_code)
            connection.close()

        thread = Thread(target=refresh)
        thread.start()
        with transaction.atomic():
            user = User.objects.select_for_update().get(pk=user.pk)
            locked.set()
            time.sleep(0.5)  # The refresh now holds everything it can get.
            user.set_password('Another-Pass-987!')
            user.save()
        thread.join()

        self.assertIn(results[0], (200, 401))
        self.assertFalse(UserSession.objects.exists())


class ParallelChangeTests(TransactionTestCase):
    """Two requests of one user that need the same rows in a different order."""

    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user('alice', 'alice@example.com', PASSWORD)
        self.tokens = APIClient().post('/api/auth/login/', {'username': 'alice', 'password': PASSWORD}).data
        self.client = self.api()
        self.locked = Event()

    def api(self):
        client = APIClient(raise_request_exception=False)
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {self.tokens['access']}")
        return client

    def in_parallel(self, method, path, data):
        """Send the request as soon as `self.locked` is set."""
        def run():
            self.locked.wait(5)
            self.parallel_status = getattr(self.api(), method)(path, data, format='json').status_code
            connection.close()

        thread = Thread(target=run)
        thread.start()
        self.addCleanup(thread.join)
        return thread

    def wait_for_parallel_request(self):
        self.locked.set()
        time.sleep(0.5)  # It now holds everything it can get.

    def test_refresh_while_two_factor_is_enabled(self):
        secret = self.client.post('/api/auth/2fa/setup/', {'password': PASSWORD}).data['secret']
        thread = self.in_parallel('post', '/api/auth/refresh/', {'refresh': self.tokens['refresh']})

        def slowly(user):
            self.wait_for_parallel_request()
            return generate_recovery_codes(user)

        with patch('statements.views.two_factor.generate_recovery_codes', side_effect=slowly):
            response = self.client.post('/api/auth/2fa/enable/', {'code': pyotp.TOTP(secret).now()})
        thread.join()

        self.assertEqual((response.status_code, self.parallel_status), (200, 401))

    def test_account_deletion_while_a_statement_is_stored(self):
        statement = BankStatement.objects.create(user=self.user)
        thread = self.in_parallel('delete', '/api/auth/account/', {'password': PASSWORD})

        with transaction.atomic():
            lock_user(self.user)
            self.wait_for_parallel_request()
            BankStatement.objects.filter(pk=statement.pk).update()
        thread.join()

        self.assertEqual(self.parallel_status, 200)
        self.assertFalse(BankStatement.objects.exists())


    def test_usage_is_recorded_while_the_statement_is_deleted(self):
        statement = BankStatement.objects.create(user=self.user)

        def record():
            self.locked.wait(5)
            record_ai_usage(statement, 'gemini', 'model', time.monotonic())
            connection.close()

        thread = Thread(target=record)
        thread.start()
        with transaction.atomic():
            BankStatement.objects.filter(pk=statement.pk).delete()
            self.wait_for_parallel_request()
        thread.join()

        usage = GeminiUsageRecord.objects.get()
        self.assertEqual((usage.user, usage.statement), (self.user, None))


class AdminLoginTests(AccountTestCase):
    def setUp(self):
        super().setUp()
        self.admin = User.objects.create_superuser('root', 'root@example.com', PASSWORD)

    def admin_login(self, **extra):
        return self.client.post(
            '/admin/login/', {'username': 'root', 'password': PASSWORD, 'next': '/admin/', **extra}
        )

    def test_admin_login_is_rate_limited_and_audited(self):
        codes = [self.admin_login(password='wrong').status_code for _ in range(11)]

        self.assertIn(429, codes)
        self.assertTrue(AuditEvent.objects.filter(event_type='admin.login.failed').exists())

    def test_admin_login_without_two_factor_enrolled(self):
        self.assertEqual(self.admin_login().status_code, 302)
        self.assertTrue(AuditEvent.objects.filter(event_type='admin.login.succeeded').exists())

    def test_admin_login_requires_code_when_enrolled(self):
        secret = self.enable_two_factor(self.admin)

        self.assertEqual(self.admin_login().status_code, 200)
        self.assertEqual(self.admin_login(code='000000').status_code, 200)
        self.assertNotIn('_auth_user_id', self.client.session)
        self.assertEqual(self.admin_login(code=pyotp.TOTP(secret).now()).status_code, 302)

    def test_login_page_shows_the_code_field(self):
        self.assertContains(self.client.get('/admin/login/'), 'name="code"')
