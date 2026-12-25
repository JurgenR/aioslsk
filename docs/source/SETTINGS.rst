========
Settings
========

The settings are a :class:`.Config`, which has a section for every part of the client. Only the
account is required:

.. code-block:: python
   :name: settings

   from datetime import timedelta
   from aioslsk import Config, Credentials
   from aioslsk.config import (
       DownloadConfig,
       NetworkConfig,
       SharedDirectoryConfig,
       SharesConfig,
       TransferConfig,
   )

   config = Config(
       Credentials('my_user', 'Secret123'),
       NetworkConfig(listening_port=60000, obfuscated_port=60001),
       data_dir='/data/aioslsk',
       transfers=TransferConfig(DownloadConfig(directory='/data/downloads'), upload_slots=4),
       shares=SharesConfig(
           directories=(SharedDirectoryConfig('/data/music'),),
           rescan_interval=timedelta(hours=6),
       ),
   )


The values are checked when they are made, a wrong one raises :class:`ValueError`. They cannot be
changed: :meth:`.Client.update_config` replaces the configuration of a client. Another account, other
listening ports and another ``data_dir`` need a restart of the client, everything else is used at once.
``aioslsk.config.RESTART_SETTINGS`` has the names of the settings that need it


Keeping the settings in a file
==============================

:meth:`.Config.to_dict` gives what JSON can hold and :meth:`.Config.from_dict` reads it. What is not
in it has its default. These are all settings with their defaults, as JSON:

.. config-defaults::

The password is readable text. Durations are in seconds, ``null`` is a value that is not set


All settings
============

.. automodule:: aioslsk.config
   :members:
   :imported-members:
   :exclude-members: BlockFlag, Config, Credentials, ShareAccess

:class:`.Config`, :class:`.Credentials`, :class:`.BlockFlag` and :class:`.ShareAccess` are in
:mod:`aioslsk` as well and are described in :doc:`./API`
