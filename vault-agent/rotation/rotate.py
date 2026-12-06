#!/usr/bin/python3
import argparse
import base64
import datetime
import fcntl
import json
import os
from pathlib import Path
from urllib.parse import urlsplit
import re
import stat
import subprocess
import syslog
import tempfile
import time
import uuid

HOME = Path(__file__).resolve().parent
PENDING = HOME / "pending.json"
AGENT = "nextjs-ui-vault-agent"
IMAGE = "hashicorp/vault:1.21.4"
ROLE_FILE = "role-id.token"
SECRET_FILE = "secret-id.token"
AGENT_SECRET = "/run/secrets/vault-secret-id"

FILES = """
set -eu
cd /credentials
case "$1" in role-id.token|secret-id.token) ;; *) exit 1 ;; esac
test -f "$1"
test ! -L "$1"
if [ "$2" = read ]; then
  cat "$1"
else
  umask 077
  file=$(mktemp .rotation.XXXXXX)
  trap 'rm -f -- "$file"' EXIT
  IFS= read -r value
  test -n "$value"
  printf '%s' "$value" > "$file"
  mv -f -- "$file" "$1"
fi
"""

VAULT = """
set -eu
IFS= read -r VAULT_TOKEN
export VAULT_TOKEN VAULT_ADDR=http://127.0.0.1:8200
exec vault "$@"
"""


class RotationError(Exception):
    pass


def run(args, data=None, timeout=30):
    return subprocess.run(args, input=data, capture_output=True, text=True, timeout=timeout)


def log(message, level=syslog.LOG_INFO):
    syslog.syslog(level, message)
    print(message, flush=True)


def vault(args, token, payload=None, missing=False, parse=True):
    data = token + "\n" + (json.dumps(payload) if payload is not None else "")
    proc = run(["docker", "exec", "-i", "vault", "sh", "-c", VAULT, "vault", *args], data)
    if proc.returncode:
        code = re.search(r"Code: (\d{3})", proc.stderr)
        if missing and code and code.group(1) == "404":
            return {}
        raise RotationError(f"Vault operation {args[0]} failed (HTTP {code.group(1) if code else 'unknown'})")
    return json.loads(proc.stdout) if parse and proc.stdout.strip() else {}


def write_vault(path, token, payload, missing=False):
    return vault(["write", "-format=json", path, "-"], token, payload, missing)


def credential_file(name, value=None):
    source = Path(os.environ["NEXTJS_VAULT_CREDENTIAL_DIR"])
    owner = os.environ.get("NEXTJS_VAULT_CREDENTIAL_OWNER", "1000:1000")
    if not source.is_absolute() or not re.fullmatch(r"\d+:\d+", owner):
        raise RotationError("Set an absolute credential directory and numeric UID:GID")
    action = "read" if value is None else "write"
    proc = run(
        ["docker", "run", "--rm", "-i", "--network", "none", "--read-only",
         "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
         "--user", owner, "--mount", f"type=bind,src={source},dst=/credentials",
         "--entrypoint", "/bin/sh", IMAGE, "-c", FILES, "credential-file", name, action],
        None if value is None else value + "\n",
    )
    if proc.returncode:
        raise RotationError(f"Could not {action} the protected AppRole file")
    return proc.stdout.strip()


def secret_id(value):
    return str(uuid.UUID(value.strip()))


def save_pending(old, new):
    with tempfile.NamedTemporaryFile(mode="w", dir=HOME, prefix=".pending-", delete=False) as handle:
        staged = Path(handle.name)
        try:
            json.dump({"old": old, "new": new}, handle)
            handle.flush()
            os.fsync(handle.fileno())
            os.replace(staged, PENDING)
        finally:
            staged.unlink(missing_ok=True)


def needs_rotation(current, now):
    remaining = (datetime.datetime.fromisoformat(current["expiration_time"]) - now).total_seconds()
    return remaining <= 14 * 86400 or current["secret_id_num_uses"] <= 20


def probe_candidate(role_id, new, app_policy):
    auth = write_vault("auth/approle/login", "", {"role_id": role_id, "secret_id": new})["auth"]
    try:
        if set(auth["policies"]) != {"default", app_policy}:
            raise RotationError("Replacement AppRole login returned unexpected policies")
    finally:
        vault(["token", "revoke", "-self"], auth["client_token"], parse=False)


def start_agent(expected, public_url):
    if run(["docker", "restart", AGENT]).returncode:
        raise RotationError("Docker could not restart the Vault Agent")
    started = run(["docker", "inspect", "-f", "{{.State.StartedAt}}", AGENT])
    if started.returncode:
        raise RotationError("Could not determine the Vault Agent startup time")
    deadline = time.monotonic() + 35
    while time.monotonic() < deadline:
        ready = run(["docker", "inspect", "-f", "{{.State.Health.Status}}", AGENT])
        logs = run(["docker", "logs", "--since", started.stdout.strip(), AGENT])
        mounted = run(["docker", "exec", AGENT, "cat", AGENT_SECRET])
        if (
            ready.stdout.strip() == "healthy" and not logs.returncode
            and "authentication successful" in (logs.stdout + logs.stderr)
            and not mounted.returncode and mounted.stdout.strip() == expected
        ):
            http = run(["curl", "-fsSL", "--max-time", "8", "-o", "/dev/null",
                        "-w", "%{http_code}", public_url])
            if http.returncode or http.stdout != "200":
                raise RotationError("Public site check did not return HTTP 200")
            return
        time.sleep(1)
    raise RotationError("Vault Agent did not authenticate with the installed SecretID")


