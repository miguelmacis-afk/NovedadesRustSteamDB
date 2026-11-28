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

IMG_TOKEN_PREFIX = "STEAMIMGTOKEN"
IMG_TOKEN_SUFFIX = "ENDTOKEN"
IMG_TOKEN_REGEX = re.compile(r"STEAMIMGTOKEN(\d+)ENDTOKEN")

# Marcadores internos protegidos para no ser alterados por la traducción
B_OPEN, B_CLOSE = "BOPENMARK", "BCLOSEMARK"
I_OPEN, I_CLOSE = "IOPENMARK", "ICLOSEMARK"
L_OPEN, L_CLOSE = "LOPENMARK", "LCLOSEMARK"
H_OPEN, H_CLOSE = "HOPENMARK", "HCLOSEMARK"

ANSI_RESET = "\u001b[0m"
ANSI_LIST_COLOR = "\u001b[0;32m"    # Verde para listas en bloque ANSI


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


def clean_request_url(raw_url):
    if not isinstance(raw_url, str):
        return ""
    u = raw_url.strip()
    md_match = re.fullmatch(r"\[[^\]]*\]\((https?://[^)\s]+)\)", u)
    if md_match:
        u = md_match.group(1)
    return u.strip("<>\"' ")


def strip_list_tags(text):
    """Elimina cualquier etiqueta [lista], [/lista], [list], [/list] en cualquier formato."""
    if not text:
        return ""
    return re.sub(r"\[\s*/?\s*(?:lista\vert{}list)\b[^\]]*\]", "", text, flags=re.IGNORECASE)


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
        u = clean_request_url(url)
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


def compact_bullet_lines(text):
    text = re.sub(r"(?m)^[ \t]*(?:•|-)[ \t]*\n+(?=\S)", "- ", text)
    text = re.sub(r"(?m)^[ \t]*•[ \t]+", "- ", text)
    return text


