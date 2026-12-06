"""Tests del flujo de entrega end-to-end del webhook, contra Postgres real.

Cubre la garantía central pedida: un pago aprobado (payment_id reclamado en
`orders`) no se pierde si el proceso muere antes de terminar de procesarlo,
y dos intentos concurrentes sobre el mismo payment_id nunca hacen el
trabajo (y gastan créditos de Anthropic) dos veces. Antes esto se probaba
contra archivos .pending/.lock/.done; ahora contra las mismas filas de
`orders` que usa producción, vía una Postgres de test real -- no un mock,
por el mismo motivo que pdf_engine se prueba con WeasyPrint real: la
atomicidad de una transición de estado no la puede garantizar un doble de
prueba, solo la base de datos de verdad.
"""

import asyncio
import os
from unittest.mock import MagicMock, patch

import psycopg
import pytest
from fastapi.testclient import TestClient

import db_engine as db
import main
import rate_limit

TEST_DATABASE_URL = os.environ.get(
    "TEST_DATABASE_URL", "postgresql://postgres:postgres@localhost/siderea_test"
)


class FakeMPResponse(dict):
    def raise_for_status(self):
        pass


def _approved_payment(**metadata_overrides):
    metadata = {
        "date": "1990-05-12",
        "time": "14:30",
        "location": "Buenos Aires, Argentina",
        "email": "buyer@example.com",
    }
    metadata.update(metadata_overrides)
    return FakeMPResponse({"status": 200, "response": {"status": "approved", "metadata": metadata}})


def _order_row(payment_id):
    with psycopg.connect(TEST_DATABASE_URL, autocommit=True) as conn:
        return conn.execute(
            "SELECT status, last_error_stage FROM orders WHERE payment_id = %s",
            (payment_id,),
        ).fetchone()


@pytest.fixture(autouse=True)
def isolated_db(tmp_path, monkeypatch):
    """Cada test corre contra la tabla `orders` de una Postgres de test real,
    truncada antes de cada caso, y contra su propio REPORTS_DIR (que hoy
    solo guarda los PDF de la vista previa paga, no la cola del webhook)."""
    monkeypatch.setenv("DATABASE_URL", TEST_DATABASE_URL)
    db.init_schema()
    with psycopg.connect(TEST_DATABASE_URL, autocommit=True) as conn:
        conn.execute("TRUNCATE TABLE orders")

    reports_dir = tmp_path / "generated_reports"
    reports_dir.mkdir()
    monkeypatch.setattr(main, "REPORTS_DIR", reports_dir)
    monkeypatch.setattr(main, "_mp_sdk", None)

    # Los límites de tasa y el tope de alertas son estado global en memoria
    # (ver rate_limit.py y main._admin_alert_sent_at) -- sin resetearlos
    # entre tests, los que ya pegaron varios POST al mismo endpoint
    # empiezan a chocar con un 429/alerta-suprimida que no tiene nada que
    # ver con lo que ese test en particular está probando.
    rate_limit._hits.clear()
    monkeypatch.setattr(main, "_admin_alert_sent_at", [])
    yield reports_dir


@pytest.fixture()
def client():
    return TestClient(main.app)


def _mock_success_pipeline():
    """Parchea natal_engine/report_engine/pdf_engine para que
    _fulfill_payment corra de punta a punta sin red real."""
    return (
        patch("main.generate_natal_chart", lambda **kw: {"fake": "chart", "subject": {}}),
        patch("main.generate_report", lambda chart: {"full_text": "x"}),
        patch("main.generate_pdf", lambda chart, report, path: open(path, "wb").write(b"%PDF-1.4 x")),
    )


# --- _fulfill_payment: begin_processing evita procesamiento duplicado ------


def test_fulfill_payment_skips_silently_if_already_processing():
    db.claim_payment("333")
    db.begin_processing("333")  # ya "en curso" por otro worker
    sdk = MagicMock()
    main._mp_sdk = sdk

    main._fulfill_payment("333")

    sdk.payment.assert_not_called()
    assert _order_row("333") == ("processing", None)


