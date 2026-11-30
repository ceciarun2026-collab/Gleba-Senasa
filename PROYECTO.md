# GLEBA-SENASA

Integración entre SAP y TrazaAgro (SENASA). SAP envía los datos de una importación, un robot entra a la web de SENASA y completa el formulario, y SAP recibe el resultado.

> Este documento describe solo lo que funciona hoy en el ambiente.
> **La declaración real está apagada**: el robot completa el formulario, pero no pulsa "Declarar Importación" por el momento.

## Cómo funciona

```
IDA
SAP ("Enviar Scraper") → CPI → API en Azure → Cola (Service Bus) → Robot (scraper) → ARCA / TrazaAgro

VUELTA
Robot (scraper) → CPI → Monitor SENASA de SAP
```

1. SAP envía una línea a CPI, un json, y CPI la reenvía a la API.
2. La API valida los datos, los deja en la cola y responde al instante. Ese 200 significa "recibido", no es el resultado.
3. El robot se inicia solo cuando hay un mensaje en la cola. Procesa uno por vez.
4. El robot entra a ARCA, abre TrazaAgro, elige la empresa GLEBA, busca el producto y completa el formulario.
5. El robot envía el resultado a CPI y CPI actualiza la línea en el monitor.

Son dos programas:

| Programa | Qué hace | Dónde corre |
|---|---|---|
| **API** | Recibe el pedido de SAP y lo encola | Function App |
| **Robot (scraper)** | Entra a SENASA y devuelve el resultado | Container App Job (Docker) |

## Dónde está el código

Cada programa tiene su carpeta y su propio `requirements.txt`.

```
CODIGO/
├── API_FUNCTION/     se publica en la Function App
└── SCRAPER_JOB/      se construye como imagen Docker
```

| Archivo | Qué hace |
|---|---|
| `API_FUNCTION/function_app.py` | Punto de entrada de la API |
| `API_FUNCTION/shared/functions/api.py` | Aplicación FastAPI; responde 400 si el JSON es inválido |
| `API_FUNCTION/shared/functions/importaciones_api.py` | Valida los datos, verifica usuario y clave, y encola |
| `SCRAPER_JOB/queue_worker.py` | Punto de entrada del robot: toma un mensaje, ejecuta y envía el resultado |
| `SCRAPER_JOB/arca_scraper/auth.py` | Login en ARCA |
| `SCRAPER_JOB/arca_scraper/browser.py` | Abre el navegador Chromium |
| `SCRAPER_JOB/arca_scraper/senasa_importacion.py` | TrazaAgro: empresa, búsqueda, formulario y reintentos |
| `SCRAPER_JOB/shared/functions/sap_callback.py` | Envía el resultado a CPI |
| `SCRAPER_JOB/Dockerfile` | Empaqueta el robot con Chromium |

## API

`POST /importaciones/actualizar` (Basic Auth). También existe `GET /health`, con la misma autenticación.

| Respuesta | Significa |
|---|---|
| 200 | Pedido recibido y en cola; devuelve un `execution_id` |
| 400 | JSON inválido o con un campo faltante, vacío o de más |
| 401 | Usuario o clave incorrectos |
| 500 | Falla interna, por ejemplo si no se pudo encolar |

Reglas del JSON: todos los valores van como texto (entre comillas), ninguno puede ir vacío, no se aceptan campos extra y las fechas van en formato `DD/MM/AAAA`.

**Evento 01 – Ingrediente Activo** (se reconoce por `productId`)

```json
{
  "mjahr": "2026", "mblnr": "<documento>", "posicion": "0001",
  "cuit": "<CUIT de la empresa>", "productId": "<N° Registro SENASA, ej. 2420/1>",
  "batchId": "<lote>", "importationDate": "DD/MM/AAAA",
  "elaborationDate": "DD/MM/AAAA", "expirationDate": "DD/MM/AAAA",
  "amount": "<cantidad>", "unitId": "<unidad>",
  "plantId": "<planta>", "depositId": "<depósito>"
}
```

**Evento 02 – Producto Formulado** (se reconoce por `productCodeId`; no lleva `unitId`)

```json
{
  "mjahr": "2026", "mblnr": "<documento>", "posicion": "0001",
  "cuit": "<CUIT de la empresa>", "productCodeId": "<Código de Producto, ej. 23210>",
  "batchId": "<lote>", "importationDate": "DD/MM/AAAA",
  "elaborationDate": "DD/MM/AAAA", "expirationDate": "DD/MM/AAAA",
  "amount": "<cantidad de envases>",
  "plantId": "<planta>", "depositId": "<depósito>"
}
```

## Qué hace el robot con cada dato

| Dato de SAP | Campo en TrazaAgro |
|---|---|
| `cuit` | Empresa representada |
| `productId` (evento 01) | Búsqueda por N° Registro SENASA |
| `productCodeId` (evento 02) | Búsqueda por Código de Producto |
| `importationDate` | Fecha de Importación |
| `batchId` | Número de Lote |
| `elaborationDate` / `expirationDate` | Fecha de Elaboración / Vencimiento |
| `amount` | Cantidad a Importar (01) o Cantidad de Envases (02) |
| `unitId` (evento 01) | Unidad (Kgs/Lts) |
| `depositId` | Depósito (01) o Depósito de Ingreso (02) |

