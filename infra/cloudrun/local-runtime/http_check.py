"""Exercise the production request path using generated fixture identities."""
import os
import time
import uuid
from pathlib import Path

import httpx
import jwt
from cryptography.hazmat.primitives.asymmetric import ec

private_key = Path(os.environ['PHASE2B_TEST_SIGNING_KEY']).read_bytes()
base = os.environ['PHASE2B_TEST_HTTP_ORIGIN']
audience = '/projects/123/locations/test-region/services/fixture'
origin = 'https://warilink.test.invalid'
secrets_for_log_scan = []


def assertion(subject, aud=audience, key=private_key):
    now = int(time.time())
    token = jwt.encode({'iss': 'https://cloud.google.com/iap', 'sub': subject, 'aud': aud,
                        'iat': now, 'exp': now + 300}, key, algorithm='ES256', headers={'kid': 'fixture'})
    secrets_for_log_scan.append(token)
    return token


def request(client, method, path, expected, **kwargs):
    response = client.request(method, '/api/v1' + path, **kwargs)
    assert response.status_code == expected, f'{method} {path} status={response.status_code} expected={expected}'
    return response


def client_for(subject):
    return httpx.Client(base_url=base, headers={'X-Goog-IAP-JWT-Assertion': assertion(subject),
                                                'Origin': origin, 'X-WariLink-CSRF': '1'})


def guest(client):
    response = request(client, 'POST', '/identity/guest', 201)
    session = response.cookies.get('wl_session')
    assert session and 'secure' in response.headers['set-cookie'].lower()
    # The client talks HTTP to loopback. Explicitly carry Secure cookies; this is not browser HTTPS validation.
    client.headers['Cookie'] = 'wl_session=' + session


with httpx.Client(base_url=base) as bare:
    request(bare, 'GET', '/health', 200)
    request(bare, 'POST', '/identity/guest', 401, headers={'Origin': origin, 'X-WariLink-CSRF': '1'})
    request(bare, 'POST', '/identity/guest', 401, headers={'X-Goog-IAP-JWT-Assertion': assertion('bad', 'wrong')})
    wrong_key = ec.generate_private_key(ec.SECP256R1())
    request(bare, 'POST', '/identity/guest', 401,
            headers={'X-Goog-IAP-JWT-Assertion': assertion('bad-signature', key=wrong_key)})

with client_for('owner') as owner, client_for('member') as member, client_for('outsider') as outsider:
    guest(owner)
    guest(member)
    guest(outsider)
    key = str(uuid.uuid4())
    group = request(owner, 'POST', '/groups', 201, headers={'Idempotency-Key': key},
                    json={'title': 'Synthetic', 'my_name': 'Owner', 'other_member_names': ['Member']}).json()
    group_id = group['public_id']
    members = {member['display_name']: member['id'] for member in group['members']}
    invite = request(owner, 'POST', f'/groups/{group_id}/invites', 201,
                     headers={'Idempotency-Key': str(uuid.uuid4())}, json={}).json()
    secrets_for_log_scan.append(invite['token'])
    preview = request(member, 'POST', '/invites/preview', 200, json={'token': invite['token']}).json()
    claim = next(item['id'] for item in preview['unclaimed_members'] if item['display_name'] == 'Member')
    request(member, 'POST', '/invites/join', 200, json={'token': invite['token'], 'claim_member_id': claim})
    request(owner, 'POST', f'/groups/{group_id}/expenses', 201, headers={'Idempotency-Key': str(uuid.uuid4())},
            json={'title': 'Synthetic expense', 'amount_minor': 2000,
                  'payers': [{'member_id': members['Owner'], 'amount_minor': 2000}],
                  'split': {'mode': 'equal', 'shares': [{'member_id': v, 'value': 1} for v in members.values()]}})
    request(owner, 'POST', f'/groups/{group_id}/settlements/preview', 200)
    version = request(owner, 'GET', f'/groups/{group_id}', 200).json()['ledger_version']
    batch = request(owner, 'POST', f'/groups/{group_id}/settlement-batches', 201,
                    headers={'Idempotency-Key': str(uuid.uuid4())},
                    json={'expected_ledger_version': version}).json()
    assert batch['transfers']
    request(outsider, 'GET', f'/groups/{group_id}', 404)
    request(owner, 'POST', '/groups', 403, headers={'X-WariLink-CSRF': ''}, json={})
    # IAP subject is the rate-limit identity; forged forwarding headers cannot reset it.
    statuses = []
    for number in range(3):
        with client_for('rate-test') as fresh:
            response = fresh.post('/api/v1/identity/guest', headers={'X-Forwarded-For': f'198.51.100.{number + 1}'})
            statuses.append(response.status_code)
    assert statuses == [201, 201, 429], statuses
Path(os.environ['PHASE2B_SECRET_SCAN_FILE']).write_text('\n'.join(secrets_for_log_scan) + '\n')
print('HTTP workflow and rejection checks: PASS; Secure cookie manually carried over loopback HTTP')
