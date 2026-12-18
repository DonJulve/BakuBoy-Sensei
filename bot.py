#!/usr/bin/env python3
"""
Japan Collector Assistant Bot (Bakugan/BakuTech & Nintendo)
Diseñado para Raspberry Pi 5 (ARM64) con Docker, SQLite (WAL) y APScheduler en Asia/Tokyo.
"""

import logging
import re
import uuid
from datetime import date, datetime, timedelta
from functools import wraps
from urllib.parse import quote_plus

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger
from telegram import (
    BotCommand,
    BotCommandScopeAllPrivateChats,
    BotCommandScopeChat,
    BotCommandScopeDefault,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Update,
)
from telegram.constants import ParseMode
from telegram.error import BadRequest
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from core import (
    ALLOWED_USER_ID,
    DB_PATH,
    GEMINI_API_KEY,
    JST,
    OLLAMA_URL,
    RECEIPTS_DIR,
    STORES_PATH,
    TAX_FREE_MIN_JPY,
    TELEGRAM_BOT_TOKEN,
    VALID_CONDITIONS,
    build_balance_summary,
    build_daily_summary,
    build_tax_free_message,
    check_budget_warning,
    evaluate_price_data,
    fetch_wiki_thumbnails,
    format_distance,
    format_jpy,
    fuzzy_find_friend_request,
    fuzzy_find_store,
    fuzzy_find_wishlist_item,
    get_budget_summary,
    get_db_connection,
    get_friends_summary,
    get_jpy_to_eur_rate,
    get_store_status_for_date,
    get_visited_stores,
    haversine_km,
    identify_product_from_image,
    init_db,
    load_json_file,
    market_search_urls,
    md_escape,
    parse_yen_amount,
    reference_wiki_urls,
    set_budget_eur,
    toggle_store_visited,
    translate_es_ja,
)

