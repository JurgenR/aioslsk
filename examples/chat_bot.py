"""Answer commands in private messages, and in a room

    python examples/chat_bot.py --room "my room"

The account is read from the environment variables ``SOULSEEK_USERNAME`` and
``SOULSEEK_PASSWORD``. The bot runs until it is stopped with Ctrl+C
"""

import argparse
import asyncio
from contextlib import suppress
import os
import random

from aioslsk import Client, Config, Credentials
from aioslsk.errors import AioSlskError
from aioslsk.events import ClientStateChanged, PrivateMessageReceived, RoomMessageReceived


async def answer(client: Client, username: str, text: str) -> str | None:
    """What to say to a message, ``None`` when it is not a command"""
    match text.split():
        case ['!help']:
            return "I know !dice and !stats"

        case ['!dice']:
            return f"{username} rolled {random.randint(1, 6)}"

        case ['!stats']:
            stats = await client.users.get_stats(username)
            return f"{username} shares {stats.shared_files} files"

        case _:
            return None


async def respond(client: Client, event: PrivateMessageReceived | RoomMessageReceived) -> None:
    if isinstance(event, PrivateMessageReceived):
        reply = await answer(client, event.username, event.text)
        if reply is not None:
            await client.chat.send(event.username, reply)

    # What we say in a room comes back to us as well
    elif event.user != client.session.username:
        reply = await answer(client, event.user, event.text)
        if reply is not None:
            await client.rooms.send_message(event.room, reply)


async def main(room: str | None) -> None:
    config = Config(Credentials(os.environ['SOULSEEK_USERNAME'], os.environ['SOULSEEK_PASSWORD']))
    client = Client(config)

    # A lost connection is made again, unless the account is used somewhere else
    client.events.on(ClientStateChanged, lambda event: print("the client is", event.current.value))

    # Listening before the start, to not miss what is said while we were offline
    async with client.events.stream(PrivateMessageReceived, RoomMessageReceived) as events, client:
        if room is not None:
            await client.rooms.join(room)

        async for event in events:
            try:
                await respond(client, event)

            except AioSlskError as exc:
                print("could not answer :", exc)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description="Answer commands in private messages, and in a room")
    parser.add_argument('--room', help="a room to join")
    args = parser.parse_args()
    with suppress(KeyboardInterrupt):
        asyncio.run(main(args.room))
