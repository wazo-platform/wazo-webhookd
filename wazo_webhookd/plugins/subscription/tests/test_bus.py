# Copyright 2026 The Wazo Authors  (see the AUTHORS file)
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from collections.abc import Callable, Iterator
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import Mock, patch

import pytest

from wazo_webhookd.bus import MOBILE_EVENTS, _wants_headers, headers_match
from wazo_webhookd.database.models import Subscription

from ..bus import SubscriptionBusEventHandler

if TYPE_CHECKING:
    from stevedore.named import NamedExtensionManager

    from wazo_webhookd.bus import BusConsumer
    from wazo_webhookd.types import WebhookdConfigDict

MASTER_TENANT = '00000000-0000-4000-8000-000000000000'
TENANT = '11111111-1111-4111-8111-111111111111'
OTHER_TENANT = '22222222-2222-4222-8222-222222222222'
USER_1 = 'aaaaaaaa-0000-4000-8000-000000000001'
USER_2 = 'aaaaaaaa-0000-4000-8000-000000000002'
USER_3 = 'aaaaaaaa-0000-4000-8000-000000000003'
WAZO_UUID = 'bbbbbbbb-0000-4000-8000-000000000001'


class _Binding:
    def __init__(
        self, event: str, handler: Callable[..., None], arguments: dict[str, Any]
    ) -> None:
        self.event = event
        self.handler = handler
        self.arguments = arguments

    @property
    def key(self) -> frozenset[tuple[str, Any]]:
        return frozenset(self.arguments.items())


class BrokerStub:
    def __init__(self) -> None:
        self._desired: list[_Binding] = []
        self._live: list[_Binding] = []
        self._broker: set[frozenset[tuple[str, Any]]] = set()
        self.unsubscribed: list[str] = []
        self.on_unsubscribe: Callable[[], None] = lambda: None

    def subscribe(
        self,
        event_name: str,
        handler: Callable[..., None],
        headers: dict[str, Any] | None = None,
    ) -> None:
        arguments = dict(headers or {}, name=event_name)
        self._desired.append(_Binding(event_name, handler, arguments))

    def unsubscribe(self, event_name: str, handler: Callable[..., None]) -> bool:
        for binding in self._desired:
            if binding.event == event_name and binding.handler == handler:
                self._desired.remove(binding)
                self.unsubscribed.append(event_name)
                self.on_unsubscribe()
                return True
        return False

    @property
    def binding_count(self) -> int:
        self.sync_bindings()
        return len(self._broker)

    def receives(self, name: str, headers: dict[str, Any]) -> bool:
        self.sync_bindings()
        headers = dict(headers, name=name)
        return any(headers_match(headers, dict(key)) for key in self._broker)

    def publish(self, name: str, headers: dict[str, Any]) -> None:
        if not self.receives(name, headers):
            return
        headers = dict(headers, name=name)
        payload = {'name': name, 'data': {}}
        for binding in list(self._desired):
            if binding.event != name or not headers_match(headers, binding.arguments):
                continue
            try:
                if _wants_headers(binding.handler):
                    binding.handler(payload, headers)
                else:
                    binding.handler(payload)
            except Exception:
                continue

    def sync_bindings(self) -> None:
        """Apply pending (un)subscriptions at the broker, as a wazo-bus iteration."""
        to_add = [b for b in self._desired if b not in self._live]
        to_remove = [b for b in self._live if b not in self._desired]
        for binding in to_add:
            self._broker.add(binding.key)
            self._live.append(binding)
        for binding in to_remove:
            self._broker.discard(binding.key)
            self._live.remove(binding)


def make_subscription(
    uuid: str,
    service: str = 'http',
    events: list[str] | None = None,
    user_uuid: str | None = USER_1,
    tenant_uuid: str = TENANT,
    wazo_uuid: str | None = None,
    url: str = 'http://example.com',
) -> Subscription:
    subscription = Subscription(uuid=uuid)
    subscription.from_schema(
        name=uuid,
        service=service,
        config={'url': url},
        events=['call_created'] if events is None else events,
        events_user_uuid=user_uuid,
        events_wazo_uuid=wazo_uuid,
        owner_user_uuid=user_uuid,
        owner_tenant_uuid=tenant_uuid,
    )
    return subscription


