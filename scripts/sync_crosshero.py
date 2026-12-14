#!/usr/bin/env python3
"""
Agente Extractor Autónomo de WODs desde CrossHero.
Inicia sesión en CrossHero usando el flujo de código PIN (OTP) por correo,
leyendo el PIN automáticamente vía IMAP (Gmail App Password) o de forma
interactiva con --ask-pin. Extrae los WODs de los 7 días de la semana para
Miraflores y Calacoto, fusiona los bloques si alguna sede está vacía, y
opcionalmente publica a Firebase.

Uso:
  python3 scripts/sync_crosshero.py [--dry-run] [--publish] [--target-week current|next] [--ask-pin]
"""

import os
import sys
import argparse
import datetime
import urllib.parse
import re
import json
import time
import imaplib
import email as email_lib
from email.header import decode_header
from html import unescape

try:
    from playwright.sync_api import sync_playwright
except ImportError:
    sync_playwright = None

# Identificadores estáticos de CrossHero para CrossFit 3640
PROGRAM_MIRAFLORES = "63484ed97c70ac0031380c9e"
PROGRAM_CALACOTO   = "6344b19c159f420031c6c3b4"

DAY_KEYS = ['lunes', 'martes', 'miercoles', 'jueves', 'viernes', 'sabado', 'domingo']
SPANISH_DAY_ABBR = {
    0: 'Lun',
    1: 'Mar',
    2: 'Mie',
    3: 'Jue',
    4: 'Vie',
    5: 'Sab',
    6: 'Dom'
}

BOLIVIA_TZ = datetime.timezone(datetime.timedelta(hours=-4))

def resolve_target_week(target_week="auto", today=None):
    """
    Resuelve el modo 'auto' usando la fecha local de Bolivia (UTC-4):
      - Domingo (weekday == 6): 'next' (semana entrante, Lunes a Domingo)
      - Lunes u otro día (ej. cron retrasado a madrugada del Lunes): 'current' (semana en curso)
    """
    if target_week != "auto":
        return target_week
    if today is None:
        today = datetime.datetime.now(BOLIVIA_TZ).date()
    return "next" if today.weekday() == 6 else "current"

def get_target_week_dates(target_week="next", today=None):
    """
    Calcula las 7 fechas (Lunes a Domingo) para la semana solicitada.
    target_week: 'current' (semana actual), 'next' (semana entrante) o 'auto'.
    Usa hora de Bolivia (UTC-4) para evitar saltos de semana por desfase UTC.
    """
    if today is None:
        today = datetime.datetime.now(BOLIVIA_TZ).date()
    effective_week = resolve_target_week(target_week, today=today)
    # today.weekday(): 0 = Lunes, 6 = Domingo
    current_monday = today - datetime.timedelta(days=today.weekday())

    if effective_week == "next":
        target_monday = current_monday + datetime.timedelta(days=7)
    else:
        target_monday = current_monday

    week_dates = []
    for offset in range(7):
        d = target_monday + datetime.timedelta(days=offset)
        day_key = DAY_KEYS[offset]
        abbr = SPANISH_DAY_ABBR[offset]
        formatted = f"{abbr} {d.strftime('%d/%m/%Y')}"
        week_dates.append({
            'day_key': day_key,
            'abbr': abbr,
            'crosshero_date': formatted,
            'date_obj': d,
            'iso_date': d.strftime('%Y-%m-%d')
        })

    return week_dates

def clean_title(title):
    if not title:
        return title
    # Quitar "(Tiempo)" o "(tiempo)" pero conservar "(Peso)" u otros
    return re.sub(r'\s*\([Tt]iempo\)', '', title).strip()

