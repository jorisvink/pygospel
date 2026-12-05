#!/bin/sh

set -e

TOPDIR=`pwd`
SRC=$TOPDIR/build/src

. ./dist-build/fetch.sh
. ./dist-build/cipher.sh

LIBKYRKA_VERSION=1.2.1
LIBKYRKA_URL=https://sanctorum.se/releases/libkyrka-$LIBKYRKA_VERSION.tgz
LIBKYRKA_SHA256=d9450f3b626d34e7f2ebcc7fae8eeb7b1633a67dcf6eb9ebbe0b8c0ce0529fd2

fetch libkyrka $LIBKYRKA_URL $LIBKYRKA_SHA256 \
    libkyrka-$LIBKYRKA_VERSION.tgz $SRC

# libkyrka gets x25519 and ed25519 from libsodium, and AES-GCM too on
# x86_64 (see dist-build/cipher.sh). Point
# LIBSODIUM_PATH at a built copy if you would rather not use the one
# your distribution installs.
if [ -z "$LIBSODIUM_PATH" ] && ! pkg-config --exists libsodium; then
	echo "no libsodium found, install it or set LIBSODIUM_PATH"
	echo " (pkg-config --cflags libsodium must work)"
	exit 1
fi

if [ "$CIPHER" != "mbedtls-aes-gcm" ]; then
	exit 0
fi

fetch mbedtls $MBEDTLS_URL $MBEDTLS_SHA256 \
    mbedtls-$MBEDTLS_VERSION.tar.bz2 $SRC

if [ ! -f $MBEDTLS_DIR/library/libmbedcrypto.a ]; then
	echo "building mbedtls $MBEDTLS_VERSION for libkyrka its AES-GCM"
	make -C $MBEDTLS_DIR -j`nproc 2> /dev/null || echo 2` lib \
	    CFLAGS="-O2 -fPIC" > /dev/null
fi

cat > $MBEDTLS_DIR/mbedtls.pc << EOF
Name: mbedtls
Description: mbedtls $MBEDTLS_VERSION built for libkyrka
Version: $MBEDTLS_VERSION
Cflags: -I$MBEDTLS_DIR/include
Libs: -L$MBEDTLS_DIR/library -lmbedcrypto
EOF
