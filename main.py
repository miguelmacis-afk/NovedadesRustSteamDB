import os
import re
import sys
import json
import time
import logging
import requests

STEAM_NEWS_URL = "https://api.steampowered.com/ISteamNews/GetNewsForApp/v2/"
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


def clean_steam_text(text):
    if not text:
        return "Sin contenido disponible."

    # Convierte saltos {STEAM_CLAN_IMAGE}... o etiquetas BBCode comunes a texto limpio
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"\[img\].*?\[/img\]", "", text, flags=re.DOTALL | re.IGNORECASE)
    text = re.sub(r"\[url=([^\]]+)\](.*?)\[/url\]", r"\2 (\1)", text, flags=re.DOTALL | re.IGNORECASE)
    text = re.sub(r"\[/?(?:b|i|u|s|code|quote|list|\*|h1|h2|h3|spoiler|strike|noparse)[^\]]*\]", "", text, flags=re.IGNORECASE)
    text = re.sub(r"\{STEAM_CLAN_[A-Z0-9_]+\}/[^\s\n]+", "", text)
    text = re.sub(r"\n{3,}", "\n\n", text)

    lines = [line.strip() for line in text.splitlines()]
    cleaned = "\n".join(line for line in lines if line)
    return cleaned or "Sin contenido de texto en el anuncio."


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

    # Ordena de más antiguo a más reciente para enviar en orden cronológico
    items.sort(key=lambda x: x.get("date", 0))
    return items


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
                    "footer": {"text": "Fuente: Steam Official Announcements (App 252490)"}
                }
            ]
        }
        res = requests.post(DISCORD_WEBHOOK_URL, json=payload, timeout=20)
        log.debug(f"Discord webhook bloque {index + 1}/{len(chunks)} -> HTTP {res.status_code}")
        res.raise_for_status()
        time.sleep(1.5)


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
                cleaned_body = clean_steam_text(raw_contents)

                log.info(f"Nuevo anuncio detectado (gid={gid}): {title}")
                send_to_discord(title, url, cleaned_body)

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