def remove_secret(role, token, value):
    write_vault(role + "/secret-id/destroy", token, {"secret_id": value}, missing=True)


def jwt_part(value):
    return base64.urlsafe_b64encode(value).rstrip(b"=")


def issuer_token():
    mount = os.environ.get("NEXTJS_ROTATOR_JWT_MOUNT", "")
    role = os.environ.get("NEXTJS_ROTATOR_JWT_ROLE", "")
    issuer_name = os.environ.get("NEXTJS_ROTATOR_JWT_ISSUER", "")
    audience = os.environ.get("NEXTJS_ROTATOR_JWT_AUDIENCE", "")
    policy = os.environ.get("NEXTJS_ROTATOR_POLICY", "")
    if not all(re.fullmatch(r"[A-Za-z0-9_.-]+", value) for value in (mount, role, policy)):
        raise RotationError("Set the rotator JWT mount, login role, and policy names")
    if not issuer_name or not audience:
        raise RotationError("Set the rotator JWT issuer and audience")

    key = HOME / "jwt-signing.pem"
    try:
        attributes = key.lstat()
    except FileNotFoundError:
        raise RotationError("The rotator signing key is missing") from None
    if (
        not stat.S_ISREG(attributes.st_mode)
        or stat.S_IMODE(attributes.st_mode) != 0o600
        or attributes.st_uid != os.getuid()
    ):
        raise RotationError("The signing key must be a regular mode-0600 file owned by the job user")

    now = int(time.time())
    claims = {
        "iss": issuer_name, "aud": audience, "sub": role,
        "iat": now, "exp": now + 120, "jti": str(uuid.uuid4()),
    }
    parts = ({"alg": "RS256", "typ": "JWT"}, claims)
    message = b".".join(jwt_part(json.dumps(part, separators=(",", ":")).encode()) for part in parts)
    signature = subprocess.run(
        ["openssl", "dgst", "-sha256", "-sign", str(key)],
        input=message, capture_output=True, timeout=15,
    )
    if signature.returncode or not signature.stdout:
        raise RotationError("Could not sign the Vault login request")

    jwt = (message + b"." + jwt_part(signature.stdout)).decode("ascii")
    response = write_vault(f"auth/{mount}/login", "", {"role": role, "jwt": jwt})
    auth = response.get("auth") or {}
    if (
        set(auth.get("policies", ())) != {policy}
        or not 0 < auth.get("lease_duration", 0) <= 300
        or not auth.get("client_token")
    ):
        raise RotationError("Vault returned an unexpected rotator policy or lease")
    return auth["client_token"]


def rotate(force):
    role_name = os.environ.get("NEXTJS_VAULT_APPROLE", "")
    app_policy = os.environ.get("NEXTJS_VAULT_APP_POLICY", "")
    public_url = os.environ.get("NEXTJS_PUBLIC_HEALTH_URL", "")
    endpoint = urlsplit(public_url)
    if not all(re.fullmatch(r"[A-Za-z0-9_.-]+", value) for value in (role_name, app_policy)):
        raise RotationError("Set the AppRole name and application policy name")
    if endpoint.scheme != "https" or not endpoint.hostname or endpoint.username is not None:
        raise RotationError("Set an HTTPS health URL without credentials")
    role = "auth/approle/role/" + role_name
    issuer = issuer_token()
    current = secret_id(credential_file(SECRET_FILE))
    if PENDING.exists():
        pending = json.loads(PENDING.read_text())
        old, new = secret_id(pending["old"]), secret_id(pending["new"])
        if current not in (old, new):
            raise RotationError("The installed SecretID changed outside the pending rotation")
        candidate = write_vault(role + "/secret-id/lookup", issuer, {"secret_id": new}, missing=True)
        if not candidate.get("data"):
            PENDING.unlink()
    if not PENDING.exists():
        info = write_vault(role + "/secret-id/lookup", issuer, {"secret_id": current}, missing=True).get("data")
        if info and not force and not needs_rotation(info, datetime.datetime.now(datetime.UTC)):
            log("Next.js SecretID has sufficient time and logins left. No change needed.")
            return
        old = current
        generated = write_vault(role + "/secret-id", issuer, {"metadata": '{"rotation":"nextjs-cron"}'})
        new = secret_id(generated["data"]["secret_id"])
        save_pending(old, new)

    old_info = write_vault(role + "/secret-id/lookup", issuer, {"secret_id": old}, missing=True).get("data")
    try:
        if current == old:
            probe_candidate(secret_id(credential_file(ROLE_FILE)), new, app_policy)
            credential_file(SECRET_FILE, new)
        start_agent(new, public_url)
    except Exception:
        if old_info and secret_id(credential_file(SECRET_FILE)) != old:
            credential_file(SECRET_FILE, old)
            start_agent(old, public_url)
        if old_info:
            remove_secret(role, issuer, new)
            PENDING.unlink()
        raise

    remove_secret(role, issuer, old)
    PENDING.unlink()
    log("Next.js SecretID rotated. Vault Agent authenticated after restart and HTTPS returned 200.")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()
    os.umask(0o077)
    syslog.openlog("nextjs-secretid-rotation")
    with (HOME / "rotation.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        try:
            rotate(args.force)
        except RotationError as exc:
            log(str(exc), syslog.LOG_ERR)
            raise SystemExit(1) from None
        except Exception as exc:
            log(f"Rotation failed ({type(exc).__name__}); saved state will be retried.", syslog.LOG_ERR)
            raise SystemExit(1) from None


if __name__ == "__main__":
    main()
