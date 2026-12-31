# Homelab

A reproducible homelab Kubernetes cluster on Ubuntu 24.04 using microk8s,
ArgoCD, External Secrets Operator, Tailscale, and Infisical.

No secrets are committed to git. Every node is provisioned from scratch via
an automated cloud-init + bootstrap flow with zero manual secret handling.

## How it works

### Provisioning flow

```
Operator                nocloud-bootstrap       secret-api (on Tailscale)
   |                          |                        |
   |-- create_node.py ------->|                        |
   |                          |                        |
   |        VM boots with ds=nocloud;s=http://.../seed/<token>/
   |                          |                        |
   |                 cloud-init fetches                |
   |                 meta-data + user-data             |
   |                          |                        |
   |              cloud-init runs bootstrap.sh         |
   |                          |                        |
   |              Tailscale joins tailnet              |
   |-- approve device in Tailscale Admin UI            |
   |                          |                        |
   |              bootstrap.sh calls POST /v1/bootstrap-secrets
   |                          |                        |
   |                          |-- Infisical: fetch secrets -->
   |                          |<- secrets + INFISICAL credentials -
   |                          |                        |
   |              microk8s bootstraps or joins cluster |
   |                          |                        |
   |              first node only:                     |
   |                seeds infisical-universal-auth k8s Secret
   |                          |                        |
   |              every node wipes its secrets files   |
   |                          |                        |
   |              first node only:                     |
   |                installs ArgoCD + root Application |
   |                          |                        |
   |              ArgoCD reconciles kube/              |
   |              ESO syncs secrets from Infisical     |
```

### Secret delivery

Secrets never appear in git or in cloud-init responses. They are delivered
only after the node has joined the tailnet and been manually approved.
`secret-api` fetches secrets from Infisical Cloud at request time using
Universal Auth and injects them into the bootstrap payload. Every node
deletes its copies once it has its cluster role and, on the first node, ESO has
its credentials. They are also deleted if bootstrap fails; a retry fetches them
again.

### GitOps reconciliation

Once ArgoCD is bootstrapped it takes ownership of the cluster state from this
repo. Everything under `kube/` on `master` is reconciled automatically —
operators, workloads, and secrets configuration. Pruning and self-healing are
on: deleting a manifest deletes its resources, and manual changes to managed
resources are reverted.

