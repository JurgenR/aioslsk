import pytest

# These have assertions of their own, which tell as much as those of a test
pytest.register_assert_rewrite(
    'tests.unit.core.transfers.download_machine',
    'tests.unit.core.transfers.helpers',
)
