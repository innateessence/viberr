from django.urls import path

from . import browser_login, connection_views, views
from runner_control import deletion_views

urlpatterns = [
    path(
        "credentials/<int:credential_id>/login/<str:action>/",
        browser_login.credential_login,
        name="credential_login",
    ),
    path(
        "credentials/<int:credential_id>/check/",
        connection_views.credential_check,
        name="credential_check",
    ),
    path(
        "credentials/<int:credential_id>/preflight/allow/",
        connection_views.credential_preflight,
        {"action": connection_views.ALLOW},
        name="credential_allow_preflight",
    ),
    path(
        "credentials/<int:credential_id>/preflight/remove/",
        connection_views.credential_preflight,
        {"action": connection_views.REMOVE},
        name="credential_remove_preflight",
    ),
    path(
        "credentials/<int:credential_id>/delete/",
        deletion_views.credential,
        name="credential_delete",
    ),
    path(
        "credentials/<int:credential_id>/edit/",
        views.credential_edit,
        name="credential_edit",
    ),
    path(
        "credentials/<int:credential_id>/budget/",
        views.credential_budget,
        name="credential_budget",
    ),
    path(
        "credentials/<int:credential_id>/revoke/",
        views.credential_revoke,
        name="credential_revoke",
    ),
    path("settings/", views.api_settings, name="api_settings"),
    path("credentials/", views.credential_list, name="credential_list"),
]
