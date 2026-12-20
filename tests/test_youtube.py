import subprocess
import threading
import unittest
from unittest import mock

from test_server import ApiTestCase, server

import pipelines
import youtube

VIDEO = "https://rr1---sn-abc.googlevideo.com/videoplayback?expire=1&itag=134&sparams=expire,itag&sig=AB%3D%3D"
AUDIO = "https://rr1---sn-abc.googlevideo.com/videoplayback?expire=1&itag=140&mime=audio%2Fmp4"


class FakeRun:
    def __init__(self, stdout="", error=None):
        self.stdout = stdout
        self.error = error
        self.calls = []

    def __call__(self, argv, **kwargs):
        self.calls.append((argv, kwargs))
        if self.error:
            raise self.error
        return subprocess.CompletedProcess(argv, 0, self.stdout, "")


class FakeProc:
    def __init__(self, stdout="", returncode=0):
        self.stdout, self.returncode = stdout, returncode
        self.finish = threading.Event()
        self.killed = False

    def communicate(self, timeout=None):
        if not self.finish.wait(timeout):
            raise subprocess.TimeoutExpired(["yt-dlp"], timeout)
        return self.stdout, "boom"

    def kill(self):
        self.killed = True
        self.returncode = -9
        self.finish.set()


class FakePopen:
    def __init__(self, *procs):
        self.procs = list(procs)
        self.started = []

    def __call__(self, argv, **kwargs):
        proc = self.procs.pop(0)
        self.started.append(proc)
        return proc


class PageUrlTest(unittest.TestCase):
    def test_accepts_https_youtube_links(self):
        for url in ["https://www.youtube.com/watch?v=aqz-KE-bpKQ", "https://youtu.be/aqz-KE-bpKQ",
                    "https://m.youtube.com/shorts/abc", "https://music.youtube.com/watch?v=x"]:
            self.assertEqual(youtube.clean_page_url(f" {url} "), url)

    def test_rejects_other_hosts_schemes_and_odd_characters(self):
        for url in ["http://www.youtube.com/watch?v=x", "https://youtube.com.evil.example/watch?v=x",
                    "https://evil.example/?u=https://youtu.be/x", "https://www.youtube.com", "https://youtu.be/a b",
                    "https://youtu.be/a\x7f", "https://youtu.be/a\nb", "https://[::1/x", "https://youtu.be/" + "a" * 2048,
                    "", None, "-o /tmp/x"]:
            with self.assertRaisesRegex(ValueError, "YouTube", msg=repr(url)):
                youtube.clean_page_url(url)

    def test_rejects_characters_that_make_parsers_disagree_about_the_host(self):
        for url in ["https://evil.example\\@youtube.com/x", 'https://youtu.be/a"b', "https://youtu.be/a<b>",
                    "https://youtu.be/a'b", "https://youtu.be/a`b", "https://youtu.be/a{b}", "https://youtu.be/a|b",
                    "https://youtu.be/a^b", "https://youtu.be/\u00e9", "https://youtu.be/a\tb"]:
            with self.assertRaisesRegex(ValueError, "YouTube", msg=repr(url)):
                youtube.clean_page_url(url)


