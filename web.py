#!/usr/bin/env python3
"""
Web Dashboard para Japan Collector Hunter (FastAPI + Uvicorn).
Comparte SQLite (WAL) con bot.py y envía notificaciones al bot de Telegram.
"""

import secrets
from datetime import datetime
from pathlib import Path
from typing import Optional

from fastapi import Depends, FastAPI, HTTPException, Request, status
from fastapi.responses import HTMLResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field

from core import (
    ITINERARY_PATH,
    JST,
    STORES_PATH,
    VALID_CONDITIONS,
    WEB_PASSWORD,
    build_balance_summary,
    build_daily_summary,
    check_budget_warning,
    evaluate_price_data,
    format_jpy,
    get_budget_summary,
    get_db_connection,
    get_jpy_to_eur_rate,
    get_store_status_for_date,
    get_visited_stores,
    init_db,
    load_json_file,
    notify_telegram,
    set_budget_eur,
    set_store_visited,
)

BASE_WEB_DIR = Path(__file__).resolve().parent
app = FastAPI(title="Japan Collector Hunter Dashboard")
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

    today_jst = datetime.now(JST).date()
    visited = get_visited_stores()
    stores = load_json_file(STORES_PATH)
    for s in stores:
        is_open, status_label = get_store_status_for_date(s, today_jst)
        s["is_open_today"] = is_open
        s["status_today"] = status_label
        s["visited"] = s["name"] in visited
    itinerary = load_json_file(ITINERARY_PATH)

    return {
        "fx": {"rate": rate, "is_fallback": is_fallback, "source": fx_source},
        "budget": budget,
        "pending": pending,
        "purchased": purchased,
        "stores": stores,
        "itinerary": itinerary,
        "today_jst": today_jst.isoformat(),
    }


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

        conn.execute(
            """
            UPDATE wishlist
            SET purchased = 1,
                paid_price_jpy = ?,
                paid_price_eur = ?,
                purchased_at = ?
            WHERE id = ?
            """,
            (payload.paid_price_jpy, paid_eur, now_iso, item_id),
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
