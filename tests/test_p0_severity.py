"""The guide's section 8 lookup as transcribed in ``src.tools.p0_qa.severity``."""
from itertools import product
from pathlib import Path
import re

import pytest

from src.tools.p0_qa.severity import TABLE, priority, severity


ROOT = Path(__file__).resolve().parents[1]
GUIDE = ROOT / 'Kotlin Compiler QA Severity Guide.md'
# I/L/W triples -> (non-regression, regression), grouped as in the guide's table.
ROWS = {
    'HHH HHM HMH': ('Critical', 'Critical'),
    'HHL HMM HML HLH MHH': ('Major', 'Critical'),
    'HLM MHM MMH MLH': ('Normal', 'Critical'),
    'HLL HNH MHL MMM MML MLM': ('Normal', 'Major'),
    'HNM HNL MNH MNM LHH LHM': ('Normal', 'Normal'),
    'MLL LMH LLH': ('Minor', 'Normal'),
    'MNL LNH LHL LMM LML LLM LNM LLL LNL': ('Minor', 'Minor'),
}
EXPECTED = {tuple(triple): levels for triples, levels in ROWS.items()
            for triple in triples.split()}
TRIPLES = sorted(product('HML', 'HMLN', 'HML'))


def test_the_table_covers_all_36_combinations_once() -> None:
    assert len(EXPECTED) == 36
    assert sorted(EXPECTED) == TRIPLES
    assert sorted(TABLE) == TRIPLES


@pytest.mark.parametrize('triple', TRIPLES, ids=''.join)
@pytest.mark.parametrize('regression', [False, True], ids=['non-regression', 'regression'])
def test_severity_of_every_row_in_both_columns(triple, regression) -> None:
    assert severity(*triple, regression) == EXPECTED[triple][1 if regression else 0]


@pytest.mark.parametrize('triple', TRIPLES, ids=''.join)
@pytest.mark.parametrize('regression', [False, True], ids=['non-regression', 'regression'])
def test_priority_follows_the_deterministic_rule(triple, regression) -> None:
    impact, likelihood, _ = triple
    level = EXPECTED[triple][1 if regression else 0]
    expected = {
        'Critical': 'P0',
        'Major': 'P1' if impact == 'H' and likelihood in 'HM' else 'P2',
        'Normal': 'P3' if impact == 'H' else 'P4',
        'Minor': 'P5',
    }[level]
    assert priority(*triple, regression) == expected


def test_p0_routes_of_a_generated_case_at_low_likelihood() -> None:
    # Section 8.1: at L = LOW only a regression reaches P0, with H and W >= MEDIUM or M/L/H.
    reached = {(impact, workaround, regression)
               for impact, workaround, regression in product('HML', 'HML', [False, True])
               if priority(impact, 'L', workaround, regression) == 'P0'}
    assert reached == {('H', 'H', True), ('H', 'M', True), ('M', 'H', True)}


def test_never_p0_rows() -> None:
    for impact, workaround, regression in product('HML', 'HML', [False, True]):
        assert priority(impact, 'N', workaround, regression) != 'P0'
    for likelihood, regression in product('HMLN', [False, True]):
        # A false error fixable by an explicit type is M/x/L.
        assert priority('M', likelihood, 'L', regression) != 'P0'
        assert priority('L', likelihood, 'H', regression) != 'P0'


def test_unknown_letters_are_rejected() -> None:
    with pytest.raises(KeyError):
        severity('H', 'L', 'N', False)
    with pytest.raises(KeyError):
        priority('X', 'L', 'L', True)


def test_the_transcription_matches_the_guide_when_it_is_present() -> None:
    if not GUIDE.is_file():
        pytest.skip('the guide is not part of this checkout')
    row = re.compile(r'^\|\s*([HML])\s*\|\s*([HMLN])\s*\|\s*([HML])\s*\|\s*(\w+)\s*\|\s*(\w+)\s*\|')
    parsed = {}
    for line in GUIDE.read_text().splitlines():
        match = row.match(line)
        if match:
            parsed[match.group(1, 2, 3)] = match.group(4, 5)
    assert parsed == TABLE
