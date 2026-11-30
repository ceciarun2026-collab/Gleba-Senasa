"""Function App: API que recibe las solicitudes de SAP y las encola."""
import azure.functions as func
from azure.functions import AsgiMiddleware

from shared.functions.api import fastapi_app

app = func.FunctionApp()
asgi_middleware = AsgiMiddleware(fastapi_app)


@app.route(route="{*routes}", auth_level=func.AuthLevel.ANONYMOUS)
async def arca_mail_invoices_api(
    req: func.HttpRequest,
) -> func.HttpResponse:
    return await asgi_middleware.handle_async(req)
