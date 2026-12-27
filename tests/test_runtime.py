"""Host-contract tests for the bundled Krita runtime."""

from __future__ import annotations

import importlib.util
import json
import socket
import socketserver
import sys
import threading
import time
import types
from pathlib import Path
from typing import Any

import pytest

RUNTIME_PATH = (
    Path(__file__).resolve().parents[1] / "bridge" / "krita-plugin" / "dcc_mcp_krita" / "runtime.py"
)


class FakeUuid:
    def __init__(self, value: str) -> None:
        self.value = value

    def toString(self) -> str:  # noqa: N802
        return self.value


class FakeNode:
    _counter = 0

    def __init__(self, name: str, node_type: str = "paintlayer") -> None:
        FakeNode._counter += 1
        self._id = "node-%d" % FakeNode._counter
        self._name = name
        self._type = node_type
        self._visible = True
        self._locked = False
        self._opacity = 255
        self._color_model = "RGBA"
        self._color_depth = "U8"
        self._children: list[FakeNode] = []
        self._parent: FakeNode | None = None
        self.pixel_write: tuple[bytes, int, int, int, int] | None = None
        self._pixels: bytearray | None = None
        self._doc_width = 0
        self._doc_height = 0
        self.events: list[str] | None = None

    def _ensure_buffer(self, width: int, height: int) -> bytearray:
        if self._pixels is None:
            self._doc_width = width
            self._doc_height = height
            self._pixels = bytearray(width * height * 4)
        return self._pixels

    def uniqueId(self) -> FakeUuid:  # noqa: N802
        return FakeUuid(self._id)

    def name(self) -> str:
        return self._name

    def setName(self, value: str) -> None:  # noqa: N802
        self._name = value

    def type(self) -> str:
        return self._type

    def visible(self) -> bool:
        return self._visible

    def setVisible(self, value: bool) -> None:  # noqa: N802
        self._visible = value

    def locked(self) -> bool:
        return self._locked

    def setLocked(self, value: bool) -> None:  # noqa: N802
        self._locked = value

    def opacity(self) -> int:
        return self._opacity

    def setOpacity(self, value: int) -> None:  # noqa: N802
        self._opacity = value

    def colorModel(self) -> str:  # noqa: N802
        return self._color_model

    def colorDepth(self) -> str:  # noqa: N802
        return self._color_depth

    def childNodes(self) -> list["FakeNode"]:  # noqa: N802
        return list(self._children)

    def parentNode(self) -> "FakeNode | None":  # noqa: N802
        return self._parent

    def addChildNode(self, node: "FakeNode", _above: Any) -> bool:  # noqa: N802
        node._parent = self
        self._children.append(node)
        return True

    def removeChildNode(self, node: "FakeNode") -> bool:  # noqa: N802
        if node not in self._children:
            return False
        self._children.remove(node)
        node._parent = None
        return True

    def setPixelData(  # noqa: N802
        self, value: bytes, x: int, y: int, width: int, height: int
    ) -> bool:
        raw = bytes(value)
        self.pixel_write = (raw, x, y, width, height)
        if self._doc_width > 0 and self._doc_height > 0:
            buf = self._ensure_buffer(self._doc_width, self._doc_height)
            for row in range(height):
                dst_start = ((y + row) * self._doc_width + x) * 4
                src_start = row * width * 4
                buf[dst_start : dst_start + width * 4] = raw[src_start : src_start + width * 4]
        return True

    def pixelData(self, x: int, y: int, width: int, height: int) -> bytes:  # noqa: N802
        if self.events is not None:
            self.events.append("node.pixelData")
        buf = self._ensure_buffer(self._doc_width or (x + width), self._doc_height or (y + height))
        out = bytearray(width * height * 4)
        for row in range(height):
            src_start = ((y + row) * self._doc_width + x) * 4
            dst_start = row * width * 4
            out[dst_start : dst_start + width * 4] = buf[src_start : src_start + width * 4]
        return bytes(out)


