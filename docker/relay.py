"""Fixed-destination byte relay. Preserve streaming responses and half-closes."""

import select
import socket
import threading
from contextlib import contextmanager


def forward(client, destination, slots):
    try:
        with client, socket.socket(family(destination)) as upstream:
            upstream.settimeout(10)
            upstream.connect(destination)
            peers = {client: upstream, upstream: client}
            for sock in peers:
                sock.settimeout(60)
            while peers:
                ready, _, _ = select.select(list(peers), [], [], 300)
                if not ready:
                    break
                for src in ready:
                    data = src.recv(65536)
                    if data:
                        peers[src].sendall(data)
                    else:
                        peers.pop(src).shutdown(socket.SHUT_WR)
    except OSError:
        pass  # Closing both ends signals failure without logging untrusted traffic.
    finally:
        slots.release()


def family(address):
    return socket.AF_UNIX if isinstance(address, str) else socket.AF_INET


@contextmanager
def relay(source, destination):
    slots = threading.BoundedSemaphore(16)
    stop = threading.Event()
    with socket.socket(family(source)) as listener:
        listener.bind(source)
        listener.listen(16)
        listener.settimeout(0.2)

        def serve():
            while not stop.is_set():
                try:
                    client, _ = listener.accept()
                except TimeoutError:
                    continue
                if slots.acquire(blocking=False):
                    threading.Thread(target=forward, args=(client, destination, slots), daemon=True).start()
                else:
                    client.close()

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        try:
            yield listener.getsockname()
        finally:
            stop.set()
            thread.join()