logging.basicConfig(
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("bakuboy-sensei-bot")


# ---------------------------------------------------------------------------
# Seguridad: Restricción estricta a ALLOWED_USER_ID
# ---------------------------------------------------------------------------
def restricted(func):
    """Decorador que restringe el acceso únicamente a ALLOWED_USER_ID."""

    @wraps(func)
    async def wrapped(update: Update, context: ContextTypes.DEFAULT_TYPE, *args, **kwargs):
        user = update.effective_user
        if not user or user.id != ALLOWED_USER_ID:
            uid = user.id if user else "desconocido"
            logger.warning("Acceso denegado a usuario no autorizado: %s", uid)
            return
        return await func(update, context, *args, **kwargs)

    return wrapped


# ---------------------------------------------------------------------------
# Helpers de Compra y Evaluación
# ---------------------------------------------------------------------------
async def mark_item_purchased(item_id: int, paid_jpy: int) -> tuple[bool, str]:
    """Marca un artículo como comprado en SQLite y devuelve (ok, mensaje)."""
    with get_db_connection() as conn:
        item = conn.execute(
            "SELECT * FROM wishlist WHERE id = ? AND purchased = 0", (item_id,)
        ).fetchone()
        if item is None:
            return False, f"[Error] El artículo `#{item_id}` no existe o ya estaba comprado."

        rate, _, _ = await get_jpy_to_eur_rate()
        paid_eur = round(paid_jpy * rate, 2)
        now_iso = datetime.now(JST).isoformat()

        is_tf = 1 if paid_jpy >= TAX_FREE_MIN_JPY else 0
        conn.execute(
            """
            UPDATE wishlist
            SET purchased = 1,
                paid_price_jpy = ?,
                paid_price_eur = ?,
                purchased_at = ?,
                tax_free = ?
            WHERE id = ?
            """,
            (paid_jpy, paid_eur, now_iso, is_tf, item_id),
        )
        conn.commit()

    budget = get_budget_summary()
    warning = check_budget_warning(budget)
    msg = (
        f"*Compra registrada*\n"
        f"• Artículo: `#{item['id']}` [{md_escape(item['category'])} | {md_escape(item['condition'])}] *{md_escape(item['name'])}*\n"
        f"• Pagado: *{format_jpy(paid_jpy)}* (~*{paid_eur:.2f} €*)\n\n"
        f"*Presupuesto:*\n"
        f"• Gasto acumulado: {format_jpy(budget['total_jpy'])} (*{budget['total_eur']:.2f} €*)\n"
        f"• Presupuesto actual: {budget['budget_eur']:.2f} €\n"
        f"• *Restante:* *{budget['remaining_eur']:.2f} €*"
    )
    if warning:
        msg += f"\n\n*{warning}*"
    return True, msg


async def build_price_reply_and_keyboard(
    query_name: str, price_jpy: int, context: ContextTypes.DEFAULT_TYPE
) -> tuple[str, InlineKeyboardMarkup]:
    """Genera el texto de evaluación y los botones inline de acción rápida."""
    data = await evaluate_price_data(query_name, price_jpy)
    urls = data["market_urls"]

    lines = [
        f"*Evaluación:* `{query_name}` — *{format_jpy(price_jpy)}*",
        f"*En Euros:* *{data['price_eur']:.2f} €* _(1 JPY = {data['rate']:.5f} EUR | {data['fx_source']})_",
    ]
    if data["is_fallback"]:
        lines.append("[Aviso] _Usando tasa de respaldo por fallo temporal de la API de divisa._")

    if data["tax_free_applies"]:
        lines.append(
            f"*Tax-Free (>= 5.500 ¥):* Aplica -> pagas *{format_jpy(price_jpy)}* en caja; "
            f"reembolso aeropuerto ~*{format_jpy(data['tax_free_refund_jpy'])}* "
            f"(neto ~*{format_jpy(data['tax_free_jpy'])}* / *{data['tax_free_eur']:.2f} €*)"
        )
    else:
        lines.append("*Tax-Free:* No aplica (< 5.500 ¥ IVA incl.)")

    buttons = []
    item = data["item"]

    if item is None:
        lines.append("\n_No encontrado en tu wishlist._")
        # Guardar consulta temporal para botones inline (límite 64 bytes en callback_data)
        token = uuid.uuid4().hex[:8]
        pending_adds = context.user_data.setdefault("pending_adds", {})
        pending_adds[token] = {"name": query_name, "price": price_jpy}
        buttons.append(
            [
                InlineKeyboardButton("+ Añadir BakuTech", callback_data=f"qadd:BakuTech:{token}"),
                InlineKeyboardButton("+ Añadir Nintendo", callback_data=f"qadd:Nintendo:{token}"),
            ]
        )
    else:
        max_jpy = int(item["max_price_jpy"])
        max_eur = max_jpy * data["rate"]
        status_tag = " _(ya comprado)_" if item["purchased"] else ""
        lines.append(
            f"\n*Objetivo:* `#{item['id']}` [{md_escape(item['category'])} | {md_escape(item['condition'])}] "
            f"*{md_escape(item['name'])}*{status_tag}\n"
            f"*Máximo fijado:* {format_jpy(max_jpy)} (~{max_eur:.2f} €)\n"
            f"*Veredicto:* {data['verdict_label']}"
        )
        if data["tax_free_saves_budget"]:
            lines.append("_Con el descuento Tax-Free SÍ entra dentro de tu máximo._")

        if not item["purchased"]:
            buttons.append(
                [
                    InlineKeyboardButton(
                        f"Marcar comprado ({format_jpy(price_jpy)})",
                        callback_data=f"qbuy:{item['id']}:{price_jpy}",
                    )
                ]
            )

    lines.append(
        f"\n*Comprobar mercado JP:* "
        f"[Mandarake]({urls['mandarake']}) · [Suruga-ya]({urls['surugaya']}) · "
        f"[Mercari]({urls['mercari']}) · [Yahoo Auctions]({urls['yahoo_auctions']}) · "
        f"[JPFans]({urls['jpfans']})"
    )

    return "\n".join(lines), InlineKeyboardMarkup(buttons)


# ---------------------------------------------------------------------------
# Jobs de APScheduler (Alertas 07:30 JST, Balance 00:00 JST + Auto-Backup SQLite)
# ---------------------------------------------------------------------------
async def daily_morning_alert(app: Application) -> None:
    """Envía el resumen diario a las 07:30 JST del 18 dic al 2 ene."""
    today_jst = datetime.now(JST).date()
    if not (date(2026, 12, 18) <= today_jst <= date(2027, 1, 2)):
        return
    if not ALLOWED_USER_ID:
        return

    message = build_daily_summary(today_jst)
    try:
        await app.bot.send_message(
            chat_id=ALLOWED_USER_ID,
            text=message,
            parse_mode=ParseMode.MARKDOWN,
            disable_web_page_preview=True,
        )
        logger.info("Alerta diaria 07:30 JST enviada (%s).", today_jst)
    except Exception as exc:
        logger.error("Error enviando alerta diaria: %s", exc)


async def daily_evening_summary(app: Application) -> None:
    """Envía el balance del día recién terminado a las 00:00 JST (del 16 dic al 2 ene)."""
    target_date = datetime.now(JST).date() - timedelta(days=1)
    if not (date(2026, 12, 16) <= target_date <= date(2027, 1, 2)):
        return
    if not ALLOWED_USER_ID:
        return

    text = build_balance_summary(target_date)
    try:
        await app.bot.send_message(
            chat_id=ALLOWED_USER_ID,
            text=text,
            parse_mode=ParseMode.MARKDOWN,
        )
        logger.info("Balance de medianoche 00:00 JST enviado (día %s).", target_date)
    except Exception as exc:
        logger.error("Error enviando balance de medianoche: %s", exc)


async def daily_closing_reminder(app: Application) -> None:
    """Aviso proactivo a las 19:00 JST del 18 dic al 2 ene (1h antes de cierres habituales)."""
    today_jst = datetime.now(JST).date()
    if not (date(2026, 12, 18) <= today_jst <= date(2027, 1, 2)):
        return
    if not ALLOWED_USER_ID:
        return

    try:
        await app.bot.send_message(
            chat_id=ALLOWED_USER_ID,
            text=(
                "*Aviso de cierre (19:00 JST):* Muchas tiendas de coleccionismo "
                "(Mandarake, Jungle, Super Potato, Nintendo) cierran a las 20:00 JST. "
                "Si vas a comprar algo con Tax-Free, ve pasando por caja con tu pasaporte."
            ),
            parse_mode=ParseMode.MARKDOWN,
        )
    except Exception as exc:
        logger.error("Error enviando aviso de cierre 19:00 JST: %s", exc)


async def send_db_backup(app: Application) -> None:
    """Envía una copia de hunter.db al usuario por Telegram."""
    if not ALLOWED_USER_ID or not DB_PATH.exists():
        return
    stamp = datetime.now(JST).strftime("%Y-%m-%d_%H%M")
    try:
        with DB_PATH.open("rb") as f:
            await app.bot.send_document(
                chat_id=ALLOWED_USER_ID,
                document=f,
                filename=f"hunter_backup_{stamp}.db",
                caption=f"*Backup automático SQLite* ({stamp} JST)",
                parse_mode=ParseMode.MARKDOWN,
            )
        logger.info("Backup SQLite enviado por Telegram (%s).", stamp)
    except Exception as exc:
        logger.error("Error enviando backup SQLite: %s", exc)


# ---------------------------------------------------------------------------
# Handlers de Comandos y Callbacks
# ---------------------------------------------------------------------------
@restricted
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Mensaje de bienvenida y guía rápida de comandos."""
    text = (
        "*BakuBoy-Sensei Bot activo*\n"
        "Especializado en caza de *Bakugan/BakuTech* y *Nintendo*.\n\n"
        "*Evaluación y Wishlist:*\n"
        "• `/p <nombre> <yenes>` o `<nombre> <yenes>` — Evalúa precio, EUR, Tax-Free, links de mercado y botones rápidos.\n"
        "• `/add <cat> [CIB|Suelto|Junk] <nombre> <max_jpy>` — Añade objetivo.\n"
        "• `/comprado <id_o_nombre> <pagado_jpy>` — Registra compra de la wishlist.\n"
        "• `/compra <cat> [CIB|Suelto|Junk] <nombre> <pagado_jpy>` — Compra directa sin wishlist.\n"
        "• `/lista` — Pendientes y presupuesto restante.\n"
        "• `/comprados` — Historial de artículos ya comprados.\n"
        "• `/presupuesto [eur]` — Consulta o cambia tu presupuesto en EUR.\n"
        "• `/borrar <id>` — Elimina un artículo.\n\n"
        "*Ruta, Tiendas y Utilidades:*\n"
        "• `/hoy [YYYY-MM-DD]` — Itinerario, tiendas y avisos del día.\n"
        "• `/resumen [YYYY-MM-DD]` — Balance de compras, gasto y presupuesto.\n"
        "• `/tiendas [ciudad]` — Tiendas clave por ciudad (Osaka, Kioto, Kanazawa, Nagano, Tokio).\n"
        "• `/visitada <nombre>` — Marca o desmarca una tienda como visitada.\n"
        "• `/eur <importe>` — Convierte euros (EUR) a yenes (JPY).\n"
        "• `/yen <importe>` — Convierte yenes (JPY) a euros (EUR).\n"
        "• `/taxfree` — Compras Tax-Free para reclamar en aeropuerto.\n"
        "• `/comparar <nombre>` — Enlaces de comparativa en JPFans, Mandarake, Suruga-ya, Mercari y Yahoo.\n"
        "• `/recordatorio <30m|2h|HH:MM> <texto>` — Programa una alerta puntual en hora JST.\n"
        "• `/japones` — Glosario rápido para etiquetas de tiendas japonesas.\n"
        "• `/frases` — Frases en japonés para enseñar al dependiente en tienda.\n"
        "• `/backup` — Descarga copia de seguridad de tu base de datos.\n"
        "• *Enviar ubicación* — Las 3 tiendas más cercanas con enlace a Maps.\n"
        "• *Enviar foto* — Guarda el ticket en el servidor (añade `T1` o `#5` en el pie para asociarlo)."
    )
    await update.message.reply_text(text, parse_mode=ParseMode.MARKDOWN)


@restricted
async def cmd_eur_to_jpy(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handler de /eur <importe>: convierte euros a yenes (JPY)."""
    if not context.args:
        await update.message.reply_text(
            "Uso: `/eur <importe>`\nEjemplo: `/eur 50`",
            parse_mode=ParseMode.MARKDOWN,
        )
        return

    raw = context.args[0].replace(",", ".").replace("€", "").strip()
    try:
        eur = float(raw)
    except ValueError:
        await update.message.reply_text("Introduce un importe válido en euros (ej. `/eur 50`).", parse_mode=ParseMode.MARKDOWN)
        return

    if eur <= 0:
        await update.message.reply_text("El importe debe ser mayor que 0.")
        return

    rate, is_fallback, fx_source = await get_jpy_to_eur_rate()
    jpy = int(round(eur / rate))
    msg = (
        f"*{eur:.2f} €* ≈ *{format_jpy(jpy)}*\n"
        f"_(1 JPY = {rate:.5f} EUR | {fx_source})_"
    )
    if is_fallback:
        msg += "\n_[Aviso] Usando tasa de respaldo._"
    await update.message.reply_text(msg, parse_mode=ParseMode.MARKDOWN)


@restricted
async def cmd_jpy_to_eur(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handler de /yen <importe>: convierte yenes (JPY) a euros (EUR)."""
    if not context.args:
        await update.message.reply_text(
            "Uso: `/yen <importe>`\nEjemplo: `/yen 12000`",
            parse_mode=ParseMode.MARKDOWN,
        )
        return

    jpy = parse_yen_amount(context.args[0])
    if jpy is None:
        await update.message.reply_text("Introduce un importe válido en yenes (ej. `/yen 12000`).", parse_mode=ParseMode.MARKDOWN)
        return

    rate, is_fallback, fx_source = await get_jpy_to_eur_rate()
    eur = round(jpy * rate, 2)
    msg = (
        f"*{format_jpy(jpy)}* ≈ *{eur:.2f} €*\n"
        f"_(1 JPY = {rate:.5f} EUR | {fx_source})_"
    )
    if is_fallback:
        msg += "\n_[Aviso] Usando tasa de respaldo._"
    await update.message.reply_text(msg, parse_mode=ParseMode.MARKDOWN)


@restricted
async def cmd_taxfree(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handler de /taxfree: muestra compras Tax-Free y reembolso estimado en aeropuerto."""
    rate, _, _ = await get_jpy_to_eur_rate()
    await update.message.reply_text(
        build_tax_free_message(rate),
        parse_mode=ParseMode.MARKDOWN,
    )


@restricted
async def cmd_price(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handler de /p <nombre> <yenes>."""
    args = context.args
    if not args or len(args) < 2:
        await update.message.reply_text(
            "Uso: `/p <nombre> <yenes>`\nEjemplo: `/p Helios MK 2 4800`",
            parse_mode=ParseMode.MARKDOWN,
        )
        return

    price_jpy = parse_yen_amount(args[-1])
    if price_jpy is None:
        await update.message.reply_text("El último parámetro debe ser un precio válido en yenes (ej. `4800`).")
        return

    query_name = " ".join(args[:-1]).strip()
    reply, markup = await build_price_reply_and_keyboard(query_name, price_jpy, context)
    await update.message.reply_text(
        reply,
        parse_mode=ParseMode.MARKDOWN,
        reply_markup=markup,
        disable_web_page_preview=True,
    )


@restricted
async def handle_direct_price_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Permite escribir directamente '<nombre> <yenes>' sin usar /p."""
    text = (update.message.text or "").strip()
    match = re.match(r"^(.+?)\s+([¥￥]?\d[\d,\.]*\s*(?:jpy|yenes|yen)?)$", text, re.IGNORECASE)
    if not match:
        await update.message.reply_text(
            "No entendí el formato. Para evaluar escribe `<nombre> <yenes>` "
            "(ej. `GameBoy Micro 15000`) o `/start` para ver comandos.",
            parse_mode=ParseMode.MARKDOWN,
        )
        return

    query_name = match.group(1).strip()
    price_jpy = parse_yen_amount(match.group(2))
    if price_jpy is None:
        await update.message.reply_text("Introduce un importe válido en yenes.")
        return

    reply, markup = await build_price_reply_and_keyboard(query_name, price_jpy, context)
    await update.message.reply_text(
        reply,
        parse_mode=ParseMode.MARKDOWN,
        reply_markup=markup,
        disable_web_page_preview=True,
    )


def _build_store_visit_keyboard(
    store_indices: list[int], stores: list[dict], visited: set[str]
) -> InlineKeyboardMarkup:
    """Construye botones inline para marcar o desmarcar tiendas como visitadas."""
    rows = []
    for idx in store_indices:
        name = stores[idx]["name"]
        label = f"✅ Visitada: {name}" if name in visited else f"Marcar visitada: {name}"
        rows.append([InlineKeyboardButton(label, callback_data=f"visit:{idx}")])
    return InlineKeyboardMarkup(rows)


@restricted
async def handle_inline_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Gestiona pulsaciones de botones inline (compra rápida, añadir o tienda visitada)."""
    query = update.callback_query
    data = query.data or ""

    if data.startswith("visit:"):
        try:
            idx = int(data.split(":", 1)[1])
        except ValueError:
            await query.answer("Tienda inválida.")
            return
        stores = load_json_file(STORES_PATH)
        if not (0 <= idx < len(stores)):
            await query.answer("Tienda no encontrada.")
            return

        store_name = stores[idx]["name"]
        new_state = toggle_store_visited(store_name)
        visited = get_visited_stores()

        # Reconstruye el teclado actualizando el estado de los botones existentes
        current_markup = query.message.reply_markup
        indices: list[int] = []
        if current_markup and current_markup.inline_keyboard:
            for row in current_markup.inline_keyboard:
                for btn in row:
                    cb = btn.callback_data or ""
                    if cb.startswith("visit:"):
                        try:
                            indices.append(int(cb.split(":", 1)[1]))
                        except ValueError:
                            pass
        if not indices:
            indices = [idx]

        await query.answer(
            f"{'Visitada' if new_state else 'Pendiente'}: {store_name}"[:190]
        )
        await query.edit_message_reply_markup(
            reply_markup=_build_store_visit_keyboard(indices, stores, visited)
        )
        return

    await query.answer()

    if data.startswith("qbuy:"):
        _, item_id_str, price_str = data.split(":", 2)
        ok, msg = await mark_item_purchased(int(item_id_str), int(price_str))
        await query.edit_message_reply_markup(reply_markup=None)
        await query.message.reply_text(msg, parse_mode=ParseMode.MARKDOWN)
        return

    if data.startswith("qadd:"):
        _, category, token = data.split(":", 2)
        pending_adds = context.user_data.get("pending_adds", {})
        info = pending_adds.pop(token, None)
        if not info:
            await query.message.reply_text("Esa acción expiró. Usa `/add` manualmente.", parse_mode=ParseMode.MARKDOWN)
            return

        now_iso = datetime.now(JST).isoformat()
        with get_db_connection() as conn:
            cur = conn.execute(
                """
                INSERT INTO wishlist (category, name, condition, max_price_jpy, created_at)
                VALUES (?, ?, 'Cualquiera', ?, ?)
                """,
                (category, info["name"], info["price"], now_iso),
            )
            conn.commit()
            item_id = cur.lastrowid

        await query.edit_message_reply_markup(reply_markup=None)
        await query.message.reply_text(
            f"*Añadido a wishlist:* `#{item_id}` [{category}] *{info['name']}* — Máx: {format_jpy(info['price'])}",
            parse_mode=ParseMode.MARKDOWN,
        )
        return

    if data.startswith("qfbuy:"):
        _, fid_str, price_str = data.split(":", 2)
        ok, msg = await mark_friend_item_purchased(int(fid_str), int(price_str))
        await query.edit_message_reply_markup(reply_markup=None)
        await query.message.reply_text(msg, parse_mode=ParseMode.MARKDOWN)


@restricted
async def cmd_add(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handler de /add <categoria> [CIB|Suelto|Junk] <nombre> <precio_max_jpy>."""
    args = context.args
    if not args or len(args) < 3:
        await update.message.reply_text(
            "Uso: `/add <categoría> [CIB|Suelto|Junk] <nombre> <max_jpy>`\n"
            "Ejemplos:\n"
            "• `/add Bakugan Helios MK 2 5000`\n"
            "• `/add Nintendo CIB Pokemon Esmeralda 12000`",
            parse_mode=ParseMode.MARKDOWN,
        )
        return

    category = args[0].strip()
    max_price_jpy = parse_yen_amount(args[-1])
    if max_price_jpy is None:
        await update.message.reply_text("El precio máximo debe ser un entero positivo en yenes.")
        return

    middle = list(args[1:-1])
    condition = "Cualquiera"
    if len(middle) >= 2 and middle[0].lower() in VALID_CONDITIONS:
        condition = VALID_CONDITIONS[middle[0].lower()]
        middle = middle[1:]

    name = " ".join(middle).strip()
    if not name:
        await update.message.reply_text("Debes indicar el nombre del artículo.")
        return

    now_iso = datetime.now(JST).isoformat()
    with get_db_connection() as conn:
        cursor = conn.execute(
            """
            INSERT INTO wishlist (category, name, condition, max_price_jpy, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (category, name, condition, max_price_jpy, now_iso),
        )
        conn.commit()
        item_id = cursor.lastrowid

    rate, _, _ = await get_jpy_to_eur_rate()
    await update.message.reply_text(
        f"*Añadido a la wishlist*\n"
        f"• ID: `#{item_id}`\n"
        f"• Categoría: *{category}* | Estado: *{condition}*\n"
        f"• Artículo: *{name}*\n"
        f"• Máximo: {format_jpy(max_price_jpy)} (~{max_price_jpy * rate:.2f} €)",
        parse_mode=ParseMode.MARKDOWN,
    )


@restricted
async def cmd_purchased(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handler de /comprado <id_o_nombre> <precio_pagado_jpy>."""
    args = context.args
    if not args or len(args) < 2:
        await update.message.reply_text(
            "Uso: `/comprado <id_o_nombre> <precio_pagado_jpy>`\n"
            "Ejemplo: `/comprado 1 4200` o `/comprado Helios MK 2 4200`",
            parse_mode=ParseMode.MARKDOWN,
        )
        return

    paid_jpy = parse_yen_amount(args[-1])
    if paid_jpy is None:
        await update.message.reply_text("El precio pagado debe ser un entero positivo en yenes.")
        return

    target = " ".join(args[:-1]).strip()
    item_id = None

    if target.lstrip("#").isdigit():
        item_id = int(target.lstrip("#"))
    else:
        found = fuzzy_find_wishlist_item(target, include_purchased=False)
        if found is not None:
            item_id = int(found["id"])

    if item_id is None:
        await update.message.reply_text(
            f"No encontré ningún artículo pendiente que coincida con `{target}`.",
            parse_mode=ParseMode.MARKDOWN,
        )
        return

    _, msg = await mark_item_purchased(item_id, paid_jpy)
    await update.message.reply_text(msg, parse_mode=ParseMode.MARKDOWN)


@restricted
async def cmd_jpy_to_eur(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handler de /yen <importe>: convierte yenes (JPY) a euros (EUR)."""
    if not context.args:
        await update.message.reply_text(
            "Uso: `/yen <importe>`\nEjemplo: `/yen 12000`",
            parse_mode=ParseMode.MARKDOWN,
        )
        return

    jpy = parse_yen_amount(context.args[0])
    if jpy is None:
        await update.message.reply_text("Introduce un importe válido en yenes (ej. `/yen 12000`).", parse_mode=ParseMode.MARKDOWN)
        return

    rate, is_fallback, fx_source = await get_jpy_to_eur_rate()
    eur = round(jpy * rate, 2)
    msg = (
        f"*{format_jpy(jpy)}* ≈ *{eur:.2f} €*\n"
        f"_(1 JPY = {rate:.5f} EUR | {fx_source})_"
    )
    if is_fallback:
        msg += "\n_[Aviso] Usando tasa de respaldo._"
    await update.message.reply_text(msg, parse_mode=ParseMode.MARKDOWN)


@restricted
async def cmd_taxfree(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handler de /taxfree: muestra compras Tax-Free y reembolso estimado en aeropuerto."""
    rate, _, _ = await get_jpy_to_eur_rate()
    await update.message.reply_text(
        build_tax_free_message(rate),
        parse_mode=ParseMode.MARKDOWN,
    )


@restricted
async def cmd_direct_purchase(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handler de /compra <cat> [CIB|Suelto|Junk] <nombre> <pagado_jpy>: compra fuera de wishlist."""
    args = context.args
    if not args or len(args) < 3:
        await update.message.reply_text(
            "Uso: `/compra <categoria> [CIB|Suelto|Junk] <nombre> <pagado_jpy>`\n"
            "Ejemplo: `/compra BakuTech Suelto Leonidas 3500`",
            parse_mode=ParseMode.MARKDOWN,
        )
        return

    paid_jpy = parse_yen_amount(args[-1])
    if paid_jpy is None:
        await update.message.reply_text("El último parámetro debe ser el precio pagado en yenes (ej. `3500`).", parse_mode=ParseMode.MARKDOWN)
        return

    category = args[0].strip()
    middle = args[1:-1]
    condition = "Cualquiera"
    if len(middle) >= 2 and middle[0].lower() in VALID_CONDITIONS:
        condition = VALID_CONDITIONS[middle[0].lower()]
        name = " ".join(middle[1:]).strip()
    else:
        name = " ".join(middle).strip()

    if not name:
        await update.message.reply_text("Debes indicar el nombre del artículo.")
        return

    rate, _, _ = await get_jpy_to_eur_rate()
    paid_eur = round(paid_jpy * rate, 2)
    now_iso = datetime.now(JST).isoformat()

    is_tf = 1 if paid_jpy >= TAX_FREE_MIN_JPY else 0
    with get_db_connection() as conn:
        cur = conn.execute(
            """
            INSERT INTO wishlist (
                category, name, condition, max_price_jpy,
                purchased, paid_price_jpy, paid_price_eur,
                created_at, purchased_at, tax_free
            )
            VALUES (?, ?, ?, ?, 1, ?, ?, ?, ?, ?)
            """,
            (category, name, condition, paid_jpy, paid_jpy, paid_eur, now_iso, now_iso, is_tf),
        )
        conn.commit()
        item_id = cur.lastrowid

    budget = get_budget_summary()
    warning = check_budget_warning(budget)
    msg = (
        f"*Compra directa registrada*\n"
        f"• Artículo: `#{item_id}` [{md_escape(category)} | {md_escape(condition)}] *{md_escape(name)}*\n"
        f"• Pagado: *{format_jpy(paid_jpy)}* (~*{paid_eur:.2f} €*)\n"
        f"• *Restante:* *{budget['remaining_eur']:.2f} €*"
    )
    if warning:
        msg += f"\n\n*{warning}*"
    await update.message.reply_text(msg, parse_mode=ParseMode.MARKDOWN)


@restricted
async def cmd_jpy_to_eur(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handler de /yen <importe>: convierte yenes (JPY) a euros (EUR)."""
    if not context.args:
        await update.message.reply_text(
            "Uso: `/yen <importe>`\nEjemplo: `/yen 12000`",
            parse_mode=ParseMode.MARKDOWN,
        )
        return

    jpy = parse_yen_amount(context.args[0])
    if jpy is None:
        await update.message.reply_text("Introduce un importe válido en yenes (ej. `/yen 12000`).", parse_mode=ParseMode.MARKDOWN)
        return

    rate, is_fallback, fx_source = await get_jpy_to_eur_rate()
    eur = round(jpy * rate, 2)
    msg = (
        f"*{format_jpy(jpy)}* ≈ *{eur:.2f} €*\n"
        f"_(1 JPY = {rate:.5f} EUR | {fx_source})_"
    )
    if is_fallback:
        msg += "\n_[Aviso] Usando tasa de respaldo._"
    await update.message.reply_text(msg, parse_mode=ParseMode.MARKDOWN)


@restricted
async def cmd_taxfree(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handler de /taxfree: muestra compras Tax-Free y reembolso estimado en aeropuerto."""
    rate, _, _ = await get_jpy_to_eur_rate()
    await update.message.reply_text(
        build_tax_free_message(rate),
        parse_mode=ParseMode.MARKDOWN,
    )


@restricted
async def cmd_list(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handler de /lista: muestra pendientes y gasto acumulado."""
    rate, _, _ = await get_jpy_to_eur_rate()

    with get_db_connection() as conn:
        pending = conn.execute(
            "SELECT * FROM wishlist WHERE purchased = 0 ORDER BY category, id"
        ).fetchall()

    budget = get_budget_summary()
    lines = ["*Wishlist pendiente:*"]
    if not pending:
        lines.append("_No tienes artículos pendientes. Usa `/add` para añadir objetivos._")
    else:
        for row in pending:
            max_jpy = int(row["max_price_jpy"])
            cond = row["condition"] if row["condition"] != "Cualquiera" else ""
            cond_tag = f" ({cond})" if cond else ""
            lines.append(
                f"• `#{row['id']}` *[{row['category']}]* {row['name']}{cond_tag} — "
                f"Máx: *{format_jpy(max_jpy)}* (~{max_jpy * rate:.2f} €)"
            )

    lines.append(
        f"\n*Resumen de gastos ({budget['count_bought']} comprados):*\n"
        f"• Gastado: *{format_jpy(budget['total_jpy'])}* (*{budget['total_eur']:.2f} €*)\n"
        f"• Restante: *{budget['remaining_eur']:.2f} €* / {budget['budget_eur']:.2f} €"
    )
    await update.message.reply_text("\n".join(lines), parse_mode=ParseMode.MARKDOWN)


@restricted
async def cmd_bought_history(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handler de /comprados: lista los artículos ya adquiridos."""
    with get_db_connection() as conn:
        bought = conn.execute(
            "SELECT * FROM wishlist WHERE purchased = 1 ORDER BY purchased_at DESC"
        ).fetchall()

    if not bought:
        await update.message.reply_text("Todavía no has registrado ninguna compra.")
        return

    budget = get_budget_summary()
    lines = [f"*Historial de compras ({len(bought)}):*"]
    for row in bought:
        paid_jpy = int(row["paid_price_jpy"] or 0)
        paid_eur = float(row["paid_price_eur"] or 0.0)
        lines.append(
            f"• `#{row['id']}` *[{md_escape(row['category'])}]* {md_escape(row['name'])} — "
            f"*{format_jpy(paid_jpy)}* ({paid_eur:.2f} €)"
        )

    lines.append(
        f"\n*Total gastado:* {format_jpy(budget['total_jpy'])} (*{budget['total_eur']:.2f} €*) | "
        f"*Restante:* {budget['remaining_eur']:.2f} €"
    )
    await update.message.reply_text("\n".join(lines), parse_mode=ParseMode.MARKDOWN)


@restricted
async def cmd_budget(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handler de /presupuesto [eur]: consulta o actualiza el presupuesto total."""
    if not context.args:
        b = get_budget_summary()
        await update.message.reply_text(
            f"*Presupuesto actual:* {b['budget_eur']:.2f} €\n"
            f"• Gastado: {format_jpy(b['total_jpy'])} ({b['total_eur']:.2f} €)\n"
            f"• Restante: *{b['remaining_eur']:.2f} €*\n\n"
            "Para cambiarlo usa: `/presupuesto <nuevo_importe_eur>` (ej. `/presupuesto 1500`)",
            parse_mode=ParseMode.MARKDOWN,
        )
        return

    raw = context.args[0].replace(",", ".").replace("€", "").strip()
    try:
        new_budget = float(raw)
    except ValueError:
        await update.message.reply_text("Introduce un importe válido en euros (ej. `/presupuesto 1500`).", parse_mode=ParseMode.MARKDOWN)
        return

    if new_budget <= 0:
        await update.message.reply_text("El presupuesto debe ser mayor que 0.")
        return

    set_budget_eur(new_budget)
    b = get_budget_summary()
    await update.message.reply_text(
        f"*Presupuesto actualizado:* *{b['budget_eur']:.2f} €*\n"
        f"• Gastado: {b['total_eur']:.2f} €\n"
        f"• *Restante:* *{b['remaining_eur']:.2f} €*",
        parse_mode=ParseMode.MARKDOWN,
    )


@restricted
async def cmd_delete(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handler de /borrar <id>."""
    if not context.args or not context.args[0].lstrip("#").isdigit():
        await update.message.reply_text("Uso: `/borrar <id>`", parse_mode=ParseMode.MARKDOWN)
        return

    item_id = int(context.args[0].lstrip("#"))
    with get_db_connection() as conn:
        cur = conn.execute("DELETE FROM wishlist WHERE id = ?", (item_id,))
        conn.commit()

    if cur.rowcount == 0:
        await update.message.reply_text(f"No existe ningún artículo con ID `#{item_id}`.", parse_mode=ParseMode.MARKDOWN)
    else:
        await update.message.reply_text(f"Artículo `#{item_id}` eliminado.", parse_mode=ParseMode.MARKDOWN)


@restricted
async def cmd_today(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handler de /hoy [YYYY-MM-DD]."""
    target = datetime.now(JST).date()
    if context.args:
        try:
            target = date.fromisoformat(context.args[0])
        except ValueError:
            await update.message.reply_text("Formato inválido. Usa `YYYY-MM-DD`.", parse_mode=ParseMode.MARKDOWN)
            return

    await update.message.reply_text(
        build_daily_summary(target),
        parse_mode=ParseMode.MARKDOWN,
        disable_web_page_preview=True,
    )


@restricted
async def cmd_balance_summary(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handler de /resumen [YYYY-MM-DD]: envía el balance de compras y presupuesto."""
    target_date = datetime.now(JST).date()
    if context.args:
        try:
            target_date = date.fromisoformat(context.args[0].strip())
        except ValueError:
            await update.message.reply_text("Formato inválido. Usa `/resumen` o `/resumen YYYY-MM-DD`.", parse_mode=ParseMode.MARKDOWN)
            return

    await update.message.reply_text(
        build_balance_summary(target_date),
        parse_mode=ParseMode.MARKDOWN,
    )


@restricted
async def cmd_stores(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handler de /tiendas [ciudad]: lista tiendas de una ciudad."""
    stores = load_json_file(STORES_PATH)
    cities = sorted({s["city"] for s in stores})

    if not context.args:
        await update.message.reply_text(
            "Uso: `/tiendas <ciudad>`\nCiudades disponibles: " + ", ".join(f"`{c}`" for c in cities),
            parse_mode=ParseMode.MARKDOWN,
        )
        return

    query_city = " ".join(context.args).strip().lower()
    matched_pairs = [
        (idx, s) for idx, s in enumerate(stores) if query_city in s["city"].lower()
    ]
    if not matched_pairs:
        await update.message.reply_text(
            f"No hay tiendas para `{query_city}`. Ciudades: {', '.join(cities)}",
            parse_mode=ParseMode.MARKDOWN,
        )
        return

    now_jst = datetime.now(JST)
    today_jst = now_jst.date()
    visited = get_visited_stores()
    lines = [f"*Tiendas en {matched_pairs[0][1]['city']} ({now_jst.strftime('%d/%m %H:%M JST')}):*"]
    for _, s in matched_pairs:
        is_open, status_label = get_store_status_for_date(s, today_jst, now_jst=now_jst)
        tag = "[ABIERTA]" if is_open else "[CERRADA]"
        if s["name"] in visited:
            tag += " [VISITADA]"
        maps_url = s.get("maps_url") or f"https://www.google.com/maps/search/?api=1&query={quote_plus(s['name'] + ' ' + s['city'] + ' Japan')}"
        lines.append(
            f"\n• {tag} *{s['name']}*\n"
            f"  Estado hoy: {status_label} | [Mapa]({maps_url})\n"
            f"  _{s.get('notes', '')}_"
        )
    await update.message.reply_text(
        "\n".join(lines),
        parse_mode=ParseMode.MARKDOWN,
        disable_web_page_preview=True,
        reply_markup=_build_store_visit_keyboard(
            [idx for idx, _ in matched_pairs], stores, visited
        ),
    )


@restricted
async def cmd_visit_store(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handler de /visitada <nombre>: alterna el estado visitado de una tienda."""
    if not context.args:
        await update.message.reply_text(
            "Uso: `/visitada <nombre>`\nEjemplo: `/visitada Mandarake Grand Chaos`",
            parse_mode=ParseMode.MARKDOWN,
        )
        return

    stores = load_json_file(STORES_PATH)
    query_name = " ".join(context.args).strip()
    store = fuzzy_find_store(query_name, stores)
    if not store:
        await update.message.reply_text(
            f"No encontré ninguna tienda parecida a `{query_name}`.",
            parse_mode=ParseMode.MARKDOWN,
        )
        return

    new_state = toggle_store_visited(store["name"])
    estado = "✅ *VISITADA*" if new_state else "⬜ *PENDIENTE*"
    await update.message.reply_text(
        f"{estado}: *{store['name']}* ({store['city']})",
        parse_mode=ParseMode.MARKDOWN,
    )


@restricted
async def cmd_japanese_glossary(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handler de /japones: glosario de etiquetas en tiendas de segunda mano."""
    text = (
        "*Glosario de Coleccionismo en Tiendas*\n\n"
        "• *未開封* (Mikaifu) — Precintado / Sin abrir\n"
        "• *完品* (Kanpin) — Completo (CIB: caja, manual y pieza)\n"
        "• *箱説あり* (Hakosetsu ari) — Con caja y manual\n"
        "• *箱なし / 本体のみ* — Sin caja / Solo unidad suelta\n"
        "• *美品* (Bihin) — Muy buen estado\n"
        "• *動作確認済み* — Probado y funciona\n"
        "• *ジャンク* (Junk) — Sin garantía / para piezas o revisar\n"
        "• *税込* (Zeikomi) — Con impuestos incluidos\n"
        "• *免税* (Menzei) — Tax-Free (compras ≥ 5.000 ¥ con pasaporte)"
    )
    await update.message.reply_text(text, parse_mode=ParseMode.MARKDOWN)


@restricted
async def cmd_phrases(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handler de /frases: frases prácticas en japonés para enseñar en tienda."""
    text = (
        "*Frases útiles en tiendas (enseña la pantalla):*\n\n"
        "• *¿Puede abrir esta vitrina, por favor?*\n"
        "  `このショーケースを開けていただけますか？`\n"
        "  _(Kono shōkēsu o akete itadakemasu ka?)_\n\n"
        "• *¿Tienen más Bakugan / BakuTech?*\n"
        "  `爆丸・爆テクは他にもありますか？`\n"
        "  _(Bakugan / Bakuteku wa hoka ni mo arimasu ka?)_\n\n"
        "• *¿Puedo revisar el estado / contenido?*\n"
        "  `中身を確認してもいいですか？`\n"
        "  _(Nakami o kakunin shite mo ii desu ka?)_\n\n"
        "• *¿Aquí hacen Tax-Free?*\n"
        "  `免税はできますか？`\n"
        "  _(Menzei wa dekimasu ka?)_\n\n"
        "• *¿Aceptan tarjeta de crédito?*\n"
        "  `クレジットカードは使えますか？`\n"
        "  _(Kurejitto kādo wa tsukaemasu ka?)_\n\n"
        "*Términos rápidos para buscar:* `爆丸` (Bakugan) · `爆テク` (BakuTech) · `ヘリオス` (Helios)"
    )
    await update.message.reply_text(text, parse_mode=ParseMode.MARKDOWN)


@restricted
async def cmd_compare(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handler de /comparar [nombre]: enlaces rápidos de comparativa incluyendo JPFans."""
    query_name = " ".join(context.args).strip() if context.args else "Helios MK 2"
    urls = market_search_urls(query_name)
    text = (
        f"*Comparativa de mercado JP para:* `{query_name}`\n\n"
        f"• [JPFans (Proxy Mercari/Yahoo/Rakuten)]({urls['jpfans']})\n"
        f"• [Mandarake]({urls['mandarake']})\n"
        f"• [Suruga-ya]({urls['surugaya']})\n"
        f"• [Mercari JP]({urls['mercari']})\n"
        f"• [Yahoo! Auctions JP]({urls['yahoo_auctions']})"
    )
    await update.message.reply_text(text, parse_mode=ParseMode.MARKDOWN, disable_web_page_preview=True)


async def _send_custom_reminder(app: Application, text: str) -> None:
    """Envía un recordatorio puntual programado por el usuario."""
    try:
        await app.bot.send_message(
            chat_id=ALLOWED_USER_ID,
            text=f"*Recordatorio:* {text}",
            parse_mode=ParseMode.MARKDOWN,
        )
    except Exception as exc:
        logger.error("Error enviando recordatorio personalizado: %s", exc)


@restricted
async def cmd_reminder(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handler de /recordatorio <30m|2h|HH:MM> <mensaje>."""
    if not context.args or len(context.args) < 2:
        await update.message.reply_text(
            "Uso: `/recordatorio <tiempo> <mensaje>`\n"
            "Ejemplos:\n"
            "• `/recordatorio 30m Revisar vitrina de Mandarake`\n"
            "• `/recordatorio 2h Volver a Suruga-ya`\n"
            "• `/recordatorio 14:30 Ir a Nintendo Osaka`",
            parse_mode=ParseMode.MARKDOWN,
        )
        return

    when_raw = context.args[0].strip().lower()
    msg_text = " ".join(context.args[1:]).strip()
    now_jst = datetime.now(JST)
    run_at = None

    m_rel = re.match(r"^(\d+)(m|min|h)$", when_raw)
    m_abs = re.match(r"^(\d{1,2}):(\d{2})$", when_raw)

    if m_rel:
        val = int(m_rel.group(1))
        unit = m_rel.group(2)
        delta = timedelta(minutes=val) if unit in ("m", "min") else timedelta(hours=val)
        run_at = now_jst + delta
    elif m_abs:
        hh, mm = int(m_abs.group(1)), int(m_abs.group(2))
        if 0 <= hh <= 23 and 0 <= mm <= 59:
            candidate = now_jst.replace(hour=hh, minute=mm, second=0, microsecond=0)
            if candidate <= now_jst:
                candidate += timedelta(days=1)
            run_at = candidate

    if run_at is None:
        await update.message.reply_text(
            "Formato de tiempo inválido. Usa `30m`, `2h` o `HH:MM` (hora JST).",
            parse_mode=ParseMode.MARKDOWN,
        )
        return

    scheduler.add_job(
        _send_custom_reminder,
        trigger=DateTrigger(run_date=run_at, timezone=JST),
        args=[context.application, msg_text],
        id=f"rem_{uuid.uuid4().hex[:8]}",
    )
    await update.message.reply_text(
        f"Recordatorio programado para el *{run_at.strftime('%d/%m %H:%M JST')}*: _{msg_text}_",
        parse_mode=ParseMode.MARKDOWN,
    )


async def mark_friend_item_purchased(item_id: int, paid_jpy: int) -> tuple[bool, str]:
    """Marca un encargo de amigo como comprado y calcula la deuda total de ese amigo."""
    with get_db_connection() as conn:
        item = conn.execute(
            "SELECT * FROM friend_requests WHERE id = ? AND purchased = 0", (item_id,)
        ).fetchone()
        if item is None:
            return False, f"[Error] El encargo `#{item_id}` no existe o ya estaba comprado."

        rate, _, _ = await get_jpy_to_eur_rate()
        paid_eur = round(paid_jpy * rate, 2)
        now_iso = datetime.now(JST).isoformat()

        conn.execute(
            """
            UPDATE friend_requests
            SET purchased = 1,
                paid_price_jpy = ?,
                paid_price_eur = ?,
                purchased_at = ?
            WHERE id = ?
            """,
            (paid_jpy, paid_eur, now_iso, item_id),
        )
        conn.commit()

    summary = get_friends_summary()
    friend_info = next(
        (f for f in summary["by_friend"] if f["friend_name"].lower() == item["friend_name"].lower()),
        None,
    )
    owed_line = (
        f"• Total que te debe *{md_escape(item['friend_name'])}*: "
        f"{format_jpy(friend_info['owed_jpy'])} (*{friend_info['owed_eur']:.2f} €*)"
        if friend_info
        else ""
    )
    msg = (
        f"*Encargo comprado para {md_escape(item['friend_name'])}*\n"
        f"• Encargo `#{item['id']}`: *{md_escape(item['item_name'])}*\n"
        f"• Pagado: *{format_jpy(paid_jpy)}* (~*{paid_eur:.2f} €*)\n"
        f"{owed_line}"
    )
    return True, msg


@restricted
async def cmd_friend_add(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handler de /encargo <amigo> <nombre> [max_jpy]."""
    args = context.args
    if not args or len(args) < 2:
        await update.message.reply_text(
            "Uso: `/encargo <amigo> <nombre> [max_jpy]`\n"
            "Ejemplos:\n"
            "• `/encargo Carlos Pokemon Cristal 8000`\n"
            "• `/encargo Ana BakuTech Flare Dragaon`",
            parse_mode=ParseMode.MARKDOWN,
        )
        return

    friend_name = args[0].strip()
    max_jpy = parse_yen_amount(args[-1]) if len(args) >= 3 else None
    item_tokens = args[1:-1] if max_jpy is not None else args[1:]
    item_name = " ".join(item_tokens).strip()
    if not item_name:
        await update.message.reply_text("Indica el nombre del artículo a buscar.")
        return

    now_iso = datetime.now(JST).isoformat()
    with get_db_connection() as conn:
        cur = conn.execute(
            """
            INSERT INTO friend_requests (friend_name, item_name, max_price_jpy, created_at)
            VALUES (?, ?, ?, ?)
            """,
            (friend_name, item_name, max_jpy, now_iso),
        )
        conn.commit()
        fid = cur.lastrowid

    max_txt = f" (Máx: {format_jpy(max_jpy)})" if max_jpy else ""
    await update.message.reply_text(
        f"*Encargo registrado* `#{fid}`\n"
        f"• Amigo: *{md_escape(friend_name)}*\n"
        f"• Artículo: *{md_escape(item_name)}*{max_txt}",
        parse_mode=ParseMode.MARKDOWN,
    )


@restricted
async def cmd_friend_list(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handler de /encargos [amigo]: muestra encargos pendientes y deudas."""
    filter_friend = " ".join(context.args).strip().lower() if context.args else ""

    with get_db_connection() as conn:
        if filter_friend:
            rows = conn.execute(
                "SELECT * FROM friend_requests WHERE LOWER(friend_name) LIKE ? ORDER BY purchased, settled, id",
                (f"%{filter_friend}%",),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM friend_requests ORDER BY friend_name, purchased, settled, id"
            ).fetchall()

    if not rows:
        await update.message.reply_text("No hay encargos de amigos registrados. Usa `/encargo <amigo> <artículo> [max_jpy]`.", parse_mode=ParseMode.MARKDOWN)
        return

    pending = [r for r in rows if r["purchased"] == 0]
    unsettled = [r for r in rows if r["purchased"] == 1 and r["settled"] == 0]
    summary = get_friends_summary()

    lines = ["*Encargos de Amigos*"]
    if pending:
        lines.append("\n*Por buscar/comprar:*")
        for r in pending:
            max_txt = f" — Máx: {format_jpy(int(r['max_price_jpy']))}" if r["max_price_jpy"] else ""
            lines.append(f"• `#{r['id']}` *{md_escape(r['friend_name'])}*: {md_escape(r['item_name'])}{max_txt}")

    if unsettled:
        lines.append("\n*Comprados (pendientes de cobro):*")
        for r in unsettled:
            lines.append(
                f"• `#{r['id']}` *{md_escape(r['friend_name'])}*: {md_escape(r['item_name'])} — "
                f"*{format_jpy(int(r['paid_price_jpy'] or 0))}* ({float(r['paid_price_eur'] or 0.0):.2f} €)"
            )

    if summary["by_friend"]:
        lines.append("\n*Resumen de deudas:*")
        for f in summary["by_friend"]:
            if f["owed_jpy"] > 0:
                lines.append(
                    f"• *{md_escape(f['friend_name'])}* ({f['owed_count']} art.): "
                    f"*{format_jpy(f['owed_jpy'])}* (*{f['owed_eur']:.2f} €*)"
                )
        lines.append(
            f"\n*Total que te deben:* *{format_jpy(summary['total_owed_jpy'])}* (*{summary['total_owed_eur']:.2f} €*)"
        )

    await update.message.reply_text("\n".join(lines), parse_mode=ParseMode.MARKDOWN)


@restricted
async def cmd_friend_bought(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handler de /encargo_comprado <id> <precio_pagado_jpy>."""
    args = context.args
    if not args or len(args) < 2:
        await update.message.reply_text(
            "Uso: `/encargo_comprado <id> <precio_pagado_jpy>`\nEjemplo: `/encargo_comprado 2 4500`",
            parse_mode=ParseMode.MARKDOWN,
        )
        return

    target = args[0].lstrip("#").strip()
    paid_jpy = parse_yen_amount(args[-1])
    if not target.isdigit() or paid_jpy is None:
        await update.message.reply_text("Indica el ID numérico del encargo y el precio en yenes (ej. `/encargo_comprado 2 4500`).", parse_mode=ParseMode.MARKDOWN)
        return

    _, msg = await mark_friend_item_purchased(int(target), paid_jpy)
    await update.message.reply_text(msg, parse_mode=ParseMode.MARKDOWN)


@restricted
async def cmd_friend_settled(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handler de /encargo_pagado <id_o_amigo>: marca la deuda como saldada."""
    if not context.args:
        await update.message.reply_text(
            "Uso: `/encargo_pagado <id_o_amigo>`\nEjemplos: `/encargo_pagado 2` o `/encargo_pagado Carlos`",
            parse_mode=ParseMode.MARKDOWN,
        )
        return

    target = " ".join(context.args).strip()
    now_iso = datetime.now(JST).isoformat()
    with get_db_connection() as conn:
        if target.lstrip("#").isdigit():
            fid = int(target.lstrip("#"))
            cur = conn.execute(
                "UPDATE friend_requests SET settled = 1, settled_at = ? WHERE id = ? AND purchased = 1 AND settled = 0",
                (now_iso, fid),
            )
        else:
            cur = conn.execute(
                "UPDATE friend_requests SET settled = 1, settled_at = ? WHERE LOWER(friend_name) = LOWER(?) AND purchased = 1 AND settled = 0",
                (now_iso, target),
            )
        conn.commit()

    if cur.rowcount == 0:
        await update.message.reply_text(f"No hay deudas pendientes para `{target}`.", parse_mode=ParseMode.MARKDOWN)
    else:
        await update.message.reply_text(
            f"*Deuda saldada* ({cur.rowcount} artículo(s) marcados como pagados para `{target}`).",
            parse_mode=ParseMode.MARKDOWN,
        )


@restricted
async def cmd_translate(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handler de /traducir <texto>: traduce Español <-> Japonés (IA con respaldo Google Translate)."""
    if not context.args:
        await update.message.reply_text(
            "Uso: `/traducir <frase en español o japonés>`\n"
            "Ejemplo: `/traducir ¿Tienen este Bakugan con caja?`",
            parse_mode=ParseMode.MARKDOWN,
        )
        return

    text = " ".join(context.args).strip()
    try:
        res = await translate_es_ja(text, engine="google")
    except Exception as exc:
        await update.message.reply_text(f"Error al traducir: {exc or type(exc).__name__}")
        return

    lines = [
        f"*Traducción ({res.get('direction', 'ES <-> JP')}):*",
        f"\n`{res.get('japanese', '')}`",
    ]
    if res.get("romaji"):
        lines.append(f"_{md_escape(res['romaji'])}_")
    if res.get("spanish"):
        lines.append(f"\n*ES:* {md_escape(res['spanish'])}")
    if res.get("note"):
        lines.append(f"_{md_escape(res['note'])}_")
    if res.get("google_url"):
        lines.append(f"\n[Abrir en Google Translate]({res['google_url']})")
    await update.message.reply_text("\n".join(lines), parse_mode=ParseMode.MARKDOWN, disable_web_page_preview=True)


@restricted
async def cmd_backup(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handler de /backup: envía hunter.db al usuario bajo demanda."""
    if not DB_PATH.exists():
        await update.message.reply_text("Aún no existe la base de datos.")
        return
    await send_db_backup(context.application)


@restricted
async def handle_location(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Calcula las 3 tiendas más cercanas usando Haversine priorizando NO visitadas.
    Soporta ubicación puntual y ubicación en tiempo real (editando el mensaje al moverse).
    """
    msg = update.effective_message
    if not msg or not msg.location:
        return
    loc = msg.location

    stores = load_json_file(STORES_PATH)
    if not stores:
        if update.message:
            await msg.reply_text("No se encontraron tiendas en `stores.json`.")
        return

    now_jst = datetime.now(JST)
    today_jst = now_jst.date()
    visited = get_visited_stores()

    # Priorizar tiendas NO visitadas primero y luego por distancia más cercana
    ranked = sorted(
        (
            (haversine_km(loc.latitude, loc.longitude, s["lat"], s["lon"]), idx, s)
            for idx, s in enumerate(stores)
        ),
        key=lambda x: (x[2]["name"] in visited, x[0]),
    )[:3]

    is_live_update = update.edited_message is not None
    header = f"*Las 3 tiendas más cercanas (prioridad no visitadas · {today_jst.strftime('%d/%m')}):*"
    if is_live_update or getattr(loc, "live_period", None):
        header += f"\n_Ubicación en tiempo real — actualizado {now_jst.strftime('%H:%M:%S JST')}_"

    lines = [header]
    for pos, (dist_km, _, store) in enumerate(ranked, start=1):
        is_open, status_label = get_store_status_for_date(store, today_jst, now_jst=now_jst)
        tag = "[ABIERTA]" if is_open else "[CERRADA]"
        if store["name"] in visited:
            tag += " [VISITADA]"
        maps_url = store.get("maps_url") or f"https://www.google.com/maps/search/?api=1&query={quote_plus(store['name'] + ' ' + store['city'] + ' Japan')}"
        lines.append(
            f"\n{pos}. {tag} *{store['name']}* ({store['city']})\n"
            f"   Distancia: *{format_distance(dist_km)}*\n"
            f"   Hoy: {status_label}\n"
            f"   [Abrir en Google Maps]({maps_url})\n"
            f"   _{store.get('notes', '')}_"
        )

    text_out = "\n".join(lines)
    markup = _build_store_visit_keyboard([idx for _, idx, _ in ranked], stores, visited)
    live_map = context.chat_data.setdefault("live_loc_replies", {})

    if is_live_update and msg.message_id in live_map:
        reply_msg_id = live_map[msg.message_id]
        try:
            await context.bot.edit_message_text(
                chat_id=msg.chat_id,
                message_id=reply_msg_id,
                text=text_out,
                parse_mode=ParseMode.MARKDOWN,
                disable_web_page_preview=True,
                reply_markup=markup,
            )
            return
        except BadRequest as exc:
            if "message is not modified" in str(exc).lower():
                return
            logger.debug("No se pudo editar mensaje de ubicación en vivo: %s", exc)

    sent = await msg.reply_text(
        text_out,
        parse_mode=ParseMode.MARKDOWN,
        disable_web_page_preview=True,
        reply_markup=markup,
    )
    live_map[msg.message_id] = sent.message_id


@restricted
async def handle_photo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Si el texto/pie de foto menciona 'ticket', 'recibo', 'T<id>' o '#<id>', guarda la foto como ticket.
    En caso contrario, intenta reconocer el producto mediante Gemini Vision.
    """
    if not update.message or not update.message.photo:
        return

    caption = (update.message.caption or "").strip()
    is_receipt = bool(
        re.search(r"\b(ticket|recibo)\b|\bT\d+\b|^#\d+\b", caption, re.IGNORECASE)
    )
    if is_receipt:
        await handle_receipt_photo(update, context)
        return

    if not GEMINI_API_KEY and not OLLAMA_URL:
        await update.message.reply_text(
            "Para reconocer productos por foto necesito `GEMINI_API_KEY` o `OLLAMA_URL` en `.env`.\n"
            "Si querías guardar esta foto como ticket de compra, envíala escribiendo `ticket` en el comentario.",
            parse_mode=ParseMode.MARKDOWN,
        )
        return

    status_msg = await update.message.reply_text("Analizando foto del producto...")
    try:
        tg_file = await update.message.photo[-1].get_file()
        img_bytes = bytes(await tg_file.download_as_bytearray())
        result = await identify_product_from_image(img_bytes, "image/jpeg", user_hint=caption)
    except Exception as exc:
        logger.error("Error en reconocimiento por foto: %s", exc)
        await status_msg.edit_text(f"No pude analizar la imagen ({exc}).")
        return

    prod_name = str(result.get("name") or "Artículo desconocido").strip()
    prod_cat = str(result.get("category") or "Otros").strip()
    prod_cond = str(result.get("condition") or "Desconocido").strip()
    prod_details = str(result.get("details") or "").strip()

    # Precio desde el pie de foto si el usuario lo escribió, si no el detectado en la etiqueta
    caption_price = parse_yen_amount(caption) if caption else None
    detected_price = result.get("detected_price_jpy")
    try:
        detected_price = int(detected_price) if detected_price else None
    except (TypeError, ValueError):
        detected_price = None
    price_jpy = caption_price or detected_price

    lines = [
        f"*Producto identificado:* *{md_escape(prod_name)}*",
        f"• Categoría: *{md_escape(prod_cat)}* | Estado estimado: *{md_escape(prod_cond)}*",
    ]
    if prod_details:
        lines.append(f"• Detalle: _{md_escape(prod_details)}_")

    est_min = result.get("estimated_market_jpy_min")
    est_max = result.get("estimated_market_jpy_max")
    est_note = str(result.get("market_price_note") or "").strip()
    if est_min or est_max or est_note:
        fx_rate, _, _ = await get_jpy_to_eur_rate()
        if est_min and est_max:
            lines.append(
                f"• Precio medio online (JP): *{format_jpy(int(est_min))} – {format_jpy(int(est_max))}* "
                f"(~{int(est_min) * fx_rate:.2f} – {int(est_max) * fx_rate:.2f} €)"
            )
        elif est_min:
            lines.append(f"• Precio medio online (JP): desde *{format_jpy(int(est_min))}* (~{int(est_min) * fx_rate:.2f} €)")
        if est_note:
            lines.append(f"  _{md_escape(est_note)}_")
    sources = result.get("sources") or []
    if sources:
        src_links = " · ".join(f"[{md_escape(s['title'])}]({s['url']})" for s in sources[:4])
        lines.append(f"• *Fuentes consultadas:* {src_links}")

    buttons = []
    if price_jpy and price_jpy > 0:
        eval_data = await evaluate_price_data(prod_name, price_jpy)
        lines.append(
            f"\n*Precio detectado:* *{format_jpy(price_jpy)}* (~*{eval_data['price_eur']:.2f} €*)"
        )
        if eval_data["tax_free_applies"]:
            lines.append(
                f"*Tax-Free (>= {format_jpy(TAX_FREE_MIN_JPY)}):* ~{format_jpy(eval_data['tax_free_jpy'])} "
                f"({eval_data['tax_free_eur']:.2f} €)"
            )
        if eval_data["item"]:
            it = eval_data["item"]
            lines.append(
                f"*En tu wishlist:* `#{it['id']}` {md_escape(it['name'])} (Máx: {format_jpy(int(it['max_price_jpy']))})\n"
                f"*Veredicto:* {eval_data['verdict_label']}"
            )
            if not it["purchased"]:
                buttons.append([
                    InlineKeyboardButton(
                        f"Marcar comprado ({format_jpy(price_jpy)})",
                        callback_data=f"qbuy:{it['id']}:{price_jpy}",
                    )
                ])
        else:
            token = uuid.uuid4().hex[:8]
            context.user_data.setdefault("pending_adds", {})[token] = {
                "name": prod_name,
                "price": price_jpy,
            }
            buttons.append([
                InlineKeyboardButton("+ Añadir BakuTech", callback_data=f"qadd:BakuTech:{token}"),
                InlineKeyboardButton("+ Añadir Nintendo", callback_data=f"qadd:Nintendo:{token}"),
            ])
    else:
        wl_match = fuzzy_find_wishlist_item(prod_name, include_purchased=True)
        if wl_match:
            lines.append(
                f"\n*Coincide en tu wishlist:* `#{wl_match['id']}` {md_escape(wl_match['name'])} "
                f"(Máx: {format_jpy(int(wl_match['max_price_jpy']))})"
            )

    friend_match = fuzzy_find_friend_request(prod_name, include_purchased=False)
    if friend_match:
        f_max = f" (Máx: {format_jpy(int(friend_match['max_price_jpy']))})" if friend_match.get("max_price_jpy") else ""
        lines.append(
            f"\n*Encargo de amigo:* *{md_escape(friend_match['friend_name'])}* busca "
            f"`#{friend_match['id']}` {md_escape(friend_match['item_name'])}{f_max}"
        )
        if price_jpy and price_jpy > 0:
            buttons.append([
                InlineKeyboardButton(
                    f"Comprado para {friend_match['friend_name']} ({format_jpy(price_jpy)})",
                    callback_data=f"qfbuy:{friend_match['id']}:{price_jpy}",
                )
            ])

    urls = market_search_urls(prod_name)
    wiki_previews = await fetch_wiki_thumbnails([prod_name], prod_cat)
    if wiki_previews:
        wp = wiki_previews[0]
        lines.append(f"\n*Ficha Wiki verificada:* [{md_escape(wp['title'])}]({wp['page_url']})")
    ref_links = " · ".join(
        f"[{r['label']}]({r['url']})" for r in reference_wiki_urls(prod_name, prod_cat)
    )
    lines.append(f"*Verificar foto:* {ref_links}")
    lines.append(
        f"*Comparar mercado JP:* "
        f"[JPFans]({urls['jpfans']}) · [Mandarake]({urls['mandarake']}) · "
        f"[Suruga-ya]({urls['surugaya']}) · [Mercari]({urls['mercari']})"
    )

    await status_msg.edit_text(
        "\n".join(lines),
        parse_mode=ParseMode.MARKDOWN,
        disable_web_page_preview=True,
        reply_markup=InlineKeyboardMarkup(buttons) if buttons else None,
    )


async def handle_receipt_photo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Guarda una foto de ticket enviada por Telegram en data/receipts y la asocia a un ticket/compra."""
    if not update.message or not update.message.photo:
        return

    caption = (update.message.caption or "").strip()
    RECEIPTS_DIR.mkdir(parents=True, exist_ok=True)
    now_iso = datetime.now(JST).isoformat()
    stamp = datetime.now(JST).strftime("%Y%m%d_%H%M%S")

    receipt_id = None
    target_desc = ""

    with get_db_connection() as conn:
        m_ticket = re.search(r"\bT(\d+)\b", caption, re.IGNORECASE)
        m_item = re.search(r"#?(\d+)\b", caption) if not m_ticket else None

        if m_ticket:
            tid = int(m_ticket.group(1))
            rec = conn.execute("SELECT id, store_name FROM receipts WHERE id = ?", (tid,)).fetchone()
            if rec:
                receipt_id = rec["id"]
                target_desc = f"Ticket `#T{receipt_id}`" + (f" ({md_escape(rec['store_name'])})" if rec["store_name"] else "")
        elif m_item:
            iid = int(m_item.group(1))
            item = conn.execute("SELECT * FROM wishlist WHERE id = ? AND purchased = 1", (iid,)).fetchone()
            if item:
                receipt_id = item["receipt_id"]
                if not receipt_id:
                    cur = conn.execute(
                        "INSERT INTO receipts (store_name, total_jpy, total_eur, tax_free, created_at) VALUES (?, ?, ?, ?, ?)",
                        (item["store_name"], int(item["paid_price_jpy"] or 0), float(item["paid_price_eur"] or 0.0), int(item["tax_free"] or 0), item["purchased_at"] or now_iso),
                    )
                    receipt_id = cur.lastrowid
                    conn.execute("UPDATE wishlist SET receipt_id = ? WHERE id = ?", (receipt_id, iid))
                target_desc = f"Ticket `#T{receipt_id}` (compra `#{iid}` {md_escape(item['name'])})"

        if receipt_id is None:
            latest_rec = conn.execute("SELECT id, store_name FROM receipts ORDER BY id DESC LIMIT 1").fetchone()
            if latest_rec:
                receipt_id = latest_rec["id"]
                target_desc = f"último ticket `#T{receipt_id}`" + (f" ({md_escape(latest_rec['store_name'])})" if latest_rec["store_name"] else "")
            else:
                latest_item = conn.execute("SELECT * FROM wishlist WHERE purchased = 1 ORDER BY purchased_at DESC LIMIT 1").fetchone()
                if latest_item:
                    cur = conn.execute(
                        "INSERT INTO receipts (store_name, total_jpy, total_eur, tax_free, created_at) VALUES (?, ?, ?, ?, ?)",
                        (latest_item["store_name"], int(latest_item["paid_price_jpy"] or 0), float(latest_item["paid_price_eur"] or 0.0), int(latest_item["tax_free"] or 0), latest_item["purchased_at"] or now_iso),
                    )
                    receipt_id = cur.lastrowid
                    conn.execute("UPDATE wishlist SET receipt_id = ? WHERE id = ?", (receipt_id, latest_item["id"]))
                    target_desc = f"Ticket `#T{receipt_id}` (compra `#{latest_item['id']}` {md_escape(latest_item['name'])})"
                else:
                    store_label = caption[:80] if caption else "Ticket suelto"
                    cur = conn.execute(
                        "INSERT INTO receipts (store_name, total_jpy, total_eur, tax_free, created_at) VALUES (?, 0, 0.0, 0, ?)",
                        (store_label, now_iso),
                    )
                    receipt_id = cur.lastrowid
                    target_desc = f"Ticket `#T{receipt_id}` ({md_escape(store_label)})"

        filename = f"ticket_{receipt_id}_{stamp}.jpg"
        tg_file = await update.message.photo[-1].get_file()
        await tg_file.download_to_drive(str(RECEIPTS_DIR / filename))
        conn.execute("UPDATE receipts SET image_filename = ? WHERE id = ?", (filename, receipt_id))
        conn.commit()

    await update.message.reply_text(
        f"*Foto de ticket guardada en el servidor*\n• Asociada a: {target_desc}\n• Archivo: `{filename}`",
        parse_mode=ParseMode.MARKDOWN,
    )


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Manejador global de errores para evitar que el polling se detenga."""
    logger.error("Excepción no controlada: %s", context.error, exc_info=context.error)


# ---------------------------------------------------------------------------
# Ciclo de vida de la aplicación y APScheduler
# ---------------------------------------------------------------------------
scheduler = AsyncIOScheduler(timezone=JST)


async def post_init(application: Application) -> None:
    """Registra los comandos en Telegram, arranca APScheduler y envía notificación de arranque."""
    commands = [
        BotCommand("start", "Inicia el bot y muestra la ayuda"),
        BotCommand("p", "Evalúa precio, EUR, Tax-Free y links"),
        BotCommand("add", "Añade objetivo a la wishlist"),
        BotCommand("comprado", "Registra compra de la wishlist"),
        BotCommand("compra", "Compra directa fuera de wishlist"),
        BotCommand("lista", "Pendientes y presupuesto restante"),
        BotCommand("comprados", "Historial de artículos ya comprados"),
        BotCommand("presupuesto", "Consulta o cambia presupuesto en EUR"),
        BotCommand("borrar", "Elimina un artículo de la wishlist"),
        BotCommand("hoy", "Itinerario, tiendas y avisos del día"),
        BotCommand("resumen", "Balance de compras, gasto y presupuesto"),
        BotCommand("tiendas", "Tiendas clave por ciudad"),
        BotCommand("visitada", "Marca o desmarca una tienda visitada"),
        BotCommand("eur", "Convierte euros (EUR) a yenes (JPY)"),
        BotCommand("yen", "Convierte yenes (JPY) a euros (EUR)"),
        BotCommand("taxfree", "Compras Tax-Free para el aeropuerto"),
        BotCommand("comparar", "Enlaces de comparativa en tiendas"),
        BotCommand("encargo", "Añade un pedido para un amigo"),
        BotCommand("encargos", "Lista pedidos de amigos y deudas"),
        BotCommand("encargo_comprado", "Marca un encargo como comprado"),
        BotCommand("encargo_pagado", "Salda deuda de un amigo"),
        BotCommand("recordatorio", "Programa alerta puntual en hora JST"),
        BotCommand("japones", "Glosario rápido para etiquetas japonesas"),
        BotCommand("frases", "Frases en japonés para tiendas"),
        BotCommand("traducir", "Traductor libre Español <-> Japonés"),
        BotCommand("backup", "Descarga copia de seguridad de la BD"),
        BotCommand("help", "Muestra la ayuda del bot"),
    ]
    try:
        await application.bot.set_my_commands(commands, scope=BotCommandScopeDefault())
        await application.bot.set_my_commands(commands, scope=BotCommandScopeAllPrivateChats())
        if ALLOWED_USER_ID:
            await application.bot.set_my_commands(
                commands, scope=BotCommandScopeChat(chat_id=ALLOWED_USER_ID)
            )
        logger.info("Comandos de Telegram registrados automáticamente (%d).", len(commands))
    except Exception as exc:
        logger.warning("No se pudieron registrar los comandos en Telegram: %s", exc)

    scheduler.add_job(
        daily_morning_alert,
        trigger=CronTrigger(hour=7, minute=30, timezone=JST),
        args=[application],
        id="daily_morning_alert",
        replace_existing=True,
        misfire_grace_time=3600,
    )
    scheduler.add_job(
        daily_evening_summary,
        trigger=CronTrigger(hour=0, minute=0, timezone=JST),
        args=[application],
        id="daily_evening_summary",
        replace_existing=True,
        misfire_grace_time=3600,
    )
    scheduler.add_job(
        daily_closing_reminder,
        trigger=CronTrigger(hour=19, minute=0, timezone=JST),
        args=[application],
        id="daily_closing_reminder",
        replace_existing=True,
        misfire_grace_time=3600,
    )
    scheduler.add_job(
        send_db_backup,
        trigger=CronTrigger(day="*/2", hour=23, minute=30, timezone=JST),
        args=[application],
        id="auto_db_backup",
        replace_existing=True,
        misfire_grace_time=3600,
    )
    scheduler.start()
    logger.info("APScheduler iniciado en %s (itinerario 07:30, cierre 19:00, balance 00:00 JST).", JST)

    if ALLOWED_USER_ID:
        try:
            now_str = datetime.now(JST).strftime("%d/%m %H:%M JST")
            await application.bot.send_message(
                chat_id=ALLOWED_USER_ID,
                text=f"*BakuBoy-Sensei Bot iniciado* ({now_str})",
                parse_mode=ParseMode.MARKDOWN,
            )
        except Exception as exc:
            logger.warning("No se pudo enviar aviso de arranque: %s", exc)


async def post_shutdown(application: Application) -> None:
    """Detiene APScheduler limpiamente."""
    if scheduler.running:
        scheduler.shutdown(wait=False)


def main() -> None:
    if not TELEGRAM_BOT_TOKEN:
        raise RuntimeError("Falta la variable de entorno TELEGRAM_BOT_TOKEN")
    if ALLOWED_USER_ID <= 0:
        raise RuntimeError("Falta o es inválida la variable de entorno ALLOWED_USER_ID")

    init_db()

    app = (
        Application.builder()
        .token(TELEGRAM_BOT_TOKEN)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )

    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help", cmd_start))
    app.add_handler(CommandHandler("p", cmd_price))
    app.add_handler(CommandHandler("add", cmd_add))
    app.add_handler(CommandHandler("comprado", cmd_purchased))
    app.add_handler(CommandHandler("compra", cmd_direct_purchase))
    app.add_handler(CommandHandler("lista", cmd_list))
    app.add_handler(CommandHandler("comprados", cmd_bought_history))
    app.add_handler(CommandHandler("presupuesto", cmd_budget))
    app.add_handler(CommandHandler("borrar", cmd_delete))
    app.add_handler(CommandHandler("hoy", cmd_today))
    app.add_handler(CommandHandler("resumen", cmd_balance_summary))
    app.add_handler(CommandHandler("tiendas", cmd_stores))
    app.add_handler(CommandHandler("visitada", cmd_visit_store))
    app.add_handler(CommandHandler("eur", cmd_eur_to_jpy))
    app.add_handler(CommandHandler("yen", cmd_jpy_to_eur))
    app.add_handler(CommandHandler("taxfree", cmd_taxfree))
    app.add_handler(CommandHandler("comparar", cmd_compare))
    app.add_handler(CommandHandler("encargo", cmd_friend_add))
    app.add_handler(CommandHandler("encargos", cmd_friend_list))
    app.add_handler(CommandHandler("encargo_comprado", cmd_friend_bought))
    app.add_handler(CommandHandler("encargo_pagado", cmd_friend_settled))
    app.add_handler(CommandHandler("recordatorio", cmd_reminder))
    app.add_handler(CommandHandler("japones", cmd_japanese_glossary))
    app.add_handler(CommandHandler("frases", cmd_phrases))
    app.add_handler(CommandHandler("traducir", cmd_translate))
    app.add_handler(CommandHandler("backup", cmd_backup))
    app.add_handler(CallbackQueryHandler(handle_inline_callback))
    app.add_handler(MessageHandler(filters.LOCATION, handle_location))
    app.add_handler(MessageHandler(filters.PHOTO, handle_photo))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_direct_price_text))
    app.add_error_handler(error_handler)

    logger.info("Iniciando BakuBoy-Sensei Bot en modo long polling (ALLOWED_USER_ID=%s)...", ALLOWED_USER_ID)
    app.run_polling(allowed_updates=Update.ALL_TYPES, drop_pending_updates=True)


if __name__ == "__main__":
    main()
