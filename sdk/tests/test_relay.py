"""runner.relay: small writes pass at once (no Nagle wait), the bytes and the counts stay exact."""
import socket
import statistics
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from runner.relay import CountingRelay  # noqa: E402

HEAD, BODY, ROUNDS = 200, 300, 40


def read_exact(s, n):
    b = b""
    while len(b) < n:
        part = s.recv(n - len(b))
        assert part, "connection closed early"
        b += part
    return b


def send_in_two(s, msg):
    s.sendall(msg[:HEAD])
    time.sleep(0.001)               # so that the relay reads, and passes on, two parts
    s.sendall(msg[HEAD:])


def message(i, way):
    return f"{way}{i:04d}".encode().ljust(HEAD + BODY, b"." if way == "q" else b"-")


def test_two_part_messages_do_not_wait_for_an_ack():
    srv = socket.create_server(("127.0.0.1", 0))
    srv.settimeout(10)
    got = []

    def serve():
        s, _ = srv.accept()
        with s:
            s.settimeout(10)
            s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            for i in range(ROUNDS):
                got.append(read_exact(s, HEAD + BODY))
                send_in_two(s, message(i, "a"))
            got.append(s.recv(1))           # the client's end is passed on, so the last bytes up are counted

    t = threading.Thread(target=serve, daemon=True)
    t.start()
    relay = CountingRelay(*srv.getsockname()).start()
    took, answers = [], []
    try:
        with socket.create_connection(("127.0.0.1", relay.port), timeout=10) as c:
            c.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            for i in range(ROUNDS):
                t0 = time.perf_counter()
                send_in_two(c, message(i, "q"))
                answers.append(read_exact(c, HEAD + BODY))
                took.append(time.perf_counter() - t0)
            c.shutdown(socket.SHUT_WR)
            assert c.recv(1) == b""         # the server's end is passed on, so the last bytes down are counted
        t.join(timeout=10)
    finally:
        relay.stop()
        srv.close()
    assert got == [message(i, "q") for i in range(ROUNDS)] + [b""]
    assert answers == [message(i, "a") for i in range(ROUNDS)]
    n = ROUNDS * (HEAD + BODY)
    assert relay.totals()[:2] == (n, n)
    # without TCP_NODELAY each direction waits for a delayed ACK (about 40 ms on Linux)
    assert statistics.median(took) < 0.02, f"median {statistics.median(took) * 1000:.1f} ms"
