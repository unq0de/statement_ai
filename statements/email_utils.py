import math
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from django.conf import settings
from django.contrib.auth.tokens import default_token_generator
from django.core.mail import EmailMultiAlternatives
from django.template.loader import render_to_string
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode

from .tokens import email_confirmation_token_generator


def send_case_email(template_name, context, recipient):
    template_path = f'emails/{template_name}'
    message = EmailMultiAlternatives(
        subject=render_to_string(f'{template_path}_subject.txt', context).strip(),
        body=render_to_string(f'{template_path}.txt', context),
        from_email=settings.DEFAULT_FROM_EMAIL,
        to=[recipient],
    )
    if settings.EMAIL_USE_HTML_TEMPLATES:
        message.attach_alternative(render_to_string(f'{template_path}.html', context), 'text/html')
    return message.send(fail_silently=False)


def _link_with_credentials(base_url, uid, token):
    """Put the values in the fragment, which browsers never send to a server."""
    if not base_url:
        return ''
    parts = urlsplit(base_url)
    fragment = parse_qsl(parts.fragment, keep_blank_values=True)
    fragment.extend((('uid', uid), ('token', token)))
    return urlunsplit(parts._replace(fragment=urlencode(fragment)))


def _expiry_minutes():
    return max(1, math.ceil(settings.PASSWORD_RESET_TIMEOUT / 60))


def send_registration_confirmation(user):
    uid = urlsafe_base64_encode(force_bytes(user.pk))
    token = email_confirmation_token_generator.make_token(user)
    return send_case_email(
        template_name='registration_confirmation',
        context={
            'username': user.get_username(),
            'confirmation_link': _link_with_credentials(
                settings.REGISTRATION_CONFIRMATION_URL, uid, token
            ),
            'expiry_minutes': _expiry_minutes(),
        },
        recipient=user.email,
    )


def send_password_reset(user):
    uid = urlsafe_base64_encode(force_bytes(user.pk))
    token = default_token_generator.make_token(user)
    return send_case_email(
        template_name='password_reset',
        context={
            'username': user.get_username(),
            'reset_link': _link_with_credentials(settings.PASSWORD_RESET_URL, uid, token),
            'uid': uid,
            'token': token,
            'expiry_minutes': _expiry_minutes(),
        },
        recipient=user.email,
    )
