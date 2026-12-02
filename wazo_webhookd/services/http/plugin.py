# Copyright 2017-2026 The Wazo Authors  (see the AUTHORS file)
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import ipaddress
import json
import logging
import socket
from collections.abc import Iterable
from email.message import Message
from functools import partial
from typing import TYPE_CHECKING, NamedTuple

import netifaces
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

logger = logging.getLogger(__name__)


class RequestTimeouts(NamedTuple):
    """Timeouts for requests in seconds."""

    connect: int
    read: int


REQUEST_TIMEOUTS = RequestTimeouts(connect=5, read=15)

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network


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


class AllowedHosts:
    def __init__(self, entries: Iterable[str]) -> None:
        self._networks: list[IPNetwork] = []
        self._names: set[str] = set()
        for entry in entries:
            try:
                self._networks.append(ipaddress.ip_network(entry))
            except ValueError:
                self._names.add(_normalized_name(entry))

    @classmethod
    def from_config(cls, config: WebhookdConfigDict) -> AllowedHosts:
        # tasks queued before 26.12 carry a config without this key
        return cls(config.get('http_callback_allowed_hosts', []))

    def allows_name(self, host: str) -> bool:
        return _normalized_name(host) in self._names

    def allows_address(self, ip: IPAddress) -> bool:
        return any(ip in network for network in self._networks)

    def warn_unreadable_entries(self) -> None:
        for name in sorted(self._names):
            if '/' in name or ':' in name:
                logger.warning(
                    'http_callback_allowed_hosts: "%s" is neither an IP address, '
                    'a CIDR range nor a host name; it will never match',
                    name,
                )


def _normalized_name(name: str) -> str:
    return name.lower().rstrip('.')


def address_is_blocked(address: str | int, allowed_hosts: AllowedHosts) -> bool:
    ip = ipaddress.ip_address(address)
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    if allowed_hosts.allows_address(ip):
        return False
    if not ip.is_global:
        return True
    # the stack reaches its own addresses locally, behind no firewall
    return ip in own_addresses()


def own_addresses() -> set[IPAddress]:
    addresses: set[IPAddress] = set()
    for interface in netifaces.interfaces():
        entries = netifaces.ifaddresses(interface)
        for family in (netifaces.AF_INET, netifaces.AF_INET6):
            for entry in entries.get(family, []):
                address = entry['addr'].split('%')[0]
                addresses.add(ipaddress.ip_address(address))
    return addresses


def resolve_checked(host: str, allowed_hosts: AllowedHosts) -> list[str]:
    answers = socket.getaddrinfo(host, None)
    addresses = list(dict.fromkeys(str(answer[4][0]) for answer in answers))
    if allowed_hosts.allows_name(host):
        return addresses
    if any(address_is_blocked(address, allowed_hosts) for address in addresses):
        raise BlockedAddress(host)
    return addresses


class CheckedHTTPConnection(HTTPConnection):
    def __init__(self, *args, allowed_hosts: AllowedHosts, **kwargs) -> None:
        self.allowed_hosts = allowed_hosts
        super().__init__(*args, **kwargs)

    # overrides urllib3 1.26 private HTTPConnection._new_conn: revisit on urllib3 2.x
    def _new_conn(self):
        host = self._dns_host.strip('[]')
        try:
            addresses = resolve_checked(host, self.allowed_hosts)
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
    def __init__(self, allowed_hosts: AllowedHosts) -> None:
        self.allowed_hosts = allowed_hosts
        super().__init__()

    def init_poolmanager(self, *args, **kwargs):
        super().init_poolmanager(*args, **kwargs)
        # urllib3 pools pass their extra keyword arguments to the connection
        self.poolmanager.pool_classes_by_scheme = {
            'http': partial(
                CheckedHTTPConnectionPool, allowed_hosts=self.allowed_hosts
            ),
            'https': partial(
                CheckedHTTPSConnectionPool, allowed_hosts=self.allowed_hosts
            ),
        }

    def send(
        self, request, stream=False, timeout=None, verify=True, cert=None, proxies=None
    ):
        proxied = select_proxy(request.url, proxies)
        # the proxy resolves the host again: its egress rules bound what it reaches
        if proxied and Service.url_targets_blocked_host(
            request.url, self.allowed_hosts
        ):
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
                guard = BlockedHostGuardAdapter(AllowedHosts.from_config(config))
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
            # only the hosts the operator lists may reach the stack's own or private networks
            raise HookExpectedError(
                {
                    'error': f'request to "{e.url}" refused, '
                    'its host is not a public address'
                }
            )

    @staticmethod
    def url_targets_blocked_host(url: str, allowed_hosts: AllowedHosts) -> bool:
        try:
            host = parse_url(url).host
        except LocationParseError:
            return False
        if not host:
            return False
        if host.startswith('[') and host.endswith(']'):
            host = host[1:-1]
        # trusted without a lookup: behind a proxy, webhookd may not resolve internal names
        if allowed_hosts.allows_name(host):
            return False
        try:
            resolve_checked(host, allowed_hosts)
        except BlockedAddress:
            return True
        except (socket.gaierror, UnicodeError):
            return False
        return False
