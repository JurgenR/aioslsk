"""Where a download goes, and the check that it stays there"""

from pathlib import Path
import sys

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from aioslsk._core.transfers.downloads.destination import NAME_RESERVE, DestinationPlanner, PlannedDestination, is_inside
from aioslsk._model.config import DownloadConfig
from aioslsk._model.errors import UnsafeDownloadPathError
from aioslsk._model.paths import to_path
from aioslsk._model.hooks import Destination, DestinationRequest
from aioslsk._model.paths import MAX_NAME_BYTES
from aioslsk._util.config_view import ConfigView

REMOTE = '@@music\\Artist\\Album\\01 - Track.flac'


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return tmp_path / 'downloads'


def planner(root: Path, layout: str = '', policy=None, **kwargs) -> DestinationPlanner:
    config = DownloadConfig(directory=root, layout=layout, **kwargs)
    return DestinationPlanner(ConfigView.fixed(config), policy)


class TestLayout:
    @pytest.mark.parametrize(
        ('layout', 'expected'),
        [
            ('', ''),
            ('{parent}', 'Album'),
            ('{username}', 'alice'),
            ('{username}/{parent}', 'alice/Album'),
            ('{path}', 'Artist/Album'),
            ('{username}\\{path}', 'alice/Artist/Album'),
            ('by-{username}/{parent}', 'by-alice/Album'),
            ('Music//{parent}/', 'Music/Album'),
            ('./{parent}', 'Album'),
        ],
    )
    def test_the_folder_of_a_layout(self, root: Path, layout: str, expected: str):
        assert planner(root, layout).plan('alice', REMOTE).layout_dir == expected

    def test_a_file_without_a_folder_has_no_parent(self, root: Path):
        assert planner(root, '{parent}').plan('alice', '@@music\\track.flac').layout_dir == ''

    def test_the_share_name_is_dropped_from_the_path_only_when_it_is_one(self, root: Path):
        assert planner(root, '{path}').plan('alice', 'Music\\Artist\\track.flac').layout_dir == 'Music/Artist'

    def test_what_a_peer_chose_is_made_safe(self, root: Path):
        plan = planner(root, '{username}/{path}').plan('al:ice', '@@m\\..\\CON\\a*b\\x.flac')

        assert plan.layout_dir == 'al_ice/__/_CON/a_b'

    def test_the_layout_can_not_leave_the_root(self, root: Path):
        with pytest.raises(UnsafeDownloadPathError):
            planner(root, '../{parent}').plan('alice', REMOTE)

    def test_a_username_cannot_either(self, root: Path):
        assert planner(root, '{username}').plan('../..', REMOTE).layout_dir == '..___'


class TestOverrides:
    def test_a_relative_directory_is_below_the_root(self, root: Path):
        plan = planner(root).plan('alice', REMOTE, directory='Soundtracks/Movies')

        assert plan.directory_override == 'Soundtracks/Movies'

    def test_an_absolute_directory_is_kept(self, root: Path, tmp_path: Path):
        plan = planner(root).plan('alice', REMOTE, directory=tmp_path / 'elsewhere')

        assert plan.directory_override == str(tmp_path / 'elsewhere')

    @pytest.mark.parametrize('directory', ['..', '../x', 'a/../../x', 'a\\..\\..\\x'])
    def test_a_relative_directory_cannot_leave_the_root(self, root: Path, directory: str):
        with pytest.raises(UnsafeDownloadPathError) as caught:
            planner(root).plan('alice', REMOTE, directory=directory)

        assert caught.value.path == directory

    def test_a_dot_dot_is_refused_even_when_the_result_stays_inside(self, root: Path):
        with pytest.raises(UnsafeDownloadPathError):
            planner(root).plan('alice', REMOTE, directory='a/../b')

    def test_a_filename_is_kept_as_it_was_given(self, root: Path):
        plan = planner(root).plan('alice', REMOTE, filename='My: Song.flac')

        assert plan.filename_override == 'My: Song.flac'


