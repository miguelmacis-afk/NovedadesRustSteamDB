import os
import sys
import json
import time
import logging
import requests
from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright
from playwright_stealth import Stealth

BASE_URL = "https://steamdb.info"
PATCHNOTES_URL = "https://steamdb.info/app/252490/patchnotes/"
SEEN_FILE = "seen_patches.json"
DISCORD_WEBHOOK_URL = os.environ.get("DISCORD_WEBHOOK_URL")

# Configuración opcional de proxy o navegador remoto vía variables de entorno
PROXY_SERVER = os.environ.get("PROXY_SERVER")
PROXY_USERNAME = os.environ.get("PROXY_USERNAME")
PROXY_PASSWORD = os.environ.get("PROXY_PASSWORD")
PLAYWRIGHT_CDP_URL = os.environ.get("PLAYWRIGHT_CDP_URL")


def setup_logger():
    logger = logging.getLogger("steamdb_tracker")
    logger.setLevel(logging.DEBUG)
    logger.handlers.clear()

    formatter = logging.Formatter(
        "%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S"
    )

    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setLevel(logging.INFO)
    console_handler.setFormatter(formatter)

    file_handler = logging.FileHandler("scraper_debug.log", encoding="utf-8")
    file_handler.setLevel(logging.DEBUG)
    file_handler.setFormatter(formatter)

    logger.addHandler(console_handler)
    logger.addHandler(file_handler)
    return logger


log = setup_logger()


