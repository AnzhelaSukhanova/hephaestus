"""``python -m src.tools.p0_qa baseline``: import the results archive and write the baseline.

Reads the results server with GET requests only and writes under ``--out``
(default ``p0-run``): ``baseline.md``, ``baseline/baseline.json``, one record
per segment, the fetched files, the request log, one unpacked example per
fault signature and ``registry/known_issues.json``.

The server is named by ``--base-url`` or the ``HEPHAESTUS_RESULTS_URL``
environment variable; no address is built in. ``--offline`` sends no request
and rebuilds the baseline from the files an earlier run left in the cache.

``python -m src.tools.p0_qa smoke --seed N --out DIR`` is the hermetic
generator check: no compiler is involved and its record is unscored.
"""
from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import Any

from src.tools.p0_qa import archive, baseline as baselines, registry as registries, report
from src.tools.p0_qa import smoke
from src.tools.p0_qa.fetch import FetchError, ReadOnlyFetcher, sha256_file


ROOT = Path(__file__).resolve().parents[3]
# The results server is deployment data: it comes from the caller, never from this file.
URL_VARIABLE = 'HEPHAESTUS_RESULTS_URL'
SEGMENT = re.compile(r'^segment-(\d+)/$')
ARCHIVE_FILES = ('hephaestus-results.zip', 'summary.json', 'provenance.json')
# Bump when a segment record changes shape, so cached records are rebuilt.
IMPORTER = 1


def write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + '.tmp')
    temporary.write_text(json.dumps(value, indent=2) + '\n')
    temporary.replace(path)


def discover(fetcher: ReadOnlyFetcher) -> list[dict[str, Any]]:
    """The continuous segments in numeric order, each finished, live or unknown."""
    segments: list[dict[str, Any]] = []
    for name in fetcher.listing('continuous'):
        match = SEGMENT.match(name)
        if not match:
            continue
        relative = f'continuous/{name.rstrip("/")}'
        entries = fetcher.listing(relative)
        if all(file_name in entries for file_name in ARCHIVE_FILES):
            state = 'finished'
        elif 'bugs/' in entries:
            state = 'live-partial'
        else:
            state = 'unknown'
        segments.append({'label': name.rstrip('/'), 'number': int(match.group(1)),
                         'path': relative, 'state': state, 'entries': entries})
    return sorted(segments, key=lambda segment: segment['number'])


def load_record(path: Path) -> dict[str, Any] | None:
    try:
        record = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return record if isinstance(record, dict) else None


def cached_archive(fetcher: ReadOnlyFetcher, relative: str) -> tuple[str, str]:
    """('finished', '') when the three archive files are cached and the zip still has its hash."""
    files = {name: fetcher.cached(f'{relative}/{name}') for name in ARCHIVE_FILES}
    absent = [name for name, item in files.items() if item is None]
    if absent:
        return 'unknown', 'not in the cache: ' + ', '.join(absent)
    changed = [name for name, item in files.items()
               if item is not None and sha256_file(item.path) != item.sha256]
    if changed:
        return 'unknown', 'cached bytes differ from the recorded sha256: ' + ', '.join(changed)
    return 'finished', ''


def discover_cached(fetcher: ReadOnlyFetcher, records: Path) -> list[dict[str, Any]]:
    """The segments an earlier run left in the cache; nothing is requested.

    A finished segment needs its three files, complete and with the sha256
    recorded at download. The live segment is the snapshot record written by
    that run. Anything else is listed as unknown with the reason.
    """
    segments: list[dict[str, Any]] = []
    root = fetcher.cache / 'continuous'
    for folder in sorted(root.iterdir()) if root.is_dir() else ():
        match = SEGMENT.match(folder.name + '/')
        if not match or not folder.is_dir():
            continue
        relative = f'continuous/{folder.name}'
        state, reason = cached_archive(fetcher, relative)
        if state != 'finished':
            record = load_record(records / f'{folder.name}.json')
            if record and record.get('state') == 'live-partial' and (folder / 'bugs').is_dir():
                state, reason = 'live-partial', ''
        segments.append({'label': folder.name, 'number': int(match.group(1)),
                         'path': relative, 'state': state, 'reason': reason,
                         'entries': sorted(item.name for item in folder.iterdir())})
    return sorted(segments, key=lambda segment: segment['number'])