def mobile_subscription(
    uuid: str, events: list[str] | None = None, **kwargs: Any
) -> Subscription:
    return make_subscription(
        uuid,
        service='mobile',
        events=list(MOBILE_EVENTS) if events is None else events,
        **kwargs,
    )


SUBSCRIPTION_KINDS = [
    pytest.param(make_subscription, 'call_created', id='http'),
    pytest.param(mobile_subscription, 'call_push_notification', id='mobile'),
]


@pytest.fixture
def hook_runner() -> Iterator[Mock]:
    with (
        patch('wazo_webhookd.plugins.subscription.bus.hook_runner_task') as task,
        patch(
            'wazo_webhookd.plugins.subscription.bus.master_tenant_uuid', MASTER_TENANT
        ),
    ):
        yield task


@pytest.fixture
def broker() -> BrokerStub:
    return BrokerStub()


@pytest.fixture
def handler(broker: BrokerStub, hook_runner: Mock) -> SubscriptionBusEventHandler:
    service_manager = {
        name: Mock(entry_point=Mock(module=f'{name}_module', attr='Service'))
        for name in ('mobile', 'http')
    }
    return SubscriptionBusEventHandler(
        cast('BusConsumer', broker),
        cast('WebhookdConfigDict', {}),
        cast('NamedExtensionManager', service_manager),
        Mock(),
    )


def delivered(hook_runner: Mock) -> list[tuple[str, str]]:
    return [
        (call.args[3]['uuid'], call.args[3]['config']['url'])
        for call in hook_runner.delay.call_args_list
    ]


def delivered_uuids(hook_runner: Mock) -> list[str]:
    return [uuid for uuid, _ in delivered(hook_runner)]


def user_event(user_uuid: str, tenant_uuid: str = TENANT) -> dict[str, Any]:
    return {'tenant_uuid': tenant_uuid, f'user_uuid:{user_uuid}': True}


class TestDedicatedBindings:
    def test_each_subscription_is_bound_per_event(
        self, handler: SubscriptionBusEventHandler, broker: BrokerStub
    ) -> None:
        handler.on_subscription_created(
            make_subscription('s1', events=['call_created', 'call_ended'])
        )
        handler.on_subscription_created(make_subscription('s2', user_uuid=USER_2))

        assert broker.binding_count == 3

    def test_deleted_subscription_is_unbound(
        self, handler: SubscriptionBusEventHandler, broker: BrokerStub
    ) -> None:
        subscription = make_subscription('s1')
        handler.on_subscription_created(subscription)

        handler.on_subscription_deleted(subscription)

        assert broker.binding_count == 0


@pytest.mark.parametrize('factory, event', SUBSCRIPTION_KINDS)
class TestDispatch:
    def test_event_delivered_only_to_targeted_user(
        self,
        handler: SubscriptionBusEventHandler,
        broker: BrokerStub,
        hook_runner: Mock,
        factory: Callable[..., Subscription],
        event: str,
    ) -> None:
        handler.on_subscription_created(factory('s1', events=[event], user_uuid=USER_1))
        handler.on_subscription_created(factory('s2', events=[event], user_uuid=USER_2))

        broker.publish(event, user_event(USER_2))

        assert delivered_uuids(hook_runner) == ['s2']

    def test_event_from_other_tenant_not_delivered(
        self,
        handler: SubscriptionBusEventHandler,
        broker: BrokerStub,
        hook_runner: Mock,
        factory: Callable[..., Subscription],
        event: str,
    ) -> None:
        handler.on_subscription_created(factory('s1', events=[event]))

        broker.publish(event, user_event(USER_1, OTHER_TENANT))

        assert delivered_uuids(hook_runner) == []

    def test_deleted_subscription_not_delivered(
        self,
        handler: SubscriptionBusEventHandler,
        broker: BrokerStub,
        hook_runner: Mock,
        factory: Callable[..., Subscription],
        event: str,
    ) -> None:
        subscription = factory('s1', events=[event])
        handler.on_subscription_created(factory('s2', events=[event]))
        handler.on_subscription_created(subscription)

        handler.on_subscription_deleted(subscription)
        broker.publish(event, user_event(USER_1))

        assert delivered_uuids(hook_runner) == ['s2']


