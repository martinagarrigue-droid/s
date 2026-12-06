"""Tests del limitador de tasa en memoria (rate_limit.py)."""

from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException

import rate_limit


def _fake_request(ip="1.2.3.4", forwarded=None):
    request = MagicMock()
    request.client.host = ip
    request.headers = {"x-forwarded-for": forwarded} if forwarded else {}
    return request


@pytest.fixture(autouse=True)
def clean_buckets():
    rate_limit._hits.clear()
    yield
    rate_limit._hits.clear()


def test_allows_up_to_the_limit():
    request = _fake_request()
    for _ in range(5):
        rate_limit.check(request, "bucket-a", max_requests=5, window_seconds=60)


def test_rejects_once_limit_exceeded():
    request = _fake_request()
    for _ in range(3):
        rate_limit.check(request, "bucket-b", max_requests=3, window_seconds=60)

    with pytest.raises(HTTPException) as exc_info:
        rate_limit.check(request, "bucket-b", max_requests=3, window_seconds=60)
    assert exc_info.value.status_code == 429


def test_different_ips_have_independent_buckets():
    request_a = _fake_request(ip="1.1.1.1")
    request_b = _fake_request(ip="2.2.2.2")

    for _ in range(3):
        rate_limit.check(request_a, "bucket-c", max_requests=3, window_seconds=60)

    # La IP distinta no está afectada por el consumo de la primera.
    rate_limit.check(request_b, "bucket-c", max_requests=3, window_seconds=60)


def test_different_bucket_names_are_independent():
    request = _fake_request()
    for _ in range(3):
        rate_limit.check(request, "bucket-d1", max_requests=3, window_seconds=60)

    # Mismo cliente, otro endpoint -- no debería estar afectado.
    rate_limit.check(request, "bucket-d2", max_requests=3, window_seconds=60)


def test_uses_first_entry_of_x_forwarded_for():
    request_a = _fake_request(ip="9.9.9.9", forwarded="5.5.5.5, 10.0.0.1")
    request_b = _fake_request(ip="9.9.9.9", forwarded="5.5.5.5, 10.0.0.2")

    for _ in range(3):
        rate_limit.check(request_a, "bucket-e", max_requests=3, window_seconds=60)

    # Mismo primer salto de X-Forwarded-For -> mismo balde, aunque el salto
    # intermedio (proxy) difiera.
    with pytest.raises(HTTPException):
        rate_limit.check(request_b, "bucket-e", max_requests=3, window_seconds=60)


def test_old_hits_expire_out_of_the_window():
    request = _fake_request()
    for _ in range(3):
        rate_limit.check(request, "bucket-f", max_requests=3, window_seconds=0.01)

    import time

    time.sleep(0.02)
    # La ventana ya expiró -- debería volver a permitir.
    rate_limit.check(request, "bucket-f", max_requests=3, window_seconds=0.01)