def test_fulfill_payment_skips_silently_if_not_claimed():
    sdk = MagicMock()
    main._mp_sdk = sdk

    main._fulfill_payment("not-claimed")

    sdk.payment.assert_not_called()


def test_fulfill_payment_marks_done_after_success():
    db.claim_payment("444")
    sdk = MagicMock()
    sdk.payment.return_value.get.return_value = _approved_payment()
    main._mp_sdk = sdk

    p1, p2, p3 = _mock_success_pipeline()
    with p1, p2, p3, patch("main.send_report_email", lambda email, path: None):
        main._fulfill_payment("444")

    assert _order_row("444") == ("done", None)


def test_fulfill_payment_reverts_to_pending_on_failure_and_alerts_admin():
    db.claim_payment("555")
    sdk = MagicMock()
    sdk.payment.return_value.get.return_value = _approved_payment()
    main._mp_sdk = sdk

    with patch("main.generate_natal_chart", side_effect=RuntimeError("boom")), \
         patch("main._alert_admin") as fake_alert:
        main._fulfill_payment("555")

    fake_alert.assert_called_once()
    assert _order_row("555") == ("pending", "natal_engine")
    # Vuelve a ser candidato a un reintento futuro.
    assert db.begin_processing("555") is True


def test_fulfill_payment_leaves_pending_without_alert_if_not_approved():
    db.claim_payment("666")
    sdk = MagicMock()
    sdk.payment.return_value.get.return_value = FakeMPResponse(
        {"status": 200, "response": {"status": "pending", "metadata": {}}}
    )
    main._mp_sdk = sdk

    with patch("main._alert_admin") as fake_alert:
        main._fulfill_payment("666")

    fake_alert.assert_not_called()
    assert _order_row("666") == ("pending", "pago_no_aprobado")


# --- POST /api/webhook: registro pre-response + no reclama dos veces ------


def test_webhook_full_success_flow_marks_order_done(client):
    sdk = MagicMock()
    sdk.payment.return_value.get.return_value = _approved_payment()
    main._mp_sdk = sdk

    p1, p2, p3 = _mock_success_pipeline()
    with p1, p2, p3, patch("main.send_report_email", lambda email, path: None):
        response = client.post("/api/webhook", json={"type": "payment", "data": {"id": "777"}})

    assert response.status_code == 200
    assert _order_row("777") == ("done", None)


def test_webhook_duplicate_notification_does_not_reprocess(client):
    sdk = MagicMock()
    sdk.payment.return_value.get.return_value = _approved_payment()
    main._mp_sdk = sdk

    sent = []
    p1, p2, p3 = _mock_success_pipeline()
    with p1, p2, p3, patch("main.send_report_email", lambda email, path: sent.append(email)):
        client.post("/api/webhook", json={"type": "payment", "data": {"id": "888"}})
        client.post("/api/webhook", json={"type": "payment", "data": {"id": "888"}})

    assert len(sent) == 1


def test_webhook_rejects_non_numeric_payment_id(client):
    response = client.post(
        "/api/webhook", json={"type": "payment", "data": {"id": "../../etc/passwd"}}
    )

    assert response.status_code == 200
    assert response.json()["status"] == "ignored"
    with psycopg.connect(TEST_DATABASE_URL, autocommit=True) as conn:
        count = conn.execute("SELECT count(*) FROM orders").fetchone()[0]
    assert count == 0