def load_seen_patches():
    if os.path.exists(SEEN_FILE):
        with open(SEEN_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            log.debug(f"Cargados {len(data)} parches previos desde {SEEN_FILE}")
            return data
    log.debug(f"{SEEN_FILE} no existe; iniciando lista vacía")
    return []


def save_seen_patches(seen_list):
    with open(SEEN_FILE, "w", encoding="utf-8") as f:
        json.dump(seen_list, f, indent=4)
    log.debug(f"Guardados {len(seen_list)} parches en {SEEN_FILE}")


def is_cloudflare_challenge(status, html, title):
    markers = [
        "Just a moment...",
        "Checking your browser",
        "Enable JavaScript and cookies to continue",
        "cf-browser-verification",
        "challenge-platform",
    ]
    haystack = f"{title}\n{html[:4000]}"
    return status in (403, 429, 503) or any(m.lower() in haystack.lower() for m in markers)


def dump_debug_artifacts(page, prefix="debug"):
    try:
        png_path = f"{prefix}.png"
        html_path = f"{prefix}.html"
        page.screenshot(path=png_path, full_page=True)
        with open(html_path, "w", encoding="utf-8") as f:
            f.write(page.content())
        log.error(f"Diagnóstico guardado en {png_path} y {html_path} | URL actual: {page.url}")
    except Exception as diag_err:
        log.warning(f"No se pudieron guardar archivos de diagnóstico: {diag_err}")


def fetch_html_with_browser(page, url, max_retries=3):
    for attempt in range(1, max_retries + 1):
        log.info(f"[Intento {attempt}/{max_retries}] Navegando a: {url}")
        try:
            response = page.goto(url, wait_until="domcontentloaded", timeout=60000)
            status = response.status if response else None
            log.debug(f"Respuesta inicial HTTP status={status}, url={page.url}")

            # Espera breve para dar margen a redirecciones o desafíos JS automáticos
            page.wait_for_timeout(5000)

            title = page.title()
            html = page.content()
            log.debug(f"Título de página: {title!r} | Longitud HTML: {len(html)} chars")

            if is_cloudflare_challenge(status, html, title):
                log.warning(
                    f"Posible bloqueo o reto de Cloudflare (HTTP {status}, título={title!r}) en intento {attempt}"
                )
                # Espera adicional por si el reto se resuelve solo
                page.wait_for_timeout(6000)
                status = response.status if response else None
                title = page.title()
                html = page.content()

                if is_cloudflare_challenge(status, html, title):
                    dump_debug_artifacts(page, prefix=f"cf_block_attempt_{attempt}")
                    if attempt < max_retries:
                        sleep_for = attempt * 8
                        log.info(f"Reintentando en {sleep_for}s...")
                        time.sleep(sleep_for)
                        continue
                    raise RuntimeError(f"Bloqueado por Cloudflare (HTTP {status}) en {url}")

            page.wait_for_selector("tr", state="attached", timeout=30000)
            row_count = page.locator("tr").count()
            log.info(f"Página cargada correctamente ({row_count} filas 'tr' detectadas)")
            return page.content()

        except Exception as exc:
            log.error(f"Fallo en intento {attempt} para {url}: {type(exc).__name__}: {exc}")
            dump_debug_artifacts(page, prefix=f"error_attempt_{attempt}")
            if attempt == max_retries:
                raise
            sleep_for = attempt * 6
            log.info(f"Esperando {sleep_for}s antes del siguiente intento...")
            time.sleep(sleep_for)


def get_official_patches(page):
    html = fetch_html_with_browser(page, PATCHNOTES_URL)
    soup = BeautifulSoup(html, "html.parser")
    official_patches = []

    all_rows = soup.find_all("tr")
    log.debug(f"Analizando {len(all_rows)} filas 'tr' en patchnotes")

    for row in all_rows:
        check_span = row.find("span", class_="patchnotes-check")
        if check_span:
            link_tag = row.find("a", href=True)
            if link_tag and "/patchnotes/" in link_tag["href"]:
                href = link_tag["href"]
                full_url = href if href.startswith("http") else f"{BASE_URL}{href}"
                title = link_tag.get_text(strip=True) or "Official Patch Notes"
                if not any(p["url"] == full_url for p in official_patches):
                    official_patches.append({"url": full_url, "title": title})

    official_patches.reverse()
    log.info(f"Parches oficiales encontrados: {len(official_patches)}")
    return official_patches


def scrape_patch_details(page, patch_url):
    html = fetch_html_with_browser(page, patch_url)
    soup = BeautifulSoup(html, "html.parser")

    header = soup.find("h1")
    title = header.get_text(strip=True) if header else "Actualización de Rust"

    content_div = soup.find("div", class_="patchnotes-body") or soup.find("div", id="patchnotes")
    if content_div:
        lines = [line.strip() for line in content_div.get_text(separator="\n").splitlines() if line.strip()]
        body_text = "\n".join(lines)
        log.debug(f"Extraídas {len(lines)} líneas de detalle para {patch_url}")
    else:
        log.warning(f"No se encontró div 'patchnotes-body' ni 'patchnotes' en {patch_url}")
        body_text = "No se pudo extraer el cuerpo del texto automáticamente. Revisa el enlace."

    return title, body_text


def send_to_discord(title, url, content):
    if not DISCORD_WEBHOOK_URL:
        raise ValueError("La variable de entorno DISCORD_WEBHOOK_URL no está configurada.")

    max_length = 3900
    chunks = [content[i:i + max_length] for i in range(0, len(content), max_length)]
    log.info(f"Enviando a Discord '{title}' en {len(chunks)} bloque(s)")

    for index, chunk in enumerate(chunks):
        embed_title = title if index == 0 else f"{title} (Parte {index + 1})"
        payload = {
            "username": "Rust Patch Tracker",
            "embeds": [
                {
                    "title": embed_title[:256],
                    "url": url,
                    "description": chunk,
                    "color": 13451560,
                    "footer": {"text": "Fuente: SteamDB Official Patch Notes"}
                }
            ]
        }
        res = requests.post(DISCORD_WEBHOOK_URL, json=payload, timeout=20)
        log.debug(f"Discord webhook bloque {index + 1}/{len(chunks)} -> HTTP {res.status_code}")
        res.raise_for_status()
        time.sleep(1.5)


def build_proxy_config():
    if not PROXY_SERVER:
        return None
    proxy = {"server": PROXY_SERVER}
    if PROXY_USERNAME:
        proxy["username"] = PROXY_USERNAME
    if PROXY_PASSWORD:
        proxy["password"] = PROXY_PASSWORD
    log.info(f"Usando proxy configurado: {PROXY_SERVER}")
    return proxy


def main():
    log.info("Inicio de ejecución del tracker de SteamDB")
    seen_patches = load_seen_patches()
    new_patches_found = False

    try:
        with Stealth().use_sync(sync_playwright()) as p:
            proxy_cfg = build_proxy_config()

            if PLAYWRIGHT_CDP_URL:
                log.info(f"Conectando a navegador remoto vía CDP: {PLAYWRIGHT_CDP_URL}")
                browser = p.chromium.connect_over_cdp(PLAYWRIGHT_CDP_URL)
                context = browser.contexts[0] if browser.contexts else browser.new_context(
                    viewport={"width": 1366, "height": 768}
                )
            else:
                launch_kwargs = {
                    "headless": True,
                    "args": [
                        "--disable-blink-features=AutomationControlled",
                        "--no-sandbox",
                        "--disable-dev-shm-usage",
                    ],
                }
                if proxy_cfg:
                    launch_kwargs["proxy"] = proxy_cfg

                log.info("Lanzando Chromium en modo headless=True")
                browser = p.chromium.launch(**launch_kwargs)
                context = browser.new_context(
                    viewport={"width": 1366, "height": 768},
                    locale="en-US",
                    user_agent=(
                        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) "
                        "Chrome/131.0.0.0 Safari/537.36"
                    ),
                )

            page = context.new_page()
            patches = get_official_patches(page)

            for patch in patches:
                url = patch["url"]
                if url not in seen_patches:
                    log.info(f"Nuevo parche oficial detectado: {url}")
                    time.sleep(3)
                    title, details = scrape_patch_details(page, url)
                    send_to_discord(title, url, details)

                    seen_patches.append(url)
                    save_seen_patches(seen_patches)
                    new_patches_found = True
                    log.info(f"Parche enviado y guardado: {url}")
                else:
                    log.debug(f"Parche ya visto, se omite: {url}")

            browser.close()
            log.info("Navegador cerrado limpiamente")

    except Exception as e:
        log.exception(f"Error crítico durante el scraping: {e}")
        return

    if not new_patches_found:
        log.info("No hay parches oficiales nuevos.")
    log.info("Fin de ejecución")


if __name__ == "__main__":
    main()
