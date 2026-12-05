# Pulled in by the other dist-build scripts.
#
# libkyrka's AES-GCM comes from libsodium on x86_64. libsodium before
# 1.0.19 only does AES-GCM with AES-NI and refuses it everywhere else,
# which leaves an aarch64 build unable to send a single packet, so other
# machines use a static mbedtls instead. Set CIPHER to pick one yourself.

if [ -z "$CIPHER" ]; then
	case `uname -m` in
	x86_64|amd64)
		CIPHER=libsodium-aes-gcm
		;;
	*)
		CIPHER=mbedtls-aes-gcm
		;;
	esac
fi

MBEDTLS_VERSION=3.6.8
MBEDTLS_URL=https://github.com/Mbed-TLS/mbedtls/releases/download/mbedtls-$MBEDTLS_VERSION/mbedtls-$MBEDTLS_VERSION.tar.bz2
MBEDTLS_SHA256=bc54b818e87f49c0b3281dd85d24adaede0e63b4e822e3fbd49c005a38b9595b
MBEDTLS_DIR=`pwd`/build/src/mbedtls
