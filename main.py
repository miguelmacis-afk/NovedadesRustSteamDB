import os
import json
import time
import cloudscraper
import requests
from bs4 import BeautifulSoup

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


def create_scraper():
    return cloudscraper.create_scraper(
        browser={"browser": "chrome", "platform": "windows", "desktop": True}
    )


def get_official_patches(scraper):
    print(f"Consultando {PATCHNOTES_URL}...")
    response = scraper.get(PATCHNOTES_URL)
    response.raise_for_status()

    soup = BeautifulSoup(response.text, "html.parser")
    official_patches = []

    # Buscamos todas las filas de parches que contengan el span específico
    rows = soup.find_all("tr")
    for row in rows:
        check_span = row.find("span", class_="patchnotes-check")
        if check_span:
            # Buscamos el enlace al parche dentro de esa misma fila
            link_tag = row.find("a", href=True)
            if link_tag and "/patchnotes/" in link_tag["href"]:
                href = link_tag["href"]
                full_url = href if href.startswith("http") else f"{BASE_URL}{href}"
                title = link_tag.get_text(strip=True) or "Official Patch Notes"
                
                # Evitar duplicados en la misma pasada
                if not any(p["url"] == full_url for p in official_patches):
                    official_patches.append({"url": full_url, "title": title})

    # Invertimos para procesar de más antiguo a más reciente
    official_patches.reverse()
    return official_patches


def scrape_patch_details(scraper, patch_url):
    print(f"Extrayendo detalles de: {patch_url}")
    response = scraper.get(patch_url)
    response.raise_for_status()

    soup = BeautifulSoup(response.text, "html.parser")

    # Título del parche
    header = soup.find("h1")
    title = header.get_text(strip=True) if header else "Actualización de Rust"

    # Contenido de las notas del parche en SteamDB
    content_div = soup.find("div", class_="patchnotes-body") or soup.find("div", id="patchnotes")
    
    if content_div:
        # Limpiamos saltos de línea excesivos manteniendo estructura legible
        lines = [line.strip() for line in content_div.get_text(separator="\n").splitlines() if line.strip()]
        body_text = "\n".join(lines)
    else:
        body_text = "No se pudo extraer el cuerpo del texto automáticamente. Revisa el enlace."

    return title, body_text


def send_to_discord(title, url, content):
    if not DISCORD_WEBHOOK_URL:
        raise ValueError("La variable de entorno DISCORD_WEBHOOK_URL no está configurada.")

    # Discord tiene un límite de 4096 caracteres para la descripción de un Embed.
    # Si el parche es muy largo, lo dividimos en varios mensajes o lo truncamos limpiamente.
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
                    "color": 13451560,  # Color naranja estilo Rust (#CD412B)
                    "footer": {"text": "Fuente: SteamDB Official Patch Notes"}
                }
            ]
        }

        res = requests.post(DISCORD_WEBHOOK_URL, json=payload)
        res.raise_for_status()
        time.sleep(1.5)  # Evitar rate limit de Discord


def main():
    seen_patches = load_seen_patches()
    scraper = create_scraper()

    try:
        patches = get_official_patches(scraper)
    except Exception as e:
        print(f"Error al obtener la lista de parches (posible bloqueo de Cloudflare): {e}")
        return

    print(f"Total de parches con check oficial encontrados: {len(patches)}")
    new_patches_found = False

    for patch in patches:
        url = patch["url"]
        if url not in seen_patches:
            print(f"Nuevo parche oficial detectado: {url}")
            try:
                time.sleep(3)  # Pausa respetuosa entre peticiones a SteamDB
                title, details = scrape_patch_details(scraper, url)
                send_to_discord(title, url, details)

                seen_patches.append(url)
                save_seen_patches(seen_patches)
                new_patches_found = True
                print(f"Parche enviado y guardado: {url}")
            except Exception as e:
                print(f"Error procesando {url}: {e}")

    if not new_patches_found:
        print("No hay parches oficiales nuevos.")


if __name__ == "__main__":
    main()