def format_wod_content(content):
    if not content:
        return content

    raw_lines = content.split('\n')
    cleaned_lines = []

    # 1. Deduplicación de 'For time' consecutivos
    for line in raw_lines:
        trimmed = line.strip()
        is_for_time = bool(re.match(r'^\*?\s*for time:?\s*\*?$', trimmed, re.IGNORECASE))
        if is_for_time and cleaned_lines:
            prev_trimmed = cleaned_lines[-1].strip()
            if re.match(r'^\*?\s*for time:?\s*\*?$', prev_trimmed, re.IGNORECASE):
                continue
        cleaned_lines.append(line)

    # Regex para líneas completas que deben ir en *...*
    full_line_patterns = [
        # Sets y Rounds
        r'^\d+\s*(?:SETS?|ROUNDS?|Rounds?|Sets?)(?:\s*(?:of|for quality of|for time of|each))?:?$',
        r'^\d+\s*ROUND\s*EACH$',
        r'^EMOM\s*x?\s*[\d:]+.*$',
        r'^AMRAP\s*[\d:]+.*$',
        # Tiempos, Clocks y Caps
        r'^(?:For time:?|FOR TIME:?)$',
        r'^Time cap:?\s*[\d:]+\s*(?:mins?|min|m|horas?|hrs?)?\.?$',
        r'^ON A\s+[\d:]+\s+CLOCK.*$',
        r'^Every\s+[\d:]+\s+(?:mins?\s+)?for\s+[\d:]+\s+mins?\.?$',
        r'^Rest\s+\d+\s*(?:mins?|min|seg|s)\.?$',
        r'^Into\.{2,3}:?$',
        # Equipos y directivas
        r'^(?:IN\s+)?TEAMS?\s+OF\s+\d+.*$',
        r'^Complete in teams of \d+\.?$',
        r'^Complete as-?$',
        # Instrucciones de coaches
        r'^Athletes have\s+[\d:]+\s+at each station.*$',
        r'^All\s+\d+\s+reps unbroken.*$'
    ]
    full_line_regex = re.compile('|'.join(f'(?:{p})' for p in full_line_patterns), re.IGNORECASE)

    # Prefix patterns: Minute 1:, Partner 1:
    minute_partner_regex = re.compile(r'^(\s*(?:Minute|Minuto|Partner|P)\s+\d+:?)(.*)$', re.IGNORECASE)

    formatted_lines = []

    for line in cleaned_lines:
        trimmed = line.strip()
        if not trimmed:
            formatted_lines.append(line)
            continue

        # Si ya está completamente envuelto en asteriscos, no tocar
        if trimmed.startswith('*') and trimmed.endswith('*') and len(trimmed) > 2:
            formatted_lines.append(line)
            continue

        # Verificar si coincide con patrón de prefijo (Minute 1:, Partner 1:)
        mp_match = minute_partner_regex.match(line)
        if mp_match:
            prefix, rest = mp_match.groups()
            if not prefix.strip().startswith('*'):
                formatted_lines.append(f"*{prefix.strip()}*{rest}")
                continue

        # Verificar si coincide con patrón de línea completa
        if full_line_regex.match(trimmed):
            leading_spaces = len(line) - len(line.lstrip())
            formatted_lines.append(f"{' ' * leading_spaces}*{trimmed}*")
        else:
            formatted_lines.append(line)

    return '\n'.join(formatted_lines)

def parse_card_text_to_blocks(raw_text):
    """
    Convierte el texto de la tarjeta de WOD de CrossHero en una lista de bloques:
    [{'titulo': 'Warmup', 'contenido': '...'}, ...]
    """
    if not raw_text or not raw_text.strip():
        return []

    lines = raw_text.strip().split('\n')
    header_regex = re.compile(
        r'^(Warmup|WARM-UP|Gymnastics|Custom Metcon|Weightlifting|Accesorio|OPTIONAL ACCESSORY|Strength|Skill|Finisher|Metcon)(\s*\(.*?\))?$',
        re.IGNORECASE
    )

    blocks = []
    current_title = None
    current_lines = []

    for line in lines:
        trimmed = line.strip()
        if not trimmed:
            continue

        # Ignorar encabezados de fecha como "31 DE AGOSTO DE 2026"
        if re.search(r'\b(DE\s+\w+\s+DE\s+\d{4})\b', trimmed, re.IGNORECASE):
            continue

        if header_regex.match(trimmed):
            if current_title:
                blocks.append({
                    'titulo': clean_title(current_title),
                    'contenido': format_wod_content('\n'.join(current_lines).strip())
                })
                current_lines = []
            current_title = trimmed
        else:
            if current_title:
                current_lines.append(trimmed)
            else:
                # Si hay texto antes de un título conocido, iniciamos con 'Warmup' o 'WOD'
                current_title = 'WOD'
                current_lines.append(trimmed)

    if current_title and current_lines:
        blocks.append({
            'titulo': clean_title(current_title),
            'contenido': format_wod_content('\n'.join(current_lines).strip())
        })

    return blocks

def dismiss_cookie_banners(page):
    """
    Descarta el aviso de cookies presionando 'Rechazar' para evitar telemetría,
    cookies no esenciales y minimizar el rastro del bot.
    """
    try:
        reject_btn = page.locator('button:has-text("Rechazar"), a:has-text("Rechazar"), input[value="Rechazar"]')
        if reject_btn.count() > 0 and reject_btn.first.is_visible():
            reject_btn.first.click()
            page.wait_for_timeout(400)
            return

        # Fallback vía DOM si el botón requiere trigger manual
        page.evaluate("""() => {
            const buttons = Array.from(document.querySelectorAll('button, a'));
            for (const b of buttons) {
                const text = (b.innerText || '').toLowerCase().trim();
                if (text === 'rechazar' || text.includes('rechazar')) {
                    b.click();
                    return;
                }
            }
            // Ocultar cualquier contenedor restante
            const cookieContainers = document.querySelectorAll('.cookie-consent, #onetrust-banner-sdk, .cc-window, [id*="cookie"], [class*="cookie"], div[class*="consent"]');
            cookieContainers.forEach(el => el.style.display = 'none');
        }""")
        page.wait_for_timeout(300)
    except Exception:
        pass

