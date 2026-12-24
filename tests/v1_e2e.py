"""The end-to-end tests of version 1, and the tests that do the same now

The names are the ones of version 1.7.4, by the file that they were in. What is
behind a name is a test of this version, as pytest calls it. Where there is a
text with it, that says what is different
"""

from __future__ import annotations

CLIENT: str = 'tests/e2e/test_client_'
UNIT: str = 'tests/unit/'

LIFECYCLE: str = f'{CLIENT}lifecycle.py::'
SOCIAL: str = f'{CLIENT}social.py::'
SHARES: str = f'{CLIENT}shares.py::'
DOWNLOADS: str = f'{CLIENT}downloads.py::'
UPLOADS: str = f'{CLIENT}uploads.py::'
STOPPED: str = f'{CLIENT}stopped_transfers.py::'
TRANSPORT: str = f'{CLIENT}transport.py::'
DISTRIBUTED: str = f'{CLIENT}distributed.py::TestDistributed::'
EXAMPLES: str = 'tests/e2e/test_docs.py::test_an_example'
SEARCH: str = f'{UNIT}core/search/test_service.py::'

RESUMED_BY_THE_USER: str = (
    "a transfer that was stopped does not go on by itself when the reason is gone, whoever wants the file asks again"
)

ROOMS: str = f'{SOCIAL}TestRooms::'
INTERESTS: str = f'{SOCIAL}TestInterests::'

