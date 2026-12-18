"""Spreadsheet importer: date cells."""

import datetime

from backend import importer


def test_a_datetime_cell_parses_to_a_plain_date():
    """openpyxl hands back a datetime for a formatted date cell. datetime is a
    date subclass, so the old `isinstance(raw, date)` check passed it through
    unconverted -- a datetime where every caller expects a date."""
    d, precision = importer._parse_date(datetime.datetime(2024, 5, 31, 0, 0), None)
    assert type(d) is datetime.date and d == datetime.date(2024, 5, 31)
    assert precision == "day"


def test_a_date_cell_and_its_text_parse_the_same():
    assert importer._parse_date(datetime.date(2019, 1, 2), None) == (datetime.date(2019, 1, 2), "day")
    assert importer._parse_date("2019-01-02", None) == (datetime.date(2019, 1, 2), "day")
