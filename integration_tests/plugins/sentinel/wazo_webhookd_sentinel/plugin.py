# Copyright 2017-2026 The Wazo Authors  (see the AUTHORS file)
# SPDX-License-Identifier: GPL-3.0-or-later

from typing import Any

from flask_restful import Resource
from kombu import binding as Binding

from wazo_webhookd.bus import BusConsumer
from wazo_webhookd.plugins.subscription.bus import _SharedBinding

called = False


class SentinelResource(Resource):
    def __init__(self, bus_consumer: BusConsumer) -> None:
        self._bus_consumer = bus_consumer

    def _snapshot(self) -> tuple[set[Binding], list[tuple[Any, Binding]]]:
        consumer: Any = self._bus_consumer
        with consumer._ConsumerMixin__lock:
            queue = consumer._ConsumerMixin__queue
            live = set(queue.bindings) if queue else set()
            handlers = [
                entry
                for entries in consumer._ConsumerMixin__subscriptions.values()
                for entry in entries
            ]
        return live, handlers

    def _get_bindings(self) -> list[dict[str, Any]]:
        live, handlers = self._snapshot()
        container: list[dict[str, Any]] = []
        for binding in live:
            # only grab bindings from subscriptions
            if 'x-subscription' not in binding.arguments:
                continue

            headers = binding.arguments.copy()
            uuid = headers.pop('x-subscription')
            event = headers.pop('name')
            container.append(
                {'uuid': uuid, 'event': event, 'headers': headers, 'shared': False}
            )
        return container + self._get_shared_bindings(live, handlers)

    def _get_shared_bindings(
        self, live: set[Binding], handlers: list[tuple[Any, Binding]]
    ) -> list[dict[str, Any]]:
        container: list[dict[str, Any]] = []
        for handler, binding in handlers:
            shared = getattr(handler, '__self__', None)
            if not isinstance(shared, _SharedBinding) or binding not in live:
                continue
            event = binding.arguments['name']
            for headers in shared.subscribers():
                uuid = headers.pop('x-subscription')
                container.append(
                    {'uuid': uuid, 'event': event, 'headers': headers, 'shared': True}
                )
        return container

    def get(self) -> dict[str, Any]:
        self._bus_consumer.wait_synchronized()
        return {'called': called, 'bindings': self._get_bindings()}

    def post(self):
        global called
        called = True

    def delete(self):
        global called
        called = False


class BusSentinelResource(Resource):
    _last_event_payload = None

    @classmethod
    def on_message(cls, body):
        if body['name'] == 'webhookd_ping':
            cls._last_event_payload = body['data']['payload']
        elif body['name'] == 'crash_ping':
            raise Exception('Crash message received')

    def get(self):
        return {'last_event_payload': self._last_event_payload}


class Plugin:
    def load(self, dependencies):
        api = dependencies['api']
        bus_consumer = dependencies['bus_consumer']
        api.add_resource(
            SentinelResource, '/sentinel', resource_class_args=[bus_consumer]
        )
        api.add_resource(BusSentinelResource, '/sentinel/bus')

        for event in ['webhookd_ping', 'crash_ping']:
            bus_consumer.subscribe(event, BusSentinelResource.on_message)
