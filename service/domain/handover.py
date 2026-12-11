"""Shift handover of outstanding intake receipts across publication editions.

A publication (a new edition/epoch) is the shift boundary. The receipts issued
under the previous edition still carry their answers (received, declined,
missed) or stay awaiting one. A handover reassigns every receipt of the
outgoing batch to exactly one successor counter (candidate/shop) of the new
edition; every successor receives exactly its quota and only receipts whose
originally booked counter it promised to take. When the same counters keep
working under a renamed book the assignment is an identity carry, so the
current shift's intake, decline and awaiting counts stay continuous.

The module also answers the balancing question: how large can the gap between
a counter's intake conversion and the whole batch conversion get in the
unluckiest set of future answers, and which assignment, disturbing at most a
given number of customers, minimises it. All gap arithmetic is exact; only the
displayed percentage points are rounded.
"""
from fractions import Fraction

from ..codec import payload_hash
from ..errors import ServiceError
from . import editions

# At most a dozen receipts, at most four successor counters, each taking one.
MAX_BATCH = 12
MAX_COUNTERS = 4

RECEIVED = 'watch_received'
DECLINED = 'estimate_declined'
MISSED = 'pickup_missed'
SETTLED = (RECEIVED, DECLINED, MISSED)


def configure(db):
    db.execute('''CREATE TABLE IF NOT EXISTS handover(
        handover_number INTEGER PRIMARY KEY,
        handover_id TEXT NOT NULL UNIQUE,
        scope TEXT NOT NULL,
        epoch INTEGER NOT NULL REFERENCES transition(epoch),
        prior_epoch INTEGER NOT NULL,
        at INTEGER NOT NULL,
        batch_size INTEGER NOT NULL,
        moves INTEGER NOT NULL,
        gap_numerator INTEGER NOT NULL,
        gap_denominator INTEGER NOT NULL,
        gap_points REAL NOT NULL,
        digest TEXT NOT NULL
    )''')
    db.execute('''CREATE TABLE IF NOT EXISTS handover_assignment(
        handover_number INTEGER NOT NULL REFERENCES handover(handover_number),
        receipt TEXT NOT NULL,
        origin_item TEXT NOT NULL,
        successor_item TEXT NOT NULL,
        moved INTEGER NOT NULL CHECK(moved IN (0,1)),
        position INTEGER NOT NULL,
        PRIMARY KEY(handover_number, receipt)
    )''')
    db.execute('CREATE INDEX IF NOT EXISTS handover_by_epoch ON handover(scope,epoch)')


# --------------------------------------------------------------------------- #
# Input validation
# --------------------------------------------------------------------------- #

def _integer(data, key, minimum=0, maximum=2 ** 31 - 1, default=None):
    if default is not None and key not in data:
        return default
    return editions.integer(data[key], key, minimum, maximum)


def _parse_counters(data):
    raw = data.get('counters')
    if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_COUNTERS:
        raise ValueError(f'counters must contain 1-{MAX_COUNTERS} successor objects')
    counters = []
    seen = set()
    for entry in raw:
        if not isinstance(entry, dict):
            raise ValueError('Each counter must be an object')
        key = editions.identifier(entry['key'], 'counter')
        if key in seen:
            raise ValueError('counter key is duplicated')
        seen.add(key)
        quota = editions.integer(entry['quota'], 'quota', 1, MAX_BATCH)
        if 'allowed' in entry:
            allowed_raw = entry['allowed']
            if not isinstance(allowed_raw, list) or not allowed_raw:
                raise ValueError('allowed must contain counter identifiers')
            allowed = {editions.identifier(value, 'allowed') for value in allowed_raw}
        else:
            allowed = None  # unrestricted: any origin may be handed to this counter
        counters.append({'key': key, 'quota': quota, 'allowed': allowed})
    if sum(counter['quota'] for counter in counters) > MAX_BATCH:
        raise ValueError(f'total quota cannot exceed {MAX_BATCH} receipts')
    return counters


