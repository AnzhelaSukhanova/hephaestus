"""The hermetic generator smoke (``python -m src.tools.p0_qa smoke``).

It generates in fresh processes and never touches a compiler; whatever it
observes is unscored.
"""
import hashlib
import json
from pathlib import Path
import subprocess
import sys

import pytest

from src.tools.p0_qa import __main__ as cli
from src.tools.p0_qa import smoke


def source(digest: str | None) -> dict:
    return {'source': {'sha256': digest} if digest else None}


def test_repeats_needs_a_source_from_every_attempt() -> None:
    assert smoke.repeats([source('a'), source('a')]) is True
    assert smoke.repeats([source('a'), source('b')]) is False
    # A missing source is inconclusive, never "the same" and never "different".
    assert smoke.repeats([source('a'), source(None)]) is None
    assert smoke.repeats([]) is None


def test_an_attempt_is_a_fresh_process_run_without_a_shell(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    calls: list[tuple[list[str], dict]] = []

    def run(argv: list[str], **options) -> subprocess.CompletedProcess[bytes]:
        calls.append((argv, options))
        Path(argv[argv.index('--to') + 1]).write_text('package src.d1\n\nfun main() {}\n')
        return subprocess.CompletedProcess(argv, 0, b'out', b'warning')

    monkeypatch.setenv('PYTHONHASHSEED', '123')
    monkeypatch.setattr(smoke.subprocess, 'run', run)
    record = smoke.attempt('fixed-1', 7, None, {'PYTHONHASHSEED': '0'}, tmp_path)
    plain = smoke.attempt('default-1', 7, 'config.json', {}, tmp_path)
    (argv, options), (other, defaults) = calls
    assert argv == [sys.executable, '-m', 'src.tools.p0_qa.smoke', '--seed', '7',
                    '--to', str(tmp_path / 'fixed-1/program.kt')]
    assert other[-2:] == ['--generator-config', 'config.json']
    assert 'shell' not in options and options['cwd'] == smoke.ROOT
    assert options['timeout'] == smoke.TIMEOUT
    # The inherited hash seed is dropped; only the group's own value is set.
    assert options['env']['PYTHONHASHSEED'] == '0'
    assert 'PYTHONHASHSEED' not in defaults['env']
    assert record['argv'] == argv and record['exit'] == 0
    assert record['environment_set'] == {'PYTHONHASHSEED': '0'}
    assert plain['environment_set'] == {}
    # The two streams are kept apart, byte for byte.
    assert (tmp_path / 'fixed-1/stdout.txt').read_bytes() == b'out'
    assert (tmp_path / 'fixed-1/stderr.txt').read_bytes() == b'warning'
    assert record['stderr'] == {'path': 'fixed-1/stderr.txt', 'bytes': 7,
                                'sha256': hashlib.sha256(b'warning').hexdigest()}
    assert record['source'] == {
        'path': 'fixed-1/program.kt', 'bytes': 30, 'non_blank_lines': 2,
        'sha256': hashlib.sha256(b'package src.d1\n\nfun main() {}\n').hexdigest()}


@pytest.mark.parametrize(('failure', 'expected'), [
    (subprocess.TimeoutExpired(['x'], 60, b'partial', b''), 'timed out after 60 s'),
    (FileNotFoundError('no interpreter'), 'no interpreter'),
])
def test_a_failed_launch_is_recorded_without_a_source(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path, failure: Exception,
        expected: str) -> None:
    def run(argv: list[str], **options) -> subprocess.CompletedProcess[bytes]:
        raise failure

    monkeypatch.setattr(smoke.subprocess, 'run', run)
    record = smoke.attempt('default-1', 7, None, {}, tmp_path)
    assert record['exit'] is None and record['source'] is None
    assert record['launch_failure'] == expected
    assert not (tmp_path / 'default-1/program.kt').exists()


def test_a_stale_source_of_an_earlier_run_is_not_taken_for_a_new_one(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    stale = tmp_path / 'default-1/program.kt'
    stale.parent.mkdir()
    stale.write_text('package old\n')
    monkeypatch.setattr(smoke.subprocess, 'run', lambda argv, **options:
                        subprocess.CompletedProcess(argv, 1, b'', b'Traceback'))
    record = smoke.attempt('default-1', 7, None, {}, tmp_path)
    assert record['exit'] == 1 and record['source'] is None
    assert not stale.exists()


def outcomes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, digests: list[str | None]) -> dict:
    pending = iter(digests)
    monkeypatch.setattr(smoke, 'attempt', lambda name, *_: {
        'name': name, 'exit': 0, 'elapsed_seconds': 0.0, **source(next(pending))})
    return smoke.run_smoke(7, tmp_path)


@pytest.mark.parametrize(('digests', 'regenerates', 'outcome'), [
    (['a', 'a', 'a', 'a'], True, 'every fresh process produced the same bytes'),
    (['a', 'b', 'c', 'c'], False, 'the seed repeats only with PYTHONHASHSEED pinned'),
    (['a', 'a', 'b', 'c'], False, 'fresh processes produced different sources'),
    (['a', None, 'a', 'a'], None, 'inconclusive: 1 of 4 attempts produced no source'),
])
def test_the_outcome_says_what_was_observed_and_is_never_scored(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path, digests: list[str | None],
        regenerates: bool | None, outcome: str) -> None:
    record = outcomes(monkeypatch, tmp_path, digests)
    assert record['seed_regenerates_source'] is regenerates
    assert record['outcome'].startswith(outcome)
    assert record['scored'] is False and 'not a finding' in record['note']
    assert record['seed'] == 7
    assert [item['name'] for item in record['attempts']] == [
        'default-environment-1', 'default-environment-2',
        'fixed-hash-seed-1', 'fixed-hash-seed-2']
    assert json.loads((tmp_path / 'smoke.json').read_text()) == record


def test_generation_runs_for_real_without_any_compiler(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
        capsys: pytest.CaptureFixture[str]) -> None:
    """Four real generator processes with nothing on PATH and no compiler store."""
    empty = tmp_path / 'empty'
    empty.mkdir()
    monkeypatch.setenv('PATH', str(empty))
    monkeypatch.setenv('KOTLIN_COMPILERS_HOME', str(tmp_path / 'absent'))
    out = tmp_path / 'smoke'
    status = cli.main(['smoke', '--seed', '20261207', '--out', str(out)])
    assert 'smoke (unscored, no compiler): seed 20261207' in capsys.readouterr().out
    record = json.loads((out / 'smoke.json').read_text())
    assert record['scored'] is False and record['seed'] == 20261207
    assert record['generator_config'] == 'built-in defaults (no --generator-config)'
    assert len(record['attempts']) == 4
    # The generator can give up on a program, so an attempt may end without a source; the
    # record then has to say so. No compiler is needed for the ones that do produce one.
    produced = [item for item in record['attempts'] if item['source']]
    assert produced
    assert status == (0 if len(produced) == 4 else 1)
    for item in record['attempts']:
        assert item['argv'][0] == sys.executable
        if item not in produced:
            assert item['exit'] != 0 and not (out / item['name'] / 'program.kt').exists()
            continue
        saved = out / item['source']['path']
        text = saved.read_text()
        assert item['exit'] == 0 and 'launch_failure' not in item
        assert hashlib.sha256(saved.read_bytes()).hexdigest() == item['source']['sha256']
        assert text.startswith('package src.d1\n') and 'fun ' in text
    # Whether the bytes repeat is an observation of this commit, not a requirement here;
    # the record must only agree with the saved files.
    digests = {item['source']['sha256'] for item in produced}
    expected = None if len(produced) < 4 else len(digests) == 1
    assert record['seed_regenerates_source'] is expected
    assert not (tmp_path / 'absent').exists()
