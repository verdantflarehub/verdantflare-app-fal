"""Cost evidence must be real, request-bound and separate from reservations."""
from datetime import UTC, datetime, timedelta
from decimal import Decimal
import json
import unittest
from unittest.mock import patch

import httpx
from starlette.testclient import TestClient

from fal_gateway.billing import BillingError, estimate, fetch_bill, H3, SD2, VALID_UNTIL
from fal_gateway.calls import Calls
from fal_gateway.server import create_apps
from fal_gateway.store import Conflict, Store
import test_calls
from test_gateway import MANAGE, EXECUTE, KEY, PAYLOAD


NOW = datetime(2026, 10, 27, 12, tzinfo=UTC)


def bill_event(**updates):
    return {'request_id': 'original-request', 'endpoint_id': H3,
            'timestamp': '2026-10-26T10:00:00+00:00',
            'cost_total': '0.123456789', 'cost_estimate_nano_usd': 123456789, **updates}


def page(events, cursor=None, more=False):
    return {'billing_events': events, 'next_cursor': cursor, 'has_more': more}


class BillingEvidenceTest(unittest.TestCase):
    def setUp(self):
        self.call = {'id': 'call', 'model_id': H3, 'provider_request_id': 'original-request',
                     'accepted': 1, 'state': 'completed', 'created_at': '2026-10-26T09:00:00+00:00'}
        self.requests = []

    def read(self, responses):
        def handle(request):
            self.requests.append(request)
            response = responses.pop(0)
            return response if isinstance(response, httpx.Response) else httpx.Response(200, json=response)
        with httpx.Client(transport=httpx.MockTransport(handle)) as client:
            return fetch_bill(client, KEY, self.call, at=NOW)

    def test_complete_pagination_and_nano_usd_precision(self):
        result = self.read([page([], 'next', True), page([bill_event()])])
        self.assertEqual(result['amount'], '0.123456789')
        self.assertEqual(result['source'], 'fal_billing_events')
        self.assertEqual(len(self.requests), 2)
        self.assertTrue(all(r.method == 'GET' and r.url.host == 'api.fal.ai' for r in self.requests))
        self.assertEqual(self.requests[1].url.params['cursor'], 'next')
        self.assertEqual(self.requests[0].url.params['request_id'], 'original-request')

    def test_missing_duplicate_or_foreign_bills_never_become_zero(self):
        cases = [([page([])], 'billing_record_not_found'),
                 ([page([bill_event(), bill_event()])], 'billing_record_ambiguous'),
                 ([page([bill_event(endpoint_id=SD2)])], 'billing_identity_mismatch'),
                 ([page([bill_event(request_id='another')])], 'billing_identity_mismatch'),
                 ([page([bill_event(currency='EUR')])], 'billing_currency_mismatch'),
                 ([page([bill_event(cost_total='0.1')])], 'billing_amount_mismatch'),
                 ([page([bill_event(cost_total='NaN')])], 'billing_response_invalid'),
                 ([page([bill_event(cost_estimate_nano_usd=True)])], 'billing_response_invalid'),
                 ([page([], 'same', True), page([], 'same', True)], 'billing_pagination_invalid'),
                 ([page([], 'unread', False)], 'billing_pagination_invalid')]
        for responses, code in cases:
            with self.subTest(code=code), self.assertRaisesRegex(BillingError, code):
                self.read(responses)

    def test_authorization_and_rate_errors_remain_specific(self):
        for status, code in [(403, 'billing_access_denied'), (401, 'billing_access_denied'),
                             (429, 'billing_rate_limited'), (503, 'billing_unavailable')]:
            with self.subTest(status=status), self.assertRaisesRegex(BillingError, code):
                self.read([httpx.Response(status, json={'error': 'secret upstream content'})])

    def test_zero_requires_explicit_bill_and_uncertain_tasks_are_not_queried(self):
        self.assertEqual(self.read([page([bill_event(cost_total=0, cost_estimate_nano_usd=0)])])['amount'], '0')
        self.call['accepted'] = None
        with self.assertRaisesRegex(BillingError, 'billing_request_unconfirmed'):
            self.read([])
        self.call['accepted'], self.call['state'] = 1, 'in_progress'
        with self.assertRaisesRegex(BillingError, 'billing_task_not_terminal'):
            self.read([])


