"""
Módulo compartido para Japan Collector Hunter (Bot + Web Dashboard).
Contiene configuración, SQLite (WAL), caché FX resiliente, búsqueda difusa,
cálculo Tax-Free, geofencing Haversine y utilidades de itinerario.
"""

import base64
import difflib
import json
import logging
import math
import os
import re
import sqlite3
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Optional
from urllib.parse import quote_plus
from zoneinfo import ZoneInfo

import httpx
from dotenv import load_dotenv

load_dotenv()

logger = logging.getLogger("japan-hunter-core")

JST = ZoneInfo(os.getenv("TZ", "Asia/Tokyo"))
PT = ZoneInfo("America/Los_Angeles")  # Zona horaria de reset diario de cuota en Google AI Studio

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
ALLOWED_USER_ID = int(os.getenv("ALLOWED_USER_ID", "0"))
BUDGET_EUR = float(os.getenv("BUDGET_EUR", "1000"))
WEB_PASSWORD = os.getenv("WEB_PASSWORD", "")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-2.5-flash")
AI_PROVIDER = os.getenv("AI_PROVIDER", "auto").strip().lower()  # auto | gemini | ollama
OLLAMA_URL = os.getenv("OLLAMA_URL", "").strip().rstrip("/")
OLLAMA_VISION_MODEL = os.getenv("OLLAMA_VISION_MODEL", "qwen2.5vl:3b")
OLLAMA_TEXT_MODEL = os.getenv("OLLAMA_TEXT_MODEL", "qwen2.5:3b")

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.getenv("DATA_DIR", str(BASE_DIR / "data")))
DB_PATH = Path(os.getenv("DB_PATH", str(DATA_DIR / "hunter.db")))
RECEIPTS_DIR = Path(os.getenv("RECEIPTS_DIR", str(DATA_DIR / "receipts")))
PRODUCTS_DIR = Path(os.getenv("PRODUCTS_DIR", str(DATA_DIR / "products")))
STORES_PATH = Path(os.getenv("STORES_PATH", str(BASE_DIR / "stores.json")))
ITINERARY_PATH = Path(os.getenv("ITINERARY_PATH", str(BASE_DIR / "itinerary.json")))

FX_API_URL = "https://open.er-api.com/v6/latest/JPY"
FX_CACHE_TTL = timedelta(hours=6)
DEFAULT_FALLBACK_RATE = 0.0061
TAX_FREE_MIN_JPY = 5500  # 5.000 ¥ sin IVA = 5.500 ¥ con 10% IVA (reembolso aeropuerto desde nov 2026)

VALID_CONDITIONS = {"cib": "CIB", "suelto": "Suelto", "junk": "Junk", "cualquiera": "Cualquiera"}

_fx_memory_cache: dict[str, Any] = {
    "rate": None,
    "fetched_at": None,
}


# ---------------------------------------------------------------------------
# Base de Datos SQLite (modo WAL para concurrencia Bot + Web)
# ---------------------------------------------------------------------------
def get_db_connection() -> sqlite3.Connection:
    """Abre conexión SQLite con WAL y row_factory habilitado."""
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=15.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    return conn


def init_db() -> None:
    """Inicializa tablas y aplica migraciones ligeras si son necesarias."""
    RECEIPTS_DIR.mkdir(parents=True, exist_ok=True)
    PRODUCTS_DIR.mkdir(parents=True, exist_ok=True)
    with get_db_connection() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS receipts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                store_name TEXT,
                total_jpy INTEGER NOT NULL DEFAULT 0,
                total_eur REAL NOT NULL DEFAULT 0.0,
                tax_free INTEGER NOT NULL DEFAULT 0,
                image_filename TEXT,
                created_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS wishlist (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                category TEXT NOT NULL,
                name TEXT NOT NULL,
                condition TEXT NOT NULL DEFAULT 'Cualquiera',
                max_price_jpy INTEGER NOT NULL,
                purchased INTEGER NOT NULL DEFAULT 0,
                paid_price_jpy INTEGER,
                paid_price_eur REAL,
                created_at TEXT NOT NULL,
                purchased_at TEXT,
                store_name TEXT,
                tax_free INTEGER NOT NULL DEFAULT 0,
                receipt_id INTEGER
            )
            """
        )
        # Migración por si existía la tabla sin alguna columna nueva
        cols = {row["name"] for row in conn.execute("PRAGMA table_info(wishlist)").fetchall()}
        if "condition" not in cols:
            conn.execute("ALTER TABLE wishlist ADD COLUMN condition TEXT NOT NULL DEFAULT 'Cualquiera'")
        if "store_name" not in cols:
            conn.execute("ALTER TABLE wishlist ADD COLUMN store_name TEXT")
        if "tax_free" not in cols:
            conn.execute("ALTER TABLE wishlist ADD COLUMN tax_free INTEGER NOT NULL DEFAULT 0")
            conn.execute(
                "UPDATE wishlist SET tax_free = 1 WHERE purchased = 1 AND paid_price_jpy >= ?",
                (TAX_FREE_MIN_JPY,),
            )
        if "receipt_id" not in cols:
            conn.execute("ALTER TABLE wishlist ADD COLUMN receipt_id INTEGER")
        if "photo_filename" not in cols:
            conn.execute("ALTER TABLE wishlist ADD COLUMN photo_filename TEXT")

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS fx_cache (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                rate REAL NOT NULL,
                fetched_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS visited_stores (
                store_name TEXT PRIMARY KEY,
                visited_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS store_notes (
                store_name TEXT PRIMARY KEY,
                note TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS friend_requests (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                friend_name TEXT NOT NULL,
                category TEXT NOT NULL DEFAULT 'Otros',
                item_name TEXT NOT NULL,
                max_price_jpy INTEGER,
                purchased INTEGER NOT NULL DEFAULT 0,
                paid_price_jpy INTEGER,
                paid_price_eur REAL,
                settled INTEGER NOT NULL DEFAULT 0,
                store_name TEXT,
                tax_free INTEGER NOT NULL DEFAULT 0,
                receipt_id INTEGER,
                created_at TEXT NOT NULL,
                purchased_at TEXT,
                settled_at TEXT
            )
            """
        )
        fcols = {row["name"] for row in conn.execute("PRAGMA table_info(friend_requests)").fetchall()}
        if "store_name" not in fcols:
            conn.execute("ALTER TABLE friend_requests ADD COLUMN store_name TEXT")
        if "tax_free" not in fcols:
            conn.execute("ALTER TABLE friend_requests ADD COLUMN tax_free INTEGER NOT NULL DEFAULT 0")
        if "receipt_id" not in fcols:
            conn.execute("ALTER TABLE friend_requests ADD COLUMN receipt_id INTEGER")
        if "photo_filename" not in fcols:
            conn.execute("ALTER TABLE friend_requests ADD COLUMN photo_filename TEXT")
        conn.commit()
        conn.commit()
    logger.info("Base de datos SQLite lista en %s", DB_PATH)


