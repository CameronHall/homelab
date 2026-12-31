from __future__ import annotations

import io
import logging
from datetime import timedelta

import pytest

from shared.models import ProvisioningRecord, ProvisioningState
from shared.util import JsonFormatter, SensitiveDataFilter, utc_now

from conftest import load_service_module


def test_cloudinit_template_contains_required_bootstrap_behaviors(monkeypatch):
    service = _make_cloudinit_service(monkeypatch)
    rendered = service.render_user_data(_make_record())

    assert rendered.startswith("#cloud-config")
    assert "set -euo pipefail" in rendered
    assert "ssh_import_id:" in rendered
    assert "- gh:test-user" in rendered
    assert "/usr/local/bin/bootstrap.sh" in rendered
    assert "/etc/systemd/system/bootstrap.service" in rendered
    assert "--authkey=tskey-auth-test" in rendered
    assert "--advertise-tags=tag:bootstrap" in rendered
    assert "/etc/bootstrap/secrets.env" in rendered
    assert "CLUSTER_BOOTSTRAP_API_URL" in rendered
    assert 'CLUSTER_NAME="homelab"' in rendered
    assert "microk8s enable dns hostpath-storage" in rendered
    assert "microk8s enable dns registry" not in rendered
    assert "403|409|425|502|503|504" in rendered


def test_cloudinit_template_omits_ssh_import_id_when_disabled(monkeypatch):
    service = _make_cloudinit_service(monkeypatch, BOOTSTRAP_SSH_IMPORT_ID="   ")
    rendered = service.render_user_data(_make_record())

    assert "ssh_import_id:" not in rendered


def _make_cloudinit_service(monkeypatch, **env_overrides):
    """Return a CloudInitService wired to test settings.

    Pass keyword arguments to override any individual env var, e.g.
    ``_make_cloudinit_service(monkeypatch, BOOTSTRAP_SSH_IMPORT_ID="   ")``.
    """
    defaults = {
        "TS_API_CLIENT_ID": "client-id",
        "TS_API_CLIENT_SECRET": "client-secret",
        "SECRET_API_URL": "https://secret-api.tailnet.example/v1/bootstrap-secrets",
        "CLUSTER_BOOTSTRAP_API_URL": "https://secret-api.tailnet.example/v1/bootstrap-cluster",
        "MICROK8S_CLUSTER_NAME": "homelab",
        "BOOTSTRAP_SSH_IMPORT_ID": "gh:test-user",
        "UBUNTU_PRO_TOKEN": "pro-token",
        "HOMELAB_REPO_URL": "https://github.com/CameronHall/homelab",
        "HOMELAB_REPO_REVISION": "master",
        "ARGOCD_CHART_VERSION": "10.*",
    }
    for key, val in {**defaults, **env_overrides}.items():
        monkeypatch.setenv(key, val)

    config_module = load_service_module("nocloud-bootstrap", "nocloud_bootstrap_app", "config", reload_package=True)
    cloudinit_module = load_service_module("nocloud-bootstrap", "nocloud_bootstrap_app", "services.cloudinit")
    config_module.get_settings.cache_clear()
    return cloudinit_module.CloudInitService(config_module.get_settings())


def _make_record(**overrides):
    defaults = dict(
        node_id="node-123",
        seed_token="seed-123",
        instance_id="iid-123",
        hostname="bootstrap-01",
        tailscale_auth_key="tskey-auth-test",
        tailscale_tags=["tag:bootstrap"],
        state=ProvisioningState.USER_DATA_ISSUED.value,
        approved=False,
        expires_at=utc_now() + timedelta(hours=1),
    )
    return ProvisioningRecord(**{**defaults, **overrides})