class SettlementTest(unittest.TestCase):
    def setUp(self):
        self.f = test_calls.CallsTest()
        self.f.setUp()
        self.addCleanup(self.f.tearDown)
        self.original_id = self.f.submit().json()['call_id']
        with self.f.store.connect() as db:
            db.execute("UPDATE channel_calls SET state='completed',reservation_unknown=1,reservation_amount='0',"
                       "created_at='2026-10-26T09:00:00+00:00' WHERE id=?", (self.original_id,))
        self.original = self.f.gateway.calls.get('org', self.original_id)
        self.management = TestClient(create_apps(self.f.gateway, MANAGE, EXECUTE)[0])
        self.addCleanup(self.management.close)
        self.headers = {'Authorization': 'Bearer ' + MANAGE, 'X-Organization-Id': 'org', 'X-User-Id': 'admin'}
        self.bill = {'amount': '0.123456789', 'source': 'fal_billing_events', 'evidence_digest': 'a' * 64,
                     'evidence_json': json.dumps(bill_event()), 'event_count': 1, 'observed_at': NOW.isoformat()}

    def refresh(self, revision=None, headers=None, **extra):
        return self.management.post('/v1/calls/' + self.original_id + '/settlement/refresh',
            headers=headers or self.headers, json={'expected_revision': revision or self.original['revision'], **extra})

    def test_verified_bill_updates_settlement_without_rewriting_call(self):
        self.assertTrue(self.f.gateway.calls.preflight('org', H3, PAYLOAD, None)['can_submit'])
        with patch('fal_gateway.server.fetch_bill', return_value=self.bill) as fetch:
            result = self.refresh()
            self.assertEqual(result.status_code, 200)
            self.assertEqual(fetch.call_args.args[1], KEY)
        after = self.f.gateway.calls.get('org', self.original_id)
        for key in ('provider_request_id', 'model_id', 'accepted', 'state', 'reservation_unknown', 'reservation_amount', 'digest'):
            self.assertEqual(after[key], self.original[key])
        self.assertEqual(after['settlement_amount'], '0.123456789')
        self.assertEqual(self.f.submit('allowed').status_code, 200)
        self.assertEqual(self.f.submit('over', budget_limit='1').json()['error'], 'unsupported_parameter')
        with self.f.store.connect() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM channel_call_settlements').fetchone()[0], 1)

    def test_no_bill_or_permission_does_not_change_any_accounting(self):
        for code, status in [('billing_access_denied', 403), ('billing_record_not_found', 409)]:
            with patch('fal_gateway.server.fetch_bill', side_effect=BillingError(code, status)):
                response = self.refresh()
                self.assertEqual(response.status_code, status)
                self.assertEqual(response.json()['error'], code)
                self.assertEqual(self.f.gateway.calls.get('org', self.original_id), self.original)

    def test_permission_revision_and_payload_fail_before_remote_read(self):
        with patch('fal_gateway.server.fetch_bill') as fetch:
            self.assertEqual(self.refresh(headers=self.f.headers).status_code, 401)
            self.assertEqual(self.refresh(headers={**self.headers, 'X-Organization-Id': 'other'}).status_code, 404)
            self.assertEqual(self.refresh(revision=self.original['revision'] + 1).status_code, 409)
            self.assertEqual(self.refresh(amount='0').status_code, 400)
            fetch.assert_not_called()

    def test_concurrent_same_bill_after_default_switch_is_applied_once(self):
        from concurrent.futures import ThreadPoolExecutor

        self.f.create_account("two", default=True)
        calls = self.f.gateway.calls
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda _: calls.settle_bill(self.original, "admin", self.bill), range(8)))
        self.assertTrue(all(result == results[0] for result in results))
        reopened = Calls(Store(str(self.f.store.path), self.f.key))
        after = reopened.get("org", self.original_id)
        self.assertEqual(after["revision"], self.original["revision"] + 1)
        self.assertEqual(after["settlement_amount"], self.bill["amount"])
        for field in ("account_id", "credential_version", "digest", "provider_request_id"):
            self.assertEqual(after[field], self.original[field])
        with self.assertRaisesRegex(Conflict, "settlement_conflict"):
            reopened.settle_bill(self.original, "admin", dict(self.bill, amount="1"))
        self.assertEqual(reopened.get("org", self.original_id), after)
        with self.f.store.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM channel_call_settlements").fetchone()[0], 1)

    def test_same_evidence_is_idempotent_and_different_evidence_cannot_overwrite(self):
        first = self.f.gateway.calls.settle_bill(self.original, 'admin', self.bill)
        second = self.f.gateway.calls.settle_bill(self.original, 'admin', self.bill)
        self.assertEqual(first, second)
        with self.assertRaisesRegex(Conflict, 'settlement_conflict'):
            self.f.gateway.calls.settle_bill(self.original, 'admin', {**self.bill, 'amount': '0'})
        reopened = Calls(Store(str(self.f.store.path), self.f.key))
        self.assertEqual(reopened.get('org', self.original_id)['settlement_amount'], '0.123456789')

    def test_concurrent_status_revision_blocks_commit(self):
        with self.f.store.connect() as db:
            db.execute('UPDATE channel_calls SET revision=revision+1 WHERE id=?', (self.original_id,))
        with self.assertRaisesRegex(Conflict, 'revision_conflict'):
            self.f.gateway.calls.settle_bill(self.original, 'admin', self.bill)
        self.assertIsNone(self.f.gateway.calls.get('org', self.original_id)['settlement_amount'])

    def rotate(self, key):
        account = self.f.accounts.get('org', self.original['account_id'])
        return self.f.accounts.checked('org', 'admin', account['account_id'], account['revision'], 'active', key)

    def test_rotated_billing_key_settles_original_call_and_keeps_first_audit(self):
        self.f.gateway.calls.estimate_business(self.original, 'admin', PAYLOAD)
        self.original = self.f.gateway.calls.get('org', self.original_id)
        new_key = 'rotated-billing-key-for-test'
        self.rotate(new_key)
        self.f.create_account('unrelated-default', default=True)
        requests = []

        def upstream(request):
            requests.append(request)
            if request.headers['Authorization'] == 'Key ' + KEY:
                return httpx.Response(403)
            return httpx.Response(200, json=page([bill_event(cost_total='0.30', cost_estimate_nano_usd=300000000)]))

        with httpx.Client(transport=httpx.MockTransport(upstream)) as client, patch.object(self.f.gateway, 'client', client):
            first = self.refresh()
            self.assertEqual(first.status_code, 200, first.text)
            value = first.json()
            self.assertEqual(value['settlement']['amount'], '0.3')
            self.assertEqual(value['business_estimate']['amount'], '0.25')
            self.assertEqual(value['budget_occupancy']['amount'], '0.3')
            self.assertEqual(requests[0].headers['Authorization'], 'Key ' + new_key)
            after = self.f.gateway.calls.get('org', self.original_id)
            for field in ('credential_version', 'account_id', 'quota_subject_id', 'provider_request_id', 'model_id',
                          'accepted', 'state', 'digest', 'proxy_json', 'reservation_unknown', 'reservation_amount',
                          'business_estimate_amount', 'business_estimate_evidence'):
                self.assertEqual(after[field], self.original[field], field)
            self.assertEqual(self.f.gateway.calls.credential(after), KEY)
            self.rotate('another-billing-key-for-test')
            again = self.refresh(revision=value['revision'])
            self.assertEqual(again.json(), value)
        self.assertTrue(all(request.method == 'GET' for request in requests))
        self.assertTrue(all(request.url.params['request_id'] == 'original-request' for request in requests))
        self.assertTrue(all(request.url.params['endpoint_id'] == H3 for request in requests))
        with self.f.store.connect() as db:
            evidence = list(db.execute('SELECT * FROM channel_call_settlements'))
            self.assertEqual(len(evidence), 1)
            access = json.loads(evidence[0]['evidence_json'])['billing_access']
            self.assertEqual(access['credential_version'], 2)
            self.assertEqual(access['account_id'], self.original['account_id'])
            self.assertEqual(access['organization_id'], 'org')
            self.assertNotIn(new_key, evidence[0]['evidence_json'])
        summary = self.f.gateway.calls.list('org')['summary']['budget_occupancy']
        self.assertEqual(summary['amount'], '0.3')
        self.assertEqual(summary['estimated_count'], 0)

    def test_current_key_denied_missing_or_foreign_bill_preserves_unknown(self):
        self.rotate('rotated-billing-key-for-test')
        cases = [(httpx.Response(403), 'billing_access_denied'),
                 (httpx.Response(200, json=page([])), 'billing_record_not_found'),
                 (httpx.Response(200, json=page([bill_event(endpoint_id=SD2)])), 'billing_identity_mismatch'),
                 (httpx.Response(200, json=page([bill_event(request_id='other')])), 'billing_identity_mismatch')]
        for response, code in cases:
            with self.subTest(code=code), httpx.Client(transport=httpx.MockTransport(lambda request: response)) as client:
                with patch.object(self.f.gateway, 'client', client):
                    result = self.refresh()
                self.assertEqual(result.json()['error'], code)
                self.assertEqual(self.f.gateway.calls.get('org', self.original_id), self.original)

    def test_account_scope_and_inactive_authorization_cannot_read_billing(self):
        with self.assertRaises(KeyError):
            self.f.accounts.billing_credential('other', self.original['account_id'])
        for status, authorization in [('disabled', 'active'), ('archived', 'active'),
                                      ('active', 'invalid'), ('active', 'pending_verification')]:
            with self.subTest(status=status, authorization=authorization):
                with self.f.store.connect() as db:
                    db.execute('UPDATE channel_accounts SET status=?,authorization_state=? WHERE id=?',
                               (status, authorization, self.original['account_id']))
                with patch('fal_gateway.server.fetch_bill') as fetch:
                    self.assertEqual(self.refresh().json()['error'], 'billing_credentials_unavailable')
                    fetch.assert_not_called()
                self.assertEqual(self.f.gateway.calls.get('org', self.original_id), self.original)

    def test_rotation_during_read_rejects_settlement_commit(self):
        def rotate_during_fetch(*args):
            self.rotate('rotated-during-billing-read')
            return self.bill
        with patch('fal_gateway.server.fetch_bill', side_effect=rotate_during_fetch):
            result = self.refresh()
        self.assertEqual(result.status_code, 409)
        self.assertEqual(result.json()['error'], 'billing_credentials_changed')
        self.assertEqual(self.f.gateway.calls.get('org', self.original_id), self.original)
        with self.f.store.connect() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM channel_call_settlements').fetchone()[0], 0)


class EstimateTest(unittest.TestCase):
    def test_h3_duration_and_extra_images_are_estimates_not_reservations(self):
        payload = {**PAYLOAD, 'duration': 10, 'reference_image_urls': ['data:image/png;base64,AAAA'] * 7}
        quote = estimate(H3, payload, at=NOW)
        self.assertEqual(quote['estimate']['amount'], '0.66')
        self.assertEqual(quote['estimate']['source'], 'official_price_table')
        expired = estimate(H3, payload, at=VALID_UNTIL)
        self.assertIsNone(expired['estimate']['amount'])
        self.assertEqual(expired['reason_code'], 'pricing_review_required')

    def test_sd2_video_references_change_rate_but_images_do_not_invent_tokens(self):
        payload = {'resolution': '720p', 'duration': 4, 'image_urls': ['image']}
        quote = estimate(SD2, payload, at=NOW)
        self.assertIsNone(quote['estimate']['amount'])
        self.assertEqual(quote['rates']['video_tokens_1000'], '0.014')
        self.assertEqual(estimate(SD2, {**payload, 'video_urls': ['video']}, at=NOW)['rates']['video_tokens_1000'], '0.0086016')
        self.assertEqual(quote['reason_code'], 'provider_usage_required')

    def test_cost_never_calls_supplier_and_low_ceiling_never_submits(self):
        f = test_calls.CallsTest()
        f.setUp()
        try:
            response = f.client.post('/v1/cost', headers=f.headers, json={'model_id': H3, 'payload': PAYLOAD})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()['estimate']['amount'], '0.25')
            self.assertEqual(f.sent, [])
            self.assertEqual(f.submit(budget_limit='0.24').json()['error'], 'unsupported_parameter')
            self.assertEqual(f.sent, [])
            first = f.submit().json()
            with patch('fal_gateway.calls.estimate', side_effect=BillingError('pricing_review_required')):
                self.assertEqual(f.submit().json(), first)
            self.assertEqual(len(f.sent), 1)
        finally:
            f.tearDown()


if __name__ == '__main__':
    unittest.main()
