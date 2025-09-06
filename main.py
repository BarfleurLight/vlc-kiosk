import os
import vlc
import subprocess
import signal
import requests
import logging
import threading
import time
import tkinter as tk
from pathlib import Path
from dataclasses import dataclass, field
from typing import Union
from dotenv import load_dotenv
import hashlib


load_dotenv(dotenv_path=".env")
PUBLIC_URL = os.getenv("PUBLIC_URL", None)
SHOW_TIME = os.getenv("SHOW_TIME", 2)
MEDIA_PATH = "./media"
DOWNLOAD = "./files/download.mp4"

logging.basicConfig(level=logging.INFO)


@dataclass(frozen=True)
class Media:
    name: str
    sha256: str
    path: Union[str, Path] = field(compare=False, hash=False)

    def __repr__(self) -> str:
        return f"Media(name={self.name!r}, path={self.path!r})"


class XServerContext:
    DISPLAY = ":0"

    def __init__(self):
        self.is_windows = os.name == 'nt'

    def __enter__(self):
        """Start X-server and add DISPLAY."""
        if self.is_windows:
            return

        args = ["X", self.DISPLAY, "-ac"]
        self.process = subprocess.Popen(
            args,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            preexec_fn=os.setsid
        )
        os.environ["DISPLAY"] = self.DISPLAY

    def __exit__(self, exc_type, exc_val, exc_tb):
        """Stop X-server."""
        if self.is_windows:
            return

        if self.process:
            try:
                os.killpg(os.getpgid(self.process.pid), signal.SIGTERM)
                self.process.wait()
            except ProcessLookupError:
                pass
            except Exception as e:
                logging.error(f"warning: Failed to stop X-server: {e}")
            else:
                logging.info("info: X-server stoped")


class LocalMedia:
    def __init__(self, media_dir: Path):
        self._media_dir = media_dir
        self._local_media = set()

    def _file_sha256(self, path, chunk_size=8192):
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(chunk_size), b""):
                h.update(chunk)
        return h.hexdigest()

    def update(self):
        """Get current local files"""
        self._local_media.clear()
        for path in self._media_dir.iterdir():
            if path.is_file():
                self._local_media.add(
                    Media(
                        path.name,
                        self._file_sha256(path),
                        path.resolve()
                    )
                )

    def remove(self, file: Media) -> None:
        """Remove file"""
        try:
            file.path.unlink(missing_ok=True)
            logging.info(f"{file.name} removed: OK")
        except Exception as e:
            logging.error(f"Error during deletion {file.name}: {e}")

    def __iter__(self):
        return iter(self._local_media)

    def __str__(self):
        return str(self._local_media)


class YandexDiskMedia:
    base_url = (
        "https://cloud-api.yandex.net/v1/disk/public/resources"
        "?preview_size=XXXL"
        "&public_key="
    )

    def __init__(self, public_key: str, media_dir: Path):
        self._media_dir = media_dir
        self.url = self.base_url + public_key
        self._cloud_media = set()
        self.status = 0

    def _fetch(self) -> dict:
        data = {}
        try:
            resp = requests.get(self.url)
            if resp.status_code != 200:
                raise ValueError(f"API error status code: {resp.status_code}")
            data = resp.json()
            if data.get("type", None) != "dir":
                raise ValueError("The link does not lead to the folder")
        except Exception as e:
            logging.error(str(e))
            self.status = str(e)
        else:
            logging.info("API Request: 200")
        return data

    def update(self):
        """Refresh file list"""
        self._cloud_media.clear()
        data = self._fetch()

        items = data.get("_embedded", {}).get("items", [])

        for item in items:
            if item.get("media_type", None):
                self._cloud_media.add(
                    Media(
                        item.get("name"),
                        item.get("sha256"),
                        item.get("file")
                    )
                )
        logging.info(f"Files updated OK: {len(self._cloud_media)}")
        return self._cloud_media

    def download(self, file: Media):
        """Uploading a file"""
        try:
            response = requests.get(file.path, stream=True)
            response.raise_for_status()
            path = self._media_dir / file.name

            with path.open('wb') as f:
                for chunk in response.iter_content(chunk_size=8192):
                    if chunk:
                        f.write(chunk)
        except Exception as e:
            logging.warning(f"Upload error {file.name}: {e}")
        else:
            logging.info(f"File {file.name} downloaded")
            return Media(
                file.name,
                file.sha256,
                path.resolve()
                )

    def __iter__(self):
        return iter(self._cloud_media)

    def __str__(self):
        return str(self._cloud_media)


