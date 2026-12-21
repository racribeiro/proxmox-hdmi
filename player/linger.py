import socket
import time

LINGER_SECONDS = 3
LINGER_BYTES = 8 * 1024 * 1024
READ_SIZE = 64 * 1024


# Closing with unread data in the receive buffer makes the kernel send a RST, which can
# reach a client that is still sending before it has read the response.
def linger_close(sock, seconds=LINGER_SECONDS, limit=LINGER_BYTES):
    deadline = time.monotonic() + seconds
    try:
        sock.shutdown(socket.SHUT_WR)
        while limit > 0 and (left := deadline - time.monotonic()) > 0:
            sock.settimeout(left)
            data = sock.recv(min(READ_SIZE, limit))
            if not data:
                return
            limit -= len(data)
    except OSError:
        pass
