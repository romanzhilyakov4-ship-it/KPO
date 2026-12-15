# Orders Service: создание заказа, список и статус

import os
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID, uuid4

from fastapi import FastAPI, HTTPException

from common import (CreateOrder, Order, PaymentRequest, PaymentResult, UserId,
                    REQUESTS, RESULTS, add_event, database, init_database, service_lifespan)

DATA = Path(os.getenv("DATA_DIR", "orders_data")) / "orders.db"


def init() -> None:
    init_database(DATA, """
        CREATE TABLE IF NOT EXISTS orders (
            id TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL,
            amount INTEGER NOT NULL CHECK (amount > 0),
            description TEXT NOT NULL,
            status TEXT NOT NULL CHECK (status IN ('NEW', 'FINISHED', 'CANCELLED')),
            created_at TEXT NOT NULL,
            payment_error TEXT
        );
        CREATE INDEX IF NOT EXISTS orders_user ON orders(user_id, created_at);
    """)


# Повторное получение результата не меняет уже завершённый заказ
def handle_result(body: bytes) -> None:
    event = PaymentResult.model_validate_json(body)
    with database(DATA, write=True) as db:
        db.execute("""
            UPDATE orders SET status = ?, payment_error = ?
            WHERE id = ? AND user_id = ? AND amount = ? AND status = 'NEW'
        """, (event.status, event.payment_error, str(event.order_id), event.user_id, event.amount))


app = FastAPI(title="Orders Service", lifespan=service_lifespan(
    init, lambda: DATA, RESULTS, REQUESTS, handle_result))


@app.post("/orders", response_model=Order, status_code=201)
def create_order(user_id: UserId, body: CreateOrder) -> dict:
    order_id = uuid4()
    order = {"id": str(order_id), "user_id": user_id, "amount": body.amount,
             "description": body.description, "status": "NEW",
             "created_at": datetime.now(timezone.utc).isoformat(), "payment_error": None}
    # Заказ и задача на оплату либо сохраняются вместе, либо не сохраняются вовсе
    with database(DATA, write=True) as db:
        db.execute("""
            INSERT INTO orders (id, user_id, amount, description, status, created_at, payment_error)
            VALUES (:id, :user_id, :amount, :description, :status, :created_at, :payment_error)
        """, order)
        add_event(db, PaymentRequest(event_id=uuid4(), order_id=order_id,
                                     user_id=user_id, amount=body.amount))
    return order


@app.get("/orders", response_model=list[Order])
def list_orders(user_id: UserId) -> list[dict]:
    with database(DATA) as db:
        rows = db.execute("SELECT * FROM orders WHERE user_id = ? ORDER BY created_at, id",
                          (user_id,)).fetchall()
        return [dict(row) for row in rows]


@app.get("/orders/{order_id}", response_model=Order)
def get_order(user_id: UserId, order_id: UUID) -> dict:
    with database(DATA) as db:
        row = db.execute("SELECT * FROM orders WHERE id = ? AND user_id = ?",
                         (str(order_id), user_id)).fetchone()
        if row is None:
            raise HTTPException(404, "Заказ не найден")
        return dict(row)