class TestTarget:
    def test_the_target_is_in_the_layout_folder(self, root: Path):
        target = planner(root, '{parent}').target(PlannedDestination('Album'), REMOTE)

        assert target == root / 'Album' / '01 - Track.flac'

    def test_a_flat_layout_puts_it_in_the_root(self, root: Path):
        assert planner(root).target(PlannedDestination(''), REMOTE) == root / '01 - Track.flac'

    def test_an_override_replaces_the_layout(self, root: Path):
        plan = PlannedDestination('Album', directory_override='Other', filename_override='x.flac')

        assert planner(root).target(plan, REMOTE) == root / 'Other' / 'x.flac'

    def test_an_absolute_override_is_outside_the_root(self, root: Path, tmp_path: Path):
        plan = PlannedDestination('', directory_override=str(tmp_path / 'elsewhere'))

        assert planner(root).target(plan, REMOTE) == tmp_path / 'elsewhere' / '01 - Track.flac'

    def test_the_root_is_the_one_of_now(self, root: Path, tmp_path: Path):
        other = tmp_path / 'other'
        holder = [DownloadConfig(directory=root)]
        planner_ = DestinationPlanner(ConfigView(lambda: holder[0]))
        plan = PlannedDestination('Album')
        assert planner_.target(plan, REMOTE).parent == root / 'Album'

        holder[0] = DownloadConfig(directory=other)

        assert planner_.target(plan, REMOTE).parent == other / 'Album'

    def test_a_stored_plan_that_was_changed_cannot_leave_the_root(self, root: Path):
        with pytest.raises(UnsafeDownloadPathError):
            planner(root).target(PlannedDestination('../../etc'), REMOTE)

    def test_the_name_leaves_room_for_a_number(self, root: Path):
        target = planner(root).target(PlannedDestination(''), 'x\\' + 'n' * 400 + '.flac')

        assert len(target.name.encode()) == MAX_NAME_BYTES - NAME_RESERVE

    def test_a_remote_path_without_a_name(self, root: Path):
        assert planner(root).target(PlannedDestination(''), '').name == '_'

    def test_without_a_download_directory_there_is_no_target(self):
        planner_ = DestinationPlanner(ConfigView.fixed(DownloadConfig()))

        with pytest.raises(OSError, match="no download directory"):
            planner_.target(PlannedDestination(''), REMOTE)

    def test_the_incomplete_folder(self, root: Path, tmp_path: Path):
        assert planner(root).incomplete_directory() == root / '.incomplete'
        assert planner(root, incomplete_directory=tmp_path / 'inc').incomplete_directory() == tmp_path / 'inc'


class TestPolicy:
    def test_the_policy_is_asked_with_the_request(self, root: Path):
        asked: list[DestinationRequest] = []

        def policy(request: DestinationRequest) -> Destination:
            asked.append(request)
            return Destination('by user/' + request.username, 'chosen.flac')

        plan = planner(root, '{parent}', policy).plan('alice', REMOTE, size=12)

        assert asked == [DestinationRequest('alice', REMOTE, 12)]
        assert plan == PlannedDestination('by user/alice', None, 'chosen.flac')

    def test_the_policy_replaces_the_layout(self, root: Path):
        plan = planner(root, '{parent}', lambda request: Destination('x')).plan('alice', REMOTE)

        assert plan.layout_dir == 'x'

    def test_what_the_policy_gives_is_not_sanitised(self, root: Path):
        plan = planner(root, policy=lambda request: Destination('a?b')).plan('alice', REMOTE)

        assert plan.layout_dir == 'a?b'

    @pytest.mark.parametrize('directory', ['..', 'a/../..', '../x'])
    def test_a_policy_cannot_leave_the_root(self, root: Path, directory: str):
        with pytest.raises(UnsafeDownloadPathError):
            planner(root, policy=lambda request: Destination(directory)).plan('alice', REMOTE)

    def test_nor_with_an_absolute_directory(self, root: Path, tmp_path: Path):
        with pytest.raises(UnsafeDownloadPathError):
            planner(root, policy=lambda request: Destination(tmp_path)).plan('alice', REMOTE)

    @pytest.mark.parametrize('filename', ['', '.', '..', 'a/b', 'a\\b', '../x', 'a\0b'])
    def test_a_filename_of_the_policy_is_one_name(self, root: Path, filename: str):
        with pytest.raises(UnsafeDownloadPathError):
            planner(root, policy=lambda request: Destination('x', filename)).plan('alice', REMOTE)


class TestContainment:
    @pytest.mark.parametrize(
        ('path', 'inside'),
        [
            ('/r', True),
            ('/r/a', True),
            ('/r/a/../b', True),
            ('/r/..', False),
            ('/r/a/../../x', False),
            ('/rx', False),
            ('/r/../r/a', True),
        ],
    )
    def test_it_goes_by_names(self, path: str, inside: bool):
        assert is_inside(Path(path), Path('/r')) is inside


