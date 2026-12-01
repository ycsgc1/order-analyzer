"""Keys for the Claude connector (MCP) and a log of every change made through it.
Neither is exported: keys are secrets, and the log belongs to this install."""
import hashlib
import secrets

from django.db import models
from django.utils import timezone


def digest(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


class AccessKey(models.Model):
    name = models.CharField(max_length=60)
    prefix = models.CharField(max_length=12)          # shown in the list so keys can be told apart
    key_hash = models.CharField(max_length=64, unique=True)
    created = models.DateTimeField(auto_now_add=True)
    last_used = models.DateTimeField(null=True, blank=True)
    revoked = models.BooleanField(default=False)

    class Meta:
        ordering = ["-created"]

    @classmethod
    def issue(cls, name: str) -> tuple["AccessKey", str]:
        raw = "oa_" + secrets.token_urlsafe(32)
        return cls.objects.create(name=name or "Claude", prefix=raw[:10], key_hash=digest(raw)), raw

    @classmethod
    def verify(cls, raw: str) -> "AccessKey | None":
        if not raw:
            return None
        key = cls.objects.filter(key_hash=digest(raw.strip()), revoked=False).first()
        if key and (not key.last_used or (timezone.now() - key.last_used).total_seconds() > 60):
            cls.objects.filter(pk=key.pk).update(last_used=timezone.now())
        return key


class Change(models.Model):
    """One edit made through the connector, with the values before and after."""
    at = models.DateTimeField(auto_now_add=True)
    tool = models.CharField(max_length=60)
    target = models.CharField(max_length=160, blank=True)
    summary = models.TextField()
    before = models.JSONField(null=True, blank=True)
    after = models.JSONField(null=True, blank=True)
    key = models.ForeignKey(AccessKey, null=True, blank=True, on_delete=models.SET_NULL)

    class Meta:
        ordering = ["-at", "-id"]
