"""Thin SSH/SFTP helper for the A100 cluster (feature C: Cosmos augmentation).

Reads credentials from ../.secrets/cluster.env (untracked) — no secrets in code.
    CLUSTER_HOST, CLUSTER_PORT, CLUSTER_USER   the login node
    CLUSTER_PASS                               password (leave out to log in with a key)
    CLUSTER_KEY_FILE                           private key file (optional)
    CLUSTER_KNOWN_HOSTS                        a known_hosts file to use besides
                                               ~/.ssh/known_hosts (optional)

The server has to be known already. Its host key is looked up in ~/.ssh/known_hosts
(and CLUSTER_KNOWN_HOSTS); a server that is not listed, or that presents a different
key, is refused before any password is sent. To add the cluster, connect to it once
by hand (`ssh -p PORT USER@HOST`) and compare the fingerprint ssh shows with the one
the cluster's administrators publish.

Usage:
    python cosmos_augmentation/cluster.py "<remote command>"     # run + print
    from cluster import run, put, get                            # programmatic
"""
import os, sys, paramiko

_SECRET = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".secrets", "cluster.env")


class HostKeyError(RuntimeError):
    """The server's identity could not be confirmed; nothing was sent to it."""


def load_env(path=_SECRET):
    env = {}
    for line in open(path):
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            env[k] = v.strip().strip("'\"")
    return env


def client():
    e = load_env()
    host, port, user = e["CLUSTER_HOST"], int(e.get("CLUSTER_PORT") or 22), e["CLUSTER_USER"]
    c = paramiko.SSHClient()
    # Never AutoAddPolicy: it accepts whichever host answers, and the password follows.
    c.load_system_host_keys()
    if e.get("CLUSTER_KNOWN_HOSTS"):
        c.load_host_keys(os.path.expanduser(e["CLUSTER_KNOWN_HOSTS"]))
    c.set_missing_host_key_policy(paramiko.RejectPolicy())
    key_file = os.path.expanduser(e["CLUSTER_KEY_FILE"]) if e.get("CLUSTER_KEY_FILE") else None
    try:
        c.connect(host, port=port, username=user, password=e.get("CLUSTER_PASS") or None,
                  key_filename=key_file, timeout=25, banner_timeout=25, auth_timeout=25)
    except paramiko.BadHostKeyException as exc:
        c.close()
        raise HostKeyError(
            f"{host}:{port} presented a host key that differs from the one on record. "
            f"Nothing was sent. If the cluster's key really changed, confirm the new "
            f"fingerprint with its administrators and replace the known_hosts entry.") from exc
    except paramiko.SSHException as exc:
        c.close()
        if "not found in known_hosts" not in str(exc):
            raise
        raise HostKeyError(
            f"the host key of {host}:{port} is not in ~/.ssh/known_hosts"
            + (" or CLUSTER_KNOWN_HOSTS" if e.get("CLUSTER_KNOWN_HOSTS") else "")
            + f". Nothing was sent. Connect once by hand (ssh -p {port} {user}@{host}), check "
              f"the fingerprint against the one the cluster's administrators publish, "
              f"then run this again.") from exc
    return c


def run(cmd, timeout=180):
    c = client()
    try:
        _, o, er = c.exec_command(cmd, timeout=timeout)
        return o.read().decode("utf-8", "replace"), er.read().decode("utf-8", "replace")
    finally:
        c.close()


def put(local, remote):
    c = client()
    try:
        s = c.open_sftp(); s.put(local, remote); s.close()
    finally:
        c.close()


def get(remote, local):
    c = client()
    try:
        s = c.open_sftp(); s.get(remote, local); s.close()
    finally:
        c.close()


if __name__ == "__main__":
    out, err = run(sys.argv[1] if len(sys.argv) > 1 else "hostname")
    sys.stdout.write(out)
    if err.strip():
        sys.stderr.write("\n[stderr]\n" + err)
