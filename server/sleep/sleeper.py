"""Stop the Minecraft server while nobody is on it, start it when somebody joins.

Java keeps its whole heap for as long as it runs, so an empty server costs as
much RAM as a full one. This gives it back. It runs inside the server's own
container in two halves, both started by entrypoint.sh:

  gate    Runs before the server. If the server was put to sleep it holds the
          game port itself, a few MB of Python instead of ~10 GB of Java, until
          a whitelisted player tries to join. Then it exits and the normal
          startup carries on.
  watch   Runs beside the server. After SLEEP_AFTER_MINUTES with nobody on, it
          records that the server is asleep and asks it to stop.

The container is never stopped. Java exits, `restart: unless-stopped` starts
the container again as it always has, and the gate decides whether that means
"start" or "wait". Two things follow from that:

- Nothing needs /var/run/docker.sock, which is root on the host and does not
  belong behind an internet-facing port.
- Only a stop made by `watch` leads to sleep. /stop, /ia mod restart, a crash
  or an update leave no record, so they still restart the server at once.

A joining client gives up after 30 seconds and this pack takes over a minute to
start, so the join that wakes the server is always turned away with a message
saying to try again.

STATE_FILE is also how the Discord bot, which mounts /data read-only, tells
"asleep" from "broken". Python 3.8 and the standard library only: that is what
the server image has.
"""

import asyncio
import hmac
import json
import os
import re
import signal
import socket
import struct
import sys
import time

DATA = "/data"
SLEEP_DIR = os.path.join(DATA, ".sleep")
STATE_FILE = os.path.join(SLEEP_DIR, "state")
STATUS_FILE = os.path.join(SLEEP_DIR, "status.json")

# "stopping" until the server has finished saving, then "asleep". Anything
# copying the world has to be able to tell those apart.
STOPPING, ASLEEP = "stopping", "asleep"

PROTOCOL = 763  # 1.20.1
POLL_SECONDS = 30
MAX_PACKET = 1024  # a handshake or login is far smaller; nothing here needs more
SESSION_TIMEOUT = 10
MAX_SESSIONS = 64

RCON_AUTH, RCON_COMMAND, RCON_AUTH_REPLY, RCON_REPLY = 3, 2, 2, 0


def log(message):
    print("[sleep] " + message, flush=True)


def env_int(name, default):
    try:
        return int(os.environ.get(name) or default)
    except ValueError:
        log("%s=%r is not a whole number, using %d" % (name, os.environ[name], default))
        return default


SLEEP_AFTER_MINUTES = env_int("SLEEP_AFTER_MINUTES", 15)
GAME_PORT = env_int("SERVER_PORT", 25565)
RCON_PORT = env_int("RCON_PORT", 25575)
RCON_PASSWORD = os.environ.get("RCON_PASSWORD", "")
SERVER_NAME = os.environ.get("MOTD") or "Minecraft server"

WAKING = (
    "%s was asleep, and is starting now.\n\n"
    "Give it about a minute, then join again.\n"
    "It shows as offline in your server list until it is ready." % SERVER_NAME
)
NOT_WHITELISTED = "You are not white-listed on this server!"
ASLEEP_MOTD = "Asleep. Join to wake it up (about a minute)."


# -- State --------------------------------------------------------------------

def read_file(path):
    try:
        with open(path, encoding="utf-8") as fh:
            return fh.read()
    except (OSError, UnicodeDecodeError):
        return ""


def write_file(path, text):
    """Atomic, and world-readable because the bot runs as a different user."""
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(text)
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)


def clear_state():
    try:
        os.unlink(STATE_FILE)
    except FileNotFoundError:
        pass


def become_server_user():
    """Drop root: the gate parses packets from the internet.

    The owner of /data is the user the image runs the server as, so the
    watcher can signal it and the files written here stay readable to it.
    """
    owner = os.stat(DATA)
    os.makedirs(SLEEP_DIR, mode=0o755, exist_ok=True)
    if os.getuid() == 0 and owner.st_uid != 0:
        os.chown(SLEEP_DIR, owner.st_uid, owner.st_gid)
        os.setgroups([])
        os.setgid(owner.st_gid)
        os.setuid(owner.st_uid)


