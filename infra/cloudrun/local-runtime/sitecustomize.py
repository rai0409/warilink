"""Test-only IAP public-key source; signature and claims verification stay in product code."""
import json
from pathlib import Path

from jwt import PyJWK

from app.core import iap


def fixture_public_keys():
    data = json.loads(Path('/fixture/iap-public.json').read_text())
    return {key['kid']: PyJWK.from_dict(key).key for key in data['keys']}


iap._fetch_keys = fixture_public_keys
