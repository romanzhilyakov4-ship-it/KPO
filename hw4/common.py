# Модели запросов, работа с SQLite и обмен сообщениями через RabbitMQ

import logging
import os
import sqlite3
from collections.abc import Callable
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from threading import Event, Thread
from typing import Annotated, Literal
from uuid import UUID

from fastapi import Query
from pydantic import BaseModel, Field, StringConstraints, ValidationError

MAX_AMOUNT = 10**12
MAX_BALANCE = 10**15
UserId = Annotated[int, Query(gt=0, le=2**63 - 1)]
Money = Annotated[int, Field(strict=True, gt=0, le=MAX_AMOUNT)]
Description = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
Status = Literal["NEW", "FINISHED", "CANCELLED"]
REQUESTS = "payment.requests"
RESULTS = "payment.results"
AMQP_URL = os.getenv("AMQP_URL", "amqp://market:market@localhost:5672/%2F")
log = logging.getLogger(__name__)


class Amount(BaseModel):
    amount: Money = Field(description="Сумма в копейках")


class CreateOrder(Amount):
    description: Description


class Account(BaseModel):
    user_id: int
    balance: int = Field(description="Баланс в копейках")


class Order(CreateOrder):
    id: UUID
    user_id: int
    status: Status
    created_at: str
    payment_error: str | None = None


class PaymentRequest(Amount):
    event_id: UUID
    order_id: UUID
    user_id: Annotated[int, Field(strict=True, gt=0, le=2**63 - 1)]


class PaymentResult(PaymentRequest):
    status: Literal["FINISHED", "CANCELLED"]
    payment_error: str | None = None


@contextmanager
def database(path: Path, write: bool = False):
    connection = sqlite3.connect(path, timeout=10, isolation_level=None)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("PRAGMA synchronous=FULL")
        # Запись начинается до чтения баланса, поэтому параллельные операции не теряются
        if write:
            connection.execute("BEGIN IMMEDIATE")
        yield connection
        if write:
            connection.commit()
    except BaseException:
        connection.rollback()
        raise
    finally:
        connection.close()


def init_database(path: Path, schema: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with database(path) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.executescript(schema + """
            CREATE TABLE IF NOT EXISTS outbox (
                id TEXT PRIMARY KEY,
                body TEXT NOT NULL
            );
        """)


# Вызывается внутри той же транзакции, что и изменение заказа или баланса
def add_event(db: sqlite3.Connection, event: PaymentRequest) -> None:
    db.execute("INSERT INTO outbox VALUES (?, ?)",
               (str(event.event_id), event.model_dump_json()))


def declare_queues(channel) -> None:
    for name in (REQUESTS, RESULTS):
        channel.queue_declare(queue=name + ".dead", durable=True)
        channel.queue_declare(queue=name, durable=True, arguments={
            "x-queue-type": "quorum",
            "x-delivery-limit": -1,
            "x-dead-letter-exchange": "",
            "x-dead-letter-routing-key": name + ".dead",
        })


# После подтверждения брокера запись можно удалить. При сбое она будет отправлена снова
# Сетевой вызов не держит транзакцию базы данных открытой
def publish_pending(path: Path, channel, queue: str) -> bool:
    import pika

    with database(path) as db:
        rows = db.execute("SELECT id, body FROM outbox ORDER BY rowid LIMIT 20").fetchall()
    for row in rows:
        channel.basic_publish(exchange="", routing_key=queue, body=row["body"].encode(),
                              mandatory=True, properties=pika.BasicProperties(
                                  delivery_mode=2, content_type="application/json",
                                  message_id=row["id"]))
        with database(path, write=True) as db:
            db.execute("DELETE FROM outbox WHERE id = ?", (row["id"],))
    return bool(rows)


def consume_one(channel, queue: str, handle: Callable[[bytes], None]) -> bool:
    method, _, body = channel.basic_get(queue=queue, auto_ack=False)
    if method is None:
        return False
    try:
        handle(body)
    except ValidationError:
        log.exception("Некорректное сообщение в %s", queue)
        channel.basic_reject(method.delivery_tag, requeue=False)
    except Exception:
        # При ошибке транзакция откатится, сообщение вернётся в очередь
        channel.basic_nack(method.delivery_tag, requeue=True)
        raise
    else:
        # handle возвращается только после commit
        channel.basic_ack(method.delivery_tag)
    return True


def run_worker(path: Path, incoming: str, outgoing: str,
               handle: Callable[[bytes], None], stop: Event) -> None:
    import pika

    while not stop.is_set():
        connection = None
        try:
            params = pika.URLParameters(AMQP_URL)
            params.heartbeat = 30
            params.socket_timeout = 5
            params.stack_timeout = 10
            params.blocked_connection_timeout = 10
            connection = pika.BlockingConnection(params)
            channel = connection.channel()
            declare_queues(channel)
            channel.confirm_delivery()
            while not stop.is_set():
                sent = publish_pending(path, channel, outgoing)
                received = consume_one(channel, incoming, handle)
                connection.process_data_events(time_limit=0 if sent or received else 0.2)
        except Exception as error:
            log.warning("Обмен с RabbitMQ: %s. Повтор через 1 с", error)
        finally:
            if connection is not None and connection.is_open:
                try:
                    connection.close()
                except Exception:
                    pass
        stop.wait(1)


def service_lifespan(init: Callable, path: Callable[[], Path], incoming: str,
                     outgoing: str, handle: Callable[[bytes], None]):
    @asynccontextmanager
    async def lifespan(app):
        init()
        stop = Event()
        worker = Thread(target=run_worker, args=(path(), incoming, outgoing, handle, stop),
                        daemon=True)
        worker.start()
        try:
            yield
        finally:
            stop.set()
            worker.join(timeout=3)
    return lifespan
