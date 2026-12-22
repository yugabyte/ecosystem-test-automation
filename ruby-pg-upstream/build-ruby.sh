#!/bin/bash
set -e

# build-ruby.sh PREFIX: builds Ruby $RUBY_VERSION_PIN into PREFIX with
# ruby-build, without root, for agents whose system Ruby is older than 3.1
# (run-app.sh).
#
# The Jenkins agents have no libyaml headers and may lack the zlib and OpenSSL
# ones: libyaml is then built into psych from source, zlib statically, and
# ruby-build builds its own OpenSSL when it finds no OpenSSL headers. openssl,
# psych and zlib are required extensions, so a Ruby that cannot install gems
# fails here rather than in bundle install.

PREFIX="$1"
VERSION="${RUBY_VERSION_PIN:?}"
RUBY_BUILD_TAG=20261209
RUBY_BUILD_SHA256=4a1d6ff9b1d8ae234c2b18c32e12b133071be1d62017c1038dbed2a448114977
LIBYAML_VERSION=0.2.5
LIBYAML_SHA256=c642ae9b75fee120b2d96c712538bd2cf283228d2337df2cf2988e3c02678ef4
ZLIB_VERSION=1.3.1
ZLIB_SHA256=9a93b2b7dfdac77ceba5a558a580e74667dd6fede4585b91eefb60f03b72df23

has_header() {
    printf '#include <%s>\n' "$1" | "${CC:-cc}" -E -x c - > /dev/null 2>&1
}

# fetch URL SHA256: downloads into the current directory.
fetch() {
    local file="${1##*/}"
    curl -fsSL --retry 3 -o "$file" "$1"
    if command -v sha256sum > /dev/null; then
        echo "$2  $file" | sha256sum -c -
    else
        echo "$2  $file" | shasum -a 256 -c -
    fi
}

BUILD="$(mktemp -d "${PREFIX%/}.build.XXXXXX")"
trap 'rm -rf "$BUILD"' EXIT
cd "$BUILD"

fetch "https://github.com/rbenv/ruby-build/archive/refs/tags/v$RUBY_BUILD_TAG.tar.gz" "$RUBY_BUILD_SHA256"
tar xzf "v$RUBY_BUILD_TAG.tar.gz"

OPTS=(--with-ext=openssl,psych,zlib,+)
if ! has_header yaml.h; then
    echo "No yaml.h: building libyaml $LIBYAML_VERSION into psych"
    fetch "https://pyyaml.org/download/libyaml/yaml-$LIBYAML_VERSION.tar.gz" "$LIBYAML_SHA256"
    tar xzf "yaml-$LIBYAML_VERSION.tar.gz"
    OPTS+=(--with-libyaml-source-dir="$BUILD/yaml-$LIBYAML_VERSION")
fi
if ! has_header zlib.h; then
    echo "No zlib.h: building zlib $ZLIB_VERSION"
    fetch "https://zlib.net/fossils/zlib-$ZLIB_VERSION.tar.gz" "$ZLIB_SHA256"
    tar xzf "zlib-$ZLIB_VERSION.tar.gz"
    (cd "zlib-$ZLIB_VERSION" && CFLAGS="-O2 -fPIC" ./configure --static --prefix="$BUILD/zlib" && make -j4 install)
    OPTS+=(--with-zlib-dir="$BUILD/zlib")
    # A vendored OpenSSL (zlib-dynamic) includes zlib.h too.
    export CPPFLAGS="-I$BUILD/zlib/include${CPPFLAGS:+ $CPPFLAGS}"
fi

echo "RUBY_CONFIGURE_OPTS=${OPTS[*]}"
RUBY_CONFIGURE_OPTS="${OPTS[*]}" TMPDIR="$BUILD" \
    "ruby-build-$RUBY_BUILD_TAG/bin/ruby-build" --verbose "$VERSION" "$PREFIX"
"$PREFIX/bin/ruby" -ropenssl -rpsych -rzlib -e 'puts "#{RUBY_DESCRIPTION}, #{OpenSSL::OPENSSL_LIBRARY_VERSION}, libyaml #{Psych::LIBYAML_VERSION}"'
