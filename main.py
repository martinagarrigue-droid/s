import asyncio
import logging
import os
import re
import tempfile
import threading
import time
import uuid
from contextlib import asynccontextmanager
from datetime import date as date_type, time as time_type
from pathlib import Path

import mercadopago
import requests
from fastapi import BackgroundTasks, Depends, FastAPI, Header, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, EmailStr, field_validator

import db_engine
import rate_limit
from db_engine import DBEngineError
from email_engine import EmailEngineError, send_admin_alert_email, send_report_email
from natal_engine import (
    EphemerisCalculationError,
    GeocodingTimeoutError,
    InvalidDateTimeError,
    InvalidHouseSystemError,
    LocationNotFoundError,
    MissingBirthTimeError,
    generate_natal_chart,
)
from pdf_engine import PDFExportError, generate_pdf
from report_engine import (
    LLMGenerationError,
    LLMRefusalError,
    MissingAPIKeyError,
    generate_report,
)
from teaser_copy import build_teaser

logger = logging.getLogger("siderea.webhook")

# REPORTS_DIR hoy solo sirve para los PDF de /api/generate-report (vista
# completa pre-pago, servidos despues por /api/download/{report_id}) -- un
# uso de corta vida, no critico, que puede vivir en disco efimero sin
# problema (si se pierde un PDF de preview por un restart, el usuario lo
# vuelve a pedir). La cola transaccional del webhook de pago YA NO vive
# aca: ver db_engine.py. Esa migracion fue el fix real a un problema
# documentado en versiones anteriores de este archivo -- el disco efimero
# de un servicio web de Render (se borra en cada redeploy y en cada ciclo
# de "spin down" del plan Free) podia perder pagos aprobados a mitad de
# procesamiento, sin dejar rastro. Postgres (vease db_engine.py) vive en un
# servicio separado con su propio disco persistente, ajeno a ese ciclo.
REPORTS_DIR = Path(os.environ.get("REPORTS_DIR", str(Path(__file__).resolve().parent / "generated_reports")))
REPORTS_DIR.mkdir(exist_ok=True, parents=True)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Al arrancar: asegura el schema de la base y reencola pagos interrumpidos.

    init_schema() se envuelve en try/except a proposito: sin DATABASE_URL
    configurada (desarrollo local, o un smoke test del endpoint gratuito de
    preview que no toca pagos) el resto de la app tiene que poder levantar
    igual -- el error queda acotado a los endpoints que de verdad necesitan
    la base (el webhook y su recuperacion de arranque), no tira abajo todo
    el proceso. Mismo criterio que _get_mp_sdk() con MERCADOPAGO_ACCESS_TOKEN.
    """
    try:
        db_engine.init_schema()
        payment_ids = db_engine.recover_pending_payment_ids()
    except DBEngineError as exc:
        logger.error(
            "No se pudo inicializar/consultar la base de pedidos al arrancar "
            "(%s). El webhook de pagos no va a funcionar hasta que "
            "DATABASE_URL este configurada y accesible. El resto de la app "
            "sigue funcionando.", exc,
        )
        payment_ids = []

    if payment_ids:
        logger.warning(
            "Recuperación de arranque: %d pago(s) quedaron interrumpidos. Reencolando: %s",
            len(payment_ids), payment_ids,
        )
        # Referencia obligatoria: un asyncio.Task sin nada que lo referencie
        # puede ser recolectado por el garbage collector a mitad de camino
        # ("Task was destroyed but it is pending"). app.state vive mientras
        # vive la app, así que ancla las tareas hasta que terminen solas.
        app.state.recovery_tasks = [
            asyncio.create_task(run_in_threadpool(_fulfill_payment, payment_id))
            for payment_id in payment_ids
        ]
    yield


# docs_url/redoc_url/openapi_url en None: esta API no tiene consumidores
# externos que necesiten Swagger/Redoc -- dejarlos prendidos solo expone
# gratis la forma completa de la API (rutas, esquemas) a cualquiera que
# los pida, sin ningún beneficio para este producto.
app = FastAPI(title="Sidérea", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

app.mount("/static", StaticFiles(directory="static"), name="static")
templates = Jinja2Templates(directory="templates")

_REPORT_ID_RE = re.compile(r"^[0-9a-f]{32}$")

# Límites de tasa por IP para endpoints sin autenticación que cuestan
# compute o dinero real (geocoding, Anthropic, Mercado Pago). Defensa best
# effort -- ver rate_limit.py para las limitaciones. Generosos a propósito
# en /api/webhook: ahí "el cliente" suele ser la infraestructura de
# Mercado Pago, no el comprador final, y un límite demasiado ajustado
# podría rechazar notificaciones legítimas.


def _rate_limit_calculate(request: Request) -> None:
    rate_limit.check(request, "calculate", max_requests=20, window_seconds=60)


def _rate_limit_generate_report(request: Request) -> None:
    rate_limit.check(request, "generate_report", max_requests=5, window_seconds=60)


def _rate_limit_create_preference(request: Request) -> None:
    rate_limit.check(request, "create_preference", max_requests=10, window_seconds=60)


def _rate_limit_webhook(request: Request) -> None:
    rate_limit.check(request, "webhook", max_requests=120, window_seconds=60)


_FIELD_LABELS = {
    "date": "la fecha de nacimiento",
    "time": "la hora exacta",
    "location": "el lugar de nacimiento",
    "email": "el email",
}

# Precio de referencia del informe completo. Vive acá (no hardcodeado en el
# payload de Mercado Pago) para que el día que haya un solo lugar que
# cambiar sea este. Valor de prueba -- ajustar antes de lanzar.
FULL_REPORT_PRICE_ARS = 1000.00
FULL_REPORT_TITLE = "Sidérea - Lectura Óptica Integral"

_mp_sdk: mercadopago.SDK | None = None


def _get_mp_sdk() -> mercadopago.SDK:
    """Construye el SDK de Mercado Pago de forma perezosa.

    Perezosa a propósito: si se instanciara a nivel de módulo, un servidor
    sin MERCADOPAGO_ACCESS_TOKEN configurada (dev local, tests) no podría ni
    arrancar. Así, el resto de la app funciona igual y el error queda
    acotado a este endpoint.
    """
    global _mp_sdk
    if _mp_sdk is None:
        access_token = os.environ.get("MERCADOPAGO_ACCESS_TOKEN")
        if not access_token:
            raise HTTPException(
                status_code=500,
                detail="La pasarela de pago no está configurada (falta MERCADOPAGO_ACCESS_TOKEN).",
            )
        _mp_sdk = mercadopago.SDK(access_token)
    return _mp_sdk


class ChartRequest(BaseModel):
    date: date_type
    time: time_type
    location: str
    email: EmailStr

    @field_validator("location")
    @classmethod
    def location_not_blank(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("El lugar de nacimiento no puede estar vacío.")
        return value


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    messages = []
    for error in exc.errors():
        field = error["loc"][-1] if error["loc"] else None
        label = _FIELD_LABELS.get(field, str(field))
        messages.append(f"Revisá {label}: el formato no es válido.")
    detail = " ".join(messages) if messages else "Los datos enviados no son válidos."
    return JSONResponse(status_code=422, content={"detail": detail})


def _raise_for_natal_error(exc: Exception) -> None:
    """Mapea las excepciones de natal_engine a una respuesta HTTP clara."""
    if isinstance(
        exc,
        (
            LocationNotFoundError,
            MissingBirthTimeError,
            InvalidHouseSystemError,
            InvalidDateTimeError,
        ),
    ):
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if isinstance(exc, (GeocodingTimeoutError, EphemerisCalculationError)):
        raise HTTPException(
            status_code=502, detail=f"No pudimos calcular tu carta: {exc}"
        ) from exc
    raise HTTPException(
        status_code=500, detail="Ocurrió un error inesperado procesando tu carta."
    ) from exc


@app.get("/")
async def read_index(request: Request):
    return templates.TemplateResponse(request, "index.html")


@app.post("/api/calculate", dependencies=[Depends(_rate_limit_calculate)])
async def calculate(payload: ChartRequest):
    """Vista previa gratuita: solo natal_engine (rápido, sin costo de LLM).

    Devuelve un "extracto óptico" — Sol, Ascendente y una frase fija de
    arquitectura de aura — como destello de valor antes de ofrecer el
    informe completo pago. No llama a report_engine ni a pdf_engine.
    """
    date_str = payload.date.isoformat()
    time_str = payload.time.strftime("%H:%M")

    try:
        chart = await run_in_threadpool(
            generate_natal_chart,
            name="Consultante",
            date_str=date_str,
            time_str=time_str,
            place_text=payload.location,
        )
    except Exception as exc:
        _raise_for_natal_error(exc)

    return {
        "subject": chart["subject"],
        "teaser": build_teaser(chart),
        "full_report_price_ars": FULL_REPORT_PRICE_ARS,
    }


def _require_test_token(x_test_token: str | None = Header(default=None)) -> None:
    """Gatea /api/generate-report con un secreto compartido.

    Este endpoint hace un trabajo con costo real (Anthropic + WeasyPrint)
    y el frontend público NUNCA lo llama -- el flujo de compra real pasa
    por /api/create-preference y la entrega la hace _fulfill_payment
    directamente, sin pasar por esta ruta HTTP. Sin este gate, cualquiera
    en internet podía generar informes completos gratis, indefinidamente,
    con solo mandar un POST -- el agujero de costo más grave encontrado en
    esta revisión. Se deja vivo (en vez de borrarlo) solo para poder
    probarlo a mano con TEST_PDF_TOKEN, la variable que ya está configurada
    en Render sin usarse en ningún lado del código hasta ahora.

    Cierra en falso a propósito: sin TEST_PDF_TOKEN configurada en el
    entorno, el endpoint queda inutilizable para TODOS (403), no abierto.
    """
    expected = os.environ.get("TEST_PDF_TOKEN")
    if not expected or not x_test_token or x_test_token != expected:
        raise HTTPException(status_code=403, detail="No autorizado.")


@app.post(
    "/api/generate-report",
    dependencies=[Depends(_rate_limit_generate_report), Depends(_require_test_token)],
)
async def generate_report_endpoint(payload: ChartRequest):
    """Informe completo (LLM + PDF) -- uso interno/de prueba solamente.

    Requiere el header `X-Test-Token` con el valor de TEST_PDF_TOKEN (ver
    _require_test_token). El flujo de compra real no pasa por acá: después
    de pagar, /api/webhook dispara _fulfill_payment directamente, que
    llama a natal_engine/report_engine/pdf_engine sin pasar por esta ruta
    HTTP ni por su límite de tasa.
    """
    date_str = payload.date.isoformat()
    time_str = payload.time.strftime("%H:%M")

    try:
        chart = await run_in_threadpool(
            generate_natal_chart,
            name="Consultante",
            date_str=date_str,
            time_str=time_str,
            place_text=payload.location,
        )
        report = await run_in_threadpool(generate_report, chart)

        report_id = uuid.uuid4().hex
        pdf_path = REPORTS_DIR / f"{report_id}.pdf"
        await run_in_threadpool(generate_pdf, chart, report, str(pdf_path))
    except (
        LocationNotFoundError,
        MissingBirthTimeError,
        InvalidHouseSystemError,
        InvalidDateTimeError,
    ) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except (GeocodingTimeoutError, EphemerisCalculationError) as exc:
        raise HTTPException(
            status_code=502, detail=f"No pudimos calcular tu carta: {exc}"
        ) from exc
    except MissingAPIKeyError as exc:
        raise HTTPException(
            status_code=500,
            detail="El servidor no tiene configurada la generación de informes.",
        ) from exc
    except (LLMGenerationError, LLMRefusalError) as exc:
        raise HTTPException(
            status_code=502, detail=f"No pudimos generar tu informe: {exc}"
        ) from exc
    except PDFExportError as exc:
        raise HTTPException(
            status_code=500, detail=f"No pudimos generar el PDF: {exc}"
        ) from exc
    except Exception as exc:
        raise HTTPException(
            status_code=500, detail="Ocurrió un error inesperado procesando tu carta."
        ) from exc

    return {
        "subject": chart["subject"],
        "report_text": report["full_text"],
        "pdf_url": f"/api/download/{report_id}",
    }


@app.get("/api/download/{report_id}")
async def download_report(report_id: str):
    if not _REPORT_ID_RE.match(report_id):
        raise HTTPException(status_code=404, detail="Informe no encontrado.")
    pdf_path = REPORTS_DIR / f"{report_id}.pdf"
    if not pdf_path.is_file():
        raise HTTPException(status_code=404, detail="Informe no encontrado.")
    return FileResponse(
        pdf_path, media_type="application/pdf", filename="carta-natal-siderea.pdf"
    )


@app.get("/success")
async def payment_success(request: Request):
    """Página de confirmación post-pago -- pura UX, sin lógica.

    La entrega ya no depende de que el usuario vuelva a este navegador ni
    de que espere a que termine de cargar: /api/webhook confirma el pago y
    dispara la generación + el envío del informe por mail de forma
    asincrónica y server-to-server, sin importar qué haga esta pestaña.
    """
    return templates.TemplateResponse(request, "success.html")


_ADMIN_ALERT_MAX_PER_WINDOW = 5
_ADMIN_ALERT_WINDOW_SECONDS = 600.0
_admin_alert_lock = threading.Lock()
_admin_alert_sent_at: list[float] = []


def _alert_admin(payment_id: str, customer_email: str | None, stage: str, error: BaseException) -> None:
    """Best-effort: avisa a SMTP_EMAIL que un pago aprobado no se entregó.

    Nunca deja que un fallo acá se propague -- si ni la alerta se puede
    mandar (ej. las mismas credenciales SMTP están rotas), el único
    recurso que queda es el log, así que como mínimo lo dejamos en CRITICAL
    para que sea imposible de no notar en los logs del servidor.

    Tope global de hasta _ADMIN_ALERT_MAX_PER_WINDOW mails cada
    _ADMIN_ALERT_WINDOW_SECONDS, sin importar la causa: /api/webhook acepta
    cualquier payment_id numérico sin verificar firma todavía (ver nota en
    mercadopago_webhook), así que alguien mandando basura ahí puede generar
    un fallo de verificación por cada POST. Sin este tope, cada uno de esos
    dispara un mail -- en volumen, eso puede hacer que Gmail LIMITE O
    SUSPENDA la cuenta SMTP por comportamiento de espécimen de spam,
    rompiendo también la entrega real a clientes. El tope no tapa el
    problema (cada fallo real sigue quedando en la base vía mark_retry,
    consultable), solo evita que el canal de aviso se convierta en el
    vector de abuso.
    """
    with _admin_alert_lock:
        now = time.monotonic()
        cutoff = now - _ADMIN_ALERT_WINDOW_SECONDS
        while _admin_alert_sent_at and _admin_alert_sent_at[0] < cutoff:
            _admin_alert_sent_at.pop(0)
        if len(_admin_alert_sent_at) >= _ADMIN_ALERT_MAX_PER_WINDOW:
            logger.critical(
                "Alerta de administrador SUPRIMIDA por rate-limit (payment_id=%s, "
                "stage=%s, error=%r) -- ya se mandaron %d alertas en los últimos "
                "%.0fs. El estado real del pedido sigue en la base (orders).",
                payment_id, stage, error, _ADMIN_ALERT_MAX_PER_WINDOW, _ADMIN_ALERT_WINDOW_SECONDS,
            )
            return
        _admin_alert_sent_at.append(now)

    try:
        send_admin_alert_email(
            payment_id=payment_id,
            customer_email=customer_email or "desconocido",
            stage=stage,
            error=error,
        )
    except Exception:
        logger.critical(
            "No se pudo enviar NI LA ALERTA de administrador para payment_id=%s "
            "(stage=%s, error original=%r). Requiere revisión manual inmediata.",
            payment_id, stage, error,
        )


def _retry_later(payment_id: str, stage: str, error: BaseException, customer_email: str | None) -> None:
    """Deja el pedido listo para un proximo intento y, aparte, avisa al admin.

    Separado de _alert_admin porque esto SIEMPRE tiene que pasar (el estado
    en la base es la fuente de verdad para la recuperacion de arranque y
    para notificaciones futuras), mientras que el mail de alerta es
    best-effort y puede fallar sin que eso afecte la posibilidad de
    reintentar.
    """
    try:
        db_engine.mark_retry(payment_id, stage, str(error), customer_email)
    except DBEngineError:
        logger.critical(
            "No se pudo registrar en la base el fallo de payment_id=%s (stage=%s) -- "
            "ni siquiera queda constancia para reintentar mas tarde. Error original: %r",
            payment_id, stage, error,
        )
    _alert_admin(payment_id, customer_email, stage, error)


def _fulfill_payment(payment_id: str) -> None:
    """Verifica un pago, genera el informe y lo entrega por mail.

    Se invoca desde dos lugares: /api/webhook (recién claimeado un
    payment_id nuevo) y la recuperación de arranque en `lifespan` (un
    pedido sobrevivió a un proceso anterior interrumpido). Corre fuera
    del hilo principal en ambos casos (BackgroundTasks o
    run_in_threadpool) -- por eso es sincrónica de punta a punta, sin
    async/await.

    Cada etapa (verificación del pago, natal_engine, report_engine/
    Anthropic, pdf_engine/WeasyPrint, envío del mail) tiene su propio
    try/except: un pago aprobado que no se puede entregar es plata
    perdida y un cliente sin su informe, así que ninguna excepción se
    traga en silencio -- todas dejan el pedido en 'pending' (vía
    _retry_later) para que un reintento futuro pueda completarlo, y
    disparan una alerta por mail a SMTP_EMAIL con el payment_id, el email
    del cliente y el detalle del error, para poder resolverlo a mano.

    Estado persistido en Postgres (ver db_engine.py), no en archivos:
    - begin_processing() marca 'processing' de forma atómica -- si la fila
      ya estaba en 'processing' (otro intento concurrente) o en 'done'
      (entrega ya completada, notificación duplicada), esta llamada no
      hace nada y devuelve False: no hay doble trabajo.
    - mark_delivered() marca 'done' recién tras un envío de mail exitoso.
    - mark_retry() vuelve a 'pending' ante cualquier fallo (o pago
      todavía no aprobado), dejando el pedido disponible para la próxima
      notificación de Mercado Pago o la próxima recuperación de arranque.
    """
    if not db_engine.begin_processing(payment_id):
        logger.info(
            "payment_id=%s ya está siendo procesado, ya fue entregado, o no "
            "fue reclamado antes -- se omite este intento.", payment_id,
        )
        return

    customer_email: str | None = None
    pdf_path: str | None = None

    try:
        # --- Etapa 1: verificar el pago contra la API real ------------------
        try:
            sdk = _get_mp_sdk()
            payment_result = sdk.payment().get(payment_id)
            payment_result.raise_for_status()
            payment = payment_result.get("response") or {}
        except (mercadopago.MercadoPagoError, requests.exceptions.RequestException, HTTPException) as exc:
            logger.exception("No se pudo verificar payment_id=%s contra Mercado Pago.", payment_id)
            _retry_later(payment_id, "verificacion_mercadopago", exc, customer_email)
            return

        if payment.get("status") != "approved":
            # No es un error -- es un estado normal y transitorio (pendiente,
            # rechazado). Vuelve a 'pending' sin alertar al admin; un
            # reintento posterior de Mercado Pago, una vez que cambie el
            # estado, va a completar la entrega.
            logger.info("payment_id=%s todavía no está aprobado (status=%s).", payment_id, payment.get("status"))
            try:
                db_engine.mark_retry(payment_id, "pago_no_aprobado", f"status={payment.get('status')}")
            except DBEngineError:
                logger.critical(
                    "No se pudo registrar en la base que payment_id=%s sigue sin aprobar.",
                    payment_id,
                )
            return

        metadata = payment.get("metadata") or {}
        date_str = metadata.get("date")
        time_str = metadata.get("time")
        location = metadata.get("location")
        customer_email = metadata.get("email")

        if not (date_str and time_str and location and customer_email):
            logger.warning("payment_id=%s aprobado pero falta metadata: %r", payment_id, metadata)
            _retry_later(
                payment_id, "metadata_incompleta",
                ValueError(f"metadata incompleta en un pago aprobado: {metadata!r}"),
                customer_email,
            )
            return

        # --- Etapa 2: natal_engine -------------------------------------------
        try:
            chart = generate_natal_chart(
                name="Consultante", date_str=date_str, time_str=time_str, place_text=location
            )
        except Exception as exc:
            logger.exception("natal_engine falló para payment_id=%s.", payment_id)
            _retry_later(payment_id, "natal_engine", exc, customer_email)
            return

        # --- Etapa 3: report_engine (llamada real a la API de Anthropic) ----
        try:
            report = generate_report(chart)
        except (MissingAPIKeyError, LLMGenerationError, LLMRefusalError) as exc:
            logger.exception("report_engine (Anthropic) falló para payment_id=%s.", payment_id)
            _retry_later(payment_id, "report_engine_anthropic", exc, customer_email)
            return
        except Exception as exc:
            logger.exception("Fallo inesperado en report_engine para payment_id=%s.", payment_id)
            _retry_later(payment_id, "report_engine_anthropic", exc, customer_email)
            return

        # --- Etapa 4: pdf_engine (WeasyPrint), a un archivo temporal --------
        # Archivo temporal seguro en vez de un nombre propio bajo
        # REPORTS_DIR: este PDF se manda por mail y se descarta, no se sirve
        # después por URL como el de /api/generate-report -- no hace falta
        # que sobreviva más allá de este envío, y el `finally` de abajo
        # garantiza que se borre, ocurra un error o no.
        tmp_file = tempfile.NamedTemporaryFile(suffix=".pdf", delete=False)
        tmp_file.close()
        pdf_path = tmp_file.name

        try:
            generate_pdf(chart, report, pdf_path)
        except PDFExportError as exc:
            logger.exception("pdf_engine (WeasyPrint) falló para payment_id=%s.", payment_id)
            _retry_later(payment_id, "pdf_engine_weasyprint", exc, customer_email)
            return
        except Exception as exc:
            logger.exception("Fallo inesperado en pdf_engine para payment_id=%s.", payment_id)
            _retry_later(payment_id, "pdf_engine_weasyprint", exc, customer_email)
            return

        # --- Etapa 5: entrega por mail al cliente ----------------------------
        try:
            send_report_email(customer_email, pdf_path)
        except EmailEngineError as exc:
            logger.exception("No se pudo enviar el informe a %s (payment_id=%s).", customer_email, payment_id)
            _retry_later(payment_id, "email_delivery", exc, customer_email)
            return

        try:
            db_engine.mark_delivered(payment_id, customer_email, date_str, time_str, location)
        except DBEngineError as exc:
            # El mail SALIO -- si esto falla, no queremos que un reintento
            # futuro lo reenvie. Se loguea en CRITICAL para revision manual,
            # pero no se re-levanta la fila a 'pending': el estado real
            # (entregado) ya ocurrio, lo que falta es solo el registro.
            logger.critical(
                "El informe SI se envio a %s (payment_id=%s) pero no se pudo "
                "marcar como entregado en la base (%s). Revisar manualmente "
                "para evitar un reenvio duplicado.",
                customer_email, payment_id, exc,
            )
        logger.info("Informe entregado por mail a %s (payment_id=%s).", customer_email, payment_id)

    except Exception as exc:
        # Red de seguridad final: cualquier cosa no prevista en las etapas de
        # arriba (un bug propio, algo que se nos escapó) tampoco se pierde en
        # silencio -- vuelve a 'pending' igual que cualquier otro fallo, para
        # que un reintento futuro todavía pueda completar la entrega.
        logger.exception("Fallo no clasificado procesando payment_id=%s.", payment_id)
        _retry_later(payment_id, "desconocido", exc, customer_email)
    finally:
        if pdf_path:
            try:
                os.unlink(pdf_path)
            except OSError:
                pass


@app.post("/api/webhook", dependencies=[Depends(_rate_limit_webhook)])
async def mercadopago_webhook(request: Request, background_tasks: BackgroundTasks):
    """Notificaciones (IPN/Webhooks) de Mercado Pago.

    SEGURIDAD -- pendiente, a propósito no implementado todavía: Mercado
    Pago firma sus webhooks (header `x-signature`) y lo correcto es
    validar esa firma ANTES de tocar la base o la API. No se implementó en
    esta pasada porque el dominio de Mercado Pago no es alcanzable desde
    este entorno para confirmar el formato EXACTO del manifiesto firmado
    (y una verificación de firma mal implementada podría rechazar TODOS
    los webhooks reales, cortando la entrega por completo -- peor que no
    tenerla). El riesgo concreto de no tenerla está acotado: un
    payment_id falso nunca puede generar una entrega fraudulenta, porque
    _fulfill_payment vuelve a verificar el pago contra la API real de
    Mercado Pago con nuestro propio access token antes de hacer nada (ver
    más abajo) -- como mucho, basura ahí genera llamadas de más a la API
    de Mercado Pago y alertas de más (mitigado por el rate limit de este
    endpoint y el tope global de alertas en _alert_admin). Agregar la
    verificación de firma real es el siguiente paso recomendado; la
    "Clave secreta" para hacerlo está en el panel de Mercado Pago (Tu
    negocio → Webhooks), separada del access token.

    Acepta tanto el formato actual de webhooks (JSON body
    {"type": "payment", "data": {"id": "..."}}) como el IPN legado
    (query string ?topic=payment&id=...), porque Mercado Pago todavía
    manda ambos según cómo esté configurada la integración.

    Registro garantizado ANTES del 200: si el payment_id es válido,
    db_engine.claim_payment() inserta su fila en la base, de forma síncrona,
    en esta misma request, antes de que la función retorne. Esto pasa
    ANTES de agendar el BackgroundTask y ANTES del `return` que produce el
    200 OK -- es la garantía real. Si el proceso se cae un milisegundo
    después de que Mercado Pago reciba ese 200 (un redeploy, un restart
    por límite de recursos, el "spin down" del plan Free) la fila ya está
    en la base: no se perdió, y la recuperación de arranque (ver
    `lifespan`) la va a reencolar en el próximo arranque. A diferencia de
    la vieja cola de archivos, esto es cierto incluso si TODO el disco del
    web service se reinicia desde cero -- Postgres vive en un servicio
    aparte.

    Si la base no está disponible en este momento (ver except DBEngineError
    abajo), se responde con 500 a propósito -- Mercado Pago reintenta la
    notificación más tarde según su propia política de reintentos. Devolver
    200 ahí sería mentir: le estaríamos diciendo a Mercado Pago "ya lo
    registré" cuando en realidad no se guardó nada.
    """
    payment_id = None

    try:
        body = await request.json()
    except Exception:
        body = None

    if isinstance(body, dict) and body.get("type") == "payment":
        payment_id = (body.get("data") or {}).get("id")

    if not payment_id:
        query = request.query_params
        if query.get("topic") == "payment":
            payment_id = query.get("id")
        elif query.get("type") == "payment":
            payment_id = query.get("data.id") or query.get("id")

    if payment_id:
        payment_id = str(payment_id)
        # payment_id llega de un POST público, sin verificación de firma --
        # nunca confiar en su forma. Los IDs de pago de Mercado Pago son
        # siempre numéricos; validar esto ANTES de tocar la base o de
        # mandarlo a la API evita valores con forma inesperada.
        if not payment_id.isdigit() or len(payment_id) > 20:
            logger.warning("payment_id con formato inesperado, se ignora: %r", payment_id)
            return {"status": "ignored"}

        try:
            claimed = db_engine.claim_payment(payment_id)
        except DBEngineError as exc:
            logger.error(
                "No se pudo reclamar payment_id=%s: la base de pedidos no "
                "respondió (%s). Devolviendo error para que Mercado Pago "
                "reintente la notificación.", payment_id, exc,
            )
            raise HTTPException(
                status_code=503,
                detail="No se pudo registrar la notificación, reintentar más tarde.",
            ) from exc

        if claimed:
            background_tasks.add_task(_fulfill_payment, payment_id)
        else:
            logger.info(
                "payment_id=%s ya estaba reclamado (en curso o ya entregado); no se agenda de nuevo.",
                payment_id,
            )
    else:
        logger.info("Webhook recibido sin payment_id reconocible, se ignora: %r", body)

    return {"status": "received"}


@app.post("/api/create-preference", dependencies=[Depends(_rate_limit_create_preference)])
async def create_preference(payload: ChartRequest, request: Request):
    """Crea una preferencia real de Checkout Pro de Mercado Pago.

    Los datos de nacimiento y el email van en `metadata` para no perderlos
    después del pago -- POST /api/webhook los lee de ahí (vía el pago
    resultante) para generar el informe y mandarlo por mail sin pedírselos
    de nuevo al usuario.

    IMPORTANTE: la URL de este webhook (`{base_url}/api/webhook`) hay que
    configurarla en el panel de Mercado Pago (Tu negocio → Webhooks) -- no
    se manda acá como `notification_url` porque esa vía está deprecada.
    """
    sdk = _get_mp_sdk()
    base_url = str(request.base_url).rstrip("/")

    preference_data = {
        "items": [
            {
                "title": FULL_REPORT_TITLE,
                "quantity": 1,
                "currency_id": "ARS",
                "unit_price": FULL_REPORT_PRICE_ARS,
            }
        ],
        "back_urls": {
            "success": f"{base_url}/success",
            "failure": f"{base_url}/failure",
            "pending": f"{base_url}/pending",
        },
        "auto_return": "approved",
        # Datos de la carta y el email para poder generar el informe y
        # mandarlo una vez confirmado el pago (ver /api/webhook), sin
        # pedírselos de nuevo al usuario. Mercado Pago copia este metadata
        # al pago resultante.
        "metadata": {
            "date": payload.date.isoformat(),
            "time": payload.time.strftime("%H:%M"),
            "location": payload.location,
            "email": str(payload.email),
        },
    }

    try:
        result = await run_in_threadpool(sdk.preference().create, preference_data)
        result.raise_for_status()
    except mercadopago.MercadoPagoError as exc:
        raise HTTPException(
            status_code=502, detail=f"No pudimos iniciar el pago: {exc}"
        ) from exc
    except requests.exceptions.RequestException as exc:
        # Esta versión del SDK de mercadopago no envuelve fallos de red
        # (timeouts, DNS, proxy) en su propia jerarquía de excepciones --
        # llegan como requests.exceptions.* crudas. Sin este catch, un corte
        # de red devuelve un 500 sin cuerpo en vez de un error prolijo.
        raise HTTPException(
            status_code=502, detail="No pudimos conectar con Mercado Pago. Probá de nuevo en un rato."
        ) from exc

    preference = result.get("response") or {}
    return {
        "preference_id": preference.get("id"),
        "init_point": preference.get("init_point") or preference.get("sandbox_init_point"),
    }
