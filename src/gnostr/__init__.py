"""
gnostr - A native Linux Nostr client.
"""

__version__ = "0.3.0"

# Import profile_nips FIRST — it's stdlib-only (no package deps), so importing
# it before client/dialogs/etc. avoids the partial-initialization window where
# `client.py`'s module-level `import gnostr` would otherwise see a `gnostr`
# package that doesn't yet have `profile_nips` as an attribute.
from . import profile_nips

# relay_entries is stdlib-only (pure data model, spec relays-and-settings-v1 A)
# and must be a package attribute before client.py's methods run under the
# ast-extraction test harness (their namespace carries `gnostr` only).
from . import relay_entries

# RELAY-AUTOSYNC: pure two-way drift merge rule (stdlib-only, gi-free);
# package attribute for the same ast-extraction-harness reason as above.
from . import relay_autosync

# GNOSTR-OUTBOX: the NIP-65 outbox read model is stdlib-only (gi-free at
# import time) and must be a package attribute before client.py's outbox
# seams run — including under the ast-extraction harness, whose namespace
# carries `gnostr` only.
from . import outbox

# NIPW-UA 3.7: the failure-copy engine is stdlib-only (gi-free) and must be a
# package attribute before client.py's outbox seams run — including under the
# ast-extraction harness, whose namespace carries `gnostr` only.
from . import failure_copy

# spam-rungs-v1 (NIPW-1210-P3): the shield text normalizer is stdlib-only
# (unicodedata + hashlib) and must be a package attribute BEFORE nip51 (its
# normalized mute pass imports it) and before client.py's duplicate rung runs
# under the ast-extraction harness, whose namespace carries `gnostr` only.
from . import textnorm

# NIPW1126-P1: relay capability sentinel + NIP-51 pure planner are stdlib-only
# (gi-free by contract) and follow the same rule: package attributes before
# client.py's seams execute, including under the ast-extraction harness.
from . import nip51
from . import relay_sentinel

# relay-roles-v2 §5: error-quieting state (gi-free by contract) — package
# attribute before client.py's OK/read seams run, including under the
# ast-extraction harness whose namespace carries `gnostr` only.
from . import relay_quiet

# NIPW1210-P2: the NIP-42 AUTH helper is stdlib-only (gi-free by contract)
# and must be a package attribute before client.py's relay seams run —
# including under the ast-extraction harness, whose namespace carries
# `gnostr` only.
from . import auth42

# Import submodules to make them available as package attributes
# This ensures that `from gnostr.gateway import gateway` works
from . import nostr_utils
from . import client
from . import connection_status
from . import database
from . import dialogs
from . import gateway
from . import key_manager
from . import main
from . import renderer
from . import window

# Import service submodules
from .service import feed_service
from .service import profile_metadata_service
from .service import profile_service

# Import UI submodules
from .ui import feed_view
from .ui import post_widget
from .ui import profile_view
from .ui import sidebar
from .ui import thread_view

__all__ = [
    "__version__",
    "client",
    "connection_status",
    "database",
    "dialogs",
    "gateway",
    "key_manager",
    "main",
    "nostr_utils",
    "relay_entries",
    "relay_autosync",
    "outbox",
    "renderer",
    "window",
    "feed_service",
    "profile_metadata_service",
    "profile_service",
    "feed_view",
    "post_widget",
    "profile_view",
    "sidebar",
    "thread_view",
]
