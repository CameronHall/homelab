# Runbook

## Create a node

```bash
uv run python scripts/create_node.py \
  --hostname vm-bootstrap-01 \
  --base-url http://127.0.0.1:8080 \
  --database-url sqlite:///./data/provisioning.db
```

Record the printed seed URL and `ds=nocloud` string.

## Boot a VM

Use either a cloud image or an installer workflow that supports NoCloud. For
local QEMU testing:

```bash
make vm IMAGE_PATH=/path/to/ubuntu-cloudimg.qcow2
```

## Approve the device in Tailscale

1. Wait for the new machine to appear with `tag:bootstrap`.
2. Manually approve the machine in the Tailscale admin console.
3. If you are using local development only, toggle the record manually:

```sql
UPDATE provisioning_records
SET approved = 1, state = 'approved'
WHERE node_id = '<node id>';
```

## Confirm secrets fetch

1. Check the VM logs:

```bash
sudo tail -f /var/log/bootstrap/bootstrap.log
```

   `secret payload retrieved` means the payload arrived, `bootstrap secrets wiped` that the node
   no longer needs it.

2. Confirm the config landed (only if `BOOTSTRAP_CONFIG_JSON` is set):

```bash
sudo stat /etc/bootstrap/config.json
```

3. After `bootstrap complete` in the log, confirm the secrets are gone. This should list nothing:

```bash
sudo find /etc/bootstrap/secrets.env /var/lib/bootstrap/response.json /run/bootstrap/cluster.json 2>/dev/null
```

   Every node, first or joining, deletes these files once it has used them, and also whenever
   `bootstrap.sh` exits early. A retry fetches the secrets again, which works until the
   provisioning record expires (24 hours by default). `config.json` and the files from
   `BOOTSTRAP_FILES_JSON` stay on the node, so don't put bootstrap-only secrets in them.

4. Confirm the database state:

```sql
SELECT node_id, state, approved, user_data_rendered_at, secrets_retrieved_at
FROM provisioning_records;
```

Expected end state:

- `approved = 1`
- `state = secrets_delivered`
- `secrets_retrieved_at` populated

### Nodes provisioned before the wipe was added

Older versions of `bootstrap.sh` left `secrets.env` on joining nodes and `response.json` on every
node. Remove them by hand once on each node, after checking that its bootstrap is complete:

```bash
sudo test -f /var/lib/bootstrap/complete && sudo rm -f /etc/bootstrap/secrets.env /var/lib/bootstrap/response.json /run/bootstrap/cluster.json
```

Nothing in this repo reads these files after bootstrap. If you deliver a service of your own through
`BOOTSTRAP_FILES_JSON`, check that it doesn't read `secrets.env`.

## Wi-Fi driver for the MediaTek MT7902