def import_finished(fetcher: ReadOnlyFetcher, relative: str, label: str, records: Path,
                    reimport: bool) -> dict[str, Any]:
    fetched = {name: fetcher.fetch(f'{relative}/{name}') for name in ARCHIVE_FILES}
    package = fetched['hephaestus-results.zip']
    cached = records / (label.replace('/', '-') + '.json')
    if not reimport and cached.exists():
        try:
            record = json.loads(cached.read_text())
        except ValueError:
            record = None
        if (isinstance(record, dict) and record.get('importer') == IMPORTER
                and record['source']['zip']['sha256'] == package.sha256):
            return record
    served = {name: fetched[name].path.read_bytes()
              for name in ('summary.json', 'provenance.json')}
    record = archive.import_archive(
        package.path, label, served,
        {'url': package.url, 'last_modified': package.last_modified,
         'fetched_at': package.fetched_at})
    record['importer'] = IMPORTER
    write_json(cached, record)
    return record


def git(*arguments: str) -> str:
    try:
        done = subprocess.run(['git', *arguments], cwd=ROOT, capture_output=True, text=True,
                              timeout=30, check=False)
    except (OSError, subprocess.SubprocessError):
        return ''
    return done.stdout.strip() if done.returncode == 0 else ''


def collect_evidence(listing: Mapping[str, Any], records: Mapping[str, Mapping[str, Any]],
                     out: Path) -> dict[str, dict[str, Any]]:
    """Unpack the first archived example of every fault signature under ``baseline/evidence``."""
    evidence: dict[str, dict[str, Any]] = {}
    for entry in listing['signatures']:
        if entry['kind'] != 'fault' or not entry['examples']:
            continue
        label, _, example = entry['examples'][0].partition(':')
        record = records[label]
        if record['state'] == 'finished':
            package = Path(record['source']['zip']['path'])
            destination = out / 'baseline' / 'evidence' / entry['id'] / label
            proof = archive.extract_example(package, example, destination)
            proof['origin'] = f'{package.relative_to(out)}!hephaestus-results/{example}/'
        else:
            found = next((item for item in record.get('examples') or ()
                          if item['signature'] == entry['signature']), None)
            if found is None:
                continue
            proof = {'entry': found['entry'], 'closure': found['closure'],
                     'files': found['files'], 'folder': found['cache'],
                     'non_blank_source_lines': None,
                     'suppression_or_internal_annotations': None,
                     'origin': f'{record["source"]["bugs"]}{found["entry"]}/'}
        proof['link'] = Path(proof['folder']).relative_to(out).as_posix() + '/'
        evidence[entry['id']] = proof
    return evidence


def gaps(listing: Mapping[str, Any], records: Sequence[Mapping[str, Any]],
         segments: Sequence[Mapping[str, Any]]) -> list[str]:
    """What the archive does not carry, stated from the imported records."""
    finished = [record for record in records if record['state'] == 'finished']
    notes: list[str] = []
    for field, name in (('hephaestus_commit', 'generator commit'),
                        ('hephaestus_command', 'fuzzer command line'),
                        ('run_started_at', 'container start time'),
                        ('run_finished_at', 'container finish time'),
                        ('image_id', 'image id')):
        absent = [record['label'] for record in finished
                  if not (record.get('provenance') or {}).get(field)]
        if absent:
            notes.append(f'`provenance.json` has no {name} in {len(absent)} of {len(finished)} '
                         'finished segments; it is reported as missing, not reconstructed.')
    reasons = sorted({(record.get('provenance') or {}).get('stop_reason') or 'missing'
                      for record in finished})
    notes.append('Recorded stop reasons: ' + '; '.join(reasons) + '. Exposure therefore comes '
                 'from the run name and file times, not from container timestamps.')
    fields = sorted({field for record in finished for field in record.get('index_fields') or ()})
    absent = [field for field in ('backends', 'error_phase') if field not in fields]
    if absent:
        notes.append('`index/findings.jsonl` has no ' + ' / '.join(f'`{field}`' for field in absent)
                     + ' field (present: ' + ', '.join(f'`{field}`' for field in fields)
                     + '); backend outcomes were read from `faults.json` instead and the '
                     'failing phase is not measured.')
    for record in records:
        if record['state'] != 'finished':
            run = (record.get('runs') or [{}])[0]
            notes.append(f'{record["label"]} is a live, partial segment: snapshot fetched '
                         f'{run.get("snapshot_fetched_at")}, files last modified '
                         f'{run.get("stats_last_modified")}; its counts will change and it has '
                         'no manifest, summary or provenance.')
    unknown = [segment['label'] + (f' ({segment["reason"]})' if segment.get('reason') else '')
               for segment in segments if segment['state'] == 'unknown']
    if unknown:
        notes.append('Segments that are neither finished nor live and were not imported: '
                     + ', '.join(unknown) + '.')
    platforms = sorted({str(platform) for record in finished
                        if (platform := (record.get('provenance') or {}).get('platform'))})
    recorded = sum(1 for record in finished if (record.get('provenance') or {}).get('platform'))
    notes += [
        'Only fault and inconclusive entries and their dependency modules are archived. The '
        'sources of passing programs are not, so the share of invalid generated programs '
        'cannot be recomputed from the archive: not measured.',
        'No program was executed in the continuous run (compile-only comparison). Wrong '
        'run-time behaviour is not measured in this baseline; it is not zero.',
        'One compiler version per segment and no older release: regressions are not measured.',
        'The rough signature keeps three frames and lumps every acceptance or diagnostic '
        'divergence into one bucket per kind; it is coarser than the G7 key (five normalized '
        'frames plus phase), so distinct root causes may share a signature and one root '
        'cause may span several.',
        'Platforms recorded in `provenance.json`: ' + (', '.join(platforms) or 'none')
        + (f' ({len(finished) - recorded} of {len(finished)} finished segments record none)'
           if recorded < len(finished) else '')
        + '; a target of any other host is not in the baseline.',
        'The October estimate and the 21 h snapshot quoted in the task are not used anywhere '
        'in these numbers.',
    ]
    if not listing['registry']['reported_with_rough_key']:
        notes.append('No reported issue has a derivable rough key, so "not in reported/" is '
                     'satisfied trivially by key and still needs the G7 search per candidate.')
    return notes


