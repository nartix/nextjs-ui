# Vault Agent Docker Compose

Vault Agent authenticates with AppRole and renders runtime variables into a
shared tmpfs volume. Next.js reads `/vault/secrets/app.env` before starting.
Only Vault Agent mounts the AppRole credentials.

## AppRole credentials

Set `VAULT_ADDR` in the environment or in the local Compose `.env` file.
Provision an AppRole that issues renewable tokens with the default policy and
an application policy scoped to the app's secrets. Create a SecretID for the
role and install the two credential files
with mode `0600`. By default Compose reads `vault-agent/role-id.token` and
`vault-agent/secret-id.token`. Git and the Docker build context exclude these
files. Set `VAULT_ROLE_ID_FILE` and `VAULT_SECRET_ID_FILE` to use other paths.

For a new deployment, the following writes credentials to a new directory.
Set `APPROLE` to the name provisioned by your Vault operator:

```sh
(
  set -eu
  umask 077
  credential_dir=/absolute/path/to/new-approle-files
  mkdir -m 700 "$credential_dir"
  vault read -field=role_id "auth/approle/role/$APPROLE/role-id" \
    > "$credential_dir/role-id.token"
  vault write -force -field=secret_id "auth/approle/role/$APPROLE/secret-id" \
    > "$credential_dir/secret-id.token"
)
```

Point the Compose file overrides at those paths after both commands succeed.

```sh
docker compose -f docker-compose.prod.yml build
docker compose -f docker-compose.prod.yml up -d
```

The app binds to `127.0.0.1:13000` by default. Set `NEXTJS_UI_PORT` to
override the port. When migrating an existing deployment, recreate the Agent
to apply the updated mounts:

```sh
docker compose -f docker-compose.prod.yml up -d --no-deps --no-build vault-agent
docker compose -f docker-compose.prod.yml logs --tail=50 vault-agent
curl --fail http://127.0.0.1:13000/en -o /dev/null
```

Check for a successful Vault login before retiring the previous credential.

## Scheduled SecretID rotation

The [rotation script](rotation/rotate.py) supports the Compose deployment on a
Docker host with a local Vault container named `vault`. It checks remaining
SecretID lifetime and uses, tests a replacement, and restarts Vault Agent.
After the Agent authenticates and the HTTPS check passes, the job retires the
previous SecretID. Give the application's SecretIDs more than 14 days and 20
logins at issuance so they start above the rotation thresholds.

Create a dedicated rotation issuer using the
[policy template](rotation/secretid-rotator.hcl). Replace `NEXTJS_APPROLE` in
the policy with the AppRole's actual name before uploading it. Create a
renewable periodic issuer token with only that policy and restrict it to
Vault's loopback interface. The job renews the issuer lease each time it runs.
The policy grants access to the application's SecretID endpoints and to the
issuer's own lease.

Install `rotate.py` and the issuer token outside the checkout in a mode
`0700` directory. Store the issuer token as `issuer.token` with mode `0600`.
Use the deployment owner's numeric UID:GID if it differs from `1000:1000`.
The script requires Python 3.11+, Docker, and curl.

```cron
NEXTJS_VAULT_APPROLE=nextjs-production
NEXTJS_VAULT_APP_POLICY=nextjs-app
NEXTJS_VAULT_CREDENTIAL_DIR=/absolute/path/to/approle-files
NEXTJS_VAULT_CREDENTIAL_OWNER=1000:1000
NEXTJS_PUBLIC_HEALTH_URL=https://example.com/en
0 3 * * * /usr/bin/python3 /absolute/path/to/rotation/rotate.py
```

Use `--force` to verify a live rotation and Agent restart. Check syslog for
`nextjs-secretid-rotation`. If the issuer lease expires, issue a replacement
before resuming the job.
