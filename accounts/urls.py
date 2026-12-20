from django.contrib.auth import views as auth_views
from django.urls import path

from .password_reset_views import PasswordResetConfirmView, PasswordResetRequestView
from .views import (
    AppealView,
    ClientTelemetryReportView,
    EmailVerificationRecoveryView,
    LoginView,
    ProfileView,
    RegisterView,
    ResendEmailVerificationView,
    VerifyEmailView,
)

app_name = "accounts"

urlpatterns = [
    path("login/", LoginView.as_view(), name="login"),
    path("logout/", auth_views.LogoutView.as_view(), name="logout"),
    path("register/", RegisterView.as_view(), name="register"),
    path("password-reset/", PasswordResetRequestView.as_view(), name="password_reset_request"),
    path(
        "password-reset/confirm/<str:token>/",
        PasswordResetConfirmView.as_view(),
        name="password_reset_confirm",
    ),
    path(
        "recover-email-verification/",
        EmailVerificationRecoveryView.as_view(),
        name="email_verification_recovery",
    ),
    path("resend-email-verification/", ResendEmailVerificationView.as_view(), name="resend_email_verification"),
    path("verify-email/<str:token>/", VerifyEmailView.as_view(), name="verify_email"),
    path("profile/", ProfileView.as_view(), name="profile"),
    path("appeal/", AppealView.as_view(), name="appeal"),
    path("telemetry/client/", ClientTelemetryReportView.as_view(), name="client_telemetry_report"),
]
