import logging
import os
import re
import time
import unicodedata
from datetime import datetime

from arca_scraper.auth import login
from arca_scraper.browser import create_driver
from arca_scraper.config import env_bool, get_optional_env
from arca_scraper.key_vault import KeyVaultClient
from selenium.common.exceptions import (
    InvalidElementStateException,
    StaleElementReferenceException,
    TimeoutException,
)
from selenium.webdriver.common.by import By
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import Select
from selenium.webdriver.support.ui import WebDriverWait as _SeleniumWait

logger = logging.getLogger(__name__)


class ScraperDataError(RuntimeError):
    """Error de datos (código inexistente, opción que no existe, etc.).

    Reintentar no lo arregla, así que no se reintenta.
    """


# Textos típicos de un sitio caído o saturado (se reintenta).
_OUTAGE_MARKERS = (
    "502 bad gateway", "503 service", "service unavailable", "gateway time-out",
    "gateway timeout", "504", "temporarily unavailable", "no se puede acceder",
    "this site can", "err_connection", "err_timed_out", "err_name_not_resolved",
)


def _get(driver, url, attempts=3):
    """Abre una URL; si no carga o muestra una página de caída, espera y reintenta."""
    last_error = None
    for attempt in range(1, attempts + 1):
        try:
            driver.get(url)
            if driver.current_url.startswith("chrome-error://"):
                raise RuntimeError("el navegador mostró una página de error")
            body = driver.execute_script(
                "return (document.body && document.body.innerText || '').slice(0, 600)"
            ).lower()
            marker = next((m for m in _OUTAGE_MARKERS if m in body and len(body) < 600), None)
            if marker:
                raise RuntimeError(f"el sitio respondió '{marker}'")
            return
        except Exception as exc:  # TimeoutException, WebDriverException, caída
            last_error = exc
            logger.warning(
                "No cargó %s (intento %d/%d): %s",
                url.split("?")[0], attempt, attempts, str(exc).splitlines()[0][:150],
            )
            if attempt < attempts:
                time.sleep(10 * attempt)
    raise RuntimeError(f"No cargó {url.split('?')[0]} tras {attempts} intentos.") from last_error


def WebDriverWait(driver, timeout):
    """Espera que reintenta si la página reemplaza un elemento mientras se revisa."""
    return _SeleniumWait(
        driver,
        timeout,
        ignored_exceptions=(StaleElementReferenceException,),
    )

EVENT_1 = "productId"
EVENT_2 = "productCodeId"


def _find_control_by_label(driver, label, timeout=15, include_hidden_selects=False):
    """Busca el input/select visible que sigue a una etiqueta del formulario.

    La comparación ignora tildes, mayúsculas, los dos puntos finales y la
    diferencia entre 'N°' y 'Nº'.
    """
    target = _norm(label).rstrip(":").strip()
    # Prefiltro en XPath por la última palabra para no revisar toda la página.
    key_word = label.split()[-1].replace("'", "")
    xpath = (
        "//*[self::label or self::span or self::div]"
        f"[contains(normalize-space(.), '{key_word}')]"
        "[string-length(normalize-space(.)) < 80]"
    )

    controls_xpath = ".//*[self::input or self::textarea or self::select]"

    def usable(el):
        # Un <select> oculto bajo un desplegable dibujado (tipo select2) sirve igual.
        if include_hidden_selects and el.tag_name.lower() == "select":
            return True
        return el.is_displayed() and el.get_attribute("type") != "hidden"

    def visible(elements):
        return [el for el in elements if usable(el)]

    def control_for(label_element):
        # 1) <label for="id">: la relación explícita con su campo.
        for_id = label_element.get_attribute("for")
        if for_id:
            found = visible(current_driver_ref[0].find_elements(By.ID, for_id))
            if found:
                return found[0]
        # 2) El elemento envuelve a su propio campo (div con etiqueta + input).
        inner = visible(label_element.find_elements(By.XPATH, controls_xpath))
        if len(inner) == 1:
            return inner[0]
        # 3) Etiqueta y campo comparten el mismo contenedor.
        parent = label_element.find_elements(By.XPATH, "./..")
        if parent:
            siblings = visible(parent[0].find_elements(By.XPATH, controls_xpath))
            if len(siblings) == 1:
                return siblings[0]
        # 4) Último recurso: el primer campo que sigue a la etiqueta.
        following = label_element.find_elements(
            By.XPATH,
            "following::*[self::input or self::textarea or self::select][1]",
        )
        if following and usable(following[0]):
            return following[0]
        return None

    current_driver_ref = [driver]

    def find_control(current_driver):
        current_driver_ref[0] = current_driver
        candidates = [
            el
            for el in current_driver.find_elements(By.XPATH, xpath)
            if _norm(el.text).rstrip(":").strip() == target and el.is_displayed()
        ]
        # Primero las <label> reales; los div/span pueden ser contenedores.
        candidates.sort(key=lambda el: el.tag_name.lower() != "label")
        for label_element in candidates:
            control = control_for(label_element)
            if control is not None:
                logger.info(
                    "Campo para '%s': <%s id=%r name=%r>",
                    label,
                    control.tag_name,
                    control.get_attribute("id"),
                    control.get_attribute("name"),
                )
                return control

        return False

    try:
        return WebDriverWait(driver, timeout).until(find_control)
    except TimeoutException as exc:
        raise RuntimeError(
            f"No encontré un control visible junto a la etiqueta '{label}'."
        ) from exc


