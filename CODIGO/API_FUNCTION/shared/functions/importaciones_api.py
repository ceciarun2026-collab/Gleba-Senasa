import json
import logging
import os
import secrets
from typing import Annotated, Literal
from uuid import uuid4

from azure.identity import DefaultAzureCredential
from azure.servicebus import ServiceBusClient, ServiceBusMessage
from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictStr,
    StringConstraints,
)

router = APIRouter()
basic_auth = HTTPBasic()

NonEmptyString = Annotated[str, StringConstraints(min_length=1)]


class SapInputBase(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    mjahr: NonEmptyString
    mblnr: NonEmptyString
    posicion: NonEmptyString
    cuit: StrictStr
    batchId: NonEmptyString
    importationDate: NonEmptyString
    elaborationDate: NonEmptyString
    expirationDate: NonEmptyString
    amount: NonEmptyString
    plantId: NonEmptyString
    depositId: NonEmptyString


class SapInputProductId(SapInputBase):
    productId: NonEmptyString
    unitId: NonEmptyString


class SapInputProductCodeId(SapInputBase):
    productCodeId: NonEmptyString


SapRequest = Annotated[
    SapInputProductId | SapInputProductCodeId,
    Field(union_mode="left_to_right"),
]


def verify_basic_auth(
    credentials: Annotated[HTTPBasicCredentials, Depends(basic_auth)],
) -> str:
    expected_username = os.getenv("SAP_API_USERNAME")
    expected_password = os.getenv("SAP_API_PASSWORD")

    if not expected_username or not expected_password:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="La autenticación de la API no está configurada.",
        )

    username_ok = secrets.compare_digest(
        credentials.username.encode("utf-8"),
        expected_username.encode("utf-8"),
    )
    password_ok = secrets.compare_digest(
        credentials.password.encode("utf-8"),
        expected_password.encode("utf-8"),
    )

    if not username_ok or not password_ok:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Credenciales incorrectas.",
            headers={"WWW-Authenticate": "Basic"},
        )

    return credentials.username


def enqueue_scraper_request(
    event_type: str,
    request_data: dict,
) -> str:
    namespace = os.getenv(
        "POST_INVOICES_SERVICE_BUS__fullyQualifiedNamespace"
    )
    queue_name = os.getenv("SCRAPER_REQUEST_QUEUE")

    if not namespace or not queue_name:
        raise RuntimeError(
            "Falta configurar el namespace o la cola de solicitudes del scraper."
        )

    execution_id = str(uuid4())
    message_body = {
        "execution_id": execution_id,
        "event_type": event_type,
        "request": request_data,
    }

    message = ServiceBusMessage(
        json.dumps(message_body),
        content_type="application/json",
        subject="scraper.request",
    )

    with ServiceBusClient(
        fully_qualified_namespace=namespace,
        credential=DefaultAzureCredential(),
    ) as client:
        with client.get_queue_sender(queue_name=queue_name) as sender:
            sender.send_messages(message)

    return execution_id


@router.get("/health")
def health(
    _username: Annotated[str, Depends(verify_basic_auth)],
):
    return {"status": "ok"}


@router.post("/importaciones/actualizar", status_code=200)
def create_execution(
    request: SapRequest,
    _username: Annotated[str, Depends(verify_basic_auth)],
):
    if isinstance(request, SapInputProductId):
        event_type: Literal["productId", "productCodeId"] = "productId"
    else:
        event_type = "productCodeId"

    try:
        execution_id = enqueue_scraper_request(
            event_type=event_type,
            request_data=request.model_dump(mode="json"),
        )
    except Exception as exc:
        logging.exception("No se pudo encolar la solicitud del scraper.")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="No se pudo encolar la solicitud.",
        ) from exc

    return {
        "execution_id": execution_id,
        "status": "accepted",
        "event_type": event_type,
    }
