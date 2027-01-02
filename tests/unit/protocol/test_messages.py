import logging

from aioslsk.protocol.primitives import (
    calc_md5,
    MessageDataclass,
    DirectoryData,
    FileData,
    Attribute,
    AttributeTranslationTableEntry,
    PotentialParent,
    Recommendation,
    SimilarUser,
    RoomTicker,
    SearchCorrelation,
    DistributedNode,
    DistributedPathEntry,
    RoomInfo,
    UserStats,
    uint32,
)
from aioslsk.protocol.messages import (
    RoomAdded,
    GetChildRooms,
    GetTemporaryChildRooms,
    CreateRoom,
    RegisterAccount,
    GetRoomInfo,
    JoinRoomByName,
    DeprecatedRoomTicker,
    UploadSlotsFull,
    PlaceInQueueRequest,
    PlaceInQueueReply,
    RoomUsers,
    GetDistributedNodes,
    DeprecatedGetItemRecommendations,
    DistributedDistributeInterval,
    FileSearchRoom,
    GetInterests,
    IgnoreUser,
    JoinRoom,
    UnignoreUser,
    InitDistributedConnection,
    SearchRoutingMode,
    RoomNotFound,
    PeerChatMessage,
    DeprecatedPeerTransferRequest,
    PeerUnsupportedProtocol,
    PeerSearchRequest,
    PeerRoomInvitation,
    PeerCancelTransfer,
    PeerTransferCancelled,
    PeerMoveDownloadToTop,
    DeprecatedPeerUploadFailed,
    DeprecatedPeerPlaceInQueueRequest,
    DeprecatedPeerPlaceInQueueReply,
    DistributedDirectMessage,
    DistributedDeliveryReport,
    DistributedBroadcast,
    RoomRemoved,
    AcceptChildren,
    AddInterest,
    AddHatedInterest,
    AddPrivilegedUser,
    AddUser,
    AdminMessage,
    BanUser,
    BranchLevel,
    BranchRoot,
    CannotConnect,
    CannotCreateRoom,
    PrivateChatMessageAck,
    DisablePublicChat,
    EmbeddedDistributedMessage,
    EnablePublicChat,
    LeaveRoom,
    PrivateChatMessageUsers,
    PrivateChatMessage,
    PublicChatMessage,
    RoomChatMessage,
    RoomSearch,
    RoomTickerAdded,
    RoomTickerRemoved,
    RoomTickers,
    SetRoomTicker,
    UserJoinedRoom,
    UserLeftRoom,
    CheckPrivileges,
    ChildDepth,
    ConnectToPeer,
    DistributedAliveInterval,
    DistributedApplicationMessage,
    DistributedBranchLevel,
    DistributedBranchRoot,
    DistributedChildDepth,
    DistributedMessage,
    DistributedPing,
    DistributedSearchRequest,
    DistributedServerSearchRequest,
    ExactFileSearch,
    ExcludedSearchPhrases,
    ExecuteCommand,
    FileSearch,
    GetSearchCorrelations,
    GetGlobalRecommendations,
    GetItemRecommendations,
    GetItemSimilarUsers,
    GetPeerAddress,
    GetRecommendations,
    GetSimilarUsers,
    GetUserInterests,
    GetUserPrivileges,
    GetUserStats,
    GetUserStatus,
    GetUserList,
    GiveUserPrivileges,
    Kicked,
    Login,
    MinParentsInCache,
    NewPassword,
    ParentInactivityTimeout,
    ParentIP,
    ParentMinSpeed,
    ParentSpeedRatio,
    PeerDirectoryContentsReply,
    PeerDirectoryContentsRequest,
    PeerInit,
    PeerInitializationMessage,
    PeerMessage,
    PeerPierceFirewall,
    PeerPlaceInQueueReply,
    PeerPlaceInQueueRequest,
    PeerSearchReply,
    PeerSharesReply,
    PeerSharesRequest,
    PeerTransferQueue,
    PeerTransferQueueFailed,
    PeerTransferReply,
    PeerTransferRequest,
    PeerUploadFailed,
    PeerUploadOffer,
    PeerUploadPlaceholder,
    PeerUploadQueueNotification,
    PeerUserInfoReply,
    PeerUserInfoRequest,
    Ping,
    PotentialParents,
    PrivateRoomMembershipGranted,
    PrivateRoomGrantOperator,
    PrivateRoomGrantMembership,
    PrivateRoomDropMembership,
    PrivateRoomDropOwnership,
    PrivateRoomDropOperator,
    PrivateRoomTransferOwnership,
    PrivateRoomOperatorGranted,
    PrivateRoomOperatorRevoked,
    PrivateRoomOperators,
    PrivateRoomMembershipRevoked,
    PrivateRoomRevokeOperator,
    PrivateRoomRevokeMembership,
    PrivateRoomMembers,
    PrivilegedUsers,
    PrivilegesNotification,
    PrivilegesNotificationAck,
    DeliveryReport,
    DeprecatedCannotCreateRoom,
    Flood,
    RemoveHatedInterest,
    RemoveInterest,
    RemoveUser,
    ResetDistributed,
    RoomList,
    ServerInactivityTimeout,
    SendConnectTicket,
    SendDownloadSpeed,
    SendUploadSpeed,
    ServerMessage,
    SerializedDistributedMessage,
    SetListenPort,
    SetStatus,
    SharedFoldersFiles,
    ToggleParentSearch,
    TogglePrivateRoomInvites,
    TunneledMessage,
    UserSearch,
    WishlistInterval,
    WishlistSearch,
)

import pytest
import zlib
from aioslsk.exceptions import UnknownMessageError


# The underlying zlib library changed in Python 3.14 and onward for Windows to
# zlib-ng (https://github.com/python/cpython/issues/91349). This causes
# different compression output on different platform.
# If in the future zlib-ng should be used for platforms other than Windows these
# tests should continue to work

IS_ZLIB_NG = zlib.ZLIB_VERSION.endswith('zlib-ng')


class TestMessageDeserializers:
    def test_whenDeserializeServerRequest_shouldDeserialize(self):
        data = bytes.fromhex('0400000020000000')
        message = ServerMessage.deserialize_request(data)
        assert isinstance(message, Ping.Request)

    def test_whenDeserializeServerResponse_shouldDeserialize(self):
        data = bytes.fromhex('080000005c000000e8030000')
        message = ServerMessage.deserialize_response(data)
        assert isinstance(message, CheckPrivileges.Response)

    def test_whenDeserializePeerInitializationRequest_shouldDeserialize(self):
        data = bytes.fromhex('0500000000e8030000')
        message = PeerInitializationMessage.deserialize_request(data)
        assert isinstance(message, PeerPierceFirewall.Request)

    def test_whenDeserializePeerRequest_shouldDeserialize(self):
        data = bytes.fromhex('040000000f000000')
        message = PeerMessage.deserialize_request(data)
        assert isinstance(message, PeerUserInfoRequest.Request)

    def test_whenDeserializeDistributedRequest_shouldDeserialize(self):
        data = bytes.fromhex('050000000405000000')
        message = DistributedMessage.deserialize_request(data)
        assert isinstance(message, DistributedBranchLevel.Request)

    @pytest.mark.parametrize(
        'message',
        [
            PeerSharesReply.Request(directories=[]),
            PeerSearchReply.Request('user0', 1, [], True, 1, 1),
            PeerDirectoryContentsReply.Request(1, 'directory', []),
        ],
    )
    def test_whenDeserializePeerRequest_decompressedTooLarge_shouldRaise(
        self, message: MessageDataclass, monkeypatch: pytest.MonkeyPatch
    ):
        data = message.serialize()
        size = len(message.serialize(compress=False)) - 8

        monkeypatch.setattr('aioslsk.protocol.primitives.MAX_DECOMPRESSED_SIZE', size)
        assert PeerMessage.deserialize_request(data).serialize() == data

        monkeypatch.setattr('aioslsk.protocol.primitives.MAX_DECOMPRESSED_SIZE', size - 1)
        with pytest.raises(ValueError):
            PeerMessage.deserialize_request(data)

    def test_whenDeserializeServerRequest_unknownMessageId_shouldRaise(self):
        data = bytes.fromhex('04000000ff000000')
        with pytest.raises(UnknownMessageError):
            ServerMessage.deserialize_request(data)

    def test_whenDeserializeServerResponse_unknownMessageId_shouldRaise(self):
        data = bytes.fromhex('08000000ff000000e8030000')
        with pytest.raises(UnknownMessageError):
            ServerMessage.deserialize_response(data)

    def test_whenDeserializePeerInitializationRequest_unknownMessageId_shouldRaise(self):
        data = bytes.fromhex('05000000ffe8030000')
        with pytest.raises(UnknownMessageError):
            PeerInitializationMessage.deserialize_request(data)

    def test_whenDeserializePeerRequest_unknownMessageId_shouldRaise(self):
        data = bytes.fromhex('04000000ff000000')
        with pytest.raises(UnknownMessageError):
            PeerMessage.deserialize_request(data)

    def test_whenDeserializeDistributedRequest_unknownMessageId_shouldRaise(self):
        data = bytes.fromhex('05000000ff05000000')
        with pytest.raises(UnknownMessageError):
            DistributedMessage.deserialize_request(data)


class TestLogin:
    def test_Login_Request_serialize(self):
        message = Login.Request(
            username='Test',
            password='Test1234',
            client_version=10,
            md5hash=calc_md5('Test' + 'Test1234'),
            minor_version=123,
        )
        data = bytes.fromhex(
            '440000000100000004000000546573740800000054657374313233340a0000002000000032366330666134666430386237653233316237316532643434343034373236367b000000'
        )
        assert message.serialize() == data

    def test_Login_Request_deserialize(self):
        message = Login.Request(
            username='Test',
            password='Test1234',
            client_version=10,
            md5hash=calc_md5('Test' + 'Test1234'),
            minor_version=123,
        )
        data = bytes.fromhex(
            '440000000100000004000000546573740800000054657374313233340a0000002000000032366330666134666430386237653233316237316532643434343034373236367b000000'
        )
        assert Login.Request.deserialize(0, data) == message

    def test_Login_Response_serialize_successful(self):
        message = Login.Response(
            success=True, greeting="Hello", ip='1.2.3.4', md5hash=calc_md5('Test1234'), is_supporter=True
        )
        data = bytes.fromhex(
            '3700000001000000010500000048656c6c6f0403020120000000326339333431636134636633643837623965346562393035643661336563343501'
        )
        assert message.serialize() == data

    def test_Login_Response_serialize_unsuccessful(self):
        message = Login.Response(success=False, reason="INVALIDPASS")
        assert message.serialize() == bytes.fromhex("1400000001000000000b000000494e56414c494450415353")

    def test_Login_Response_deserialize_successful(self):
        message = Login.Response(
            success=True, greeting="Hello", ip='1.2.3.4', md5hash=calc_md5('Test1234'), is_supporter=True
        )
        data = bytes.fromhex(
            '3700000001000000010500000048656c6c6f0403020120000000326339333431636134636633643837623965346562393035643661336563343501'
        )
        assert Login.Response.deserialize(0, data) == message

    def test_Login_Response_deserialize_withoutSupporter(self):
        message = Login.Response(success=True, greeting="Hello", ip='1.2.3.4', md5hash=calc_md5('Test1234'))
        data = bytes.fromhex(
            '3600000001000000010500000048656c6c6f04030201200000003263393334316361346366336438376239653465623930356436613365633435'
        )
        assert Login.Response.deserialize(0, data) == message
        assert message.is_supporter is None

    def test_Login_Response_deserialize_unsuccessful(self):
        data = bytes.fromhex("1400000001000000000b000000494e56414c494450415353")
        message = Login.Response.deserialize(0, data)
        assert message == Login.Response(success=False, reason="INVALIDPASS")

    def test_Login_Request_repr_omitsPasswordAndHash(self, caplog):
        password = 'Test1234'
        digest = calc_md5('Test' + password)
        message = Login.Request(
            username='Test',
            password=password,
            client_version=10,
            md5hash=digest,
            minor_version=123,
        )

        assert password not in repr(message)
        assert digest not in repr(message)
        assert "username='Test'" in repr(message)
        assert message.password == password
        assert message.md5hash == digest
        assert message != Login.Request(
            username='Test',
            password='other-password',
            client_version=10,
            md5hash=digest,
            minor_version=123,
        )
        assert password.encode('utf-8') in message.serialize()
        assert Login.Request.deserialize(0, message.serialize()) == message

        logger = logging.getLogger('aioslsk.network.connection')
        previous_level = logger.level
        logger.setLevel(logging.DEBUG)
        try:
            with caplog.at_level(logging.DEBUG, logger=logger.name):
                logger.debug('send message : %s', message)
                logger.warning('connection is closing, skipping handling message : %s', message)
                logger.warning('not sending message, connection is closing / closed : %s', message)
                logger.error('failed to serialize message : %s', message)
        finally:
            logger.setLevel(previous_level)

        assert password not in caplog.text
        assert digest not in caplog.text

    def test_Login_Response_repr_omitsPasswordHash(self):
        digest = calc_md5('Test1234')
        message = Login.Response(success=True, greeting='Hello', ip='1.2.3.4', md5hash=digest, is_supporter=True)

        assert digest not in repr(message)
        assert 'Hello' in repr(message)
        assert message.md5hash == digest
        assert Login.Response.deserialize(0, message.serialize()) == message

        failed = Login.Response(success=False, reason='INVALIDPASS')
        assert 'INVALIDPASS' in repr(failed)


class TestSetListenPort:
    def test_SetListenPort_Request_serialize_withoutObfuscatedPorts(self):
        message = SetListenPort.Request(1234)
        data = bytes.fromhex('0800000002000000d2040000')
        assert message.serialize() == data

    def test_SetListenPort_Request_deserialize_withoutObfuscatedPorts(self):
        message = SetListenPort.Request(1234)
        data = bytes.fromhex('0800000002000000d2040000')
        assert SetListenPort.Request.deserialize(0, data) == message

    def test_SetListenPort_Request_serialize_withObfuscatedPort(self):
        message = SetListenPort.Request(1234, obfuscated_port_amount=1, obfuscated_port=1235)
        data = bytes.fromhex('1000000002000000d204000001000000d3040000')
        assert message.serialize() == data

    def test_SetListenPort_Request_deserialize_withObfuscatedPorts(self):
        message = SetListenPort.Request(1234, obfuscated_port_amount=1, obfuscated_port=1235)
        data = bytes.fromhex('1000000002000000d204000001000000d3040000')
        assert SetListenPort.Request.deserialize(0, data) == message


class TestGetPeerAddress:
    def test_GetPeerAddress_Request_serialize(self):
        message = GetPeerAddress.Request('user0')
        data = bytes.fromhex('0d00000003000000050000007573657230')
        assert message.serialize() == data

    def test_GetPeerAddress_Request_deserialize(self):
        message = GetPeerAddress.Request('user0')
        data = bytes.fromhex('0d00000003000000050000007573657230')
        assert GetPeerAddress.Request.deserialize(0, data) == message

    # Response
    def test_GetPeerAddress_Response_serialize_withoutObfuscatedPorts(self):
        message = GetPeerAddress.Response(username='user0', ip='1.2.3.4', port=1234)
        data = bytes.fromhex('150000000300000005000000757365723004030201d2040000')
        assert message.serialize() == data

    def test_GetPeerAddress_Response_deserialize_withoutObfuscatedPorts(self):
        message = GetPeerAddress.Response(username='user0', ip='1.2.3.4', port=1234)
        data = bytes.fromhex('150000000300000005000000757365723004030201d2040000')
        assert GetPeerAddress.Response.deserialize(0, data) == message

    def test_GetPeerAddress_Response_serialize_withObfuscatedPorts(self):
        message = GetPeerAddress.Response(
            username='user0', ip='1.2.3.4', port=1234, obfuscated_port_amount=1, obfuscated_port=1235
        )
        data = bytes.fromhex('1b0000000300000005000000757365723004030201d204000001000000d304')
        assert message.serialize() == data

    def test_GetPeerAddress_Response_deserialize_withObfuscatedPorts(self):
        message = GetPeerAddress.Response(
            username='user0', ip='1.2.3.4', port=1234, obfuscated_port_amount=1, obfuscated_port=1235
        )
        data = bytes.fromhex('1b0000000300000005000000757365723004030201d204000001000000d304')
        assert GetPeerAddress.Response.deserialize(0, data) == message


class TestAddUser:
    def test_AddUser_Request_serialize(self):
        message = AddUser.Request('user0')
        data = bytes.fromhex('0d00000005000000050000007573657230')
        assert message.serialize() == data

    def test_AddUser_Request_deserialize(self):
        message = AddUser.Request('user0')
        data = bytes.fromhex('0d00000005000000050000007573657230')
        assert AddUser.Request.deserialize(0, data) == message

    # Response
    def test_AddUser_Response_serialize_existsWithoutCountryCode(self):
        message = AddUser.Response(
            username='user0',
            exists=True,
            status=1,
            user_stats=UserStats(avg_speed=100, uploads=1000, shared_file_count=10000, shared_folder_count=100000),
        )
        data = bytes.fromhex('2600000005000000050000007573657230010100000064000000e80300000000000010270000a0860100')
        assert message.serialize() == data

    def test_AddUser_Response_deserialize_existsWithoutCountryCode(self):
        message = AddUser.Response(
            username='user0',
            exists=True,
            status=1,
            user_stats=UserStats(avg_speed=100, uploads=1000, shared_file_count=10000, shared_folder_count=100000),
        )
        data = bytes.fromhex('2600000005000000050000007573657230010100000064000000e80300000000000010270000a0860100')
        assert AddUser.Response.deserialize(0, data) == message

    def test_AddUser_Response_serialize_existsWithCountryCode(self):
        message = AddUser.Response(
            username='user0',
            exists=True,
            status=1,
            user_stats=UserStats(avg_speed=100, uploads=1000, shared_file_count=10000, shared_folder_count=100000),
            country_code='DE',
        )
        data = bytes.fromhex(
            '2c00000005000000050000007573657230010100000064000000e80300000000000010270000a0860100020000004445'
        )
        assert message.serialize() == data

    def test_AddUser_Response_deserialize_existsWithCountryCode(self):
        message = AddUser.Response(
            username='user0',
            exists=True,
            status=1,
            user_stats=UserStats(avg_speed=100, uploads=1000, shared_file_count=10000, shared_folder_count=100000),
            country_code='DE',
        )
        data = bytes.fromhex(
            '2c00000005000000050000007573657230010100000064000000e80300000000000010270000a0860100020000004445'
        )
        assert AddUser.Response.deserialize(0, data) == message


class TestRemoveUser:
    def test_RemoveUser_Request_serialize(self):
        message = RemoveUser.Request('user0')
        data = bytes.fromhex('0d00000006000000050000007573657230')
        assert message.serialize() == data

    def test_RemoveUser_Request_deserialize(self):
        message = RemoveUser.Request('user0')
        data = bytes.fromhex('0d00000006000000050000007573657230')
        assert RemoveUser.Request.deserialize(0, data) == message


class TestGetUserStatus:
    def test_GetUserStatus_Request_serialize(self):
        message = GetUserStatus.Request('user0')
        data = bytes.fromhex('0d00000007000000050000007573657230')
        assert message.serialize() == data

    def test_GetUserStatus_Request_deserialize(self):
        message = GetUserStatus.Request('user0')
        data = bytes.fromhex('0d00000007000000050000007573657230')
        assert GetUserStatus.Request.deserialize(0, data) == message

    def test_GetUserStatus_Response_serialize(self):
        message = GetUserStatus.Response(username='user0', status=2, privileged=True)
        data = bytes.fromhex('12000000070000000500000075736572300200000001')
        assert message.serialize() == data

    def test_GetUserStatus_Response_deserialize(self):
        message = GetUserStatus.Response(username='user0', status=2, privileged=True)
        data = bytes.fromhex('12000000070000000500000075736572300200000001')
        assert GetUserStatus.Response.deserialize(0, data) == message


