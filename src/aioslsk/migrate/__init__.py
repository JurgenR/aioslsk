"""What helps an application to go from version 1 to this version

``python -m aioslsk.migrate`` has the same as commands
"""

from ._data import ImportReport, import_v1_data
from ._settings import config_from_v1

__all__ = ['ImportReport', 'config_from_v1', 'import_v1_data']