class FakeSelection:
    def __init__(self) -> None:
        self._x = 0
        self._y = 0
        self._width = 0
        self._height = 0
        self._mask: bytearray = bytearray()

    def select(self, x: int, y: int, width: int, height: int, value: int) -> None:
        self._x = x
        self._y = y
        self._width = width
        self._height = height
        self._mask = bytearray([value] * (width * height))

    def x(self) -> int:
        return self._x

    def y(self) -> int:
        return self._y

    def width(self) -> int:
        return self._width

    def height(self) -> int:
        return self._height

    def pixelData(self, x: int, y: int, width: int, height: int) -> bytes:  # noqa: N802
        if hasattr(self, "events") and self.events is not None:
            self.events.append("selection.pixelData")
        out = bytearray(width * height)
        for row in range(height):
            for col in range(width):
                sx = x + col - self._x
                sy = y + row - self._y
                if 0 <= sx < self._width and 0 <= sy < self._height:
                    out[row * width + col] = self._mask[sy * self._width + sx]
        return bytes(out)


class FakeFilter:
    def __init__(self, name: str) -> None:
        self.name = name

    def apply(self, node: FakeNode, x: int, y: int, width: int, height: int) -> bool:
        if self.name != "invert":
            return False
        raw = bytearray(node.pixelData(x, y, width, height))
        for offset in range(0, len(raw), 4):
            raw[offset] = 255 - raw[offset]
            raw[offset + 1] = 255 - raw[offset + 1]
            raw[offset + 2] = 255 - raw[offset + 2]
        return node.setPixelData(bytes(raw), x, y, width, height)


class FakeDocument:
    def __init__(self, width: int, height: int, name: str) -> None:
        self._width = width
        self._height = height
        self._name = name
        self._file_name = ""
        self._modified = False
        self._batchmode = False
        self._closed = False
        self._root = FakeNode("root", "grouplayer")
        self._active: FakeNode | None = None
        self._selection: FakeSelection | None = None
        self.flattened = False
        self.events: list[str] = []

    def name(self) -> str:
        return self._name

    def fileName(self) -> str:  # noqa: N802
        return self._file_name

    def width(self) -> int:
        return self._width

    def height(self) -> int:
        return self._height

    def resolution(self) -> int:
        return 300

    def colorModel(self) -> str:  # noqa: N802
        return "RGBA"

    def colorDepth(self) -> str:  # noqa: N802
        return "U8"

    def colorProfile(self) -> str:  # noqa: N802
        return "sRGB-elle-V2-srgbtrc.icc"

    def modified(self) -> bool:
        return self._modified

    def setModified(self, value: bool) -> None:  # noqa: N802
        self._modified = value

    def batchmode(self) -> bool:
        return self._batchmode

    def setBatchmode(self, value: bool) -> None:  # noqa: N802
        self._batchmode = value

    def rootNode(self) -> FakeNode:  # noqa: N802
        return self._root

    def activeNode(self) -> FakeNode | None:  # noqa: N802
        return self._active

    def setActiveNode(self, node: FakeNode) -> None:  # noqa: N802
        self._active = node

    def createNode(self, name: str, node_type: str) -> FakeNode:  # noqa: N802
        node = FakeNode(name, node_type)
        node._ensure_buffer(self._width, self._height)
        return node

    def selection(self) -> FakeSelection | None:
        return self._selection

    def setSelection(self, selection: FakeSelection | None) -> None:  # noqa: N802
        self._selection = selection

    def refreshProjection(self) -> None:  # noqa: N802
        self.events.append("refreshProjection")
        return None

    def waitForDone(self) -> None:  # noqa: N802
        self.events.append("waitForDone")
        return None

    def saveAs(self, path: str) -> bool:  # noqa: N802
        Path(path).write_bytes(b"fake-kra")
        self._file_name = path
        self._modified = False
        return True

    def exportImage(self, path: str, _options: Any) -> bool:  # noqa: N802
        Path(path).write_bytes(b"fake-png")
        return True

    def flatten(self) -> None:
        self.flattened = True
        self._root = FakeNode("flattened-root", "grouplayer")
        self._root._children = [FakeNode("flattened", "paintlayer")]

    def close(self) -> bool:
        self._closed = True
        return True


