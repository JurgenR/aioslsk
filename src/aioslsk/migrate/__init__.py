"""What helps an application to go from version 1 to this version

``python -m aioslsk.migrate`` has the same as commands
"""

from ._settings import config_from_v1

__all__ = ['config_from_v1']