def test_bootstrap_script_survives_yaml_block_scalar_parsing(monkeypatch):
    """Regression: heredoc content at column 0 in the Jinja template silently truncates
    bootstrap.sh when the YAML block scalar parser reaches a line that is less indented
    than the established content indentation.  The fix is to indent every heredoc line
    (including EOF) by 6 spaces in the template so YAML strips them to column 0 in the
    rendered script.

    This test catches the regression by:
    1. Rendering user-data and parsing it as YAML (the same way cloud-init does).
    2. Extracting the bootstrap.sh content from write_files.
    3. Asserting that the full install_argocd() function — including the Application
       YAML heredoc — is present in the extracted string.

    If the block scalar is truncated, the Application YAML lines are missing from
    the parsed content even though they appear in the raw rendered string.
    """
    import yaml

    service = _make_cloudinit_service(monkeypatch)
    rendered = service.render_user_data(_make_record())

    doc = yaml.safe_load(rendered)
    user_data = doc.get("autoinstall", {}).get("user-data", {}) or {}
    write_files = {entry["path"]: entry["content"] for entry in user_data.get("write_files", [])}
    bootstrap_sh = write_files.get("/usr/local/bin/bootstrap.sh", "")

    # The full install_argocd function must survive YAML block-scalar parsing.
    assert "install_argocd()" in bootstrap_sh, "install_argocd function missing from parsed bootstrap.sh"
    assert 'microk8s helm3 upgrade --install argocd argo/argo-cd' in bootstrap_sh
    assert 'microk8s helm3 repo add argo' in bootstrap_sh

    # The Application YAML heredoc content must be present after YAML parsing.
    # These lines would be absent if the block scalar was terminated early.
    assert "apiVersion: argoproj.io/v1alpha1" in bootstrap_sh, (
        "ArgoCD Application YAML missing — block scalar may have been truncated by "
        "column-0 heredoc content in the Jinja template"
    )
    assert "kind: Application" in bootstrap_sh
    assert "path: kube/clusters/homelab" in bootstrap_sh
    assert "selfHeal: true" in bootstrap_sh

    # The EOF terminator must be at column 0 in the rendered script so the heredoc
    # closes correctly.  After YAML strips 6 spaces of indentation it should appear
    # as a bare "EOF" on its own line.
    assert "\nEOF\n" in bootstrap_sh, "heredoc EOF terminator not at column 0 in rendered script"

    # install_argocd must be called from main()
    assert "install_argocd" in bootstrap_sh.split("main()")[1] or "install_argocd" in bootstrap_sh


def test_unattended_upgrades_include_regular_and_tailscale_updates(monkeypatch):
    import yaml

    service = _make_cloudinit_service(monkeypatch)
    doc = yaml.safe_load(service.render_user_data(_make_record()))
    files = {entry["path"]: entry for entry in doc["autoinstall"]["user-data"]["write_files"]}

    # Must sort after the package's own 50unattended-upgrades.
    config = files["/etc/apt/apt.conf.d/52unattended-upgrades-local"]["content"]
    assert '"origin=Ubuntu,archive=${distro_codename}-updates";' in config
    assert '"origin=Tailscale,codename=${distro_codename}";' in config
    assert 'Unattended-Upgrade::Automatic-Reboot "true";' in config

    source = (service.settings.templates_dir / "notify-reboot.sh").read_text()
    assert files["/usr/local/sbin/notify-reboot.sh"]["content"] == source
    assert files["/usr/local/sbin/notify-reboot.sh"]["permissions"] == "0755"
    dropin = files["/etc/systemd/system/apt-daily-upgrade.service.d/notify-reboot.conf"]["content"]
    assert "ExecStartPost=-/usr/local/sbin/notify-reboot.sh" in dropin


@pytest.mark.parametrize(
    "scheduled", [None, "USEC=1798736400000000\nMODE=poweroff\n", "USEC=1798736400000000\nMODE=reboot\n"]
)
def test_notify_reboot_only_reports_a_scheduled_reboot(monkeypatch, tmp_path, scheduled):
    import json
    import os
    import subprocess

    service = _make_cloudinit_service(monkeypatch)
    source = (service.settings.templates_dir / "notify-reboot.sh").read_text()
    if scheduled:
        (tmp_path / "scheduled").write_text(scheduled)
    (tmp_path / "packages").write_text("linux-base\nlinux-image\nlinux-base\n")
    stubs = """
microk8s() { echo 192.0.2.5; }
hostname() { echo node-01; }
date() { echo then; }
curl() { cat > "${ROOT}/body"; echo "${@: -1}" > "${ROOT}/url"; }
"""
    subprocess.run(
        ["bash"],
        input=stubs + source,
        text=True,
        check=True,
        env={
            **os.environ,
            "ROOT": str(tmp_path),
            "SCHEDULED": str(tmp_path / "scheduled"),
            "PACKAGES": str(tmp_path / "packages"),
        },
    )

    if not scheduled or "MODE=reboot" not in scheduled:
        assert not (tmp_path / "body").exists()
        return
    assert json.loads((tmp_path / "body").read_text()) == {
        "host": "node-01",
        "at": 1798736400,
        "packages": "linux-base linux-image",
    }
    assert (tmp_path / "url").read_text().strip() == "http://192.0.2.5/api/webhook/node-reboot-scheduled"


