from django.db import transaction
from django.shortcuts import get_object_or_404
from rest_framework import generics, permissions, status
from rest_framework.response import Response

from ..audit import record_audit_event
from ..categories import normalize_name
from ..models import OwnName
from ..serializers import OwnNameSerializer
from ..transfers import recalculate_transfers
from ..usage import lock_user


class OwnNameListView(generics.ListAPIView):
    """Names under which the user appears as payee of own transfers."""

    permission_classes = [permissions.IsAuthenticated]
    serializer_class = OwnNameSerializer

    def get_queryset(self):
        return OwnName.objects.filter(user=self.request.user).order_by('name_key', 'id')

    def post(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        key = normalize_name(serializer.validated_data['name'])
        with transaction.atomic():
            lock_user(request.user)
            existing = OwnName.objects.filter(user=request.user, name_key=key).first()
            if existing is not None:
                return Response(
                    {
                        'error': 'This name is already confirmed.',
                        'code': 'duplicate_name',
                        'own_name_id': existing.pk,
                    },
                    status=status.HTTP_409_CONFLICT,
                )
            own_name = serializer.save(user=request.user, name_key=key)
            recalculate_transfers(request.user.pk)
            record_audit_event(
                'own_name.created',
                request=request,
                actor=request.user,
                target_type='own_name',
                target_id=own_name.pk,
            )
        return Response(serializer.data, status=status.HTTP_201_CREATED)


class OwnNameDetailView(generics.DestroyAPIView):
    permission_classes = [permissions.IsAuthenticated]

    def delete(self, request, *args, **kwargs):
        with transaction.atomic():
            lock_user(request.user)
            own_name = get_object_or_404(OwnName.objects.filter(user=request.user), pk=self.kwargs['pk'])
            record_audit_event(
                'own_name.deleted',
                request=request,
                actor=request.user,
                target_type='own_name',
                target_id=own_name.pk,
            )
            own_name.delete()
            recalculate_transfers(request.user.pk)
        return Response({'message': 'The name has been deleted.'}, status=status.HTTP_200_OK)
