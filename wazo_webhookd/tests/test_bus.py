# Copyright 2026 The Wazo Authors  (see the AUTHORS file)
# SPDX-License-Identifier: GPL-3.0-or-later

from typing import Any

from wazo_webhookd.bus import BusConsumer, headers_match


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


class TestHeadersMatch:
    def test_all_arguments_must_match_by_default(self) -> None:
        arguments = {'name': 'event', 'tenant_uuid': 't1'}

        assert headers_match({'name': 'event', 'tenant_uuid': 't1', 'a': 1}, arguments)
        assert not headers_match({'name': 'event', 'tenant_uuid': 't2'}, arguments)
        assert not headers_match({'name': 'event'}, arguments)

    def test_any_argument_matches_with_x_match_any(self) -> None:
        arguments = {'x-match': 'any', 'user_uuid:u1': True, 'user_uuid:u2': True}

        assert headers_match({'user_uuid:u2': True}, arguments)
        assert not headers_match({'user_uuid:u3': True}, arguments)

    def test_x_arguments_are_ignored(self) -> None:
        arguments = {'name': 'event', 'x-subscription': 'uuid', 'x-match': 'all'}

        assert headers_match({'name': 'event'}, arguments)

    def test_missing_headers_match_only_empty_arguments(self) -> None:
        assert headers_match(None, {'x-match': 'all'})
        assert not headers_match(None, {'name': 'event'})