class TestIgnoreUser:
    def test_IgnoreUser_Request_serialize(self):
        message = IgnoreUser.Request(username='user0')
        data = bytes.fromhex('0d0000000b000000050000007573657230')
        assert message.serialize() == data

    def test_IgnoreUser_Request_deserialize(self):
        message = IgnoreUser.Request(username='user0')
        data = bytes.fromhex('0d0000000b000000050000007573657230')
        assert IgnoreUser.Request.deserialize(0, data) == message

    def test_IgnoreUser_Response_serialize(self):
        message = IgnoreUser.Response(username='user0')
        data = bytes.fromhex('0d0000000b000000050000007573657230')
        assert message.serialize() == data

    def test_IgnoreUser_Response_deserialize(self):
        message = IgnoreUser.Response(username='user0')
        data = bytes.fromhex('0d0000000b000000050000007573657230')
        assert IgnoreUser.Response.deserialize(0, data) == message


class TestUnignoreUser:
    def test_UnignoreUser_Request_serialize(self):
        message = UnignoreUser.Request(username='user0')
        data = bytes.fromhex('0d0000000c000000050000007573657230')
        assert message.serialize() == data

    def test_UnignoreUser_Request_deserialize(self):
        message = UnignoreUser.Request(username='user0')
        data = bytes.fromhex('0d0000000c000000050000007573657230')
        assert UnignoreUser.Request.deserialize(0, data) == message

    def test_UnignoreUser_Response_serialize(self):
        message = UnignoreUser.Response(username='user0')
        data = bytes.fromhex('0d0000000c000000050000007573657230')
        assert message.serialize() == data

    def test_UnignoreUser_Response_deserialize(self):
        message = UnignoreUser.Response(username='user0')
        data = bytes.fromhex('0d0000000c000000050000007573657230')
        assert UnignoreUser.Response.deserialize(0, data) == message


class TestRoomChatMessage:
    def test_RoomChatMessage_Request_serialize(self):
        message = RoomChatMessage.Request(room='room0', message="Hello")
        data = bytes.fromhex('160000000d00000005000000726f6f6d300500000048656c6c6f')
        assert message.serialize() == data

    def test_RoomChatMessage_Request_deserialize(self):
        message = RoomChatMessage.Request(room='room0', message="Hello")
        data = bytes.fromhex('160000000d00000005000000726f6f6d300500000048656c6c6f')
        assert RoomChatMessage.Request.deserialize(0, data) == message

    def test_RoomChatMessage_Response_serialize(self):
        message = RoomChatMessage.Response(room='room0', username='user0', message="Hello")
        data = bytes.fromhex('1f0000000d00000005000000726f6f6d300500000075736572300500000048656c6c6f')
        assert message.serialize() == data

    def test_RoomChatMessage_Response_deserialize(self):
        message = RoomChatMessage.Response(room='room0', username='user0', message="Hello")
        data = bytes.fromhex('1f0000000d00000005000000726f6f6d300500000075736572300500000048656c6c6f')
        assert RoomChatMessage.Response.deserialize(0, data) == message


class TestJoinRoom:
    def test_JoinRoom_Request_serialize(self):
        message = JoinRoom.Request(room='room0')
        data = bytes.fromhex('110000000e00000005000000726f6f6d3000000000')
        assert message.serialize() == data

    def test_JoinRoom_Request_deserialize(self):
        message = JoinRoom.Request(room='room0')
        data = bytes.fromhex('110000000e00000005000000726f6f6d3000000000')
        assert JoinRoom.Request.deserialize(0, data) == message

    def test_JoinRoom_Request_serialize_private(self):
        message = JoinRoom.Request(room='room0', is_private=1)
        data = bytes.fromhex('110000000e00000005000000726f6f6d3001000000')
        assert message.serialize() == data

    def test_JoinRoom_Request_deserialize_private(self):
        message = JoinRoom.Request(room='room0', is_private=1)
        data = bytes.fromhex('110000000e00000005000000726f6f6d3001000000')
        assert JoinRoom.Request.deserialize(0, data) == message

    def test_JoinRoom_Response_serialize(self):
        message = JoinRoom.Response(
            room='room0',
            users=['user0', 'user1'],
            users_status=[1, 2],
            users_stats=[
                UserStats(avg_speed=1000, uploads=10000, shared_file_count=1000, shared_folder_count=100),
                UserStats(avg_speed=2000, uploads=20000, shared_file_count=2000, shared_folder_count=200),
            ],
            users_slots_free=[0, 1],
            users_countries=['DE', 'BE'],
        )
        data = bytes.fromhex(
            '770000000e00000005000000726f6f6d300200000005000000757365723005000000757365723102000000010000000200000002000000e80300001027000000000000e803000064000000d0070000204e000000000000d0070000c800000002000000000000000100000002000000020000004445020000004245'
        )
        assert message.serialize() == data

    def test_JoinRoom_Response_deserialize(self):
        message = JoinRoom.Response(
            room='room0',
            users=['user0', 'user1'],
            users_status=[1, 2],
            users_stats=[
                UserStats(avg_speed=1000, uploads=10000, shared_file_count=1000, shared_folder_count=100),
                UserStats(avg_speed=2000, uploads=20000, shared_file_count=2000, shared_folder_count=200),
            ],
            users_slots_free=[0, 1],
            users_countries=['DE', 'BE'],
        )
        data = bytes.fromhex(
            '770000000e00000005000000726f6f6d300200000005000000757365723005000000757365723102000000010000000200000002000000e80300001027000000000000e803000064000000d0070000204e000000000000d0070000c800000002000000000000000100000002000000020000004445020000004245'
        )
        assert JoinRoom.Response.deserialize(0, data) == message

    def test_JoinRoom_Response_serialize_private(self):
        message = JoinRoom.Response(
            room='room0',
            users=['user0', 'user1'],
            users_status=[1, 2],
            users_stats=[
                UserStats(avg_speed=1000, uploads=10000, shared_file_count=1000, shared_folder_count=100),
                UserStats(avg_speed=2000, uploads=20000, shared_file_count=2000, shared_folder_count=200),
            ],
            users_slots_free=[0, 1],
            users_countries=['DE', 'BE'],
            owner='user0',
            operators=['user1'],
        )
        data = bytes.fromhex(
            '8d0000000e00000005000000726f6f6d300200000005000000757365723005000000757365723102000000010000000200000002000000e80300001027000000000000e803000064000000d0070000204e000000000000d0070000c80000000200000000000000010000000200000002000000444502000000424505000000757365723001000000050000007573657231'
        )
        assert message.serialize() == data

    def test_JoinRoom_Response_deserialize_private(self):
        message = JoinRoom.Response(
            room='room0',
            users=['user0', 'user1'],
            users_status=[1, 2],
            users_stats=[
                UserStats(avg_speed=1000, uploads=10000, shared_file_count=1000, shared_folder_count=100),
                UserStats(avg_speed=2000, uploads=20000, shared_file_count=2000, shared_folder_count=200),
            ],
            users_slots_free=[0, 1],
            users_countries=['DE', 'BE'],
            owner='user0',
            operators=['user1'],
        )
        data = bytes.fromhex(
            '8d0000000e00000005000000726f6f6d300200000005000000757365723005000000757365723102000000010000000200000002000000e80300001027000000000000e803000064000000d0070000204e000000000000d0070000c80000000200000000000000010000000200000002000000444502000000424505000000757365723001000000050000007573657231'
        )
        assert JoinRoom.Response.deserialize(0, data) == message


class TestLeaveRoom:
    def test_LeaveRoom_Request_serialize(self):
        message = LeaveRoom.Request('room0')
        data = bytes.fromhex('0d0000000f00000005000000726f6f6d30')
        assert message.serialize() == data

    def test_LeaveRoom_Request_deserialize(self):
        message = LeaveRoom.Request('room0')
        data = bytes.fromhex('0d0000000f00000005000000726f6f6d30')
        assert LeaveRoom.Request.deserialize(0, data) == message

    def test_LeaveRoom_Response_serialize(self):
        message = LeaveRoom.Response('room0')
        data = bytes.fromhex('0d0000000f00000005000000726f6f6d30')
        assert message.serialize() == data

    def test_LeaveRoom_Response_deserialize(self):
        message = LeaveRoom.Response('room0')
        data = bytes.fromhex('0d0000000f00000005000000726f6f6d30')
        assert LeaveRoom.Response.deserialize(0, data) == message


class TestUserJoinedRoom:
    def test_UserJoinedRoom_Response_serialize(self):
        message = UserJoinedRoom.Response(
            room='room0',
            username='user0',
            status=1,
            user_stats=UserStats(avg_speed=1000, uploads=10000, shared_file_count=1000, shared_folder_count=1000),
            slots_free=5,
            country_code='DE',
        )
        data = bytes.fromhex(
            '380000001000000005000000726f6f6d3005000000757365723001000000e80300001027000000000000e8030000e803000005000000020000004445'
        )
        assert message.serialize() == data

    def test_UserJoinedRoom_Response_deserialize(self):
        message = UserJoinedRoom.Response(
            room='room0',
            username='user0',
            status=1,
            user_stats=UserStats(avg_speed=1000, uploads=10000, shared_file_count=1000, shared_folder_count=1000),
            slots_free=5,
            country_code='DE',
        )
        data = bytes.fromhex(
            '380000001000000005000000726f6f6d3005000000757365723001000000e80300001027000000000000e8030000e803000005000000020000004445'
        )
        assert UserJoinedRoom.Response.deserialize(0, data) == message


class TestUserLeftRoom:
    def test_UserLeftRoom_Response_serialize(self):
        message = UserLeftRoom.Response('room0', 'user0')
        data = bytes.fromhex('160000001100000005000000726f6f6d30050000007573657230')
        assert message.serialize() == data

    def test_UserLeftRoom_Response_deserialize(self):
        message = UserLeftRoom.Response('room0', 'user0')
        data = bytes.fromhex('160000001100000005000000726f6f6d30050000007573657230')
        assert UserLeftRoom.Response.deserialize(0, data) == message


class TestConnectToPeer:
    def test_ConnectToPeer_Request_serialize(self):
        message = ConnectToPeer.Request(ticket=1234, username='user0', typ='P')
        data = bytes.fromhex('1600000012000000d20400000500000075736572300100000050')
        assert message.serialize() == data

    def test_ConnectToPeer_Request_deserialize(self):
        message = ConnectToPeer.Request(ticket=1234, username='user0', typ='P')
        data = bytes.fromhex('1600000012000000d20400000500000075736572300100000050')
        assert ConnectToPeer.Request.deserialize(0, data) == message

    def test_ConnectToPeer_Response_serialize_withoutObfuscatedPort(self):
        message = ConnectToPeer.Response(
            username='user0', typ='P', ip='1.2.3.4', port=1234, ticket=1000, privileged=True
        )
        data = bytes.fromhex('1f00000012000000050000007573657230010000005004030201d2040000e803000001')
        assert message.serialize() == data

    def test_ConnectToPeer_Response_deserialize_withoutObfuscatedPort(self):
        message = ConnectToPeer.Response(
            username='user0', typ='P', ip='1.2.3.4', port=1234, ticket=1000, privileged=True
        )
        data = bytes.fromhex('1f00000012000000050000007573657230010000005004030201d2040000e803000001')
        assert ConnectToPeer.Response.deserialize(0, data) == message

    def test_ConnectToPeer_Response_serialize_emptyObfuscatedPort(self):
        message = ConnectToPeer.Response(
            username='user0',
            typ='P',
            ip='1.2.3.4',
            port=1234,
            ticket=1000,
            privileged=True,
            obfuscated_port_amount=0,
            obfuscated_port=0,
        )
        data = bytes.fromhex('2700000012000000050000007573657230010000005004030201d2040000e8030000010000000000000000')
        assert message.serialize() == data

    def test_ConnectToPeer_Response_deserialize_emptyObfuscatedPort(self):
        message = ConnectToPeer.Response(
            username='user0',
            typ='P',
            ip='1.2.3.4',
            port=1234,
            ticket=1000,
            privileged=True,
            obfuscated_port_amount=0,
            obfuscated_port=0,
        )
        data = bytes.fromhex('2700000012000000050000007573657230010000005004030201d2040000e8030000010000000000000000')
        assert ConnectToPeer.Response.deserialize(0, data) == message

    def test_ConnectToPeer_Response_serialize_withObfuscatedPort(self):
        message = ConnectToPeer.Response(
            username='user0',
            typ='P',
            ip='1.2.3.4',
            port=1234,
            ticket=1000,
            privileged=True,
            obfuscated_port_amount=1,
            obfuscated_port=1235,
        )
        data = bytes.fromhex('2700000012000000050000007573657230010000005004030201d2040000e80300000101000000d3040000')
        assert message.serialize() == data

    def test_ConnectToPeer_Response_deserialize_withObfuscatedPort(self):
        message = ConnectToPeer.Response(
            username='user0',
            typ='P',
            ip='1.2.3.4',
            port=1234,
            ticket=1000,
            privileged=True,
            obfuscated_port_amount=1,
            obfuscated_port=1235,
        )
        data = bytes.fromhex('2700000012000000050000007573657230010000005004030201d2040000e80300000101000000d3040000')
        assert ConnectToPeer.Response.deserialize(0, data) == message


class TestPrivateChatMessage:
    def test_PrivateChatMessage_Request_serialize(self):
        message = PrivateChatMessage.Request(username='user0', message='Hello')
        data = bytes.fromhex('16000000160000000500000075736572300500000048656c6c6f')
        assert message.serialize() == data

    def test_PrivateChatMessage_Request_deserialize(self):
        message = PrivateChatMessage.Request(username='user0', message='Hello')
        data = bytes.fromhex('16000000160000000500000075736572300500000048656c6c6f')
        assert PrivateChatMessage.Request.deserialize(0, data) == message

    def test_PrivateChatMessage_Response_serialize_withoutIsAdmin(self):
        message = PrivateChatMessage.Response(
            chat_id=123456, timestamp=1666606341, username='user0', message='Hello', is_direct=None
        )
        data = bytes.fromhex('1e0000001600000040e20100056556630500000075736572300500000048656c6c6f')
        assert message.serialize() == data

    def test_PrivateChatMessage_Response_deserialize_withoutIsAdmin(self):
        # is_direct has default of false
        message = PrivateChatMessage.Response(
            chat_id=123456, timestamp=1666606341, username='user0', message='Hello', is_direct=False
        )
        data = bytes.fromhex('1e0000001600000040e20100056556630500000075736572300500000048656c6c6f')
        assert PrivateChatMessage.Response.deserialize(0, data) == message

    def test_PrivateChatMessage_Response_serialize_withIsAdmin(self):
        message = PrivateChatMessage.Response(
            chat_id=123456, timestamp=1666606341, username='user0', message='Hello', is_direct=True
        )
        data = bytes.fromhex('1f0000001600000040e20100056556630500000075736572300500000048656c6c6f01')
        assert message.serialize() == data

    def test_PrivateChatMessage_Response_deserialize_withIsAdmin(self):
        message = PrivateChatMessage.Response(
            chat_id=123456, timestamp=1666606341, username='user0', message='Hello', is_direct=True
        )
        data = bytes.fromhex('1f0000001600000040e20100056556630500000075736572300500000048656c6c6f01')
        assert PrivateChatMessage.Response.deserialize(0, data) == message


class TestPrivateChatMessageAck:
    def test_PrivateChatMessageAck_Request_serialize(self):
        message = PrivateChatMessageAck.Request(1234)
        data = bytes.fromhex('0800000017000000d2040000')
        assert message.serialize() == data

    def test_PrivateChatMessageAck_Request_deserialize(self):
        message = PrivateChatMessageAck.Request(1234)
        data = bytes.fromhex('0800000017000000d2040000')
        assert PrivateChatMessageAck.Request.deserialize(0, data) == message


class TestFileSearchRoom:
    def test_FileSearchRoom_Request_serialize(self):
        message = FileSearchRoom.Request(ticket=1234, room_id=1, query='Query')
        data = bytes.fromhex('1500000019000000d204000001000000050000005175657279')
        assert message.serialize() == data

    def test_FileSearchRoom_Request_deserialize(self):
        message = FileSearchRoom.Request(ticket=1234, room_id=1, query='Query')
        data = bytes.fromhex('1500000019000000d204000001000000050000005175657279')
        assert FileSearchRoom.Request.deserialize(0, data) == message


class TestFileSearch:
    def test_FileSearch_Request_serialize(self):
        message = FileSearch.Request(ticket=1234, query="Query")
        data = bytes.fromhex('110000001a000000d2040000050000005175657279')
        assert message.serialize() == data

    def test_FileSearch_Request_deserialize(self):
        message = FileSearch.Request(ticket=1234, query="Query")
        data = bytes.fromhex('110000001a000000d2040000050000005175657279')
        assert FileSearch.Request.deserialize(0, data) == message

    def test_FileSearch_Response_serialize(self):
        message = FileSearch.Response(username='user0', ticket=1234, query="Query")
        data = bytes.fromhex('1a0000001a000000050000007573657230d2040000050000005175657279')
        assert message.serialize() == data

    def test_FileSearch_Response_deserialize(self):
        message = FileSearch.Response(username='user0', ticket=1234, query="Query")
        data = bytes.fromhex('1a0000001a000000050000007573657230d2040000050000005175657279')
        assert FileSearch.Response.deserialize(0, data) == message


class TestSendConnectTicket:
    def test_SendConnectTicket_Request_serialize(self):
        message = SendConnectTicket.Request(username='user0', ticket=1234)
        data = bytes.fromhex('1100000021000000050000007573657230d2040000')
        assert message.serialize() == data

    def test_SendConnectTicket_Request_deserialize(self):
        message = SendConnectTicket.Request(username='user0', ticket=1234)
        data = bytes.fromhex('1100000021000000050000007573657230d2040000')
        assert SendConnectTicket.Request.deserialize(0, data) == message

    def test_SendConnectTicket_Response_serialize(self):
        message = SendConnectTicket.Response(username='user0', ticket=1234)
        data = bytes.fromhex('1100000021000000050000007573657230d2040000')
        assert message.serialize() == data

    def test_SendConnectTicket_Response_deserialize(self):
        message = SendConnectTicket.Response(username='user0', ticket=1234)
        data = bytes.fromhex('1100000021000000050000007573657230d2040000')
        assert SendConnectTicket.Response.deserialize(0, data) == message


class TestSetStatus:
    def test_SetStatus_Request_serialize(self):
        message = SetStatus.Request(2)
        data = bytes.fromhex('080000001c00000002000000')
        assert message.serialize() == data

    def test_SetStatus_Request_deserialize(self):
        message = SetStatus.Request(2)
        data = bytes.fromhex('080000001c00000002000000')
        assert SetStatus.Request.deserialize(0, data) == message


class TestPing:
    def test_Ping_Request_serialize(self):
        message = Ping.Request()
        data = bytes.fromhex('0400000020000000')
        assert message.serialize() == data

    def test_Ping_Request_deserialize(self):
        message = Ping.Request()
        data = bytes.fromhex('0400000020000000')
        assert Ping.Request.deserialize(0, data) == message

    def test_Ping_Response_serialize(self):
        message = Ping.Response()
        data = bytes.fromhex('0400000020000000')
        assert message.serialize() == data

    def test_Ping_Response_deserialize(self):
        message = Ping.Response()
        data = bytes.fromhex('0400000020000000')
        assert Ping.Response.deserialize(0, data) == message


class TestSendDownloadSpeed:
    def test_SendDownloadSpeed_Request_serialize(self):
        message = SendDownloadSpeed.Request('user0', 123)
        data = bytes.fromhex('11000000220000000500000075736572307b000000')
        assert message.serialize() == data

    def test_SendDownloadSpeed_Request_deserialize(self):
        message = SendDownloadSpeed.Request('user0', 123)
        data = bytes.fromhex('11000000220000000500000075736572307b000000')
        assert SendDownloadSpeed.Request.deserialize(0, data) == message


class TestSharedFoldersFiles:
    def test_SharedFoldersFiles_Request_serialize(self):
        message = SharedFoldersFiles.Request(shared_folder_count=1000, shared_file_count=10000)
        data = bytes.fromhex('0c00000023000000e803000010270000')
        assert message.serialize() == data

    def test_SharedFoldersFiles_Request_deserialize(self):
        message = SharedFoldersFiles.Request(shared_folder_count=1000, shared_file_count=10000)
        data = bytes.fromhex('0c00000023000000e803000010270000')
        assert SharedFoldersFiles.Request.deserialize(0, data) == message


