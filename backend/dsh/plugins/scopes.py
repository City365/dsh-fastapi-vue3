"""Live preset overlays. Never publish a preset contribution in the host registry."""
from dsh.tools.registry import ToolRegistry


class PresetTools(ToolRegistry):
    def __init__(self, base):
        super().__init__()
        self.base = base

    def resolve(self, name):
        return self.base.resolve(name) or super().resolve(name)

    def list(self):
        return self.base.list() + [t for t in super().list() if not self.base.resolve(t.name)]


class Plane:
    def __init__(self, state, preset):
        self.state = state
        self.preset = preset
        base = state.windows_standard_tools if preset == "standard" else None
        if preset and not any(p.id == preset and p.builtin for p in state.presets.list()):
            self.registry = ToolRegistry()
        else:
            self.registry = PresetTools(base or state.registry) if preset else state.registry
        self.services = {}
        self.skills = {}

    def accepts(self, session):
        if session is None or self.state._is_employee_directory(session):
            return False
        selected = self.state._session_preset(session)
        return not self.preset or (selected is not None and selected.id == self.preset)

    def check(self, worker, previous):
        for table, items in ((self.services, worker.services), (self.skills, worker.skills)):
            for name in items:
                if name in table and table[name] is not previous:
                    raise ValueError("插件服务或技能名冲突：" + name)
        if previous:
            pending = list(worker.dependencies.values())
            visited = set()
            while pending:
                provider = pending.pop()
                if provider is previous:
                    raise ValueError("服务存在循环依赖。")
                if provider not in visited:
                    visited.add(provider)
                    pending.extend(provider.dependencies.values())
        for name, provider in worker.dependencies.items():
            if self.services.get(name) is not provider or provider.closed or provider is previous:
                raise ValueError("服务已失效或存在循环依赖：" + name)

    def publish(self, worker):
        for table, items in ((self.services, worker.services), (self.skills, worker.skills)):
            for name in items:
                table[name] = worker
                worker.disposers.append(lambda t=table, n=name: t.pop(n, None))
        for provider in set(worker.dependencies.values()):
            provider.dependents.add(worker)
            worker.disposers.append(lambda p=provider: p.dependents.discard(worker))
