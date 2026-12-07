"""Archive import, baseline and known-issue registry (``src.tools.p0_qa``).

Every archive here is synthetic and packed by ``ci.results.collect``: these
are harness tests, never findings.
"""
from collections.abc import Mapping
import hashlib
import json
from pathlib import Path
import re
import zipfile

import pytest

from ci import results
from src.tools.p0_qa import __main__ as cli
from src.tools.p0_qa import archive, baseline as baselines, registry as registries
from src.tools.p0_qa.fetch import ReadOnlyFetcher
from tests.test_p0_fetch import BASE, FakeServer


ROOT = Path(__file__).resolve().parents[1]
RUNS = ('kotlin-2.5.0-RC-backend-comparison-20261123T134326Z',
        'kotlin-2.5.0-RC-backend-comparison-20261124T135001Z',
        'kotlin-2.5.0-RC-backend-comparison-20261125T140518Z')
CRASH = '\n'.join([
    'exception: java.lang.RuntimeException: Exception while generating code',
    '\tat org.jetbrains.kotlin.backend.jvm.codegen.FunctionCodegen.generate(FunctionCodegen.kt:57)',
    'Caused by: java.util.NoSuchElementException: Array is empty.',
    '\tat kotlin.collections.ArraysKt___ArraysKt.last(_Arrays.kt:1234)',
    '\tat org.jetbrains.kotlin.codegen.inline.MethodInliner.doInline(MethodInliner.kt:99)',
    '\tat org.jetbrains.kotlin.codegen.inline.MethodInliner.inline(MethodInliner.kt:77)',
    '\tat org.jetbrains.kotlin.codegen.inline.InlineCodegen.inline(InlineCodegen.kt:55)',
])
CRASH_KEY = ('java.util.NoSuchElementException | kotlin.collections.ArraysKt___ArraysKt.last | '
             'org.jetbrains.kotlin.codegen.inline.MethodInliner.doInline | '
             'org.jetbrains.kotlin.codegen.inline.MethodInliner.inline')
LOWERING = '\n'.join([
    'exception: java.lang.IllegalStateException: no symbol',
    '\tat org.jetbrains.kotlin.backend.common.lower.LocalDeclarationsLowering.lower(L.kt:1)',
    '\tat org.jetbrains.kotlin.ir.inline.FunctionInlining.visitCall(F.kt:2)',
    '\tat org.jetbrains.kotlin.cli.Main.run(Main.kt:3)',
])
LOWERING_KEY = results.crash_signature(LOWERING)
MISMATCH_KEY = 'backend-comparison: status_mismatch'


def crash(text: str, closure: list[int], groups: Mapping[str, list[str]]) -> dict:
    return {'error': text, 'oracle': 'backend-comparison', 'programs': {},
            'comparison_dependencies': {'direct': closure[0] if closure else None,
                                        'closure': closure},
            'comparison': {'groups': groups,
                           'findings': [{'kind': 'crash', 'diagnostics': [text]}]}}


def mismatch() -> dict:
    return {'error': "Backend acceptance differs: {'accepted': ('js',)}",
            'oracle': 'backend-comparison', 'programs': {},
            'comparison_dependencies': {'direct': None, 'closure': []},
            'comparison': {'groups': {'accepted': ['js', 'wasm'], 'rejected': ['jvm']},
                           'findings': [{'kind': 'status_mismatch', 'diagnostics': [
                               "src/d5/program.kt:3:7: error: unresolved reference 'x'"]}]}}


JVM_ONLY = {'crashed': ['jvm'], 'accepted': ['js', 'native', 'wasm']}
KLIB_ONLY = {'crashed': ['js', 'wasm'], 'accepted': ['jvm', 'native']}


