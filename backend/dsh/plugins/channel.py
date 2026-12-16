"""Multiplex worker traffic. Peer identity and routing belong to the host."""
import json
import queue
import threading
import uuid
from concurrent.futures import Future

from dsh.contracts import HarnessError


class Channel:
    def __init__(self, worker):
        self.worker = worker
        self.peer = uuid.uuid4().hex
        self.pending = {}
        self.clients = {}
        self.transfers = {}
        self.transfer_lock = threading.Lock()
        self.lock = threading.Lock()
        self.outbox = queue.Queue(64)
        self.ended = False
        self.bindings = None
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.writer = threading.Thread(target=self._write, daemon=True)
        self.reader.start()
        self.writer.start()

    def send(self, msg):
        payload = json.dumps(msg, ensure_ascii=False, allow_nan=False).encode() + bytes([10])
        if len(payload) > 2 ** 21:
            raise ValueError("插件消息超过上限")
        self.outbox.put_nowait(payload)

    def begin(self, msg, source=None):
        response = Future()
        key = uuid.uuid4().hex
        with self.lock:
            if self.ended or self.worker.closed or len(self.pending) >= 128:
                raise HarnessError("插件已停止或繁忙。", "PLUGIN_CLOSED")
            self.pending[key] = (response, source)
            try:
                self.send(dict(msg, request=key))
            except Exception:
                self.pending.pop(key)
                raise
        return response

    def _write(self):
        try:
            while (payload := self.outbox.get()) is not None:
                self.worker.proc.stdin.write(payload)
                self.worker.proc.stdin.flush()
        except (OSError, ValueError):
            self.finish()

    def _read(self):
        try:
            while True:
                line = self.worker.proc.stdout.readline((1 << 20) + 2)
                if not line.endswith(bytes([10])):
                    return
                msg = json.loads(line)
                if "rpc" in msg:
                    self.route(msg["rpc"])
                else:
                    with self.lock:
                        item = self.pending.pop(msg["request"], None)
                    if item:
                        item[0].set_result(msg)
        except (OSError, ValueError, KeyError, TypeError, RecursionError):
            pass
        finally:
            self.finish()

    def respond(self, key, result):
        if self.ended or self.worker.closed:
            return
        try:
            self.send(dict(op="response", id=key, value=result.get("result"), error=result.get("error")))
        except (queue.Full, ValueError):
            self.finish()

    def route(self, rpc):
        key = rpc["id"]
        try:
            if "bind" in rpc:
                names = frozenset(rpc["bind"])
                if self.bindings is not None or not names.issubset(self.worker.dependencies):
                    raise ValueError("Invalid service bindings")
                self.bindings = names
                self.respond(key, {})
                return
            name = rpc["service"]
            if "callback" in rpc:
                client = self.clients[(rpc["peer"], name)]
                target = client.begin(dict(op="callback", service=name, callback=rpc["callback"],
                                           args=rpc["args"], snapshot=rpc.get("snapshot")), self)
            else:
                if name not in (self.bindings or ()):
                    raise ValueError("Undeclared service")
                provider = self.worker.dependencies[name].channel
                self.forward(key, name, provider, rpc["data"])
                return
            target.add_done_callback(lambda future: self.respond(key, future.result()))
        except (KeyError, ValueError, TypeError, HarnessError, queue.Full):
            self.respond(key, {"error": "Plugin endpoint unavailable"})

    def forward(self, key, name, provider, data):
        # Never trust client-supplied snapshots or recipient identities.
        if not isinstance(data, dict):
            raise ValueError("Invalid service request")
        grants = []
        refs = data.get("references", [])
        if not isinstance(refs, list) or len(refs) > 64:
            raise ValueError("Invalid references")
        for pos, (index, token, origin) in enumerate(refs):
            if origin not in self.bindings:
                raise ValueError("Undeclared reference")
            source = self.worker.dependencies[origin].channel
            if source is provider:
                continue
            if (origin not in (provider.bindings or ()) or
                    provider.worker.dependencies[origin].channel is not source):
                raise ValueError("Recipient lacks source binding")
            grants.append((pos, index, token, origin, source))

        # A close can overtake a call while its grants are being minted.
        # Serialize the final enqueue with close so a cancelled call cannot start late.
        slot = (name, data["id"])
        if data["op"] == "close":
            with self.transfer_lock:
                cancelled = self.transfers.pop(slot, None)
            if cancelled is not None:
                self.respond(cancelled, {"error": "Call cancelled"})
                self.respond(key, {"result": {}})
                return
        transferring = bool(grants)
        if transferring:
            with self.transfer_lock:
                if slot in self.transfers:
                    raise ValueError("Duplicate transfer")
                self.transfers[slot] = key

        def advance(previous=None):
            try:
                if self.ended or provider.ended:
                    raise ValueError("Disconnected")
                if previous:
                    pos, index, origin, future = previous
                    result = future.result()["result"]
                    refs[pos] = [index, result["ref"], origin, result["snapshot"]]
                if grants:
                    pos, index, token, origin, source = grants.pop()
                    source.clients[provider.peer, origin] = provider
                    grant = source.begin(dict(op="grant", peer=self.peer, recipient=provider.peer,
                                              service=origin, ref=token), self)
                    grant.add_done_callback(lambda f: advance((pos, index, origin, f)))
                    return
                with self.transfer_lock:
                    if transferring:
                        if self.transfers.get(slot) != key:
                            return
                        del self.transfers[slot]
                    provider.clients[self.peer, name] = self
                    target = provider.begin(dict(op="service", peer=self.peer, service=name, data=data), self)
                target.add_done_callback(lambda future: self.respond(key, future.result()))
            except (KeyError, TypeError, ValueError, HarnessError, queue.Full):
                if transferring:
                    with self.transfer_lock:
                        if self.transfers.get(slot) == key:
                            del self.transfers[slot]
                self.respond(key, {"error": "Plugin endpoint unavailable"})

        advance()

    def detach(self, client):
        for name in client.bindings or ():
            self.clients.pop((client.peer, name), None)
        with self.lock:
            orphaned = [self.pending.pop(k)[0] for k, (_, source) in list(self.pending.items()) if source is client]
        for future in orphaned:
            future.set_result({"error": "Peer disconnected"})
        if not self.ended:
            try:
                self.send(dict(op="disconnect", peer=client.peer))
            except queue.Full:
                self.finish()

    def finish(self):
        with self.lock:
            if self.ended:
                return
            self.ended = True
            pending, self.pending = self.pending, {}
        for future, _ in pending.values():
            future.set_result({"error": "插件进程已退出。", "crash": True})
        if not self.worker.closed and self.worker.proc.poll() is None:
            self.worker.proc.kill()
        for provider in set(self.worker.dependencies.values()):
            provider.channel.detach(self)
        for client in set(self.clients.values()):
            if not client.ended:
                client.detach(self)
        self.clients.clear()
        try:
            self.outbox.put_nowait(None)
        except queue.Full:
            pass