def run_baseline(options: argparse.Namespace) -> int:
    out = Path(options.out).resolve()
    work = out / 'baseline'
    offline = options.offline
    fetcher = ReadOnlyFetcher(options.base_url, work / 'cache', work / 'fetch-log.jsonl',
                              offline=offline)
    segments = (discover_cached(fetcher, work / 'segments') if offline
                else discover(fetcher))
    if not segments:
        print(f'no segment found {"in " + str(work / "cache") if offline else "on the server"}',
              file=sys.stderr)
        return 2
    finished = [segment for segment in segments if segment['state'] == 'finished']
    with ThreadPoolExecutor(options.jobs) as pool:
        # Downloads first, in parallel; imports are sequential and CPU-bound.
        list(pool.map(lambda job: fetcher.fetch(job),
                      [f'{segment["path"]}/{name}' for segment in finished
                       for name in ARCHIVE_FILES]))
    records: list[dict[str, Any]] = []
    for segment in segments:
        if segment['state'] == 'finished':
            record = import_finished(fetcher, segment['path'], segment['label'],
                                     work / 'segments', options.reimport)
        elif segment['state'] == 'live-partial' and offline:
            # The snapshot taken by the earlier run, as recorded then.
            record = load_record(work / 'segments' / f'{segment["label"]}.json')
            if record is None:
                continue
        elif segment['state'] == 'live-partial':
            record = archive.import_live(fetcher, segment['path'], segment['label'],
                                         refresh=options.refresh_live)
            record['importer'] = IMPORTER
            write_json(work / 'segments' / f'{segment["label"]}.json', record)
        else:
            continue
        records.append(record)
        print(f'{record["label"]}: {record["state"]}, '
              f'{sum(run["programs"] or 0 for run in record["runs"])} programs, '
              f'{len(record["signatures"])} signatures', flush=True)
    mirrors: list[dict[str, Any]] = []
    mirror_root = work / 'cache' / 'results'
    if offline:
        folders = ([item.name for item in mirror_root.iterdir() if item.is_dir()]
                   if mirror_root.is_dir() else [])
    else:
        try:
            folders = [name.rstrip('/') for name in fetcher.listing('results')
                       if name.endswith('/')]
        except FetchError:
            folders = []
    for folder in sorted(folders):
        if offline:
            if cached_archive(fetcher, f'results/{folder}')[0] != 'finished':
                continue
        else:
            entries = fetcher.listing(f'results/{folder}')
            if not all(name in entries for name in ARCHIVE_FILES):
                for name in entries:
                    if not name.endswith('/'):
                        fetcher.fetch(f'results/{folder}/{name}')
                continue
        record = import_finished(fetcher, f'results/{folder}', f'results/{folder}',
                                 work / 'segments', options.reimport)
        mirrors.append(baselines.mirror_view(record, records))
    reported = Path(options.reported)
    known = registries.seed_registry(reported / 'bugs.json', reported / 'schema.json')
    for key in ('bugs', 'schema'):
        path = Path(known['sources'][key]['path']).resolve()
        if path.is_relative_to(ROOT):
            known['sources'][key]['path'] = path.relative_to(ROOT).as_posix()
    listing = baselines.build_baseline(records, known, mirrors)
    evidence = collect_evidence(listing, {record['label']: record for record in records}, out)
    listing['evidence'] = evidence
    registry_path = out / 'registry' / 'known_issues.json'
    if registry_path.exists():
        # Signatures added by later windows stay; the reported list is re-read.
        try:
            known['baseline_signatures'] = (json.loads(registry_path.read_text())
                                            .get('baseline_signatures') or {})
        except ValueError:
            pass
    registries.add_baseline_signatures(known, (
        {'signature': entry['signature'], 'id': entry['id'], 'kind': entry['kind'],
         'first_seen': entry['first_seen'], 'occurrences': entry['occurrences']}
        for entry in listing['signatures']))
    registries.write_registry(known, registry_path)
    commit = git('rev-parse', 'HEAD') or 'unknown'
    dirty = ' (working tree has uncommitted changes)' if git('status', '--porcelain') else ''
    urls = sorted({str(record['source']['zip']['url']).split('/continuous/')[0]
                   for record in records
                   if (record.get('source') or {}).get('zip', {}).get('url')})
    context = {
        'command': 'python -m src.tools.p0_qa baseline' + (' --offline' if offline else ''),
        'harness_commit': commit, 'dirty': dirty,
        'base_url': options.base_url or ', '.join(urls) or 'not recorded',
        'offline': offline,
        'registry': registry_path.relative_to(out).as_posix(),
        'gaps': gaps(listing, records, segments),
    }
    listing['context'] = {**context, 'segments_discovered': [
        {key: segment[key] for key in ('label', 'state')} for segment in segments]}
    write_json(work / 'baseline.json', listing)
    (out / 'baseline.md').write_text(report.render(listing, records, evidence, context))
    pooled = listing['pooled']['finished']
    print(f'baseline: {pooled["segments"]} finished segments, '
          f'{report.number(pooled["observed_hours"], 2)} h, '
          f'{report.number(pooled["programs"])} programs, {pooled["distinct"]} fault signatures; '
          f'wrote {out / "baseline.md"}')
    broken = [record['label'] for record in records
              if record['validation'].get('ok') is False
              or any(item['ok'] is False for item in record['reconciliation'])]
    # A live folder is read while it is written: its mismatches are reported, not fatal.
    live = [label for label in broken
            if any(record['label'] == label and record['state'] != 'finished'
                   for record in records)]
    if live:
        print('live snapshot is not self-consistent (see baseline.md, section 2): '
              + ', '.join(live), file=sys.stderr)
    if len(broken) > len(live):
        print('integrity or reconciliation problems in: '
              + ', '.join(label for label in broken if label not in live), file=sys.stderr)
        return 2
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog='python -m src.tools.p0_qa', description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    command = commands.add_parser('baseline', help='import the archive and write baseline.md')
    command.add_argument('--base-url', default=os.environ.get(URL_VARIABLE) or None,
                         help=f'read-only results server (default: ${URL_VARIABLE})')
    command.add_argument('--offline', action='store_true',
                         help='send no request: rebuild from the files already in the cache')
    command.add_argument('--out', default='p0-run', help='output folder (never committed)')
    command.add_argument('--reported', default=str(ROOT / 'reported'),
                         help='folder with bugs.json and schema.json (read-only)')
    command.add_argument('--jobs', type=int, default=6, help='parallel downloads')
    command.add_argument('--reimport', action='store_true',
                         help='rebuild segment records even when the zip is unchanged')
    command.add_argument('--refresh-live', action='store_true',
                         help='fetch the live segment again instead of the cached snapshot')
    command = commands.add_parser('smoke', help='seeded generation in fresh processes, '
                                                'no compiler; unscored')
    command.add_argument('--seed', type=int, required=True, help='generator seed to log')
    command.add_argument('--out', required=True, help='folder for sources and smoke.json')
    command.add_argument('--generator-config', help='generator configuration (JSON)')
    options = parser.parse_args(argv)
    if options.command == 'smoke':
        record = smoke.run_smoke(options.seed, Path(options.out).resolve(),
                                 options.generator_config)
        print(f'smoke (unscored, no compiler): seed {record["seed"]}: {record["outcome"]}')
        for item in record['attempts']:
            source = item['source'] or {}
            print(f'  {item["name"]}: exit {item["exit"]}, {item["elapsed_seconds"]} s, '
                  f'sha256 {(source.get("sha256") or "no source")[:16]}')
        # A source that does not repeat is an observation; only a failed launch is an error.
        return 0 if all(item['source'] for item in record['attempts']) else 1
    if not options.base_url and not options.offline:
        parser.error(f'no results server: pass --base-url, set {URL_VARIABLE}, or use '
                     '--offline to rebuild from the cache')
    return run_baseline(options)


if __name__ == '__main__':
    sys.exit(main())
