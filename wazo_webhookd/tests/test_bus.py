# Copyright 2026 The Wazo Authors  (see the AUTHORS file)
# SPDX-License-Identifier: GPL-3.0-or-later

from typing import Any

from wazo_webhookd.bus import BusConsumer


def make_consumer() -> BusConsumer:
    return BusConsumer(
        name='test', exchange_name='wazo-headers', exchange_type='headers'
    )


class TestDispatch:
    def test_event_without_handler_is_dropped(self) -> None:
        consumer = make_consumer()

        consumer._ConsumerMixin__dispatch(  # type: ignore[attr-defined]
            'unsubscribed_event', {}, {'name': 'unsubscribed_event'}
        )

    def test_two_argument_handler_receives_the_headers(self) -> None:
        consumer = make_consumer()
        received: list[tuple[dict[str, Any], dict[str, Any]]] = []

        def handler(payload: dict[str, Any], headers: dict[str, Any]) -> None:
            received.append((payload, headers))

        consumer.subscribe('some_event', handler)
        headers = {'name': 'some_event', 'tenant_uuid': 't1'}
        consumer._ConsumerMixin__dispatch(  # type: ignore[attr-defined]
            'some_event', {'data': {}}, headers
        )

        assert received == [({'data': {}}, headers)]

    def test_one_argument_handler_receives_the_payload_only(self) -> None:
        consumer = make_consumer()
        received: list[dict[str, Any]] = []

        consumer.subscribe('some_event', received.append)
        consumer._ConsumerMixin__dispatch(  # type: ignore[attr-defined]
            'some_event', {'data': {}}, {'name': 'some_event'}
        )

        assert received == [{'data': {}}]
