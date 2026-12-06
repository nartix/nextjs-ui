path "auth/approle/role/NEXTJS_APPROLE/secret-id" {
  capabilities = ["update"]
}

path "auth/approle/role/NEXTJS_APPROLE/secret-id/lookup" {
  capabilities = ["update"]
}

path "auth/approle/role/NEXTJS_APPROLE/secret-id/destroy" {
  capabilities = ["update"]
}
