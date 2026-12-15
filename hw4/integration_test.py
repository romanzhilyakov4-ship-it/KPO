# Проверка запущенной системы через HTTP и настоящую очередь RabbitMQ

import os
import time
import unittest
from uuid import uuid4

import httpx

from common import AMQP_URL, REQUESTS, PaymentRequest, declare_queues


class IntegrationTests(unittest.TestCase):
    def setUp(self):
        self.client = httpx.Client(base_url=os.getenv('API_URL', 'http://localhost:8000'), timeout=15)
        self.addCleanup(self.client.close)
        self.user_id = uuid4().int % 10**15 + 1

    def call(self, method, path, **kwargs):
        response = self.client.request(method, path, params={'user_id': self.user_id}, **kwargs)
        response.raise_for_status()
        return response.json()

    def order(self, amount):
        row = self.call('POST', '/orders', json={'amount': amount, 'description': 'Кружка'})
        self.assertEqual(row['status'], 'NEW')
        return row

    def wait_result(self, order_id, status):
        deadline = time.monotonic() + 40
        while time.monotonic() < deadline:
            row = self.call('GET', f'/orders/{order_id}')
            if row['status'] != 'NEW':
                self.assertEqual(row['status'], status)
                return row
            time.sleep(0.25)
        self.fail(f'Заказ {order_id} остался в NEW')

    def duplicate(self, order):
        import pika

        connection = pika.BlockingConnection(pika.URLParameters(AMQP_URL))
        try:
            channel = connection.channel()
            declare_queues(channel)
            channel.confirm_delivery()
            # Два сообщения с одним event_id и ещё одно с новым ID, но тем же заказом
            for event_id in [uuid4()] * 2 + [uuid4()]:
                event = PaymentRequest(event_id=event_id, order_id=order['id'],
                                       user_id=self.user_id, amount=order['amount'])
                channel.basic_publish(exchange='', routing_key=REQUESTS, mandatory=True,
                                      body=event.model_dump_json().encode(),
                                      properties=pika.BasicProperties(delivery_mode=2,
                                                                      message_id=str(event_id)))
        finally:
            connection.close()

    def test_market(self):
        self.assertEqual(self.call('POST', '/accounts')['balance'], 0)
        self.assertEqual(self.call('POST', '/accounts/top-up', json={'amount': 1000})['balance'], 1000)
        success = self.order(300)
        self.wait_result(success['id'], 'FINISHED')
        self.assertEqual(self.call('GET', '/accounts/balance')['balance'], 700)
        failed = self.order(800)
        self.wait_result(failed['id'], 'CANCELLED')
        self.call('POST', '/accounts/top-up', json={'amount': 500})
        self.duplicate(success)
        self.duplicate(failed)
        # Новый заказ попадает в очередь после дубликатов, его результат означает,
        # что предыдущие сообщения тоже были обработаны одним worker Payments
        marker = self.order(100)
        self.wait_result(marker['id'], 'FINISHED')
        self.assertEqual(self.call('GET', '/accounts/balance')['balance'], 1100)
        rows = self.call('GET', '/orders')
        self.assertEqual({row['id']: row['status'] for row in rows}, {
            success['id']: 'FINISHED', failed['id']: 'CANCELLED', marker['id']: 'FINISHED'})
        response = self.client.get(f"/orders/{success['id']}", params={'user_id': self.user_id + 1})
        self.assertEqual(response.status_code, 404)


if __name__ == '__main__':
    unittest.main()
