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
GOOGLE_TRANSLATE_URL = "https://translate.googleapis.com/translate_a/single"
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


def sanitize_url(url):
    if isinstance(url, str):
        u = url.strip()
        if u.startswith(("http://", "https://")) and " " not in u:
            return u
    return None


def clean_title(title):
    if not title:
        return "Anuncio oficial de Rust"
    cleaned = re.sub(r"\s+", " ", str(title)).strip()
    return (cleaned[:256] or "Anuncio oficial de Rust")


def normalize_image_url(raw_url):
    if not raw_url:
        return None

    u = html.unescape(str(raw_url)).strip().strip('"').strip("'").rstrip(".,);]")
    if not u:
        return None

    u = re.sub(
        r"\{STEAM_CLAN_IMAGE\}",
        STEAM_CLAN_IMAGE_CDN,
        u,
        flags=re.IGNORECASE,
    )
    u = re.sub(
        r"\{STEAM_CLAN_SHARED\}",
        f"https://shared.fastly.steamstatic.com/store_item_assets/steam/apps/{APP_ID}",
        u,
        flags=re.IGNORECASE,
    )

    if "emote" in u.lower() or "emoticon" in u.lower():
        return None

    if u.startswith("//"):
        u = "https:" + u
    elif not u.lower().startswith(("http://", "https://")):
        u = u.lstrip("/")
        if u.lower().startswith("images/"):
            u = f"https://clan.fastly.steamstatic.com/{u}"
        elif "/" in u:
            u = f"{STEAM_CLAN_IMAGE_CDN}/{u}"
        else:
            return None

    u = u.replace(" ", "%20")
    return u if u.lower().startswith(("http://", "https://")) else None