TESTS: dict[str, dict[str, tuple[str, ...]]] = {
    'test_e2e_client.py': {
        'test_start_stop_explicit': (
            f'{LIFECYCLE}TestStart::test_the_states_on_the_way_up_and_down',
            f'{LIFECYCLE}TestReconnect::test_connect_and_login_lead_out_of_disconnected',
        ),
        'test_start_login_stop_explicit': (f'{LIFECYCLE}TestStart::test_the_server_knows_us_after_the_start',),
        'test_start_login_stop_contextManager': (f'{LIFECYCLE}TestStart::test_async_with_starts_and_stops',),
    },
    'test_e2e_distributed.py': {
        'test_level1_user': (f'{DISTRIBUTED}test_a_child_of_a_root',),
        'test_level2_user': (f'{DISTRIBUTED}test_a_search_reaches_every_level',),
        'test_level2_sendSearchRequest': (f'{DISTRIBUTED}test_a_search_reaches_every_level',),
        'test_parent_disconnect': (f'{DISTRIBUTED}test_the_parent_stops',),
        'test_child_disconnect': (f'{DISTRIBUTED}test_a_child_stops',),
    },
    'test_e2e_network.py': {
        'test_create_peer_connection_direct': (f'{TRANSPORT}TestDirectConnections::test_connecting_directly',),
        'test_create_peer_connection_indirect': (
            f'{TRANSPORT}TestIndirectConnections::test_connecting_through_the_server',
        ),
    },
    'test_e2e_peer.py': {
        'test_get_shares': (f'{SHARES}TestAnswering::test_browsing',),
        'test_get_user_info': (f'{SOCIAL}TestWatching::test_the_info_of_a_user_comes_from_the_user',),
        'test_get_directory': (f'{SHARES}TestAnswering::test_browsing',),
        'test_get_directory_respectsShareMode': (
            f'{SHARES}TestScanning::test_what_others_see',
            f'{UNIT}core/shares/test_replies.py::TestShares::test_who_sees_what',
        ),
        'test_get_shares_withNonUTF8Filename': (f'{STOPPED}test_a_name_that_is_not_text_is_not_shared',),
    },
    'test_e2e_search.py': {
        'test_search_without_timeout': (
            f'{SHARES}TestAnswering::test_searching',
            f'{EXAMPLES}[search-collect]',
        ),
        'test_search_with_timeout': (f'{EXAMPLES}[search-stream]',),
        'test_search_wishlist_without_timeout': (f'{SHARES}TestAnswering::test_the_wishlist',),
        'test_search_wishlist_with_server_timeout': (
            f'{SEARCH}TestWishlist::test_a_round_ends_the_one_before',
            f'{EXAMPLES}[wishlist]',
        ),
        'test_search_wishlist_with_custom_timeout': (f'{SEARCH}TestWishlist::test_a_round_ends_the_one_before',),
    },
    'test_e2e_server.py': {
        'test_add_remove_interest': (f'{INTERESTS}test_interests_are_told_to_the_server',),
        'test_add_remove_hated_interest': (f'{INTERESTS}test_interests_are_told_to_the_server',),
        'test_get_user_interests': (f'{INTERESTS}test_the_interests_of_a_user_are_returned',),
        'test_get_item_similar_users': (f'{INTERESTS}test_recommendations_and_similar_users',),
        'test_get_similar_users': (f'{INTERESTS}test_recommendations_and_similar_users',),
        'test_get_item_recommendations': (f'{INTERESTS}test_recommendations_and_similar_users',),
        'test_get_global_recommendations': (f'{INTERESTS}test_recommendations_and_similar_users',),
        'test_get_recommendations': (f'{INTERESTS}test_recommendations_and_similar_users',),
        'test_set_get_user_status': (
            'tests/e2e/test_client_session.py::TestStatus::test_others_and_we_ourselves_see_it',
            f'{SOCIAL}TestWatching::test_the_status_and_stats_can_be_asked_for',
        ),
        'test_join_public_room': (
            f'{ROOMS}test_joining_and_leaving',
            f'{ROOMS}test_other_users_come_and_go',
        ),
        'test_join_private_room': (f'{ROOMS}test_private_rooms',),
        'test_private_room_grant_membership': (f'{ROOMS}test_private_rooms',),
        'test_private_room_revoke_membership': (f'{ROOMS}test_private_rooms',),
        'test_private_room_grant_operator': (f'{ROOMS}test_private_rooms',),
        'test_private_room_revoke_operator': (f'{ROOMS}test_giving_up_what_we_are_in_a_private_room',),
        'test_private_room_drop_membership': (f'{ROOMS}test_giving_up_what_we_are_in_a_private_room',),
        'test_private_room_drop_ownership': (f'{ROOMS}test_giving_up_what_we_are_in_a_private_room',),
        'test_set_room_ticker': (f'{ROOMS}test_messages_and_tickers',),
    },
    'test_e2e_transfer.py': {
        'test_transfer_happyFlow': (
            f'{EXAMPLES}[version-2]',
            f'{UPLOADS}test_a_file_goes_from_one_client_to_the_other',
        ),
        'test_transfer_events': (
            f'{DOWNLOADS}TestDownload::test_the_events_tell_the_story',
            f'{UPLOADS}test_a_file_goes_from_one_client_to_the_other',
        ),
        'test_transfer_queueCompleteDownload': (
            f'{DOWNLOADS}TestDownload::test_a_restart_downloads_the_file_again',
            f'{UPLOADS}test_a_complete_file_can_be_asked_for_again',
        ),
        'test_transfer_retryAfterDisconnect': (f'{DOWNLOADS}TestDownload::test_a_cut_connection_is_resumed',),
        'test_transfer_pauseAndResumeDownload': (f'{UPLOADS}test_a_download_goes_on_where_it_stopped',),
        'test_transfer_pauseAndResumeUpload': (f'{STOPPED}test_an_upload_that_we_stop',),
        'test_transfer_abortDownload': (f'{STOPPED}test_a_download_that_is_aborted',),
        'test_transfer_queueAbortedDownload': (f'{STOPPED}test_a_download_that_is_aborted',),
        'test_transfer_abortUpload': (f'{STOPPED}test_an_upload_that_we_stop',),
        'test_transfer_queueAbortedUpload': (f'{STOPPED}test_an_upload_that_we_stop',),
        'test_transfer_removeDownload': (f'{STOPPED}test_a_download_that_is_removed',),
        'test_transfer_requeueWhenUserComesOnline': (f'{STOPPED}test_a_user_who_goes_and_comes_back',),
        'test_transfer_blockedUser': (f'{UPLOADS}test_a_user_who_is_blocked_is_refused',),
        'test_transfer_blockDuringDownload': (f'{STOPPED}test_a_user_who_is_blocked_and_unblocked',),
        'test_transfer_unblockDownloadingUser': (f'{STOPPED}test_a_user_who_is_blocked_and_unblocked',),
        'test_transfer_unshareReshareFile': (
            f'{STOPPED}test_a_file_that_is_not_shared_any_more_and_shared_again',
        ),
    },
}
DIFFERENT: dict[str, str] = {
    'test_start_stop_explicit': "start() logs in as well, connecting without that is connect()",
    'test_transfer_pauseAndResumeUpload': "an upload that was paused is not resumed, only the user can ask again",
    'test_transfer_queueAbortedUpload': RESUMED_BY_THE_USER,
    'test_transfer_unblockDownloadingUser': RESUMED_BY_THE_USER,
    'test_transfer_unshareReshareFile': RESUMED_BY_THE_USER,
    'test_search_wishlist_with_custom_timeout': "there is no timeout of our own, a round ends when the next begins",
    'test_get_shares_withNonUTF8Filename': "the whole list is compared",
}
"""Tests of version 1 for something that this version does in another way"""