class TestGetUserStats:
    def test_GetUserStats_Request_serialize(self):
        message = GetUserStats.Request('user0')
        data = bytes.fromhex('0d00000024000000050000007573657230')
        assert message.serialize() == data

    def test_GetUserStats_Request_deserialize(self):
        message = GetUserStats.Request('user0')
        data = bytes.fromhex('0d00000024000000050000007573657230')
        assert GetUserStats.Request.deserialize(0, data) == message

    def test_GetUserStats_Response_serialize(self):
        message = GetUserStats.Response(
            username='user0',
            user_stats=UserStats(avg_speed=100000, uploads=1000000, shared_file_count=10000, shared_folder_count=1000),
        )
        data = bytes.fromhex('2100000024000000050000007573657230a086010040420f000000000010270000e8030000')
        assert message.serialize() == data

    def test_GetUserStats_Response_deserialize(self):
        message = GetUserStats.Response(
            username='user0',
            user_stats=UserStats(avg_speed=100000, uploads=1000000, shared_file_count=10000, shared_folder_count=1000),
        )
        data = bytes.fromhex('2100000024000000050000007573657230a086010040420f000000000010270000e8030000')
        assert GetUserStats.Response.deserialize(0, data) == message


class TestKicked:
    def test_Kicked_Response_serialize(self):
        message = Kicked.Response()
        data = bytes.fromhex('0400000029000000')
        assert message.serialize() == data

    def test_Kicked_Response_deserialize(self):
        message = Kicked.Response()
        data = bytes.fromhex('0400000029000000')
        assert Kicked.Response.deserialize(0, data) == message


class TestUserSearch:
    def test_UserSearch_Request_serialize(self):
        message = UserSearch.Request(username='user0', ticket=1234, query="Query")
        data = bytes.fromhex('1a0000002a000000050000007573657230d2040000050000005175657279')
        assert message.serialize() == data

    def test_UserSearch_Request_deserialize(self):
        message = UserSearch.Request(username='user0', ticket=1234, query="Query")
        data = bytes.fromhex('1a0000002a000000050000007573657230d2040000050000005175657279')
        assert UserSearch.Request.deserialize(0, data) == message


class TestRoomAdded:
    def test_RoomAdded_Response_serialize(self):
        message = RoomAdded.Response()
        data = bytes.fromhex('040000003e000000')
        assert message.serialize() == data

    def test_RoomAdded_Response_deserialize(self):
        message = RoomAdded.Response()
        data = bytes.fromhex('040000003e000000')
        assert ServerMessage.deserialize_response(data) == message


class TestRoomRemoved:
    def test_RoomRemoved_Response_serialize(self):
        message = RoomRemoved.Response()
        data = bytes.fromhex('040000003f000000')
        assert message.serialize() == data

    def test_RoomRemoved_Response_deserialize(self):
        message = RoomRemoved.Response()
        data = bytes.fromhex('040000003f000000')
        assert ServerMessage.deserialize_response(data) == message


class TestRoomList:
    def test_RoomList_Request_serialize(self):
        message = RoomList.Request()
        data = bytes.fromhex('0400000040000000')
        assert message.serialize() == data

    def test_RoomList_Request_deserialize(self):
        message = RoomList.Request()
        data = bytes.fromhex('0400000040000000')
        assert RoomList.Request.deserialize(0, data) == message

    def test_RoomList_Response_serialize(self):
        message = RoomList.Response(
            rooms=['room0', 'room1'],
            rooms_user_count=[5, 6],
            rooms_private_owned=['room2'],
            rooms_private_owned_user_count=[1],
            rooms_private=['room3'],
            rooms_private_user_count=[2],
            rooms_private_operated=['room3'],
        )
        data = bytes.fromhex(
            '5d000000400000000200000005000000726f6f6d3005000000726f6f6d310200000005000000060000000100000005000000726f6f6d3201000000010000000100000005000000726f6f6d3301000000020000000100000005000000726f6f6d33'
        )
        assert message.serialize() == data

    def test_RoomList_Response_deserialize(self):
        message = RoomList.Response(
            rooms=['room0', 'room1'],
            rooms_user_count=[5, 6],
            rooms_private_owned=['room2'],
            rooms_private_owned_user_count=[1],
            rooms_private=['room3'],
            rooms_private_user_count=[2],
            rooms_private_operated=['room3'],
        )
        data = bytes.fromhex(
            '5d000000400000000200000005000000726f6f6d3005000000726f6f6d310200000005000000060000000100000005000000726f6f6d3201000000010000000100000005000000726f6f6d3301000000020000000100000005000000726f6f6d33'
        )
        assert RoomList.Response.deserialize(0, data) == message


class TestExactFileSearch:
    def test_ExactFileSearch_Request_serialize(self):
        message = ExactFileSearch.Request(
            ticket=1234,
            filename='myfile.mp3',
            pathname='mypath',
            filesize=0x1122334455667788,
            checksum=0x11223344,
            firewalled=True,
        )
        data = bytes.fromhex(
            '2d00000041000000d20400000a0000006d7966696c652e6d7033060000006d797061746888776655443322114433221101'
        )
        assert message.serialize() == data

    def test_ExactFileSearch_Request_deserialize(self):
        message = ExactFileSearch.Request(
            ticket=1234,
            filename='myfile.mp3',
            pathname='mypath',
            filesize=0x1122334455667788,
            checksum=0x11223344,
            firewalled=True,
        )
        data = bytes.fromhex(
            '2d00000041000000d20400000a0000006d7966696c652e6d7033060000006d797061746888776655443322114433221101'
        )
        assert ExactFileSearch.Request.deserialize(0, data) == message

    def test_ExactFileSearch_Response_serialize(self):
        message = ExactFileSearch.Response(
            username='user0',
            ticket=1234,
            filename='myfile.mp3',
            pathname='mypath',
            filesize=0x1122334455667788,
            checksum=0x11223344,
        )
        data = bytes.fromhex(
            '3500000041000000050000007573657230d20400000a0000006d7966696c652e6d7033060000006d7970617468887766554433221144332211'
        )
        assert message.serialize() == data

    def test_ExactFileSearch_Response_deserialize(self):
        message = ExactFileSearch.Response(
            username='user0',
            ticket=1234,
            filename='myfile.mp3',
            pathname='mypath',
            filesize=0x1122334455667788,
            checksum=0x11223344,
        )
        data = bytes.fromhex(
            '3500000041000000050000007573657230d20400000a0000006d7966696c652e6d7033060000006d7970617468887766554433221144332211'
        )
        assert ExactFileSearch.Response.deserialize(0, data) == message


class TestGetUserList:
    def test_GetUserList_Request_serialize(self):
        message = GetUserList.Request()
        data = bytes.fromhex('0400000043000000')
        assert message.serialize() == data

    def test_GetUserList_Request_deserialize(self):
        message = GetUserList.Request()
        data = bytes.fromhex('0400000043000000')
        assert GetUserList.Request.deserialize(0, data) == message

    def test_GetUserList_Response_serialize(self):
        message = GetUserList.Response(
            users=['user0', 'user1'],
            users_status=[1, 2],
            users_slots_free=[10, 20],
            users_stats=[
                UserStats(avg_speed=100, uploads=1000, shared_file_count=10000, shared_folder_count=100000),
                UserStats(avg_speed=200, uploads=2000, shared_file_count=20000, shared_folder_count=200000),
            ],
            users_countries=['FR', 'GB'],
        )
        data = bytes.fromhex(
            '6e00000043000000020000000500000075736572300500000075736572310200000001000000020000000200000064000000e80300000000000010270000a0860100c8000000d007000000000000204e0000400d0300020000000a0000001400000002000000020000004652020000004742'
        )
        assert message.serialize() == data

    def test_GetUserList_Response_deserialize(self):
        message = GetUserList.Response(
            users=['user0', 'user1'],
            users_status=[1, 2],
            users_slots_free=[10, 20],
            users_stats=[
                UserStats(avg_speed=100, uploads=1000, shared_file_count=10000, shared_folder_count=100000),
                UserStats(avg_speed=200, uploads=2000, shared_file_count=20000, shared_folder_count=200000),
            ],
            users_countries=['FR', 'GB'],
        )
        data = bytes.fromhex(
            '6e00000043000000020000000500000075736572300500000075736572310200000001000000020000000200000064000000e80300000000000010270000a0860100c8000000d007000000000000204e0000400d0300020000000a0000001400000002000000020000004652020000004742'
        )
        assert GetUserList.Response.deserialize(0, data) == message

    def test_GetUserList_Response_deserialize_withoutCountries(self):
        message = GetUserList.Response(
            users=['a'],
            users_status=[2],
            users_stats=[UserStats(avg_speed=1, uploads=2, shared_file_count=3, shared_folder_count=4)],
            users_slots_free=[5],
            users_countries=[],
        )
        data = message.serialize()
        # Leave out the amount of countries
        data = uint32(len(data) - 8).serialize() + data[4:-4]
        assert GetUserList.Response.deserialize(0, data) == message


class TestAdminMessage:
    def test_AdminMessage_Response_serialize(self):
        message = AdminMessage.Response('hello')
        data = bytes.fromhex('0d000000420000000500000068656c6c6f')
        assert message.serialize() == data

    def test_AdminMessage_Response_deserialize(self):
        message = AdminMessage.Response('hello')
        data = bytes.fromhex('0d000000420000000500000068656c6c6f')
        assert AdminMessage.Response.deserialize(0, data) == message


class TestTunneledMessage:
    def test_TunneledMessage_Request_serialize(self):
        message = TunneledMessage.Request(username='user0', ticket=1234, code=1, message='hello')
        data = bytes.fromhex('1e00000044000000050000007573657230d2040000010000000500000068656c6c6f')
        assert message.serialize() == data

    def test_TunneledMessage_Request_deserialize(self):
        message = TunneledMessage.Request(username='user0', ticket=1234, code=1, message='hello')
        data = bytes.fromhex('1e00000044000000050000007573657230d2040000010000000500000068656c6c6f')
        assert TunneledMessage.Request.deserialize(0, data) == message

    def test_TunneledMessage_Response_serialize(self):
        message = TunneledMessage.Response(
            username='user0', ticket=1234, code=1, ip='1.2.3.4', port=4321, message='hello'
        )
        data = bytes.fromhex('2600000044000000050000007573657230d20400000100000004030201e11000000500000068656c6c6f')
        assert message.serialize() == data

    def test_TunneledMessage_Response_deserialize(self):
        message = TunneledMessage.Response(
            username='user0', ticket=1234, code=1, ip='1.2.3.4', port=4321, message='hello'
        )
        data = bytes.fromhex('2600000044000000050000007573657230d20400000100000004030201e11000000500000068656c6c6f')
        assert TunneledMessage.Response.deserialize(0, data) == message


class TestPrivilegedUsers:
    def test_PrivilegedUsers_Response_serialize(self):
        message = PrivilegedUsers.Response(users=['user0', 'user1'])
        data = bytes.fromhex('1a0000004500000002000000050000007573657230050000007573657231')
        assert message.serialize() == data

    def test_PrivilegedUsers_Response_deserialize(self):
        message = PrivilegedUsers.Response(users=['user0', 'user1'])
        data = bytes.fromhex('1a0000004500000002000000050000007573657230050000007573657231')
        assert PrivilegedUsers.Response.deserialize(0, data) == message


class TestToggleParentSearch:
    def test_ToggleParentSearch_Request_serialize(self):
        message = ToggleParentSearch.Request(True)
        data = bytes.fromhex('050000004700000001')
        assert message.serialize() == data

    def test_ToggleParentSearch_Request_deserialize(self):
        message = ToggleParentSearch.Request(True)
        data = bytes.fromhex('050000004700000001')
        assert ToggleParentSearch.Request.deserialize(0, data) == message


class TestParentIP:
    def test_ParentIP_Request_serialize(self):
        message = ParentIP.Request('1.2.3.4')
        data = bytes.fromhex('080000004900000004030201')
        assert message.serialize() == data

    def test_ParentIP_Request_deserialize(self):
        message = ParentIP.Request('1.2.3.4')
        data = bytes.fromhex('080000004900000004030201')
        assert ParentIP.Request.deserialize(0, data) == message


class TestParentMinSpeed:
    def test_ParentMinSpeed_Response_serialize(self):
        message = ParentMinSpeed.Response(1000)
        data = bytes.fromhex('0800000053000000e8030000')
        assert message.serialize() == data

    def test_ParentMinSpeed_Response_deserialize(self):
        message = ParentMinSpeed.Response(1000)
        data = bytes.fromhex('0800000053000000e8030000')
        assert ParentMinSpeed.Response.deserialize(0, data) == message


class TestParentSpeedRatio:
    def test_ParentSpeedRatio_Response_serialize(self):
        message = ParentSpeedRatio.Response(1000)
        data = bytes.fromhex('0800000054000000e8030000')
        assert message.serialize() == data

    def test_ParentSpeedRatio_Response_deserialize(self):
        message = ParentSpeedRatio.Response(1000)
        data = bytes.fromhex('0800000054000000e8030000')
        assert ParentSpeedRatio.Response.deserialize(0, data) == message


class TestParentInactivityTimeout:
    def test_ParentInactivityTimeout_Response_serialize(self):
        message = ParentInactivityTimeout.Response(1000)
        data = bytes.fromhex('0800000056000000e8030000')
        assert message.serialize() == data

    def test_ParentInactivityTimeout_Response_deserialize(self):
        message = ParentInactivityTimeout.Response(1000)
        data = bytes.fromhex('0800000056000000e8030000')
        assert ParentInactivityTimeout.Response.deserialize(0, data) == message


class TestServerInactivityTimeout:
    def test_ServerInactivityTimeout_Response_serialize(self):
        message = ServerInactivityTimeout.Response(1000)
        data = bytes.fromhex('0800000057000000e8030000')
        assert message.serialize() == data

    def test_ServerInactivityTimeout_Response_deserialize(self):
        message = ServerInactivityTimeout.Response(1000)
        data = bytes.fromhex('0800000057000000e8030000')
        assert ServerInactivityTimeout.Response.deserialize(0, data) == message


class TestMinParentsInCache:
    def test_MinParentsInCache_Response_serialize(self):
        message = MinParentsInCache.Response(1000)
        data = bytes.fromhex('0800000058000000e8030000')
        assert message.serialize() == data

    def test_MinParentsInCache_Response_deserialize(self):
        message = MinParentsInCache.Response(1000)
        data = bytes.fromhex('0800000058000000e8030000')
        assert MinParentsInCache.Response.deserialize(0, data) == message


class TestDistributedDistributeInterval:
    def test_DistributedDistributeInterval_Response_serialize(self):
        message = DistributedDistributeInterval.Response(interval=600)
        data = bytes.fromhex('080000005900000058020000')
        assert message.serialize() == data

    def test_DistributedDistributeInterval_Response_deserialize(self):
        message = DistributedDistributeInterval.Response(interval=600)
        data = bytes.fromhex('080000005900000058020000')
        assert DistributedDistributeInterval.Response.deserialize(0, data) == message


class TestDistributedAliveInterval:
    def test_DistributedAliveInterval_Response_serialize(self):
        message = DistributedAliveInterval.Response(1000)
        data = bytes.fromhex('080000005a000000e8030000')
        assert message.serialize() == data

    def test_DistributedAliveInterval_Response_deserialize(self):
        message = DistributedAliveInterval.Response(1000)
        data = bytes.fromhex('080000005a000000e8030000')
        assert DistributedAliveInterval.Response.deserialize(0, data) == message


class TestAddPrivilegedUser:
    def test_AddPrivilegedUser_Response_serialize(self):
        message = AddPrivilegedUser.Response('user0')
        data = bytes.fromhex('0d0000005b000000050000007573657230')
        assert message.serialize() == data

    def test_AddPrivilegedUser_Response_deserialize(self):
        message = AddPrivilegedUser.Response('user0')
        data = bytes.fromhex('0d0000005b000000050000007573657230')
        assert AddPrivilegedUser.Response.deserialize(0, data) == message


class TestCheckPrivileges:
    def test_CheckPrivileges_Request_serialize(self):
        message = CheckPrivileges.Request()
        data = bytes.fromhex('040000005c000000')
        assert message.serialize() == data

    def test_CheckPrivileges_Request_deserialize(self):
        message = CheckPrivileges.Request()
        data = bytes.fromhex('040000005c000000')
        assert CheckPrivileges.Request.deserialize(0, data) == message

    def test_CheckPrivileges_Response_serialize(self):
        message = CheckPrivileges.Response(1000)
        data = bytes.fromhex('080000005c000000e8030000')
        assert message.serialize() == data

    def test_CheckPrivileges_Response_deserialize(self):
        message = CheckPrivileges.Response(1000)
        data = bytes.fromhex('080000005c000000e8030000')
        assert CheckPrivileges.Response.deserialize(0, data) == message


class TestEmbeddedDistributedMessage:
    def test_EmbeddedDistributedMessage_Response_serialize(self):
        message = EmbeddedDistributedMessage.Response(
            bytes.fromhex('0300000000050000007573657230d2040000050000005175657279')
        )
        data = bytes.fromhex('1f0000005d0000000300000000050000007573657230d2040000050000005175657279')
        assert message.serialize() == data

    def test_EmbeddedDistributedMessage_Response_deserialize(self):
        message = EmbeddedDistributedMessage.Response(
            bytes.fromhex('0300000000050000007573657230d2040000050000005175657279')
        )
        data = bytes.fromhex('1f0000005d0000000300000000050000007573657230d2040000050000005175657279')
        assert EmbeddedDistributedMessage.Response.deserialize(0, data) == message

    def test_EmbeddedDistributedMessage_toDistributedMessage(self):
        distributed_message = DistributedSearchRequest.Request(
            code=0x31, username='user0', ticket=1234, query='Query'
        ).serialize()
        message = EmbeddedDistributedMessage.Response(distributed_message[4:])

        data = message.to_distributed_message()

        assert isinstance(data, SerializedDistributedMessage)
        assert data == distributed_message


class TestAcceptChildren:
    def test_AcceptChildren_Request_serialize(self):
        message = AcceptChildren.Request(True)
        data = bytes.fromhex('050000006400000001')
        assert message.serialize() == data

    def test_AcceptChildren_Request_deserialize(self):
        message = AcceptChildren.Request(True)
        data = bytes.fromhex('050000006400000001')
        assert AcceptChildren.Request.deserialize(0, data) == message


class TestPotentialParents:
    def test_PotentialParents_Response_serialize(self):
        message = PotentialParents.Response(
            entries=[
                PotentialParent(username='user0', ip='1.2.3.4', port=1234),
                PotentialParent(username='user1', ip='1.2.3.5', port=1235),
            ]
        )
        data = bytes.fromhex(
            '2a000000660000000200000005000000757365723004030201d204000005000000757365723105030201d3040000'
        )
        assert message.serialize() == data

    def test_PotentialParents_Response_deserialize(self):
        message = PotentialParents.Response(
            entries=[
                PotentialParent(username='user0', ip='1.2.3.4', port=1234),
                PotentialParent(username='user1', ip='1.2.3.5', port=1235),
            ]
        )
        data = bytes.fromhex(
            '2a000000660000000200000005000000757365723004030201d204000005000000757365723105030201d3040000'
        )
        assert PotentialParents.Response.deserialize(0, data) == message


class TestWishlistSearch:
    def test_WishlistSearch_Request_serialize(self):
        message = WishlistSearch.Request(ticket=1234, query="Query")
        data = bytes.fromhex('1100000067000000d2040000050000005175657279')
        assert message.serialize() == data

    def test_WishlistSearch_Request_deserialize(self):
        message = WishlistSearch.Request(ticket=1234, query="Query")
        data = bytes.fromhex('1100000067000000d2040000050000005175657279')
        assert WishlistSearch.Request.deserialize(0, data) == message


class TestWishlistInterval:
    def test_WishlistInterval_Response_serialize(self):
        message = WishlistInterval.Response(1000)
        data = bytes.fromhex('0800000068000000e8030000')
        assert message.serialize() == data

    def test_WishlistInterval_Response_deserialize(self):
        message = WishlistInterval.Response(1000)
        data = bytes.fromhex('0800000068000000e8030000')
        assert WishlistInterval.Response.deserialize(0, data) == message


