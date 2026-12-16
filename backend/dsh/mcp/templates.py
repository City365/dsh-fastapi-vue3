"""Keep transport templates in settings and resolved values in memory only."""
import re
from dataclasses import replace

from dsh.contracts import HarnessError

TOKEN = re.compile(r"\$\{credential:([A-Za-z_][A-Za-z0-9_]*)\}")


def expand(cfg, lookup):
    values = {}

    def resolve(match):
        name = match[1]
        if name not in values:
            values[name] = lookup(name)
        return values[name] or ""

    def apply(text):
        if text is None:
            return None
        if not isinstance(text, str) or "$" + "{" in TOKEN.sub("", text):
            raise HarnessError("Invalid MCP credential template", "INVALID_REQUEST")
        return TOKEN.sub(resolve, text)

    runtime = replace(cfg, command=apply(cfg.command), cwd=apply(cfg.cwd), url=apply(cfg.url),
                      args=[apply(s) for s in cfg.args], env={k: apply(v) for k, v in cfg.env.items()},
                      headers={k: apply(v) for k, v in cfg.headers.items()})
    runtime.values = values
    return runtime
