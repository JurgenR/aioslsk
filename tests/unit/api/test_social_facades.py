"""The facades of users, rooms, interests and chat, and the watch handle"""

import asyncio
import gc
import logging

import pytest

from aioslsk._api.chat import Chat
from aioslsk._api.config_holder import ConfigHolder, derived_events
from aioslsk._api.interests import Interests
from aioslsk._api.rooms import Rooms
from aioslsk._api.run import RunAccess
from aioslsk._api.users import Users
from aioslsk._api.watch import Watch
from aioslsk._model.config import Config, Credentials, InterestsConfig, RoomsConfig, UsersConfig
from aioslsk._model.enums import BlockFlag, UserStatus
from aioslsk._model.errors import ClientStoppedError
from aioslsk._model.events import (
    ConfigChanged,
    Event,
    FriendAdded,
    FriendRemoved,
    UserBlocked,
    UserUnblocked,
)
from aioslsk._model.users import UserSnapshot
from tests.waiting import let_the_loop_run


def make_config(**kwargs) -> Config:
    return Config(Credentials('me', 'secret'), **kwargs)


def snapshot(name: str) -> UserSnapshot:
    return UserSnapshot(name, UserStatus.ONLINE, None, False, None, False, BlockFlag.NONE, False)


class Holder:
    def __init__(self, config: Config | None = None) -> None:
        self.events: list[Event] = []
        self.holder = ConfigHolder(config or make_config(), self.events.append, strict=True)


class TestWatch:
    async def test_it_reads_the_snapshot_and_releases_once(self):
        released: list[str] = []
        watch = Watch('alice', snapshot, released.append)

        assert watch.snapshot() == snapshot('alice')
        assert watch.active

        await watch.cancel()
        await watch.cancel()

        assert released == ['alice']
        assert not watch.active

    async def test_it_is_a_context_manager(self):
        released: list[str] = []

        async with Watch('alice', snapshot, released.append) as watch:
            assert watch.username == 'alice'
            assert released == []

        assert released == ['alice']

    async def test_a_watch_that_was_dropped_is_logged_and_not_released(self, caplog: pytest.LogCaptureFixture):
        released: list[str] = []
        watch = Watch('alice', snapshot, released.append)

        with caplog.at_level(logging.WARNING):
            del watch
            gc.collect()

        assert "discarded without cancel()" in caplog.text
        assert released == []

    async def test_a_watch_that_was_cancelled_is_not_logged(self, caplog: pytest.LogCaptureFixture):
        watch = Watch('alice', snapshot, lambda name: None)
        await watch.cancel()

        with caplog.at_level(logging.WARNING):
            del watch
            gc.collect()

        assert caplog.text == ''


class TestDerivedEvents:
    def test_friends_and_blocked_users_are_compared(self):
        old = make_config(users=UsersConfig(friends=frozenset({'a', 'b'}), blocked={'x': BlockFlag.ALL}))
        new = make_config(users=UsersConfig(friends=frozenset({'b', 'c'}), blocked={'y': BlockFlag.SHARES}))

        assert derived_events(old, new) == [FriendAdded('c'), FriendRemoved('a'), UserBlocked('y'), UserUnblocked('x')]

    def test_other_changes_have_none(self):
        assert derived_events(make_config(), make_config(rooms=RoomsConfig(auto_join=('a',)))) == []

    def test_a_change_of_flags_is_not_a_block(self):
        old = make_config(users=UsersConfig(blocked={'x': BlockFlag.ALL}))
        new = make_config(users=UsersConfig(blocked={'x': BlockFlag.SHARES}))

        assert derived_events(old, new) == []

    async def test_they_follow_config_changed(self):
        h = Holder()

        await h.holder.mutate_config(lambda c: make_config(users=UsersConfig(friends=frozenset({'a'}))))

        assert [type(event) for event in h.events] == [ConfigChanged, FriendAdded]


class FakeRegistry:
    def snapshot(self, username: str) -> UserSnapshot | None:
        return snapshot(username) if username == 'alice' else None

    def status(self, username: str) -> UserStatus | None:
        return None