"Depósito Propio/Externo" se completa siempre con **Propio**. `plantId` es obligatorio en la API, pero el scraper no lo usa.

Si la búsqueda no devuelve resultados, o devuelve más de uno, el robot se detiene e informa el motivo.

## Resultado que recibe SAP

```json
{"registros": [{
  "mjahr": "2026", "mblnr": "<documento>", "posicion": "0001",
  "movimiento": false, "movementId": "",
  "mensaje": "Formulario completado; la prueba no ejecutó la declaración."
}]}
```

`movimiento` llega siempre en `false` mientras la declaración esté apagada. `movementId` va vacío. Si algo falla, `mensaje` explica por qué.

CPI no modifica las líneas que ya están aprobadas (A): las informa como omitidas.

## Errores y reintentos

| Situación | Qué hace |
|---|---|
| Página que no carga | Corta a los 90 segundos y reintenta |
| Falla técnica antes de declarar | Repite el proceso con un navegador nuevo, hasta 3 intentos |
| Código u opción inexistente | No reintenta; informa el motivo a SAP |
| Clave de ARCA incorrecta | No reintenta, para no bloquear la cuenta |
| CPI no recibe el resultado | El mensaje pasa a dead-letter (`SapCallbackFailed`) |

## Azure (entorno actual funcional de RBSS, falta migrar esta info al otro entorno)

Grupo de recursos `dev-gleba-senasa`.

| Recurso | Uso |
|---|---|
| `dev-func-gleba-senasa` | API |
| `dev-sb-gleba-senasa`, cola `arca-scraper-requests` | Cola de pedidos |
| `job-senasa-scraper-event` | Robot. Uno por vez, límite 60 minutos |
| `acrglebasenasa1` | Imágenes Docker. En uso: `senasa-import-worker:queue-worker-16` |
| `dev-kv-gleba-anasac` | Credenciales |
| `law-dev-gleba-senasa` | Logs |

**Variables de la API:** `POST_INVOICES_SERVICE_BUS__fullyQualifiedNamespace`, `SCRAPER_REQUEST_QUEUE`, `SAP_API_USERNAME`, `SAP_API_PASSWORD`.

**Variables del robot:** `POST_INVOICES_SERVICE_BUS__fullyQualifiedNamespace`, `SCRAPER_REQUEST_QUEUE`, `KEY-VAULT-URL`, `SAP_CALLBACK_URL`, `SAP_CALLBACK_USERNAME`, `SAP_CALLBACK_PASSWORD`, `HEADLESS`.

**Secretos en Key Vault:** `ARCA-CUIT`, `ARCA-PASSWORD`, `SAP-API-USERNAME`, `SAP-API-PASSWORD`, `SAP-CALLBACK-USERNAME`, `SAP-CALLBACK-PASSWORD`.

**Permisos que necesita (identidad administrada)**

| Identidad | Rol |
|---|---|
| Function App | Azure Service Bus Data Sender, Key Vault Secrets User |
| Job | Azure Service Bus Data Receiver, Key Vault Secrets User |
| Container Apps Environment | AcrPull |

## Qué está probado

| Prueba | Resultado |
|---|---|
| SAP → CPI → API → cola → robot → CPI | Funciona, enviado desde "Enviar Scraper" |
| Evento 02: búsqueda y formulario completo | Funciona en el portal real (código `23210`) |
| Evento 01: login, empresa y búsqueda | Funciona en el portal real; el código enviado (`176110`) no existe en SENASA |
| Reintento automático | Funciona en el portal real |

**CODIGO A USAR** comandos para subir imagen o funciones y como consultar resultados en el job por query.

## últimos resultados:

```kusto
ContainerAppConsoleLogs
| where TimeGenerated > ago(1d)
| where ContainerGroupName startswith "job-senasa-scraper-event"
| where Log has "mensaje confirmado" or Log has "callback a CPI. execution_id"
| project TimeGenerated, ContainerGroupName, Log
| order by TimeGenerated desc
```
 
## El paso a paso de un pedido. Copia el ContainerGroupName del resumen:
 
```kusto
ContainerAppConsoleLogs
| where ContainerGroupName == "PEGAR_AQUI"
| where Log has_any ("senasa", "arca_scraper", "shared.")
| project TimeGenerated, Log
| order by TimeGenerated asc
```

## Actualizar function
Desde `CODIGO/API_FUNCTION`:

```powershell
func azure functionapp publish dev-func-gleba-senasa --python
```

## Actualizar imagen
Con Docker abierto, desde `CODIGO`. Usar siempre un número de imagen nuevo:

```powershell
az acr login -n acrglebasenasa1

docker buildx build --platform linux/amd64 --provenance=false -t acrglebasenasa1-fubqfgb0dbcxd3ah.azurecr.io/senasa-import-worker:queue-worker-17 --push SCRAPER_JOB

az containerapp job update -g dev-gleba-senasa -n job-senasa-scraper-event --image acrglebasenasa1-fubqfgb0dbcxd3ah.azurecr.io/senasa-import-worker:queue-worker-17
```
