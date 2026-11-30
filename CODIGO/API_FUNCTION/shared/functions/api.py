"""Aplicación FastAPI de la integración SAP - SENASA."""

import logging

from fastapi import FastAPI, Request, status
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from shared.functions.importaciones_api import router as importaciones_router

logging.getLogger("azure").setLevel(logging.WARNING)

fastapi_app = FastAPI()
fastapi_app.include_router(importaciones_router)


@fastapi_app.exception_handler(RequestValidationError)
async def _validation_error_handler(request: Request, exc: RequestValidationError):
    # SAP espera 400 (no 422) cuando el JSON es inválido.
    return JSONResponse(
        status_code=status.HTTP_400_BAD_REQUEST,
        content={"detail": jsonable_encoder(exc.errors())},
    )
