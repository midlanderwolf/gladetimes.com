from django.contrib.auth import views as auth_views
from django.urls import path

from . import views

urlpatterns = [
    path("login/", views.LoginView.as_view(), name="login"),
    path("logout/", auth_views.LogoutView.as_view(), name="logout"),
    path(
        "password_change/",
        auth_views.PasswordChangeView.as_view(),
        name="password_change",
    ),
    path(
        "password_change/done/",
        auth_views.PasswordChangeDoneView.as_view(),
        name="password_change_done",
    ),
    path("password_reset/", views.PasswordResetView.as_view(), name="password_reset"),
    path(
        "password_reset/done/",
        auth_views.PasswordResetDoneView.as_view(),
        name="password_reset_done",
    ),
    path(
        "reset/<uidb64>/<token>/",
        auth_views.PasswordResetConfirmView.as_view(),
        name="password_reset_confirm",
    ),
    path(
        "reset/done/",
        auth_views.PasswordResetCompleteView.as_view(),
        name="password_reset_complete",
    ),
    path("register/", views.register, name="register"),
    path(
        "register/confirm/<uidb64>/<token>/",
        views.RegisterConfirmView.as_view(),
        name="register_confirm",
    ),
    path("users/<int:pk>/", views.user_detail, name="user_detail"),
    path("discord/login/", views.discord_login, name="discord_login"),
    path("discord/callback/", views.discord_callback, name="discord_callback"),
    path(
        "discord/setup-username/",
        views.discord_setup_username,
        name="discord_setup_username",
    ),
    path(
        "discord/not-approved/",
        views.discord_not_approved,
        name="discord_not_approved",
    ),
]
