"""Read-only admission must agree with actual reservation gates."""
import json
import unittest
from unittest.mock import patch

from fal_gateway.billing import input_digest

from fal_gateway.server import MODEL
import test_calls
from test_gateway import PAYLOAD


class VideoPreflightTest(unittest.TestCase):
    def setUp(self):
        self.fixture = test_calls.CallsTest()
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)

    def query(self, **updates):
        return self.fixture.client.post('/v1/video-preflight', headers=self.fixture.headers,
            json={'model_id': MODEL, 'payload': PAYLOAD, **updates})

    def snapshot(self):
        with self.fixture.store.connect() as db:
            return list(db.iterdump())

    @patch('fal_gateway.calls.estimate', side_effect=AssertionError('unexpected estimate'))
    def test_admission_without_quote_call_or_reservation(self, estimate):
        self.addCleanup(estimate.assert_not_called)
        before = self.snapshot()
        result = self.query().json()
        self.assertTrue(result['can_submit'])
        self.assertEqual(result['account_id'], self.fixture.account['account_id'])
        self.assertEqual(result['input_digest'], input_digest(MODEL, PAYLOAD))
        self.assertEqual(result['pricing'], {'model_id': MODEL, 'input_digest': result['input_digest']})
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.fixture.sent, [])

    def test_historical_unknown_preserved_without_blocking_new_orders(self):
        submitted = self.fixture.submit().json()
        with self.fixture.store.connect() as db:
            db.execute('UPDATE channel_calls SET reservation_unknown=1,settlement_amount=NULL WHERE id=?', (submitted['call_id'],))
        before, sent = self.snapshot(), list(self.fixture.sent)
        result = self.query().json()
        self.assertTrue(result['can_submit'])
        self.assertIsNone(result['blocked_reason'])
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.fixture.sent, sent)
        response = self.fixture.submit('new-after-unknown')
        self.assertEqual(response.status_code, 200)
        self.assertNotEqual(response.json()['call_id'], submitted['call_id'])

    def test_shared_budget_and_daily_gate_match_reserve(self):
        self.fixture.submit()
        result = self.query().json()
        self.assertEqual(result['blocked_reason'], None)
        with self.fixture.store.connect() as db:
            row = db.execute('SELECT * FROM channel_accounts WHERE organization_id=?', ('org',)).fetchone()
            registration = json.loads(row['registration_json'])
            registration['daily_limit'] = 1
            db.execute('UPDATE channel_accounts SET registration_json=? WHERE id=?', (json.dumps(registration), row['id']))
        self.assertEqual(self.query().json()['blocked_reason'], 'daily_limit_reached')

    def test_removed_fields_rejected_before_submission(self):
        self.assertEqual(self.query(budget_limit=None).json()['error'], 'unsupported_parameter')
        self.assertEqual(self.query(budget_limit='0.01').json()['error'], 'unsupported_parameter')
        self.assertEqual(self.fixture.sent, [])

    def test_authentication_and_payload_checks_precede_admission(self):
        for headers in ({}, {**self.fixture.headers, 'X-Caller-Id': 'other'}):
            result = self.fixture.client.post('/v1/video-preflight', headers=headers,
                json={'model_id': MODEL, 'payload': PAYLOAD})
            self.assertIn(result.status_code, {401, 403})
        self.assertEqual(self.query(payload={**PAYLOAD, 'arbitrary_url': 'https://invalid.example'}).status_code, 400)
        self.assertEqual(self.fixture.sent, [])

    def test_draining_channel_rejects_with_digest_only(self):
        self.fixture.gateway.accepting = False
        result = self.query().json()
        self.assertFalse(result['can_submit'])
        self.assertEqual(result['blocked_reason'], 'channel_unavailable')
        self.assertEqual(result['input_digest'], input_digest(MODEL, PAYLOAD))
        self.assertEqual(result['pricing'], {'model_id': MODEL, 'input_digest': result['input_digest']})
