# Copyright 2025-2026 The Wazo Authors  (see the AUTHORS file)
# SPDX-License-Identifier: GPL-3.0-or-later

import ipaddress
import re
import socket
from unittest.mock import Mock, patch

import pytest
import requests
from requests.adapters import HTTPAdapter
from requests.structures import CaseInsensitiveDict
from urllib3.exceptions import LocationParseError

from ...helpers import HookExpectedError, HookRetry
from ..plugin import Service, build_content_type_header, parse_content_type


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


def _response(request, status_code=200, location=None, body=b'sent'):
    response = requests.Response()
    response.status_code = status_code
    response.url = request.url
    response.request = request
    response._content = body
    response._content_consumed = True  # type: ignore[attr-defined]
    response.headers = CaseInsensitiveDict({'Content-Type': 'text/plain'})
    if location is not None:
        response.headers['Location'] = location
    response.encoding = 'utf-8'
    return response


@pytest.fixture
def network():
    routes: dict[str, tuple[int, str | None]] = {}
    sent: list[str] = []

    def send(adapter, request, **kwargs):
        sent.append(request.url)
        status_code, location = routes.get(request.url, (200, None))
        return _response(request, status_code, location)

    with patch.object(HTTPAdapter, 'send', autospec=True, side_effect=send):
        yield routes, sent


def _subscription(url, owner_user_uuid=USER_UUID, method='post'):
    return {
        'owner_user_uuid': owner_user_uuid,
        'config': {'url': url, 'method': method},
    }


def _run(subscription):
    event = {'name': 'trigger', 'data': {}, 'origin_uuid': WAZO_UUID}
    return Service.run(Mock(), Mock(), subscription, event)


@pytest.mark.parametrize('url,host,addresses', BLOCKED_HOSTS)
def test_url_targets_blocked_host(url, host, addresses):
    with patch(
        GETADDRINFO,
        return_value=_answer(addresses),
    ) as getaddrinfo:
        assert Service.url_targets_blocked_host(url) is True
    getaddrinfo.assert_called_once_with(host, None)


@pytest.mark.parametrize('url,host,addresses', ALLOWED_HOSTS)
def test_url_targets_allowed_host(url, host, addresses):
    with patch(
        GETADDRINFO,
        return_value=_answer(addresses),
    ) as getaddrinfo:
        assert Service.url_targets_blocked_host(url) is False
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
        assert Service.url_targets_blocked_host('http://example.com/') is True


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
        assert Service.url_targets_blocked_host('http://example.com/') is True


@pytest.mark.parametrize(
    'url', ['http://[::1/', 'http://a:b:c/', 'http://example.com:99999999/']
)
def test_unparsable_url_is_not_blocked(url):
    with patch(GETADDRINFO) as getaddrinfo:
        assert Service.url_targets_blocked_host(url) is False
    getaddrinfo.assert_not_called()


@pytest.mark.parametrize('url', ['http:///x', '/relative', ''])
def test_url_without_host_is_not_blocked(url):
    with patch(GETADDRINFO) as getaddrinfo:
        assert Service.url_targets_blocked_host(url) is False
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
    assert Service.url_targets_blocked_host(refused_url) is True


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


def test_system_subscription_is_not_checked(resolve, network):
    routes, sent = network
    routes['http://example.com/hook'] = (302, 'http://127.0.0.1/')

    direct = _run(_subscription('http://0.0.0.0:8668/x', owner_user_uuid=None))
    redirected = _run(_subscription('http://example.com/hook', owner_user_uuid=None))

    resolve.assert_not_called()
    assert sent == [
        'http://0.0.0.0:8668/x',
        'http://example.com/hook',
        'http://127.0.0.1/',
    ]
    assert direct is not None
    assert redirected is not None


def test_unresolved_host_is_retried():
    def refuse(adapter, request, **kwargs):
        raise requests.exceptions.ConnectionError('unreachable', request=request)

    with (
        patch(
            GETADDRINFO,
            side_effect=socket.gaierror(socket.EAI_NONAME, 'Name or service not known'),
        ) as getaddrinfo,
        patch.object(HTTPAdapter, 'send', autospec=True, side_effect=refuse) as send,
    ):
        with pytest.raises(HookRetry):
            _run(_subscription('http://unknown.example.com/hook'))

    getaddrinfo.assert_called_once_with('unknown.example.com', None)
    send.assert_called_once()


def test_host_refused_by_idna_codec_is_an_error_not_a_retry():
    host = 'a' * 64 + '.example.com'

    with patch(GETADDRINFO, wraps=socket.getaddrinfo) as getaddrinfo:
        with pytest.raises(LocationParseError):
            _run(_subscription(f'http://{host}/hook'))

    getaddrinfo.assert_called_once_with(host, None)
