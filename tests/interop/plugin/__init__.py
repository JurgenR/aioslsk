"""Plugin for Nicotine+, not imported by the tests. It is loaded by the
Nicotine+ process and makes it possible to control it without a terminal

Commands are read from stdin: a JSON list with the command and username on each
line. The reply of the user is stored as JSON in the ``replies`` directory, in a
file with the name of the command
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

    def run_command(self, command, username):
        if command == 'browse':
            self.core.userbrowse.browse_user(username)

        elif command == 'user_info':
            self.core.userinfo.show_user(username)

        else:
            raise ValueError(f"unknown command : {command}")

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
