from django.db import transaction as db_transaction
from django.db.models import Exists, OuterRef, Q
from django.shortcuts import get_object_or_404
from rest_framework import generics, permissions, status
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response

from ..audit import record_audit_event
from ..categories import set_category
from ..models import BankStatement, CategoryRule, Transaction
from ..query_params import query_bool, query_date, query_id, query_value
from ..serializers import (
    CategoryRuleSerializer,
    TransactionSerializer,
    TransactionUpdateSerializer,
)
from ..transfers import AlreadyMatched, connect, decide, recalculate_transfers
from ..usage import lock_user


class TransactionListView(generics.ListAPIView):

    permission_classes = [permissions.IsAuthenticated]
    serializer_class = TransactionSerializer

    def get_queryset(self):
        queryset = Transaction.objects.for_api().filter(statement__user=self.request.user)

        statement_id = query_id(self.request, 'statement_id')
        if statement_id is not None:
            queryset = queryset.filter(statement_id=statement_id)

        account_id = query_id(self.request, 'account_id')
        if account_id is not None:
            queryset = queryset.filter(statement__account_id=account_id)

        date_from = query_date(self.request, 'date_from')
        if date_from is not None:
            queryset = queryset.filter(date__gte=date_from)

        date_to = query_date(self.request, 'date_to')
        if date_to is not None:
            queryset = queryset.filter(date__lte=date_to)

        own_transfer = query_bool(self.request, 'own_transfer')
        if own_transfer is not None:
            queryset = queryset.filter(own_transfer=own_transfer)

        suggested = query_bool(self.request, 'transfer_suggested')
        if suggested is not None:
            has_suggestion = Exists(
                Transaction.suggested_matches.through.objects.filter(from_transaction=OuterRef('pk'))
            )
            queryset = queryset.filter(has_suggestion if suggested else ~has_suggestion)

        category = query_value(self.request, 'category')
        if category:
            queryset = queryset.filter(category__iexact=category)

        search = query_value(self.request, 'q')
        if search:
            queryset = queryset.filter(
                Q(description__icontains=search) |
                Q(payee_payer__icontains=search) |
                Q(category__icontains=search)
            )

        ordering = self.request.query_params.get('ordering', '-date')
        if ordering not in {'date', '-date', 'amount', '-amount'}:
            ordering = '-date'
        return queryset.order_by(ordering, '-id')


class TransactionDetailView(generics.RetrieveAPIView):

    permission_classes = [permissions.IsAuthenticated]
    serializer_class = TransactionSerializer

    def get_queryset(self):
        return Transaction.objects.for_api().filter(statement__user=self.request.user)

    def patch(self, request, *args, **kwargs):
        with db_transaction.atomic():
            lock_user(request.user)
            transaction = get_object_or_404(
                self.get_queryset(), pk=self.kwargs['pk']
            )
            serializer = TransactionUpdateSerializer(
                data=request.data, context={**self.get_serializer_context(), 'transaction': transaction}
            )
            serializer.is_valid(raise_exception=True)
            changes = serializer.validated_data
            if 'category' in changes:
                set_category(transaction, changes['category'], changes['apply_to_payee'])
            if {'own_transfer', 'matched_transaction_id'} & set(changes):
                try:
                    self._change_transfer(transaction, changes)
                except AlreadyMatched:
                    db_transaction.set_rollback(True)
                    return Response(
                        {
                            'error': 'The other transaction already belongs to a different transfer.',
                            'code': 'already_matched',
                        },
                        status=status.HTTP_409_CONFLICT,
                    )
                recalculate_transfers(request.user.pk)
            record_audit_event(
                'transaction.updated',
                request=request,
                actor=request.user,
                target_type='transaction',
                target_id=transaction.pk,
                details={
                    'fields': sorted(set(changes) - {'apply_to_payee'}),
                    'apply_to_payee': changes['apply_to_payee'],
                },
            )
        return Response(self.get_serializer(self.get_queryset().get(pk=transaction.pk)).data)


    def _change_transfer(self, transaction, changes):
        partner_id = changes.get('matched_transaction_id')
        if partner_id is None:
            decide(
                transaction,
                changes.get('own_transfer'),
                keep_match='matched_transaction_id' not in changes,
            )
            BankStatement.objects.filter(pk=transaction.statement_id).update()
            return

        partner = get_object_or_404(self.get_queryset(), pk=partner_id)
        same_account = (
            transaction.statement.account_id is not None
            and transaction.statement.account_id == partner.statement.account_id
        )
        if same_account or transaction.statement_id == partner.statement_id:
            problem = 'Both transactions belong to the same account.'
        elif transaction.amount * partner.amount >= 0:
            problem = 'One transaction must be outgoing and the other incoming.'
        else:
            connect(transaction, partner)
            BankStatement.objects.filter(
                pk__in=[transaction.statement_id, partner.statement_id]
            ).update()
            return
        raise ValidationError({'matched_transaction_id': [problem]})


class CategoryRuleListView(generics.ListAPIView):
    permission_classes = [permissions.IsAuthenticated]
    serializer_class = CategoryRuleSerializer

    def get_queryset(self):
        return CategoryRule.objects.filter(user=self.request.user).order_by('payee_key', 'id')


class CategoryRuleDetailView(generics.DestroyAPIView):
    """Deleting a rule leaves the categories it has already set."""

    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        return CategoryRule.objects.filter(user=self.request.user)

    def delete(self, request, *args, **kwargs):
        rule = self.get_object()
        record_audit_event(
            'category_rule.deleted',
            request=request,
            actor=request.user,
            target_type='category_rule',
            target_id=rule.pk,
        )
        rule.delete()
        return Response({'message': 'The rule has been deleted.'}, status=status.HTTP_200_OK)