# -- Protocol -----------------------------------------------------------------

def varint(value):
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        out.append(byte | (0x80 if value else 0))
        if not value:
            return bytes(out)


def take_varint(data):
    """(value, rest). Raises ValueError on anything malformed."""
    value = 0
    for i in range(5):
        if i >= len(data):
            raise ValueError("truncated varint")
        value |= (data[i] & 0x7F) << (7 * i)
        if not data[i] & 0x80:
            return value, data[i + 1:]
    raise ValueError("varint too long")


def take_string(data):
    size, data = take_varint(data)
    if size > len(data):
        raise ValueError("truncated string")
    return data[:size].decode("utf-8"), data[size:]


def mc_string(text):
    raw = text.encode("utf-8")
    return varint(len(raw)) + raw


def mc_packet(packet_id, body=b""):
    payload = varint(packet_id) + body
    return varint(len(payload)) + payload


def rcon_packet(request_id, kind, text=""):
    body = struct.pack("<ii", request_id, kind) + text.encode("utf-8") + b"\0\0"
    return struct.pack("<i", len(body)) + body


# -- Gate ---------------------------------------------------------------------

def may_wake(name):
    """Whether a join by `name` should start the server.

    Port 25565 is scanned all day by bots that do attempt logins, so waking for
    anyone would mean hardly ever sleeping. The name has not been checked with
    Mojang at this point. Knowing a player's name is enough to wake the server,
    but not to get onto it: the server itself still authenticates every join.
    """
    if not re.match(r"^[A-Za-z0-9_]{1,16}$", name):
        return False
    if re.search(r"^white-list\s*=\s*false\s*$", read_file(DATA + "/server.properties"), re.M):
        return True
    for path in ("/whitelist.json", "/ops.json"):
        try:
            entries = json.loads(read_file(DATA + path) or "[]")
            if name.lower() in {str(e.get("name", "")).lower() for e in entries}:
                return True
        except (ValueError, AttributeError, TypeError):
            log("could not parse %s" % path)
    return False


def asleep_status():
    """The server's own last answer to a server-list ping, with a new message.

    Reusing it keeps the icon and Forge's mod list, so a sleeping server looks
    the same in the list as a running one apart from the text.
    """
    try:
        status = json.loads(read_file(STATUS_FILE))
        status["players"] = {"max": int(status["players"]["max"]), "online": 0}
    except (ValueError, KeyError, TypeError):
        status = {
            "version": {"name": "1.20.1", "protocol": PROTOCOL},
            "players": {"max": env_int("MAX_PLAYERS", 8), "online": 0},
        }
    status["description"] = {
        "text": SERVER_NAME + "\n",
        "extra": [{"text": ASLEEP_MOTD, "color": "gray"}],
    }
    return json.dumps(status)