# Remote paths as peers write them: any mix of separators, dots, device names,
# long names, characters that no file system takes
parts = st.one_of(
    st.sampled_from(
        ['..', '.', '', 'CON', 'nul.txt', 'a:b', '@@share', 'x' * 400, 'é' * 300, 'a/b', 'a\x00b', '\ud800']
    ),
    st.text(max_size=40),
)
remote_paths = st.lists(parts, min_size=0, max_size=8).map(lambda items: '\\'.join(items))
layouts = st.sampled_from(
    ['', '{parent}', '{username}', '{username}/{parent}', '{path}', 'x/{path}/{parent}', '{path}{path}']
)
usernames = st.one_of(st.text(max_size=30), st.sampled_from(['..', '../..', 'a/b', 'CON', 'x' * 300]))


class TestPathSafety:
    """Whatever a peer sends, the path stays in the download folder and its
    name fits the file system (the traversal in v1 is one of the cases)
    """

    @settings(max_examples=400, deadline=None)
    @given(remote=remote_paths, layout=layouts, username=usernames, portable=st.booleans())
    def test_a_target_from_a_layout_is_inside_the_root(self, tmp_path_factory, remote, layout, username, portable):
        root = tmp_path_factory.getbasetemp() / 'safety'
        planner_ = planner(root, layout, portable_filenames=portable)

        plan = planner_.plan(username, remote)
        target = planner_.target(plan, remote)

        assert is_inside(target, root)
        assert is_inside(target.parent, root)
        assert len(target.name.encode()) <= MAX_NAME_BYTES - NAME_RESERVE or len(target.name.encode()) <= 8
        for part in target.relative_to(root).parts:
            assert len(part.encode()) <= MAX_NAME_BYTES
            assert part not in ('.', '..')
        assert target.name not in ('', '.', '..')

    @settings(max_examples=300, deadline=None)
    @given(remote=remote_paths, filename=st.text(max_size=50), directory=st.text(max_size=30))
    def test_an_override_is_inside_or_refused(self, tmp_path_factory, remote, filename, directory):
        root = tmp_path_factory.getbasetemp() / 'safety'
        planner_ = planner(root)

        try:
            plan = planner_.plan('alice', remote, directory=directory or None, filename=filename or None)
        except UnsafeDownloadPathError:
            return

        target = planner_.target(plan, remote)
        if directory and to_path(directory).is_absolute():
            return  # the application chose to go there (``~`` too)

        assert is_inside(target, root)
        assert target.name not in ('', '.', '..')

    @settings(max_examples=300, deadline=None)
    @given(remote=remote_paths, directory=st.text(max_size=30), filename=st.one_of(st.none(), st.text(max_size=30)))
    def test_a_policy_result_is_inside_or_refused(self, tmp_path_factory, remote, directory, filename):
        root = tmp_path_factory.getbasetemp() / 'safety'
        planner_ = planner(root, policy=lambda request: Destination(directory, filename))

        try:
            plan = planner_.plan('alice', remote)
        except UnsafeDownloadPathError:
            return

        target = planner_.target(plan, remote)
        assert is_inside(target, root)


