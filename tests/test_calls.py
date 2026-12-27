from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from fal_gateway.billing import REVIEWED_AT, VALID_UNTIL
import base64
import io
import wave

from cryptography.fernet import Fernet
import httpx
from starlette.testclient import TestClient

from fal_gateway.accounts import Accounts
from fal_gateway.calls import Calls, amount
from fal_gateway.server import Gateway, MODEL, SD2_MODEL, LIP_MODEL, create_apps
from fal_gateway.store import Conflict, Store
from test_gateway import PAYLOAD, MANAGE, EXECUTE, KEY


def lip_audio(seconds=5):
    output = io.BytesIO()
    with wave.open(output, 'wb') as audio:
        audio.setparams((1, 2, 16000, 0, 'NONE', 'not compressed'))
        audio.writeframes(b'\0\0' * int(seconds * 16000))
    return 'data:audio/wav;base64,' + base64.b64encode(output.getvalue()).decode()


class CallsTest(unittest.TestCase):
    def setUp(self):
        self.pricing_clock = patch('fal_gateway.billing.pricing_time')
        self.clock = self.pricing_clock.start()
        self.clock.return_value = REVIEWED_AT.replace(day=29)
        self.temp = tempfile.TemporaryDirectory()
        self.key = Fernet.generate_key().decode()
        self.store = Store(str(Path(self.temp.name) / 'state.sqlite3'), self.key)
        self.accounts = Accounts(self.store)
        self.sent = []
        self.urls = []
        self.mode = 'success'

        def upstream(request):
            self.sent.append((request.method, request.headers.get('authorization')))
            self.urls.append(str(request.url))
            if request.method == 'POST':
                if self.mode == 'timeout':
                    raise httpx.ReadTimeout('mock interruption', request=request)
                if self.mode == 'reject':
                    return httpx.Response(429)
                return httpx.Response(200, json={'request_id': 'original-request'})
            if request.url.path.endswith('/status'):
                return httpx.Response(200, json={'status': 'COMPLETED'})
            return httpx.Response(200, json={'video': {'url': 'https://files.fal.media/example.mp4'}})

        self.gateway = Gateway(self.store, httpx.Client(transport=httpx.MockTransport(upstream)))
        _, execution = create_apps(self.gateway, MANAGE, EXECUTE)
        self.client = TestClient(execution)
        self.headers = {'Authorization': 'Bearer ' + EXECUTE, 'X-Organization-Id': 'org',
                        'X-Caller-Id': 'video-mcp'}
        self.account = self.create_account('one', default=True)

    def tearDown(self):
        self.pricing_clock.stop()
        self.client.close()
        self.gateway.client.close()
        self.temp.cleanup()

    def create_account(self, operation, default=False):
        account = self.accounts.create('org', 'admin', operation, {
            'api_url': 'https://queue.fal.run', 'api_key': KEY, 'proxy': {'mode': 'direct'},
            'default': default, 'quota_subject_id': 'shared', 'registration': {}})
        return self.accounts.checked('org', 'admin', account['account_id'], account['revision'], 'active')

    def submit(self, operation='op', **extra):
        return self.client.post('/v1/calls', headers=self.headers, json={
            'idempotency_key': operation, 'task_id': 'task', 'model_id': MODEL,
            'capability': 'video', 'payload': PAYLOAD, **extra})

    def test_retired_fields_report_name_without_submission(self):
        for field in ('budget_limit', 'budget_unit', 'price_ceiling', 'budget_per_call',
                      'total_budget', 'points', 'platform_points',
                      'budget', 'quote_id', 'approval', 'approved', 'approval_id', 'budget_approved'):
            for extra in ({field: None}, {'payload': {**PAYLOAD, field: 0}}):
                result = self.submit(**extra)
                self.assertEqual(result.status_code, 422)
                body = result.json()
                self.assertEqual(body['error'], 'unsupported_parameter')
                self.assertEqual(body['field'], field)
                self.assertEqual(body['diagnostic']['field'], field)
                self.assertIn('Update', body['message'])
                self.assertFalse(body['accepted'])
        self.assertEqual(self.sent, [])

    def test_old_order_digest_recovers_without_resubmission(self):
        import hashlib
        import json
        old = self.submit().json()
        canonical = json.dumps(['task', MODEL, PAYLOAD, None, '6'], sort_keys=True,
                               separators=(',', ':'), ensure_ascii=False)
        with self.store.connect() as db:
            db.execute("UPDATE channel_calls SET digest=?,reservation_source='budget_limit',reservation_amount='6' WHERE id=?",
                       (hashlib.sha256(canonical.encode()).hexdigest(), old['call_id']))
            db.execute("UPDATE channel_accounts SET registration_json=?", (json.dumps({'budget_limit': '0'}),))
        self.assertEqual(self.submit().json()['call_id'], old['call_id'])
        self.assertEqual(self.submit(task_id='different').json()['error'], 'idempotency_conflict')
        self.assertEqual(len(self.sent), 1)
        self.assertTrue(self.submit('next').json()['accepted'])

    def test_pre_migration_orders_stay_pinned_across_default_change_and_reopen(self):
        import hashlib
        import json

        known = self.submit("known").json()
        self.mode = "timeout"
        pending = self.submit("unknown").json()
        self.assertIsNone(pending["accepted"])
        with self.store.connect() as db:
            # Match the 0.2.22 ledger in this test's private database.
            db.execute("ALTER TABLE channel_calls DROP COLUMN reservation_source")
            for call, ceiling in ((known, "6"), (pending, "3")):
                canonical = json.dumps(["task", MODEL, PAYLOAD, None, ceiling], sort_keys=True,
                                       separators=(",", ":"), ensure_ascii=False)
                db.execute("UPDATE channel_calls SET digest=?, reservation_amount=? WHERE id=?",
                           (hashlib.sha256(canonical.encode()).hexdigest(), ceiling, call["call_id"]))

        self.gateway.calls = Calls(Store(str(self.store.path), self.key))
        second = self.create_account("two", default=True)
        for operation, original, ceiling in (("known", known, "6"), ("unknown", pending, "3")):
            replay = self.submit(operation).json()
            self.assertEqual(replay["call_id"], original["call_id"])
            self.assertEqual(replay["account_id"], self.account["account_id"])
            self.assertEqual(replay["accepted"], original["accepted"])
            row = self.gateway.calls.get("org", original["call_id"])
            self.assertEqual((row["reservation_source"], row["reservation_amount"]), ("budget_limit", ceiling))
            self.assertEqual(self.submit(operation, account_id=second["account_id"]).json()["error"],
                             "idempotency_conflict")
        self.assertEqual(len(self.sent), 2)

        self.mode = "success"
        fresh = self.submit("fresh").json()
        self.assertEqual(fresh["account_id"], second["account_id"])
        reopened = Calls(Store(str(self.store.path), self.key))
        self.assertEqual(reopened.get("org", fresh["call_id"])["reservation_source"], "estimate")
        self.assertEqual(reopened.by_operation("org", "video-mcp", "unknown")["call_id"], pending["call_id"])
        self.assertEqual(len(self.sent), 3)

    def test_budget_catalog_and_whole_orders(self):
        reference, sync = 'video.generate.reference', 'video.transform.lip_sync'
        entries = [dict(endpoint_id=model, operation=op, execution_state='enabled')
                   for model, op in ((MODEL, reference), (SD2_MODEL, reference), (LIP_MODEL, sync))]
        with (patch.dict('os.environ', {'CHANNEL_METADATA_FILE': 'fixture'}),
              patch('fal_gateway.server.load_metadata', return_value=dict(capabilities=entries))):
            _, execution = create_apps(self.gateway, MANAGE, EXECUTE)
        client = TestClient(execution)
        self.addCleanup(client.close)

        def post(data):
            return client.post('/v1/budget', headers=self.headers, json=data)
        query = dict(action='list', operation=reference)
        self.assertEqual(len(post(query).json()['models']), 2)
        self.assertEqual(client.post('/v1/budget', headers=self.headers | {'X-Caller-Id': 'image-mcp'},
                                     json=query).status_code, 403)
        spec = dict(resolution='480P', duration_seconds=5, image_count=6, video_count=0, audio_count=0)
        order = dict(action='quote', operation=reference, count=3, spec=spec, model_id=MODEL)
        self.assertEqual(post(order).json(), dict(source='fal', model_id=MODEL, operation=reference,
                         count=3, status='estimated', unit='USD', amount='0.99', reason=None))
        for change in [dict(count=True), dict(spec=dict(spec, image_count=False)),
                       dict(spec=dict(spec, prompt='text')), dict(spec=dict(spec, image_count=0))]:
            self.assertEqual(post(order | change).status_code, 422)
        seed = dict(order, model_id=SD2_MODEL, spec=dict(spec, resolution='720p'))
        self.assertEqual(post(seed).json()['reason'], 'provider_usage_required')
        audio = dict(resolution='768P', image_count=1, audio_count=1, video_count=0)
        lip = dict(order, operation=sync, model_id=LIP_MODEL, spec=audio)
        self.assertEqual(post(lip).json()['reason'], 'audio_duration_unknown')
        self.assertEqual(post(dict(lip, spec=dict(audio, duration_seconds=5))).json()['amount'], '1.20')
        self.clock.return_value = VALID_UNTIL
        for data in [order, seed, dict(lip, spec=dict(audio, duration_seconds=5))]:
            quote = post(data).json()
            self.assertEqual(quote['reason'], 'pricing_review_required')
            self.assertIsNone(quote['amount'])
        entries[0]['execution_state'] = 'adapter_connected_unverified'
        self.assertEqual(post(order).status_code, 422)
        self.assertEqual(self.sent, [])
        self.assertEqual(self.gateway.calls.list('org')['total'], 0)

    def test_cost_by_counts_only(self):
        spec = dict(resolution='480P', duration=5, images=6, videos=0, audios=0)
        def quote(**changes):
            return self.client.post('/v1/cost', headers=self.headers,
                                    json={'model_id': MODEL, 'spec': spec | changes})
        self.assertEqual(quote().json()['estimate']['amount'], '0.33')
        for changes in (dict(images=True), dict(images=10), dict(prompt='private'), dict(images=0)):
            self.assertEqual(quote(**changes).status_code, 400)
        self.clock.return_value = VALID_UNTIL
        self.assertIsNone(quote().json()['estimate']['amount'])
        self.assertEqual(self.sent, [])
        self.assertEqual(self.gateway.calls.list('org')['total'], 0)

    def test_expired_price_is_unknown_and_does_not_block_execution(self):
        self.clock.return_value = VALID_UNTIL
        quote = self.client.post('/v1/cost', headers=self.headers, json={'model_id': MODEL, 'payload': PAYLOAD}).json()
        self.assertIsNone(quote['estimate']['amount'])
        self.assertEqual(quote['reason_code'], 'pricing_review_required')
        self.assertNotIn('rates', quote)
        self.assertEqual(self.sent, [])
        result = self.submit().json()
        self.assertTrue(result['accepted'])
        for key in ('reservation', 'budget', 'settlement', 'budget_occupancy'):
            self.assertIsNone(result[key]['amount'])
        self.assertEqual(self.submit().json(), result)
        self.assertEqual(len(self.sent), 1)

    def test_draining_rejects_both_submission_paths_but_keeps_original_reads(self):
        first = self.submit().json()
        before = list(self.sent)
        self.gateway.accepting = False
        for response in [self.submit('new'), self.client.post('/v1/submissions',
                headers=self.headers, json={'operation_id': 'legacy-new', 'model_id': MODEL, 'payload': PAYLOAD})]:
            self.assertEqual(response.status_code, 503)
            self.assertFalse(response.json()['accepted'])
            self.assertEqual(response.json()['state'], 'rejected')
        self.assertEqual(self.sent, before)
        recovered = self.client.get('/v1/calls/by-idempotency/op', headers=self.headers)
        self.assertEqual(recovered.json()['call_id'], first['call_id'])
        observed = self.client.get('/v1/calls/' + first['call_id'], headers=self.headers)
        self.assertEqual(observed.status_code, 200)
        self.assertEqual(observed.json()['state'], 'completed')
        self.assertEqual(len([x for x in self.sent if x[0] == 'POST']), 1)

    def test_lip_sync_exact_endpoint_idempotency_and_recovery(self):
        payload = {'image_url': 'data:image/png;base64,AAAA', 'audio_url': lip_audio(),
                   'resolution': '768P', 'enable_transcription': True, 'enable_safety_checker': True}
        first = self.submit(model_id=LIP_MODEL, payload=payload)
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.json()['budget']['amount'], '0.40')
        self.assertIn('https://queue.fal.run/' + LIP_MODEL, self.urls)
        again = self.submit(model_id=LIP_MODEL, payload=payload)
        self.assertEqual(again.json()['call_id'], first.json()['call_id'])
        path = '/v1/calls/' + first.json()['call_id']
        self.assertEqual(self.client.get(path, headers=self.headers).json()['state'], 'completed')
        result = self.client.get(path + '/result', headers=self.headers)
        self.assertEqual(result.status_code, 200)
        self.assertIn('https://queue.fal.run/minimax/h3-max/requests/original-request', self.urls)
        self.assertIn('https://queue.fal.run/minimax/h3-max/requests/original-request/status', self.urls)
        self.assertEqual(sum(m == 'POST' for m, _ in self.sent), 1)
        self.assertEqual(self.client.get(path, headers={**self.headers, 'X-Organization-Id': 'other'}).status_code, 404)

    def test_lip_sync_rejects_generic_fields_or_remote_urls_before_reservation(self):
        payload = {'image_url': 'data:image/png;base64,AAAA', 'audio_url': 'data:audio/wav;base64,AAAA',
                   'resolution': '480P', 'enable_transcription': True, 'enable_safety_checker': True}
        invalid = [dict(payload, prompt='ignored text'), dict(payload, duration=5),
                   dict(payload, aspect_ratio='9:16'), dict(payload, enable_safety_checker=False),
                   dict(payload, audio_url='https://example.com/audio.wav'), dict(payload, resolution='2K')]
        for i, value in enumerate(invalid):
            with self.subTest(index=i):
                self.assertEqual(self.submit('invalid-' + str(i), model_id=LIP_MODEL, payload=value).status_code, 400)
                with self.assertRaises(KeyError):
                    self.gateway.calls.by_operation('org', 'video-mcp', 'invalid-' + str(i))
        self.assertEqual(self.sent, [])

    def test_lip_sync_measured_price_and_insufficient_budget(self):
        payload = {'image_url': 'data:image/png;base64,AAAA', 'audio_url': lip_audio(),
                   'resolution': '768P', 'enable_transcription': True, 'enable_safety_checker': True}
        quote = self.client.post('/v1/cost', headers=self.headers,
            json={'model_id': LIP_MODEL, 'payload': payload})
        self.assertEqual(quote.status_code, 200)
        self.assertEqual(quote.json()['estimate']['amount'], '0.40')
        rejected = self.submit(model_id=LIP_MODEL, payload=payload, budget_limit='0.39')
        self.assertEqual(rejected.status_code, 422)
        self.assertEqual(rejected.json()['error'], 'unsupported_parameter')
        self.assertEqual(self.sent, [])
        for invalid in ('data:audio/wav;base64,AAAA', lip_audio(4.9), lip_audio(15.1)):
            rejected = self.submit(model_id=LIP_MODEL, payload=dict(payload, audio_url=invalid))
            self.assertEqual(rejected.status_code, 400)
        self.assertEqual(self.sent, [])

    def test_seedance_uses_fixed_endpoint_and_recovers_by_original_model(self):
        payload = {'prompt': '@Image1: one ice cube falls into a glass', 'duration': 5,
                   'resolution': '720p', 'aspect_ratio': '16:9', 'generate_audio': True,
                   'image_urls': ['data:image/webp;base64,AAAA']}
        response = self.submit('seedance', model_id=SD2_MODEL, payload=payload)
        self.assertEqual(response.status_code, 200)
        call_id = response.json()['call_id']
        stored = self.gateway.calls.get('org', call_id, 'video-mcp')
        self.assertEqual(stored['model_id'], SD2_MODEL)
        self.assertTrue(stored['reservation_unknown'])
        self.assertIsNone(response.json()['reservation']['amount'])
        self.assertTrue(self.urls[-1].endswith('/bytedance/seedance-2.0/reference-to-video'))
        self.assertEqual(self.client.get('/v1/calls/' + call_id, headers=self.headers).json()['state'], 'completed')
        self.assertTrue(self.urls[-1].endswith('/bytedance/seedance-2.0/requests/original-request/status'))
        self.assertEqual(self.client.get('/v1/calls/' + call_id + '/result', headers=self.headers).status_code, 200)
        self.assertTrue(self.urls[-1].endswith('/bytedance/seedance-2.0/requests/original-request'))
        self.assertEqual(self.submit('invalid', model_id='other/model', payload=payload).status_code, 400)
        self.assertEqual(self.submit('invalid', model_id=SD2_MODEL, payload={**payload, 'url': 'https://example.com'}).status_code, 400)

    def test_pinned_credentials_survive_rotation_and_archival(self):
        first = self.submit()
        self.assertEqual(first.status_code, 200)
        self.assertTrue(first.json()['accepted'])
        self.assertEqual(first.json()['budget'], {'amount': '0.25', 'unit': 'USD', 'source': 'official_price_table'})
        rotated = self.accounts.checked('org', 'admin', self.account['account_id'],
            self.account['revision'], 'active', 'new-key-with-enough-length')
        self.accounts.patch('org', 'admin', rotated['account_id'], rotated['revision'], {}, archive=True)
        self.assertEqual(self.submit().json(), first.json())
        self.assertEqual(self.submit('new').json()['error'], 'account_required')
        call_id = first.json()['call_id']
        result = self.client.get('/v1/calls/' + call_id, headers=self.headers)
        self.assertEqual(result.json()['state'], 'completed')
        self.assertIsNone(result.json()['settlement']['amount'])
        self.assertEqual(self.sent[-1], ('GET', 'Key ' + KEY))
        self.assertEqual(len([x for x in self.sent if x[0] == 'POST']), 1)
        for headers in ({**self.headers, 'X-Organization-Id': 'other'},
                        {**self.headers, 'X-Caller-Id': 'other'}):
            self.assertEqual(self.client.get('/v1/calls/' + call_id, headers=headers).status_code, 404)

    def test_disabled_default_never_falls_back(self):
        self.create_account('two')
        self.accounts.patch('org', 'admin', self.account['account_id'], self.account['revision'], {'status': 'disabled'})
        self.assertEqual(self.submit().json()['error'], 'account_disabled')
        self.assertEqual(self.sent, [])

    def test_unknown_survives_restart_without_blocking_other_orders(self):
        self.mode = 'timeout'
        first = self.submit().json()
        self.assertIsNone(first['accepted'])
        self.assertEqual(first['state'], 'acceptance_unknown')
        second = self.create_account('two', default=True)
        self.assertEqual(self.submit().json(), first)
        self.assertEqual(self.submit('new', account_id=second['account_id']).status_code, 200)
        reopened = Calls(Store(str(self.store.path), self.key))
        self.assertEqual(reopened.by_operation('org', 'video-mcp', 'op'), first)
        self.assertEqual(len(self.sent), 2)
        self.assertEqual(self.submit(budget_limit='5').json()['error'], 'unsupported_parameter')

    def test_rejected_releases_reservation_and_legacy_cap_refused(self):
        self.assertEqual(self.submit(budget_limit=None).json()['error'], 'unsupported_parameter')
        self.assertEqual(self.sent, [])
        self.mode = 'reject'
        rejected = self.submit().json()
        self.assertFalse(rejected['accepted'])
        self.mode = 'success'
        self.assertTrue(self.submit('new').json()['accepted'])

    def test_concurrent_keys_not_gated_by_shared_spending(self):
        second = self.create_account('two')

        def reserve(args):
            operation, account = args
            try:
                self.gateway.calls.reserve('org', 'video-mcp', operation, 'task', MODEL,
                                           PAYLOAD, account)
                return 'reserved'
            except Conflict as error:
                return str(error)

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(reserve, [('one', self.account['account_id']), ('two', second['account_id'])]))
        self.assertCountEqual(results, ['reserved', 'reserved'])

    def test_log_summary_is_filtered_and_unknown_is_not_zero(self):
        self.submit()
        logs = self.gateway.calls.list('org')
        self.assertEqual(logs['total'], 1)
        self.assertEqual(logs['summary']['task_count'], 1)
        self.assertEqual(logs['summary']['budget']['amount'], '0.25')
        self.assertEqual(logs['summary']['budget']['unknown_count'], 0)
        self.assertIsNone(logs['summary']['settlement']['amount'])
        self.assertEqual(logs['summary']['settlement']['unknown_count'], 1)
        self.assertEqual(self.gateway.calls.list('org', state='failed')['total'], 0)
        self.assertEqual(self.gateway.calls.list('other')['items'], [])
        self.assertEqual(self.gateway.calls.list('org', search='missing')['items'], [])
        # Pagination changes rows, not the current-filter totals.
        self.assertEqual(self.gateway.calls.list('org', offset=1)['summary'], logs['summary'])
        self.assertNotIn('credential_version', logs['items'][0])

    def test_amounts_and_manual_observation_validation(self):
        self.assertEqual(amount('0e999999999'), '0')
        self.assertEqual(Accounts.registration({'balance': '0e999999999'})['balance'], '0')
        self.assertIn('observed_at', Accounts.registration({'balance': '12.50'}))
        for value in ('NaN', 'Infinity', '-1', '1e99', '0.000000001'):
            with self.assertRaises(ValueError):
                amount(value)
        for value in ('yesterday', '2026-10-16T12:00:00'):
            with self.assertRaises(ValueError):
                Accounts.registration({'balance': '1', 'observed_at': value})

    def test_management_logs_require_management_identity(self):
        management, _ = create_apps(self.gateway, MANAGE, EXECUTE)
        self.submit()
        with TestClient(management) as client:
            headers = {'Authorization': 'Bearer ' + MANAGE, 'X-Organization-Id': 'org', 'X-User-Id': 'admin'}
            response = client.get('/v1/calls', headers=headers)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()['total'], 1)
            queried = client.post('/v1/calls/search', headers=headers, json={'search': 'task', 'limit': 50})
            self.assertEqual(queried.json()['summary'], response.json()['summary'])
            self.assertEqual(client.get('/v1/calls', headers=self.headers).status_code, 401)
            self.assertEqual(client.get('/v1/calls?limit=0', headers=headers).status_code, 400)

    def test_log_filters_and_archived_account_names(self):
        item = self.submit().json()
        self.accounts.patch('org', 'admin', self.account['account_id'], self.account['revision'], {}, archive=True)
        with self.store.connect() as db:
            db.execute('UPDATE channel_calls SET created_at=? WHERE id=?',
                       ('2026-10-16T16:00:00+00:00', item['call_id']))
        query = dict(account=self.account['account_id'], media='video', search='fal.ai',
                     created_from='2026-10-17T00:00:00+08:00', created_before='2026-10-18T00:00:00+08:00')
        rows = self.gateway.calls.list('org', **query)
        self.assertEqual(rows['total'], 1)
        self.assertEqual(rows['items'][0]['account_status'], 'archived')
        self.assertEqual(rows['items'][0]['account_name'], 'fal.ai 账号')
        self.assertEqual(rows['accounts'][0]['status'], 'archived')
        self.assertEqual(self.gateway.calls.list('org', **{**query, 'media': 'image'})['total'], 0)
        self.assertEqual(self.gateway.calls.list('org', created_before='2026-10-17T00:00:00+08:00')['total'], 0)
        self.assertEqual(self.gateway.calls.list('other')['accounts'], [])
        for bounds in ({'created_from': 'bad'}, {'created_from': '2026-10-16T00:00:00'},
                       {'created_from': '2026-10-18T00:00:00Z', 'created_before': '2026-10-17T00:00:00Z'}):
            with self.assertRaises(ValueError):
                self.gateway.calls.list('org', **bounds)

    def test_terminal_observation_is_idempotent(self):
        item = self.submit().json()
        self.gateway.calls.observed(item['call_id'], 'completed')
        first = self.gateway.calls.get('org', item['call_id'])
        self.gateway.calls.observed(item['call_id'], 'in_progress')
        self.gateway.calls.observed(item['call_id'], 'completed')
        after = self.gateway.calls.get('org', item['call_id'])
        self.assertEqual(first, after)
        projected = self.gateway.calls.project(after)
        self.assertIsNone(projected['duration_seconds'])
        self.assertEqual(projected['duration_source'], 'unknown')
        self.assertIsNone(projected['settlement']['amount'])


if __name__ == '__main__':
    unittest.main()
