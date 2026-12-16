#!/usr/bin/env python3
"""Local HTTP + SMTP test doubles.  Record every request; never talk to the internet."""
import email
import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class HTTPRecorder:
    def __init__(self, host="127.0.0.1", port=0):
        rec = self
        rec.requests = []

        class H(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _eat(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(n) if n else b""
                rec.requests.append({
                    "method": self.command, "path": self.path,
                    "headers": {k: v for k, v in self.headers.items()},
                    "body": body, "text": body.decode("utf-8", "replace"),
                })
                try:
                    rec.requests[-1]["json"] = json.loads(rec.requests[-1]["text"]) if rec.requests[-1]["text"] else None
                except ValueError:
                    rec.requests[-1]["json"] = None

            def do_GET(self):
                self._eat()
                if rec.fail_next:
                    rec.fail_next -= 1
                    self.send_response(500)
                    self.end_headers()
                    self.wfile.write(b"fail")
                    return
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"ok")

            def do_POST(self):
                self.do_GET()

            def do_PUT(self):
                self.do_GET()

        self.fail_next = 0
        self.httpd = ThreadingHTTPServer((host, port), H)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.port = self.httpd.server_address[1]
        self.url = "http://%s:%d" % (host, self.port)

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class SMTPRecorder:
    """Minimal SMTP (EHLO/MAIL/RCPT/DATA/QUIT) that stores messages.  No auth needed.
    STARTTLS is advertised as not supported so clients using 'none' or a starttls
    fallback after a refused STARTTLS need tls=none in tests."""

    def __init__(self, host="127.0.0.1", port=0):
        self.messages = []
        self.sock = socket.socket()
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind((host, port))
        self.sock.listen(8)
        self.port = self.sock.getsockname()[1]
        self.host = host
        self._stop = False
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def stop(self):
        self._stop = True
        try:
            socket.create_connection((self.host, self.port), timeout=0.2).close()
        except OSError:
            pass
        self.sock.close()

    def _run(self):
        while not self._stop:
            try:
                self.sock.settimeout(0.5)
                conn, _ = self.sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._session, args=(conn,), daemon=True).start()

    def _session(self, conn):
        f = conn.makefile("rwb")
        def send(line):
            conn.sendall((line + "\r\n").encode("ascii"))
        send("220 localhost ESMTP test")
        buf, mail_from, rcpt, in_data = b"", "", [], False
        try:
            while True:
                line = b""
                if in_data:
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    buf += chunk
                    if b"\r\n.\r\n" in buf or b"\n.\r\n" in buf or b"\n.\n" in buf:
                        raw, _, rest = buf.partition(b"\r\n.\r\n")
                        if raw == buf:
                            raw, _, rest = buf.partition(b"\n.\r\n")
                        if raw == buf:
                            raw, _, rest = buf.partition(b"\n.\n")
                        msg = email.message_from_bytes(raw)
                        self.messages.append({
                            "from": mail_from, "to": list(rcpt),
                            "subject": str(msg.get("Subject", "")),
                            "body": _email_body(msg), "raw": raw,
                            "filename": [p.get_filename() for p in msg.walk() if p.get_filename()],
                        })
                        send("250 OK")
                        in_data, buf, mail_from, rcpt = False, rest, "", []
                    continue
                line = b""
                while not line.endswith(b"\n"):
                    bte = conn.recv(1)
                    if not bte:
                        return
                    line += bte
                cmd = line.decode("utf-8", "replace").strip()
                up = cmd.upper()
                if up.startswith("EHLO") or up.startswith("HELO"):
                    send("250-localhost")
                    send("250 HELP")
                elif up.startswith("MAIL"):
                    mail_from = cmd
                    send("250 OK")
                elif up.startswith("RCPT"):
                    rcpt.append(cmd)
                    send("250 OK")
                elif up == "DATA":
                    send("354 End data with <CR><LF>.<CR><LF>")
                    in_data, buf = True, b""
                elif up == "RSET":
                    mail_from, rcpt = "", []
                    send("250 OK")
                elif up == "QUIT":
                    send("221 bye")
                    return
                elif up == "NOOP":
                    send("250 OK")
                elif up == "STARTTLS":
                    send("502 not supported")
                else:
                    send("250 OK")
        except OSError:
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass


def _email_body(msg):
    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_type() == "text/plain" and part.get_filename() is None:
                payload = part.get_payload(decode=True)
                return payload.decode(part.get_content_charset() or "utf-8", "replace") if payload else ""
        return ""
    payload = msg.get_payload(decode=True)
    return payload.decode(msg.get_content_charset() or "utf-8", "replace") if payload else str(msg.get_payload())