def _fill_text(driver, label, value):
    if value is None:
        raise ValueError(f"El payload no trae un valor para '{label}'.")

    control = _find_control_by_label(driver, label)
    if not control.is_enabled():
        raise RuntimeError(f"El campo '{label}' está deshabilitado.")

    text = str(value)

    # Algunos formularios usan un input HTML de tipo date, que requiere AAAA-MM-DD.
    if control.get_attribute("type") == "date":
        text = datetime.strptime(text, "%d/%m/%Y").strftime("%Y-%m-%d")

    # Los campos con calendario suelen ser de solo lectura: se carga por JS.
    if control.get_attribute("readonly") is not None:
        driver.execute_script(_JS_SET_VALUE, control, text)
    else:
        try:
            control.clear()
            control.send_keys(text)
        except InvalidElementStateException:
            driver.execute_script(_JS_SET_VALUE, control, text)

    # Algunos campos (máscaras numéricas) no aceptan el tipeo: se carga directo.
    if (control.get_attribute("value") or "") != text:
        logger.info("El tipeo no quedó en '%s'; se carga directo.", label)
        driver.execute_script(_JS_SET_VALUE, control, text)

    logger.info(
        "Campo '%s' cargado. valor=%r", label, control.get_attribute("value")
    )


# Carga un valor y avisa al portal (y a widgets jQuery como calendarios o select2).
_JS_SET_VALUE = r"""
const el = arguments[0], value = arguments[1];
el.value = value;
el.dispatchEvent(new Event('input', {bubbles: true}));
el.dispatchEvent(new Event('change', {bubbles: true}));
if (window.jQuery) { window.jQuery(el).trigger('change'); }
el.dispatchEvent(new Event('blur', {bubbles: true}));
return el.value;
"""

# Describe todos los campos del formulario abierto, para diagnóstico.
_JS_DESCRIBE_FORM = r"""
return Array.from(document.querySelectorAll('input, select, textarea'))
  .filter(el => el.type !== 'hidden' || el.tagName === 'SELECT')
  .map(el => ({
    tag: el.tagName.toLowerCase(), id: el.id, name: el.name, type: el.type,
    readonly: el.readOnly, disabled: el.disabled,
    visible: el.offsetParent !== null, value: el.value,
    options: el.tagName === 'SELECT'
      ? Array.from(el.options).slice(0, 15).map(o => o.value + '=' + (o.text || '').trim())
      : undefined
  }));
"""


def _choose_option(driver, label, matcher, wanted):
    """Elige una opción de un select.

    Algunas opciones llegan después (p. ej. Depósito, al elegir "Propio") y el
    portal puede reemplazar el select entero al cargarlas, por eso en cada
    vuelta se vuelve a buscar el select en vez de reutilizar el anterior.
    """
    seen = {"options": []}

    def try_select(_):
        control = _find_control_by_label(
            driver, label, timeout=10, include_hidden_selects=True
        )
        if control.tag_name.lower() != "select":
            raise ScraperDataError(f"'{label}' no es un select (es <{control.tag_name}>).")
        options = [
            # textContent también funciona en selects ocultos (option.text no).
            (
                option.get_attribute("value"),
                " ".join((option.get_attribute("textContent") or "").split()),
            )
            for option in Select(control).options
        ]
        seen["options"] = options
        match = next((opt for opt in options if matcher(opt)), None)
        if match is None:
            return False
        if control.is_displayed():
            Select(control).select_by_value(match[0])
        else:  # select oculto bajo un desplegable dibujado (tipo select2)
            driver.execute_script(_JS_SET_VALUE, control, match[0])
        return match

    # Si el select se reemplaza a mitad de camino (stale), la espera reintenta.
    try:
        match = WebDriverWait(driver, 30).until(try_select)
    except TimeoutException as exc:
        raise ScraperDataError(
            f"'{label}' no tiene la opción {wanted!r}. Opciones: "
            + "; ".join(f"{v}={t}" for v, t in seen["options"][:15])
        ) from exc
    logger.info("Opción elegida en '%s': %s=%s", label, match[0], match[1])