def extract_and_clean_steam_content(raw_text):
    """
    Limpia BBCode/HTML de Steam e inserta marcadores posicionales para cada imagen
    y marcadores de estilo para [b], [i], [lista]/[list] y encabezados.
    """
    if not raw_text:
        return "Sin contenido disponible.", []

    text = html.unescape(html.unescape(raw_text))
    text = text.replace("\xa0", " ").replace("\r\n", "\n").replace("\r", "\n")

    image_urls = []
    url_to_token = {}

    def get_or_create_token(raw_u):
        norm = normalize_image_url(raw_u)
        if not norm:
            return ""
        if norm not in url_to_token:
            idx = len(image_urls)
            image_urls.append(norm)
            url_to_token[norm] = f"\n\n{IMG_TOKEN_PREFIX}{idx}{IMG_TOKEN_SUFFIX}\n\n"
            log.info(f"Imagen #{idx + 1} detectada: {norm}")
        return url_to_token[norm]

    # 1. Imágenes [img]...[/img], [img src="..."] y <img ...>
    def replace_img_block(match):
        open_tag = match.group(1)
        inner = re.sub(r"\[/?[^\]]+\]", "", match.group(2)).strip()
        src_match = re.search(r"\bsrc\s*=\s*[\"']([^\"']+)[\"']", open_tag, flags=re.IGNORECASE)
        chosen = src_match.group(1) if src_match else inner
        return get_or_create_token(chosen)

    text = re.sub(
        r"(\[img[^\]]*\])(.*?)\[/img\]",
        replace_img_block,
        text,
        flags=re.DOTALL | re.IGNORECASE,
    )

    def replace_open_img(match):
        src_match = re.search(r"\bsrc\s*=\s*[\"']([^\"']+)[\"']", match.group(0), flags=re.IGNORECASE)
        return get_or_create_token(src_match.group(1)) if src_match else "\n\n"

    text = re.sub(r"\[img\b[^\]]*\]", replace_open_img, text, flags=re.IGNORECASE)
    text = re.sub(r"\[/img\]", "\n\n", text, flags=re.IGNORECASE)

    def replace_html_img(match):
        src_match = re.search(r"\bsrc=[\"']?([^\"'\s>]+)[\"']?", match.group(0), flags=re.IGNORECASE)
        return get_or_create_token(src_match.group(1)) if src_match else "\n\n"

    text = re.sub(r"<img\b[^>]*>", replace_html_img, text, flags=re.IGNORECASE)

    text = re.sub(
        r"\{STEAM_CLAN_(?:IMAGE|SHARED)\}/[^\s\]\"'<>]+",
        lambda m: get_or_create_token(m.group(0)),
        text,
        flags=re.IGNORECASE,
    )

    text = re.sub(
        r"(?<!\S)(https?://[^\s\]\"'<>()]+?\.(?:png|jpe?g|gif|webp)(?:\?[^\s\]\"'<>()]*)?)(?!\S)",
        lambda m: get_or_create_token(m.group(1)),
        text,
        flags=re.IGNORECASE,
    )

    text = re.sub(r"\{STEAM_CLAN_[A-Z0-9_]+\}/[^\s\n]+", "", text)

    # 2. Enlaces HTML <a href="...">texto</a> -> [texto](url)
    def replace_html_a(match):
        href = clean_request_url(match.group(1))
        label = re.sub(r"<[^>]+>", "", match.group(2)).strip()
        if not href:
            return label
        if not label or label == href:
            return href
        return f"[{label}]({href})"

    text = re.sub(
        r"<a\b[^>]*\bhref\s*=\s*[\"']?([^\"'\s>]+)[\"']?[^>]*>(.*?)</a>",
        replace_html_a,
        text,
        flags=re.DOTALL | re.IGNORECASE,
    )

    # 3. Enlaces BBCode [url=...]texto[/url] -> [texto](url)
    def replace_url_tag(match):
        url = clean_request_url(match.group(1).strip('"').strip("'"))
        label = re.sub(r"\[/?[^\]]+\]", "", match.group(2)).strip()
        if not url:
            return label
        if not label or label == url:
            return url
        return f"[{label}]({url})"

    text = re.sub(r"\[url=([^\]]+)\](.*?)\[/url\]", replace_url_tag, text, flags=re.DOTALL | re.IGNORECASE)
    text = re.sub(r'\(\s*["\'](https?://[^"\'\s)]+)["\']\s*\)', r"(\1)", text)

    # 4. Listas [lista]...[/lista] y [list]...[/list]
    def replace_list_block(match):
        inner = strip_list_tags(match.group(1))
        inner = re.sub(r"\[\s*\*\s*\]", "\n- ", inner, flags=re.IGNORECASE)
        inner = re.sub(r"\[\s*/\s*\*\s*\]", "\n", inner, flags=re.IGNORECASE)
        inner = re.sub(r"</?li[^>]*>", "\n- ", inner, flags=re.IGNORECASE)
        inner = re.sub(r"</?(?:ul|ol)[^>]*>", "\n", inner, flags=re.IGNORECASE)
        inner = re.sub(r"\[/?[^\]]+\]", "", inner)
        inner = compact_bullet_lines(inner)
        lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in inner.splitlines()]
        lines = [ln for ln in lines if ln and ln not in ("•", "-")]
        if not lines:
            return "\n\n"
        formatted_items = "\n".join(ln if ln.startswith("- ") else f"- {ln}" for ln in lines)
        return f"\n\n{L_OPEN}\n{formatted_items}\n{L_CLOSE}\n\n"

    text = re.sub(
        r"\[\s*(?:lista\vert{}list)(?:\s+[^\]]*)?\s*\](.*?)\[\s*/\s*(?:lista\vert{}list)\s*\]",
        replace_list_block,
        text,
        flags=re.DOTALL | re.IGNORECASE,
    )
    text = re.sub(r"\[\s*/?\s*(?:lista\vert{}list)\b[^\]]*\]", "\n\n", text, flags=re.IGNORECASE)

    # 5. Encabezados, [b] y [i]
    text = re.sub(
        r"\[h[1-3][^\]]*\](.*?)\[/h[1-3]\]",
        lambda m: f"\n\n**{m.group(1).strip()}**\n\n" if m.group(1).strip() else "\n\n",
        text,
        flags=re.DOTALL | re.IGNORECASE,
    )
    text = re.sub(
        r"\[\s*b\s*\](.*?)\[\s*/\s*b\s*\]",
        lambda m: f"{B_OPEN}{m.group(1).strip()}{B_CLOSE}" if m.group(1).strip() else "",
        text,
        flags=re.DOTALL | re.IGNORECASE,
    )
    text = re.sub(
        r"\[\s*i\s*\](.*?)\[\s*/\s*i\s*\]",
        lambda m: f"{I_OPEN}{m.group(1).strip()}{I_CLOSE}" if m.group(1).strip() else "",
        text,
        flags=re.DOTALL | re.IGNORECASE,
    )

    text = re.sub(r"\[\s*b\b[^\]]*\]", B_OPEN, text, flags=re.IGNORECASE)
    text = re.sub(r"\[\s*/\s*b\s*\]", B_CLOSE, text, flags=re.IGNORECASE)
    text = re.sub(r"\[\s*i\b[^\]]*\]", I_OPEN, text, flags=re.IGNORECASE)
    text = re.sub(r"\[\s*/\s*i\s*\]", I_CLOSE, text, flags=re.IGNORECASE)

    # 6. Párrafos [p] y viñetas [*] / [/*]
    text = re.sub(r"\[/?p(?:\s+[^\]]*)?\]", "\n\n", text, flags=re.IGNORECASE)
    text = re.sub(r"\[\s*\*\s*\]", "\n- ", text, flags=re.IGNORECASE)
    text = re.sub(r"\[\s*/\s*\*\s*\]", "\n", text, flags=re.IGNORECASE)

    # 7. Eliminar otras etiquetas BBCode y HTML residual
    text = re.sub(
        r"\[/?(?:u\vert{}s\vert{}code\vert{}quote\vert{}list\vert{}lista\vert{}spoiler\vert{}strike\vert{}noparse\vert{}hr\vert{}table\vert{}tr\vert{}td\vert{}th\vert{}previewyoutube)(?:[^\]]*)\]",
        "\n\n",
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"</?(?:p|div|span|strong|em|b|i|ul|ol|li|h[1-6])[^>]*>", "\n\n", text, flags=re.IGNORECASE)

    text = strip_list_tags(text)
    text = compact_bullet_lines(text)

    # 8. Limpiar líneas conservando tokens de imagen y marcadores
    cleaned_blocks = []
    for raw_block in re.split(r"\n{2,}", text):
        token_match = re.fullmatch(r"\s*(STEAMIMGTOKEN\d+ENDTOKEN)\s*", raw_block.strip())
        if token_match:
            cleaned_blocks.append(token_match.group(1))
            continue

        lines = []
        for raw_line in raw_block.splitlines():
            line = strip_list_tags(re.sub(r"[ \t]+", " ", raw_line)).strip()
            if not line or line in ("•", "-"):
                continue
            if (
                len(line) <= 65
                and line.isupper()
                and any(c.isalpha() for c in line)
                and not line.startswith(("http", "[", "- ", "**"))
                and not IMG_TOKEN_REGEX.search(line)
                and B_OPEN not in line
                and I_OPEN not in line
                and L_OPEN not in line
                and H_OPEN not in line
            ):
                line = f"**{line}**"
            lines.append(line)
        if lines:
            cleaned_blocks.append("\n".join(lines))

    final_text = "\n\n".join(cleaned_blocks)
    final_text = strip_list_tags(final_text)
    final_text = re.sub(r"\n{3,}", "\n\n", final_text).strip()

    log.info(f"Total de imágenes extraídas del contenido: {len(image_urls)}")
    return (final_text or "Sin contenido de texto en el anuncio."), image_urls


