"""Decision inputs, operator previews, and the service-specific policy."""
import unicodedata
from . import events
from .editions import identifier, identifiers, integer, switch


def text(value, label, limit=120):
    if not isinstance(value, str):
        raise ValueError(f'{label} must be text')
    clean = ' '.join(unicodedata.normalize('NFKC', value).strip().casefold().split())
    if not 1 <= len(clean) <= limit:
        raise ValueError(f'{label} must contain 1–{limit} characters')
    return clean


def integer_field(record, key, maximum, minimum=0):
    return integer(record[key], key, minimum, maximum)


def window(data):
    start = integer_field(data, 'from', 86400)
    end = integer_field(data, 'until', 86400)
    if start >= end:
        raise ValueError('until must follow from')
    return start, end


def settings(data):
    return {'holdout_bp': integer(data.get('holdout_bp', 0), 'holdout_bp', 0, 10000),
            'min_sample': integer(data.get('min_sample', 3), 'min_sample', 1, 500),
            'budget': integer(data.get('budget', 180), 'budget', 1, 3600),
            'scope_floor': integer(data.get('scope_floor', 2), 'scope_floor', 1, 30)}


def assignment_key(request):
    ctx = request['input']
    return request['scope'] + ':' + ctx.get('subject', request['receipt'])


def segment(request):
    return request['segment']


def lease(request, assignment, current):
    return None


def choice(key, score, reason, **details):
    return {'key': key, 'score': round(score, 5), 'reason': reason, **details}


def score_order(options):
    return sorted(options, key=lambda row: (-row['score'], row['key']))


def key_and_label(data):
    return {'key': identifier(data['key'], 'key'), 'label': text(data['label'], 'label')}


def preview(data):
    """Compare inputs without recording real exposures or traffic leases."""
    context_values = context(data['context'])
    options = data['entries']
    if not isinstance(options, list) or not 1 <= len(options) <= 40:
        raise ValueError('entries must contain 1–40 candidate objects')
    candidates, observation_states = {}, {}
    for item in options:
        if not isinstance(item, dict):
            raise ValueError('Each entry must be an object')
        normalized = option(item)
        key = normalized['key']
        if key in candidates:
            raise ValueError('Candidate key is duplicated')
        candidates[key] = normalized
        proposed = item.get('frame')
        if proposed is None:
            observation_states[key] = {'state': 'missing', 'values': {}}
            continue
        if not isinstance(proposed, dict) or not isinstance(proposed.get('payload'), dict):
            raise ValueError('A frame needs a schema version and payload')
        schema = integer(proposed['schema'], 'schema', 1, 99)
        try:
            values = observation(schema, proposed['payload'])
        except (KeyError, TypeError, ValueError):
            observation_states[key] = {'state': 'invalid', 'values': {}}
        else:
            observation_states[key] = {'state': 'fresh', 'values': values, 'schema': schema}
    baseline = identifier(data['baseline'], 'baseline')
    if baseline not in candidates:
        raise ValueError('baseline must identify a candidate')
    config = {'settings': settings(data), 'baseline': baseline, 'entries': candidates}
    order = select(config, context_values, observation_states, {}, integer(data.get('bucket', 0), 'bucket', 0, 9999))
    return {'results': order, 'missing': sorted(set(candidates) - {item['key'] for item in order}),
            'states': {key: frame['state'] for key, frame in observation_states.items()}}


LABELS = ('watch_received', 'estimate_declined', 'pickup_missed')
WINDOW = 1440
SHADOW = False
ACTIONS = dict(stage='stage-watch-intake-offers', publish='publish-intake-offers', bind='bind-receiving-register',
               observe='import-estimate-cohorts', decide='rank-watch-intake-offers', feedback='record-watch-arrival')


def option(data):
    return {**key_and_label(data), 'skills': identifiers(data['skills'], 'skills'),
            'shop': identifier(data['shop'], 'shop'), 'deposit': integer_field(data, 'deposit', 600),
            'slots': integer_field(data, 'slots', 100, 1)}


def observation(schema, data):
    if schema not in (1, 2):
        raise ValueError('Unsupported estimate cohort version')
    outcome = {key: integer_field(data, key, 10000) for key in ('sent', 'received', 'declined')}
    outcome['awaiting'] = integer_field(data, 'awaiting', 10000) if schema == 2 else 0
    outcome['unanswered'] = (integer_field(data, 'expired', 10000) if schema == 2
                             else outcome['sent'] - outcome['received'] - outcome['declined'])
    return outcome


def context(data):
    return {'segment': identifier(data['district'], 'district'), 'watch': identifier(data['movement'], 'movement'),
            'budget': integer_field(data, 'max_deposit', 600), 'needed': integer_field(data, 'quantity', 10, 1)}


def invariant(item, frame, request):
    if frame['state'] != 'fresh':
        return ['receiving_register_stale']
    counts = frame['values']
    ended = counts['received'] + counts['declined'] + counts['unanswered']
    if ended + counts['awaiting'] != counts['sent'] or counts['unanswered'] < 0:
        return ['cohort_partition']
    return []


def maturity(counters):
    """Give conservative bounds if tomorrow's awaiting repairs all miss or all arrive."""
    pending = counters['awaiting']
    total = counters['sent']
    return {'settled': total - pending,
            'minimum_cvr': round(counters['received'] / max(total, 1), 5),
            'maximum_cvr': round((counters['received'] + pending) / max(total, 1), 5)}


def select(active, ask, sources, history, bucket):
    ranked = []
    for key, row in active['entries'].items():
        frame = sources[key]
        if (ask['watch'] not in row['skills'] or ask['budget'] < row['deposit'] or row['slots'] < ask['needed']
                or invariant(row, frame, ask)):
            continue
        values = frame['values']
        bounds = maturity(values)
        mature = bounds['settled']
        conversion = (values['received'] + 1) / (mature + 3)
        historical, samples = events.segment_rate(history.get(key, {}), ask['segment'], LABELS)
        combined = (conversion * min(30, mature) + historical * samples + 0.4 * 5) / (min(30, mature) + samples + 5)
        rank = 100 * combined - row['deposit'] / 20
        ranked.append(choice(key, rank, 'mature_cohort_conversion', shop=row['shop'],
                             matured=mature, right_censored=values['awaiting'], cvr=round(combined, 5), cohort_range=bounds))
    return score_order(ranked)
