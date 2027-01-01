======
Design
======

Client Initialization
=====================

The client consists of several services (or managers) that each have their own responsibility, these are initialized through the constructor of the client and can sometimes be dependent on each other:

* :attr:`.SoulSeekClient.network`: Responsible for creating and destroying connections. All managers use the ``network`` to send messages and if necessary initialize peer connections
* :attr:`.SoulSeekClient.users`: Responsible for managing user objects and some functions related to privileges
* :attr:`.SoulSeekClient.rooms`: Responsible for managing room objects

    * Uses ``users`` to obtain :class:`.User` objects and set tracking status of the user

* :attr:`.SoulSeekClient.interests`: Responsible for managing interests and recommendations

    * Uses ``users`` to grab :class:`.User` objects used when emitting events

* :attr:`.SoulSeekClient.peers`: Responsible for general peer messages (not transfer related)

    * Uses ``users`` to grab :class:`.User` objects used when emitting events
    * Uses ``transfers`` to obtain information on free upload slots, upload speed, etc when the user information is requested
    * Uses ``shares`` to obtain a list of shares when such request is made

* :attr:`.SoulSeekClient.transfers`: Responsible for managing :class:`.Transfer` objects and contains the procedures for queing and performing a transfer

    * Uses ``shares``

* :attr:`.SoulSeekClient.shares`: Responsible for managing files and directories that we share
* :attr:`.SoulSeekClient.search`: Responsible for handling all incoming and outgoing search requests and results

    * Uses ``shares`` to perform queries
    * Uses ``transfers`` to obtain information on free upload slots, upload speed, etc to provide during the result

* :attr:`.SoulSeekClient.distributed`: Responsible for the distributed network

The client will also initialize an :class:`.EventBus` object to pass to the services. The event bus is used to emit events back to the client consumer.


Connecting and Authentication
=============================

The client should be started using the :meth:`.SoulSeekClient.start` method which will first load all data, connect the listening ports and then connect to the server. The client will attempt to connect the listening connections first, if this fails the initialization fails, next the server will be connected.

Once the connections have been successfully set up it is up to the user to perform a logon using :meth:`.SoulSeekClient.login`, this method will take the credentials from the settings. After logon a ``Session`` object will be created and the services will be notified of the new session which will be used by those services (in requests, checks, ...). The logon therefor works in a more synchronous manner, and the client will not start reading messages from the server until the session has been set.

The protocol does not define an explicit logout, instead the session will be destroyed when the server is disconnected.


Distributed Network
===================

This section describes the behaviour of the :mod:`aioslsk.distributed` module which is responsible for managing the distributed network. The :class:`.DistributedNetwork` class has 3 important variables:

* :attr:`.DistributedNetwork.distributed_peers`: any peer that connected with peer connection type ``D`` will be added to this list. Upon disconnect that peer will be removed from this list
* :attr:`parent`: the current parent
* :attr:`children`: the current list of children


After session has been initialized the following values will be advertised to the server:

* Branch level: 0
* Branch root: <session username>
* Accept children: false
* ToggleParentSearch: true

Branch Root
-----------

If an :ref:`EmbeddedDistributedMessage` is received from the server it is assumed the server chose us to be the branch root. In that case the following values are advertised to the server:

* Branch level: 0
* Branch root: <session username>
* Accept children: true
* ToggleParentSearch: false

And the following values to the children (if there are any):

* Branch level: 0
* Branch root: <session username>

Afterwards the :ref:`EmbeddedDistributedMessage` will be passed on to the children


Parent
------

If :ref:`ToggleParentSearch` was enabled on the server the server will periodically send a list of :ref:`PotentialParents`. After getting a list of :ref:`PotentialParents` an attempt should be made to make a distributed connection to all peers in the list. Peers in the list to which we are already connected or connecting are skipped, and the list is ignored if we have a parent. If the connection is successful those peers will send the branch root and branch level (the branch root can be missing if the branch level is 0). These values are stored until one of the peers sends a search request, the first one to do so is selected as the parent if both values are known.

Setting the parent consists of cancelling all pending distributed connections and disconnecting all other distributed connections except the current children and newer connections from the parent, the parent could be about to continue on those.

Example if we connected to a peer:

* Peer username: ``the parent user``
* Branch level: 1
* Branch root: ``the root user``

To the server:

* Branch level: 2
* Branch root: ``the root user``
* Accept children: true
* ToggleParentSearch: false

To the children:

* Branch level: 2
* Branch root: ``the root user``

If we have a parent and a branch level and branch root are received on any connection other than the parent connection the connection should be disconnected. The exception is another connection from the parent itself, that connection replaces the parent connection. When a branch level or branch root is received from our parent after the initial values then our new branch level/root needs to advertised to the server and our children.

We lose the parent when the connection is lost. If no search request is received from the parent or the server for 60 seconds the parent connection is also disconnected, this is checked every 30 seconds. Other messages from the parent do not count. When losing the parent the branch values should be adjusted again to the initial values after session initialization.


Children
--------

When a distributed connection is made and the parent is set the new child will need to receive our branch values. When a distributed connection is initialized and a parent is set the code will look at the cache of potential parents to see if the user can be found there and will not add it as child.

If a user that is already our child makes another connection then both connections are kept, even if we have reached the maximum amount of children. This happens when both the direct and indirect connection of the child succeed. The child closes the connection it does not use, which one this is depends on the client: SoulSeekQt closes the first connection, Nicotine+ 3.3 rejects the second connection as long as it still has the first. If we would close the first connection ourselves then a Nicotine+ child can end up without any connection.

Until one of the connections is closed the user counts as one child. Search requests and new branch values are only sent over the newest connection. If the newest connection is closed the child continues on the older one and the current branch values are sent over it. When a third connection is made the oldest connection is disconnected.

When a child is disconnected the child is simply removed from the list of children and the client will no longer pass search requests or distributed level/root updates

Search requests are only passed on to the children when they come from the server or from our parent. The bytes are passed on as they were received
