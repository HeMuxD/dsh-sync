"""dsh-sync server: a content-addressed snapshot store for DSH workspaces."""

__version__ = "0.1.0"

# The wire protocol version the client and server must agree on. Bump it when a
# change is not backward compatible (the client sends `X-DSH-Sync-Protocol`).
PROTOCOL_VERSION = 1