def test_webhook_returns_503_if_database_unreachable(client, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://postgres:postgres@localhost:1/no_existe")

    response = client.post("/api/webhook", json={"type": "payment", "data": {"id": "999"}})

    assert response.status_code == 503


# --- Recuperación de arranque: reencola processing/pending interrumpidos --


def test_lifespan_recovers_interrupted_payment_on_startup():
    # Simula un pago reclamado y en curso cuando el proceso anterior murió.
    db.claim_payment("321")
    db.begin_processing("321")

    sdk = MagicMock()
    sdk.payment.return_value.get.return_value = _approved_payment()
    main._mp_sdk = sdk

    sent = []
    p1, p2, p3 = _mock_success_pipeline()

    async def run_lifespan_and_wait():
        # Se maneja el lifespan directamente (en vez de vía TestClient) y se
        # espera explícitamente app.state.recovery_tasks -- TestClient no
        # garantiza esperar tareas de asyncio.create_task sin awaitear antes
        # de que su __exit__ retorne, así que probarlo a través de él sería
        # una prueba potencialmente inestable (a veces pasa, a veces no,
        # según el scheduling del event loop).
        async with main.lifespan(main.app):
            await asyncio.gather(*getattr(main.app.state, "recovery_tasks", []))

    with p1, p2, p3, patch("main.send_report_email", lambda email, path: sent.append(email)):
        asyncio.run(run_lifespan_and_wait())

    assert sent == ["buyer@example.com"]
    assert _order_row("321") == ("done", None)


# --- /api/generate-report: gateado por TEST_PDF_TOKEN ----------------------


def test_generate_report_rejects_without_token(client, monkeypatch):
    monkeypatch.setenv("TEST_PDF_TOKEN", "el-secreto-real")

    response = client.post(
        "/api/generate-report",
        json={
            "date": "1990-05-12", "time": "14:30",
            "location": "Buenos Aires, Argentina", "email": "x@x.com",
        },
    )

    assert response.status_code == 403


def test_generate_report_rejects_wrong_token(client, monkeypatch):
    monkeypatch.setenv("TEST_PDF_TOKEN", "el-secreto-real")

    response = client.post(
        "/api/generate-report",
        headers={"X-Test-Token": "adivinando"},
        json={
            "date": "1990-05-12", "time": "14:30",
            "location": "Buenos Aires, Argentina", "email": "x@x.com",
        },
    )

    assert response.status_code == 403


def test_generate_report_rejects_everyone_if_token_not_configured(client, monkeypatch):
    monkeypatch.delenv("TEST_PDF_TOKEN", raising=False)

    response = client.post(
        "/api/generate-report",
        headers={"X-Test-Token": "cualquier-cosa"},
        json={
            "date": "1990-05-12", "time": "14:30",
            "location": "Buenos Aires, Argentina", "email": "x@x.com",
        },
    )

    assert response.status_code == 403


def test_generate_report_accepts_correct_token(client, monkeypatch):
    monkeypatch.setenv("TEST_PDF_TOKEN", "el-secreto-real")

    p1, p2, p3 = _mock_success_pipeline()
    with p1, p2, p3:
        response = client.post(
            "/api/generate-report",
            headers={"X-Test-Token": "el-secreto-real"},
            json={
                "date": "1990-05-12", "time": "14:30",
                "location": "Buenos Aires, Argentina", "email": "x@x.com",
            },
        )

    assert response.status_code == 200
    assert "pdf_url" in response.json()


# --- Tope global de mails de alerta al admin --------------------------------


def test_admin_alert_is_capped_and_then_suppressed(monkeypatch):
    sent = []
    monkeypatch.setattr(main, "send_admin_alert_email", lambda **kw: sent.append(kw))

    for i in range(main._ADMIN_ALERT_MAX_PER_WINDOW + 3):
        main._alert_admin(f"payment-{i}", "cliente@example.com", "etapa_x", RuntimeError("boom"))

    assert len(sent) == main._ADMIN_ALERT_MAX_PER_WINDOW


def test_lifespan_tolerates_missing_database_url(monkeypatch):
    """Sin DATABASE_URL (dev local sin Postgres configurada), el resto de
    la app tiene que poder arrancar igual -- el error queda acotado a los
    endpoints que de verdad necesitan la base."""
    monkeypatch.delenv("DATABASE_URL", raising=False)

    async def run_lifespan():
        async with main.lifespan(main.app):
            pass

    asyncio.run(run_lifespan())  # no debe lanzar