def extract_wod_from_page(page):
    """
    Extrae el texto del panel del WOD en la página de CrossHero classes.
    """
    try:
        dismiss_cookie_banners(page)
        page.wait_for_timeout(1000)

        wod_text = page.evaluate("""() => {
            // 1. Buscar tarjetas que contengan palabras claves de CrossFit
            const allElements = Array.from(document.querySelectorAll('div, section, article'));
            for (const el of allElements) {
                // Verificar que sea una tarjeta individual y no todo el body
                if (el.children.length > 1 && el.children.length < 30 && el.offsetHeight > 80 && el.offsetWidth < 800) {
                    const text = el.innerText || '';
                    if ((text.includes('Warmup') || text.includes('Metcon') || text.includes('Weightlifting')) &&
                        !text.includes('RESERVAR CLASE') && !text.includes('Ningún horario seleccionado')) {
                        return text;
                    }
                }
            }

            // 2. Fallback: buscar por selector de columnas de Bootstrap comunes
            for (const col of document.querySelectorAll('.col-md-6, .col-lg-6, .col-sm-12, .card-body')) {
                const t = col.innerText || '';
                if ((t.includes('Warmup') || t.includes('Metcon') || t.includes('Weightlifting')) && !t.includes('RESERVAS')) {
                    return t;
                }
            }

            return '';
        }""")

        return wod_text.strip()
    except Exception as e:
        print(f"   ⚠️ Advertencia al extraer texto de la página: {e}")
        return ""

def _decode_mime_header(value):
    """Decodifica encabezados MIME (Subject, From) a texto UTF-8."""
    if not value:
        return ""
    parts = decode_header(value)
    decoded = []
    for part, charset in parts:
        if isinstance(part, bytes):
            decoded.append(part.decode(charset or 'utf-8', errors='ignore'))
        else:
            decoded.append(str(part))
    return "".join(decoded)


def _extract_email_body(msg):
    """Extrae el texto plano y HTML limpio de un mensaje de correo."""
    plain_parts = []
    html_parts = []

    if msg.is_multipart():
        for part in msg.walk():
            ctype = part.get_content_type()
            disp = str(part.get("Content-Disposition") or "")
            if "attachment" in disp.lower():
                continue
            payload = part.get_payload(decode=True)
            if not payload:
                continue
            charset = part.get_content_charset() or 'utf-8'
            text = payload.decode(charset, errors='ignore')
            if ctype == "text/plain":
                plain_parts.append(text)
            elif ctype == "text/html":
                html_parts.append(text)
    else:
        payload = msg.get_payload(decode=True)
        if payload:
            charset = msg.get_content_charset() or 'utf-8'
            text = payload.decode(charset, errors='ignore')
            if msg.get_content_type() == "text/html":
                html_parts.append(text)
            else:
                plain_parts.append(text)

    sections = []
    if plain_parts:
        sections.append("\n".join(plain_parts))
    if html_parts:
        html = "\n".join(html_parts)
        html = re.sub(r'<(script|style)[^>]*>.*?</\1>', ' ', html, flags=re.IGNORECASE | re.DOTALL)
        text = re.sub(r'<[^>]+>', ' ', html)
        sections.append(unescape(re.sub(r'\s+', ' ', text)))
    return "\n".join(sections)


def extract_pin_from_text(subject, body):
    """
    Extrae el código PIN de 6 dígitos del asunto o cuerpo del correo de CrossHero.
    Soporta formatos juntos ('051343'), en dos bloques ('051 343') o espaciados ('0 5 1   3 4 3').
    Evita falsos positivos de URLs o códigos de color.
    """
    spaced_pin_re = r'(?<!\d)(\d[\s\-]{0,4}\d[\s\-]{0,4}\d[\s\-]{0,10}\d[\s\-]{0,4}\d[\s\-]{0,4}\d)(?!\d)'

    def _digits_only(s):
        return re.sub(r'\D', '', s)

    # 1. Buscar en el asunto primero
    subj_clean = (subject or "").replace('\xa0', ' ')
    subj_match = re.search(spaced_pin_re, subj_clean)
    if subj_match:
        return _digits_only(subj_match.group(1))

    # 2. Limpiar URLs y colores hex del cuerpo para no capturar números falsos
    cleaned = (body or "").replace('\xa0', ' ')
    cleaned = re.sub(r'https?://\S+', ' ', cleaned)
    cleaned = re.sub(r'#[0-9a-fA-F]{6}\b', ' ', cleaned)

    # 3. Priorizar un código de 6 dígitos cercano a palabras clave
    keyword_pattern = re.compile(
        r'(?:c[oó]digo|code|pin|otp|acceso|verificaci[oó]n)[^\d]{0,80}' + spaced_pin_re,
        re.IGNORECASE
    )
    kw_match = keyword_pattern.search(cleaned)
    if kw_match:
        return _digits_only(kw_match.group(1))

    # 4. Fallback: cualquier secuencia de 6 dígitos (juntos o espaciados) en el cuerpo limpio
    fallback_match = re.search(spaced_pin_re, cleaned)
    if fallback_match:
        return _digits_only(fallback_match.group(1))

    return None


