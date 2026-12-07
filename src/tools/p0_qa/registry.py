"""Known-issue registry: what was reported before, and which rough signatures are old news.

Seeded from the read-only ``reported/bugs.json`` (validated against
``reported/schema.json``) and never from a tracker. Reproducer code is left in
``reported/``: the registry keeps identifiers and keys, not test programs.
Baseline signatures are added next to the reported issues so that a later
window's "first seen" uses the same rule as the baseline.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
import hashlib
import json
from pathlib import Path
import re
from typing import Any

from ci.results import crash_signature
from src.tools.p0_qa.fetch import sha256_file, utc_now


SCHEMA = 1
EXCEPTION_LINE = re.compile(r'^\s*(?:exception:\s*|Caused by:\s*)?[\w$]+(?:\.[\w$]+)+'
                            r'(?:Exception|Error|Attachments)\b')
FRAME_LINE = re.compile(r'^\s*at [\w.$<>]+\(')


def signature_id(signature: str) -> str:
    return 'S' + hashlib.sha256(signature.encode()).hexdigest()[:8]


def reported_signature(lines: Iterable[str]) -> str | None:
    """The rough key of a reported stack trace, or None when there is no trace to key.

    Same key as ``ci.results.crash_signature`` (root-cause exception plus top
    three frames); a compile error message or a title has no such key.
    """
    lines = [str(line) for line in lines]
    if not any(FRAME_LINE.match(line) for line in lines):
        return None
    start = next((index for index, line in enumerate(lines) if EXCEPTION_LINE.match(line)), None)
    if start is None:
        return None
    return crash_signature('\n'.join(lines[start:]))




def schema_deviations(entries: list[Any], schema: Any) -> list[dict[str, Any]]:
    """Entries whose keys differ from the template entry of ``schema.json``."""
    template = schema[0] if isinstance(schema, list) and schema else schema
    if not isinstance(template, dict):
        return [{'entry': None, 'problem': 'schema.json has no template entry'}]
    problems: list[dict[str, Any]] = []
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            problems.append({'entry': index, 'problem': 'not an object'})
            continue
        missing = sorted(set(template) - set(entry))
        extra = sorted(set(entry) - set(template))
        nested = [key for key, value in template.items()
                  if isinstance(value, dict) and isinstance(entry.get(key), dict)
                  and set(value) - set(entry[key])]
        if missing or extra or nested:
            problems.append({'entry': index, 'bugid': entry.get('bugid'), 'missing': missing,
                             'extra': extra, 'nested_missing': sorted(nested)})
    return problems


def seed_registry(bugs: Path, schema: Path) -> dict[str, Any]:
    entries = json.loads(bugs.read_text())
    template = json.loads(schema.read_text())
    if not isinstance(entries, list):
        raise ValueError(f'{bugs}: expected a list of reported bugs')
    reported: list[dict[str, Any]] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        errors = entry.get('errormsg')
        lines = errors if isinstance(errors, list) else [errors] if errors else []
        key = reported_signature(lines)
        reported.append({
            'id': entry.get('bugid'),
            'language': entry.get('language'),
            'compiler': entry.get('compiler'),
            'title': entry.get('title'),
            'date': entry.get('date'),
            'status': entry.get('status'),
            'resolution': entry.get('resolution'),
            'symptom': entry.get('symptom'),
            'oracle': entry.get('oracle'),
            'mutator': entry.get('mutator'),
            'tracker': (entry.get('links') or {}).get('issuetracker'),
            'characteristics': (entry.get('chars') or {}).get('characteristics') or [],
            'rough_signature': key,
            'rough_signature_id': signature_id(key) if key else None,
        })
    return {
        'schema': SCHEMA,
        'seeded_at': utc_now(),
        'sources': {
            'bugs': {'path': str(bugs), 'sha256': sha256_file(bugs), 'entries': len(entries)},
            'schema': {'path': str(schema), 'sha256': sha256_file(schema)},
        },
        'schema_deviations': schema_deviations(entries, template),
        'key_rule': 'rough signature = ci.results.crash_signature: root-cause exception class '
                    '+ top three frames; reported entries without a stack trace have no key '
                    'and can only be matched by a manual duplicate search (G7)',
        'reported': reported,
        'baseline_signatures': {},
    }


def reported_keys(registry: Mapping[str, Any]) -> dict[str, list[str]]:
    """Rough signature -> ids of the reported issues carrying it."""
    keys: dict[str, list[str]] = {}
    for entry in registry.get('reported') or ():
        if entry.get('rough_signature'):
            keys.setdefault(entry['rough_signature'], []).append(str(entry.get('id')))
    return keys


def known_signatures(registry: Mapping[str, Any]) -> set[str]:
    """Every rough signature that is not new: reported, or already in the baseline."""
    return set(reported_keys(registry)) | set(registry.get('baseline_signatures') or {})


def add_baseline_signatures(registry: dict[str, Any],
                            signatures: Iterable[Mapping[str, Any]]) -> None:
    """Record the baseline's rough signatures; an existing entry keeps its first sighting."""
    known = registry.setdefault('baseline_signatures', {})
    for item in signatures:
        known.setdefault(item['signature'], {
            'id': item['id'],
            'kind': item['kind'],
            'first_seen': item['first_seen'],
            'occurrences': item['occurrences'],
            'status': 'baseline rough signature: ungraded, not a validated finding',
        })


def write_registry(registry: Mapping[str, Any], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + '.tmp')
    temporary.write_text(json.dumps(registry, indent=2) + '\n')
    temporary.replace(path)