def split_text_at_sentence(text, max_length=3500):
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
    if not text or not text.strip():
        return text

    target_url = clean_request_url(GOOGLE_TRANSLATE_URL)
    params = {
        "client": "gtx",
        "sl": "auto",
        "tl": "es",
        "dt": "t",
        "q": text,
    }
    try:
        res = requests.get(target_url, params=params, timeout=15)
        res.raise_for_status()
        data = res.json()
        if isinstance(data, list) and data and isinstance(data[0], list):
            translated = "".join(part[0] for part in data[0] if part and part[0])
            if translated.strip():
                return translated.strip()
    except Exception as exc:
        log.warning(f"No se pudo traducir un bloque con Google Translate ({exc}); se envía original")

    return text


def normalize_markers(text):
    out = strip_list_tags(text)
    out = compact_bullet_lines(out)

    replacements = [
        (r"\s*" + B_OPEN + r"\s*", B_OPEN),
        (r"\s*" + B_CLOSE + r"\s*", B_CLOSE),
        (r"\s*" + I_OPEN + r"\s*", I_OPEN),
        (r"\s*" + I_CLOSE + r"\s*", I_CLOSE),
        (r"\s*" + L_OPEN + r"\s*", f"\n{L_OPEN}\n"),
        (r"\s*" + L_CLOSE + r"\s*", f"\n{L_CLOSE}\n"),
        (r"\s*" + H_OPEN + r"\s*", H_OPEN),
        (r"\s*" + H_CLOSE + r"\s*", H_CLOSE),
        (r"•\s+", "- "),
        (r"\*\*\*", ""),
        (r"```", ""),
    ]
    for pattern, repl in replacements:
        out = re.sub(pattern, repl, out)

    out = re.sub(rf"{B_OPEN}\s*{B_CLOSE}", "", out)
    out = re.sub(rf"{I_OPEN}\s*{I_CLOSE}", "", out)
    out = re.sub(rf"{L_OPEN}\s*{L_CLOSE}", "", out)
    out = re.sub(rf"{H_OPEN}\s*{H_CLOSE}", "", out)
    return strip_list_tags(out)


