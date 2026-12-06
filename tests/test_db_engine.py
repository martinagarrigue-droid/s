"""Tests de db_engine.py contra una Postgres real (no mockeada).

Mismo criterio que el resto del proyecto (ej. pdf_engine se prueba con
WeasyPrint real, no con un mock): la garantía que importa acá -- atomicidad
real ante inserts/updates concurrentes -- no la puede dar un mock de
psycopg, solo una base de verdad puede confirmarla.

Requiere una Postgres accesible via TEST_DATABASE_URL (default: una
instancia local en localhost con una base `siderea_test`). La tabla
`orders` se trunca antes de cada test para que queden aislados entre sí.
"""

import os

import psycopg
import pytest

import db_engine as db

TEST_DATABASE_URL = os.environ.get(
    "TEST_DATABASE_URL", "postgresql://postgres:postgres@localhost/siderea_test"
)


@pytest.fixture(autouse=True)
def clean_db(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", TEST_DATABASE_URL)
    db.init_schema()
    with psycopg.connect(TEST_DATABASE_URL, autocommit=True) as conn:
        conn.execute("TRUNCATE TABLE orders")
    yield


# --- claim_payment: INSERT ... ON CONFLICT DO NOTHING -----------------------


def test_claim_payment_succeeds_once_second_call_fails():
    assert db.claim_payment("111") is True
    assert db.claim_payment("111") is False


def test_claim_payment_different_ids_are_independent():
    assert db.claim_payment("aaa") is True
    assert db.claim_payment("bbb") is True


# --- begin_processing: transición atómica pending -> processing ------------


def test_begin_processing_succeeds_once_second_call_fails():
    db.claim_payment("222")
    assert db.begin_processing("222") is True
    assert db.begin_processing("222") is False


def test_begin_processing_fails_without_prior_claim():
    assert db.begin_processing("no-claimeado") is False


def test_begin_processing_fails_if_already_done():
    db.claim_payment("333")
    db.begin_processing("333")
    db.mark_delivered("333", "x@x.com", "1990-01-01", "10:00", "CABA")

    assert db.begin_processing("333") is False


# --- mark_delivered: registra datos de nacimiento + estado final -----------


def test_mark_delivered_persists_birth_data_and_email():
    db.claim_payment("444")
    db.begin_processing("444")
    db.mark_delivered("444", "buyer@example.com", "1990-05-12", "14:30", "Buenos Aires")

    with psycopg.connect(TEST_DATABASE_URL, autocommit=True) as conn:
        row = conn.execute(
            "SELECT status, customer_email, birth_date, birth_time, birth_location, "
            "delivered_at IS NOT NULL FROM orders WHERE payment_id = %s",
            ("444",),
        ).fetchone()

    assert row == ("done", "buyer@example.com", "1990-05-12", "14:30", "Buenos Aires", True)


# --- mark_retry: vuelve a pending y deja constancia del error --------------


def test_mark_retry_resets_to_pending_and_records_error():
    db.claim_payment("555")
    db.begin_processing("555")
    db.mark_retry("555", "pdf_engine_weasyprint", "boom", customer_email="buyer@example.com")

    with psycopg.connect(TEST_DATABASE_URL, autocommit=True) as conn:
        row = conn.execute(
            "SELECT status, last_error_stage, last_error_detail, customer_email "
            "FROM orders WHERE payment_id = %s",
            ("555",),
        ).fetchone()

    assert row == ("pending", "pdf_engine_weasyprint", "boom", "buyer@example.com")
    # Tras un mark_retry, la fila vuelve a ser candidata a procesamiento.
    assert db.begin_processing("555") is True


def test_mark_retry_without_email_keeps_existing_email():
    db.claim_payment("666")
    db.begin_processing("666")
    db.mark_retry("666", "etapa_1", "error 1", customer_email="original@example.com")
    db.begin_processing("666")
    db.mark_retry("666", "etapa_2", "error 2")

    with psycopg.connect(TEST_DATABASE_URL, autocommit=True) as conn:
        row = conn.execute(
            "SELECT customer_email, last_error_stage FROM orders WHERE payment_id = %s",
            ("666",),
        ).fetchone()

    assert row == ("original@example.com", "etapa_2")


# --- recover_pending_payment_ids: recuperación de arranque ------------------


def test_recover_pending_payment_ids_is_empty_when_clean():
    assert db.recover_pending_payment_ids() == []


def test_recover_pending_payment_ids_resets_interrupted_processing_rows():
    db.claim_payment("777")
    db.begin_processing("777")  # simula un proceso anterior que murió a mitad de camino

    recovered = db.recover_pending_payment_ids()

    assert recovered == ["777"]
    # Quedó en 'pending' -- reclamable de nuevo tras la recuperación.
    assert db.begin_processing("777") is True


def test_recover_pending_payment_ids_ignores_done_rows():
    db.claim_payment("888")
    db.begin_processing("888")
    db.mark_delivered("888", "x@x.com", "1990-01-01", "10:00", "CABA")

    assert db.recover_pending_payment_ids() == []


def test_init_schema_is_idempotent():
    db.init_schema()
    db.init_schema()


# --- DATABASE_URL ausente: error claro, no un traceback de psycopg ---------


def test_claim_payment_without_database_url_raises_clear_error(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)

    with pytest.raises(db.DBEngineError, match="DATABASE_URL"):
        db.claim_payment("999")
