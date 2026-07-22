# Running against real OpenCost (local cluster)

Synthetic mode needs none of this, it runs fully offline. Follow this only to
drive the server against **real** Kubernetes spend, which is what
`DATA_SOURCE=opencost` reads.

The goal: get OpenCost's HTTP API reachable at `http://localhost:9003/allocation`,
then point the server at it.

> Versions move. Treat the commands below as a working recipe and check the
> [OpenCost install docs](https://opencost.io/docs/installation/install) for the
> current chart and flags.

---

## Prerequisites

- A local Kubernetes cluster: **[kind](https://kind.sigs.k8s.io/)** *or*
  **[minikube](https://minikube.sigs.k8s.io/)**
- [`kubectl`](https://kubernetes.io/docs/tasks/tools/)
- [`helm`](https://helm.sh/docs/intro/install/) v3
- OpenCost needs a Prometheus to read metrics from; the steps below install a
  lightweight one.

---

## 1. Create a local cluster

**Option A, kind**
```bash
kind create cluster --name finops
kubectl cluster-info --context kind-finops
```

**Option B, minikube**
```bash
minikube start --profile finops
```

---

## 2. Install Prometheus (OpenCost's metrics source)

```bash
kubectl create namespace prometheus-system

helm repo add prometheus-community https://prometheus-community.github.io/helm-charts
helm repo update

helm install prometheus prometheus-community/prometheus \
  --namespace prometheus-system \
  --set prometheus-pushgateway.enabled=false \
  --set alertmanager.enabled=false
```

---

## 3. Install OpenCost

```bash
kubectl create namespace opencost

helm repo add opencost https://opencost.github.io/opencost-helm-chart
helm repo update

helm install opencost opencost/opencost \
  --namespace opencost \
  --set opencost.prometheus.internal.serviceName=prometheus-server \
  --set opencost.prometheus.internal.namespaceName=prometheus-system \
  --set opencost.prometheus.internal.port=80
```

Wait for it to be ready:
```bash
kubectl rollout status deployment/opencost -n opencost
```

---

## 4. Expose the OpenCost API locally

OpenCost serves its HTTP API on port **9003** (the UI is 9090). Forward the API
port to your machine:

```bash
kubectl port-forward --namespace opencost service/opencost 9003:9003
```

Leave this running. In another terminal, confirm the allocation endpoint answers:

```bash
curl -G http://localhost:9003/allocation \
  -d window=7d \
  -d aggregate=namespace \
  -d resolution=1m | head -c 400
```

You should get JSON shaped like:

```json
{"code":200,"data":[{"kube-system":{"cpuCost":...,"ramCost":...,"pvCost":...}}]}
```

> A brand-new cluster has little history, so early windows may be sparse or
> mostly `__idle__`, and per-namespace costs can read as `0` or slightly negative
> (an artifact of the very short measurement window, not a bug). This is
> expected: let the cluster run to accumulate real spend, or use a shorter window
> like `window=1h`. The server filters OpenCost's `__idle__` / `__unallocated__`
> pseudo-namespaces automatically.

---

## 5. Point the server at OpenCost

```bash
export DATA_SOURCE=opencost
export OPENCOST_URL=http://localhost:9003

python examples/demo_client.py
# or explore interactively:
npx @modelcontextprotocol/inspector python src/server.py
```

The governance layer (least privilege, audit, budget) behaves identically to
synthetic mode, only the numbers are now real.

---

## Teardown

```bash
# kind
kind delete cluster --name finops
# minikube
minikube delete --profile finops
```