class Gate:
    def __init__(self):
        self.woken = asyncio.get_event_loop().create_future()
        self.sessions = 0

    def wake(self, why):
        if not self.woken.done():
            log("waking up: " + why)
            self.woken.set_result(None)

    async def session(self, handler, reader, writer):
        """One connection, bounded in time and number. Bad input just ends it."""
        self.sessions += 1
        try:
            if self.sessions <= MAX_SESSIONS:
                await asyncio.wait_for(handler(reader, writer), SESSION_TIMEOUT)
        except (asyncio.TimeoutError, asyncio.IncompleteReadError, ValueError, OSError):
            pass
        finally:
            self.sessions -= 1
            writer.close()

    @staticmethod
    async def read_packet(reader):
        size = b""
        while not size or size[-1] & 0x80:
            size += await reader.readexactly(1)
            if len(size) > 3:
                raise ValueError("packet too long")
        length, _ = take_varint(size)
        if not 1 <= length <= MAX_PACKET:
            raise ValueError("packet too long")
        return take_varint(await reader.readexactly(length))

    async def game(self, reader, writer):
        packet_id, body = await self.read_packet(reader)
        if packet_id != 0:
            return
        _, body = take_varint(body)  # protocol version
        _, body = take_string(body)  # the address typed, plus Forge's marker
        intent, _ = take_varint(body[2:])  # after the port

        if intent == 1:  # server list
            while True:
                packet_id, body = await self.read_packet(reader)
                if packet_id == 0:
                    writer.write(mc_packet(0, mc_string(asleep_status())))
                    await writer.drain()
                else:  # the latency probe, always last
                    writer.write(mc_packet(1, body[:8]))
                    await writer.drain()
                    return

        if intent == 2:  # joining
            packet_id, body = await self.read_packet(reader)
            if packet_id != 0:
                return
            name, _ = take_string(body)
            allowed = may_wake(name)
            text = WAKING if allowed else NOT_WHITELISTED
            writer.write(mc_packet(0, mc_string(json.dumps({"text": text}))))
            await writer.drain()
            if allowed:
                self.wake("%s tried to join" % name)

    async def rcon(self, reader, writer):
        """`wake` for the bot and for rcon-cli. Port 25575 is never published.

        Every other command is hung up on, never answered. To anything that
        does not know about sleeping, that is a server that is down, which is
        the truth. A polite reply could be taken for success, and `whitelist
        add` would then be reported as done when nothing was added.
        """
        authed = False
        while True:
            (size,) = struct.unpack("<i", await reader.readexactly(4))
            if not 10 <= size <= MAX_PACKET:
                return
            data = await reader.readexactly(size)
            request_id, kind = struct.unpack("<ii", data[:8])
            payload = data[8:].rstrip(b"\0")
            if kind == RCON_AUTH:
                authed = bool(RCON_PASSWORD) and hmac.compare_digest(
                    payload, RCON_PASSWORD.encode("utf-8")
                )
                writer.write(rcon_packet(request_id if authed else -1, RCON_AUTH_REPLY))
                await writer.drain()
            elif authed and kind == RCON_COMMAND and payload.strip() == b"wake":
                writer.write(rcon_packet(request_id, RCON_REPLY, "Waking the server."))
                await writer.drain()
                self.wake("asked to over RCON")
                return
            else:
                return

    async def listen(self, handler, port):
        def connected(reader, writer):
            return self.session(handler, reader, writer)

        try:
            return await asyncio.start_server(connected, None, port, limit=4096)
        except OSError:  # no IPv6 in this container
            return await asyncio.start_server(connected, "0.0.0.0", port, limit=4096)

    async def run(self):
        servers = [
            await self.listen(self.game, GAME_PORT),
            await self.listen(self.rcon, RCON_PORT),
        ]
        log("asleep. Listening on %d for a player to join" % GAME_PORT)
        await self.woken
        for server in servers:
            server.close()
        # Long enough for the goodbye message to leave. Not wait_closed(): from
        # Python 3.12 that also waits for every open connection to end.
        await asyncio.sleep(0.5)


def gate():
    become_server_user()
    state = read_file(STATE_FILE).strip()
    if state in (STOPPING, ASLEEP) and SLEEP_AFTER_MINUTES > 0:
        write_file(STATE_FILE, ASLEEP)

        async def main():
            await Gate().run()

        asyncio.run(main())
    clear_state()


# -- Watch --------------------------------------------------------------------

def recv_exactly(sock, size):
    data = b""
    while len(data) < size:
        chunk = sock.recv(size - len(data))
        if not chunk:
            raise ValueError("connection closed")
        data += chunk
    return data


def server_status():
    """What the server list would show, or None if the server is not answering."""
    try:
        with socket.create_connection(("127.0.0.1", GAME_PORT), timeout=10) as sock:
            sock.sendall(
                mc_packet(0, varint(PROTOCOL) + mc_string("localhost")
                          + struct.pack(">H", GAME_PORT) + varint(1))
                + mc_packet(0)
            )
            size = b""
            while not size or size[-1] & 0x80:
                size += recv_exactly(sock, 1)
            _, body = take_varint(recv_exactly(sock, take_varint(size)[0]))
            status = json.loads(take_string(body)[0])
            int(status["players"]["online"])
            return status
    except (OSError, ValueError, KeyError, TypeError):
        return None