class TestGetSimilarUsers:
    def test_GetSimilarUsers_Request_serialize(self):
        message = GetSimilarUsers.Request()
        data = bytes.fromhex('040000006e000000')
        assert message.serialize() == data

    def test_GetSimilarUsers_Request_deserialize(self):
        message = GetSimilarUsers.Request()
        data = bytes.fromhex('040000006e000000')
        assert GetSimilarUsers.Request.deserialize(0, data) == message

    def test_GetSimilarUsers_Response_serialize(self):
        message = GetSimilarUsers.Response(users=[SimilarUser('user0', 1), SimilarUser('user1', 2)])
        data = bytes.fromhex('220000006e000000020000000500000075736572300100000005000000757365723102000000')
        assert message.serialize() == data

    def test_GetSimilarUsers_Response_deserialize(self):
        message = GetSimilarUsers.Response(users=[SimilarUser('user0', 1), SimilarUser('user1', 2)])
        data = bytes.fromhex('220000006e000000020000000500000075736572300100000005000000757365723102000000')
        assert GetSimilarUsers.Response.deserialize(0, data) == message


class TestGetItemRecommendations:
    def test_GetItemRecommendations_Request_serialize(self):
        message = GetItemRecommendations.Request('recommendation0')
        data = bytes.fromhex('170000006f0000000f0000007265636f6d6d656e646174696f6e30')
        assert message.serialize() == data

    def test_GetItemRecommendations_Request_deserialize(self):
        message = GetItemRecommendations.Request('recommendation0')
        data = bytes.fromhex('170000006f0000000f0000007265636f6d6d656e646174696f6e30')
        assert GetItemRecommendations.Request.deserialize(0, data) == message

    def test_GetItemRecommendations_Response_serialize(self):
        message = GetItemRecommendations.Response(
            item='item', recommendations=[Recommendation('recommendation0', 1), Recommendation('recommendation1', -1)]
        )
        data = bytes.fromhex(
            '3e0000006f000000040000006974656d020000000f0000007265636f6d6d656e646174696f6e30010000000f0000007265636f6d6d656e646174696f6e31ffffffff'
        )
        assert message.serialize() == data

    def test_GetItemRecommendations_Response_deserialize(self):
        message = GetItemRecommendations.Response(
            item='item', recommendations=[Recommendation('recommendation0', 1), Recommendation('recommendation1', -1)]
        )
        data = bytes.fromhex(
            '3e0000006f000000040000006974656d020000000f0000007265636f6d6d656e646174696f6e30010000000f0000007265636f6d6d656e646174696f6e31ffffffff'
        )
        assert GetItemRecommendations.Response.deserialize(0, data) == message


class TestDeprecatedGetItemRecommendations:
    def test_DeprecatedGetItemRecommendations_Request_serialize(self):
        message = DeprecatedGetItemRecommendations.Request(item='item0')
        data = bytes.fromhex('0d00000032000000050000006974656d30')
        assert message.serialize() == data

    def test_DeprecatedGetItemRecommendations_Request_deserialize(self):
        message = DeprecatedGetItemRecommendations.Request(item='item0')
        data = bytes.fromhex('0d00000032000000050000006974656d30')
        assert DeprecatedGetItemRecommendations.Request.deserialize(0, data) == message

    def test_DeprecatedGetItemRecommendations_Response_serialize(self):
        message = DeprecatedGetItemRecommendations.Response(item='item0', recommendations=['item1', 'item2'])
        data = bytes.fromhex('2300000032000000050000006974656d3002000000050000006974656d31050000006974656d32')
        assert message.serialize() == data

    def test_DeprecatedGetItemRecommendations_Response_deserialize(self):
        message = DeprecatedGetItemRecommendations.Response(item='item0', recommendations=['item1', 'item2'])
        data = bytes.fromhex('2300000032000000050000006974656d3002000000050000006974656d31050000006974656d32')
        assert DeprecatedGetItemRecommendations.Response.deserialize(0, data) == message


class TestAddInterest:
    def test_AddInterest_Request_serialize(self):
        message = AddInterest.Request('interest0')
        data = bytes.fromhex('110000003300000009000000696e74657265737430')
        assert message.serialize() == data

    def test_AddInterest_Request_deserialize(self):
        message = AddInterest.Request('interest0')
        data = bytes.fromhex('110000003300000009000000696e74657265737430')
        assert AddInterest.Request.deserialize(0, data) == message

    def test_AddInterest_Response_serialize(self):
        message = AddInterest.Response(interest='abcd')
        data = bytes.fromhex('0c000000330000000400000061626364')
        assert message.serialize() == data

    def test_AddInterest_Response_deserialize(self):
        message = AddInterest.Response(interest='abcd')
        data = bytes.fromhex('0c000000330000000400000061626364')
        assert ServerMessage.deserialize_response(data) == message


class TestRemoveInterest:
    def test_RemoveInterest_Request_serialize(self):
        message = RemoveInterest.Request('interest0')
        data = bytes.fromhex('110000003400000009000000696e74657265737430')
        assert message.serialize() == data

    def test_RemoveInterest_Request_deserialize(self):
        message = RemoveInterest.Request('interest0')
        data = bytes.fromhex('110000003400000009000000696e74657265737430')
        assert RemoveInterest.Request.deserialize(0, data) == message

    def test_RemoveInterest_Response_serialize(self):
        message = RemoveInterest.Response(interest='abcd')
        data = bytes.fromhex('0c000000340000000400000061626364')
        assert message.serialize() == data

    def test_RemoveInterest_Response_deserialize(self):
        message = RemoveInterest.Response(interest='abcd')
        data = bytes.fromhex('0c000000340000000400000061626364')
        assert ServerMessage.deserialize_response(data) == message


class TestGetRecommendations:
    def test_GetRecommendations_Request_serialize(self):
        message = GetRecommendations.Request()
        data = bytes.fromhex('0400000036000000')
        assert message.serialize() == data

    def test_GetRecommendations_Request_deserialize(self):
        message = GetRecommendations.Request()
        data = bytes.fromhex('0400000036000000')
        assert GetRecommendations.Request.deserialize(0, data) == message

    def test_GetRecommendations_Response_serialize(self):
        message = GetRecommendations.Response(
            recommendations=[Recommendation('recommendation0', 1), Recommendation('recommendation1', -1)],
            unrecommendations=[Recommendation('unrecommendation0', 1), Recommendation('unrecommendation1', -1)],
        )
        data = bytes.fromhex(
            '6c00000036000000020000000f0000007265636f6d6d656e646174696f6e30010000000f0000007265636f6d6d656e646174696f6e31ffffffff0200000011000000756e7265636f6d6d656e646174696f6e300100000011000000756e7265636f6d6d656e646174696f6e31ffffffff'
        )
        assert message.serialize() == data

    def test_GetRecommendations_Response_deserialize(self):
        message = GetRecommendations.Response(
            recommendations=[Recommendation('recommendation0', 1), Recommendation('recommendation1', -1)],
            unrecommendations=[Recommendation('unrecommendation0', 1), Recommendation('unrecommendation1', -1)],
        )
        data = bytes.fromhex(
            '6c00000036000000020000000f0000007265636f6d6d656e646174696f6e30010000000f0000007265636f6d6d656e646174696f6e31ffffffff0200000011000000756e7265636f6d6d656e646174696f6e300100000011000000756e7265636f6d6d656e646174696f6e31ffffffff'
        )
        assert GetRecommendations.Response.deserialize(0, data) == message


class TestGetInterests:
    def test_GetInterests_Request_serialize(self):
        message = GetInterests.Request()
        data = bytes.fromhex('0400000037000000')
        assert message.serialize() == data

    def test_GetInterests_Request_deserialize(self):
        message = GetInterests.Request()
        data = bytes.fromhex('0400000037000000')
        assert GetInterests.Request.deserialize(0, data) == message

    def test_GetInterests_Response_serialize(self):
        message = GetInterests.Response(interests=['interest0', 'interest1'])
        data = bytes.fromhex('22000000370000000200000009000000696e7465726573743009000000696e74657265737431')
        assert message.serialize() == data

    def test_GetInterests_Response_deserialize(self):
        message = GetInterests.Response(interests=['interest0', 'interest1'])
        data = bytes.fromhex('22000000370000000200000009000000696e7465726573743009000000696e74657265737431')
        assert GetInterests.Response.deserialize(0, data) == message


class TestGetGlobalRecommendations:
    def test_GetGlobalRecommendations_Request_serialize(self):
        message = GetGlobalRecommendations.Request()
        data = bytes.fromhex('0400000038000000')
        assert message.serialize() == data

    def test_GetGlobalRecommendations_Request_deserialize(self):
        message = GetGlobalRecommendations.Request()
        data = bytes.fromhex('0400000038000000')
        assert GetGlobalRecommendations.Request.deserialize(0, data) == message

    def test_GetGlobalRecommendations_Response_serialize(self):
        message = GetGlobalRecommendations.Response(
            recommendations=[Recommendation('recommendation0', 1), Recommendation('recommendation1', -1)],
            unrecommendations=[Recommendation('unrecommendation0', 1), Recommendation('unrecommendation1', -1)],
        )
        data = bytes.fromhex(
            '6c00000038000000020000000f0000007265636f6d6d656e646174696f6e30010000000f0000007265636f6d6d656e646174696f6e31ffffffff0200000011000000756e7265636f6d6d656e646174696f6e300100000011000000756e7265636f6d6d656e646174696f6e31ffffffff'
        )
        assert message.serialize() == data

    def test_GetGlobalRecommendations_Response_deserialize(self):
        message = GetGlobalRecommendations.Response(
            recommendations=[Recommendation('recommendation0', 1), Recommendation('recommendation1', -1)],
            unrecommendations=[Recommendation('unrecommendation0', 1), Recommendation('unrecommendation1', -1)],
        )
        data = bytes.fromhex(
            '6c00000038000000020000000f0000007265636f6d6d656e646174696f6e30010000000f0000007265636f6d6d656e646174696f6e31ffffffff0200000011000000756e7265636f6d6d656e646174696f6e300100000011000000756e7265636f6d6d656e646174696f6e31ffffffff'
        )
        assert GetGlobalRecommendations.Response.deserialize(0, data) == message


class TestGetUserInterests:
    def test_GetUserInterests_Request_serialize(self):
        message = GetUserInterests.Request('user0')
        data = bytes.fromhex('0d00000039000000050000007573657230')
        assert message.serialize() == data

    def test_GetUserInterests_Request_deserialize(self):
        message = GetUserInterests.Request('user0')
        data = bytes.fromhex('0d00000039000000050000007573657230')
        assert GetUserInterests.Request.deserialize(0, data) == message

    def test_GetUserInterests_Response_serialize(self):
        message = GetUserInterests.Response(
            username='user0', interests=['interest0', 'interest1'], hated_interests=['hated0', 'hated1']
        )
        data = bytes.fromhex(
            '43000000390000000500000075736572300200000009000000696e7465726573743009000000696e74657265737431020000000600000068617465643006000000686174656431'
        )
        assert message.serialize() == data

    def test_GetUserInterests_Response_deserialize(self):
        message = GetUserInterests.Response(
            username='user0', interests=['interest0', 'interest1'], hated_interests=['hated0', 'hated1']
        )
        data = bytes.fromhex(
            '43000000390000000500000075736572300200000009000000696e7465726573743009000000696e74657265737431020000000600000068617465643006000000686174656431'
        )
        assert GetUserInterests.Response.deserialize(0, data) == message


class TestExecuteCommand:
    def test_ExecuteCommand_Request_serialize(self):
        message = ExecuteCommand.Request(command_type='admin', arguments=['ban', 'user0', '123'])
        data = bytes.fromhex('280000003a0000000500000061646d696e030000000300000062616e05000000757365723003000000313233')
        assert message.serialize() == data

    def test_ExecuteCommand_Request_deserialize(self):
        message = ExecuteCommand.Request(command_type='admin', arguments=['ban', 'user0', '123'])
        data = bytes.fromhex('280000003a0000000500000061646d696e030000000300000062616e05000000757365723003000000313233')
        assert ExecuteCommand.Request.deserialize(0, data) == message

    def test_ExecuteCommand_Response_serialize(self):
        message = ExecuteCommand.Response(result='Command not recognized.')
        data = bytes.fromhex('1f0000003a00000017000000436f6d6d616e64206e6f74207265636f676e697a65642e')
        assert message.serialize() == data

    def test_ExecuteCommand_Response_deserialize(self):
        message = ExecuteCommand.Response(result='Command not recognized.')
        data = bytes.fromhex('1f0000003a00000017000000436f6d6d616e64206e6f74207265636f676e697a65642e')
        assert ExecuteCommand.Response.deserialize(0, data) == message
        assert ServerMessage.deserialize_response(data) == message


class TestGetItemSimilarUsers:
    def test_GetItemSimilarUsers_Request_serialize(self):
        message = GetItemSimilarUsers.Request('item0')
        data = bytes.fromhex('0d00000070000000050000006974656d30')
        assert message.serialize() == data

    def test_GetItemSimilarUsers_Request_deserialize(self):
        message = GetItemSimilarUsers.Request('item0')
        data = bytes.fromhex('0d00000070000000050000006974656d30')
        assert GetItemSimilarUsers.Request.deserialize(0, data) == message

    def test_GetItemSimilarUsers_Response_serialize(self):
        message = GetItemSimilarUsers.Response(item='item0', usernames=['user0', 'user1'])
        data = bytes.fromhex('2300000070000000050000006974656d3002000000050000007573657230050000007573657231')
        assert message.serialize() == data

    def test_GetItemSimilarUsers_Response_deserialize(self):
        message = GetItemSimilarUsers.Response(item='item0', usernames=['user0', 'user1'])
        data = bytes.fromhex('2300000070000000050000006974656d3002000000050000007573657230050000007573657231')
        assert GetItemSimilarUsers.Response.deserialize(0, data) == message


class TestRoomTickers:
    def test_RoomTickers_Response_serialize(self):
        message = RoomTickers.Response(
            room='room0', tickers=[RoomTicker('user0', 'ticker0'), RoomTicker('user1', 'ticker1')]
        )
        data = bytes.fromhex(
            '390000007100000005000000726f6f6d3002000000050000007573657230070000007469636b657230050000007573657231070000007469636b657231'
        )
        assert message.serialize() == data

    def test_RoomTickers_Response_deserialize(self):
        message = RoomTickers.Response(
            room='room0', tickers=[RoomTicker('user0', 'ticker0'), RoomTicker('user1', 'ticker1')]
        )
        data = bytes.fromhex(
            '390000007100000005000000726f6f6d3002000000050000007573657230070000007469636b657230050000007573657231070000007469636b657231'
        )
        assert RoomTickers.Response.deserialize(0, data) == message


class TestRoomTickerAdded:
    def test_RoomTickerAdded_Response_serialize(self):
        message = RoomTickerAdded.Response(room='room0', username='user0', ticker='ticker0')
        data = bytes.fromhex('210000007200000005000000726f6f6d30050000007573657230070000007469636b657230')
        assert message.serialize() == data

    def test_RoomTickerAdded_Response_deserialize(self):
        message = RoomTickerAdded.Response(room='room0', username='user0', ticker='ticker0')
        data = bytes.fromhex('210000007200000005000000726f6f6d30050000007573657230070000007469636b657230')
        assert RoomTickerAdded.Response.deserialize(0, data) == message


class TestRoomTickerRemoved:
    def test_RoomTickerRemoved_Response_serialize(self):
        message = RoomTickerRemoved.Response(room='room0', username='user0')
        data = bytes.fromhex('160000007300000005000000726f6f6d30050000007573657230')
        assert message.serialize() == data

    def test_RoomTickerRemoved_Response_deserialize(self):
        message = RoomTickerRemoved.Response(room='room0', username='user0')
        data = bytes.fromhex('160000007300000005000000726f6f6d30050000007573657230')
        assert RoomTickerRemoved.Response.deserialize(0, data) == message


class TestSetRoomTicker:
    def test_SetRoomTicker_Request_serialize(self):
        message = SetRoomTicker.Request(room='room0', ticker='ticker0')
        data = bytes.fromhex('180000007400000005000000726f6f6d30070000007469636b657230')
        assert message.serialize() == data

    def test_SetRoomTicker_Request_deserialize(self):
        message = SetRoomTicker.Request(room='room0', ticker='ticker0')
        data = bytes.fromhex('180000007400000005000000726f6f6d30070000007469636b657230')
        assert SetRoomTicker.Request.deserialize(0, data) == message


class TestAddHatedInterest:
    def test_AddHatedInterest_Request_serialize(self):
        message = AddHatedInterest.Request('hated0')
        data = bytes.fromhex('0e0000007500000006000000686174656430')
        assert message.serialize() == data

    def test_AddHatedInterest_Request_deserialize(self):
        message = AddHatedInterest.Request('hated0')
        data = bytes.fromhex('0e0000007500000006000000686174656430')
        assert AddHatedInterest.Request.deserialize(0, data) == message


class TestRemoveHatedInterest:
    def test_RemoveHatedInterest_Request_serialize(self):
        message = RemoveHatedInterest.Request('hated0')
        data = bytes.fromhex('0e0000007600000006000000686174656430')
        assert message.serialize() == data

    def test_RemoveHatedInterest_Request_deserialize(self):
        message = RemoveHatedInterest.Request('hated0')
        data = bytes.fromhex('0e0000007600000006000000686174656430')
        assert RemoveHatedInterest.Request.deserialize(0, data) == message


class TestRoomSearch:
    def test_RoomSearch_Request_serialize(self):
        message = RoomSearch.Request(room='room0', ticket=1234, query="Query")
        data = bytes.fromhex('1a0000007800000005000000726f6f6d30d2040000050000005175657279')
        assert message.serialize() == data

    def test_RoomSearch_Request_deserialize(self):
        message = RoomSearch.Request(room='room0', ticket=1234, query="Query")
        data = bytes.fromhex('1a0000007800000005000000726f6f6d30d2040000050000005175657279')
        assert RoomSearch.Request.deserialize(0, data) == message


class TestSendUploadSpeed:
    def test_SendUploadSpeed_Request_serialize(self):
        message = SendUploadSpeed.Request(1000)
        data = bytes.fromhex('0800000079000000e8030000')
        assert message.serialize() == data

    def test_SendUploadSpeed_Request_deserialize(self):
        message = SendUploadSpeed.Request(1000)
        data = bytes.fromhex('0800000079000000e8030000')
        assert SendUploadSpeed.Request.deserialize(0, data) == message


class TestGetUserPrivileges:
    def test_GetUserPrivileges_Request_serialize(self):
        message = GetUserPrivileges.Request('user0')
        data = bytes.fromhex('0d0000007a000000050000007573657230')
        assert message.serialize() == data

    def test_GetUserPrivileges_Request_deserialize(self):
        message = GetUserPrivileges.Request('user0')
        data = bytes.fromhex('0d0000007a000000050000007573657230')
        assert GetUserPrivileges.Request.deserialize(0, data) == message

    def test_GetUserPrivileges_Response_serialize(self):
        message = GetUserPrivileges.Response('user0', True)
        data = bytes.fromhex('0e0000007a00000005000000757365723001')
        assert message.serialize() == data

    def test_GetUserPrivileges_Response_deserialize(self):
        message = GetUserPrivileges.Response('user0', True)
        data = bytes.fromhex('0e0000007a00000005000000757365723001')
        assert GetUserPrivileges.Response.deserialize(0, data) == message


class TestGiveUserPrivileges:
    def test_GiveUserPrivileges_Request_serialize(self):
        message = GiveUserPrivileges.Request(username='user0', days=1000)
        data = bytes.fromhex('110000007b000000050000007573657230e8030000')
        assert message.serialize() == data

    def test_GiveUserPrivileges_Request_deserialize(self):
        message = GiveUserPrivileges.Request(username='user0', days=1000)
        data = bytes.fromhex('110000007b000000050000007573657230e8030000')
        assert GiveUserPrivileges.Request.deserialize(0, data) == message


