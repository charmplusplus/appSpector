"""Snapshots and recordings of the image pane.

    python3 -m appspector.capture DIR      # make the movie of a recording left as frames

The viewer hands every image it receives to a Recorder, which writes them
as PNG files on its own thread, at the size the program sent them, so a
recording shows neither the window nor what covers it. When it stops, the
frames become an MP4 if ffmpeg is installed, else an animated GIF if Pillow
is, each frame shown for as long as it was on the screen. With neither,
or if that fails, the frames stay, with frames.txt giving their times.
"""

import collections
import os
import queue
import shutil
import struct
import subprocess
import sys
import threading
import time
import zlib

DEFAULT_DIR = "~/appspector-captures"
LIST = "frames.txt"         # an ffmpeg concat script: file and duration per frame
MAX_WAITING = 50            # frames not yet written; beyond this new ones are dropped
MOVIE_TIMEOUT = 1800        # seconds for ffmpeg


def png_bytes(img, level=1):
    """A liveviz.Image as a PNG file, with the standard library only."""
    stride = img.width * img.channels
    pix = memoryview(img.pixels)
    raw = b"".join(b"\0" + bytes(pix[y * stride:(y + 1) * stride]) for y in range(img.height))

    def chunk(kind, data):
        return struct.pack("!I", len(data)) + kind + data + struct.pack("!I", zlib.crc32(kind + data))
    head = struct.pack("!IIBBBBB", img.width, img.height, 8, 2 if img.channels == 3 else 0, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", head) + chunk(b"IDAT", zlib.compress(raw, level)) + chunk(b"IEND", b"")


def new_path(directory, name, ext=""):
    """DIR/NAME-YYYYMMDD-HHMMSS.EXT, not yet there, nor (for a recording,
    without EXT) a movie of that name; makes DIR."""
    directory = os.path.expanduser(directory)
    os.makedirs(directory, exist_ok=True)
    safe = "".join(c if c.isalnum() or c in "-_." else "-" for c in name).strip("-.") or "appspector"
    base = os.path.join(directory, "%s-%s" % (safe, time.strftime("%Y%m%d-%H%M%S")))
    stem, n = base, 1
    while any(os.path.exists(stem + e) for e in ([ext] if ext else ["", ".mp4", ".gif"])):
        n += 1
        stem = "%s-%d" % (base, n)
    return stem + ext


def save_snapshot(img, directory, name):
    path = new_path(directory, name, ".png")
    with open(path, "wb") as f:
        f.write(png_bytes(img, 6))
    return path


class Recorder:
    def __init__(self, directory, name, clock=time.monotonic):
        self.dir = new_path(directory, name)
        os.mkdir(self.dir)
        self.clock = clock
        self.frames = self.dropped = 0
        self.error = None               # why writing stopped, e.g. a full disk
        self._times = []                # of the frames written
        self._end = None
        self._q = queue.Queue()
        self._thread = threading.Thread(target=self._write, daemon=True)
        self._thread.start()

    def add(self, img):
        """Queue one image; returns at once."""
        if self.error is not None or self._q.qsize() >= MAX_WAITING:
            self.dropped += 1
            return
        self.frames += 1
        self._q.put((self.clock(), img))

    def _write(self):
        while True:
            item = self._q.get()
            if item is None:
                return
            if self.error is not None:
                continue
            t, img = item
            n = len(self._times)
            try:
                with open(os.path.join(self.dir, "%06d.png" % n), "wb") as f:
                    f.write(png_bytes(img))
                self._list(("duration %.3f\n" % max(0.02, t - self._times[-1]) if n else "ffconcat version 1.0\n")
                           + "file %06d.png\n" % n)
                self._times.append(t)
            except OSError as e:
                self.error = str(e)

    def _list(self, text):
        """Append to the frame list; kept up to date, so the frames are
        usable even if the viewer is killed."""
        with open(os.path.join(self.dir, LIST), "a") as f:
            f.write(text)

    def stop(self):
        """Finish writing; may take a moment."""
        if self._end is None:
            self._end = self.clock()
            self._q.put(None)
            self._thread.join()
            if self._times and self.error is None:
                try:
                    self._list("duration %.3f\n" % max(0.02, self._end - self._times[-1]))
                except OSError as e:
                    self.error = str(e)

    def finish(self):
        """stop(), make the movie, and say what came of it."""
        self.stop()
        count = len(self._times)
        lost = "" if not self.dropped else ", %d dropped" % self.dropped
        if self.error is not None:
            return "recording failed after %d frames: %s (they are in %s)" % (count, self.error, self.dir)
        if not count:
            shutil.rmtree(self.dir)
            return "nothing recorded: no image arrived"
        try:
            path = make_movie(self.dir)
        except MovieError as e:
            return "recorded %d frames%s in %s; no movie: %s" % (count, lost, self.dir, e)
        shutil.rmtree(self.dir)         # made by this recorder and now in the movie
        return "recorded %d frames%s: %s" % (count, lost, path)


class MovieError(Exception):
    pass


def read_list(directory):
    """[(path, seconds)] from a recording's frame list."""
    frames = []
    try:
        with open(os.path.join(directory, LIST)) as f:
            for line in f:
                word, _, rest = line.strip().partition(" ")
                if word == "file":
                    frames.append((os.path.join(directory, os.path.basename(rest)), 0.2))
                elif word == "duration" and frames:
                    frames[-1] = (frames[-1][0], float(rest))
    except (OSError, ValueError) as e:
        raise MovieError("cannot read %s: %s" % (os.path.join(directory, LIST), e))
    if not frames:
        raise MovieError("no frames in %s" % directory)
    return frames


def png_size(path):
    with open(path, "rb") as f:
        return struct.unpack("!II", f.read(24)[16:24])


def make_movie(directory):
    """DIR.mp4 or DIR.gif from the frames in DIR; returns its path. Frames of
    other sizes (the window was resized) are fitted to the commonest one."""
    frames = read_list(directory)
    try:
        size = collections.Counter(png_size(p) for p, _ in frames).most_common(1)[0][0]
    except (OSError, struct.error) as e:
        raise MovieError("cannot read the frames: %s" % e)
    base = directory.rstrip("/")
    if shutil.which("ffmpeg"):
        return _mp4(directory, base + ".mp4", size)
    try:
        import PIL.Image  # noqa: F401
    except ImportError:
        raise MovieError("install ffmpeg (MP4) or Pillow (GIF), then run  python3 -m appspector.capture %s" % directory)
    return _gif(frames, base + ".gif", size)


def _mp4(directory, out, size):
    w, h = (v + v % 2 for v in size)        # H.264 in yuv420p needs even sizes
    vf = ("scale=%d:%d:force_original_aspect_ratio=decrease,pad=%d:%d:(ow-iw)/2:(oh-ih)/2,setsar=1,"
          "fps=30,format=yuv420p" % (w, h, w, h))
    part = out[:-4] + ".part.mp4"
    try:
        r = subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-f", "concat", "-i",
                            os.path.join(directory, LIST), "-vf", vf, "-c:v", "libx264", "-crf", "18",
                            "-movflags", "+faststart", part],
                           stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=MOVIE_TIMEOUT)
        error = (r.stderr.strip().splitlines() or ["exit status %d" % r.returncode])[-1] if r.returncode else ""
    except (OSError, subprocess.SubprocessError) as e:
        error = str(e)
    if error:
        if os.path.exists(part):
            os.unlink(part)
        raise MovieError("ffmpeg failed: %s" % error)
    os.replace(part, out)
    return out


def _gif(frames, out, size):
    from PIL import Image

    def load(path):
        with Image.open(path) as im:
            im = im.convert("RGB")
        if im.size != size:
            im.thumbnail(size)
            page = Image.new("RGB", size)
            page.paste(im, ((size[0] - im.width) // 2, (size[1] - im.height) // 2))
            im = page
        return im.quantize(256)
    part = out + ".part"
    try:
        load(frames[0][0]).save(part, format="GIF", save_all=True, append_images=(load(p) for p, _ in frames[1:]),
                                duration=[max(20, int(round(1000 * s))) for _, s in frames], loop=0)
        os.replace(part, out)
    except (OSError, ValueError) as e:
        if os.path.exists(part):
            os.unlink(part)
        raise MovieError("cannot write the GIF: %s" % e)
    return out


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 1 or argv[0].startswith("-"):
        print(__doc__)
        return 0 if argv[:1] in (["-h"], ["--help"]) else 2
    try:
        print(make_movie(argv[0]))
        return 0
    except MovieError as e:
        print("appspector.capture: %s" % e, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
