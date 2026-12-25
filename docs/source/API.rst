===
API
===

What is on this page is the public API. Everything in a module whose name starts with an underscore,
and what is not listed here, can change at any moment. ``aioslsk.protocol``,
:mod:`aioslsk.storage` and :attr:`.Client.raw` are provisional: they can change in a minor version

.. contents::
   :local:


The client
==========

.. automodule:: aioslsk
   :members:
   :imported-members:


Configuration
=============

:mod:`aioslsk.config` is described in :doc:`./SETTINGS`


Events
======

.. automodule:: aioslsk.events
   :members:
   :inherited-members: Event, Generic
   :imported-members:


Errors
======

.. automodule:: aioslsk.errors
   :members:
   :imported-members:


Hooks
=====

.. automodule:: aioslsk.hooks
   :members:
   :imported-members:
   :exclude-members: AudioAttributes


Storage
=======

.. automodule:: aioslsk.storage
   :members:
   :imported-members:


Migration
=========

.. automodule:: aioslsk.migrate
   :members:
   :imported-members:
