"""Tests for sleeper.py. Standard library only: python server/sleep/test_sleeper.py

The gate is driven over real sockets, because it is the part that faces the
internet. The watcher runs against a fake clock.
"""

import asyncio
import json
import os
import socket
import struct
import tempfile
import threading
import time

import sleeper as s

failures = []


def check(label, got, want=True):
    ok = got == want
    print("  %s %s" % ("ok  " if ok else "FAIL", label))
    if not ok:
        failures.append("%s: got %r, want %r" % (label, got, want))


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def use_data_dir(white_list="true"):
    s.DATA = tempfile.mkdtemp()
    s.SLEEP_DIR = os.path.join(s.DATA, ".sleep")
    s.STATE_FILE = os.path.join(s.SLEEP_DIR, "state")
    s.STATUS_FILE = os.path.join(s.SLEEP_DIR, "status.json")
    os.mkdir(s.SLEEP_DIR)
    files = {
        "server.properties": "motd=x\nwhite-list=%s\n" % white_list,
        "whitelist.json": '[{"name": "Alice", "uuid": "1"}]',
        "ops.json": '[{"name": "Olga", "uuid": "2"}]',
    }
    for name, text in files.items():
        s.write_file(os.path.join(s.DATA, name), text)


class RunningGate:
    """The gate on its own thread, as it would run in the container."""

    def __enter__(self):
        s.GAME_PORT, s.RCON_PORT, s.RCON_PASSWORD = free_port(), free_port(), "hunter2"
        self.ready, self.done = threading.Event(), threading.Event()
        threading.Thread(target=self.main, daemon=True).start()
        assert self.ready.wait(5)
        return self

    def main(self):
        async def run():
            gate = s.Gate()
            running = asyncio.ensure_future(gate.run())
            await asyncio.sleep(0.2)
            self.ready.set()
            await running

        asyncio.run(run())
        self.done.set()

    def __exit__(self, *_):
        if not self.done.is_set():
            s.rcon("wake")
            self.done.wait(5)

    def awake(self, within=2.0):
        return self.done.wait(within)


def send(port, data, timeout=3):
    """Everything the gate says back before it hangs up."""
    with socket.create_connection(("127.0.0.1", port), timeout=timeout) as sock:
        sock.sendall(data)
        out = b""
        try:
            while True:
                chunk = sock.recv(4096)
                if not chunk:
                    return out
                out += chunk
        except (socket.timeout, ConnectionResetError):
            return out


def join(name, host="play.example.com\0FML3\0"):
    handshake = (s.varint(s.PROTOCOL) + s.mc_string(host)
                 + struct.pack(">H", 25565) + s.varint(2))
    # 1.20.1 sends a flag and a UUID after the name
    login = s.mc_string(name) + b"\x01" + b"\0" * 16
    reply = send(s.GAME_PORT, s.mc_packet(0, handshake) + s.mc_packet(0, login))
    if not reply:
        return None
    _, body = s.take_varint(reply)
    _, body = s.take_varint(body)
    return json.loads(s.take_string(body)[0])["text"]


def test_joining():
    use_data_dir()
    with RunningGate() as gate:
        check("a stranger is refused", join("Mallory"), s.NOT_WHITELISTED)
        check("a hostile name is refused", join("a\nb"), s.NOT_WHITELISTED)
        check("neither woke it", gate.awake(0.5), False)
        check("a whitelisted player is told to wait", join("aLiCe"), s.WAKING)
        check("and wakes it", gate.awake())
    with RunningGate() as gate:
        join("Olga")
        check("an op wakes it, whitelisted or not", gate.awake())
    s.SESSION_TIMEOUT = 10
    with RunningGate() as gate:
        with socket.create_connection(("127.0.0.1", s.GAME_PORT)):
            time.sleep(0.2)
            join("Alice")
            check("a lingering connection does not delay it", gate.awake())
    use_data_dir(white_list="false")
    with RunningGate() as gate:
        join("Mallory")
        check("anybody wakes it with the whitelist off", gate.awake())


def test_server_list():
    use_data_dir()
    with RunningGate() as gate:
        status = s.server_status()
        check("answers a ping with nothing saved", status["players"]["online"], 0)
        check("says it is asleep", s.ASLEEP_MOTD in json.dumps(status["description"]))
        real = {"version": {"name": "1.20.1", "protocol": 763}, "description": "hi",
                "players": {"max": 8, "online": 3, "sample": [{"name": "Alice"}]},
                "favicon": "data:image/png;base64," + "A" * 30000, "forgeData": {"d": "x"}}
        s.write_file(s.STATUS_FILE, json.dumps(real))
        status = s.server_status()
        check("keeps the icon", status["favicon"], real["favicon"])
        check("keeps Forge's mod list", status["forgeData"], real["forgeData"])
        check("shows nobody on", status["players"], {"max": 8, "online": 0})
        s.write_file(s.STATUS_FILE, "[1, 2")
        check("survives a damaged saved status", s.server_status() is not None)
        check("a ping never wakes it", gate.awake(0.3), False)


