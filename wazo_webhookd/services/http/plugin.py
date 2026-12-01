# Copyright 2017-2026 The Wazo Authors  (see the AUTHORS file)
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import ipaddress
import json
import logging
import socket
from email.message import Message
from typing import TYPE_CHECKING, NamedTuple

import requests
from celery import Task
from jinja2.sandbox import SandboxedEnvironment
from requests.adapters import HTTPAdapter
from urllib3.exceptions import LocationParseError
from urllib3.util import parse_url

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


class BlockedHostGuardAdapter(HTTPAdapter):
    def send(self, request, *args, **kwargs):
        if Service.url_targets_blocked_host(request.url):
            raise BlockedCallbackHost(request.url)
        return super().send(request, *args, **kwargs)


def address_is_blocked(address: str | int) -> bool:
    ip = ipaddress.ip_address(address)
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_loopback or ip.is_unspecified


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
            # some services only listen on loopback and should not be accessible to users
            logger.warning(
                'Rejecting callback from user "%s" to url "%s": request to "%s" refused, '
                'its host is a loopback or unspecified address',
                subscription['owner_user_uuid'],
                url,
                e.url,
            )
            raise HookExpectedError(
                {
                    'error': f'request to "{e.url}" refused, '
                    'its host is a loopback or unspecified address'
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
            answers = socket.getaddrinfo(host, None)
        except (socket.gaierror, UnicodeError):
            return False
        return any(address_is_blocked(answer[4][0]) for answer in answers)
