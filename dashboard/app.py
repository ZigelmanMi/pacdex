"""Pacdex dashboard — Solana listing paper/live only."""

from __future__ import annotations

import sys
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.listing_live import (  # noqa: E402
    close_all_positions as live_close_all,
    init_live,
    live_step,
    load_state as load_live_state,
    set_trading_paused as live_set_paused,
    status_snapshot as live_status,
)
from src.listing_paper import status_snapshot as listing_paper_status  # noqa: E402

app = FastAPI(title="Pacdex", version="0.1.0")
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
static_dir = Path(__file__).parent / "static"
static_dir.mkdir(exist_ok=True)
app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")


def _render_listing(request: Request, *, flash: str | None = None):
    return templates.TemplateResponse(
        request,
        "listing.html",
        {"listing": live_status(), "flash": flash},
    )


@app.get("/", response_class=HTMLResponse)
async def index(_: Request):
    return RedirectResponse("/listing", status_code=302)


@app.get("/listing", response_class=HTMLResponse)
async def listing_page(request: Request):
    return _render_listing(request)


@app.post("/listing/init")
async def listing_init():
    init_live(force=False)
    return RedirectResponse("/listing", status_code=303)


@app.post("/listing/step")
async def listing_step_route():
    if load_live_state() is None:
        init_live()
    live_step()
    return RedirectResponse("/listing", status_code=303)


@app.post("/listing/toggle")
async def listing_toggle():
    state = load_live_state()
    if state is None:
        state = init_live()
    live_set_paused(not state.trading_paused)
    return RedirectResponse("/listing", status_code=303)


@app.post("/listing/close-all")
async def listing_close_all_route():
    if load_live_state() is None:
        return RedirectResponse("/listing", status_code=303)
    live_close_all()
    return RedirectResponse("/listing", status_code=303)


@app.get("/api/listing")
async def api_listing():
    return live_status()


@app.get("/api/listing-paper")
async def api_listing_paper():
    return listing_paper_status()


@app.get("/api/health")
async def health():
    return {"ok": True, "app": "pacdex"}