class MediaUrisTest(unittest.TestCase):
    def test_runs_yt_dlp_without_a_shell_with_a_timeout_and_the_link_after_the_options(self):
        run = FakeRun(f"{VIDEO}\n{AUDIO}\n")
        youtube.media_uris("https://youtu.be/x", run)
        [(argv, kwargs)] = run.calls
        self.assertEqual(argv[0], "yt-dlp")
        self.assertIn("--ignore-config", argv)
        self.assertEqual(argv[argv.index("-f") + 1], youtube.FORMAT)
        self.assertEqual(argv[-2:], ["--", "https://youtu.be/x"])
        self.assertEqual(argv[argv.index("--use-extractors") + 1], "youtube")
        self.assertLess(argv.index("--use-extractors"), argv.index("--"))
        self.assertEqual(kwargs["timeout"], 45)
        self.assertNotIn("shell", kwargs)

    def test_format_prefers_h264_up_to_1080p(self):
        choices = youtube.FORMAT.split("/")
        self.assertIn("[vcodec^=avc1]", choices[0])
        self.assertTrue(all("[height<=1080]" in c for c in choices))

    def test_returns_the_video_and_audio_urls_quoted_for_the_pipeline(self):
        self.assertEqual(youtube.media_uris("https://youtu.be/x", FakeRun(f"{VIDEO}\n{AUDIO}\n")), [f'"{VIDEO}"', f'"{AUDIO}"'])
        self.assertEqual(youtube.media_uris("https://youtu.be/x", FakeRun(f"{VIDEO}\n")), [f'"{VIDEO}"'])

    def test_a_timeout_is_an_error_that_names_the_limit(self):
        run = FakeRun(error=subprocess.TimeoutExpired(["yt-dlp"], 45, stderr=b"partial"))
        with self.assertRaisesRegex(ValueError, "within 45 s"):
            youtube.media_uris("https://youtu.be/x", run)

    def test_a_failing_or_missing_yt_dlp_is_an_error_with_its_message(self):
        failed = subprocess.CalledProcessError(1, ["yt-dlp"], stderr="ERROR: [youtube] x: Video unavailable\n")
        with self.assertRaisesRegex(ValueError, "Video unavailable"):
            youtube.media_uris("https://youtu.be/x", FakeRun(error=failed))
        with self.assertRaisesRegex(ValueError, "could not be resolved"):
            youtube.media_uris("https://youtu.be/x", FakeRun(error=FileNotFoundError("yt-dlp")))

    def test_anything_but_one_or_two_urls_is_refused(self):
        for out in ["", f"{VIDEO}\n{AUDIO}\n{AUDIO}\n"]:
            with self.assertRaisesRegex(ValueError, "unsupported"):
                youtube.media_uris("https://youtu.be/x", FakeRun(out))

    def test_an_unsafe_video_or_audio_url_never_reaches_the_pipeline(self):
        for bad in ['https://h/a" ! filesink location=/x', "https://h/a\\", "https://h/a b", "https://h/a!b",
                    "http://h/a", "file:///etc/passwd", "https://h/\u00e9"]:
            for out in [f"{bad}\n{AUDIO}\n", f"{VIDEO}\n{bad}\n"]:
                with self.assertRaisesRegex(ValueError, "unsafe", msg=repr(out)):
                    youtube.media_uris("https://youtu.be/x", FakeRun(out))


class ExclusiveRunTest(unittest.TestCase):
    def test_a_new_lookup_kills_the_one_still_running_and_that_one_fails_as_superseded(self):
        old, new = FakeProc(), FakeProc("out\n")
        new.finish.set()
        popen = FakePopen(old, new)
        outcome = []

        def first():
            try:
                youtube.run_exclusive(["yt-dlp"], 30, popen)
            except subprocess.SubprocessError as exc:
                outcome.append(exc)

        thread = threading.Thread(target=first)
        thread.start()
        for _ in range(500):
            if popen.started:
                break
            thread.join(0.01)
        self.assertEqual(youtube.run_exclusive(["yt-dlp"], 30, popen).stdout, "out\n")
        thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertTrue(old.killed)
        self.assertFalse(new.killed)
        self.assertIsInstance(outcome[0], youtube.Superseded)

    def test_a_lookup_that_times_out_is_killed(self):
        proc = FakeProc()
        with self.assertRaises(subprocess.TimeoutExpired):
            youtube.run_exclusive(["yt-dlp"], 0.05, FakePopen(proc))
        self.assertTrue(proc.killed)

    def test_a_failing_yt_dlp_carries_its_stderr(self):
        failed = FakeProc("", 1)
        failed.finish.set()
        with self.assertRaises(subprocess.CalledProcessError) as caught:
            youtube.run_exclusive(["yt-dlp"], 5, FakePopen(failed))
        self.assertEqual(caught.exception.stderr, "boom")