def extract_and_clean_steam_content(raw_text):
    """
    Limpia BBCode/HTML de Steam (incluyendo [img src="..."]...[/img])
    y extrae todas las URLs de imágenes en orden de aparición.
    """
    if not raw_text:
        return "Sin contenido disponible.", []

    text = html.unescape(html.unescape(raw_text))
    text = text.replace("\xa0", " ").replace("\r\n", "\n").replace("\r", "\n")

    image_urls = []

    def add_image(raw_u):
        norm = normalize_image_url(raw_u)
        if norm and norm not in image_urls:
            image_urls.append(norm)
            log.info(f"Imagen detectada: {norm}")

    # 1. Extraer URL desde atributo src="..." o src='...' dentro de [img ...] o <img ...>
    for m in re.finditer(
        r"\[?img\b[^\]]*\bsrc\s*=\s*[\"']([^\"']+)[\"'][^\]]*\]?",
        text,
        flags=re.IGNORECASE,
    ):
        add_image(m.group(1))

    # 2. Extraer URL contenida dentro de [img]...[/img] cuando no viene en atributo src
    def replace_img_block(match):
        open_tag = match.group(1)
        inner = re.sub(r"\[/?[^\]]+\]", "", match.group(2)).strip()

        src_match = re.search(r"\bsrc\s*=\s*[\"']([^\"']+)[\"']", open_tag, flags=re.IGNORECASE)
        if src_match:
            add_image(src_match.group(1))
        if inner:
            add_image(inner)
        return "\n\n"

    text = re.sub(
        r"(\[img[^\]]*\])(.*?)\[/img\]",
        replace_img_block,
        text,
        flags=re.DOTALL | re.IGNORECASE,
    )

    # 3. Etiquetas HTML <img ... src="...">
    for m in re.finditer(r"<img\b[^>]*\bsrc=[\"']?([^\"'\s>]+)[\"']?[^>]*>", text, flags=re.IGNORECASE):
        add_image(m.group(1))
    text = re.sub(r"<img\b[^>]*>", "\n\n", text, flags=re.IGNORECASE)

    # 4. Tokens {STEAM_CLAN_IMAGE}/... o {STEAM_CLAN_SHARED}/...
    for m in re.finditer(r"\{STEAM_CLAN_(?:IMAGE|SHARED)\}/[^\s\]\"'<>]+", text, flags=re.IGNORECASE):
        add_image(m.group(0))
    text = re.sub(r"\{STEAM_CLAN_(?:IMAGE|SHARED)\}/[^\s\]\"'<>]+", "\n\n", text, flags=re.IGNORECASE)

    # 5. URLs directas de imagen
    for m in re.finditer(
        r"(https?://[^\s\]\"'<>()]+?\.(?:png|jpe?g|gif|webp)(?:\?[^\s\]\"'<>()]*)?)",
        text,
        flags=re.IGNORECASE,
    ):
        add_image(m.group(1))

    # 6. Limpiar cualquier etiqueta [img ...] suelta
    text = re.sub(r"\[/?img\b[^\]]*\]", "\n\n", text, flags=re.IGNORECASE)

    # 7. Limpiar otras variables internas de Steam si quedaran
    text = re.sub(r"\{STEAM_CLAN_[A-Z0-9_]+\}/[^\s\n]+", "", text)

    # 8. Convertir enlaces [url=...]texto[/url] a Markdown [texto](url)
    def replace_url_tag(match):
        url = match.group(1).strip().strip('"').strip("'")
        label = re.sub(r"\[/?[^\]]+\]", "", match.group(2)).strip()
        if not label or label == url:
            return url
        return f"[{label}]({url})"

    text = re.sub(r"\[url=([^\]]+)\](.*?)\[/url\]", replace_url_tag, text, flags=re.DOTALL | re.IGNORECASE)
    text = re.sub(r'\(\s*["\'](https?://[^"\'\s)]+)["\']\s*\)', r"(\1)", text)

    # 9. Encabezados, negritas y cursivas
    text = re.sub(r"\[h[1-3][^\]]*\](.*?)\[/h[1-3]\]", r"\n\n**\1**\n\n", text, flags=re.DOTALL | re.IGNORECASE)
    text = re.sub(r"\[b\](.*?)\[/b\]", r"**\1**", text, flags=re.DOTALL | re.IGNORECASE)
    text = re.sub(r"\[i\](.*?)\[/i\]", r"*\1*", text, flags=re.DOTALL | re.IGNORECASE)

    # 10. Párrafos [p] y viñetas de lista [*] / [/*]
    text = re.sub(r"\[/?p(?:\s+[^\]]*)?\]", "\n\n", text, flags=re.IGNORECASE)
    text = re.sub(r"\[\*\]", "\n• ", text, flags=re.IGNORECASE)
    text = re.sub(r"\[/\*\]", "\n", text, flags=re.IGNORECASE)

    # 11. Eliminar otras etiquetas BBCode y HTML residual
    text = re.sub(
        r"\[/?(?:u|s|code|quote|list|spoiler|strike|noparse|hr|table|tr|td|th|previewyoutube)(?:[^\]]*)\]",
        "\n\n",
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"</?(?:p|div|span|strong|em|b|i|ul|ol|li|h[1-6])[^>]*>", "\n\n", text, flags=re.IGNORECASE)

    # 12. Limpiar líneas y resaltar títulos en MAYÚSCULAS conservando separación de párrafos
    cleaned_blocks = []
    for raw_block in re.split(r"\n{2,}", text):
        lines = []
        for raw_line in raw_block.splitlines():
            line = re.sub(r"[ \t]+", " ", raw_line).strip()
            if not line:
                continue
            if (
                len(line) <= 65
                and line.isupper()
                and any(c.isalpha() for c in line)
                and not line.startswith("http")
                and not line.startswith("**")
            ):
                line = f"**{line}**"
            lines.append(line)
        if lines:
            cleaned_blocks.append("\n".join(lines))

    final_text = "\n\n".join(cleaned_blocks)
    final_text = re.sub(r"\n{3,}", "\n\n", final_text).strip()

    log.info(f"Total de imágenes extraídas del contenido: {len(image_urls)}")
    return (final_text or "Sin contenido de texto en el anuncio."), image_urls


