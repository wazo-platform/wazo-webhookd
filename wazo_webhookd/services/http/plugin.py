# Copyright 2017-2026 The Wazo Authors  (see the AUTHORS file)
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import ipaddress
import json
import socket
from email.message import Message
from typing import TYPE_CHECKING, NamedTuple

import requests
from celery import Task
from jinja2.sandbox import SandboxedEnvironment
from requests.adapters import HTTPAdapter
from requests.utils import select_proxy
from urllib3.connection import HTTPConnection, HTTPSConnection
from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool
from urllib3.exceptions import (
    ConnectTimeoutError,
    LocationParseError,
    NewConnectionError,
)
from urllib3.util import connection, parse_url

from wazo_webhookd.services.helpers import (
    HookExpectedError,
    RequestDetailsDict,
    requests_automatic_detail,
    requests_automatic_hook_retry,
)

if TYPE_CHECKING:
    from ...config import WebhookdConfigDict
    from ...database.models import Subscription
    from ...types import ServicePluginDependencyDict


class RequestTimeouts(NamedTuple):
    """Timeouts for requests in seconds."""

    connect: int
    read: int


REQUEST_TIMEOUTS = RequestTimeouts(connect=5, read=15)


def parse_content_type(content_type: str) -> tuple[str, dict[str, str]]:
    """
    https://developer.mozilla.org/en-US/docs/Web/HTTP/Reference/Headers/Content-Type
    """
    msg = Message()
    msg['content-type'] = content_type
    media_type = msg.get_content_type()
    if _params := msg.get_params():
        params = {
            key.lower(): value
            for key, value in _params
            if key.lower() != media_type.lower() and value
        }
    else:
        params = {}
    return (media_type, params)


class BlockedCallbackHost(Exception):
    def __init__(self, url: str) -> None:
        self.url = url
        super().__init__(url)


class BlockedAddress(Exception):
    pass


def address_is_blocked(address: str | int) -> bool:
    ip = ipaddress.ip_address(address)
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return not ip.is_global


def resolve_checked(host: str) -> list[str]:
    answers = socket.getaddrinfo(host, None)
    addresses = list(dict.fromkeys(str(answer[4][0]) for answer in answers))
    if any(address_is_blocked(address) for address in addresses):
        raise BlockedAddress(host)
    return addresses


class CheckedHTTPConnection(HTTPConnection):
    # overrides urllib3 1.26 private HTTPConnection._new_conn: revisit on urllib3 2.x
    def _new_conn(self):
        host = self._dns_host.strip('[]')
        try:
            addresses = resolve_checked(host)
        except UnicodeError:
            raise LocationParseError(f"'{host}', label empty or too long")
        except socket.gaierror as e:
            raise NewConnectionError(self, f'Failed to resolve "{host}": {e}')

        error: Exception = NewConnectionError(self, f'"{host}" has no address')
        for address in addresses:
            try:
                return connection.create_connection(
                    (address, self.port),
                    self.timeout,
                    source_address=self.source_address,
                    socket_options=self.socket_options,
                )
            except TimeoutError:
                error = ConnectTimeoutError(
                    self,
                    f'Connection to {self.host} timed out. '
                    f'(connect timeout={self.timeout})',
                )
            except OSError as e:
                error = NewConnectionError(
                    self, f'Failed to establish a new connection: {e}'
                )
        raise error


class CheckedHTTPSConnection(CheckedHTTPConnection, HTTPSConnection):
    pass


class CheckedHTTPConnectionPool(HTTPConnectionPool):
    ConnectionCls = CheckedHTTPConnection


class CheckedHTTPSConnectionPool(HTTPSConnectionPool):
    ConnectionCls = CheckedHTTPSConnection


class BlockedHostGuardAdapter(HTTPAdapter):
    def init_poolmanager(self, *args, **kwargs):
        super().init_poolmanager(*args, **kwargs)
        self.poolmanager.pool_classes_by_scheme = {
            'http': CheckedHTTPConnectionPool,
            'https': CheckedHTTPSConnectionPool,
        }

    def send(
        self, request, stream=False, timeout=None, verify=True, cert=None, proxies=None
    ):
        proxied = select_proxy(request.url, proxies)
        # the proxy resolves the host again: its egress rules bound what it reaches
        if proxied and Service.url_targets_blocked_host(request.url):
            raise BlockedCallbackHost(request.url)
        try:
            return super().send(request, stream, timeout, verify, cert, proxies)
        except BlockedAddress:
            raise BlockedCallbackHost(request.url)


def build_content_type_header(mimetype: str, options: dict[str, str]) -> str:
    content_type_options = "; ".join(map("=".join, options.items()))
    return f"{mimetype}; {content_type_options}" if content_type_options else mimetype


class Service:
    def load(self, dependencies: ServicePluginDependencyDict):
        pass

    @classmethod
    def run(
        cls, task: Task, config: WebhookdConfigDict, subscription: Subscription, event
    ) -> RequestDetailsDict | None:
        options = subscription['config']
        headers = {}
        values = {
            'event_name': event['name'],
            'event': event['data'],
            'wazo_uuid': event['origin_uuid'],
        }

        url = SandboxedEnvironment().from_string(options['url']).render(values)

        body = options.get('body')

        if body:
            content_type = options.get('content_type', 'text/plain')
            ct_mimetype, ct_options = parse_content_type(content_type)
            ct_options.setdefault('charset', 'utf-8')
            _data = SandboxedEnvironment().from_string(body).render(values)
        else:
            ct_mimetype = 'application/json'
            ct_options = {'charset': 'utf-8'}
            _data = json.dumps(event['data'])

        data = _data.encode(ct_options['charset'])

        headers['Content-Type'] = build_content_type_header(ct_mimetype, ct_options)

        verify = options.get('verify_certificate')
        if verify:
            verify = True if verify == 'true' else verify
            verify = False if verify == 'false' else verify

        try:
            with requests_automatic_hook_retry(task), requests.Session() as session:
                if subscription['owner_user_uuid']:
                    guard = BlockedHostGuardAdapter()
                    session.mount('http://', guard)
                    session.mount('https://', guard)
                with session.request(
                    options['method'],
                    url,
                    data=data,
                    verify=verify,
                    headers=headers,
                    timeout=REQUEST_TIMEOUTS,
                ) as r:
                    r.raise_for_status()  # type: ignore
                    return requests_automatic_detail(r)
        except BlockedCallbackHost as e:
            # user callbacks must not reach the stack's own or private networks
            raise HookExpectedError(
                {
                    'error': f'request to "{e.url}" refused, '
                    'its host is not a public address'
                }
            )

    @staticmethod
    def url_targets_blocked_host(url: str) -> bool:
        try:
            host = parse_url(url).host
        except LocationParseError:
            return False
        if not host:
            return False
        if host.startswith('[') and host.endswith(']'):
            host = host[1:-1]
        try:
            resolve_checked(host)
        except BlockedAddress:
            return True
        except (socket.gaierror, UnicodeError):
            return False
        return False
