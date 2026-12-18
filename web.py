#!/usr/bin/env python3
"""
Web Dashboard para BakuBoy-Sensei (FastAPI + Uvicorn).
Comparte SQLite (WAL) con bot.py y envía notificaciones al bot de Telegram.
"""

import re
import secrets
import sqlite3
import tempfile
from datetime import datetime
from io import BytesIO
from pathlib import Path
from typing import Optional

from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile, status
from fastapi.responses import FileResponse, HTMLResponse, Response
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field

from core import (
    DATA_DIR,
    DB_PATH,
    GEMINI_API_KEY,
    ITINERARY_PATH,
    JST,
    OLLAMA_URL,
    PRODUCTS_DIR,
    RECEIPTS_DIR,
    STORES_PATH,
    TAX_FREE_MIN_JPY,
    VALID_CONDITIONS,
    WEB_PASSWORD,
    build_balance_summary,
    build_daily_summary,
    build_tax_free_message,
    build_tax_free_summary,
    check_budget_warning,
    evaluate_price_data,
    fetch_wiki_thumbnails,
    format_jpy,
    fuzzy_find_friend_request,
    fuzzy_find_wishlist_item,
    get_ai_status,
    get_budget_summary,
    get_db_connection,
    get_friends_summary,
    get_jpy_to_eur_rate,
    get_store_notes,
    get_store_status_for_date,
    get_visited_stores,
    identify_product_from_image,
    init_db,
    load_json_file,
    market_search_urls,
    notify_telegram,
    parse_yen_amount,
    reference_wiki_urls,
    set_budget_eur,
    set_store_note,
    set_store_visited,
    translate_es_ja,
)

BASE_WEB_DIR = Path(__file__).resolve().parent
app = FastAPI(title="BakuBoy-Sensei Dashboard")
app.mount("/static", StaticFiles(directory=str(BASE_WEB_DIR / "static")), name="static")
security = HTTPBasic(auto_error=False)
templates = Jinja2Templates(directory=str(BASE_WEB_DIR / "templates"))


def verify_auth(credentials: Optional[HTTPBasicCredentials] = Depends(security)) -> None:
    """Protege la web con contraseña si WEB_PASSWORD está definido en .env."""
    if not WEB_PASSWORD:
        return
    if credentials is None or not secrets.compare_digest(credentials.password, WEB_PASSWORD):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Autenticación requerida",
            headers={"WWW-Authenticate": "Basic"},
        )


@app.on_event("startup")
def on_startup() -> None:
    init_db()


# ---------------------------------------------------------------------------
# Modelos Pydantic
# ---------------------------------------------------------------------------
class WishlistCreate(BaseModel):
    category: str = Field(..., min_length=1, max_length=40)
    name: str = Field(..., min_length=1, max_length=120)
    condition: str = Field(default="Cualquiera")
    max_price_jpy: int = Field(..., gt=0)
    notify_bot: bool = True


class PurchasePayload(BaseModel):
    paid_price_jpy: int = Field(..., gt=0)
    notify_bot: bool = True


class EvaluatePayload(BaseModel):
    name: str = Field(..., min_length=1)
    price_jpy: int = Field(..., gt=0)


class BudgetUpdate(BaseModel):
    budget_eur: float = Field(..., gt=0)
    notify_bot: bool = True


class StoreVisitPayload(BaseModel):
    name: str = Field(..., min_length=1)
    visited: bool
    notify_bot: bool = True


class WishlistUpdate(BaseModel):
    category: str = Field(..., min_length=1, max_length=40)
    condition: str = Field(default="Cualquiera")
    name: str = Field(..., min_length=1, max_length=120)
    max_price_jpy: int = Field(..., gt=0)


class StoreNotePayload(BaseModel):
    name: str = Field(..., min_length=1)
    note: str = Field(default="", max_length=300)


class BatchWishlistItem(BaseModel):
    id: int = Field(..., gt=0)
    paid_price_jpy: int = Field(..., gt=0)


class BatchExtraItem(BaseModel):
    category: str = Field(..., min_length=1, max_length=40)
    condition: str = Field(default="Cualquiera")
    name: str = Field(..., min_length=1, max_length=120)
    paid_price_jpy: int = Field(..., gt=0)


class BatchPurchasePayload(BaseModel):
    store_name: str = Field(default="")
    mark_store_visited: bool = True
    tax_free: Optional[bool] = None
    wishlist_items: list[BatchWishlistItem] = Field(default_factory=list)
    friend_items: list[BatchWishlistItem] = Field(default_factory=list)
    extra_items: list[BatchExtraItem] = Field(default_factory=list)
    notify_bot: bool = True


class TaxFreeTogglePayload(BaseModel):
    tax_free: bool


class FriendRequestCreate(BaseModel):
    friend_name: str = Field(..., min_length=1, max_length=60)
    item_name: str = Field(..., min_length=1, max_length=140)
    category: str = Field(default="Otros", max_length=40)
    max_price_jpy: Optional[int] = Field(default=None, gt=0)
    notify_bot: bool = True


class FriendPurchasePayload(BaseModel):
    paid_price_jpy: int = Field(..., gt=0)
    notify_bot: bool = True


class TranslatePayload(BaseModel):
    text: str = Field(..., min_length=1, max_length=600)
    direction: str = Field(default="auto")
    engine: str = Field(default="google")  # google | auto | ai


# ---------------------------------------------------------------------------
# Rutas HTML y API REST
# ---------------------------------------------------------------------------
@app.get("/", response_class=HTMLResponse, dependencies=[Depends(verify_auth)])
async def index(request: Request) -> HTMLResponse:
    return templates.TemplateResponse(request, "index.html")


