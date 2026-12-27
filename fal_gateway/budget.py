"""Scoped, metadata-only whole-order prices for Video."""
from decimal import Decimal, localcontext

from . import billing

REFERENCE = 'video.generate.reference'
SYNC = 'video.transform.lip_sync'
OPERATIONS = {billing.H3: REFERENCE, billing.SD2: REFERENCE, billing.LIP: SYNC}


def models(metadata, operation):
    rows = []
    for entry in (metadata or {}).get('capabilities', []):
        model = entry['endpoint_id']
        if (entry['execution_state'] != 'enabled' or entry['operation'] != operation
                or OPERATIONS.get(model) != operation):
            continue
        lip = model == billing.LIP
        resolution = {billing.H3: ['480P'], billing.SD2: ['480p', '720p'],
                      billing.LIP: ['480P', '768P']}[model]
        supported = entry.get('output_resolutions') or resolution
        resolution = [r for r in resolution if r.lower() in {s.lower() for s in supported}]
        if not resolution:
            continue
        rows.append(dict(model_id=model, operation=operation, unit='USD', resolution=resolution,
                         duration_seconds=list(range(4 if model == billing.SD2 else 5, 16)),
                         image_count=[1] if lip else list(range(10)),
                         video_count=[0] if lip else list(range(4)),
                         audio_count=[1] if lip else list(range(4))))
    return rows


def inquiry(value, metadata):
    def error(code, field=None):
        detail = dict(code=code)
        if field:
            detail['field'] = field
        return dict(error=detail), 422

    action = value.get('action')
    if action not in ('list', 'quote'):
        return error('invalid_argument', 'action')
    fields = ['action', 'operation']
    if action == 'quote':
        fields.extend(['model_id', 'count', 'spec'])
    for key in fields:
        if key not in value:
            return error('invalid_argument', key)
    if set(value) - set(fields):
        return error('unsupported_parameter', 'request')
    op = value['operation']
    if op not in (REFERENCE, SYNC):
        return error('capability_not_supported')
    rows = models(metadata, op)
    if action == 'list':
        return dict(source='fal', models=rows), 200
    model, count, spec = value['model_id'], value['count'], value['spec']
    if not isinstance(model, str) or not model:
        return error('invalid_argument', 'model_id')
    row = next((r for r in rows if r['model_id'] == model), None)
    if row is None:
        return error('capability_not_supported')
    if type(count) is not int or count < 1:
        return error('invalid_argument', 'count')
    if not isinstance(spec, dict):
        return error('invalid_argument', 'spec')
    for name, selection in spec.items():
        choices = row.get(name)
        if not isinstance(choices, list):
            return error('unsupported_parameter', 'spec')
        if type(selection) is not type(choices[0]) or selection not in choices:
            return error('invalid_argument', 'spec.' + name)
    for key in ('resolution', 'image_count', 'video_count', 'audio_count', 'duration_seconds'):
        if key not in spec and not (key == 'duration_seconds' and op == SYNC):
            return error('invalid_argument', 'spec.' + key)
    result = dict(source='fal', model_id=model, operation=op, count=count,
                  unit='USD', status='unknown', amount=None, reason=None)
    if op == SYNC:
        # This duration denotes measured audio only. Video omits it when not known.
        if 'duration_seconds' not in spec:
            result['reason'] = 'audio_duration_unknown'
            return result, 200
        if billing.pricing_time() >= billing.VALID_UNTIL:
            result['reason'] = 'pricing_review_required'
            return result, 200
        price = billing.lip_rate(spec['resolution']) * spec['duration_seconds']
    else:
        try:
            calculation = billing.estimate_spec(model, dict(resolution=spec['resolution'],
                duration=spec['duration_seconds'], images=spec['image_count'],
                videos=spec['video_count'], audios=spec['audio_count']))
        except billing.BillingError:
            return error('invalid_argument', 'spec')
        if calculation.get('reason_code'):
            result['reason'] = calculation['reason_code']
            return result, 200
        price = Decimal(calculation['estimate']['amount'])
    with localcontext() as ctx:
        ctx.prec = len(str(count)) + 16
        result.update(status='estimated', amount=format(price * count, 'f'))
    return result, 200