class TestPrivilegesNotification:
    def test_PrivilegesNotification_Request_serialize(self):
        message = PrivilegesNotification.Request(notification_id=1000, username='user0')
        data = bytes.fromhex('110000007c000000e8030000050000007573657230')
        assert message.serialize() == data

    def test_PrivilegesNotification_Request_deserialize(self):
        message = PrivilegesNotification.Request(notification_id=1000, username='user0')
        data = bytes.fromhex('110000007c000000e8030000050000007573657230')
        assert PrivilegesNotification.Request.deserialize(0, data) == message

    def test_PrivilegesNotification_Response_serialize(self):
        message = PrivilegesNotification.Response(notification_id=1000, username='user0')
        data = bytes.fromhex('110000007c000000e8030000050000007573657230')
        assert message.serialize() == data

    def test_PrivilegesNotification_Response_deserialize(self):
        message = PrivilegesNotification.Response(notification_id=1000, username='user0')
        data = bytes.fromhex('110000007c000000e8030000050000007573657230')
        assert ServerMessage.deserialize_response(data) == message


class TestPrivilegesNotificationAck:
    def test_PrivilegesNotificationAck_Request_serialize(self):
        message = PrivilegesNotificationAck.Request(notification_id=1000, username='user0')
        data = bytes.fromhex('110000007d000000e8030000050000007573657230')
        assert message.serialize() == data

    def test_PrivilegesNotificationAck_Request_deserialize(self):
        message = PrivilegesNotificationAck.Request(notification_id=1000, username='user0')
        data = bytes.fromhex('110000007d000000e8030000050000007573657230')
        assert ServerMessage.deserialize_request(data) == message

    def test_PrivilegesNotificationAck_Response_serialize(self):
        message = PrivilegesNotificationAck.Response(notification_id=1000)
        data = bytes.fromhex('080000007d000000e8030000')
        assert message.serialize() == data

    def test_PrivilegesNotificationAck_Response_deserialize(self):
        message = PrivilegesNotificationAck.Response(notification_id=1000)
        data = bytes.fromhex('080000007d000000e8030000')
        assert ServerMessage.deserialize_response(data) == message


class TestBranchLevel:
    def test_BranchLevel_Request_serialize(self):
        message = BranchLevel.Request(5)
        data = bytes.fromhex('080000007e00000005000000')
        assert message.serialize() == data

    def test_BranchLevel_Request_deserialize(self):
        message = BranchLevel.Request(5)
        data = bytes.fromhex('080000007e00000005000000')
        assert BranchLevel.Request.deserialize(0, data) == message


class TestBranchRoot:
    def test_BranchRoot_Request_serialize(self):
        message = BranchRoot.Request('user0')
        data = bytes.fromhex('0d0000007f000000050000007573657230')
        assert message.serialize() == data

    def test_BranchRoot_Request_deserialize(self):
        message = BranchRoot.Request('user0')
        data = bytes.fromhex('0d0000007f000000050000007573657230')
        assert BranchRoot.Request.deserialize(0, data) == message


class TestDeliveryReport:
    def test_DeliveryReport_Request_serialize(self):
        message = DeliveryReport.Request(report_id=1000)
        data = bytes.fromhex('0800000080000000e8030000')
        assert message.serialize() == data

    def test_DeliveryReport_Request_deserialize(self):
        message = DeliveryReport.Request(report_id=1000)
        data = bytes.fromhex('0800000080000000e8030000')
        assert ServerMessage.deserialize_request(data) == message

    def test_DeliveryReport_Response_serialize(self):
        message = DeliveryReport.Response(report_id=1000)
        data = bytes.fromhex('0800000080000000e8030000')
        assert message.serialize() == data

    def test_DeliveryReport_Response_deserialize(self):
        message = DeliveryReport.Response(report_id=1000)
        data = bytes.fromhex('0800000080000000e8030000')
        assert ServerMessage.deserialize_response(data) == message


class TestChildDepth:
    def test_ChildDepth_Request_serialize(self):
        message = ChildDepth.Request(5)
        data = bytes.fromhex('080000008100000005000000')
        assert message.serialize() == data

    def test_ChildDepth_Request_deserialize(self):
        message = ChildDepth.Request(5)
        data = bytes.fromhex('080000008100000005000000')
        assert ChildDepth.Request.deserialize(0, data) == message


class TestResetDistributed:
    def test_ResetDistributed_Response_serialize(self):
        message = ResetDistributed.Response()
        data = bytes.fromhex('0400000082000000')
        assert message.serialize() == data

    def test_ResetDistributed_Response_deserialize(self):
        message = ResetDistributed.Response()
        data = bytes.fromhex('0400000082000000')
        assert ResetDistributed.Response.deserialize(0, data) == message


class TestFlood:
    def test_Flood_Response_serialize(self):
        message = Flood.Response(value=1000)
        data = bytes.fromhex('0800000083000000e8030000')
        assert message.serialize() == data

    def test_Flood_Response_deserialize(self):
        message = Flood.Response(value=1000)
        data = bytes.fromhex('0800000083000000e8030000')
        assert ServerMessage.deserialize_response(data) == message


class TestBanUser:
    def test_BanUser_Request_serialize(self):
        message = BanUser.Request('user0')
        data = bytes.fromhex('0d00000084000000050000007573657230')
        assert message.serialize() == data

    def test_BanUser_Request_deserialize(self):
        message = BanUser.Request('user0')
        data = bytes.fromhex('0d00000084000000050000007573657230')
        assert BanUser.Request.deserialize(0, data) == message


class TestPrivateRoomMembers:
    def test_PrivateRoomMembers_Response_serialize(self):
        message = PrivateRoomMembers.Response(room='room0', usernames=['user0', 'user1'])
        data = bytes.fromhex('230000008500000005000000726f6f6d3002000000050000007573657230050000007573657231')
        assert message.serialize() == data

    def test_PrivateRoomMembers_Response_deserialize(self):
        message = PrivateRoomMembers.Response(room='room0', usernames=['user0', 'user1'])
        data = bytes.fromhex('230000008500000005000000726f6f6d3002000000050000007573657230050000007573657231')
        assert PrivateRoomMembers.Response.deserialize(0, data) == message


class TestPrivateRoomGrantMembership:
    def test_PrivateRoomGrantMembership_Request_serialize(self):
        message = PrivateRoomGrantMembership.Request(room='room0', username='user0')
        data = bytes.fromhex('160000008600000005000000726f6f6d30050000007573657230')
        assert message.serialize() == data

    def test_PrivateRoomGrantMembership_Request_deserialize(self):
        message = PrivateRoomGrantMembership.Request(room='room0', username='user0')
        data = bytes.fromhex('160000008600000005000000726f6f6d30050000007573657230')
        assert PrivateRoomGrantMembership.Request.deserialize(0, data) == message

    def test_PrivateRoomGrantMembership_Response_serialize(self):
        message = PrivateRoomGrantMembership.Response(room='room0', username='user0')
        data = bytes.fromhex('160000008600000005000000726f6f6d30050000007573657230')
        assert message.serialize() == data

    def test_PrivateRoomGrantMembership_Response_deserialize(self):
        message = PrivateRoomGrantMembership.Response(room='room0', username='user0')
        data = bytes.fromhex('160000008600000005000000726f6f6d30050000007573657230')
        assert PrivateRoomGrantMembership.Response.deserialize(0, data) == message


class TestPrivateRoomRevokeMembership:
    def test_PrivateRoomRevokeMembership_Request_serialize(self):
        message = PrivateRoomRevokeMembership.Request(room='room0', username='user0')
        data = bytes.fromhex('160000008700000005000000726f6f6d30050000007573657230')
        assert message.serialize() == data

    def test_PrivateRoomRevokeMembership_Request_deserialize(self):
        message = PrivateRoomRevokeMembership.Request(room='room0', username='user0')
        data = bytes.fromhex('160000008700000005000000726f6f6d30050000007573657230')
        assert PrivateRoomRevokeMembership.Request.deserialize(0, data) == message

    def test_PrivateRoomRevokeMembership_Response_serialize(self):
        message = PrivateRoomRevokeMembership.Response(room='room0', username='user0')
        data = bytes.fromhex('160000008700000005000000726f6f6d30050000007573657230')
        assert message.serialize() == data

    def test_PrivateRoomRevokeMembership_Response_deserialize(self):
        message = PrivateRoomRevokeMembership.Response(room='room0', username='user0')
        data = bytes.fromhex('160000008700000005000000726f6f6d30050000007573657230')
        assert PrivateRoomRevokeMembership.Response.deserialize(0, data) == message


class TestPrivateRoomDropMembership:
    def test_PrivateRoomDropMembership_Request_serialize(self):
        message = PrivateRoomDropMembership.Request('room0')
        data = bytes.fromhex('0d0000008800000005000000726f6f6d30')
        assert message.serialize() == data

    def test_PrivateRoomDropMembership_Request_deserialize(self):
        message = PrivateRoomDropMembership.Request('room0')
        data = bytes.fromhex('0d0000008800000005000000726f6f6d30')
        assert PrivateRoomDropMembership.Request.deserialize(0, data) == message


class TestPrivateRoomDropOwnership:
    def test_PrivateRoomDropOwnership_Request_serialize(self):
        message = PrivateRoomDropOwnership.Request('room0')
        data = bytes.fromhex('0d0000008900000005000000726f6f6d30')
        assert message.serialize() == data

    def test_PrivateRoomDropOwnership_Request_deserialize(self):
        message = PrivateRoomDropOwnership.Request('room0')
        data = bytes.fromhex('0d0000008900000005000000726f6f6d30')
        assert PrivateRoomDropOwnership.Request.deserialize(0, data) == message


class TestPrivateRoomTransferOwnership:
    def test_PrivateRoomTransferOwnership_Request_serialize(self):
        message = PrivateRoomTransferOwnership.Request(room='room0', username='user0')
        data = bytes.fromhex('160000008a00000005000000726f6f6d30050000007573657230')
        assert message.serialize() == data

    def test_PrivateRoomTransferOwnership_Request_deserialize(self):
        message = PrivateRoomTransferOwnership.Request(room='room0', username='user0')
        data = bytes.fromhex('160000008a00000005000000726f6f6d30050000007573657230')
        assert PrivateRoomTransferOwnership.Request.deserialize(0, data) == message


class TestPrivateRoomMembershipGranted:
    def test_PrivateRoomMembershipGranted_Response_serialize(self):
        message = PrivateRoomMembershipGranted.Response('room0')
        data = bytes.fromhex('0d0000008b00000005000000726f6f6d30')
        assert message.serialize() == data

    def test_PrivateRoomMembershipGranted_Response_deserialize(self):
        message = PrivateRoomMembershipGranted.Response('room0')
        data = bytes.fromhex('0d0000008b00000005000000726f6f6d30')
        assert PrivateRoomMembershipGranted.Response.deserialize(0, data) == message


class TestPrivateRoomMembershipRevoked:
    def test_PrivateRoomMembershipRevoked_Response_serialize(self):
        message = PrivateRoomMembershipRevoked.Response('room0')
        data = bytes.fromhex('0d0000008c00000005000000726f6f6d30')
        assert message.serialize() == data

    def test_PrivateRoomMembershipRevoked_Response_deserialize(self):
        message = PrivateRoomMembershipRevoked.Response('room0')
        data = bytes.fromhex('0d0000008c00000005000000726f6f6d30')
        assert PrivateRoomMembershipRevoked.Response.deserialize(0, data) == message


class TestTogglePrivateRoomInvites:
    def test_TogglePrivateRoomInvites_Request_serialize(self):
        message = TogglePrivateRoomInvites.Request(True)
        data = bytes.fromhex('050000008d00000001')
        assert message.serialize() == data

    def test_TogglePrivateRoomInvites_Request_deserialize(self):
        message = TogglePrivateRoomInvites.Request(True)
        data = bytes.fromhex('050000008d00000001')
        assert TogglePrivateRoomInvites.Request.deserialize(0, data) == message

    def test_TogglePrivateRoomInvites_Response_serialize(self):
        message = TogglePrivateRoomInvites.Response(enabled=True)
        data = bytes.fromhex('050000008d00000001')
        assert message.serialize() == data

    def test_TogglePrivateRoomInvites_Response_deserialize(self):
        message = TogglePrivateRoomInvites.Response(enabled=True)
        data = bytes.fromhex('050000008d00000001')
        assert TogglePrivateRoomInvites.Response.deserialize(0, data) == message


class TestNewPassword:
    def test_NewPassword_Request_serialize(self):
        message = NewPassword.Request('password0')
        data = bytes.fromhex('110000008e0000000900000070617373776f726430')
        assert message.serialize() == data

    def test_NewPassword_Request_deserialize(self):
        message = NewPassword.Request('password0')
        data = bytes.fromhex('110000008e0000000900000070617373776f726430')
        assert NewPassword.Request.deserialize(0, data) == message

    def test_NewPassword_Request_repr_omitsPassword(self):
        password = 'password0'
        message = NewPassword.Request(password)

        assert password not in repr(message)
        assert message.password == password
        assert password.encode('utf-8') in message.serialize()
        assert NewPassword.Request.deserialize(0, message.serialize()) == message

    def test_NewPassword_Response_serialize(self):
        message = NewPassword.Response('password0')
        data = bytes.fromhex('110000008e0000000900000070617373776f726430')
        assert message.serialize() == data

    def test_NewPassword_Response_deserialize(self):
        message = NewPassword.Response('password0')
        data = bytes.fromhex('110000008e0000000900000070617373776f726430')
        assert ServerMessage.deserialize_response(data) == message

    def test_NewPassword_Response_repr_omitsPassword(self):
        password = 'password0'
        message = NewPassword.Response(password)

        assert password not in repr(message)
        assert message.password == password


class TestPrivateRoomGrantOperator:
    def test_PrivateRoomGrantOperator_Request_serialize(self):
        message = PrivateRoomGrantOperator.Request(room='room0', username='user0')
        data = bytes.fromhex('160000008f00000005000000726f6f6d30050000007573657230')
        assert message.serialize() == data

    def test_PrivateRoomGrantOperator_Request_deserialize(self):
        message = PrivateRoomGrantOperator.Request(room='room0', username='user0')
        data = bytes.fromhex('160000008f00000005000000726f6f6d30050000007573657230')
        assert PrivateRoomGrantOperator.Request.deserialize(0, data) == message

    def test_PrivateRoomGrantOperator_Response_serialize(self):
        message = PrivateRoomGrantOperator.Response(room='room0', username='user0')
        data = bytes.fromhex('160000008f00000005000000726f6f6d30050000007573657230')
        assert message.serialize() == data

    def test_PrivateRoomGrantOperator_Response_deserialize(self):
        message = PrivateRoomGrantOperator.Response(room='room0', username='user0')
        data = bytes.fromhex('160000008f00000005000000726f6f6d30050000007573657230')
        assert PrivateRoomGrantOperator.Response.deserialize(0, data) == message


class TestPrivateRoomRevokeOperator:
    def test_PrivateRoomRevokeOperator_Request_serialize(self):
        message = PrivateRoomRevokeOperator.Request(room='room0', username='user0')
        data = bytes.fromhex('160000009000000005000000726f6f6d30050000007573657230')
        assert message.serialize() == data

    def test_PrivateRoomRevokeOperator_Request_deserialize(self):
        message = PrivateRoomRevokeOperator.Request(room='room0', username='user0')
        data = bytes.fromhex('160000009000000005000000726f6f6d30050000007573657230')
        assert PrivateRoomRevokeOperator.Request.deserialize(0, data) == message

    def test_PrivateRoomRevokeOperator_Response_serialize(self):
        message = PrivateRoomRevokeOperator.Response(room='room0', username='user0')
        data = bytes.fromhex('160000009000000005000000726f6f6d30050000007573657230')
        assert message.serialize() == data

    def test_PrivateRoomRevokeOperator_Response_deserialize(self):
        message = PrivateRoomRevokeOperator.Response(room='room0', username='user0')
        data = bytes.fromhex('160000009000000005000000726f6f6d30050000007573657230')
        assert PrivateRoomRevokeOperator.Response.deserialize(0, data) == message


class TestPrivateRoomOperatorGranted:
    def test_PrivateRoomOperatorGranted_Response_serialize(self):
        message = PrivateRoomOperatorGranted.Response('room0')
        data = bytes.fromhex('0d0000009100000005000000726f6f6d30')
        assert message.serialize() == data

    def test_PrivateRoomOperatorGranted_Response_deserialize(self):
        message = PrivateRoomOperatorGranted.Response('room0')
        data = bytes.fromhex('0d0000009100000005000000726f6f6d30')
        assert PrivateRoomOperatorGranted.Response.deserialize(0, data) == message


class TestPrivateRoomOperatorRevoked:
    def test_PrivateRoomOperatorRevoked_Response_serialize(self):
        message = PrivateRoomOperatorRevoked.Response('room0')
        data = bytes.fromhex('0d0000009200000005000000726f6f6d30')
        assert message.serialize() == data

    def test_PrivateRoomOperatorRevoked_Response_deserialize(self):
        message = PrivateRoomOperatorRevoked.Response('room0')
        data = bytes.fromhex('0d0000009200000005000000726f6f6d30')
        assert PrivateRoomOperatorRevoked.Response.deserialize(0, data) == message


class TestPrivateRoomDropOperator:
    def test_PrivateRoomDropOperator_Request_serialize(self):
        message = PrivateRoomDropOperator.Request(room='room0')
        data = bytes.fromhex('0d0000009300000005000000726f6f6d30')
        assert message.serialize() == data

    def test_PrivateRoomDropOperator_Request_deserialize(self):
        message = PrivateRoomDropOperator.Request(room='room0')
        data = bytes.fromhex('0d0000009300000005000000726f6f6d30')
        assert PrivateRoomDropOperator.Request.deserialize(0, data) == message


class TestPrivateRoomOperators:
    def test_PrivateRoomOperators_Response_serialize(self):
        message = PrivateRoomOperators.Response(room='room0', usernames=['user0', 'user1'])
        data = bytes.fromhex('230000009400000005000000726f6f6d3002000000050000007573657230050000007573657231')
        assert message.serialize() == data

    def test_PrivateRoomOperators_Response_deserialize(self):
        message = PrivateRoomOperators.Response(room='room0', usernames=['user0', 'user1'])
        data = bytes.fromhex('230000009400000005000000726f6f6d3002000000050000007573657230050000007573657231')
        assert PrivateRoomOperators.Response.deserialize(0, data) == message


class TestPrivateChatMessageUsers:
    def test_PrivateChatMessageUsers_Request_serialize(self):
        message = PrivateChatMessageUsers.Request(usernames=['user0', 'user1'], message="Hello")
        data = bytes.fromhex('2300000095000000020000000500000075736572300500000075736572310500000048656c6c6f')
        assert message.serialize() == data

    def test_PrivateChatMessageUsers_Request_deserialize(self):
        message = PrivateChatMessageUsers.Request(usernames=['user0', 'user1'], message="Hello")
        data = bytes.fromhex('2300000095000000020000000500000075736572300500000075736572310500000048656c6c6f')
        assert PrivateChatMessageUsers.Request.deserialize(0, data) == message


class TestEnablePublicChat:
    def test_EnablePublicChat_Request_serialize(self):
        message = EnablePublicChat.Request()
        data = bytes.fromhex('0400000096000000')
        assert message.serialize() == data

    def test_EnablePublicChat_Request_deserialize(self):
        message = EnablePublicChat.Request()
        data = bytes.fromhex('0400000096000000')
        assert EnablePublicChat.Request.deserialize(0, data) == message


class TestDisablePublicChat:
    def test_DisablePublicChat_Request_serialize(self):
        message = DisablePublicChat.Request()
        data = bytes.fromhex('0400000097000000')
        assert message.serialize() == data

    def test_DisablePublicChat_Request_deserialize(self):
        message = DisablePublicChat.Request()
        data = bytes.fromhex('0400000097000000')
        assert DisablePublicChat.Request.deserialize(0, data) == message


class TestPublicChatMessage:
    def test_PublicChatMessage_Response_serialize(self):
        message = PublicChatMessage.Response(room='room0', username='user0', message="Hello")
        data = bytes.fromhex('1f0000009800000005000000726f6f6d300500000075736572300500000048656c6c6f')
        assert message.serialize() == data

    def test_PublicChatMessage_Response_deserialize(self):
        message = PublicChatMessage.Response(room='room0', username='user0', message="Hello")
        data = bytes.fromhex('1f0000009800000005000000726f6f6d300500000075736572300500000048656c6c6f')
        assert PublicChatMessage.Response.deserialize(0, data) == message


