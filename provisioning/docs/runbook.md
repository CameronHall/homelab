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

2. Confirm the payload landed:

```bash
sudo ls -l /etc/bootstrap
sudo stat /etc/bootstrap/secrets.env
sudo stat /etc/bootstrap/config.json
```

3. Confirm the database state:

```sql
SELECT node_id, state, approved, user_data_rendered_at, secrets_retrieved_at
FROM provisioning_records;
```

Expected end state:

- `approved = 1`
- `state = secrets_delivered`
- `secrets_retrieved_at` populated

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

### If the node's LAN address changes

Reserve the address in UniFi to avoid this. If it changes anyway, let microk8s reissue its
certificate once. This restarts all pods:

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
