# Copyright 2020-2026 The Wazo Authors  (see the AUTHORS file)
# SPDX-License-Identifier: GPL-3.0-or-later

from hamcrest import assert_that, equal_to, has_length
from wazo_test_helpers import until
from wazo_test_helpers.bus import BusClient

from .helpers.base import (
    MASTER_TOKEN,
    USER_1_UUID,
    USER_2_UUID,
    USERS_TENANT,
    BaseIntegrationTest,
)
from .helpers.wait_strategy import ConnectedWaitStrategy


class TestBusConsumer(BaseIntegrationTest):
    asset = 'base'
    wait_strategy = ConnectedWaitStrategy()

    def setUp(self):
        super().setUp()
        bus_port = self.service_port(5672, 'rabbitmq')
        self.bus = BusClient.from_connection_fields(
            host='127.0.0.1',
            port=bus_port,
            exchange_name='wazo-headers',
            exchange_type='headers',
        )

    def test_message_is_received(self):
        ping_event = {'name': 'webhookd_ping', 'data': {'payload': 'test-ping'}}

        self.bus.publish(ping_event, headers={'name': 'webhookd_ping'})

        until.assert_(self._ping_bus_event_received, 'test-ping', tries=5)

    def test_message_is_received_after_error(self):
        crash_event = {'name': 'crash_ping', 'data': {}}
        self.bus.publish(crash_event, headers={'name': 'crash_ping'})

        ping_event = {'name': 'webhookd_ping', 'data': {'payload': 'test-crash-ping'}}
        self.bus.publish(ping_event, headers={'name': 'webhookd_ping'})

        until.assert_(self._ping_bus_event_received, 'test-crash-ping', tries=5)

    def _ping_bus_event_received(self, expected_payload):
        webhookd = self.make_webhookd(token=None)
        response = webhookd.sentinel_bus.get()
        assert_that(response['last_event_payload'], equal_to(expected_payload))


class TestSharedBindings(BaseIntegrationTest):
    asset = 'base'
    wait_strategy = ConnectedWaitStrategy()

    def test_mobile_subscriptions_share_one_binding_per_event(self):
        webhookd = self.make_webhookd(MASTER_TOKEN, USERS_TENANT)
        subscriptions = [
            webhookd.subscriptions.create(
                {
                    'name': f'mobile-{user_uuid}',
                    'service': 'mobile',
                    'config': {},
                    'events': ['call_push_notification'],
                    'events_user_uuid': user_uuid,
                }
            )
            for user_uuid in (USER_1_UUID, USER_2_UUID)
        ]
        for subscription in subscriptions:
            self.addCleanup(webhookd.subscriptions.delete, subscription['uuid'])
            self.ensure_webhookd_consume_subscription(subscription)

        assert_that(self._broker_bindings('call_push_notification'), has_length(1))

    def _broker_bindings(self, event_name):
        output = self.docker_exec(
            [
                'rabbitmqctl',
                '--quiet',
                'list_bindings',
                'destination_name',
                'arguments',
            ],
            service_name='rabbitmq',
        )
        return [
            row
            for row in output.decode().splitlines()
            if row.startswith('wazo_webhookd.') and f'"{event_name}"' in row
        ]
