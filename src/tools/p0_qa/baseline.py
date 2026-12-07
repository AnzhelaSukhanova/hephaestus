"""The baseline of the archived continuous run, computed from segment records.

Rates are per observed wall-clock day. A program is one generated source
program, however many backends compiled it. A signature is the archive's
rough key and nothing more: it is not a deduplicated root cause, not a valid
finding and not a priority. For every fault signature the baseline records
what the archive does and does not show about Impact, Likelihood, Workaround
and Regression, and the best priority that evidence could support.
"""
from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from src.tools.p0_qa.fetch import utc_now
from src.tools.p0_qa.registry import reported_keys, signature_id
from src.tools.p0_qa.severity import priority, severity


SCHEMA = 1
KLIB_BACKENDS = ('js', 'native', 'wasm')
# Guide 15.2 C1: packages whose first Kotlin frame attributes a failure to the common backend.
COMMON_BACKEND_PACKAGES = ('.ir.inline', '.ir.overrides', '.backend.common.lower',
                           '.serialization', '.overrides', '.linkage')
RESOURCE_ERRORS = ('OutOfMemoryError', 'StackOverflowError')
# Options the discovery command adds that a default (scored) command must not carry.
DISCOVERY_ONLY = ('-Xklib-ir-inliner=', '-nowarn', '-J-D', '-Xverify-ir', '-Xdump', '-Xphases')


def per_day(count: float | None, hours: float | None) -> float | None:
    if count is None or not hours:
        return None
    return count * 24 / hours


def parse_groups(key: str) -> dict[str, list[str]]:
    """``crashed=jvm; accepted=js,wasm`` back into status -> backends."""
    groups: dict[str, list[str]] = {}
    for part in key.split('; '):
        status, separator, names = part.partition('=')
        if separator:
            groups[status] = [name for name in names.split(',') if name]
    return groups


def _total(values: Iterable[Any]) -> Any:
    values = list(values)
    if not values or any(value is None for value in values):
        return None
    return sum(values)


def segment_row(record: Mapping[str, Any]) -> dict[str, Any]:
    runs = record.get('runs') or []
    faults = {key: item for key, item in (record.get('signatures') or {}).items()
              if item['kind'] == 'fault'}
    inconclusive = {key: item['count'] for key, item in (record.get('signatures') or {}).items()
                    if item['kind'] == 'inconclusive'}
    starts = sorted(run['started_at'] for run in runs if run.get('started_at'))
    hours = _total(run.get('observed_hours') for run in runs)
    row = {
        'label': record['label'],
        'state': record['state'],
        'runs': [run['name'] for run in runs],
        'started_at': starts[0] if starts else None,
        'observed_hours': hours,
        'upper_bound_hours': _total(run.get('upper_bound_hours') for run in runs),
        'observed_end': sorted({str(run.get('observed_end')) for run in runs}),
        'programs': _total(run.get('programs') for run in runs),
        'passed': _total(run['totals'].get('passed') for run in runs),
        'failed': _total(run['totals'].get('failed') for run in runs),
        'inconclusive': _total(run['totals'].get('inconclusive') for run in runs),
        'workers': sorted({run.get('workers') for run in runs if run.get('workers')}),
        'java_opts': sorted({run.get('java_opts') for run in runs if run.get('java_opts')}),
        'compilers': sorted({(run.get('info') or {}).get('compiler') or '?' for run in runs}),
        'fault_signatures': sorted(faults),
        'inconclusive_reasons': inconclusive,
        'integrity_ok': (record.get('validation') or {}).get('ok'),
        'reconciliation_failed': [item['check'] for item in record.get('reconciliation') or ()
                                  if item['ok'] is False],
    }
    return row


def _rates(row: dict[str, Any]) -> None:
    hours = row.get('observed_hours')
    row['per_day'] = {
        'programs': per_day(row.get('programs'), hours),
        'failures': per_day(row.get('failed'), hours),
        'inconclusive': per_day(row.get('inconclusive'), hours),
        'distinct_signatures': per_day(row.get('distinct'), hours),
        'first_seen_signatures': per_day(row.get('first_seen_count'), hours),
    }


