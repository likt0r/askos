"""Stand-in for journald's socket in tests: a datagram socket where agentbox and the
Control Room send their journal entries, decoded from the native journal protocol.

    journald = Journald(path)      # bind before the program runs
    journald.entries()             # [{"MESSAGE": ..., "AGENTBOX_KIND": ...}, ...]
    journald.raw()                 # every datagram as received, for "never contains" checks

With AGENTBOX_TEST_HARVEST naming a file, every entry received is also appended to it as one
JSON line, {"test": AGENTBOX_TEST_HARVEST_ID, "entry": {...}}, also those a test clears or never
reads: test_activity_contract.py collects the entries other tests make the real CLI record.
"""
import json
import os
import socket
import struct


def decode(data):
    """One datagram of the native journal protocol as {field: value}."""
    fields, i = {}, 0
    while i < len(data):
        nl = data.index(b"\n", i)
        line = data[i:nl]
        if b"=" in line:
            key, value = line.split(b"=", 1)
            i = nl + 1
        else:
            key = line
            size = struct.unpack("<Q", data[nl + 1:nl + 9])[0]
            value = data[nl + 9:nl + 9 + size]
            assert data[nl + 9 + size:nl + 10 + size] == b"\n", "length-prefixed field without newline"
            i = nl + 10 + size
        fields[key.decode()] = value.decode()
    return fields


class Journald:
    def __init__(self, path):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        self.path = path
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        self.sock.bind(path)
        self.sock.setblocking(False)
        self.datagrams = []

    def close(self):
        self.raw()          # harvested too
        self.sock.close()

    def raw(self):
        while True:
            try:
                data = self.sock.recv(1 << 20)
            except (BlockingIOError, OSError):
                return list(self.datagrams)
            self.datagrams.append(data)
            harvest = os.environ.get("AGENTBOX_TEST_HARVEST")
            if harvest:
                with open(harvest, "a") as f:
                    f.write(json.dumps({"test": os.environ.get("AGENTBOX_TEST_HARVEST_ID"),
                                        "entry": decode(data)}) + "\n")

    def entries(self):
        return [decode(d) for d in self.raw()]
