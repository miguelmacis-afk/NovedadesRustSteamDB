import os
import re
import sys
import html
import json
import time
import logging
import requests

STEAM_NEWS_URL = "https://api.steampowered.com/ISteamNews/GetNewsForApp/v2/"
STEAM_CLAN_IMAGE_CDN = "https://clan.fastly.steamstatic.com/images"
APP_ID = 252490
SEEN_FILE = "seen_patches.json"
DISCORD_WEBHOOK_URL = os.environ.get("DISCORD_WEBHOOK_URL")


def setup_logger():
    logger = logging.getLogger("rust_news_tracker")
    logger.setLevel(logging.DEBUG)
    logger.handlers.clear()

    formatter = logging.Formatter(
        "%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S"
    )

    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setLevel(logging.INFO)
    console_handler.setFormatter(formatter)

    file_handler = logging.FileHandler("news_tracker.log", encoding="utf-8")
    file_handler.setLevel(logging.DEBUG)
    file_handler.setFormatter(formatter)

    logger.addHandler(console_handler)
    logger.addHandler(file_handler)
    return logger


log = setup_logger()


def load_seen_ids():
    if os.path.exists(SEEN_FILE):
        with open(SEEN_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            log.debug(f"Cargados {len(data)} identificadores previos desde {SEEN_FILE}")
            return [str(item) for item in data]
    log.debug(f"{SEEN_FILE} no existe; iniciando lista vacía")
    return []


def save_seen_ids(seen_list):
    with open(SEEN_FILE, "w", encoding="utf-8") as f:
        json.dump(seen_list, f, indent=4)
    log.debug(f"Guardados {len(seen_list)} identificadores en {SEEN_FILE}")


def extract_and_clean_steam_content(raw_text):
    """
    Limpia el formato BBCode/HTML de Steam y extrae las URLs de imágenes
    en orden de aparición sin duplicados.
    """
    if not raw_text:
        return "Sin contenido disponible.", []

    text = html.unescape(raw_text)
    # Normaliza espacios duros (\xa0) y saltos de línea
    text = text.replace("\xa0", " ").replace("\r\n", "\n").replace("\r", "\n")

    image_urls = []

    def add_image(url):
        clean_url = url.strip()
        if clean_url.startswith("http") and clean_url not in image_urls:
            image_urls.append(clean_url)

    # 1. Extraer y eliminar imágenes en formato [img]...[/img]
    def replace_img_tag(match):
        inner = match.group(1).strip()
        inner = inner.replace("{STEAM_CLAN_IMAGE}", STEAM_CLAN_IMAGE_CDN)
        add_image(inner)
        return "\n"

    text = re.sub(r"\[img[^\]]*\](.*?)\[/img\]", replace_img_tag, text, flags=re.DOTALL | re.IGNORECASE)

    # 2. Extraer y eliminar rutas sueltas {STEAM_CLAN_IMAGE}/...
    def replace_clan_image(match):
        full_url = f"{STEAM_CLAN_IMAGE_CDN}/{match.group(1).strip()}"
        add_image(full_url)
        return "\n"

    text = re.sub(r"\{STEAM_CLAN_IMAGE\}/([^\s\]\"'<>\n]+)", replace_clan_image, text)

    # 3. Limpiar otras variables internas de Steam si quedaran
    text = re.sub(r"\{STEAM_CLAN_[A-Z0-9_]+\}/[^\s\n]+", "", text)

    # 4. Convertir enlaces [url=...]texto[/url] a Markdown [texto](url)
    def replace_url_tag(match):
        url = match.group(1).strip().strip('"').strip("'")
        label = re.sub(r"\[/?[^\]]+\]", "", match.group(2)).strip()
        if not label or label == url:
            return url
        return f"[{label}]({url})"

    text = re.sub(r"\[url=([^\]]+)\](.*?)\[/url\]", replace_url_tag, text, flags=re.DOTALL | re.IGNORECASE)

    # Limpiar paréntesis con comillas alrededor de URLs como ("https://...")
    text = re.sub(r'\(\s*["\'](https?://[^"\'\s)]+)["\']\s*\)', r"(\1)", text)

    # 5. Convertir encabezados [h1], [h2], [h3] y negritas [b] a Markdown
    text = re.sub(r"\[h[1-3][^\]]*\](.*?)\[/h[1-3]\]", r"\n**\1**\n", text, flags=re.DOTALL | re.IGNORECASE)
    text = re.sub(r"\[b\](.*?)\[/b\]", r"**\1**", text, flags=re.DOTALL | re.IGNORECASE)
    text = re.sub(r"\[i\](.*?)\[/i\]", r"*\1*", text, flags=re.DOTALL | re.IGNORECASE)

    # 6. Convertir etiquetas de párrafo [p], [p align="..."], [/p] en saltos de línea
    text = re.sub(r"\[/?p(?:\s+[^\]]*)?\]", "\n", text, flags=re.IGNORECASE)

    # 7. Formatear elementos de lista [*]
    text = re.sub(r"\[\*\]", "• ", text, flags=re.IGNORECASE)

    # 8. Eliminar cualquier otra etiqueta BBCode restante ([list], [quote], [code], [u], [s], [hr], etc.)
    text = re.sub(
        r"\[/?(?:u|s|code|quote|list|spoiler|strike|noparse|hr|table|tr|td|th|previewyoutube)(?:[^\]]*)\]",
        "\n",
        text,
        flags=re.IGNORECASE,
    )

    # 9. Limpiar líneas, detectar títulos en MAYÚSCULAS y evitar líneas vacías múltiples
    cleaned_lines = []
    for raw_line in text.splitlines():
        line = re.sub(r"[ \t]+", " ", raw_line).strip()
        if not line:
            continue
        # Si la línea es un encabezado corto en MAYÚSCULAS (ej. "BLUEPRINT REWORK"), ponerlo en negrita
        if (
            len(line) <= 65
            and line.isupper()
            and any(c.isalpha() for c in line)
            and not line.startswith("http")
            and not line.startswith("**")
        ):
            line = f"\n**{line}**"
        cleaned_lines.append(line)

    final_text = "\n".join(cleaned_lines)
    final_text = re.sub(r"\n{3,}", "\n\n", final_text).strip()

    return (final_text or "Sin contenido de texto en el anuncio."), image_urls


def split_text_at_sentence(text, max_length=3800):
    """
    Divide el texto en bloques sin superar max_length, cortando siempre
    después de un punto ('.') o salto de línea para mantener frases completas.
    """
    if len(text) <= max_length:
        return [text]

    chunks = []
    remaining = text.strip()

    while len(remaining) > max_length:
        window = remaining[:max_length]

        # 1. Buscar el último punto seguido de espacio, salto de línea o cierre de paréntesis/comillas
        sentence_breaks = [
            m.end() for m in re.finditer(r'\.(?:["\'\)\]]*)(?=\s|$)', window)
        ]
        # Evitar cortar en la primera línea si hay más texto disponible
        valid_breaks = [pos for pos in sentence_breaks if pos > int(max_length * 0.25)]

        if valid_breaks:
            cut_pos = valid_breaks[-1]
        else:
            # 2. Si no hay punto adecuado, buscar el último salto de línea
            nl_pos = window.rfind("\n")
            if nl_pos > int(max_length * 0.25):
                cut_pos = nl_pos + 1
            else:
                # 3. Último recurso: cortar en el último espacio
                sp_pos = window.rfind(" ")
                cut_pos = sp_pos if sp_pos > 0 else max_length

        chunk = remaining[:cut_pos].strip()
        if chunk:
            chunks.append(chunk)
        remaining = remaining[cut_pos:].strip()

    if remaining:
        chunks.append(remaining)

    return chunks


def fetch_official_rust_news(count=10):
    params = {
        "appid": APP_ID,
        "count": count,
        "maxlength": 0,
        "feeds": "steam_community_announcements",
        "format": "json",
    }
    log.info(f"Consultando Steam News API para appid={APP_ID} (count={count})...")
    response = requests.get(STEAM_NEWS_URL, params=params, timeout=30)
    log.debug(f"Respuesta HTTP {response.status_code} desde {response.url}")
    response.raise_for_status()

    payload = response.json()
    items = payload.get("appnews", {}).get("newsitems", [])
    log.info(f"Anuncios oficiales recibidos: {len(items)}")

    # Ordena cronológicamente de más antiguo a más reciente
    items.sort(key=lambda x: x.get("date", 0))
    return items


def post_discord_payload(payload):
    res = requests.post(DISCORD_WEBHOOK_URL, json=payload, timeout=20)
    if res.status_code == 429:
        retry_after = float(res.json().get("retry_after", 2.0))
        log.warning(f"Rate limit de Discord; esperando {retry_after}s...")
        time.sleep(retry_after + 0.5)
        res = requests.post(DISCORD_WEBHOOK_URL, json=payload, timeout=20)
    res.raise_for_status()
    time.sleep(1.5)


def send_to_discord(title, url, content, image_urls):
    if not DISCORD_WEBHOOK_URL:
        raise ValueError("La variable de entorno DISCORD_WEBHOOK_URL no está configurada.")

    chunks = split_text_at_sentence(content, max_length=3800)
    log.info(
        f"Enviando '{title}' a Discord: {len(chunks)} bloque(s) de texto y {len(image_urls)} imagen(es)"
    )

    # Enviar bloques de texto
    for index, chunk in enumerate(chunks):
        embed_title = title if index == 0 else f"{title} (Parte {index + 1}/{len(chunks)})"
        embed = {
            "title": embed_title[:256],
            "url": url,
            "description": chunk,
            "color": 13451560,
            "footer": {"text": "Fuente: Steam Official Announcements (App 252490)"},
        }
        # Adjunta la primera imagen como portada del primer bloque
        if index == 0 and image_urls:
            embed["image"] = {"url": image_urls[0]}

        payload = {
            "username": "Rust Patch Tracker",
            "embeds": [embed],
        }
        post_discord_payload(payload)

    # Si hay más imágenes además de la portada, enviarlas en embeds agrupados (máx. 4 por mensaje)
    extra_images = image_urls[1:] if len(image_urls) > 1 else []
    if extra_images:
        batch_size = 4
        for i in range(0, len(extra_images), batch_size):
            batch = extra_images[i:i + batch_size]
            embeds = []
            for img_idx, img_url in enumerate(batch, start=i + 2):
                embeds.append(
                    {
                        "title": f"{title} — Imagen {img_idx}/{len(image_urls)}"[:256],
                        "url": url,
                        "color": 13451560,
                        "image": {"url": img_url},
                    }
                )
            payload = {
                "username": "Rust Patch Tracker",
                "embeds": embeds,
            }
            post_discord_payload(payload)


def main():
    log.info("Inicio de ejecución del tracker de noticias de Rust")
    seen_ids = load_seen_ids()
    new_items_found = False

    try:
        items = fetch_official_rust_news(count=10)

        for item in items:
            gid = str(item.get("gid", "")).strip()
            if not gid:
                log.warning("Elemento sin 'gid' omitido")
                continue

            if gid not in seen_ids:
                title = item.get("title") or "Anuncio oficial de Rust"
                url = item.get("url") or f"https://store.steampowered.com/news/app/{APP_ID}"
                raw_contents = item.get("contents", "")

                cleaned_body, image_urls = extract_and_clean_steam_content(raw_contents)

                log.info(f"Nuevo anuncio detectado (gid={gid}): {title}")
                send_to_discord(title, url, cleaned_body, image_urls)

                seen_ids.append(gid)
                save_seen_ids(seen_ids)
                new_items_found = True
                log.info(f"Anuncio enviado y guardado (gid={gid})")
            else:
                log.debug(f"Anuncio ya visto, se omite (gid={gid})")

    except Exception as exc:
        log.exception(f"Error durante la ejecución: {exc}")
        return

    if not new_items_found:
        log.info("No hay anuncios oficiales nuevos.")
    log.info("Fin de ejecución")


if __name__ == "__main__":
    main()
