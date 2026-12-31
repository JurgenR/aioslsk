"""The public names of version 1 and what replaces them

This is the one source for the tables of the migration guide, the ``scan``
command and the conversion of the settings. A test compares the names on the
left with what version 1.7.6 has, and looks up the ones on the right in this
version
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

__all__ = ['NAMES', 'Replacement', 'find']

CLIENT: str = 'client.'
"""The start of what is reached through an instance of the client"""
SETTINGS: str = 'settings.'
CONFIG: str = 'config.'

INTERNAL: str = "for the library itself"
NO_CACHE: str = "the client saves by itself, in the database in data_dir. migrate.import_v1_data() takes over the files"
RAW_MESSAGE: str = "observe the class of the message"
IN_CONFIG: str = "a part of the configuration"
ONLY_READ: str = "only to look at, the rest is for the library itself"


@dataclass(frozen=True, slots=True)
class Replacement:
    """A name of version 1

    :param old: with the module it is in. ``client.`` is an instance of
        ``SoulSeekClient`` and ``settings.`` one of ``Settings``
    :param new: the names that do the same, empty when there is none.
        ``client.`` is an instance of ``Client`` and ``config.`` one of
        ``Config``
    :param with_members: this counts for everything in it as well
    """

    old: str
    new: tuple[str, ...]
    note: str = ''
    with_members: bool = False


def _full(name: str) -> str:
    # The classes in config are in the module, the settings are on an instance
    is_class = name.startswith(CONFIG) and name[len(CONFIG)].isupper()
    is_instance = name.startswith((CLIENT, SETTINGS, CONFIG)) and not is_class
    return name if is_instance or name.startswith('aioslsk.') else f'aioslsk.{name}'


def _name(old: str, *new: str, note: str = '', with_members: bool = False) -> Replacement:
    return Replacement(_full(old), tuple(_full(name) for name in new), note, with_members)


def _command(old: str, *new: str, note: str = '') -> Replacement:
    return _name(f'commands.{old}Command', *new, note=note, with_members=True)


def _event(old: str, /, *new: str, note: str = '', raw: bool = True, **fields: str) -> list[Replacement]:
    """
    :param raw: it has the message of the protocol
    :param fields: a field with its replacement, or with the reason why there is
        none, which has a space
    """
    event = f'events.{old}Event'
    names = [_name(event, *new, note=note)]
    names += _members(event, **fields)
    if raw:
        names.append(_name(f'{event}.raw_message', 'client.raw.observe', note=RAW_MESSAGE))

    return names


def _members(owner: str, /, **members: str) -> list[Replacement]:
    """The members of a class with their replacement, or with the reason why
    there is none, which has a space
    """
    return [
        _name(f'{owner}.{name}', note=new) if ' ' in new else _name(f'{owner}.{name}', *new.split('|'))
        for name, new in members.items()
    ]


def _without(owner: str, note: str, names: str) -> list[Replacement]:
    """Members that have no replacement, all for the same reason"""
    return [_name(f'{owner}.{name}', note=note) for name in names.split()]


CLIENT_NAMES: list[Replacement] = [
    _name(
        'aioslsk.client.SoulSeekClient',
        'Client',
        note="takes a Config. There are no caches and no event bus to give, hooks are arguments",
    ),
    _name('client.start', 'client.start', note="also connects and logs in"),
    _name('client.connect', 'client.connect', note="start() does this"),
    _name('client.login', 'client.login', note="start() does this, and it has no arguments"),
    _name('client.stop', 'client.stop'),
    _name('client.run_until_stopped', 'client.events.wait_for', note="wait for a ClientStateChanged to STOPPED"),
    _name('client.execute', note="each command is a method, and returns the answer"),
    _name('client.settings', 'client.config', 'client.update_config', note="cannot be changed in place"),
    _name('client.session', 'client.session', note="always there, ClientState tells whether the client is logged in"),
    _name('client.events', 'client.events'),
    _name('client.events.register', 'client.events.on', note="keeps the listener alive and returns a subscription"),
    _name('client.events.unregister', 'events.Subscription.cancel', note="of what on() returned"),
    *_without('client.events', "applications cannot publish events", 'emit emit_sync'),
    _name('client.users', 'client.users'),
    _name('client.rooms', 'client.rooms'),
    _name('client.interests', 'client.interests'),
    _name('client.shares', 'client.shares'),
    _name('client.transfers', 'client.transfers'),
    _name('client.searches', 'client.search'),
    _name('client.network', 'client.raw', note="for messages, the rest is for the library itself"),
    _name('client.distributed_network', 'client.session.distributed', note=ONLY_READ),
    _name('client.distributed_network.parent', 'client.session.distributed.parent', note="is a username"),
    _name('client.distributed_network.children', 'client.session.distributed.children', note="are usernames"),
    *_without(
        'client.distributed_network',
        INTERNAL,
        'distributed_alive_interval distributed_peers get_distributed_peer load_data min_parents_in_cache '
        'parent_inactivity_timeout parent_min_speed parent_speed_ratio potential_parents register_listeners reset '
        'send_messages_to_children start stop store_data',
    ),
    _name('client.peers', note=INTERNAL, with_members=True),
    _name('client.server_manager', note=INTERNAL),
    _name('client.server_manager.connection_state', 'client.state'),
    *_without('client.server_manager', INTERNAL, 'load_data register_listeners send_ping start stop store_data'),
    *_without(
        'client',
        INTERNAL,
        'create_distributed_network create_interest_manager create_network create_peer_manager create_room_manager '
        'create_search_manager create_server_manager create_shares_manager create_transfer_manager '
        'create_user_manager get_event_loop register_listeners services ticket_generator',
    ),
]

NETWORK_NAMES: list[Replacement] = [
    _name('client.network.send_server_messages', 'client.raw.send_server'),
    _name('client.network.queue_server_messages', 'client.raw.send_server', note="is a coroutine"),
    _name('client.network.send_peer_messages', 'client.raw.send_peer'),
    _name('client.network.wait_for_server_message', 'client.raw.request_server', note="sends the question as well"),
    _name('client.network.wait_for_peer_message', 'client.raw.request_peer', note="sends the question as well"),
    _name('client.network.create_server_response_future', 'client.raw.request_server'),
    _name('client.network.create_peer_response_future', 'client.raw.request_peer'),
    _name('client.network.register_response_future', 'client.raw.request_server', 'client.raw.request_peer'),
    _name('client.network.get_listening_ports', 'client.session.listening_ports'),
    _name('client.network.listening_connections', 'client.session.listening_ports'),
    _name('client.network.set_upload_speed_limit', 'config.network.limits.upload_kbps', note=IN_CONFIG),
    _name('client.network.set_download_speed_limit', 'config.network.limits.download_kbps', note=IN_CONFIG),
    _name('client.network.load_speed_limits', 'client.update_config', note="a change of the limits counts at once"),
    _name('client.network.server_connection', 'client.state'),
    _name('client.network.connect_server', 'client.connect'),
    _name('client.network.disconnect', 'client.stop'),
    _name('client.network.disconnect_server', 'client.stop'),
    _name('client.network.initialize', 'client.start'),
    *_without(
        'client.network',
        INTERNAL,
        'advertise_listening_ports connect_listening_ports create_listening_connections create_peer_connection '
        'create_server_connection disconnect_listening_ports get_active_peer_connections get_peer_connection '
        'get_peer_connections on_message_received on_peer_accepted on_state_changed peer_connections '
        'register_listeners remove_peer_connection select_port start_server_connection_watchdog start_upnp_job '
        'stop_server_connection_watchdog stop_upnp_job',
    ),
    _name('network.network.Network', 'client.raw', note="for messages, the rest is internal", with_members=True),
    _name('network.network.ListeningConnectionErrorMode', 'config.ListenErrorMode', with_members=True),
    _name('network.network.PeerConnectMode', 'config.PeerConnectMode', with_members=True),
    *(
        _name(f'network.network.{name}', note=INTERNAL, with_members=True)
        for name in ('ExpectedResponse', 'PeerConnectionAttempt', 'PeerFuture', 'WatchdogContext')
    ),
    _name('peer.PeerManager', note=INTERNAL, with_members=True),
    _name('distributed.DistributedNetwork', 'client.session.distributed', note=ONLY_READ),
    _name('server.ServerManager', note=INTERNAL),
    _name('network.connection.ConnectionState', 'ClientState', note="only for the server", with_members=True),
    _name('network.connection.CloseReason', 'StateReason', note="only for the server", with_members=True),
    *(
        _name(f'network.connection.{name}', note=INTERNAL, with_members=True)
        for name in (
            'Connection',
            'DataConnection',
            'ListeningConnection',
            'PeerConnection',
            'PeerConnectionState',
            'PeerConnectionType',
            'ServerConnection',
        )
    ),
    *(
        _name(f'log_utils.{name}', 'client.raw.observe', note="messages are not in the log any more", with_members=True)
        for name in ('MessageFilter', 'DistributedSearchMessageFilter')
    ),
    _name('log_utils.ConnectionLoggerAdapter', note=INTERNAL, with_members=True),
    _name('log_utils.resolve', note=INTERNAL),
    _name('utils.get_duration', 'AudioAttributes.duration'),
    _name('utils.get_attribute_string', 'AudioAttributes'),
    *(
        _name(f'utils.{name}', note=INTERNAL)
        for name in ('cancel_task', 'split_remote_path', 'ticket_generator', 'try_decoding')
    ),
]

MANAGER_NAMES: list[Replacement] = [
    _name('user.manager.UserManager', 'Users'),
    _name('room.manager.RoomManager', 'Rooms'),
    _name('interest.manager.InterestManager', 'Interests'),
    _name('search.manager.SearchManager', 'Searches'),
    _name('client.users.users', 'client.users.get', note="only the users that are followed are known"),
    _name('client.users.get_user_object', 'client.users.get', note="None when the user is not followed"),
    _name('client.users.get_self', 'client.session', 'client.users.get'),
    _name('client.users.privileged_users', 'client.session.privileged_users'),
    _name('client.users.track_user', 'client.users.watch', note="returns a Watch, a user is followed until it ends"),
    _name('client.users.untrack_user', 'Watch.cancel'),
    _name('client.users.is_tracked', 'UserSnapshot.watched'),
    _name('client.users.get_tracking_flags', 'UserSnapshot.watched', 'UserSnapshot.friend'),
    _name('client.users.get_tracking_state', 'client.users.get', note="None when the user is not followed"),
    _name('client.users.track_friend', 'client.users.add_friend'),
    _name('client.users.untrack_friend', 'client.users.remove_friend'),
    *_without('client.users', INTERNAL, 'load_data register_listeners reset_users start stop store_data track_friends'),
    _name('client.rooms.rooms', 'client.rooms.list', 'client.rooms.joined'),
    _name('client.rooms.get_joined_rooms', 'client.rooms.joined'),
    _name('client.rooms.get_or_create_room', 'client.rooms.get', note="None when the room is not known"),
    _name('client.rooms.get_public_rooms', 'client.rooms.list', 'RoomList.public'),
    _name('client.rooms.get_private_rooms', 'client.rooms.list', 'RoomList.private'),
    _name('client.rooms.get_owned_rooms', 'client.rooms.list', 'RoomList.private_owned'),
    _name('client.rooms.get_operated_rooms', 'client.rooms.list', 'RoomList.private_operated'),
    *_without(
        'client.rooms', INTERNAL, 'auto_join_rooms load_data register_listeners reset_rooms start stop store_data'
    ),
    *_without('client.interests', INTERNAL, 'advertise_interests load_data register_listeners start stop store_data'),
    _name('client.searches.search', 'client.search.start', note="returns a Search that goes on until it is closed"),
    _name('client.searches.search_room', 'client.search.start', note="with room="),
    _name('client.searches.search_user', 'client.search.start', note="with user="),
    _name('client.searches.remove_request', 'Search.close'),
    _name('client.searches.requests', 'client.search.active'),
    _name('client.searches.wishlist_interval', 'client.session.wishlist_interval'),
    _name('client.searches.received_searches', 'events.SearchRequestReceived', note="they are not kept"),
    *_without(
        'client.searches',
        INTERNAL,
        'excluded_search_phrases load_data register_listeners server_inactivity_timeout start stop store_data',
    ),
]

SHARES_NAMES: list[Replacement] = [
    _name('shares.manager.SharesManager', 'Shares'),
    _name('client.shares.shared_directories', 'client.shares.directories'),
    _name('client.shares.add_shared_directory', 'client.shares.add_directory', note="is a coroutine, also scans"),
    _name('client.shares.update_shared_directory', 'client.shares.update_directory', note="is a coroutine"),
    _name('client.shares.remove_shared_directory', 'client.shares.remove_directory', note="is a coroutine"),
    _name('client.shares.get_shared_directory', 'client.shares.get_directory', note="None when it is not shared"),
    _name('client.shares.is_directory_shared', 'client.shares.get_directory'),
    _name('client.shares.load_from_settings', 'client.update_config'),
    _name('client.shares.scan', 'client.shares.scan', note="returns a ScanResult, with the errors"),
    _name('client.shares.scan_directory_files', 'client.shares.scan', 'client.shares.refresh'),
    _name('client.shares.scan_directory_file_attributes', 'client.shares.scan', note="full=True reads them all again"),
    _name('client.shares.get_stats', 'client.shares.stats'),
    _name('client.shares.get_shared_item', 'client.shares.get_file'),
    _name('client.shares.find_shared_item', 'client.shares.get_file'),
    _name('client.shares.get_shared_item_cache', 'client.shares.get_file'),
    _name('client.shares.find_shared_item_cache', 'client.shares.get_file'),
    _name('client.shares.get_filesize', 'SharedFile.size'),
    _name('client.shares.query', 'client.shares.search'),
    _name('client.shares.create_shares_reply', 'client.shares.list_directory', 'client.shares.search'),
    _name('client.shares.create_directory_reply', 'client.shares.list_directory'),
    _name('client.shares.is_item_locked', 'client.shares.search', note="with as_user="),
    _name('client.shares.is_directory_locked', 'client.shares.list_directory', note="with as_user="),
    _name('client.shares.get_shared_directories_for_user', 'client.shares.list_directory', note="with as_user="),
    _name('client.shares.get_download_directory', 'config.transfers.download.directory'),
    _name('client.shares.calculate_download_path', 'TransferSnapshot.destination', 'hooks.DestinationPolicy'),
    _name(
        'client.shares.naming_strategies',
        'config.transfers.download.layout',
        'config.transfers.download.on_exists',
        'hooks.DestinationPolicy',
    ),
    _name('client.shares.cache', 'config.data_dir', note=NO_CACHE),
    _name('client.shares.read_cache', 'config.data_dir', note=NO_CACHE),
    _name('client.shares.write_cache', 'config.data_dir', note=NO_CACHE),
    _name('client.shares.executor', note="a scan runs in threads"),
    _name('client.shares.executor_factory', note="a scan runs in threads"),
    _name('client.shares.generate_alias', 'config.SharedDirectoryConfig.alias', note="the name of the directory"),
    *_without(
        'client.shares',
        INTERNAL,
        'create_directory load_data rebuild_term_map register_listeners report_shares start stop store_data',
    ),
]

TRANSFER_NAMES: list[Replacement] = [
    _name('transfer.manager.TransferManager', 'Transfers'),
    _name('client.transfers.transfers', 'client.transfers.list'),
    _name('client.transfers.download', 'client.transfers.download', note="returns a handle, needs a directory"),
    _name('client.transfers.add', 'client.transfers.download'),
    _name('client.transfers.queue', 'Transfer.resume', 'Transfer.restart', note="restart() begins from the start"),
    _name('client.transfers.pause', 'Transfer.pause'),
    _name('client.transfers.abort', 'Transfer.abort'),
    _name('client.transfers.remove', 'Transfer.remove'),
    _name('client.transfers.request_place_in_queue', 'Transfer.request_place_in_queue'),
    _name('client.transfers.get_place_in_queue', 'QueueInfo.position', note="starts at 1"),
    _name('client.transfers.get_transfer', 'client.transfers.find', note="None when there is none"),
    _name('client.transfers.find_transfer', 'client.transfers.find'),
    _name('client.transfers.get_uploads', 'client.transfers.list', note="with direction="),
    _name('client.transfers.get_downloads', 'client.transfers.list', note="with direction="),
    _name('client.transfers.get_uploading', 'client.transfers.list', note="with direction= and states="),
    _name('client.transfers.get_downloading', 'client.transfers.list', note="with direction= and states="),
    _name('client.transfers.get_finished_transfers', 'client.transfers.list', note="with states="),
    _name('client.transfers.get_unfinished_transfers', 'client.transfers.list', note="with states="),
    _name('client.transfers.get_download_speed', 'client.transfers.stats', 'TransferStats.download_speed'),
    _name('client.transfers.get_upload_speed', 'client.transfers.stats', 'TransferStats.upload_speed'),
    _name('client.transfers.get_average_upload_speed', 'client.transfers.stats', 'TransferStats.average_upload_speed'),
    _name('client.transfers.get_upload_slots', 'client.transfers.stats', 'TransferStats.upload_slots'),
    _name('client.transfers.get_free_upload_slots', 'client.transfers.stats', 'TransferStats.free_upload_slots'),
    _name('client.transfers.has_slots_free', 'client.transfers.stats', 'TransferStats.free_upload_slots'),
    _name('client.transfers.get_queue_size', 'client.transfers.stats', 'TransferStats.queued_uploads'),
    _name('client.transfers.cache', 'config.data_dir', note=NO_CACHE),
    _name('client.transfers.read_cache', 'config.data_dir', note=NO_CACHE),
    _name('client.transfers.write_cache', 'config.data_dir', note=NO_CACHE),
    *_without(
        'client.transfers',
        INTERNAL,
        'load_data manage_shares_changed manage_transfers manage_user_tracking on_transfer_state_changed '
        'register_listeners request_management_cycle start start_progress_reporting_task stop '
        'stop_progress_reporting_task store_data',
    ),
]

COMMAND_NAMES: list[Replacement] = [
    _command('Base', 'client.raw', note="for messages that have no method"),
    _command('SetStatus', 'client.session.set_status'),
    _command('SetNewPassword', 'client.session.change_password', note="also changes the configuration"),
    _command('CheckPrivileges', 'client.session.check_privileges', note="returns a timedelta"),
    _command('GivePrivileges', 'client.users.give_privileges'),
    _command('TogglePublicChat', 'client.rooms.set_public_chat'),
    _command('TogglePrivateRoomInvites', 'client.rooms.set_private_room_invites'),
    _command('GetUserStatus', 'client.users.get_status'),
    _command('GetUserStats', 'client.users.get_stats'),
    _command('GetPeerAddress', 'client.users.get_address'),
    _command('PeerGetUserInfo', 'client.users.get_info'),
    _command('PeerGetShares', 'client.users.browse', 'client.users.open_shares', note="open_shares() for large lists"),
    _command('PeerGetDirectoryContent', 'client.users.get_directory'),
    _command('GetUserInterests', 'client.users.get_interests'),
    _command('TrackUser', 'client.users.watch', note="returns a Watch, a user is followed until it ends"),
    _command('UntrackUser', 'Watch.cancel'),
    _command('PrivateMessage', 'client.chat.send'),
    _command('PrivateMessageUsers', 'client.chat.send_many'),
    _command('GetRoomList', 'client.rooms.list'),
    _command('JoinRoom', 'client.rooms.join', note="raises RoomJoinError when the server refuses"),
    _command('LeaveRoom', 'client.rooms.leave'),
    _command('RoomMessage', 'client.rooms.send_message'),
    _command('SetRoomTicker', 'client.rooms.set_ticker'),
    _command('GrantRoomMembership', 'client.rooms.add_member'),
    _command('RevokeRoomMembership', 'client.rooms.remove_member'),
    _command('DropRoomMembership', 'client.rooms.drop_membership'),
    _command('DropRoomOwnership', 'client.rooms.drop_ownership'),
    _command('GrantRoomOperator', 'client.rooms.add_operator'),
    _command('RevokeRoomOperator', 'client.rooms.remove_operator'),
    _command('GlobalSearch', 'client.search.start'),
    _command('RoomSearch', 'client.search.start', note="with room="),
    _command('UserSearch', 'client.search.start', note="with user="),
    _command('AddInterest', 'client.interests.add', note="also changes the configuration"),
    _command('AddHatedInterest', 'client.interests.add_hated', note="also changes the configuration"),
    _command('RemoveInterest', 'client.interests.remove', note="also changes the configuration"),
    _command('RemoveHatedInterest', 'client.interests.remove_hated', note="also changes the configuration"),
    _command('GetRecommendations', 'client.interests.recommendations'),
    _command('GetGlobalRecommendations', 'client.interests.global_recommendations'),
    _command('GetItemRecommendations', 'client.interests.item_recommendations'),
    _command('GetSimilarUsers', 'client.interests.similar_users'),
    _command('GetItemSimilarUsers', 'client.interests.similar_users', note="with the item"),
    _name('commands.UserStatusInfo', 'UserStatusInfo', with_members=True),
    _name('commands.UserStatsInfo', 'UserStats'),
    *_members(
        'commands.UserStatsInfo',
        avg_speed='UserStats.avg_speed',
        uploads='UserStats.uploads',
        shared_file_count='UserStats.shared_files',
        shared_folder_count='UserStats.shared_folders',
    ),
    _name('commands.UserInfo', 'UserInfo'),
    *_members(
        'commands.UserInfo',
        description='UserInfo.description',
        picture='UserInfo.picture',
        has_slots_free='UserInfo.has_slots_free',
        upload_slots='UserInfo.upload_slots',
        queue_length='UserInfo.queue_size',
        upload_permissions='UserInfo.upload_permissions',
    ),
]

EVENT_NAMES: list[Replacement] = [
    _name('events.Event', 'events.Event'),
    _name('events.InternalEvent', note="the library does not use the events of the application"),
    _name('events.EventBus', 'events.Events', note="the client makes it", with_members=True),
    _name('events.build_message_map', 'client.raw.observe'),
    _name('events.on_message', 'client.raw.observe'),
    *_event(
        'SessionInitialized',
        'events.ClientStateChanged',
        note="to ClientState.READY",
        session='client.session',
    ),
    *_event(
        'SessionDestroyed',
        'events.ClientStateChanged',
        note="from ClientState.READY",
        raw=False,
        session='client.session',
    ),
    *_event('ServerReconnected', 'events.ClientStateChanged', note="to ClientState.READY", raw=False),
    *_event(
        'ConnectionStateChanged',
        'events.ClientStateChanged',
        note="only for the server, connections to users are internal",
        raw=False,
        connection=INTERNAL,
        state='events.ClientStateChanged.current',
        close_reason='events.ClientStateChanged.reason',
    ),
    *_event(
        'MessageReceived',
        'client.raw.observe',
        raw=False,
        message='RawMessage.message',
        connection='RawMessage.channel|RawMessage.username',
        raw_message="the received bytes are not available",
    ),
    *_event('PeerInitialized', note=INTERNAL, raw=False, connection=INTERNAL, requested=INTERNAL),
    *_event('AdminMessage', 'events.AdminMessageReceived', message='events.AdminMessageReceived.message'),
    *_event('Kicked', 'events.Kicked'),
    *_event('UserTracking', 'events.UserWatched', user='events.UserWatched.user'),
    *_event(
        'UserTrackingStateChanged',
        'events.UserWatched',
        'events.UserUnwatched',
        user='events.UserWatched.user',
        state='events.UserWatched|events.UserUnwatched',
    ),
    *_event(
        'UserTrackingFailed',
        'UserSnapshot.status',
        note="OFFLINE for a user that does not exist",
        username='UserSnapshot.name',
    ),
    *_event('UserUntracking', 'events.UserUnwatched', raw=False, user='events.UserUnwatched.user'),
    *_event(
        'UserStatusUpdate',
        'events.UserStatusChanged',
        before='events.UserStatusChanged.previous',
        current='events.UserStatusChanged.user',
    ),
    *_event(
        'UserStatsUpdate',
        'events.UserStatsUpdated',
        before="only what it is now is given",
        current='events.UserStatsUpdated.user',
    ),
    *_event(
        'UserInfoUpdate',
        'events.UserInfoReceived',
        before="the information of a user is not kept",
        current='events.UserInfoReceived.info',
    ),
    *_event(
        'UserInterests',
        'events.UserInterestsReceived',
        user='events.UserInterestsReceived.username',
        interests='UserInterests.liked',
        hated_interests='UserInterests.hated',
    ),
    *_event(
        'UserSharesReply',
        'client.users.browse',
        'events.RemoteSharesChanged',
        note="browse() returns the list, the event is for open_shares()",
        user='SharesListing.username',
        directories='SharesListing.directories',
        locked_directories='SharesListing.locked',
    ),
    *_event(
        'UserDirectory',
        'client.users.get_directory',
        note="get_directory() returns it",
        user="whom you asked it",
        directory='DirectoryListing.directory',
        directories='DirectoryListing.files',
    ),
    *_event('RoomList', 'events.RoomListUpdated', rooms='events.RoomListUpdated.rooms'),
    *_event(
        'RoomJoined',
        'events.RoomJoined',
        'events.RoomUserJoined',
        note="RoomUserJoined is for the other users",
        room='events.RoomJoined.room|events.RoomUserJoined.room',
        user='events.RoomUserJoined.user',
    ),
    *_event(
        'RoomLeft',
        'events.RoomLeft',
        'events.RoomUserLeft',
        note="RoomUserLeft is for the other users",
        room='events.RoomLeft.room|events.RoomUserLeft.room',
        user='events.RoomUserLeft.user',
    ),
    *_event('RoomMessage', 'events.RoomMessageReceived', message='events.RoomMessageReceived.text'),
    *_event(
        'PublicMessage',
        'events.PublicChatMessageReceived',
        room='events.PublicChatMessageReceived.room_name',
        user='events.PublicChatMessageReceived.user',
        message='events.PublicChatMessageReceived.text',
        timestamp="it was when the event was made",
    ),
    *_event(
        'RoomTickers',
        'events.RoomJoined',
        note="they are there when the room is joined",
        room='events.RoomJoined.room',
        tickers='RoomSnapshot.tickers',
    ),
    *_event(
        'RoomTickerAdded',
        'events.RoomTickerChanged',
        room='events.RoomTickerChanged.room',
        user='events.RoomTickerChanged.username',
        ticker='events.RoomTickerChanged.ticker',
    ),
    *_event(
        'RoomTickerRemoved',
        'events.RoomTickerChanged',
        note="ticker is None",
        room='events.RoomTickerChanged.room',
        user='events.RoomTickerChanged.username',
    ),
    *(
        replacement
        for old, new, note in (
            ('RoomMembershipGranted', 'events.RoomMembershipChanged', "granted is True"),
            ('RoomMembershipRevoked', 'events.RoomMembershipChanged', "granted is False"),
            ('RoomOperatorGranted', 'events.RoomOperatorChanged', "granted is True"),
            ('RoomOperatorRevoked', 'events.RoomOperatorChanged', "granted is False"),
        )
        for replacement in _event(old, new, note=note, room=f'{new}.room', member=f'{new}.username')
    ),
    *_event(
        'RoomMembers',
        'client.rooms.get',
        note="there is no event for the whole list",
        room='RoomSnapshot',
        members='RoomSnapshot.private_members',
    ),
    *_event(
        'RoomOperators',
        'client.rooms.get',
        note="there is no event for the whole list",
        room='RoomSnapshot',
        operators='RoomSnapshot.operators',
    ),
    *_event('PrivateMessage', 'events.PrivateMessageReceived', message='events.PrivateMessageReceived.text'),
    *_event('SearchRequestSent', 'events.SearchStarted', raw=False, query='events.SearchStarted.search'),
    *_event('SearchRequestRemoved', 'events.SearchFinished', raw=False, query='events.SearchFinished.search'),
    *_event(
        'SearchResult',
        'events.SearchResultReceived',
        raw=False,
        query='events.SearchResultReceived.search_id',
        result='events.SearchResultReceived.result',
    ),
    *_event(
        'SearchRequestReceived',
        'events.SearchRequestReceived',
        raw=False,
        username='events.SearchRequestReceived.username',
        query='events.SearchRequestReceived.query',
        result_count='events.SearchRequestReceived.result_count',
    ),
    *_event('SimilarUsers', 'events.SimilarUsersReceived', users='events.SimilarUsersReceived.users'),
    *_event(
        'ItemSimilarUsers',
        'events.SimilarUsersReceived',
        note="item is not None",
        item='events.SimilarUsersReceived.item',
        users='events.SimilarUsersReceived.users',
    ),
    *_event(
        'Recommendations',
        'events.RecommendationsReceived',
        recommendations='Recommendations.recommendations',
        unrecommendations='Recommendations.unrecommendations',
    ),
    *_event(
        'GlobalRecommendations',
        'events.RecommendationsReceived',
        note="is_global is True",
        recommendations='Recommendations.recommendations',
        unrecommendations='Recommendations.unrecommendations',
    ),
    *_event(
        'ItemRecommendations',
        'events.RecommendationsReceived',
        note="item is not None",
        item='events.RecommendationsReceived.item',
        recommendations='Recommendations.recommendations',
    ),
    *_event('PrivilegedUsers', 'client.session.privileged_users', users='client.session.privileged_users'),
    *_event('PrivilegedUserAdded', 'client.session.privileged_users', raw=False, user='UserSnapshot.privileged'),
    *_event('PrivilegesUpdate', 'events.PrivilegesChanged', time_left='events.PrivilegesChanged.time_left'),
    *_event('TransferAdded', 'events.TransferAdded', raw=False, transfer='events.TransferAdded.snapshot'),
    *_event('TransferRemoved', 'events.TransferRemoved', raw=False, transfer='events.TransferRemoved.snapshot'),
    *_event(
        'TransferProgress',
        'events.TransfersProgressed',
        'events.TransferStateChanged',
        note="another state has an event of its own",
        raw=False,
        updates='events.TransfersProgressed.updates',
    ),
    *_event(
        'ScanComplete',
        'events.ScanFinished',
        raw=False,
        folder_count='ShareStats.folders',
        file_count='ShareStats.files',
    ),
    *_event(
        'FriendListChanged',
        'events.FriendAdded',
        'events.FriendRemoved',
        raw=False,
        added='events.FriendAdded.user',
        removed='events.FriendRemoved.user',
    ),
    *_event(
        'BlockListChanged',
        'events.UserBlocked',
        'events.UserUnblocked',
        raw=False,
        changes='events.UserBlocked.user|events.UserUnblocked.user',
    ),
    *_event(
        'SharedDirectoryChange',
        'events.SharedDirectoryAdded',
        'events.SharedDirectoryUpdated',
        'events.SharedDirectoryRemoved',
        raw=False,
        shared_directory='events.SharedDirectoryAdded.snapshot',
    ),
]

ERROR_NAMES: list[Replacement] = [
    _name('exceptions.AioSlskException', 'errors.AioSlskError'),
    _name('exceptions.AuthenticationError', 'errors.AuthenticationError'),
    *_members(
        'exceptions.AuthenticationError',
        reason='errors.AuthenticationError.reason',
        message="it is the text of the error, str(error)",
    ),
    _name('exceptions.InvalidSessionError', 'errors.NotConnectedError', 'errors.ClientStoppedError'),
    _name('exceptions.NoSuchUserError', 'UserSnapshot.status', note="OFFLINE for a user that does not exist"),
    _name('exceptions.UnknownMessageError', 'protocol.errors.ProtocolError', with_members=True),
    _name('exceptions.MessageSerializationError', 'protocol.errors.ProtocolError'),
    _name('exceptions.MessageDeserializationError', 'protocol.errors.ProtocolError', with_members=True),
    _name('exceptions.FileError', 'errors.ShareError'),
    _name('exceptions.FileNotFoundError', 'client.shares.get_file', note="returns None"),
    _name('exceptions.FileNotSharedError', 'client.shares.get_file', note="returns None"),
    _name('exceptions.SharedDirectoryError', 'errors.ShareError'),
    _name('exceptions.TransferException', 'errors.TransferError'),
    _name('exceptions.TransferNotFoundError', 'errors.TransferRemovedError', note="find() returns None"),
    _name('exceptions.InvalidStateTransition', 'errors.InvalidTransferOperation', with_members=True),
    _name('exceptions.RequestPlaceFailedError', 'errors.PeerError', note="or a TimeoutError"),
    _name('exceptions.NetworkError', 'errors.NotConnectedError', 'errors.PeerError'),
    _name('exceptions.PeerConnectionError', 'errors.PeerError'),
    _name('exceptions.ConnectionFailedError', 'errors.NotConnectedError', 'errors.PeerError'),
    _name('exceptions.ListeningConnectionFailedError', 'errors.ListenError'),
    _name('exceptions.ConnectionReadError', 'errors.NotConnectedError', 'errors.PeerError'),
    _name('exceptions.ConnectionWriteError', 'errors.NotConnectedError', 'errors.PeerError'),
]

SETTING_NAMES: list[Replacement] = [
    _name('aioslsk.settings.Settings', 'config.Config', note="cannot be changed in place, see client.update_config()"),
    *(
        _name(f'aioslsk.settings.{old}', *(f'config.{name}' for name in new.split()))
        for old, new in (
            ('CredentialsSettings', 'Credentials'),
            ('UserInfoSettings', 'UserInfoConfig'),
            ('NetworkSettings', 'NetworkConfig'),
            ('ServerSettings', 'NetworkConfig'),
            ('ListeningSettings', 'NetworkConfig'),
            ('PeerSettings', 'NetworkConfig'),
            ('UpnpSettings', 'NetworkConfig'),
            ('ReconnectSettings', 'Reconnect'),
            ('NetworkLimitSettings', 'LimitsConfig'),
            ('SearchSettings', 'SearchConfig'),
            ('SearchReceiveSettings', 'SearchConfig'),
            ('SearchSendSettings', 'SearchConfig'),
            ('WishlistSettingEntry', 'WishlistEntry'),
            ('SharesSettings', 'SharesConfig DownloadConfig'),
            ('SharedDirectorySettingEntry', 'SharedDirectoryConfig'),
            ('UsersSettings', 'UsersConfig'),
            ('RoomsSettings', 'RoomsConfig'),
            ('InterestsSettings', 'InterestsConfig'),
            ('TransfersSettings', 'TransferConfig'),
            ('TransferLimitSettings', 'TransferConfig'),
        )
    ),
    _name('aioslsk.settings.DebugSettings', note="only for finding faults in version 1"),
    _name('aioslsk.settings.translate_blocked_users', note=INTERNAL),
    _name('settings.credentials.username', 'config.credentials.username'),
    _name('settings.credentials.password', 'config.credentials.password'),
    _name('settings.credentials.info.description', 'config.info.description'),
    _name('settings.credentials.info.picture', 'config.info.picture'),
    _name('settings.network.server.hostname', 'config.network.server_host'),
    _name('settings.network.server.port', 'config.network.server_port'),
    _name('settings.network.server.reconnect.auto', 'config.network.reconnect.enabled', note="on by default"),
    _name(
        'settings.network.server.reconnect.timeout',
        'config.network.reconnect.initial_delay',
        note="doubles with each attempt that fails",
    ),
    _name('settings.network.listening.error_mode', 'config.network.listen_error_mode'),
    _name('settings.network.listening.port', 'config.network.listening_port', note="None instead of 0 for none"),
    _name(
        'settings.network.listening.obfuscated_port',
        'config.network.obfuscated_port',
        note="None instead of 0 for none",
    ),
    _name('settings.network.peer.obfuscate', 'config.network.obfuscate'),
    _name('settings.network.peer.connect_mode', 'config.network.connect_mode'),
    _name('settings.network.upnp.enabled', 'config.network.upnp'),
    _name('settings.network.upnp.lease_duration', note="the library decides it"),
    _name('settings.network.upnp.check_interval', note="the library decides it"),
    _name('settings.network.upnp.search_timeout', note="the library decides it"),
    _name('settings.network.limits.upload_speed_kbps', 'config.network.limits.upload_kbps'),
    _name('settings.network.limits.download_speed_kbps', 'config.network.limits.download_kbps'),
    _name('settings.searches.receive.max_results', 'config.search.max_results'),
    _name('settings.searches.max_results', 'config.search.max_results', note="an older name"),
    _name(
        'settings.searches.receive.store_amount',
        'events.SearchRequestReceived',
        note="the searches of others are not kept, there is an event for each",
    ),
    _name(
        'settings.searches.send.store_results',
        'config.search.max_kept_results',
        note="results are always kept, up to this many for each search",
    ),
    _name(
        'settings.searches.send.request_timeout',
        'client.search.start',
        note="give the timeout to start()",
    ),
    _name(
        'settings.searches.send.wishlist_request_timeout',
        note="a search of the wishlist ends when the next round begins",
    ),
    _name('settings.searches.wishlist', 'config.search.wishlist', 'client.search.wishlist'),
    _name('settings.shares.scan_on_start', 'config.shares.scan_on_start'),
    _name('settings.shares.download', 'config.transfers.download.directory', note="has no default"),
    _name(
        'settings.shares.directories',
        'config.shares.directories',
        'client.shares.add_directory',
        note="share_mode is access",
    ),
    _name('settings.users.friends', 'config.users.friends', 'client.users.add_friend', 'client.users.remove_friend'),
    _name('settings.users.blocked', 'config.users.blocked', 'client.users.block', 'client.users.unblock'),
    _name(
        'settings.rooms.auto_join',
        'config.rooms.auto_join',
        note="a list of rooms, empty joins none. Before 1.7.5 version 1 did the opposite of this setting",
    ),
    _name('settings.rooms.favorites', 'config.rooms.auto_join', 'client.rooms.set_auto_join'),
    _name(
        'settings.rooms.private_room_invites',
        'client.rooms.set_private_room_invites',
        note="not a setting, tell it after the client has started",
    ),
    _name('settings.interests.liked', 'config.interests.liked', 'client.interests.add'),
    _name('settings.interests.hated', 'config.interests.hated', 'client.interests.add_hated'),
    _name('settings.transfers.limits.upload_slots', 'config.transfers.upload_slots'),
    _name('settings.transfers.report_interval', 'config.transfers.progress_interval'),
    _name('settings.debug.search_for_parent', note="only for finding faults in version 1"),
    _name('settings.debug.ip_overrides', note="only for finding faults in version 1"),
    _name('settings.debug.log_connection_count', note="only for finding faults in version 1"),
]

TYPE_NAMES: list[Replacement] = [
    _name('session.Session', 'Session'),
    *_members(
        'session.Session',
        user='Session.username|Session.status',
        privileges_time_left='Session.check_privileges|events.PrivilegesChanged.time_left',
        privileged='Session.check_privileges|events.PrivilegesChanged.time_left',
        logged_in_at='events.ClientStateChanged',
    ),
    *_without('session.Session', INTERNAL, 'client_version greeting ip_address minor_version'),
    _name('user.model.User', 'UserSnapshot', note="cannot be changed, and has only what the library needs itself"),
    *_members(
        'user.model.User',
        name='UserSnapshot.name',
        status='UserSnapshot.status',
        privileged='UserSnapshot.privileged',
        avg_speed='UserStats.avg_speed',
        uploads='UserStats.uploads',
        shared_file_count='UserStats.shared_files',
        shared_folder_count='UserStats.shared_folders',
        description='client.users.get_info|UserInfo.description',
        picture='client.users.get_info|UserInfo.picture',
        has_slots_free='client.users.get_info|UserInfo.has_slots_free',
        upload_slots='client.users.get_info|UserInfo.upload_slots',
        queue_length='client.users.get_info|UserInfo.queue_size',
        upload_permissions='client.users.get_info|UserInfo.upload_permissions',
        country='RoomMember.country',
        slots_free='RoomMember.slots_free',
        interests='client.users.get_interests|UserInterests.liked',
        hated_interests='client.users.get_interests|UserInterests.hated',
    ),
    *_without('user.model.User', INTERNAL, 'clear clear_all update_from_user_stats'),
    _name('user.model.UserStatus', 'UserStatus', note="None instead of UNKNOWN", with_members=True),
    _name('user.model.UploadPermissions', 'UploadPermission', note="None instead of UNKNOWN"),
    *_members(
        'user.model.UploadPermissions',
        UNKNOWN="None is used instead",
        NOONE='UploadPermission.NO_ONE',
        EVERYONE='UploadPermission.EVERYONE',
        USER_LIST='UploadPermission.USERS_IN_LIST',
        PERMITTED_LIST='UploadPermission.PERMITTED_LIST',
    ),
    _name('user.model.BlockingFlag', 'BlockFlag'),
    *_members(
        'user.model.BlockingFlag',
        NONE='BlockFlag.NONE',
        PRIVATE_MESSAGES='BlockFlag.MESSAGES',
        ROOM_MESSAGES='BlockFlag.ROOMS',
        IGNORE='BlockFlag.MESSAGES|BlockFlag.ROOMS',
        SEARCHES='BlockFlag.SHARES',
        SHARES='BlockFlag.SHARES',
        UPLOADS='BlockFlag.UPLOADS',
        INFO="everybody can ask for our information",
        ALL='BlockFlag.ALL',
    ),
    _name('user.model.TrackingFlag', 'UserSnapshot.watched', 'UserSnapshot.friend', with_members=True),
    _name('user.model.TrackingState', 'Watch.active', with_members=True),
    _name('user.model.ChatMessage', 'events.PrivateMessageReceived'),
    *_members(
        'user.model.ChatMessage',
        id="the library answers the server itself",
        timestamp='events.PrivateMessageReceived.timestamp',
        user='events.PrivateMessageReceived.username',
        message='events.PrivateMessageReceived.text',
        is_direct="the timestamp tells when it was sent",
        is_server_message='events.PrivateMessageReceived.from_server',
        is_admin='events.PrivateMessageReceived.from_server',
    ),
    _name('room.model.Room', 'RoomSnapshot', note="cannot be changed"),
    *_members(
        'room.model.Room',
        name='RoomSnapshot.name',
        private='RoomSnapshot.private',
        users='RoomSnapshot.members|client.rooms.members',
        joined='RoomSnapshot.joined',
        user_count='RoomSnapshot.user_count',
        tickers='RoomSnapshot.tickers',
        members='RoomSnapshot.private_members',
        owner='RoomSnapshot.owner',
        operators='RoomSnapshot.operators',
    ),
    *_without('room.model.Room', INTERNAL, 'add_user remove_user'),
    _name('room.model.RoomMessage', 'events.RoomMessageReceived'),
    *_members(
        'room.model.RoomMessage',
        timestamp='events.RoomMessageReceived.timestamp',
        user='events.RoomMessageReceived.user',
        message='events.RoomMessageReceived.text',
        room='events.RoomMessageReceived.room',
    ),
    _name('search.model.SearchRequest', 'Search'),
    *_members(
        'search.model.SearchRequest',
        ticket='Search.id',
        query='Search.query',
        search_type='Search.kind',
        room='Search.room',
        username='Search.username',
        results='Search.results',
        started='Search.started_at',
        timer="give the timeout to start()",
    ),
    _name('search.model.SearchResult', 'SearchResult'),
    *_members(
        'search.model.SearchResult',
        ticket='events.SearchResultReceived.search_id',
        username='SearchResult.username',
        has_free_slots='SearchResult.has_free_slots',
        avg_speed='SearchResult.average_speed',
        queue_size='SearchResult.queue_size',
        shared_items='SearchResult.files',
        locked_results='SearchResult.locked',
    ),
    _name('search.model.SearchType', 'SearchKind', note="GLOBAL instead of NETWORK", with_members=True),
    _name('search.model.ReceivedSearch', 'events.SearchRequestReceived', with_members=True),
    _name('search.model.SearchQuery', 'client.shares.search', note="takes the text", with_members=True),
    _name('shares.model.DirectoryShareMode', 'ShareAccess', with_members=True),
    _name('shares.model.SharedDirectory', 'SharedDirectorySnapshot', note="cannot be changed"),
    *_members(
        'shares.model.SharedDirectory',
        directory='SharedDirectorySnapshot.path',
        absolute_path='SharedDirectorySnapshot.path',
        alias='SharedDirectorySnapshot.alias',
        share_mode='SharedDirectorySnapshot.access',
        users='SharedDirectorySnapshot.users',
        items='client.shares.list_directory|SharedDirectorySnapshot.files',
        get_remote_path='SharedDirectorySnapshot.alias',
        get_item_by_remote_path='client.shares.get_file',
        get_items_for_directory='client.shares.list_directory',
    ),
    *_without('shares.model.SharedDirectory', "compare the paths", 'is_child_of is_parent_of'),
    _name('shares.model.SharedItem', 'SharedFile', note="cannot be changed"),
    *_members(
        'shares.model.SharedItem',
        shared_directory='SharedFile.share_id',
        subdir='SharedFile.local_path',
        filename='SharedFile.local_path',
        modified='SharedFile.modified',
        attributes='SharedFile.attributes',
        get_absolute_path='SharedFile.local_path',
        get_remote_path='SharedFile.remote_path',
        get_remote_directory_path='SharedFile.remote_path',
        get_remote_directory_path_parts='SharedFile.remote_path',
        get_query_path='SharedFile.remote_path',
    ),
    *(
        _name(f'{name}Cache', 'config.data_dir', note=NO_CACHE, with_members=True)
        for name in (
            'shares.cache.Shares',
            'shares.cache.SharesNull',
            'shares.cache.SharesShelve',
            'transfer.cache.Transfer',
            'transfer.cache.TransferNull',
            'transfer.cache.TransferShelve',
        )
    ),
    _name('naming.NamingStrategy', 'hooks.DestinationPolicy', with_members=True),
    _name(
        'naming.DefaultNamingStrategy',
        'config.transfers.download.layout',
        note="'', which is the default",
        with_members=True,
    ),
    _name('naming.KeepDirectoryStrategy', 'config.transfers.download.layout', note="'{parent}'", with_members=True),
    _name(
        'naming.NumberDuplicateStrategy',
        'config.transfers.download.on_exists',
        note="OnExists.RENAME, which is the default",
        with_members=True,
    ),
    _name('naming.DuplicateNamingStrategy', 'config.transfers.download.on_exists', with_members=True),
    _name('naming.chain_strategies', 'hooks.DestinationPolicy'),
]

TRANSFER_TYPE_NAMES: list[Replacement] = [
    _name('transfer.model.Transfer', 'Transfer', 'TransferSnapshot', note="what it is now is in snapshot()"),
    *_members(
        'transfer.model.Transfer',
        state='Transfer.state',
        direction='Transfer.direction',
        username='Transfer.username',
        remote_path='Transfer.remote_path',
        local_path='TransferSnapshot.local_path|TransferSnapshot.destination|Transfer.set_destination',
        filesize='TransferSnapshot.size',
        bytes_transfered='TransferSnapshot.bytes_transferred',
        bytes_transferred='TransferSnapshot.bytes_transferred',
        remotely_queued='QueueInfo.where',
        queue_denied_reason='QueueInfo.remote_reason|QueueWait.TEMPORARILY_REFUSED',
        last_queue_denied="when the user refused the file is not kept",
        place_in_queue='QueueInfo.position',
        fail_reason='FailureInfo.reason|FailureInfo.remote_reason',
        abort_reason='FailureInfo.reason',
        queue_attempts='RetryInfo.attempts',
        upload_request_attempts='RetryInfo.attempts',
        last_queue_attempt='RetryInfo.next_attempt_at',
        last_upload_request_attempt='RetryInfo.next_attempt_at',
        start_time='TransferSnapshot.started_at',
        complete_time='TransferSnapshot.finished_at',
        get_speed='TransferSnapshot.speed',
        progress_snapshot='Transfer.snapshot',
        take_progress_snapshot='Transfer.snapshot',
        is_upload='Transfer.direction',
        is_download='Transfer.direction',
        is_finalized='Transfer.state',
        is_processing='Transfer.state',
        is_transferring='Transfer.state',
        is_transfered='TransferSnapshot.bytes_transferred|TransferSnapshot.size',
        state_listeners='events.TransferStateChanged',
        transition='Transfer.pause|Transfer.resume|Transfer.restart|Transfer.abort',
    ),
    *_without(
        'transfer.model.Transfer',
        INTERNAL,
        'add_speed_log_entry cancel_tasks get_tasks increase_queue_attempts increase_upload_request_attempt '
        'reset_local_vars reset_progress_vars reset_queue_attempts reset_queue_vars reset_time_vars '
        'reset_upload_request_attempts set_complete_time set_start_time',
    ),
    _name('transfer.model.TransferDirection', 'TransferDirection', with_members=True),
    _name('transfer.model.TransferProgressSnapshot', 'TransferSnapshot'),
    *_members(
        'transfer.model.TransferProgressSnapshot',
        state='TransferSnapshot.state',
        bytes_transfered='TransferSnapshot.bytes_transferred',
        bytes_transferred='TransferSnapshot.bytes_transferred',
        speed='TransferSnapshot.speed',
        start_time='TransferSnapshot.started_at',
        complete_time='TransferSnapshot.finished_at',
        fail_reason='FailureInfo.reason|FailureInfo.remote_reason',
        abort_reason='FailureInfo.reason',
        queue_denied_reason='QueueInfo.remote_reason|QueueWait.TEMPORARILY_REFUSED',
    ),
    _name('transfer.model.FailReason', 'TransferFailure', 'hooks.RejectReason', with_members=True),
    *_members(
        'transfer.model.FailReason',
        PENDING_SHUTDOWN='QueueWait.TEMPORARILY_REFUSED',
        TOO_MANY_FILES='QueueWait.TEMPORARILY_REFUSED|hooks.RejectReason.TOO_MANY_FILES',
        TOO_MANY_MEGABYTES='QueueWait.TEMPORARILY_REFUSED|hooks.RejectReason.TOO_MANY_MEGABYTES',
    ),
    _name('transfer.model.AbortReason', 'TransferFailure', with_members=True),
    _name('transfer.state.TransferState', 'TransferState', note="is an enum, see the states"),
    *_members(
        'transfer.state.TransferState',
        UNSET="does not exist",
        VIRGIN='TransferState.QUEUED|TransferState.PAUSED',
        QUEUED='TransferState.QUEUED',
        INITIALIZING='TransferState.CONNECTING',
        INCOMPLETE='TransferState.QUEUED|TransferSnapshot.retry',
        DOWNLOADING='TransferState.TRANSFERRING',
        UPLOADING='TransferState.TRANSFERRING',
        COMPLETE='TransferState.COMPLETE',
        FAILED='TransferState.FAILED',
        ABORTED='TransferState.ABORTED',
        PAUSED='TransferState.PAUSED',
        State='TransferState',
        VALUE='Transfer.state',
        queue='Transfer.resume|Transfer.restart',
        pause='Transfer.pause',
        abort='Transfer.abort',
        transfer='Transfer',
    ),
    *_without(
        'transfer.state.TransferState',
        INTERNAL,
        'complete fail incomplete init_from_state initialize start_transferring',
    ),
    *(
        _name(f'transfer.state.{name}State', 'TransferState', note="is an enum", with_members=True)
        for name in (
            'Virgin',
            'Queued',
            'Initializing',
            'Incomplete',
            'Downloading',
            'Uploading',
            'Complete',
            'Failed',
            'Aborted',
            'Paused',
        )
    ),
    _name('transfer.state.TransferStateListener', 'events.TransferStateChanged', with_members=True),
    _name('transfer.interface.UploadInfoProvider', 'TransferStats', with_members=True),
]

NAMES: tuple[Replacement, ...] = (
    *CLIENT_NAMES,
    *NETWORK_NAMES,
    *MANAGER_NAMES,
    *SHARES_NAMES,
    *TRANSFER_NAMES,
    *COMMAND_NAMES,
    *EVENT_NAMES,
    *ERROR_NAMES,
    *SETTING_NAMES,
    *TYPE_NAMES,
    *TRANSFER_TYPE_NAMES,
)
"""Every public name of version 1"""


def _by_name(names: Iterable[Replacement]) -> dict[str, Replacement]:
    return {name.old: name for name in names}


BY_NAME: dict[str, Replacement] = _by_name(NAMES)


def find(old: str) -> Replacement | None:
    """What replaces a name of version 1, ``None`` when it is not one. A member
    of a class can be covered by the class
    """
    if (found := BY_NAME.get(old)) is not None:
        return found

    owner, _, _ = old.rpartition('.')
    parent = BY_NAME.get(owner)
    return parent if parent is not None and parent.with_members else None