def translate_text_to_es(full_text):
    paragraphs = [p.strip() for p in full_text.split("\n\n") if p.strip()]
    translated_paragraphs = []

    for idx, p in enumerate(paragraphs, start=1):
        if re.fullmatch(r"STEAMIMGTOKEN\d+ENDTOKEN", p):
            translated_paragraphs.append(p)
            continue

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

        tr = normalize_markers(tr)
        translated_paragraphs.append(tr)
        time.sleep(0.25)

    return "\n\n".join(translated_paragraphs).strip()


def apply_formatting_and_colors(text):
    """
    Aplica formato Markdown estándar y convierte los bloques de lista (L_OPEN..L_CLOSE)
    en bloques ANSI coloreados cerrados siempre con ANSI_RESET.
    """
    out = normalize_markers(text)

    def _replace_list(match):
        body = strip_list_tags(match.group(1)).strip()
        if not body:
            return ""
        body = body.replace(B_OPEN, "").replace(B_CLOSE, "").replace(I_OPEN, "").replace(I_CLOSE, "")
        return f"\n```ansi\n{ANSI_LIST_COLOR}{body}{ANSI_RESET}\n```\n"

    out = re.sub(
        rf"{L_OPEN}(.*?){L_CLOSE}",
        _replace_list,
        out,
        flags=re.DOTALL,
    )

    out = out.replace(B_OPEN, "**").replace(B_CLOSE, "**")
    out = out.replace(I_OPEN, "*").replace(I_CLOSE, "*")
    out = out.replace(H_OPEN, "**").replace(H_CLOSE, "**")
    out = out.replace(L_OPEN, "").replace(L_CLOSE, "")
    out = strip_list_tags(out)

    out = re.sub(r"\*\*\s*\*\*", "", out)
    out = re.sub(r"\*\s*\*", "", out)
    out = re.sub(r"\n{3,}", "\n\n", out).strip()
    return out


def build_inline_segments_with_images(translated_text, image_urls):
    segments = []
    pos = 0
    for m in IMG_TOKEN_REGEX.finditer(translated_text):
        before = translated_text[pos:m.start()].strip()
        if before:
            segments.append(("text", before))
        img_idx = int(m.group(1))
        if 0 <= img_idx < len(image_urls):
            segments.append(("image", image_urls[img_idx]))
        pos = m.end()

    tail = translated_text[pos:].strip()
    if tail:
        segments.append(("text", tail))

    return segments