def get_existing_imap_uids(imap_host, imap_port, imap_user, imap_password, folders=("INBOX",)):
    """
    Obtiene los UIDs actuales en las carpetas indicadas ANTES de solicitar el PIN,
    para asegurar que solo leamos el correo recién generado por CrossHero.
    """
    existing = {}
    mail = None
    try:
        mail = imaplib.IMAP4_SSL(imap_host, imap_port)
        mail.login(imap_user, imap_password)
        for folder in folders:
            status, _ = mail.select(folder, readonly=True)
            if status != "OK":
                continue
            status, data = mail.uid('search', None, 'ALL')
            if status == "OK" and data and data[0]:
                existing[folder] = set(data[0].split())
            else:
                existing[folder] = set()
    except Exception as e:
        print(f"   ❌ Error conectando a IMAP ({imap_host}:{imap_port}) como {imap_user}: {e}")
        raise
    finally:
        if mail is not None:
            try:
                mail.logout()
            except Exception:
                pass
    return existing


def wait_for_crosshero_pin_imap(
    imap_host,
    imap_port,
    imap_user,
    imap_password,
    existing_uids,
    timeout_seconds=120,
    poll_interval=4
):
    """
    Espera a que llegue un nuevo correo de CrossHero vía IMAP y extrae el PIN de 6 dígitos.
    Revisa INBOX y, si tarda, también [Gmail]/Spam.
    """
    print(f"📬 Esperando correo con PIN de CrossHero en {imap_user} (máx. {timeout_seconds}s)...")
    start_time = time.time()
    folders_to_check = list(existing_uids.keys()) or ["INBOX"]

    while time.time() - start_time < timeout_seconds:
        elapsed = int(time.time() - start_time)
        mail = None
        try:
            mail = imaplib.IMAP4_SSL(imap_host, imap_port)
            mail.login(imap_user, imap_password)

            for folder in folders_to_check:
                status, _ = mail.select(folder, readonly=True)
                if status != "OK":
                    continue
                status, data = mail.uid('search', None, 'ALL')
                if status != "OK" or not data or not data[0]:
                    continue

                current_uids = data[0].split()
                known_uids = existing_uids.get(folder, set())
                new_uids = [u for u in current_uids if u not in known_uids]

                # Revisar primero los más recientes
                for uid in reversed(new_uids):
                    f_status, msg_data = mail.uid('fetch', uid, '(RFC822)')
                    if f_status != "OK" or not msg_data or not msg_data[0]:
                        continue
                    raw_email = msg_data[0][1]
                    if not isinstance(raw_email, bytes):
                        continue

                    msg = email_lib.message_from_bytes(raw_email)
                    sender = _decode_mime_header(msg.get("From", ""))
                    subject = _decode_mime_header(msg.get("Subject", ""))
                    body = _extract_email_body(msg)

                    combined_meta = f"{sender} {subject} {body[:300]}".lower()
                    if "crosshero" in combined_meta:
                        pin = extract_pin_from_text(subject, body)
                        if pin:
                            print(f"✅ PIN recibido desde '{sender}' (asunto: '{subject}') tras {elapsed}s.")
                            return pin
                        else:
                            print(f"   ⚠️ Correo de CrossHero detectado ('{subject}'), pero no se encontró PIN de 6 dígitos.")
        except Exception as e:
            print(f"   ⚠️ Advertencia temporal en polling IMAP ({elapsed}s): {e}")
        finally:
            if mail is not None:
                try:
                    mail.logout()
                except Exception:
                    pass

        time.sleep(poll_interval)

    return None