def pool(rows: Sequence[Mapping[str, Any]], label: str) -> dict[str, Any]:
    """Counts and exposure of several segments together; rates are sums over sums."""
    distinct: set[str] = set()
    for row in rows:
        distinct.update(row['fault_signatures'])
    pooled = {
        'label': label,
        'segments': len(rows),
        'observed_hours': _total(row.get('observed_hours') for row in rows),
        'programs': _total(row.get('programs') for row in rows),
        'passed': _total(row.get('passed') for row in rows),
        'failed': _total(row.get('failed') for row in rows),
        'inconclusive': _total(row.get('inconclusive') for row in rows),
        'distinct': len(distinct),
        'first_seen_count': sum(row['first_seen_count'] for row in rows),
    }
    _rates(pooled)
    return pooled


# ----------------------------------------------------------------------------- classification


def common_backend_hint(text: str) -> list[str]:
    """Frames of a rough signature that sit in a guide 15.2 C1 package."""
    frames = [part.strip() for part in text.split(' | ')[1:]]
    return [frame for frame in frames
            if frame.startswith('org.jetbrains.kotlin.')
            and any(package + '.' in '.' + frame for package in COMMON_BACKEND_PACKAGES)]


def discovery_only_options(discovery: Mapping[str, Any], backends: Iterable[str]) -> list[str]:
    options: set[str] = set()
    for backend in backends:
        for option in (discovery.get('options') or {}).get(backend) or ():
            if option.startswith(DISCOVERY_ONLY):
                options.add(f'{backend}: {option}')
    return sorted(options)


