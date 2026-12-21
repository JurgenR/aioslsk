"""Why a user is followed"""

import enum

__all__ = ['FollowReason']


class FollowReason(enum.Enum):
    """Why a user is followed, a user is followed while there is a reason"""

    SELF = 'self'
    """Ourselves, for as long as the session lasts"""
    FRIEND = 'friend'
    """The user is in the friends of the configuration"""
    WATCH = 'watch'
    """A watch was opened, counted for each watch"""
    ROOM = 'room'
    """The user is in a room that we are in, counted for each room. The server
    tells the status of these users by itself
    """
    TRANSFER = 'transfer'
    """An unfinished transfer with the user, counted for each transfer"""