@app.get("/api/dashboard", dependencies=[Depends(verify_auth)])
async def api_dashboard():
    rate, is_fallback, fx_source = await get_jpy_to_eur_rate()
    budget = get_budget_summary()
    with get_db_connection() as conn:
        pending = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM wishlist WHERE purchased = 0 ORDER BY category, id"
            ).fetchall()
        ]
        purchased = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM wishlist WHERE purchased = 1 ORDER BY purchased_at DESC"
            ).fetchall()
        ]
        receipts = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM receipts ORDER BY id DESC"
            ).fetchall()
        ]
        friend_requests = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM friend_requests ORDER BY settled ASC, purchased ASC, friend_name ASC, id DESC"
            ).fetchall()
        ]

    now_jst = datetime.now(JST)
    today_jst = now_jst.date()
    visited = get_visited_stores()
    store_notes = get_store_notes()
    stores = load_json_file(STORES_PATH)
    for s in stores:
        is_open, status_label = get_store_status_for_date(s, today_jst, now_jst=now_jst)
        s["is_open_today"] = is_open
        s["status_today"] = status_label
        s["visited"] = s["name"] in visited
        s["user_note"] = store_notes.get(s["name"], "")
    itinerary = load_json_file(ITINERARY_PATH)

    return {
        "fx": {"rate": rate, "is_fallback": is_fallback, "source": fx_source},
        "budget": budget,
        "pending": pending,
        "purchased": purchased,
        "receipts": receipts,
        "stores": stores,
        "itinerary": itinerary,
        "today_jst": today_jst.isoformat(),
        "tax_free_min_jpy": TAX_FREE_MIN_JPY,
        "tax_free_summary": build_tax_free_summary(rate),
        "friend_requests": friend_requests,
        "friends_summary": get_friends_summary(),
        "ai_status": get_ai_status(),
    }


@app.post("/api/friends", dependencies=[Depends(verify_auth)])
async def api_add_friend_request(payload: FriendRequestCreate):
    now_iso = datetime.now(JST).isoformat()
    with get_db_connection() as conn:
        cur = conn.execute(
            """
            INSERT INTO friend_requests (friend_name, category, item_name, max_price_jpy, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                payload.friend_name.strip(),
                payload.category.strip(),
                payload.item_name.strip(),
                payload.max_price_jpy,
                now_iso,
            ),
        )
        conn.commit()
        fid = cur.lastrowid

    if payload.notify_bot:
        max_txt = f" (Máx: {format_jpy(payload.max_price_jpy)})" if payload.max_price_jpy else ""
        await notify_telegram(
            f"*[Web] Nuevo encargo* `#{fid}` de *{payload.friend_name.strip()}*: "
            f"{payload.item_name.strip()}{max_txt}"
        )
    return {"ok": True, "id": fid}


@app.post("/api/friends/{item_id}/buy", dependencies=[Depends(verify_auth)])
async def api_buy_friend_request(item_id: int, payload: FriendPurchasePayload):
    rate, _, _ = await get_jpy_to_eur_rate()
    paid_eur = round(payload.paid_price_jpy * rate, 2)
    now_iso = datetime.now(JST).isoformat()

    with get_db_connection() as conn:
        item = conn.execute(
            "SELECT * FROM friend_requests WHERE id = ? AND purchased = 0", (item_id,)
        ).fetchone()
        if item is None:
            raise HTTPException(status_code=404, detail="Encargo no encontrado o ya comprado")
        conn.execute(
            """
            UPDATE friend_requests
            SET purchased = 1, paid_price_jpy = ?, paid_price_eur = ?, purchased_at = ?
            WHERE id = ?
            """,
            (payload.paid_price_jpy, paid_eur, now_iso, item_id),
        )
        conn.commit()

    if payload.notify_bot:
        await notify_telegram(
            f"*[Web] Encargo comprado* para *{item['friend_name']}*: "
            f"{item['item_name']} por *{format_jpy(payload.paid_price_jpy)}* ({paid_eur:.2f} €)."
        )
    return {"ok": True}


@app.post("/api/friends/{item_id}/settle", dependencies=[Depends(verify_auth)])
async def api_settle_friend_item(item_id: int):
    now_iso = datetime.now(JST).isoformat()
    with get_db_connection() as conn:
        cur = conn.execute(
            "UPDATE friend_requests SET settled = 1, settled_at = ? WHERE id = ? AND purchased = 1",
            (now_iso, item_id),
        )
        conn.commit()
    if cur.rowcount == 0:
        raise HTTPException(status_code=404, detail="Encargo no encontrado o no comprado")
    return {"ok": True}


@app.post("/api/friends/settle-friend/{friend_name}", dependencies=[Depends(verify_auth)])
async def api_settle_all_for_friend(friend_name: str):
    now_iso = datetime.now(JST).isoformat()
    with get_db_connection() as conn:
        cur = conn.execute(
            "UPDATE friend_requests SET settled = 1, settled_at = ? WHERE LOWER(friend_name) = LOWER(?) AND purchased = 1 AND settled = 0",
            (now_iso, friend_name),
        )
        conn.commit()
    return {"ok": True, "settled_count": cur.rowcount}


@app.delete("/api/friends/{item_id}", dependencies=[Depends(verify_auth)])
async def api_delete_friend_request(item_id: int):
    with get_db_connection() as conn:
        cur = conn.execute("DELETE FROM friend_requests WHERE id = ?", (item_id,))
        conn.commit()
    if cur.rowcount == 0:
        raise HTTPException(status_code=404, detail="Encargo no encontrado")
    return {"ok": True}


@app.post("/api/friends/{item_id}/unbuy", dependencies=[Depends(verify_auth)])
async def api_unbuy_friend_request(item_id: int):
    with get_db_connection() as conn:
        cur = conn.execute(
            """
            UPDATE friend_requests
            SET purchased = 0,
                paid_price_jpy = NULL,
                paid_price_eur = NULL,
                purchased_at = NULL,
                settled = 0,
                settled_at = NULL,
                store_name = NULL,
                tax_free = 0,
                receipt_id = NULL
            WHERE id = ? AND purchased = 1
            """,
            (item_id,),
        )
        conn.commit()
    if cur.rowcount == 0:
        raise HTTPException(status_code=404, detail="Encargo comprado no encontrado")
    return {"ok": True}


@app.post("/api/friends/{item_id}/taxfree", dependencies=[Depends(verify_auth)])
async def api_toggle_friend_taxfree(item_id: int, payload: TaxFreeTogglePayload):
    with get_db_connection() as conn:
        cur = conn.execute(
            "UPDATE friend_requests SET tax_free = ? WHERE id = ? AND purchased = 1",
            (1 if payload.tax_free else 0, item_id),
        )
        conn.commit()
    if cur.rowcount == 0:
        raise HTTPException(status_code=404, detail="Encargo comprado no encontrado")
    return {"ok": True, "tax_free": payload.tax_free}


@app.post("/api/wishlist", dependencies=[Depends(verify_auth)])
async def api_add_wishlist(payload: WishlistCreate):
    cond = VALID_CONDITIONS.get(payload.condition.lower(), "Cualquiera")
    now_iso = datetime.now(JST).isoformat()
    with get_db_connection() as conn:
        cur = conn.execute(
            """
            INSERT INTO wishlist (category, name, condition, max_price_jpy, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (payload.category.strip(), payload.name.strip(), cond, payload.max_price_jpy, now_iso),
        )
        conn.commit()
        item_id = cur.lastrowid

    if payload.notify_bot:
        await notify_telegram(
            f"*[Web] Añadido:* `#{item_id}` [{payload.category.strip()} | {cond}] "
            f"*{payload.name.strip()}* — Máx: {format_jpy(payload.max_price_jpy)}"
        )

    return {"ok": True, "id": item_id}


@app.post("/api/wishlist/{item_id}/buy", dependencies=[Depends(verify_auth)])
async def api_buy_wishlist(item_id: int, payload: PurchasePayload):
    rate, _, _ = await get_jpy_to_eur_rate()
    paid_eur = round(payload.paid_price_jpy * rate, 2)
    now_iso = datetime.now(JST).isoformat()

    with get_db_connection() as conn:
        item = conn.execute(
            "SELECT * FROM wishlist WHERE id = ? AND purchased = 0", (item_id,)
        ).fetchone()
        if item is None:
            raise HTTPException(status_code=404, detail="Artículo no encontrado o ya comprado")

        is_tf = 1 if payload.paid_price_jpy >= TAX_FREE_MIN_JPY else 0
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
            (payload.paid_price_jpy, paid_eur, now_iso, is_tf, item_id),
        )
        conn.commit()

    if payload.notify_bot:
        budget = get_budget_summary()
        warning = check_budget_warning(budget)
        msg = (
            f"*[Web] Compra registrada:* `#{item_id}` *{item['name']}* por "
            f"*{format_jpy(payload.paid_price_jpy)}* ({paid_eur:.2f} €).\n"
            f"Restante: *{budget['remaining_eur']:.2f} €*"
        )
        if warning:
            msg += f"\n*{warning}*"
        await notify_telegram(msg)

    return {"ok": True}


