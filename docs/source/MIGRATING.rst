========================
Migrating from version 1
========================

Version 2 is a new implementation with another API, code for version 1 does not run on it. This
page has what changed, what to do and what replaces every name. To stay with version 1, depend on
``aioslsk<2``

.. contents::
   :local:
   :depth: 2


What changed and why
====================

* ``SoulSeekClient`` and ``Settings`` are :class:`.Client` and :class:`.Config`. The settings cannot
  be changed in place, a change is a new :class:`.Config`. That way every change is checked, applied
  at once and published
* There are no commands. Everything is a method that returns its answer, such as
  ``client.users.get_status('my_friend')``. An answer that does not come raises an error
* :meth:`.Client.start` also logs in
* The settings are the only source for friends, blocked users, interests, the wishlist, shared
  directories and rooms to join. The methods that change those change the settings
* Transfers and the index of the shared files are in one SQLite database, in ``data_dir``. There are
  no caches to choose. A download that is complete is stored as complete before you are told, and
  after a crash a download goes on with the bytes that reached the disk. A change of the last
  moment before a crash, such as a pause, can be lost
* A transfer is a handle with methods: ``await transfer.pause()``. What it is now is a value that
  does not change, ``transfer.snapshot()``. There are 7 states in place of 11
* Unfinished downloads are in a directory of their own, and a file can be read while it is downloaded
* Events are values that do not change either, with a base class for every kind. A callback that is
  slow or raises does not hold up the client
* Everything is imported from ``aioslsk`` and a few modules below it. A module with a name that
  starts with an underscore is private
* What a user sends is not stored any more: descriptions, pictures and interests are returned


Before and after
================

A program that searches, downloads and prints private messages, for version 1:

.. code-block:: python
   :name: version-1

   import asyncio
   from aioslsk.client import SoulSeekClient
   from aioslsk.commands import PrivateMessageCommand
   from aioslsk.events import PrivateMessageEvent
   from aioslsk.settings import CredentialsSettings, Settings, SharesSettings

   async def on_message(event: PrivateMessageEvent):
       print(event.message.user.name, event.message.message)

   async def main():
       settings = Settings(
           credentials=CredentialsSettings(username='my_user', password='Secret123'),
           shares=SharesSettings(download='/data/downloads'),
       )
       client = SoulSeekClient(settings)
       client.events.register(PrivateMessageEvent, on_message)
       await client.start()
       await client.login()

       request = await client.searches.search('artist track')
       await asyncio.sleep(10)
       for result in request.results:
           for item in result.shared_items:
               transfer = await client.transfers.download(result.username, item.filename)
               while not transfer.is_finalized():
                   await asyncio.sleep(1)

       await client.execute(PrivateMessageCommand('my_friend', 'Done'))
       await client.stop()

   asyncio.run(main())


The same for version 2:

.. code-block:: python
   :name: version-2

   import asyncio
   from aioslsk import Client, Config, Credentials
   from aioslsk.config import DownloadConfig, TransferConfig
   from aioslsk.events import PrivateMessageReceived

   async def on_message(event: PrivateMessageReceived) -> None:
       print(event.username, event.text)

   async def main() -> None:
       config = Config(
           Credentials('my_user', 'Secret123'),
           data_dir='/data/aioslsk',
           transfers=TransferConfig(DownloadConfig(directory='/data/downloads')),
       )
       async with Client(config) as client:
           client.events.on(PrivateMessageReceived, on_message)

           async with await client.search.start('artist track', timeout=10) as search:
               results = await search.collect()

           for result in results:
               for file in result.files:
                   transfer = await client.transfers.download(result.username, file.remote_path)
                   await transfer.wait()

           await client.chat.send('my_friend', 'Done')

   asyncio.run(main())


What to do
==========

1. Use Python 3.11 or newer
2. Convert the settings, see `Converting the settings`_
3. Import the shares and the transfers, see `Importing the data`_. Do this before the client of
   version 2 is started
4. Find the names of version 1 in your code:

   .. code-block:: shell

      python -m aioslsk.migrate scan my_program/

   Every line has the place, the name and what replaces it. The code is read and not run, so not
   everything can be found: also look for the managers of the client in your code
5. Replace the commands and the methods of the managers, see `Operations`_
6. Replace the events, see the table of `Events`_. The function that receives them can stay a
   coroutine function