# ---------------------------------------------------------------------------
# Tipo de Cambio JPY -> EUR (caché 6h + fallback resiliente)
# ---------------------------------------------------------------------------
async def get_jpy_to_eur_rate() -> tuple[float, bool, str]:
    """Devuelve (rate_jpy_to_eur, is_fallback, source_note)."""
    now = datetime.now(JST)

    mem_rate = _fx_memory_cache.get("rate")
    mem_time = _fx_memory_cache.get("fetched_at")
    if mem_rate and mem_time and (now - mem_time) < FX_CACHE_TTL:
        return mem_rate, False, f"caché ({mem_time.strftime('%H:%M JST')})"

    db_rate: Optional[float] = None
    try:
        with get_db_connection() as conn:
            row = conn.execute("SELECT rate, fetched_at FROM fx_cache WHERE id = 1").fetchone()
            if row:
                db_rate = float(row["rate"])
                db_time = datetime.fromisoformat(row["fetched_at"])
                if (now - db_time) < FX_CACHE_TTL:
                    _fx_memory_cache["rate"] = db_rate
                    _fx_memory_cache["fetched_at"] = db_time
                    return db_rate, False, f"caché DB ({db_time.strftime('%H:%M JST')})"
    except Exception as exc:
        logger.error("Error leyendo fx_cache: %s", exc)

    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(FX_API_URL)
            resp.raise_for_status()
            payload = resp.json()

        if payload.get("result") != "success" or "EUR" not in payload.get("rates", {}):
            raise ValueError(f"Respuesta inesperada de API FX: {payload}")

        rate = float(payload["rates"]["EUR"])
        _fx_memory_cache["rate"] = rate
        _fx_memory_cache["fetched_at"] = now

        try:
            with get_db_connection() as conn:
                conn.execute(
                    """
                    INSERT INTO fx_cache (id, rate, fetched_at)
                    VALUES (1, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        rate = excluded.rate,
                        fetched_at = excluded.fetched_at
                    """,
                    (rate, now.isoformat()),
                )
                conn.commit()
        except Exception as db_exc:
            logger.error("Error guardando fx_cache: %s", db_exc)

        return rate, False, "API en vivo"

    except Exception as exc:
        logger.warning("Fallo API divisa (%s). Usando fallback.", exc)
        if mem_rate:
            return mem_rate, True, "caché expirada (API caída)"
        if db_rate:
            return db_rate, True, "caché DB expirada (API caída)"
        return DEFAULT_FALLBACK_RATE, True, "tasa fija de respaldo (API caída)"


# ---------------------------------------------------------------------------
# Utilidades de Formato, Búsqueda Difusa y Mercado
# ---------------------------------------------------------------------------
def parse_yen_amount(raw: str) -> Optional[int]:
    """Limpia y convierte una cadena de precio en yenes a entero positivo."""
    cleaned = re.sub(r"[¥￥,\.\s]|jpy|yenes|yen", "", raw.strip(), flags=re.IGNORECASE)
    if not cleaned.isdigit():
        return None
    val = int(cleaned)
    return val if val > 0 else None


def format_jpy(amount: int) -> str:
    """Formatea enteros en yenes con separador de miles."""
    return f"{amount:,}".replace(",", ".") + " ¥"


def md_escape(text: Any) -> str:
    """Escapa caracteres especiales de Telegram Markdown v1 en texto libre."""
    s = str(text or "")
    for ch in ("_", "*", "`", "["):
        s = s.replace(ch, f"\\{ch}")
    return s


def market_search_urls(query: str) -> dict[str, str]:
    """Genera enlaces directos de búsqueda en tiendas y portales de coleccionismo japoneses."""
    q = quote_plus(query.strip())
    return {
        "mandarake": f"https://order.mandarake.co.jp/order/listPage/list?keyword={q}",
        "surugaya": f"https://www.suruga-ya.jp/search?category=&search_word={q}",
        "mercari": f"https://jp.mercari.com/search?keyword={q}",
        "yahoo_auctions": f"https://auctions.yahoo.co.jp/search/search?p={q}",
        "jpfans": f"https://www.jpfans.com/search?keyword={q}",
    }


def reference_wiki_urls(query: str, category: str = "") -> list[dict[str, str]]:
    """Genera enlaces directos a wikis y Google Imágenes para verificar visualmente el producto."""
    q = quote_plus(query.strip())
    cat = (category or "").strip().lower()
    links = [
        {"label": "Google Imágenes", "url": f"https://www.google.com/search?tbm=isch&q={q}"},
        {"label": "Google Lens", "url": "https://lens.google.com/"},
    ]
    if "baku" in cat or "bakugan" in query.lower() or "bakutech" in query.lower():
        links.append({"label": "Bakugan Wiki", "url": f"https://bakugan.wiki/wiki/Special:Search?search={q}"})
        links.append({"label": "Bakugan Fandom", "url": f"https://bakugan.fandom.com/wiki/Special:Search?query={q}"})
    elif "nintendo" in cat:
        links.append({"label": "PriceCharting", "url": f"https://www.pricecharting.com/search-products?q={q}&type=prices"})
        links.append({"label": "Nintendo Wiki", "url": f"https://nintendo.fandom.com/wiki/Special:Search?query={q}"})
    else:
        links.append({"label": "Wikipedia", "url": f"https://en.wikipedia.org/w/index.php?search={q}"})
    return links


async def fetch_wiki_thumbnails(names: list[str], category: str = "") -> list[dict[str, str]]:
    """
    Consulta la API pública de MediaWiki (bakugan.wiki / fandom / wikipedia)
    para obtener fotos reales de referencia de los candidatos identificados.
    """
    cat = (category or "").strip().lower()
    joined_lower = " ".join(names).lower()
    if "baku" in cat:
        endpoints = [
            ("https://bakugan.wiki/api.php", "https://bakugan.wiki/wiki/"),
            ("https://bakugan.fandom.com/api.php", "https://bakugan.fandom.com/wiki/"),
        ]
    elif "nintendo" in cat:
        endpoints = []
        if "pokemon" in joined_lower or "pokémon" in joined_lower:
            endpoints.append(("https://bulbapedia.bulbagarden.net/w/api.php", "https://bulbapedia.bulbagarden.net/wiki/"))
        endpoints.extend([
            ("https://en.wikipedia.org/w/api.php", "https://en.wikipedia.org/wiki/"),
            ("https://nintendo.fandom.com/api.php", "https://nintendo.fandom.com/wiki/"),
            ("https://es.wikipedia.org/w/api.php", "https://es.wikipedia.org/wiki/"),
        ])
    else:
        endpoints = [
            ("https://en.wikipedia.org/w/api.php", "https://en.wikipedia.org/wiki/"),
            ("https://es.wikipedia.org/w/api.php", "https://es.wikipedia.org/wiki/"),
        ]

    # Limpiar atributos de Bakugan para mejorar búsqueda en la wiki (ej. "Aquos Viper Helios" -> "Viper Helios")
    attr_re = re.compile(r"^(pyrus|aquos|subterra|haos|darkus|ventus|aurelus)\s+", re.IGNORECASE)
    results: list[dict[str, str]] = []
    seen_titles: set[str] = set()

    async with httpx.AsyncClient(timeout=8.0, follow_redirects=True) as client:
        for raw_name in names[:4]:
            clean_q = attr_re.sub("", raw_name.strip()).strip() or raw_name.strip()
            found = None
            for api_url, base_page in endpoints:
                try:
                    resp = await client.get(
                        api_url,
                        params={
                            "action": "query",
                            "generator": "search",
                            "gsrsearch": clean_q,
                            "gsrlimit": 2,
                            "prop": "pageimages",
                            "piprop": "thumbnail",
                            "pithumbsize": 240,
                            "format": "json",
                        },
                    )
                    if resp.status_code != 200:
                        continue
                    pages = (resp.json().get("query") or {}).get("pages") or {}
                    for page in pages.values():
                        thumb = (page.get("thumbnail") or {}).get("source")
                        title = str(page.get("title") or "").strip()
                        if thumb and title and title.lower() not in seen_titles:
                            seen_titles.add(title.lower())
                            found = {
                                "query": raw_name,
                                "title": title,
                                "image_url": thumb,
                                "page_url": base_page + quote_plus(title.replace(" ", "_")),
                            }
                            break
                except Exception:
                    continue
                if found:
                    break
            if found:
                results.append(found)

    return results


