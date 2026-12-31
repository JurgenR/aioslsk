=====
Usage
=====

Starting the client
===================

.. warning::

   The server bans an address that connects and disconnects too quickly. Be careful with a
   program that starts the client again by itself: the client already connects again when the
   connection is lost. Use the mock server while you are developing, see :doc:`./EXAMPLES`


Everything that can be set is in a :class:`.Config`, only the account is required. Entering the
``async with`` block opens the listening ports, connects to the server and logs in. Leaving it
closes everything:

.. code-block:: python
   :name: start-with

   import asyncio
   from aioslsk import Client, Config, Credentials

   async def main():
       config = Config(Credentials('my_user', 'Secret123'), data_dir='/data/aioslsk')

       async with Client(config) as client:
           await client.chat.send('my_friend', 'Hi!')

   asyncio.run(main())


``data_dir`` is where the client keeps its database, with the transfers and the index of the shared
files. Without it nothing is kept after the client has stopped. Only one client at a time can use a
directory

A program that does not fit in one block uses :meth:`.Client.start` and :meth:`.Client.stop`:

.. code-block:: python
   :name: start-stop

   import asyncio
   from aioslsk import Client, Config, Credentials
   from aioslsk.errors import AuthenticationError, ListenError, NotConnectedError

   async def main():
       client = Client(Config(Credentials('my_user', 'Secret123')))

       try:
           await client.start()

       except AuthenticationError as exc:
           print("the server refused the login :", exc.reason)
           return

       except NotConnectedError:
           print("the server cannot be reached")
           return

       except ListenError:
           print("a listening port is in use")
           return

       try:
           print("logged in as", client.session.username)

       finally:
           await client.stop()

   asyncio.run(main())


When the start fails, everything that it did is undone before it raises. A client that was stopped
can be started again

The examples that follow use a ``client`` that is started, inside a coroutine. :doc:`./EXAMPLES` has
complete programs


The state of the client
-----------------------

:attr:`.Client.state` is a :class:`.ClientState`. When the connection to the server is lost the
client becomes ``RECONNECTING`` and tries again, with a delay that gets longer. After that the rooms
are joined again, followed users are followed again and downloads go on

It does not connect again when that would do harm: when the same account logged in elsewhere, when
the password is refused, and when the server closes the connection before it answers the login. The
client is then ``DISCONNECTED``, and so it is when reconnecting is turned off. The application
decides what happens next:

.. code-block:: python
   :name: disconnected

   from aioslsk import ClientState, StateReason
   from aioslsk.events import ClientStateChanged

   def on_state(event: ClientStateChanged) -> None:
       print(event.previous, "->", event.current)
       if event.current is ClientState.DISCONNECTED and event.reason is StateReason.KICKED:
           print("the account is in use somewhere else")

   client.events.on(ClientStateChanged, on_state)


:meth:`.Client.connect` and :meth:`.Client.login` lead out of ``DISCONNECTED``. They are not needed
after :meth:`.Client.start`

What needs the server raises :class:`.NotConnectedError` while there is no connection, and
everything raises :class:`.ClientStoppedError` when the client is not running


Changing the settings
=====================

A :class:`.Config` cannot be changed. Make a new one with :func:`dataclasses.replace` and give it to
the client, which applies it at once. Only the account, the listening ports and ``data_dir`` wait for
the next start:

.. code-block:: python
   :name: update-config

   from dataclasses import replace
   from aioslsk.config import LimitsConfig

   config = client.config
   network = replace(config.network, limits=LimitsConfig(upload_kbps=500, download_kbps=0))
   await client.update_config(replace(config, network=network))


Some methods change the settings for you, such as :meth:`.Users.add_friend`,
:meth:`.Shares.add_directory` and :meth:`.Rooms.set_auto_join`

**The client does not save the settings**, that is for the application to do. Every change is
published as :class:`.ConfigChanged`, whoever made it:

.. code-block:: python
   :name: save-config

   import json
   from pathlib import Path
   from aioslsk.events import ConfigChanged

   SETTINGS = Path('/data/settings.json')

   def save(event: ConfigChanged) -> None:
       # The password is in it as readable text
       SETTINGS.write_text(json.dumps(event.config.to_dict(), indent=4))

   client.events.on(ConfigChanged, save)
   await client.users.add_friend('my_friend')