@app.delete("/api/wishlist/{item_id}", dependencies=[Depends(verify_auth)])
async def api_delete_wishlist(item_id: int):
    with get_db_connection() as conn:
        cur = conn.execute("DELETE FROM wishlist WHERE id = ?", (item_id,))
        conn.commit()
    if cur.rowcount == 0:
        raise HTTPException(status_code=404, detail="Artículo no encontrado")
    return {"ok": True}


@app.post("/api/evaluate", dependencies=[Depends(verify_auth)])
async def api_evaluate(payload: EvaluatePayload):
    return await evaluate_price_data(payload.name, payload.price_jpy)


@app.post("/api/identify-photo", dependencies=[Depends(verify_auth)])
async def api_identify_photo(
    files: list[UploadFile] = File(...),
    hint: str = Form(""),
):
    if not GEMINI_API_KEY and not OLLAMA_URL:
        raise HTTPException(
            status_code=400,
            detail="Configura GEMINI_API_KEY o OLLAMA_URL en .env para activar el reconocimiento por foto.",
        )

    img_list: list[tuple[bytes, str]] = []
    for f in files[:4]:
        data = await f.read()
        if data:
            img_list.append((data, f.content_type or "image/jpeg"))

    if not img_list:
        raise HTTPException(status_code=400, detail="No se recibió ninguna imagen válida.")

    try:
        result = await identify_product_from_image(images=img_list, user_hint=hint.strip())
    except Exception as exc:
        err_msg = str(exc) or type(exc).__name__
        raise HTTPException(status_code=502, detail=f"Error analizando imagen con IA: {err_msg}")

    prod_name = str(result.get("name") or "Artículo desconocido").strip()
    prod_cat = str(result.get("category") or "Otros").strip()
    prod_cond = str(result.get("condition") or "Desconocido").strip()
    prod_details = str(result.get("details") or "").strip()
    prod_confidence = str(result.get("confidence") or "media").strip().lower()
    prod_model = str(result.get("model_used") or "").strip()
    raw_alts = result.get("alternatives") or []
    alternatives = [str(a).strip() for a in raw_alts if str(a).strip() and str(a).strip().lower() != prod_name.lower()][:3]

    hint_price = parse_yen_amount(hint) if hint.strip() else None
    detected_price = result.get("detected_price_jpy")
    try:
        detected_price = int(detected_price) if detected_price else None
    except (TypeError, ValueError):
        detected_price = None
    price_jpy = hint_price or detected_price

    evaluation = None
    wishlist_match = None
    if price_jpy and price_jpy > 0:
        evaluation = await evaluate_price_data(prod_name, price_jpy)
        wishlist_match = evaluation.get("item")
    else:
        wl_row = fuzzy_find_wishlist_item(prod_name, include_purchased=True)
        wishlist_match = dict(wl_row) if wl_row is not None else None

    friend_match = fuzzy_find_friend_request(prod_name, include_purchased=False)

    rate, _, _ = await get_jpy_to_eur_rate()
    est_min = result.get("estimated_market_jpy_min")
    est_max = result.get("estimated_market_jpy_max")
    try:
        est_min = int(est_min) if est_min else None
    except (TypeError, ValueError):
        est_min = None
    try:
        est_max = int(est_max) if est_max else None
    except (TypeError, ValueError):
        est_max = None
    est_note = str(result.get("market_price_note") or "").strip()

    estimated_market = None
    if est_min or est_max or est_note:
        estimated_market = {
            "min_jpy": est_min,
            "max_jpy": est_max,
            "min_eur": round(est_min * rate, 2) if est_min else None,
            "max_eur": round(est_max * rate, 2) if est_max else None,
            "note": est_note,
        }

    wiki_previews = await fetch_wiki_thumbnails([prod_name] + alternatives, prod_cat)

    return {
        "name": prod_name,
        "alternatives": alternatives,
        "confidence": prod_confidence,
        "model_used": prod_model,
        "category": prod_cat,
        "condition": prod_cond,
        "details": prod_details,
        "price_jpy": price_jpy,
        "estimated_market": estimated_market,
        "sources": result.get("sources") or [],
        "evaluation": evaluation,
        "wishlist_match": wishlist_match,
        "friend_match": friend_match,
        "market_urls": market_search_urls(prod_name),
        "reference_urls": reference_wiki_urls(prod_name, prod_cat),
        "wiki_previews": wiki_previews,
    }


