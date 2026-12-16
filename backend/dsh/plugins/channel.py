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
                provider.clients[self.peer, name] = self
                target = provider.begin(dict(op="service", peer=self.peer, service=name,
                                             data=rpc["data"]), self)
            target.add_done_callback(lambda future: self.respond(key, future.result()))
        except (KeyError, ValueError, TypeError, HarnessError, queue.Full):
            self.respond(key, {"error": "Plugin endpoint unavailable"})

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
