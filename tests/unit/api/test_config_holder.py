"""The configuration: one change at a time, nothing lost, nothing half applied"""

import asyncio
import dataclasses

import pytest

from aioslsk._api.config_holder import ConfigHolder, restart_required
from aioslsk._model.config import (
    RESTART_SETTINGS,
    Config,
    Credentials,
    InterestsConfig,
    LimitsConfig,
    NetworkConfig,
    Reconnect,
    RoomsConfig,
    SearchConfig,
    SharesConfig,
    TransferConfig,
    UserInfoConfig,
    UsersConfig,
    WishlistEntry,
)
from aioslsk._model.events import ConfigChanged, Event
from tests.waiting import let_the_loop_run


def make_config(**network: object) -> Config:
    return Config(Credentials('alice', 'secret'), NetworkConfig(**network))  # type: ignore[arg-type]


class Recorder:
    def __init__(self) -> None:
        self.events: list[Event] = []

    def __call__(self, event: Event) -> None:
        self.events.append(event)


@pytest.fixture
def recorder() -> Recorder:
    return Recorder()


@pytest.fixture
def holder(recorder: Recorder) -> ConfigHolder:
    return ConfigHolder(make_config(), recorder, strict=True)


class FakeHook:
    def __init__(self, name: str, order: list[str], holder: ConfigHolder | None = None) -> None:
        self.name = name
        self.order = order
        self.holder = holder
        self.seen_current: list[Config] = []

    def config_changed(self, old: Config, new: Config) -> None:
        self.order.append(self.name)
        if self.holder is not None:
            self.seen_current.append(self.holder.view())


class TestUpdate:
    async def test_the_config_is_replaced_and_announced(self, holder: ConfigHolder, recorder: Recorder):
        old = holder.current
        new = make_config(upnp=False)

        await holder.update_config(new)

        assert holder.current is new
        assert recorder.events == [ConfigChanged(new, old, restart_required=False)]

    async def test_an_equal_config_changes_nothing(self, holder: ConfigHolder, recorder: Recorder):
        order: list[str] = []
        holder.set_hooks([FakeHook('a', order)])

        await holder.update_config(make_config())

        assert recorder.events == []
        assert order == []

    async def test_something_that_is_not_a_config_is_refused(self, holder: ConfigHolder, recorder: Recorder):
        before = holder.current

        with pytest.raises(TypeError, match='Config'):
            await holder.update_config({'network': {}})  # type: ignore[arg-type]

        assert holder.current is before
        assert recorder.events == []

    async def test_what_the_validator_refuses_is_not_applied(self, holder: ConfigHolder, recorder: Recorder):
        def refuse(config: Config) -> None:
            raise ValueError("no")

        order: list[str] = []
        holder.set_hooks([FakeHook('a', order)])
        holder.set_validator(refuse)
        before = holder.current

        with pytest.raises(ValueError, match='no'):
            await holder.update_config(make_config(upnp=False))

        assert holder.current is before
        assert (recorder.events, order) == ([], [])

    async def test_a_transform_that_raises_applies_nothing(self, holder: ConfigHolder, recorder: Recorder):
        before = holder.current

        def broken(_: Config) -> Config:
            raise ValueError("no")

        with pytest.raises(ValueError):
            await holder.mutate_config(broken)

        assert holder.current is before
        assert recorder.events == []
        # And the lock was released
        await holder.update_config(make_config(upnp=False))
        assert holder.current.network.upnp is False

    async def test_a_value_that_is_not_valid_cannot_be_built(self):
        with pytest.raises(ValueError, match='server_port'):
            make_config(server_port=70000)
        with pytest.raises(ValueError, match='initial_delay'):
            Reconnect(initial_delay=0)
        with pytest.raises(ValueError, match='max_delay'):
            Reconnect(initial_delay=10, max_delay=5)
        with pytest.raises(ValueError, match='both'):
            make_config(listening_port=5000, obfuscated_port=5000)