def fuzzy_find_wishlist_item(
    query: str, include_purchased: bool = False
) -> Optional[sqlite3.Row]:
    """Busca el mejor candidato en la wishlist por subcadena y similitud difusa."""
    q_norm = " ".join(query.lower().split())
    if not q_norm:
        return None

    sql = "SELECT * FROM wishlist"
    if not include_purchased:
        sql += " WHERE purchased = 0"

    with get_db_connection() as conn:
        rows = conn.execute(sql).fetchall()

    best_row = None
    best_score = 0.0

    for row in rows:
        name_norm = " ".join(row["name"].lower().split())
        cat_norm = " ".join(row["category"].lower().split())

        if q_norm == name_norm:
            score = 1.0
        elif q_norm in name_norm or name_norm in q_norm:
            ratio = difflib.SequenceMatcher(None, q_norm, name_norm).ratio()
            score = max(0.80, ratio)
        else:
            ratio_name = difflib.SequenceMatcher(None, q_norm, name_norm).ratio()
            ratio_full = difflib.SequenceMatcher(None, q_norm, f"{cat_norm} {name_norm}").ratio()
            q_tokens = set(q_norm.split())
            n_tokens = set(name_norm.split())
            token_overlap = len(q_tokens & n_tokens) / max(len(q_tokens), 1)
            score = max(ratio_name, ratio_full, token_overlap * 0.85)

        if row["purchased"] == 0:
            score += 0.02

        if score > best_score:
            best_score = score
            best_row = row

    return best_row if best_score >= 0.45 else None


async def evaluate_price_data(query_name: str, price_jpy: int) -> dict[str, Any]:
    """Calcula todos los datos de evaluación de un precio frente a la wishlist."""
    rate, is_fallback, fx_source = await get_jpy_to_eur_rate()
    price_eur = round(price_jpy * rate, 2)
    tax_free_applies = price_jpy >= TAX_FREE_MIN_JPY
    tax_free_jpy = int(round(price_jpy / 1.10)) if tax_free_applies else None
    tax_free_eur = round(tax_free_jpy * rate, 2) if tax_free_jpy is not None else None
    tax_free_refund_jpy = (price_jpy - tax_free_jpy) if tax_free_jpy is not None else None
    tax_free_refund_eur = round(tax_free_refund_jpy * rate, 2) if tax_free_refund_jpy is not None else None

    item = fuzzy_find_wishlist_item(query_name, include_purchased=True)
    verdict_code = "not_found"
    verdict_label = "No encontrado en wishlist"
    tax_free_saves_budget = False

    if item is not None:
        max_jpy = int(item["max_price_jpy"])
        if price_jpy <= max_jpy * 0.85:
            verdict_code = "bargain"
            verdict_label = "[CHOLLO] (por debajo del 85% de tu máximo)"
        elif price_jpy <= max_jpy:
            verdict_code = "fair"
            verdict_label = "[PRECIO JUSTO] (dentro de tu máximo)"
        else:
            diff_pct = ((price_jpy - max_jpy) / max_jpy) * 100
            verdict_code = "expensive"
            verdict_label = f"[CARO] (+{diff_pct:.1f}% sobre tu máximo)"
            if tax_free_jpy is not None and tax_free_jpy <= max_jpy:
                tax_free_saves_budget = True

    return {
        "query": query_name,
        "price_jpy": price_jpy,
        "price_eur": price_eur,
        "rate": rate,
        "is_fallback": is_fallback,
        "fx_source": fx_source,
        "tax_free_applies": tax_free_applies,
        "tax_free_jpy": tax_free_jpy,
        "tax_free_eur": tax_free_eur,
        "tax_free_refund_jpy": tax_free_refund_jpy,
        "tax_free_refund_eur": tax_free_refund_eur,
        "item": dict(item) if item is not None else None,
        "verdict_code": verdict_code,
        "verdict_label": verdict_label,
        "tax_free_saves_budget": tax_free_saves_budget,
        "market_urls": market_search_urls(query_name),
    }


def get_visited_stores() -> set[str]:
    """Devuelve el conjunto de nombres de tiendas marcadas como visitadas."""
    try:
        with get_db_connection() as conn:
            rows = conn.execute("SELECT store_name FROM visited_stores").fetchall()
            return {row["store_name"] for row in rows}
    except Exception as exc:
        logger.error("Error leyendo visited_stores: %s", exc)
        return set()


def set_store_visited(store_name: str, visited: bool) -> bool:
    """Marca o desmarca una tienda como visitada en SQLite y devuelve el nuevo estado."""
    with get_db_connection() as conn:
        if visited:
            now_iso = datetime.now(JST).isoformat()
            conn.execute(
                """
                INSERT INTO visited_stores (store_name, visited_at)
                VALUES (?, ?)
                ON CONFLICT(store_name) DO UPDATE SET visited_at = excluded.visited_at
                """,
                (store_name, now_iso),
            )
        else:
            conn.execute("DELETE FROM visited_stores WHERE store_name = ?", (store_name,))
        conn.commit()
    return visited


def toggle_store_visited(store_name: str) -> bool:
    """Alterna el estado visitado de una tienda y devuelve el nuevo estado."""
    is_visited = store_name in get_visited_stores()
    return set_store_visited(store_name, not is_visited)


def fuzzy_find_store(query: str, stores: list[dict]) -> Optional[dict]:
    """Busca una tienda por coincidencia parcial o similitud difusa sobre su nombre."""
    q_norm = " ".join(query.lower().split())
    if not q_norm or not stores:
        return None

    for s in stores:
        if q_norm == s["name"].lower():
            return s

    partial = [s for s in stores if q_norm in s["name"].lower()]
    if partial:
        return partial[0]

    best_store = None
    best_score = 0.0
    for s in stores:
        score = SequenceMatcher(None, q_norm, s["name"].lower()).ratio()
        if score > best_score:
            best_score = score
            best_store = s
    return best_store if best_score >= 0.45 else None


def get_store_notes() -> dict[str, str]:
    """Devuelve un diccionario {store_name: note} con notas personales de tiendas."""
    try:
        with get_db_connection() as conn:
            rows = conn.execute("SELECT store_name, note FROM store_notes").fetchall()
            return {row["store_name"]: row["note"] for row in rows}
    except Exception as exc:
        logger.error("Error leyendo store_notes: %s", exc)
        return {}


def set_store_note(store_name: str, note: str) -> str:
    """Guarda o elimina la nota personal de una tienda en SQLite."""
    clean = note.strip()
    with get_db_connection() as conn:
        if clean:
            now_iso = datetime.now(JST).isoformat()
            conn.execute(
                """
                INSERT INTO store_notes (store_name, note, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(store_name) DO UPDATE SET note = excluded.note, updated_at = excluded.updated_at
                """,
                (store_name, clean, now_iso),
            )
        else:
            conn.execute("DELETE FROM store_notes WHERE store_name = ?", (store_name,))
        conn.commit()
    return clean


def get_budget_eur() -> float:
    """Obtiene el presupuesto en EUR desde SQLite (o BUDGET_EUR de .env por defecto)."""
    try:
        with get_db_connection() as conn:
            row = conn.execute("SELECT value FROM settings WHERE key = 'budget_eur'").fetchone()
            if row:
                return float(row["value"])
    except Exception as exc:
        logger.error("Error leyendo budget_eur de settings: %s", exc)
    return BUDGET_EUR


