# Architecture

Three diagrams, each reflecting the actual code in [`src/`](src/). A diagram that
diverges from the code is worse than none, so these are generated from, and kept
in sync with, the real modules.

The whole design serves one invariant: **the protocol boundary (MCP) is a thin
outer shell; the business logic and governance underneath it know nothing about
MCP, and can be reused by any host or harness.**

---

## 1. Module architecture

How a call flows through the layers, and where policy and audit intercept it.
`server.py` is the only module that imports FastMCP; everything below it is
protocol-agnostic.

```mermaid
flowchart TD
    host["MCP host / agent"]

    subgraph facade["server.py: MCP façade (imports fastmcp)"]
        direction TB
        t1["@mcp.tool<br/>list_namespaces()"]
        t2["@mcp.tool<br/>get_cost(namespace)"]
        t3["@mcp.tool<br/>get_cluster_cost()"]
        gov["_governed()<br/>budget · policy ·<br/>execute · audit"]
        t1 --> gov
        t2 --> gov
        t3 --> gov
    end

    subgraph governance["Governance (protocol-agnostic, no fastmcp)"]
        direction TB
        pol["policy.py"]
        dompol["DomainPolicy<br/>least privilege<br/>+ namespace scope"]
        budget["BudgetGuard<br/>in-memory counter<br/>(process-local)"]
        pol --- dompol
        pol --- budget
        aud["audit.py<br/>AuditLog.record()<br/>→ JSON lines"]
    end

    subgraph logic["Business logic (no fastmcp / policy / audit)"]
        svc["cost_service.py<br/>CostService<br/>(stateless)"]
        model["NamespaceCost<br/>ClusterCost"]
        svc --- model
    end

    subgraph data["Data (no outer imports)"]
        dsi["datasource.py<br/>DataSource<br/>(interface)"]
        syn["SyntheticDataSource"]
        ocs["OpenCostDataSource"]
        dsi --- syn
        dsi --- ocs
    end

    subgraph k8s["Kubernetes cluster (kind / minikube)"]
        f2[("OpenCost<br/>/allocation API")]
    end

    host -->|"JSON-RPC (stdio)"| facade
    gov -->|"1 consume"| budget
    gov -->|"2 authorize"| dompol
    gov -->|"3 delegate"| svc
    gov -->|"4 record"| aud
    svc -->|fetch_costs| dsi
    syn --> f1[("synthetic_data.json")]
    ocs -->|"HTTP REST"| f2
    aud --> logf[("audit.log")]
```

The decoupling is the message: the tools are a thin skin; `CostService`,
`policy`, `audit`, and `datasource` underneath it never learn that MCP exists.

Notice too that the two boundaries carry two different protocols, each fit for
its side: **MCP** on the host edge, **HTTP REST** on the OpenCost edge. MCP earns
its place where an agent meets a capability and needs described, governable
tools. Between this server and its data backend there is no agent, so REST is the
right tool; adding MCP there would be a protocol hop nothing consumes. OpenCost
even ships its own MCP server (since v1.118); this repo still calls its REST
allocation API on purpose, precisely because no agent sits on that hop. Right
protocol, right boundary.

---

## 2. Governed-request sequence

What happens on a single tool call, the thesis in motion. Boundaries are
enforced (budget, least privilege) and *recorded* (audit) before and after the
data is ever touched. This is the flow implemented by `_governed()` in
[`server.py`](src/server.py).

```mermaid
sequenceDiagram
    autonumber
    participant Agent as MCP host / agent
    participant Tool as server.py tool (façade)
    participant Budget as BudgetGuard (policy.py)
    participant Policy as DomainPolicy (policy.py)
    participant Service as CostService
    participant Data as DataSource
    participant Audit as AuditLog

    Agent->>Tool: call get_cost(namespace)
    Tool->>Budget: consume(request)
    alt budget exhausted
        Budget-->>Tool: deny (N/N used)
        Tool->>Audit: record(deny, outcome=denied)
        Tool-->>Agent: error, request refused
    else within budget
        Budget-->>Tool: allow (n/N used)
        Tool->>Policy: authorize(request)
        alt not read-only OR out of scope
            Policy-->>Tool: deny (reason)
            Tool->>Audit: record(deny, outcome=denied)
            Tool-->>Agent: error, request refused
        else authorized
            Policy-->>Tool: allow
            Tool->>Service: get_cost(namespace)
            Service->>Data: fetch_costs(window)
            Data-->>Service: {namespace: NamespaceCost}
            Service-->>Tool: cost breakdown
            Tool->>Audit: record(allow, outcome=success, summary)
            Tool-->>Agent: cost breakdown
        end
    end
```

Note what is impossible to skip: **no path reaches `CostService` without passing
the budget and policy checks first, and every path writes exactly one audit
entry.** The boundary is not advisory, it is structural.

---

## 3. Dependency rule (one-way imports)

The invariant that protects everything else. Imports flow in **one direction
only**. Inner layers never import outer layers, so `CostService` (and the
governance modules) can be reused by an agent or harness with no change.

```mermaid
flowchart LR
    server["server.py<br/>imports fastmcp ✔"]
    policy["policy.py<br/>no fastmcp"]
    audit["audit.py<br/>no fastmcp"]
    service["cost_service.py<br/>no fastmcp,<br/>no policy, no audit"]
    datasource["datasource.py<br/>no outer imports"]

    server --> policy
    server --> audit
    server --> service
    policy -.->|"shared value types only"| service
    service --> datasource

    forbidden["✗ reverse imports<br/>forbidden<br/>(inner layers never<br/>import outer / fastmcp)"]

    classDef ban fill:#fff0f0,stroke:#cc0000,color:#cc0000;
    class forbidden ban;
```

> `policy.py` and `cost_service.py` do not import each other's logic; `server.py`
> is the composition root that wires them together. `policy.py` reasons over an
> abstract `PolicyRequest`, not over `CostService` types, which is why the dashed
> line is "shared value types only", and why the policy objects could govern a
> different service entirely.

### How the rule is enforced

Two tests in [`tests/test_cost_service.py`](tests/test_cost_service.py) keep this
honest, so it cannot rot silently:

- a **source check** equivalent to `grep "from fastmcp\|import fastmcp" src/`,
  where only `server.py` may match;
- a **subprocess import** that imports `datasource`, `cost_service`, `policy`,
  and `audit`, then asserts `fastmcp` never entered `sys.modules`.

```bash
grep -rn "from fastmcp\|import fastmcp" src/     # → only src/server.py
```
