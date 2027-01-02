=======
aioslsk
=======

aioslsk is a Python library for the SoulSeek protocol built on top of asyncio.

Supported Python versions are currently 3.11 - 3.15

You can find the full documentation `here <http://aioslsk.readthedocs.io/>`_

Version 2 has another API than version 1. What changed, and how to convert the settings and the data,
is in `Migrating from version 1 <https://aioslsk.readthedocs.io/en/latest/MIGRATING.html>`_

Installation
============

.. code-block:: shell

    pip install 'aioslsk>=2.0.0a1'

Version 2 is not finished yet, this installs what there is to try. ``pip install aioslsk`` installs
version 1


Quick Start
===========

Starting the client, sending a private message and downloading a file:

.. code-block:: python
    :name: quick-start

    import asyncio
    from aioslsk import Client, Config, Credentials
    from aioslsk.config import DownloadConfig, TransferConfig

    async def main():
        config = Config(
            Credentials('my_user', 'Secret123'),
            data_dir='/data/aioslsk',
            transfers=TransferConfig(DownloadConfig(directory='/data/downloads')),
        )

        # Starting connects to the server and logs in, leaving the block stops
        async with Client(config) as client:
            await client.chat.send('my_friend', 'Hi!')

            transfer = await client.transfers.download(
                'my_friend', 'Music\\Artist\\01 - Track.flac')
            snapshot = await transfer.wait()
            print(snapshot.state, snapshot.local_path)

    asyncio.run(main())

Everything that happens is published as an event, see ``client.events``. A
``Transfer`` is a handle: it stays valid when the client is restarted and
``snapshot()`` tells what the transfer is now

The ``examples`` directory has complete programs: searching and downloading, playing a file while
it is downloaded, sharing a directory and a window to search and download with


Development
===========

Install uv_ and setup the project dependencies by running:

.. code-block:: shell

    uv sync

This installs the development dependencies. The optional dependencies for the scripts in ``tools/``
are installed with:

.. code-block:: shell

    uv sync --group tools


A tool is available to start the client for debugging purposes (try out commands to the server, ...):

1. Create a ``settings.json`` file containing valid credentials in the ``tools/debug/`` directory (or
   pass a path using ``--settings``). It has what ``Config.to_dict()`` returns, what is not in it has
   its default:

   .. code-block:: json

       {"credentials": {"username": "Hello", "password": "World"}}

2. To start the REPL run:

   .. code-block:: shell

       # Reads from tools/debug/settings.json
       uv run python -m tools.debug.debug_mode
       # Reads from specific file
       uv run python -m tools.debug.debug_mode --settings ~/custom_settings.json

3. Use the client, which is in the ``client`` variable. ``m`` has the messages of the protocol:

   ::

       await client.users.get_address('some user')
       await client.raw.send_server(m.SetStatus.Request(status=2))

4. To close the REPL execute ``exit()`` or press ``Ctrl+Z``

Optionally the script takes a ``--data-dir``, where the client keeps its database. Without it, and
without a ``data_dir`` in the settings, nothing is kept


Linting and type checking
-------------------------

.. code-block:: shell

    uv run ruff check src/aioslsk/ examples/
    uv run ty check src/aioslsk/ examples/


Building the documentation
--------------------------

.. code-block:: shell

    cd docs/
    uv run make html


Running Tests
-------------

Running all tests:

.. code-block:: shell

    uv run pytest tests/

Running all tests with code coverage report:

.. code-block:: shell

    uv run pytest --cov=aioslsk --cov-report term-missing tests/

By default the logs are only shown in case of failure. To enable all logging output during testing
run the tests as follows:

.. code-block:: shell

    uv run pytest tests/ -o log_cli=true


Interoperability Tests
~~~~~~~~~~~~~~~~~~~~~~

The tests in ``tests/interop`` run against Nicotine+, using the mock server. They are skipped unless
the ``NICOTINE_PATH`` environment variable is set to the directory in which Nicotine+ is installed:

.. code-block:: shell

    uv pip install --no-deps --target build/nicotine -r tests/interop/requirements.txt
    NICOTINE_PATH=build/nicotine uv run pytest tests/interop


Mock Server
~~~~~~~~~~~

A mock server implementation is available for testing, to start the server run:

.. code-block:: shell

    # By default the server listens on port 2416
    uv run python -m tests.e2e.mock.server
    # Specifying multiple listening ports
    uv run python -m tests.e2e.mock.server --port 2416 2242

Configure the hostname or IP of the server in your client and connect. If such configuration is not
possible you can add an entry to the ``hosts`` file of your system. For example:

::

    127.0.0.1      server.slsknet.org


Use ``--help`` to get a list of available options.

Dependencies
------------

The package uses several dependencies:

* mutagen_ : library used for extracting audio metadata
* async-upnp-client_ : library for managing UPnP configuration

.. _uv: https://docs.astral.sh/uv/
.. _mutagen: https://github.com/quodlibet/mutagen
.. _async-upnp-client: https://github.com/StevenLooman/async_upnp_client
