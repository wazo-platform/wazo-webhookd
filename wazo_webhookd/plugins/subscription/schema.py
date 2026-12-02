# Copyright 2017-2026 The Wazo Authors  (see the AUTHORS file)
# SPDX-License-Identifier: GPL-3.0-or-later

import ipaddress
from typing import Any, Literal, TypedDict

from marshmallow import EXCLUDE, Schema, ValidationError, post_load, pre_load, validates
from urllib3.exceptions import LocationParseError
from urllib3.util import parse_url
from xivo.mallow import fields
from xivo.mallow.validate import Length, OneOf, validate_string_dict
from xivo.mallow_helpers import ListSchema

from ...services.http.plugin import AllowedHosts, address_is_blocked

Methods = Literal['head', 'get', 'post', 'put', 'delete']
VALID_METHODS = ['head', 'get', 'post', 'put', 'delete']
LOCALHOST_ADDRESSES = (ipaddress.ip_address('127.0.0.1'), ipaddress.ip_address('::1'))


class HttpSubscriptionConfigDict(TypedDict):
    body: str
    method: Methods
    url: str
    verify_certificate: str
    content_type: str


class SubscriptionDict(TypedDict):
    uuid: str
    name: str
    service: str
    events: list[str]
    events_user_uuid: str
    events_wazo_uuid: str
    config: dict[str, HttpSubscriptionConfigDict]
    owner_user_uuid: str
    owner_tenant_uuid: str
    metadata: dict[str, Any]


class SubscriptionLogDict(TypedDict):
    uuid: str
    status: str
    started_at: str
    ended_at: str
    attempts: int
    max_attempts: int
    event: dict[str, Any]
    detail: dict[str, Any]


class UserSubscriptionDict(TypedDict):
    uuid: str
    name: str
    service: str
    events: list[str]
    config: dict[str, HttpSubscriptionConfigDict]
    metadata: dict[str, Any]


class HTTPSubscriptionConfigSchema(Schema):
    body = fields.String(validate=Length(max=16384))
    method = fields.String(required=True, validate=Length(max=64))
    url = fields.String(required=True, validate=Length(max=8192))
    verify_certificate = fields.String(validate=Length(max=1024))
    content_type = fields.String(validate=Length(max=256))

    @pre_load
    def remove_none_values(self, config, **kwargs):
        optional_keys = (
            name for name, field in self.fields.items() if not field.required
        )
        for optional_key in optional_keys:
            if config.get(optional_key) is None:
                config.pop(optional_key, None)
        return config

    @post_load
    def lowercase_method(self, data, **kwargs):
        data['method'] = data['method'].lower()
        return data

    @validates('method')
    def validate_method(self, data):
        OneOf(VALID_METHODS)(data.lower())

    @validates('verify_certificate')
    def validate_verify(self, data):
        if data in ('true', 'false'):
            pass
        elif data.startswith('/'):
            pass
        else:
            raise ValidationError(
                {
                    'message': 'Wrong value for verify_certificate',
                    'constraint_id': 'verify-certificate-invalid',
                    'constraint': ['true', 'false', '/*'],
                }
            )


class ConfigField(fields.Field):
    _default_options = fields.Dict(
        validate=validate_string_dict, allow_none=False, required=True
    )
    _options = {'http': fields.Nested(HTTPSubscriptionConfigSchema, required=True)}

    def _deserialize(self, value, attr, data, **kwargs):
        service = data.get('service')
        try:
            concrete_options = self._options.get(service, self._default_options)
        except TypeError:
            raise ValidationError(
                {
                    'message': 'Invalid destination',
                    'constraint_id': 'destination-type',
                    'constraint': {'type': 'string'},
                }
            )
        return concrete_options.deserialize(value, attr, data, **kwargs)


