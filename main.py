import os
import json
import time
import requests
from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright
from playwright_stealth import Stealth

BASE_URL = "https://steamdb.info"
PATCHNOTES_URL = "https://steamdb.info/app/252490/patchnotes/"
SEEN_FILE = "seen_patches.json"
DISCORD_WEBHOOK_URL = os.environ.get("DISCORD_WEBHOOK_URL")


def load_seen_patches():
    if os.path.exists(SEEN_FILE):
        with open(SEEN_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    return []


def save_seen_patches(seen_list):
    with open(SEEN_FILE, "w", encoding="utf-8") as f:
        json.dump(seen_list, f, indent=4)


def fetch_html_with_browser(page, url):
    print(f"Cargando en navegador: {url}...")
    response = page.goto(url, wait_until="domcontentloaded", timeout=60000)
    status = response.status if response else None

    # Espera breve para dar margen a redirecciones o retos de Cloudflare
    page.wait_for_timeout(4000)
    html = page.content()

    if status == 403 or "Just a moment..." in html or "Enable JavaScript and cookies to continue" in html:
        page.screenshot(path="cloudflare_block.png")
        raise RuntimeError(f"Bloqueado por Cloudflare (HTTP {status}) en {url}. Captura guardada en cloudflare_block.png")

    try:
        page.wait_for_selector("tr", state="attached", timeout=30000)
    except Exception:
        page.screenshot(path="timeout_debug.png")
        with open("timeout_debug.html", "w", encoding="utf-8") as f:
            f.write(html)
        raise

    return page.content()

def get_official_patches(page):
    html = fetch_html_with_browser(page, PATCHNOTES_URL)
    soup = BeautifulSoup(html, "html.parser")
    official_patches = []

    for row in soup.find_all("tr"):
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
    else:
        body_text = "No se pudo extraer el cuerpo del texto automáticamente. Revisa el enlace."

    return title, body_text


def send_to_discord(title, url, content):
    if not DISCORD_WEBHOOK_URL:
        raise ValueError("La variable de entorno DISCORD_WEBHOOK_URL no está configurada.")

    max_length = 3900
    chunks = [content[i:i + max_length] for i in range(0, len(content), max_length)]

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
        res.raise_for_status()
        time.sleep(1.5)


def main():
    seen_patches = load_seen_patches()
    new_patches_found = False

    try:
        with Stealth().use_sync(sync_playwright()) as p:
            browser = p.chromium.launch(
                headless=True,
                args=["--disable-blink-features=AutomationControlled"]
            )
            context = browser.new_context(
                viewport={"width": 1366, "height": 768},
                user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            )
            page = context.new_page()

            patches = get_official_patches(page)
            print(f"Total de parches con check oficial encontrados: {len(patches)}")

            for patch in patches:
                url = patch["url"]
                if url not in seen_patches:
                    print(f"Nuevo parche oficial detectado: {url}")
                    time.sleep(3)
                    title, details = scrape_patch_details(page, url)
                    send_to_discord(title, url, details)

                    seen_patches.append(url)
                    save_seen_patches(seen_patches)
                    new_patches_found = True
                    print(f"Parche enviado y guardado: {url}")

            browser.close()

    except Exception as e:
        print(f"Error durante el scraping: {e}")
        return

    if not new_patches_found:
        print("No hay parches oficiales nuevos.")


if __name__ == "__main__":
    main()
