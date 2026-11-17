"""Loopback CONNECT endpoint for the Windows-hosted WeCom archive receiver.

The Finance SDK negotiates TLS with WeCom. The relay pins its own outbound
sockets to the provisioned Windows interface GUID and accepts one authority.
"""
import argparse
import base64
import ctypes
import hmac
import ipaddress
import json
import os
from pathlib import Path
import select
import socket
import socketserver
import struct
import threading
import uuid


HOST = "qyapi.weixin.qq.com"
AUTHORITY = (HOST + ":443").encode("ascii")
MAX_HEADERS = 8192
IDLE_SECONDS = 90


def interface_index(guid):
    # Resolve at connection time as Windows interface indices may be reused.
    iphlpapi = ctypes.WinDLL("iphlpapi")
    native_guid = ctypes.create_string_buffer(guid.bytes_le)
    luid = ctypes.c_uint64()
    index = ctypes.c_uint32()
    if iphlpapi.ConvertInterfaceGuidToLuid(ctypes.byref(native_guid), ctypes.byref(luid)):
        raise OSError("Configured network interface unavailable")
    if iphlpapi.ConvertInterfaceLuidToIndex(ctypes.byref(luid), ctypes.byref(index)) or not index.value:
        raise OSError("Configured network interface has no index")
    return index.value


def connect_wecom(guid):
    idx = interface_index(guid)
    addresses = socket.getaddrinfo(HOST, 443, socket.AF_INET, socket.SOCK_STREAM)
    for family, kind, protocol, _, remote in addresses:
        ip = ipaddress.ip_address(remote[0])
        if not ip.is_global or ip.is_multicast:
            continue
        upstream = socket.socket(family, kind, protocol)
        try:
            upstream.settimeout(8)
            # Windows requires the IPv4 interface index in network byte order.
            upstream.setsockopt(socket.IPPROTO_IP, 31, struct.pack("!I", idx))  # IP_UNICAST_IF
            upstream.connect(remote)
            return upstream
        except OSError:
            upstream.close()
    raise OSError("Official WeCom endpoint unavailable on configured interface")


class ConnectHandler(socketserver.StreamRequestHandler):
    # Keep the first bytes of the TLS ClientHello out of a buffered HTTP reader.
    rbufsize = 0

    def reply(self, status, extra=b""):
        self.wfile.write(b"HTTP/1.1 " + status + b"\r\n" + extra +
                         b"Content-Length: 0\r\nConnection: close\r\n\r\n")

    def handle(self):
        self.connection.settimeout(6)
        first = self.rfile.readline(1024).rstrip(b"\r\n")
        if first not in (b"CONNECT " + AUTHORITY + b" HTTP/1.1",
                         b"CONNECT " + AUTHORITY + b" HTTP/1.0"):
            self.reply(b"403 Forbidden")
            return
        total = len(first)
        authorization = b""
        while total < MAX_HEADERS:
            line = self.rfile.readline(2048)
            if line == b"\r\n":
                break
            if not line.endswith(b"\r\n"):
                return
            total += len(line)
            field, _, value = line.partition(b":")
            if field.strip().lower() == b"proxy-authorization":
                authorization = value.strip()
        else:
            self.reply(b"431 Request Header Fields Too Large")
            return
        if not hmac.compare_digest(authorization, self.server.authorization):
            self.reply(b"407 Proxy Authentication Required",
                       b'Proxy-Authenticate: Basic realm="wecom-receiver"\r\n')
            return
        try:
            upstream = connect_wecom(self.server.interface_guid)
        except OSError:
            self.reply(b"502 Bad Gateway")
            return
        with upstream:
            self.wfile.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            upstream.settimeout(IDLE_SECONDS)
            self.connection.settimeout(IDLE_SECONDS)
            peers = {upstream: self.connection, self.connection: upstream}
            while True:
                readable, _, _ = select.select(list(peers), [], [], IDLE_SECONDS)
                if not readable:
                    return
                for peer in readable:
                    data = peer.recv(65536)
                    if not data:
                        return
                    peers[peer].sendall(data)


class LoopbackServer(socketserver.ThreadingTCPServer):
    daemon_threads = True
    request_queue_size = 16

    def __init__(self, cfg):
        port = cfg["listen_port"]
        if isinstance(port, bool) or not isinstance(port, int) or not 1024 <= port <= 65535:
            raise ValueError("Invalid loopback port")
        self.interface_guid = uuid.UUID(str(cfg["interface_guid"]))
        user = cfg["proxy_user"]
        password = cfg["proxy_password"]
        if not user or ":" in user or len(password) < 24:
            raise ValueError("Invalid private proxy credential")
        self.authorization = b"Basic " + base64.b64encode((user + ":" + password).encode("ascii"))
        self.slots = threading.BoundedSemaphore(8)
        super().__init__(("127.0.0.1", port), ConnectHandler)

    def server_bind(self):
        self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()

    def handle_error(self, request, client_address):
        # HTTP headers and SDK TLS traffic are never logged by this service.
        pass


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config-file", type=Path, required=True)
    args = parser.parse_args()
    if os.name != "nt":
        parser.error("Requires a Windows physical network interface")
    settings = json.loads(args.config_file.read_text(encoding="utf-8-sig"))
    with LoopbackServer(settings) as server:
        server.serve_forever()


if __name__ == "__main__":
    main()
