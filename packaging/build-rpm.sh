#!/bin/bash
# Runs inside fedora:latest with the project mounted at /src.
set -euo pipefail
NAME=xstreamlab
VER=$(sed -n 's/^Version:[[:space:]]*//p' /src/$NAME.spec)
PYMPV=$(sed -n 's/^%global pympv_ver[[:space:]]*//p' /src/$NAME.spec)

dnf install -y rpm-build rpmdevtools python3-pip desktop-file-utils
rpmdev-setuptree
TOP=$(rpm --eval %_topdir)

# Source tarball (no caches, tests or local DBs)
stage=$(mktemp -d)/$NAME-$VER
mkdir -p "$stage"
cp -a /src/src /src/packaging /src/pyproject.toml "$stage/"
find "$stage" \( -name '__pycache__' -o -name '*.pyc' -o -name '*.db*' \) -prune -exec rm -rf {} +
tar -C "$(dirname "$stage")" -czf "$TOP/SOURCES/$NAME-$VER.tar.gz" "$NAME-$VER"

# Bundled python-mpv wheel
pip download --no-deps --only-binary=:all: -d "$TOP/SOURCES" "python-mpv==$PYMPV"

rpmbuild -ba /src/$NAME.spec
mkdir -p /src/dist
cp -v "$TOP"/RPMS/noarch/$NAME-*.rpm "$TOP"/SRPMS/$NAME-*.src.rpm /src/dist/
chown -R "${HOST_UID:-0}:${HOST_GID:-0}" /src/dist
