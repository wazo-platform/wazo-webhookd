# Copyright 2025-2026 The Wazo Authors  (see the AUTHORS file)
# SPDX-License-Identifier: GPL-3.0-or-later

import http.client
import io
import ipaddress
import re
import socket
import ssl
from typing import cast
from unittest.mock import Mock, patch

import netifaces
import pytest
from urllib3.connectionpool import HTTPConnectionPool
from urllib3.exceptions import LocationParseError

from wazo_webhookd.types import WebhookdConfigDict

from ...helpers import HookExpectedError, HookRetry
from ..plugin import (
    AllowedHosts,
    Service,
    address_is_blocked,
    build_content_type_header,
    own_addresses,
    parse_content_type,
)


def test_build_content_type_header_with_single_option():
    mimetype = 'application/json'
    options = {'charset': 'utf-8'}

    result = build_content_type_header(mimetype, options)

    assert result == 'application/json; charset=utf-8'


def test_build_content_type_header_with_multiple_options():
    mimetype = 'multipart/form-data'
    options = {
        'charset': 'utf-8',
        'boundary': 'test-boundary-123',
        'version': '1.0',
    }

    result = build_content_type_header(mimetype, options)

    assert result == (
        'multipart/form-data; charset=utf-8; boundary=test-boundary-123; version=1.0'
    )


def test_build_content_type_header_with_empty_options():
    mimetype = 'text/plain'
    options: dict[str, str] = {}

    result = build_content_type_header(mimetype, options)

    assert result == 'text/plain'


CONTENT_TYPES = [
    # with charset
    (
        'text/html; charset=utf-8',
        ('text/html', {'charset': 'utf-8'}),
    ),
    # with boundary
    (
        'multipart/form-data; boundary=ExampleBoundaryString',
        ('multipart/form-data', {'boundary': 'ExampleBoundaryString'}),
    ),
    # weird casing
    (
        'TEXT/html; CHarSeT=utf-8',
        ('text/html', {'charset': 'utf-8'}),
    ),
    # multiple parameters
    (
        'multipart/form-data; boundary=ExampleBoundaryString; charset=utf-8',
        (
            'multipart/form-data',
            {'boundary': 'ExampleBoundaryString', 'charset': 'utf-8'},
        ),
    ),
    # valueless parameters are ignored
    (
        'text/html; charset',
        ('text/html', {}),
    ),
]


@pytest.mark.parametrize('header,expected', CONTENT_TYPES)
def test_parse_content_type(header, expected):
    expected_content_type, expected_params = expected
    content_type, params = parse_content_type(header)
    assert content_type == expected_content_type
    assert params == expected_params


GETADDRINFO = 'wazo_webhookd.services.http.plugin.socket.getaddrinfo'
CREATE_CONNECTION = 'wazo_webhookd.services.http.plugin.connection.create_connection'
TLS_WRAP = 'urllib3.connection.ssl_wrap_socket'
NOTHING_ALLOWED = AllowedHosts([])
USER_UUID = '00000000-0000-4000-8000-000000000001'
WAZO_UUID = '00000000-0000-4000-8000-000000000002'
BLOCKED_HOSTS = [
    ('http://0.0.0.0:8668/x', '0.0.0.0', ['0.0.0.0']),
    ('http://127.0.0.1/', '127.0.0.1', ['127.0.0.1']),
    ('http://127.0.0.2/', '127.0.0.2', ['127.0.0.2']),
    ('http://127.1/', '127.1', ['127.0.0.1']),
    ('http://[::1]/', '::1', ['::1']),
    ('http://[::ffff:127.0.0.1]/', '::ffff:127.0.0.1', ['::ffff:127.0.0.1']),
    ('http://[::ffff:0.0.0.0]/', '::ffff:0.0.0.0', ['::ffff:0.0.0.0']),
    ('http://[::]/', '::', ['::']),
    ('http://localhost/', 'localhost', ['127.0.0.1', '::1']),
    ('http://169.254.169.254/', '169.254.169.254', ['169.254.169.254']),
    ('http://10.0.0.1/', '10.0.0.1', ['10.0.0.1']),
    ('http://172.16.0.1/', '172.16.0.1', ['172.16.0.1']),
    ('http://192.168.1.1/', '192.168.1.1', ['192.168.1.1']),
    ('http://100.64.0.1/', '100.64.0.1', ['100.64.0.1']),
    ('http://[fe80::1]/', 'fe80::1', ['fe80::1']),
    ('http://[fd00::1]/', 'fd00::1', ['fd00::1']),
    ('http://[::ffff:10.0.0.1]/', '::ffff:10.0.0.1', ['::ffff:10.0.0.1']),
]
ALLOWED_HOSTS = [
    ('http://example.com/', 'example.com', ['8.8.8.8']),
    ('http://example.com/', 'example.com', ['2606:4700::1111']),
    ('http://example.com/', 'example.com', ['::ffff:8.8.8.8']),
]
PUBLIC_ANSWERS = {
    'example.com': ['8.8.8.8', '2606:4700::1111', '::ffff:8.8.8.8'],
    'other.example.com': ['8.8.4.4'],
}
REFUSED_ANSWERS = {
    '0.0.0.0': ['0.0.0.0'],
    '127.0.0.1': ['127.0.0.1'],
    '169.254.169.254': ['169.254.169.254'],
    '10.0.0.1': ['10.0.0.1'],
}


