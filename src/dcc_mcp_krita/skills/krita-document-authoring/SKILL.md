---
name: krita-document-authoring
description: >-
  Inspect, create, open, layer, paint, save, export, and safely close Krita
  documents through typed commands on Krita's UI thread. Use for deterministic
  2D texture, concept-art, sprite-source, and game-asset handoff workflows. Do
  not use for arbitrary Python execution or unsupported freehand brush control.
license: MIT
compatibility: "Python 3.9+; Krita 5.2+; dcc-mcp-core 0.19+"
allowed-tools: "python"
metadata:
  dcc-mcp:
    dcc: krita
    layer: domain
    version: "0.7.0"  # x-release-please-version
    search-hint: "Krita document layer paint rectangle PNG texture sprite export"
    tags: [krita, digital-painting, textures, layers, game-art, export]
    tools: tools.yaml
---

# Krita Document Authoring

Use this Skill for deterministic document and layer workflows through the
authenticated loopback bridge. Every Krita API call is queued onto the UI main
thread. File operations require explicit `DCC_MCP_KRITA_ALLOWED_ROOTS`.

Start with `get_status`, then use `list_documents` or create/open a document.
Inspect the layer tree before mutations. For programmatic assets, create paint
layers, fill bounded RGBA rectangles, set or clear document selections, apply
the allowlisted `invert` filter (selection-scoped by default with before/after
pixel summaries), read bounded pixel summaries, set layer properties, save a
layered `.kra`, and export a PNG/JPEG/WebP/TIFF handoff artifact. Inspect the returned
path, byte size, and SHA-256 before passing the artifact to another DCC.

Flattening, discarding changes, and overwriting files require explicit typed
opt-ins. `delete_layer` is destructive and has no separate confirmation
parameter. Before calling it, ensure the user has authorized deletion of the
intended layer and honor any client or runtime approval requirements; do not
assume the destructive annotation will prompt for confirmation. The bridge
never evaluates caller-provided Python, Krita scripts, shell commands, or
free-form action identifiers.

## Installation lifecycle

Use the adapter lifecycle entry point before authoring when the Krita plug-in
is not yet installed or its readiness is uncertain. Plans are read-only;
mutations require `--yes` and should be followed by verification:

```bash
dcc-mcp-krita status --dcc-path /path/to/krita --json
dcc-mcp-krita install --dcc-path /path/to/krita --yes --json
dcc-mcp-krita verify --dcc-path /path/to/krita --json
```

The same entry point supports `upgrade` and receipt-owned `uninstall`. Keep
Krita closed while files are replaced, and treat exit code `50` as a
restart-required handoff. A successful install does not prove a licensed live
Krita host is usable; only `verify` with an authenticated bridge can establish
that boundary.

For removal, use `dcc-mcp-krita uninstall --dcc-path /path/to/krita --yes --json`;
it removes receipt-owned files and restores pre-existing plug-in files. When
restoring a receipt-owned Python source, its source-associated `__pycache__`
bytecode is invalidated rather than restored, including caches created after
installation. Legacy/source-less bytecode and other operator files are preserved
or reported as explicit path conflicts. Generated caches may also be invalidated
during a failed restore; source files, the receipt, and other operator data retain
the existing recovery rules.
