import sqlite3
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

import httpx
from fastapi.testclient import TestClient

import gateway
import orders
import payments
from common import (Amount, CreateOrder, MAX_BALANCE, PaymentRequest, PaymentResult,
                    REQUESTS, consume_one, database, publish_pending)


class MarketTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        for service in (orders, payments):
            change = patch.object(service, 'DATA', Path(self.temp.name) / f'{service.__name__}.db')
            change.start()
            self.addCleanup(change.stop)
            service.init()
        self.orders = TestClient(orders.app)
        self.payments = TestClient(payments.app)
        self.addCleanup(self.orders.close)
        self.addCleanup(self.payments.close)

    def fund(self, amount=1000, user_id=1):
        payments.create_account(user_id)
        payments.top_up(user_id, Amount(amount=amount))

    def new_order(self, amount=300, user_id=1):
        return orders.create_order(user_id, CreateOrder(amount=amount, description='Кружка'))

    def events(self, service):
        with database(service.DATA) as db:
            return [row['body'].encode() for row in db.execute('SELECT body FROM outbox')]

    def request_for(self, order):
        return PaymentRequest(event_id=uuid4(), order_id=order['id'], user_id=order['user_id'],
                              amount=order['amount']).model_dump_json().encode()

    def test_api(self):
        self.assertEqual(self.payments.post('/accounts?user_id=1').status_code, 201)
        self.assertEqual(self.payments.post('/accounts?user_id=1').status_code, 409)
        self.assertEqual(self.payments.post('/accounts/top-up?user_id=2', json={'amount': 10}).status_code, 404)
        self.assertEqual(self.payments.get('/accounts/balance?user_id=2').status_code, 404)
        self.assertEqual(self.payments.post('/accounts/top-up?user_id=1', json={'amount': 500}).json()['balance'], 500)
        result = self.orders.post('/orders?user_id=1', json={'amount': 300, 'description': ' Кружка '})
        self.assertEqual(result.status_code, 201)
        row = result.json()
        self.assertEqual(row['status'], 'NEW')
        self.assertEqual(row['description'], 'Кружка')
        self.assertEqual(self.orders.get('/orders?user_id=1').json(), [row])
        self.assertEqual(self.orders.get('/orders?user_id=2').json(), [])
        self.assertEqual(self.orders.get(f"/orders/{row['id']}?user_id=2").status_code, 404)
        self.assertEqual(self.orders.get(f"/orders/{row['id']}?user_id=1").json(), row)
        self.assertEqual(self.payments.get('/accounts/balance?user_id=1').json()['balance'], 500)

    def test_validation(self):
        for amount in (0, -1, 1.5, True, '100', 10**13):
            self.assertEqual(self.orders.post('/orders?user_id=1', json={'amount': amount, 'description': 'x'}).status_code, 422)
            self.assertEqual(self.payments.post('/accounts/top-up?user_id=1', json={'amount': amount}).status_code, 422)
        self.assertEqual(self.orders.post('/orders?user_id=1', json={'amount': 1, 'description': ' '}).status_code, 422)
        for path in ('/orders', '/orders?user_id=0', '/orders?user_id=999999999999999999999'):
            self.assertEqual(self.orders.get(path).status_code, 422)

    def test_success_and_duplicates(self):
        self.fund()
        order = self.new_order()
        self.assertEqual(order['status'], 'NEW')
        body, = self.events(orders)
        payments.handle_payment(body)
        payments.handle_payment(body)
        payments.handle_payment(self.request_for(order))
        self.assertEqual(payments.balance(1)['balance'], 700)
        result, = self.events(payments)
        orders.handle_result(result)
        orders.handle_result(result)
        self.assertEqual(orders.get_order(1, order['id'])['status'], 'FINISHED')
        with database(payments.DATA) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM inbox').fetchone()[0], 1)

    def test_failure_is_final(self):
        self.fund(100)
        order = self.new_order(200)
        body, = self.events(orders)
        payments.handle_payment(body)
        payments.top_up(1, Amount(amount=500))
        payments.handle_payment(body)
        payments.handle_payment(self.request_for(order))
        result, = self.events(payments)
        orders.handle_result(result)
        self.assertEqual(orders.get_order(1, order['id'])['status'], 'CANCELLED')
        self.assertEqual(payments.balance(1)['balance'], 600)

    def test_missing_account(self):
        order = self.new_order(user_id=2)
        payments.handle_payment(self.events(orders)[0])
        result, = self.events(payments)
        orders.handle_result(result)
        self.assertEqual(orders.get_order(2, order['id'])['payment_error'], 'Счёт не найден')

    def test_parallel_duplicates(self):
        self.fund()
        order = self.new_order()
        body, = self.events(orders)
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(payments.handle_payment, [body, self.request_for(order)] * 10))
        self.assertEqual(payments.balance(1)['balance'], 700)
        self.assertEqual(len(self.events(payments)), 1)

    def test_parallel_topups_and_payments(self):
        self.fund(1000)
        requests = [self.request_for(self.new_order(100)) for _ in range(20)]
        with ThreadPoolExecutor(max_workers=12) as pool:
            jobs = []
            for body in requests:
                jobs.append(pool.submit(payments.top_up, 1, Amount(amount=100)))
                jobs.append(pool.submit(payments.handle_payment, body))
            for job in jobs:
                job.result()
        results = [PaymentResult.model_validate_json(body) for body in self.events(payments)]
        paid = sum(row.amount for row in results if row.status == 'FINISHED')
        self.assertEqual(len(results), 20)
        self.assertEqual(payments.balance(1)['balance'], 3000 - paid)
        self.assertGreaterEqual(payments.balance(1)['balance'], 0)

    def test_parallel_insufficient_balance(self):
        self.fund(100)
        requests = [self.request_for(self.new_order(100)) for _ in range(12)]
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(payments.handle_payment, requests))
        results = [PaymentResult.model_validate_json(body) for body in self.events(payments)]
        self.assertEqual(len(results), 12)
        self.assertEqual(sum(r.status == 'FINISHED' for r in results), 1)
        self.assertEqual(payments.balance(1)['balance'], 0)

    def test_order_rollback(self):
        with patch.object(orders, 'add_event', side_effect=sqlite3.OperationalError('disk error')):
            with self.assertRaises(sqlite3.OperationalError):
                self.new_order()
        self.assertEqual(orders.list_orders(1), [])
        self.assertEqual(self.events(orders), [])

    def test_payment_rollback_and_retry(self):
        self.fund()
        self.new_order()
        body, = self.events(orders)
        with patch.object(payments, 'add_event', side_effect=sqlite3.OperationalError('disk error')):
            with self.assertRaises(sqlite3.OperationalError):
                payments.handle_payment(body)
        self.assertEqual(payments.balance(1)['balance'], 1000)
        self.assertEqual(self.events(payments), [])
        with database(payments.DATA) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM inbox').fetchone()[0], 0)
        payments.handle_payment(body)
        self.assertEqual(payments.balance(1)['balance'], 700)

    def test_restart_preserves_data(self):
        self.fund()
        self.new_order()
        body, = self.events(orders)
        payments.handle_payment(body)
        orders.init()
        payments.init()
        payments.handle_payment(body)
        self.assertEqual(payments.balance(1)['balance'], 700)
        self.assertEqual(len(self.events(payments)), 1)
        orders.handle_result(self.events(payments)[0])
        self.assertEqual(orders.list_orders(1)[0]['status'], 'FINISHED')

    def test_balance_limit(self):
        self.fund()
        with database(payments.DATA, write=True) as db:
            db.execute('UPDATE accounts SET balance = ?', (MAX_BALANCE,))
        response = self.payments.post('/accounts/top-up?user_id=1', json={'amount': 1})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(payments.balance(1)['balance'], MAX_BALANCE)

    def test_outbox_confirm(self):
        self.new_order()
        body, = self.events(orders)
        channel = Mock()
        channel.basic_publish.side_effect = ConnectionError('no confirm')
        # Подменяется только клиент брокера, сама таблица outbox настоящая
        with patch.dict(sys.modules, {'pika': SimpleNamespace(BasicProperties=Mock())}):
            with self.assertRaises(ConnectionError):
                publish_pending(orders.DATA, channel, REQUESTS)
            self.assertEqual(self.events(orders), [body])
            channel.basic_publish.side_effect = None
            self.assertTrue(publish_pending(orders.DATA, channel, REQUESTS))
        self.assertEqual(self.events(orders), [])
        first, second = channel.basic_publish.call_args_list
        self.assertEqual(first.kwargs['body'], second.kwargs['body'])
        self.assertTrue(second.kwargs['mandatory'])

    def test_ack_after_commit(self):
        self.fund()
        self.new_order()
        body, = self.events(orders)
        channel = Mock()
        channel.basic_get.return_value = SimpleNamespace(delivery_tag=1), None, body
        with patch.object(payments, 'add_event', side_effect=sqlite3.OperationalError('disk error')):
            with self.assertRaises(sqlite3.OperationalError):
                consume_one(channel, REQUESTS, payments.handle_payment)
        channel.basic_ack.assert_not_called()
        channel.basic_nack.assert_called_once_with(1, requeue=True)
        def ack(tag):
            self.assertEqual(payments.balance(1)['balance'], 700)
            self.assertEqual(len(self.events(payments)), 1)
        channel.basic_ack.side_effect = ack
        consume_one(channel, REQUESTS, payments.handle_payment)
        channel.basic_ack.assert_called_once_with(1)

    def test_gateway_routing(self):
        original = httpx.AsyncClient
        seen = []
        def forward(request):
            seen.append((request.method, request.url.host, request.url.path, dict(request.url.params)))
            service = self.payments if request.url.port == 8002 else self.orders
            response = service.request(request.method, request.url.raw_path.decode(), content=request.content,
                                       headers={'content-type': 'application/json'})
            return httpx.Response(response.status_code, content=response.content, headers=response.headers)
        with patch.object(gateway.httpx, 'AsyncClient', side_effect=lambda **kw: original(transport=httpx.MockTransport(forward), **kw)):
            with TestClient(gateway.app) as client:
                self.assertEqual(client.post('/accounts?user_id=1').status_code, 201)
                self.assertEqual(client.post('/accounts/top-up?user_id=1', json={'amount': 500}).status_code, 200)
                self.assertEqual(client.get('/accounts/balance?user_id=1').json()['balance'], 500)
                result = client.post('/orders?user_id=1', json={'amount': 300, 'description': 'x'})
                self.assertEqual(result.status_code, 201)
                self.assertEqual(client.get('/orders?user_id=1').json(), [result.json()])
                self.assertEqual(client.get(f"/orders/{result.json()['id']}?user_id=1").status_code, 200)
                self.assertEqual(len(client.get('/openapi.json').json()['paths']), 5)
        self.assertEqual(len(seen), 6)
        self.assertTrue(all(call[3] == {'user_id': '1'} for call in seen))


if __name__ == '__main__':
    unittest.main()