class TestUpdate:
    @pytest.mark.parametrize(
        'factory, event, other_event',
        [
            pytest.param(make_subscription, 'call_created', 'call_ended', id='http'),
            pytest.param(
                mobile_subscription,
                'call_push_notification',
                'user_missed_call',
                id='mobile',
            ),
        ],
    )
    def test_updated_subscription_follows_its_new_filters(
        self,
        handler: SubscriptionBusEventHandler,
        broker: BrokerStub,
        hook_runner: Mock,
        factory: Callable[..., Subscription],
        event: str,
        other_event: str,
    ) -> None:
        handler.on_subscription_created(factory('s1', events=[event], user_uuid=USER_1))
        broker.sync_bindings()

        handler.on_subscription_updated(
            factory('s1', events=[other_event], user_uuid=USER_2)
        )
        broker.publish(event, user_event(USER_2))
        broker.publish(other_event, user_event(USER_1))
        broker.publish(other_event, user_event(USER_2))

        assert delivered_uuids(hook_runner) == ['s1']
        assert broker.binding_count == 1

    def test_update_binds_the_new_subscription_before_unbinding_the_old(
        self,
        handler: SubscriptionBusEventHandler,
        broker: BrokerStub,
        hook_runner: Mock,
    ) -> None:
        handler.on_subscription_created(make_subscription('s1'))
        broker.sync_bindings()
        broker.on_unsubscribe = lambda: broker.publish(
            'call_created', user_event(USER_1)
        )

        handler.on_subscription_updated(make_subscription('s1', url='http://new'))

        assert delivered(hook_runner) == [('s1', 'http://new')]

    def test_subscription_updated_without_filter_change_still_receives_events(
        self,
        handler: SubscriptionBusEventHandler,
        broker: BrokerStub,
        hook_runner: Mock,
    ) -> None:
        handler.on_subscription_created(make_subscription('s1'))
        broker.sync_bindings()

        handler.on_subscription_updated(make_subscription('s1', url='http://new'))
        broker.publish('call_created', user_event(USER_1))

        assert delivered(hook_runner) == [('s1', 'http://new')]
        assert broker.binding_count == 1

    def test_update_keeps_the_user_filter_of_events_listed_with_global_voicemail(
        self,
        handler: SubscriptionBusEventHandler,
        broker: BrokerStub,
        hook_runner: Mock,
    ) -> None:
        events = ['global_voicemail_message_created', 'user_missed_call', 'call_ended']
        handler.on_subscription_created(make_subscription('s1', events=events))
        broker.sync_bindings()

        handler.on_subscription_updated(make_subscription('s1', events=events))
        broker.publish('user_missed_call', user_event(USER_1))
        broker.publish('call_ended', user_event(USER_1))

        assert delivered(hook_runner) == [('s1', 'http://example.com')] * 2


