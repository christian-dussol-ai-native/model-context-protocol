# mcp-opencost-finops

A governed [Model Context Protocol](https://modelcontextprotocol.io) server that
exposes Kubernetes cost data (from [OpenCost](https://opencost.io)) to an AI
agent, under **least privilege, audit, and a budget guard** that live in the
infrastructure, not in a prompt.

It is a small, runnable, teaching artifact. It runs fully offline in synthetic
mode (no cluster), and against real OpenCost when you have one.

> Companion carousel (what MCP is, visually):
> [`carousel/aaif-project-focus-mcp.pdf`](carousel/aaif-project-focus-mcp.pdf).

---

## Boundaries belong in the infrastructure

Connecting an agent to sensitive data (cloud spend, in this case) is easy. The
interesting part is not the connection; it is the **boundary**. Who may the agent
ask? What may it do? How many times? And where is the proof of what happened?

The thesis this repo argues, in code you can run:

> **Security and cost boundaries belong in auditable infrastructure, not in a
> prompt you hope holds.**

So this is not "an MCP server that reads costs." It is an MCP server that shows
how you *govern* an agent's access to sensitive data: read-only by construction,
every call audited, and a budget guard whose one honest limitation points
exactly at where the server stops and the platform begins.

### Architecture principles

1. **MCP is only the protocol boundary.**
2. **Business logic lives outside the protocol.**
3. **Governance is explicit.**
4. **The same service can later be reused by an agent or another execution
   harness without modification.**

---

## Architecture at a glance

```mermaid
flowchart TD
    host["MCP host / agent<br/>(any MCP client)"]

    subgraph server_layer["server.py: MCP façade (only layer importing fastmcp)"]
        tools["3 read-only tools<br/>list_namespaces<br/>get_cost<br/>get_cluster_cost"]
        governed["_governed()<br/>budget → policy →<br/>execute → audit"]
    end

    subgraph gov["Governance (protocol-agnostic)"]
        policy["policy.py<br/>DomainPolicy<br/>BudgetGuard"]
        audit["audit.py<br/>JSON-lines trail"]
    end

    service["cost_service.py<br/>CostService<br/>(stateless)"]
    ds["datasource.py<br/>synthetic | opencost"]

    subgraph k8s["Kubernetes cluster (kind / minikube)"]
        oc[("OpenCost<br/>/allocation API")]
    end

    host -->|"MCP / JSON-RPC"| tools
    tools --> governed
    governed -->|"authorize"| policy
    governed -->|"record"| audit
    governed -->|"delegate"| service
    service --> ds
    ds -->|synthetic| json[("synthetic_data.json")]
    ds -->|"opencost (HTTP)"| oc
```

Detailed diagrams (the governed-request **sequence** and the **dependency**
diagram that materializes the one-way import rule) are in
[`ARCHITECTURE.md`](ARCHITECTURE.md).

---

## Project layout

```
src/
  server.py          MCP façade: 3 thin tools + the _governed() flow (only fastmcp importer)
  cost_service.py    CostService: business logic, knows nothing about MCP
  datasource.py      DataSource abstraction: synthetic | opencost
  policy.py          Policy interface + DomainPolicy (least privilege) + BudgetGuard
  audit.py           JSON-lines audit logger (to a file, never stdout)
  synthetic_data.json  static, deterministic, fictional per-namespace costs
examples/demo_client.py   headless client: calls the tools, prints the audit trail
tests/                    pytest: tools, policy, audit, datasource, dependency rule
deploy/opencost-setup.md  kind/minikube + Helm OpenCost install
.env.example              DATA_SOURCE · OPENCOST_URL · BUDGET_LIMIT · ALLOWED_NAMESPACES · AUDIT_LOG_PATH
```

---

## How the façade works

The diagram above shows four layers. This section walks the one seam that makes
the whole design reusable: how `server.py` exposes cost data over MCP without
ever putting business logic into the protocol.

### Three lines turn a function into an MCP tool

`server.py` is the only file that knows FastMCP exists. It does three things:

```python
from fastmcp import FastMCP

mcp = FastMCP("mcp-opencost-finops")   # 1. create the server

@mcp.tool                              # 2. register a function as an MCP tool
def get_cost(namespace: str) -> dict:
    ...

if __name__ == "__main__":
    mcp.run()                          # 3. serve the tools over stdio (JSON-RPC)
```

Any MCP host (Inspector, Claude Desktop, an agent) can now discover and call
`list_namespaces`, `get_cost`, and `get_cluster_cost`. Those three tools are the
entire public surface. There is no create, update, or delete tool, by design.

### The tools are thin: they delegate, they do not compute

A tool does not read costs itself. Here is the real `get_cost` tool:

```python
@mcp.tool
def get_cost(namespace: str) -> dict:
    return _governed(
        operation="get_cost",
        arguments={"namespace": namespace},
        run=lambda: (
            (cost := _cost_service.get_cost(namespace)).as_dict(),
            f"{namespace} total={cost.total_cost} USD",
        ),
    )
```

All it does is name the operation, hand the real work to `CostService`, and wrap
the call in `_governed()`. Follow the work first: the next sections trace one
call from the tool down to the data (and, in `opencost` mode, out to the
cluster), then show why that logic lives outside the protocol. The governance
`_governed()` adds around every call, budget, policy, and audit, comes at the end
of this section.

### Inside the delegate step

"Delegate" is the execute step inside `_governed()`, and it is where the façade
hands control to the business logic. It is worth looking at closely, because it
is what keeps the tool thin.

The tool never calls `CostService` inline. Instead it wraps the call it wants in
a small `run` callable and passes that to `_governed()`:

```python
run=lambda: (
    (cost := _cost_service.get_cost(namespace)).as_dict(),  # the delegated work
    f"{namespace} total={cost.total_cost} USD",             # a summary for the audit line
)
```

`_governed()` runs that callable only after the budget and policy checks have
passed:

```python
# 3. EXECUTE the real business logic (CostService, MCP-unaware).
result, summary = run()
```

Three things are worth noticing:

- **The one line that touches data.** `_cost_service.get_cost(namespace)` is the
  only call that reaches the business logic, and it lives inside the lambda, not
  in the tool body. The façade delegates; it never computes.
- **Two return values.** The callable returns `(result, summary)`. `result`
  (`cost.as_dict()`) is the JSON payload FastMCP returns to the host. `summary`
  is a short human string written to the audit trail, never the full payload.
- **A clean error boundary.** If `CostService` raises `NamespaceNotFound` (a
  domain error: the namespace does not exist), `_governed()` catches it, writes
  an audit entry with `outcome="error"` (and `decision="allow"`, because the
  call was permitted), and surfaces a clean MCP error. A governance refusal
  (`decision="deny"`) and a domain error (`outcome="error"`) stay two distinct
  lines in the trail.

This is the practical meaning of the diagram's `delegate` arrow from
`_governed()` to `CostService`: the protocol layer decides and records; the
service does the work and hands back a value.

### Two levels share a name, on purpose

`get_cost` exists twice, and the difference is the point:

| Name | What it is | Where | Knows MCP? |
|------|------------|-------|------------|
| `get_cost` **tool** | thin MCP façade, decorated `@mcp.tool` | [`server.py`](src/server.py) | yes |
| `get_cost` **method** | the real logic (reads the datasource, computes) | [`cost_service.py`](src/cost_service.py) | no |

The tool is the adapter to the protocol. The method is the work. `CostService`
depends only on a `DataSource` and imports neither FastMCP nor the governance
modules (the [dependency rule](ARCHITECTURE.md) enforces this, with a test).

### Why the split earns its keep

Because the logic lives in `CostService` and not inside the decorated functions,
a future agent or execution harness can import and call `CostService`
**directly**, with no MCP in the loop. If the logic were trapped inside
`@mcp.tool` functions, it would be reachable only through the protocol. The thin
façade is what keeps the service free.

> In short: **FastMCP exposes, `CostService` does.** The arrow
> `_governed(): budget → policy → execute → audit` in the diagram is exactly the
> seam between the two.

### Governance wraps every call (protocol-agnostic)

Now the wrapper. Everything above is the *work*: tool → `CostService` →
datasource → OpenCost. Around that work, `_governed()` runs the same four steps
on every call, in one place:

1. **Budget** the call (`BudgetGuard.consume`): refuse and audit if the process
   quota is spent.
2. **Authorize** the call (`DomainPolicy.authorize`): is it read-only? is the
   namespace in scope? Refuse and audit if not.
3. **Execute** the delegated work (the `CostService` method from the sections
   above).
4. **Audit** exactly one entry, allow or deny, with a short result summary.

No path reaches the data without steps 1 and 2, and every path writes one audit
line. That is what "governance is explicit" means in code.

The two governance modules sit *beside* the façade in the diagram, not inside it,
and neither imports FastMCP:

- [`policy.py`](src/policy.py) **decides** whether a call may proceed: least
  privilege and namespace scope (`DomainPolicy`), plus the budget guard
  (`BudgetGuard`).
- [`audit.py`](src/audit.py) **records** that the call happened: one JSON line
  per call (`AuditLog`).

Deciding *whether* and recording *that* are different jobs, kept in two files on
purpose: the day RBAC or tenant isolation arrives, it lands in `policy.py` and
nowhere else.

"Protocol-agnostic" is the load-bearing word. Governance never sees an MCP type.
The façade first translates each tool call into a neutral `PolicyRequest`
(operation name, arguments, caller identity), and only that neutral shape reaches
policy and audit:

```python
request = PolicyRequest(operation="get_cost", arguments={"namespace": namespace}, caller=...)
budget.consume(request)           # BudgetGuard: within the process quota?
domain_policy.authorize(request)  # DomainPolicy: read-only? namespace in scope?
```

Because the rules reason about a `PolicyRequest` and not about FastMCP, the exact
same policy and audit objects could govern an agent, a CLI, or a gateway shim,
not just this MCP server. Governance travels with the service, not with the
protocol: MCP is how the call arrives, but it is not what decides whether the
call is allowed.

What each rule actually does, and why the budget guard is deliberately in the
"wrong" place, is covered in [Governance, made explicit](#governance-made-explicit)
and [Known limitation](#known-limitation-the-budget-guard-is-process-local) below.

---

## Prerequisites

- **Python 3.11+**.
- On Debian/Ubuntu, creating a virtual environment needs the stdlib venv system
  package: `sudo apt install python3-venv`. Without it, `python3 -m venv` fails
  with an `ensurepip is not available` error.
  - No `sudo` (locked-down machine, CI)? Either use
    [`uv`](https://docs.astral.sh/uv/) (`uv venv && uv pip install -e .`), which
    bundles its own installer and sidesteps the issue, or bootstrap pip into a
    pip-less venv:
    ```bash
    python3 -m venv --without-pip .venv
    source .venv/bin/activate
    curl -sS https://bootstrap.pypa.io/get-pip.py | python
    ```
- **Node.js / `npx`**: only for the optional MCP Inspector (see Testing). It is
  not needed to run the server, the demo, or the tests.

---

## Quickstart (synthetic mode, no cluster, < 2 minutes)

Synthetic mode reads static, deterministic, 100% fictional cost data from
[`src/synthetic_data.json`](src/synthetic_data.json). No cluster, no network, no
cloud account.

```bash
git clone <this-repo> && cd model-context-protocol

# A virtual environment (any tool works: venv, uv, virtualenv).
python3 -m venv .venv && source .venv/bin/activate
pip install -e .                 # installs fastmcp>=3.0 and requests

# See it run, headless, and print the audit trail it leaves:
python examples/demo_client.py
```

Expected output ends with the trail the three calls produced:

```
  [allow] list_namespaces  outcome=success  7 namespaces
  [allow] get_cost         outcome=success  payments-api total=100.1 USD
  [allow] get_cluster_cost outcome=success  cluster total=944.7 USD across 7 namespaces
```

That is the point in miniature: every call left one auditable entry.

---

## What it exposes

Three **read-only** tools. There is deliberately no create/update/delete tool
anywhere. Least privilege starts with what is never exposed.

| Tool | Arguments | Returns |
|------|-----------|---------|
| `list_namespaces` | none | sorted list of namespaces with cost data |
| `get_cost` | `namespace: str` | per-resource cost breakdown for one namespace |
| `get_cluster_cost` | none | cluster-wide total + per-resource breakdown |

---

## Running against real OpenCost

Deploy OpenCost locally (kind/minikube + Helm) following
[`deploy/opencost-setup.md`](deploy/opencost-setup.md), then point the server at
its allocation API:

```bash
export DATA_SOURCE=opencost
export OPENCOST_URL=http://localhost:9003   # OpenCost's HTTP API
python examples/demo_client.py
```

The server calls `GET {OPENCOST_URL}/allocation?window=7d&aggregate=namespace`
and normalizes the response into the exact same objects synthetic mode produces,
so nothing upstream changes. All configuration is in
[`.env.example`](.env.example).

> OpenCost ships its own MCP server (since v1.118), but this repo talks to its
> REST allocation API instead: there is no agent on the hop between this server
> and its data source, so MCP would add nothing there. See
> [`ARCHITECTURE.md`](ARCHITECTURE.md) on the right protocol at the right
> boundary.

---

## Testing

This server speaks MCP and works with any MCP-compatible host (Claude Desktop,
Cursor, or others). This repo uses **[MCP Inspector](https://github.com/modelcontextprotocol/inspector)**
for interactive testing because it is the protocol's *own* tooling and is
host-agnostic. No commercial host is privileged here.

### Interactive: MCP Inspector

MCP Inspector launches the server itself over stdio (you do not start the server
first) and opens a browser UI. From the repo root:

```bash
npx @modelcontextprotocol/inspector .venv/bin/python src/server.py
```

Inspector prints a URL carrying a proxy auth token and opens it in your browser.

**Connection fields.** If you launch Inspector on its own and fill the fields in
the UI instead of passing the command, set them like this:

| Field | Value |
|-------|-------|
| Transport Type | `STDIO` |
| Command | `.venv/bin/python` (an **absolute** path is safest in the UI, e.g. `/home/you/.../.venv/bin/python`) |
| Arguments | `src/server.py` (or its absolute path) |

> Why `.venv/bin/python` and not just `python`? On Debian/Ubuntu the bare
> `python` command often does not exist (only `python3`), and the server needs
> the virtualenv where `fastmcp` lives. The explicit path works whether or not
> the virtualenv is active. A bare `python` in the Command field is the usual
> cause of "Connection Error - Check if your MCP server is running".

**Pick the data source with environment variables.** Expand **Environment
Variables** in the left column and add:

| Mode | Variables to set |
|------|------------------|
| Synthetic (default) | none |
| Real OpenCost cluster | `DATA_SOURCE` = `opencost`, `OPENCOST_URL` = `http://localhost:9003` |

For OpenCost mode, keep the `kubectl port-forward ... 9003:9003` from
[`deploy/opencost-setup.md`](deploy/opencost-setup.md) running in another
terminal.

Then click **Connect**, open the **Tools** tab, and click **List Tools**.

![MCP Inspector connected to the server over stdio, listing the three read-only tools](docs/images/mcp-inspector-tools.png)

**Run the three tools:**

1. **`list_namespaces`** takes no arguments. Run it first: it returns the
   namespaces that have cost data (the synthetic set, or your cluster's real
   namespaces in OpenCost mode).
2. **`get_cost`** needs a `namespace` argument. Type one of the names
   `list_namespaces` just returned (e.g. `payments-api` in synthetic mode, or
   `kube-system` against a real cluster), then **Run Tool**. A name that does not
   exist in the active data source returns `namespace not found`, by design.
3. **`get_cluster_cost`** takes no arguments and returns the total plus the
   per-resource breakdown.

![get_cluster_cost result in MCP Inspector: Tool Result Success, structured output validated against the schema](docs/images/mcp-inspector-cluster-cost.png)

**See the governance in the UI:**

- **Read-only annotations** (no setup): select any tool. Its badges read
  **Read-only ✓, Destructive ✗**. That metadata is declared by the server, not
  assumed by the host.
- **Namespace scoping**: add `ALLOWED_NAMESPACES` = `payments-api` under
  Environment Variables, click **Restart**, **List Tools**, then call `get_cost`
  on `ledger`. The call is refused: `request refused: namespace 'ledger' is out
  of scope`.
- **Budget guard**: add `BUDGET_LIMIT` = `3`, click **Restart**, then call any
  tool **four times in the same session**. The fourth is refused. It must be the
  same session, because the counter is process-local (see
  [Known limitation](#known-limitation-the-budget-guard-is-process-local)); a
  fresh connection resets it to zero.
- **Audit trail** (no setup): after a few calls, `cat audit.log` in the repo
  shows one JSON line per call, refusals included.

> Verify the exact invocation against the [MCP Inspector docs](https://modelcontextprotocol.io/docs/tools/inspector);
> the CLI evolves. If you later expose the server over HTTP, point Inspector at
> the URL instead.

### Headless: MCP Inspector CLI mode

The same Inspector runs headless with `--cli`. This exercises the real stdio
protocol (not an in-memory client) and prints JSON, so it fits scripts and CI:

```bash
# list the tools
npx @modelcontextprotocol/inspector --cli .venv/bin/python src/server.py \
  --method tools/list

# call a tool
npx @modelcontextprotocol/inspector --cli .venv/bin/python src/server.py \
  --method tools/call --tool-name get_cost --tool-arg namespace=payments-api
```

Environment variables pass through to the server, so each governance check has a
one-line form. For example, namespace scoping:

```bash
ALLOWED_NAMESPACES=payments-api \
  npx @modelcontextprotocol/inspector --cli .venv/bin/python src/server.py \
  --method tools/call --tool-name get_cost --tool-arg namespace=ledger
# -> isError: true, "request refused: namespace 'ledger' is out of scope ..."
```

One caveat, and it is the thesis in miniature: the **budget guard cannot be
demonstrated across `--cli` calls**. Each `--cli` invocation spawns a fresh
server process, so the in-memory, process-local counter resets to zero every
time. The budget block is only observable within a single persistent session
(the interactive UI above, where the process stays alive across calls). That is
not a shortcoming of the tooling; it is exactly what "the budget guard is
process-local" means (see
[Known limitation](#known-limitation-the-budget-guard-is-process-local)).

### Scripted / CI: `demo_client.py` and pytest

```bash
python examples/demo_client.py      # headless, no UI, good for CI

pip install -e ".[dev]"             # pytest ships in the 'dev' extra, not the base install
pytest -q                           # 30 tests: tools, policy, audit, datasource, dependency rule
```

---

## Cleanup

Everything this repo creates locally is disposable and git-ignored. To reset the
working tree:

```bash
# local artifacts: virtualenv, audit log, pytest cache, build metadata
rm -rf .venv audit.log .pytest_cache *.egg-info
find . -name __pycache__ -type d -exec rm -rf {} +   # bytecode caches
```

If you followed the OpenCost path, tear down the local cluster too (full details
in [`deploy/opencost-setup.md`](deploy/opencost-setup.md)):

```bash
# stop the port-forward first (Ctrl-C in its terminal, or kill the process), then:
kind delete cluster --name finops        # or: minikube delete --profile finops
```

Nothing here touches anything outside this repo directory and the local cluster.

---

## Governance, made explicit

Governance is split into **two** modules with two distinct jobs, not lumped into
one `governance.py`:

- [`src/policy.py`](src/policy.py): **decides** who may do what.
- [`src/audit.py`](src/audit.py): **records** what happened.

### Least privilege (in [`policy.py`](src/policy.py))

Operations are checked against an **allow-list** of read-only operations. Anything
else is refused *before any data is read*:

```python
READ_ONLY_OPERATIONS = frozenset({"get_cost", "list_namespaces", "get_cluster_cost"})

if request.operation not in READ_ONLY_OPERATIONS:
    return PolicyDecision.deny(
        f"least-privilege: operation {request.operation!r} is not an allowed read-only operation"
    )
```

A write/modify/delete tool cannot slip through, because none is on the list.

Least privilege is also **declared**, not only enforced. Each tool ships MCP
annotations (`readOnlyHint: true`, `destructiveHint: false`) in
[`server.py`](src/server.py), so any host, MCP Inspector included, shows the
tools as read-only and non-destructive in their metadata; without them, MCP's
defaults advertise the opposite. The boundary therefore shows up twice: declared
in the protocol metadata a host can read *before* calling, and enforced in
`policy.py` at call time.

### Audit (in [`audit.py`](src/audit.py))

Every call, allowed or denied, appends exactly one JSON line to `audit.log`
(never to stdout, which MCP's stdio transport reserves for JSON-RPC). See
[`audit.log.example`](audit.log.example):

```json
{"timestamp": "...", "operation": "get_cost", "arguments": {"namespace": "payments-api"}, "caller": "local-stdio", "decision": "allow", "reason": "read-only operation within scope", "outcome": "success", "result_summary": "payments-api total=100.1 USD"}
{"timestamp": "...", "operation": "delete_namespace", "arguments": {"namespace": "ledger"}, "caller": "local-stdio", "decision": "deny", "reason": "least-privilege: operation 'delete_namespace' is not an allowed read-only operation", "outcome": "denied", "result_summary": null}
```

### Budget guard (in [`policy.py`](src/policy.py))

An in-memory request counter refuses calls beyond `BUDGET_LIMIT` (a count of
requests, not a simulated cost). Its one limitation is deliberate and important
(see below).

---

## Protocol version

This server targets MCP **2025-11-25**, the revision FastMCP 3.x implements. You
can confirm the negotiated version in the `initialize` response.

The **2026-07-28** revision, published on July 28, 2026, moves the protocol to a
**stateless core**: the `initialize` handshake and protocol-level sessions are
removed, and routing metadata moves into HTTP headers. This server does **not**
implement that revision yet; it speaks the 2025-11-25 protocol that FastMCP 3.x
negotiates. Targeting the revision the library actually implements, and saying so,
is the honest claim.

**The architecture here is already stateless-friendly by design, not by
accident:** the three tools are read-only and carry no cross-call state, and
`CostService` holds no session state. The only stateful thing in the whole
codebase is the budget counter, which is exactly the thing the next section is
about.

---

## Known limitation: the budget guard is process-local

The budget guard counts requests **in memory**, so the limit is enforced **per
server process**. Behind a load balancer with N instances, each keeps its own
counter, so the effective limit becomes **N × `BUDGET_LIMIT`**.

This is kept deliberately naive: **no Redis, no shared state file**. The budget
is **not badly implemented; it is badly *placed*, and that is the point.**

A budget is a **cross-instance** concern: it must be enforced *across* all
processes serving a workload. An in-memory counter cannot see the other
instances, so it structurally cannot do that. Enforcing a budget across a
horizontally scaled deployment requires either shared state or enforcement at a
layer *above* the server, which is precisely what a gateway is for.

Read this as a **deliberate boundary, not an oversight**: the process-local
counter marks exactly where the server stops and the infrastructure begins. The
server governs what needs *domain* knowledge (is this operation read-only? is
this namespace in scope?). The budget needs *cross-instance* reach it does not
have, so it belongs one layer up. The build showed us the boundary; we did not
have to assume it.

The 2026-07-28 stateless revision makes this boundary impossible to ignore.
Before it, a remote server could lean on sticky sessions, so a client kept
returning to the same instance and the per-process counter held together by
accident. With any request now free to reach any instance, the process-local
counter stops being a footnote and becomes a visible gap. The revision did not
create the limitation and does not fix it; it removed what used to mask it.

> Direction of travel: the `2026-07-28` revision deprecates MCP's own logging in
> favor of OpenTelemetry, and standardizes W3C Trace Context. The JSON-lines
> audit here is a minimal, honest brick; OpenTelemetry is the natural next step
> (intentionally out of scope for this build).

---

## A naming trap: standalone FastMCP vs the bundled class

Two things have been called "FastMCP". This repo uses the **standalone** one.

- ✅ **Standalone FastMCP** (`PrefectHQ/fastmcp`), pip package **`fastmcp`**
  (v3.x). Import: `from fastmcp import FastMCP`. This is what this repo pins
  (`fastmcp>=3.0`) and the de-facto standard.
- ❌ **The `FastMCP` class bundled in the official MCP Python SDK** (`mcp[cli]`,
  import `mcp.server.fastmcp`). It is in maintenance mode, and the official
  SDK's v2.0 beta renamed it to `MCPServer` and dropped the old import path.

If you follow an older tutorial and `import mcp.server.fastmcp`, you are on the
wrong one. Also note FastMCP 3.0 (Feb 2026) changed the auth model, so
pre-3.0 auth tutorials are stale; check [gofastmcp.com](https://gofastmcp.com).

---

## Design for reuse

This server is the foundation of a progressive series. Because business logic
lives in `CostService` (not trapped inside `@mcp.tool` functions) and governance
is decoupled behind a swappable `Policy` interface:

- a later episode can add an `AGENTS.md` behavior convention and an agent **on top
  of this same server**, and
- a capstone can run it inside an execution harness (goose), **reusing
  `CostService` and the same tools unchanged**.

The `Policy` interface is deliberately swappable: today it is Python; tomorrow a
Kyverno / OPA engine could replace the implementation without touching
`CostService` or the façade.

---

## Licenses
Code (manifests, scripts, configuration) is licensed under the [Apache License 2.0](./LICENSE). Documentation and the carousel are licensed under [CC BY-SA 4.0](./LICENSE-content).

© 2026 Christian Dussol.

*All cost data in this repo is fictional and synthetic. No real or production
data appears anywhere.*
