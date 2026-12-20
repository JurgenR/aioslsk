"""The services

The import contract in ``[tool.importlinter]`` in ``pyproject.toml`` orders the modules:

``distributed`` > ``search | peer_info | rooms | chat | interests`` >
``transfers`` > ``shares | users`` > ``session``

A module imports only from the ones below it
"""
