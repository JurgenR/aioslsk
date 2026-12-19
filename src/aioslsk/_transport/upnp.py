"""Asking the router to forward the listening ports (UPnP)"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from functools import partial
from ipaddress import IPv4Address
import logging
from typing import Any, Protocol

from async_upnp_client.aiohttp import AiohttpRequester
from async_upnp_client.client_factory import UpnpFactory
from async_upnp_client.exceptions import UpnpActionResponseError
from async_upnp_client.profiles.igd import IgdDevice
from async_upnp_client.search import async_search
from async_upnp_client.ssdp import SSDP_IP_V4, SSDP_PORT

from .._util.tasks import TaskScope
from .._util.timers import BackgroundTask
from .constants import (
    UPNP_CHECK_INTERVAL,
    UPNP_LEASE_DURATION,
    UPNP_MAPPING_SERVICES,
    UPNP_MIN_CHECK_INTERVAL,
    UPNP_RENEW_MARGIN,
    UPNP_SEARCH_TIMEOUT,
)

__all__ = [
    'AsyncUpnpClient',
    'Mapping',
    'PortMapper',
    'UpnpClient',
    'UpnpGateway',
]

logger = logging.getLogger(__name__)

SPECIFIED_ARRAY_INDEX_INVALID: int = 713
"""The error code of a router that has no more mappings to list"""


@dataclass(frozen=True, slots=True)
class Mapping:
    """One port mapping of a router"""

    enabled: bool
    protocol: str
    internal_client: str
    internal_port: int
    external_port: int
    lease_duration: float
    """Seconds until the mapping expires, 0 if it does not"""


class UpnpGateway(Protocol):
    """A router that can forward ports"""

    @property
    def name(self) -> str: ...


class UpnpClient(Protocol):
    """What the port mapper needs from UPnP, so tests need no router"""

    async def search_gateways(self, source_ip: str, timeout: int) -> Sequence[UpnpGateway]: ...

    async def get_mappings(self, gateway: UpnpGateway) -> Sequence[Mapping]: ...

    async def add_mapping(self, gateway: UpnpGateway, internal_ip: str, port: int, lease_duration: int) -> None: ...


def _device(gateway: UpnpGateway) -> IgdDevice:
    if not isinstance(gateway, IgdDevice):
        raise TypeError(f"not a gateway of this client : {gateway!r}")
    return gateway


class AsyncUpnpClient:
    """UPnP with ``async_upnp_client``"""

    def __init__(self) -> None:
        self._factory: UpnpFactory | None = None

    async def search_gateways(self, source_ip: str, timeout: int = UPNP_SEARCH_TIMEOUT) -> list[IgdDevice]:
        devices: list[IgdDevice] = []
        logger.info("starting search for IGD devices")
        await async_search(
            partial(self._on_found, devices),
            source=(source_ip, 0),
            target=(SSDP_IP_V4, SSDP_PORT),
            timeout=timeout,
        )
        logger.info("found %d IGD devices", len(devices))
        return devices

    async def get_mappings(self, gateway: UpnpGateway) -> list[Mapping]:
        device = _device(gateway)
        entries = []
        index = 0
        while True:
            try:
                entry = await device.async_get_generic_port_mapping_entry(index)
            except UpnpActionResponseError as exc:
                if not (exc.status == 500 and exc.error_code == SPECIFIED_ARRAY_INDEX_INVALID):
                    logger.debug("failed to get entry %d on device %r", index, device.name, exc_info=exc)
                break
            except Exception as exc:
                logger.debug("failed to get entry %d on device %r", index, device.name, exc_info=exc)
                break

            if entry is None:
                break

            lease = entry.lease_duration
            entries.append(
                Mapping(
                    enabled=bool(entry.enabled),
                    protocol=str(entry.protocol),
                    internal_client=str(entry.internal_client),
                    internal_port=int(entry.internal_port),
                    external_port=int(entry.external_port),
                    lease_duration=lease.total_seconds() if lease is not None else 0,
                )
            )
            index += 1

        return entries

    async def add_mapping(self, gateway: UpnpGateway, internal_ip: str, port: int, lease_duration: int) -> None:
        device = _device(gateway)
        action = device._any_action(list(UPNP_MAPPING_SERVICES), 'AddPortMapping')
        if not action:
            raise ValueError(f"device {device.name} has no 'AddPortMapping' service")

        await action.async_call(
            NewRemoteHost='',
            NewExternalPort=port,
            NewProtocol='TCP',
            NewInternalPort=port,
            NewInternalClient=IPv4Address(internal_ip).exploded,
            NewEnabled=True,
            NewPortMappingDescription='AioSlsk',
            NewLeaseDuration=lease_duration,
        )

    async def _on_found(self, devices: list[IgdDevice], headers: Any) -> None:
        if headers['ST'] not in IgdDevice.DEVICE_TYPES:
            return

        logger.info("found Internet Gateway Device : %r", headers)
        if self._factory is None:
            self._factory = UpnpFactory(AiohttpRequester())

        device = await self._factory.async_create_device(headers['LOCATION'])
        devices.append(IgdDevice(device, None))


class PortMapper:
    """Keeps the listening ports mapped on the routers of the network

    The job runs once per ``check_interval``, or sooner when a mapping is about
    to expire. A mapping is renewed when it has less than ``UPNP_RENEW_MARGIN``
    seconds left, so the port is not closed between two checks. Only a mapping
    of the port to the same port on this machine counts: the port that is
    advertised to the server is the external one
    """

    def __init__(
        self,
        scope: TaskScope,
        client: UpnpClient,
        ports: Callable[[], Sequence[int]],
        local_ip: Callable[[], str],
        *,
        check_interval: float = UPNP_CHECK_INTERVAL,
        lease_duration: int = UPNP_LEASE_DURATION,
        search_timeout: int = UPNP_SEARCH_TIMEOUT,
    ) -> None:
        self._client: UpnpClient = client
        self._ports: Callable[[], Sequence[int]] = ports
        self._local_ip: Callable[[], str] = local_ip
        self._check_interval: float = check_interval
        self._lease_duration: int = lease_duration
        self._search_timeout: int = search_timeout
        self._task: BackgroundTask = BackgroundTask(scope, check_interval, self._job, name='upnp')

    def start(self) -> None:
        self._task.start()

    def stop(self) -> None:
        self._task.cancel()

    async def _job(self) -> float:
        try:
            return await self._map_ports()
        except Exception as exc:
            # A network without UPnP is normal, and not worth more than a line
            logger.warning("UPnP: failed to map the ports : %r", exc)
            return self._check_interval

    async def _map_ports(self) -> float:
        ports = [port for port in self._ports() if port]
        ip_address = self._local_ip()

        gateways = await self._client.search_gateways(ip_address, self._search_timeout)
        logger.info("found %d devices for UPnP port mapping", len(gateways))
        remaining: list[float] = []

        for gateway in gateways:
            mappings = await self._client.get_mappings(gateway)
            for port in ports:
                mapping = self._find(mappings, ip_address, port)
                if mapping is not None and not self._expires_soon(mapping):
                    if mapping.lease_duration:
                        remaining.append(mapping.lease_duration)
                    continue

                if await self._map(gateway, ip_address, port):
                    remaining.append(self._lease_duration)

        # Back before the first lease runs out, and not in a tight loop
        due = [left - UPNP_RENEW_MARGIN for left in remaining]
        next_check = max(min([*due, self._check_interval]), UPNP_MIN_CHECK_INTERVAL)
        logger.info("UPnP: rechecking port mapping in %d seconds", next_check)
        return next_check

    @staticmethod
    def _expires_soon(mapping: Mapping) -> bool:
        return 0 < mapping.lease_duration <= UPNP_RENEW_MARGIN

    @staticmethod
    def _find(mappings: Sequence[Mapping], internal_ip: str, port: int) -> Mapping | None:
        for mapping in mappings:
            if (
                mapping.enabled,
                mapping.protocol,
                mapping.internal_client,
                mapping.internal_port,
                mapping.external_port,
            ) == (True, 'TCP', internal_ip, port, port):
                return mapping
        return None

    async def _map(self, gateway: UpnpGateway, internal_ip: str, port: int) -> bool:
        try:
            logger.info("UPnP: mapping port %s:%d on device %s", internal_ip, port, gateway.name)
            await self._client.add_mapping(gateway, internal_ip, port, self._lease_duration)
            return True
        except Exception as exc:
            logger.warning("UPnP: failed to map port %s:%d on device %s", internal_ip, port, gateway.name, exc_info=exc)
        return False