class TestGetSearchCorrelations:
    def test_GetSearchCorrelations_Request_serialize(self):
        message = GetSearchCorrelations.Request('Query')
        data = bytes.fromhex('0d00000099000000050000005175657279')
        assert message.serialize() == data

    def test_GetSearchCorrelations_Request_deserialize(self):
        message = GetSearchCorrelations.Request('Query')
        data = bytes.fromhex('0d00000099000000050000005175657279')
        assert GetSearchCorrelations.Request.deserialize(0, data) == message

    def test_GetSearchCorrelations_Response_serialize(self):
        message = GetSearchCorrelations.Response(
            query='Query', correlations=[SearchCorrelation('some', 7), SearchCorrelation('thing', -9)]
        )
        data = bytes.fromhex(
            '2a000000990000000500000051756572790200000004000000736f6d6507000000050000007468696e67f7ffffff'
        )
        assert message.serialize() == data

    def test_GetSearchCorrelations_Response_deserialize(self):
        message = GetSearchCorrelations.Response(
            query='Query', correlations=[SearchCorrelation('some', 7), SearchCorrelation('thing', -9)]
        )
        data = bytes.fromhex(
            '2a000000990000000500000051756572790200000004000000736f6d6507000000050000007468696e67f7ffffff'
        )
        assert GetSearchCorrelations.Response.deserialize(0, data) == message


class TestExcludedSearchPhrases:
    def test_ExcludedSearchPhrases_Response_serialize(self):
        message = ExcludedSearchPhrases.Response(phrases=['banned phrase'])
        data = bytes.fromhex('19000000a0000000010000000d00000062616e6e656420706872617365')
        assert message.serialize() == data

    def test_ExcludedSearchPhrases_Response_deserialize(self):
        message = ExcludedSearchPhrases.Response(phrases=['banned phrase'])
        data = bytes.fromhex('19000000a0000000010000000d00000062616e6e656420706872617365')
        assert ExcludedSearchPhrases.Response.deserialize(0, data) == message


class TestCannotConnect:
    def test_CannotConnect_Request_serialize(self):
        message = CannotConnect.Request(ticket=1234, username='user0')
        data = bytes.fromhex('11000000e9030000d2040000050000007573657230')
        assert message.serialize() == data

    def test_CannotConnect_Request_deserialize(self):
        message = CannotConnect.Request(ticket=1234, username='user0')
        data = bytes.fromhex('11000000e9030000d2040000050000007573657230')
        assert CannotConnect.Request.deserialize(0, data) == message

    # Response
    def test_CannotConnect_Response_serialize(self):
        message = CannotConnect.Response(ticket=1234)
        data = bytes.fromhex('08000000e9030000d2040000')
        assert message.serialize() == data

    def test_CannotConnect_Response_deserialize(self):
        message = CannotConnect.Response(ticket=1234)
        data = bytes.fromhex('08000000e9030000d2040000')
        assert CannotConnect.Response.deserialize(0, data) == message


class TestDeprecatedCannotCreateRoom:
    def test_DeprecatedCannotCreateRoom_Response_serialize(self):
        message = DeprecatedCannotCreateRoom.Response(room='room0')
        data = bytes.fromhex('0d000000ea03000005000000726f6f6d30')
        assert message.serialize() == data

    def test_DeprecatedCannotCreateRoom_Response_deserialize(self):
        message = DeprecatedCannotCreateRoom.Response(room='room0')
        data = bytes.fromhex('0d000000ea03000005000000726f6f6d30')
        assert ServerMessage.deserialize_response(data) == message


class TestCannotCreateRoom:
    def test_CannotCreateRoom_Response_serialize(self):
        message = CannotCreateRoom.Response(room='room0')
        data = bytes.fromhex('0d000000eb03000005000000726f6f6d30')
        assert message.serialize() == data

    def test_CannotCreateRoom_Response_deserialize_withUsername(self):
        message = CannotCreateRoom.Response(room='room0')
        data = bytes.fromhex('0d000000eb03000005000000726f6f6d30')
        assert CannotCreateRoom.Response.deserialize(0, data) == message


class TestGetChildRooms:
    def test_GetChildRooms_Request_serialize(self):
        message = GetChildRooms.Request(room_id=1)
        data = bytes.fromhex('080000000800000001000000')
        assert message.serialize() == data

    def test_GetChildRooms_Request_deserialize(self):
        message = GetChildRooms.Request(room_id=1)
        data = bytes.fromhex('080000000800000001000000')
        assert ServerMessage.deserialize_request(data) == message

    def test_GetChildRooms_Response_serialize(self):
        message = GetChildRooms.Response(
            room_id=1,
            rooms=[
                RoomInfo(
                    parent_id=1,
                    id=2,
                    name='room0',
                    is_temporary=True,
                    permanent_rooms=3,
                    temporary_rooms=4,
                    user_count=5,
                )
            ],
        )
        data = bytes.fromhex(
            '2a000000080000000100000001000000010000000200000005000000726f6f6d3001030000000400000005000000'
        )
        assert message.serialize() == data

    def test_GetChildRooms_Response_deserialize(self):
        message = GetChildRooms.Response(
            room_id=1,
            rooms=[
                RoomInfo(
                    parent_id=1,
                    id=2,
                    name='room0',
                    is_temporary=True,
                    permanent_rooms=3,
                    temporary_rooms=4,
                    user_count=5,
                )
            ],
        )
        data = bytes.fromhex(
            '2a000000080000000100000001000000010000000200000005000000726f6f6d3001030000000400000005000000'
        )
        assert ServerMessage.deserialize_response(data) == message


class TestGetTemporaryChildRooms:
    def test_GetTemporaryChildRooms_Request_serialize(self):
        message = GetTemporaryChildRooms.Request(room_id=1)
        data = bytes.fromhex('080000000900000001000000')
        assert message.serialize() == data

    def test_GetTemporaryChildRooms_Request_deserialize(self):
        message = GetTemporaryChildRooms.Request(room_id=1)
        data = bytes.fromhex('080000000900000001000000')
        assert ServerMessage.deserialize_request(data) == message

    def test_GetTemporaryChildRooms_Response_serialize(self):
        message = GetTemporaryChildRooms.Response(
            room_id=1,
            rooms=[
                RoomInfo(
                    parent_id=1,
                    id=2,
                    name='room0',
                    is_temporary=True,
                    permanent_rooms=3,
                    temporary_rooms=4,
                    user_count=5,
                )
            ],
        )
        data = bytes.fromhex(
            '2a000000090000000100000001000000010000000200000005000000726f6f6d3001030000000400000005000000'
        )
        assert message.serialize() == data

    def test_GetTemporaryChildRooms_Response_deserialize(self):
        message = GetTemporaryChildRooms.Response(
            room_id=1,
            rooms=[
                RoomInfo(
                    parent_id=1,
                    id=2,
                    name='room0',
                    is_temporary=True,
                    permanent_rooms=3,
                    temporary_rooms=4,
                    user_count=5,
                )
            ],
        )
        data = bytes.fromhex(
            '2a000000090000000100000001000000010000000200000005000000726f6f6d3001030000000400000005000000'
        )
        assert ServerMessage.deserialize_response(data) == message


class TestCreateRoom:
    def test_CreateRoom_Request_serialize(self):
        message = CreateRoom.Request(parent_id=1, name='room0', password='pass0')
        data = bytes.fromhex('1a0000000a0000000100000005000000726f6f6d30050000007061737330')
        assert message.serialize() == data

    def test_CreateRoom_Request_deserialize(self):
        message = CreateRoom.Request(parent_id=1, name='room0', password='pass0')
        data = bytes.fromhex('1a0000000a0000000100000005000000726f6f6d30050000007061737330')
        assert ServerMessage.deserialize_request(data) == message

    def test_CreateRoom_Request_repr_omitsPassword(self):
        assert 'pass0' not in repr(CreateRoom.Request(1, 'room0', 'pass0'))


class TestRegisterAccount:
    def test_RegisterAccount_Request_serialize(self):
        message = RegisterAccount.Request(username='user0', password='pass0', client_version=43)
        data = bytes.fromhex('1a000000180000000500000075736572300500000070617373302b000000')
        assert message.serialize() == data

    def test_RegisterAccount_Request_deserialize(self):
        message = RegisterAccount.Request(username='user0', password='pass0', client_version=43)
        data = bytes.fromhex('1a000000180000000500000075736572300500000070617373302b000000')
        assert ServerMessage.deserialize_request(data) == message

    def test_RegisterAccount_Response_serialize(self):
        message = RegisterAccount.Response(success=True)
        data = bytes.fromhex('050000001800000001')
        assert message.serialize() == data

    def test_RegisterAccount_Response_deserialize(self):
        message = RegisterAccount.Response(success=True)
        data = bytes.fromhex('050000001800000001')
        assert ServerMessage.deserialize_response(data) == message

    def test_RegisterAccount_Request_repr_omitsPassword(self):
        assert 'pass0' not in repr(RegisterAccount.Request('user0', 'pass0', 43))


class TestGetRoomInfo:
    def test_GetRoomInfo_Request_serialize(self):
        message = GetRoomInfo.Request(room_id=2)
        data = bytes.fromhex('080000001d00000002000000')
        assert message.serialize() == data

    def test_GetRoomInfo_Request_deserialize(self):
        message = GetRoomInfo.Request(room_id=2)
        data = bytes.fromhex('080000001d00000002000000')
        assert ServerMessage.deserialize_request(data) == message

    def test_GetRoomInfo_Response_serialize(self):
        message = GetRoomInfo.Response(
            room_id=2,
            is_found=True,
            room=RoomInfo(
                parent_id=1, id=2, name='room0', is_temporary=True, permanent_rooms=3, temporary_rooms=4, user_count=5
            ),
        )
        data = bytes.fromhex('270000001d0000000200000001010000000200000005000000726f6f6d3001030000000400000005000000')
        assert message.serialize() == data

    def test_GetRoomInfo_Response_deserialize(self):
        message = GetRoomInfo.Response(
            room_id=2,
            is_found=True,
            room=RoomInfo(
                parent_id=1, id=2, name='room0', is_temporary=True, permanent_rooms=3, temporary_rooms=4, user_count=5
            ),
        )
        data = bytes.fromhex('270000001d0000000200000001010000000200000005000000726f6f6d3001030000000400000005000000')
        assert ServerMessage.deserialize_response(data) == message

    def test_GetRoomInfo_Response_notFound_serialize(self):
        message = GetRoomInfo.Response(room_id=2, is_found=False)
        data = bytes.fromhex('090000001d0000000200000000')
        assert message.serialize() == data

    def test_GetRoomInfo_Response_notFound_deserialize(self):
        message = GetRoomInfo.Response(room_id=2, is_found=False)
        data = bytes.fromhex('090000001d0000000200000000')
        assert ServerMessage.deserialize_response(data) == message


class TestJoinRoomByName:
    def test_JoinRoomByName_Request_serialize(self):
        message = JoinRoomByName.Request(name='room0', password='pass0')
        data = bytes.fromhex('160000001f00000005000000726f6f6d30050000007061737330')
        assert message.serialize() == data

    def test_JoinRoomByName_Request_deserialize(self):
        message = JoinRoomByName.Request(name='room0', password='pass0')
        data = bytes.fromhex('160000001f00000005000000726f6f6d30050000007061737330')
        assert ServerMessage.deserialize_request(data) == message

    def test_JoinRoomByName_Request_repr_omitsPassword(self):
        assert 'pass0' not in repr(JoinRoomByName.Request('room0', 'pass0'))


class TestDeprecatedRoomTicker:
    def test_DeprecatedRoomTicker_Response_serialize(self):
        message = DeprecatedRoomTicker.Response(room_id=1, username='user0', ticker='hello')
        data = bytes.fromhex('1a00000025000000010000000500000075736572300500000068656c6c6f')
        assert message.serialize() == data

    def test_DeprecatedRoomTicker_Response_deserialize(self):
        message = DeprecatedRoomTicker.Response(room_id=1, username='user0', ticker='hello')
        data = bytes.fromhex('1a00000025000000010000000500000075736572300500000068656c6c6f')
        assert ServerMessage.deserialize_response(data) == message


class TestUploadSlotsFull:
    def test_UploadSlotsFull_Request_serialize(self):
        message = UploadSlotsFull.Request(slots_full=1)
        data = bytes.fromhex('080000002800000001000000')
        assert message.serialize() == data

    def test_UploadSlotsFull_Request_deserialize(self):
        message = UploadSlotsFull.Request(slots_full=1)
        data = bytes.fromhex('080000002800000001000000')
        assert ServerMessage.deserialize_request(data) == message

    def test_UploadSlotsFull_Response_serialize(self):
        message = UploadSlotsFull.Response(username='user0', slots_full=1)
        data = bytes.fromhex('110000002800000005000000757365723001000000')
        assert message.serialize() == data

    def test_UploadSlotsFull_Response_deserialize(self):
        message = UploadSlotsFull.Response(username='user0', slots_full=1)
        data = bytes.fromhex('110000002800000005000000757365723001000000')
        assert ServerMessage.deserialize_response(data) == message


class TestPlaceInQueueRequest:
    def test_PlaceInQueueRequest_Request_serialize(self):
        message = PlaceInQueueRequest.Request(username='user0', transfer_id=1000)
        data = bytes.fromhex('110000003b000000050000007573657230e8030000')
        assert message.serialize() == data

    def test_PlaceInQueueRequest_Request_deserialize(self):
        message = PlaceInQueueRequest.Request(username='user0', transfer_id=1000)
        data = bytes.fromhex('110000003b000000050000007573657230e8030000')
        assert ServerMessage.deserialize_request(data) == message

    def test_PlaceInQueueRequest_Response_serialize(self):
        message = PlaceInQueueRequest.Response(username='user0', transfer_id=1000)
        data = bytes.fromhex('110000003b000000050000007573657230e8030000')
        assert message.serialize() == data

    def test_PlaceInQueueRequest_Response_deserialize(self):
        message = PlaceInQueueRequest.Response(username='user0', transfer_id=1000)
        data = bytes.fromhex('110000003b000000050000007573657230e8030000')
        assert ServerMessage.deserialize_response(data) == message


class TestPlaceInQueueReply:
    def test_PlaceInQueueReply_Request_serialize(self):
        message = PlaceInQueueReply.Request(username='user0', transfer_id=1000, place=-1)
        data = bytes.fromhex('150000003c000000050000007573657230e8030000ffffffff')
        assert message.serialize() == data

    def test_PlaceInQueueReply_Request_deserialize(self):
        message = PlaceInQueueReply.Request(username='user0', transfer_id=1000, place=-1)
        data = bytes.fromhex('150000003c000000050000007573657230e8030000ffffffff')
        assert ServerMessage.deserialize_request(data) == message

    def test_PlaceInQueueReply_Response_serialize(self):
        message = PlaceInQueueReply.Response(username='user0', transfer_id=1000, place=-1)
        data = bytes.fromhex('150000003c000000050000007573657230e8030000ffffffff')
        assert message.serialize() == data

    def test_PlaceInQueueReply_Response_deserialize(self):
        message = PlaceInQueueReply.Response(username='user0', transfer_id=1000, place=-1)
        data = bytes.fromhex('150000003c000000050000007573657230e8030000ffffffff')
        assert ServerMessage.deserialize_response(data) == message


class TestRoomUsers:
    def test_RoomUsers_Response_serialize(self):
        message = RoomUsers.Response(
            room_id=1,
            users=['user0'],
            users_status=[2],
            users_stats=[UserStats(avg_speed=1, uploads=2, shared_file_count=3, shared_folder_count=4)],
            users_slots_full=[1],
        )
        data = bytes.fromhex(
            '3d0000003d000000010000000100000005000000757365723001000000020000000100000001000000020000000000000003000000040000000100000001000000'
        )
        assert message.serialize() == data

    def test_RoomUsers_Response_deserialize(self):
        message = RoomUsers.Response(
            room_id=1,
            users=['user0'],
            users_status=[2],
            users_stats=[UserStats(avg_speed=1, uploads=2, shared_file_count=3, shared_folder_count=4)],
            users_slots_full=[1],
        )
        data = bytes.fromhex(
            '3d0000003d000000010000000100000005000000757365723001000000020000000100000001000000020000000000000003000000040000000100000001000000'
        )
        assert ServerMessage.deserialize_response(data) == message


class TestInitDistributedConnection:
    def test_InitDistributedConnection_Request_serialize(self):
        message = InitDistributedConnection.Request()
        data = bytes.fromhex('0400000050000000')
        assert message.serialize() == data

    def test_InitDistributedConnection_Request_deserialize(self):
        message = InitDistributedConnection.Request()
        data = bytes.fromhex('0400000050000000')
        assert ServerMessage.deserialize_request(data) == message


class TestGetDistributedNodes:
    def test_GetDistributedNodes_Request_serialize(self):
        message = GetDistributedNodes.Request()
        data = bytes.fromhex('0400000052000000')
        assert message.serialize() == data

    def test_GetDistributedNodes_Request_deserialize(self):
        message = GetDistributedNodes.Request()
        data = bytes.fromhex('0400000052000000')
        assert ServerMessage.deserialize_request(data) == message

    def test_GetDistributedNodes_Response_serialize(self):
        message = GetDistributedNodes.Response(
            nodes=[DistributedNode(username='user0', ip='1.2.3.4', port=5534, parent_ip='4.3.2.1')]
        )
        data = bytes.fromhex('1d0000005200000001000000050000007573657230040302019e15000001020304')
        assert message.serialize() == data

    def test_GetDistributedNodes_Response_deserialize(self):
        message = GetDistributedNodes.Response(
            nodes=[DistributedNode(username='user0', ip='1.2.3.4', port=5534, parent_ip='4.3.2.1')]
        )
        data = bytes.fromhex('1d0000005200000001000000050000007573657230040302019e15000001020304')
        assert ServerMessage.deserialize_response(data) == message


class TestSearchRoutingMode:
    def test_SearchRoutingMode_Response_serialize(self):
        message = SearchRoutingMode.Response(mode=1)
        data = bytes.fromhex('080000005500000001000000')
        assert message.serialize() == data

    def test_SearchRoutingMode_Response_deserialize(self):
        message = SearchRoutingMode.Response(mode=1)
        data = bytes.fromhex('080000005500000001000000')
        assert ServerMessage.deserialize_response(data) == message


class TestRoomNotFound:
    def test_RoomNotFound_Response_serialize(self):
        message = RoomNotFound.Response(room_id=1)
        data = bytes.fromhex('08000000e803000001000000')
        assert message.serialize() == data

    def test_RoomNotFound_Response_deserialize(self):
        message = RoomNotFound.Response(room_id=1)
        data = bytes.fromhex('08000000e803000001000000')
        assert ServerMessage.deserialize_response(data) == message


# Peer Initialization messages


class TestPeerPierceFirewall:
    def test_PeerPierceFirewall_Request_serialize(self):
        message = PeerPierceFirewall.Request(1000)
        data = bytes.fromhex('0500000000e8030000')
        assert message.serialize() == data

    def test_PeerPierceFirewall_Request_deserialize(self):
        message = PeerPierceFirewall.Request(1000)
        data = bytes.fromhex('0500000000e8030000')
        assert PeerPierceFirewall.Request.deserialize(0, data) == message


class TestPeerInit:
    def test_PeerInit_Request_serialize(self):
        message = PeerInit.Request(username='user0', typ='D', ticket=1000)
        data = bytes.fromhex('13000000010500000075736572300100000044e8030000')
        assert message.serialize() == data

    def test_PeerInit_Request_deserialize_uint32(self):
        message = PeerInit.Request(username='user0', typ='D', ticket=1000)
        data = bytes.fromhex('13000000010500000075736572300100000044e8030000')
        assert PeerInit.Request.deserialize(0, data) == message

    def test_PeerInit_Request_deserialize_uint64(self):
        message = PeerInit.Request(username='user0', typ='D', ticket=1000)
        data = bytes.fromhex('13000000010500000075736572300100000044e803000000000000')
        assert PeerInit.Request.deserialize(0, data) == message


