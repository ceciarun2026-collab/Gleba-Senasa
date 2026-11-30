import json
import logging
import os
import sys
import time

from azure.identity import DefaultAzureCredential
from azure.servicebus import AutoLockRenewer, ServiceBusClient

from arca_scraper.config import env_bool
from arca_scraper.senasa_importacion import run_importacion_scraper
from shared.functions.sap_callback import send_sap_result

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
logger = logging.getLogger("senasa.queue_worker")

# El scraper tarda varios minutos; se renueva el lock del mensaje para que
# Service Bus no lo vuelva a entregar mientras se procesa (evita declarar dos veces).
MAX_LOCK_RENEWAL_SECONDS = 60 * 60


def read_message_body(message) -> dict:
    body = message.body
    raw = body if isinstance(body, bytes) else b"".join(body)
    return json.loads(raw.decode("utf-8"))


def process_request(event_type, request_data) -> dict:
    """Ejecuta el scraper una sola vez y arma el resultado para CPI."""
    try:
        if event_type not in {"productId", "productCodeId"}:
            raise ValueError(f"Tipo de evento inválido: {event_type!r}")

        result = run_importacion_scraper(
            event_type=event_type,
            payload=request_data,
            headless=env_bool("HEADLESS", default=True),
        )
        logger.info(
            "Scraper terminó. form_filled=%s submitted=%s",
            result.get("form_filled"),
            result.get("submitted"),
        )

        # movimiento=true solo si SENASA confirmó la declaración.
        return {
            "movimiento": bool(result.get("submitted")),
            "movementId": str(result.get("movementId") or "").strip(),
            "mensaje": str(
                result.get("mensaje")
                or "Formulario completado; la prueba no ejecutó la declaración."
            ),
        }

    except Exception as exc:
        logger.exception("Falló el procesamiento del scraper.")
        return {
            "movimiento": False,
            "movementId": "",
            "mensaje": f"Scraper no completado: {type(exc).__name__}: {exc}"[:500],
        }


def main() -> int:
    namespace = os.environ["POST_INVOICES_SERVICE_BUS__fullyQualifiedNamespace"]
    queue_name = os.environ["SCRAPER_REQUEST_QUEUE"]

    credential = DefaultAzureCredential()
    lock_renewer = AutoLockRenewer(max_lock_renewal_duration=MAX_LOCK_RENEWAL_SECONDS)
    try:
        with ServiceBusClient(
            fully_qualified_namespace=namespace,
            credential=credential,
        ) as client:
            with client.get_queue_receiver(
                queue_name=queue_name,
                max_wait_time=10,
            ) as receiver:
                messages = receiver.receive_messages(
                    max_message_count=1,
                    max_wait_time=10,
                )

                if not messages:
                    logger.info("No había mensajes pendientes en la cola.")
                    return 0

                message = messages[0]
                lock_renewer.register(receiver, message)

                try:
                    payload = read_message_body(message)
                except Exception as exc:
                    receiver.dead_letter_message(
                        message,
                        reason="InvalidMessage",
                        error_description=str(exc)[:1000],
                    )
                    logger.exception("Mensaje ilegible enviado a dead-letter.")
                    return 1

                execution_id = payload.get("execution_id", "sin-id")
                event_type = payload.get("event_type")
                request_data = payload.get("request", payload)
                logger.info(
                    "Procesando mensaje. execution_id=%s event_type=%s request=%s",
                    execution_id,
                    event_type,
                    json.dumps(request_data, ensure_ascii=False),
                )

                if message.delivery_count > 1 and env_bool("SENASA_DECLARAR", default=False):
                    # Un intento anterior se cortó (p. ej. el contenedor se cayó) y pudo
                    # haber declarado: no se repite para no declarar dos veces.
                    logger.error(
                        "Mensaje entregado %d veces con declaración activa; no se reprocesa. "
                        "execution_id=%s",
                        message.delivery_count,
                        execution_id,
                    )
                    callback_result = {
                        "movimiento": False,
                        "movementId": "",
                        "mensaje": (
                            "ATENCIÓN: el proceso anterior se interrumpió y pudo haber "
                            "declarado. Verificar en Registros de Importación de SENASA "
                            "antes de reenviar."
                        ),
                    }
                    try:
                        send_sap_result(request_data, callback_result)
                    finally:
                        receiver.dead_letter_message(
                            message,
                            reason="PossibleDuplicateDeclaration",
                            error_description="Reentrega con declaración activa; revisar en SENASA.",
                        )
                    return 1

                callback_result = process_request(event_type, request_data)

                try:
                    send_sap_result(request_data, callback_result)
                except Exception as exc:
                    # No se reintenta: el scraper ya corrió y podría declarar dos veces.
                    logger.exception(
                        "Falló el callback a CPI. execution_id=%s resultado=%s",
                        execution_id,
                        callback_result,
                    )
                    receiver.dead_letter_message(
                        message,
                        reason="SapCallbackFailed",
                        error_description=(
                            f"{exc} | resultado={json.dumps(callback_result)}"
                        )[:4000],
                    )
                    return 1

                receiver.complete_message(message)
                logger.info(
                    "Resultado enviado a CPI y mensaje confirmado. execution_id=%s "
                    "movimiento=%s mensaje=%r",
                    execution_id,
                    callback_result["movimiento"],
                    callback_result["mensaje"],
                )
                return 0
    finally:
        lock_renewer.close()
        credential.close()


if __name__ == "__main__":
    exit_code = main()
    # Azure pierde las últimas líneas de log si el contenedor se cierra en el acto.
    logging.shutdown()
    time.sleep(int(os.getenv("LOG_FLUSH_SECONDS", "10")))
    sys.exit(exit_code)
