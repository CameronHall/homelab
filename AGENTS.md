# Homelab

A Kubernetes homelab on MicroK8s. `provisioning/` holds the services that install nodes; `kube/` holds
the cluster's state, which Argo CD applies from this repo.

## Layout

- `kube/clusters/homelab/`: the root Argo CD Applications, `platform` and `apps`.
- `kube/platform/`: cluster infrastructure (Argo CD, External Secrets, Tailscale, Multus and so on).
- `kube/apps/`: workloads, one directory each.
- `provisioning/`: two FastAPI services, `nocloud-bootstrap` (serves cloud-init) and `secret-api`
  (delivers secrets to approved nodes), with `shared/`, `scripts/` and `tests/`.
- `provisioning/docs/`: architecture, runbook, local testing and threat model. Read the relevant part
  of `runbook.md` before working on Calico, Multus, the Wi-Fi driver or a node's addresses.

## Cluster changes

- Merging to `master` deploys: Argo CD syncs `kube/platform` and `kube/apps` recursively, with prune
  and self-heal on. Deleting a manifest deletes its resources, and manual changes to managed
  resources get reverted. Change the manifest here instead of using `kubectl apply` or `kubectl edit`.
- CI doesn't check `kube/`, so review those changes with extra care.
- Calico is the exception: its manifests are in `provisioning/calico` and applied by hand, following
  the runbook. Don't move them under `kube/`.
- Renovate updates chart and image versions, and automerges many of them. Keep versions pinned.

## Secrets

- Never commit secrets, `provisioning/.env` or anything in `provisioning/data/`.
- Workloads get secrets from Infisical through an `ExternalSecret` that uses the `infisical`
  `ClusterSecretStore`. Follow `kube/apps/openclaw/external-secret.yaml`.

## Provisioning

Run these from `provisioning/`. Python is managed with `uv`.

- Run `make init` to create `.env` from the example before editing it.
- Run `make start`, not Docker Compose directly, so `serve.json` gets rendered first.
- Run `make test` after changing anything here. CI also builds both images and checks `/healthz`.
- After changing dependencies in `pyproject.toml`, run `uv lock`: CI fails if `uv.lock` is out of date.
- Create a node record with:

  ```bash
  uv run python scripts/create_node.py --hostname <name> --database-url sqlite:///./data/provisioning.db
  ```

- Approving a node by updating SQLite directly (see `docs/local-testing.md`) is only for local
  development. Never do it to a real node's record: approve real nodes in the Tailscale admin console.

<!-- entire-agent:begin -->
Read .entire/agent-guide.md for this repository's workflow, source inspection, and verification guidance.
@.entire/agent-guide.md
<!-- entire-agent:end -->
<!-- entire-brain-remember:begin -->
When you verify a new decision, failure cause, or constraint, check the earlier Brain results.
Save each new lesson and its reason after the final commit and before you push.
If you do not commit, save new lessons before your final answer.
Skip known facts, routine checks, temporary failures, and inconclusive measurements.
Use entire brain remember "<lesson and reason>" --path project.development.lesson --json
Choose a specific three-part path when possible, for example constraints.testing.fixtures.
<!-- entire-brain-remember:end -->