def _parse_receipts(data):
    raw = data.get('receipts')
    if raw is None:
        return None
    if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_BATCH:
        raise ValueError(f'receipts must contain 1-{MAX_BATCH} identifiers')
    result = [editions.identifier(value, 'receipt') for value in raw]
    if len(result) != len(set(result)):
        raise ValueError('receipt requires unique identifiers')
    return result


def _accepts(counter, origin):
    return counter['allowed'] is None or origin in counter['allowed']


def _moves(batch, chosen):
    origin = {record['receipt']: record['origin'] for record in batch}
    return sum(int(chosen[receipt] != origin[receipt]) for receipt in chosen)


def _counter_views(counters):
    return [{'key': counter['key'], 'quota': counter['quota'],
             'allowed': sorted(counter['allowed']) if counter['allowed'] is not None else None}
            for counter in counters]


def _assignment_view(batch, chosen):
    origin = {record['receipt']: record['origin'] for record in batch}
    return [{'receipt': receipt, 'origin': origin[receipt], 'counter': successor,
             'moved': int(successor != origin[receipt])}
            for receipt, successor in sorted(chosen.items())]


# --------------------------------------------------------------------------- #
# Batch loading and ownership
# --------------------------------------------------------------------------- #

def _load(db, scope, at, epoch):
    """Receipts held in this scope at the given epoch, following handover chain."""
    rows = db.execute('''SELECT r.seq, r.receipt, r.epoch AS born_epoch,
            (SELECT label FROM outcome o WHERE o.receipt=r.receipt AND o.received<=?) AS label
        FROM dispatch_receipt r
        WHERE r.scope=? AND r.item IS NOT NULL AND r.epoch<=? ORDER BY r.seq''',
                      (at, scope, epoch)).fetchall()
    batch = []
    for row in rows:
        owner = owner_at(db, row['receipt'], epoch)
        if owner is None:
            continue
        label = row['label']
        batch.append({'receipt': row['receipt'], 'origin': owner,
                      'state': label if label in SETTLED else 'awaiting'})
    return batch


def load_batch(db, scope, at, receipts=None):
    """Receipts the current shift still holds under the active edition."""
    active = editions.active(db)
    if db.execute('SELECT 1 FROM dispatch_receipt WHERE scope=? LIMIT 1', (scope,)).fetchone() is None:
        raise ServiceError(404, 'unknown_scope', 'No receipts have been issued in this scope')
    batch = _load(db, scope, at, active['epoch'])
    if receipts is not None:
        known = {record['receipt'] for record in batch}
        if len(receipts) != len(known) or any(value not in known for value in receipts):
            raise ServiceError(409, 'handover_batch_mismatch',
                               'The handover must cover exactly the receipts currently held in this scope')
        order = {receipt: index for index, receipt in enumerate(receipts)}
        batch.sort(key=lambda record: order[record['receipt']])
    return batch


def owner_at(db, receipt, epoch):
    """Counter holding a receipt in the requested epoch, walking handover chain."""
    row = db.execute('SELECT item, epoch FROM dispatch_receipt WHERE receipt=?', (receipt,)).fetchone()
    if row is None:
        return None
    owner, current = row['item'], row['epoch']
    steps = db.execute('''SELECT h.epoch, a.successor_item
        FROM handover_assignment a JOIN handover h ON h.handover_number=a.handover_number
        WHERE a.receipt=? AND h.epoch<=? ORDER BY h.handover_number''', (receipt, epoch)).fetchall()
    for step in steps:
        owner, current = step['successor_item'], step['epoch']
    return owner if current == epoch else None


# --------------------------------------------------------------------------- #
# Worst-case balancing gap
# --------------------------------------------------------------------------- #

def _composition(batch, chosen):
    """Per-counter settled/awaiting counts; the gap depends only on these."""
    by_receipt = {record['receipt']: record for record in batch}
    composition = {}
    for receipt, successor in chosen.items():
        record = by_receipt[receipt]
        bucket = composition.setdefault(successor, {'good': 0, 'bad': 0, 'awaiting': 0,
                                                     'awaiting_receipts': []})
        if record['state'] == RECEIVED:
            bucket['good'] += 1
        elif record['state'] == 'awaiting':
            bucket['awaiting'] += 1
            bucket['awaiting_receipts'].append(receipt)
        else:  # declined and missed pickups both count as not received
            bucket['bad'] += 1
    return composition