class TestRefusedWhenQueued:
    """The caller hears of an unsafe directory when it queues the download,
    not when the whole file is there
    """

    def test_a_nul_in_a_directory(self, root: Path):
        with pytest.raises(UnsafeDownloadPathError):
            planner(root).plan('alice', REMOTE, directory='a/b\0c')

    def test_a_nul_in_the_directory_of_a_policy(self, root: Path):
        with pytest.raises(UnsafeDownloadPathError):
            planner(root, policy=lambda request: Destination('a\0b')).plan('alice', REMOTE)

    def test_the_containment_is_checked_when_it_is_queued(self, root: Path, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr('aioslsk._core.transfers.downloads.destination.is_inside', lambda path, base: False)

        with pytest.raises(UnsafeDownloadPathError):
            planner(root).plan('alice', REMOTE, directory='fine')

    def test_an_absolute_directory_of_the_application_is_not_inside_anything(self, root: Path, tmp_path: Path):
        plan = planner(root).plan('alice', REMOTE, directory=tmp_path / 'elsewhere')

        assert plan.directory_override == str(tmp_path / 'elsewhere')

    def test_without_a_download_directory_it_is_left_for_later(self):
        unset = DestinationPlanner(ConfigView.fixed(DownloadConfig()))

        assert unset.plan('alice', REMOTE).layout_dir == ''

    @pytest.mark.skipif(sys.platform != 'win32', reason="a drive-relative path only exists on Windows")
    def test_a_directory_on_a_drive_is_refused_at_once(self, root: Path):
        with pytest.raises(UnsafeDownloadPathError):
            planner(root).plan('alice', REMOTE, directory='C:music')


class TestNulBeforeExpansion:
    def test_a_nul_after_a_tilde_is_refused(self, root: Path):
        with pytest.raises(UnsafeDownloadPathError):
            planner(root).plan('alice', REMOTE, directory='~\0')
        with pytest.raises(UnsafeDownloadPathError):
            planner(root, policy=lambda request: Destination('~\0')).plan('alice', REMOTE)


class TestFolderDownloads:
    """A file keeps the folders that it is in, from the one that was asked for"""

    FOLDER = 'Music\\Album\\CD1'
    FILE = FOLDER + '\\song.mp3'

    def test_the_layout_and_the_policy_are_not_used(self, root: Path):
        def policy(request):
            raise AssertionError('the policy was asked')

        plan = planner(root, '{username}/{path}', policy).plan_below([self.FOLDER], 1)[self.FOLDER]

        assert plan == PlannedDestination('Album/CD1')
        assert planner(root).target(plan, self.FILE) == root / 'Album' / 'CD1' / 'song.mp3'

    def test_below_a_relative_directory(self, root: Path):
        p = planner(root)
        plan = p.plan_below([self.FOLDER], 1, p.override('new/music'))[self.FOLDER]

        assert plan == PlannedDestination('', 'new/music/Album/CD1')
        assert p.target(plan, self.FILE) == root / 'new' / 'music' / 'Album' / 'CD1' / 'song.mp3'

    def test_below_the_download_directory_itself(self, root: Path):
        p = planner(root)
        plan = p.plan_below([self.FOLDER], 1, p.override('.'))[self.FOLDER]
        assert p.target(plan, self.FILE) == root / 'Album' / 'CD1' / 'song.mp3'

    def test_below_an_absolute_directory(self, root: Path, tmp_path: Path):
        p = planner(root)
        plan = p.plan_below([self.FOLDER], 1, p.override(tmp_path / 'else'))[self.FOLDER]
        assert p.target(plan, self.FILE) == tmp_path / 'else' / 'Album' / 'CD1' / 'song.mp3'

    @given(remote=remote_paths, depth=st.integers(0, 3), portable=st.booleans(), base=st.sampled_from([None, '', 'x']))
    def test_it_stays_inside(self, tmp_path_factory, remote, depth, portable, base):
        root = tmp_path_factory.getbasetemp() / 'root'
        for directory, inside in ((base, root), (str(root / 'abs'), root / 'abs')):
            p = planner(root, portable_filenames=portable)
            folder = remote.rpartition('\\')[0]
            target = p.target(p.plan_below([folder], depth, directory)[folder], remote)
            assert is_inside(target, inside) and target != inside

    @staticmethod
    def folders(root: Path, *names: str, portable: bool = True) -> list[str]:
        """The local folders of folders that are together in one"""
        directories = [f'Music\\Album\\{name}' for name in names]
        plans = planner(root, portable_filenames=portable).plan_below(directories, 1)
        assert list(plans) == directories
        return [plans[directory].layout_dir.removeprefix('Album/') for directory in directories]

    @pytest.mark.parametrize(
        ('names', 'expected'),
        [
            (['Disc:1', 'Disc?1', 'Disc*1'], ['Disc_1', 'Disc_1 (1)', 'Disc_1 (2)']),
            (['CD1', 'cd1'], ['CD1', 'cd1 (1)']),
            (['Caf\u00e9', 'Cafe\u0301'], ['Caf\u00e9', 'Cafe\u0301 (1)']),
            (['Live', 'Live.', 'Live '], ['Live', 'Live_', 'Live_ (1)']),
            # A name that is good stays as it is, wherever it comes
            (['Disc:1', 'Disc?1', 'Disc_1 (1)', 'Disc_1'], ['Disc_1 (2)', 'Disc_1 (3)', 'Disc_1 (1)', 'Disc_1']),
            (['AC:DC\\Live', 'AC?DC\\Live', 'AC:DC\\Demo'], ['AC_DC/Live', 'AC_DC (1)/Live', 'AC_DC/Demo']),
        ],
    )
    def test_two_folders_stay_two(self, root: Path, names: list[str], expected: list[str]):
        assert self.folders(root, *names) == expected

    def again(self, root: Path, first: list[str], second: list[str], base: str | None = None) -> list[str]:
        """The local folders of a second download, after the first"""
        p = planner(root)
        existing = list(p.plan_below([f'Music\\Album\\{name}' for name in first], 1, base).items())
        directories = [f'Music\\Album\\{name}' for name in second]
        plans = p.plan_below(directories, 1, base, existing)
        whole = [plans[directory].directory_override or plans[directory].layout_dir for directory in directories]
        return [place.replace('\\', '/').rpartition('Album/')[2] for place in whole]

    @pytest.mark.parametrize('base', [None, 'new', '/somewhere'])
    @pytest.mark.parametrize(
        ('first', 'second', 'expected'),
        [
            (['Disc:1'], ['Disc:1', 'Disc_1'], ['Disc_1', 'Disc_1 (1)']),
            (['Disc:1'], ['Disc_1'], ['Disc_1 (1)']),
            (['Disc?1', 'Disc:1'], ['Disc:1', 'Disc?1', 'Disc*1'], ['Disc_1 (1)', 'Disc_1', 'Disc_1 (2)']),
            (['CD1'], ['cd1', 'CD1'], ['cd1 (1)', 'CD1']),
            (['AC:DC\\Live'], ['AC_DC\\Live', 'AC:DC\\Demo'], ['AC_DC (1)/Live', 'AC_DC/Demo']),
            (['a', 'b'], ['b', 'a'], ['b', 'a']),
        ],
    )
    def test_a_folder_keeps_its_name(
        self, root: Path, first: list[str], second: list[str], expected: list[str], base: str | None
    ):
        if base == '/somewhere':
            base = str(root / 'somewhere')

        assert self.again(root, first, second, base) == expected

    def test_a_subfolder_that_is_asked_for_alone_is_somewhere_else(self, root: Path):
        p = planner(root)
        existing = list(p.plan_below(['Music\\Album\\CD:1'], 1).items())

        plan = p.plan_below(['Music\\Album\\CD_1'], 2, None, existing)['Music\\Album\\CD_1']

        assert plan == PlannedDestination('CD_1')

    def test_two_folders_with_one_name_that_are_asked_for_apart(self, root: Path):
        p = planner(root)
        existing = list(p.plan_below(['Rock\\Live'], 1).items())

        assert p.plan_below(['Jazz\\Live'], 1, None, existing)['Jazz\\Live'] == PlannedDestination('Live (1)')
        assert p.plan_below(['Jazz\\Live'], 1, 'jazz', existing)['Jazz\\Live'] == PlannedDestination('', 'jazz/Live')

    def test_a_place_that_somebody_chose_says_nothing(self, root: Path):
        existing = [('Music\\Album\\CD:1', PlannedDestination('Album/CD_1', 'mine'))]

        plan = planner(root).plan_below(['Music\\Album\\CD:1'], 1, None, existing)

        assert plan['Music\\Album\\CD:1'] == PlannedDestination('Album/CD_1')

    @given(
        names=st.lists(st.text('aA:?. _()1\u00e9', min_size=1, max_size=6), unique=True, min_size=1),
        data=st.data(),
    )
    def test_no_two_get_the_same_one_after_the_other(self, tmp_path_factory, names: list[str], data: st.DataObject):
        """However the folders are divided over the downloads"""
        p = planner(tmp_path_factory.getbasetemp())
        existing: list[tuple[str, PlannedDestination]] = []
        places: dict[str, str] = {}
        for _ in range(3):
            some = data.draw(st.lists(st.sampled_from(names), unique=True))
            plans = p.plan_below([f'Music\\{name}' for name in some], 1, None, existing)
            existing.extend(plans.items())
            for directory, plan in plans.items():
                assert places.setdefault(directory, plan.layout_dir) == plan.layout_dir

        assert len({place.casefold() for place in places.values()}) == len(places)

    def test_long_names_that_are_cut(self, root: Path):
        first, second = self.folders(root, 'x' * 300 + 'a', 'x' * 300 + 'b')

        assert first == 'x' * MAX_NAME_BYTES
        assert second == 'x' * (MAX_NAME_BYTES - 4) + ' (1)'

    @pytest.mark.skipif(sys.platform in ('win32', 'darwin'), reason="capitals make no difference on this disk")
    def test_capitals_make_a_difference_where_the_names_need_not_be_portable(self, root: Path):
        assert self.folders(root, 'CD1', 'cd1', 'a:b', 'a?b', portable=False) == ['CD1', 'cd1', 'a:b', 'a?b']

    def test_many_folders_with_the_same_name(self, root: Path):
        names = [f'{a}{b}{c}' for a in '<>:|?*' for b in '<>:|?*' for c in '<>:|?*']
        assert len(set(self.folders(root, *names))) == len(names)

    @given(names=st.lists(st.text('aA:?. _()1\u00e9', min_size=1, max_size=6), unique=True), portable=st.booleans())
    def test_no_two_get_the_same(self, tmp_path_factory, names: list[str], portable: bool):
        found = self.folders(tmp_path_factory.getbasetemp(), *names, portable=portable)

        assert len({name.casefold() if portable else name for name in found}) == len(names)