Reading them again at the next start:

.. code-block:: python
   :name: load-config

   import json
   from pathlib import Path
   from aioslsk import Config

   config = Config.from_dict(json.loads(Path('/data/settings.json').read_text()))


All settings are described in :doc:`./SETTINGS`


Events
======

What happens is published as an event. The classes are in :mod:`aioslsk.events` and there are three
ways to get them:

.. code-block:: python
   :name: events

   from aioslsk import TransferState
   from aioslsk.events import PrivateMessageReceived, RoomEvent, TransferEvent, TransferStateChanged

   # Call a function or a coroutine function
   async def on_message(event: PrivateMessageReceived) -> None:
       print(event.username, "says", event.text)

   subscription = client.events.on(PrivateMessageReceived, on_message)

   # Only the ones that matter
   client.events.on(
       TransferStateChanged,
       lambda event: print("done :", event.snapshot.local_path),
       where=lambda event: event.snapshot.state is TransferState.COMPLETE,
   )

   # Wait for one
   event = await client.events.wait_for(PrivateMessageReceived, timeout=60)

   # Read several kinds in the order that they happened
   async with client.events.stream(TransferEvent, RoomEvent) as stream:
       async for event in stream:
           print(event)

   subscription.cancel()


* Listening to a base class, such as :class:`.TransferEvent`, gives all events of that kind.
  :class:`aioslsk.events.Event` is the base class of all of them
* A subscription stays until :meth:`~aioslsk.events.Subscription.cancel`, also when the client is
  stopped and started again. The function is kept alive
* The callbacks of one subscription run one after the other and never hold up the client. A function
  that is not a coroutine function runs on the event loop, so it has to be quick
* When a callback cannot keep up the oldest events are dropped, a stream raises
  :class:`.SubscriptionOverflowError`. The ``overflow`` argument changes that
* An event has the situation as it was when it happened. What a user, a room or a transfer is now is
  given by :meth:`.Users.get`, :meth:`.Rooms.get` and :meth:`.Transfer.snapshot`


Searching
=========

A search goes on until its time is over or until it is closed. Every user that has something answers
once:

.. code-block:: python
   :name: search-stream

   async with await client.search.start('artist track', timeout=30) as search:
       async for result in search:
           for file in result.files:
               print(result.username, file.remote_path, file.size, file.attributes.bitrate)


Or wait for it to end, or for a number of answers:

.. code-block:: python
   :name: search-collect

   async with await client.search.start('artist track', timeout=30) as search:
       results = await search.collect(max_results=1)

   print(len(results), "users have it")


All words have to be in the path of a file. ``-word`` leaves out what has the word in it and
``*word`` finds words that end like that

``result.files`` has the files that can be downloaded, ``result.locked`` the ones that the user has but
does not share with us. A user who only has locked files is a result too, and then ``result.files`` is
empty

``user='my_friend'`` only searches the files of one user and ``room='my room'`` the files of the
users in a room


The wishlist
------------

What is in the wishlist is searched again and again, as often as the server allows. It is a setting,
so it is searched again after a restart when the application saves the settings:

.. code-block:: python
   :name: wishlist

   from aioslsk import SearchKind
   from aioslsk.events import SearchResultReceived, SearchStarted

   await client.search.wishlist.add('rare artist')

   def on_started(event: SearchStarted) -> None:
       if event.search.kind is SearchKind.WISHLIST:
           print("searching for", event.search.query)

   client.events.on(SearchStarted, on_started)
   client.events.on(SearchResultReceived, lambda event: print(event.result.username))


The searches of others are answered by the client. :class:`.SearchRequestReceived` tells about the
ones that found something in the shared files


Downloading
===========

Downloads need a directory in the settings, there is no default:

.. code-block:: python
   :name: download

   import asyncio
   from aioslsk import Client, Config, Credentials
   from aioslsk.config import DownloadConfig, TransferConfig

   async def main():
       config = Config(
           Credentials('my_user', 'Secret123'),
           data_dir='/data/aioslsk',
           transfers=TransferConfig(DownloadConfig(directory='/data/downloads')),
       )
       async with Client(config) as client:
           transfer = await client.transfers.download('my_friend', 'Music\\Artist\\01 - Track.flac')
           snapshot = await transfer.wait()
           print(snapshot.state, snapshot.local_path)

   asyncio.run(main())