class FakeService:
    def __init__(self) -> None:
        self.watches: list[str] = []
        self.unwatches: list[str] = []
        self.rewatches: list[str] = []
        self.arrived: asyncio.Event | None = None

    async def watch(self, username: str) -> None:
        self.watches.append(username)
        if self.arrived is not None:
            await self.arrived.wait()

    def rewatch(self, username: str) -> None:
        self.rewatches.append(username)

    def unwatch(self, username: str) -> None:
        self.unwatches.append(username)

    async def get_status(self, username: str):
        raise NotImplementedError

    async def get_stats(self, username: str):
        raise NotImplementedError

    async def get_info(self, username: str):
        raise NotImplementedError

    async def get_address(self, username: str):
        raise NotImplementedError

    async def browse(self, username: str, timeout: float):
        raise NotImplementedError

    async def get_directory(self, username: str, directory: str):
        raise NotImplementedError

    def give_privileges(self, username: str, days: int) -> None:
        self.given = (username, days)


class FakeInterests:
    async def get_user_interests(self, username: str):
        raise NotImplementedError


class FakeRun:
    """The components of one run, as the facade of the users sees them"""

    def __init__(self, service: FakeService) -> None:
        self.users = FakeRegistry()
        self.user_service = service
        self.interests = FakeInterests()


class TestRunAccess:
    def test_it_resolves_the_run_at_the_call(self):
        runs = ['first']
        access = RunAccess(lambda: runs[-1], lambda: True)

        assert access.current() == access.last() == 'first'
        runs.append('second')
        assert access.current() == access.last() == 'second'

    def test_the_last_run_can_be_read_while_stopped(self):
        access = RunAccess(lambda: 'ended', lambda: False)

        with pytest.raises(ClientStoppedError):
            access.current()
        assert access.last() == 'ended'


class TestUsers:
    def make(self, running: bool = True) -> tuple[Users, Holder, FakeService]:
        holder = Holder()
        service = FakeService()
        self.run = FakeRun(service)
        access = RunAccess(lambda: self.run, lambda: running)
        users = Users(access, holder.holder.mutate_config, lambda: holder.holder.current)
        return users, holder, service

    def test_a_followed_user_has_a_snapshot(self):
        users, _, _ = self.make()

        assert users.get('alice') == snapshot('alice')
        assert users.get('bob') is None

    async def test_a_watch_follows_and_releases(self):
        users, _, service = self.make()

        watch = await users.watch('alice')
        assert watch.snapshot() == users.get('alice')
        await watch.cancel()

        assert service.watches == ['alice']
        assert service.unwatches == ['alice']

    async def test_the_watches_are_followed_again_by_a_new_run(self):
        users, _, first = self.make()
        one = await users.watch('alice')
        await users.watch('alice')
        other = await users.watch('bob')
        await other.cancel()
        second = FakeService()
        self.run = FakeRun(second)

        users._replay_watches()
        await one.cancel()

        assert second.rewatches == ['alice', 'alice']
        assert second.unwatches == ['alice']
        users._replay_watches()
        assert second.rewatches == ['alice', 'alice', 'alice']

    async def test_a_watch_resolves_the_run_that_is_current(self):
        users, _, _ = self.make()
        watch = await users.watch('alice')
        second = FakeService()
        self.run = FakeRun(second)

        await watch.cancel()

        assert second.unwatches == ['alice']

    async def test_a_cancel_while_stopped_is_not_replayed(self):
        users, _, _ = self.make()
        watch = await users.watch('alice')
        await watch.cancel()
        second = FakeService()
        self.run = FakeRun(second)

        users._replay_watches()

        assert second.rewatches == []

    async def test_a_watch_that_finished_in_a_new_run_is_followed_there(self):
        users, _, first = self.make()
        first.arrived = asyncio.Event()
        waiting = asyncio.ensure_future(users.watch('alice'))
        await let_the_loop_run()
        second = FakeService()
        self.run = FakeRun(second)
        users._replay_watches()
        first.arrived.set()

        watch = await waiting
        users._replay_watches()
        await watch.cancel()

        assert second.rewatches == ['alice', 'alice']
        assert second.unwatches == ['alice']

    async def test_a_stopped_client_refuses(self):
        users, _, _ = self.make(running=False)

        with pytest.raises(ClientStoppedError):
            await users.watch('alice')
        with pytest.raises(ClientStoppedError):
            await users.get_status('alice')

    async def test_friends_are_settings(self):
        users, holder, _ = self.make()

        await users.add_friend('alice')
        await users.add_friend('bob')
        await users.remove_friend('alice')

        assert users.friends == {'bob'}
        assert holder.holder.current.users.friends == {'bob'}
        assert [type(e) for e in holder.events if not isinstance(e, ConfigChanged)] == [
            FriendAdded,
            FriendAdded,
            FriendRemoved,
        ]

    async def test_blocking_is_a_setting(self):
        users, holder, _ = self.make()

        await users.block('alice')
        await users.block('bob', BlockFlag.SHARES | BlockFlag.UPLOADS)
        assert dict(users.blocked) == {'alice': BlockFlag.ALL, 'bob': BlockFlag.SHARES | BlockFlag.UPLOADS}

        await users.block('alice', BlockFlag.MESSAGES)
        await users.unblock('bob')

        assert dict(users.blocked) == {'alice': BlockFlag.MESSAGES}
        assert [type(e) for e in holder.events if not isinstance(e, ConfigChanged)] == [
            UserBlocked,
            UserBlocked,
            UserUnblocked,
        ]

    async def test_a_name_that_is_not_valid_changes_nothing(self):
        users, holder, _ = self.make()

        with pytest.raises(ValueError):
            await users.add_friend('')

        assert holder.holder.current.users.friends == frozenset()

    async def test_privileges_are_given(self):
        users, _, service = self.make()

        await users.give_privileges('alice', 2)

        assert service.given == ('alice', 2)