class SubscriptionSchema(Schema):
    class Meta:
        unknown = EXCLUDE

    uuid = fields.UUID(dump_only=True)
    name = fields.String(validate=Length(max=128), required=True)
    service = fields.String(validate=Length(max=128), allow_none=False, required=True)
    events = fields.List(
        fields.String(validate=Length(max=128), allow_none=False),
        allow_none=False,
        required=True,
    )
    events_user_uuid = fields.String(validate=Length(equal=36), load_default=None)
    events_wazo_uuid = fields.String(validate=Length(equal=36), load_default=None)
    config = ConfigField(allow_none=False, required=True)
    owner_user_uuid = fields.String(validate=Length(equal=36), load_default=None)
    owner_tenant_uuid = fields.UUID(dump_only=True)
    # TODO(sileht): We should also add an events_tenant_uuid to filter
    # event on tenant_uuid. Currently if I have the
    # "webhookd.subscriptions.create" I can receive event of all tenants...
    metadata_ = fields.Dict(data_key="metadata")


class UserSubscriptionSchema(Schema):
    class Meta:
        unknown = EXCLUDE

    uuid = fields.UUID(dump_only=True)
    name = fields.String(validate=Length(max=128), required=True)
    service = fields.String(validate=Length(max=128), allow_none=False, required=True)
    events = fields.List(
        fields.String(validate=Length(max=128), allow_none=False),
        allow_none=False,
        required=True,
    )
    config = ConfigField(allow_none=False, required=True)
    metadata_ = fields.Dict(data_key='metadata')


def validate_callback_host(subscription: dict, allowed_hosts: AllowedHosts) -> None:
    if subscription['service'] != 'http':
        return
    if callback_host_is_blocked(subscription['config']['url'], allowed_hosts):
        raise ValidationError(
            {
                'config': {
                    'url': {
                        'message': 'Callback host is not a public address',
                        'constraint_id': 'public-host',
                        'constraint': 'public address',
                    }
                }
            }
        )


def callback_host_is_blocked(url: str, allowed_hosts: AllowedHosts) -> bool:
    try:
        host = parse_url(url).host
    except LocationParseError:
        # unparsable or templated host: left to the delivery check
        return False
    if not host:
        return False
    host = host.strip('[]')
    if allowed_hosts.allows_name(host):
        return False
    if host == 'localhost' or host.endswith('.localhost'):
        return not any(allowed_hosts.allows_address(ip) for ip in LOCALHOST_ADDRESSES)
    try:
        return address_is_blocked(host, allowed_hosts)
    except ValueError:
        # a host name: resolving it here would block the request, delivery checks it
        return False


class SubscriptionListParamsSchema(Schema):
    search_metadata = fields.Dict()
    recurse = fields.Boolean(load_default=False)

    @pre_load
    def aggregate_search_metadata(self, data, **kwargs):
        metadata = {}
        for search in data.getlist('search_metadata'):
            try:
                key, value = search.split(':', 1)
            except ValueError:
                continue
            metadata[key] = value
        result = {}
        result['search_metadata'] = metadata
        if 'recurse' in data:
            result['recurse'] = data['recurse']
        return result


class SubscriptionLogSchema(Schema):
    uuid = fields.UUID(dump_only=True)
    status = fields.String()
    started_at = fields.DateTime()
    ended_at = fields.DateTime()
    attempts = fields.Integer()
    max_attempts = fields.Integer()
    event = fields.Dict()
    detail = fields.Dict()


class SubscriptionLogRequestSchema(ListSchema):
    default_sort_column = 'started_at'
    sort_columns = ['started_at', 'ended_at', 'status', 'attempts', 'max_attempts']
    searchable_columns: list[str] = []
    default_direction = 'desc'
    from_date = fields.DateTime(load_default=None)


subscription_schema = SubscriptionSchema()
subscription_list_params_schema = SubscriptionListParamsSchema()
user_subscription_schema = UserSubscriptionSchema()
subscription_log_schema = SubscriptionLogSchema()
