"""Authenticated, main-thread Krita bridge runtime."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import queue
import secrets
import socketserver
import sys
import threading
import time
from pathlib import Path
from typing import Any, Mapping, Optional

VERSION: str = "0.6.0"  # x-release-please-version
BRIDGE_HOST = "127.0.0.1"
BRIDGE_PORT = int(os.environ.get("DCC_MCP_KRITA_BRIDGE_PORT", "3848"))
MAX_REQUEST_BYTES = 1024 * 1024
MAX_QUEUE_DEPTH = 32
MAX_TREE_NODES = 20_000
MAX_FILL_PIXELS = 16_777_216
MAX_FILTER_PIXELS = 4_194_304
MAX_DOCUMENT_PIXELS = 100_000_000
MAX_FILE_BYTES = 2 * 1024 * 1024 * 1024
MAX_COMMAND_TIMEOUT_SECS = 1_800.0
ALLOWED_FILTERS = frozenset({"invert"})
SELECTION_MODES = frozenset({"rect", "all", "none"})
OPEN_SUFFIXES = frozenset(
    {".kra", ".ora", ".png", ".jpg", ".jpeg", ".tif", ".tiff", ".webp", ".psd", ".exr"}
)
EXPORT_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".webp", ".tif", ".tiff"})


class HostCommandError(RuntimeError):
    """A typed request violates the host or safety contract."""


class _PendingCommand:
    def __init__(self, method: str, params: Mapping[str, Any]) -> None:
        self.method = method
        self.params = dict(params)
        self.event = threading.Event()
        self.result: Any = None
        self.error: Optional[str] = None
        self.cancelled = False


_commands: "queue.Queue[_PendingCommand]" = queue.Queue(maxsize=MAX_QUEUE_DEPTH)
_bridge_thread: Optional[threading.Thread] = None
_bridge_server: Optional[socketserver.ThreadingTCPServer] = None
_command_timer: Any = None
_bridge_token = ""
_document_id_aliases: dict[str, str] = {}


def _split_roots(value: str) -> tuple[Path, ...]:
    return tuple(
        Path(item.strip()).expanduser().resolve()
        for item in value.split(os.pathsep)
        if item.strip()
    )


def _allowed_roots() -> tuple[Path, ...]:
    return _split_roots(os.environ.get("DCC_MCP_KRITA_ALLOWED_ROOTS", ""))


def _within(path: Path, roots: tuple[Path, ...]) -> bool:
    candidate = os.path.normcase(str(path))
    for root in roots:
        normalized_root = os.path.normcase(str(root))
        try:
            if os.path.commonpath((candidate, normalized_root)) == normalized_root:
                return True
        except ValueError:
            continue
    return False


def _safe_text(value: Any, label: str, maximum: int = 256) -> str:
    if not isinstance(value, str) or not value.strip():
        raise HostCommandError("%s must be a non-empty string" % label)
    if len(value) > maximum or any(ord(character) < 32 for character in value):
        raise HostCommandError("%s is invalid or exceeds %d characters" % (label, maximum))
    return value.strip()


def _bounded_int(value: Any, label: str, minimum: int, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise HostCommandError("%s must be an integer" % label)
    if value < minimum or value > maximum:
        raise HostCommandError("%s must be between %d and %d" % (label, minimum, maximum))
    return value


def _bounded_float(value: Any, label: str, minimum: float, maximum: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise HostCommandError("%s must be a number" % label)
    number = float(value)
    if number < minimum or number > maximum:
        raise HostCommandError("%s must be between %s and %s" % (label, minimum, maximum))
    return number


def _input_path(value: Any) -> Path:
    roots = _allowed_roots()
    if not roots:
        raise HostCommandError("DCC_MCP_KRITA_ALLOWED_ROOTS is required for file access")
    path = Path(_safe_text(value, "path", 2_048)).expanduser().resolve()
    if not _within(path, roots):
        raise HostCommandError("Input path is outside DCC_MCP_KRITA_ALLOWED_ROOTS")
    if path.suffix.lower() not in OPEN_SUFFIXES:
        raise HostCommandError("Input file type is not supported by the adapter")
    if not path.is_file():
        raise HostCommandError("Input file does not exist")
    if path.stat().st_size > MAX_FILE_BYTES:
        raise HostCommandError("Input file exceeds the configured size limit")
    return path


def _output_path(value: Any, suffixes: frozenset[str], overwrite: bool) -> Path:
    roots = _allowed_roots()
    if not roots:
        raise HostCommandError("DCC_MCP_KRITA_ALLOWED_ROOTS is required for file access")
    path = Path(_safe_text(value, "path", 2_048)).expanduser().resolve()
    if not _within(path, roots):
        raise HostCommandError("Output path is outside DCC_MCP_KRITA_ALLOWED_ROOTS")
    if path.suffix.lower() not in suffixes:
        raise HostCommandError("Output file type is not supported by the adapter")
    if not path.parent.is_dir():
        raise HostCommandError("Output parent directory does not exist")
    if path.exists() and not overwrite:
        raise HostCommandError("Output exists; set overwrite=true to replace it")
    if path.exists() and not path.is_file():
        raise HostCommandError("Output path is not a regular file")
    return path


def _token_path() -> Path:
    configured = os.environ.get("DCC_MCP_KRITA_BRIDGE_TOKEN_FILE")
    if configured:
        return Path(configured).expanduser().resolve()
    return Path.home().joinpath(".dcc-mcp", "krita-bridge-token").resolve()


def _load_or_create_token() -> str:
    configured = os.environ.get("DCC_MCP_KRITA_BRIDGE_TOKEN", "")
    if configured:
        if len(configured) < 32:
            raise RuntimeError("DCC_MCP_KRITA_BRIDGE_TOKEN must contain at least 32 characters")
        return configured
    path = _token_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    token = secrets.token_urlsafe(32)
    try:
        with path.open("x", encoding="utf-8") as stream:
            stream.write(token)
        try:
            path.chmod(0o600)
        except OSError:
            pass
        return token
    except FileExistsError:
        for _attempt in range(10):
            try:
                existing = path.read_text(encoding="utf-8").strip()
            except OSError:
                existing = ""
            if len(existing) >= 32:
                return existing
            time.sleep(0.02)
    raise RuntimeError("Krita bridge token file is missing, unreadable, or invalid")


def _document_id(document: Any) -> str:
    root = document.rootNode()
    if root is not None:
        return "doc-%s" % _node_id(root)
    return "doc-%x" % id(document)


def _node_id(node: Any) -> str:
    unique_id = node.uniqueId()
    return str(unique_id.toString() if hasattr(unique_id, "toString") else unique_id)


def _safe_document_path(document: Any) -> tuple[Optional[str], bool]:
    raw = str(document.fileName() or "")
    if not raw:
        return None, False
    path = Path(raw).expanduser().resolve()
    allowed = bool(_allowed_roots()) and _within(path, _allowed_roots())
    return (str(path) if allowed else path.name), allowed


def _document_info(document: Any) -> dict[str, Any]:
    file_name, path_allowed = _safe_document_path(document)
    active_node = document.activeNode()
    return {
        "document_id": _document_id(document),
        "name": str(document.name()),
        "file_name": file_name,
        "file_path_allowed": path_allowed,
        "width": int(document.width()),
        "height": int(document.height()),
        "resolution": int(document.resolution()),
        "color_model": str(document.colorModel()),
        "color_depth": str(document.colorDepth()),
        "color_profile": str(document.colorProfile()),
        "modified": bool(document.modified()),
        "active_node_id": _node_id(active_node) if active_node is not None else None,
    }


def _canonical_document_id(document_id: str) -> str:
    current = document_id
    visited: set[str] = set()
    while current not in visited:
        visited.add(current)
        target = _document_id_aliases.get(current)
        if not target or target == current:
            return current
        current = target
    return current


def _resolve_document(app: Any, value: Any) -> Any:
    document_id = _canonical_document_id(_safe_text(value, "document_id", 128))
    for document in app.documents():
        if _document_id(document) == document_id:
            return document
    raise HostCommandError("Krita document was not found in this instance")


def _walk_nodes(root: Any) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    stack: list[tuple[Any, Optional[str], int]] = [
        (child, None, 0) for child in reversed(root.childNodes())
    ]
    while stack:
        node, parent_id, depth = stack.pop()
        if len(result) >= MAX_TREE_NODES:
            raise HostCommandError("Layer tree exceeds the configured node limit")
        node_id = _node_id(node)
        children = list(node.childNodes())
        result.append(
            {
                "node_id": node_id,
                "parent_id": parent_id,
                "depth": depth,
                "name": str(node.name()),
                "type": str(node.type()),
                "visible": bool(node.visible()),
                "locked": bool(node.locked()),
                "opacity": int(node.opacity()),
                "child_count": len(children),
            }
        )
        stack.extend((child, node_id, depth + 1) for child in reversed(children))
    return result


def _resolve_node(document: Any, value: Any) -> Any:
    wanted = _safe_text(value, "node_id", 128)
    stack = list(document.rootNode().childNodes())
    visited = 0
    while stack:
        node = stack.pop()
        visited += 1
        if visited > MAX_TREE_NODES:
            break
        if _node_id(node) == wanted:
            return node
        stack.extend(node.childNodes())
    raise HostCommandError("Krita layer was not found in this document")


def _add_view(app: Any, document: Any) -> None:
    window = app.activeWindow()
    if window is not None:
        window.addView(document)


def _file_digest(path: Path) -> dict[str, Any]:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return {"path": str(path), "bytes": path.stat().st_size, "sha256": digest.hexdigest()}


def _qt_byte_array(data: bytes) -> Any:
    try:
        from PyQt5.QtCore import QByteArray
    except ImportError:
        from PySide2.QtCore import QByteArray
    return QByteArray(data)


def _selection_info(document: Any) -> dict[str, Any]:
    selection = document.selection()
    if selection is None:
        return {"active": False, "x": 0, "y": 0, "width": 0, "height": 0}
    width = int(selection.width())
    height = int(selection.height())
    if width <= 0 or height <= 0:
        return {"active": False, "x": 0, "y": 0, "width": 0, "height": 0}
    return {
        "active": True,
        "x": int(selection.x()),
        "y": int(selection.y()),
        "width": width,
        "height": height,
    }


def _wait_for_done(document: Any) -> None:
    if hasattr(document, "waitForDone"):
        document.waitForDone()


def _node_color_space(document: Any, node: Any) -> tuple[str, str]:
    color_model = node.colorModel() if hasattr(node, "colorModel") else document.colorModel()
    color_depth = node.colorDepth() if hasattr(node, "colorDepth") else document.colorDepth()
    return str(color_model), str(color_depth)


def _restore_pixels(
    document: Any, node: Any, data: bytes, x: int, y: int, width: int, height: int
) -> None:
    try:
        node.setPixelData(_qt_byte_array(data), x, y, width, height)
        document.refreshProjection()
    except Exception:
        pass


def _require_rgba_u8_paint_layer(document: Any, node_id: Any, label: str) -> Any:
    node = _resolve_node(document, node_id)
    if str(node.type()).lower() != "paintlayer":
        raise HostCommandError("%s requires a paint layer" % label)
    color_model, color_depth = _node_color_space(document, node)
    if color_model.upper() != "RGBA" or color_depth.upper() != "U8":
        raise HostCommandError("%s requires an RGBA/U8 paint layer" % label)
    return node


def _resolve_region(
    document: Any,
    params: Mapping[str, Any],
    max_pixels: int,
) -> tuple[int, int, int, int, bool]:
    keys = ("x", "y", "width", "height")
    present = [key for key in keys if params.get(key) is not None]
    doc_width = int(document.width())
    doc_height = int(document.height())
    if not present:
        if doc_width * doc_height > max_pixels:
            raise HostCommandError("Region exceeds the configured pixel limit")
        return 0, 0, doc_width, doc_height, False
    if len(present) != 4:
        raise HostCommandError("x, y, width, and height must all be provided together")
    x = _bounded_int(params.get("x"), "x", 0, doc_width - 1)
    y = _bounded_int(params.get("y"), "y", 0, doc_height - 1)
    width = _bounded_int(params.get("width"), "width", 1, doc_width - x)
    height = _bounded_int(params.get("height"), "height", 1, doc_height - y)
    if width * height > max_pixels:
        raise HostCommandError("Region exceeds the configured pixel limit")
    return x, y, width, height, True


def _pixel_summary(
    data: bytes,
    x: int,
    y: int,
    width: int,
    height: int,
    color_model: str,
    color_depth: str,
) -> dict[str, Any]:
    pixel_count = width * height
    expected_bytes = pixel_count * 4
    if len(data) != expected_bytes:
        raise HostCommandError("Krita returned unexpected pixel buffer length")
    mean_b = sum(data[0::4]) / pixel_count
    mean_g = sum(data[1::4]) / pixel_count
    mean_r = sum(data[2::4]) / pixel_count
    mean_a = sum(data[3::4]) / pixel_count
    return {
        "x": x,
        "y": y,
        "width": width,
        "height": height,
        "pixel_count": pixel_count,
        "color_model": color_model,
        "color_depth": color_depth,
        "byte_length": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
        "mean_rgba": [
            round(mean_r, 2),
            round(mean_g, 2),
            round(mean_b, 2),
            round(mean_a, 2),
        ],
        "first_pixel_rgba": [data[2], data[1], data[0], data[3]],
        "last_pixel_rgba": [data[-2], data[-3], data[-4], data[-1]],
    }


def _blend_with_mask(before: bytes, after: bytes, mask: bytes) -> bytes:
    if len(before) != len(after) or len(mask) * 4 != len(before):
        raise HostCommandError("Selection mask size does not match pixel buffer")
    out = bytearray(before)
    for idx, weight in enumerate(mask):
        if weight == 255:
            offset = idx * 4
            out[offset : offset + 4] = after[offset : offset + 4]
        elif weight > 0:
            offset = idx * 4
            inv = 255 - weight
            for channel in range(4):
                out[offset + channel] = (
                    before[offset + channel] * inv + after[offset + channel] * weight + 127
                ) // 255
    return bytes(out)


def _count_changed_pixels(before: bytes, after: bytes) -> int:
    return sum(
        1
        for offset in range(0, len(before), 4)
        if before[offset : offset + 4] != after[offset : offset + 4]
    )


def _execute_command(method: str, params: Mapping[str, Any]) -> Any:
    from krita import InfoObject, Krita

    app = Krita.instance()
    if method in {"krita.get_status", "krita.ping"}:
        return {
            "ready": True,
            "krita_version": str(app.version()),
            "adapter_version": VERSION,
            "python_version": sys.version.split()[0],
            "bridge_host": BRIDGE_HOST,
            "bridge_port": BRIDGE_PORT,
            "authenticated": True,
            "main_thread_id": threading.get_ident(),
            "allowed_roots": [str(root) for root in _allowed_roots()],
            "command_count": 19,
            "arbitrary_script_input": False,
        }
    if method in {"krita.list_documents", "krita.list_images"}:
        return [_document_info(document) for document in app.documents()]
    if method in {"krita.get_active_document", "krita.get_active_image"}:
        document = app.activeDocument()
        return _document_info(document) if document is not None else None
    if method == "krita.create_document":
        width = _bounded_int(params.get("width"), "width", 1, 16_384)
        height = _bounded_int(params.get("height"), "height", 1, 16_384)
        if width * height > MAX_DOCUMENT_PIXELS:
            raise HostCommandError("Document exceeds the configured pixel limit")
        name = _safe_text(params.get("name", "Untitled"), "name", 256)
        resolution = _bounded_float(params.get("resolution", 300.0), "resolution", 1, 2_400)
        document = app.createDocument(width, height, name, "RGBA", "U8", "", resolution)
        if document is None:
            raise HostCommandError("Krita failed to create the document")
        _add_view(app, document)
        return _document_info(document)
    if method == "krita.open_document":
        path = _input_path(params.get("path"))
        document = app.openDocument(str(path))
        if document is None:
            raise HostCommandError("Krita failed to open the document")
        _add_view(app, document)
        return _document_info(document)

    document = _resolve_document(app, params.get("document_id"))
    if method in {"krita.inspect_document", "krita.list_layers"}:
        layers = _walk_nodes(document.rootNode())
        result = {
            **_document_info(document),
            "layer_count": len(layers),
            "layers": layers,
            "selection": _selection_info(document),
        }
        return result if method == "krita.inspect_document" else layers
    if method == "krita.save_document":
        overwrite = bool(params.get("overwrite", False))
        path_value = params.get("path")
        if path_value is None:
            current, allowed = _safe_document_path(document)
            if not current or not allowed:
                raise HostCommandError("A .kra path under an allowed root is required")
            path = _output_path(current, frozenset({".kra"}), True)
        else:
            path = _output_path(path_value, frozenset({".kra"}), overwrite)
        if not document.saveAs(str(path)):
            raise HostCommandError("Krita failed to save the document")
        return _file_digest(path)
    if method == "krita.export_document":
        overwrite = bool(params.get("overwrite", False))
        path = _output_path(params.get("path"), EXPORT_SUFFIXES, overwrite)
        options = InfoObject()
        suffix = path.suffix.lower()
        if suffix == ".png":
            options.setProperty(
                "compression",
                _bounded_int(params.get("compression", 6), "compression", 1, 9),
            )
            options.setProperty("alpha", bool(params.get("alpha", True)))
            options.setProperty("forceSRGB", bool(params.get("force_srgb", True)))
        elif suffix in {".jpg", ".jpeg"}:
            options.setProperty(
                "quality", _bounded_int(params.get("quality", 90), "quality", 0, 100)
            )
            options.setProperty("forceSRGB", bool(params.get("force_srgb", True)))
        old_batchmode = bool(document.batchmode())
        document.setBatchmode(True)
        try:
            if not document.exportImage(str(path), options):
                raise HostCommandError("Krita failed to export the document")
        finally:
            document.setBatchmode(old_batchmode)
        if not path.is_file() or path.stat().st_size <= 0:
            raise HostCommandError("Krita reported success but produced no export artifact")
        return _file_digest(path)
    if method == "krita.create_paint_layer":
        name = _safe_text(params.get("name"), "name", 256)
        parent = document.rootNode()
        parent_id = params.get("parent_id")
        if parent_id is not None:
            parent = _resolve_node(document, parent_id)
            if str(parent.type()).lower() != "grouplayer":
                raise HostCommandError("parent_id must reference a group layer")
        node = document.createNode(name, "paintlayer")
        if node is None or not parent.addChildNode(node, None):
            raise HostCommandError("Krita failed to create the paint layer")
        document.setActiveNode(node)
        return next(
            item for item in _walk_nodes(document.rootNode()) if item["node_id"] == _node_id(node)
        )
    if method == "krita.fill_rectangle":
        node = _require_rgba_u8_paint_layer(document, params.get("node_id"), "fill_rectangle")
        x = _bounded_int(params.get("x"), "x", 0, int(document.width()) - 1)
        y = _bounded_int(params.get("y"), "y", 0, int(document.height()) - 1)
        width = _bounded_int(params.get("width"), "width", 1, int(document.width()) - x)
        height = _bounded_int(params.get("height"), "height", 1, int(document.height()) - y)
        if width * height > MAX_FILL_PIXELS:
            raise HostCommandError("Rectangle exceeds the configured pixel limit")
        color = params.get("color")
        if not isinstance(color, list) or len(color) not in {3, 4}:
            raise HostCommandError("color must be [red, green, blue] or [red, green, blue, alpha]")
        channels = [_bounded_int(value, "color channel", 0, 255) for value in color]
        if len(channels) == 3:
            channels.append(255)
        red, green, blue, alpha = channels
        data = bytes((blue, green, red, alpha)) * (width * height)
        if not node.setPixelData(_qt_byte_array(data), x, y, width, height):
            raise HostCommandError("Krita failed to write paint-layer pixels")
        document.setModified(True)
        document.refreshProjection()
        return {"node_id": _node_id(node), "x": x, "y": y, "width": width, "height": height}
    if method == "krita.set_selection":
        mode = _safe_text(params.get("mode"), "mode", 16).lower()
        if mode not in SELECTION_MODES:
            raise HostCommandError("mode must be one of: rect, all, none")
        if mode == "none":
            document.setSelection(None)
        else:
            from krita import Selection

            doc_width = int(document.width())
            doc_height = int(document.height())
            if mode == "all":
                x, y, width, height = 0, 0, doc_width, doc_height
            else:
                x = _bounded_int(params.get("x"), "x", 0, doc_width - 1)
                y = _bounded_int(params.get("y"), "y", 0, doc_height - 1)
                width = _bounded_int(params.get("width"), "width", 1, doc_width - x)
                height = _bounded_int(params.get("height"), "height", 1, doc_height - y)
            selection = Selection()
            selection.select(x, y, width, height, 255)
            document.setSelection(selection)
        document.refreshProjection()
        return {
            "document_id": _document_id(document),
            "mode": mode,
            "selection": _selection_info(document),
        }
    if method == "krita.read_pixels":
        node = _require_rgba_u8_paint_layer(document, params.get("node_id"), "read_pixels")
        x, y, width, height, _explicit = _resolve_region(document, params, MAX_FILTER_PIXELS)
        color_model, color_depth = _node_color_space(document, node)
        _wait_for_done(document)
        raw = bytes(node.pixelData(x, y, width, height))
        summary = _pixel_summary(raw, x, y, width, height, color_model, color_depth)
        return {
            "document_id": _document_id(document),
            "node_id": _node_id(node),
            **summary,
        }
    if method == "krita.apply_filter":
        node = _require_rgba_u8_paint_layer(document, params.get("node_id"), "apply_filter")
        if bool(node.locked()):
            raise HostCommandError("apply_filter requires an unlocked paint layer")
        filter_name = _safe_text(params.get("filter_name"), "filter_name", 64).lower()
        if filter_name not in ALLOWED_FILTERS:
            raise HostCommandError(
                "Unsupported filter_name; allowed filters: %s" % ", ".join(sorted(ALLOWED_FILTERS))
            )
        use_selection = bool(params.get("use_selection", True))
        selection_applied = False
        selection_mask: Optional[bytes] = None
        doc_width = int(document.width())
        doc_height = int(document.height())
        explicit_keys = [
            key for key in ("x", "y", "width", "height") if params.get(key) is not None
        ]
        if use_selection and not explicit_keys:
            _wait_for_done(document)
            sel_info = _selection_info(document)
            if sel_info["active"]:
                sx0 = max(0, sel_info["x"])
                sy0 = max(0, sel_info["y"])
                sx1 = min(doc_width, sel_info["x"] + sel_info["width"])
                sy1 = min(doc_height, sel_info["y"] + sel_info["height"])
                if sx1 <= sx0 or sy1 <= sy0:
                    raise HostCommandError("Active selection does not intersect document bounds")
                x, y, width, height = sx0, sy0, sx1 - sx0, sy1 - sy0
                if width * height > MAX_FILTER_PIXELS:
                    raise HostCommandError("Selection exceeds the configured pixel limit")
                selection_mask = bytes(document.selection().pixelData(x, y, width, height))
                if len(selection_mask) != width * height:
                    raise HostCommandError("Krita returned unexpected selection mask length")
                selection_applied = True
            else:
                x, y, width, height, _ = _resolve_region(document, params, MAX_FILTER_PIXELS)
        else:
            x, y, width, height, _ = _resolve_region(document, params, MAX_FILTER_PIXELS)

        flt = app.filter(filter_name)
        if flt is None:
            raise HostCommandError("Krita filter is unavailable: %s" % filter_name)
        color_model, color_depth = _node_color_space(document, node)
        _wait_for_done(document)
        before = bytes(node.pixelData(x, y, width, height))
        before_summary = _pixel_summary(before, x, y, width, height, color_model, color_depth)
        applied_ok = flt.apply(node, x, y, width, height)
        _wait_for_done(document)
        if applied_ok is False:
            raise HostCommandError("Krita failed to apply filter: %s" % filter_name)
        applied = bytes(node.pixelData(x, y, width, height))
        if selection_mask is not None and selection_mask.count(255) != len(selection_mask):
            try:
                after = _blend_with_mask(before, applied, selection_mask)
                if not node.setPixelData(_qt_byte_array(after), x, y, width, height):
                    raise HostCommandError("Krita failed to composite masked filter pixels")
            except HostCommandError:
                _restore_pixels(document, node, before, x, y, width, height)
                raise
            except Exception as exc:
                _restore_pixels(document, node, before, x, y, width, height)
                raise HostCommandError("Krita failed to composite masked filter pixels") from exc
        else:
            after = applied
        after_summary = _pixel_summary(after, x, y, width, height, color_model, color_depth)
        document.setModified(True)
        document.refreshProjection()
        return {
            "document_id": _document_id(document),
            "node_id": _node_id(node),
            "filter_name": filter_name,
            "selection_applied": selection_applied,
            "region": {"x": x, "y": y, "width": width, "height": height},
            "changed_pixels": _count_changed_pixels(before, after),
            "before": before_summary,
            "after": after_summary,
        }
    if method == "krita.set_layer_properties":
        node = _resolve_node(document, params.get("node_id"))
        changed = []
        if "name" in params:
            node.setName(_safe_text(params["name"], "name", 256))
            changed.append("name")
        if "visible" in params:
            node.setVisible(bool(params["visible"]))
            changed.append("visible")
        if "locked" in params:
            node.setLocked(bool(params["locked"]))
            changed.append("locked")
        if "opacity" in params:
            node.setOpacity(_bounded_int(params["opacity"], "opacity", 0, 255))
            changed.append("opacity")
        if not changed:
            raise HostCommandError("At least one layer property must be provided")
        document.setModified(True)
        document.refreshProjection()
        return {"node_id": _node_id(node), "changed": changed}
    if method == "krita.set_active_layer":
        node = _resolve_node(document, params.get("node_id"))
        document.setActiveNode(node)
        return {"node_id": _node_id(node), "active": True}
    if method == "krita.delete_layer":
        node = _resolve_node(document, params.get("node_id"))
        parent = node.parentNode()
        if parent is None or not parent.removeChildNode(node):
            raise HostCommandError("Krita failed to delete the layer")
        document.setModified(True)
        document.refreshProjection()
        return {"node_id": _node_id(node), "deleted": True}
    if method == "krita.flatten_document":
        if params.get("confirm") is not True:
            raise HostCommandError("flatten_document requires confirm=true")
        previous_id = _document_id(document)
        document.flatten()
        _wait_for_done(document)
        current_id = _document_id(document)
        if current_id != previous_id:
            for alias, target in list(_document_id_aliases.items()):
                if target == previous_id:
                    _document_id_aliases[alias] = current_id
            _document_id_aliases.pop(current_id, None)
            _document_id_aliases[previous_id] = current_id
        document.setModified(True)
        document.refreshProjection()
        return {**_document_info(document), "flattened": True}
    if method == "krita.close_document":
        modified = bool(document.modified())
        if modified and params.get("discard_changes") is not True:
            raise HostCommandError(
                "Document has unsaved changes; set discard_changes=true to close"
            )
        document_id = _document_id(document)
        old_batchmode = bool(document.batchmode())
        document.setBatchmode(True)
        if modified:
            document.setModified(False)
        closed = False
        try:
            closed = bool(document.close())
        finally:
            if not closed and modified:
                document.setModified(True)
            document.setBatchmode(old_batchmode)
        if not closed:
            raise HostCommandError("Krita failed to close the document")
        for alias, target in list(_document_id_aliases.items()):
            if _canonical_document_id(target) == document_id:
                _document_id_aliases.pop(alias, None)
        return {"document_id": document_id, "closed": True, "discarded_changes": modified}
    raise HostCommandError("Unsupported Krita bridge method")


def _command_timeout(params: Mapping[str, Any]) -> float:
    raw = params.get("timeout_secs", 120.0)
    return _bounded_float(raw, "timeout_secs", 1.0, MAX_COMMAND_TIMEOUT_SECS)


def _dispatch_to_main_thread(method: str, params: Mapping[str, Any]) -> Any:
    pending = _PendingCommand(method, params)
    try:
        _commands.put_nowait(pending)
    except queue.Full as exc:
        raise HostCommandError("Krita main-thread command queue is full") from exc
    if not pending.event.wait(_command_timeout(params)):
        pending.cancelled = True
        raise HostCommandError("Krita main-thread command timed out")
    if pending.error:
        raise HostCommandError(pending.error)
    return pending.result


def _drain_commands() -> None:
    for _item in range(8):
        try:
            pending = _commands.get_nowait()
        except queue.Empty:
            return
        if pending.cancelled:
            pending.event.set()
            continue
        try:
            pending.result = _execute_command(pending.method, pending.params)
        except HostCommandError as exc:
            pending.error = str(exc)
        except Exception as exc:
            pending.error = "Krita host command failed: %s" % type(exc).__name__
        finally:
            pending.event.set()


class _BridgeHandler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        self.connection.settimeout(10)
        request_id: Any = None
        try:
            raw = self.rfile.readline(MAX_REQUEST_BYTES + 1)
            if not raw or len(raw) > MAX_REQUEST_BYTES or not raw.endswith(b"\n"):
                raise HostCommandError("Bridge request is empty, incomplete, or oversized")
            request = json.loads(raw.decode("utf-8"))
            if not isinstance(request, Mapping):
                raise HostCommandError("Bridge request must be a JSON object")
            request_id = request.get("id")
            if isinstance(request_id, bool) or not isinstance(request_id, (str, int)):
                raise HostCommandError("Bridge request id must be a string or integer")
            token = request.get("token", "")
            if not isinstance(token, str) or not hmac.compare_digest(token, _bridge_token):
                raise HostCommandError("Bridge authentication failed")
            method = _safe_text(request.get("method"), "method", 128)
            params = request.get("params", {})
            if not isinstance(params, Mapping):
                raise HostCommandError("Bridge params must be an object")
            result = _dispatch_to_main_thread(method, params)
            response = {"jsonrpc": "2.0", "id": request_id, "result": result}
        except (HostCommandError, UnicodeError, json.JSONDecodeError) as exc:
            response = {
                "jsonrpc": "2.0",
                "id": request_id,
                "error": {"code": "bridge_error", "message": str(exc)},
            }
        except Exception as exc:
            response = {
                "jsonrpc": "2.0",
                "id": request_id,
                "error": {
                    "code": "internal_error",
                    "message": "Bridge request failed: %s" % type(exc).__name__,
                },
            }
        self.wfile.write((json.dumps(response, separators=(",", ":")) + "\n").encode("utf-8"))


def _start_command_timer() -> None:
    global _command_timer
    if _command_timer is not None:
        return
    try:
        from PyQt5.QtCore import QTimer
    except ImportError:
        from PySide2.QtCore import QTimer
    _command_timer = QTimer()
    _command_timer.setInterval(10)
    _command_timer.timeout.connect(_drain_commands)
    _command_timer.start()


def start_bridge() -> None:
    """Start the authenticated bridge and UI-thread queue exactly once."""
    global _bridge_server, _bridge_thread, _bridge_token
    if _bridge_thread is not None and _bridge_thread.is_alive():
        return
    _bridge_token = _load_or_create_token()
    _start_command_timer()

    class _Server(socketserver.ThreadingTCPServer):
        allow_reuse_address = True
        daemon_threads = True
        request_queue_size = 16

    _bridge_server = _Server((BRIDGE_HOST, BRIDGE_PORT), _BridgeHandler)
    _bridge_thread = threading.Thread(
        target=_bridge_server.serve_forever,
        name="dcc-mcp-krita-bridge",
        daemon=True,
    )
    _bridge_thread.start()


def stop_bridge() -> None:
    """Stop bridge resources without touching the Krita application."""
    global _bridge_server, _bridge_thread, _command_timer
    if _bridge_server is not None:
        _bridge_server.shutdown()
        _bridge_server.server_close()
        _bridge_server = None
    if _bridge_thread is not None:
        _bridge_thread.join(timeout=1)
        _bridge_thread = None
    if _command_timer is not None:
        _command_timer.stop()
        _command_timer = None
