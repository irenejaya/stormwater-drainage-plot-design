# -*- coding: utf-8 -*-
"""Tiny HTTP server that hands the 3D scene to the browser viewer.

It runs on Qt's own event loop (``QTcpServer``), so there are no threads to
race QGIS, and it listens on 127.0.0.1 only. Every URL starts with a random
token, so no other web page or program can drive it. The viewer page, its
scripts and the scene data all come from this one origin, which avoids the
browser's restrictions on pages opened from ``file://``.

Routes, all under ``/<token>/``:

* static files from the plugin's ``viewer`` folder (``index.html`` etc.)
* ``scene.json`` and ``ground.bin`` - the current scene, set with :meth:`set_scene`
* ``pick?scene=N&kind=pipe|pit&i=K`` - a click in the viewer, passed to the
  pick handler, whose dict reply is sent back as JSON
* ``map?scene=N`` - the QGIS map image to lay on the ground. Drawing it takes
  a few seconds, so the map handler answers 202 until it is ready and the
  viewer asks again.
"""

import json
import mimetypes
import os
import secrets
from urllib.parse import parse_qs, unquote, urlsplit

from qgis.PyQt.QtCore import QObject
from qgis.PyQt.QtNetwork import QHostAddress, QTcpServer

MAX_REQUEST_BYTES = 16 * 1024  # a GET with a short query never comes close

CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json",
    ".bin": "application/octet-stream",
    ".jpg": "image/jpeg",
    ".svg": "image/svg+xml",
}

STATUS_TEXT = {200: "OK", 202: "Accepted", 400: "Bad Request", 404: "Not Found",
               405: "Method Not Allowed", 409: "Conflict", 431: "Request Header Fields Too Large",
               500: "Internal Server Error"}


class ViewerServer(QObject):
    def __init__(self, root_dir, parent=None):
        super().__init__(parent)
        self._root = os.path.realpath(root_dir)
        self._token = secrets.token_urlsafe(16)
        self._server = QTcpServer(self)
        self._server.newConnection.connect(self._on_new_connection)
        self._buffers = {}  # socket -> bytes received so far
        self._scene_json = b""
        self._ground = b""
        self._pick_handler = None
        self._map_handler = None

    # ------------------------------------------------------------ public
    def start(self):
        """Start listening on a free local port. Returns ``True`` on success."""
        if self._server.isListening():
            return True
        return self._server.listen(QHostAddress(QHostAddress.SpecialAddress.LocalHost), 0)

    def stop(self):
        self._server.close()
        for socket in list(self._buffers):
            socket.abort()
        self._buffers.clear()

    def error_text(self):
        return self._server.errorString()

    def url(self):
        return f"http://127.0.0.1:{self._server.serverPort()}/{self._token}/index.html"

    def set_scene(self, payload, ground_bytes):
        self._scene_json = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        self._ground = ground_bytes or b""

    def set_pick_handler(self, handler):
        """``handler(query)`` gets the pick query as a dict of strings and
        returns a JSON-able dict for the viewer."""
        self._pick_handler = handler

    def set_map_handler(self, handler):
        """``handler(query)`` gets the map query as a dict of strings and
        returns ``(status, body_bytes, content_type)``."""
        self._map_handler = handler

    # ----------------------------------------------------------- sockets
    def _on_new_connection(self):
        while self._server.hasPendingConnections():
            socket = self._server.nextPendingConnection()
            self._buffers[socket] = b""
            socket.readyRead.connect(lambda s=socket: self._on_ready_read(s))
            socket.disconnected.connect(lambda s=socket: self._on_disconnected(s))

    def _on_disconnected(self, socket):
        self._buffers.pop(socket, None)
        socket.deleteLater()

    def _on_ready_read(self, socket):
        if socket not in self._buffers:
            return  # already answered
        data = self._buffers[socket] + socket.readAll().data()
        if b"\r\n\r\n" not in data:
            if len(data) > MAX_REQUEST_BYTES:
                self._send(socket, 431, b"", "text/plain")
            else:
                self._buffers[socket] = data
            return
        del self._buffers[socket]
        try:
            request_line = data.split(b"\r\n", 1)[0].decode("latin-1")
            method, target, _version = request_line.split(" ", 2)
        except ValueError:
            self._send(socket, 400, b"", "text/plain")
            return
        if method not in ("GET", "HEAD"):
            self._send(socket, 405, b"", "text/plain")
            return
        status, body, content_type = self._route(target)
        self._send(socket, status, b"" if method == "HEAD" else body, content_type,
                   length=len(body))

    def _send(self, socket, status, body, content_type, length=None):
        headers = (
            f"HTTP/1.1 {status} {STATUS_TEXT.get(status, 'Error')}\r\n"
            f"Content-Type: {content_type}\r\n"
            f"Content-Length: {len(body) if length is None else length}\r\n"
            "Cache-Control: no-store\r\n"
            "X-Content-Type-Options: nosniff\r\n"
            "Connection: close\r\n\r\n"
        ).encode("latin-1")
        self._buffers.pop(socket, None)
        socket.write(headers + body)
        socket.disconnectFromHost()  # closes once everything is written

    # ------------------------------------------------------------ routes
    def _route(self, target):
        parts = urlsplit(target)
        path = unquote(parts.path)
        prefix = f"/{self._token}/"
        if not path.startswith(prefix):
            return 404, b"Not found", "text/plain"
        name = path[len(prefix):] or "index.html"

        if name == "scene.json":
            return 200, self._scene_json, CONTENT_TYPES[".json"]
        if name == "ground.bin":
            return 200, self._ground, CONTENT_TYPES[".bin"]
        if name == "pick":
            query = {key: values[0] for key, values in parse_qs(parts.query).items()}
            try:
                reply = self._pick_handler(query) if self._pick_handler else {"ok": False}
            except Exception as exc:  # noqa: BLE001 - never let a click kill the server
                reply = {"ok": False, "message": f"QGIS could not show it: {exc}"}
            return 200, json.dumps(reply).encode("utf-8"), CONTENT_TYPES[".json"]
        if name == "map":
            query = {key: values[0] for key, values in parse_qs(parts.query).items()}
            try:
                if self._map_handler is None:
                    raise RuntimeError("no map handler")
                return self._map_handler(query)
            except Exception as exc:  # noqa: BLE001 - never let the map kill the server
                reply = {"message": f"QGIS could not draw the map: {exc}"}
                return 500, json.dumps(reply).encode("utf-8"), CONTENT_TYPES[".json"]
        return self._static(name)

    def _static(self, name):
        full = os.path.realpath(os.path.join(self._root, name))
        # Only files inside the viewer folder, never anything above it.
        if not full.startswith(self._root + os.sep) or not os.path.isfile(full):
            return 404, b"Not found", "text/plain"
        ext = os.path.splitext(full)[1].lower()
        content_type = CONTENT_TYPES.get(ext) or mimetypes.guess_type(full)[0] or "application/octet-stream"
        with open(full, "rb") as handle:
            return 200, handle.read(), content_type
