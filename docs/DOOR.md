# The door — an outside agent, let in by a person

`MCPDispatcher` looks outwards: a server's tools, used by **your** agent. The door is the other
direction: a person of a company gives **their own** agent (any MCP client) a link, and that agent
uses tools **your host** offers. `cogno_mcp.door` owns the engineering that side needs, and none of
its wiring.

| the library owns | the host owns |
| --- | --- |
| the seam by which a set of tools enters the door (`cogno_mcp.door.packages`) | the endpoint, the link and its secret, who may hold one, the trail |
| the life of what the agent asked to do: the rules, the store's contract, a store in memory (`cogno_mcp.door.requests`) | the database store, the words that approve, every sentence a person reads, running what was approved |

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
  `action`, `detail`: names, ids and numbers). `text` is out of its `repr`.

## Requests — what the agent asked to do waits for the person

An outside agent never acts. It **proposes**: the door files a request — one action, or a plan of
several — and the person who generated the link reads it and approves or refuses it **by its number**.
The queue files, decides and closes; it offers no tool, reads no phrase, sends nothing and logs
nothing.

```python
from cogno_mcp.door import (AgentRequestItem, AgentRequestLimits, AgentRequestRules,
                            InMemoryAgentRequestStore)

store = InMemoryAgentRequestStore(AgentRequestRules(
    validity_hours=..., max_items=..., max_people=...,
    limits=AgentRequestLimits(requests_per_hour=..., sends_per_hour=...),
    stalled_minutes=..., visible=my_visible_text))

asked = await store.propose(tenant_id="acme", identity_id="u-1", link_id="link-7", persona_id="P",
                            role="MANAGER", reason="...", now=now, items=[AgentRequestItem(
                                tool="send_note", args={"to": "u-2", "text": "..."},
                                summary="...", person_id="u-2")])
asked.request.number                                     # what the person will answer with

took = await store.approve("acme", "u-1", 12, now=now)   # took.refusal: a closed code, or ""
if await store.begin("acme", 12, now=now) is not None:   # None → somebody else runs it: run NOTHING
    ...                                                  # each of took.request.approved_items
    await store.finish("acme", 12, ["done"], now=now)
```

| step | who calls it | from → to |
| --- | --- | --- |
| `propose` | the door | → `pending`, with the company's next `number` |
| `approve` / `refuse` | the host's chat, for the link's own person | `pending` → `approved` / `refused` |
| `begin` | whoever executes, right before the first action | `approved` → `executing` |
| `finish` | the same, with one closed code per approved item | `executing` → `done` / `failed` |
| `cancel_open` | the host, when the person cancels the link | `pending` → `cancelled` |
| `expire_due` | the host's periodic sweep; each request is returned once | `pending` → `expired` |
| `record_done` | a host that lets a change be written as it is asked for | → `done`, from birth |

### The limits, and who decides each

A number that is a decision of the product has **no default**: leaving it out is a `TypeError` when the
queue is built, never a queue without that limit.

| limit | parameter | default | when it is passed |
| --- | --- | --- | --- |
| how long a request waits | `validity_hours` | none | `expired`; it is never approved nor begun |
| actions in one plan | `max_items` | none | `too_many_items`, nothing is filed |
| messages to people in one plan | `max_people` | none | `too_many_people`, nothing is filed |
| requests one **company** files in an hour | `limits.requests_per_hour` | none | `hourly_limit`, nothing is filed |
| messages to people one **company** releases in an hour | `limits.sends_per_hour` | none | `hourly_limit`; the request stays `pending` |
| a process that died | `stalled_minutes` | none | reads `not_executed` or `unknown`; it is never begun again |
| the agent's own sentence | `max_reason_chars` | 200 | cut there |
| age of a row | `prune_older_than(days)` | none | deleted; dry unless `dry_run=False` |

The hourly two are counted over the company's rows and not the link's, so a new link does not start the
hour again. Both may be overridden per call (`limits=`), and `AgentRequestLimits.from_mapping` reads
them from a stored configuration: a value nobody can read is the `default` you give.

### What a host has to know

- **One winner per step.** `approve` and `begin` each succeed once, whatever arrives together. They are
  two steps because they answer two questions after a crash: an approval nobody began is
  `not_executed` (nothing went out); an execution nobody finished is `unknown` (something may have), so
  it is never run again. A reader asks `request_state(request, now, stalled_minutes=…)` with the number
  the queue was built with: what a person is told and what `begin` does are then the same rule.
- **Whose.** Only the identity that generated the link reads or decides a request. To anybody else the
  number is `unknown`, the answer a number that does not exist gets. `role` is what it was when the agent
  asked: read the live role, and everything else that may have changed, before acting.
- **Check the tool's name before filing.** The queue does not: it stores the name you give, and a tool's
  name is the one part of an item that is in its `repr`.
- **`person_id` is what counts.** The ceilings on messages count by it and forgetting a person finds the
  row by it, so an item that writes to somebody without it is neither counted nor found. Whoever an
  action is only ABOUT goes in `people`.
- **The words are yours.** The queue holds no sentence. It takes a number and answers one of
  `PROPOSE_REFUSALS`, `DECISION_REFUSALS` or an item code; your own reasons go in `extra_codes`, and
  whatever is not a known code is kept as `error`, so a sentence never enters by that door.
- **What the person sees is what runs.** `visible` is your function that drops the characters no screen
  shows. The queue applies it to the agent's sentence; clean the arguments with the same function before
  you show and file them.
- **The text stays in the row.** What the agent wrote is third-party text: it is out of the records'
  `repr`, and the module holds no logger. Log the number, the `link_id` and the codes.

### A store over a database

Implement `AgentRequestStore` with the pure functions the in-memory store uses (`check_plan`,
`check_done`, `clean_reason`, `decision_refusal`, `pick_items`, `over_send_ceiling`, `settle`,
`request_state`), so the two cannot differ on a rule. Each move is one conditional `UPDATE … WHERE
status = …`, whose row lock picks the winner; `propose` and `approve` also **count** the company's rows
before writing, so they need a lock per company. `tests/unit/door_requests_contract_test.py` is the
contract, written to run over any store: subclass it, supply a `store` built with its `RULES`.