class TestHooks:
    async def test_hooks_run_in_the_order_they_were_given(self, holder: ConfigHolder):
        order: list[str] = []
        holder.set_hooks([FakeHook('a', order), FakeHook('b', order), FakeHook('c', order)])

        await holder.update_config(make_config(upnp=False))

        assert order == ['a', 'b', 'c']

    async def test_hooks_see_the_new_config_through_the_view(self, holder: ConfigHolder):
        hook = FakeHook('a', [], holder)
        holder.set_hooks([hook])
        new = make_config(upnp=False)

        await holder.update_config(new)

        assert hook.seen_current == [new]

    async def test_the_event_is_published_after_the_hooks(self, holder: ConfigHolder, recorder: Recorder):
        seen: list[int] = []

        class Hook:
            def config_changed(self, old: Config, new: Config) -> None:
                seen.append(len(recorder.events))

        holder.set_hooks([Hook()])
        await holder.update_config(make_config(upnp=False))

        assert seen == [0]
        assert len(recorder.events) == 1

    async def test_a_failing_hook_does_not_keep_the_others_from_running(
        self, holder: ConfigHolder, recorder: Recorder, caplog: pytest.LogCaptureFixture
    ):
        order: list[str] = []

        class Failing:
            def config_changed(self, old: Config, new: Config) -> None:
                raise RuntimeError("hook")

        holder.set_hooks([Failing(), FakeHook('after', order)])
        with pytest.raises(RuntimeError, match='hook'):  # strict
            await holder.update_config(make_config(upnp=False))

        assert order == ['after']
        assert len(recorder.events) == 1
        assert holder.current.network.upnp is False

    async def test_a_failing_hook_is_only_logged_when_not_strict(self, recorder: Recorder):
        holder = ConfigHolder(make_config(), recorder, strict=False)

        class Failing:
            def config_changed(self, old: Config, new: Config) -> None:
                raise RuntimeError("hook")

        holder.set_hooks([Failing()])
        await holder.update_config(make_config(upnp=False))

        assert len(recorder.events) == 1


class TestConcurrentChanges:
    """The regression behind ``mutate_config``: two helpers that read the
    config, wait, and write it back lose one of the two changes
    """

    async def test_two_helpers_do_not_lose_each_others_change(self, holder: ConfigHolder, recorder: Recorder):
        def with_upload(kbps: int):
            def transform(config: Config) -> Config:
                limits = dataclasses.replace(config.network.limits, upload_kbps=kbps)
                return dataclasses.replace(config, network=dataclasses.replace(config.network, limits=limits))

            return transform

        def with_download(kbps: int):
            def transform(config: Config) -> Config:
                limits = dataclasses.replace(config.network.limits, download_kbps=kbps)
                return dataclasses.replace(config, network=dataclasses.replace(config.network, limits=limits))

            return transform

        await asyncio.gather(holder.mutate_config(with_upload(100)), holder.mutate_config(with_download(200)))

        assert holder.current.network.limits == LimitsConfig(upload_kbps=100, download_kbps=200)
        assert len(recorder.events) == 2
        # The second event carries what the first one made
        first, second = recorder.events
        assert isinstance(first, ConfigChanged) and isinstance(second, ConfigChanged)
        assert second.previous == first.config

    async def test_many_changes_at_once_all_apply(self, holder: ConfigHolder):
        names = [f'user{n}' for n in range(50)]

        def add(name: str):
            return lambda config: dataclasses.replace(
                config, credentials=Credentials(config.credentials.username + name, 'x')
            )

        await asyncio.gather(*[holder.mutate_config(add(name)) for name in names])

        assert holder.current.credentials.username == 'alice' + ''.join(names)

    async def test_a_waiting_change_is_applied_to_what_the_first_one_made(self, holder: ConfigHolder):
        started = asyncio.Event()
        release = asyncio.Event()
        applied: list[Config] = []

        async def slow() -> None:
            async with holder._lock:
                started.set()
                await release.wait()

        blocker = asyncio.ensure_future(slow())
        await started.wait()

        def transform(config: Config) -> Config:
            applied.append(config)
            return dataclasses.replace(config, network=dataclasses.replace(config.network, upnp=False))

        waiting = asyncio.ensure_future(holder.mutate_config(transform))
        await let_the_loop_run()
        assert applied == []

        release.set()
        await asyncio.gather(blocker, waiting)
        assert len(applied) == 1

    async def test_a_cancelled_change_applies_nothing(self, holder: ConfigHolder, recorder: Recorder):
        started = asyncio.Event()
        release = asyncio.Event()

        async def slow() -> None:
            async with holder._lock:
                started.set()
                await release.wait()

        blocker = asyncio.ensure_future(slow())
        await started.wait()
        waiting = asyncio.ensure_future(holder.update_config(make_config(upnp=False)))
        await let_the_loop_run()

        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
        release.set()
        await blocker

        assert recorder.events == []
        assert holder.current.network.upnp is True