def rcon(command):
    """The server's reply, or None."""
    try:
        with socket.create_connection(("127.0.0.1", RCON_PORT), timeout=10) as sock:
            reply = b""
            for kind, text in ((RCON_AUTH, RCON_PASSWORD), (RCON_COMMAND, command)):
                sock.sendall(rcon_packet(1, kind, text))
                (size,) = struct.unpack("<i", recv_exactly(sock, 4))
                reply = recv_exactly(sock, size)
                if struct.unpack("<i", reply[:4])[0] == -1:
                    return None
            return reply[8:].rstrip(b"\0").decode("utf-8", "replace")
    except (OSError, ValueError, struct.error):
        return None


def generating_chunks():
    """Is Chunky pre-generating? That runs precisely when nobody is on."""
    reply = rcon("chunky progress")
    return reply is not None and "task running" in reply.lower()


def saving_paused():
    """Is a backup copying the world? The bot brackets one with save-off/save-on.

    There is no command that asks, so this reads the last answer in the log.
    """
    last = ""
    try:
        with open(DATA + "/logs/latest.log", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if "Automatic saving is now " in line:
                    last = line
    except OSError:
        pass
    return "is now disabled" in last


def someone_connecting():
    """An open connection from outside: most likely a join still in progress.

    A modded client is not counted as a player until its long handshake is
    done, so a stop decided on the player count alone could cut one off.
    """
    port = "%04X" % GAME_PORT
    for path in ("/proc/net/tcp", "/proc/net/tcp6"):
        for line in read_file(path).splitlines()[1:]:
            _, local, remote, state = line.split()[:4]
            address = remote.split(":")[0]
            loopback = address.endswith("0100007F") or address == "0" * 24 + "01000000"
            if local.endswith(":" + port) and state == "01" and not loopback:
                return True
    return False


def put_to_sleep():
    """Ask the image's wrapper to stop the server, as `docker stop` would.

    It is PID 1. It sends `stop` to the console and waits for the save, and
    when it exits it takes this process with it.
    """
    if "mc-server-runner" not in read_file("/proc/1/cmdline"):
        log("PID 1 is not mc-server-runner, so it is not safe to stop the server")
        return
    write_file(STATE_FILE, STOPPING)
    os.kill(1, signal.SIGTERM)
    time.sleep(300)
    log("the server did not stop when asked. Leaving it running")
    clear_state()


def watch():
    become_server_user()
    if SLEEP_AFTER_MINUTES <= 0:
        return
    if os.path.exists(STATE_FILE):
        # The gate always clears this on its way out, so it crashed. Sleeping
        # again would stop the server only for it to start straight back up,
        # every few minutes, for ever.
        log("the gate failed, so the server will not sleep until the next restart")
        clear_state()
        return
    log("will sleep after %d minutes with nobody on" % SLEEP_AFTER_MINUTES)
    limit = SLEEP_AFTER_MINUTES * 60
    empty_since = None
    saved_status = False
    held_since = None

    while True:
        time.sleep(POLL_SECONDS)
        status = server_status()
        if status is None or int(status["players"]["online"]) > 0:
            empty_since = held_since = None  # starting, not answering, or in use
            continue
        if not saved_status:
            write_file(STATUS_FILE, json.dumps(status))
            saved_status = True

        now = time.monotonic()
        if empty_since is None:
            empty_since = now
        if now - empty_since < limit or someone_connecting():
            continue
        if generating_chunks():
            empty_since = now  # count again from when it finishes
            continue
        # A backup takes a minute or two. If saving is still off after an hour
        # it was left off by mistake, and stopping is what gets the world saved.
        held_since = held_since or now
        if saving_paused() and now - held_since < 3600:
            continue

        log("nobody on for %d minutes. Going to sleep" % SLEEP_AFTER_MINUTES)
        put_to_sleep()
        empty_since = held_since = None


if __name__ == "__main__":
    {"gate": gate, "watch": watch}[sys.argv[1]]()