class TestRooms:
    async def test_the_auto_join_list_is_a_setting(self):
        holder = Holder()
        rooms = Rooms(RunAccess(lambda: None, lambda: True), holder.holder.mutate_config, lambda: holder.holder.current)  # type: ignore[arg-type]

        await rooms.set_auto_join('a')
        await rooms.set_auto_join('b')
        await rooms.set_auto_join('a')
        assert rooms.auto_join == ('b', 'a')

        await rooms.set_auto_join('b', False)

        assert rooms.auto_join == ('a',)

    async def test_a_stopped_client_refuses_to_join(self):
        holder = Holder()
        rooms = Rooms(RunAccess(lambda: None, lambda: False), holder.holder.mutate_config, lambda: holder.holder.current)  # type: ignore[arg-type]

        with pytest.raises(ClientStoppedError):
            await rooms.join('a')


class TestInterests:
    def make(self) -> tuple[Interests, Holder]:
        holder = Holder()
        return Interests(RunAccess(lambda: None, lambda: True), holder.holder.mutate_config), holder  # type: ignore[arg-type]

    async def test_liking_and_hating_are_exclusive(self):
        interests, holder = self.make()

        await interests.add('jazz')
        await interests.add_hated('polka')
        assert holder.holder.current.interests == InterestsConfig(frozenset({'jazz'}), frozenset({'polka'}))

        await interests.add_hated('jazz')
        assert holder.holder.current.interests == InterestsConfig(frozenset(), frozenset({'jazz', 'polka'}))

        await interests.add('polka')
        assert holder.holder.current.interests == InterestsConfig(frozenset({'polka'}), frozenset({'jazz'}))

    async def test_items_are_removed(self):
        interests, holder = self.make()
        await interests.add('jazz')
        await interests.add_hated('polka')

        await interests.remove('jazz')
        await interests.remove_hated('polka')

        assert holder.holder.current.interests == InterestsConfig()


class TestChat:
    async def test_a_stopped_client_refuses(self):
        chat = Chat(RunAccess(lambda: None, lambda: False))  # type: ignore[arg-type]

        with pytest.raises(ClientStoppedError):
            await chat.send('alice', 'hi')
