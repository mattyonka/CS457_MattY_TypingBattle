#!/usr/bin/env python3
"""Typing Battle client.

Usage:
    python3 client.py -h
    python3 client.py -i example.server.com -p 8080

Uses selectors to watch the server socket, while a small background thread
reads the keyboard. (Windows cannot select() on stdin, so a thread keeps the
client working on Windows, Linux and macOS alike.)
"""
import argparse
import json
import selectors
import socket
import sys
import threading
import time

RECONNECT_WINDOW = 60.0   # keep trying to rejoin for this many seconds
RECONNECT_INTERVAL = 2.0  # seconds between attempts

HELP_EPILOG = """\
how to play:
  Each round the server sends a phrase. Type it exactly and press Enter.
  The faster correct typist wins the round and damages the other player
  based on how much slower they were (1-50 damage). Ties do no damage.
  Both players start with 100 health; reach 0 and you lose.
  Type /quit at any time to leave the game (this is the ONLY thing that
  forfeits; Ctrl-C, closing the window or losing the network do not).
  If your connection drops, the client retries for 60 seconds and the game
  waits for you. If you close the client, start it again with the same
  -i/-p within 60 seconds to rejoin your game.

examples:
  python3 client.py -h
  python3 client.py -i example.server.com -p 8080
"""