7. Replace the exceptions, see the table of `Exceptions`_
8. Save the settings when :class:`.ConfigChanged` says that they changed, see :doc:`./USAGE`
9. Read `What behaves differently`_


Converting the settings
=======================

In version 1, write the settings to a file:

.. code-block:: python
   :name: version-1-settings

   from pathlib import Path
   from aioslsk.settings import Settings

   def write(settings: Settings):
       Path('v1-settings.json').write_text(settings.model_dump_json())


With version 2 installed, convert the file. ``--data-dir`` is where the client is going to keep its
database, use a new directory:

.. code-block:: shell

   python -m aioslsk.migrate settings v1-settings.json --data-dir /data/aioslsk > v2-settings.json


What is different now is told on the screen, read it: some settings do not exist any more and some
defaults are different. The result is for :meth:`.Config.from_dict`. The password is in both files as
readable text

The same from a program:

.. code-block:: python
   :name: convert-settings

   import json
   from pathlib import Path
   from aioslsk.migrate import config_from_v1

   settings = json.loads(Path('/data/v1-settings.json').read_text())
   config, warnings = config_from_v1(settings, data_dir='/data/aioslsk')
   for warning in warnings:
       print(warning)


Importing the data
==================

Without the import the client scans the shared directories itself, which reads the attributes of all
files again, and unfinished downloads start from 0. To keep them, give the import the files that
``SharesShelveCache`` and ``TransferShelveCache`` wrote. They are called ``shares_index`` and
``transfers`` and can have an extension that is not given here:

.. code-block:: shell

   python -m aioslsk.migrate data --config v2-settings.json --shares old/shares_index --transfers old/transfers


Or from a program. This function has an event loop of its own, in a coroutine use
:func:`asyncio.to_thread`:

.. code-block:: python
   :name: import-data

   from aioslsk.migrate import import_v1_data

   report = import_v1_data(
       config,
       shares_cache='/data/old/shares_index',
       transfers_cache='/data/old/transfers',
   )
   print(report.files, "files", report.transfers, "transfers")
   for skipped in report.skipped:
       print(skipped)


.. warning::

   **Make a copy of the unfinished downloads first when they matter.** The files that version 1 made
   are only read, except the ones of unfinished downloads: those move to the directory for
   unfinished downloads. Version 1 does not find them there

   Stop the client of version 1 before the import, and do not start the one of version 2 while it
   is busy


What is imported:

* The files of the shared directories that are in the settings, with their audio attributes. A file
  that changed since version 1 looked at it is read again at the next scan
* The names that others see. Version 1 used names like ``@@abcde``, and others have files with that
  name in their queue. A directory keeps that name when it has no ``alias`` in the settings and no
  other directory has the name. A directory that is in another shared directory is seen as a part of
  that one, unless it has an ``alias``. The report names every directory that gets another name, with
  the ``alias`` that keeps the old one
* All transfers with their state. Uploads that waited still wait. Of the downloads:

  * one that is complete stays complete, its file stays where it is
  * an unfinished one goes on with the part that it has, which is moved. ``resumed`` in the report
    counts these
  * an unfinished one without a part that can be used starts from 0. That is so when the part is
    gone, does not fit the size of the file, or belongs to more than one download. The report tells
    which, and the part is left where it is

What is not:

* Shared files that are gone, that are excluded by the settings, or that are in a directory that is
  not in the settings
* An upload that was not finished and does not tell which file it is about
* A cache of your own. Only the files of the two classes above can be read, by the kind of Python
  that wrote them: when the format of the file is not known there, the import says so

The report tells what was left out. To know:

* **An import that was stopped** is done again with ``--force``, or ``force=True``. It goes on with
  what is missing, also when the settings for downloads were changed meanwhile. Do this before the
  client is started, a download that was being moved may start from 0 otherwise. Without a directory
  for downloads in the settings a part that was not moved yet stays where it is, the report tells so
* **A part of a shared directory that cannot be read** is told in the report. The client looks at that
  directory again when it starts, whatever ``scan_on_start`` says
* ``--force`` is also needed when there is something in ``data_dir`` already. What is there stays as
  it is
* The import needs about 1 KB of memory for every shared file


What behaves differently
========================

Transfers
---------

