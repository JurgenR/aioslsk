import os
from pathlib import Path, PurePosixPath
import sys

import pytest

from aioslsk._util.config_view import ConfigView
from aioslsk._model.paths import to_path
from aioslsk._util.tickets import MAX_TICKET, TicketGenerator


class TestTicketGenerator:
    def test_counts_up_from_the_initial_value(self):
        tickets = TicketGenerator()
        assert [tickets.next() for _ in range(3)] == [2, 3, 4]

    def test_wraps_to_the_initial_value_after_32_bits(self):
        tickets = TicketGenerator(initial=10)
        tickets._current = MAX_TICKET - 1

        assert tickets.next() == MAX_TICKET
        assert tickets.next() == 10
        assert tickets.next() == 11

    def test_is_an_iterator(self):
        tickets = TicketGenerator()
        assert [next(tickets), next(tickets)] == [2, 3]

    def test_initial_value_must_fit_32_bits(self):
        with pytest.raises(ValueError):
            TicketGenerator(initial=MAX_TICKET + 1)

    def test_tickets_are_unique_for_a_long_run(self):
        tickets = TicketGenerator()
        seen = {tickets.next() for _ in range(100_000)}
        assert len(seen) == 100_000


class TestToPath:
    def test_str_and_path_give_equal_paths(self):
        assert to_path('/music/a') == to_path(Path('/music/a'))
        assert isinstance(to_path('/music/a'), Path)

    def test_any_pathlike_is_accepted(self):
        assert to_path(PurePosixPath('/music/a')) == Path('/music/a')

    def test_home_is_expanded(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
        monkeypatch.setenv('HOME', str(tmp_path))
        monkeypatch.setenv('USERPROFILE', str(tmp_path))

        assert to_path('~/Music') == tmp_path / 'Music'

    @pytest.mark.skipif(sys.platform == 'win32', reason="Windows swaps the name in the home folder")
    def test_a_tilde_that_cannot_be_expanded_is_left_as_written(self):
        # No such user: the path is a folder with an odd name
        assert to_path('~no-such-user-0/x') == Path('~no-such-user-0/x')

    def test_relative_stays_relative_by_default(self):
        assert to_path('music') == Path('music')
        assert not to_path('music').is_absolute()

    def test_absolute_flag_makes_it_absolute_without_touching_the_filesystem(self):
        result = to_path('music/../music/a', absolute=True)

        assert result.is_absolute()
        assert result == Path(os.path.abspath('music/a'))

    def test_bytes_are_refused(self):
        with pytest.raises(TypeError):
            to_path(b'/music')  # ty: ignore[invalid-argument-type]


class TestConfigView:
    def test_reads_the_current_value_each_time(self):
        holder = {'limit': 1}
        view = ConfigView(lambda: holder['limit'])

        assert view() == 1
        holder['limit'] = 2
        assert view() == 2

    def test_select_derives_a_slice_that_follows_the_source(self):
        holder = {'transfers': {'slots': 1}}
        view = ConfigView(lambda: holder['transfers']).select(lambda transfers: transfers['slots'])

        assert view() == 1
        holder['transfers'] = {'slots': 4}
        assert view() == 4

    def test_fixed_view_for_tests(self):
        assert ConfigView.fixed(7)() == 7
