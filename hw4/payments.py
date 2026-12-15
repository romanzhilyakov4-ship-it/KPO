# Payments Service: счета, пополнение и оплата заказов

import os
from pathlib import Path
from uuid import uuid4

from fastapi import FastAPI, HTTPException

from common import (Account, Amount, MAX_BALANCE, PaymentRequest, PaymentResult, UserId,
                    REQUESTS, RESULTS, add_event, database, init_database, service_lifespan)

DATA = Path(os.getenv("DATA_DIR", "payments_data")) / "payments.db"


def init() -> None:
    init_database(DATA, f"""
        CREATE TABLE IF NOT EXISTS accounts (
            user_id INTEGER PRIMARY KEY,
            balance INTEGER NOT NULL CHECK (balance BETWEEN 0 AND {MAX_BALANCE})
        );
        CREATE TABLE IF NOT EXISTS inbox (
            event_id TEXT PRIMARY KEY,
            order_id TEXT NOT NULL UNIQUE,
            user_id INTEGER NOT NULL,
            amount INTEGER NOT NULL
        );
    """)


# Inbox, списание и событие о результате находятся в одной транзакции
# Уникальный order_id защищает даже от повторной задачи с новым event_id
# Отказ в оплате тоже окончательный, иначе повтор мог бы списать деньги после пополнения
def handle_payment(body: bytes) -> None:
    event = PaymentRequest.model_validate_json(body)
    with database(DATA, write=True) as db:
        added = db.execute("""
            INSERT INTO inbox VALUES (?, ?, ?, ?) ON CONFLICT DO NOTHING
        """, (str(event.event_id), str(event.order_id), event.user_id, event.amount))
        if added.rowcount == 0:
            return
        paid = db.execute("""
            UPDATE accounts SET balance = balance - ? WHERE user_id = ? AND balance >= ?
        """, (event.amount, event.user_id, event.amount)).rowcount == 1
        error = None
        if not paid:
            exists = db.execute("SELECT 1 FROM accounts WHERE user_id = ?",
                                (event.user_id,)).fetchone()
            error = "Недостаточно средств" if exists else "Счёт не найден"
        add_event(db, PaymentResult(event_id=uuid4(), order_id=event.order_id,
                                    user_id=event.user_id, amount=event.amount,
                                    status="FINISHED" if paid else "CANCELLED",
                                    payment_error=error))


app = FastAPI(title="Payments Service", lifespan=service_lifespan(
    init, lambda: DATA, REQUESTS, RESULTS, handle_payment))


@app.post("/accounts", response_model=Account, status_code=201)
def create_account(user_id: UserId) -> dict:
    with database(DATA, write=True) as db:
        added = db.execute("INSERT INTO accounts VALUES (?, 0) ON CONFLICT DO NOTHING", (user_id,))
        if added.rowcount == 0:
            raise HTTPException(409, "Счёт уже существует")
    return {"user_id": user_id, "balance": 0}


@app.post("/accounts/top-up", response_model=Account)
def top_up(user_id: UserId, body: Amount) -> dict:
    with database(DATA, write=True) as db:
        # Пополнение и списание используют атомарные UPDATE, а не чтение и запись нового числа
        updated = db.execute("""
            UPDATE accounts SET balance = balance + ? WHERE user_id = ? AND balance <= ?
        """, (body.amount, user_id, MAX_BALANCE - body.amount))
        row = db.execute("SELECT * FROM accounts WHERE user_id = ?", (user_id,)).fetchone()
        if row is None:
            raise HTTPException(404, "Счёт не найден")
        if updated.rowcount == 0:
            raise HTTPException(409, "Превышен максимальный баланс")
        return dict(row)


@app.get("/accounts/balance", response_model=Account)
def balance(user_id: UserId) -> dict:
    with database(DATA) as db:
        row = db.execute("SELECT * FROM accounts WHERE user_id = ?", (user_id,)).fetchone()
        if row is None:
            raise HTTPException(404, "Счёт не найден")
        return dict(row)