def _select_by_value(driver, label, value):
    if value is None:
        raise ValueError(f"El payload no trae un valor para '{label}'.")
    value = str(value)
    _choose_option(driver, label, lambda opt: opt[0] == value, value)


def _select_by_text(driver, label, visible_text):
    target = _norm(visible_text)
    _choose_option(driver, label, lambda opt: _norm(opt[1]) == target, visible_text)


def fill_importacion_form(driver, event_type, payload):
    """
    Llena el formulario de importación que ya está abierto.
    No pulsa 'Declarar Importación'.

    Intenta todos los campos aunque alguno falle, y al final informa juntos
    los campos con problemas.
    """
    if event_type not in {EVENT_1, EVENT_2}:
        raise ValueError(f"Tipo de evento no válido: {event_type!r}")

    logger.info("Campos del formulario: %s", driver.execute_script(_JS_DESCRIBE_FORM))

    deposit_label = "Depósito" if event_type == EVENT_1 else "Depósito de Ingreso"
    steps = [
        ("Fecha de Importación", _fill_text, payload.get("importationDate")),
        ("Número de Lote", _fill_text, payload.get("batchId")),
        ("Fecha de Elaboración", _fill_text, payload.get("elaborationDate")),
        ("Fecha de Vencimiento", _fill_text, payload.get("expirationDate")),
        # Según confirmaste, el depósito es propio.
        ("Depósito Propio/Externo", _select_by_text, "Propio"),
        (deposit_label, _select_by_value, payload.get("depositId")),
    ]
    if event_type == EVENT_1:
        steps += [
            ("Cantidad a Importar", _fill_text, payload.get("amount")),
            ("Unidad (Kgs/Lts)", _select_by_value, payload.get("unitId")),
        ]
    else:
        # En el Evento 2, amount representa cantidad de envases.
        steps.append(
            ("Cantidad de Envases a Importar", _fill_text, payload.get("amount"))
        )

    problems, only_data_errors = [], True
    for label, action, value in steps:
        try:
            action(driver, label, value)
        except Exception as exc:  # se sigue con el resto para informar todo junto
            logger.warning("No se pudo cargar '%s': %s", label, exc)
            problems.append(f"{label}: {str(exc).splitlines()[0][:200]}")
            only_data_errors &= isinstance(exc, (ScraperDataError, ValueError))

    if problems:
        error_cls = ScraperDataError if only_data_errors else RuntimeError
        raise error_cls("Formulario incompleto. " + " | ".join(problems))

    logger.info(
        "Formulario completado sin declarar la importación. event_type=%s",
        event_type,
    )

    return {
        "event_type": event_type,
        "form_filled": True,
        "submitted": False,
    }

def _norm(text):
    """Texto sin tildes, sin mayúsculas y con espacios simples ('Gestión' == 'gestion')."""
    text = str(text or "").replace("°", "o")  # 'N°' == 'Nº'
    text = unicodedata.normalize("NFKD", text)
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    return " ".join(text.split()).casefold()


def _find_visible_text(driver, text, contains=False, scope_xpath=""):
    target = _norm(text)
    xpath = scope_xpath + (
        "//*[self::button or self::a or @role='button' or @role='option' "
        "or self::li or self::input[@type='submit' or @type='button']]"
    )

    for element in driver.find_elements(By.XPATH, xpath):
        if not element.is_displayed() or not element.is_enabled():
            continue
        visible_text = _norm(element.text or element.get_attribute("value"))
        matched = target in visible_text if contains else target == visible_text
        if matched:
            return element

    return False


