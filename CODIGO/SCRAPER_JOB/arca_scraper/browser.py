import logging
import os
import platform
import shutil
from selenium import webdriver
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.chrome.service import Service
from webdriver_manager.chrome import ChromeDriverManager

logger = logging.getLogger(__name__)


def create_driver(headless=True, download_dir=None):
    if download_dir is None:
        download_dir = os.getcwd()

    options = Options()
    options.add_experimental_option("prefs", {
        "download.default_directory": download_dir,
        "download.prompt_for_download": False,
        "download.directory_upgrade": True,
        "safebrowsing.enabled": True,
    })

    if headless:
        options.add_argument("--headless=new")

    options.add_argument("--no-sandbox")
    options.add_argument("--disable-setuid-sandbox")
    options.add_argument("--disable-dev-shm-usage")
    options.add_argument("--ignore-certificate-errors")
    options.add_argument("--log-level=3")
    options.add_argument("--disable-notifications")
    options.add_argument("--disable-extensions")
    options.add_argument("--disable-gpu")
    options.add_argument("--remote-debugging-port=9222")
    options.add_argument("--window-size=1920,1080")

    # En Linux, usar Chromium y su driver instalados en el contenedor.
    # En Windows, usar Chrome local y descargar el driver correspondiente.
    if platform.system() == "Linux":
        chrome_binary = (
            shutil.which("chromium")
            or shutil.which("chromium-browser")
            or shutil.which("google-chrome")
            or shutil.which("google-chrome-stable")
        )
        if not chrome_binary:
            raise RuntimeError("No se encontró Chromium ni Chrome en el contenedor.")
        options.binary_location = chrome_binary

    chromedriver_binary = shutil.which("chromedriver")
    if platform.system() == "Linux" and chromedriver_binary:
        service = Service(chromedriver_binary)
    else:
        service = Service(ChromeDriverManager().install())

    driver = webdriver.Chrome(service=service, options=options)
    # Si un sitio se cuelga, cortar a los N segundos en vez de esperar sin límite.
    driver.set_page_load_timeout(int(os.getenv("PAGE_LOAD_TIMEOUT", "90")))
    logger.info("Navegador iniciado (%s).", "headless" if headless else "visual")
    return driver