"""Job-scoped HTTP and CONNECT proxy for explicit destination grants."""
import base64
import contextlib
import http.client
import ipaddress
import re
import secrets
import select
import socket
import urllib.parse


def rule(value):
    """A DNS name, IP or CIDR, optionally restricted to one port."""
    host, port = value, None
    if value.startswith("["):
        host, end, suffix = value[1:].partition("]")
        if not end or (suffix and not suffix.startswith(":")):
            raise ValueError("expected [address]:port")
        if suffix:
            port = int(suffix[1:])
    elif value.count(":") == 1:
        host, number = value.split(":")
        port = int(number)
    if port is not None and not 1 <= port <= 65535:
        raise ValueError("port outside 1..65535")
    try:
        return ipaddress.ip_network(host), port
    except ValueError:
        if not re.fullmatch(r"[a-zA-Z0-9_-]+(?:\.[a-zA-Z0-9_-]+)*", host):
            raise ValueError(f"invalid host or range {host!r}") from None
        return host.lower(), port


class Proxy:
    def __init__(self, rules, gateway_port):
        self.rules = [rule(value) for value in rules]
        credentials = "job:" + secrets.token_hex(24)
        self.auth = "Basic " + base64.b64encode(credentials.encode()).decode()
        self.url = f"http://{credentials}@127.0.0.1:{gateway_port}"

    def environment(self):
        env = {"http_proxy": self.url, "https_proxy": self.url, "no_proxy": "127.0.0.1"}
        return {**env, **{k.upper(): v for k, v in env.items()}}

    def permits(self, host, port):
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            address = None
        for target, required in self.rules:
            if required is not None and required != port:
                continue
            if isinstance(target, str):
                if host.lower() == target:
                    return True
            elif address is not None and address in target:
                return True
        return False

    def handle(self, client):
        if client.headers.get("Proxy-Authorization") != self.auth:
            client.send_error(403)
            return
        tunnel = client.command == "CONNECT"
        try:
            url = urllib.parse.urlsplit("//" + client.path if tunnel else client.path)
            port = url.port if tunnel else url.port or 80
            if (not url.hostname or not port or url.username is not None or (not tunnel and url.scheme != "http")
                    or not self.permits(url.hostname, port)):
                client.send_error(403)
                return
            if client.headers.get("Transfer-Encoding"):
                client.send_error(501, "chunked request bodies are unsupported")
                return
            size = int(client.headers.get("Content-Length", "0"))
            if not 0 <= size <= 64 * 1024 * 1024:
                client.send_error(413)
                return
        except ValueError:
            client.send_error(400)
            return
        try:
            if tunnel:
                with socket.create_connection((url.hostname, port), timeout=15) as upstream:
                    client.send_response(200, "Connection established")
                    client.end_headers()
                    self.tunnel(client.connection, upstream)
                return
            with contextlib.closing(http.client.HTTPConnection(url.hostname, port, timeout=60)) as upstream:
                headers = {k: v for k, v in client.headers.items()
                           if k.lower() not in ("host", "connection", "content-length", "upgrade")
                           and not k.lower().startswith("proxy-")}
                path = urllib.parse.urlunsplit(("", "", url.path or "/", url.query, ""))
                upstream.request(client.command, path, client.rfile.read(size) if size else None, headers)
                with upstream.getresponse() as response:
                    client.send_response(response.status)
                    for key, value in response.getheaders():
                        if key.lower() not in ("connection", "transfer-encoding", "proxy-authenticate"):
                            client.send_header(key, value)
                    client.end_headers()
                    while data := response.read1(65536):
                        client.wfile.write(data)
        except (http.client.HTTPException, OSError):
            client.send_error(502)

    @staticmethod
    def tunnel(client, upstream):
        while True:
            ready, _, _ = select.select([client, upstream], [], [], 120)
            if not ready:
                return
            for src in ready:
                data = src.recv(65536)
                if not data:
                    return
                dst = upstream if src is client else client
                dst.sendall(data)