def classify(text: str, item: Mapping[str, Any], discovery: Mapping[str, Any],
             origin_missing: Sequence[str], heap: Sequence[str],
             compiler_origins: Sequence[str] = ()) -> dict[str, Any]:
    """What the archive shows about one fault signature, and what it does not.

    Every value is a ceiling under guide A2: unproven validity, an untested
    workaround or a single observed compiler version cannot raise a score.
    """
    kinds = {kind for key in item['finding_kinds'] for kind in key.split('+')}
    failing: Counter[str] = Counter()
    crashing: Counter[str] = Counter()
    others_accept = 0
    others_reject = 0
    klib_fail_jvm_ok = 0
    for key, count in item['groups'].items():
        groups = parse_groups(key)
        crashed = set(groups.get('crashed', ()))
        rejected = set(groups.get('rejected', ()))
        bad = crashed | rejected
        good = set(groups.get('accepted', ()))
        failing.update({backend: count for backend in bad})
        crashing.update({backend: count for backend in crashed})
        if bad and len(good) >= 2:
            others_accept += count
        if crashed and rejected:
            others_reject += count
        if 'jvm' in good and len(bad & set(KLIB_BACKENDS)) >= 2:
            klib_fail_jvm_ok += count
    backends = ','.join(sorted(failing)) or 'none recorded'
    entries = sum(item['groups'].values())
    resource = any(name in text for name in RESOURCE_ERRORS)
    if 'crash' in kinds:
        observed = (f'compiler exception on {",".join(sorted(crashing)) or "none recorded"} '
                    '(discovery command)')
        if others_reject:
            observed += (f'; in {others_reject} of {entries} entries other backends rejected '
                         'the same source with an ordinary error, so those programs may be '
                         'invalid')
        actual = 'INTERNAL_ERROR candidate'
        impact = 'L' if resource else 'H'
        impact_note = ('G9: resource exhaustion is capped at LOW unless the stated regression '
                       'exception is proven' if resource else
                       'HIGH needs valid code (independent oracle) and the same exception from '
                       'the default command; the archive shows neither')
    elif kinds & {'status_mismatch', 'unexpected_rejection', 'unexpected_acceptance'}:
        observed = f'backends disagree on acceptance; rejecting: {backends}'
        actual = 'RED on some backends, accepted by others'
        impact = 'M'
        impact_note = ('MEDIUM at most: a false rejection (E proper, A RED) or an accepted '
                       'invalid program (E RED, A proper); which side is wrong is not '
                       'established and nothing was executed')
    else:
        observed = f'all listed backends reject, with different diagnostics ({backends})'
        actual = 'RED everywhere (diagnostic text differs)'
        impact = None
        impact_note = ('no scored impact: expected RED and actual RED is not a bug (section 4) '
                       'and message text is excluded (section 3.3), unless an oracle shows '
                       'the program is valid')
    if others_accept:
        oracle = (f'O2 incomplete: in {others_accept} of {entries} entries at least two '
                  'other backends accepted the same source, but no output was produced or '
                  'compared; a JVM-only disagreement with the KLIB backends also needs O1, O3 '
                  'or O5')
    else:
        oracle = 'none: no backend pair with compile agreement and compared output'
    extra = discovery_only_options(discovery, crashing if 'crash' in kinds else failing)
    gates = [
        'G1 open: no 3/3 clean-directory reproduction with a default command'
        + (f' (archived argv carries {", ".join(extra)})' if extra else ''),
        'G2 open: ' + ('; '.join(origin_missing) if origin_missing
                       else 'seed, commit and configuration present but replay not attempted'),
        'G3 open: not minimized',
        'G5 partial: compiler origin per provenance is '
        + (', '.join(compiler_origins) or 'not recorded') + '; no distribution sha256 is '
        'archived, and the campaign target is the toolkit prerelease at the first window',
        'G6 open: discovery ran with a non-default heap (' + (', '.join(heap) or 'unknown')
        + '); a scored run needs default memory',
        'G7 open: no YouTrack duplicate search; registry match is by rough key only',
    ]
    if resource:
        gates.append('G9: resource-exhaustion class')
    hint = common_backend_hint(text)
    result: dict[str, Any] = {
        'observed': observed,
        'actual_class': actual,
        'expected_oracle': oracle,
        'impact_ceiling': impact,
        'I': impact_note,
        'L': 'LOW at most: generated case with no prevalence evidence (section 5); every '
             'non-default option the failure turns out to need lowers it further (A6)',
        'W': 'unproven: no W1-W7 battery was run, so W cannot be scored above LOW (A2, A7)',
        'R': 'NO: one compiler version observed; no V_good/V_bad pair, no first-bad version '
             '(section 7)',
        'gates_open': gates,
        'common_backend': {
            'c1_frames': hint,
            'c2_entries_two_klib_targets_fail_jvm_accepts': klib_fail_jvm_ok,
            'verdict': 'NO on archived evidence (attribution needs C1-C4 on a default '
                       'reproduction)',
        },
    }
    if impact is None:
        result['ceiling_now'] = None
        result['ceiling_if_workaround_high'] = None
        result['p0_route'] = 'none while expected and actual are both RED'
        return result
    result['ceiling_now'] = _cell(impact, 'L', 'L', False)
    result['ceiling_if_workaround_high'] = _cell(impact, 'L', 'H', False)
    if impact == 'H':
        result['p0_route'] = ('Route R only: prove validity, R = YES on adjacent pinned '
                              'releases, and W >= MEDIUM')
    elif impact == 'M':
        result['p0_route'] = ('Route R only: prove which side is wrong, R = YES on adjacent '
                              'pinned releases, and W = HIGH (full battery)')
    else:
        result['p0_route'] = 'none: LOW impact has no P0 row at LOW likelihood'
    return result


def _cell(impact: str, likelihood: str, workaround: str, regression: bool) -> dict[str, Any]:
    return {'I': impact, 'L': likelihood, 'W': workaround, 'R': regression,
            'severity': severity(impact, likelihood, workaround, regression),
            'priority': priority(impact, likelihood, workaround, regression)}


# ----------------------------------------------------------------------------- baseline


