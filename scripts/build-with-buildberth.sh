#!/bin/sh
# Export the frontend in a shared BuildBerth slot and copy it to frontend/out.
# Builds natively in this checkout when the slot could not reproduce it.
set -eu

root=$(cd "$(dirname "$0")/.." && pwd -P)
frontend=$root/frontend
# The only directory this script replaces.
output=$frontend/out

fail() {
  echo "build-with-buildberth: $1" >&2
  exit "${2-1}"
}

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

# npm rewrites this file on every install, including ones made by hand.
installed_tree() {
  git hash-object node_modules/.package-lock.json 2>/dev/null || echo none
}

# Reinstall unless node_modules is still what this script installed from the
# current inputs. Runs in the directory that holds package.json.
install_dependencies() {
  # Before the stamp: a link carries a matching one along with it.
  [ ! -L node_modules ] || fail "node_modules is a link; refusing to use or reinstall through it"
  stamp=node_modules/.buildberth-install
  key=$(install_key)
  if [ -f "$stamp" ] && [ "$(cat "$stamp")" = "$key $(installed_tree)" ]; then
    echo "build-with-buildberth: reusing node_modules"
    return
  fi
  rm -f "$stamp"
  npm ci --include=dev --prefer-offline
  printf '%s %s\n' "$key" "$(installed_tree)" >"$stamp"
}

if [ "${1-}" = --in-slot ]; then
  # Internal. It only fills the empty staging directory the caller made; it
  # never removes or replaces anything outside this tree.
  [ "$#" -eq 2 ] || fail "--in-slot takes one staging directory" 2
  staging=$2
  case $staging in
    /*/out.buildberth.??????) ;;
    *) fail "not a staging directory: $staging" 2 ;;
  esac
  [ -d "$staging" ] && [ ! -L "$staging" ] && [ -z "$(ls -A "$staging")" ] ||
    fail "not an empty staging directory: $staging" 2
  cd "$frontend"
  install_dependencies
  npm run build
  cp -R out "$staging/out"
  exit 0
fi
[ "$#" -eq 0 ] || fail "this script takes no arguments" 2

native() {
  echo "build-with-buildberth: $1; building natively in this checkout" >&2
  cd "$frontend"
  install_dependencies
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

[ ! -L "$frontend" ] || fail "$frontend is a link; refusing to publish through it"
[ ! -L "$output" ] && { [ ! -e "$output" ] || [ -d "$output" ]; } ||
  fail "$output is a link or not a directory; refusing to replace it"

staging=$(mktemp -d "$output.buildberth.XXXXXX")
trap 'rm -rf "$staging"' EXIT
trap 'exit 1' HUP INT TERM
buildberth run --project llm-gateway-frontend --profile next-export \
  --worktree "$@" --keep frontend/node_modules --slots 2 --wait 300 -- \
  sh scripts/build-with-buildberth.sh --in-slot "$staging"

# rename(2) never moves a directory into another one, so builds publishing at
# the same time cannot nest their outputs. The replaced output waits in staging.
node - "$staging/out" "$output" "$staging/previous" <<'JS'
const fs = require("fs");
const [built, output, previous] = process.argv.slice(-3);
for (let attempt = 0; ; attempt++) {
  const found = fs.lstatSync(output, { throwIfNoEntry: false });
  if (found && !found.isDirectory()) throw new Error(`${output} is not a plain directory`);
  try {
    fs.renameSync(built, output);
    break;
  } catch (error) {
    if (!["ENOTEMPTY", "EEXIST"].includes(error.code) || attempt === 100) throw error;
  }
  try {
    fs.renameSync(output, previous + attempt);
  } catch (error) {
    if (error.code !== "ENOENT") throw error;
  }
}
JS
echo "build-with-buildberth: exported $output"
