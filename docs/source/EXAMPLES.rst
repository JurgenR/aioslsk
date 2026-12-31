========
Examples
========

Complete programs to try or to start from. They are in the ``examples`` directory of the repository
and only need ``aioslsk``

They read the account from the environment:

.. code-block:: shell

   export SOULSEEK_USERNAME=my_user
   export SOULSEEK_PASSWORD=Secret123

A username that does not exist yet is registered by the first login. The server bans an address that
connects too often in a short time, so leave some time between two runs

Only one program at a time can use an account. A second login disconnects the first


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


Chat bot
========

Answers ``!help``, ``!dice`` and ``!stats`` in private messages, and in a room when there is one:

.. code-block:: shell

   python examples/chat_bot.py --room "my room"

.. literalinclude:: ../../examples/chat_bot.py
   :language: python


Share a directory
=================

Shares a directory, and shows which searches find something and which files are uploaded:

.. code-block:: shell

   python examples/share_directory.py ~/Music --data-dir ~/.my-sharing

.. literalinclude:: ../../examples/share_directory.py
   :language: python