class FakeWindow:
    def __init__(self) -> None:
        self.views: list[FakeDocument] = []

    def addView(self, document: FakeDocument) -> None:  # noqa: N802
        self.views.append(document)


class FakeApp:
    def __init__(self) -> None:
        self._documents: list[FakeDocument] = []
        self.window = FakeWindow()

    def version(self) -> str:
        return "5.2.11"

    def documents(self) -> list[FakeDocument]:
        return [document for document in self._documents if not document._closed]

    def activeDocument(self) -> FakeDocument | None:  # noqa: N802
        documents = self.documents()
        return documents[-1] if documents else None

    def activeWindow(self) -> FakeWindow:  # noqa: N802
        return self.window

    def createDocument(  # noqa: N802
        self,
        width: int,
        height: int,
        name: str,
        _model: str,
        _depth: str,
        _profile: str,
        _resolution: float,
    ) -> FakeDocument:
        document = FakeDocument(width, height, name)
        self._documents.append(document)
        return document

    def openDocument(self, path: str) -> FakeDocument:  # noqa: N802
        document = FakeDocument(32, 32, Path(path).name)
        document._file_name = path
        self._documents.append(document)
        return document

    def filter(self, name: str) -> FakeFilter | None:
        if name == "invert":
            return FakeFilter(name)
        return None


class FakeInfoObject:
    def __init__(self) -> None:
        self.properties: dict[str, Any] = {}

    def setProperty(self, name: str, value: Any) -> None:  # noqa: N802
        self.properties[name] = value


@pytest.fixture
def runtime(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    spec = importlib.util.spec_from_file_location("_dcc_mcp_krita_runtime_test", RUNTIME_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)

    app = FakeApp()

    class FakeKrita:
        @staticmethod
        def instance() -> FakeApp:
            return app

    krita_module = types.ModuleType("krita")
    krita_module.Krita = FakeKrita  # type: ignore[attr-defined]
    krita_module.InfoObject = FakeInfoObject  # type: ignore[attr-defined]
    krita_module.Selection = FakeSelection  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "krita", krita_module)

    qt_core = types.ModuleType("PyQt5.QtCore")
    qt_core.QByteArray = bytearray  # type: ignore[attr-defined]
    pyqt = types.ModuleType("PyQt5")
    pyqt.QtCore = qt_core  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "PyQt5", pyqt)
    monkeypatch.setitem(sys.modules, "PyQt5.QtCore", qt_core)
    monkeypatch.setenv("DCC_MCP_KRITA_ALLOWED_ROOTS", str(tmp_path))
    return module, app


def test_full_document_layer_save_export_and_close(runtime, tmp_path: Path) -> None:
    module, _app = runtime
    created = module._execute_command(
        "krita.create_document", {"width": 16, "height": 8, "name": "Texture"}
    )
    document_id = created["document_id"]
    layer = module._execute_command(
        "krita.create_paint_layer", {"document_id": document_id, "name": "Base Color"}
    )
    node_id = layer["node_id"]

    filled = module._execute_command(
        "krita.fill_rectangle",
        {
            "document_id": document_id,
            "node_id": node_id,
            "x": 2,
            "y": 1,
            "width": 3,
            "height": 2,
            "color": [10, 20, 30, 40],
        },
    )
    assert filled["width"] == 3
    document = _app.documents()[0]
    node = document.activeNode()
    assert node is not None
    assert node.pixel_write == (bytes((30, 20, 10, 40)) * 6, 2, 1, 3, 2)

    changed = module._execute_command(
        "krita.set_layer_properties",
        {"document_id": document_id, "node_id": node_id, "name": "Albedo", "opacity": 200},
    )
    assert changed["changed"] == ["name", "opacity"]
    inspected = module._execute_command("krita.inspect_document", {"document_id": document_id})
    assert inspected["layer_count"] == 1
    assert inspected["layers"][0]["name"] == "Albedo"

    kra = tmp_path / "texture.kra"
    saved = module._execute_command(
        "krita.save_document", {"document_id": document_id, "path": str(kra)}
    )
    assert saved["bytes"] == len(b"fake-kra")
    assert len(saved["sha256"]) == 64
    png = tmp_path / "texture.png"
    exported = module._execute_command(
        "krita.export_document", {"document_id": document_id, "path": str(png)}
    )
    assert exported["bytes"] == len(b"fake-png")
    assert len(exported["sha256"]) == 64
    closed = module._execute_command("krita.close_document", {"document_id": document_id})
    assert closed["closed"] is True


