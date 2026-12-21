from django.contrib.auth import get_user_model
from django.core import mail
from django.core.cache import cache
from django.test import TestCase
from rest_framework.test import APIClient

User = get_user_model()


class ApiTestCase(TestCase):
    def setUp(self):
        cache.clear()
        self.client = APIClient()
        self.user = User.objects.create_user(
            username='alice',
            email='alice@example.com',
            password='StrongPass123!',
        )
        self.other_user = User.objects.create_user(
            username='bob',
            email='bob@example.com',
            password='StrongPass456!',
        )
        mail.outbox.clear()

    def request_password_reset(self, email='alice@example.com'):
        return self.client.post(
            '/api/auth/password-reset/',
            {'email': email},
            format='json',
        )

    def authenticate(self, username='alice', password='StrongPass123!'):
        response = self.client.post(
            '/api/auth/login/',
            {'username': username, 'password': password},
            format='json',
        )
        self.assertEqual(response.status_code, 200, response.content)
        token = response.data['access']
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {token}')