def _answer(addresses):
    answer: list[tuple] = []
    for address in addresses:
        if ':' in address:
            answer.append(
                (socket.AF_INET6, socket.SOCK_STREAM, 6, '', (address, 0, 0, 0))
            )
        else:
            answer.append((socket.AF_INET, socket.SOCK_STREAM, 6, '', (address, 0)))
    return answer


def _resolver(answers):
    def getaddrinfo(host, port, *args, **kwargs):
        if host not in answers:
            raise socket.gaierror(socket.EAI_NONAME, 'Name or service not known')
        return _answer(answers[host])

    return getaddrinfo


@pytest.fixture
def resolve():
    with patch(
        GETADDRINFO,
        side_effect=_resolver({**PUBLIC_ANSWERS, **REFUSED_ANSWERS}),
    ) as getaddrinfo:
        yield getaddrinfo


def _http_response(method, status_code, location):
    lines = [
        f'HTTP/1.1 {status_code} Canned',
        'Content-Type: text/plain; charset=utf-8',
        'Content-Length: 4',
    ]
    if location is not None:
        lines.append(f'Location: {location}')
    raw = '\r\n'.join(lines) + '\r\n\r\nsent'
    sock = Mock()
    sock.makefile.return_value = io.BytesIO(raw.encode())
    response = http.client.HTTPResponse(sock, method=method)
    response.begin()
    return response


def _pool_url(pool, path):
    default_port = {'http': 80, 'https': 443}[pool.scheme]
    port = '' if pool.port == default_port else f':{pool.port}'
    return f'{pool.scheme}://{pool.host}{port}{path}'


@pytest.fixture
def connect():
    with patch(CREATE_CONNECTION, return_value=Mock()) as create_connection:
        yield create_connection


def _connected(connect):
    return [call.args[0] for call in connect.call_args_list]


@pytest.fixture
def network(connect):
    routes: dict[str, tuple[int, str | None]] = {}
    sent: list[str] = []

    def make_request(pool, conn, method, url, **kwargs):
        conn.connect()
        conn.close()
        full_url = _pool_url(pool, url)
        sent.append(full_url)
        status_code, location = routes.get(full_url, (200, None))
        return _http_response(method, status_code, location)

    with patch.object(
        HTTPConnectionPool, '_make_request', autospec=True, side_effect=make_request
    ):
        yield routes, sent


def _subscription(url, owner_user_uuid=USER_UUID, method='post'):
    return {
        'owner_user_uuid': owner_user_uuid,
        'config': {'url': url, 'method': method},
    }


def _run(subscription, allowed_hosts=()):
    config = cast(
        WebhookdConfigDict, {'http_callback_allowed_hosts': list(allowed_hosts)}
    )
    event = {'name': 'trigger', 'data': {}, 'origin_uuid': WAZO_UUID}
    return Service.run(Mock(), config, subscription, event)


@pytest.mark.parametrize('url,host,addresses', BLOCKED_HOSTS)
def test_url_targets_blocked_host(url, host, addresses):
    with patch(
        GETADDRINFO,
        return_value=_answer(addresses),
    ) as getaddrinfo:
        assert Service.url_targets_blocked_host(url, NOTHING_ALLOWED) is True
    getaddrinfo.assert_called_once_with(host, None)