@app.post("/api/translate", dependencies=[Depends(verify_auth)])
async def api_translate(payload: TranslatePayload):
    if payload.engine == "ai" and not GEMINI_API_KEY and not OLLAMA_URL:
        raise HTTPException(
            status_code=400,
            detail="Configura GEMINI_API_KEY o OLLAMA_URL en .env, o usa el motor Google Translate.",
        )
    try:
        return await translate_es_ja(payload.text, direction=payload.direction, engine=payload.engine)
    except Exception as exc:
        err_msg = str(exc) or type(exc).__name__
        raise HTTPException(status_code=502, detail=f"Error en traductor: {err_msg}")


@app.get("/api/ai-progress", dependencies=[Depends(verify_auth)])
async def api_ai_progress():
    """Lee las últimas líneas del log real de Ollama para reportar el progreso exacto."""
    log_path = DATA_DIR / "ollama_logs" / "ollama.log"
    if not log_path.exists():
        return {"active": False, "pct": None, "stage": None, "source": "none"}

    try:
        mtime = log_path.stat().st_mtime
        age = datetime.now().timestamp() - mtime
        if age > 240:
            return {"active": False, "pct": None, "stage": None, "source": "stale"}

        size = log_path.stat().st_size
        with log_path.open("rb") as f:
            if size > 12000:
                f.seek(size - 12000)
            tail = f.read().decode("utf-8", errors="ignore")
    except Exception:
        return {"active": False, "pct": None, "stage": None, "source": "error"}

    # Cortar desde el último inicio de petición / tarea para no leer tareas viejas
    lines = tail.splitlines()[-60:]
    pct = 15
    stage = "Ollama procesando..."
    active = False

    for line in lines:
        if 'POST     "/api/chat"' in line or "srv          stop: cancel task" in line:
            active = False
            pct = 100
            stage = "Finalizando respuesta..."
            continue

        if "loading model tensors" in line or "loading model via llama-server" in line:
            active = True
            pct = 20
            stage = "Ollama: cargando modelo en RAM..."
        elif "warming up the model" in line or "get_dummy_batch: warmup" in line:
            active = True
            pct = 32
            stage = "Ollama: calentando motor de visión..."
        elif "llama-server started in" in line:
            active = True
            pct = 40
            stage = "Ollama: modelo cargado, iniciando imagen..."
        elif "encoding mtmd batch" in line:
            active = True
            pct = max(pct, 45)
            stage = "Ollama: codificando imagen..."

        m_dec = re.search(r"decoding image batch\s+(\d+)/(\d+)", line)
        if m_dec:
            active = True
            cur, tot = int(m_dec.group(1)), max(int(m_dec.group(2)), 1)
            pct = 45 + int(((cur - 0.5) / tot) * 42)
            stage = f"Ollama: decodificando imagen (bloque {cur}/{tot})..."

        m_done = re.search(r"image decoded \(batch\s+(\d+)/(\d+)\)", line)
        if m_done:
            active = True
            cur, tot = int(m_done.group(1)), max(int(m_done.group(2)), 1)
            pct = 45 + int((cur / tot) * 42)
            stage = f"Ollama: bloque {cur}/{tot} decodificado..."

        m_prog = re.search(r"prompt processing.*progress\s*=\s*([0-9.]+)", line)
        if m_prog:
            active = True
            p_val = min(1.0, max(0.0, float(m_prog.group(1))))
            pct = max(pct, 45 + int(p_val * 45))
            stage = f"Ollama: procesando prompt ({int(p_val * 100)}%)..."

    return {"active": active, "pct": pct if active else None, "stage": stage if active else None, "source": "ollama_log"}


@app.post("/api/budget", dependencies=[Depends(verify_auth)])
async def api_update_budget(payload: BudgetUpdate):
    set_budget_eur(payload.budget_eur)
    b = get_budget_summary()
    if payload.notify_bot:
        await notify_telegram(
            f"*[Web] Presupuesto actualizado:* *{b['budget_eur']:.2f} €*\n"
            f"Restante: *{b['remaining_eur']:.2f} €*"
        )
    return {"ok": True, "budget": b}


@app.post("/api/notify-today", dependencies=[Depends(verify_auth)])
async def api_notify_today():
    summary = build_daily_summary(datetime.now(JST).date())
    sent = await notify_telegram(summary)
    return {"ok": sent}


@app.post("/api/notify-balance", dependencies=[Depends(verify_auth)])
async def api_notify_balance():
    summary = build_balance_summary(datetime.now(JST).date())
    sent = await notify_telegram(summary)
    return {"ok": sent}


@app.post("/api/notify-taxfree", dependencies=[Depends(verify_auth)])
async def api_notify_taxfree():
    rate, _, _ = await get_jpy_to_eur_rate()
    msg = build_tax_free_message(rate)
    sent = await notify_telegram(msg)
    return {"ok": sent}


@app.post("/api/stores/visit", dependencies=[Depends(verify_auth)])
async def api_store_visit(payload: StoreVisitPayload):
    stores = load_json_file(STORES_PATH)
    if not any(s.get("name") == payload.name for s in stores):
        raise HTTPException(status_code=404, detail="Tienda no encontrada")

    set_store_visited(payload.name, payload.visited)
    if payload.notify_bot:
        state_txt = "visitada" if payload.visited else "pendiente"
        await notify_telegram(f"*[Web] Tienda marcada como {state_txt}:* *{payload.name}*")
    return {"ok": True, "name": payload.name, "visited": payload.visited}


