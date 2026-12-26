#!/usr/bin/env bash
set -euo pipefail

DOMAIN="${1:?Usage: setup-dns.sh <domain> [cname_target]}"
CNAME_TARGET="${2:-${GITHUB_PAGES_TARGET:-sidequery.github.io}}"

# Get Cloudflare credentials
if [ -z "${CLOUDFLARE_API_TOKEN:-}" ]; then
  echo "Error: CLOUDFLARE_API_TOKEN environment variable not set" >&2
  echo "Get your API token from: https://dash.cloudflare.com/profile/api-tokens" >&2
  exit 1
fi

case "$CLOUDFLARE_API_TOKEN" in
  *$'\n'*|*$'\r'*)
    echo "Error: CLOUDFLARE_API_TOKEN must not contain newlines" >&2
    exit 1
    ;;
esac

# Pass auth headers via curl -K - on stdin so the API token never appears in argv.
cf_curl() {
  local escaped_token
  escaped_token=${CLOUDFLARE_API_TOKEN//\\/\\\\}
  escaped_token=${escaped_token//\"/\\\"}
  curl -fsS -K - "$@" <<EOF
header = "Authorization: Bearer ${escaped_token}"
header = "Content-Type: application/json"
EOF
}

post_record() {
  local payload="$1"
  local response
  response=$(cf_curl -X POST "https://api.cloudflare.com/client/v4/zones/${ZONE_ID}/dns_records" --data "$payload")
  if ! printf '%s\n' "$response" | jq -e '.success == true' >/dev/null; then
    echo "Error: Cloudflare API rejected DNS record creation:" >&2
    printf '%s\n' "$response" | jq -r '.errors // .' >&2
    exit 1
  fi
}

# Get zone ID
ZONE_RESPONSE=$(cf_curl --get "https://api.cloudflare.com/client/v4/zones" --data-urlencode "name=${DOMAIN}")
if ! printf '%s\n' "$ZONE_RESPONSE" | jq -e '.success == true' >/dev/null; then
  echo "Error: Cloudflare zone lookup failed:" >&2
  printf '%s\n' "$ZONE_RESPONSE" | jq -r '.errors // .' >&2
  exit 1
fi

ZONE_ID=$(printf '%s\n' "$ZONE_RESPONSE" | jq -r '.result[0].id // empty')
if [ -z "$ZONE_ID" ]; then
  echo "Error: Could not find zone for ${DOMAIN}" >&2
  exit 1
fi

echo "Found zone ID: $ZONE_ID"

# GitHub Pages IPs
IPS=(
  "185.199.108.153"
  "185.199.109.153"
  "185.199.110.153"
  "185.199.111.153"
)

# Add A records for apex domain
for IP in "${IPS[@]}"; do
  echo "Adding A record: @ -> $IP"
  payload=$(jq -nc --arg ip "$IP" '{type: "A", name: "@", content: $ip, ttl: 1, proxied: false}')
  post_record "$payload"
done

# Add CNAME for www
echo "Adding CNAME record: www -> ${CNAME_TARGET}"
cname_payload=$(jq -nc --arg target "$CNAME_TARGET" '{type: "CNAME", name: "www", content: $target, ttl: 1, proxied: false}')
post_record "$cname_payload"

echo "DNS records added successfully!"
echo "Note: Set Cloudflare SSL/TLS to 'Full' in the dashboard"
