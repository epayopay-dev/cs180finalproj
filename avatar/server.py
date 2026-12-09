# server.py: serves this folder and turns an uploaded video into a scan, so the viewer can take
# a .mov directly. Browsers can't run Object Capture, so the upload is handed to ./scan here.
# Run: python3 server.py, then open http://localhost:8000/viewer.html (python3 server.py 8010: 8010 and 8011 instead)
# /map/... is the project's map/ folder (the maps the game plays on), next to this one.
# /ws relays the game between everyone playing (see relay()). Port 8001 serves the game and nothing else, for
# friends: `tailscale funnel 8001` gives it a public https URL.
import base64
import functools
import hashlib
import http.server
import itertools
import json
import pathlib
import posixpath
import re
import struct
import subprocess
import sys
import threading
import urllib.parse
import uuid

ROOT = pathlib.Path(__file__).resolve().parent
MAX_UPLOAD = 2 << 30  # 2 GB
VIDEO_EXTS = {"mov", "mp4", "m4v"}

# Everyone connected to /ws, oldest first. The oldest is the host: its browser runs the round.
peers, peers_lock, ids = {}, threading.Lock(), itertools.count(1)


def ws_send(peer, message):
    data = json.dumps(message).encode()
    n = len(data)
    head = struct.pack("!BB", 0x81, n) if n < 126 else struct.pack("!BBH", 0x81, 126, n) if n < 1 << 16 else struct.pack("!BBQ", 0x81, 127, n)
    with peer.send_lock:  # several relay threads write to the same socket
        peer.wfile.write(head + data)


def ws_recv(peer):
    """The next text message, or None once the browser goes. ponytail: no fragmented frames (browsers don't
    split messages this small) and no pings (browsers don't send them)."""
    try:
        b1, b2 = peer.rfile.read(2)
        n = b2 & 127
        if n >= 126:
            n = int.from_bytes(peer.rfile.read(2 if n == 126 else 8), "big")
        if b1 & 15 == 8 or n > 1 << 20:  # close, or bigger than any game message
            return None
        mask, data = peer.rfile.read(4), peer.rfile.read(n)
        return bytes(b ^ mask[i % 4] for i, b in enumerate(data)).decode() if b1 & 15 == 1 else ""
    except (ValueError, OSError, UnicodeDecodeError):
        return None


def broadcast(sender, message):
    with peers_lock:
        others = [p for id, p in peers.items() if id != sender]
    for peer in others:
        try:
            ws_send(peer, message)
        except OSError:
            pass  # it's leaving; its own thread says so


