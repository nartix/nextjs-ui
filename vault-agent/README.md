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

### JWT login

Each run signs a **120-second JWT** and exchanges it for a Vault token with a
lifetime of at most five minutes. Configure a dedicated JWT auth mount that
trusts the job's public key. Keep the private key with `rotate.py` as
`jwt-signing.pem`, outside the checkout in a mode-`0700` directory. Generate
the key as the job user with mode `0600`:

```sh
(
  set -euC
  umask 077
  openssl genpkey -algorithm RSA -pkeyopt rsa_keygen_bits:3072 > jwt-signing.pem
  openssl pkey -in jwt-signing.pem -pubout > jwt-signing.pub.pem
)
```

As a Vault operator, install the [policy template](rotation/secretid-rotator.hcl)
after substituting the AppRole name. Configure the JWT mount and role to match
the cron settings below. This example grants access only to the designated
AppRole's SecretID endpoints and binds the resulting tokens to Vault's loopback
interface:

```sh
sed 's/NEXTJS_APPROLE/nextjs-production/g' vault-agent/rotation/secretid-rotator.hcl |
  vault policy write nextjs-rotation -
vault auth enable -path=nextjs-rotator-auth jwt
vault write auth/nextjs-rotator-auth/config \
  jwt_validation_pubkeys=@/absolute/path/to/rotation/jwt-signing.pub.pem \
  jwt_supported_algs=RS256 bound_issuer=local-nextjs-rotation
vault write auth/nextjs-rotator-auth/role/secretid-rotator \
  role_type=jwt user_claim=sub bound_subject=secretid-rotator \
  bound_audiences=nextjs-secretid-rotation token_policies=nextjs-rotation \
  token_no_default_policy=true token_bound_cidrs=127.0.0.1/32 \
  token_type=batch token_ttl=5m token_max_ttl=5m token_explicit_max_ttl=5m \
  clock_skew_leeway=10s expiration_leeway=-1 not_before_leeway=-1
```

The job requires Python 3.11+, OpenSSL, Docker, and curl. Set the numeric
UID:GID if the credential files are owned by a user other than `1000:1000`.

```cron
NEXTJS_VAULT_APPROLE=nextjs-production
NEXTJS_VAULT_APP_POLICY=nextjs-app
NEXTJS_VAULT_CREDENTIAL_DIR=/absolute/path/to/approle-files
NEXTJS_VAULT_CREDENTIAL_OWNER=1000:1000
NEXTJS_PUBLIC_HEALTH_URL=https://example.com/en
NEXTJS_ROTATOR_JWT_MOUNT=nextjs-rotator-auth
NEXTJS_ROTATOR_JWT_ROLE=secretid-rotator
NEXTJS_ROTATOR_JWT_ISSUER=local-nextjs-rotation
NEXTJS_ROTATOR_JWT_AUDIENCE=nextjs-secretid-rotation
NEXTJS_ROTATOR_POLICY=nextjs-rotation
0 3 * * * /usr/bin/python3 /absolute/path/to/rotation/rotate.py
```

Use `--force` to verify a live rotation and Agent restart. Check syslog for
`nextjs-secretid-rotation`. After verifying a migration from a stored issuer
token, revoke the old token and remove its file. If the signing key is lost
or exposed, generate a replacement and update the public key in Vault.