The path is the one of a search result or of the shares of the user. Asking for a file that is
downloaded already returns the transfer that is there. ``directory=`` and ``filename=`` put one file
somewhere else

:meth:`.Transfer.wait` returns when the download is ``COMPLETE``, ``FAILED`` or ``ABORTED``. With
``raise_on_failure=True`` a failure raises :class:`.TransferFailedError`


The states of a transfer
------------------------

.. list-table::
   :header-rows: 1
   :widths: 20 80

   * - State
     - Meaning
   * - ``QUEUED``
     - Not started yet, or waiting to continue. ``snapshot().queue`` tells why
   * - ``CONNECTING``
     - Its turn has come and the connection is made
   * - ``TRANSFERRING``
     - Bytes are moving
   * - ``PAUSED``
     - Stopped by the application, what was received is kept
   * - ``COMPLETE``
     - The file is in its place, ``snapshot().local_path``
   * - ``FAILED``
     - ``snapshot().failure`` tells why
   * - ``ABORTED``
     - Stopped by the application, what was received is deleted


Why a download is queued
------------------------

A ``QUEUED`` download is remotely queued when the file is in the upload queue of the other user. The
download starts when that user begins to send it. ``snapshot().queue.where`` tells whether this is the
case:

* ``REMOTE``: the download is remotely queued
* ``LOCAL``: the file still has to be requested from the other user

.. note::
   Users do not confirm that a file is in their upload queue, they only tell when they refuse it. The
   download is ``REMOTE`` as soon as the request is sent

When something holds up the request, ``snapshot().queue.waiting_for`` tells what it is. The library
requests the file by itself when that is over, and an interrupted download continues with what it
already received:

.. code-block:: python
   :name: queued

   from aioslsk import QueueLocation, QueueWait, Transfer, TransferDirection, TransferState

   def print_queued(download: Transfer) -> None:
       snapshot = download.snapshot()
       if snapshot.queue.where is QueueLocation.REMOTE:
           print("remotely queued :", snapshot.remote_path)

       elif snapshot.queue.waiting_for is QueueWait.PEER_ONLINE:
           print("user is offline :", snapshot.username)

       elif snapshot.queue.waiting_for is QueueWait.RETRY:
           print("trying again at :", snapshot.retry.next_attempt_at)

       elif snapshot.queue.waiting_for is QueueWait.TEMPORARILY_REFUSED:
           print("refused for now :", snapshot.queue.remote_reason)

   for download in client.transfers.list(direction=TransferDirection.DOWNLOAD):
       if download.state is TransferState.QUEUED:
           print_queued(download)


**PEER_ONLINE**
   The other user is offline. The file is requested as soon as the user comes online, however long that
   takes

**RETRY**
   Something went wrong: it was not possible to connect to the other user, the connection was lost
   during the download, or the other user reported that the upload failed. ``snapshot().retry`` has the
   number of failures and the time of the next try

   The library waits about 10 seconds before it tries again. That time doubles with every failure,
   up to 10 minutes, and starts over when the download makes progress.
   :class:`~aioslsk.config.RetryPolicy` has these times. It can also set a maximum number of failures,
   after which the download is ``FAILED``. There is none by default

   The file is requested sooner when:

   * The user goes offline and comes back
   * The client logs in again and the user is online
   * It was not possible to connect to the user, and then another download from this user shows that
     it is possible again
   * You pause the download and resume it

**TEMPORARILY_REFUSED**
   The other user is online but did not add the file to the upload queue. The user can accept it later.
   ``snapshot().queue.remote_reason`` has the reason that the user gave:

   ``Too many files``
      Users can limit how many files somebody can have in their upload queue, and you reached that
      limit. This happens when you download many files from one user

   ``Too many megabytes``
      The same, for the total size of your files in the upload queue

   ``Pending shutdown.``
      The client of the user is closing. It finishes the uploads that are busy and does not accept new
      files

   The file is requested again when your other downloads from this user are complete. If that takes
   long, it is requested after 10 minutes, unless a file is being downloaded from the user at that
   moment. When many files were refused they are not all requested at once, but at least 5 at a time.
   This does not count as a failure

