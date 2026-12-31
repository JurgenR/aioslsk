"""The logger that puts the data of a line in fields"""

import logging

import pytest

from aioslsk._util.log import FieldLogger, LogFields

NAME = 'aioslsk.test_log'


class Thing:
    def __init__(self, **fields: str | int) -> None:
        self.fields = fields
        self.asked = 0

    def log_fields(self) -> LogFields:
        self.asked += 1
        return self.fields


@pytest.fixture
def logger(caplog: pytest.LogCaptureFixture) -> FieldLogger:
    caplog.set_level(logging.INFO, logger=NAME)
    return FieldLogger(NAME)


def test_the_arguments_give_the_fields(logger: FieldLogger, caplog: pytest.LogCaptureFixture):
    first, second = Thing(username='alice', port=1), Thing(username='bob', state='queued')

    logger.info("%s and %s, %d", first, second, 3, extra={'port': 2})

    (record,) = caplog.records
    assert (record.username, record.port, record.state) == ('alice', 2, 'queued')  # type: ignore[attr-defined]


def test_nothing_is_collected_for_a_line_that_is_not_logged(logger: FieldLogger, caplog: pytest.LogCaptureFixture):
    thing = Thing(username='alice')

    logger.debug("%s", thing)

    assert caplog.records == []
    assert thing.asked == 0


def test_a_line_is_of_who_wrote_it(logger: FieldLogger, caplog: pytest.LogCaptureFixture):
    logger.info("a line")
    logger.log(logging.INFO, "a line")
    try:
        raise ValueError

    except ValueError:
        logger.exception("a line")

    assert {record.funcName for record in caplog.records} == {'test_a_line_is_of_who_wrote_it'}
    assert caplog.records[-1].exc_info is not None