def test_rcon():
    use_data_dir()
    with RunningGate() as gate:
        for command in ("list", "whitelist add Bob", "save-off", "stop", "wake up"):
            check("no reply to %r" % command, s.rcon(command), None)
        wake = s.rcon_packet(1, s.RCON_COMMAND, "wake")
        for label, password in (("wrong", "hunter3"), ("empty", ""), ("non-ASCII", "é")):
            reply = send(s.RCON_PORT, s.rcon_packet(1, s.RCON_AUTH, password) + wake)
            check("a %s password is refused" % label, reply,
                  s.rcon_packet(-1, s.RCON_AUTH_REPLY))
        check("skipping the password gets nothing", send(s.RCON_PORT, wake), b"")
        check("still asleep", gate.awake(0.3), False)
        check("wake is answered", s.rcon("wake"), "Waking the server.")
        check("and wakes it", gate.awake())


def test_garbage():
    use_data_dir()
    s.SESSION_TIMEOUT = 1
    with RunningGate() as gate:
        for label, data in {
            "an HTTP request": b"GET / HTTP/1.1\r\n\r\n",
            "a legacy ping": b"\xfe\x01",
            "a huge length": b"\xff\xff\xff\xff\x7f",
            "a lying string length": s.mc_packet(0, s.varint(763) + s.varint(900) + b"x"),
            "invalid UTF-8": s.mc_packet(0, s.varint(763) + b"\x02\xff\xff\0\0\x01"),
            "an unknown intent": s.mc_packet(0, s.varint(763) + b"\x01a\0\0\x09"),
            "zeroes": b"\0" * 2000,
        }.items():
            check(label + " gets nothing", send(s.GAME_PORT, data), b"")
        idle = [socket.create_connection(("127.0.0.1", s.GAME_PORT)) for _ in range(200)]
        time.sleep(1.5)
        check("answers after 200 idle connections time out", s.server_status() is not None)
        for sock in idle:
            sock.close()
        check("none of it woke the server", gate.awake(0.3), False)


class Clock:
    """Replaces time in the watcher. `script(minute)` sets up each poll."""

    def __init__(self, script, minutes=600):
        self.now, self.script, self.end = 0.0, script, minutes * 60

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds
        if self.now > self.end:
            raise StopIteration
        self.script(self.now / 60)


def slept_at(script):
    """The minute the watcher put the server to sleep, or None."""
    use_data_dir()
    world = {"players": 0, "up": True, "pregen": False, "paused": False, "joining": False}
    slept = []
    clock = Clock(lambda minute: script(minute, world))

    def sleep_now():
        slept.append(clock.now / 60)
        raise StopIteration

    saved = {n: getattr(s, n) for n in
             ("time", "server_status", "generating_chunks", "saving_paused",
              "someone_connecting", "put_to_sleep", "become_server_user")}
    s.time = clock
    s.server_status = lambda: (
        {"players": {"online": world["players"], "max": 8}} if world["up"] else None)
    s.generating_chunks = lambda: world["pregen"]
    s.saving_paused = lambda: world["paused"]
    s.someone_connecting = lambda: world["joining"]
    s.put_to_sleep = sleep_now
    s.become_server_user = lambda: None
    try:
        s.watch()
    except StopIteration:
        pass
    finally:
        for name, value in saved.items():
            setattr(s, name, value)
    return slept[0] if slept else None


def during(key, start, end, value=True, otherwise=False):
    def script(minute, world):
        world[key] = value if start <= minute < end else otherwise
    return script


def test_watching():
    check("sleeps after 15 empty minutes", slept_at(lambda m, w: None), 15.5)
    check("never with a player on", slept_at(during("players", 0, 999, 1, 0)), None)
    check("counts from when the last one left",
          slept_at(during("players", 0, 60, 1, 0)), 75.0)
    check("a short visit starts the count again",
          slept_at(during("players", 10, 11, 1, 0)), 26.0)
    check("a slow boot is not idle time", slept_at(during("up", 0, 5, False, True)), 20.0)
    check("waits for a join in progress", slept_at(during("joining", 14, 18)), 18.0)
    check("waits for a backup", slept_at(during("paused", 14, 17)), 17.0)
    late = slept_at(during("paused", 0, 9999))
    check("but not for saving left off by mistake", 70 <= late <= 80)
    late = slept_at(during("pregen", 0, 180))
    check("waits for pre-generation, then counts again", 180 < late <= 196)


def test_gate_failure():
    use_data_dir()
    s.write_file(s.STATE_FILE, s.ASLEEP)
    saved, s.become_server_user = s.become_server_user, lambda: None
    try:
        s.watch()  # returns at once instead of looping
    finally:
        s.become_server_user = saved
    check("a failed gate turns sleeping off", os.path.exists(s.STATE_FILE), False)


def test_saving_paused():
    use_data_dir()
    os.mkdir(s.DATA + "/logs")
    check("no log yet", s.saving_paused(), False)
    off = "[x] [Server thread/INFO] [..]: [Rcon: Automatic saving is now disabled]\n"
    on = off.replace("disabled", "enabled")
    for lines, want in ((off, True), (off + on, False), (off + on + "chat\n" + off, True)):
        s.write_file(s.DATA + "/logs/latest.log", lines)
        check("reads the last answer (%s)" % want, s.saving_paused(), want)


if __name__ == "__main__":
    for test in [v for k, v in sorted(globals().items()) if k.startswith("test_")]:
        print("\n%s:" % test.__name__)
        test()
    print()
    if failures:
        raise SystemExit("\n".join(["%d FAILED" % len(failures)] + failures))
    print("all checks passed")