`orion-01` has an MT7902. Linux supports it from 7.1 on; Ubuntu 24.04 and 26.04 are still on
7.0. The last step of `bootstrap.sh` therefore runs `/usr/local/sbin/install-mt7902-wifi.sh`,
which installs the HWE kernel and the [morrownr/mt76](https://github.com/morrownr/mt76) driver
through DKMS. It does nothing on machines without the card. If it fails, the node still joins
the cluster; the reason is in `/var/log/bootstrap/bootstrap.log`.

The card is reserved for the UniFi hotspot gateway, so the script also prepares the node for it:

- systemd-networkd leaves Wi-Fi interfaces alone.
- microk8s no longer reissues its certificates when the node's addresses change. Otherwise every
  failover would restart all pods, the gateway included.
- Calico uses the node's Kubernetes address instead of the first one it finds.
- The gateway gets a LAN address of its own (see below).

After the node's final reboot, this should list an interface:

```bash
ls -d /sys/class/net/*/wireless
```

### Secure Boot

With Secure Boot on (`mokutil --sb-state`), the kernel refuses the driver until its signing key
is enrolled. That can't be automated: it needs a screen and keyboard on the node, once per
installation.

1. Queue the key and choose a one-time password:

```bash
sudo mokutil --import /var/lib/shim-signed/mok/MOK.der
```

2. Reboot. On the blue *MOK management* screen, press a key within about 10 seconds, then choose
   *Enroll MOK*, *Continue*, *Yes*, and type the password.

### The gateway's own address

UniFi would otherwise show the node and the U5G Max as one client with one address. So the
script adds `uhg-lan`, a macvlan interface on the wired link with the gateway's MAC
(`02:e1:43:e0:0f:35`, also in the gateway's Deployment), which gets an address of its own by
DHCP. Its default route has a higher metric, so the node's own traffic doesn't use it. In UniFi,
reserve the address of the client with that MAC (it asks for the name `U5G-Max`).

The gateway's pod doesn't start on a node without `uhg-lan`. To add it to an existing node, run
the script there (see Maintenance below) and reboot, before Argo CD rolls out a Deployment that
uses it. Then check:

```bash
ip -br -4 addr show uhg-lan
```

The web UI then moves to `http://<that address>:8088`. If UniFi keeps showing the U5G Max at the
node's address, or its WAN stays down, force a provision of it in UniFi Network, or forget and
adopt it again.

### If the node's LAN address changes

The node's Kubernetes address is its Tailscale address (`bootstrap.sh` sets the kubelet's
`--node-ip`), and kubectl reaches the API server there too, so a new LAN address breaks nothing
in the cluster. Reserve the address in UniFi anyway: the hotspot gateway and UniFi itself are
easier to follow with a fixed one.

On a node provisioned before `--node-ip` was set, do it by hand once. The kubelet restarts, the
pods keep running:

```bash
echo "--node-ip=$(tailscale ip -4 | head -n 1)" | sudo tee -a /var/snap/microk8s/current/args/kubelet
sudo snap restart microk8s.daemon-kubelite
```

If the Tailscale address itself isn't in the kubelet's certificate (`kubectl logs` fails with
"certificate is valid for ..."), let microk8s reissue its certificates once. This restarts all
pods:

```bash
sudo rm /var/snap/microk8s/current/var/lock/no-cert-reissue
```

After about a minute, turn it off again:

```bash
sudo touch /var/snap/microk8s/current/var/lock/no-cert-reissue
```

### Maintenance

- **Retry, or install on an existing node:** copy
  `nocloud-bootstrap/app/templates/install-mt7902-wifi.sh` to the node, run it with `sudo bash`,
  and reboot.
- **Kernel updates:** DKMS rebuilds the driver, but that can fail. Check `dkms status` if the
  interface disappears.
- **Driver updates:** change `MT76_COMMIT` in the script. Read what changed first: it is kernel code.
- **Removal:** once Ubuntu's HWE kernel is 7.1 or later, run the script again. It removes the
  extra driver so that the kernel's own one is used.

## Automatic updates and reboots

Nodes install Ubuntu's security and regular updates and Tailscale's packages daily, from 06:00 UTC
(`/etc/apt/apt.conf.d/52unattended-upgrades-local`). If an update needs a reboot, the node reboots
at 17:00 UTC, and `notify-reboot.sh` tells Home Assistant beforehand.

- **See or cancel a scheduled reboot:** `cat /run/systemd/shutdown/scheduled`, `sudo shutdown -c`.
  A cancelled reboot is scheduled again at the next day's update run.
- **Logs:** `journalctl -u apt-daily-upgrade` on the node.

The notification needs this automation in Home Assistant (Settings > Automations > Create > Edit in
YAML). The webhook ID is no secret: `local_only` and the gateway keep it off the internet.

```yaml
alias: Node reboot notification
triggers:
  - trigger: webhook
    webhook_id: node-reboot-scheduled
    allowed_methods: [POST]
    local_only: true
actions:
  - action: notify.mobile_app_potato
    data:
      title: "{{ trigger.json.host }} will reboot"
      message: >-
        At {{ trigger.json.at | timestamp_custom('%-I:%M %p on %A') }}, to finish installing
        {{ trigger.json.packages or 'updates' }}.
mode: queued
```

## Calico

MicroK8s installs Calico once and never upgrades it. The versions that this homelab runs are in
`provisioning/calico`: each directory is Calico's own manifest, pinned to a commit, plus the changes
in `microk8s/` (the snap's paths, VXLAN without BIRD, and the node's Kubernetes address instead of
the first one found). They are outside `kube/platform` on purpose. Argo CD would apply them on
merge, and it needs the pod network itself.

| Directory | Use | Tested by Calico with Kubernetes |
| --- | --- | --- |
| `v3.33.1` | target | 1.35, 1.36, 1.37 |
| `v3.32.4` | step on the way | 1.34, 1.35, 1.36 |
| `v3.29.3` | what MicroK8s installs; for going back | |

Going straight from v3.29 to v3.33 is not supported:
[v3.33](https://docs.tigera.io/calico/latest/operations/upgrading/kubernetes-upgrade) takes upgrades
from the two releases before it, [v3.32](https://docs.tigera.io/calico/3.32/operations/upgrading/kubernetes-upgrade)
from v3.15 or later. Don't stay on v3.32.4: it isn't tested with Kubernetes 1.37.

The upgrade and both ways back were rehearsed on 2026-12-16 in a local one-node `kind` cluster with
Kubernetes 1.37.0 and MicroK8s's paths. Each step took about 15 seconds, and no request or open
connection between running pods failed. It didn't cover the node's own kernel and snap, Tailscale,
or amd64.

### Before the upgrade

Each step restarts `calico-node`. Running pods normally keep their connections, as they do when
`calico-cni-token-refresh` restarts it twice a day, but no pod can start or stop until it is back.
If something goes wrong, every pod on the node loses its network. Home Assistant and the hotspot
gateway use the host's network, but are still reached through Tailscale pods.

Stay clear of 00:00 and 12:00 UTC, when that CronJob runs. `kubectl` talks to the node directly, so
it keeps working without the pod network.

1. Everything should be healthy, and these should list no policies:

```bash
kubectl get nodes,pods -A
kubectl get adminnetworkpolicies.policy.networking.k8s.io
```

2. Render all three versions, so that going back doesn't depend on GitHub:

```bash
cd provisioning/calico
mkdir -p rendered
for v in v3.29.3 v3.32.4 v3.33.1; do kubectl kustomize $v > rendered/$v.yaml; done
```

3. Save Calico's own data:

```bash
for r in $(kubectl get crd -o name | grep crd.projectcalico.org | cut -d/ -f2); do
  echo "---"; kubectl get "$r" -A -o yaml
done > rendered/calico-data.yaml
```

4. On the node, back up the cluster's database and fetch the images. Neither interrupts anything:

```bash
cd ~ && sudo microk8s dbctl backup -o before-calico
for i in node:v3.32.4 cni:v3.32.4 kube-controllers:v3.32.4 \
  node:v3.33.1 calico:v3.33.1 third-party-cni-plugins:v3.33.1; do
  sudo microk8s ctr image pull "quay.io/calico/$i"
done
```

### Upgrade

1. Look at the changes, then apply v3.32.4:

```bash
kubectl diff -f rendered/v3.32.4.yaml | less
kubectl apply -f rendered/v3.32.4.yaml
kubectl -n kube-system rollout status daemonset/calico-node --timeout=5m
kubectl -n kube-system rollout status deployment/calico-kube-controllers --timeout=5m
```

2. Go through [Verify](#verify). Only continue if all of it passes.
3. Do the same with `rendered/v3.33.1.yaml`, and verify again.
4. Replace MicroK8s's own copy of the manifest. MicroK8s applies that file again if its `cni-loaded`
   lock file is missing, which would put v3.29.3 back. Copy `rendered/v3.33.1.yaml` to the node, then
   run there:

```bash
sudo cp v3.33.1.yaml /var/snap/microk8s/current/args/cni-network/cni.yaml
ls /var/snap/microk8s/current/var/lock/cni-loaded
```

Use plain `kubectl apply`, not `--server-side` as in Calico's guide. The existing objects were made
with plain apply, as MicroK8s does, so that is what removes the old fields cleanly. Calico's CRDs
are small enough for it.

### Verify

1. The version, and the node's address, which should be its LAN address:

```bash
kubectl get clusterinformations.crd.projectcalico.org default -o jsonpath='{.spec.calicoVersion}{"\n"}'
kubectl get nodes -o jsonpath='{.items[*].metadata.annotations.projectcalico\.org/IPv4Address}{"\n"}'
kubectl -n kube-system get daemonset calico-node -o yaml | grep -A1 'name: IP_AUTODETECTION_METHOD'
```

   `calico-node` should use `kubernetes-internal-ip`. The init containers may still show
   `interface=enp2s0` from an earlier `kubectl set env`; they ignore it.

2. A new pod gets an address, DNS, other pods and the internet, and network policies still apply:

```bash
kubectl run calico-test --restart=Never --image=busybox:1.37 -- sh -c '
  nslookup kubernetes.default.svc.cluster.local >/dev/null && echo "dns ok"
  wget -qO- -T 5 http://whoami.homelab.svc.cluster.local >/dev/null && echo "pods ok"
  wget -qO- -T 5 http://example.com >/dev/null && echo "internet ok"
  nc -w 5 argocd-redis.argocd.svc.cluster.local 6379 </dev/null && echo "POLICY NOT APPLIED" || echo "policy ok"'
kubectl wait pod/calico-test --for=jsonpath='{.status.phase}'=Succeeded --timeout=2m
kubectl logs calico-test
kubectl delete pod calico-test
```

   All four lines should end in `ok`.

3. Existing pods still work: nothing is restarting, the Argo CD applications are healthy, and Home
   Assistant opens through Tailscale.

```bash
kubectl get pods -A
kubectl -n argocd get applications
kubectl -n kube-system logs daemonset/calico-node -c calico-node | grep -E 'ERROR|FATAL|PANIC'
```

   In v3.33.1, `calico-kube-controllers` logs `mkdir /status: permission denied`. That is harmless:
   its health checks no longer use that file.

4. The token refresh job still works. This restarts `calico-node` once more. The job downloads its
   image from Docker Hub every time, so a timeout here can also mean a problem with DNS or Docker Hub:

```bash
kubectl -n kube-system create job calico-token-test --from=cronjob/calico-cni-token-refresh
kubectl -n kube-system wait job/calico-token-test --for=condition=complete --timeout=2m
kubectl -n kube-system rollout status daemonset/calico-node --timeout=5m
kubectl -n kube-system delete job calico-token-test
```

### Go back

Go back if `calico-node` isn't ready after 5 minutes, or a check fails and the logs don't show an
easy fix. Calico doesn't document downgrades, so this is a best effort. From v3.33.1, try v3.32.4
first if that one passed its checks. Otherwise go to v3.29.3:

```bash
kubectl apply -f rendered/v3.29.3.yaml
kubectl -n kube-system rollout status daemonset/calico-node --timeout=5m
kubectl -n kube-system rollout status deployment/calico-kube-controllers --timeout=5m
```

Then verify as above, and put the same version in MicroK8s's `cni.yaml` if you had replaced it. The
CRDs that v3.32 added stay behind and do no harm. If pods still have no network, reboot the node.
Restoring the database backup with `microk8s dbctl restore` is the last resort: it also undoes
every other change since.

For this to work, leave the `adminnetworkpolicies.policy.networking.k8s.io` CRD in place. v3.29.3
needs it, later versions don't.

### Is the token refresh job still needed?

Probably not. `calico-node` itself renews the CNI plugin's token 6 to 12 hours after it starts, in
v3.29.3 and in v3.33.1, and MicroK8s restarts it after a snap refresh. In the rehearsal, v3.33.1
did renew it without a restart, with the interval shortened to a minute. But the job restarts it every
12 hours, so it hasn't been seen to work on the node itself. To check, run this shortly
before 00:00 or 12:00 UTC, when `calico-node` has been up for nearly 12 hours:

```bash
kubectl -n kube-system logs daemonset/calico-node -c calico-node | grep 'Wrote updated CNI kubeconfig'
```

The first line is from the start. A second one, hours later, means that the renewal works, and
`kube/platform/calico/cni-token-refresh.yaml` can be deleted.

### Later versions

Add a directory like `v3.33.1` with the new commit, and check which releases its upgrade guide
accepts. Compare the init containers and probes with upstream's: their order and commands change
between releases. A node that is installed from scratch starts with MicroK8s's version and needs
the same upgrade.

## LAN addresses for pods (Multus)

Pods that need to be on the LAN itself get a second interface there, with an address and MAC of
their own, through [Multus](../../kube/platform/multus/multus.yaml) and the `lan` network in
[lan.yaml](../../kube/platform/multus/lan.yaml). That file also lists the reserved addresses,
192.168.1.200 to .205, and which pod has each. They are static, so UniFi's DHCP pool must not
hand them out: in UniFi Network, keep the LAN network's DHCP range clear of them.

Home Assistant has 192.168.1.200. If Multus isn't running yet when its pod starts, the pod comes
up without the LAN interface. Check, and restart it once Multus is up:

```bash
kubectl -n kube-system rollout status daemonset/kube-multus-ds
kubectl -n home-assistant exec deploy/home-assistant -- ip -4 addr show net1
kubectl -n home-assistant rollout restart deployment/home-assistant
```

Home Assistant's Bluetooth comes from an ESPHome Bluetooth proxy (an ESP32 on the LAN), which it
discovers on its own: the kernel only allows Bluetooth sockets in the node's own network namespace,
so it can't use the node's adapter from its pod. Delete the old Bluetooth integration entry for
the node's adapter.

## Cleanup

1. Remove unused or expired records:

```bash
uv run python scripts/expire_stale_records.py --database-url sqlite:///./data/provisioning.db
```

2. Delete old machines from the Tailscale admin console if they are no longer needed.
3. Rotate any downstream secret material returned by `secret-api` if the machine is discarded.

## Troubleshooting

- `GET /seed/<token>/user-data` returns `410`: the seed record expired. Create a new one.
- The machine sits in `NeedsMachineAuth`: approve the device in Tailscale.
- `bootstrap.sh` keeps receiving `425`: the record exists, but approval is still false.
- `bootstrap.sh` receives `403`: either the caller lacked the bootstrap Serve capability, lacked `tag:bootstrap` in whois fallback, or the caller identity did not match the provisioning record.
- The machine cannot reach `secret-api`: verify the ACL policy allows `tag:bootstrap` to reach only `secret-api:443` and that the secret API is actually exposed on Tailscale.
