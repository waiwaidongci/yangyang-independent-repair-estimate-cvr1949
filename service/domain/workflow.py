"""Wire the operator's actions to publication, input, and exposure transactions."""
from ..errors import ServiceError
from . import dispatch, editions, events, handover, live_sources, strategy


def configure(db):
    editions.configure(db)
    live_sources.configure(db)
    dispatch.configure(db)
    events.configure(db)
    handover.configure(db)


def publish(db, data):
    handover_plan = data.get('handover')
    if handover_plan is not None:
        # Snapshot the publication request without the handover payload.
        move_request = {key: value for key, value in data.items() if key != 'handover'}
    else:
        move_request = data
    result = editions.move(db, move_request, dispatch.gate if strategy.SHADOW else None)
    if not result['changed']:
        return result
    current = editions.active(db)
    prior_epoch = result['epoch'] - 1
    # The outgoing shift owns whatever receipts were handed to it (or born in
    # its epoch when no earlier handover exists), so follow the ownership chain.
    scopes = [row['scope'] for row in db.execute(
        '''SELECT DISTINCT scope FROM handover WHERE epoch=?
           UNION
           SELECT DISTINCT scope FROM dispatch_receipt WHERE epoch=?
             AND scope NOT IN (SELECT scope FROM handover WHERE epoch<=?)''',
        (prior_epoch, prior_epoch, prior_epoch))]
    entries = current['entries']
    records = []
    if handover_plan is not None:
        scope = handover_plan.get('scope')
        if scope not in scopes:
            raise ServiceError(422, 'handover_scope_empty',
                               'The handover scope has no receipts from the outgoing shift')
        at = editions.integer(handover_plan.get('at', data['at']), 'at')
        records.append(handover.apply(db, scope, at, result['epoch'], prior_epoch,
                                      handover_plan, entries))
    for scope in scopes:
        if handover_plan is not None and scope == handover_plan.get('scope'):
            continue
        # Same counters under a renamed book keep every receipt automatically.
        record = handover.apply(db, scope, data['at'], result['epoch'], prior_epoch,
                                None, entries)
        if record is not None:
            records.append(record)
    result['handovers'] = [record for record in records if record]
    return result


def diagnose(db, data):
    args = dispatch.parse(data, strategy)
    active = editions.active(db)
    findings = []
    clear = []
    for key, record in active['entries'].items():
        observed = live_sources.view(db, args['scope'], key, args['at'], active['ttl'])
        causes = strategy.invariant(record, observed, args['input'])
        if causes:
            findings.append({'key': key, 'causes': causes, 'state': observed['state'],
                             'generation': observed['generation'], 'sequence': observed.get('sequence'),
                             'observed_at': observed.get('observed_at')})
        else:
            clear.append(key)
    return {'edition': active['edition'], 'epoch': active['epoch'], 'scope': args['scope'],
            'at': args['at'], 'findings': findings, 'clear': clear,
            'violations': sum(len(row['causes']) for row in findings)}


def source_view(db, data):
    scope = editions.identifier(data['scope'], 'scope')
    at = editions.integer(data['at'], 'at')
    active = editions.active(db)
    return {'epoch': active['epoch'], 'edition': active['edition'], 'scope': scope,
            'sources': {key: live_sources.view(db, scope, key, at, active['ttl']) for key in active['entries']}}


ACTIONS = {
    strategy.ACTIONS['stage']: lambda db, data: editions.stage(db, data, strategy),
    strategy.ACTIONS['publish']: publish,
    strategy.ACTIONS['bind']: live_sources.binding,
    strategy.ACTIONS['observe']: lambda db, data: live_sources.ingest(db, data, strategy),
    strategy.ACTIONS['decide']: lambda db, data: dispatch.run(db, data, strategy),
    strategy.ACTIONS['feedback']: lambda db, data: events.attribute(db, data, strategy),
    'diagnose-current-inputs': diagnose,
    'active-edition': lambda db, data: editions.active(db),
    'edition-history': editions.history,
    'edition-changes': editions.changes,
    'activation-at': editions.by_time,
    'edition-quarantine': editions.quarantine,
    'restore-edition': lambda db, data: editions.move(db, data, restore=True),
    'inspect-source': live_sources.report,
    'inspect-frame': live_sources.frame,
    'source-readiness': lambda db, data: live_sources.readiness(db, data, editions.active(db)),
    'observe-scope': source_view,
    'decision-preview': lambda db, data: strategy.preview(data),
    'read-decision-receipt': dispatch.review,
    'compare-receipt-inputs': dispatch.changes_since_receipt,
    'read-feedback-timeline': events.timeline,
    'read-feedback-summary': lambda db, data: events.summary(db, data, strategy),
    'unresolved-feedback': lambda db, data: events.unresolved(db, data, strategy),
    'sample-outcomes': lambda db, data: events.sample(db, data, strategy),
    'plan-intake-handover': handover.plan,
    'read-intake-handover': handover.review,
    'read-shift-intake': handover.current_shift,
}
if strategy.SHADOW:
    ACTIONS['mirror-search-query'] = lambda db, data: dispatch.mirror(db, data, strategy)

REPLAY_ACTIONS = {strategy.ACTIONS[action] for action in ('stage', 'publish', 'bind', 'observe', 'feedback')}
