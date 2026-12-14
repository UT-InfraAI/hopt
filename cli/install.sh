#!/bin/sh
# Build hopt into cli/bin and link it onto PATH (default ~/.local/bin). The link resolves back here,
# which is how hopt finds the Python pipeline without HOPT_HOME.
set -e
here=$(cd "$(dirname "$0")" && pwd)
dest=${1:-"$HOME/.local/bin"}
(cd "$here" && go build -o bin/hopt ./cmd/hopt)
mkdir -p "$dest"
ln -sf "$here/bin/hopt" "$dest/hopt"
echo "hopt -> $dest/hopt"
case ":$PATH:" in *":$dest:"*) ;; *) echo "add $dest to PATH";; esac