def login_crosshero_with_pin(
    page,
    email,
    imap_user=None,
    imap_password=None,
    imap_host="imap.gmail.com",
    imap_port=993,
    ask_pin=False,
    screenshots_dir="artifacts/screenshots"
):
    """
    Ejecuta el flujo de inicio de sesión sin contraseña (PIN / OTP de 6 dígitos) en CrossHero.
    """
    existing_uids = {}
    if not ask_pin:
        if not imap_user or not imap_password:
            raise ValueError(
                "Faltan credenciales IMAP (IMAP_EMAIL / IMAP_PASSWORD) para leer el PIN automáticamente. "
                "También puedes ejecutar localmente con --ask-pin."
            )
        print(f"🔌 Verificando conexión IMAP ({imap_host}) antes de solicitar el PIN...")
        # Verificar INBOX y opcionalmente carpeta de Spam de Gmail
        candidate_folders = ("INBOX", "[Gmail]/Spam") if "gmail" in imap_host.lower() else ("INBOX",)
        existing_uids = get_existing_imap_uids(imap_host, imap_port, imap_user, imap_password, candidate_folders)
        print(f"✅ Conexión IMAP lista (carpetas monitoreadas: {', '.join(existing_uids.keys())}).")

    login_url = "https://crosshero.com/athletes/sign_in"
    print(f"\n🔑 [1/3] Navegando a login con PIN en {login_url}...")
    page.goto(login_url, wait_until="networkidle", timeout=30000)
    dismiss_cookie_banners(page)

    # Ingresar correo electrónico
    email_input = page.locator('#lg-email-input, input[name="athlete[email]"], input[type="email"]')
    if email_input.count() == 0:
        page.screenshot(path=os.path.join(screenshots_dir, "01_login_no_email_input.png"))
        raise RuntimeError("No se encontró el campo de correo electrónico en CrossHero.")

    print(f"✍️ Ingresando correo: {email}")
    email_input.first.fill(email)
    page.wait_for_timeout(400)

    # Verificar si hay reCAPTCHA visible antes de enviar
    recaptcha = page.locator('.lg-recaptcha:visible, iframe[src*="recaptcha"]:visible')
    if recaptcha.count() > 0:
        page.screenshot(path=os.path.join(screenshots_dir, "01_login_captcha.png"))
        raise RuntimeError("CrossHero mostró un CAPTCHA en el login. No es posible continuar automáticamente.")

    print("🔘 Solicitando envío de código PIN ('Continuar')...")
    submit_btn = page.locator('form[action*="request-otp"] button[type="submit"], button.lg-btn[type="submit"], button:has-text("Continuar")')
    if submit_btn.count() > 0:
        submit_btn.first.click()
    else:
        email_input.first.press("Enter")

    page.wait_for_load_state("networkidle", timeout=30000)
    page.wait_for_timeout(1500)
    dismiss_cookie_banners(page)

    otp_screen_path = os.path.join(screenshots_dir, "01a_otp_screen.png")
    page.screenshot(path=otp_screen_path)
    print(f"📸 Captura de pantalla OTP guardada en: {otp_screen_path}")

    # Verificar que efectivamente aparecieron los campos de PIN (.otp-box o input de código)
    otp_boxes = page.locator('.otp-box')
    single_otp_input = page.locator('input[name*="otp"], input[name*="code"], input[autocomplete="one-time-code"]')

    if otp_boxes.count() == 0 and single_otp_input.count() == 0:
        raise RuntimeError(
            f"No se detectaron campos para ingresar el PIN en {page.url}. "
            f"Revisa la captura '{otp_screen_path}'."
        )

    # Obtener el PIN (vía consola o IMAP)
    if ask_pin:
        pin = input("\n🔢 Ingresa el PIN de 6 dígitos enviado a tu correo: ").strip()
    else:
        pin = wait_for_crosshero_pin_imap(
            imap_host=imap_host,
            imap_port=imap_port,
            imap_user=imap_user,
            imap_password=imap_password,
            existing_uids=existing_uids,
            timeout_seconds=120,
            poll_interval=4
        )

    if not pin or not re.match(r'^\d{6}$', pin):
        raise RuntimeError("No se obtuvo un PIN válido de 6 dígitos dentro del tiempo límite.")

    print("✍️ Ingresando código PIN en CrossHero...")
    if otp_boxes.count() >= 6:
        for i, digit in enumerate(pin):
            box = otp_boxes.nth(i)
            box.click()
            box.fill(digit)
            page.wait_for_timeout(120)
    elif single_otp_input.count() > 0:
        single_otp_input.first.fill(pin)
    else:
        raise RuntimeError("No se pudo localizar el input de PIN para rellenar el código.")

    page.wait_for_timeout(400)

    # Enviar formulario de verificación de OTP (priorizando el form que contiene .otp-box)
    verify_btn = page.locator(
        'form:has(.otp-box) button[type="submit"], '
        'form:has(input[name*="otp"]) button[type="submit"], '
        'button.lg-btn[type="submit"]'
    )
    if verify_btn.count() > 0:
        print("🔘 Confirmando PIN...")
        verify_btn.first.click()
    else:
        page.keyboard.press("Enter")

    page.wait_for_load_state("networkidle", timeout=30000)
    page.wait_for_timeout(2000)


