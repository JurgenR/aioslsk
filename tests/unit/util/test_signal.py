import logging

import pytest

from aioslsk._util.signal import Signal


class TestSignal:
    def test_listeners_are_called_in_connect_order(self):
        signal: Signal[[str]] = Signal('status')
        calls: list[tuple[str, str]] = []
        signal.connect(lambda name: calls.append(('first', name)))
        signal.connect(lambda name: calls.append(('second', name)))

        signal.emit('alice')

        assert calls == [('first', 'alice'), ('second', 'alice')]

    def test_keyword_arguments_are_passed_on(self):
        signal: Signal[[str, int]] = Signal('stats')
        received: list[tuple[str, int]] = []
        signal.connect(lambda name, speed: received.append((name, speed)))

        signal.emit('alice', speed=5)

        assert received == [('alice', 5)]

    def test_emit_without_listeners_is_fine(self):
        Signal[[]]('empty').emit()

    def test_failing_listener_is_logged_and_the_others_still_run(self, caplog):
        signal: Signal[[]] = Signal('closed')
        calls: list[str] = []

        def bad() -> None:
            raise ValueError("bad")

        signal.connect(bad)
        signal.connect(lambda: calls.append('after'))

        with caplog.at_level(logging.ERROR, logger='aioslsk._util.signal'):
            signal.emit()

        assert calls == ['after']
        assert any('closed' in record.getMessage() for record in caplog.records)

    def test_strict_mode_raises_after_all_listeners_ran(self, caplog):
        signal: Signal[[]] = Signal('closed', strict=True)
        calls: list[str] = []

        def bad() -> None:
            raise ValueError("bad")

        signal.connect(bad)
        signal.connect(lambda: calls.append('after'))

        with caplog.at_level(logging.ERROR, logger='aioslsk._util.signal'), pytest.raises(ValueError):
            signal.emit()

        assert calls == ['after']

    def test_listener_connected_by_a_listener_runs_from_the_next_emit(self):
        signal: Signal[[]] = Signal('x')
        calls: list[str] = []
        signal.connect(lambda: signal.connect(lambda: calls.append('late')))

        signal.emit()
        assert calls == []
        signal.emit()
        assert calls == ['late']
