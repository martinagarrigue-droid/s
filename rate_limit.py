"""Limitador de tasa en memoria, por IP, para frenar abuso en endpoints
públicos sin autenticación que cuestan compute o dinero real (geocoding,
la API de Anthropic, la API de Mercado Pago).

Deliberadamente simple e in-memory -- no Redis, no tabla en Postgres --
porque el resto de la app ya asume una sola instancia corriendo a la vez
(ver el comentario de alcance en db_engine.recover_pending_payment_ids).
Si en el futuro corre con más de un worker o instancia, este limitador
NO comparte estado entre procesos y deja de ser una protección real --
en ese momento hace falta moverlo a Postgres o Redis.

Identificación del cliente por IP (vía X-Forwarded-For si está presente,
o la conexión directa si no): es una defensa best-effort, no un control
duro. Un atacante que rote de IP la evade. El respaldo real contra el daño
más caro (costo de LLM gratis, buzón de alertas inundado) no depende de
esto -- son los controles explícitos en main.py (token requerido en
/api/generate-report, tope global de mails de alerta). Esto es una capa
adicional, no la única línea de defensa.
"""

import threading
import time
from collections import defaultdict

from fastapi import HTTPException, Request

_lock = threading.Lock()
_hits: dict[str, list[float]] = defaultdict(list)


def _client_key(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def check(request: Request, bucket_name: str, max_requests: int, window_seconds: float) -> None:
    """Permite como máximo `max_requests` llamadas cada `window_seconds` por IP.

    Pensado como dependencia de FastAPI (`Depends(...)`) en endpoints que
    cuestan compute o dinero real. Lanza HTTPException 429 si se supera.
    """
    key = f"{bucket_name}:{_client_key(request)}"
    now = time.monotonic()
    cutoff = now - window_seconds

    with _lock:
        hits = _hits[key]
        while hits and hits[0] < cutoff:
            hits.pop(0)
        if len(hits) >= max_requests:
            raise HTTPException(
                status_code=429, detail="Demasiadas solicitudes. Probá de nuevo en un rato."
            )
        hits.append(now)