def run_sync(
    email,
    target_week="next",
    dry_run=True,
    publish_firebase=False,
    screenshots_dir="artifacts/screenshots",
    imap_email=None,
    imap_password=None,
    imap_host="imap.gmail.com",
    imap_port=993,
    ask_pin=False
):
    if not sync_playwright:
        print("❌ Error: Playwright no está instalado. Ejecuta: pip install playwright && playwright install chromium")
        sys.exit(1)

    os.makedirs(screenshots_dir, exist_ok=True)
    bolivia_today = datetime.datetime.now(BOLIVIA_TZ).date()
    effective_week = resolve_target_week(target_week, today=bolivia_today)
    target_dates = get_target_week_dates(effective_week, today=bolivia_today)
    week_label = f"AUTO -> {effective_week.upper()}" if target_week == "auto" else effective_week.upper()

    print("=" * 65)
    print(f"🤖 INICIANDO AGENTE EXTRACTOR CROSSHERO -> WOD-3640-TV")
    print(f"🕒 Fecha Bolivia (UTC-4): {bolivia_today.strftime('%Y-%m-%d')} ({SPANISH_DAY_ABBR[bolivia_today.weekday()]})")
    print(f"📅 Semana objetivo: {week_label} ({target_dates[0]['iso_date']} al {target_dates[-1]['iso_date']})")
    print(f"⚙️ Modo: {'[DRY-RUN / PRUEBAS]' if dry_run else '[PRODUCCIÓN]'} | Login: {'[PIN MANUAL]' if ask_pin else '[PIN IMAP AUTO]'}")
    print("=" * 65)

    weekly_result = {
        'domingo': [],
        'lunes': [],
        'martes': [],
        'miercoles': [],
        'jueves': [],
        'viernes': [],
        'sabado': []
    }

    with sync_playwright() as p:
        print("🌐 Lanzando navegador Chromium...")
        browser = p.chromium.launch(
            headless=True,
            args=[
                '--no-sandbox',
                '--disable-setuid-sandbox',
                '--disable-dev-shm-usage',
                '--disable-blink-features=AutomationControlled'
            ]
        )
        context = browser.new_context(
            viewport={'width': 1280, 'height': 800},
            user_agent='Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36'
        )
        page = context.new_page()

        # -----------------------------------------------------------------
        # PASO 1: LOGIN CON CÓDIGO PIN (OTP)
        # -----------------------------------------------------------------
        try:
            login_crosshero_with_pin(
                page=page,
                email=email,
                imap_user=imap_email or email,
                imap_password=imap_password,
                imap_host=imap_host,
                imap_port=imap_port,
                ask_pin=ask_pin,
                screenshots_dir=screenshots_dir
            )
        except Exception as e:
            print(f"❌ Error en el flujo de login con PIN: {e}")
            try:
                page.screenshot(path=os.path.join(screenshots_dir, "01_login_result.png"))
            except Exception:
                pass
            browser.close()
            sys.exit(1)

        # Captura de pantalla del estado tras el login
        login_screenshot_path = os.path.join(screenshots_dir, "01_login_result.png")
        page.screenshot(path=login_screenshot_path)
        print(f"📸 Captura de login guardada en: {login_screenshot_path}")

        current_url = page.url
        print(f"📍 URL actual tras login: {current_url}")
        if "sign_in" in current_url or "/login/" in current_url:
            print("❌ El login con PIN no redirigió correctamente. Revisa la captura '01_login_result.png'.")
            browser.close()
            sys.exit(1)
        else:
            print("✅ Login con PIN exitoso verificado.")

        # -----------------------------------------------------------------
        # PASO 2: EXTRAER DÍAS DE LA SEMANA (MIRAFLORES + CALACOTO FALLBACK)
        # -----------------------------------------------------------------
        print(f"\n📥 [2/3] Extrayendo los 7 días de la semana...")

        for idx, day_info in enumerate(target_dates):
            day_key = day_info['day_key']
            crosshero_date = day_info['crosshero_date']
            encoded_date = urllib.parse.quote(crosshero_date)

            print(f"\n--- 🗓️ Día {idx + 1}/7: {day_key.upper()} ({crosshero_date}) ---")

            # 1. Intentar sede Miraflores
            url_mira = f"https://crosshero.com/dashboard/classes?date={encoded_date}&program_id={PROGRAM_MIRAFLORES}"
            print(f"   🏢 Consultando Miraflores...")
            page.goto(url_mira, wait_until="networkidle", timeout=25000)
            dismiss_cookie_banners(page)

            day_screenshot = os.path.join(screenshots_dir, f"day_{idx+1}_{day_key}_miraflores.png")
            page.screenshot(path=day_screenshot)

            raw_wod = extract_wod_from_page(page)
            blocks = parse_card_text_to_blocks(raw_wod)

            # 2. Si Miraflores está vacío, intentar Calacoto (Fallback anti-olvido)
            if not blocks:
                print(f"   ⚠️ Miraflores sin WOD cargado. Consultando Calacoto como respaldo...")
                url_cala = f"https://crosshero.com/dashboard/classes?date={encoded_date}&program_id={PROGRAM_CALACOTO}"
                page.goto(url_cala, wait_until="networkidle", timeout=25000)
                dismiss_cookie_banners(page)

                day_screenshot_cala = os.path.join(screenshots_dir, f"day_{idx+1}_{day_key}_calacoto.png")
                page.screenshot(path=day_screenshot_cala)

                raw_wod_cala = extract_wod_from_page(page)
                blocks = parse_card_text_to_blocks(raw_wod_cala)
                if blocks:
                    print(f"   ✅ ¡Se recuperó el WOD desde Calacoto ({len(blocks)} bloques encontrados)!")
            else:
                print(f"   ✅ Miraflores: {len(blocks)} bloques encontrados.")

            if blocks:
                weekly_result[day_key] = blocks
                for b in blocks:
                    print(f"      🔹 [{b['titulo']}] ({len(b['contenido'])} caracteres)")
            else:
                print(f"      ⚪ Sin ejercicios programados (Descanso / Pendiente).")
                weekly_result[day_key] = [{
                    'titulo': 'DESCANSO',
                    'contenido': 'Box Cerrado / Open Box'
                }]

        browser.close()

    # -----------------------------------------------------------------
    # PASO 3: GUARDAR ARTEFACTOS Y PUBLICAR
    # -----------------------------------------------------------------
    output_json_path = "extracted_wods.json"
    with open(output_json_path, 'w', encoding='utf-8') as f:
        json.dump(weekly_result, f, ensure_ascii=False, indent=2)

    print("\n" + "=" * 65)
    print(f"🎉 EXTRACCIÓN FINALIZADA CON ÉXITO")
    print(f"📁 JSON estructurado guardado en: {output_json_path}")
    print("=" * 65)

    return weekly_result

