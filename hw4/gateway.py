# Единая точка входа. Gateway только передаёт HTTP-запросы

import os
from uuid import UUID

import httpx
from fastapi import FastAPI, HTTPException
from fastapi.responses import Response

from common import Account, Amount, CreateOrder, Order, UserId

app = FastAPI(title="ВышМаркет")
ORDERS = os.getenv("ORDERS_URL", "http://localhost:8001")
PAYMENTS = os.getenv("PAYMENTS_URL", "http://localhost:8002")


async def request(service: str, method: str, url: str, user_id: int, **kwargs) -> Response:
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            response = await client.request(method, url, params={"user_id": user_id}, **kwargs)
    except httpx.TimeoutException:
        raise HTTPException(504, f"{service}: превышено время ожидания") from None
    except httpx.RequestError:
        raise HTTPException(503, f"{service} недоступен") from None
    if response.status_code >= 500:
        raise HTTPException(502, f"{service} вернул ошибку")
    return Response(content=response.content, status_code=response.status_code,
                    media_type=response.headers.get("content-type", "application/json"))


@app.post("/accounts", response_model=Account, status_code=201, tags=["Счета"])
async def create_account(user_id: UserId):
    return await request("Payments", "POST", f"{PAYMENTS}/accounts", user_id)


@app.post("/accounts/top-up", response_model=Account, tags=["Счета"])
async def top_up(user_id: UserId, body: Amount):
    return await request("Payments", "POST", f"{PAYMENTS}/accounts/top-up", user_id,
                         json=body.model_dump())


@app.get("/accounts/balance", response_model=Account, tags=["Счета"])
async def balance(user_id: UserId):
    return await request("Payments", "GET", f"{PAYMENTS}/accounts/balance", user_id)


@app.post("/orders", response_model=Order, status_code=201, tags=["Заказы"])
async def create_order(user_id: UserId, body: CreateOrder):
    return await request("Orders", "POST", f"{ORDERS}/orders", user_id, json=body.model_dump())


@app.get("/orders", response_model=list[Order], tags=["Заказы"])
async def list_orders(user_id: UserId):
    return await request("Orders", "GET", f"{ORDERS}/orders", user_id)


@app.get("/orders/{order_id}", response_model=Order, tags=["Заказы"])
async def get_order(user_id: UserId, order_id: UUID):
    return await request("Orders", "GET", f"{ORDERS}/orders/{order_id}", user_id)


@app.get("/", include_in_schema=False)
def index():
    from fastapi.responses import RedirectResponse
    return RedirectResponse("/docs")
