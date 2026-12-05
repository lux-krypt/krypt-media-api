"""Pytest fixtures for KRYPT MEDIA DOWNLOADER.

The backend refuses to start without KRYPT_API_KEY (fail-closed),
so every test process needs one — set here, BEFORE any krypt.*
module is imported (pytest loads conftest.py before the test
modules). The value is an obviously fake test key (48 chars, so
it passes the 32-character minimum) — never a production secret.
Production keys must be generated with:
    python -c "import secrets; print(secrets.token_urlsafe(32))"
and must never be copied from here.
"""

import os

TEST_API_KEY = "test-only-api-key-0123456789abcdef0123456789abcd"
WRONG_KEY = "wrong-key-0123456789abcdef0123456789abcdef"

os.environ.setdefault("KRYPT_API_KEY", TEST_API_KEY)

AUTH_HEADERS = {"X-KRYPT-Api-Key": TEST_API_KEY}
WRONG_KEY_HEADERS = {"X-KRYPT-Api-Key": WRONG_KEY}