@pytest.mark.parametrize('url,host,addresses', ALLOWED_HOSTS)
def test_url_targets_allowed_host(url, host, addresses):
    with patch(
        GETADDRINFO,
        return_value=_answer(addresses),
    ) as getaddrinfo:
        assert Service.url_targets_blocked_host(url, NOTHING_ALLOWED) is False
    getaddrinfo.assert_called_once_with(host, None)


@pytest.mark.parametrize(
    'addresses',
    [
        ['8.8.8.8', '10.0.0.1'],
        ['8.8.8.8', '127.0.0.1'],
        ['10.0.0.1', '8.8.8.8'],
        ['8.8.8.8', '169.254.169.254', '8.8.4.4'],
    ],
)
def test_multi_record_with_one_non_public_record_is_blocked(addresses):
    with patch(
        GETADDRINFO,
        return_value=_answer(addresses),
    ):
        assert (
            Service.url_targets_blocked_host('http://example.com/', NOTHING_ALLOWED)
            is True
        )


@pytest.mark.parametrize(
    'address', ['::ffff:10.0.0.1', '::ffff:169.254.169.254', '::ffff:127.0.0.1']
)
def test_ipv4_mapped_is_unwrapped(address):
    with (
        patch.object(ipaddress.IPv6Address, 'is_global', True),
        patch(
            GETADDRINFO,
            return_value=_answer([address]),
        ),
    ):
        assert (
            Service.url_targets_blocked_host('http://example.com/', NOTHING_ALLOWED)
            is True
        )


@pytest.mark.parametrize(
    'url', ['http://[::1/', 'http://a:b:c/', 'http://example.com:99999999/']
)
def test_unparsable_url_is_not_blocked(url):
    with patch(GETADDRINFO) as getaddrinfo:
        assert Service.url_targets_blocked_host(url, NOTHING_ALLOWED) is False
    getaddrinfo.assert_not_called()


@pytest.mark.parametrize('url', ['http:///x', '/relative', ''])
def test_url_without_host_is_not_blocked(url):
    with patch(GETADDRINFO) as getaddrinfo:
        assert Service.url_targets_blocked_host(url, NOTHING_ALLOWED) is False
    getaddrinfo.assert_not_called()


@pytest.mark.parametrize(
    'url',
    ['http://169.254.169.254/', 'http://0.0.0.0:8668/x', 'https://127.0.0.1/x'],
)
def test_user_callback_to_blocked_host_is_dropped(url, resolve, network):
    _, sent = network

    with pytest.raises(HookExpectedError) as refused:
        _run(_subscription(url))

    assert refused.value.detail == {
        'error': f'request to "{url}" refused, its host is not a public address'
    }
    assert sent == []


@pytest.mark.parametrize(
    'url',
    [
        'http://127.0.0.1:80\\@example.com/',
        ' http://127.0.0.1/',
        '\thttp://127.0.0.1/',
    ],
)
def test_prepared_url_is_checked(url, resolve, network):
    _, sent = network

    with pytest.raises(HookExpectedError):
        _run(_subscription(url))

    assert sent == []


def test_prepared_url_host_is_the_one_urllib3_connects_to(resolve, network):
    _, sent = network

    result = _run(_subscription('http://example.com\\@127.0.0.1/'))

    resolve.assert_called_once_with('example.com', None)
    assert sent == ['http://example.com/%5C@127.0.0.1/']
    assert result is not None


def _refused_url(refused):
    match = re.fullmatch(
        r'request to "(.*)" refused, its host is not a public address',
        refused.value.detail['error'],
    )
    assert match
    return match.group(1)


REFUSED_LOCATIONS = [
    'http://0.0.0.0:9300/',
    '//127.0.0.1/',
    'http://example.com\\@127.0.0.1/',
    '//example.com\\@127.0.0.1/',
    'https://127.0.0.1/',
    'http://169.254.169.254/latest/meta-data/',
    'http://10.0.0.1/',
]


