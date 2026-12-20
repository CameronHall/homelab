#!/usr/bin/env bash
# Wi-Fi driver for the MediaTek MT7902 (PCI 14c3:7902), which Linux only supports from 7.1 on.
# Ubuntu 24.04 and 26.04 are still on 7.0, so this installs the release's HWE kernel plus the
# out-of-tree mt76 driver through DKMS, which rebuilds it for later kernels. Once the HWE kernel
# supports the card itself, running this again removes the extra driver. Does nothing on nodes
# without the card. Safe to run again, e.g. after changing MT76_COMMIT. Needs a reboot after.
#
# cloud-init renders this file through Jinja: avoid a brace followed by #, % or another brace.
set -euo pipefail

MT76_REPO="https://github.com/morrownr/mt76.git"
MT76_COMMIT="989f95daf6c4d8ccfe1745c423fe26b1859a8202"
SRC="/usr/src/mt76-1.0"    # name and version from the driver's dkms.conf

has_card() {
  local dev
  for dev in /sys/bus/pci/devices/*; do
    if [ "$(cat "${dev}/vendor" "${dev}/device" 2>/dev/null | xargs)" = "0x14c3 0x7902" ]; then
      return 0
    fi
  done
  return 1
}

if ! has_card; then
  echo "no MT7902 in this machine; nothing to do"
  exit 0
fi

# The card is for the UniFi hotspot gateway. Ubuntu 26.04's fallback config runs DHCP on every
# interface, which would give the node itself a default route through the phone.
install -d /etc/systemd/network
printf '[Match]\nType=wlan\n\n[Link]\nUnmanaged=yes\n' > /etc/systemd/network/05-unmanaged-wifi.network

# The gateway gets a LAN address of its own, so that UniFi doesn't show the node and the U5G Max
# as one client. It is a macvlan interface on the wired link, with the gateway's DEVICE_MAC from
# kube/apps/unifi-hotspot-gateway/deployment.yaml (change both together), and its address comes
# from DHCP: reserve it in UniFi. Its default route has a higher metric than the wired one, so the
# node's own traffic stays where it was. That includes the GRE packets, which leave through the
# wired link with the gateway's address as source: hence the ARP settings, so that each address
# keeps its own MAC.
UHG_LAN_MAC="02:e1:43:e0:0f:35"
lan="$(ip -4 route show default | grep -v 'dev uhg-lan' | awk '{ for (i = 1; i < NF; i++) if ($i == "dev") { print $(i + 1); exit } }')"
lan_network="$(networkctl status "${lan:-none}" 2>/dev/null | awk '$1 == "Network" && $2 == "File:" { print $3 }')"
if [ -z "${lan}" ] || [ ! -f "${lan_network}" ]; then
  echo "WARNING: no wired interface managed by systemd-networkd; the gateway shares the node's address"
else
  printf '[NetDev]\nName=uhg-lan\nKind=macvlan\nMACAddress=%s\n\n[MACVLAN]\nMode=bridge\n' "${UHG_LAN_MAC}" \
    > /etc/systemd/network/05-uhg-lan.netdev
  # A drop-in, as netplan writes the wired link's own file and doesn't know macvlan
  install -d "/etc/systemd/network/$(basename "${lan_network}").d"
  printf '[Network]\nMACVLAN=uhg-lan\n' > "/etc/systemd/network/$(basename "${lan_network}").d/uhg-lan.conf"
  cat > /etc/systemd/network/05-uhg-lan.network <<'EOF'
[Match]
Name=uhg-lan

[Network]
DHCP=ipv4
LinkLocalAddressing=no
IPv6AcceptRA=no

[DHCPv4]
ClientIdentifier=mac
Hostname=U5G-Max
RouteMetric=2048
UseDNS=no
UseDomains=no
UseNTP=no
EOF
  # Only the interface that has an address answers ARP for it, and the wired link asks with its own
  cat > /etc/sysctl.d/60-uhg-lan.conf <<EOF
net.ipv4.conf.${lan}.arp_ignore = 1
net.ipv4.conf.${lan}.arp_announce = 2
net.ipv4.conf.uhg-lan.arp_ignore = 1
net.ipv4.conf.uhg-lan.arp_announce = 2
# Replies from UniFi arrive on uhg-lan while the route back is the wired link
net.ipv4.conf.uhg-lan.rp_filter = 2
EOF
  echo "gateway interface uhg-lan (${UHG_LAN_MAC}) on ${lan}: comes up after the reboot"
fi

# Joining a hotspot gives the node another IP address, as does uhg-lan. microk8s would reissue its
# certificates and restart every pod, the gateway included, and Calico could pick such an address
# for the pod network.
if command -v microk8s >/dev/null; then
  touch /var/snap/microk8s/current/var/lock/no-cert-reissue
  microk8s kubectl -n kube-system set env daemonset/calico-node -c calico-node \
    IP_AUTODETECTION_METHOD=kubernetes-internal-ip || echo "WARNING: could not configure Calico"
fi

export DEBIAN_FRONTEND=noninteractive
hwe="generic-hwe-$(. /etc/os-release && echo "${VERSION_ID}")"
apt-get -o DPkg::Lock::Timeout=600 update -q
apt-get -o DPkg::Lock::Timeout=600 install -y -q "linux-${hwe}" dkms build-essential git iw

# The kernel that package just installed, which is the one the next boot uses
kver="$(dpkg-query -W -f='${Depends}' "linux-image-${hwe}" | grep -oE 'linux-image-[0-9][^ ,]*' | head -n1)"
kver="${kver#linux-image-}"

# Start clean: an earlier version of the driver, and its blacklist of the kernel's own one
if dkms status mt76/1.0 | grep mt76 >/dev/null; then
  dkms remove mt76/1.0 --all
fi
rm -rf "${SRC}" /etc/modprobe.d/mt76_git.conf

if modinfo -k "${kver}" -F alias mt7921e 2>/dev/null | grep -i 'v000014C3d00007902' >/dev/null; then
  echo "kernel ${kver} supports the MT7902 itself; no extra driver needed"
  exit 0
fi

echo "building the driver for kernel ${kver}"
git init -q "${SRC}"
git -C "${SRC}" fetch -q --depth 1 "${MT76_REPO}" "${MT76_COMMIT}"
git -C "${SRC}" checkout -q FETCH_HEAD

# The rest is what the driver's own install-driver.sh does, except that it can only target the
# running kernel: firmware, module options (incl. the blacklist of the stock mt76), DKMS.
install -D -m 0644 -t /lib/firmware/mediatek "${SRC}"/firmware/*MT7902*.bin
install -m 0644 "${SRC}/mt76_git.conf" /etc/modprobe.d/mt76_git.conf
dkms install mt76/1.0 -k "${kver}"

modinfo -k "${kver}" -F filename mt7921e_git
# DKMS signs the driver with this key; Secure Boot only loads it once the key is enrolled
MOK="/var/lib/shim-signed/mok/MOK.der"
if mokutil --sb-state 2>/dev/null | grep enabled >/dev/null \
  && ! mokutil --test-key "${MOK}" 2>/dev/null | grep "already enrolled" >/dev/null; then
  echo "WARNING: Secure Boot is on and the driver's signing key isn't enrolled, so the driver" \
    "won't load. Run 'mokutil --import ${MOK}', reboot, and choose Enroll MOK on the console"
fi
echo "driver installed; reboot to use it"
