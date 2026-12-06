"""Persistencia de pedidos (pagos + datos de nacimiento + estado de entrega).

Reemplaza la cola transaccional basada en archivos (.pending/.lock/.done
sobre REPORTS_DIR) que vivía en main.py. Esa cola tenía un problema real y
ya documentado en el propio código: en un servicio web de Render sin disco
persistente montado, el filesystem es efímero -- se reinicia en cada
redeploy y, mas grave todavia, en cada ciclo de "spin down" por inactividad
del plan Free. Un pago reclamado (.pending creado) podia perderse sin dejar
rastro si la instancia se dormia/reiniciaba antes de terminar de procesarlo.

Postgres resuelve esto de raiz: vive en un servicio separado de Render con
su propio disco persistente, independiente del ciclo de vida del web
service. De paso, esto es la "base de datos" que se pidio desde el
principio: cada fila de `orders` es un pedido con sus datos de nacimiento,
el email del cliente, y el estado real de la entrega -- consultable con
un SELECT en vez de tener que ir a buscar logs.

Mismo principio de atomicidad que la cola de archivos (creacion exclusiva
via O_EXCL alla, INSERT/UPDATE condicional aca), pero con garantias reales
de base de datos en vez de depender de la semantica del filesystem.
"""

import os
from contextlib import contextmanager

import psycopg

DATABASE_URL_ENV = "DATABASE_URL"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS orders (
    payment_id TEXT PRIMARY KEY,
    status TEXT NOT NULL DEFAULT 'pending',
    customer_email TEXT,
    birth_date TEXT,
    birth_time TEXT,
    birth_location TEXT,
    last_error_stage TEXT,
    last_error_detail TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    delivered_at TIMESTAMPTZ
);
"""


class DBEngineError(Exception):
    """Fallo conectando o escribiendo en la base de datos de pedidos."""


def _dsn() -> str:
    dsn = os.environ.get(DATABASE_URL_ENV)
    if not dsn:
        raise DBEngineError(
            f"Falta {DATABASE_URL_ENV} en el entorno -- no se puede acceder "
            f"a la base de datos de pedidos."
        )
    return dsn


@contextmanager
def _connect():
    """Conexion de corta duracion, autocommit, una por operacion.

    Se abre y cierra una conexion nueva en cada llamada en vez de mantener
    un pool: el volumen de trafico de un webhook de pagos es bajo y esto
    evita toda la complejidad de gestionar un pool (conexiones colgadas,
    reconexion tras que Postgres recicle la instancia, etc.). Si el volumen
    crece mucho en el futuro, psycopg_pool es el proximo paso natural.
    """
    try:
        with psycopg.connect(_dsn(), autocommit=True) as conn:
            yield conn
    except psycopg.Error as exc:
        raise DBEngineError(f"No se pudo conectar a la base de datos de pedidos: {exc}") from exc


def init_schema() -> None:
    """Crea la tabla `orders` si todavia no existe. Idempotente."""
    with _connect() as conn:
        conn.execute(_SCHEMA)


def claim_payment(payment_id: str) -> bool:
    """Reclama atomicamente un payment_id nuevo para su procesamiento.

    Equivalente a la vieja `_claim_payment` basada en Path.touch(exist_ok=False):
    el INSERT con ON CONFLICT DO NOTHING es la primitiva atomica real de
    Postgres para "crear solo si no existe" -- dos llamadas concurrentes
    para el mismo payment_id nunca pueden insertar las dos.

    Devuelve True si ESTA llamada creo la fila (nadie lo tenia reclamado
    todavia); False si ya existia una fila para este payment_id, sin
    importar su estado (pending/processing/done) -- una notificacion
    duplicada de Mercado Pago, o un pago ya entregado.
    """
    with _connect() as conn:
        cur = conn.execute(
            "INSERT INTO orders (payment_id, status) VALUES (%s, 'pending') "
            "ON CONFLICT (payment_id) DO NOTHING",
            (payment_id,),
        )
        return cur.rowcount == 1


def begin_processing(payment_id: str) -> bool:
    """Transicion atomica pending -> processing.

    Devuelve True solo si esta llamada gano la transicion (la fila estaba
    en 'pending'). Devuelve False si la fila ya esta en 'processing' (otro
    intento concurrente, en este u otro proceso, ya la esta trabajando) o
    ya esta en 'done' (entregado, notificacion duplicada) -- unifica en un
    solo chequeo lo que antes eran dos archivos separados (.lock y .done).
    """
    with _connect() as conn:
        cur = conn.execute(
            "UPDATE orders SET status = 'processing', updated_at = now() "
            "WHERE payment_id = %s AND status = 'pending'",
            (payment_id,),
        )
        return cur.rowcount == 1


def mark_delivered(
    payment_id: str,
    customer_email: str,
    birth_date: str,
    birth_time: str,
    birth_location: str,
) -> None:
    """Transicion final processing -> done, tras un envio de mail exitoso.

    Guarda tambien los datos de nacimiento y el email -- el registro
    consultable de "que se vendio y a quien" que se pidio desde el
    principio.
    """
    with _connect() as conn:
        conn.execute(
            "UPDATE orders SET status = 'done', delivered_at = now(), updated_at = now(), "
            "customer_email = %s, birth_date = %s, birth_time = %s, birth_location = %s, "
            "last_error_stage = NULL, last_error_detail = NULL "
            "WHERE payment_id = %s",
            (customer_email, birth_date, birth_time, birth_location, payment_id),
        )


def mark_retry(payment_id: str, stage: str, detail: str, customer_email: str | None = None) -> None:
    """Vuelve a 'pending' tras un fallo recuperable, dejando constancia del error.

    A proposito vuelve a 'pending' (no un estado 'failed' terminal): un
    pago aprobado que no se pudo entregar sigue siendo candidato a
    reintento -- por una notificacion posterior de Mercado Pago o por la
    recuperacion de arranque -- exactamente la misma semantica que dejar
    el .pending intacto en la version basada en archivos. `last_error_*`
    queda para diagnostico sin tener que ir a buscar logs.
    """
    with _connect() as conn:
        conn.execute(
            "UPDATE orders SET status = 'pending', updated_at = now(), "
            "last_error_stage = %s, last_error_detail = %s, "
            "customer_email = COALESCE(%s, customer_email) "
            "WHERE payment_id = %s",
            (stage, detail, customer_email, payment_id),
        )


def recover_pending_payment_ids() -> list[str]:
    """Rutina de arranque: reencola pagos interrumpidos por un reinicio previo.

    Dos pasos:
    1. Cualquier fila en 'processing' es, por definicion, de un proceso
       anterior que murio a mitad de camino -- esto corre ANTES de aceptar
       trafico nuevo, asi que para una sola instancia (el caso por default)
       ninguna fila en 'processing' en este momento puede pertenecer a un
       trabajo legitimamente en curso. Se resetean a 'pending'.
       ADVERTENCIA de alcance (igual que en la version de archivos): con
       multiples instancias corriendo en paralelo esta asuncion no se
       sostiene -- hace falta un lock con expiracion, no esta resuelto aca.
    2. Se devuelven TODOS los payment_id en 'pending' (los recien
       reseteados y los que ya estaban ahi, ej. reclamados pero el
       proceso murio antes de llegar a procesarlos).
    """
    with _connect() as conn:
        conn.execute("UPDATE orders SET status = 'pending', updated_at = now() WHERE status = 'processing'")
        rows = conn.execute("SELECT payment_id FROM orders WHERE status = 'pending'").fetchall()
    return [row[0] for row in rows]
