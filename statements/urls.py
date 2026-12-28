from django.urls import path

from .views.accounts import (
    AccountDeleteView,
    DataExportView,
    LoginView,
    LogoutView,
    PasswordResetConfirmView,
    PasswordResetRequestView,
    PasswordRevokingTokenRefreshView,
    RegisterView,
    RegistrationConfirmationRequestView,
    RegistrationConfirmView,
    SessionDetailView,
    SessionListView,
)
from .views.bank_accounts import AccountDetailView, AccountListView
from .views.own_names import OwnNameDetailView, OwnNameListView
from .views.statements import (
    AnalyticsView,
    StatementBulkDeleteView,
    StatementDetailView,
    StatementFileDownloadView,
    StatementListView,
    StatementProcessingStatusView,
    StatementRetryView,
    StatementUploadView,
    UsageView,
)
from .views.transactions import (
    CategoryRuleDetailView,
    CategoryRuleListView,
    TransactionDetailView,
    TransactionListView,
)
from .views.two_factor import (
    TwoFactorDisableView,
    TwoFactorEnableView,
    TwoFactorLoginView,
    TwoFactorRecoveryCodesView,
    TwoFactorSetupView,
    TwoFactorStatusView,
)

urlpatterns = [
    # Auth
    path('auth/register/', RegisterView.as_view(), name='auth_register'),
    path('auth/register/confirm/', RegistrationConfirmView.as_view(), name='auth_register_confirm'),
    path(
        'auth/register/resend-confirmation/',
        RegistrationConfirmationRequestView.as_view(),
        name='auth_register_resend_confirmation',
    ),
    path('auth/login/', LoginView.as_view(), name='token_obtain_pair'),
    path('auth/logout/', LogoutView.as_view(), name='auth_logout'),
    path('auth/login/2fa/', TwoFactorLoginView.as_view(), name='token_obtain_pair_2fa'),
    path('auth/2fa/', TwoFactorStatusView.as_view(), name='two_factor_status'),
    path('auth/2fa/setup/', TwoFactorSetupView.as_view(), name='two_factor_setup'),
    path('auth/2fa/enable/', TwoFactorEnableView.as_view(), name='two_factor_enable'),
    path('auth/2fa/disable/', TwoFactorDisableView.as_view(), name='two_factor_disable'),
    path('auth/2fa/recovery-codes/', TwoFactorRecoveryCodesView.as_view(), name='two_factor_recovery_codes'),
    path('auth/password-reset/', PasswordResetRequestView.as_view(), name='password_reset_request'),
    path('auth/password-reset/confirm/', PasswordResetConfirmView.as_view(), name='password_reset_confirm'),
    path('auth/refresh/', PasswordRevokingTokenRefreshView.as_view(), name='token_refresh'),
    path('auth/sessions/', SessionListView.as_view(), name='session_list'),
    path('auth/sessions/<int:pk>/', SessionDetailView.as_view(), name='session_detail'),
    path('auth/account/', AccountDeleteView.as_view(), name='account_delete'),
    path('auth/export/', DataExportView.as_view(), name='data_export'),

    # Statements
    path('statements/', StatementListView.as_view(), name='statement_list'),
    path('statements/upload/', StatementUploadView.as_view(), name='statement_upload'),
    path(
        'statements/<int:pk>/status/',
        StatementProcessingStatusView.as_view(),
        name='statement_processing_status',
    ),
    path('statements/<int:pk>/retry/', StatementRetryView.as_view(), name='statement_retry'),
    path('statements/analytics/', AnalyticsView.as_view(), name='statement_analytics'),
    path('statements/delete-all/', StatementBulkDeleteView.as_view(), name='statement_bulk_delete'),
    path('statements/<int:pk>/', StatementDetailView.as_view(), name='statement_detail'),
    path('statements/<int:pk>/file/', StatementFileDownloadView.as_view(), name='statement_file_download'),

    path('usage/', UsageView.as_view(), name='usage'),

    # Bank accounts
    path('accounts/', AccountListView.as_view(), name='bank_account_list'),
    path('accounts/<int:pk>/', AccountDetailView.as_view(), name='bank_account_detail'),

    # Transactions
    path('transactions/', TransactionListView.as_view(), name='transaction_list'),
    path('transactions/<int:pk>/', TransactionDetailView.as_view(), name='transaction_detail'),
    path('own-names/', OwnNameListView.as_view(), name='own_name_list'),
    path('own-names/<int:pk>/', OwnNameDetailView.as_view(), name='own_name_detail'),
    path('category-rules/', CategoryRuleListView.as_view(), name='category_rule_list'),
    path('category-rules/<int:pk>/', CategoryRuleDetailView.as_view(), name='category_rule_detail'),
]