def set_budget_eur(amount: float) -> None:
    """Guarda un nuevo presupuesto en EUR en SQLite."""
    with get_db_connection() as conn:
        conn.execute(
            """
            INSERT INTO settings (key, value)
            VALUES ('budget_eur', ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            (f"{amount:.2f}",),
        )
        conn.commit()


def get_budget_summary() -> dict[str, Any]:
    """Devuelve estadísticas de gasto, desglose por categoría y presupuesto restante."""
    budget_eur = get_budget_eur()
    with get_db_connection() as conn:
        row = conn.execute(
            """
            SELECT COUNT(*) AS count_bought,
                   COALESCE(SUM(paid_price_jpy), 0) AS total_jpy,
                   COALESCE(SUM(paid_price_eur), 0.0) AS total_eur
            FROM wishlist
            WHERE purchased = 1
            """
        ).fetchone()
        cat_rows = conn.execute(
            """
            SELECT category,
                   COUNT(*) AS count,
                   COALESCE(SUM(paid_price_jpy), 0) AS total_jpy,
                   COALESCE(SUM(paid_price_eur), 0.0) AS total_eur
            FROM wishlist
            WHERE purchased = 1
            GROUP BY category
            ORDER BY total_eur DESC
            """
        ).fetchall()
    total_jpy = int(row["total_jpy"])
    total_eur = round(float(row["total_eur"]), 2)
    remaining_eur = round(budget_eur - total_eur, 2)
    by_category = [
        {
            "category": r["category"],
            "count": int(r["count"]),
            "total_jpy": int(r["total_jpy"]),
            "total_eur": round(float(r["total_eur"]), 2),
        }
        for r in cat_rows
    ]
    return {
        "count_bought": int(row["count_bought"]),
        "total_jpy": total_jpy,
        "total_eur": total_eur,
        "budget_eur": budget_eur,
        "remaining_eur": remaining_eur,
        "by_category": by_category,
    }


def check_budget_warning(budget: dict[str, Any]) -> Optional[str]:
    """Devuelve un aviso si el presupuesto restante es <= 0 o <= 20% del total."""
    rem = budget["remaining_eur"]
    total = budget["budget_eur"]
    if rem <= 0:
        return f"[ALERTA PRESUPUESTO] Has superado tu presupuesto ({rem:.2f} EUR restantes)."
    if total > 0 and rem <= total * 0.20:
        return f"[AVISO PRESUPUESTO] Te queda menos del 20% del presupuesto ({rem:.2f} EUR restantes)."
    return None


# ---------------------------------------------------------------------------
# Geofencing & Itinerario
# ---------------------------------------------------------------------------
def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Calcula la distancia geodésica en kilómetros entre dos coordenadas."""
    earth_radius_km = 6371.0
    d_lat = math.radians(lat2 - lat1)
    d_lon = math.radians(lon2 - lon1)
    a = (
        math.sin(d_lat / 2) ** 2
        + math.cos(math.radians(lat1))
        * math.cos(math.radians(lat2))
        * math.sin(d_lon / 2) ** 2
    )
    c = 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))
    return earth_radius_km * c


def format_distance(km: float) -> str:
    """Formatea distancia en metros (<1 km) o kilómetros."""
    if km < 1.0:
        return f"{int(round(km * 1000))} m"
    return f"{km:.2f} km"