def test_destructive_commands_require_explicit_confirmation(runtime) -> None:
    module, app = runtime
    created = module._execute_command(
        "krita.create_document", {"width": 8, "height": 8, "name": "Unsafe"}
    )
    document_id = created["document_id"]
    document = app.documents()[0]
    document.setModified(True)
    with pytest.raises(module.HostCommandError, match="discard_changes"):
        module._execute_command("krita.close_document", {"document_id": document_id})
    with pytest.raises(module.HostCommandError, match="confirm=true"):
        module._execute_command("krita.flatten_document", {"document_id": document_id})
    flattened = module._execute_command(
        "krita.flatten_document", {"document_id": document_id, "confirm": True}
    )
    assert flattened["flattened"] is True
    assert flattened["document_id"] != document_id
    closed = module._execute_command(
        "krita.close_document", {"document_id": document_id, "discard_changes": True}
    )
    assert closed["closed"] is True


def test_delete_layer_and_output_root_enforcement(runtime, tmp_path: Path) -> None:
    module, _app = runtime
    created = module._execute_command(
        "krita.create_document", {"width": 8, "height": 8, "name": "Layers"}
    )
    document_id = created["document_id"]
    layer = module._execute_command(
        "krita.create_paint_layer", {"document_id": document_id, "name": "Temporary"}
    )
    deleted = module._execute_command(
        "krita.delete_layer",
        {"document_id": document_id, "node_id": layer["node_id"]},
    )
    assert deleted["deleted"] is True
    with pytest.raises(module.HostCommandError, match="outside"):
        module._execute_command(
            "krita.export_document",
            {"document_id": document_id, "path": str(tmp_path.parent / "outside.png")},
        )


def test_dispatch_executes_on_pump_thread(runtime) -> None:
    module, _app = runtime
    result: dict[str, Any] = {}

    def request() -> None:
        result.update(module._dispatch_to_main_thread("krita.get_status", {}))

    thread = threading.Thread(target=request)
    thread.start()
    deadline = time.monotonic() + 2
    while thread.is_alive() and time.monotonic() < deadline:
        module._drain_commands()
        time.sleep(0.01)
    thread.join(timeout=1)
    assert result["main_thread_id"] == threading.get_ident()
    assert result["command_count"] == 19
    assert result["python_version"] == sys.version.split()[0]


def test_bridge_rejects_invalid_token_without_dispatch(runtime) -> None:
    module, _app = runtime
    module._bridge_token = "x" * 32

    class Server(socketserver.ThreadingTCPServer):
        allow_reuse_address = True
        daemon_threads = True

    server = Server(("127.0.0.1", 0), module._BridgeHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with socket.create_connection(server.server_address, timeout=2) as connection:
            request = {
                "jsonrpc": "2.0",
                "id": "request-1",
                "token": "wrong" * 8,
                "method": "krita.get_status",
                "params": {},
            }
            connection.sendall((json.dumps(request) + "\n").encode())
            response = json.loads(connection.makefile("r", encoding="utf-8").readline())
        assert response["id"] == "request-1"
        assert response["error"]["message"] == "Bridge authentication failed"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=1)


