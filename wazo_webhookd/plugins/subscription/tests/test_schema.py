# Copyright 2017-2026 The Wazo Authors  (see the AUTHORS file)
# SPDX-License-Identifier: GPL-3.0-or-later

from typing import Any
from unittest import TestCase
from unittest.mock import patch

import pytest
from hamcrest import assert_that, calling, equal_to, has_entry, has_key, not_, raises
from marshmallow import ValidationError
from werkzeug.datastructures import MultiDict

from wazo_webhookd.services.http.plugin import AllowedHosts

from ..schema import (
    subscription_list_params_schema,
    subscription_schema,
    validate_callback_host,
)

VALID_SUBSCRIPTION: dict[str, Any] = {
    'name': 'test',
    'service': 'http',
    'events': ['test'],
    'config': {'url': 'http://example.com/test?test=test', 'method': 'get'},
}


class TestSubscriptionSchema(TestCase):
    def test_given_uuid_when_load_then_uuid_ignored(self):
        subscription = dict(VALID_SUBSCRIPTION)
        subscription['uuid'] = 'e6a8f1e0-c09f-4f4c-b7de-7e937c7773ee'

        result = subscription_schema.load(subscription)
        assert_that(result, not_(has_key('uuid')))

    def test_given_unknown_service_when_load_then_options_are_left_untouched(self):
        subscription = dict(VALID_SUBSCRIPTION)
        subscription['service'] = 'unknown'
        subscription['config'] = {'unknown_config': 'value'}

        assert_that(
            subscription_schema.load(subscription),
            has_entry('config', subscription['config']),
        )

    def test_given_unknown_service_and_non_dict_config_when_load_then_raise(self):
        subscription = dict(VALID_SUBSCRIPTION)
        subscription['service'] = 'unknown'
        subscription['config'] = ['element', 'element']

        assert_that(
            calling(subscription_schema.load).with_args(subscription),
            raises(ValidationError),
        )

    def test_given_unknown_service_and_non_dict_of_string_config_when_load_then_raise(
        self,
    ):
        subscription = dict(VALID_SUBSCRIPTION)
        subscription['service'] = 'unknown'
        subscription['config'] = {'unknown_config': ['element', 'element']}

        assert_that(
            calling(subscription_schema.load).with_args(subscription),
            raises(ValidationError),
        )

    def test_given_unknown_service_and_config_key_too_long_when_load_then_raise(self):
        subscription = dict(VALID_SUBSCRIPTION)
        subscription['service'] = 'unknown'
        subscription['config'] = {'k' * 129: 'value'}

        assert_that(
            calling(subscription_schema.load).with_args(subscription),
            raises(ValidationError),
        )

    def test_given_unknown_service_and_config_value_too_long_when_load_then_raise(self):
        subscription = dict(VALID_SUBSCRIPTION)
        subscription['service'] = 'unknown'
        subscription['config'] = {'unknown_config': 'v' * 2049}

        assert_that(
            calling(subscription_schema.load).with_args(subscription),
            raises(ValidationError),
        )

    def test_given_invalid_service_when_load_then_raise(self):
        subscription = dict(VALID_SUBSCRIPTION)
        subscription['service'] = {'invalid': 'invalid'}

        assert_that(
            calling(subscription_schema.load).with_args(subscription),
            raises(ValidationError),
        )

    def test_given_http_service_and_url_with_no_dots_when_load_then_pass(self):
        subscription = dict(VALID_SUBSCRIPTION)
        subscription['config'] = dict(VALID_SUBSCRIPTION['config'])
        subscription['config']['url'] = 'http://third-party-http/test'

        assert_that(
            calling(subscription_schema.load).with_args(subscription),
            not_(raises(ValidationError)),
        )

    def test_given_http_service_and_verify_certificate_none_when_load_then_pass(self):
        subscription = dict(VALID_SUBSCRIPTION)
        subscription['config'] = dict(VALID_SUBSCRIPTION['config'])
        subscription['config']['verify_certificate'] = 'true'

        assert_that(
            calling(subscription_schema.load).with_args(subscription),
            not_(raises(ValidationError)),
        )

    def test_given_http_service_and_verify_certificate_bool_when_load_then_pass(self):
        subscription = dict(VALID_SUBSCRIPTION)
        subscription['config'] = dict(VALID_SUBSCRIPTION['config'])
        subscription['config']['verify_certificate'] = 'true'

        assert_that(
            calling(subscription_schema.load).with_args(subscription),
            not_(raises(ValidationError)),
        )

    def test_given_http_service_and_verify_certificate_string_when_load_then_pass(self):
        subscription = dict(VALID_SUBSCRIPTION)
        subscription['config'] = dict(VALID_SUBSCRIPTION['config'])
        subscription['config']['verify_certificate'] = '/some/path'

        assert_that(
            calling(subscription_schema.load).with_args(subscription),
            not_(raises(ValidationError)),
        )

    def test_given_http_service_and_verify_certificate_wrong_value_when_load_then_fail(
        self,
    ):
        subscription = dict(VALID_SUBSCRIPTION)
        subscription['config'] = dict(VALID_SUBSCRIPTION['config'])
        subscription['config']['verify_certificate'] = 'wrong'

        assert_that(
            calling(subscription_schema.load).with_args(subscription),
            raises(ValidationError),
        )

    def test_given_http_service_and_body_none_when_load_then_body_stripped(self):
        subscription = dict(VALID_SUBSCRIPTION)
        subscription['config'] = dict(VALID_SUBSCRIPTION['config'])
        subscription['config']['body'] = None

        result = subscription_schema.load(subscription)

        assert_that(result['config'], not_(has_key('body')))

    def test_given_invalid_method_when_load_then_fail(self):
        subscription = dict(VALID_SUBSCRIPTION)
        subscription['config'] = dict(VALID_SUBSCRIPTION['config'])
        subscription['config']['method'] = 'invalid'

        assert_that(
            calling(subscription_schema.load).with_args(subscription),
            raises(ValidationError),
        )

    def test_given_http_service_when_load_then_method_case_ignored(self):
        subscription = dict(VALID_SUBSCRIPTION)
        subscription['config'] = dict(VALID_SUBSCRIPTION['config'])
        subscription['config']['method'] = 'POST'

        result = subscription_schema.load(subscription)

        assert_that(result, has_entry('config', has_entry('method', 'post')))