Any other reason is final. ``File not shared.``, for example, means that the file is not there or that
you are not allowed to download it. The download is then ``FAILED``, and
``snapshot().failure.remote_reason`` has the reason. :meth:`.Transfer.resume` requests the file again


Managing transfers
------------------

.. code-block:: python
   :name: manage

   from aioslsk import TransferDirection, TransferState

   transfer = await client.transfers.download('my_friend', 'Music\\Artist\\01 - Track.flac')

   await transfer.pause()
   await transfer.resume()  # goes on with what was received

   for download in client.transfers.list(direction=TransferDirection.DOWNLOAD):
       snapshot = download.snapshot()
       print(snapshot.remote_path, snapshot.state, snapshot.bytes_transferred, snapshot.size)

   await transfer.abort()  # deletes what was received
   await transfer.restart()  # downloads the file from its start
   await transfer.wait()
   await transfer.remove()  # forgets the transfer, the file stays

   # Forgets everything that is finished, the files stay
   await client.transfers.clear([TransferState.COMPLETE, TransferState.ABORTED])


A :class:`.Transfer` is a handle: it stays valid when the client is stopped and started again.
``transfer.id`` is the same after a restart of the program, :meth:`.Transfers.get` finds the
transfer by it

An action that does not fit the state, such as pausing something that is complete, raises
:class:`.InvalidTransferOperation`


Progress
--------

:class:`.TransferAdded`, :class:`.TransferStateChanged` and :class:`.TransferRemoved` follow the life
of a transfer. While bytes move, :class:`.TransfersProgressed` has all transfers that got further in
the last second:

.. code-block:: python
   :name: progress

   from aioslsk.events import TransfersProgressed

   def on_progress(event: TransfersProgressed) -> None:
       for snapshot in event.updates:
           print(snapshot.remote_path, snapshot.bytes_transferred, "of", snapshot.size)

   client.events.on(TransfersProgressed, on_progress)


Reading a file while it is downloaded
-------------------------------------

.. code-block:: python
   :name: read-download

   import hashlib

   transfer = await client.transfers.download('my_friend', 'Music\\Artist\\01 - Track.flac')

   digest = hashlib.sha256()
   async for chunk in transfer.iter_bytes():
       digest.update(chunk)

   print(digest.hexdigest())


The bytes come as soon as they are received, also when the download is interrupted and goes on
later. ``iter_bytes(start, end)`` gives a part and :meth:`.Transfer.open_reader` a reader that can
``seek()``


Downloading a directory
-----------------------

.. code-block:: python
   :name: download-directory

   transfers = await client.transfers.download_directory('my_friend', 'Music\\Artist')
   for transfer in transfers:
       print((await transfer.wait()).local_path)


The files keep the folders that they are in, from ``Artist`` on


Where files go
--------------

:class:`~aioslsk.config.DownloadConfig` has the settings:

* Unfinished files are in ``.incomplete`` in the download directory, or in ``incomplete_directory``.
  A file moves to its place when it is complete
* ``layout`` makes directories, for example ``'{username}/{parent}'``
* ``on_exists`` and ``skip_existing`` say what happens when there is a file with the name
* Characters that Windows does not allow in a name are replaced on every system, unless
  ``portable_filenames`` is off

For anything else, give the client a function:

.. code-block:: python
   :name: destination-policy

   from aioslsk import Client
   from aioslsk.hooks import Destination, DestinationRequest, sanitize_path_component

   def by_first_letter(request: DestinationRequest) -> Destination:
       name = request.remote_path.rpartition('\\')[2]
       return Destination(sanitize_path_component(name[:1].upper()))

   client = Client(config, destination_policy=by_first_letter)


Sharing
=======

.. code-block:: python
   :name: share

   from aioslsk import ShareAccess

   directory = await client.shares.add_directory('/data/music')
   await client.shares.add_directory('/data/private', access=ShareAccess.USERS, users=['my_friend'])

   # Adding a directory starts a scan, this waits for one
   result = await client.shares.scan()
   print(result.duration, [share.added for share in result.shares])

   print(client.shares.stats())
   await client.shares.update_directory(directory.id, alias='My music')
   await client.shares.remove_directory('/data/private')


The shared directories are settings, see :class:`~aioslsk.config.SharesConfig`. They can also be
given in the configuration that the client starts with

