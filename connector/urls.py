from django.urls import path

from . import views

urlpatterns = [
    path("mcp", views.mcp, name="mcp"),
    path("claude/", views.claude_page, name="claude"),
    path("claude/keys", views.key_new, name="key_new"),
    path("claude/keys/<int:pk>/revoke", views.key_revoke, name="key_revoke"),
]