def build_message_blocks(translated_text, image_urls, max_desc_len=3400):
    segments = build_inline_segments_with_images(translated_text, image_urls)
    blocks = []
    current_text = ""
    current_image = None

    def flush_block(force=False):
        nonlocal current_text, current_image
        t = current_text.strip()
        if t or current_image or force:
            blocks.append({"text": t, "image": current_image})
        current_text = ""
        current_image = None

    def append_text_respecting_limit(piece):
        nonlocal current_text, current_image
        remaining = piece.strip()
        while remaining:
            sep = "\n\n" if current_text else ""
            available = max_desc_len - len(current_text) - len(sep)

            if len(remaining) <= available:
                current_text = f"{current_text}{sep}{remaining}" if current_text else remaining
                break

            if available > 120:
                window = remaining[:available]
                dot_breaks = [
                    m.end() for m in re.finditer(r'\.(?:["\'\)\]]*)(?=\s|$)', window)
                ]
                valid_dots = [p for p in dot_breaks if p > int(available * 0.25)]
                if valid_dots:
                    cut = valid_dots[-1]
                else:
                    nl = window.rfind("\n")
                    cut = nl + 1 if nl > int(available * 0.25) else (window.rfind(" ") or available)

                part = remaining[:cut].strip()
                if part:
                    current_text = f"{current_text}{sep}{part}" if current_text else part
                remaining = remaining[cut:].strip()

            flush_block()

    for kind, value in segments:
        if kind == "text":
            append_text_respecting_limit(value)
        elif kind == "image":
            if current_image is not None:
                last_dot = max(
                    current_text.rfind("."),
                    current_text.rfind("!"),
                    current_text.rfind("?"),
                )
                if last_dot != -1 and last_dot < len(current_text) - 1:
                    after_dot = current_text[last_dot + 1:].strip()
                    current_text = current_text[:last_dot + 1].strip()
                    flush_block()
                    current_text = after_dot
                else:
                    flush_block()

            current_image = value

    flush_block()

    if not blocks:
        blocks.append({"text": "Sin contenido de texto en el anuncio.", "image": None})

    return blocks


def fetch_official_rust_news(count=10):
    target_url = clean_request_url(STEAM_NEWS_URL)
    params = {
        "appid": APP_ID,
        "count": count,
        "maxlength": 0,
        "format": "json",
    }
    log.info(f"Consultando Steam News API para appid={APP_ID} (count={count})...")
    response = requests.get(target_url, params=params, timeout=30)
    log.debug(f"Respuesta HTTP {response.status_code} desde {response.url}")
    response.raise_for_status()

    payload = response.json()
    items = payload.get("appnews", {}).get("newsitems", [])
    log.info(f"Anuncios recibidos: {len(items)}")

    items.sort(key=lambda x: x.get("date", 0))
    return items


def _send_raw_discord(payload):
    webhook_url = clean_request_url(DISCORD_WEBHOOK_URL)
    res = requests.post(webhook_url, json=payload, timeout=20)
    if res.status_code == 429:
        retry_after = float(res.json().get("retry_after", 2.0))
        log.warning(f"Rate limit de Discord; esperando {retry_after}s...")
        time.sleep(retry_after + 0.5)
        res = requests.post(webhook_url, json=payload, timeout=20)
    return res


def post_discord_payload(payload, allow_image_fallback=False):
    for emb in payload.get("embeds", []):
        if "title" in emb and emb["title"]:
            emb["title"] = clean_title(emb["title"])
        if "description" in emb:
            desc = strip_list_tags((emb["description"] or "").strip())
            if not desc:
                desc = "Sin contenido."
            if len(desc) > 3950:
                desc = desc[:3947] + "..."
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


def send_to_discord(title, url, translated_content, image_urls):
    if not clean_request_url(DISCORD_WEBHOOK_URL):
        raise ValueError("La variable de entorno DISCORD_WEBHOOK_URL no está configurada.")

    safe_url = sanitize_url(url)
    safe_title = clean_title(title)
    blocks = build_message_blocks(translated_content, image_urls, max_desc_len=3400)

    log.info(
        f"Enviando '{safe_title}' a Discord en {len(blocks)} bloque(s) ordenados con imágenes en su posición"
    )

    total = len(blocks)
    for index, blk in enumerate(blocks):
        part_suffix = "" if total == 1 else f" (Parte {index + 1}/{total})"
        embed_title = clean_title(f"{safe_title[:256 - len(part_suffix)]}{part_suffix}")

        formatted_desc = apply_formatting_and_colors(blk["text"] or "Sin contenido.")

        embed = {
            "title": embed_title,
            "description": formatted_desc[:3950],
            "color": 13451560,
            "footer": {"text": "Fuente: Steam News (App 252490) • Traducido al ES"},
        }
        if safe_url:
            embed["url"] = safe_url

        has_img = bool(blk["image"])
        if has_img:
            embed["image"] = {"url": blk["image"]}

        payload = {
            "username": "Rust Patch Tracker",
            "embeds": [embed],
        }
        post_discord_payload(payload, allow_image_fallback=has_img)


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
                url = item.get("url") or f"[https://store.steampowered.com/news/app/](https://store.steampowered.com/news/app/){APP_ID}"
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
