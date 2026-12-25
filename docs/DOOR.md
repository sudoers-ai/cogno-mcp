# The door — an outside agent, let in by a person

`MCPDispatcher` looks outwards: a server's tools, used by **your** agent. The door is the other
direction: a person of a company gives **their own** agent (any MCP client) a link, and that agent
uses tools **your host** offers. `cogno_mcp.door` owns the engineering that side needs, and none of
its wiring.

| the library owns | the host owns |
| --- | --- |
| the seam by which a set of tools enters the door (`cogno_mcp.door.packages`) | the endpoint, the link and its secret, who may hold one, the trail |

## Packages — how a set of tools enters

A door takes a list of packages. Each is asked, on **every** message, what this link may use now:

```python
from cogno_mcp.door import DoorCall, PackageAnswer, open_packages

class Stock:
    name = "stock"                                   # for the log

    async def open(self, call: DoorCall):            # None → closed for this link, this message
        return OpenStock(call) if call.role == "MANAGER" else None

class OpenStock:
    instructions = ""                                # a sentence for `initialize`, or ""
    specs = [{"name": "count_stock", "description": "...", "inputSchema": {"type": "object"}}]

    def __init__(self, call): self._call = call

    async def call(self, tool, args):
        status, text = await self._call.request("GET", "/tenant/{tenant_id}/stock", {})
        return PackageAnswer(text=text, is_error=status >= 400, status=status)

opened = await open_packages([Stock()], call)        # in the order wired
```

- **Asked every time.** A role, a plan or a switch that changed counts at once, with nothing to
  invalidate.
- **One that fails is closed for this message**, and the rest of the door is served. The failure is
  the library's one log event (`LOGGING.md`): the package's name and the exception's type, never its
  message.
- **`DoorCall.request` is the only way into the host** a package is given. The host fills the company
  in from the link and never takes it from `params`; that is the host's to enforce, because the
  callable is the host's.
- **`PackageAnswer`** separates what the agent reads (`text`) from what the trail keeps (`status`,
  `action`, `detail`: names, ids and numbers). Its `repr` holds `text`: log the fields, not the object.
