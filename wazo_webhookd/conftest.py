# Copyright 2023-2026 The Wazo Authors  (see the AUTHORS file)
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from collections.abc import Generator
from unittest.mock import patch

import netifaces
import pytest
from flask import Flask
from flask_restful import Api

from .rest_api import VERSION


@pytest.fixture(name='api')
def api_app() -> Generator[Api, None, None]:
    app = Flask('wazo-webhookd-test')
    api = Api(app, prefix=f'/{VERSION}')
    app.config.update(
        {
            "TESTING": True,
        }
    )
    yield api


LOOPBACK_ONLY = {
    netifaces.AF_INET: [{'addr': '127.0.0.1'}],
    netifaces.AF_INET6: [{'addr': '::1'}],
}


@pytest.fixture(autouse=True)
def loopback_only_host():
    with (
        patch('netifaces.interfaces', return_value=['lo']),
        patch('netifaces.ifaddresses', return_value=LOOPBACK_ONLY),
    ):
        yield
