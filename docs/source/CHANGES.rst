=============
Release notes
=============

2.0.0a1
=======

The first version to try of a new implementation. Code for version 1 does not run on it:
:doc:`./MIGRATING` has what replaces every name, and converts the settings and the data

.. code-block:: shell

    pip install 'aioslsk>=2.0.0a1'

To stay with version 1, depend on ``aioslsk<2``


What is new
-----------

* **One API of methods that return their answer.** There are no commands to execute, and an answer
  that does not come raises an error. See :doc:`./USAGE`
* **Settings, events and snapshots are values that do not change.** A new :class:`.Config` is checked
  as a whole and applied while the client runs
* **One database** for the transfers and the shared files, in place of the caches. A download that is
  complete is stored before you are told
* **Unfinished downloads have a directory of their own.** A file gets its final name when it is whole,
  and no file of yours is replaced unless you ask for that
* **You can see why a transfer waits**: when the next try is, how often it was tried and what went
  wrong
* **A file can be read while it is downloaded**, see :meth:`.Transfer.iter_bytes`
* **Whole directories can be downloaded**, see :meth:`.Transfers.download_directory`
* **The shares of others open at once.** :meth:`.Users.open_shares` can be looked at while the list
  comes in, and keeps what came when the connection is lost
* **A scan only reads what changed**, and can exclude files and directories. Millions of files can be
  shared without holding up the client
* **Limits** on what others can ask for, and speeds that can be changed at any time
* **Log lines have their data as fields**, so you can find all lines about one user or one transfer. See
  the part about logging in :doc:`./USAGE`


Before you use it
-----------------

* This is an alpha. Names can still change before 2.0.0, and that will be in these notes
* The database is kept from this version on: a later version brings it up to date by itself. Going
  back to an older version is refused
* ``aioslsk.protocol``, ``client.raw``, ``aioslsk.storage`` and ``aioslsk.hooks`` are provisional.
  They can change in a minor version, also after 2.0.0
* ``pydantic``, ``pydantic-settings``, ``aiofiles`` and ``multidict`` are not dependencies any
  more. When your own code uses them, depend on them yourself


Known limits
------------

* The attributes of audio files are read one after another, which takes long the first time on a hard
  disk with many files. The files are shared meanwhile
* A disk that is mounted into a container is not always seen to be gone. Do not scan while it is
* A list of shares that is larger than 64 MB is not kept, it is made again for everybody who asks