def _click_visible_text(driver, text, timeout=20, contains=False, scope_xpath=""):
    def find_and_click(current):
        element = _find_visible_text(current, text, contains, scope_xpath)
        if element:
            element.click()  # si queda obsoleto al hacer clic, la espera reintenta
        return element

    return WebDriverWait(driver, timeout).until(find_and_click)


def _normalized_digits(value):
    return re.sub(r"\D", "", str(value or ""))


def _find_gleba_company_option(driver, cuit_digits):
    xpath = (
        "//*[@role='option'] | //option | //li | //button | //a | //div"
    )
    matches = []
    for element in driver.find_elements(By.XPATH, xpath):
        if not element.is_displayed() or not element.is_enabled():
            continue
        label = " ".join((element.text or "").split())
        if not label or len(label) > 180:
            continue
        digits = _normalized_digits(label)
        if (cuit_digits and cuit_digits in digits) or "RS:GLEBA" in label.upper():
            matches.append(element)

    if not matches:
        return False

    # Prefer the smallest visible node so Selenium clicks the option itself,
    # rather than a containing panel with the same text.
    return min(matches, key=lambda item: len(" ".join(item.text.split())))


# Elige la opción en el <select> real aunque esté oculto (desplegables tipo
# select2 dibujan una caja encima) y avisa al widget con el evento 'change'.
_JS_SELECT_COMPANY = r"""
const cuit = arguments[0];
const digits = s => (s || '').replace(/\D/g, '');
for (const sel of document.querySelectorAll('select')) {
  for (const opt of sel.options) {
    const text = (opt.text || '').replace(/\s+/g, ' ').trim();
    if (digits(text).includes(cuit) || text.toUpperCase().includes('RS:GLEBA')) {
      sel.value = opt.value;
      opt.selected = true;
      sel.dispatchEvent(new Event('input', {bubbles: true}));
      sel.dispatchEvent(new Event('change', {bubbles: true}));
      if (window.jQuery) { window.jQuery(sel).val(opt.value).trigger('change'); }
      return {text: text, value: opt.value, id: sel.id, name: sel.name,
              visible: sel.offsetParent !== null};
    }
  }
}
return false;
"""

_JS_DESCRIBE_SELECTS = """
return Array.from(document.querySelectorAll('select')).map(s => ({
  id: s.id, name: s.name, cls: s.className, visible: s.offsetParent !== null,
  options: Array.from(s.options).map(o => (o.text || '').trim()).slice(0, 10)
}));
"""


def _select_company_with_widget(driver, cuit_digits, timeout):
    """Plan B: abre la caja visible, escribe GLEBA en el buscador y elige la opción."""
    box = WebDriverWait(driver, timeout).until(
        lambda current: next(
            (
                el
                for el in current.find_elements(
                    By.XPATH,
                    "//*[normalize-space(.)='Seleccione uno por favor']",
                )
                if el.is_displayed()
            ),
            False,
        )
    )
    box.click()

    for search in driver.find_elements(By.XPATH, "//input[not(@type='hidden')]"):
        if search.is_displayed() and search.is_enabled():
            search.send_keys("GLEBA")
            break

    option = WebDriverWait(driver, timeout).until(
        lambda current: _find_gleba_company_option(current, cuit_digits)
    )
    option.click()


def _select_represented_company(driver, cuit, timeout=45):
    cuit_digits = _normalized_digits(cuit)
    if not cuit_digits:
        raise ValueError("El payload no contiene un CUIT para elegir la empresa.")

    WebDriverWait(driver, timeout).until(
        lambda current: "showSelectCompany" in current.current_url
        or bool(current.find_elements(
            By.XPATH,
            "//*[contains(normalize-space(.), 'Cuit Representado (Empresa)')]",
        ))
    )

    try:
        # Las opciones pueden cargarse un momento después de la página.
        chosen = WebDriverWait(driver, 20).until(
            lambda current: current.execute_script(_JS_SELECT_COMPANY, cuit_digits)
        )
        logger.info(
            "Empresa elegida en el select. opcion=%s select_id=%s visible=%s",
            chosen.get("text"),
            chosen.get("id") or chosen.get("name"),
            chosen.get("visible"),
        )
    except TimeoutException:
        logger.warning(
            "No hubo un <select> con la opción de GLEBA; se usa el desplegable visible. "
            "selects=%s",
            driver.execute_script(_JS_DESCRIBE_SELECTS),
        )
        try:
            _select_company_with_widget(driver, cuit_digits, timeout)
        except TimeoutException as exc:
            raise RuntimeError(
                "No pude elegir la empresa GLEBA en 'Cuit Representado (Empresa)'. "
                f"url={driver.current_url.split('?')[0]}"
            ) from exc

    logger.info("Empresa representada RS:GLEBA seleccionada por CUIT.")
    _click_visible_text(driver, "Ingresar", timeout=timeout, contains=True)
    WebDriverWait(driver, timeout).until(
        lambda current: "defaultAction" in current.current_url
        or bool(_find_visible_text(current, "Gestion", contains=True))
    )
    logger.info("Se ingresó a TrazaAgro y cargó el panel principal.")