**You can see that a transfer is tried again**
   Both versions go on with a download that was interrupted. Version 2 tells when the next try is, how
   often it was tried and what went wrong, in ``snapshot().retry``. ``FAILED`` is only for what does
   not pass by itself. The delays, and a maximum if you want one, are in
   :class:`~aioslsk.config.RetryPolicy`

**There are fewer states**
   ``VIRGIN``, ``INITIALIZING``, ``INCOMPLETE``, ``UPLOADING`` and ``DOWNLOADING`` are gone. An
   interrupted download is ``QUEUED``, and both directions are ``TRANSFERRING``. See the states in
   :doc:`./USAGE`

**Unfinished downloads are in another directory**
   They are in ``.incomplete`` in the download directory and get their name when they are complete.
   That way nobody sees half a file. Look at ``snapshot().incomplete_path`` for where it is, or read
   it with :meth:`.Transfer.open_reader`

**File names follow the rules of Windows on every system**
   A name can then be copied to any disk. Set ``portable_filenames`` to ``False`` to only replace what
   the system itself does not allow

**A download starts from 0 when the size of the file changed**
   It is another file then, and going on would mix the two

**What was stopped for a user does not go on by itself**
   In version 1 an upload went on after you unblocked the user, shared the file again or queued the
   upload again. Now the user was told that they do not get the file, and has to ask again. An upload
   that you stopped yourself is refused until you remove it with :meth:`.Transfer.remove`

**Who waits the longest is first**
   Version 1 turned the order of the upload queue around by accident. The place in the queue starts at
   1. Use an upload policy to give some users priority

Shares
------

**A shared directory has its own name for others**
   Version 1 made up a name such as ``@@abcde``. A new directory is called after its folder, set
   ``alias`` for another name

**Locked directories are not shown**
   A user does not see that there is something they have no access to. Set ``reveal_locked`` to show it

**Hidden files are not shared**
   Nor are ``Thumbs.db`` and ``desktop.ini``. The settings are in :class:`~aioslsk.config.ExcludeRules`

**Links are followed**
   What a symbolic link points to is shared too, except when it is in another shared directory. Set
   ``follow_symlinks`` to ``False`` to share no links

**A directory that is gone keeps its files in the index**
   A disk that is not connected made version 1 forget its files. Now the directory is ``UNAVAILABLE``
   until it is back. Remove it with :meth:`.Shares.remove_directory` when it is gone for good

**A search finds more**
   Some letters that are the same without looking at upper and lower case were missed, such as ``σ``
   and ``ς``, or ``µ`` written as the Greek letter and as the sign

Users and rooms
---------------

**Only followed users are known**
   :meth:`.Users.get` returns ``None`` for others, version 1 made an empty user. Use
   :meth:`.Users.watch` to follow one, or a method such as :meth:`.Users.get_status` to ask once

**What a user sends is returned and not kept**
   This is the description, the picture and the interests of :meth:`.Users.get_info` and
   :meth:`.Users.get_interests`. Keep them yourself when you need them later

**Joining rooms by itself works**
   Before 1.7.5 version 1 did the opposite of ``rooms.auto_join``. The rooms in
   :attr:`.RoomsConfig.auto_join` are joined after every login. After a reconnect the others that we
   were in are joined as well, unless ``rejoin_on_reconnect`` is off

**Very large lists of shares need another method**
   :meth:`.Users.browse` keeps the whole list in memory. The largest list that it accepts is 512 MiB
   after decompressing, which was 1 GiB in version 1. That is still a list of millions of files. For
   larger lists use :meth:`.Users.open_shares`, which accepts 2 GiB and keeps the list on the disk

Settings
--------

**The settings change without you**
   Adding a friend, a room to join or a shared directory changes the settings of the client. They are
   not saved: listen to :class:`.ConfigChanged` and save ``event.config``

**The password is changed for you**
   After :meth:`.Session.change_password` the settings have the new password, which has to be saved too


What replaces what
==================

The name of the package is left out: ``Client`` is ``aioslsk.Client``. A name that starts with
``client.`` is reached through an instance of the client, ``settings.`` through the settings of
version 1 and ``config.`` through a :class:`.Config`. These are the names that ``scan`` knows


Operations
----------

.. migration-table:: operations


Events
------

.. migration-table:: events


Exceptions
----------

.. migration-table:: errors


Settings of the client
----------------------

.. migration-table:: settings


Values and classes
------------------

.. migration-table:: types


Removed without a replacement
-----------------------------

.. migration-table:: removed