* Others see a directory by its name, or by its ``alias``
* ``access`` is for everyone, for friends or for some users. A directory that a user has no access
  to is not shown to them, unless ``reveal_locked`` is on
* Hidden files and what :class:`~aioslsk.config.ExcludeRules` names are not shared.
  :meth:`.Shares.why_excluded` tells what keeps a file from being shared
* The directories are scanned when the client starts, and every ``rescan_interval``. The files are
  not watched. An application that knows what changed calls :meth:`.Shares.refresh`, which is much
  faster than a scan
* A directory that cannot be found at a scan, such as a disk that is not connected, becomes
  ``UNAVAILABLE``. What was known of it is kept for when it is back


Uploads
-------

A user who asks for a shared file gets it when it is their turn, there is nothing to start. Uploads
are in :meth:`.Transfers.list` with the downloads and have the same events. ``upload_slots``
and ``max_queued_files_per_user`` in :class:`~aioslsk.config.TransferConfig` limit them, and an
upload policy decides who can have a file and who goes first:

.. code-block:: python
   :name: upload-policy

   from aioslsk import Client, TransferSnapshot, UserSnapshot
   from aioslsk.hooks import Allow, Reject, RejectReason, UploadRequest

   class FriendsFirst:
       def allow(self, request: UploadRequest, user: UserSnapshot) -> Allow | Reject:
           if request.size > 2**30 and not user.friend:
               return Reject(RejectReason.TOO_MANY_MEGABYTES)

           return Allow()

       def rank(self, upload: TransferSnapshot, user: UserSnapshot) -> int:
           # The highest goes first, then whoever waits the longest
           return 1 if user.friend else 0

   client = Client(config, upload_policy=FriendsFirst())


Audio attributes
----------------

The length and the quality of audio files are read with mutagen_. Give the client an
``attribute_extractor`` to do it another way, or to do without:

.. code-block:: python
   :name: attribute-extractor

   from pathlib import Path
   from aioslsk import AudioAttributes, Client

   def nothing(path: Path) -> AudioAttributes | None:
       return None

   client = Client(config, attribute_extractor=nothing)


.. _mutagen: https://github.com/quodlibet/mutagen


The shares of others
====================

:meth:`.Users.browse` returns everything that a user shares:

.. code-block:: python
   :name: browse

   listing = await client.users.browse('my_friend')
   for directory in listing.directories:
       for file in directory.files:
           print(file.remote_path, file.size)


Some users share millions of files, which takes much memory and has to come in completely first.
:meth:`.Users.open_shares` keeps the list in a temporary file and can be used while it comes in:

.. code-block:: python
   :name: open-shares

   async with await client.users.open_shares('my_friend') as shares:
       status = await shares.wait()
       print(status, shares.file_count, "files")

       for directory in await shares.directories():
           print(directory.path, directory.files)

       for file in await shares.files('Music\\Artist'):
           print(file.remote_path, file.size)


A user that cannot be reached is not an error here: the status is ``FAILED`` and ``shares.error``
tells why. :class:`.RemoteSharesChanged` tells how far it is

:meth:`.Users.get_directory` asks for the files of one directory


Users
=====

Watch a user to know when they come online:

.. code-block:: python
   :name: watch

   from aioslsk.events import UserStatusChanged

   def on_status(event: UserStatusChanged) -> None:
       print(event.user, client.users.get(event.user))

   client.events.on(UserStatusChanged, on_status)

   async with await client.users.watch('my_friend') as watch:
       print(watch.snapshot())


:meth:`.Users.get` only knows users that are followed: the ones that are watched, friends, the
members of the rooms that we are in, users with an unfinished transfer, and ourselves. It returns
``None`` for others. They can be asked about, and the answer is not kept:

.. code-block:: python
   :name: user-info

   status = await client.users.get_status('my_friend')
   stats = await client.users.get_stats('my_friend')
   print(status.status, stats.shared_files)

   # From the user, who has to be online
   info = await client.users.get_info('my_friend')
   print(info.description, info.queue_size)


Friends and blocking
--------------------

.. code-block:: python
   :name: friends

   from aioslsk import BlockFlag

   await client.users.add_friend('my_friend')
   print(client.users.friends)

   await client.users.block('someone', BlockFlag.MESSAGES | BlockFlag.UPLOADS)
   print(client.users.blocked)
   await client.users.unblock('someone')