PORTAL_URL = "https://portalcf.cloud.afip.gob.ar/portal/app/"
SENASA_IMPORT_AI_URL = (
    "https://aps2.senasa.gov.ar/agrotraza/src/app/?action=showImportAI"
)
SENASA_IMPORT_FP_URL = (
    "https://aps2.senasa.gov.ar/agrotraza/src/app/?action=showImportFP"
)


def _switch_to_new_tab(driver, previous_handles, timeout=20):
    """TrazaAgro puede abrirse en una pestaña nueva; si pasa, se cambia a ella."""
    try:
        WebDriverWait(driver, timeout).until(
            lambda current: len(current.window_handles) > len(previous_handles)
            or "senasa.gov.ar" in current.current_url
        )
    except TimeoutException:
        logger.warning("TrazaAgro no abrió pestaña nueva ni cambió la URL.")
        return

    new_handles = [h for h in driver.window_handles if h not in previous_handles]
    if new_handles:
        driver.switch_to.window(new_handles[-1])
        logger.info("Cambiado a la pestaña nueva de TrazaAgro.")


def _open_trazaagro(driver):
    """Clic en TrazaAgro ('Más utilizados'); plan B: buscarlo en buscadorInput."""
    _get(driver, PORTAL_URL)
    WebDriverWait(driver, 30).until(
        EC.presence_of_element_located((By.TAG_NAME, "body"))
    )

    previous_handles = list(driver.window_handles)
    try:
        _click_visible_text(driver, "TrazaAgro", timeout=60, contains=True)
    except TimeoutException:
        logger.warning(
            "TrazaAgro no estaba visible en 'Más utilizados'; se usa buscadorInput."
        )
        search_box = WebDriverWait(driver, 30).until(
            EC.element_to_be_clickable((By.ID, "buscadorInput"))
        )
        search_box.clear()
        search_box.send_keys("TrazaAgro")
        try:
            _click_visible_text(driver, "TrazaAgro", timeout=60, contains=True)
        except TimeoutException:
            logger.exception(
                "No apareció TrazaAgro en el portal. title=%s url=%s",
                driver.title,
                driver.current_url.split("?")[0],
            )
            raise

    _switch_to_new_tab(driver, previous_handles)


