#!/usr/bin/env python3
"""
resilient_git_push.py - Resilient git push with dnspython local HTTP CONNECT proxy fallback.
When system /etc/resolv.conf (e.g. 1.1.1.1) intermittently drops DNS queries for github.com,
this helper spawns an in-process HTTP CONNECT proxy on 127.0.0.1:0 that resolves hosts via
dnspython across public DNS resolvers (8.8.8.8, 8.8.4.4, 9.9.9.9, 1.1.1.1) and relays raw TCP
so git's HTTPS TLS handshake and SNI verification stay 100% intact without sudo.
"""

import argparse
import datetime
import os
import select
import socket
import socketserver
import subprocess
import sys
import threading
import time

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(line_buffering=True)
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(line_buffering=True)

FALLBACK_NAMESERVERS = ["8.8.8.8", "8.8.4.4", "9.9.9.9", "1.1.1.1"]
BACKOFF_SECONDS = [5, 10, 20, 30]


def now_wib():
    wib = datetime.timezone(datetime.timedelta(hours=7))
    return datetime.datetime.now(wib).strftime("%Y-%m-%d %H:%M:%S WIB")


def resolve_ipv4_resilient(host):
    """Resolve host to IPv4 address using dnspython across public resolvers, fallback to system DNS."""
    try:
        import dns.resolver
        for ns in FALLBACK_NAMESERVERS:
            try:
                resolver = dns.resolver.Resolver(configure=False)
                resolver.nameservers = [ns]
                resolver.timeout = 3.0
                resolver.lifetime = 6.0
                answers = resolver.resolve(host, "A")
                if answers:
                    return str(answers[0])
            except Exception:
                continue
    except ImportError:
        pass

    infos = socket.getaddrinfo(host, None, socket.AF_INET, socket.SOCK_STREAM)
    if infos:
        return infos[0][4][0]
    raise socket.gaierror(f"Could not resolve IPv4 for {host}")


class _ConnectProxyHandler(socketserver.BaseRequestHandler):
    def handle(self):
        client = self.request
        client.settimeout(15)
        try:
            buf = b""
            while b"\r\n\r\n" not in buf:
                chunk = client.recv(4096)
                if not chunk:
                    return
                buf += chunk
                if len(buf) > 16384:
                    client.sendall(b"HTTP/1.1 400 Bad Request\r\n\r\n")
                    return

            head, _, rest = buf.partition(b"\r\n\r\n")
            first_line = head.splitlines()[0].decode("ascii", errors="replace")
            parts = first_line.split()
            if len(parts) < 2 or parts[0].upper() != "CONNECT":
                client.sendall(b"HTTP/1.1 405 Method Not Allowed\r\n\r\n")
                return

            target = parts[1]
            if ":" in target:
                host, port_s = target.rsplit(":", 1)
                port = int(port_s)
            else:
                host, port = target, 443

            ip = resolve_ipv4_resilient(host)
            upstream = socket.create_connection((ip, port), timeout=15)
            upstream.settimeout(None)
            client.settimeout(None)
            client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            if rest:
                upstream.sendall(rest)

            sockets = [client, upstream]
            while True:
                readable, _, exceptional = select.select(sockets, [], sockets, 120)
                if exceptional or not readable:
                    break
                for sock in readable:
                    data = sock.recv(65536)
                    if not data:
                        return
                    dst = upstream if sock is client else client
                    dst.sendall(data)
        except Exception:
            try:
                client.sendall(b"HTTP/1.1 502 Bad Gateway\r\n\r\n")
            except Exception:
                pass
        finally:
            try:
                if "upstream" in locals():
                    upstream.close()
            except Exception:
                pass


class _ThreadedTCPServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    allow_reuse_address = True
    daemon_threads = True


def start_connect_proxy():
    srv = _ThreadedTCPServer(("127.0.0.1", 0), _ConnectProxyHandler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, port


def system_dns_ok(host="github.com", port=443):
    try:
        socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_STREAM)
        return True
    except Exception:
        return False


def main():
    parser = argparse.ArgumentParser(description="Resilient git push with dnspython CONNECT proxy fallback")
    parser.add_argument("--repo", required=True, help="Path to git repository")
    parser.add_argument("--branch", required=True, help="Target branch to push")
    parser.add_argument("--remote", default="origin", help="Git remote name (default: origin)")
    parser.add_argument("--attempts", type=int, default=5, help="Max push attempts (default: 5)")
    parser.add_argument("--force", action="store_true", help="Use --force when pushing")
    parser.add_argument("--force-proxy", action="store_true", help="Always use local dnspython CONNECT proxy")
    args = parser.parse_args()

    use_proxy = args.force_proxy or (not system_dns_ok("github.com", 443))
    proxy_srv = None
    proxy_port = None

    try:
        for attempt in range(1, args.attempts + 1):
            if use_proxy and proxy_srv is None:
                proxy_srv, proxy_port = start_connect_proxy()
                print(f"[{now_wib()}] Started local dnspython CONNECT proxy on 127.0.0.1:{proxy_port}", flush=True)

            cmd = ["git", "-C", args.repo]
            if use_proxy and proxy_port is not None:
                cmd.extend(["-c", f"http.proxy=http://127.0.0.1:{proxy_port}"])
            cmd.append("push")
            if args.force:
                cmd.append("--force")
            cmd.extend([args.remote, args.branch])

            mode_label = "via dnspython proxy" if (use_proxy and proxy_port) else "direct"
            print(f"[{now_wib()}] Pushing to {args.branch} branch ({mode_label}, attempt {attempt}/{args.attempts})...", flush=True)

            res = subprocess.run(cmd, capture_output=True, text=True, timeout=90)
            combined = ((res.stdout or "") + "\n" + (res.stderr or "")).strip()
            if combined:
                print(combined, flush=True)

            if res.returncode == 0:
                print(f"[{now_wib()}] Push to {args.branch} branch succeeded on attempt {attempt}.", flush=True)
                return 0

            low = combined.lower()
            if (
                "could not resolve host" in low
                or "temporary failure in name resolution" in low
                or "name or service not known" in low
            ):
                use_proxy = True

            if attempt < args.attempts:
                delay = BACKOFF_SECONDS[min(attempt - 1, len(BACKOFF_SECONDS) - 1)]
                print(f"[{now_wib()}] Git push failed on attempt {attempt}/{args.attempts}. Retrying in {delay}s...", flush=True)
                time.sleep(delay)

        print(f"[{now_wib()}] Error: Git push failed after {args.attempts} attempts due to remote GitHub server issue.", flush=True)
        return 1
    finally:
        if proxy_srv is not None:
            try:
                proxy_srv.shutdown()
                proxy_srv.server_close()
            except Exception:
                pass


if __name__ == "__main__":
    sys.exit(main())