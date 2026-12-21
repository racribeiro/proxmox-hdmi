import json
import socket
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_server  # noqa: E402

server = test_server.server
PNG = test_server.PNG

DECLARED = 1024 * 1024
CHUNK = b"x" * 64 * 1024


class RejectedUploadTest(test_server.ApiTestCase):
    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        patcher = mock.patch.object(server, "IMAGES", Path(tmp.name))
        patcher.start()
        self.addCleanup(patcher.stop)

    def upload_while_rejected(self, first, declared=DECLARED):
        """Keep sending a body the server has already answered; return the whole reply."""
        with socket.create_connection(("127.0.0.1", self.httpd.server_port), timeout=5) as sock:
            head = f"PUT /api/images/a.png HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer {server.TOKEN}\r\nContent-Length: {declared}\r\n\r\n"
            sock.sendall(head.encode() + first)
            sent = len(first)
            while sent < declared:
                chunk = CHUNK[: declared - sent]
                sock.sendall(chunk)
                sent += len(chunk)
                time.sleep(0.2 if sent == len(first) + len(chunk) else 0)  # lets the server answer and close
            reply = b""
            while data := sock.recv(4096):
                reply += data
        return reply

    def assert_error_reply(self, reply, status, message):
        self.assertTrue(reply.startswith(f"HTTP/1.0 {status} ".encode()), reply[:80])
        self.assertEqual(json.loads(reply.split(b"\r\n\r\n", 1)[1]), {"error": message})

    def test_a_wrong_signature_is_answered_to_a_client_still_sending_the_body(self):
        reply = self.upload_while_rejected(b"not a png" + CHUNK)
        self.assert_error_reply(reply, 400, "file content is not a valid PNG")

    def test_an_oversized_upload_is_answered_to_a_client_still_sending_the_body(self):
        with mock.patch.object(server, "MAX_UPLOAD", 1000):
            reply = self.upload_while_rejected(PNG)
        self.assert_error_reply(reply, 413, "body over 1000 bytes")


if __name__ == "__main__":
    unittest.main()
