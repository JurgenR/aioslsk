========
Examples
========

Complete programs to try or to start from. They are in the ``examples`` directory of the repository
and only need ``aioslsk``

They read the account from the environment:

.. code-block:: shell

   export SOULSEEK_USERNAME=my_user
   export SOULSEEK_PASSWORD=Secret123

A username that does not exist yet is registered by the first login. Only one program at a time can use
an account, a second login disconnects the first

.. warning::

   The server bans an address that connects and disconnects too quickly. Leave some time between two
   runs, and use the mock server while you are changing a program


Using the mock server
=====================

The repository has a mock server that you can connect to as often as you like. Start it from the root of
the repository:

.. code-block:: shell

   uv run python -m tests.e2e.mock.server

Then give the :class:`.Config` of the program these network settings:

.. code-block:: python
   :name: mock-server

   from aioslsk.config import NetworkConfig

   network = NetworkConfig(server_host='localhost', listening_port=0, obfuscated_port=0, upnp=False)


With ``0`` every program gets a free port, so several can run on one computer. There is nobody else on
the mock server: to have something to find, share a directory with another username first


Search and download
===================

Searches for ten seconds, picks the user who can probably send the file first and shows the progress of
the download:

.. code-block:: shell

   python examples/search_and_download.py "artist track" --directory ~/Downloads

.. literalinclude:: ../../examples/search_and_download.py
   :language: python


Play a file while it is downloaded
==================================

Gives the bytes to a player as soon as they are received:

.. code-block:: shell

   python examples/play.py some_user "Music\Artist\01 - Track.flac" mpv -

.. literalinclude:: ../../examples/play.py
   :language: python


Share a directory
=================

Shares a directory, and shows which searches find something and which files are uploaded:

.. code-block:: shell

   python examples/share_directory.py ~/Music --data-dir ~/.my-sharing

.. literalinclude:: ../../examples/share_directory.py
   :language: python


A window
========

A window with a section to search in and a section with the status, progress, size and speed of the
downloads. Double click a file to download it, or select several and use the button. It uses
``tkinter``, which comes with Python. Some Linux systems have it in a package of its own, such as
``python3-tk``:

.. code-block:: shell

   python examples/gui.py --directory ~/Downloads

A toolkit for windows and asyncio both want to run the program. Here asyncio runs it and updates the
window many times per second, so events can change the window directly and no threads are needed. On
Windows the client stops for as long as the window is being moved or resized. A larger application can
run the client in a thread of its own, or use a toolkit that works with asyncio

.. literalinclude:: ../../examples/gui.py
   :language: python
