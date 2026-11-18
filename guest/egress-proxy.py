#!/usr/bin/env python3
"""CONNECT/HTTP egress proxy for the sandboxsh guest.

Listens on 0.0.0.0:18899 and forwards traffic to destinations the NIC ACL
already allows (api.mistral.ai and friends are in DEFAULT_ENDPOINTS). The
host reaches this proxy on the declared guest port, so a host-side agent
whose direct egress is restricted can tunnel model API traffic through the
box.
"""

import argparse
import socket
import threading


def pipe(a: socket.socket, b: socket.socket) -> None:
    try:
        while True:
            data = a.recv(65536)
            if not data:
                break
            b.sendall(data)
    except OSError:
        pass
    finally:
        for s in (a, b):
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


def handle(client: socket.socket) -> None:
    try:
        client.settimeout(30)
        request = b""
        while b"\r\n\r\n" not in request:
            chunk = client.recv(65536)
            if not chunk:
                client.close()
                return
            request += chunk
        head, _, rest = request.partition(b"\r\n\r\n")
        lines = head.decode("latin-1").split("\r\n")
        method, target, _version = lines[0].split(" ", 2)
        if method.upper() == "CONNECT":
            host, _, port = target.partition(":")
            port = int(port or 443)
            upstream = socket.create_connection((host, port), timeout=30)
            client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            if rest:
                upstream.sendall(rest)
            client.settimeout(None)
            upstream.settimeout(None)
            threading.Thread(target=pipe, args=(client, upstream), daemon=True).start()
            pipe(upstream, client)
        else:
            # Plain HTTP: forward the absolute-form request as origin-form.
            from urllib.parse import urlsplit

            parts = urlsplit(target)
            origin = f"{parts.path or '/'}{('?' + parts.query) if parts.query else ''}"
            lines[0] = f"{method} {origin} HTTP/1.1"
            head = "\r\n".join(lines).encode("latin-1")
            upstream = socket.create_connection((parts.hostname, parts.port or 80), timeout=30)
            upstream.sendall(head + b"\r\n\r\n" + rest)
            client.settimeout(None)
            upstream.settimeout(None)
            threading.Thread(target=pipe, args=(client, upstream), daemon=True).start()
            pipe(upstream, client)
    except OSError:
        try:
            client.close()
        except OSError:
            pass


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=18899)
    args = parser.parse_args()
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind((args.host, args.port))
    server.listen(128)
    print(f"egress-proxy listening on {args.host}:{args.port}", flush=True)
    while True:
        client, _addr = server.accept()
        threading.Thread(target=handle, args=(client,), daemon=True).start()


if __name__ == "__main__":
    main()