REFUSED_URLS = [
    'http://0.0.0.0:8668/x',
    'http://127.0.0.1/x',
    'http://[::1]/x',
    'http://10.0.0.1/x',
    'http://localhost/x',
    'http://LocalHost:9300/x',
    'http://app.localhost/x',
    'http://127.0.0.1/{{ event_name }}',
    'http://127.0.0.1/{% if true %}x{% endif %}',
]
ACCEPTED_URLS = [
    'http://8.8.8.8/x',
    'http://example.com/x',
    'http://intranet.example.com/x',
    'http://127.1/x',
    'http://{{ event.host }}/x',
    'http://10.0.0.{{ event.n }}/x',
]
NOTHING_ALLOWED = AllowedHosts([])
LISTED = AllowedHosts(['10.0.0.0/24', 'fd00::/64', 'LocalHost.', 'lan.example.com'])
LISTED_URLS = [
    'http://10.0.0.1/x',
    'http://[fd00::1]/x',
    'http://localhost/x',
    'http://LAN.example.com./x',
]
UNLISTED_URLS = [
    'http://10.0.1.1/x',
    'http://[fd00:0:0:1::1]/x',
    'http://app.localhost/x',
    'http://127.0.0.1/x',
]


def _http_subscription(url):
    return {
        'name': 'test',
        'service': 'http',
        'events': ['test'],
        'config': {'url': url, 'method': 'get'},
    }


@pytest.fixture
def no_dns():
    with patch('socket.getaddrinfo') as getaddrinfo:
        yield getaddrinfo
        getaddrinfo.assert_not_called()


def _assert_refused(subscription, allowed_hosts):
    with pytest.raises(ValidationError) as refused:
        validate_callback_host(subscription, allowed_hosts)

    assert refused.value.messages == {
        'config': {
            'url': {
                'message': 'Callback host is not a public address',
                'constraint_id': 'public-host',
                'constraint': 'public address',
            }
        }
    }


@pytest.mark.parametrize('url', REFUSED_URLS)
def test_callback_to_non_public_host_is_refused(url, no_dns):
    _assert_refused(_http_subscription(url), NOTHING_ALLOWED)


@pytest.mark.parametrize('url', ACCEPTED_URLS)
def test_callback_to_public_name_or_templated_host_is_accepted(url, no_dns):
    validate_callback_host(_http_subscription(url), NOTHING_ALLOWED)


def test_subscription_of_other_service_is_not_checked(no_dns):
    subscription = {'service': 'other', 'config': {'url': 'http://127.0.0.1/x'}}

    validate_callback_host(subscription, NOTHING_ALLOWED)


@pytest.mark.parametrize('url', LISTED_URLS)
def test_callback_to_listed_host_is_accepted(url, no_dns):
    validate_callback_host(_http_subscription(url), LISTED)


@pytest.mark.parametrize('url', UNLISTED_URLS)
def test_callback_to_unlisted_non_public_host_is_refused(url, no_dns):
    _assert_refused(_http_subscription(url), LISTED)


@pytest.mark.parametrize('entry', ['127.0.0.0/8', '127.0.0.1', '::1'])
@pytest.mark.parametrize('url', ['http://localhost:9300/x', 'http://app.localhost/x'])
def test_callback_to_localhost_is_accepted_when_loopback_is_listed(url, entry, no_dns):
    validate_callback_host(_http_subscription(url), AllowedHosts([entry]))


@pytest.mark.parametrize('entry', ['127.0.0.2', '::2', '10.0.0.0/8'])
def test_callback_to_localhost_is_refused_when_loopback_is_not_listed(entry, no_dns):
    _assert_refused(_http_subscription('http://localhost/x'), AllowedHosts([entry]))


class TestSubscriptionListParamsSchema(TestCase):
    def test_given_multiple_search_metadata_when_load_then_one_dict(self):
        params = MultiDict(
            [('search_metadata', 'key1:value1'), ('search_metadata', 'key2:value2')]
        )

        result = subscription_list_params_schema.load(params)

        assert_that(
            result['search_metadata'], equal_to({'key1': 'value1', 'key2': 'value2'})
        )