@pytest.mark.parametrize('status_code', [302, 307])
@pytest.mark.parametrize('location', REFUSED_LOCATIONS)
def test_redirect_to_blocked_host_is_not_followed(
    location, status_code, resolve, network
):
    routes, sent = network
    routes['http://example.com/hook'] = (status_code, location)

    with pytest.raises(HookExpectedError) as refused:
        _run(_subscription('http://example.com/hook'))

    assert sent == ['http://example.com/hook']
    refused_url = _refused_url(refused)
    assert refused_url != 'http://example.com/hook'
    assert Service.url_targets_blocked_host(refused_url, NOTHING_ALLOWED) is True


def test_redirect_refused_at_second_hop_is_not_followed(resolve, network):
    routes, sent = network
    routes['http://example.com/hook'] = (302, 'http://other.example.com/next')
    routes['http://other.example.com/next'] = (307, 'http://0.0.0.0:9300/')

    with pytest.raises(HookExpectedError) as refused:
        _run(_subscription('http://example.com/hook'))

    assert sent == ['http://example.com/hook', 'http://other.example.com/next']
    assert _refused_url(refused) == 'http://0.0.0.0:9300/'


def test_redirect_to_allowed_target_is_followed(resolve, network):
    routes, sent = network
    routes['http://example.com/hook'] = (302, '/next')

    result = _run(_subscription('http://example.com/hook'))

    assert sent == ['http://example.com/hook', 'http://example.com/next']
    assert result is not None
    assert result['request_url'] == 'http://example.com/next'
    assert result['response_body'] == 'sent'


def test_user_callback_to_public_host_is_sent(resolve, network):
    _, sent = network

    result = _run(_subscription('http://example.com/hook'))

    assert sent == ['http://example.com/hook']
    assert result is not None
    assert result['response_status_code'] == 200


def test_subscription_without_owner_user_is_checked_too(resolve, network):
    routes, sent = network
    routes['http://example.com/hook'] = (302, 'http://127.0.0.1/')

    with pytest.raises(HookExpectedError):
        _run(_subscription('http://0.0.0.0:8668/x', owner_user_uuid=None))
    with pytest.raises(HookExpectedError):
        _run(_subscription('http://example.com/hook', owner_user_uuid=None))

    assert sent == ['http://example.com/hook']


def test_task_queued_without_allowed_hosts_is_still_checked(resolve, network):
    _, sent = network
    config = cast(WebhookdConfigDict, {})
    event = {'name': 'trigger', 'data': {}, 'origin_uuid': WAZO_UUID}

    with pytest.raises(HookExpectedError):
        Service.run(Mock(), config, _subscription('http://127.0.0.1/x'), event)
    result = Service.run(
        Mock(), config, _subscription('http://example.com/hook'), event
    )

    assert sent == ['http://example.com/hook']
    assert result is not None


def test_unresolved_host_is_retried(resolve, connect, network):
    _, sent = network

    with pytest.raises(HookRetry):
        _run(_subscription('http://unknown.example.com/hook'))

    resolve.assert_called_once_with('unknown.example.com', None)
    assert _connected(connect) == []
    assert sent == []


def test_host_refused_by_idna_codec_is_an_error_not_a_retry():
    host = 'a' * 64 + '.example.com'

    with patch(GETADDRINFO, wraps=socket.getaddrinfo) as getaddrinfo:
        with pytest.raises(LocationParseError):
            _run(_subscription(f'http://{host}/hook'))

    getaddrinfo.assert_called_once_with(host, None)


def _rebinding_resolver(host, *addresses):
    answers = iter(addresses)

    def getaddrinfo(name, port, *args, **kwargs):
        if name != host:
            raise socket.gaierror(socket.EAI_NONAME, 'Name or service not known')
        return _answer([next(answers)])

    return getaddrinfo


def test_connection_goes_to_the_checked_address(connect, network):
    _, sent = network
    rebinding = _rebinding_resolver('example.com', '8.8.8.8', '127.0.0.1')

    with patch(GETADDRINFO, side_effect=rebinding) as getaddrinfo:
        _run(_subscription('http://example.com/hook'))

    getaddrinfo.assert_called_once_with('example.com', None)
    assert _connected(connect) == [('8.8.8.8', 80)]
    assert sent == ['http://example.com/hook']