class TestMobileBindings:
    def test_mobile_subscriptions_share_one_binding_per_event(
        self, handler: SubscriptionBusEventHandler, broker: BrokerStub
    ) -> None:
        for uuid, user in (('s1', USER_1), ('s2', USER_2), ('s3', USER_3)):
            handler.on_subscription_created(mobile_subscription(uuid, user_uuid=user))

        assert broker.binding_count == len(MOBILE_EVENTS)

    def test_no_binding_without_mobile_subscription(
        self, handler: SubscriptionBusEventHandler, broker: BrokerStub
    ) -> None:
        assert broker.binding_count == 0

    def test_last_mobile_subscription_deleted_removes_bindings(
        self, handler: SubscriptionBusEventHandler, broker: BrokerStub
    ) -> None:
        first = mobile_subscription('s1', user_uuid=USER_1)
        second = mobile_subscription('s2', user_uuid=USER_2)
        handler.on_subscription_created(first)
        handler.on_subscription_created(second)

        handler.on_subscription_deleted(first)
        assert broker.binding_count == len(MOBILE_EVENTS)

        handler.on_subscription_deleted(second)
        assert broker.binding_count == 0

    def test_other_events_keep_a_dedicated_binding(
        self,
        handler: SubscriptionBusEventHandler,
        broker: BrokerStub,
        hook_runner: Mock,
    ) -> None:
        events = ['call_push_notification', 'some_custom_event']
        for uuid, user in (('s1', USER_1), ('s2', USER_2)):
            handler.on_subscription_created(
                mobile_subscription(uuid, events=events, user_uuid=user)
            )

        broker.publish('some_custom_event', user_event(USER_1))

        assert broker.binding_count == 1 + 2
        assert not broker.receives('some_custom_event', user_event(USER_3))
        assert delivered_uuids(hook_runner) == ['s1']

    def test_updating_the_only_mobile_subscription_keeps_the_binding(
        self, handler: SubscriptionBusEventHandler, broker: BrokerStub
    ) -> None:
        handler.on_subscription_created(mobile_subscription('s1'))
        broker.sync_bindings()

        handler.on_subscription_updated(mobile_subscription('s1', url='http://new'))

        assert broker.unsubscribed == []