def navigate_and_fill_importacion(driver, event_type, payload):
    """
    Espera un navegador autenticado, navega hasta el formulario,
    lo completa y se detiene sin declarar la importación.
    """
    from selenium.webdriver.common.keys import Keys

    if event_type not in {EVENT_1, EVENT_2}:
        raise ValueError(f"Tipo de evento no válido: {event_type!r}")

    # Cód Senasa del monitor SAP. Confirmado en el portal:
    #  - Evento 1 (AI): va en "Nº Registro SENASA" (ej. 2964/1).
    #  - Evento 2 (FP): va en "Código de Producto" (ej. 60625).
    if event_type == EVENT_1:
        search_label, search_value = "Nº Registro SENASA", payload.get("productId")
    else:
        search_label, search_value = "Código de Producto", payload.get("productCodeId")
    search_value = str(search_value or "").strip()
    if not search_value:
        raise ValueError(f"El payload no trae el código para '{search_label}'.")

    logger.info("Abriendo el portal de aplicaciones de ARCA.")
    _open_trazaagro(driver)

    logger.info("Se abrió TrazaAgro; seleccionando la empresa representada.")
    _select_represented_company(driver, payload.get("cuit"), timeout=60)

    if event_type == EVENT_1:
        logger.info("Abriendo Importar de Ingredientes Activos (URL directa).")
        _get(driver, SENASA_IMPORT_AI_URL)
    else:
        logger.info("Abriendo Importar de Productos Formulados (URL directa).")
        _get(driver, SENASA_IMPORT_FP_URL)

    # Solo los botones "Importar" de filas de la tabla que muestran el código
    # buscado (así no se toma un resultado viejo ni el "Importar" del menú).
    def import_buttons(current):
        buttons = []
        for row in current.find_elements(By.XPATH, "//table//tr"):
            if search_value not in row.text:
                continue
            for element in row.find_elements(
                By.XPATH, ".//*[self::button or self::a or @role='button']"
            ):
                if element.is_displayed() and _norm(element.text) == "importar":
                    buttons.append(element)
        return buttons

    # La pantalla carga primero un listado por defecto; si se escribe antes,
    # el portal reinicia el filtro y la búsqueda no se aplica.
    try:
        WebDriverWait(driver, 20).until(
            lambda current: len(current.find_elements(By.XPATH, "//table//tr")) > 1
        )
    except TimeoutException:
        logger.info("La tabla no mostró un listado inicial; se busca igual.")

    def run_search(use_enter):
        field = _find_control_by_label(driver, search_label, timeout=60)
        field.clear()
        field.send_keys(search_value)
        logger.info(
            "Campo '%s' con valor=%r.", search_label, field.get_attribute("value")
        )
        if use_enter:
            field.send_keys(Keys.ENTER)
            return
        # Solo un botón real "Buscar" (no textos del menú u otros elementos).
        for button in driver.find_elements(
            By.XPATH, "//button | //input[@type='submit' or @type='button']"
        ):
            label = button.text or button.get_attribute("value")
            if button.is_displayed() and _norm(label) == "buscar":
                button.click()
                return
        field.send_keys(Keys.ENTER)

    logger.info("Buscando '%s' = %s.", search_label, search_value)
    run_search(use_enter=False)
    try:
        buttons = WebDriverWait(driver, 25).until(import_buttons)
    except TimeoutException:
        logger.warning("La búsqueda no se aplicó en 25 s; se reintenta con Enter.")
        buttons = []

    try:
        if not buttons:
            run_search(use_enter=True)
            buttons = WebDriverWait(driver, 40).until(import_buttons)
    except TimeoutException as exc:
        # Diagnóstico: qué mostró realmente el portal (aviso y filas de la tabla).
        rows = [
            " ".join(row.text.split())[:150]
            for row in driver.find_elements(By.XPATH, "//table//tr")
            if row.text.strip()
        ]
        notice = next(
            (
                " ".join(el.text.split())
                for el in driver.find_elements(
                    By.XPATH, "//*[contains(normalize-space(.), 'Se encontraron')]"
                )
                if el.is_displayed() and len(el.text) < 120
            ),
            "",
        )
        logger.warning(
            "Búsqueda sin coincidencias. aviso=%r filas=%d primeras=%s",
            notice,
            len(rows),
            rows[:4],
        )
        raise ScraperDataError(
            f"SENASA no devolvió resultados para '{search_label}' = {search_value}."
            + (f" Portal: {notice}" if notice else "")
        ) from exc

    if len(buttons) > 1:
        # Varias plantas/países para el mismo código: no se elige a ciegas.
        raise ScraperDataError(
            f"SENASA devolvió {len(buttons)} resultados para '{search_label}' = "
            f"{search_value}; falta el criterio para elegir la fila correcta."
        )

    logger.info("Un resultado encontrado; abriendo Importar.")
    buttons[0].click()

    logger.info("Esperando el formulario de declaración.")
    _find_control_by_label(driver, "Fecha de Importación", timeout=60)

    return fill_importacion_form(driver, event_type, payload)


def _get_login_credentials():
    vault_url = get_optional_env("KEY-VAULT-URL")

    if vault_url:
        key_vault = KeyVaultClient(vault_url=vault_url)
        return (
            key_vault.get_secret("ARCA-CUIT"),
            key_vault.get_secret("ARCA-PASSWORD"),
        )

    cuit = get_optional_env("CUIT")
    password = get_optional_env("AFIP_CLAVE")

    if not cuit or not password:
        raise RuntimeError(
            "Faltan credenciales: configura KEY-VAULT-URL o "
            "las variables CUIT y AFIP_CLAVE."
        )

    return cuit, password


# Mensaje confirmado en el portal al declarar con éxito.
SUCCESS_MESSAGE = "Operación realizada correctamente"


