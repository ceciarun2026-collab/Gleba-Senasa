import logging
import os

import requests

logger = logging.getLogger(__name__)


def _get_callback_credentials() -> tuple[str, str]:
    """Usa las variables del Job; si no están, lee los secretos de Key Vault."""

    username = os.getenv("SAP_CALLBACK_USERNAME")
    password = os.getenv("SAP_CALLBACK_PASSWORD")
    if username and password:
        return username, password

    vault_url = os.getenv("KEY-VAULT-URL") or os.getenv("KEY_VAULT_URL")
    if not vault_url:
        raise RuntimeError(
            "Faltan credenciales del callback: configura SAP_CALLBACK_USERNAME/"
            "SAP_CALLBACK_PASSWORD o KEY-VAULT-URL."
        )

    from shared.key_vault import KeyVaultClient

    key_vault = KeyVaultClient(vault_url=vault_url)
    return (
        key_vault.get_secret("SAP-CALLBACK-USERNAME"),
        key_vault.get_secret("SAP-CALLBACK-PASSWORD"),
    )


def send_sap_result(request_data: dict, result: dict) -> None:
    """Envía a SAP CPI el resultado final de una importación."""

    url = os.getenv("SAP_CALLBACK_URL")
    if not url:
        raise RuntimeError("Falta configurar SAP_CALLBACK_URL.")

    registro = {
        "mjahr": request_data["mjahr"],
        "mblnr": request_data["mblnr"],
        "posicion": request_data["posicion"],
        "movimiento": bool(result["movimiento"]),
        "movementId": str(result.get("movementId") or ""),
        "mensaje": str(result.get("mensaje") or ""),
    }

    response = requests.post(
        url,
        json={"registros": [registro]},
        auth=_get_callback_credentials(),
        timeout=30,
    )
    logger.info(
        "Callback a CPI. url=%s status=%s", url, response.status_code
    )

    if not response.ok:
        raise RuntimeError(
            f"CPI respondió HTTP {response.status_code} en {url}: "
            f"{response.text[:300]}"
        )

    # CPI responde 200 aunque rechace el registro; el detalle viene en el cuerpo.
    try:
        body = response.json()
    except ValueError:
        logger.warning("CPI respondió sin JSON: %s", response.text[:300])
        return

    if isinstance(body, dict) and int(body.get("conError") or 0) > 0:
        logger.error(
            "CPI rechazó el registro %s/%s/%s. errores=%s",
            registro["mjahr"],
            registro["mblnr"],
            registro["posicion"],
            body.get("errores"),
        )
    else:
        logger.info("CPI aceptó el registro. respuesta=%s", body)