class SyncMedia:
    current_media = None

    def __init__(self, local: LocalMedia, cloud: YandexDiskMedia):
        self.local = local
        self.cloud = cloud
        self.data = 'Init'
        self.lock = threading.Lock()

    def sync(self):
        with self.lock:
            self.data = "Syncing..."
        self.cloud.update()
        self.local.update()

        if self.cloud.status:
            self.data = self.cloud.status
            return

        to_download = set(self.cloud) - set(self.local)
        to_remove = set(self.local) - set(self.cloud)
        now = set(self.cloud) & set(self.local)

        logging.info(f"Files to download: {len(to_download)}"
                     f", to remove: {len(to_remove)}")

        for file in to_download:
            with self.lock:
                self.data = f"Downloading {file.name}"
            now.add(self.cloud.download(file))

        with self.lock:
            self.data = sorted([file.path for file in now])

        for file in to_remove:
            self.local.remove(file)

        return self


class VLC:
    def __init__(self, media: SyncMedia):
        self.media = media
        self.cur_data = None
        self.thread = None
        self.links = []

        self.widget = tk.Tk()
        screen_width = self.widget.winfo_screenwidth()
        screen_height = self.widget.winfo_screenheight()
        screen = f"{screen_width}x{screen_height}"
        self.widget.geometry(screen)

        self.vlc_instance = vlc.Instance(
            "--no-xlib",
            "--no-mouse-events",
            "--no-audio",
            f"--image-duration={SHOW_TIME}"
            )

        self.base_player = self.vlc_instance.media_player_new()
        self.base_player.set_xwindow(self.widget.winfo_id())
        self.base_player.video_set_marquee_int(
            vlc.VideoMarqueeOption.Size, 22
        )
        self.base_player.video_set_marquee_int(
            vlc.VideoMarqueeOption.Position, 8
        )
        self.base_player.event_manager(
            ).event_attach(
                vlc.EventType.MediaPlayerEndReached,
                self._update_manager,
            )

        self.list_player = self.vlc_instance.media_list_player_new()
        self.list_player.set_media_player(self.base_player)
        self.list_player.set_playback_mode(vlc.PlaybackMode.loop)

    def _start_sync(self):
        if not self.thread or not self.thread.is_alive():
            logging.info("Start synchronization")
            self.thread = threading.Thread(target=self.media.sync)
            self.thread.start()
        self.widget.after(60 * 60_000, self._start_sync)

    def _update_manager(self, event):
        if self.media.data == self.cur_data:
            logging.info("Not update")
            return
        else:
            self.cur_data = self.media.data

        match self.media.data:
            case list():
                self.base_player.video_set_marquee_int(
                    vlc.VideoMarqueeOption.Enable, 0
                    )
                self.links = self.media.data
            case str():
                self.base_player.video_set_marquee_int(
                    vlc.VideoMarqueeOption.Enable, 1
                )
                self.base_player.video_set_marquee_string(
                    vlc.VideoMarqueeOption.Text, self.media.data
                )
                self.links = [Path(DOWNLOAD),]

        self.media_list = self.vlc_instance.media_list_new(self.links)
        self.list_player.set_media_list(self.media_list)
        self.list_player.play()


class AppController:
    def __init__(self):
        self.dsk = LocalMedia(media_dir=Path(MEDIA_PATH))
        self.cloud = YandexDiskMedia(
            public_key=PUBLIC_URL,
            media_dir=Path(MEDIA_PATH)
        )
        self.media = SyncMedia(local=self.dsk, cloud=self.cloud)
        self.player = VLC(media=self.media)

    def start(self):
        self.player._start_sync()
        self.player._update_manager(None)
        self.player.widget.mainloop()


def onClose(player):
    logging.info("Stop all")
    player.list_player.pause()
    player.list_player.stop()
    player.list_player.release()
    player.widget.quit()
    player.widget.destroy()


if __name__ == '__main__':
    with XServerContext():
        time.sleep(1)
        app = AppController()
        app.start()
        signal.signal(
            signal.SIGTERM,
            lambda signum, frame: onClose(app.player)
        )
