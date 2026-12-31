"""Downloads over a random series of what users, peers and the disk do"""

from hypothesis import settings

from tests.unit.core.transfers.download_machine import DownloadMachine

TestDownloads = DownloadMachine.TestCase
TestDownloads.settings = settings(max_examples=60, stateful_step_count=30, deadline=None)