@app.post("/api/stores/note", dependencies=[Depends(verify_auth)])
async def api_store_note(payload: StoreNotePayload):
    stores = load_json_file(STORES_PATH)
    if not any(s.get("name") == payload.name for s in stores):
        raise HTTPException(status_code=404, detail="Tienda no encontrada")
    saved = set_store_note(payload.name, payload.note)
    return {"ok": True, "name": payload.name, "note": saved}


@app.put("/api/wishlist/{item_id}", dependencies=[Depends(verify_auth)])
async def api_update_wishlist(item_id: int, payload: WishlistUpdate):
    cond = VALID_CONDITIONS.get(payload.condition.lower(), "Cualquiera")
    with get_db_connection() as conn:
        cur = conn.execute(
            """
            UPDATE wishlist
            SET category = ?, condition = ?, name = ?, max_price_jpy = ?
            WHERE id = ? AND purchased = 0
            """,
            (payload.category.strip(), cond, payload.name.strip(), payload.max_price_jpy, item_id),
        )
        conn.commit()
    if cur.rowcount == 0:
        raise HTTPException(status_code=404, detail="Artículo pendiente no encontrado")
    return {"ok": True}


@app.post("/api/wishlist/{item_id}/unbuy", dependencies=[Depends(verify_auth)])
async def api_unbuy_wishlist(item_id: int):
    with get_db_connection() as conn:
        item = conn.execute(
            "SELECT * FROM wishlist WHERE id = ? AND purchased = 1", (item_id,)
        ).fetchone()
        if item is None:
            raise HTTPException(status_code=404, detail="Compra no encontrada")
        conn.execute(
            """
            UPDATE wishlist
            SET purchased = 0,
                paid_price_jpy = NULL,
                paid_price_eur = NULL,
                purchased_at = NULL,
                store_name = NULL,
                tax_free = 0,
                receipt_id = NULL
            WHERE id = ?
            """,
            (item_id,),
        )
        conn.commit()
    await notify_telegram(f"*[Web] Compra devuelta a wishlist:* `#{item_id}` *{item['name']}*")
    return {"ok": True}


@app.post("/api/wishlist/{item_id}/taxfree", dependencies=[Depends(verify_auth)])
async def api_toggle_item_taxfree(item_id: int, payload: TaxFreeTogglePayload):
    with get_db_connection() as conn:
        cur = conn.execute(
            "UPDATE wishlist SET tax_free = ? WHERE id = ? AND purchased = 1",
            (1 if payload.tax_free else 0, item_id),
        )
        conn.commit()
    if cur.rowcount == 0:
        raise HTTPException(status_code=404, detail="Compra no encontrada")
    return {"ok": True, "tax_free": payload.tax_free}


@app.post("/api/purchases/clear", dependencies=[Depends(verify_auth)])
async def api_clear_purchases():
    with get_db_connection() as conn:
        cur = conn.execute("DELETE FROM wishlist WHERE purchased = 1")
        conn.execute("DELETE FROM receipts")
        conn.commit()
        deleted = cur.rowcount
    if deleted > 0:
        await notify_telegram(f"*[Web] Historial de compras vaciado* ({deleted} registros eliminados).")
    return {"ok": True, "deleted": deleted}


