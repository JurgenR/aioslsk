"""Plugin for Nicotine+, not imported by the tests. It is loaded by the
Nicotine+ process and makes it possible to control it without a terminal

Commands are read from stdin: a JSON list with the command and its arguments on
each line. The reply is stored as JSON in the ``replies`` directory, in a file
with the name of the command
"""

from pathlib import Path
from threading import Thread
import json
import sys

from pynicotine.events import events
from pynicotine.pluginsystem import BasePlugin


class Plugin(BasePlugin):
    def init(self):
        self.replies_dir = Path(self.config.data_folder_path, 'replies')
        self.replies_dir.mkdir()

        events.connect('shared-file-list-response', self.on_shares)
        events.connect('user-info-response', self.on_user_info)

        Thread(target=self.read_commands, daemon=True).start()

    def read_commands(self):
        for line in sys.stdin:
            events.invoke_main_thread(self.run_command, *json.loads(line))

    def run_command(self, command, *args):
        getattr(self, f'command_{command}')(*args)

    def command_browse(self, username):
        self.core.userbrowse.browse_user(username)

    def command_user_info(self, username):
        self.core.userinfo.show_user(username)

    def command_limit_uploads(self, limit):
        self.config.sections['transfers']['use_upload_speed_limit'] = 'primary' if limit else 'unlimited'
        self.config.sections['transfers']['uploadlimit'] = limit
        self.core.uploads.update_transfer_limits()
        self.store_reply('limit_uploads', None)

    def command_download(self, username, remote_path):
        self.core.downloads.enqueue_download(username, remote_path)
        self.store_reply('download', None)

    def command_pause_download(self, username, remote_path):
        self.core.downloads.abort_downloads([self.core.downloads.transfers[username + remote_path]])
        self.store_reply('pause_download', None)

    def command_retry_download(self, username, remote_path):
        self.core.downloads.retry_download(self.core.downloads.transfers[username + remote_path])
        self.store_reply('retry_download', None)

    def command_abort_upload(self, username, remote_path):
        # Same reason as the user interface
        self.core.uploads.abort_uploads(
            [self.core.uploads.transfers[username + remote_path]], denied_message='Cancelled'
        )
        self.store_reply('abort_upload', None)

    def command_retry_upload(self, username, remote_path):
        self.core.uploads.retry_upload(self.core.uploads.transfers[username + remote_path])
        self.store_reply('retry_upload', None)

    def command_download_status(self, username, remote_path):
        transfer = self.core.downloads.transfers.get(username + remote_path)
        self.store_reply('download_status', transfer.status if transfer else None)

    def command_upload_status(self, username, remote_path):
        transfer = self.core.uploads.transfers.get(username + remote_path)
        self.store_reply('upload_status', transfer.status if transfer else None)

    def distrib_search_notification(self, searchterm, user, token):
        self.store_reply('distributed_search', {'username': user, 'query': searchterm, 'ticket': token})

    def store_reply(self, command, reply):
        # Rename the file to never have a partially written reply
        temp_path = self.replies_dir / f'{command}.tmp'
        temp_path.write_text(json.dumps(reply), encoding='utf-8')
        temp_path.replace(self.replies_dir / f'{command}.json')

    def on_shares(self, msg):
        def get_files(directories):
            return {f'{directory}\\{file[1]}': file[2] for directory, files in directories for file in files}

        self.store_reply(
            'browse',
            {'username': msg.username, 'files': get_files(msg.list), 'locked_files': get_files(msg.privatelist)},
        )

    def on_user_info(self, msg):
        self.store_reply(
            'user_info',
            {
                'username': msg.username,
                'description': msg.descr,
                'picture': msg.pic.hex() if msg.has_pic else None,
                'upload_slots': msg.totalupl,
                'queue_size': msg.queuesize,
                'has_slots_free': msg.slotsavail,
            },
        )
