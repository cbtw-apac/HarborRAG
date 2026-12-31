# shellcheck shell=sh
# Creates or refreshes harborrag-mcp, the RustFS user of the MCP server, and attaches
# harborrag-mcp-read, a policy that reads the harborrag-artifacts bucket only.
# 'scripts/deployment/dev.sh mcp-access' runs it in the rustfs-cli container with the policy
# document on stdin and the user's secret key in RUSTFS_MCP_PASSWORD. rc reads both logins
# from the environment, never from its arguments. Every step is safe to repeat.
set -eu

# rc takes the root login as a URL, so jq encodes characters such as @ and / first.
RC_HOST_harborrag="$(jq -rn '"http://\(env.RUSTFS_ROOT_USER | @uri):\(env.RUSTFS_ROOT_PASSWORD | @uri)@rustfs:9000"')"
export RC_HOST_harborrag

rc --quiet admin policy create harborrag harborrag-mcp-read /dev/stdin
rc --quiet admin user add harborrag harborrag-mcp --secret-from-env RUSTFS_MCP_PASSWORD
rc --quiet admin policy attach harborrag harborrag-mcp-read --user harborrag-mcp