def generate_ts_code(wod_data):
    """Genera código TypeScript para wods.data.ts a partir del diccionario de WODs."""
    ts_lines = ["import { DayWods } from '../models/wod.model';\n"]
    ts_lines.append("export const WODS_DATA: DayWods = {")

    days_order = ['domingo', 'lunes', 'martes', 'miercoles', 'jueves', 'viernes', 'sabado']

    for day in days_order:
        items = wod_data.get(day, [])
        ts_lines.append(f"  {day}: [")
        for item in items:
            title = item['titulo'].replace("'", "\\'")
            content = item['contenido'].replace('`', '\\`').replace('${', '\\${')
            ts_lines.append("    {")
            ts_lines.append(f"      titulo: '{title}',")
            ts_lines.append(f"      contenido: `{content}`")
            ts_lines.append("    },")
        ts_lines.append("  ],")

    ts_lines.append("};\n")
    return "\n".join(ts_lines)

def update_offline_wods_file(weekly_result):
    """Actualiza src/app/core/data/wods.data.ts para el respaldo offline del sistema."""
    try:
        project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        target_path = os.path.join(project_root, "src", "app", "core", "data", "wods.data.ts")
        ts_code = generate_ts_code(weekly_result)
        with open(target_path, 'w', encoding='utf-8') as f:
            f.write(ts_code)
        print(f"💾 Respaldo offline estático actualizado en: {target_path}")
        return True
    except Exception as e:
        print(f"⚠️ Error al actualizar archivo de respaldo offline: {e}")
        return False

def publish_to_wod_tv(weekly_result, admin_email, admin_password):
    """
    Inicia sesión con la cuenta de Administrador de WOD-TV,
    publica la rutina en weeklyWods y registra la auditoría.
    """
    import requests

    api_key = os.environ.get("FIREBASE_API_KEY", "AIzaSyCC3idHLHcFFcGOAbdJGtuWYsrV0PFf8Oc")
    db_url = os.environ.get("FIREBASE_DATABASE_URL", "https://crosssfit--3640-tv-default-rtdb.firebaseio.com").rstrip("/")

    print(f"\n🔐 [3/3] Autenticando en WOD-TV como Administrador ({admin_email})...")
    auth_url = f"https://identitytoolkit.googleapis.com/v1/accounts:signInWithPassword?key={api_key}"
    auth_payload = {
        "email": admin_email,
        "password": admin_password,
        "returnSecureToken": True
    }

    try:
        auth_resp = requests.post(auth_url, json=auth_payload, timeout=15)
        if auth_resp.status_code != 200:
            print(f"❌ Error al iniciar sesión en WOD-TV ({auth_resp.status_code}): {auth_resp.text}")
            return False

        id_token = auth_resp.json().get("idToken")
        print("✅ Sesión de Super Administrador iniciada correctamente.")

        # 1. Guardar weeklyWods
        wods_endpoint = f"{db_url}/weeklyWods.json?auth={id_token}"
        print(f"☁️ Publicando WODs semanales a las pantallas de los televisores...")
        put_resp = requests.put(wods_endpoint, json=weekly_result, timeout=15)

        if put_resp.status_code in [200, 201]:
            print("🎉 ¡WODS SEMANALES PUBLICADOS EXITOSAMENTE EN LAS PANTALLAS DEL BOX!")
        else:
            print(f"❌ Error al guardar WODs en las pantallas ({put_resp.status_code}): {put_resp.text}")
            return False

        # 2. Registrar en Auditoría (activityLogs) de WOD-TV
        now = datetime.datetime.now()
        log_entry = {
            "timestamp": int(now.timestamp() * 1000),
            "formattedDate": now.strftime("%d/%m/%Y %H:%M"),
            "email": admin_email,
            "action": "Publicación Automática CrossHero",
            "details": "Agente Autónomo sincronizó los 7 días de la semana con éxito"
        }
        log_endpoint = f"{db_url}/activityLogs.json?auth={id_token}"
        try:
            requests.post(log_endpoint, json=log_entry, timeout=10)
            print("📋 Registro de auditoría guardado en el panel de WOD-TV.")
        except Exception as e:
            print(f"⚠️ Nota de auditoría: {e}")

        return True
    except Exception as e:
        print(f"❌ Error de conexión con WOD-TV: {e}")
        return False