class TestRestartRequired:
    def test_credentials_and_listening_ports_need_a_restart(self):
        base = make_config()

        assert restart_required(base, dataclasses.replace(base, credentials=Credentials('bob', 'x')))
        assert restart_required(base, make_config(listening_port=1234))
        assert restart_required(base, make_config(obfuscated_port=1234))

    def test_the_public_names_are_the_settings_that_need_it(self):
        changed = Config(
            Credentials('bob', 'x'),
            NetworkConfig(
                server_host='elsewhere', listening_port=1, obfuscated_port=2, upnp=False, reconnect=Reconnect(False)
            ),
            data_dir='elsewhere',
            transfers=TransferConfig(upload_slots=9),
            info=UserInfoConfig('hello'),
            users=UsersConfig(friends={'ann'}),
            rooms=RoomsConfig(auto_join={'room'}),
            interests=InterestsConfig(liked={'jazz'}),
            shares=SharesConfig(scan_on_start=False),
            search=SearchConfig(wishlist=(WishlistEntry('song'),)),
        )
        base = Config(Credentials('alice', 'x'), shares=SharesConfig(scan_on_start=True))
        needed = set()
        for field in dataclasses.fields(Config):
            value = getattr(changed, field.name)
            if field.name != 'network':
                if restart_required(base, dataclasses.replace(base, **{field.name: value})):
                    needed.add(field.name)

                continue

            for inner in dataclasses.fields(NetworkConfig):
                network = dataclasses.replace(base.network, **{inner.name: getattr(value, inner.name)})
                if restart_required(base, dataclasses.replace(base, network=network)):
                    needed.add(f'network.{inner.name}')

        assert needed == set(RESTART_SETTINGS)

    def test_the_rest_applies_at_once(self):
        base = make_config()

        assert not restart_required(base, make_config(upnp=False))
        assert not restart_required(base, make_config(server_host='elsewhere'))
        assert not restart_required(base, make_config(limits=LimitsConfig(upload_kbps=5)))
        assert not restart_required(base, make_config(reconnect=Reconnect(enabled=False)))

    async def test_nothing_waits_for_a_restart_before_the_client_started(
        self, holder: ConfigHolder, recorder: Recorder
    ):
        await holder.update_config(make_config(listening_port=1234))

        event = recorder.events[0]
        assert isinstance(event, ConfigChanged)
        assert event.restart_required is False
        assert holder.effective().network.listening_port == 1234

    async def test_a_started_client_keeps_what_it_started_with(self, holder: ConfigHolder, recorder: Recorder):
        started_with = holder.current
        holder.capture()

        await holder.update_config(
            dataclasses.replace(make_config(listening_port=1234, upnp=False), credentials=Credentials('bob', 'new'))
        )

        event = recorder.events[0]
        assert isinstance(event, ConfigChanged)
        assert event.restart_required is True
        # The settings hold the new values, the library keeps using the old ones ...
        assert holder.view().credentials.username == 'bob'
        assert holder.effective().credentials == started_with.credentials
        assert holder.effective().network.listening_port == started_with.network.listening_port
        # ... except for what takes effect at once
        assert holder.effective().network.upnp is False

    async def test_the_effective_configuration_is_made_once_until_something_changes(self, holder: ConfigHolder):
        holder.capture()

        first = holder.effective()
        assert holder.effective() is first

        await holder.update_config(make_config(upnp=False))
        second = holder.effective()
        assert second is not first and second.network.upnp is False
        assert holder.effective() is second

        holder.release()
        holder.capture()
        assert holder.effective() is not second

    async def test_the_next_start_takes_the_new_values(self, holder: ConfigHolder):
        holder.capture()
        await holder.update_config(make_config(listening_port=1234))
        holder.release()
        holder.capture()

        assert holder.effective().network.listening_port == 1234


class TestPasswordChanged:
    """The server confirmed a new password"""

    async def test_it_is_used_at_once_and_announced(self, holder: ConfigHolder, recorder: Recorder):
        holder.capture()
        old = holder.current

        holder.password_changed('new')

        assert holder.current.credentials == Credentials('alice', 'new')
        assert holder.effective().credentials == Credentials('alice', 'new')
        assert recorder.events == [ConfigChanged(holder.current, old, restart_required=False)]

    async def test_another_account_that_waits_for_a_restart_is_left_alone(
        self, holder: ConfigHolder, recorder: Recorder
    ):
        holder.capture()
        await holder.update_config(dataclasses.replace(holder.current, credentials=Credentials('bob', 'his')))
        recorder.events.clear()

        holder.password_changed('new')

        assert holder.current.credentials == Credentials('bob', 'his')
        assert holder.effective().credentials == Credentials('alice', 'new')
        assert recorder.events == []

    async def test_a_password_that_the_config_has_already(self, holder: ConfigHolder, recorder: Recorder):
        holder.capture()
        await holder.update_config(dataclasses.replace(holder.current, credentials=Credentials('alice', 'new')))
        recorder.events.clear()

        holder.password_changed('new')

        assert holder.effective().credentials == Credentials('alice', 'new')
        assert recorder.events == []

    async def test_a_stopped_client_has_no_account_that_is_logged_in(self, holder: ConfigHolder, recorder: Recorder):
        holder.password_changed('new')

        assert holder.current.credentials == Credentials('alice', 'secret')
        assert recorder.events == []

    async def test_other_changes_that_wait_for_a_restart_still_wait(self, holder: ConfigHolder):
        holder.capture()
        await holder.update_config(make_config(listening_port=1234))

        holder.password_changed('new')

        assert holder.current.network.listening_port == 1234
        assert holder.effective().network.listening_port == NetworkConfig().listening_port
