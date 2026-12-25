"""Snapshots, recordings and movies of the image pane (appspector/capture.py)."""
import os
import struct
import sys
import tempfile
import unittest
import zlib
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from appspector import capture as C
from ccsio import liveviz

try:
    import PIL.Image
    HAVE_PIL = True
except ImportError:
    HAVE_PIL = False


def image(w, h, channels=3, value=0):
    return liveviz.Image(w, h, channels, bytes((value + i) % 256 for i in range(w * h * channels)))


def decode(data):
    """(width, height, color type, pixels) of a PNG with filter 0 rows."""
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    pos, chunks = 8, {}
    while pos < len(data):
        n, kind = struct.unpack("!I4s", data[pos:pos + 8])
        body = data[pos + 8:pos + 8 + n]
        assert struct.unpack("!I", data[pos + 8 + n:pos + 12 + n])[0] == zlib.crc32(kind + body)
        chunks[kind] = body
        pos += 12 + n
    w, h, depth, color = struct.unpack("!IIBB", chunks[b"IHDR"][:10])
    raw, stride = zlib.decompress(chunks[b"IDAT"]), w * (3 if color == 2 else 1) + 1
    assert depth == 8 and len(raw) == stride * h and b"IEND" in chunks
    return w, h, color, b"".join(raw[y * stride + 1:(y + 1) * stride] for y in range(h))


class CaptureTest(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.tmp = t.name
        self.now = 10.0

    def record(self, *sizes):
        """A recording of one image per size, 0.25 s apart."""
        r = C.Recorder(self.tmp, "pfield-7", clock=lambda: self.now)
        for i, (w, h) in enumerate(sizes):
            r.add(image(w, h, value=40 * i))
            self.now += 0.25
        return r

    def test_png(self):
        for ch, color in ((3, 2), (1, 0)):
            img = image(5, 3, ch)
            self.assertEqual(decode(C.png_bytes(img)), (5, 3, color, img.pixels))

    def test_snapshots_do_not_overwrite(self):
        with mock.patch.object(C.time, "strftime", return_value="T"):
            a = C.save_snapshot(image(4, 2), os.path.join(self.tmp, "new"), "a/b 7")
            b = C.save_snapshot(image(4, 2), os.path.join(self.tmp, "new"), "a/b 7")
            open(os.path.join(self.tmp, "r-T.gif"), "w").close()        # an earlier recording, its frames gone
            self.assertEqual(C.new_path(self.tmp, "r"), os.path.join(self.tmp, "r-T-2"))
        self.assertEqual([os.path.basename(p) for p in (a, b)], ["a-b-7-T.png", "a-b-7-T-2.png"])

    def test_frames_stay_without_a_movie_tool(self):
        r = self.record((4, 2), (4, 2))
        with mock.patch.object(C.shutil, "which", return_value=None), mock.patch.dict(sys.modules, {"PIL": None}):
            text = r.finish()
        self.assertIn("recorded 2 frames in %s; no movie: install ffmpeg" % r.dir, text)
        self.assertEqual(C.read_list(r.dir), [(os.path.join(r.dir, "00000%d.png" % i), 0.25) for i in (0, 1)])
        self.assertEqual(C.png_size(os.path.join(r.dir, "000001.png")), (4, 2))

    def test_killed_viewer_leaves_a_usable_list(self):
        r = self.record((4, 2), (4, 2), (4, 2))
        r._q.put(None)              # written out, but never stopped
        r._thread.join()
        self.assertEqual([s for _, s in C.read_list(r.dir)], [0.25, 0.25, 0.2])

    def test_disk_error_and_backlog(self):
        r = self.record((4, 2))
        with mock.patch.object(C, "png_bytes", side_effect=OSError("No space left on device")):
            r.add(image(4, 2))
            text = r.finish()
        self.assertIn("recording failed after", text)
        self.assertIn("No space left", text)
        r = self.record()
        with mock.patch.object(r._q, "qsize", return_value=C.MAX_WAITING):
            r.add(image(4, 2))
        self.assertEqual((r.frames, r.dropped), (0, 1))
        self.assertIn("nothing recorded", r.finish())
        self.assertFalse(os.path.exists(r.dir))

    def test_ffmpeg_command_and_failure(self):
        def run(cmd, **kw):
            with open(cmd[-1], "w") as f:
                f.write("movie")
            return mock.Mock(returncode=self.rc, stderr="a\nUnknown encoder 'libx264'\n")
        with mock.patch.object(C.shutil, "which", return_value="/x/ffmpeg"), \
             mock.patch.object(C.subprocess, "run", side_effect=run) as ran:
            self.rc = 0
            r = self.record((5, 3), (5, 3), (9, 9))
            text = r.finish()
            self.assertIn("recorded 3 frames: %s.mp4" % r.dir, text)
            self.assertTrue(os.path.exists(r.dir + ".mp4"))
            self.assertFalse(os.path.exists(r.dir))         # its frames are in the movie
            self.assertIn("scale=6:4:", " ".join(ran.call_args[0][0]))
            self.rc = 1
            r = self.record((5, 3))
            self.assertIn("no movie: ffmpeg failed: Unknown encoder 'libx264'", r.finish())
            self.assertEqual(sorted(os.listdir(r.dir)), ["000000.png", C.LIST])
            self.assertFalse(os.path.exists(r.dir + ".part.mp4"))

    @unittest.skipUnless(HAVE_PIL, "no Pillow")
    def test_gif(self):
        r = self.record((40, 20), (40, 20), (20, 20))
        with mock.patch.object(C.shutil, "which", return_value=None):
            r.finish()
        with PIL.Image.open(r.dir + ".gif") as g:
            self.assertEqual((g.size, g.n_frames, g.info["duration"]), ((40, 20), 3, 250))


if __name__ == "__main__":
    unittest.main()