def test_selection_read_pixels_and_invert_filter(runtime) -> None:
    module, app = runtime
    created = module._execute_command(
        "krita.create_document", {"width": 4, "height": 4, "name": "FilterSlice"}
    )
    doc_id = created["document_id"]
    layer = module._execute_command(
        "krita.create_paint_layer", {"document_id": doc_id, "name": "Base"}
    )
    node_id = layer["node_id"]
    module._execute_command(
        "krita.fill_rectangle",
        {
            "document_id": doc_id,
            "node_id": node_id,
            "x": 0,
            "y": 0,
            "width": 4,
            "height": 4,
            "color": [20, 40, 60, 255],
        },
    )

    inspected_empty = module._execute_command("krita.inspect_document", {"document_id": doc_id})
    assert inspected_empty["selection"] == {
        "active": False,
        "x": 0,
        "y": 0,
        "width": 0,
        "height": 0,
    }

    selected = module._execute_command(
        "krita.set_selection",
        {"document_id": doc_id, "mode": "rect", "x": 1, "y": 1, "width": 2, "height": 2},
    )
    assert selected["selection"] == {
        "active": True,
        "x": 1,
        "y": 1,
        "width": 2,
        "height": 2,
    }
    inspected = module._execute_command("krita.inspect_document", {"document_id": doc_id})
    assert inspected["selection"]["active"] is True

    applied = module._execute_command(
        "krita.apply_filter",
        {"document_id": doc_id, "node_id": node_id, "filter_name": "invert"},
    )
    assert applied["selection_applied"] is True
    assert applied["region"] == {"x": 1, "y": 1, "width": 2, "height": 2}
    assert applied["changed_pixels"] == 4
    assert applied["before"]["first_pixel_rgba"] == [20, 40, 60, 255]
    assert applied["after"]["first_pixel_rgba"] == [235, 215, 195, 255]
    assert applied["before"]["sha256"] != applied["after"]["sha256"]

    outside = module._execute_command(
        "krita.read_pixels",
        {"document_id": doc_id, "node_id": node_id, "x": 0, "y": 0, "width": 1, "height": 1},
    )
    assert outside["first_pixel_rgba"] == [20, 40, 60, 255]

    inside = module._execute_command(
        "krita.read_pixels",
        {"document_id": doc_id, "node_id": node_id, "x": 1, "y": 1, "width": 2, "height": 2},
    )
    assert inside["sha256"] == applied["after"]["sha256"]

    # Partial selection mask blends proportionally instead of overwriting unselected pixels.
    doc = app.documents()[0]
    sel = FakeSelection()
    sel.select(0, 0, 2, 1, 128)
    doc.setSelection(sel)
    blended = module._execute_command(
        "krita.apply_filter",
        {"document_id": doc_id, "node_id": node_id, "filter_name": "invert"},
    )
    assert blended["selection_applied"] is True
    assert blended["changed_pixels"] == 2
    assert 20 < blended["after"]["first_pixel_rgba"][0] < 235

    cleared = module._execute_command(
        "krita.set_selection", {"document_id": doc_id, "mode": "none"}
    )
    assert cleared["selection"]["active"] is False

    all_sel = module._execute_command("krita.set_selection", {"document_id": doc_id, "mode": "all"})
    assert all_sel["selection"] == {"active": True, "x": 0, "y": 0, "width": 4, "height": 4}