def write(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(data, bytes):
        path.write_bytes(data)
    else:
        path.write_text(data if isinstance(data, str) else json.dumps(data))


def make_bugs(bugs: Path, run: str, faults: Mapping[str, dict], passed: int = 6) -> Path:
    """A raw ``bugs/`` folder as the fuzzer leaves it: reports, sources, pickles, binaries."""
    folder = bugs / run
    inconclusive = {'90': {'error': 'empty range', 'program': None,
                           'oracle': 'backend-comparison',
                           'inconclusive_reason': 'generation_failed', 'comparison': {}}}
    write(folder / 'faults.json', faults)
    write(folder / 'inconclusive.json', inconclusive)
    write(folder / 'stats.json', {
        'Info': {'name': run, 'bugs': '/opt/hephaestus/bugs',
                 'compiler': 'jvm: info: kotlinc-jvm 2.5.0-RC'},
        'totals': {'passed': passed, 'failed': len(faults), 'inconclusive': 1}})
    write(folder / 'crossmodule.json', {'1': {'direct': None, 'closure': []}})
    write(folder / 'resources.json', {'plan': {'workers': 12, 'java_opts': '-Xmx2048m'}})
    members = set(faults) | {str(dependency) for entry in faults.values()
                             for dependency in entry['comparison_dependencies']['closure']}
    for pid in sorted(members):
        write(folder / pid / 'program.kt', f'package src.d{pid}\n\nfun main() {{}}\n')
        write(folder / pid / 'program.kt.bin', b'opaque pickle')
        write(folder / pid / 'variants/jvm/d.jar', b'PK jar')
        write(folder / pid / 'variants/jvm/result.json', {
            'backend': 'jvm', 'settings': {'backend': 'jvm', 'inlining_mode': 'full'},
            'original_command': ['/opt/k/bin/kotlinc-jvm', '-nowarn', '-d', '/tmp/x/out.jar',
                                 '-Xfriend-paths=/tmp/x/dep.jar', '/tmp/x/program.kt']})
    return bugs


def pack(bugs: Path, out: Path) -> dict[str, bytes]:
    """The three published files of a finished segment."""
    results.collect(bugs, out)
    return {name: (out / name).read_bytes() for name in cli.ARCHIVE_FILES}


@pytest.fixture
def first(tmp_path: Path) -> dict[str, bytes]:
    bugs = make_bugs(tmp_path / 'first', RUNS[0], {
        '3': crash(CRASH, [1], JVM_ONLY), '4': crash(CRASH, [], JVM_ONLY), '5': mismatch()})
    return pack(bugs, tmp_path / 'first-out')


def imported(files: Mapping[str, bytes], tmp_path: Path, label: str = 'segment-1') -> dict:
    package = tmp_path / f'{label}.zip'
    package.write_bytes(files[results.ARCHIVE])
    return archive.import_archive(package, label, {
        name: files[name] for name in ('summary.json', 'provenance.json')})


# ----------------------------------------------------------------------------- archive import


def test_a_collected_archive_validates_and_reconciles(first, tmp_path: Path) -> None:
    record = imported(first, tmp_path)
    validation = record['validation']
    assert validation['ok'] is True
    assert validation['files_verified'] == validation['files_listed'] > 0
    assert validation['missing_in_zip'] == validation['mismatched'] == []
    assert [item for item in record['reconciliation'] if item['ok'] is not True] == []
    run, = record['runs']
    # One generated source program counts once, whatever number of backends compiled it.
    assert run['programs'] == 6 + 3 + 1
    assert run['totals'] == {'passed': 6, 'failed': 3, 'inconclusive': 1}
    assert (run['workers'], run['java_opts']) == (12, '-Xmx2048m')
    assert run['started_at'] == '2026-11-23T13:43:26Z'
    assert {key: (item['kind'], item['count']) for key, item in record['signatures'].items()} == {
        CRASH_KEY: ('fault', 2), MISMATCH_KEY: ('fault', 1),
        'inconclusive: generation_failed': ('inconclusive', 1)}
    assert record['signatures'][CRASH_KEY]['groups'] == {
        'accepted=js,native,wasm; crashed=jvm': 2}
    assert record['signatures'][CRASH_KEY]['cross_module'] == 1
    assert record['signatures'][MISMATCH_KEY]['messages'] == {'error: unresolved reference <q>': 1}


def test_missing_origin_metadata_is_reported_not_reconstructed(first, tmp_path: Path) -> None:
    origin = imported(first, tmp_path)['origin']
    assert origin['seed_keys'] == 0 and origin['seed_replayable'] is False
    assert origin['pickles_in_archive'] == 0
    assert (origin['fault_entries'], origin['fault_entries_with_source']) == (3, 3)
    assert (origin['closure_references'], origin['closure_references_with_source']) == (1, 1)
    assert origin['provider_ledger_entries'] == 1
    missing = ' '.join(origin['missing_for_seed_replay'])
    assert 'seed (no seed key' in missing
    # ci.results records a commit only when the collector runs inside a checkout that has one;
    # whatever it recorded is passed through untouched.
    provenance = json.loads(first['provenance.json'])['hephaestus']
    assert origin['generator_commit'] == provenance.get('commit')
    assert origin['command'] == provenance.get('command')
    assert ('generator commit' in missing) == (not provenance.get('commit'))


def test_discovery_options_are_read_with_paths_blanked(first, tmp_path: Path) -> None:
    discovery = imported(first, tmp_path)['discovery']
    assert discovery['options']['jvm'] == {
        '-nowarn': 4, '-d': 4, '-Xfriend-paths=<path>': 4}
    assert discovery['settings'] == {'inlining_mode="full"': 4}
    assert discovery['launchers'] == {'kotlinc-jvm': 4}


def rewritten(files: Mapping[str, bytes], scratch: Path, data: bytes) -> dict[str, bytes]:
    """The same archive with the source of program 3 replaced by ``data``."""
    scratch.mkdir()
    source, target = scratch / 'old.zip', scratch / 'new.zip'
    changed = dict(files)
    source.write_bytes(files[results.ARCHIVE])
    with zipfile.ZipFile(source) as old, zipfile.ZipFile(target, 'w') as new:
        for info in old.infolist():
            name = info.filename
            new.writestr(info, data if name.endswith('/3/program.kt') else old.read(name))
    changed[results.ARCHIVE] = target.read_bytes()
    return changed


def test_a_changed_member_fails_the_manifest_check(first, tmp_path: Path) -> None:
    changed = rewritten(first, tmp_path / 'scratch', b'package tampered\n')
    record = imported(changed, tmp_path)
    assert record['validation']['ok'] is False
    assert [item['path'] for item in record['validation']['mismatched']] == [
        f'{RUNS[0]}/3/program.kt']


def test_a_served_summary_that_is_not_the_zipped_one_is_flagged(first, tmp_path: Path) -> None:
    files = dict(first)
    files['summary.json'] = first['summary.json'] + b' '
    failed = [item['check'] for item in imported(files, tmp_path)['reconciliation']
              if item['ok'] is False]
    assert failed == ['served summary.json is the file inside the zip']


def test_seed_keys_are_found_in_json_but_not_in_program_paths() -> None:
    found: list[str] = []
    value = {'programs': {'/tmp/seedling/src/d1/program.kt': True, 'reseed.kt': False},
             'nested': [{'Seed': 7}, {'module_seeds': {'a': 1}}]}
    assert archive.seed_keys(value, 'stats.json', found) == 2
    assert sorted(found) == ['stats.json:Seed', 'stats.json:module_seeds']


def activity(start: str, moments: list[tuple[int, ...]], created: str, tmp_path: Path) -> dict:
    name = f'kotlin-x-backend-comparison-{start}'
    package = tmp_path / 'activity.zip'
    with zipfile.ZipFile(package, 'w') as packed:
        for index, moment in enumerate(moments):
            packed.writestr(zipfile.ZipInfo(f'{archive.ROOT}{name}/{index}/program.kt', moment), '')
    run: dict = {}
    with zipfile.ZipFile(package) as packed:
        archive._activity(run, packed, name, archive.parse_iso(created))
    return run


def test_exposure_is_the_observed_duration_not_a_nominal_day(tmp_path: Path) -> None:
    run = activity('20261123T134326Z', [(2026, 11, 23, 13, 44, 0), (2026, 11, 24, 1, 43, 26)],
                   '2026-11-24T13:49:49Z', tmp_path)
    assert run['observed_hours'] == pytest.approx(12.0)
    assert run['upper_bound_hours'] == pytest.approx(24.1064, abs=1e-3)
    assert run['observed_end'].startswith('last retained program file')


def test_entry_times_in_another_time_zone_fall_back_to_archive_creation(tmp_path: Path) -> None:
    # First program two hours "before" the UTC start: the entries carry local time.
    run = activity('20261123T134326Z', [(2026, 11, 23, 11, 44, 0), (2026, 11, 24, 11, 0, 0)],
                   '2026-11-24T13:43:26Z', tmp_path)
    assert run['observed_hours'] == pytest.approx(24.0)
    assert run['observed_end'].startswith('archive creation time')


def test_extracted_evidence_is_the_archived_entry_and_its_dependencies(first, tmp_path) -> None:
    package = tmp_path / 'segment.zip'
    package.write_bytes(first[results.ARCHIVE])
    proof = archive.extract_example(package, f'{RUNS[0]}/3', tmp_path / 'evidence')
    folder = tmp_path / 'evidence' / RUNS[0]
    assert proof['closure'] == ['1'] and proof['non_blank_source_lines'] == 2
    assert proof['suppression_or_internal_annotations'] == 0
    assert (folder / '3/program.kt').read_text() == 'package src.d3\n\nfun main() {}\n'
    assert (folder / '1/program.kt').is_file() and not (folder / '4').exists()
    assert json.loads((folder / '3/fault-entry.json').read_text())['error'] == CRASH
    assert not list((tmp_path / 'evidence').rglob('*.bin'))


# ----------------------------------------------------------------------------- baseline


def segment(label: str, start: str, hours: float | None, signatures: Mapping[str, int],
            state: str = 'finished', passed: int = 100) -> dict:
    failed = sum(count for key, count in signatures.items()
                 if not key.startswith('inconclusive'))
    inconclusive = sum(signatures.values()) - failed
    return {
        'label': label, 'state': state, 'validation': {'ok': True}, 'reconciliation': [],
        'source': {'zip': {'sha256': hashlib.sha256(label.encode()).hexdigest()}},
        'provenance': {'compiler_origin': 'release'},
        'origin': {'missing_for_seed_replay': ['seed (no seed key in any archived JSON)']},
        'runs': [{'name': f'run-{label}', 'started_at': start, 'observed_hours': hours,
                  'upper_bound_hours': hours, 'observed_end': 'test',
                  'programs': passed + failed + inconclusive, 'java_opts': '-Xmx2048m',
                  'totals': {'passed': passed, 'failed': failed, 'inconclusive': inconclusive}}],
        'signatures': {key: {
            'kind': 'inconclusive' if key.startswith('inconclusive') else 'fault',
            'count': count, 'cross_module': 0, 'examples': [f'run-{label}/1'],
            'finding_kinds': {'status_mismatch' if key == MISMATCH_KEY else 'crash': count},
            'groups': {'accepted=js,native,wasm; crashed=jvm': count}, 'messages': {},
            'error_head': []} for key, count in signatures.items()},
    }


def reported_registry(*keys: str) -> dict:
    return {'reported': [{'id': f'KT-{index}', 'language': 'Kotlin', 'rough_signature': key}
                         for index, key in enumerate(keys, 1)]}


def test_first_seen_is_chronological_and_skips_reported_keys() -> None:
    records = [
        # Given out of order: the baseline orders segments by run start, not by argument order.
        segment('segment-3', '2026-11-25T00:00:00Z', 24.0, {CRASH_KEY: 1, 'KNOWN': 5}),
        segment('segment-1', '2026-11-23T00:00:00Z', 12.0,
                {CRASH_KEY: 4, 'inconclusive: generation_failed': 2}),
        segment('segment-2', '2026-11-24T00:00:00Z', 24.0, {CRASH_KEY: 2, MISMATCH_KEY: 1}),
    ]
    listing = baselines.build_baseline(records, reported_registry('KNOWN'))
    rows = {row['label']: row for row in listing['segments']}
    assert list(rows) == ['segment-1', 'segment-2', 'segment-3']
    assert [rows[label]['first_seen'] for label in rows] == [[CRASH_KEY], [MISMATCH_KEY], []]
    assert rows['segment-3']['known_in_registry'] == ['KNOWN']
    # Half a day observed: rates are per observed day, not per segment.
    assert rows['segment-1']['per_day'] == {
        'programs': 212.0, 'failures': 8.0, 'inconclusive': 4.0,
        'distinct_signatures': 2.0, 'first_seen_signatures': 2.0}
    # Inconclusive entries are neither failures nor fault signatures.
    assert rows['segment-1']['distinct'] == 1 and rows['segment-1']['failed'] == 4
    pooled = listing['pooled']['finished']
    assert (pooled['observed_hours'], pooled['programs'], pooled['failed']) == (60.0, 315, 13)
    assert pooled['distinct'] == 3 and pooled['first_seen_count'] == 2
    # Sums over sums, not an average of the three daily rates.
    assert pooled['per_day']['failures'] == pytest.approx(13 * 24 / 60)
    assert listing['pooled']['finished_after_first']['first_seen_count'] == 1
    by_key = {entry['signature']: entry for entry in listing['signatures']}
    assert by_key['KNOWN']['reported_as'] == ['KT-1']
    assert by_key[CRASH_KEY]['counts'] == {'segment-1': 4, 'segment-2': 2, 'segment-3': 1}
    assert listing['funnel']['matching_a_reported_rough_key'] == 1


def test_a_live_partial_segment_stays_out_of_the_finished_pool() -> None:
    records = [segment('segment-1', '2026-11-23T00:00:00Z', 24.0, {CRASH_KEY: 1}),
               segment('segment-2', '2026-11-24T00:00:00Z', 6.0, {MISMATCH_KEY: 1},
                       state='live-partial')]
    pooled = baselines.build_baseline(records, {})['pooled']
    assert (pooled['finished']['segments'], pooled['finished']['observed_hours']) == (1, 24.0)
    assert (pooled['all']['segments'], pooled['all']['observed_hours']) == (2, 30.0)


def test_unknown_exposure_gives_no_rate_instead_of_a_guess() -> None:
    listing = baselines.build_baseline(
        [segment('segment-1', '2026-11-23T00:00:00Z', None, {CRASH_KEY: 1})], {})
    row, = listing['segments']
    assert row['observed_hours'] is None
    assert set(row['per_day'].values()) == {None}
    assert listing['pooled']['finished']['per_day']['programs'] is None


def classified(key: str, kinds: str, groups: Mapping[str, int]) -> dict:
    item = {'finding_kinds': {kinds: sum(groups.values())}, 'groups': dict(groups)}
    discovery = {'options': {'jvm': {'-nowarn': 1, '-d': 1},
                             'js': {'-Xklib-ir-inliner=full': 1}}}
    return baselines.classify(key, item, discovery, ['seed (missing)'], ['-Xmx2048m'],
                              ['release'])


def test_archived_evidence_never_supports_p0() -> None:
    cases = {
        'crash': classified(CRASH_KEY, 'crash', {'accepted=js,native,wasm; crashed=jvm': 3}),
        'memory': classified('java.lang.OutOfMemoryError | a.b', 'crash', {'crashed=jvm': 1}),
        'status': classified(MISMATCH_KEY, 'status_mismatch',
                             {'accepted=js,wasm; rejected=jvm': 2}),
        'text': classified('backend-comparison: diagnostic_mismatch', 'diagnostic_mismatch',
                           {'rejected=js,jvm': 1}),
    }
    assert {name: case['impact_ceiling'] for name, case in cases.items()} == {
        'crash': 'H', 'memory': 'L', 'status': 'M', 'text': None}
    for case in cases.values():
        assert case['R'].startswith('NO') and case['W'].startswith('unproven')
        assert case['common_backend']['verdict'].startswith('NO')
        for cell in (case['ceiling_now'], case['ceiling_if_workaround_high']):
            assert cell is None or (cell['priority'] != 'P0' and cell['R'] is False)
    assert cases['crash']['ceiling_now']['priority'] == 'P3'
    assert cases['crash']['ceiling_if_workaround_high']['priority'] == 'P2'
    assert cases['status']['ceiling_now']['priority'] == 'P5'
    assert cases['text']['ceiling_now'] is None
    # Compile-only agreement is not a complete O2 oracle.
    assert cases['crash']['expected_oracle'].startswith('O2 incomplete: in 3 of 3')
    assert cases['memory']['expected_oracle'].startswith('none')
    assert 'G9: resource-exhaustion class' in cases['memory']['gates_open']
    # The discovery argv of the crashing backend is named as the G1 blocker.
    assert 'jvm: -nowarn' in cases['crash']['gates_open'][0]
    assert 'js:' not in cases['crash']['gates_open'][0]


def test_a_crash_next_to_ordinary_rejections_is_flagged_as_possibly_invalid() -> None:
    case = classified(CRASH_KEY, 'crash', {'crashed=jvm; rejected=js,native,wasm': 2,
                                           'accepted=js,native,wasm; crashed=jvm': 1})
    assert 'in 2 of 3 entries other backends rejected' in case['observed']
    assert case['expected_oracle'].startswith('O2 incomplete: in 1 of 3')


def test_common_backend_frames_are_a_hint_not_an_attribution() -> None:
    case = classified(LOWERING_KEY, 'crash', {'accepted=jvm,native; crashed=js,wasm': 2})
    assert case['common_backend']['c1_frames'] == [
        'org.jetbrains.kotlin.backend.common.lower.LocalDeclarationsLowering.lower',
        'org.jetbrains.kotlin.ir.inline.FunctionInlining.visitCall']
    assert case['common_backend']['c2_entries_two_klib_targets_fail_jvm_accepts'] == 2
    assert case['common_backend']['verdict'].startswith('NO on archived evidence')
    assert baselines.common_backend_hint(CRASH_KEY) == []


def test_a_results_mirror_is_matched_by_identity_and_never_counted() -> None:
    continuous = [segment('segment-1', '2026-11-23T00:00:00Z', 24.0, {CRASH_KEY: 1})]
    same = dict(continuous[0], label='results/final')
    other = segment('results/pilot', '2026-11-22T00:00:00Z', 0.1, {LOWERING_KEY: 1})
    view = baselines.mirror_view(same, continuous)
    assert view['same_zip_as'] == view['same_run_as'] == ['segment-1']
    assert view['counted_in_baseline'] is False
    view = baselines.mirror_view(other, continuous)
    assert view['same_zip_as'] == view['same_run_as'] == []
    assert view['signatures_not_in_continuous'] == [LOWERING_KEY]
    assert view['counted_in_baseline'] is False


# ----------------------------------------------------------------------------- registry


TEMPLATE = [{'bugid': '', 'language': '', 'compiler': '', 'title': '', 'date': '', 'status': '',
             'resolution': '', 'symptom': '', 'oracle': '', 'mutator': '',
             'links': {'issuetracker': '', 'fix': ''}, 'chars': {'characteristics': []},
             'test': '', 'errormsg': ''}]


def reported_files(tmp_path: Path, entries: list[dict]) -> tuple[Path, Path]:
    bugs, schema = tmp_path / 'bugs.json', tmp_path / 'schema.json'
    bugs.write_text(json.dumps(entries))
    schema.write_text(json.dumps(TEMPLATE))
    return bugs, schema


def reported_entry(bugid: str, error, **changes) -> dict:
    entry = dict(TEMPLATE[0], bugid=bugid, language='Kotlin', errormsg=error,
                 test=['fun main() { secret() }'])
    entry.update(changes)
    return entry


def test_registry_keeps_identifiers_and_keys_but_no_reproducer_code(tmp_path: Path) -> None:
    bugs, schema = reported_files(tmp_path, [
        reported_entry('KT-1', CRASH.splitlines()),
        reported_entry('KT-2', ['error: type mismatch: inferred type is Int']),
        reported_entry('KT-3', ''),
    ])
    before = bugs.read_bytes()
    registry = registries.seed_registry(bugs, schema)
    assert bugs.read_bytes() == before
    assert [(entry['id'], entry['rough_signature']) for entry in registry['reported']] == [
        ('KT-1', CRASH_KEY), ('KT-2', None), ('KT-3', None)]
    assert registry['sources']['bugs']['sha256'] == hashlib.sha256(before).hexdigest()
    assert registry['sources']['bugs']['entries'] == 3
    assert registry['schema_deviations'] == []
    assert 'secret()' not in json.dumps(registry)
    assert registries.reported_keys(registry) == {CRASH_KEY: ['KT-1']}


def test_schema_deviations_are_listed_not_repaired(tmp_path: Path) -> None:
    entry = reported_entry('KT-9', '', extra_field=1)
    del entry['status']
    entry['links'] = {'fix': ''}
    bugs, schema = reported_files(tmp_path, [entry])
    registry = registries.seed_registry(bugs, schema)
    assert registry['schema_deviations'] == [{
        'entry': 0, 'bugid': 'KT-9', 'missing': ['status'], 'extra': ['extra_field'],
        'nested_missing': ['links']}]
    assert registry['reported'][0]['status'] is None


def test_baseline_signatures_keep_their_first_sighting(tmp_path: Path) -> None:
    registry = reported_registry('KNOWN')
    seen = {'signature': CRASH_KEY, 'id': registries.signature_id(CRASH_KEY), 'kind': 'fault',
            'first_seen': 'segment-1', 'occurrences': 4}
    registries.add_baseline_signatures(registry, [seen])
    registries.add_baseline_signatures(registry, [dict(seen, first_seen='window-2')])
    assert registry['baseline_signatures'][CRASH_KEY]['first_seen'] == 'segment-1'
    assert 'not a validated finding' in registry['baseline_signatures'][CRASH_KEY]['status']
    assert registries.known_signatures(registry) == {'KNOWN', CRASH_KEY}
    registries.write_registry(registry, tmp_path / 'registry/known_issues.json')
    assert json.loads((tmp_path / 'registry/known_issues.json').read_text()) == registry


def test_the_repository_reported_list_seeds_a_registry_unchanged() -> None:
    bugs, schema = ROOT / 'reported/bugs.json', ROOT / 'reported/schema.json'
    if not bugs.is_file() or not schema.is_file():
        pytest.skip('reported/ is not part of this checkout')
    before = hashlib.sha256(bugs.read_bytes()).hexdigest()
    registry = registries.seed_registry(bugs, schema)
    assert hashlib.sha256(bugs.read_bytes()).hexdigest() == before
    assert registry['sources']['bugs'] == {'path': str(bugs), 'sha256': before,
                                           'entries': len(json.loads(bugs.read_text()))}
    assert len(registry['reported']) == registry['sources']['bugs']['entries']
    for entry in registry['reported']:
        assert set(entry) >= {'id', 'language', 'rough_signature'} and 'test' not in entry


# ----------------------------------------------------------------------------- command line


@pytest.fixture
def server(first, tmp_path: Path) -> FakeServer:
    """Two finished segments, the raw folder of a third still running, and a mirror."""
    second = pack(make_bugs(tmp_path / 'second', RUNS[1], {
        '2': crash(CRASH, [], JVM_ONLY), '7': crash(LOWERING, [], KLIB_ONLY)}),
        tmp_path / 'second-out')
    files: dict[str, bytes] = {}
    for label, published in (('continuous/segment-1', first), ('continuous/segment-2', second),
                             ('results/final', first)):
        files.update({f'{label}/{name}': data for name, data in published.items()})
    live = make_bugs(tmp_path / 'live', RUNS[2], {'8': mismatch()})
    for path in sorted(live.rglob('*')):
        if path.is_file():
            relative = path.relative_to(live).as_posix()
            files[f'continuous/segment-3/bugs/{relative}'] = path.read_bytes()
    return FakeServer(files)


@pytest.fixture
def online(server: FakeServer, monkeypatch: pytest.MonkeyPatch) -> FakeServer:
    monkeypatch.delenv(cli.URL_VARIABLE, raising=False)
    monkeypatch.setattr(cli, 'ReadOnlyFetcher', lambda *arguments, **options: ReadOnlyFetcher(
        *arguments, opener=server, retry_delay=0, **options))
    return server


def run_cli(out: Path, tmp_path: Path, *arguments: str) -> int:
    bugs, schema = reported_files(tmp_path, [reported_entry('KT-1', LOWERING.splitlines())])
    return cli.main(['baseline', '--out', str(out), '--reported', str(bugs.parent), *arguments])


def stable(listing: dict) -> dict:
    return {key: value for key, value in listing.items() if key not in ('generated_at', 'context')}


def test_baseline_command_imports_every_segment_and_rebuilds_offline(
        online: FakeServer, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    out = tmp_path / 'p0-run'
    assert run_cli(out, tmp_path, '--base-url', BASE) == 0
    assert not [path for path in online.requested() if path.endswith('.bin')]
    assert not list(out.rglob('*.bin'))
    listing = json.loads((out / 'baseline/baseline.json').read_text())
    rows = {row['label']: row for row in listing['segments']}
    assert {label: (row['state'], row['programs'], row['failed'], row['first_seen'])
            for label, row in rows.items()} == {
        'segment-1': ('finished', 10, 3, sorted([CRASH_KEY, MISMATCH_KEY])),
        # The lowering crash is in the reported list, so it is known, not first-seen.
        'segment-2': ('finished', 9, 2, []),
        'segment-3': ('live-partial', 8, 1, []),
    }
    assert rows['segment-2']['known_in_registry'] == [LOWERING_KEY]
    assert listing['funnel'] | {'note': ''} == {
        'distinct_fault_signatures': 3, 'matching_a_reported_rough_key': 1,
        'with_compile_only_agreement_of_two_other_backends': 3, 'valid_code_proven': 0,
        'regression_proven': 0, 'workaround_at_least_medium': 0, 'p0': 0, 'note': ''}
    mirror, = listing['mirrors']
    assert mirror['same_zip_as'] == ['segment-1'] and mirror['counted_in_baseline'] is False
    assert listing['pooled']['finished']['segments'] == 2
    # Every fault signature links to an unpacked archived example.
    faults = [entry for entry in listing['signatures'] if entry['kind'] == 'fault']
    assert {entry['id'] for entry in faults} == set(listing['evidence'])
    for proof in listing['evidence'].values():
        assert (out / proof['link'] / 'program.kt').is_file()
    registry = json.loads((out / 'registry/known_issues.json').read_text())
    assert set(registry['baseline_signatures']) == {entry['signature']
                                                    for entry in listing['signatures']}
    text = (out / 'baseline.md').read_text()
    assert f'Source: `{BASE}`' in text and 'rebuilt offline' not in text
    assert 'Segments with a replayable seed: none.' in text
    for entry in faults:
        assert f'`{entry["id"]}`' in text
    capsys.readouterr()

    online.requests.clear()
    assert run_cli(out, tmp_path, '--offline') == 0
    assert online.requests == []
    again = json.loads((out / 'baseline/baseline.json').read_text())
    assert stable(again) == stable(listing)
    text = (out / 'baseline.md').read_text()
    assert 'rebuilt offline: no request was sent' in text and f'Source: `{BASE}`' in text


def test_offline_refuses_a_cached_zip_whose_bytes_changed(
        online: FakeServer, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    out = tmp_path / 'p0-run'
    assert run_cli(out, tmp_path, '--base-url', BASE) == 0
    package = out / 'baseline/cache/continuous/segment-2' / results.ARCHIVE
    data = bytearray(package.read_bytes())
    data[-1] ^= 0xff
    package.write_bytes(bytes(data))
    assert run_cli(out, tmp_path, '--offline') == 0
    listing = json.loads((out / 'baseline/baseline.json').read_text())
    assert [row['label'] for row in listing['segments']] == ['segment-1', 'segment-3']
    assert {'label': 'segment-2', 'state': 'unknown'} in listing['context'][
        'segments_discovered']
    assert 'segment-2 (cached bytes differ from the recorded sha256' in (
        out / 'baseline.md').read_text()


def test_a_broken_finished_archive_makes_the_command_fail(
        online: FakeServer, first, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    changed = rewritten(first, tmp_path / 'scratch', b'package tampered\n')
    online.files[f'continuous/segment-1/{results.ARCHIVE}'] = changed[results.ARCHIVE]
    assert run_cli(tmp_path / 'p0-run', tmp_path, '--base-url', BASE) == 2
    assert 'integrity or reconciliation problems in: segment-1' in capsys.readouterr().err


def test_the_results_server_is_an_input_never_a_built_in(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
        capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.delenv(cli.URL_VARIABLE, raising=False)
    with pytest.raises(SystemExit) as stopped:
        cli.main(['baseline', '--out', str(tmp_path / 'p0-run')])
    assert stopped.value.code == 2
    assert f'pass --base-url, set {cli.URL_VARIABLE}' in capsys.readouterr().err
    assert not (tmp_path / 'p0-run').exists()
    address = re.compile(r'[a-z]+://|\.ts\.net|\b(?:\d{1,3}\.){3}\d{1,3}\b')
    for source in sorted((ROOT / 'src/tools/p0_qa').glob('*.py')):
        assert not address.search(source.read_text()), source.name


def test_the_environment_variable_names_the_server(
        online: FakeServer, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
        capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setenv(cli.URL_VARIABLE, BASE)
    assert run_cli(tmp_path / 'p0-run', tmp_path) == 0
    assert online.requested()[0] == 'continuous/'