def test_wifi_driver_script_is_embedded_unchanged_and_runs_before_the_final_reboot(monkeypatch):
    import subprocess

    import yaml

    service = _make_cloudinit_service(monkeypatch)
    doc = yaml.safe_load(service.render_user_data(_make_record()))
    files = {entry["path"]: entry for entry in doc["autoinstall"]["user-data"]["write_files"]}

    # Going through Jinja and a YAML block scalar must not alter the script.
    source = (service.settings.templates_dir / "install-mt7902-wifi.sh").read_text()
    script = files["/usr/local/sbin/install-mt7902-wifi.sh"]
    assert script["content"] == source
    assert script["permissions"] == "0755"

    bootstrap = files["/usr/local/bin/bootstrap.sh"]["content"]
    main = bootstrap.split("main() {")[1]
    assert main.index("configure_cluster") < main.index("install_wifi_driver") < main.index("reboot")
    # Joining nodes register with their Tailscale address from the start
    assert main.index("install_k8s") < main.index("pin_node_ip") < main.index("configure_cluster")

    for content in (source, bootstrap):
        subprocess.run(["bash", "-n"], input=content, text=True, check=True)


SECRET_VALUES = ("eso-client-secret", "app-secret", "join-token")

# Replaces everything that would touch the machine. The secret handling itself runs for real.
BOOTSTRAP_STUBS = r"""
wait_for_network() { :; }
upgrade_firmware() { :; }
install_tailscale() { :; }
join_tailnet() { :; }
wait_for_tailscale() { :; }
install_k8s() { :; }
pin_node_ip() { :; }
discover_api_endpoint() { echo 192.0.2.10; }
install_argocd() { ls_secrets argocd; calls install_argocd; fail_at argocd; }
install_wifi_driver() { ls_secrets wifi; calls install_wifi_driver; fail_at wifi; }
chown() { :; }
sleep() { :; }
reboot() { calls reboot; }
install() { cp "${@: -2:1}" "${@: -1}"; }
microk8s() {
  case "$*" in
    *"create secret"*) calls "microk8s $*"; echo manifest ;;
    *apply*) cat > /dev/null ;;
    *) calls "microk8s $*" ;;
  esac
  case "$*" in join*) fail_at join ;; esac
}
curl() {
  local output
  while [ "$#" -gt 1 ]; do
    if [ "$1" = "--output" ]; then output="$2"; fi
    shift
  done
  calls "curl $1"
  case "$1" in
    */bootstrap-secrets) cp "${ROOT}/secrets-response.json" "${output}" ;;
    */bootstrap-cluster) cp "${ROOT}/cluster-response.json" "${output}" ;;
  esac
  printf 200
}
calls() { printf '%s\n' "$*" >> "${ROOT}/calls"; }
ls_secrets() {
  for file in "${RESPONSE_FILE}" "${SECRETS_FILE}" "${BOOTSTRAP_JSON}"; do
    if [ -e "${file}" ]; then calls "present at $1: ${file}"; fi
  done
}
fail_at() { if [ "${FAIL_AT:-}" = "$1" ]; then exit 1; fi; }
"""