def test_selection_filter_and_pixel_validation_errors(runtime) -> None:
    module, _app = runtime
    created = module._execute_command(
        "krita.create_document", {"width": 4, "height": 4, "name": "Validation"}
    )
    doc_id = created["document_id"]
    group = _app.documents()[0].createNode("Group", "grouplayer")
    _app.documents()[0].rootNode().addChildNode(group, None)
    group_id = group.uniqueId().toString()
    layer = module._execute_command(
        "krita.create_paint_layer", {"document_id": doc_id, "name": "Paint"}
    )
    node_id = layer["node_id"]

    with pytest.raises(module.HostCommandError, match="mode must be"):
        module._execute_command("krita.set_selection", {"document_id": doc_id, "mode": "feather"})
    with pytest.raises(module.HostCommandError, match="width must be between"):
        module._execute_command(
            "krita.set_selection",
            {"document_id": doc_id, "mode": "rect", "x": 3, "y": 0, "width": 2, "height": 1},
        )
    with pytest.raises(module.HostCommandError, match="Unsupported filter_name"):
        module._execute_command(
            "krita.apply_filter",
            {"document_id": doc_id, "node_id": node_id, "filter_name": "python_eval"},
        )
    with pytest.raises(module.HostCommandError, match="all be provided together"):
        module._execute_command(
            "krita.read_pixels",
            {"document_id": doc_id, "node_id": node_id, "x": 0, "width": 2},
        )
    with pytest.raises(module.HostCommandError, match="paint layer"):
        module._execute_command(
            "krita.apply_filter",
            {"document_id": doc_id, "node_id": group_id, "filter_name": "invert"},
        )
    with pytest.raises(module.HostCommandError, match="paint layer"):
        module._execute_command(
            "krita.read_pixels",
            {"document_id": doc_id, "node_id": group_id},
        )


def test_rejects_non_rgba_u8_layer_in_rgba_u8_document(runtime) -> None:
    module, app = runtime
    created = module._execute_command(
        "krita.create_document", {"width": 4, "height": 4, "name": "MixedColorspace"}
    )
    doc_id = created["document_id"]
    layer = module._execute_command(
        "krita.create_paint_layer", {"document_id": doc_id, "name": "Gray16"}
    )
    node_id = layer["node_id"]
    doc = app.documents()[0]
    node = doc.rootNode().childNodes()[0]
    node._color_model = "GRAYA"
    node._color_depth = "U16"

    for method, extra in (
        ("krita.read_pixels", {}),
        ("krita.apply_filter", {"filter_name": "invert"}),
        (
            "krita.fill_rectangle",
            {"x": 0, "y": 0, "width": 1, "height": 1, "color": [10, 20, 30, 255]},
        ),
    ):
        with pytest.raises(module.HostCommandError, match="RGBA/U8 paint layer"):
            module._execute_command(method, {"document_id": doc_id, "node_id": node_id, **extra})


