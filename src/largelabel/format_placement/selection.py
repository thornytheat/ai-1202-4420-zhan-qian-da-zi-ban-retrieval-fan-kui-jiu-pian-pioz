from collections import Counter
from dataclasses import replace
from itertools import groupby
from math import log1p

from .contracts import FormatPlacementDecision, FormatPlacementLine


def ordered(placard_candidates, penalty):
    return sorted(placard_candidates, key=lambda item: (*penalty(item), -item.match.relevance, item.label_reference))


def allocate(placard_candidates, limit, amount, reason):
    remaining = amount
    accepted = []
    for placard_candidate in placard_candidates:
        allocated = min(remaining, placard_candidate.entry.placements)
        if allocated > 0:
            accepted.append(FormatPlacementLine(placard_candidate, allocated, reason))
            remaining -= allocated
        if remaining == 0 or len(accepted) == limit:
            break
    return tuple(accepted), remaining


def placed(room_records, limit, quantity, why):
    return tuple(FormatPlacementLine(item, quantity, why) for item in room_records[:limit])


def diversify(room_records, limit, per_group, attribute, penalty):
    remaining = list(room_records)
    used = Counter()
    label_card_issued = []
    while remaining and len(label_card_issued) < limit:
        valid = [item for item in remaining if used[getattr(item.entry, attribute)] < per_group]
        if not valid:
            break
        choice = min(valid, key=lambda c: (*penalty(c, used[getattr(c.entry, attribute)]),
                                           -c.match.relevance, c.label_reference))
        used[getattr(choice.entry, attribute)] += 1
        remaining.remove(choice)
        label_card_issued.append(choice)
    return label_card_issued, dict(used)


def plan(placard_candidates, view, settings):
    if not placard_candidates:
        return FormatPlacementDecision(reasons={'no_candidates': 1})
    return decide(placard_candidates, view, settings)


def proof_scoped(events, current):
    # Only feedback recorded under the same proof content shapes per-item
    # standing; events without a recorded proof predate scoping and still apply.
    return [event for event in events if not event.get('catalog') or not current or event['catalog'] == current]


def recovery_state(events, settings):
    # Large-print priority is a reader-session state: it is not lifted by a new
    # proof alone, only by a located confirmation newer than every pending
    # zero_results report inside the event horizon.
    relevant = sorted((event for event in events if event['kind'] in ('zero_results', 'located')),
                      key=lambda event: event.get('happened', 0), reverse=True)
    pending = 0
    confirmations = 0
    for event in relevant:
        if event['kind'] == 'zero_results' and not confirmations:
            pending += 1
        elif event['kind'] == 'located' and not pending:
            confirmations += 1
        else:
            break
    if not any(event['kind'] == 'zero_results' for event in relevant):
        basis = 'no_recent_zero_results'
    elif pending:
        basis = 'zero_results_unconfirmed'
    else:
        basis = 'located_confirmed'
    return {'active': bool(pending), 'basis': basis, 'pending_zero_results': pending,
            'confirming_locations': confirmations, 'horizon_seconds': settings['event_horizon']}


def decide(placard_candidates, view, settings):
    current = view.catalog_proof
    scoped = proof_scoped(view.events, current)
    negatives = Counter(exhibit_register_row['item_id'] for exhibit_register_row in scoped if exhibit_register_row['kind'] == 'unreadable')
    positives = Counter(exhibit_register_row['item_id'] for exhibit_register_row in scoped if exhibit_register_row['kind'] == 'located')
    recovery = recovery_state(view.events, settings)
    def utility(item):
        choice = item.label_reference
        preference = (3 + positives[choice]) / (6 + positives[choice] + negatives[choice])
        return (-preference, -item.entry.print_size_pt if recovery['active'] else -item.feature.value, -item.match.coverage)

    ranking = ordered(placard_candidates, utility)
    label_card_issued = placed(ranking, view.limit, 1, 'larger_format_priority' if recovery['active'] else 'readable_label')
    return FormatPlacementDecision(label_card_issued, 'legible_label_found', details={'feedback_revision': len(view.events),
                    'previous_zero_results': sum(event['kind'] == 'zero_results' for event in view.events),
                    'print_priority': recovery,
                    'edition_feedback': {'located': sum(positives.values()), 'unreadable': sum(negatives.values()),
                                         'catalog_proof': current or None}})


def explain(plan, placard_candidates, view):
    formats = sorted({card.candidate.entry.print_size_pt for card in plan.lines},reverse=True)
    received = Counter(event['kind'] for event in view.events)
    return {'large_print_choices':formats,'reader_response_counts':dict(received),
            'observed_labels':len(placard_candidates),'uses_more_than_one_format':len(formats)>1}