Both are settings. A friend is followed and gets what is shared with friends


Private messages
================

.. code-block:: python
   :name: chat

   from aioslsk.events import PrivateMessageReceived

   async def answer(event: PrivateMessageReceived) -> None:
       if not event.from_server:
           await client.chat.send(event.username, "I am not here")

   client.events.on(PrivateMessageReceived, answer)
   await client.chat.send('my_friend', 'Hi!')


The server keeps messages for a user that is offline


Rooms
=====

.. code-block:: python
   :name: rooms

   from aioslsk.events import RoomMessageReceived, RoomUserJoined

   client.events.on(RoomMessageReceived, lambda event: print(event.room, event.user, event.text))
   client.events.on(RoomUserJoined, lambda event: print(event.user, "joined", event.room))

   rooms = await client.rooms.list()
   print(rooms.public)

   room = await client.rooms.join('my room')
   print(room.members.keys(), room.tickers)

   await client.rooms.send_message('my room', 'Hello')
   await client.rooms.set_ticker('my room', 'What I say to everyone')
   await client.rooms.leave('my room')


Rooms that are joined at every start are settings:

.. code-block:: python
   :name: auto-join

   await client.rooms.set_auto_join('my room')
   print(client.rooms.auto_join)


After a reconnect the rooms that we were in are joined again

A private room is made with ``join('my room', private=True)``, which makes us its owner. See
:class:`.Rooms` for its members and operators


Interests
=========

.. code-block:: python
   :name: interests

   await client.interests.add('jazz')
   await client.interests.add_hated('silence')

   for recommendation in (await client.interests.recommendations()).recommendations:
       print(recommendation.item, recommendation.score)

   for user in await client.interests.similar_users('jazz'):
       print(user.username)

   print((await client.users.get_interests('my_friend')).liked)


Our own interests are settings


Our own account
===============

.. code-block:: python
   :name: session

   from aioslsk import UserStatus

   await client.session.set_status(UserStatus.AWAY)
   print(client.session.username, client.session.listening_ports)
   print("privileges left :", await client.session.check_privileges())

   # The settings have the new password after this, save them
   await client.session.change_password('Secret456')

   network = client.session.distributed
   print("searches come from", network.parent, "and go to", network.children)


Others see the description and the picture of :class:`~aioslsk.config.UserInfoConfig`


Protocol messages
=================

:attr:`.Client.raw` sends and receives the messages of the protocol, for what the rest of the client
does not have. The messages are described in :doc:`./MESSAGES`, they can change in a minor version:

.. code-block:: python
   :name: raw

   from aioslsk.protocol import messages as m

   await client.raw.send_server(m.SetStatus.Request(status=2))

   reply = await client.raw.request_server(
       m.GetUserStats.Request('my_friend'),
       expect=m.GetUserStats.Response,
       match=lambda reply: reply.username == 'my_friend',
   )
   print(reply.user_stats)

   async with client.raw.observe(m.PrivateChatMessage.Response) as messages:
       async for raw in messages:
           print(raw.message.username, raw.message.message)


Errors
======

The errors of the library are all an :class:`.AioSlskError`. A wrong argument is a
:class:`ValueError` or a :class:`TypeError` as usual. An answer that does not come is a
:class:`.RequestTimeoutError`:

.. code-block:: python
   :name: errors

   from aioslsk.errors import PeerError, RequestTimeoutError

   try:
       info = await client.users.get_info('nobody')

   except PeerError as exc:
       print("the user cannot be reached :", exc)

   except RequestTimeoutError:
       print("the user did not answer")


See :mod:`aioslsk.errors` for all of them


Logging
=======

The library uses the :mod:`logging` module and only makes loggers below ``aioslsk``. It does not
configure anything:

.. code-block:: python
   :name: logging

   import logging

   logging.basicConfig(level=logging.WARNING)
   logging.getLogger('aioslsk').setLevel(logging.INFO)


=========== ========================================================================================
Level       What it is used for
=========== ========================================================================================
``ERROR``   A bug, or something that was lost
``WARNING`` Something is not as it should be, and may need you: a full disk, a shared directory that
            cannot be read, a client that does not connect again by itself
``INFO``    What the client does: connecting, scans, transfers that start, complete or fail, the
            parent and children in the distributed network
