"""Run MD-CLI commands on a lab router through the client1 container."""
import shlex
import shutil
import subprocess

from core.config import ROUTER_MAP, ROUTER_PASS, ROUTER_USER, SSH_TIMEOUT

_CLIENT = "clab-ibn-2node-client1"


def _find_docker():
    return shutil.which("docker") or "/Applications/Docker.app/Contents/Resources/bin/docker"


def _client_running():
    try:
        r = subprocess.run([_find_docker(), "inspect", _CLIENT], capture_output=True, timeout=3)
        return r.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def ssh_to_router(ip, cmds):
    """Return the router's output, or "" when it cannot be reached."""
    if not ROUTER_PASS or not _client_running():
        return ""
    ssh = (
        f"sshpass -p {shlex.quote(ROUTER_PASS)} ssh -T -o StrictHostKeyChecking=no "
        f"-o UserKnownHostsFile=/dev/null {shlex.quote(ROUTER_USER)}@{ip} << 'CMDS'\n{cmds}\nCMDS"
    )
    try:
        return subprocess.run(
            [_find_docker(), "exec", _CLIENT, "sh", "-c", ssh],
            capture_output=True, text=True, timeout=SSH_TIMEOUT,
        ).stdout
    except subprocess.TimeoutExpired:
        return ""