Calico is the exception. Its manifests are in `provisioning/calico/` and are
applied by hand, following the [runbook](provisioning/docs/runbook.md#calico).

## Repository layout

```
kube/
  clusters/homelab/             # Root ArgoCD Applications: platform and apps
  platform/                     # ArgoCD, ESO, Tailscale operator, Multus, ...
  apps/                         # Workloads, one directory each
provisioning/                   # Provisioning services (see provisioning/README.md)
  nocloud-bootstrap/            # Serves cloud-init seed data over HTTP
  secret-api/                   # Delivers secrets post-Tailscale-approval
  shared/                       # Database models and helpers for both services
  scripts/                      # create_node.py, qemu_test.sh, ...
  calico/                       # Calico manifests, applied by hand
  policy/                       # Example Tailscale ACL policy
  tests/                        # pytest suite
  docs/                         # Architecture, runbook, local testing, threat model
```

## Prerequisites

- Docker + Docker Compose (for provisioning services)
- [uv](https://docs.astral.sh/uv/) (for the provisioning scripts and tests)
- `qemu-system-aarch64` + `qemu-img` (for local VM testing)
- EDK2 AARCH64 firmware (`/opt/homebrew/share/qemu/edk2-aarch64-code.fd`)
- A Tailscale account with an OAuth client and ACL tag `tag:bootstrap`
- An Infisical Cloud account with a Machine Identity (Universal Auth)

## Quick start

### 1. Configure provisioning services

```bash
cd provisioning
make init          # copies .env.example → .env
```

Edit `.env` and fill in:

| Variable | Description |
|---|---|
| `TAILNET_NAME` | Your tailnet name (e.g. `example.ts.net`) |
| `TS_API_CLIENT_ID` | Tailscale OAuth client ID |
| `TS_API_CLIENT_SECRET` | Tailscale OAuth client secret |
| `INFISICAL_CLIENT_ID` | Infisical Machine Identity client ID |
| `INFISICAL_CLIENT_SECRET` | Infisical Machine Identity client secret |
| `INFISICAL_PROJECT_ID` | Infisical project ID |
| `INFISICAL_ENVIRONMENT` | Infisical environment (e.g. `prod`) |
| `BOOTSTRAP_SSH_IMPORT_ID` | `gh:username` to import SSH keys from GitHub |

### 2. Start provisioning services

```bash
cd provisioning
make start
```

This starts `nocloud-bootstrap` (port 8080) and `secret-api` (Tailscale-only,
served via `tailscale serve`).

### 3. Provision a node

```bash
cd provisioning
uv run python scripts/create_node.py --hostname k8s-01 --base-url http://<provisioning-host>:8080
```

`--base-url` is the address where the node can reach `nocloud-bootstrap`. Boot
the node with the `boot_arg` that the script prints.

For local VM testing:

```bash
IMAGE_PATH=~/Downloads/ubuntu-24.04-server-cloudimg-arm64.img make vm
```

### 4. Approve the device

The node boots, joins the tailnet with `tag:bootstrap`, and waits.
Approve it in the [Tailscale Admin console](https://login.tailscale.com/admin/machines).
The bootstrap script then fetches secrets and completes automatically.

### 5. Check ArgoCD

There is nothing to apply by hand: the first node installs ArgoCD and a root
Application pointing at `kube/clusters/homelab`, then reboots. ArgoCD then
deploys everything under `kube/platform` and `kube/apps`. ESO reads the
`infisical-universal-auth` secret seeded during bootstrap to sync secrets from
Infisical.

```bash
microk8s kubectl -n argocd get applications
```

## Secrets management

| Layer | Mechanism |
|---|---|
| Bootstrap credentials | Delivered by `secret-api` at first boot, wiped by every node during bootstrap |
| ESO auth | `infisical-universal-auth` k8s Secret seeded by bootstrap node |
| Application secrets | `ExternalSecret` resources pull from Infisical via ESO |
| Git | No secrets ever committed |

To rotate the ESO credentials:

1. Generate a new client secret in Infisical for the Machine Identity.
2. Update `INFISICAL_CLIENT_SECRET` in `provisioning/.env`, then run `make start` in `provisioning/`
   (`make restart` doesn't reload `.env`).
3. On the cluster: `kubectl create secret generic infisical-universal-auth -n external-secrets --from-literal=clientId=... --from-literal=clientSecret=... --dry-run=client -o yaml | kubectl apply -f -`

## Adding nodes

1. In `provisioning/`: `uv run python scripts/create_node.py --hostname k8s-02 --base-url http://<provisioning-host>:8080`
2. Boot the new node with the seed URL (or `make vm` for local testing).
3. Approve in Tailscale Admin.
4. The node bootstraps and joins the existing cluster automatically via
   `microk8s join`.

## ArgoCD app structure

```
bootstrap (kube/clusters/homelab)     Created by the first node
  ├── platform (kube/platform)
  │     ├── argocd, external-secrets, tailscale-operator, openclaw-operator   Helm charts
  │     └── Multus, Calico token refresh, ClusterSecretStore                  Plain manifests
  └── apps (kube/apps)
        └── home-assistant, openclaw, unifi-hotspot-gateway, workloads (whoami)
```

## Cluster access

The cluster API is not exposed publicly. Access is via Tailscale MagicDNS.
After bootstrap, the ArgoCD UI is at `https://argocd.<tailnet name>`, through
the Tailscale operator's ingress.

## Running tests

```bash
cd provisioning
make test
```

The tests cover secret delivery, cluster bootstrap role assignment,
cloud-init rendering, and Tailscale auth key generation.