def load_json_file(path: Path) -> list[dict[str, Any]]:
    """Carga un archivo JSON de forma segura."""
    try:
        with path.open("r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as exc:
        logger.error("No se pudo cargar %s: %s", path, exc)
        return []


def get_store_status_for_date(
    store: dict[str, Any], target_date: date, now_jst: Optional[datetime] = None
) -> tuple[bool, str]:
    """
    Comprueba si una tienda abre en target_date usando special_closures y closed_weekdays.
    Si se pasa now_jst (hora actual en Japón), también comprueba si está abierta en esa hora exacta.
    Devuelve (is_open, status_text).
    """
    iso = target_date.isoformat()
    special = store.get("special_closures", {})
    hours_str = str(store.get("hours", "Horario habitual")).strip()

    if iso in special:
        val = str(special[iso]).strip()
        if val.lower() == "closed":
            return False, "CERRADA hoy (festivo / cierre especial)"
        hours_str = val
    elif target_date.weekday() in store.get("closed_weekdays", []):
        return False, "CERRADA hoy (día de descanso semanal)"

    if now_jst is not None and now_jst.date() == target_date:
        m = re.search(r"(\d{1,2}):(\d{2})\s*[-–]\s*(\d{1,2}):(\d{2})", hours_str)
        if m:
            open_min = int(m.group(1)) * 60 + int(m.group(2))
            close_min = int(m.group(3)) * 60 + int(m.group(4))
            cur_min = now_jst.hour * 60 + now_jst.minute
            open_txt = f"{int(m.group(1)):02d}:{int(m.group(2)):02d}"
            close_txt = f"{int(m.group(3)):02d}:{int(m.group(4)):02d}"
            if cur_min < open_min:
                return False, f"CERRADA ahora (abre a las {open_txt} JST · {hours_str})"
            if cur_min >= close_min:
                return False, f"CERRADA ahora (cerró a las {close_txt} JST · {hours_str})"
            mins_left = close_min - cur_min
            if mins_left <= 45:
                return True, f"ABIERTA — cierra en {mins_left} min ({hours_str})"
            return True, f"ABIERTA ahora ({hours_str})"

    return True, f"ABRE hoy ({hours_str})"


def build_daily_summary(target_date: date) -> str:
    """Construye el mensaje diario según itinerario, tiendas y avisos críticos."""
    itinerary = load_json_file(ITINERARY_PATH)
    stores = load_json_file(STORES_PATH)

    iso_today = target_date.isoformat()
    current_stop = None
    for stop in itinerary:
        if stop["start_date"] <= iso_today <= stop["end_date"]:
            current_stop = stop
            break

    lines = [f"*Resumen del Día — {target_date.strftime('%d/%m/%Y')} (JST)*"]

    if current_stop:
        city = current_stop["city"]
        lines.append(f"*Ciudad:* {current_stop['label']}")
        if current_stop.get("notes"):
            lines.append(f"_{current_stop['notes']}_")

        city_stores = [s for s in stores if s.get("city", "").lower() == city.lower()]
        if city_stores:
            visited = get_visited_stores()
            lines.append("\n*Tiendas recomendadas hoy:*")
            for s in city_stores:
                is_open, status_label = get_store_status_for_date(s, target_date)
                tag = "[ABIERTA]" if is_open else "[CERRADA]"
                if s["name"] in visited:
                    tag += " [VISITADA]"
                maps_url = s.get("maps_url") or f"https://www.google.com/maps/search/?api=1&query={quote_plus(s['name'] + ' ' + s['city'] + ' Japan')}"
                lines.append(
                    f"• {tag} *{s['name']}* — {status_label} — [Mapa]({maps_url})\n"
                    f"  _{s.get('notes', '')}_"
                )
        else:
            lines.append("\n*Hoy no hay tiendas principales de caza en esta parada.*")
    else:
        lines.append("*Fuera de las fechas del itinerario principal (16 dic - 2 ene).*")

    lines.append("\n*Recordatorios críticos:*")
    lines.append(
        "• Lleva siempre el *pasaporte físico* (o *Visit Japan Web*) para registrar Tax-Free en compras >= *5.500 ¥* (IVA incl.). "
        "Pagas el 100% en caja, *no abras/uses* las compras en Japón y pide el reembolso (~10%) en el aeropuerto al salir."
    )

    if target_date == date(2026, 12, 30):
        lines.append(
            "• *AVISO 30 DIC:* ¡Último día con horarios normales antes de los cierres de Fin de Año! "
            "Prioriza hoy las tiendas especializadas."
        )
    elif target_date in (date(2026, 12, 31), date(2027, 1, 1), date(2027, 1, 2)):
        lines.append(
            "• *AVISO AÑO NUEVO (年末年始):* Muchas tiendas tienen horario reducido o están cerradas. "
            "Comprueba horarios antes de desplazarte."
        )
    if target_date == date(2027, 1, 2):
        lines.append(
            "• *RECORDATORIO AEROPUERTO (TAX-FREE):* Si vuelas hoy, llega con margen, pasa tu pasaporte "
            "por el quiosco de aduanas (*e-kiosk* / *Visit Japan Web*) *antes de facturar maletas* y ten "
            "las compras Tax-Free sin abrir a mano por si toca inspección. Usa `/taxfree` para ver tu reembolso."
        )

    return "\n".join(lines)


def build_tax_free_summary(rate: float) -> dict[str, Any]:
    """Devuelve el resumen de compras elegibles para reembolso Tax-Free en el aeropuerto."""
    with get_db_connection() as conn:
        rows = conn.execute(
            """
            SELECT id, category, condition, name, paid_price_jpy, paid_price_eur, purchased_at, store_name, tax_free
            FROM wishlist
            WHERE purchased = 1 AND tax_free = 1
            ORDER BY purchased_at DESC
            """
        ).fetchall()

    items = []
    total_paid_jpy = 0
    total_refund_jpy = 0
    for r in rows:
        paid_jpy = int(r["paid_price_jpy"] or 0)
        net_jpy = int(round(paid_jpy / 1.10))
        refund_jpy = max(0, paid_jpy - net_jpy)
        refund_eur = round(refund_jpy * rate, 2)
        total_paid_jpy += paid_jpy
        total_refund_jpy += refund_jpy
        items.append(
            {
                "id": r["id"],
                "category": r["category"],
                "condition": r["condition"],
                "name": r["name"],
                "store_name": r["store_name"] or "",
                "paid_price_jpy": paid_jpy,
                "paid_price_eur": round(float(r["paid_price_eur"] or (paid_jpy * rate)), 2),
                "refund_jpy": refund_jpy,
                "refund_eur": refund_eur,
                "purchased_at": r["purchased_at"] or "",
            }
        )

    return {
        "count": len(items),
        "total_paid_jpy": total_paid_jpy,
        "total_paid_eur": round(total_paid_jpy * rate, 2),
        "total_refund_jpy": total_refund_jpy,
        "total_refund_eur": round(total_refund_jpy * rate, 2),
        "items": items,
    }


def build_tax_free_message(rate: float) -> str:
    """Formatea el resumen Tax-Free de aeropuerto para Telegram."""
    tf = build_tax_free_summary(rate)
    lines = ["*Tax-Free para el Aeropuerto (Reembolso ~10%)*"]

    if not tf["items"]:
        lines.append("\nNo tienes compras marcadas como Tax-Free todavía.")
    else:
        lines.append(
            f"\n• Compras elegibles: *{tf['count']}*\n"
            f"• Total pagado: {format_jpy(tf['total_paid_jpy'])} ({tf['total_paid_eur']:.2f} €)\n"
            f"• *Reembolso estimado:* *{format_jpy(tf['total_refund_jpy'])}* (~*{tf['total_refund_eur']:.2f} €*)\n"
        )
        for it in tf["items"]:
            store_tag = f" @ _{md_escape(it['store_name'])}_" if it["store_name"] else ""
            lines.append(
                f"• `#{it['id']}` *{md_escape(it['name'])}*{store_tag} — "
                f"{format_jpy(it['paid_price_jpy'])} (reembolso ~{format_jpy(it['refund_jpy'])})"
            )

    lines.append(
        "\n*Checklist de salida en aeropuerto:*\n"
        "1. Llega con margen antes de facturar maletas.\n"
        "2. Escanea tu *pasaporte* en el *e-kiosk* de aduanas (o *Visit Japan Web*).\n"
        "3. *Verde:* confirmado | *Rojo:* enseña los artículos (sin abrir/usar).\n"
        "4. Recibe el reembolso del ~10% en tu tarjeta/app/efectivo."
    )
    return "\n".join(lines)


def build_balance_summary(target_date: date) -> str:
    """Construye el balance de compras del día, gasto acumulado, presupuesto y tiendas visitadas."""
    iso_prefix = target_date.isoformat()
    with get_db_connection() as conn:
        today_items = conn.execute(
            """
            SELECT id, category, name, paid_price_jpy, paid_price_eur, store_name
            FROM wishlist
            WHERE purchased = 1 AND purchased_at LIKE ?
            ORDER BY purchased_at
            """,
            (f"{iso_prefix}%",),
        ).fetchall()
        pending_count = conn.execute(
            "SELECT COUNT(*) AS cnt FROM wishlist WHERE purchased = 0"
        ).fetchone()["cnt"]

    budget = get_budget_summary()
    visited_count = len(get_visited_stores())
    total_stores = len(load_json_file(STORES_PATH))

    lines = [f"*Balance de Compras — {target_date.strftime('%d/%m/%Y')} (JST)*"]

    if today_items:
        day_jpy = sum(int(r["paid_price_jpy"] or 0) for r in today_items)
        day_eur = sum(float(r["paid_price_eur"] or 0.0) for r in today_items)
        lines.append(f"\n*Compras del día ({len(today_items)}):*")
        for r in today_items:
            store_tag = f" @ _{md_escape(r['store_name'])}_" if r["store_name"] else ""
            lines.append(
                f"• `#{r['id']}` [{md_escape(r['category'])}] {md_escape(r['name'])}{store_tag} — "
                f"{format_jpy(int(r['paid_price_jpy'] or 0))} ({float(r['paid_price_eur'] or 0.0):.2f} €)"
            )
        lines.append(f"*Total del día:* {format_jpy(day_jpy)} ({day_eur:.2f} €)")
    else:
        lines.append("\nNo hay compras registradas en esta fecha.")

    lines.append(
        f"\n*Estado general:*\n"
        f"• Comprados en total: *{budget['count_bought']}* | Pendientes: *{pending_count}*\n"
        f"• Gastado total: {format_jpy(budget['total_jpy'])} (*{budget['total_eur']:.2f} €*)\n"
        f"• Restante: *{budget['remaining_eur']:.2f} €* / {budget['budget_eur']:.2f} €\n"
        f"• Tiendas visitadas: *{visited_count}* / {total_stores}"
    )
    if budget.get("by_category"):
        lines.append("\n*Gasto por categoría:*")
        for cat in budget["by_category"]:
            lines.append(
                f"• *{cat['category']}* ({cat['count']}): "
                f"{format_jpy(cat['total_jpy'])} (*{cat['total_eur']:.2f} €*)"
            )
    return "\n".join(lines)


def get_friends_summary() -> dict[str, Any]:
    """Devuelve resumen de encargos pendientes y deuda por amigo."""
    with get_db_connection() as conn:
        rows = conn.execute(
            """
            SELECT friend_name,
                   SUM(CASE WHEN purchased = 0 THEN 1 ELSE 0 END) AS pending_count,
                   SUM(CASE WHEN purchased = 1 AND settled = 0 THEN 1 ELSE 0 END) AS owed_count,
                   COALESCE(SUM(CASE WHEN purchased = 1 AND settled = 0 THEN paid_price_jpy ELSE 0 END), 0) AS owed_jpy,
                   COALESCE(SUM(CASE WHEN purchased = 1 AND settled = 0 THEN paid_price_eur ELSE 0.0 END), 0.0) AS owed_eur
            FROM friend_requests
            GROUP BY LOWER(friend_name)
            ORDER BY owed_eur DESC, pending_count DESC, friend_name ASC
            """
        ).fetchall()

    by_friend = [
        {
            "friend_name": r["friend_name"],
            "pending_count": int(r["pending_count"] or 0),
            "owed_count": int(r["owed_count"] or 0),
            "owed_jpy": int(r["owed_jpy"] or 0),
            "owed_eur": round(float(r["owed_eur"] or 0.0), 2),
        }
        for r in rows
    ]
    total_owed_jpy = sum(f["owed_jpy"] for f in by_friend)
    total_owed_eur = round(sum(f["owed_eur"] for f in by_friend), 2)
    return {
        "total_owed_jpy": total_owed_jpy,
        "total_owed_eur": total_owed_eur,
        "by_friend": by_friend,
    }


def fuzzy_find_friend_request(query: str, include_purchased: bool = False) -> Optional[dict[str, Any]]:
    """Busca un encargo de amigo por coincidencia parcial/difusa."""
    q_norm = " ".join(query.lower().split())
    if not q_norm:
        return None
    sql = "SELECT * FROM friend_requests"
    if not include_purchased:
        sql += " WHERE purchased = 0"
    with get_db_connection() as conn:
        rows = conn.execute(sql).fetchall()

    best_row = None
    best_score = 0.0
    for row in rows:
        name_norm = " ".join(row["item_name"].lower().split())
        if q_norm == name_norm:
            score = 1.0
        elif q_norm in name_norm or name_norm in q_norm:
            score = max(0.80, difflib.SequenceMatcher(None, q_norm, name_norm).ratio())
        else:
            score = difflib.SequenceMatcher(None, q_norm, name_norm).ratio()
        if score > best_score:
            best_score = score
            best_row = row
    return dict(best_row) if best_row is not None and best_score >= 0.45 else None


def _pt_today_str() -> str:
    return datetime.now(PT).date().isoformat()


def _next_daily_reset_iso() -> tuple[str, str]:
    """Devuelve (iso_utc, etiqueta_jst) del próximo reset diario (00:00 PT = 17:00 JST)."""
    now_pt = datetime.now(PT)
    next_pt = (now_pt + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    next_jst = next_pt.astimezone(JST)
    return next_jst.isoformat(), next_jst.strftime("%H:%M JST")


def _save_ai_status(data: dict[str, Any]) -> None:
    try:
        with get_db_connection() as conn:
            conn.execute(
                """
                INSERT INTO settings (key, value)
                VALUES ('ai_status', ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (json.dumps(data, ensure_ascii=False),),
            )
            conn.commit()
    except Exception as exc:
        logger.debug("No se pudo guardar ai_status: %s", exc)


def get_ai_status() -> dict[str, Any]:
    """Devuelve el estado actual de Gemini/Ollama, llamadas de hoy (según día PT) y ventana de reset."""
    if not GEMINI_API_KEY and not OLLAMA_URL:
        return {
            "state": "unconfigured",
            "label": "IA: Sin clave",
            "detail": "Añade GEMINI_API_KEY o OLLAMA_URL en .env",
            "calls_today": 0,
            "model": "",
            "retry_after": None,
        }
    if AI_PROVIDER == "ollama" or (not GEMINI_API_KEY and OLLAMA_URL):
        return {
            "state": "ok",
            "label": "IA: Ollama local",
            "detail": f"Local ({OLLAMA_TEXT_MODEL} / {OLLAMA_VISION_MODEL})",
            "calls_today": 0,
            "model": f"ollama/{OLLAMA_VISION_MODEL}",
            "retry_after": None,
        }

    pt_day = _pt_today_str()
    stored: dict[str, Any] = {}
    try:
        with get_db_connection() as conn:
            row = conn.execute("SELECT value FROM settings WHERE key = 'ai_status'").fetchone()
            if row:
                stored = json.loads(row["value"])
    except Exception:
        stored = {}

    if stored.get("pt_day") != pt_day:
        stored = {
            "pt_day": pt_day,
            "state": "ok",
            "calls_today": 0,
            "model": stored.get("model", ""),
            "retry_after": None,
            "detail": "Lista para usar",
        }

    state = stored.get("state", "ok")
    calls = int(stored.get("calls_today", 0))
    retry_after = stored.get("retry_after")
    detail = stored.get("detail", "Lista para usar")

    if state in ("rate_limited", "unavailable") and retry_after:
        try:
            reset_dt = datetime.fromisoformat(retry_after)
            now_jst = datetime.now(JST)
            if now_jst >= reset_dt:
                state = "ok"
                retry_after = None
                detail = "Cuota restablecida"
            else:
                secs = int((reset_dt - now_jst).total_seconds())
                if secs <= 120:
                    detail = f"Reintentar en ~{max(secs, 1)}s"
                else:
                    detail = f"Reset aprox. {reset_dt.astimezone(JST).strftime('%H:%M JST')}"
        except Exception:
            pass

    if state == "ok":
        label = f"IA: OK ({calls} hoy)"
    elif state == "rate_limited":
        label = f"IA: 429 ({detail})"
    else:
        label = f"IA: 503 ({detail})"

    return {
        "state": state,
        "label": label,
        "detail": detail,
        "calls_today": calls,
        "model": stored.get("model", ""),
        "retry_after": retry_after,
    }


def _record_ai_event(
    state: str, model: str = "", error_text: str = "", increment_calls: bool = False
) -> None:
    """Actualiza el indicador de estado IA en SQLite tras cada petición a Gemini."""
    pt_day = _pt_today_str()
    current = get_ai_status()
    calls = current.get("calls_today", 0)
    if increment_calls:
        calls += 1

    retry_after = None
    detail = "Lista para usar"
    if state == "rate_limited":
        m_sec = re.search(r"retry in\s+(\d+(?:\.\d+)?)s|\"retryDelay\"\s*:\s*\"(\d+)s\"", error_text, re.IGNORECASE)
        if m_sec:
            secs = int(float(m_sec.group(1) or m_sec.group(2)))
            retry_dt = datetime.now(JST) + timedelta(seconds=max(secs, 10))
            retry_after = retry_dt.isoformat()
            detail = f"Reintentar en ~{secs}s"
        elif "day" in error_text.lower() or "daily" in error_text.lower() or "quota" in error_text.lower():
            retry_after, jst_str = _next_daily_reset_iso()
            detail = f"Reset diario {jst_str}"
        else:
            retry_dt = datetime.now(JST) + timedelta(seconds=60)
            retry_after = retry_dt.isoformat()
            detail = "Reintentar en ~60s"
    elif state == "unavailable":
        retry_dt = datetime.now(JST) + timedelta(seconds=45)
        retry_after = retry_dt.isoformat()
        detail = "Saturada temporalmente"

    _save_ai_status(
        {
            "pt_day": pt_day,
            "state": state,
            "calls_today": calls,
            "model": model or current.get("model", ""),
            "retry_after": retry_after,
            "detail": detail,
            "updated_at": datetime.now(JST).isoformat(),
        }
    )


async def _call_gemini_json(
    parts: list[dict[str, Any]], temperature: float = 0.2, use_search: bool = False
) -> dict[str, Any]:
    """Llama a Gemini REST API con cabecera x-goog-api-key, fallback de modelos y Search Grounding opcional."""
    if not GEMINI_API_KEY:
        raise RuntimeError("GEMINI_API_KEY no configurada")

    headers = {
        "Content-Type": "application/json",
        "x-goog-api-key": GEMINI_API_KEY,
    }

    def _build_body(with_search: bool) -> dict[str, Any]:
        gen_cfg: dict[str, Any] = {"temperature": temperature}
        if not with_search:
            gen_cfg["responseMimeType"] = "application/json"
        b: dict[str, Any] = {
            "contents": [{"parts": parts}],
            "generationConfig": gen_cfg,
        }
        if with_search:
            b["tools"] = [{"google_search": {}}]
        return b

    def _extract_sources(payload: dict[str, Any]) -> list[dict[str, str]]:
        sources: list[dict[str, str]] = []
        seen: set[str] = set()
        try:
            gm = payload["candidates"][0].get("groundingMetadata") or {}
            for chunk in gm.get("groundingChunks") or []:
                web = chunk.get("web") or {}
                uri = str(web.get("uri") or "").strip()
                title = str(web.get("title") or uri).strip()
                if uri and uri not in seen:
                    seen.add(uri)
                    sources.append({"title": title, "url": uri})
                    if len(sources) >= 5:
                        break
        except Exception:
            pass
        return sources

    def _parse_json_text(raw_text: str) -> dict[str, Any]:
        text = raw_text.strip()
        if text.startswith("```"):
            text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.IGNORECASE | re.DOTALL).strip()
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            m = re.search(r"\{.*\}", text, re.DOTALL)
            if m:
                return json.loads(m.group(0))
            raise

    async def _discover_models(client: httpx.AsyncClient) -> list[str]:
        excluded = (
            "embedding", "aqa", "imagen", "veo", "tts", "audio", "live",
            "robotics", "computer-use", "image-generation", "flash-image", "-image",
        )
        try:
            r = await client.get(
                "https://generativelanguage.googleapis.com/v1beta/models",
                headers={"x-goog-api-key": GEMINI_API_KEY},
            )
            if r.status_code != 200:
                return []
            models_data = r.json().get("models", [])
            valid = []
            for m in models_data:
                methods = m.get("supportedGenerationMethods", [])
                name = str(m.get("name", "")).removeprefix("models/")
                low = name.lower()
                if (
                    "generateContent" in methods
                    and "gemini" in low
                    and not any(bad in low for bad in excluded)
                ):
                    valid.append(name)
            flash_other = [n for n in valid if "flash" in n.lower() and "flash-lite" not in n.lower()]
            pro_models = [n for n in valid if "pro" in n.lower()]
            flash_lite = [n for n in valid if "flash-lite" in n.lower()]
            return (flash_other + pro_models + flash_lite)[:6]
        except Exception:
            return []

    candidates = [GEMINI_MODEL] if GEMINI_MODEL else []
    for fallback in ("gemini-2.5-flash", "gemini-2.0-flash", "gemini-flash-latest"):
        if fallback not in candidates:
            candidates.append(fallback)

    last_err = None
    discovered_checked = False
    async with httpx.AsyncClient(timeout=12.0) as client:
        idx = 0
        while idx < len(candidates) and idx < 4:
            model = candidates[idx]
            idx += 1
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
            try:
                resp = await client.post(url, headers=headers, json=_build_body(use_search))
                if use_search and resp.status_code in (400, 429):
                    # Respaldo si el modelo no soporta google_search o agota cuota de búsqueda
                    resp = await client.post(url, headers=headers, json=_build_body(False))
            except httpx.TimeoutException:
                last_err = f"Timeout (>20s) esperando respuesta de {model}"
                continue
            except httpx.HTTPError as exc:
                last_err = f"Error de red en {model} ({type(exc).__name__}: {exc})"
                continue

            if resp.status_code in (404, 429, 503):
                last_err = f"Modelo {model}: {resp.status_code} ({resp.text[:180]})"
                if not discovered_checked:
                    discovered_checked = True
                    for d_model in await _discover_models(client):
                        if d_model not in candidates:
                            candidates.append(d_model)
                continue
            if resp.status_code >= 400:
                raise RuntimeError(f"Error Gemini ({resp.status_code}) en {model}: {resp.text[:240]}")

            payload = resp.json()
            parts_out = payload["candidates"][0]["content"].get("parts") or []
            text = "\n".join(str(p.get("text", "")) for p in parts_out if "text" in p).strip()
            parsed = _parse_json_text(text)
            if isinstance(parsed, dict):
                parsed["model_used"] = model
                parsed["sources"] = _extract_sources(payload)
            _record_ai_event("ok", model=model, increment_calls=True)
            return parsed

    err_str = last_err or "No se encontró ningún modelo Gemini disponible en este momento."
    if ": 429 " in err_str:
        _record_ai_event("rate_limited", error_text=err_str)
    elif ": 503 " in err_str:
        _record_ai_event("unavailable", error_text=err_str)
    raise RuntimeError(err_str)


async def _call_ollama_json(
    prompt: str,
    images: Optional[list[tuple[bytes, str]]] = None,
    temperature: float = 0.2,
) -> dict[str, Any]:
    """Llama a una instancia local de Ollama (/api/chat) en formato JSON."""
    if not OLLAMA_URL:
        raise RuntimeError("OLLAMA_URL no configurada")

    model = OLLAMA_VISION_MODEL if images else OLLAMA_TEXT_MODEL
    msg: dict[str, Any] = {"role": "user", "content": prompt}
    if images:
        msg["images"] = [base64.b64encode(img_b).decode("ascii") for img_b, _ in images]

    body = {
        "model": model,
        "messages": [msg],
        "format": "json",
        "stream": False,
        "options": {
            "temperature": temperature,
            "num_ctx": 2048,
            "num_predict": 350,
        },
    }

    async with httpx.AsyncClient(timeout=None) as client:
        resp = await client.post(f"{OLLAMA_URL}/api/chat", json=body)
        if resp.status_code >= 400:
            raise RuntimeError(f"Error Ollama ({resp.status_code}) con {model}: {resp.text[:220]}")
        payload = resp.json()

    raw_text = str(payload.get("message", {}).get("content", "")).strip()
    if raw_text.startswith("```"):
        raw_text = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_text, flags=re.IGNORECASE | re.DOTALL).strip()
    try:
        parsed = json.loads(raw_text)
    except json.JSONDecodeError:
        m = re.search(r"\{.*\}", raw_text, re.DOTALL)
        if not m:
            raise
        parsed = json.loads(m.group(0))
    if isinstance(parsed, dict):
        parsed["model_used"] = f"ollama/{model}"
        parsed.setdefault("sources", [])
    return parsed


async def _call_ai_json(
    prompt: str,
    images: Optional[list[tuple[bytes, str]]] = None,
    temperature: float = 0.2,
    use_search: bool = False,
) -> dict[str, Any]:
    """Enruta entre Gemini y Ollama local según AI_PROVIDER (auto | gemini | ollama)."""
    if AI_PROVIDER == "ollama":
        return await _call_ollama_json(prompt, images=images, temperature=temperature)

    parts: list[dict[str, Any]] = [{"text": prompt}]
    if images:
        for img_b, mime in images:
            parts.append({"inline_data": {"mime_type": mime, "data": base64.b64encode(img_b).decode("ascii")}})

    if AI_PROVIDER == "gemini" or not OLLAMA_URL:
        return await _call_gemini_json(parts, temperature=temperature, use_search=use_search)

    if GEMINI_API_KEY:
        try:
            return await _call_gemini_json(parts, temperature=temperature, use_search=use_search)
        except Exception as exc:
            logger.warning("Gemini falló (%s). Usando respaldo local Ollama (%s).", exc, OLLAMA_URL)

    return await _call_ollama_json(prompt, images=images, temperature=temperature)


async def identify_product_from_image(
    image_bytes: Optional[bytes] = None,
    mime_type: str = "image/jpeg",
    user_hint: str = "",
    images: Optional[list[tuple[bytes, str]]] = None,
) -> dict[str, Any]:
    """
    Identifica un artículo de coleccionismo (Bakugan/BakuTech/Nintendo/etc.)
    a partir de 1 o varias fotos desde distintos ángulos y estima su precio online.
    """
    img_list: list[tuple[bytes, str]] = list(images) if images else []
    if image_bytes is not None and not img_list:
        img_list = [(image_bytes, mime_type)]
    if not img_list:
        raise ValueError("No se proporcionó ninguna imagen")

    angle_note = (
        f"Se adjuntan {len(img_list)} fotos desde distintos ángulos del mismo artículo. "
        "Combina los detalles de todas las vistas (alas, cuernos, atributo, marcas, trasera o caja) "
        "para identificar con máxima precisión el modelo exacto.\n"
        if len(img_list) > 1
        else ""
    )
    hint_line = f"\nNota del usuario: {user_hint}" if user_hint else ""
    prompt = (
        "Eres un experto en coleccionismo japonés (Bakugan Battle Brawlers, New Vestroia, "
        "Gundalian Invaders, Mechtanium Surge, BakuTech, y consolas/juegos Nintendo).\n"
        f"{angle_note}"
        "REGLA CRÍTICA: NUNCA inventes nombres ficticios de Bakugan ni de juegos. "
        "Si es una figura suelta sin caja ni texto y no estás 100% seguro del molde exacto, "
        "pon confidence='baja' o 'media', da tu mejor estimación real en 'name' y ofrece 2 o 3 "
        "candidatos reales en 'alternatives'. Si hay texto japonés, caja o etiqueta, léelo con precisión.\n"
        "Devuelve ÚNICAMENTE un JSON válido con estas claves:\n"
        '- "name": nombre real del producto (ej. "Darkus Dharak", "BakuTech Flare Dragaon", "Pokemon Emerald GBA").\n'
        '- "alternatives": lista de 0 a 3 nombres reales alternativos si hay duda con el molde.\n'
        '- "confidence": una de ["alta", "media", "baja"].\n'
        '- "category": una de ["BakuTech", "Bakugan", "Nintendo", "Otros"].\n'
        '- "condition": una de ["CIB", "Suelto", "Precintado", "Junk", "Desconocido"].\n'
        '- "detected_price_jpy": número entero en yenes si ves una etiqueta de precio clara, o null.\n'
        '- "estimated_market_jpy_min": precio mínimo orientativo en yenes en tiendas japonesas (Mercari JP, Suruga-ya, Mandarake, Yahoo Auctions) para ese estado, o null si no se puede estimar.\n'
        '- "estimated_market_jpy_max": precio máximo orientativo en yenes en esas tiendas para ese estado, o null.\n'
        '- "market_price_note": frase breve en español sobre el precio orientativo en Japón (ej. "En Mercari/Suruga-ya suelto suele verse entre 1.500 y 3.000 ¥").\n'
        '- "details": explicación breve en español (atributo/color, rasgo clave o texto leído).'
        f"{hint_line}"
    )
    return await _call_ai_json(prompt, images=img_list, temperature=0.2, use_search=True)


async def translate_google_es_ja(text: str, direction: str = "auto") -> dict[str, Any]:
    """Traduce Español <-> Japonés usando Google Translate (rápido, sin cuota de Gemini)."""
    raw = text.strip()
    dir_norm = (direction or "auto").strip().lower()
    has_jp = bool(re.search(r"[\u3040-\u30ff\u4e00-\u9fff]", raw))

    if dir_norm == "es-ja":
        sl, tl = "es", "ja"
    elif dir_norm == "ja-es":
        sl, tl = "ja", "es"
    else:
        sl, tl = ("ja", "es") if has_jp else ("es", "ja")

    params = [
        ("client", "gtx"),
        ("sl", sl),
        ("tl", tl),
        ("dt", "t"),
        ("dt", "rm"),
        ("q", raw),
    ]
    async with httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.get("https://translate.googleapis.com/translate_a/single", params=params)
        resp.raise_for_status()
        data = resp.json()

    segments = data[0] if isinstance(data, list) and data else []
    translated_parts: list[str] = []
    romaji_tgt = ""
    romaji_src = ""
    for seg in segments:
        if not isinstance(seg, list):
            continue
        if len(seg) >= 2 and seg[0] and seg[1]:
            translated_parts.append(str(seg[0]))
        if len(seg) >= 3 and seg[2] and not romaji_tgt:
            romaji_tgt = str(seg[2])
        if len(seg) >= 4 and seg[3] and not romaji_src:
            romaji_src = str(seg[3])

    translated = "".join(translated_parts).strip()
    if sl == "es":
        return {
            "direction": "ES -> JA",
            "japanese": translated,
            "romaji": romaji_tgt,
            "spanish": raw,
            "note": "Traducido con Google Translate (sin consumir cuota IA).",
            "engine": "google_translate",
            "google_url": f"https://translate.google.com/?sl=es&tl=ja&text={quote_plus(raw)}&op=translate",
        }
    return {
        "direction": "JA -> ES",
        "japanese": raw,
        "romaji": romaji_src,
        "spanish": translated,
        "note": "Traducido con Google Translate (sin consumir cuota IA).",
        "engine": "google_translate",
        "google_url": f"https://translate.google.com/?sl=ja&tl=es&text={quote_plus(raw)}&op=translate",
    }


async def translate_es_ja(
    text: str, direction: str = "auto", engine: str = "google"
) -> dict[str, Any]:
    """
    Traduce conversaciones en ambas direcciones (Español <-> Japonés/Romaji).
    engine:
      - 'google': Google Translate directo (rápido, sin cuota IA)
      - 'ai': solo Gemini/Ollama (japonés más educado para tienda)
      - 'auto': intenta IA si está configurada y hace fallback automático a Google Translate
    """
    eng = (engine or "auto").strip().lower()
    if eng == "google":
        return await translate_google_es_ja(text, direction=direction)

    dir_norm = (direction or "auto").strip().lower()
    if dir_norm == "es-ja":
        dir_rule = "Traduce SIEMPRE del español a japonés natural y educado (Teineigo / estilo tienda)."
    elif dir_norm == "ja-es":
        dir_rule = "Traduce SIEMPRE del japonés (kanji, kana o romaji) a español natural y claro."
    else:
        dir_rule = (
            "Detecta automáticamente el idioma del texto:\n"
            "- Si está en español, tradúcelo a japonés natural y educado (Teineigo / estilo tienda).\n"
            "- Si está en japonés (kanji, kana o romaji), tradúcelo a español natural y claro."
        )

    prompt = (
        "Eres un intérprete bidireccional experto en español y japonés para un turista español "
        "comprando en tiendas de coleccionismo y segunda mano en Japón.\n"
        f"{dir_rule}\n"
        "Devuelve ÚNICAMENTE un JSON válido con estas claves:\n"
        '- "direction": "ES -> JA" o "JA -> ES".\n'
        '- "japanese": frase en japonés (kanji/kana).\n'
        '- "romaji": lectura en romaji de la frase japonesa.\n'
        '- "spanish": frase en español.\n'
        '- "note": nota muy breve en español si ayuda (o cadena vacía).\n\n'
        f"Texto a traducir:\n{text.strip()}"
    )

    if eng == "ai":
        res = await _call_ai_json(prompt, temperature=0.2, use_search=False)
        res["engine"] = res.get("model_used") or "ai"
        sl = "ja" if str(res.get("direction", "")).upper().startswith("JA") else "es"
        tl = "es" if sl == "ja" else "ja"
        res["google_url"] = f"https://translate.google.com/?sl={sl}&tl={tl}&text={quote_plus(text.strip())}&op=translate"
        return res

    # Modo 'auto': intenta IA si hay proveedor; si falla (429/503/sin clave), usa Google Translate
    if GEMINI_API_KEY or OLLAMA_URL:
        try:
            res = await _call_ai_json(prompt, temperature=0.2, use_search=False)
            res["engine"] = res.get("model_used") or "ai"
            sl = "ja" if str(res.get("direction", "")).upper().startswith("JA") else "es"
            tl = "es" if sl == "ja" else "ja"
            res["google_url"] = f"https://translate.google.com/?sl={sl}&tl={tl}&text={quote_plus(text.strip())}&op=translate"
            return res
        except Exception as exc:
            logger.warning("Traductor IA falló (%s). Usando respaldo Google Translate.", exc)

    return await translate_google_es_ja(text, direction=direction)


async def notify_telegram(text: str) -> bool:
    """Envía una notificación al usuario permitido vía API HTTP de Telegram (usado por la Web)."""
    if not TELEGRAM_BOT_TOKEN or ALLOWED_USER_ID <= 0:
        return False
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            resp = await client.post(
                url,
                json={
                    "chat_id": ALLOWED_USER_ID,
                    "text": text,
                    "parse_mode": "Markdown",
                    "disable_web_page_preview": True,
                },
            )
            if resp.status_code == 400:
                resp = await client.post(
                    url,
                    json={
                        "chat_id": ALLOWED_USER_ID,
                        "text": text,
                        "disable_web_page_preview": True,
                    },
                )
            return resp.status_code == 200
    except Exception as exc:
        logger.warning("No se pudo enviar notificación Telegram desde web: %s", exc)
        return False