def test_apply_filter_rejects_locked_layer_without_mutating_document(
    runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    module, app = runtime
    created = module._execute_command(
        "krita.create_document", {"width": 4, "height": 4, "name": "LockedLayer"}
    )
    doc_id = created["document_id"]
    layer = module._execute_command(
        "krita.create_paint_layer", {"document_id": doc_id, "name": "Locked"}
    )
    node_id = layer["node_id"]
    doc = app.documents()[0]
    node = doc.rootNode().childNodes()[0]
    node.setLocked(True)
    doc.setModified(False)

    apply_calls = 0

    def fail_if_called(*_args: Any, **_kwargs: Any) -> None:
        nonlocal apply_calls
        apply_calls += 1

    monkeypatch.setattr(FakeFilter, "apply", fail_if_called)
    with pytest.raises(module.HostCommandError, match="unlocked paint layer"):
        module._execute_command(
            "krita.apply_filter",
            {"document_id": doc_id, "node_id": node_id, "filter_name": "invert"},
        )
    assert apply_calls == 0
    assert doc.modified() is False


def test_wait_for_done_precedes_pixel_and_selection_reads(runtime) -> None:
    module, app = runtime
    created = module._execute_command(
        "krita.create_document", {"width": 4, "height": 4, "name": "SyncOrder"}
    )
    doc_id = created["document_id"]
    layer = module._execute_command(
        "krita.create_paint_layer", {"document_id": doc_id, "name": "Base"}
    )
    node_id = layer["node_id"]
    doc = app.documents()[0]
    node = doc.rootNode().childNodes()[0]
    sel = FakeSelection()
    sel.select(0, 0, 2, 2, 255)
    doc.setSelection(sel)

    node.events = doc.events
    sel.events = doc.events  # type: ignore[attr-defined]

    doc.events.clear()
    module._execute_command("krita.read_pixels", {"document_id": doc_id, "node_id": node_id})
    assert doc.events[0] == "waitForDone"
    assert doc.events.index("waitForDone") < doc.events.index("node.pixelData")

    doc.events.clear()
    module._execute_command(
        "krita.apply_filter",
        {"document_id": doc_id, "node_id": node_id, "filter_name": "invert"},
    )
    sel_idx = doc.events.index("selection.pixelData")
    assert "waitForDone" in doc.events[:sel_idx]
    before_idx = doc.events.index("node.pixelData", sel_idx)
    assert "waitForDone" in doc.events[sel_idx:before_idx]
    last_pixel_idx = len(doc.events) - 1 - doc.events[::-1].index("node.pixelData")
    assert "waitForDone" in doc.events[before_idx:last_pixel_idx]


@pytest.mark.parametrize("failure_mode", ["return_false", "raise"])
def test_apply_filter_restores_pixels_when_mask_composite_fails(runtime, failure_mode: str) -> None:
    module, app = runtime
    created = module._execute_command(
        "krita.create_document", {"width": 4, "height": 4, "name": "Rollback"}
    )
    doc_id = created["document_id"]
    layer = module._execute_command(
        "krita.create_paint_layer", {"document_id": doc_id, "name": "Paint"}
    )
    node_id = layer["node_id"]
    module._execute_command(
        "krita.fill_rectangle",
        {
            "document_id": doc_id,
            "node_id": node_id,
            "x": 0,
            "y": 0,
            "width": 4,
            "height": 4,
            "color": [20, 40, 60, 255],
        },
    )
    doc = app.documents()[0]
    node = doc.rootNode().childNodes()[0]
    before_bytes = bytes(node.pixelData(0, 0, 4, 4))

    sel = FakeSelection()
    sel.select(0, 0, 2, 2, 128)
    doc.setSelection(sel)
    doc.setModified(False)

    real_set_pixel_data = node.setPixelData
    calls = 0

    def fail_composite_once(value: bytes, x: int, y: int, width: int, height: int) -> bool:
        nonlocal calls
        calls += 1
        # Call 1 comes from FakeFilter.apply; call 2 is the masked composite write.
        if calls == 2:
            if failure_mode == "raise":
                raise RuntimeError("simulated mask write error")
            return False
        return real_set_pixel_data(value, x, y, width, height)

    node.setPixelData = fail_composite_once  # type: ignore[method-assign]
    doc.events.clear()
    with pytest.raises(module.HostCommandError, match="composite masked filter pixels"):
        module._execute_command(
            "krita.apply_filter",
            {"document_id": doc_id, "node_id": node_id, "filter_name": "invert"},
        )
    assert calls == 3
    assert bytes(node.pixelData(0, 0, 4, 4)) == before_bytes
    assert "refreshProjection" in doc.events
    assert doc.modified() is False


def test_flatten_document_aliases_survive_more_than_eight_flattens_and_clean_on_close(
    runtime,
) -> None:
    module, _app = runtime
    created = module._execute_command(
        "krita.create_document", {"width": 4, "height": 4, "name": "MultiFlatten"}
    )
    original_id = created["document_id"]
    latest_id = original_id
    for _ in range(10):
        flattened = module._execute_command(
            "krita.flatten_document", {"document_id": original_id, "confirm": True}
        )
        assert flattened["document_id"] != latest_id
        latest_id = flattened["document_id"]

    inspected = module._execute_command("krita.inspect_document", {"document_id": original_id})
    assert inspected["document_id"] == latest_id

    closed = module._execute_command(
        "krita.close_document", {"document_id": original_id, "discard_changes": True}
    )
    assert closed["closed"] is True
    assert closed["document_id"] == latest_id
    assert original_id not in module._document_id_aliases
    assert module._document_id_aliases == {}
