import ipaddress
import re
import select
import socket
import socketserver
import threading

GOOGLE_HOSTS = {
    "accounts.google.com", "oauth2.googleapis.com", "openidconnect.googleapis.com",
    "antigravity.google", "www.antigravity.google", "antigravity.googleapis.com",
    "cloudcode-pa.googleapis.com", "daily-cloudcode-pa.googleapis.com",
    "businessaicode.googleapis.com",
    "aiplatform.googleapis.com", "generativelanguage.googleapis.com",
    "www.googleapis.com", "www.gstatic.com",
}
TARGET = re.compile(rb"CONNECT ([a-zA-Z0-9.-]+):443 HTTP/1\.[01]")
AVAILABLE = threading.BoundedSemaphore(24)

def dial(host):
    for family, kind, protocol, _, address in socket.getaddrinfo(
        host, 443, type=socket.SOCK_STREAM
    ):
        ip = ipaddress.ip_address(address[0])
        if not ip.is_global or ip.is_multicast:
            continue
        upstream = socket.socket(family, kind, protocol)
        upstream.settimeout(8)
        try:
            upstream.connect(address)
            return upstream
        except OSError:
            upstream.close()
    raise OSError("Unable to connect to the Google endpoint")

class ConnectProxy(socketserver.BaseRequestHandler):
    def reply(self, status):
        self.request.sendall(b"HTTP/1.1 " + status + b"\r\n\r\n")

    def handle(self):
        if not AVAILABLE.acquire(blocking=False):
            self.reply(b"503 Service Unavailable")
            return
        try:
            self.tunnel()
        except (OSError, ValueError):
            pass
        finally:
            AVAILABLE.release()

    def tunnel(self):
        client = self.request
        client.settimeout(10)
        data = bytearray()
        while b"\r\n\r\n" not in data and len(data) < 8192:
            packet = client.recv(8192 - len(data))
            if not packet:
                return
            data.extend(packet)
        headers, separator, remainder = bytes(data).partition(b"\r\n\r\n")
        first_line = headers.partition(b"\r\n")[0]
        match = TARGET.fullmatch(first_line)
        if not separator or not match:
            self.reply(b"400 Bad Request")
            return
        host = match[1].decode("ascii").lower().rstrip(".")
        if host not in GOOGLE_HOSTS:
            print("Denied CONNECT to", host, flush=True)
            self.reply(b"403 Forbidden")
            return
        try:
            upstream = dial(host)
        except OSError:
            self.reply(b"502 Bad Gateway")
            return
        with upstream:
            self.reply(b"200 Connection Established")
            if remainder:
                upstream.sendall(remainder)
            peers = {client: upstream, upstream: client}
            while True:
                pending, _, _ = select.select(list(peers), [], [], 180)
                if not pending:
                    return
                for source in pending:
                    chunk = source.recv(65536)
                    if not chunk:
                        return
                    peers[source].sendall(chunk)

server = socketserver.ThreadingUnixStreamServer(
    "", ConnectProxy, bind_and_activate=False
)
server.daemon_threads = True
server.socket.close()
server.socket = socket.socket(fileno=3)
server.serve_forever()

