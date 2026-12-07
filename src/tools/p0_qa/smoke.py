"""Hermetic generator smoke: one seeded program, generated in fresh processes.

``python -m src.tools.p0_qa smoke --seed N --out DIR`` generates the program
of seed ``N`` several times, each in its own process, saves every source with
its sha256 and reports whether the bytes repeat. No compiler is installed,
located or run, so the outcome says nothing about any compiler: the record is
marked unscored and can never enter a findings count.
"""
from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
import hashlib
import json
import os
from pathlib import Path
import platform
import subprocess
import sys
import time
from typing import Any

from src.tools.p0_qa.fetch import sha256_file, utc_now


ROOT = Path(__file__).resolve().parents[3]
PACKAGE = 'src.d1'
TIMEOUT = 60
# Each group runs twice; the second group pins Python's string hashing, which
# orders the generator's word pool.
GROUPS: tuple[tuple[str, Mapping[str, str]], ...] = (
    ('default-environment', {}),
    ('fixed-hash-seed', {'PYTHONHASHSEED': '0'}),
)


def generate(seed: int, config: str | None = None) -> str:
    """The Kotlin source the generator emits for ``seed`` in this process."""
    from src import utils
    from src.generators.config import cfg
    from src.generators.generator import Generator
    from src.translators.kotlin import KotlinTranslator

    utils.random.remove_reserved_words('kotlin')
    if config:
        with open(config) as source:
            cfg.json_config(json.load(source))
    utils.random.r.seed(seed)
    generator = Generator(language='kotlin', logger=None, options={}, target_module=PACKAGE)
    program = generator.generate()
    return utils.translate_program(KotlinTranslator(PACKAGE, {}), program)


def child(arguments: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(prog='python -m src.tools.p0_qa.smoke')
    parser.add_argument('--seed', type=int, required=True)
    parser.add_argument('--to', type=Path, required=True)
    parser.add_argument('--generator-config')
    options = parser.parse_args(arguments)
    options.to.write_text(generate(options.seed, options.generator_config))
    return 0


def git(*arguments: str) -> str:
    try:
        done = subprocess.run(['git', *arguments], cwd=ROOT, capture_output=True, text=True,
                              timeout=30, check=False)
    except (OSError, subprocess.SubprocessError):
        return ''
    return done.stdout.strip() if done.returncode == 0 else ''


def attempt(name: str, seed: int, config: str | None, extra: Mapping[str, str],
            out: Path) -> dict[str, Any]:
    """One fresh-process generation: argv without a shell, streams kept apart."""
    folder = out / name
    folder.mkdir(parents=True, exist_ok=True)
    source = folder / 'program.kt'
    source.unlink(missing_ok=True)
    argv = [sys.executable, '-m', 'src.tools.p0_qa.smoke', '--seed', str(seed),
            '--to', str(source)]
    if config:
        argv += ['--generator-config', config]
    env = {key: value for key, value in os.environ.items() if key != 'PYTHONHASHSEED'}
    env.update(extra)
    started_at = utc_now()
    started = time.monotonic()
    record: dict[str, Any] = {
        'name': name, 'argv': argv, 'cwd': str(ROOT), 'environment_set': dict(extra),
        'environment_removed': ['PYTHONHASHSEED'], 'started_at': started_at,
    }
    try:
        done = subprocess.run(argv, cwd=ROOT, env=env, capture_output=True, timeout=TIMEOUT,
                              check=False)
        stdout, stderr, record['exit'] = done.stdout, done.stderr, done.returncode
    except subprocess.TimeoutExpired as exc:
        stdout, stderr = exc.stdout or b'', exc.stderr or b''
        record['exit'] = None
        record['launch_failure'] = f'timed out after {TIMEOUT} s'
    except OSError as exc:
        stdout, stderr = b'', b''
        record['exit'] = None
        record['launch_failure'] = str(exc)
    record['elapsed_seconds'] = round(time.monotonic() - started, 3)
    record['finished_at'] = utc_now()
    (folder / 'stdout.txt').write_bytes(stdout)
    (folder / 'stderr.txt').write_bytes(stderr)
    record['stdout'] = {'path': f'{name}/stdout.txt', 'bytes': len(stdout),
                        'sha256': hashlib.sha256(stdout).hexdigest()}
    record['stderr'] = {'path': f'{name}/stderr.txt', 'bytes': len(stderr),
                        'sha256': hashlib.sha256(stderr).hexdigest()}
    if record['exit'] == 0 and source.is_file():
        text = source.read_text()
        record['source'] = {
            'path': f'{name}/program.kt', 'bytes': source.stat().st_size,
            'sha256': sha256_file(source),
            'non_blank_lines': sum(1 for line in text.splitlines() if line.strip()),
        }
    else:
        record['source'] = None
    return record


def repeats(attempts: Sequence[Mapping[str, Any]]) -> bool | None:
    """True/False when every attempt produced a source; None when one did not."""
    digests = [(item.get('source') or {}).get('sha256') for item in attempts]
    if not digests or any(digest is None for digest in digests):
        return None
    return len(set(digests)) == 1


def run_smoke(seed: int, out: Path, config: str | None = None) -> dict[str, Any]:
    out.mkdir(parents=True, exist_ok=True)
    groups: dict[str, Any] = {}
    attempts: list[dict[str, Any]] = []
    for name, extra in GROUPS:
        pair = [attempt(f'{name}-{index}', seed, config, extra, out) for index in (1, 2)]
        attempts += pair
        groups[name] = {'attempts': [item['name'] for item in pair],
                        'bytes_repeat': repeats(pair)}
    produced = [item for item in attempts if item['source']]
    regenerates = repeats(attempts)
    if regenerates is None:
        outcome = (f'inconclusive: {len(attempts) - len(produced)} of {len(attempts)} attempts '
                   'produced no source')
    elif regenerates:
        outcome = 'every fresh process produced the same bytes for this seed'
    elif groups['fixed-hash-seed']['bytes_repeat']:
        outcome = ('the seed repeats only with PYTHONHASHSEED pinned; the seed alone does '
                   'not regenerate the source')
    else:
        outcome = ('fresh processes produced different sources for the same seed; the seed '
                   'does not regenerate the source at this commit')
    record = {
        'kind': 'hermetic generator smoke',
        'scored': False,
        'note': 'No compiler was installed, located or run. This is not a compiler '
                'observation, not integration evidence and not a finding.',
        'seed': seed,
        'generator_commit': git('rev-parse', 'HEAD') or 'unknown',
        'working_tree_dirty': bool(git('status', '--porcelain')),
        'generator_config': ({'path': config, 'sha256': sha256_file(Path(config))} if config
                             else 'built-in defaults (no --generator-config)'),
        'language': 'kotlin',
        'package': PACKAGE,
        'python': platform.python_version(),
        'host': {'system': platform.system(), 'machine': platform.machine(),
                 'release': platform.release()},
        'created_at': utc_now(),
        'attempts': attempts,
        'groups': groups,
        'seed_regenerates_source': regenerates,
        'outcome': outcome,
    }
    temporary = out / 'smoke.json.tmp'
    temporary.write_text(json.dumps(record, indent=2) + '\n')
    temporary.replace(out / 'smoke.json')
    return record


if __name__ == '__main__':
    sys.exit(child(sys.argv[1:]))