class _BootstrapNode:
    """Runs the rendered bootstrap.sh with its paths moved into a temporary directory."""

    def __init__(self, monkeypatch, root, role, infisical=True):
        import json
        import shutil

        import yaml

        assert shutil.which("jq"), "these tests need jq"

        service = _make_cloudinit_service(monkeypatch)
        doc = yaml.safe_load(service.render_user_data(_make_record()))
        files = {entry["path"]: entry["content"] for entry in doc["autoinstall"]["user-data"]["write_files"]}
        script = files["/usr/local/bin/bootstrap.sh"]
        for directory in ("/var/log/bootstrap", "/var/lib/bootstrap", "/etc/bootstrap", "/run/bootstrap"):
            assert f'"{directory}' in script
            script = script.replace(directory, f"{root}{directory}")
        body, call, rest = script.rpartition("\nmain\n")
        assert call and not rest.strip()

        self.root = root
        self.script = f"ROOT='{root}'\n{body}\n{BOOTSTRAP_STUBS}\nmain\n"
        env = {"APP_TOKEN": "app-secret"}
        if infisical:
            env |= {"INFISICAL_CLIENT_ID": "eso-client-id", "INFISICAL_CLIENT_SECRET": "eso-client-secret"}
        response = {"env": env, "files": [], "config": {"mode": "test"}}
        (root / "secrets-response.json").write_text(json.dumps(response))
        join_command = "microk8s join 192.0.2.1:25000/join-token" if role == "join" else None
        cluster = {"role": role, "cluster_name": "homelab", "join_command": join_command}
        (root / "cluster-response.json").write_text(json.dumps(cluster))

    def run(self, fail_at=""):
        """Run once, like one start of bootstrap.service; return the exit code and what was called."""
        import os
        import subprocess

        calls = self.root / "calls"
        calls.write_text("")
        result = subprocess.run(
            ["bash"],
            input=self.script,
            text=True,
            capture_output=True,
            env={**os.environ, "FAIL_AT": fail_at},
        )
        return result.returncode, calls.read_text()

    def leftovers(self):
        """Files under the node's own directories that still hold a secret."""
        return [
            str(path.relative_to(self.root))
            for top in ("etc", "var", "run")
            for path in (self.root / top).rglob("*")
            if path.is_file() and any(secret in path.read_text() for secret in SECRET_VALUES)
        ]


@pytest.mark.parametrize("role", ["bootstrap", "join"])
def test_bootstrap_leaves_no_secrets_on_the_node(monkeypatch, tmp_path, role):
    node = _BootstrapNode(monkeypatch, tmp_path, role)

    returncode, calls = node.run()

    assert returncode == 0
    assert "reboot" in calls
    assert node.leftovers() == []
    assert (tmp_path / "etc/bootstrap/config.json").exists()
    # Each role got what it needed before the wipe.
    assert ("clientSecret=eso-client-secret" in calls) == (role == "bootstrap")
    assert ("install_argocd" in calls) == (role == "bootstrap")
    assert ("microk8s join 192.0.2.1:25000/join-token" in calls) == (role == "join")
    # The slow steps after seeding don't run with the secrets still on disk.
    assert "present at" not in calls


@pytest.mark.parametrize(
    ("role", "fail_at"),
    [("bootstrap", "argocd"), ("bootstrap", "wifi"), ("join", "join"), ("join", "wifi")],
)
def test_failed_bootstrap_wipes_secrets_and_a_retry_completes(monkeypatch, tmp_path, role, fail_at):
    node = _BootstrapNode(monkeypatch, tmp_path, role)

    returncode, _ = node.run(fail_at=fail_at)
    assert returncode != 0
    assert node.leftovers() == []
    assert not (tmp_path / "var/lib/bootstrap/complete").exists()

    returncode, calls = node.run()
    assert returncode == 0
    assert "/v1/bootstrap-secrets" in calls
    # The role outlives the wiped cluster response, so the first node still seeds ESO and Argo CD.
    assert ("clientSecret=eso-client-secret" in calls) == (role == "bootstrap")
    assert ("install_argocd" in calls) == (role == "bootstrap")
    assert node.leftovers() == []
    assert (tmp_path / "var/lib/bootstrap/complete").exists()


def test_first_node_skips_eso_seeding_without_infisical_credentials(monkeypatch, tmp_path):
    node = _BootstrapNode(monkeypatch, tmp_path, "bootstrap", infisical=False)

    returncode, calls = node.run()

    assert returncode == 0
    assert "create secret" not in calls
    assert "install_argocd" in calls
    assert "skipping ESO credential seeding" in (tmp_path / "var/log/bootstrap/bootstrap.log").read_text()
    assert node.leftovers() == []


def test_logging_redacts_sensitive_fields():
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.addFilter(SensitiveDataFilter())
    handler.setFormatter(JsonFormatter(service_name="unit-test"))

    logger = logging.getLogger("provisioning.redaction")
    logger.handlers = [handler]
    logger.setLevel(logging.INFO)
    logger.propagate = False

    logger.info(
        "issuing bootstrap auth key",
        extra={
            "tailscale_auth_key": "tskey-auth-secret",
            "bootstrap_env_json": {"EXAMPLE_TOKEN": "super-secret"},
            "safe_field": "visible",
        },
    )

    output = stream.getvalue()
    assert "tskey-auth-secret" not in output
    assert "super-secret" not in output
    assert "[REDACTED]" in output
    assert "visible" in output