class YoutubePipelineTest(unittest.TestCase):
    def describe(self, uris):
        return pipelines.source_description(
            {"kind": "youtube", "url": "https://youtu.be/x"}, server.IMAGES, resolve_youtube=lambda url: uris
        )

    def test_separate_tracks_get_one_decoder_each_feeding_the_shared_branches(self):
        desc, branches = self.describe(['"https://v"', '"https://a"'])
        self.assertEqual(desc, 'uridecodebin name=d uri="https://v" uridecodebin name=a uri="https://a"')
        _, stream_branches = pipelines.source_description({"kind": "stream", "uri": "rtsp://h/a"}, server.IMAGES)
        self.assertEqual(branches, stream_branches)
        self.assertIn("interaudiosink", branches["audio"])

    def test_a_combined_track_has_one_decoder(self):
        desc, _ = self.describe(['"https://va"'])
        self.assertEqual(desc, 'uridecodebin name=d uri="https://va"')

    def test_an_uploaded_video_is_decoded_from_its_file_with_pad_linked_branches(self):
        desc, branches = pipelines.source_description({"kind": "video", "name": "a.mp4"}, server.IMAGES)
        self.assertEqual(desc, f"uridecodebin name=d uri={(server.IMAGES / 'a.mp4').as_uri()}")
        self.assertNotIn("alsasink", " ".join(branches.values()))


class ValidateTest(unittest.TestCase):
    def test_youtube_source_keeps_the_link_and_a_strict_loop(self):
        self.assertEqual(
            server.validate({"kind": "youtube", "url": "https://youtu.be/x"}),
            {"kind": "youtube", "url": "https://youtu.be/x", "loop": False},
        )
        self.assertIs(server.validate({"kind": "youtube", "url": "https://youtu.be/x", "loop": True})["loop"], True)
        for loop in ("true", 1, None):
            with self.assertRaisesRegex(ValueError, "loop"):
                server.validate({"kind": "youtube", "url": "https://youtu.be/x", "loop": loop})

    def test_youtube_source_with_another_host_is_refused(self):
        with self.assertRaisesRegex(ValueError, "YouTube"):
            server.validate({"kind": "youtube", "url": "https://example.com/watch?v=x"})


class YoutubePresetApiTest(ApiTestCase):
    def test_a_youtube_preset_is_saved_with_its_kind(self):
        status, preset = self.call("POST", "/api/streams", {"name": "Film", "kind": "youtube", "uri": "https://youtu.be/x", "loop": True})
        self.assertEqual(status, 201)
        self.assertEqual((preset["kind"], preset["uri"], preset["loop"]), ("youtube", "https://youtu.be/x", True))
        self.assertEqual(self.call("GET", "/api/streams")[1]["streams"], [preset])

    def test_a_youtube_preset_must_hold_a_youtube_link_and_the_kind_must_be_known(self):
        for body in [{"name": "a", "kind": "youtube", "uri": "rtsp://h/a"},
                     {"name": "a", "kind": "image", "uri": "a.png"},
                     {"name": "a", "kind": "youtube", "uri": "https://youtu.be/x", "loop": "yes"}]:
            self.assertEqual(self.call("POST", "/api/streams", body)[0], 400, body)
        self.assertEqual(self.call("GET", "/api/streams")[1], {"streams": []})


class VideoOnScreenTest(ApiTestCase):
    def test_a_looping_video_on_screen_cannot_be_deleted(self):
        shown = {"kind": "video", "name": "a.mp4", "loop": True}
        with mock.patch.object(server, "player", mock.Mock(status=lambda: {"source": shown}), create=True):
            self.assertEqual(self.call("DELETE", "/api/images/a.mp4")[0], 409)


if __name__ == "__main__":
    unittest.main()
