#!/bin/sh
# Export the frontend in a shared BuildBerth slot and copy it to frontend/out.
# Builds natively in this checkout when the slot could not reproduce it.
set -eu

root=$(cd "$(dirname "$0")/.." && pwd -P)
frontend=$root/frontend

# Everything `npm ci` depends on. A change to any of it reinstalls.
install_key() {
  {
    node -p '[process.version, process.versions.modules, process.platform, process.arch].join(" ")'
    npm --version
    npm config list --json
    printf 'NODE_ENV=%s\n' "${NODE_ENV-}"
    for file in package.json package-lock.json .npmrc; do
      if [ -f "$file" ]; then
        printf '== %s\n' "$file"
        cat "$file"
      fi
    done
  } | git hash-object --stdin
}

if [ "${1-}" = --in-slot ]; then
  destination=$2
  cd frontend
  stamp=node_modules/.buildberth-install
  key=$(install_key)
  if [ -f "$stamp" ] && [ "$(cat "$stamp")" = "$key" ]; then
    echo "build-with-buildberth: reusing node_modules"
  else
    npm ci --include=dev --prefer-offline
    printf '%s\n' "$key" >"$stamp"
  fi
  npm run build

  # Replace the caller's export while the slot is still leased.
  staging=$(mktemp -d "$destination.XXXXXX")
  trap 'rm -rf "$staging"' EXIT
  trap 'exit 1' HUP INT TERM
  cp -R out "$staging/out"
  rm -rf "$destination"
  mv "$staging/out" "$destination"
  echo "build-with-buildberth: exported $destination"
  exit 0
fi

native() {
  echo "build-with-buildberth: $1; building natively in this checkout" >&2
  cd "$frontend"
  [ -d node_modules ] || npm ci --include=dev
  exec npm run build
}

command -v buildberth >/dev/null 2>&1 || native "buildberth is not on PATH"
# Older releases reject a nested --keep path while parsing their options.
case $(buildberth run --keep probe/path 2>&1 || true) in
  *"supply -- "*) ;;
  *) native "this buildberth cannot retain nested directories" ;;
esac
git -C "$root" rev-parse --is-inside-work-tree >/dev/null 2>&1 ||
  native "this is not a Git checkout"
# Ignored settings never reach the slot.
settings=$(git -C "$root" ls-files --others -- 'frontend/.env*' frontend/.npmrc)
[ -z "$settings" ] || native "the slot would not see $(printf '%s' "$settings" | tr '\n' ' ')"

# --worktree builds the files on disk, including uncommitted edits. BuildBerth
# takes new files only by name, so pass the ones under frontend/.
cd "$root"
new_files=$(git ls-files -z --others --exclude-standard -- frontend ':(exclude)frontend/out.*' | tr '\0' '\n')
set -f
IFS='
'
set --
for file in $new_files; do
  set -- "$@" --include "$file"
done
set +f
unset IFS

exec buildberth run --project llm-gateway-frontend --profile next-export \
  --worktree "$@" --keep frontend/node_modules --slots 2 --wait 300 -- \
  sh scripts/build-with-buildberth.sh --in-slot "$frontend/out"
