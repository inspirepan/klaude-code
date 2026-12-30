#!/bin/sh
set -eu
work=$(mktemp -d "${TMPDIR:-/tmp}/klaude-install.XXXXXXXX")
trap 'rm -rf "$work"' EXIT
export HOME="$work/home" UV="$work/no-uv"
unset PREFIX KLAUDE_ASSETS MAKEFLAGS MFLAGS MAKEOVERRIDES
install_from_build() {
    make -o web -o blood install "$@"
}

bin="$HOME/.local/bin"
mkdir -p "$bin" "$work/old"
for name in klaude klaude-code; do
    echo "python $name" > "$work/old/$name"
    ln -s "$work/old/$name" "$bin/$name"
done

install_from_build
cmp build/klaude "$bin/klaude"
test "$(readlink "$bin/klaude-code")" = klaude
for name in klaude klaude-code; do
    test "$(cat "$work/old/$name")" = "python $name"
    (cd "$work" && env -i HOME="$HOME" PATH="$bin" "$name" models --all --json >/dev/null)
done

prefix="$work/another prefix"
mkdir -p "$prefix/bin/klaude-code"
if install_from_build PREFIX="$prefix" >"$work/conflict.log" 2>&1; then
    echo "Expected install to reject a directory at the alias path" >&2
    exit 1
fi
test ! -e "$prefix/bin/klaude"
mv "$prefix/bin/klaude-code" "$work/conflict"
install_from_build PREFIX="$prefix"
share="$prefix/share/klaude-code"
echo stale > "$share/server/web/assets/retired.js"
echo local > "$share/custom"
install_from_build PREFIX="$prefix"
cmp build/klaude "$prefix/bin/klaude-code"
test -s "$share/server/web/index.html"
test ! -e "$share/server/web/assets/retired.js"
test "$(cat "$share/custom")" = local