def split_text_at_sentence(text, max_length=3500):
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
        sentence_breaks = [
            m.end() for m in re.finditer(r'\.(?:["\'\)\]]*)(?=\s|$)', window)
        ]
        valid_breaks = [pos for pos in sentence_breaks if pos > int(max_length * 0.25)]

        if valid_breaks:
            cut_pos = valid_breaks[-1]
        else:
            nl_pos = window.rfind("\n")
            if nl_pos > int(max_length * 0.25):
                cut_pos = nl_pos + 1
            else:
                sp_pos = window.rfind(" ")
                cut_pos = sp_pos if sp_pos > 0 else max_length

        chunk = remaining[:cut_pos].strip()
        if chunk:
            chunks.append(chunk)
        remaining = remaining[cut_pos:].strip()

    if remaining:
        chunks.append(remaining)

    return chunks


def translate_piece_to_es(text):
    """
    Traduce un fragmento de texto al español detectando el idioma original (sl=auto).
    """
    if not text or not text.strip():
        return text

    params = {
        "client": "gtx",
        "sl": "auto",
        "tl": "es",
        "dt": "t",
        "q": text,
    }
    try:
        res = requests.get(GOOGLE_TRANSLATE_URL, params=params, timeout=15)
        res.raise_for_status()
        data = res.json()
        if isinstance(data, list) and data and isinstance(data[0], list):
            translated = "".join(part[0] for part in data[0] if part and part[0])
            if translated.strip():
                return translated.strip()
    except Exception as exc:
        log.warning(f"No se pudo traducir un bloque con Google Translate ({exc}); se envía original")

    return text


def translate_text_to_es(full_text):
    """
    Traduce el texto completo párrafo por párrafo para evitar que queden
    frases sin traducir en anuncios largos o en otros idiomas.
    """
    paragraphs = [p.strip() for p in full_text.split("\n\n") if p.strip()]
    translated_paragraphs = []

    for idx, p in enumerate(paragraphs, start=1):
        log.debug(f"Traduciendo párrafo {idx}/{len(paragraphs)} -> ES...")
        if len(p) <= 1000:
            tr = translate_piece_to_es(p)
        else:
            sub_chunks = split_text_at_sentence(p, max_length=950)
            tr_parts = []
            for sc in sub_chunks:
                tr_parts.append(translate_piece_to_es(sc))
                time.sleep(0.2)
            tr = " ".join(tr_parts)

        tr = re.sub(r"\*\*\s+(.+?)\s+\*\*", r"**\1**", tr)
        tr = re.sub(r"•\s+", "• ", tr)
        translated_paragraphs.append(tr)
        time.sleep(0.25)

    return "\n\n".join(translated_paragraphs).strip()


def fetch_official_rust_news(count=10):
    params = {
        "appid": APP_ID,
        "count": count,
        "maxlength": 0,
        "format": "json",
    }
    log.info(f"Consultando Steam News API para appid={APP_ID} (count={count})...")
    response = requests.get(STEAM_NEWS_URL, params=params, timeout=30)
    log.debug(f"Respuesta HTTP {response.status_code} desde {response.url}")
    response.raise_for_status()

    payload = response.json()
    items = payload.get("appnews", {}).get("newsitems", [])
    log.info(f"Anuncios recibidos: {len(items)}")

    items.sort(key=lambda x: x.get("date", 0))
    return items


def _send_raw_discord(payload):
    res = requests.post(DISCORD_WEBHOOK_URL, json=payload, timeout=20)
    if res.status_code == 429:
        retry_after = float(res.json().get("retry_after", 2.0))
        log.warning(f"Rate limit de Discord; esperando {retry_after}s...")
        time.sleep(retry_after + 0.5)
        res = requests.post(DISCORD_WEBHOOK_URL, json=payload, timeout=20)
    return res