def _visible_notice(driver):
    """Texto del aviso emergente del portal (éxito o error), si hay uno visible."""
    xpath = (
        "//*[@role='alert' or contains(@class,'toast') or contains(@class,'notif')"
        " or contains(@class,'alert') or contains(@class,'swal')]"
    )
    texts = []
    for element in driver.find_elements(By.XPATH, xpath):
        if not element.is_displayed():
            continue
        text = " ".join((element.text or "").split())
        if text and len(text) < 400:
            texts.append(text)
    # El más largo suele ser el contenedor completo (título + mensaje).
    return max(texts, key=len) if texts else ""


class DeclarationNotSent(RuntimeError):
    """No se llegó a pulsar 'Declarar Importación': es seguro reintentar."""


def declare_importacion(driver):
    """Pulsa 'Declarar Importación' UNA sola vez y devuelve el resultado para SAP."""
    logger.info("Pulsando 'Declarar Importación'.")
    try:
        _click_visible_text(driver, "Declarar Importación", timeout=60)
    except TimeoutException as exc:
        raise DeclarationNotSent("No apareció el botón 'Declarar Importación'.") from exc

    # Desde aquí la declaración pudo haberse enviado: NUNCA se reintenta.
    try:
        notice = WebDriverWait(driver, 90).until(lambda current: _visible_notice(current))
    except Exception:
        logger.error("Se pulsó 'Declarar Importación' pero el portal no confirmó.")
        return {
            "form_filled": True,
            "submitted": False,
            "movementId": "",
            "mensaje": (
                "ATENCIÓN: se pulsó 'Declarar Importación' pero SENASA no mostró "
                "confirmación. Verificar en Registros de Importación antes de reenviar."
            ),
        }
    logger.info("Aviso del portal tras declarar: %r", notice)

    if _norm(SUCCESS_MESSAGE) not in _norm(notice):
        return {
            "form_filled": True,
            "submitted": False,
            "movementId": "",
            "mensaje": f"SENASA rechazó la declaración: {notice}"[:500],
        }

    # SAP identifica la línea por mjahr/mblnr/posicion; no necesita el Nº Operación.
    logger.info("Declaración registrada en SENASA.")
    return {
        "form_filled": True,
        "submitted": True,
        "movementId": "",
        "mensaje": SUCCESS_MESSAGE,
    }


def _is_data_error(exc):
    """Errores que reintentar no arregla (y con la clave, podría bloquear la cuenta)."""
    if isinstance(exc, (ScraperDataError, ValueError)):
        return True
    return "credenciales incorrectas" in str(exc).lower()


def _run_once(event_type, payload, headless, login_cuit, password):
    driver = create_driver(headless=headless)
    try:
        login(driver, user=login_cuit, password=password)
        result = navigate_and_fill_importacion(
            driver=driver,
            event_type=event_type,
            payload=payload,
        )
        # Protección: solo se declara si SENASA_DECLARAR=true en el Job.
        if not env_bool("SENASA_DECLARAR", default=False):
            logger.info("SENASA_DECLARAR desactivado: no se pulsa 'Declarar Importación'.")
            return result
        return declare_importacion(driver)
    finally:
        try:
            driver.quit()
        except Exception:
            logger.warning("No se pudo cerrar el navegador.", exc_info=True)


def run_importacion_scraper(event_type, payload, headless=True):
    """Ejecuta el scraper con reintentos ante fallas técnicas (caídas, demoras).

    Cada intento abre un navegador nuevo y vuelve a entrar desde el login.
    Solo se reintenta mientras NO se haya pulsado 'Declarar Importación'.
    """
    login_cuit, password = _get_login_credentials()
    max_attempts = max(1, int(os.getenv("SCRAPER_MAX_INTENTOS", "3")))

    for attempt in range(1, max_attempts + 1):
        logger.info("Intento %d de %d.", attempt, max_attempts)
        try:
            return _run_once(event_type, payload, headless, login_cuit, password)
        except Exception as exc:
            if _is_data_error(exc) or attempt == max_attempts:
                if attempt > 1:
                    raise type(exc)(f"{exc} (tras {attempt} intentos)") from exc
                raise
            wait_s = 30 * attempt
            logger.warning(
                "Falla técnica en el intento %d: %s: %s. Reintento en %ds.",
                attempt, type(exc).__name__, str(exc).splitlines()[0][:200], wait_s,
            )
            time.sleep(wait_s)