@app.post("/api/purchases/batch", dependencies=[Depends(verify_auth)])
async def api_batch_purchase(payload: BatchPurchasePayload):
    if not payload.wishlist_items and not payload.friend_items and not payload.extra_items:
        raise HTTPException(status_code=400, detail="Selecciona o añade al menos un artículo.")

    store_name = payload.store_name.strip() or None
    rate, _, _ = await get_jpy_to_eur_rate()
    now_iso = datetime.now(JST).isoformat()
    recorded: list[tuple[int, str, str, int, float]] = []
    batch_total_jpy = (
        sum(wi.paid_price_jpy for wi in payload.wishlist_items)
        + sum(fi.paid_price_jpy for fi in payload.friend_items)
        + sum(ex.paid_price_jpy for ex in payload.extra_items)
    )
    is_tf = 1 if (payload.tax_free if payload.tax_free is not None else batch_total_jpy >= TAX_FREE_MIN_JPY) else 0

    with get_db_connection() as conn:
        cur_rec = conn.execute(
            """
            INSERT INTO receipts (store_name, total_jpy, total_eur, tax_free, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (store_name, batch_total_jpy, round(batch_total_jpy * rate, 2), is_tf, now_iso),
        )
        receipt_id = cur_rec.lastrowid

        for wi in payload.wishlist_items:
            row = conn.execute(
                "SELECT id, category, name FROM wishlist WHERE id = ? AND purchased = 0",
                (wi.id,),
            ).fetchone()
            if row is None:
                continue
            paid_eur = round(wi.paid_price_jpy * rate, 2)
            conn.execute(
                """
                UPDATE wishlist
                SET purchased = 1,
                    paid_price_jpy = ?,
                    paid_price_eur = ?,
                    purchased_at = ?,
                    store_name = ?,
                    tax_free = ?,
                    receipt_id = ?
                WHERE id = ?
                """,
                (wi.paid_price_jpy, paid_eur, now_iso, store_name, is_tf, receipt_id, wi.id),
            )
            recorded.append((wi.id, row["category"], row["name"], wi.paid_price_jpy, paid_eur))

        for fi in payload.friend_items:
            frow = conn.execute(
                "SELECT id, friend_name, category, item_name FROM friend_requests WHERE id = ? AND purchased = 0",
                (fi.id,),
            ).fetchone()
            if frow is None:
                continue
            paid_eur = round(fi.paid_price_jpy * rate, 2)
            conn.execute(
                """
                UPDATE friend_requests
                SET purchased = 1,
                    paid_price_jpy = ?,
                    paid_price_eur = ?,
                    purchased_at = ?,
                    store_name = ?,
                    tax_free = ?,
                    receipt_id = ?
                WHERE id = ?
                """,
                (fi.paid_price_jpy, paid_eur, now_iso, store_name, is_tf, receipt_id, fi.id),
            )
            recorded.append(
                (fi.id, f"Amigo: {frow['friend_name']}", frow["item_name"], fi.paid_price_jpy, paid_eur)
            )

        extra_ids: list[int] = []
        for ex in payload.extra_items:
            cond = VALID_CONDITIONS.get(ex.condition.lower(), "Cualquiera")
            paid_eur = round(ex.paid_price_jpy * rate, 2)
            cur = conn.execute(
                """
                INSERT INTO wishlist (
                    category, name, condition, max_price_jpy,
                    purchased, paid_price_jpy, paid_price_eur,
                    created_at, purchased_at, store_name, tax_free, receipt_id
                )
                VALUES (?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ex.category.strip(),
                    ex.name.strip(),
                    cond,
                    ex.paid_price_jpy,
                    ex.paid_price_jpy,
                    paid_eur,
                    now_iso,
                    now_iso,
                    store_name,
                    is_tf,
                    receipt_id,
                ),
            )
            extra_ids.append(cur.lastrowid)
            recorded.append((cur.lastrowid, ex.category.strip(), ex.name.strip(), ex.paid_price_jpy, paid_eur))

        if not recorded:
            conn.execute("DELETE FROM receipts WHERE id = ?", (receipt_id,))
        else:
            real_jpy = sum(r[3] for r in recorded)
            real_eur = round(sum(r[4] for r in recorded), 2)
            conn.execute(
                "UPDATE receipts SET total_jpy = ?, total_eur = ? WHERE id = ?",
                (real_jpy, real_eur, receipt_id),
            )

        conn.commit()

    if not recorded:
        raise HTTPException(status_code=400, detail="No se pudo registrar ningún artículo.")

    if store_name and payload.mark_store_visited:
        stores = load_json_file(STORES_PATH)
        if any(s.get("name") == store_name for s in stores):
            set_store_visited(store_name, True)

    if payload.notify_bot:
        total_jpy = sum(r[3] for r in recorded)
        total_eur = round(sum(r[4] for r in recorded), 2)
        budget = get_budget_summary()
        warning = check_budget_warning(budget)
        header = f"*[Web] Lote de {len(recorded)} compras registrado*"
        if store_name:
            header += f" en *{store_name}*"
        lines = [header + ":"]
        for rid, cat, name, jpy, eur in recorded:
            lines.append(f"• `#{rid}` [{cat}] *{name}* — {format_jpy(jpy)} ({eur:.2f} €)")
        lines.append(f"\n*Total lote:* {format_jpy(total_jpy)} (*{total_eur:.2f} €*)")
        if total_jpy >= TAX_FREE_MIN_JPY:
            net_jpy = int(round(total_jpy / 1.10))
            refund_jpy = total_jpy - net_jpy
            refund_eur = round(refund_jpy * rate, 2)
            lines.append(
                f"*Tax-Free (>= 5.500 ¥):* Elegible -> reembolso aeropuerto ~*{format_jpy(refund_jpy)}* (~*{refund_eur:.2f} €*)"
            )
        lines.append(f"*Restante:* *{budget['remaining_eur']:.2f} €*")
        if warning:
            lines.append(f"*{warning}*")
        await notify_telegram("\n".join(lines))

    return {"ok": True, "count": len(recorded), "receipt_id": receipt_id, "extra_ids": extra_ids}


def _save_product_photo_bytes(prefix: str, item_id: int, raw: bytes) -> str:
    if not raw or len(raw) < 16:
        raise HTTPException(status_code=400, detail="Imagen vacía o inválida.")
    PRODUCTS_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(JST).strftime("%Y%m%d_%H%M%S")
    filename = f"{prefix}_{item_id}_{stamp}.jpg"
    (PRODUCTS_DIR / filename).write_bytes(raw)
    return filename


@app.post("/api/wishlist/{item_id}/photo", dependencies=[Depends(verify_auth)])
async def api_upload_wishlist_photo(item_id: int, request: Request):
    raw = await request.body()
    filename = _save_product_photo_bytes("item", item_id, raw)
    with get_db_connection() as conn:
        row = conn.execute("SELECT photo_filename FROM wishlist WHERE id = ?", (item_id,)).fetchone()
        if row is None:
            (PRODUCTS_DIR / filename).unlink(missing_ok=True)
            raise HTTPException(status_code=404, detail="Artículo no encontrado")
        old_fn = row["photo_filename"]
        conn.execute("UPDATE wishlist SET photo_filename = ? WHERE id = ?", (filename, item_id))
        conn.commit()
    if old_fn and old_fn != filename:
        (PRODUCTS_DIR / old_fn).unlink(missing_ok=True)
    return {"ok": True, "filename": filename}