def test_redirect_hop_goes_to_its_checked_address(connect, network):
    routes, sent = network
    routes['http://example.com/hook'] = (302, 'http://other.example.com/next')
    answers = {
        'example.com': iter(['8.8.8.8']),
        'other.example.com': iter(['8.8.4.4', '127.0.0.1']),
    }

    def getaddrinfo(name, port, *args, **kwargs):
        return _answer([next(answers[name])])

    with patch(GETADDRINFO, side_effect=getaddrinfo):
        _run(_subscription('http://example.com/hook'))

    assert _connected(connect) == [('8.8.8.8', 80), ('8.8.4.4', 80)]
    assert sent == ['http://example.com/hook', 'http://other.example.com/next']


def test_next_checked_address_is_tried_when_one_is_unreachable(
    resolve, connect, network
):
    _, sent = network
    connect.side_effect = [OSError('unreachable'), Mock()]

    _run(_subscription('http://example.com/hook'))

    assert _connected(connect) == [('8.8.8.8', 80), ('2606:4700::1111', 80)]
    assert sent == ['http://example.com/hook']


def test_https_verifies_the_host_name_on_the_checked_address(resolve, connect):
    with patch(TLS_WRAP, side_effect=ssl.SSLError('stop')) as tls_wrap:
        with pytest.raises(HookRetry):
            _run(_subscription('https://example.com/hook'))

    assert _connected(connect) == [('8.8.8.8', 443)]
    assert tls_wrap.call_args.kwargs['server_hostname'] == 'example.com'
    assert tls_wrap.call_args.kwargs['ssl_context'].verify_mode == ssl.CERT_REQUIRED


def test_proxied_request_connects_to_the_proxy(resolve, connect, network, monkeypatch):
    for name in ('NO_PROXY', 'no_proxy', 'HTTP_PROXY'):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv('http_proxy', 'http://proxy.example.com:3128')

    _run(_subscription('http://example.com/hook'))
    with pytest.raises(HookExpectedError):
        _run(_subscription('http://127.0.0.1/hook'))

    assert _connected(connect) == [('proxy.example.com', 3128)]


LAN_ANSWERS = {
    'lan.example.com': ['10.0.0.5'],
    'crm.example.internal': ['127.0.0.1'],
    'other.lan.example.com': ['10.0.1.5'],
}


@pytest.fixture
def resolve_lan():
    answers = {**PUBLIC_ANSWERS, **REFUSED_ANSWERS, **LAN_ANSWERS}
    with patch(GETADDRINFO, side_effect=_resolver(answers)) as getaddrinfo:
        yield getaddrinfo


@pytest.mark.parametrize(
    'entries,expected',
    [
        (['10.0.0.0/24'], True),
        (['10.0.0.5'], True),
        (['10.0.0.5/32'], True),
        (['::ffff:10.0.0.5/128'], False),
        (['10.0.1.0/24'], False),
        (['10.0.0.0/33'], False),
        (['10.0.0.1/24'], False),
        ([], False),
    ],
)
def test_allowed_hosts_matches_addresses_in_listed_ranges(entries, expected):
    allowed_hosts = AllowedHosts(entries)

    assert allowed_hosts.allows_address(ipaddress.ip_address('10.0.0.5')) is expected


@pytest.mark.parametrize(
    'entry,host,expected',
    [
        ('crm.example.internal', 'crm.example.internal', True),
        ('CRM.example.internal', 'crm.example.INTERNAL.', True),
        ('crm.example.internal.', 'crm.example.internal', True),
        ('crm.example.internal', 'app.crm.example.internal', False),
        ('*.example.internal', 'crm.example.internal', False),
        ('10.0.0.0/24', '10.0.0.0/24', False),
    ],
)
def test_allowed_hosts_matches_exact_names(entry, host, expected):
    assert AllowedHosts([entry]).allows_name(host) is expected


@pytest.mark.parametrize(
    'entry,warned',
    [
        ('10.0.0.1/24', True),
        ('crm.example.internal:8080', True),
        ('http://crm.example.internal', True),
        ('[fd00::1]:8080', True),
        ('crm.example.internal', False),
        ('10.0.0.0/24', False),
        ('fd00::1', False),
    ],
)
def test_allowed_hosts_warns_about_unreadable_entries(entry, warned, caplog):
    AllowedHosts([entry]).warn_unreadable_entries()

    assert (entry.lower() in caplog.text) is warned