def worst_gap(batch, chosen):
    """Largest counter-vs-batch intake-rate gap in the unluckiest answers.

    Settled receipts count as recorded (a missed pickup is not received). Each
    awaiting receipt independently answers received or not; the same answer
    feeds its counter and the batch, so future answers form one shared vector.
    The worst case of the convex gap function over that bounded box sits at a
    vertex: each counter's awaiting block arrives in full or not at all.
    """
    composition = _composition(batch, chosen)
    counters = sorted(composition)
    total = len(batch)
    settled_good = sum(bucket['good'] for bucket in composition.values())

    def gap_for(answers):
        batch_good = settled_good + sum(answers.values())
        worst = Fraction(-1)
        worst_key = None
        for key in counters:
            bucket = composition[key]
            size = bucket['good'] + bucket['bad'] + bucket['awaiting']
            good = bucket['good'] + answers.get(key, 0)
            difference = abs(Fraction(good, size) - Fraction(batch_good, total))
            if difference > worst:
                worst, worst_key = difference, key
        return worst, worst_key

    best_gap = Fraction(-1)
    best_key = None
    best_answers = {}
    for mask in range(1 << len(counters)):
        answers = {}
        for index, key in enumerate(counters):
            if mask >> index & 1:
                answers[key] = composition[key]['awaiting']
        gap, key = gap_for(answers)
        if gap > best_gap:
            best_gap, best_key, best_answers = gap, key, dict(answers)

    future = {}
    for key in counters:
        arriving = set(composition[key]['awaiting_receipts'][:best_answers.get(key, 0)])
        for receipt in composition[key]['awaiting_receipts']:
            future[receipt] = receipt in arriving
    return best_gap, best_key, future


def _gap_payload(batch, chosen):
    gap, worst_key, future = worst_gap(batch, chosen)
    return {'gap_numerator': gap.numerator, 'gap_denominator': gap.denominator,
            'gap_points': round(float(gap * 100), 5), 'worst_counter': worst_key,
            'unlucky_answers': future}


# --------------------------------------------------------------------------- #
# Assignment search
# --------------------------------------------------------------------------- #

def _successors_for(record, counters):
    return sorted(counter['key'] for counter in counters if _accepts(counter, record['origin']))


