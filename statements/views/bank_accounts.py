from django.db import transaction
from django.shortcuts import get_object_or_404
from rest_framework import generics, permissions, status
from rest_framework.response import Response

from ..account_numbers import hash_iban
from ..audit import record_audit_event
from ..models import Account, BankStatement
from ..serializers import AccountSerializer
from ..transfers import recalculate_transfers
from ..usage import lock_user


def _save_account(request, serializer):
    """Create or change an account. Returns a 409 if the number is taken."""
    iban = serializer.validated_data.pop('iban', None)
    if iban:
        number_hash = hash_iban(request.user.pk, iban)
        same_number = Account.objects.filter(user=request.user, number_hash=number_hash)
        if serializer.instance is not None:
            same_number = same_number.exclude(pk=serializer.instance.pk)
        existing = same_number.first()
        if existing is not None:
            return Response(
                {
                    'error': 'You already have an account with this number.',
                    'code': 'duplicate_account',
                    'account_id': existing.pk,
                },
                status=status.HTTP_409_CONFLICT,
            )
        serializer.validated_data.update(number_hash=number_hash, last4=iban[-4:])

    created = serializer.instance is None
    account = serializer.save(user=request.user)
    if iban:
        recalculate_transfers(request.user.pk)
    record_audit_event(
        'account_record.created' if created else 'account_record.updated',
        request=request,
        actor=request.user,
        target_type='bank_account',
        target_id=account.pk,
    )
    return Response(
        serializer.data, status=status.HTTP_201_CREATED if created else status.HTTP_200_OK
    )


class AccountListView(generics.ListAPIView):
    permission_classes = [permissions.IsAuthenticated]
    serializer_class = AccountSerializer

    def get_queryset(self):
        return Account.objects.filter(user=self.request.user).order_by('id')

    def post(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        with transaction.atomic():
            lock_user(request.user)
            return _save_account(request, serializer)


class AccountDetailView(generics.RetrieveAPIView):
    permission_classes = [permissions.IsAuthenticated]
    serializer_class = AccountSerializer

    def get_queryset(self):
        return Account.objects.filter(user=self.request.user)

    def patch(self, request, *args, **kwargs):
        with transaction.atomic():
            lock_user(request.user)
            account = get_object_or_404(self.get_queryset(), pk=self.kwargs['pk'])
            serializer = self.get_serializer(account, data=request.data, partial=True)
            serializer.is_valid(raise_exception=True)
            return _save_account(request, serializer)

    def delete(self, request, *args, **kwargs):
        """Statements and transactions stay; they just lose the account."""
        with transaction.atomic():
            lock_user(request.user)
            account = get_object_or_404(self.get_queryset(), pk=self.kwargs['pk'])
            record_audit_event(
                'account_record.deleted',
                request=request,
                actor=request.user,
                target_type='bank_account',
                target_id=account.pk,
            )
            BankStatement.objects.filter(account=account).update(account=None)
            account.delete()
            recalculate_transfers(request.user.pk)
        return Response(
            {'message': 'The account has been deleted. Its statements were kept.'},
            status=status.HTTP_200_OK,
        )