def test_callback_into_listed_range_connects_to_it(resolve_lan, connect, network):
    _, sent = network

    _run(_subscription('http://lan.example.com/hook'), allowed_hosts=['10.0.0.0/24'])

    assert _connected(connect) == [('10.0.0.5', 80)]
    assert sent == ['http://lan.example.com/hook']


def test_callback_to_listed_name_connects_whatever_it_resolves_to(
    resolve_lan, connect, network
):
    _, sent = network

    _run(
        _subscription('http://crm.example.internal/hook'),
        allowed_hosts=['crm.example.internal'],
    )

    assert _connected(connect) == [('127.0.0.1', 80)]
    assert sent == ['http://crm.example.internal/hook']


@pytest.mark.parametrize(
    'url',
    ['http://other.lan.example.com/hook', 'http://127.0.0.1/hook'],
)
def test_callback_outside_the_list_is_dropped(url, resolve_lan, connect, network):
    _, sent = network
    allowed_hosts = ['10.0.0.0/24', 'crm.example.internal']

    with pytest.raises(HookExpectedError):
        _run(_subscription(url), allowed_hosts=allowed_hosts)

    assert _connected(connect) == []
    assert sent == []


def test_redirect_from_listed_name_to_unlisted_host_is_not_followed(
    resolve_lan, network
):
    routes, sent = network
    routes['http://crm.example.internal/hook'] = (302, 'http://10.0.0.1/')

    with pytest.raises(HookExpectedError) as refused:
        _run(
            _subscription('http://crm.example.internal/hook'),
            allowed_hosts=['crm.example.internal'],
        )

    assert sent == ['http://crm.example.internal/hook']
    assert _refused_url(refused) == 'http://10.0.0.1/'


def test_proxied_request_to_listed_host_passes_the_precheck(
    resolve_lan, connect, network, monkeypatch
):
    for name in ('NO_PROXY', 'no_proxy', 'HTTP_PROXY'):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv('http_proxy', 'http://proxy.example.com:3128')

    _run(
        _subscription('http://crm.example.internal/hook'),
        allowed_hosts=['crm.example.internal'],
    )
    _run(_subscription('http://lan.example.com/hook'), allowed_hosts=['10.0.0.0/24'])

    resolve_lan.assert_called_once_with('lan.example.com', None)
    assert _connected(connect) == [
        ('proxy.example.com', 3128),
        ('proxy.example.com', 3128),
    ]


OWN_INTERFACES = {
    'lo': {
        netifaces.AF_INET: [{'addr': '127.0.0.1'}],
        netifaces.AF_INET6: [{'addr': '::1'}],
    },
    'eth0': {
        netifaces.AF_LINK: [{'addr': '52:54:00:00:00:01'}],
        netifaces.AF_INET: [{'addr': '8.8.4.4'}],
        netifaces.AF_INET6: [
            {'addr': '2606:4700::2222'},
            {'addr': 'fe80::1%eth0'},
        ],
    },
}


@pytest.fixture
def public_host():
    with (
        patch('netifaces.interfaces', return_value=list(OWN_INTERFACES)),
        patch('netifaces.ifaddresses', side_effect=OWN_INTERFACES.__getitem__),
    ):
        yield


def test_own_addresses_lists_every_interface_address(public_host):
    assert own_addresses() == {
        ipaddress.ip_address(address)
        for address in ('127.0.0.1', '::1', '8.8.4.4', '2606:4700::2222', 'fe80::1')
    }


@pytest.mark.parametrize('address', ['8.8.4.4', '2606:4700::2222', '::ffff:8.8.4.4'])
def test_own_public_address_is_blocked(address, public_host):
    assert address_is_blocked(address, NOTHING_ALLOWED) is True


def test_other_public_address_is_not_blocked(public_host):
    assert address_is_blocked('8.8.8.8', NOTHING_ALLOWED) is False


def test_own_public_address_can_be_listed(public_host):
    assert address_is_blocked('8.8.4.4', AllowedHosts(['8.8.4.4/32'])) is False


def test_callback_to_own_public_address_is_dropped(
    public_host, resolve, connect, network
):
    _, sent = network
    answers = {'example.com': ['8.8.4.4']}

    with patch(GETADDRINFO, side_effect=_resolver(answers)):
        with pytest.raises(HookExpectedError):
            _run(_subscription('http://example.com/hook'))

    assert _connected(connect) == []
    assert sent == []
