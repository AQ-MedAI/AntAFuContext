"""Per-client TLS trust; never monkey-patch another host's SSL configuration."""

import os
import ssl

import truststore


def client_ssl_context():
    # An operator-specified bundle takes precedence over system trust discovery.
    if os.environ.get("SSL_CERT_FILE") or os.environ.get("SSL_CERT_DIR"):
        return ssl.create_default_context(
            cafile=os.environ.get("SSL_CERT_FILE"),
            capath=os.environ.get("SSL_CERT_DIR"),
        )
    return truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
