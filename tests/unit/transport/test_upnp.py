from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field

import pytest

from aioslsk._transport.constants import UPNP_MIN_CHECK_INTERVAL, UPNP_RENEW_MARGIN
from aioslsk._transport.upnp import Mapping, PortMapper, UpnpGateway
from aioslsk._util.clock import ManualClock
from aioslsk._util.tasks import TaskScope

CHECK_INTERVAL = 600
LEASE = 3600
LOCAL_IP = '192.168.1.10'


@dataclass
class Gateway:
    name: str = 'router'


@dataclass
class FakeUpnp:
    gateways: list[Gateway] = field(default_factory=lambda: [Gateway()])
    mappings: list[Mapping] = field(default_factory=list)
    searches: list[tuple[str, int]] = field(default_factory=list)
    added: list[tuple[str, str, int, int]] = field(default_factory=list)
    fail_search: bool = False
    fail_add: bool = False

    async def search_gateways(self, source_ip: str, timeout: int) -> Sequence[UpnpGateway]:
        self.searches.append((source_ip, timeout))
        if self.fail_search:
            raise OSError("no network")
        return self.gateways

    async def get_mappings(self, gateway: UpnpGateway) -> Sequence[Mapping]:
        return self.mappings

    async def add_mapping(self, gateway: UpnpGateway, internal_ip: str, port: int, lease_duration: int) -> None:
        if self.fail_add:
            raise ValueError("refused")
        self.added.append((gateway.name, internal_ip, port, lease_duration))


def mapping(
    port: int,
    *,
    external: int | None = None,
    lease: float = 0,
    enabled: bool = True,
    protocol: str = 'TCP',
    ip: str = LOCAL_IP,
) -> Mapping:
    return Mapping(enabled, protocol, ip, port, port if external is None else external, lease)


@pytest.fixture
def upnp() -> FakeUpnp:
    return FakeUpnp()


def make_mapper(
    upnp: FakeUpnp, scope: TaskScope, ports: Sequence[int] = (60000, 60001), lease: int = LEASE
) -> PortMapper:
    return PortMapper(
        scope,
        upnp,
        lambda: ports,
        lambda: LOCAL_IP,
        check_interval=CHECK_INTERVAL,
        lease_duration=lease,
        search_timeout=3,
    )


class TestPortMapper:
    async def test_ports_that_are_not_mapped_get_mapped(self, upnp: FakeUpnp, scope: TaskScope, clock: ManualClock):
        mapper = make_mapper(upnp, scope)

        mapper.start()
        await clock.settle()

        assert upnp.searches == [(LOCAL_IP, 3)]
        assert upnp.added == [('router', LOCAL_IP, 60000, LEASE), ('router', LOCAL_IP, 60001, LEASE)]

    async def test_ports_that_are_mapped_are_left_alone(self, upnp: FakeUpnp, scope: TaskScope, clock: ManualClock):
        upnp.mappings = [mapping(60000), mapping(60001)]
        mapper = make_mapper(upnp, scope)

        mapper.start()
        await clock.settle()

        assert upnp.added == []

    @pytest.mark.parametrize(
        'existing',
        [
            mapping(60000, enabled=False),
            mapping(60000, protocol='UDP'),
            mapping(60000, ip='192.168.1.99'),
            mapping(60000, external=50000),  # another port is open on the router, not the one we advertise
            mapping(2234, external=60000),  # ours is the external port that is advertised
        ],
    )
    async def test_a_mapping_that_does_not_fit_is_not_ours(
        self, upnp: FakeUpnp, scope: TaskScope, clock: ManualClock, existing: Mapping
    ):
        upnp.mappings = [existing]
        mapper = make_mapper(upnp, scope, ports=(60000,))

        mapper.start()
        await clock.settle()

        assert [added[2] for added in upnp.added] == [60000]

    async def test_a_port_that_is_not_open_is_not_mapped(self, upnp: FakeUpnp, scope: TaskScope, clock: ManualClock):
        mapper = make_mapper(upnp, scope, ports=(60000, 0))

        mapper.start()
        await clock.settle()

        assert [added[2] for added in upnp.added] == [60000]

    async def test_it_checks_again_after_the_interval(self, upnp: FakeUpnp, scope: TaskScope, clock: ManualClock):
        mapper = make_mapper(upnp, scope)
        mapper.start()
        await clock.settle()

        await clock.advance(CHECK_INTERVAL - 1)
        assert len(upnp.searches) == 1

        await clock.advance(1)
        assert len(upnp.searches) == 2

    async def test_it_checks_before_a_lease_runs_out(self, upnp: FakeUpnp, scope: TaskScope, clock: ManualClock):
        upnp.mappings = [mapping(60000, lease=200), mapping(60001, lease=500)]
        mapper = make_mapper(upnp, scope)
        mapper.start()
        await clock.settle()

        await clock.advance(200 - UPNP_RENEW_MARGIN - 1)
        assert len(upnp.searches) == 1

        await clock.advance(1)
        assert len(upnp.searches) == 2

    async def test_a_mapping_that_is_about_to_expire_is_renewed(
        self, upnp: FakeUpnp, scope: TaskScope, clock: ManualClock
    ):
        upnp.mappings = [mapping(60000, lease=UPNP_RENEW_MARGIN), mapping(60001, lease=UPNP_RENEW_MARGIN + 1)]
        mapper = make_mapper(upnp, scope)

        mapper.start()
        await clock.settle()

        assert [added[2] for added in upnp.added] == [60000]

    async def test_the_next_check_is_not_in_a_tight_loop(self, upnp: FakeUpnp, scope: TaskScope, clock: ManualClock):
        upnp.mappings = [mapping(60000, lease=UPNP_RENEW_MARGIN + 5), mapping(60001)]
        mapper = make_mapper(upnp, scope)
        mapper.start()
        await clock.settle()

        await clock.advance(UPNP_MIN_CHECK_INTERVAL - 1)
        assert len(upnp.searches) == 1

        await clock.advance(1)
        assert len(upnp.searches) == 2

    async def test_a_mapping_that_was_just_made_is_renewed_in_time_too(
        self, upnp: FakeUpnp, scope: TaskScope, clock: ManualClock
    ):
        mapper = make_mapper(upnp, scope, ports=(60000,), lease=300)
        mapper.start()
        await clock.settle()

        await clock.advance(300 - UPNP_RENEW_MARGIN - 1)
        assert len(upnp.searches) == 1

        await clock.advance(1)
        assert len(upnp.searches) == 2

    async def test_a_failing_search_does_not_end_the_job(self, upnp: FakeUpnp, scope: TaskScope, clock: ManualClock):
        upnp.fail_search = True
        mapper = make_mapper(upnp, scope)
        mapper.start()
        await clock.settle()

        upnp.fail_search = False
        await clock.advance(CHECK_INTERVAL)

        assert len(upnp.searches) == 2
        assert len(upnp.added) == 2

    async def test_a_refused_mapping_does_not_stop_the_others(
        self, upnp: FakeUpnp, scope: TaskScope, clock: ManualClock
    ):
        upnp.fail_add = True
        mapper = make_mapper(upnp, scope)

        mapper.start()
        await clock.settle()

        assert len(upnp.searches) == 1
        assert mapper._task.is_running()

    async def test_stop(self, upnp: FakeUpnp, scope: TaskScope, clock: ManualClock):
        mapper = make_mapper(upnp, scope)
        mapper.start()
        await clock.settle()

        mapper.stop()
        await clock.settle()
        await clock.advance(CHECK_INTERVAL * 2)

        assert len(upnp.searches) == 1
