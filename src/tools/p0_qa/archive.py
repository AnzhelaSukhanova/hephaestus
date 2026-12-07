"""Import one results archive, or a snapshot of a live ``bugs/`` folder, as a segment record.

A segment record is plain JSON: where the bytes came from, whether the archive
agrees with its own manifest and summary, how long the run was observed, its
program totals, its rough signatures and which origin metadata (seed, commit,
configuration, providers) it carries. Nothing is executed and no pickle is
read; missing fields are reported as missing.
"""
from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Iterator, Mapping
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import hashlib
import json
from pathlib import Path
import re
from typing import Any
import zipfile

from ci.results import EXCLUDED_SUFFIXES, PREFIX, REPORTS, error_head, signature
from src.tools.p0_qa.fetch import CHUNK, Fetched, ReadOnlyFetcher, sha256_file


ROOT = PREFIX + '/'
GENERATED = ('README.md', 'provenance.json', 'summary.json', 'manifest.json',
             'index/findings.jsonl')
RUN_STAMP = re.compile(r'(\d{8}T\d{6})Z$')
SEED_KEY = re.compile(r'seed', re.I)
PATH_VALUE = re.compile(r'(=|^)(/|\.{1,2}/)\S*')
EXAMPLES = 5
DIAGNOSTIC_PLACE = re.compile(r'^(?:\w+: )?[^\s:]+:\d+:\d+: ')
DIAGNOSTIC_COUNTS = re.compile(r'\s*\((?:\w+=\d+(?:, )?)+\)$')
# Guide G4: inputs that hide errors or reach into compiler internals are not valid cases.
SUPPRESSION = re.compile(r'@Suppress\b|@file:Suppress\b|kotlin\.internal\b')
# Zip entries keep the collector's local time; the first program must land this
# close to the run's UTC start for those times to be read as UTC.
CLOCK_TOLERANCE_SECONDS = 15 * 60
RUN_LEVEL_FILES = ('stats.json', 'faults.json', 'inconclusive.json', 'escalations.json',
                   'time_metrics.json', 'crossmodule.json', 'divergences.md')


def iso(moment: datetime | None) -> str | None:
    return moment.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ') if moment else None