def post_discord_payload(payload, allow_image_fallback=False):
    for emb in payload.get("embeds", []):
        if "title" in emb and emb["title"]:
            emb["title"] = clean_title(emb["title"])
        if "description" in emb:
            desc = (emb["description"] or "").strip()
            if not desc:
                desc = "Sin contenido."
            if len(desc) > 3900:
                desc = desc[:3897] + "..."
            emb["description"] = desc
        if "url" in emb and not sanitize_url(emb["url"]):
            emb.pop("url", None)

    res = _send_raw_discord(payload)
    if res.status_code < 400:
        time.sleep(1.5)
        return

    log.warning(
        f"Discord rechazó el payload (HTTP {res.status_code}): {res.text[:300]}"
    )
    log.debug(f"Payload rechazado: {json.dumps(payload, ensure_ascii=False)[:1000]}")

    if allow_image_fallback:
        fallback_payload = json.loads(json.dumps(payload))
        for emb in fallback_payload.get("embeds", []):
            img_info = emb.pop("image", None)
            desc = emb.get("description") or ""
            if img_info and img_info.get("url"):
                img_url = img_info["url"]
                extra_link = f"\n[Ver imagen]({img_url})"
                max_desc = 3900 - len(extra_link)
                emb["description"] = f"{desc[:max_desc]}{extra_link}".strip()

        res2 = _send_raw_discord(fallback_payload)
        if res2.status_code < 400:
            time.sleep(1.5)
            return

        log.warning(
            f"Fallback con enlace también devolvió HTTP {res2.status_code}: {res2.text[:300]}; reintentando sin 'url' en embed"
        )
        minimal_payload = json.loads(json.dumps(fallback_payload))
        for emb in minimal_payload.get("embeds", []):
            emb.pop("url", None)
            emb["description"] = (emb.get("description") or "Sin contenido.")[:3900]

        res3 = _send_raw_discord(minimal_payload)
        res3.raise_for_status()
        time.sleep(1.5)
        return

    res.raise_for_status()


def send_to_discord(title, url, content, image_urls):
    if not DISCORD_WEBHOOK_URL:
        raise ValueError("La variable de entorno DISCORD_WEBHOOK_URL no está configurada.")

    safe_url = sanitize_url(url)
    safe_title = clean_title(title)
    chunks = split_text_at_sentence(content, max_length=3500)
    log.info(
        f"Enviando '{safe_title}' a Discord: {len(chunks)} bloque(s) de texto y {len(image_urls)} imagen(es)"
    )

    for index, chunk in enumerate(chunks):
        part_suffix = "" if len(chunks) == 1 else f" (Parte {index + 1}/{len(chunks)})"
        embed_title = clean_title(f"{safe_title[:256 - len(part_suffix)]}{part_suffix}")
        embed = {
            "title": embed_title,
            "description": (chunk or "Sin contenido.")[:3900],
            "color": 13451560,
            "footer": {"text": "Fuente: Steam News (App 252490) • Traducido al ES"},
        }
        if safe_url:
            embed["url"] = safe_url

        has_img = index == 0 and bool(image_urls)
        if has_img:
            embed["image"] = {"url": image_urls[0]}

        payload = {
            "username": "Rust Patch Tracker",
            "embeds": [embed],
        }
        post_discord_payload(payload, allow_image_fallback=has_img)

    extra_images = image_urls[1:] if len(image_urls) > 1 else []
    for offset, img_url in enumerate(extra_images, start=2):
        img_embed = {
            "title": clean_title(f"{safe_title[:230]} — Imagen {offset}/{len(image_urls)}"),
            "description": f"[Ver imagen original]({img_url})",
            "color": 13451560,
            "image": {"url": img_url},
        }
        if safe_url:
            img_embed["url"] = safe_url

        img_payload = {
            "username": "Rust Patch Tracker",
            "embeds": [img_embed],
        }
        log.debug(f"Enviando imagen {offset}/{len(image_urls)}: {img_url}")
        try:
            post_discord_payload(img_payload, allow_image_fallback=False)
        except Exception as exc:
            log.warning(f"No se pudo enviar la imagen adicional {img_url}: {exc}")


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
                raw_title = item.get("title") or "Anuncio oficial de Rust"
                url = item.get("url") or f"https://store.steampowered.com/news/app/{APP_ID}"
                raw_contents = item.get("contents", "")

                cleaned_body, image_urls = extract_and_clean_steam_content(raw_contents)

                log.info(f"Traduciendo título y contenido al español (gid={gid})...")
                translated_title = translate_piece_to_es(raw_title)
                translated_body = translate_text_to_es(cleaned_body)

                log.info(f"Nuevo anuncio detectado (gid={gid}): {translated_title}")
                try:
                    send_to_discord(translated_title, url, translated_body, image_urls)
                except Exception as send_exc:
                    log.error(f"Error enviando anuncio gid={gid} a Discord: {send_exc}")
                    continue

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