class Handler(http.server.SimpleHTTPRequestHandler):
    def end_headers(self):
        # Make the browser re-check files each load, so edits to viewer.html / rig.mjs show up on refresh.
        self.send_header("Cache-Control", "no-cache")
        super().end_headers()

    def translate_path(self, path):
        # The parent class resolves '..' first, so look at where the path ends up, not at how it starts.
        local = super().translate_path(path)
        return str(ROOT.parent) + local[len(str(ROOT)):] if local.startswith(str(ROOT / "map") + "/") else local

    def reply(self, code, body):
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def relay(self):
        """A WebSocket: whatever one browser sends goes to all the others, stamped with who sent it (so no one can
        speak for someone else). Each is told its id and the host's when it arrives, and everyone is told when one
        leaves, with the host's id (the next oldest, if the host left)."""
        key = self.headers.get("Sec-WebSocket-Key", "") + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
        self.wfile.write(("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                          f"Sec-WebSocket-Accept: {base64.b64encode(hashlib.sha1(key.encode()).digest()).decode()}\r\n\r\n").encode())
        self.send_lock, self.close_connection = threading.Lock(), True
        with peers_lock:
            me = f"p{next(ids)}"
            peers[me] = self
            host = next(iter(peers))
        try:
            ws_send(self, {"type": "welcome", "id": me, "host": host})
            while (text := ws_recv(self)) is not None:
                try:
                    message = json.loads(text)
                except ValueError:
                    continue
                if isinstance(message, dict):
                    broadcast(me, {**message, "from": me})
        except OSError:
            pass
        finally:
            with peers_lock:
                del peers[me]
                host = next(iter(peers), None)
            broadcast(me, {"type": "leave", "from": me, "host": host})

    def do_GET(self):
        if self.path == "/":
            self.path = "/viewer.html"
        if self.path.partition("?")[0] == "/ws" and self.headers.get("Upgrade", "").lower() == "websocket":
            return self.relay()
        # The characters to pick from: every scan in scans/, named after its folder.
        if self.path.partition("?")[0] == "/characters":
            folders = sorted((ROOT / "scans").iterdir(), key=lambda d: d.name.lower())
            return self.reply(200, [{"name": d.name, "obj": objs[0].relative_to(ROOT).as_posix()}
                                    for d in folders if (objs := sorted(d.glob("obj/*.obj")))])
        super().do_GET()

    def do_POST(self):
        path, _, query = self.path.partition("?")
        if path != "/scan":
            return self.reply(404, {"error": "not found"})
        q = urllib.parse.parse_qs(query)
        ext = q.get("ext", [""])[0].lower()
        size = int(self.headers.get("Content-Length") or 0)
        if ext not in VIDEO_EXTS or not 0 < size <= MAX_UPLOAD:
            return self.reply(400, {"error": "send a .mov/.mp4/.m4v under 2 GB"})

        # The folder is the character's name: letters, digits, spaces, _ and - only, so it can't leave scans/.
        name = re.sub(r"[^\w -]", "", q.get("name", [""])[0]).strip()[:40] or uuid.uuid4().hex[:8]
        job = ROOT / "scans" / name
        if job.exists():
            job = job.with_name(f"{name}-{uuid.uuid4().hex[:4]}")
        job.mkdir(parents=True)
        video = job / f"input.{ext}"
        with open(video, "wb") as f:
            left = size
            while left:
                chunk = self.rfile.read(min(left, 1 << 20))
                if not chunk:
                    return self.reply(400, {"error": "upload cut off"})
                f.write(chunk)
                left -= len(chunk)

        print(f"scanning {video} ...", flush=True)
        run = subprocess.run([str(ROOT / "scan"), str(video), str(job)], capture_output=True, text=True)
        objs = sorted((job / "obj").glob("*.obj"))
        if run.returncode or not objs:
            return self.reply(500, {"error": (run.stderr or run.stdout)[-500:] or "no mesh produced"})
        self.reply(200, {"obj": objs[0].relative_to(ROOT).as_posix()})


class Public(Handler):
    """Port 8001, for the public URL: the game (page, code, animations, characters' meshes, maps) and the relay.
    Not scanning (it runs a program on this Mac), and not the recordings people were scanned from."""
    GAME = re.compile(r"/(viewer\.html|menu_bg\.jpg|\w+\.mjs|characters|ws|anims/[\w.-]+\.fbx|scans/[^/]+/obj/[^/]+|map/exports/.+)")

    def do_GET(self):
        if self.path == "/":
            self.path = "/viewer.html"
        if not self.GAME.fullmatch(posixpath.normpath(urllib.parse.unquote(self.path.partition("?")[0]))):
            return self.send_error(404)
        super().do_GET()

    def do_POST(self):
        self.send_error(404)

    do_HEAD = do_POST


if not (ROOT / "scan").exists():
    subprocess.run(["swiftc", "-O", str(ROOT / "scan.swift"), "-o", str(ROOT / "scan")], check=True)
# Both localhost only. Anyone who can reach 8000 can make the Mac run a scan, so only 8001 goes public.
port = int(sys.argv[1]) if len(sys.argv) > 1 else 8000  # another port lets a second copy run beside yours
local = http.server.ThreadingHTTPServer(("127.0.0.1", port), functools.partial(Handler, directory=ROOT))
public = http.server.ThreadingHTTPServer(("127.0.0.1", port + 1), functools.partial(Public, directory=ROOT))
threading.Thread(target=public.serve_forever, daemon=True).start()
print(f"open http://localhost:{port}/viewer.html (friends: tailscale funnel {port + 1})", flush=True)
local.serve_forever()
