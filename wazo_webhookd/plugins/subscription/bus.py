# Copyright 2017-2026 The Wazo Authors  (see the AUTHORS file)
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable
from functools import partial
from threading import Lock
from typing import TYPE_CHECKING, Any

import kombu.exceptions

from wazo_webhookd.auth import master_tenant_uuid

from .celery_tasks import hook_runner_task
from .schema import subscription_schema

if TYPE_CHECKING:
    from importlib.metadata import EntryPoint

    from stevedore.extension import Extension
    from stevedore.named import NamedExtensionManager

    from ...bus import BusConsumer
    from ...database.models import Subscription
    from ...types import WebhookdConfigDict
    from .service import SubscriptionService


logger = logging.getLogger(__name__)


SubscriptionHeaders = dict[str, Any]
SubscriptionCallback = Callable[[dict[str, Any]], None]
Unbind = Callable[[], None]


def _binding_uuid() -> dict[str, str]:
    # Workaround for wazo-bus: it keeps two bindings with the same arguments
    # as two entries while RabbitMQ holds them as one, so unbinding one
    # deletes the other at the broker. A unique argument, which RabbitMQ does
    # not match on, keeps them apart. Remove once wazo-bus handles it.
    return {'x-binding-uuid': str(uuid.uuid4())}


class _DedicatedBindings:
    """Binds each subscription event on its own at the broker."""

    def __init__(self, bus_consumer: BusConsumer) -> None:
        self._bus_consumer = bus_consumer

    def bind(
        self,
        event_name: str,
        handler: SubscriptionCallback,
        headers: SubscriptionHeaders,
    ) -> Unbind:
        self._bus_consumer.subscribe(
            event_name, handler, headers=headers | _binding_uuid()
        )
        return partial(self._bus_consumer.unsubscribe, event_name, handler)


class SubscriptionBusEventHandler:
    def __init__(
        self,
        bus_consumer: BusConsumer,
        config: WebhookdConfigDict,
        service_manager: NamedExtensionManager,
        subscription_service: SubscriptionService,
    ) -> None:
        self._dedicated = _DedicatedBindings(bus_consumer)
        self._registrations: dict[str, list[Unbind]] = {}
        self._lock = Lock()
        self._config = config
        self._service = subscription_service
        self._service.pubsub.subscribe('created', self.on_subscription_created)
        self._service.pubsub.subscribe('updated', self.on_subscription_updated)
        self._service.pubsub.subscribe('deleted', self.on_subscription_deleted)
        self._service_manager = service_manager

    def subscribe(self) -> None:
        for subscription in self._service.list():
            self._register(subscription)

    def on_subscription_created(self, subscription: Subscription) -> None:
        self._register(subscription)

    def on_subscription_updated(self, subscription: Subscription) -> None:
        self._register(subscription)

    def on_subscription_deleted(self, subscription: Subscription) -> None:
        self._unregister(subscription)

    @staticmethod
    def _build_headers(subscription: Subscription) -> SubscriptionHeaders:
        headers: SubscriptionHeaders = {
            'x-subscription': str(subscription.uuid),
        }
        user_uuid = subscription.events_user_uuid
        wazo_uuid = subscription.events_wazo_uuid
        tenant_uuid = subscription.owner_tenant_uuid

        if tenant_uuid != master_tenant_uuid:
            headers.update(tenant_uuid=str(tenant_uuid))
        if user_uuid:
            headers.update({f'user_uuid:{user_uuid}': True})
        if wazo_uuid:
            headers.update(origin_uuid=str(wazo_uuid))
        return headers

    def _register(self, subscription: Subscription) -> None:
        callback = partial(self._callback, subscription_schema.dump(subscription))
        headers = self._build_headers(subscription)
        with self._lock:
            unbinds = [
                self._dedicated.bind(
                    event, callback, self._handle_tenant_events(event, headers)
                )
                for event in subscription.events
            ]
            previous = self._registrations.get(subscription.uuid, [])
            self._registrations[subscription.uuid] = unbinds
            # Unbind the previous registration only once the new one is bound,
            # so an event dispatched during an update is not lost
            for unbind in previous:
                unbind()

    def _unregister(self, subscription: Subscription) -> None:
        with self._lock:
            for unbind in self._registrations.pop(subscription.uuid, []):
                unbind()

    def _callback(self, subscription: Subscription, payload: dict[str, Any]) -> None:
        try:
            service: Extension = self._service_manager[subscription['service']]
        except KeyError:
            logger.error(
                '%s: no such service plugin. Subscription "%s" disabled',
                subscription['service'],
                subscription['name'],
            )
            return

        try:
            hook_uuid = str(uuid.uuid4())

            entry_point: EntryPoint = service.entry_point
            entry_point_name = f'{entry_point.module}:{entry_point.attr}'

            task_args = (
                hook_uuid,
                entry_point_name,
                dict(self._config),
                subscription,
                payload,
            )
            hook_runner_task.delay(*task_args)
        except kombu.exceptions.OperationalError:
            # NOTE(sileht): That's not perfect in real life, because if celery
            # lose the connection, we have a good chance that our bus lose it
            # too. Anyway, we can requeue it, in case of our bus is faster to
            # reconnect, we are fine. Otherwise, we have an exception because of
            # disconnection and our bus will get this message again on
            # reconnection.
            raise
        except Exception:
            # NOTE(sileht): If we have a programming error, don't retry forever
            raise

    def _handle_tenant_events(
        self, event_name: str, headers: SubscriptionHeaders
    ) -> SubscriptionHeaders:
        match event_name:
            case "global_voicemail_message_created":
                updated_headers = headers.copy()
                for key in headers.keys():
                    if key.startswith("user_uuid:"):
                        updated_headers.pop(key, None)
                updated_headers.update({"user_uuid:*": True})
                return updated_headers
            case _:
                return headers
