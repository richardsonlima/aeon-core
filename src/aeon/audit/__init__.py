"""Append-only, hash-chained audit log written off the decision path."""

from aeon.audit.backends import Backend, JsonlBackend, MemoryBackend, SqliteBackend, open_backend
from aeon.audit.chain import (
    GENESIS,
    VerifyReport,
    key_id,
    make_anchor,
    record_hash,
    record_mac,
    seal,
    verify_records,
)
from aeon.audit.delegation import trace
from aeon.audit.log import AuditLog, AuditStats, anchor, load_key, read, verify, write_key
from aeon.audit.shadow import NoiseRule, load_noise, render_shadow_markdown, shadow_report

__all__ = [
    "GENESIS",
    "AuditLog",
    "AuditStats",
    "Backend",
    "JsonlBackend",
    "MemoryBackend",
    "NoiseRule",
    "SqliteBackend",
    "VerifyReport",
    "anchor",
    "key_id",
    "load_key",
    "load_noise",
    "make_anchor",
    "open_backend",
    "read",
    "record_hash",
    "record_mac",
    "render_shadow_markdown",
    "seal",
    "shadow_report",
    "trace",
    "verify",
    "verify_records",
    "write_key",
]