``DEBUG``   How it gets there: connections, every try of a transfer, files that are not shared and
            what others are refused
=========== ========================================================================================

A line about a connection starts with its address, its type and the user at the other end:

.. code-block:: text

   [1.2.3.4:2234|P|alice] connecting
   [1.2.3.4:2234|P|alice] connected (outgoing)
   [1.2.3.4:2234|P|alice] disconnected : end of stream

The type is ``S`` for the server, ``P`` for messages of a user, ``F`` for a file and ``D`` for the
distributed network. The server has no user

A log has the names of users, files and directories, and addresses. Look at it before you give it to
others. Passwords are not in it

The names of the loggers below ``aioslsk`` and the text of the lines are not part of the public API,
use the events to react to something. The fields in the next section are, a line can have others that
are not. Messages of the protocol are not logged, :meth:`.Raw.observe` shows them


Fields
------

A line about a connection, a transfer or a user also has its data as fields of the
:class:`logging.LogRecord`. With those you can find all lines about one user or one transfer. This only
shows the lines about ``alice``:

.. code-block:: python
   :name: logging-filter

   import logging

   def about_alice(record: logging.LogRecord) -> bool:
       return getattr(record, 'username', None) == 'alice'

   handler = logging.StreamHandler()
   handler.addFilter(about_alice)
   logger = logging.getLogger('aioslsk')
   logger.addHandler(handler)
   logger.setLevel(logging.DEBUG)


Add the filter to the handler. A filter on the ``aioslsk`` logger does not see the lines of the loggers
below it

These are the fields:

=================== ================================================================================
Field               What it is
=================== ================================================================================
``username``        The other user
``host``            Address of the other end of a connection
``port``            Port of the other end of a connection
``connection_type`` ``S``, ``P``, ``F`` or ``D``, as at the start of a line
``transfer_id``     The id of the transfer, :attr:`.Transfer.id`
``direction``       ``download`` or ``upload``
``remote_path``     The path of the file, as the user who shares it names it
``state``           The state of the transfer when the line was written
``reason``          Why a connection ended, or why a transfer was tried again, failed or was refused
=================== ================================================================================

Which of them a line has depends on what it is about:

=============================== ====================================================================
Line about                      Fields
=============================== ====================================================================
A transfer                      ``transfer_id``, ``direction``, ``username``, ``remote_path`` and
                                ``state``
A connection with a user        ``host``, ``port``, ``connection_type`` and ``username``
The connection with the server  ``host``, ``port`` and ``connection_type``
A file that we refuse to a user The ones of the connection, ``remote_path`` and ``reason``
Something else about a user     ``username``
=============================== ====================================================================

Some lines have one more, such as ``remote_path`` when an upload could not be queued. Lines about the
client itself, such as those of a scan, have none

``reason`` is there when something ended, failed or was refused. What it can be depends on the line, a
later version can have more of them:

======================================= ============================================================
Line about                              ``reason``
======================================= ============================================================
A connection that ended                 ``requested``, ``eof``, ``read_error``, ``write_error``,
                                        ``timeout``, ``protocol_error``, ``overloaded``,
                                        ``connect_failed`` or ``unknown``
A transfer that is tried again or fails The value of a :class:`.TransferFailure`, such as
                                        ``connection_failed``
A download that is refused for now      ``temporarily_refused``
An upload that we refuse                The name of a :class:`.RejectReason` in lower case, such as
                                        ``too_many_files``
======================================= ============================================================

This writes every line as JSON:

.. code-block:: python
   :name: logging-fields

   import json
   import logging

   FIELDS = (
       'username', 'host', 'port', 'connection_type',
       'transfer_id', 'direction', 'remote_path', 'state', 'reason',
   )

   class JsonFormatter(logging.Formatter):
       def format(self, record: logging.LogRecord) -> str:
           line = {'level': record.levelname, 'message': record.getMessage()}
           line.update({name: getattr(record, name) for name in FIELDS if hasattr(record, name)})
           if record.exc_info:
               line['exception'] = self.formatException(record.exc_info)

           return json.dumps(line)

   handler = logging.StreamHandler()
   handler.setFormatter(JsonFormatter())
   logging.getLogger('aioslsk').addHandler(handler)


The fields have the names of users and files exactly as they are, also with a line break in it. The
text of a line does not, so be careful with a field in a format that is plain text