class TestMobileDispatch:
    def test_event_not_subscribed_by_subscription_not_delivered(
        self,
        handler: SubscriptionBusEventHandler,
        broker: BrokerStub,
        hook_runner: Mock,
    ) -> None:
        handler.on_subscription_created(
            mobile_subscription('s1', events=['call_push_notification'])
        )
        handler.on_subscription_created(
            mobile_subscription('s2', events=['user_missed_call'])
        )

        broker.publish('user_missed_call', user_event(USER_1))

        assert delivered_uuids(hook_runner) == ['s2']

    def test_event_from_other_origin_not_delivered(
        self,
        handler: SubscriptionBusEventHandler,
        broker: BrokerStub,
        hook_runner: Mock,
    ) -> None:
        handler.on_subscription_created(mobile_subscription('s1', wazo_uuid=WAZO_UUID))
        headers = user_event(USER_1)

        broker.publish('call_push_notification', {**headers, 'origin_uuid': 'other'})
        assert delivered_uuids(hook_runner) == []

        broker.publish('call_push_notification', {**headers, 'origin_uuid': WAZO_UUID})
        assert delivered_uuids(hook_runner) == ['s1']

    def test_subscription_without_user_receives_every_user_of_its_tenant(
        self,
        handler: SubscriptionBusEventHandler,
        broker: BrokerStub,
        hook_runner: Mock,
    ) -> None:
        handler.on_subscription_created(mobile_subscription('s1', user_uuid=None))

        broker.publish('call_push_notification', user_event(USER_1))
        broker.publish('call_push_notification', user_event(USER_2))
        broker.publish('call_push_notification', user_event(USER_1, OTHER_TENANT))

        assert delivered_uuids(hook_runner) == ['s1', 's1']

    def test_global_voicemail_delivered_to_every_user_of_the_tenant(
        self,
        handler: SubscriptionBusEventHandler,
        broker: BrokerStub,
        hook_runner: Mock,
    ) -> None:
        handler.on_subscription_created(mobile_subscription('s1', user_uuid=USER_1))
        handler.on_subscription_created(mobile_subscription('s2', user_uuid=USER_2))
        handler.on_subscription_created(
            mobile_subscription('s3', user_uuid=USER_3, tenant_uuid=OTHER_TENANT)
        )

        broker.publish(
            'global_voicemail_message_created',
            {'tenant_uuid': TENANT, 'user_uuid:*': True},
        )

        assert sorted(delivered_uuids(hook_runner)) == ['s1', 's2']

    def test_failing_subscription_does_not_block_others(
        self,
        handler: SubscriptionBusEventHandler,
        broker: BrokerStub,
        hook_runner: Mock,
    ) -> None:
        handler.on_subscription_created(mobile_subscription('s1', user_uuid=None))
        handler.on_subscription_created(mobile_subscription('s2', user_uuid=USER_1))
        calls: list[str] = []

        def delay(*args: Any) -> None:
            calls.append(args[3]['uuid'])
            if len(calls) == 1:
                raise RuntimeError('boom')

        hook_runner.delay.side_effect = delay

        broker.publish('call_push_notification', user_event(USER_1))

        assert sorted(calls) == ['s1', 's2']

    def test_subscription_updated_from_http_to_mobile(
        self,
        handler: SubscriptionBusEventHandler,
        broker: BrokerStub,
        hook_runner: Mock,
    ) -> None:
        handler.on_subscription_created(
            make_subscription('s1', events=['user_missed_call'])
        )
        handler.on_subscription_created(mobile_subscription('s2', user_uuid=USER_2))
        broker.sync_bindings()

        handler.on_subscription_updated(mobile_subscription('s1'))
        broker.publish('user_missed_call', user_event(USER_1))

        assert delivered_uuids(hook_runner) == ['s1']
        assert broker.binding_count == len(MOBILE_EVENTS)

    def test_subscription_updated_from_mobile_to_http(
        self,
        handler: SubscriptionBusEventHandler,
        broker: BrokerStub,
        hook_runner: Mock,
    ) -> None:
        handler.on_subscription_created(mobile_subscription('s1'))
        broker.sync_bindings()

        handler.on_subscription_updated(
            make_subscription('s1', events=['user_missed_call'])
        )
        broker.publish('user_missed_call', user_event(USER_1))
        broker.publish('call_push_notification', user_event(USER_1))

        assert delivered_uuids(hook_runner) == ['s1']
        assert broker.binding_count == 1

    def test_last_subscription_replaced_in_the_same_pass_keeps_the_binding(
        self,
        handler: SubscriptionBusEventHandler,
        broker: BrokerStub,
        hook_runner: Mock,
    ) -> None:
        first = mobile_subscription('s1', user_uuid=USER_1)
        handler.on_subscription_created(first)
        broker.sync_bindings()

        handler.on_subscription_deleted(first)
        handler.on_subscription_created(mobile_subscription('s2', user_uuid=USER_2))
        broker.publish('call_push_notification', user_event(USER_2))

        assert delivered_uuids(hook_runner) == ['s2']

    def test_master_tenant_subscription_receives_every_tenant(
        self,
        handler: SubscriptionBusEventHandler,
        broker: BrokerStub,
        hook_runner: Mock,
    ) -> None:
        handler.on_subscription_created(
            mobile_subscription('s1', tenant_uuid=MASTER_TENANT)
        )

        broker.publish('call_push_notification', user_event(USER_1, OTHER_TENANT))

        assert delivered_uuids(hook_runner) == ['s1']

    def test_event_for_several_users_delivered_to_each_of_them(
        self,
        handler: SubscriptionBusEventHandler,
        broker: BrokerStub,
        hook_runner: Mock,
    ) -> None:
        handler.on_subscription_created(mobile_subscription('s1', user_uuid=USER_1))
        handler.on_subscription_created(mobile_subscription('s2', user_uuid=USER_2))
        handler.on_subscription_created(mobile_subscription('s3', user_uuid=USER_3))

        broker.publish(
            'chatd_user_room_message_created',
            {
                'tenant_uuid': TENANT,
                f'user_uuid:{USER_1}': True,
                f'user_uuid:{USER_2}': True,
            },
        )

        assert sorted(delivered_uuids(hook_runner)) == ['s1', 's2']