def _integer_worst_gap(composition, quota, total):
    """Exact worst gap scaled by the size LCM so all arithmetic is integer.

    ``composition`` maps a counter key to (good, bad, awaiting). The returned
    value is the worst counter-vs-batch rate gap multiplied by ``scale``.
    """
    keys = sorted(composition)
    scale = 1
    for size in quota.values():
        scale = scale * size // _gcd(scale, size)
    scale = scale * total // _gcd(scale, total)
    settled_good = sum(good for good, _, _ in composition.values())
    total_awaiting = sum(awaiting for _, _, awaiting in composition.values())
    best = -1
    for mask in range(1 << len(keys)):
        answers = {}
        for position, key in enumerate(keys):
            if mask >> position & 1:
                answers[key] = composition[key][2]
        batch_good = settled_good + sum(answers.values())
        for key in keys:
            good, _, _ = composition[key]
            size = quota[key]
            difference = abs((good + answers.get(key, 0)) * scale // size
                             - batch_good * scale // total)
            if difference > best:
                best = difference
    return best, scale


def _gcd(left, right):
    while right:
        left, right = right, left % right
    return left


def search(batch, counters, move_budget):
    """Find the minimum unluckiest-gap assignment within a move budget.

    The batch never exceeds twelve receipts and there are at most four
    counters. A memoised dynamic program assigns receipts one at a time; its
    state is the per-counter (good, bad, awaiting) composition plus used quota,
    which is exactly what determines the worst gap, so equivalent partitions
    are evaluated only once. The objective is (integer-scaled gap, moves).
    """
    quota = {counter['key']: counter['quota'] for counter in counters}
    if sum(quota.values()) != len(batch):
        return None
    keys = [counter['key'] for counter in counters]
    accepts = {key: counter['allowed'] for key, counter in zip(keys, counters)}
    total = len(batch)
    kind_of = {RECEIVED: 0, DECLINED: 1, MISSED: 1}  # awaiting -> 2
    memo = {}
    choices = {}
    empty_counts = tuple((0, 0, 0) for _ in keys)
    empty_loads = tuple(0 for _ in keys)

    def successors_for(record):
        return [key for key in keys
                if accepts[key] is None or record['origin'] in accepts[key]]

    def dp(position, counts, loads, moves):
        if moves > move_budget:
            return None
        if position == total:
            composition = {key: counts[index] for index, key in enumerate(keys)}
            gap, _ = _integer_worst_gap(composition, quota, total)
            return gap, moves
        state = (position, counts, loads, moves)
        cached = memo.get(state)
        if cached is not None:
            return cached
        record = batch[position]
        kind = 2 if record['state'] == 'awaiting' else kind_of[record['state']]
        best_state = None
        for successor in successors_for(record):
            index = keys.index(successor)
            if loads[index] >= quota[successor]:
                continue
            counts_list = list(counts)
            triple = list(counts_list[index])
            triple[kind] += 1
            counts_list[index] = tuple(triple)
            loads_list = list(loads)
            loads_list[index] += 1
            outcome = dp(position + 1, tuple(counts_list), tuple(loads_list),
                         moves + int(successor != record['origin']))
            if outcome is not None and (best_state is None or outcome < best_state[0]):
                best_state = (outcome, successor)
        memo[state] = None if best_state is None else best_state[0]
        if best_state is not None:
            choices[state] = best_state[1]
        return memo[state]

    if dp(0, empty_counts, empty_loads, 0) is None:
        return None
    # Reconstruct the chosen assignment by replaying the recorded decisions.
    counts, loads, moves = empty_counts, empty_loads, 0
    chosen = {}
    for position, record in enumerate(batch):
        successor = choices[(position, counts, loads, moves)]
        index = keys.index(successor)
        chosen[record['receipt']] = successor
        kind = 2 if record['state'] == 'awaiting' else kind_of[record['state']]
        counts_list = list(counts)
        triple = list(counts_list[index])
        triple[kind] += 1
        counts_list[index] = tuple(triple)
        counts = tuple(counts_list)
        loads_list = list(loads)
        loads_list[index] += 1
        loads = tuple(loads_list)
        moves += int(successor != record['origin'])
    return chosen


def verify(batch, counters, proposed):
    """Validate a signed assignment; return (chosen map, None) or (None, reason)."""
    if not isinstance(proposed, list) or len(proposed) != len(batch):
        raise ValueError('assignment must contain one destination per receipt')
    keys = {counter['key'] for counter in counters}
    quota = {counter['key']: counter['quota'] for counter in counters}
    origin = {record['receipt']: record['origin'] for record in batch}
    chosen = {}
    for entry in proposed:
        if not isinstance(entry, dict):
            raise ValueError('Each assignment entry must be an object')
        receipt = editions.identifier(entry['receipt'], 'receipt')
        successor = editions.identifier(entry['counter'], 'counter')
        if receipt in chosen:
            raise ValueError('assignment receipt is duplicated')
        if receipt not in origin:
            raise ServiceError(422, 'handover_batch_mismatch',
                               'The assignment must cover exactly the receipts currently held')
        if successor not in keys:
            return None, 'counter_unknown'
        chosen[receipt] = successor
    if set(chosen) != set(origin):
        raise ServiceError(422, 'handover_batch_mismatch',
                           'The assignment must cover exactly the receipts currently held')
    load = {key: 0 for key in keys}
    for successor in chosen.values():
        load[successor] += 1
    if load != quota:
        return None, 'quota_mismatch'
    counter_by_key = {counter['key']: counter for counter in counters}
    for receipt, successor in chosen.items():
        if not _accepts(counter_by_key[successor], origin[receipt]):
            return None, 'counter_not_allowed'
    return chosen, None


def plan(db, data):
    scope = editions.identifier(data['scope'], 'scope')
    active = editions.active(db)
    at = _integer(data, 'at', default=active['event_time'])
    counters = _parse_counters(data)
    batch = load_batch(db, scope, at, _parse_receipts(data))
    quota_total = sum(counter['quota'] for counter in counters)
    if quota_total != len(batch):
        raise ServiceError(422, 'quota_mismatch',
                           f'Successor quotas ({quota_total}) must cover the {len(batch)} receipts on hand')
    move_budget = _integer(data, 'max_moves', 0, len(batch), default=len(batch))
    base = {'scope': scope, 'at': at, 'epoch': active['epoch'],
            'batch_size': len(batch), 'max_moves': move_budget,
            'counters': _counter_views(counters)}

    proposed = data.get('assignment')
    if proposed is not None:
        chosen, reason = verify(batch, counters, proposed)
        if chosen is None:
            return {**base, 'feasible': False, 'reason': reason, 'assignment': [],
                    'moves': None, 'worst_gap': None}
        return {**base, 'feasible': True, 'assignment': _assignment_view(batch, chosen),
                'moves': _moves(batch, chosen), 'worst_gap': _gap_payload(batch, chosen)}

    chosen = search(batch, counters, move_budget)
    if chosen is None:
        return {**base, 'feasible': False, 'reason': 'no_assignment_within_budget',
                'assignment': [], 'moves': None, 'worst_gap': None}
    return {**base, 'feasible': True, 'assignment': _assignment_view(batch, chosen),
            'moves': _moves(batch, chosen), 'worst_gap': _gap_payload(batch, chosen)}


# --------------------------------------------------------------------------- #
# Applying a signed handover inside the publication transaction
# --------------------------------------------------------------------------- #

def apply(db, scope, at, new_epoch, prior_epoch, plan_data, edition_entries):
    batch = _load(db, scope, at, prior_epoch)
    if plan_data is None:
        entries = set(edition_entries)
        missing = sorted({record['origin'] for record in batch if record['origin'] not in entries})
        if missing:
            raise ServiceError(409, 'handover_required',
                               'Retired counters need an explicit handover before publication: '
                               + ', '.join(missing))
        chosen = {record['receipt']: record['origin'] for record in batch}
    else:
        counters = _parse_counters(plan_data)
        unknown = sorted({counter['key'] for counter in counters
                          if counter['key'] not in set(edition_entries)})
        if unknown:
            raise ServiceError(422, 'unknown_successor',
                               'Successor counters must be candidates of the new edition: '
                               + ', '.join(unknown))
        chosen, reason = verify(batch, counters, plan_data.get('assignment', []))
        if chosen is None:
            raise ServiceError(409, 'handover_infeasible',
                               f'The signed handover is not valid ({reason})')
        gap_cap = plan_data.get('max_gap_points')
        if gap_cap is not None:
            if not isinstance(gap_cap, (int, float)) or isinstance(gap_cap, bool) or not 0 <= gap_cap <= 100:
                raise ValueError('max_gap_points must be a number between 0 and 100')
            gap, _, _ = worst_gap(batch, chosen)
            if gap * 100 > Fraction(str(gap_cap)):
                raise ServiceError(409, 'handover_gap_exceeded',
                                   'The signed arrangement cannot hold the promised worst gap')
    return persist(db, scope, at, new_epoch, prior_epoch, batch, chosen)


def persist(db, scope, at, new_epoch, prior_epoch, batch, chosen):
    if not batch:
        return None
    gap, _, _ = worst_gap(batch, chosen)
    moves = _moves(batch, chosen)
    digest = payload_hash({'scope': scope, 'epoch': new_epoch,
                           'assignment': sorted(chosen.items())})
    handover_id = f'h-{new_epoch}-{digest[:10]}'
    cursor = db.execute('''INSERT INTO handover(handover_id,scope,epoch,prior_epoch,at,batch_size,
        moves,gap_numerator,gap_denominator,gap_points,digest)
        VALUES(?,?,?,?,?,?,?,?,?,?,?)''',
                        (handover_id, scope, new_epoch, prior_epoch, at, len(batch), moves,
                         gap.numerator, gap.denominator, round(float(gap * 100), 5), digest))
    number = cursor.lastrowid
    for position, record in enumerate(batch):
        successor = chosen[record['receipt']]
        db.execute('''INSERT INTO handover_assignment
            (handover_number,receipt,origin_item,successor_item,moved,position)
            VALUES(?,?,?,?,?,?)''',
                   (number, record['receipt'], record['origin'], successor,
                    int(successor != record['origin']), position))
    return {'handover_number': number, 'handover_id': handover_id, 'scope': scope,
            'epoch': new_epoch, 'prior_epoch': prior_epoch, 'batch_size': len(batch),
            'moves': moves, 'worst_gap': _gap_payload(batch, chosen),
            'assignment': _assignment_view(batch, chosen)}


# --------------------------------------------------------------------------- #
# Reads
# --------------------------------------------------------------------------- #

def review(db, data):
    identifier = editions.identifier(data['handover_id'], 'handover_id')
    row = db.execute('SELECT * FROM handover WHERE handover_id=?', (identifier,)).fetchone()
    if row is None:
        raise ServiceError(404, 'unknown_handover', 'Handover does not exist')
    assignments = [dict(item) for item in db.execute(
        'SELECT receipt,origin_item,successor_item AS counter,moved,position '
        'FROM handover_assignment WHERE handover_number=? ORDER BY position',
        (row['handover_number'],))]
    return {'handover_number': row['handover_number'], 'handover_id': row['handover_id'],
            'scope': row['scope'], 'epoch': row['epoch'], 'prior_epoch': row['prior_epoch'],
            'at': row['at'], 'batch_size': row['batch_size'], 'moves': row['moves'],
            'worst_gap': {'gap_numerator': row['gap_numerator'],
                          'gap_denominator': row['gap_denominator'],
                          'gap_points': row['gap_points']},
            'assignment': assignments}


def current_shift(db, data):
    scope = editions.identifier(data['scope'], 'scope')
    active = editions.active(db)
    at = _integer(data, 'at', default=active['event_time'])
    epoch = _integer(data, 'epoch', 1, default=active['epoch'])
    if db.execute('SELECT 1 FROM transition WHERE epoch=?', (epoch,)).fetchone() is None:
        raise ServiceError(404, 'unknown_epoch', 'The requested publication epoch has not existed')
    rows = db.execute('''SELECT r.seq, r.receipt,
            (SELECT label FROM outcome o WHERE o.receipt=r.receipt AND o.received<=?) AS label
        FROM dispatch_receipt r
        WHERE r.scope=? AND r.item IS NOT NULL AND r.epoch<=? ORDER BY r.seq''',
                      (at, scope, epoch)).fetchall()
    counters = {}
    for row in rows:
        owner = owner_at(db, row['receipt'], epoch)
        if owner is None:
            continue
        bucket = counters.setdefault(owner, {'counter': owner, 'received': 0, 'declined': 0,
                                             'missed': 0, 'awaiting': 0, 'total': 0, 'receipts': []})
        bucket['total'] += 1
        bucket['receipts'].append(row['receipt'])
        if row['label'] == RECEIVED:
            bucket['received'] += 1
        elif row['label'] == DECLINED:
            bucket['declined'] += 1
        elif row['label'] == MISSED:
            bucket['missed'] += 1
        else:
            bucket['awaiting'] += 1
    totals = [counters[key] for key in sorted(counters)]
    return {'scope': scope, 'epoch': epoch, 'at': at, 'totals': totals,
            'batch_total': sum(row['total'] for row in totals),
            'received': sum(row['received'] for row in totals),
            'declined': sum(row['declined'] for row in totals),
            'missed': sum(row['missed'] for row in totals),
            'awaiting': sum(row['awaiting'] for row in totals)}