# Peer messages


class TestPeerSharesRequest:
    def test_PeerSharesRequest_Request_serialize(self):
        message = PeerSharesRequest.Request()
        data = bytes.fromhex('0400000004000000')
        assert message.serialize() == data

    def test_PeerSharesRequest_Request_deserialize(self):
        message = PeerSharesRequest.Request()
        data = bytes.fromhex('0400000004000000')
        assert PeerSharesRequest.Request.deserialize(0, data) == message


class TestPeerSharesReply:
    MESSAGE = PeerSharesReply.Request(
        directories=[
            DirectoryData(
                name="C:\\dir0",
                files=[
                    FileData(
                        unknown=0,
                        filename="song0.mp3",
                        filesize=1000000,
                        extension='mp3',
                        attributes=[Attribute(1, 320), Attribute(2, 3000)],
                    )
                ],
            )
        ]
    )
    DATA = bytes.fromhex(
        '4100000005000000789c6364606060076267ab9894cc22034620938113888bf3f3d20df4720b8c1d9cf841620ccc400ce4320129902207200162efe006cb3200005766082d'
    )
    DATA_ZLIB_NG = bytes.fromhex(
        '4a00000005000000789c636460606067606070b68a49c92c326064606060e064606028cecf4b37d0cb2d307670e207893130333030e416183331303080143930323080d83bb8c1b20c005766082d'
    )

    MESSAGE_LOCKED = PeerSharesReply.Request(
        directories=[
            DirectoryData(
                name="C:\\dir0",
                files=[
                    FileData(
                        unknown=1,
                        filename="song0.mp3",
                        filesize=1000000,
                        extension='mp3',
                        attributes=[Attribute(1, 320), Attribute(2, 3000)],
                    )
                ],
            )
        ],
        locked_directories=[
            DirectoryData(
                name="C:\\locked_dir0",
                files=[
                    FileData(
                        unknown=1,
                        filename="locked_song0.mp3",
                        filesize=1000000,
                        extension='mp3',
                        attributes=[Attribute(1, 320), Attribute(2, 3000)],
                    )
                ],
            )
        ],
    )
    DATA_LOCKED = bytes.fromhex(
        '5400000005000000789c6364606060076267ab9894cc220346209391134814e7e7a51be8e516183b38f1338000331003b94c200540ec002440ec1ddc6059b0181fc49c9cfce4ecd49478b8710240022a468aa9008ea3160b'
    )
    DATA_LOCKED_ZLIB_NG = bytes.fromhex(
        '5f00000005000000789c636460606067606070b68a49c92c326064606060e464606028cecf4b37d0cb2d307670e267000166060686dc026326900206060607460606107b073758162cc6073127273f393b35251e6e9c00030303548c1453018ea3160b'
    )

    def test_PeerSharesReply_Request_serialize_withoutLockedResults(self):
        message = self.MESSAGE
        data = self.DATA if not IS_ZLIB_NG else self.DATA_ZLIB_NG
        assert message.serialize() == data

    @pytest.mark.parametrize('data', [DATA, DATA_ZLIB_NG])
    def test_PeerSharesReply_Request_deserialize_withoutLockedResults(
        self,
        data: bytes,
    ):

        message = self.MESSAGE
        assert PeerSharesReply.Request.deserialize(0, data) == message

    def test_PeerSharesReply_Request_serialize_withLockedResults(self):
        message = self.MESSAGE_LOCKED
        data = self.DATA_LOCKED if not IS_ZLIB_NG else self.DATA_LOCKED_ZLIB_NG
        assert message.serialize() == data

    @pytest.mark.parametrize('data', [DATA_LOCKED, DATA_LOCKED_ZLIB_NG])
    def test_PeerSharesReply_Request_deserialize_withLockedResults(
        self,
        data: bytes,
    ):

        message = self.MESSAGE_LOCKED
        assert PeerSharesReply.Request.deserialize(0, data) == message

    def test_PeerSharesReply_Request_withAttributeTranslationTable(self):
        message = PeerSharesReply.Request(
            directories=[],
            attribute_translation_table=[
                AttributeTranslationTableEntry(42, 'LAME 3.98'),
                AttributeTranslationTableEntry(43, 'LAME 3.99'),
            ],
            locked_directories=[],
        )
        # Table followed by the empty locked list
        expected = bytes.fromhex('020000002a000000090000004c414d4520332e39382b000000090000004c414d4520332e393900000000')

        data = message.serialize()

        # Skip the message length and code, these are not compressed
        assert zlib.decompress(data[8:]).endswith(expected)
        assert PeerSharesReply.Request.deserialize(0, data) == message

    def test_PeerSharesReply_Request_deserialize_withoutTranslationTable(self):
        data = bytes.fromhex('1100000005000000010000000100000061' + '00000000')
        message = PeerSharesReply.Request.deserialize(0, data, decompress=False)
        assert message == PeerSharesReply.Request(directories=[DirectoryData('a', [])])
        assert message.attribute_translation_table == []
        assert message.locked_directories is None

        # The table is always sent
        assert message.serialize(compress=False)[4:] == data[4:] + bytes(4)


class TestPeerSearchReply:
    MESSAGE = PeerSearchReply.Request(
        username='user0',
        ticket=1234,
        results=[
            FileData(
                unknown=1,
                filename="C:\\dir0\\song0.mp3",
                filesize=10000000,
                extension='mp3',
                attributes=[Attribute(1, 320), Attribute(2, 100)],
            )
        ],
        has_slots_free=True,
        avg_speed=1000,
        queue_size=5,
    )
    DATA = bytes.fromhex(
        '4c00000009000000789c63656060282d4e2d32b8c4c2c0c008e4300a020967ab9894cc228398e2fcbc7403bddc02e38669331840801988815c2606886207200162a780f82f8092ac0c100000bd030d03'
    )
    DATA_ZLIB_NG = bytes.fromhex(
        '5700000009000000789c63656060282d4e2d32b8c4c2c0c0c8c0c0c028c8c0c0e06c159392596410539c9f976ea0975b60dc306d06030830333030e416183381143230303830323080d82920fe0b66060656b02a060600bd030d03'
    )

    MESSAGE_LOCKED = PeerSearchReply.Request(
        username='user0',
        ticket=1234,
        results=[
            FileData(
                unknown=1,
                filename="C:\\dir0\\song0.mp3",
                filesize=10000000,
                extension='mp3',
                attributes=[Attribute(1, 320), Attribute(2, 100)],
            )
        ],
        has_slots_free=True,
        avg_speed=1000,
        queue_size=5,
        locked_results=[
            FileData(
                unknown=1,
                filename="C:\\dir0\\locked_song0.mp3",
                filesize=10000000,
                extension='mp3',
                attributes=[Attribute(1, 320), Attribute(2, 100)],
            )
        ],
    )
    DATA_LOCKED = bytes.fromhex(
        '5b00000009000000789c63656060282d4e2d32b8c4c2c0c008e4300a020967ab9894cc228398e2fcbc7403bddc02e38669331840801988815c2606886207200162a780f82f8092ac0c1000364902c9a49cfce4ecd49478520c040026fe1922'
    )
    DATA_LOCKED_ZLIB_NG = bytes.fromhex(
        '6400000009000000789c63656060282d4e2d32b8c4c2c0c0c8c0c0c028c8c0c0e06c159392596410539c9f976ea0975b60dc306d06030830333030e416183381143230303830323080d82920fe0b66060656b02aa849124826e5e42767a7a6c49362200026fe1922'
    )

    def test_PeerSearchReply_Request_serialize_withoutLockedResults(self):
        message = self.MESSAGE
        data = self.DATA if not IS_ZLIB_NG else self.DATA_ZLIB_NG
        assert message.serialize() == data

    @pytest.mark.parametrize('data', [DATA, DATA_ZLIB_NG])
    def test_PeerSearchReply_Request_deserialize_withoutLockedResults(
        self,
        data: bytes,
    ):

        message = self.MESSAGE
        assert PeerSearchReply.Request.deserialize(0, data) == message

    def test_PeerSearchReply_Request_serialize_withLockedResults(self):
        message = self.MESSAGE_LOCKED
        data = self.DATA_LOCKED if not IS_ZLIB_NG else self.DATA_LOCKED_ZLIB_NG
        assert message.serialize() == data

    @pytest.mark.parametrize('data', [DATA_LOCKED, DATA_LOCKED_ZLIB_NG])
    def test_PeerSearchReply_Request_deserialize_withLockedResults(
        self,
        data: bytes,
    ):

        message = self.MESSAGE_LOCKED
        assert PeerSearchReply.Request.deserialize(0, data) == message

    def test_PeerSearchReply_Request_withAttributeTranslationTable(self):
        message = PeerSearchReply.Request(
            username='user0',
            ticket=1234,
            results=[],
            has_slots_free=True,
            avg_speed=1000,
            queue_size=5,
            attribute_translation_table=[
                AttributeTranslationTableEntry(42, 'LAME 3.98'),
                AttributeTranslationTableEntry(43, 'LAME 3.99'),
            ],
            locked_results=[],
        )
        # Table followed by the empty locked list
        expected = bytes.fromhex('020000002a000000090000004c414d4520332e39382b000000090000004c414d4520332e393900000000')

        data = message.serialize()

        # Skip the message length and code, these are not compressed
        assert zlib.decompress(data[8:]).endswith(expected)
        assert PeerSearchReply.Request.deserialize(0, data) == message

    def test_PeerSearchReply_Request_deserialize_withoutTranslationTable(self):
        data = bytes.fromhex('1a00000009000000010000006101000000' + '00000000' + '01' + '02000000' + '03000000')
        message = PeerSearchReply.Request.deserialize(0, data, decompress=False)
        assert message == PeerSearchReply.Request(
            username='a', ticket=1, results=[], has_slots_free=True, avg_speed=2, queue_size=3
        )
        assert message.attribute_translation_table == []
        assert message.locked_results is None

        # The table is always sent
        assert message.serialize(compress=False)[4:] == data[4:] + bytes(4)


class TestPeerUserInfoRequest:
    def test_PeerUserInfoRequest_Request_serialize(self):
        message = PeerUserInfoRequest.Request()
        data = bytes.fromhex('040000000f000000')
        assert message.serialize() == data

    def test_PeerUserInfoRequest_Request_deserialize(self):
        message = PeerUserInfoRequest.Request()
        data = bytes.fromhex('040000000f000000')
        assert PeerUserInfoRequest.Request.deserialize(0, data) == message


class TestPeerUserInfoReply:
    def test_PeerUserInfoReply_Request_serialize_withoutPicture(self):
        message = PeerUserInfoReply.Request(
            description="description", has_picture=False, upload_slots=5, queue_size=10, has_slots_free=True
        )
        data = bytes.fromhex('1d000000100000000b0000006465736372697074696f6e00050000000a00000001')
        assert message.serialize() == data

    def test_PeerUserInfoReply_Request_deserialize_withoutPicture(self):
        message = PeerUserInfoReply.Request(
            description="description", has_picture=False, upload_slots=5, queue_size=10, has_slots_free=True
        )
        data = bytes.fromhex('1d000000100000000b0000006465736372697074696f6e00050000000a00000001')
        assert PeerUserInfoReply.Request.deserialize(0, data) == message

    def test_PeerUserInfoReply_Request_serialize_withoutPictureWithPermissions(self):
        message = PeerUserInfoReply.Request(
            description="description",
            has_picture=False,
            upload_slots=5,
            queue_size=10,
            has_slots_free=True,
            upload_permissions=0,
        )
        data = bytes.fromhex('21000000100000000b0000006465736372697074696f6e00050000000a0000000100000000')
        assert message.serialize() == data

    def test_PeerUserInfoReply_Request_deserialize_withoutPictureWithPermissions(self):
        message = PeerUserInfoReply.Request(
            description="description",
            has_picture=False,
            upload_slots=5,
            queue_size=10,
            has_slots_free=True,
            upload_permissions=0,
        )
        data = bytes.fromhex('21000000100000000b0000006465736372697074696f6e00050000000a0000000100000000')
        assert PeerUserInfoReply.Request.deserialize(0, data) == message

    def test_PeerUserInfoReply_Request_serialize_withPicture(self):
        message = PeerUserInfoReply.Request(
            description="description",
            has_picture=True,
            picture=bytes.fromhex('AABBCCDDEE'),
            upload_slots=5,
            queue_size=10,
            has_slots_free=True,
        )
        data = bytes.fromhex('26000000100000000b0000006465736372697074696f6e0105000000aabbccddee050000000a00000001')
        assert message.serialize() == data

    def test_PeerUserInfoReply_Request_deserialize_withPicture(self):
        message = PeerUserInfoReply.Request(
            description="description",
            has_picture=True,
            picture=bytes.fromhex('AABBCCDDEE'),
            upload_slots=5,
            queue_size=10,
            has_slots_free=True,
        )
        data = bytes.fromhex('26000000100000000b0000006465736372697074696f6e0105000000aabbccddee050000000a00000001')
        assert PeerUserInfoReply.Request.deserialize(0, data) == message

    def test_PeerUserInfoReply_Request_serialize_withPictureWithPermissions(self):
        message = PeerUserInfoReply.Request(
            description="description",
            has_picture=True,
            picture=bytes.fromhex('AABBCCDDEE'),
            upload_slots=5,
            queue_size=10,
            has_slots_free=True,
            upload_permissions=3,
        )
        data = bytes.fromhex(
            '2a000000100000000b0000006465736372697074696f6e0105000000aabbccddee050000000a0000000103000000'
        )
        assert message.serialize() == data

    def test_PeerUserInfoReply_Request_deserialize_withPictureWithPermissions(self):
        message = PeerUserInfoReply.Request(
            description="description",
            has_picture=True,
            picture=bytes.fromhex('AABBCCDDEE'),
            upload_slots=5,
            queue_size=10,
            has_slots_free=True,
            upload_permissions=3,
        )
        data = bytes.fromhex(
            '2a000000100000000b0000006465736372697074696f6e0105000000aabbccddee050000000a0000000103000000'
        )
        assert PeerUserInfoReply.Request.deserialize(0, data) == message


class TestPeerDirectoryContentsRequest:
    def test_PeerDirectoryContentsRequest_Request_serialize(self):
        message = PeerDirectoryContentsRequest.Request(ticket=1234, directory='C:\\dir0')
        data = bytes.fromhex('1300000024000000d204000007000000433a5c64697230')
        assert message.serialize() == data

    def test_PeerDirectoryContentsRequest_Request_deserialize(self):
        message = PeerDirectoryContentsRequest.Request(ticket=1234, directory='C:\\dir0')
        data = bytes.fromhex('1300000024000000d204000007000000433a5c64697230')
        assert PeerDirectoryContentsRequest.Request.deserialize(0, data) == message


class TestPeerDirectoryContentsReply:
    MESSAGE = PeerDirectoryContentsReply.Request(
        ticket=1234,
        directory='C:\\dir0',
        directories=[
            DirectoryData(
                name='C:\\dir0',
                files=[
                    FileData(
                        unknown=1,
                        filename='song0.mp3',
                        filesize=1000000,
                        extension='mp3',
                        attributes=[Attribute(1, 320), Attribute(0, 1000)],
                    )
                ],
            )
        ],
    )
    DATA = bytes.fromhex(
        '4100000025000000789cbbc4c2c0c0cec0c0e06c1593925964c0c880c165e40412c5f979e9067ab905c60e4efc0c20c00cc4402e134801103b308245195e00c501231c0b79'
    )
    DATA_ZLIB_NG = bytes.fromhex(
        '4900000025000000789cbbc4c2c0c0cec0c0e06c1593925964c0c880c165e464606028cecf4b37d0cb2d307670e267000166060686dc02632690020606060710c1c0c0f08299810100231c0b79'
    )

    def test_PeerDirectoryContentsReply_Request_serialize(self):
        message = self.MESSAGE
        data = self.DATA if not IS_ZLIB_NG else self.DATA_ZLIB_NG
        assert message.serialize() == data

    @pytest.mark.parametrize('data', [DATA, DATA_ZLIB_NG])
    def test_PeerDirectoryContentsReply_Request_deserialize(self, data: bytes):
        message = self.MESSAGE
        assert PeerDirectoryContentsReply.Request.deserialize(0, data) == message


class TestPeerTransferRequest:
    def test_PeerTransferRequest_Request_serialize_withoutFilesize(self):
        message = PeerTransferRequest.Request(direction=1, ticket=1234, filename="C:\\dir0\\song0.mp3")
        data = bytes.fromhex('210000002800000001000000d204000011000000433a5c646972305c736f6e67302e6d7033')
        assert message.serialize() == data

    def test_PeerTransferRequest_Request_deserialize_withoutFilesize(self):
        message = PeerTransferRequest.Request(direction=1, ticket=1234, filename="C:\\dir0\\song0.mp3")
        data = bytes.fromhex('210000002800000001000000d204000011000000433a5c646972305c736f6e67302e6d7033')
        assert PeerTransferRequest.Request.deserialize(0, data) == message

    def test_PeerTransferRequest_Request_serialize_withFilesize(self):
        message = PeerTransferRequest.Request(direction=1, ticket=1234, filename="C:\\dir0\\song0.mp3", filesize=100000)
        data = bytes.fromhex(
            '290000002800000001000000d204000011000000433a5c646972305c736f6e67302e6d7033a086010000000000'
        )
        assert message.serialize() == data

    def test_PeerTransferRequest_Request_deserialize_withFilesize(self):
        message = PeerTransferRequest.Request(direction=1, ticket=1234, filename="C:\\dir0\\song0.mp3", filesize=100000)
        data = bytes.fromhex(
            '290000002800000001000000d204000011000000433a5c646972305c736f6e67302e6d7033a086010000000000'
        )
        assert PeerTransferRequest.Request.deserialize(0, data) == message


class TestPeerTransferReply:
    def test_PeerTransferReply_Request_serialize_withoutExtra(self):
        message = PeerTransferReply.Request(ticket=1234, allowed=False)
        data = bytes.fromhex('0900000029000000d204000000')
        assert message.serialize() == data

    def test_PeerTransferReply_Request_deserialize_withoutExtra(self):
        message = PeerTransferReply.Request(ticket=1234, allowed=False)
        data = bytes.fromhex('0900000029000000d204000000')
        assert PeerTransferReply.Request.deserialize(0, data) == message

    def test_PeerTransferReply_Request_serialize_withFilesize(self):
        message = PeerTransferReply.Request(ticket=1234, allowed=True, filesize=1000000)
        data = bytes.fromhex('1100000029000000d20400000140420f0000000000')
        assert message.serialize() == data

    def test_PeerTransferReply_Request_deserialize_withFilesize(self):
        message = PeerTransferReply.Request(ticket=1234, allowed=True, filesize=1000000)
        data = bytes.fromhex('1100000029000000d20400000140420f0000000000')
        assert PeerTransferReply.Request.deserialize(0, data) == message

    def test_PeerTransferReply_Request_serialize_withReason(self):
        message = PeerTransferReply.Request(ticket=1234, allowed=False, reason='Cancelled')
        data = bytes.fromhex('1600000029000000d2040000000900000043616e63656c6c6564')
        assert message.serialize() == data

    def test_PeerTransferReply_Request_deserialize_withReason(self):
        message = PeerTransferReply.Request(ticket=1234, allowed=False, reason='Cancelled')
        data = bytes.fromhex('1600000029000000d2040000000900000043616e63656c6c6564')
        assert PeerTransferReply.Request.deserialize(0, data) == message


class TestPeerUploadPlaceholder:
    def test_PeerUploadPlaceholder_Request_serialize(self):
        message = PeerUploadPlaceholder.Request(filename="C:\\dir0\\song0.mp3")
        data = bytes.fromhex('190000002a00000011000000433a5c646972305c736f6e67302e6d7033')
        assert message.serialize() == data

    def test_PeerUploadPlaceholder_Request_deserialize(self):
        message = PeerUploadPlaceholder.Request(filename="C:\\dir0\\song0.mp3")
        data = bytes.fromhex('190000002a00000011000000433a5c646972305c736f6e67302e6d7033')
        assert PeerUploadPlaceholder.Request.deserialize(0, data) == message
        assert PeerMessage.deserialize_request(data) == message