def parse_iso(text: str | None) -> datetime | None:
    if not text:
        return None
    try:
        return datetime.strptime(text, '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def run_start(name: str) -> datetime | None:
    """A run is named ``...-<UTC start>``, e.g. ``...-20261123T134326Z``."""
    match = RUN_STAMP.search(name)
    if not match:
        return None
    return datetime.strptime(match.group(1), '%Y%m%dT%H%M%S').replace(tzinfo=timezone.utc)


def hours(start: datetime | None, end: datetime | None) -> float | None:
    if start is None or end is None or end < start:
        return None
    return (end - start).total_seconds() / 3600


def pid_order(pid: str) -> tuple[int, int | str]:
    return (0, int(pid)) if pid.isdigit() else (1, pid)


# ----------------------------------------------------------------------------- manifest


def _member_sha256(archive: zipfile.ZipFile, name: str) -> str:
    digest = hashlib.sha256()
    with archive.open(name) as source:
        for block in iter(lambda: source.read(CHUNK), b''):
            digest.update(block)
    return digest.hexdigest()


def validate_manifest(archive: zipfile.ZipFile) -> dict[str, Any]:
    """Check every file of ``manifest.json`` against the zip: presence, size and sha256."""
    try:
        manifest = json.loads(archive.read(ROOT + 'manifest.json'))
    except (KeyError, ValueError, zipfile.BadZipFile) as exc:
        return {'ok': False, 'error': f'manifest.json: {exc}', 'files_listed': 0,
                'files_verified': 0, 'bytes_verified': 0, 'missing_in_zip': [],
                'mismatched': [], 'unlisted_in_manifest': [], 'manifest': {}}
    members = {info.filename: info for info in archive.infolist() if not info.is_dir()}
    listed: set[str] = set()
    missing: list[str] = []
    mismatched: list[dict[str, str]] = []
    verified = 0
    size = 0
    for item in manifest.get('files') or ():
        name = ROOT + item['path']
        listed.add(name)
        info = members.get(name)
        if info is None:
            missing.append(item['path'])
            continue
        if info.file_size != item['size']:
            mismatched.append({'path': item['path'], 'problem':
                               f'size {info.file_size}, manifest {item["size"]}'})
            continue
        try:
            digest = _member_sha256(archive, name)
        except (zipfile.BadZipFile, OSError) as exc:
            mismatched.append({'path': item['path'], 'problem': f'unreadable: {exc}'})
            continue
        if digest != item['sha256']:
            mismatched.append({'path': item['path'], 'problem': 'sha256 differs'})
            continue
        verified += 1
        size += info.file_size
    unlisted = sorted(name.removeprefix(ROOT) for name in set(members) - listed)
    unexpected = [name for name in unlisted if name not in GENERATED]
    return {
        'ok': not missing and not mismatched and not unexpected,
        'files_listed': len(listed),
        'files_verified': verified,
        'bytes_verified': size,
        'missing_in_zip': missing,
        'mismatched': mismatched,
        'unlisted_in_manifest': unlisted,
        'unexpected_unlisted': unexpected,
        'manifest': {key: manifest.get(key) for key in
                     ('schema', 'bugs_root', 'runs', 'excluded_suffixes', 'missing',
                      'unreadable', 'invalid_json')},
    }


# ----------------------------------------------------------------------------- runs


def group_key(groups: Mapping[str, Any] | None) -> str:
    """``crashed=jvm; accepted=js,native,wasm``: which backends did what."""
    groups = groups or {}
    parts = [f'{status}={",".join(sorted(str(name) for name in names))}'
             for status, names in sorted(groups.items()) if names]
    return '; '.join(parts) or 'no groups recorded'


def summarise_reports(run: str, reports: Mapping[str, Mapping[str, Any]]
                      ) -> tuple[dict[str, dict[str, Any]], dict[tuple[str, str], str]]:
    """Per-signature aggregates of a run, and the signature of every entry."""
    signatures: dict[str, dict[str, Any]] = {}
    by_entry: dict[tuple[str, str], str] = {}
    for file_name, kind in REPORTS.items():
        entries = reports.get(file_name) or {}
        for pid in sorted(entries, key=pid_order):
            entry = entries[pid]
            key = signature(kind, entry)
            by_entry[(kind, pid)] = key
            item = signatures.setdefault(key, {
                'kind': kind, 'count': 0, 'examples': [], 'finding_kinds': Counter(),
                'groups': Counter(), 'cross_module': 0, 'error_head': error_head(entry),
                'oracles': Counter(), 'messages': Counter(),
            })
            item['count'] += 1
            if len(item['examples']) < EXAMPLES:
                item['examples'].append(f'{run}/{pid}')
            comparison = entry.get('comparison') or {}
            kinds = sorted({str(finding.get('kind'))
                            for finding in comparison.get('findings') or ()})
            item['finding_kinds']['+'.join(kinds) or 'none'] += 1
            if kind == 'fault' and 'crash' not in kinds:
                item['messages'].update(divergence_messages(comparison))
            item['oracles'][str(entry.get('oracle') or '?')] += 1
            if kind == 'fault':
                item['groups'][group_key(comparison.get('groups'))] += 1
            if (entry.get('comparison_dependencies') or {}).get('closure'):
                item['cross_module'] += 1
    for item in signatures.values():
        for field in ('finding_kinds', 'groups', 'oracles', 'messages'):
            item[field] = dict(item[field].most_common())
    return signatures, by_entry


def divergence_messages(comparison: Mapping[str, Any]) -> set[str]:
    """The distinct diagnostics of a divergence, without names, places and counts.

    The rough signature of a divergence is only its kind; these messages show
    what is inside that bucket.
    """
    messages: set[str] = set()
    for finding in comparison.get('findings') or ():
        for line in finding.get('diagnostics') or ():
            line = str(line).splitlines()[0] if str(line).strip() else ''
            if not line or line.startswith('Backend acceptance differs'):
                continue
            line = DIAGNOSTIC_PLACE.sub('', line)
            line = DIAGNOSTIC_COUNTS.sub('', line)
            line = re.sub(r"'[^']*'|\"[^\"]*\"", '<q>', line)
            messages.add(re.sub(r'\d+', '<n>', line).strip()[:160])
    return messages


def seed_keys(value: Any, where: str, found: list[str], limit: int = 50) -> int:
    """Count JSON object keys that name a seed; remember where the first ones are."""
    count = 0
    stack: list[tuple[Any, str]] = [(value, where)]
    while stack:
        current, path = stack.pop()
        if isinstance(current, dict):
            for key, item in current.items():
                if isinstance(key, str) and SEED_KEY.search(key) and not _is_program_path(key):
                    count += 1
                    if len(found) < limit:
                        found.append(f'{path}:{key}')
                if isinstance(item, (dict, list)):
                    stack.append((item, path))
        elif isinstance(current, list):
            stack.extend((item, path) for item in current if isinstance(item, (dict, list)))
    return count


def _is_program_path(key: str) -> bool:
    # ``programs`` maps source paths to flags; generated names may contain any word.
    return '/' in key or key.endswith(('.kt', '.java', '.groovy'))


def option_tokens(command: Iterable[Any]) -> list[str]:
    """The option tokens of a compiler command, with path values blanked."""
    tokens: list[str] = []
    for token in command:
        token = str(token)
        if token.startswith('-'):
            tokens.append(PATH_VALUE.sub(r'\1<path>', token))
    return tokens


def run_record(name: str, stats: Mapping[str, Any] | None,
               reports: Mapping[str, Mapping[str, Any]],
               sizing: Mapping[str, Any] | None) -> dict[str, Any]:
    stats = stats or {}
    totals = stats.get('totals') or {}
    counted = [totals.get(key) for key in ('passed', 'failed', 'inconclusive')]
    plan = (sizing or {}).get('plan') or {}
    return {
        'name': name,
        'started_at': iso(run_start(name)),
        'totals': {key: totals.get(key) for key in ('passed', 'failed', 'inconclusive')},
        'programs': sum(counted) if all(isinstance(value, int) for value in counted) else None,
        'fault_entries': len(reports.get('faults.json') or {}),
        'inconclusive_entries': len(reports.get('inconclusive.json') or {}),
        'info': stats.get('Info') or {},
        'generation_seconds': stats.get('time'),
        'compilation_seconds': stats.get('compilation_time'),
        'workers': plan.get('workers'),
        'java_opts': plan.get('java_opts'),
    }


def check(name: str, ok: bool | None, detail: str = '') -> dict[str, Any]:
    return {'check': name, 'ok': ok, 'detail': detail}


# ----------------------------------------------------------------------------- finished archive


def _json_member(archive: zipfile.ZipFile, name: str) -> Any:
    try:
        return json.loads(archive.read(name))
    except (KeyError, ValueError):
        return None


def _zip_moment(info: zipfile.ZipInfo) -> datetime:
    return datetime(*info.date_time, tzinfo=timezone.utc)


def _entry_members(archive: zipfile.ZipFile, run: str
                   ) -> Iterator[tuple[str, str, zipfile.ZipInfo]]:
    """(entry id, path inside the entry, info) of every file under ``<run>/<id>/``."""
    prefix = f'{ROOT}{run}/'
    for info in archive.infolist():
        if info.is_dir() or not info.filename.startswith(prefix):
            continue
        pid, _, rest = info.filename[len(prefix):].partition('/')
        if rest:
            yield pid, rest, info


def import_archive(path: Path, label: str, served: Mapping[str, bytes] | None = None,
                   source: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """The segment record of a finished ``hephaestus-results.zip``.

    ``served`` holds the ``summary.json`` and ``provenance.json`` published next
    to the zip; they must be the files inside it.
    """
    record: dict[str, Any] = {
        'label': label, 'state': 'finished',
        'source': {'zip': {'path': str(path), 'size': path.stat().st_size,
                           'sha256': sha256_file(path), **(source or {})}},
    }
    with zipfile.ZipFile(path) as archive:
        record['validation'] = validate_manifest(archive)
        summary = _json_member(archive, ROOT + 'summary.json') or {}
        provenance = _json_member(archive, ROOT + 'provenance.json') or {}
        manifest = record['validation'].get('manifest') or {}
        checks: list[dict[str, Any]] = []
        for name, data in (served or {}).items():
            try:
                same = archive.read(ROOT + name) == data
            except KeyError:
                same = False
            checks.append(check(f'served {name} is the file inside the zip', same))
        index_lines = []
        try:
            for line in archive.read(ROOT + 'index/findings.jsonl').splitlines():
                if line.strip():
                    index_lines.append(json.loads(line))
        except (KeyError, ValueError) as exc:
            checks.append(check('index/findings.jsonl is readable', False, str(exc)))
        names = sorted({info.filename[len(ROOT):].split('/', 1)[0]
                        for info in archive.infolist()
                        if info.filename.startswith(ROOT)
                        and info.filename.endswith('/stats.json')
                        and info.filename.count('/') == 2})
        checks.append(check('runs in zip == manifest.runs == provenance runs',
                            names == sorted(manifest.get('runs') or ())
                            and names == sorted((provenance.get('hephaestus') or {})
                                                .get('runs') or {}),
                            ', '.join(names)))
        sizing = (provenance.get('runtime') or {}).get('sizing') or {}
        created = parse_iso(provenance.get('created_at'))
        runs: list[dict[str, Any]] = []
        signatures: dict[str, dict[str, Any]] = {}
        index_signatures = {(line.get('run'), line.get('kind'), str(line.get('id'))):
                            line.get('signature') for line in index_lines}
        inventory = _Inventory()
        for name in names:
            base = f'{ROOT}{name}/'
            stats = _json_member(archive, base + 'stats.json')
            reports = {file_name: value for file_name in REPORTS
                       if isinstance(value := _json_member(archive, base + file_name), dict)}
            run = run_record(name, stats, reports, sizing.get(name)
                             or _json_member(archive, base + 'resources.json'))
            run_signatures, by_entry = summarise_reports(name, reports)
            _merge_signatures(signatures, run_signatures)
            _activity(run, archive, name, created)
            checks.extend(_run_checks(name, run, summary, by_entry, index_signatures))
            inventory.scan_run(archive, name, reports)
            run['files'] = sorted(info.filename[len(base):] for info in archive.infolist()
                                  if info.filename.startswith(base)
                                  and '/' not in info.filename[len(base):])
            runs.append(run)
        checks.extend(_summary_checks(summary, index_lines))
        inventory.scan_value(provenance, 'provenance.json')
        inventory.scan_value(summary, 'summary.json')
        inventory.pickles = sum(1 for info in archive.infolist()
                                if info.filename.endswith('.bin'))
    record['runs'] = runs
    record['signatures'] = signatures
    record['reconciliation'] = checks
    record['index_fields'] = sorted({key for line in index_lines for key in line})
    record['provenance'] = _provenance_view(provenance)
    record['origin'] = inventory.result(provenance, manifest)
    record['discovery'] = inventory.discovery()
    return record


def extract_example(path: Path, entry: str, destination: Path) -> dict[str, Any]:
    """Unpack one archived entry ``<run>/<id>`` and its dependency modules, byte for byte.

    The entry's line of ``faults.json`` is written next to it as
    ``fault-entry.json``, so the evidence can be read without the 70 MB report.
    """
    run, _, pid = entry.partition('/')
    with zipfile.ZipFile(path) as archive:
        faults = _json_member(archive, f'{ROOT}{run}/faults.json') or {}
        fault = faults.get(pid) or {}
        closure = [str(dependency) for dependency in
                   (fault.get('comparison_dependencies') or {}).get('closure') or ()]
        wanted = {pid, *closure}
        files = 0
        source_lines: int | None = None
        suppressions = 0
        for member, rest, info in _entry_members(archive, run):
            if member not in wanted or '..' in Path(rest).parts:
                continue
            target = destination / run / member / rest
            target.parent.mkdir(parents=True, exist_ok=True)
            data = archive.read(info.filename)
            target.write_bytes(data)
            files += 1
            if rest.endswith('.kt'):
                text = data.decode('utf-8', 'replace')
                suppressions += len(SUPPRESSION.findall(text))
                if member == pid:
                    lines = sum(1 for line in text.splitlines() if line.strip())
                    source_lines = (source_lines or 0) + lines
        if fault:
            target = destination / run / pid / 'fault-entry.json'
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(json.dumps(fault, indent=2) + '\n')
    return {'entry': entry, 'closure': closure, 'files': files,
            'folder': str(destination / run / pid), 'non_blank_source_lines': source_lines,
            'suppression_or_internal_annotations': suppressions}


def _merge_signatures(into: dict[str, dict[str, Any]],
                      more: Mapping[str, dict[str, Any]]) -> None:
    for key, item in more.items():
        known = into.get(key)
        if known is None:
            into[key] = item
            continue
        known['count'] += item['count']
        known['cross_module'] += item['cross_module']
        known['examples'] = (known['examples'] + item['examples'])[:EXAMPLES]
        for field in ('finding_kinds', 'groups', 'oracles', 'messages'):
            merged = Counter(known[field])
            merged.update(item[field])
            known[field] = dict(merged.most_common())


def _activity(run: dict[str, Any], archive: zipfile.ZipFile, name: str,
              created: datetime | None) -> None:
    """Observed duration: run start (its name) to the last program file it wrote."""
    start = run_start(name)
    moments = [_zip_moment(info) for pid, _, info in _entry_members(archive, name)
               if pid.isdigit()]
    first = min(moments) if moments else None
    last = max(moments) if moments else None
    clock_ok = (start is not None and first is not None
                and abs((first - start).total_seconds()) <= CLOCK_TOLERANCE_SECONDS
                and (created is None or last is None or last <= created))
    run['archive_created_at'] = iso(created)
    run['first_program_file_at'] = iso(first)
    run['last_program_file_at'] = iso(last)
    run['upper_bound_hours'] = hours(start, created)
    if clock_ok:
        run['observed_hours'] = hours(start, last)
        run['observed_end'] = 'last retained program file (zip entry time, UTC)'
    else:
        run['observed_hours'] = hours(start, created)
        run['observed_end'] = ('archive creation time (zip entry times are not usable as UTC)'
                               if run['observed_hours'] is not None else 'unknown')


def _run_checks(name: str, run: Mapping[str, Any], summary: Mapping[str, Any],
                by_entry: Mapping[tuple[str, str], str],
                index_signatures: Mapping[tuple[Any, Any, str], Any]) -> list[dict[str, Any]]:
    totals = run['totals']
    listed = (summary.get('runs') or {}).get(name) or {}
    checks = [
        check(f'{name}: stats.failed == entries of faults.json',
              totals.get('failed') == run['fault_entries'],
              f'{totals.get("failed")} vs {run["fault_entries"]}'),
        check(f'{name}: stats.inconclusive == entries of inconclusive.json',
              totals.get('inconclusive') == run['inconclusive_entries'],
              f'{totals.get("inconclusive")} vs {run["inconclusive_entries"]}'),
        check(f'{name}: summary totals == stats totals',
              (listed.get('totals') or {}) == {key: value for key, value in totals.items()},
              json.dumps(listed.get('totals'))),
        check(f'{name}: summary fault/inconclusive counts == report entries',
              listed.get('faults') == run['fault_entries']
              and listed.get('inconclusive') == run['inconclusive_entries'],
              f'{listed.get("faults")}/{listed.get("inconclusive")}'),
    ]
    indexed = {(kind, pid) for (run_name, kind, pid) in index_signatures if run_name == name}
    checks.append(check(f'{name}: index lists exactly the report entries',
                        indexed == set(by_entry),
                        f'{len(indexed)} indexed, {len(by_entry)} reported'))
    differing = [f'{kind}:{pid}' for (kind, pid), key in by_entry.items()
                 if index_signatures.get((name, kind, pid)) not in (None, key)]
    checks.append(check(f'{name}: index signatures == signatures recomputed from the reports',
                        not differing,
                        f'{len(differing)} differ' + (f', e.g. {differing[:3]}'
                                                      if differing else '')))
    return checks


def _summary_checks(summary: Mapping[str, Any], index_lines: list[Mapping[str, Any]]
                    ) -> list[dict[str, Any]]:
    counts = Counter((line.get('kind'), line.get('signature')) for line in index_lines)
    listed = {(item.get('kind'), item.get('signature')): item.get('count')
              for item in summary.get('signatures') or ()}
    wrong = [key for key, count in listed.items() if counts.get(key) != count]
    return [
        check('summary.distinct_signatures == distinct (kind, signature) in the index',
              summary.get('distinct_signatures') == len(counts),
              f'{summary.get("distinct_signatures")} vs {len(counts)}'),
        check('summary signature counts == index counts', not wrong, f'{len(wrong)} differ'),
    ]


def _provenance_view(provenance: Mapping[str, Any]) -> dict[str, Any]:
    kotlin = provenance.get('kotlin') or {}
    hephaestus = provenance.get('hephaestus') or {}
    run = provenance.get('run') or {}
    runtime = provenance.get('runtime') or {}
    descriptor = kotlin.get('compiler_descriptor') or {}
    return {
        'created_at': provenance.get('created_at'),
        'checkpoint': provenance.get('checkpoint'),
        'kotlin_master_version': kotlin.get('master_version'),
        'kotlin_commit': kotlin.get('commit'),
        'compiler_origin': descriptor.get('origin'),
        'compiler_host': descriptor.get('host'),
        'inliner_flag': descriptor.get('inliner_flag'),
        'versions_json': kotlin.get('versions_json'),
        'hephaestus_commit': hephaestus.get('commit'),
        'hephaestus_branch': hephaestus.get('branch'),
        'hephaestus_command': hephaestus.get('command'),
        'stop_reason': run.get('stop_reason'),
        'run_started_at': run.get('started_at'),
        'run_finished_at': run.get('finished_at'),
        'exit_code': run.get('exit_code'),
        'image_id': runtime.get('image_id'),
        'image_labels': runtime.get('image_labels'),
        'platform': runtime.get('platform'),
        'java': (runtime.get('java') or '').splitlines()[0] if runtime.get('java') else None,
        'python': runtime.get('python'),
        'teamcity': provenance.get('teamcity') or {},
        'agent': provenance.get('agent') or {},
    }


class _Inventory:
    """Which origin metadata (guide G2) a segment carries, and how discovery ran."""

    def __init__(self) -> None:
        self.seed_key_count = 0
        self.seed_key_places: list[str] = []
        self.pickles = 0
        self.fault_entries = 0
        self.fault_entries_with_source = 0
        self.closure_references = 0
        self.closure_references_with_source = 0
        self.ledger_entries: int | None = None
        self.json_unreadable = 0
        self.options: dict[str, Counter[str]] = {}
        self.settings: Counter[str] = Counter()
        self.compilers: Counter[str] = Counter()
        self.results_read = 0

    def scan_value(self, value: Any, where: str) -> None:
        self.seed_key_count += seed_keys(value, where, self.seed_key_places)

    def scan_result(self, result: Any) -> None:
        if not isinstance(result, dict):
            return
        self.results_read += 1
        backend = str(result.get('backend') or result.get('variant_id') or '?')
        counter = self.options.setdefault(backend, Counter())
        counter.update(option_tokens(result.get('original_command') or ()))
        settings = result.get('settings') or {}
        for key in sorted(settings):
            if key != 'backend':
                self.settings[f'{key}={json.dumps(settings[key])}'] += 1
        command = result.get('original_command') or ()
        if command:
            self.compilers[PATH_VALUE.sub('<path>', str(command[0]).rsplit('/', 1)[-1])] += 1

    def scan_run(self, archive: zipfile.ZipFile, run: str,
                 reports: Mapping[str, Mapping[str, Any]]) -> None:
        base = f'{ROOT}{run}/'
        for file_name in ('stats.json', 'resources.json', 'escalations.json',
                          'time_metrics.json'):
            self.scan_value(_json_member(archive, base + file_name), f'{run}/{file_name}')
        ledger = _json_member(archive, base + 'crossmodule.json')
        if isinstance(ledger, dict):
            self.ledger_entries = (self.ledger_entries or 0) + len(ledger)
            self.scan_value(ledger, f'{run}/crossmodule.json')
        for file_name, entries in reports.items():
            self.scan_value(entries, f'{run}/{file_name}')
        sources: set[str] = set()
        for pid, rest, info in _entry_members(archive, run):
            if rest.endswith(('.kt', '.java', '.groovy')):
                sources.add(pid)
            if not rest.endswith('.json'):
                continue
            try:
                value = json.loads(archive.read(info.filename))
            except ValueError:
                self.json_unreadable += 1
                continue
            self.scan_value(value, f'{run}/{pid}/{rest}')
            if rest.endswith('/result.json'):
                self.scan_result(value)
        for pid, entry in (reports.get('faults.json') or {}).items():
            self.fault_entries += 1
            self.fault_entries_with_source += pid in sources
            for dependency in (entry.get('comparison_dependencies') or {}).get('closure') or ():
                self.closure_references += 1
                self.closure_references_with_source += str(dependency) in sources

    def result(self, provenance: Mapping[str, Any], manifest: Mapping[str, Any]
               ) -> dict[str, Any]:
        hephaestus = provenance.get('hephaestus') or {}
        missing = []
        if not self.seed_key_count:
            missing.append('seed (no seed key in any archived JSON)')
        if not hephaestus.get('commit'):
            missing.append('generator commit (provenance.hephaestus.commit is null)')
        if not hephaestus.get('command'):
            missing.append('command / generator configuration '
                           '(provenance.hephaestus.command is null)')
        return {
            'seed_keys': self.seed_key_count,
            'seed_key_places': self.seed_key_places,
            'generator_commit': hephaestus.get('commit'),
            'generator_branch': hephaestus.get('branch'),
            'command': hephaestus.get('command'),
            'pickles_in_archive': self.pickles,
            'excluded_suffixes': manifest.get('excluded_suffixes'),
            'fault_entries': self.fault_entries,
            'fault_entries_with_source': self.fault_entries_with_source,
            'closure_references': self.closure_references,
            'closure_references_with_source': self.closure_references_with_source,
            'provider_ledger_entries': self.ledger_entries,
            'manifest_missing_folders': len(manifest.get('missing') or ()),
            'entry_json_unreadable': self.json_unreadable,
            'missing_for_seed_replay': missing,
            'seed_replayable': not missing,
        }

    def discovery(self) -> dict[str, Any]:
        return {
            'result_files_read': self.results_read,
            'launchers': dict(self.compilers.most_common()),
            'options': {backend: dict(counter.most_common())
                        for backend, counter in sorted(self.options.items())},
            'settings': dict(self.settings.most_common()),
        }


# ----------------------------------------------------------------------------- live snapshot


def _http_moment(text: str | None) -> datetime | None:
    if not text:
        return None
    try:
        return parsedate_to_datetime(text).astimezone(timezone.utc)
    except (TypeError, ValueError):
        return None


def _load(fetched: Fetched | None) -> Any:
    if fetched is None:
        return None
    try:
        return json.loads(fetched.path.read_bytes())
    except ValueError:
        return None


def _wanted(name: str) -> bool:
    return not name.endswith(EXCLUDED_SUFFIXES) and not name.endswith('/')


def fetch_tree(fetcher: ReadOnlyFetcher, relative: str, skip_folders: tuple[str, ...] = (),
               limit: int = 200) -> list[Fetched]:
    """Sources and result files below a remote folder; pickles and binaries are skipped."""
    fetched: list[Fetched] = []
    pending = [relative.rstrip('/')]
    while pending and len(fetched) < limit:
        folder = pending.pop()
        for name in fetcher.listing(folder):
            if name.endswith('/'):
                if name.rstrip('/') not in skip_folders:
                    pending.append(f'{folder}/{name.rstrip("/")}')
            elif _wanted(name) and len(fetched) < limit:
                fetched.append(fetcher.fetch(f'{folder}/{name}'))
    return fetched


def import_live(fetcher: ReadOnlyFetcher, segment: str, label: str,
                refresh: bool = False) -> dict[str, Any]:
    """A partial-day record from the raw ``bugs/`` folder of the segment still running.

    The folder is read while the run writes to it, so the record is a
    snapshot: it names when each file was fetched and what the server said its
    modification time was, and it checks that the files belong together.
    """
    bugs = f'{segment.rstrip("/")}/bugs'
    names = fetcher.listing(bugs)
    run_names = sorted(name.rstrip('/') for name in names if name.endswith('/'))
    record: dict[str, Any] = {
        'label': label, 'state': 'live-partial',
        'source': {'bugs': fetcher.url(bugs + '/'), 'files': []},
        'validation': {'ok': None, 'note': 'a live segment has no manifest to validate'},
        'runs': [], 'signatures': {}, 'reconciliation': [],
    }
    inventory = _Inventory()
    examples: list[dict[str, Any]] = []
    remote_pickles = 0
    for name in run_names:
        base = f'{bugs}/{name}'
        present = fetcher.listing(base)
        files: dict[str, Fetched] = {}
        for file_name in RUN_LEVEL_FILES:
            if file_name in present:
                files[file_name] = fetcher.fetch(f'{base}/{file_name}', refresh=refresh)
        for file_name in (f'{name}.resources.json', f'{name}.console.log'):
            if file_name in names:
                files[file_name] = fetcher.fetch(f'{bugs}/{file_name}', refresh=refresh)
        record['source']['files'].extend(item.record() for item in files.values())
        stats = _load(files.get('stats.json'))
        reports = {file_name: value for file_name in REPORTS
                   if isinstance(value := _load(files.get(file_name)), dict)}
        sizing = _load(files.get(f'{name}.resources.json'))
        run = run_record(name, stats, reports, sizing)
        run_signatures, by_entry = summarise_reports(name, reports)
        _merge_signatures(record['signatures'], run_signatures)
        stamp = files.get('stats.json')
        modified = _http_moment(stamp.last_modified) if stamp else None
        fetched_at = parse_iso(stamp.fetched_at) if stamp else None
        start = run_start(name)
        run['snapshot_fetched_at'] = iso(fetched_at)
        run['stats_last_modified'] = iso(modified)
        run['upper_bound_hours'] = hours(start, fetched_at)
        run['observed_hours'] = hours(start, modified or fetched_at)
        run['observed_end'] = ('Last-Modified of stats.json as served' if modified
                               else 'fetch time of stats.json (no Last-Modified header)')
        run['files'] = sorted(present)
        record['runs'].append(run)
        totals = run['totals']
        stamps = {item.last_modified for key, item in files.items()
                  if key in ('stats.json', 'faults.json', 'inconclusive.json')}
        record['reconciliation'] += [
            check(f'{name}: stats.failed == entries of faults.json',
                  totals.get('failed') == run['fault_entries'],
                  f'{totals.get("failed")} vs {run["fault_entries"]}'),
            check(f'{name}: stats.inconclusive == entries of inconclusive.json',
                  totals.get('inconclusive') == run['inconclusive_entries'],
                  f'{totals.get("inconclusive")} vs {run["inconclusive_entries"]}'),
            check(f'{name}: stats, faults and inconclusive were served from one write '
                  '(Last-Modified within the snapshot)', len(stamps) == 1,
                  ', '.join(sorted(str(stamp) for stamp in stamps))),
        ]
        for file_name in ('stats.json', 'crossmodule.json', 'escalations.json',
                          'time_metrics.json'):
            value = _load(files.get(file_name))
            if file_name == 'crossmodule.json' and isinstance(value, dict):
                inventory.ledger_entries = (inventory.ledger_entries or 0) + len(value)
            inventory.scan_value(value, f'{name}/{file_name}')
        for file_name, entries in reports.items():
            inventory.scan_value(entries, f'{name}/{file_name}')
        faults = reports.get('faults.json') or {}
        inventory.fault_entries += len(faults)
        # One example per fault signature, with its dependency modules: enough to
        # look at each signature without mirroring the whole live folder.
        for key, item in sorted(run_signatures.items()):
            if item['kind'] != 'fault' or not item['examples']:
                continue
            pid = item['examples'][0].rsplit('/', 1)[1]
            closure = [str(dependency) for dependency in
                       (faults.get(pid, {}).get('comparison_dependencies') or {})
                       .get('closure') or ()]
            fetched_files = 0
            for folder in (pid, *closure):
                listing = fetcher.listing(f'{base}/{folder}')
                remote_pickles += sum(1 for entry in listing if entry.endswith('.bin'))
                tree = fetch_tree(fetcher, f'{base}/{folder}', skip_folders=('reproduce',))
                fetched_files += len(tree)
                for item_file in tree:
                    if item_file.path.name == 'result.json':
                        inventory.scan_result(_load(item_file))
            examples.append({'signature': key, 'entry': f'{name}/{pid}', 'closure': closure,
                             'files': fetched_files,
                             'cache': str(fetcher.cache / base / pid)})
    record['examples'] = examples
    record['provenance'] = {}
    origin = inventory.result({}, {})
    origin['fault_entries_with_source'] = None
    origin['closure_references'] = None
    origin['closure_references_with_source'] = None
    origin['pickles_in_archive'] = None
    origin['remote_pickles_seen_in_examples'] = remote_pickles
    origin['missing_for_seed_replay'] = [
        *(['seed (no seed key in the fetched JSON)'] if not inventory.seed_key_count else []),
        'generator commit (a live segment has no provenance.json)',
        'command / generator configuration (a live segment has no provenance.json)',
    ]
    origin['seed_replayable'] = False
    record['origin'] = origin
    record['discovery'] = inventory.discovery()
    record['discovery']['scope'] = 'example entries only (one per fault signature)'
    return record
