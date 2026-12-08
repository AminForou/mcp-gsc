#!/usr/bin/env bash
# Build dist/mcp-search-console-<version>.mcpb for one-click Claude Desktop install.
#
# Files are copied into a staging dir from an explicit list, so nothing else in the
# checkout (.env, tokens, client secrets, tests, local notes) can end up in the bundle.
set -euo pipefail

cd "$(dirname "$0")/.."

version=$(sed -n 's/^version = "\(.*\)"$/\1/p' pyproject.toml | head -1)
manifest_version=$(node -p "require('./manifest.json').version")
if [[ "$version" != "$manifest_version" ]]; then
  echo "manifest.json version ($manifest_version) does not match pyproject.toml ($version)" >&2
  exit 1
fi

stage=$(mktemp -d)
trap 'rm -rf "$stage"' EXIT

cp manifest.json pyproject.toml uv.lock gsc_server.py README.md LICENSE "$stage/"
cp assets/logo.png "$stage/icon.png"

mkdir -p dist
out="dist/mcp-search-console-$version.mcpb"
npx -y @anthropic-ai/mcpb validate "$stage/manifest.json"
npx -y @anthropic-ai/mcpb pack "$stage" "$out"
echo "built $out"