def _pooled_discovery(records: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    options: dict[str, Counter[str]] = {}
    settings: Counter[str] = Counter()
    results = 0
    for record in records:
        discovery = record.get('discovery') or {}
        results += discovery.get('result_files_read') or 0
        settings.update(discovery.get('settings') or {})
        for backend, counts in (discovery.get('options') or {}).items():
            options.setdefault(backend, Counter()).update(counts)
    return {'result_files_read': results,
            'options': {backend: dict(counter.most_common())
                        for backend, counter in sorted(options.items())},
            'settings': dict(settings.most_common())}


def build_baseline(records: Sequence[Mapping[str, Any]], registry: Mapping[str, Any],
                   mirrors: Sequence[Mapping[str, Any]] = ()) -> dict[str, Any]:
    """Chronological per-segment rows, pooled rates and one entry per rough signature."""
    ordered = sorted(records, key=lambda record: (
        min((run.get('started_at') or '9999' for run in record.get('runs') or ()),
            default='9999'), record['label']))
    reported = reported_keys(registry)
    discovery = _pooled_discovery(ordered)
    seen: dict[str, str] = {}
    rows: list[dict[str, Any]] = []
    signatures: dict[str, dict[str, Any]] = {}
    for record in ordered:
        row = segment_row(record)
        first_seen: list[str] = []
        known: list[str] = []
        for key in row['fault_signatures']:
            if key in reported:
                known.append(key)
            elif key not in seen:
                first_seen.append(key)
            seen.setdefault(key, row['label'])
        row['distinct'] = len(row['fault_signatures'])
        row['first_seen'] = first_seen
        row['first_seen_count'] = len(first_seen)
        row['known_in_registry'] = known
        _rates(row)
        rows.append(row)
        for key, item in (record.get('signatures') or {}).items():
            entry = signatures.setdefault(key, {
                'id': signature_id(key), 'signature': key, 'kind': item['kind'],
                'first_seen': row['label'], 'counts': {}, 'occurrences': 0, 'cross_module': 0,
                'finding_kinds': Counter(), 'groups': Counter(), 'messages': Counter(),
                'examples': [], 'error_head': item.get('error_head') or [],
                'reported_as': reported.get(key, []),
            })
            entry['counts'][row['label']] = item['count']
            entry['occurrences'] += item['count']
            entry['cross_module'] += item['cross_module']
            for field in ('finding_kinds', 'groups', 'messages'):
                entry[field].update(item.get(field) or {})
            if len(entry['examples']) < 3:
                entry['examples'].extend(f'{row["label"]}:{example}'
                                         for example in item['examples'][:1])
    finished = [row for row in rows if row['state'] == 'finished']
    failures = sum(row['failed'] or 0 for row in rows)
    origin_missing = sorted({missing for record in ordered
                             for missing in (record.get('origin') or {})
                             .get('missing_for_seed_replay') or ()})
    heap = sorted({option for row in rows for option in row['java_opts']})
    compiler_origins = sorted({str(origin) for record in ordered
                               if (origin := (record.get('provenance') or {})
                                   .get('compiler_origin'))})
    listed: list[dict[str, Any]] = []
    for entry in signatures.values():
        for field in ('finding_kinds', 'groups', 'messages'):
            entry[field] = dict(entry[field].most_common())
        if entry['kind'] == 'fault':
            entry['share_of_failures'] = entry['occurrences'] / failures if failures else None
            first = next(record for record in ordered if record['label'] == entry['first_seen'])
            entry['classification'] = classify(
                entry['signature'], entry, discovery,
                (first.get('origin') or {}).get('missing_for_seed_replay') or origin_missing,
                heap, compiler_origins)
        listed.append(entry)
    order = {row['label']: index for index, row in enumerate(rows)}
    listed.sort(key=lambda entry: (entry['kind'] != 'fault', order[entry['first_seen']],
                                   -entry['occurrences']))
    faults = [entry for entry in listed if entry['kind'] == 'fault']
    cumulative: list[dict[str, Any]] = []
    total = 0
    for row in rows:
        total += row['first_seen_count']
        cumulative.append({'label': row['label'], 'cumulative_distinct': total})
    top = sorted((entry['occurrences'] for entry in faults), reverse=True)
    return {
        'schema': SCHEMA,
        'generated_at': utc_now(),
        'definitions': {
            'program': 'one generated source program (stats.json passed + failed + '
                       'inconclusive); the four backends compiling it do not multiply it',
            'failure': 'one entry of faults.json (a program with at least one finding)',
            'signature': 'ci.results.signature: root-cause exception + top three frames, or '
                         '"<oracle>: <finding kinds>"; a rough bucket, not a root cause',
            'first_seen': 'a fault signature absent from every earlier segment and from the '
                          'rough keys derivable from reported/bugs.json',
            'day': '24 observed hours: run start (UTC stamp in the run name) to the last '
                   'retained program file (finished) or to Last-Modified of stats.json (live)',
        },
        'segments': rows,
        'pooled': {
            'finished': pool(finished, 'finished segments'),
            'all': pool(rows, 'finished + live partial'),
            'finished_after_first': pool(finished[1:], 'finished segments after the first'),
        },
        'cumulative_distinct': cumulative,
        'concentration': {
            'failures': failures,
            'top_1_share': top[0] / failures if failures and top else None,
            'top_4_share': sum(top[:4]) / failures if failures and top else None,
        },
        'signatures': listed,
        'funnel': {
            'distinct_fault_signatures': len(faults),
            'matching_a_reported_rough_key': sum(1 for entry in faults if entry['reported_as']),
            'with_compile_only_agreement_of_two_other_backends': sum(
                1 for entry in faults
                if entry['classification']['expected_oracle'].startswith('O2')),
            'valid_code_proven': 0,
            'regression_proven': 0,
            'workaround_at_least_medium': 0,
            'p0': 0,
            'note': 'the last four are zero because the archive holds no default-command '
                    'reproduction, no second compiler version and no workaround battery; '
                    'they are counts of evidence, not of what a later check might find',
        },
        'discovery': discovery,
        'origin': {record['label']: record.get('origin') for record in ordered},
        'mirrors': list(mirrors),
        'registry': {
            'reported_entries': len(registry.get('reported') or ()),
            'reported_languages': dict(Counter(
                str(entry.get('language') or 'not recorded')
                for entry in registry.get('reported') or ()).most_common()),
            'reported_with_rough_key': sum(len(ids) for ids in reported.values()),
            'sources': registry.get('sources'),
        },
    }


def mirror_view(record: Mapping[str, Any], continuous: Sequence[Mapping[str, Any]]
                ) -> dict[str, Any]:
    """How a ``/results/`` archive relates to the continuous segments, by identity."""
    runs = {run['name'] for run in record.get('runs') or ()}
    digest = record['source']['zip']['sha256']
    same_zip = [item['label'] for item in continuous
                if (item.get('source') or {}).get('zip', {}).get('sha256') == digest]
    same_run = [item['label'] for item in continuous
                if runs & {run['name'] for run in item.get('runs') or ()}]
    known = {key for item in continuous for key in item.get('signatures') or {}}
    row = segment_row(record)
    return {
        'label': record['label'],
        'zip_sha256': digest,
        'runs': sorted(runs),
        'checkpoint': (record.get('provenance') or {}).get('checkpoint'),
        'stop_reason': (record.get('provenance') or {}).get('stop_reason'),
        'generator_commit': (record.get('provenance') or {}).get('hephaestus_commit'),
        'started_at': row['started_at'],
        'observed_hours': row['observed_hours'],
        'programs': row['programs'],
        'failed': row['failed'],
        'inconclusive': row['inconclusive'],
        'same_zip_as': same_zip,
        'same_run_as': same_run,
        'integrity_ok': row['integrity_ok'],
        'signatures': sorted(record.get('signatures') or {}),
        'signatures_not_in_continuous': sorted(set(record.get('signatures') or {}) - known),
        'counted_in_baseline': False,
    }