@app.delete("/api/wishlist/{item_id}/photo", dependencies=[Depends(verify_auth)])
async def api_delete_wishlist_photo(item_id: int):
    with get_db_connection() as conn:
        row = conn.execute("SELECT photo_filename FROM wishlist WHERE id = ?", (item_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Artículo no encontrado")
        old_fn = row["photo_filename"]
        conn.execute("UPDATE wishlist SET photo_filename = NULL WHERE id = ?", (item_id,))
        conn.commit()
    if old_fn:
        (PRODUCTS_DIR / old_fn).unlink(missing_ok=True)
    return {"ok": True}


@app.post("/api/friends/{item_id}/photo", dependencies=[Depends(verify_auth)])
async def api_upload_friend_photo(item_id: int, request: Request):
    raw = await request.body()
    filename = _save_product_photo_bytes("friend", item_id, raw)
    with get_db_connection() as conn:
        row = conn.execute("SELECT photo_filename FROM friend_requests WHERE id = ?", (item_id,)).fetchone()
        if row is None:
            (PRODUCTS_DIR / filename).unlink(missing_ok=True)
            raise HTTPException(status_code=404, detail="Encargo no encontrado")
        old_fn = row["photo_filename"]
        conn.execute("UPDATE friend_requests SET photo_filename = ? WHERE id = ?", (filename, item_id))
        conn.commit()
    if old_fn and old_fn != filename:
        (PRODUCTS_DIR / old_fn).unlink(missing_ok=True)
    return {"ok": True, "filename": filename}


@app.delete("/api/friends/{item_id}/photo", dependencies=[Depends(verify_auth)])
async def api_delete_friend_photo(item_id: int):
    with get_db_connection() as conn:
        row = conn.execute("SELECT photo_filename FROM friend_requests WHERE id = ?", (item_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Encargo no encontrado")
        old_fn = row["photo_filename"]
        conn.execute("UPDATE friend_requests SET photo_filename = NULL WHERE id = ?", (item_id,))
        conn.commit()
    if old_fn:
        (PRODUCTS_DIR / old_fn).unlink(missing_ok=True)
    return {"ok": True}


@app.get("/api/products/image/{filename}", dependencies=[Depends(verify_auth)])
async def api_get_product_image(filename: str):
    if "/" in filename or "\\" in filename or ".." in filename:
        raise HTTPException(status_code=400, detail="Nombre de archivo inválido")
    target = PRODUCTS_DIR / filename
    if not target.exists():
        raise HTTPException(status_code=404, detail="Foto no encontrada")
    return FileResponse(str(target), media_type="image/jpeg")


def _detect_image_ext(data: bytes) -> Optional[str]:
    """Detecta el formato de imagen por cabecera mágica."""
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return ".webp"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return ".gif"
    if len(data) >= 12 and data[4:8] == b"ftyp":
        return ".heic"
    return None


@app.post("/api/receipts/{receipt_id}/photo", dependencies=[Depends(verify_auth)])
async def api_upload_receipt_photo(receipt_id: int, request: Request):
    data = await request.body()
    if not data or len(data) > 15 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="Imagen vacía o mayor de 15 MB.")
    ext = _detect_image_ext(data)
    if not ext:
        raise HTTPException(status_code=400, detail="Formato de imagen no soportado (usa JPG, PNG o WEBP).")

    with get_db_connection() as conn:
        rec = conn.execute("SELECT id, image_filename FROM receipts WHERE id = ?", (receipt_id,)).fetchone()
        if rec is None:
            raise HTTPException(status_code=404, detail="Ticket no encontrado.")

        old_file = rec["image_filename"]
        RECEIPTS_DIR.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(JST).strftime("%Y%m%d_%H%M%S")
        filename = f"ticket_{receipt_id}_{stamp}{ext}"
        (RECEIPTS_DIR / filename).write_bytes(data)
        conn.execute("UPDATE receipts SET image_filename = ? WHERE id = ?", (filename, receipt_id))
        conn.commit()
        if old_file and Path(old_file).name == old_file:
            (RECEIPTS_DIR / old_file).unlink(missing_ok=True)

    return {"ok": True, "receipt_id": receipt_id, "image_filename": filename}


@app.delete("/api/receipts/{receipt_id}/photo", dependencies=[Depends(verify_auth)])
async def api_delete_receipt_photo(receipt_id: int):
    with get_db_connection() as conn:
        rec = conn.execute("SELECT id, image_filename FROM receipts WHERE id = ?", (receipt_id,)).fetchone()
        if rec is None:
            raise HTTPException(status_code=404, detail="Ticket no encontrado.")
        old_file = rec["image_filename"]
        conn.execute("UPDATE receipts SET image_filename = NULL WHERE id = ?", (receipt_id,))
        linked = conn.execute("SELECT COUNT(*) AS cnt FROM wishlist WHERE receipt_id = ?", (receipt_id,)).fetchone()["cnt"]
        if linked == 0:
            conn.execute("DELETE FROM receipts WHERE id = ?", (receipt_id,))
        conn.commit()
        if old_file and Path(old_file).name == old_file:
            (RECEIPTS_DIR / old_file).unlink(missing_ok=True)
    return {"ok": True}


@app.post("/api/wishlist/{item_id}/photo", dependencies=[Depends(verify_auth)])
async def api_upload_item_photo(item_id: int, request: Request):
    data = await request.body()
    if not data or len(data) > 15 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="Imagen vacía o mayor de 15 MB.")
    ext = _detect_image_ext(data)
    if not ext:
        raise HTTPException(status_code=400, detail="Formato de imagen no soportado (usa JPG, PNG o WEBP).")

    with get_db_connection() as conn:
        item = conn.execute(
            "SELECT * FROM wishlist WHERE id = ? AND purchased = 1", (item_id,)
        ).fetchone()
        if item is None:
            raise HTTPException(status_code=404, detail="Compra no encontrada.")

        receipt_id = item["receipt_id"]
        if not receipt_id:
            now_iso = item["purchased_at"] or datetime.now(JST).isoformat()
            cur = conn.execute(
                """
                INSERT INTO receipts (store_name, total_jpy, total_eur, tax_free, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    item["store_name"],
                    int(item["paid_price_jpy"] or 0),
                    float(item["paid_price_eur"] or 0.0),
                    int(item["tax_free"] or 0),
                    now_iso,
                ),
            )
            receipt_id = cur.lastrowid
            conn.execute("UPDATE wishlist SET receipt_id = ? WHERE id = ?", (receipt_id, item_id))

        old_row = conn.execute("SELECT image_filename FROM receipts WHERE id = ?", (receipt_id,)).fetchone()
        old_file = old_row["image_filename"] if old_row else None

        RECEIPTS_DIR.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(JST).strftime("%Y%m%d_%H%M%S")
        filename = f"ticket_{receipt_id}_{stamp}{ext}"
        (RECEIPTS_DIR / filename).write_bytes(data)
        conn.execute("UPDATE receipts SET image_filename = ? WHERE id = ?", (filename, receipt_id))
        conn.commit()
        if old_file and Path(old_file).name == old_file:
            (RECEIPTS_DIR / old_file).unlink(missing_ok=True)

    return {"ok": True, "receipt_id": receipt_id, "image_filename": filename}


@app.get("/api/receipts/image/{filename}", dependencies=[Depends(verify_auth)])
async def api_get_receipt_image(filename: str):
    if Path(filename).name != filename:
        raise HTTPException(status_code=400, detail="Nombre de archivo inválido.")
    target = RECEIPTS_DIR / filename
    if not target.is_file():
        raise HTTPException(status_code=404, detail="Imagen no encontrada.")
    return FileResponse(target)


@app.get("/api/backup", dependencies=[Depends(verify_auth)])
async def api_backup_db():
    init_db()
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tmp:
        tmp_path = Path(tmp.name)
    try:
        with get_db_connection() as src, sqlite3.connect(tmp_path) as dst:
            src.backup(dst)
        data = tmp_path.read_bytes()
    finally:
        tmp_path.unlink(missing_ok=True)

    stamp = datetime.now(JST).strftime("%Y%m%d-%H%M")
    return Response(
        content=data,
        media_type="application/octet-stream",
        headers={"Content-Disposition": f'attachment; filename="BakuBoy-Sensei-backup-{stamp}.db"'},
    )


@app.post("/api/restore", dependencies=[Depends(verify_auth)])
async def api_restore_db(request: Request):
    data = await request.body()
    if len(data) < 100 or not data.startswith(b"SQLite format 3\x00"):
        raise HTTPException(status_code=400, detail="El archivo no es una base de datos SQLite válida")

    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tmp:
        tmp.write(data)
        tmp_path = Path(tmp.name)

    try:
        with sqlite3.connect(tmp_path) as src:
            tables = {
                r[0]
                for r in src.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            if "wishlist" not in tables or "settings" not in tables:
                raise HTTPException(
                    status_code=400,
                    detail="La base de datos no contiene las tablas esperadas (wishlist, settings)",
                )
            DB_PATH.parent.mkdir(parents=True, exist_ok=True)
            with sqlite3.connect(DB_PATH, timeout=15.0) as dst:
                dst.execute("PRAGMA journal_mode=WAL;")
                src.backup(dst)
        init_db()
    except sqlite3.Error as exc:
        raise HTTPException(status_code=400, detail=f"Error leyendo SQLite: {exc}") from exc
    finally:
        tmp_path.unlink(missing_ok=True)

    await notify_telegram("*[Web] Base de datos restaurada* desde copia de seguridad.")
    return {"ok": True}


@app.get("/api/export/excel", dependencies=[Depends(verify_auth)])
async def api_export_excel():
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill

    rate, _, _ = await get_jpy_to_eur_rate()
    budget = get_budget_summary()
    visited = get_visited_stores()
    stores = load_json_file(STORES_PATH)
    today_jst = datetime.now(JST).date()

    with get_db_connection() as conn:
        pending = conn.execute(
            "SELECT * FROM wishlist WHERE purchased = 0 ORDER BY category, id"
        ).fetchall()
        purchased = conn.execute(
            "SELECT * FROM wishlist WHERE purchased = 1 ORDER BY purchased_at DESC"
        ).fetchall()

    wb = Workbook()
    header_fill = PatternFill(start_color="0F172A", end_color="0F172A", fill_type="solid")
    header_font = Font(bold=True, color="FFFFFF")

    def style_header(ws) -> None:
        for cell in ws[1]:
            cell.fill = header_fill
            cell.font = header_font

    def auto_width(ws) -> None:
        for col in ws.columns:
            max_len = max((len(str(c.value or "")) for c in col), default=10)
            ws.column_dimensions[col[0].column_letter].width = min(max_len + 4, 48)

    # Hoja 1: Comprados
    ws_bought = wb.active
    ws_bought.title = "Compras"
    ws_bought.append([
        "ID", "Categoría", "Estado", "Artículo", "Tienda",
        "Máx (¥)", "Pagado (¥)", "Pagado (€)", "Tax-Free", "Reembolso Est. (€)", "Fecha Compra",
    ])
    for r in purchased:
        paid_jpy = int(r["paid_price_jpy"] or 0)
        is_tf = bool(r["tax_free"])
        refund_eur = round((paid_jpy - round(paid_jpy / 1.10)) * rate, 2) if is_tf else 0.0
        ws_bought.append([
            r["id"],
            r["category"],
            r["condition"],
            r["name"],
            r["store_name"] or "",
            r["max_price_jpy"],
            paid_jpy,
            round(float(r["paid_price_eur"] or 0.0), 2),
            "Sí" if is_tf else "No",
            refund_eur,
            r["purchased_at"] or "",
        ])
    style_header(ws_bought)
    auto_width(ws_bought)

    # Hoja 2: Wishlist Pendiente
    ws_pending = wb.create_sheet("Wishlist Pendiente")
    ws_pending.append(["ID", "Categoría", "Estado", "Artículo", "Máx (¥)", "Máx Est. (€)", "Fecha Creación"])
    for r in pending:
        max_jpy = int(r["max_price_jpy"] or 0)
        ws_pending.append([
            r["id"],
            r["category"],
            r["condition"],
            r["name"],
            max_jpy,
            round(max_jpy * rate, 2),
            r["created_at"] or "",
        ])
    style_header(ws_pending)
    auto_width(ws_pending)

    # Hoja 3: Resumen y Tiendas
    ws_stores = wb.create_sheet("Resumen y Tiendas")
    ws_stores.append(["Presupuesto (EUR)", "Gastado (EUR)", "Gastado (JPY)", "Restante (EUR)", "Tipo Cambio (1 JPY->EUR)", "Comprados"])
    ws_stores.append([
        round(budget["budget_eur"], 2),
        round(budget["total_eur"], 2),
        budget["total_jpy"],
        round(budget["remaining_eur"], 2),
        round(rate, 6),
        budget["count_bought"],
    ])
    style_header(ws_stores)
    ws_stores.append([])
    ws_stores.append(["Ciudad", "Tienda", "Visitada", "Estado Hoy", "Horario", "Notas", "Google Maps"])
    for cell in ws_stores[4]:
        cell.fill = header_fill
        cell.font = header_font
    for s in stores:
        is_open, status_label = get_store_status_for_date(s, today_jst)
        ws_stores.append([
            s.get("city", ""),
            s.get("name", ""),
            "Sí" if s.get("name") in visited else "No",
            status_label if is_open else f"CERRADA ({status_label})",
            s.get("hours", ""),
            s.get("notes", ""),
            s.get("maps_url", ""),
        ])
    auto_width(ws_stores)

    buf = BytesIO()
    wb.save(buf)
    stamp = today_jst.strftime("%Y%m%d")
    return Response(
        content=buf.getvalue(),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="BakuBoy-Sensei-{stamp}.xlsx"'},
    )