def main():
    parser = argparse.ArgumentParser(description="Extractor de WODs de CrossHero para WOD-3640-TV")
    parser.add_argument("--email", default=os.environ.get("CROSSHERO_EMAIL"), help="Correo de la cuenta de CrossHero")
    parser.add_argument("--imap-email", default=os.environ.get("IMAP_EMAIL"), help="Correo del buzón IMAP (si es distinto a CROSSHERO_EMAIL, ej. cuenta bot con reenvío)")
    parser.add_argument("--imap-password", default=os.environ.get("IMAP_PASSWORD"), help="Contraseña de aplicación (App Password) del buzón IMAP")
    parser.add_argument("--imap-host", default=os.environ.get("IMAP_HOST", "imap.gmail.com"), help="Servidor IMAP (default: imap.gmail.com)")
    parser.add_argument("--imap-port", type=int, default=int(os.environ.get("IMAP_PORT", "993")), help="Puerto IMAP SSL (default: 993)")
    parser.add_argument("--ask-pin", action="store_true", default=False, help="Modo manual local: pedir el PIN por consola en lugar de leerlo por IMAP")
    parser.add_argument("--admin-email", default=os.environ.get("WOD_TV_ADMIN_EMAIL"))
    parser.add_argument("--admin-password", default=os.environ.get("WOD_TV_ADMIN_PASSWORD"))
    parser.add_argument("--target-week", choices=["auto", "current", "next"], default="auto")
    parser.add_argument("--dry-run", action="store_true", default=False, help="Solo extraer y guardar localmente sin publicar a Firebase")
    parser.add_argument("--publish", action="store_true", default=False, help="Publicar el resultado directamente a Firebase usando credenciales de WOD-TV")
    parser.add_argument("--update-offline", action="store_true", default=False, help="Actualizar archivo estático wods.data.ts")
    parser.add_argument("--screenshots-dir", default="artifacts/screenshots")

    args = parser.parse_args()

    if not args.email:
        print("❌ Error: Debes proporcionar el correo de CrossHero vía --email o variable de entorno CROSSHERO_EMAIL.")
        sys.exit(1)

    if not args.ask_pin and not args.imap_password:
        print("❌ Error: Debes proporcionar IMAP_PASSWORD (App Password de Gmail) vía --imap-password o variable de entorno IMAP_PASSWORD, o bien usar --ask-pin para ingresarlo manualmente.")
        sys.exit(1)

    is_dry_run = not args.publish

    weekly_result = run_sync(
        email=args.email,
        target_week=args.target_week,
        dry_run=is_dry_run,
        publish_firebase=args.publish,
        screenshots_dir=args.screenshots_dir,
        imap_email=args.imap_email or args.email,
        imap_password=args.imap_password,
        imap_host=args.imap_host,
        imap_port=args.imap_port,
        ask_pin=args.ask_pin
    )

    # Protección anti-sobrescritura: si los 7 días salieron vacíos (DESCANSO), no pisar Firebase ni wods.data.ts
    has_real_wods = any(
        any(b.get('titulo') != 'DESCANSO' for b in blocks)
        for blocks in weekly_result.values()
    )
    if not has_real_wods:
        print("⚠️ ADVERTENCIA: No se extrajo ningún WOD real en los 7 días. Se omite la actualización de wods.data.ts y Firebase para no borrar la programación existente.")
        if args.publish:
            sys.exit(1)
        return

    if args.publish or args.update_offline:
        update_offline_wods_file(weekly_result)

    if args.publish:
        admin_mail = args.admin_email or os.environ.get("WOD_TV_ADMIN_EMAIL")
        admin_pass = args.admin_password or os.environ.get("WOD_TV_ADMIN_PASSWORD")
        if not admin_mail or not admin_pass:
            print("⚠️ No se proporcionaron las credenciales completas de Administrador de WOD-TV (WOD_TV_ADMIN_EMAIL, WOD_TV_ADMIN_PASSWORD). No se pudo publicar.")
            sys.exit(1)
        else:
            ok = publish_to_wod_tv(weekly_result, admin_mail, admin_pass)
            if not ok:
                sys.exit(1)

if __name__ == '__main__':
    main()
