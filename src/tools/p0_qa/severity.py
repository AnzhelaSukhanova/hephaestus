"""The guide's section 8 lookup: Impact/Likelihood/Workaround (+ regression) -> severity, priority.

A direct transcription of the table. Inputs are single letters: ``H``, ``M``,
``L`` and, for likelihood only, ``N`` (negligible). Nothing here decides what
I, L, W or R are; that takes evidence.
"""
from __future__ import annotations


# (I, L, W): (severity without regression, severity with a proven regression)
TABLE: dict[tuple[str, str, str], tuple[str, str]] = {
    ('H', 'H', 'H'): ('Critical', 'Critical'),
    ('H', 'H', 'M'): ('Critical', 'Critical'),
    ('H', 'M', 'H'): ('Critical', 'Critical'),
    ('H', 'H', 'L'): ('Major', 'Critical'),
    ('H', 'M', 'M'): ('Major', 'Critical'),
    ('H', 'M', 'L'): ('Major', 'Critical'),
    ('H', 'L', 'H'): ('Major', 'Critical'),
    ('M', 'H', 'H'): ('Major', 'Critical'),
    ('H', 'L', 'M'): ('Normal', 'Critical'),
    ('M', 'H', 'M'): ('Normal', 'Critical'),
    ('M', 'M', 'H'): ('Normal', 'Critical'),
    ('M', 'L', 'H'): ('Normal', 'Critical'),
    ('H', 'L', 'L'): ('Normal', 'Major'),
    ('H', 'N', 'H'): ('Normal', 'Major'),
    ('M', 'H', 'L'): ('Normal', 'Major'),
    ('M', 'M', 'M'): ('Normal', 'Major'),
    ('M', 'M', 'L'): ('Normal', 'Major'),
    ('M', 'L', 'M'): ('Normal', 'Major'),
    ('H', 'N', 'M'): ('Normal', 'Normal'),
    ('H', 'N', 'L'): ('Normal', 'Normal'),
    ('M', 'N', 'H'): ('Normal', 'Normal'),
    ('M', 'N', 'M'): ('Normal', 'Normal'),
    ('L', 'H', 'H'): ('Normal', 'Normal'),
    ('L', 'H', 'M'): ('Normal', 'Normal'),
    ('M', 'L', 'L'): ('Minor', 'Normal'),
    ('L', 'M', 'H'): ('Minor', 'Normal'),
    ('L', 'L', 'H'): ('Minor', 'Normal'),
    ('M', 'N', 'L'): ('Minor', 'Minor'),
    ('L', 'N', 'H'): ('Minor', 'Minor'),
    ('L', 'H', 'L'): ('Minor', 'Minor'),
    ('L', 'M', 'M'): ('Minor', 'Minor'),
    ('L', 'M', 'L'): ('Minor', 'Minor'),
    ('L', 'L', 'M'): ('Minor', 'Minor'),
    ('L', 'N', 'M'): ('Minor', 'Minor'),
    ('L', 'L', 'L'): ('Minor', 'Minor'),
    ('L', 'N', 'L'): ('Minor', 'Minor'),
}


def severity(impact: str, likelihood: str, workaround: str, regression: bool) -> str:
    return TABLE[(impact, likelihood, workaround)][1 if regression else 0]


def priority(impact: str, likelihood: str, workaround: str, regression: bool) -> str:
    """The deterministic eval priority of a table row."""
    level = severity(impact, likelihood, workaround, regression)
    if level == 'Critical':
        return 'P0'
    if level == 'Major':
        return 'P1' if impact == 'H' and likelihood in ('H', 'M') else 'P2'
    if level == 'Normal':
        return 'P3' if impact == 'H' else 'P4'
    return 'P5'
