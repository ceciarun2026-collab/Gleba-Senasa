import logging
from selenium.common.exceptions import (
    NoSuchElementException,
    StaleElementReferenceException,
    TimeoutException,
)
from selenium.webdriver.common.by import By
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait

logger = logging.getLogger(__name__)

LOGIN_URL = "https://auth.afip.gob.ar/contribuyente_/login.xhtml"


def _read_error_message(driver):
    elements = driver.find_elements(By.ID, "F1:msg")
    for element in elements:
        try:
            text = element.text.strip()
        except StaleElementReferenceException:
            continue
        if text:
            return text
    return ""


def login(driver, user, password):
    # ARCA a veces tarda: se da margen amplio a cada paso del login.
    wait = WebDriverWait(driver, 40)
    driver.get(LOGIN_URL)

    try:
        cuit_input = wait.until(EC.presence_of_element_located((By.ID, "F1:username")))
        cuit_input.clear()
        cuit_input.send_keys(user)
    except TimeoutException:
        raise RuntimeError("No se encontro el campo CUIT (F1:username). La pagina puede haber cambiado.")

    try:
        driver.find_element(By.ID, "F1:btnSiguiente").click()
    except NoSuchElementException:
        raise RuntimeError("No se encontro el boton 'Siguiente' (F1:btnSiguiente).")

    try:
        password_input = wait.until(EC.element_to_be_clickable((By.ID, "F1:password")))
        password_input.clear()
        password_input.send_keys(password)
    except TimeoutException:
        raise RuntimeError("No se encontro el campo de contrasena (F1:password). El CUIT puede ser incorrecto.")

    try:
        driver.find_element(By.ID, "F1:btnIngresar").click()
    except NoSuchElementException:
        raise RuntimeError("No se encontro el boton 'Ingresar' (F1:btnIngresar).")

    try:
        error_text = WebDriverWait(
            driver,
            5,
            ignored_exceptions=(StaleElementReferenceException,),
        ).until(lambda current_driver: _read_error_message(current_driver) or False)
        if "Clave o usuario incorrecto" in error_text:
            raise RuntimeError("Credenciales incorrectas: el portal reporto 'Clave o usuario incorrecto'.")
    except TimeoutException:
        pass  # El mensaje no aparecio: continuar con el flujo normal

    try:
        wait.until(EC.presence_of_element_located((By.TAG_NAME, "body")))
    except TimeoutException:
        raise RuntimeError("El dashboard no cargo despues del login.")

    logger.info("Login exitoso.")