def parse_args():
    parser = argparse.ArgumentParser(
        prog="client.py", add_help=False,
        description="Typing Battle client - a 2 player console typing duel.",
        epilog=HELP_EPILOG, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("-h", "--help", action="help",
                        help="display this help message and exit")
    parser.add_argument("-i", "--host", default="localhost", metavar="HOSTNAME",
                        help="DNS hostname (or IP) of the server (default: localhost)")
    parser.add_argument("-p", "--port", type=int, default=5000, metavar="PORT",
                        help="server port (default: 5000)")
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("port must be between 1 and 65535")
    return args


def text_of(payload):
    """Payloads are either a plain string or {"message": ...}."""
    if isinstance(payload, dict):
        return str(payload.get("message", ""))
    return "" if payload is None else str(payload)


class Client:
    def __init__(self, sock):
        self.sock = sock
        self.inbuf = b""
        self.player_id = "Unassigned"
        self.awaiting_input = False
        self.done = False   # game finished or user quit: stop everything
        self.lost = False   # connection dropped: try to reconnect
        self.send_lock = threading.Lock()

    def attach(self, sock):
        """Swap in a freshly reconnected socket and re-register with the server."""
        try:
            self.sock.close()
        except OSError:
            pass
        self.sock = sock
        self.inbuf = b""
        self.awaiting_input = False
        self.lost = False
        try:
            self.send("CONNECT")
        except OSError:
            self.lost = True

    def send(self, msg_type, payload=None):
        msg = {"msg_type": msg_type, "player_id": self.player_id}
        if payload is not None:
            msg["payload"] = payload
        msg["timestamp"] = int(time.time())
        with self.send_lock:
            self.sock.sendall((json.dumps(msg) + "\n").encode("utf-8"))

    def quit(self):
        """Deliberate forfeit (/quit only): tell the server, which ends the game."""
        try:
            self.send("QUIT", {"message": "QUIT"})
        except OSError:
            pass
        self.done = True

    def disconnect(self):
        """Leave WITHOUT sending QUIT (Ctrl-C, Ctrl-D/Z, ...). The server sees a
        dropped connection and holds the game for the 60 second grace period;
        run the client again to rejoin. The socket is closed on the way out."""
        self.done = True

    def keyboard_loop(self):
        """Runs in a background thread: read lines from the keyboard."""
        while not self.done:
            line = sys.stdin.readline()
            if self.done:
                break
            if line == "":  # EOF (Ctrl-D / Ctrl-Z): a disconnect, not a forfeit
                print("\nInput closed - disconnecting. Rejoin within 60 seconds to keep your game.")
                self.disconnect()
                break
            text = line.rstrip("\r\n")
            if text.strip().lower() == "/quit":
                print("You left the game.")
                self.quit()
            elif self.awaiting_input:
                self.awaiting_input = False
                try:
                    self.send("PLAYER_INPUT", {"message": text})
                    print("Submitted! Waiting for the result...")
                except OSError:
                    self.lost = True
            # otherwise there is no active prompt: ignore stray typing

    def on_socket(self):
        try:
            data = self.sock.recv(4096)
        except OSError:
            data = b""
        if not data:
            if not self.done:
                print("\nLost connection to the server.")
                self.awaiting_input = False
                self.lost = True
            return
        self.inbuf += data
        while b"\n" in self.inbuf and not self.done:
            line, _, self.inbuf = self.inbuf.partition(b"\n")
            if not line.strip():
                continue
            try:
                self.handle(json.loads(line.decode("utf-8")))
            except ValueError:
                continue

    def handle(self, msg):
        kind = msg.get("msg_type")
        body = text_of(msg.get("payload"))
        if msg.get("player_id"):
            self.player_id = msg["player_id"]
        if kind == "LOBBY_WAIT":
            print(f"You are {self.player_id.replace('_', ' ')}. {body}")
        elif kind == "GAME_START":
            print(f"\n=== TYPING BATTLE: you are {self.player_id.replace('_', ' ')} ===\n{body}")
        elif kind in ("GAME_RESUME", "PLAYER_DISCONNECTED", "PLAYER_RECONNECTED"):
            print(f"\n*** {body} ***")
        elif kind == "SEND_PROMPT":
            print(f"\n--- Round {msg.get('round', '?')} --- type this exactly, then press Enter:\n\n    {body}\n")
            self.awaiting_input = True
        elif kind == "RESEND_PROMPT":
            print(f"\n{body}\n")
            self.awaiting_input = True
        elif kind == "STATE_UPDATE":
            self.awaiting_input = False
            print(f"\n{body}")
        elif kind == "GAME_OVER":
            self.awaiting_input = False
            print(f"\n=== GAME OVER ===\n{body}")
            self.done = True
        elif kind == "ERROR":
            print(f"\n[server error] {body}")


def reconnect(args, client):
    """Keep trying to reach the server for RECONNECT_WINDOW seconds."""
    deadline = time.monotonic() + RECONNECT_WINDOW
    print(f"Trying to reconnect for up to {RECONNECT_WINDOW:.0f} seconds (Ctrl-C to give up)...")
    while time.monotonic() < deadline and not client.done:
        try:
            sock = socket.create_connection((args.host, args.port), timeout=5)
            sock.settimeout(None)
            print("Reconnected to the server.")
            return sock
        except OSError:
            time.sleep(RECONNECT_INTERVAL)
    return None


def main():
    args = parse_args()
    try:
        sock = socket.create_connection((args.host, args.port), timeout=10)
    except OSError as e:
        print(f"Could not connect to {args.host}:{args.port} - {e}", file=sys.stderr)
        sys.exit(1)
    sock.settimeout(None)  # blocking socket is fine: we only recv when select says readable
    print(f"Connected to {args.host}:{args.port}.")

    client = Client(sock)
    try:
        client.send("CONNECT")
        threading.Thread(target=client.keyboard_loop, daemon=True).start()
        while not client.done:
            sel = selectors.DefaultSelector()
            sel.register(client.sock, selectors.EVENT_READ)
            try:
                while not client.done and not client.lost:
                    if sel.select(timeout=0.2):  # timeout lets us notice /quit promptly
                        client.on_socket()
            except OSError:
                client.lost = not client.done
            finally:
                sel.close()
            if client.done:
                break
            new_sock = reconnect(args, client)
            if new_sock is None:
                print("Could not reconnect. Giving up.")
                break
            client.attach(new_sock)
    except KeyboardInterrupt:
        # Ctrl-C is a disconnect, not a forfeit: no QUIT is sent, so the server
        # keeps the game for the grace period and waits for us to come back.
        print("\nDisconnected. Run the client again within 60 seconds to rejoin your game.")
        client.disconnect()
    finally:
        try:
            client.sock.close()
        except OSError:
            pass


if __name__ == "__main__":
    main()