class TestPeerTransferQueue:
    def test_PeerTransferQueue_Request_serialize(self):
        message = PeerTransferQueue.Request(filename="C:\\dir0\\song0.mp3")
        data = bytes.fromhex('190000002b00000011000000433a5c646972305c736f6e67302e6d7033')
        assert message.serialize() == data

    def test_PeerTransferQueue_Request_deserialize(self):
        message = PeerTransferQueue.Request(filename="C:\\dir0\\song0.mp3")
        data = bytes.fromhex('190000002b00000011000000433a5c646972305c736f6e67302e6d7033')
        assert PeerTransferQueue.Request.deserialize(0, data) == message


class TestPeerPlaceInQueueReply:
    def test_PeerPlaceInQueueReply_Request_serialize(self):
        message = PeerPlaceInQueueReply.Request(filename="C:\\dir0\\song0.mp3", place=10)
        data = bytes.fromhex('1d0000002c00000011000000433a5c646972305c736f6e67302e6d70330a000000')
        assert message.serialize() == data

    def test_PeerPlaceInQueueReply_Request_deserialize(self):
        message = PeerPlaceInQueueReply.Request(filename="C:\\dir0\\song0.mp3", place=10)
        data = bytes.fromhex('1d0000002c00000011000000433a5c646972305c736f6e67302e6d70330a000000')
        assert PeerPlaceInQueueReply.Request.deserialize(0, data) == message


class TestPeerUploadFailed:
    def test_PeerUploadFailed_Request_serialize(self):
        message = PeerUploadFailed.Request(filename="C:\\dir0\\song0.mp3")
        data = bytes.fromhex('190000002e00000011000000433a5c646972305c736f6e67302e6d7033')
        assert message.serialize() == data

    def test_PeerUploadFailed_Request_deserialize(self):
        message = PeerUploadFailed.Request(filename="C:\\dir0\\song0.mp3")
        data = bytes.fromhex('190000002e00000011000000433a5c646972305c736f6e67302e6d7033')
        assert PeerUploadFailed.Request.deserialize(0, data) == message


class TestPeerTransferQueueFailed:
    def test_PeerTransferQueueFailed_Request_serialize(self):
        message = PeerTransferQueueFailed.Request(filename="C:\\dir0\\song0.mp3", reason='Cancelled')
        data = bytes.fromhex('260000003200000011000000433a5c646972305c736f6e67302e6d70330900000043616e63656c6c6564')
        assert message.serialize() == data

    def test_PeerTransferQueueFailed_Request_deserialize(self):
        message = PeerTransferQueueFailed.Request(filename="C:\\dir0\\song0.mp3", reason='Cancelled')
        data = bytes.fromhex('260000003200000011000000433a5c646972305c736f6e67302e6d70330900000043616e63656c6c6564')
        assert PeerTransferQueueFailed.Request.deserialize(0, data) == message


class TestPeerPlaceInQueueRequest:
    def test_PeerPlaceInQueueRequest_Request_serialize(self):
        message = PeerPlaceInQueueRequest.Request(filename="C:\\dir0\\song0.mp3")
        data = bytes.fromhex('190000003300000011000000433a5c646972305c736f6e67302e6d7033')
        assert message.serialize() == data

    def test_PeerPlaceInQueueRequest_Request_deserialize(self):
        message = PeerPlaceInQueueRequest.Request(filename="C:\\dir0\\song0.mp3")
        data = bytes.fromhex('190000003300000011000000433a5c646972305c736f6e67302e6d7033')
        assert PeerPlaceInQueueRequest.Request.deserialize(0, data) == message


class TestPeerUploadQueueNotification:
    def test_PeerUploadQueueNotification_Request_serialize(self):
        message = PeerUploadQueueNotification.Request()
        data = bytes.fromhex('0400000034000000')
        assert message.serialize() == data

    def test_PeerUploadQueueNotification_Request_deserialize(self):
        message = PeerUploadQueueNotification.Request()
        data = bytes.fromhex('0400000034000000')
        assert PeerUploadQueueNotification.Request.deserialize(0, data) == message


class TestPeerChatMessage:
    def test_PeerChatMessage_Request_serialize(self):
        message = PeerChatMessage.Request(message='hello')
        data = bytes.fromhex('0d000000010000000500000068656c6c6f')
        assert message.serialize() == data

    def test_PeerChatMessage_Request_deserialize(self):
        message = PeerChatMessage.Request(message='hello')
        data = bytes.fromhex('0d000000010000000500000068656c6c6f')
        assert PeerMessage.deserialize_request(data) == message


class TestDeprecatedPeerTransferRequest:
    def test_DeprecatedPeerTransferRequest_Request_serialize(self):
        message = DeprecatedPeerTransferRequest.Request(unknown=1, ticket=1000)
        data = bytes.fromhex('0c0000000600000001000000e8030000')
        assert message.serialize() == data

    def test_DeprecatedPeerTransferRequest_Request_deserialize(self):
        message = DeprecatedPeerTransferRequest.Request(unknown=1, ticket=1000)
        data = bytes.fromhex('0c0000000600000001000000e8030000')
        assert PeerMessage.deserialize_request(data) == message


class TestPeerUnsupportedProtocol:
    def test_PeerUnsupportedProtocol_Request_serialize(self):
        message = PeerUnsupportedProtocol.Request(ticket=1000, allowed=False, reason='Unsupported protocol')
        data = bytes.fromhex('2100000007000000e80300000014000000556e737570706f727465642070726f746f636f6c')
        assert message.serialize() == data

    def test_PeerUnsupportedProtocol_Request_deserialize(self):
        message = PeerUnsupportedProtocol.Request(ticket=1000, allowed=False, reason='Unsupported protocol')
        data = bytes.fromhex('2100000007000000e80300000014000000556e737570706f727465642070726f746f636f6c')
        assert PeerMessage.deserialize_request(data) == message


class TestPeerSearchRequest:
    def test_PeerSearchRequest_Request_serialize(self):
        message = PeerSearchRequest.Request(ticket=1000, query='Query')
        data = bytes.fromhex('1100000008000000e8030000050000005175657279')
        assert message.serialize() == data

    def test_PeerSearchRequest_Request_deserialize(self):
        message = PeerSearchRequest.Request(ticket=1000, query='Query')
        data = bytes.fromhex('1100000008000000e8030000050000005175657279')
        assert PeerMessage.deserialize_request(data) == message


class TestPeerRoomInvitation:
    def test_PeerRoomInvitation_Request_serialize(self):
        message = PeerRoomInvitation.Request(room_id=1, password='pass0')
        data = bytes.fromhex('110000000a00000001000000050000007061737330')
        assert message.serialize() == data

    def test_PeerRoomInvitation_Request_deserialize(self):
        message = PeerRoomInvitation.Request(room_id=1, password='pass0')
        data = bytes.fromhex('110000000a00000001000000050000007061737330')
        assert PeerMessage.deserialize_request(data) == message

    def test_PeerRoomInvitation_Request_repr_omitsPassword(self):
        assert 'pass0' not in repr(PeerRoomInvitation.Request(1, 'pass0'))


class TestPeerCancelTransfer:
    def test_PeerCancelTransfer_Request_serialize(self):
        message = PeerCancelTransfer.Request(is_upload=True, filename='file0')
        data = bytes.fromhex('0e0000000d000000010500000066696c6530')
        assert message.serialize() == data

    def test_PeerCancelTransfer_Request_deserialize(self):
        message = PeerCancelTransfer.Request(is_upload=True, filename='file0')
        data = bytes.fromhex('0e0000000d000000010500000066696c6530')
        assert PeerMessage.deserialize_request(data) == message


class TestPeerTransferCancelled:
    def test_PeerTransferCancelled_Request_serialize(self):
        message = PeerTransferCancelled.Request(selector=1, filename='file0')
        data = bytes.fromhex('0e0000000e000000010500000066696c6530')
        assert message.serialize() == data

    def test_PeerTransferCancelled_Request_deserialize(self):
        message = PeerTransferCancelled.Request(selector=1, filename='file0')
        data = bytes.fromhex('0e0000000e000000010500000066696c6530')
        assert PeerMessage.deserialize_request(data) == message


class TestPeerMoveDownloadToTop:
    def test_PeerMoveDownloadToTop_Request_serialize(self):
        message = PeerMoveDownloadToTop.Request(filename='file0')
        data = bytes.fromhex('0d000000220000000500000066696c6530')
        assert message.serialize() == data

    def test_PeerMoveDownloadToTop_Request_deserialize(self):
        message = PeerMoveDownloadToTop.Request(filename='file0')
        data = bytes.fromhex('0d000000220000000500000066696c6530')
        assert PeerMessage.deserialize_request(data) == message


class TestDeprecatedPeerUploadFailed:
    def test_DeprecatedPeerUploadFailed_Request_serialize(self):
        message = DeprecatedPeerUploadFailed.Request(filename='file0')
        data = bytes.fromhex('0d000000230000000500000066696c6530')
        assert message.serialize() == data

    def test_DeprecatedPeerUploadFailed_Request_deserialize(self):
        message = DeprecatedPeerUploadFailed.Request(filename='file0')
        data = bytes.fromhex('0d000000230000000500000066696c6530')
        assert PeerMessage.deserialize_request(data) == message


class TestDeprecatedPeerPlaceInQueueRequest:
    def test_DeprecatedPeerPlaceInQueueRequest_Request_serialize(self):
        message = DeprecatedPeerPlaceInQueueRequest.Request(filename='file0')
        data = bytes.fromhex('0d000000260000000500000066696c6530')
        assert message.serialize() == data

    def test_DeprecatedPeerPlaceInQueueRequest_Request_deserialize(self):
        message = DeprecatedPeerPlaceInQueueRequest.Request(filename='file0')
        data = bytes.fromhex('0d000000260000000500000066696c6530')
        assert PeerMessage.deserialize_request(data) == message


class TestDeprecatedPeerPlaceInQueueReply:
    def test_DeprecatedPeerPlaceInQueueReply_Request_serialize(self):
        message = DeprecatedPeerPlaceInQueueReply.Request(filename='file0', place=-1)
        data = bytes.fromhex('11000000270000000500000066696c6530ffffffff')
        assert message.serialize() == data

    def test_DeprecatedPeerPlaceInQueueReply_Request_deserialize(self):
        message = DeprecatedPeerPlaceInQueueReply.Request(filename='file0', place=-1)
        data = bytes.fromhex('11000000270000000500000066696c6530ffffffff')
        assert PeerMessage.deserialize_request(data) == message


# Distributed messages


class TestPeerUploadOffer:
    def test_PeerUploadOffer_Request_serialize(self):
        message = PeerUploadOffer.Request(filename="C:\\dir0\\song0.mp3", filesize=5000000000)
        data = bytes.fromhex('210000003c00000011000000433a5c646972305c736f6e67302e6d703300f2052a01000000')
        assert message.serialize() == data

    def test_PeerUploadOffer_Request_deserialize(self):
        message = PeerUploadOffer.Request(filename="C:\\dir0\\song0.mp3", filesize=5000000000)
        data = bytes.fromhex('210000003c00000011000000433a5c646972305c736f6e67302e6d703300f2052a01000000')
        assert PeerUploadOffer.Request.deserialize(0, data) == message
        assert PeerMessage.deserialize_request(data) == message


class TestDistributedPing:
    def test_DistributedPing_Request_serialize(self):
        message = DistributedPing.Request()
        data = bytes.fromhex('0100000000')
        assert message.serialize() == data

    def test_DistributedPing_Request_deserialize(self):
        message = DistributedPing.Request()
        data = bytes.fromhex('0100000000')
        assert DistributedPing.Request.deserialize(0, data) == message


class TestDistributedSearchRequest:
    def test_DistributedSearchRequest_Request_serialize(self):
        message = DistributedSearchRequest.Request(code=0x31, username='user0', ticket=1234, query='Query')
        data = bytes.fromhex('1b0000000331000000050000007573657230d2040000050000005175657279')
        assert message.serialize() == data

    def test_DistributedSearchRequest_Request_deserialize(self):
        message = DistributedSearchRequest.Request(code=0x31, username='user0', ticket=1234, query='Query')
        data = bytes.fromhex('1b0000000331000000050000007573657230d2040000050000005175657279')
        assert DistributedSearchRequest.Request.deserialize(0, data) == message

    def test_DistributedSearchRequest_Request_deserializeRequest(self):
        message = DistributedSearchRequest.Request(code=0x31, username='user0', ticket=1234, query='Query')
        data = bytes.fromhex('1b0000000331000000050000007573657230d2040000050000005175657279')
        assert DistributedMessage.deserialize_request(data) == message

    @pytest.mark.parametrize(
        'message',
        [
            DistributedSearchRequest.Request(0x31, 'user0', 1234, 'Query'),
            DistributedServerSearchRequest.Request(3, 0x31, 'user0', 1234, 'Query'),
        ],
    )
    def test_searchRequest_unknown_shouldReturnCode(self, message):
        assert message.code == message.unknown == 0x31

    @pytest.mark.parametrize(
        'data',
        [
            # No application code
            '0100000003',
            # Incomplete application code
            '0400000003310000',
            # Search request without a query
            '120000000331000000050000007573657230d2040000',
            # Username is longer than the message
            '0a0000000331000000ff00000061',
        ],
    )
    def test_invalidSearchRequest_shouldRaise(self, data: str):
        with pytest.raises(Exception):
            DistributedMessage.deserialize_request(bytes.fromhex(data))


class TestDistributedApplicationMessage:
    @pytest.mark.parametrize(
        'payload',
        [
            b'',
            # Not a valid string
            b'\xff\xfe\x00\xe9',
            # Same as a search request
            bytes.fromhex('050000007573657230d2040000050000005175657279'),
        ],
    )
    @pytest.mark.parametrize('code', [0, 0x30, 0x3100, 0xFFFFFFFF])
    @pytest.mark.parametrize('packed', [False, True])
    def test_unknownCode_shouldKeepPayload(self, code: int, payload: bytes, packed: bool):
        content = b'\x03' + code.to_bytes(4, 'little') + payload
        data = len(content).to_bytes(4, 'little') + content
        received = data
        if packed:
            received = (len(content) + 4).to_bytes(4, 'little') + bytes.fromhex('5d000000') + content

        message = DistributedMessage.deserialize_request(received)

        assert message == DistributedApplicationMessage.Request(code=code, payload=payload)
        assert message.serialize() == data


class TestDistributedBranchLevel:
    def test_DistributedBranchLevel_Request_serialize(self):
        message = DistributedBranchLevel.Request(5)
        data = bytes.fromhex('050000000405000000')
        assert message.serialize() == data

    def test_DistributedBranchLevel_Request_deserialize(self):
        message = DistributedBranchLevel.Request(5)
        data = bytes.fromhex('050000000405000000')
        assert DistributedBranchLevel.Request.deserialize(0, data) == message


class TestDistributedBranchRoot:
    def test_DistributedBranchRoot_Request_serialize(self):
        message = DistributedBranchRoot.Request('user0')
        data = bytes.fromhex('0a00000005050000007573657230')
        assert message.serialize() == data

    def test_DistributedBranchRoot_Request_deserialize(self):
        message = DistributedBranchRoot.Request('user0')
        data = bytes.fromhex('0a00000005050000007573657230')
        assert DistributedBranchRoot.Request.deserialize(0, data) == message


class TestDistributedChildDepth:
    def test_DistributedChildDepth_Request_serialize(self):
        message = DistributedChildDepth.Request(5)
        data = bytes.fromhex('050000000705000000')
        assert message.serialize() == data

    def test_DistributedChildDepth_Request_deserialize(self):
        message = DistributedChildDepth.Request(5)
        data = bytes.fromhex('050000000705000000')
        assert DistributedChildDepth.Request.deserialize(0, data) == message


class TestDistributedServerSearchRequest:
    def test_DistributedServerSearchRequest_Request_serialize(self):
        message = DistributedServerSearchRequest.Request(
            distributed_code=3, code=0, username='user0', ticket=1234, query='Query'
        )
        data = bytes.fromhex('1f0000005d0000000300000000050000007573657230d2040000050000005175657279')
        assert message.serialize() == data

    def test_DistributedServerSearchRequest_Request_deserialize(self):
        message = DistributedServerSearchRequest.Request(
            distributed_code=3, code=0, username='user0', ticket=1234, query='Query'
        )
        data = bytes.fromhex('1f0000005d0000000300000000050000007573657230d2040000050000005175657279')
        assert DistributedServerSearchRequest.Request.deserialize(0, data) == message

    def test_DistributedServerSearchRequest_Request_deserializeRequest(self):
        message = DistributedServerSearchRequest.Request(3, 0x31, 'user0', 1234, 'Query')
        assert DistributedMessage.deserialize_request(message.serialize()) == message

    @pytest.mark.parametrize(
        'content',
        [
            # Other message
            '5d0000000401000000',
            # Same contents as a search request
            '5d0000000431000000050000007573657230d2040000050000005175657279',
            # Packed twice
            '5d0000005d0000000331000000050000007573657230d2040000050000005175657279',
        ],
    )
    def test_otherMessageInside_shouldRaise(self, content: str):
        data = bytes.fromhex(content)
        with pytest.raises(UnknownMessageError):
            DistributedMessage.deserialize_request(len(data).to_bytes(4, 'little') + data)


class TestDistributedBroadcast:
    def test_DistributedBroadcast_Request_serialize(self):
        message = DistributedBroadcast.Request(
            path=[DistributedPathEntry(ip='1.2.3.4', port=5534, accept_children=True)],
            code=49,
            accept_children=False,
            port=5535,
            payload=b'\x01\x02',
        )
        data = bytes.fromhex('190000000101000000040302019e1500000131000000009f1500000102')
        assert message.serialize() == data

    def test_DistributedBroadcast_Request_deserialize(self):
        message = DistributedBroadcast.Request(
            path=[DistributedPathEntry(ip='1.2.3.4', port=5534, accept_children=True)],
            code=49,
            accept_children=False,
            port=5535,
            payload=b'\x01\x02',
        )
        data = bytes.fromhex('190000000101000000040302019e1500000131000000009f1500000102')
        assert DistributedMessage.deserialize_request(data) == message

    def test_DistributedBroadcast_Request_withoutPayload_serialize(self):
        message = DistributedBroadcast.Request(path=[], code=0, accept_children=True, port=5534)
        data = bytes.fromhex('0e000000010000000000000000019e150000')
        assert message.serialize() == data

    def test_DistributedBroadcast_Request_withoutPayload_deserialize(self):
        message = DistributedBroadcast.Request(path=[], code=0, accept_children=True, port=5534)
        data = bytes.fromhex('0e000000010000000000000000019e150000')
        assert DistributedMessage.deserialize_request(data) == message


class TestDistributedDirectMessage:
    def test_DistributedDirectMessage_Request_serialize(self):
        message = DistributedDirectMessage.Request(
            path=[DistributedPathEntry(ip='1.2.3.4', port=5534, accept_children=True)],
            code=49,
            accept_children=False,
            port=5535,
            destination_ip='4.3.2.1',
            payload=b'\x01\x02',
        )
        data = bytes.fromhex('1d0000000201000000040302019e1500000131000000009f150000010203040102')
        assert message.serialize() == data

    def test_DistributedDirectMessage_Request_deserialize(self):
        message = DistributedDirectMessage.Request(
            path=[DistributedPathEntry(ip='1.2.3.4', port=5534, accept_children=True)],
            code=49,
            accept_children=False,
            port=5535,
            destination_ip='4.3.2.1',
            payload=b'\x01\x02',
        )
        data = bytes.fromhex('1d0000000201000000040302019e1500000131000000009f150000010203040102')
        assert DistributedMessage.deserialize_request(data) == message


class TestDistributedDeliveryReport:
    def test_DistributedDeliveryReport_Request_serialize(self):
        message = DistributedDeliveryReport.Request(report_id=1000)
        data = bytes.fromhex('0500000006e8030000')
        assert message.serialize() == data

    def test_DistributedDeliveryReport_Request_deserialize(self):
        message = DistributedDeliveryReport.Request(report_id=1000)
        data = bytes.fromhex('0500000006e8030000')
        assert DistributedMessage.deserialize_request(data) == message
