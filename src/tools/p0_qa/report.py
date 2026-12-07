"""Render the archive baseline as ``baseline.md``.

The report only restates ``baseline.json`` and the segment records; a value
that was not measured is printed as "not measured", never as zero.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any


MISSING = 'not measured'
TOP_MESSAGES = 6


def number(value: Any, digits: int = 1) -> str:
    if value is None:
        return MISSING
    if isinstance(value, float):
        return f'{value:,.{digits}f}'
    return f'{value:,}'


def percent(value: float | None) -> str:
    return MISSING if value is None else f'{value * 100:.2f}%'


def table(header: Sequence[str], rows: Sequence[Sequence[Any]],
          right: Sequence[int] = ()) -> list[str]:
    lines = ['| ' + ' | '.join(header) + ' |',
             '|' + '|'.join('---:' if index in right else '---'
                            for index in range(len(header))) + '|']
    for row in rows:
        lines.append('| ' + ' | '.join(str(cell).replace('|', '\\|') for cell in row) + ' |')
    return lines


def short(signature: str) -> str:
    """``NoSuchElementException @ MethodInliner$...handleAnonymousObjectRegeneration``."""
    parts = signature.split(' | ')
    if len(parts) == 1:
        return signature
    return f'{parts[0].rsplit(".", 1)[-1]} @ {".".join(parts[1].rsplit(".", 2)[-2:])}'


def _ceiling(cell: Mapping[str, Any] | None) -> str:
    if cell is None:
        return 'none'
    return f'{cell["I"]}/{cell["L"]}/{cell["W"]} -> {cell["severity"]} ({cell["priority"]})'


def _segment_rows(rows: Sequence[Mapping[str, Any]]) -> list[list[str]]:
    lines = []
    for row in rows:
        rate = row['per_day']
        label = row['label'] + (' (live, partial)' if row['state'] != 'finished' else '')
        lines.append([
            label, row.get('started_at') or 'unknown', number(row.get('observed_hours'), 2),
            number(row.get('programs')), number(row.get('passed')), number(row.get('failed')),
            number(row.get('inconclusive')), number(rate['programs']), number(rate['failures']),
            number(row.get('distinct')), number(rate['distinct_signatures'], 2),
            number(row.get('first_seen_count')), number(rate['first_seen_signatures'], 2),
        ])
    return lines


def _pooled_row(pooled: Mapping[str, Any]) -> list[str]:
    rate = pooled['per_day']
    return [
        f'**{pooled["label"]}** ({pooled["segments"]})', '', number(pooled['observed_hours'], 2),
        number(pooled['programs']), number(pooled['passed']), number(pooled['failed']),
        number(pooled['inconclusive']), number(rate['programs']), number(rate['failures']),
        number(pooled['distinct']), number(rate['distinct_signatures'], 2),
        number(pooled['first_seen_count']), number(rate['first_seen_signatures'], 2),
    ]


def render(baseline: Mapping[str, Any], records: Sequence[Mapping[str, Any]],
           evidence: Mapping[str, Mapping[str, Any]], context: Mapping[str, Any]) -> str:
    rows = baseline['segments']
    pooled = baseline['pooled']
    faults = [entry for entry in baseline['signatures'] if entry['kind'] == 'fault']
    inconclusive = [entry for entry in baseline['signatures'] if entry['kind'] != 'fault']
    by_label = {record['label']: record for record in records}
    out: list[str] = []
    add = out.append

    add('# Baseline: archived continuous backend-comparison run')
    add('')
    add(f'Generated {baseline["generated_at"]} by `{context["command"]}` at harness commit '
        f'`{context["harness_commit"]}`{context["dirty"]}.')
    add(f'Source: `{context["base_url"]}` (HTTP GET only; every request is in '
        '`baseline/fetch-log.jsonl`). Machine-readable copy: `baseline/baseline.json`; one '
        'record per segment under `baseline/segments/`.')
    if context.get('offline'):
        add('This file was rebuilt offline: no request was sent, the downloads of the earlier '
            'run were reused from `baseline/cache/` after re-checking the three archive files of '
            'every finished segment against the sha256 recorded when they were fetched, and the '
            'live segment is the snapshot record written then (its files were not re-read).')
    add('')
    add('This is the control for the campaign. It is archived data, not a new run, and it is '
        'not replaced by any estimate: where the archive does not carry a value the tables '
        f'say "{MISSING}". Nothing below is a validated finding or a priority claim.')
    add('')
    add('## 1. Definitions')
    add('')
    for name, text in baseline['definitions'].items():
        add(f'- **{name}**: {text}.')
    add('- **rates** are per observed day of that segment; pooled rates are sums of counts '
        'over the sum of observed hours, not averages of daily rates.')
    add('')

    add('## 2. Integrity of what was read')
    add('')
    integrity = []
    for row in rows:
        record = by_label[row['label']]
        validation = record.get('validation') or {}
        checks = record.get('reconciliation') or []
        failed = [item for item in checks if item['ok'] is False]
        if record['state'] == 'finished':
            source = record['source']['zip']
            manifest = (f'{number(validation.get("files_verified"))} of '
                        f'{number(validation.get("files_listed"))} files, '
                        f'{number(validation.get("bytes_verified"))} bytes')
            status = 'OK' if validation.get('ok') else 'FAILED'
            identity = f'`{source["sha256"][:16]}` ({number(source["size"])} B)'
        else:
            manifest = 'no manifest (live folder)'
            status = 'n/a'
            identity = 'snapshot of raw files'
        integrity.append([row['label'], identity, status, manifest,
                          f'{len(checks) - len(failed)}/{len(checks)}',
                          '; '.join(f'{item["check"]} ({item["detail"]})' for item in failed)
                          or 'none'])
    out += table(['segment', 'zip sha256 (size)', 'manifest', 'verified against zip',
                  'reconciliation checks passed', 'failed checks'], integrity)
    add('')
    add('Reconciliation compares: the `summary.json`/`provenance.json` served next to the zip '
        'with the copies inside it; `stats.json` totals with the entries of `faults.json` and '
        '`inconclusive.json`; `summary.json` with both; `index/findings.jsonl` with the '
        'reports; and every index signature with the signature recomputed from the report '
        'entry by `ci.results.signature` at the harness commit (so later windows key '
        'failures the same way).')
    add('')

    add('## 3. Exposure and daily rates')
    add('')
    header = ['segment', 'run start (UTC)', 'observed h', 'programs', 'passed', 'failed',
              'inconclusive', 'programs/day', 'failures/day', 'distinct sig.',
              'distinct sig./day', 'first-seen sig.', 'first-seen sig./day']
    body = _segment_rows(rows)
    body += [_pooled_row(pooled['finished']), _pooled_row(pooled['finished_after_first']),
             _pooled_row(pooled['all'])]
    out += table(header, body, right=range(2, len(header)))
    add('')
    add('- "distinct sig." and "first-seen sig." count **fault** signatures; inconclusive '
        'entries are kept apart in section 6.')
    add('- In a pooled row "distinct sig." is the number of different signatures over the '
        'pooled segments and "first-seen sig." the sum of the per-segment first sightings.')
    upper = [f'{row["label"]} {number(row.get("upper_bound_hours"), 2)}' for row in rows]
    add('- Observed end: ' + '; '.join(sorted({end for row in rows
                                                for end in row['observed_end']})) + '.')
    add('- Upper bound on exposure (run start to archive creation, or to the fetch for the '
        'live segment), hours: ' + ', '.join(upper) + '.')
    workers = sorted({str(value) for row in rows for value in row['workers']})
    heap = sorted({value for row in rows for value in row['java_opts']})
    add(f'- Workers per segment (resources plan): {", ".join(workers) or MISSING}; '
        f'`JAVA_OPTS` of the run: {", ".join(heap) or MISSING}.')
    compilers = sorted({line for row in rows for text in row['compilers']
                        for line in text.splitlines()})
    add('- Compiler lines recorded by the runs: ' + '; '.join(f'`{line}`' for line in compilers)
        + '.')
    add('- Cumulative distinct fault signatures: '
        + ', '.join(f'{item["label"].removeprefix("segment-")}:{item["cumulative_distinct"]}'
                    for item in baseline['cumulative_distinct']) + '.')
    concentration = baseline['concentration']
    add(f'- Concentration: the most frequent signature holds '
        f'{percent(concentration["top_1_share"])} of all {number(concentration["failures"])} '
        f'failures, the top four {percent(concentration["top_4_share"])}.')
    add('')

    add('## 4. Fault signatures and what keeps each from P0')
    add('')
    add('One row per rough signature, in order of first sighting. "Ceiling" is the best '
        'section 8 row the archived evidence could support (non-regression column, L = LOW, '
        'W unproven = LOW); "if W=HIGH" shows the row if a full workaround battery failed, '
        'still without a regression. No row reaches P0 without R = YES.')
    add('')
    listing = []
    for entry in faults:
        verdict = entry['classification']
        counts = entry['counts']
        listing.append([
            f'`{entry["id"]}`', short(entry['signature']), entry['first_seen'],
            f'{len(counts)}/{len(rows)}', number(entry['occurrences']),
            percent(entry['share_of_failures']),
            number(entry['cross_module']),
            verdict['impact_ceiling'] or 'none', 'L (base)', 'unproven', 'NO',
            _ceiling(verdict['ceiling_now']), _ceiling(verdict['ceiling_if_workaround_high']),
            ', '.join(entry['reported_as']) or 'no',
        ])
    out += table(['id', 'signature (short)', 'first seen', 'segments', 'failures',
                  'share', 'cross-module', 'I ceiling', 'L', 'W', 'R', 'ceiling',
                  'if W=HIGH', 'in reported/'], listing, right=(4, 5, 6))
    add('')
    funnel = baseline['funnel']
    out += table(['step toward P0', 'signatures'], [
        ['distinct fault signatures', funnel['distinct_fault_signatures']],
        ['of these, matching a rough key from reported/', funnel['matching_a_reported_rough_key']],
        ['with compile-only agreement of two other backends (O2 incomplete)',
         funnel['with_compile_only_agreement_of_two_other_backends']],
        ['valid code proven', funnel['valid_code_proven']],
        ['proven regression', funnel['regression_proven']],
        ['W >= MEDIUM', funnel['workaround_at_least_medium']],
        ['P0', funnel['p0']],
    ], right=(1,))
    add('')
    add(f'Note: {funnel["note"]}.')
    add('')
    for entry in faults:
        verdict = entry['classification']
        proof = evidence.get(entry['id']) or {}
        add(f'### `{entry["id"]}` {short(entry["signature"])}')
        add('')
        add('```text')
        add(entry['signature'])
        add('```')
        add(f'- Seen in: ' + ', '.join(f'{label.removeprefix("segment-")}:{count}'
                                       for label, count in entry['counts'].items())
            + f' (total {number(entry["occurrences"])}; {number(entry["cross_module"])} with '
              'dependency modules).')
        add('- Backend outcomes: ' + '; '.join(f'`{key}` x{count}'
                                               for key, count in entry['groups'].items()) + '.')
        add('- Finding kinds: ' + ', '.join(f'{key} x{count}' for key, count
                                            in entry['finding_kinds'].items()) + '.')
        if entry['messages']:
            shown = list(entry['messages'].items())[:TOP_MESSAGES]
            add('- Diagnostics inside this bucket (names and places removed): '
                + '; '.join(f'"{text}" x{count}' for text, count in shown)
                + (f'; and {len(entry["messages"]) - len(shown)} more'
                   if len(entry['messages']) > len(shown) else '') + '.')
        add(f'- Observed: {verdict["observed"]}. Actual class: {verdict["actual_class"]}.')
        add(f'- Expected-behaviour oracle: {verdict["expected_oracle"]}.')
        add(f'- **I**: {verdict["I"]}.')
        add(f'- **L**: {verdict["L"]}.')
        add(f'- **W**: {verdict["W"]}.')
        add(f'- **R**: {verdict["R"]}.')
        add(f'- Ceiling on this evidence: {_ceiling(verdict["ceiling_now"])}; with W = HIGH '
            f'and still no regression: {_ceiling(verdict["ceiling_if_workaround_high"])}. '
            f'P0 route: {verdict["p0_route"]}.')
        add('- Gates: ' + '; '.join(verdict['gates_open']) + '.')
        area = verdict['common_backend']
        add('- Common backend: C1 frames in the rough key: '
            + (', '.join(f'`{frame}`' for frame in area['c1_frames']) or 'none')
            + f'; entries where two KLIB targets fail and JVM accepts (C2 shape): '
              f'{number(area["c2_entries_two_klib_targets_fail_jvm_accepts"])}; '
              f'CB = {area["verdict"]}.')
        if proof:
            lines = proof.get('non_blank_source_lines')
            add(f'- Evidence (first archived example, `{proof["entry"]}`): '
                f'[`{proof["link"]}`]({proof["link"]}), {number(proof.get("files"))} files'
                + (f', dependency modules {", ".join(proof["closure"])}' if proof.get('closure')
                   else '')
                + (f'; source has {number(lines)} non-blank lines (G3: not minimized)'
                   if lines is not None else '')
                + (f'; suppression/internal annotations found: '
                   f'{proof["suppression_or_internal_annotations"]}'
                   if proof.get('suppression_or_internal_annotations') is not None else '')
                + f'. Origin: `{proof["origin"]}`.')
        else:
            add(f'- Evidence: {MISSING} (example not extracted); archived examples: '
                + ', '.join(f'`{example}`' for example in entry['examples']) + '.')
        add('')

    add('## 5. How discovery ran (not a default command)')
    add('')
    discovery = baseline['discovery']
    add(f'Read from the `original_command` of {number(discovery["result_files_read"])} archived '
        '`variants/<backend>/result.json` files (fault entries and their dependency modules '
        'only; passing programs are not archived):')
    add('')
    for backend, options in discovery['options'].items():
        add(f'- `{backend}`: ' + ', '.join(f'`{option}` x{count}'
                                           for option, count in options.items()))
    add('- settings: ' + ', '.join(f'`{key}` x{count}'
                                   for key, count in discovery['settings'].items()))
    add('')
    add('Under guide A6 a failure seen only with these commands is not a finding: the scored '
        'command must reproduce it with default options and default memory.')
    add('')

    add('## 6. Inconclusive entries (kept out of the failure counts)')
    add('')
    out += table(['reason', 'first seen', 'segments', 'entries'],
                 [[entry['signature'], entry['first_seen'],
                   f'{len(entry["counts"])}/{len(rows)}', number(entry['occurrences'])]
                  for entry in inconclusive], right=(3,))
    add('')

    add('## 7. Origin metadata available for replay (guide G2)')
    add('')
    origin_rows = []
    for row in rows:
        origin = baseline['origin'].get(row['label']) or {}
        origin_rows.append([
            row['label'],
            number(origin.get('seed_keys')),
            f'`{origin["generator_commit"]}`' if origin.get('generator_commit') else 'missing',
            'present' if origin.get('command') else 'missing',
            number(origin.get('pickles_in_archive')),
            f'{number(origin.get("fault_entries_with_source"))}/'
            f'{number(origin.get("fault_entries"))}',
            f'{number(origin.get("closure_references_with_source"))}/'
            f'{number(origin.get("closure_references"))}',
            number(origin.get('provider_ledger_entries')),
            'yes' if origin.get('seed_replayable') else 'no',
        ])
    out += table(['segment', 'seed keys in JSON', 'generator commit', 'command/config',
                  'pickles in archive', 'fault sources', 'dependency sources',
                  'provider ledger entries', 'seed-replayable'], origin_rows,
                 right=(1, 4, 7))
    add('')
    replayable = [row['label'] for row in rows
                  if (baseline['origin'].get(row['label']) or {}).get('seed_replayable')]
    missing = sorted({item for origin in baseline['origin'].values()
                      for item in (origin or {}).get('missing_for_seed_replay') or ()})
    add(f'- Segments with a replayable seed: {", ".join(replayable) or "none"}.')
    add('- Missing for seed replay: ' + ('; '.join(missing) or 'nothing') + '.')
    add('- What is archived instead: the generated sources of every fault and of its '
        'dependency modules, the provider ledger (`crossmodule.json`: direct dependency and '
        'closure per program) and the discovery argv. Per G2 a saved `.kt` file is not seed '
        'proof, and compiled providers (`*.klib`, `*.jar`) and pickles (`*.bin`) are excluded '
        'from the zips.')
    live = [row['label'] for row in rows if row['state'] != 'finished']
    for label in live:
        origin = baseline['origin'].get(label) or {}
        add(f'- {label} (live): {number(origin.get("remote_pickles_seen_in_examples"))} `.bin` '
            'pickles were listed next to the fetched examples; they are opaque here and were '
            'neither downloaded nor read.')
    add('')

    add('## 8. `/results/` archives (identified, not counted as days)')
    add('')
    if baseline['mirrors']:
        out += table(['archive', 'zip sha256', 'run', 'checkpoint', 'observed h', 'programs',
                      'failed', 'same zip as', 'same run as', 'signatures not in continuous'],
                     [[item['label'], f'`{item["zip_sha256"][:16]}`', ', '.join(item['runs']),
                       item['checkpoint'], number(item['observed_hours'], 2),
                       number(item['programs']), number(item['failed']),
                       ', '.join(item['same_zip_as']) or 'none',
                       ', '.join(item['same_run_as']) or 'none',
                       number(len(item['signatures_not_in_continuous']))]
                      for item in baseline['mirrors']], right=(4, 5, 6, 9))
        add('')
        add('An archive under `/results/` is matched to the continuous segments by zip sha256 '
            'and by run name. A match is the same day, counted once; a run that is not in '
            '`/continuous/` is listed here and left out of the baseline rates.')
    else:
        add(MISSING)
    add('')

    add('## 9. Known-issue registry')
    add('')
    registry = baseline['registry']
    sources = registry.get('sources') or {}
    add(f'- Seeded from `{(sources.get("bugs") or {}).get("path")}` '
        f'(sha256 `{((sources.get("bugs") or {}).get("sha256") or "")[:16]}`, '
        f'{number(registry["reported_entries"])} entries) and checked against '
        f'`{(sources.get("schema") or {}).get("path")}`; written to '
        f'`{context["registry"]}`. No tracker was queried.')
    add('- Reported entries by language: '
        + (', '.join(f'{language} {number(count)}' for language, count
                     in (registry.get('reported_languages') or {}).items()) or MISSING)
        + '. Entries of other compilers are kept as they are and cannot match a Kotlin key.')
    add(f'- Reported entries with a derivable rough key (a stack trace): '
        f'{number(registry["reported_with_rough_key"])}. The others can only be matched by the '
        'manual duplicate search of G7.')
    add(f'- Baseline fault signatures matching a reported rough key: '
        f'{number(funnel["matching_a_reported_rough_key"])} of '
        f'{number(funnel["distinct_fault_signatures"])}.')
    add('- All baseline signatures are recorded in the registry as "baseline rough signature: '
        'ungraded"; a later window counts a signature as first-seen only if it is in neither '
        'list.')
    add('')

    add('## 10. Gaps and limits of this baseline')
    add('')
    for gap in context['gaps']:
        add(f'- {gap}')
    add('')
    return '\n'.join(out)
