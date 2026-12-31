from collections.abc import Collection
import logging
from .exceptions import AioSlskException
from .protocol.primitives import MessageDataclass
from .protocol import messages


MESSAGE_ALIASES: dict[str, tuple[type[MessageDataclass] | type[bytes], ...]] = {
    # Previous name of the message
    'ServerSearchRequest.Response': (
        messages.EmbeddedDistributedMessage.Response,
        messages.SerializedDistributedMessage,
    ),
    'SerializedDistributedMessage': (messages.SerializedDistributedMessage,),
}
"""Names that can be used in a :class:`.MessageFilter` but are not the name of a
protocol message
"""


def resolve(message_class: str) -> type[MessageDataclass]:
    message_root, req_resp = message_class.split('.')

    if root_message := getattr(messages, message_root, None):
        if req_resp_message := getattr(root_message, req_resp, None):
            return req_resp_message
        else:
            raise AioSlskException(f"could not resolve message with name : {req_resp} : {message_class}")
    else:
        raise AioSlskException(f"could not resolve message with name : {message_root} : {message_class}")


class MessageFilter(logging.Filter):
    """Logging filter for protocol messages"""

    def __init__(self, message_types: Collection[type[MessageDataclass] | type[bytes] | str]):
        super().__init__()
        converted: list[type[MessageDataclass] | type[bytes]] = []
        for message_type in message_types:
            if not isinstance(message_type, str):
                converted.append(message_type)
            elif message_type in MESSAGE_ALIASES:
                converted.extend(MESSAGE_ALIASES[message_type])
            else:
                converted.append(resolve(message_type))

        self.message_types: Collection[type[MessageDataclass] | type[bytes]] = converted

    def filter(self, record: logging.LogRecord) -> bool:
        if message_type := getattr(record, 'message_type', None):
            return message_type not in self.message_types

        return True


class DistributedSearchMessageFilter(MessageFilter):
    """Logging filter that filters out any distributed search request messages"""

    TYPES = (
        messages.EmbeddedDistributedMessage.Response,
        messages.SerializedDistributedMessage,
        messages.DistributedSearchRequest.Request,
        messages.DistributedServerSearchRequest.Request,
    )

    def __init__(self):  # pragma: no cover
        super().__init__(self.TYPES)


class ConnectionLoggerAdapter(logging.LoggerAdapter):
    def process(self, msg, kwargs):
        if 'extra' in kwargs:
            extra = kwargs['extra']
            infos = [f"{extra['hostname']}:{extra['port']}"]

            if 'connection_type' in extra:
                infos.append(extra['connection_type'])

            if 'username' in extra:
                infos.append(extra['username'] or 'N/A')

            return f"[{'|'.join(infos)}] {msg}", kwargs

        return super().process(msg, kwargs)
