"""Pure-Linux Apple Flat `.pkg` installer builder, BOMStore v1 generator, signer, and verifier.

Builds genuine Apple Flat `.pkg` archives (XAR v1 + zlib TOC + SHA-1 checksums +
gzip-compressed CPIO ODC Payload + Apple BOMStore v1 Bom + PackageInfo XML +
optional Scripts + optional Distribution product XML) with zero macOS tools.
"""

from __future__ import annotations

import base64
import datetime
import gzip
import hashlib
import io
import os
import plistlib
import re
import shutil
import stat
import struct
import tempfile
import xml.etree.ElementTree as ET
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping
from xml.sax.saxutils import escape as xml_escape

import src.common as _common
from src.common import (
    is_drvfs_or_9p_path,
    is_wsl_environment,
    log_info,
    log_warn,
    register_scrub_path,
    run_cmd,
    which_linux_tool,
)
from src.fetch_apple_clt import (
    CPIO_TRAILER,
    XAR_MAGIC,
    iter_cpio_odc,
    iter_pbzx_chunks,
    iter_xar_payloads,
)

BOM_MAGIC = b"BOMStore"
BOM_HEADER_SIZE = 512
BOM_TYPE_FILE = 1
BOM_TYPE_DIR = 2
BOM_TYPE_SYMLINK = 3

_MACHO_MAGICS = frozenset(
    {
        b"\xfe\xed\xfa\xce",
        b"\xce\xfa\xed\xfe",
        b"\xfe\xed\xfa\xcf",
        b"\xcf\xfa\xed\xfe",
        b"\xca\xfe\xba\xbe",
        b"\xbe\xba\xfe\xca",
        b"\xca\xfe\xba\xbf",
        b"\xbf\xba\xfe\xca",
    }
)


@dataclass(frozen=True)
class _PayloadNode:
    """Single filesystem entry recorded into CPIO ODC Payload and Apple BOMStore."""

    rel_path: str  # "." or "./MyApp.app/..."
    parent_path: str  # "" for root ".", otherwise parent rel_path
    basename: str  # "." for root, otherwise final path component
    mode: int  # Full POSIX st_mode (file type + permission bits)
    mtime: int
    size: int
    data: bytes  # Regular file bytes, symlink target bytes, or b"" for dir

    @property
    def is_dir(self) -> bool:
        return (self.mode & 0o170000) == 0o040000

    @property
    def is_regular(self) -> bool:
        return (self.mode & 0o170000) == 0o100000

    @property
    def is_symlink(self) -> bool:
        return (self.mode & 0o170000) == 0o120000


def _looks_like_macho(path: Path) -> bool:
    try:
        with open(path, "rb") as fh:
            return fh.read(4) in _MACHO_MAGICS
    except OSError:
        return False


def _is_executable_payload_file(rel_posix: str, path: Path) -> bool:
    parts = rel_posix.split("/")
    if "MacOS" in parts and "Contents" in parts:
        return True
    if path.suffix.lower() in (".dylib", ".so", ".sh", ".command"):
        return True
    if _looks_like_macho(path):
        return True
    return False


def _collect_payload_nodes(
    source_path: Path,
    *,
    include_root_name: bool = True,
    force_scripts_exec: bool = False,
) -> list[_PayloadNode]:
    """Walk source_path deterministically without dereferencing symlinks."""
    if not source_path.exists() and not source_path.is_symlink():
        raise FileNotFoundError(f"Package payload source not found: {source_path}")

    now_ts = int(source_path.lstat().st_mtime)
    nodes: list[_PayloadNode] = [
        _PayloadNode(
            rel_path=".",
            parent_path="",
            basename=".",
            mode=0o040755,
            mtime=now_ts,
            size=0,
            data=b"",
        )
    ]

    def _add_path(fs_path: Path, rel_posix: str) -> None:
        st = os.lstat(fs_path)
        parent = rel_posix.rsplit("/", 1)[0] if "/" in rel_posix else "."
        base = rel_posix.rsplit("/", 1)[-1]
        mtime = int(st.st_mtime)

        if stat.S_ISLNK(st.st_mode):
            target_bytes = os.readlink(fs_path).encode("utf-8")
            nodes.append(
                _PayloadNode(
                    rel_path=rel_posix,
                    parent_path=parent,
                    basename=base,
                    mode=0o120755,
                    mtime=mtime,
                    size=len(target_bytes),
                    data=target_bytes,
                )
            )
        elif stat.S_ISDIR(st.st_mode):
            if os.name == "nt":
                perm = 0o755
            else:
                perm = stat.S_IMODE(st.st_mode) or 0o755
            nodes.append(
                _PayloadNode(
                    rel_path=rel_posix,
                    parent_path=parent,
                    basename=base,
                    mode=0o040000 | (perm & 0o7777),
                    mtime=mtime,
                    size=0,
                    data=b"",
                )
            )
        elif stat.S_ISREG(st.st_mode):
            raw = fs_path.read_bytes()
            perm = stat.S_IMODE(st.st_mode)
            if force_scripts_exec:
                perm = 0o755
            elif _is_executable_payload_file(rel_posix, fs_path):
                perm = 0o755 if os.name == "nt" else (perm | 0o755)
            elif os.name == "nt":
                perm = 0o644
            else:
                perm = perm or 0o644
            nodes.append(
                _PayloadNode(
                    rel_path=rel_posix,
                    parent_path=parent,
                    basename=base,
                    mode=0o100000 | (perm & 0o7777),
                    mtime=mtime,
                    size=len(raw),
                    data=raw,
                )
            )

    if source_path.is_file() or source_path.is_symlink():
        _add_path(source_path, f"./{source_path.name}")
        return nodes

    prefix = f"./{source_path.name}" if include_root_name else "."
    if include_root_name:
        _add_path(source_path, prefix)

    for current, dirnames, filenames in os.walk(source_path, followlinks=False):
        cur_path = Path(current)
        dirnames.sort()
        filenames.sort()

        kept_dirs: list[str] = []
        for dirname in dirnames:
            child = cur_path / dirname
            rel_sub = child.relative_to(source_path).as_posix()
            rel_posix = f"{prefix}/{rel_sub}" if prefix != "." else f"./{rel_sub}"
            _add_path(child, rel_posix)
            if not child.is_symlink():
                kept_dirs.append(dirname)
        dirnames[:] = kept_dirs

        for filename in filenames:
            child = cur_path / filename
            rel_sub = child.relative_to(source_path).as_posix()
            rel_posix = f"{prefix}/{rel_sub}" if prefix != "." else f"./{rel_sub}"
            _add_path(child, rel_posix)

    return nodes


def build_cpio_odc_gz(nodes: list[_PayloadNode]) -> bytes:
    """Serialize payload nodes into a gzip-compressed POSIX cpio ODC (`070707`) stream."""
    out = bytearray()
    for ino, node in enumerate(nodes, start=1):
        name_bytes = node.rel_path.encode("utf-8") + b"\x00"
        nlink = 2 if node.is_dir else 1
        data = node.data if not node.is_dir else b""
        hdr = (
            f"070707"
            f"{0:06o}"
            f"{ino & 0o777777:06o}"
            f"{node.mode & 0o777777:06o}"
            f"{0:06o}"
            f"{0:06o}"
            f"{nlink:06o}"
            f"{0:06o}"
            f"{max(0, node.mtime) & 0o77777777777:011o}"
            f"{len(name_bytes):06o}"
            f"{len(data):011o}"
        ).encode("ascii")
        if len(hdr) != 76:
            raise ValueError(f"Unexpected cpio ODC header length {len(hdr)} for {node.rel_path}")
        out.extend(hdr)
        out.extend(name_bytes)
        out.extend(data)

    trailer_name = CPIO_TRAILER.encode("ascii") + b"\x00"
    trailer_hdr = (
        f"070707"
        f"{0:06o}{0:06o}{0:06o}{0:06o}{0:06o}"
        f"{1:06o}{0:06o}{0:011o}"
        f"{len(trailer_name):06o}{0:011o}"
    ).encode("ascii")
    out.extend(trailer_hdr)
    out.extend(trailer_name)
    return gzip.compress(bytes(out), mtime=0)


def generate_bom_bytes(nodes: list[_PayloadNode]) -> bytes:
    """Generate a valid big-endian Apple `BOMStore` v1 binary Bill of Materials.

    Produces a spec-compliant `BOMHeader` (512 bytes), `BOMBlockTable` + `BOMFreeList`,
    `BOMVars` (`Paths`, `BomInfo`, `HLIndex`, `Size64`, `VIndex`), `BOMTree`, `BOMPaths`
    B-tree leaves/internal nodes, `BOMPathInfo1`/`BOMPathInfo2`, and `BOMFile` entries.
    """
    # Slot 0 in BOMBlockTable is reserved as NULL (address=0, length=0).
    block_payloads: list[bytes] = [b""]

    def alloc_block(payload: bytes) -> int:
        idx = len(block_payloads)
        block_payloads.append(payload)
        return idx

    # Assign monotonic BOM node IDs (root "." gets id=1, parent=0).
    id_by_path: dict[str, int] = {}
    path_pairs: list[tuple[int, int]] = []  # (info1_block_idx, file_block_idx)
    regular_file_count = 0

    for entry_id, node in enumerate(nodes, start=1):
        id_by_path[node.rel_path] = entry_id
        parent_id = 0 if node.rel_path == "." else id_by_path.get(node.parent_path, 1)

        if node.is_dir:
            bom_type = BOM_TYPE_DIR
            info2 = struct.pack(
                ">BBHHIIIIB",
                bom_type,
                1,  # unknown0
                3,  # architecture (universal/generic)
                node.mode & 0xFFFF,
                0,  # uid (root)
                0,  # gid (wheel)
                max(0, node.mtime) & 0xFFFFFFFF,
                0,  # size
                1,  # unknown1
            )
        elif node.is_symlink:
            bom_type = BOM_TYPE_SYMLINK
            cksum = zlib.crc32(node.data) & 0xFFFFFFFF
            link_bytes = node.data + b"\x00"
            info2 = (
                struct.pack(
                    ">BBHHIIIIBII",
                    bom_type,
                    1,
                    3,
                    node.mode & 0xFFFF,
                    0,
                    0,
                    max(0, node.mtime) & 0xFFFFFFFF,
                    node.size & 0xFFFFFFFF,
                    1,
                    cksum,
                    len(link_bytes),
                )
                + link_bytes
            )
        else:
            bom_type = BOM_TYPE_FILE
            regular_file_count += 1
            cksum = zlib.crc32(node.data) & 0xFFFFFFFF
            info2 = struct.pack(
                ">BBHHIIIIBI",
                bom_type,
                1,
                3,
                node.mode & 0xFFFF,
                0,
                0,
                max(0, node.mtime) & 0xFFFFFFFF,
                node.size & 0xFFFFFFFF,
                1,
                cksum,
            )

        info2_idx = alloc_block(info2)
        info1_idx = alloc_block(struct.pack(">II", entry_id, info2_idx))
        file_idx = alloc_block(
            struct.pack(">I", parent_id) + node.basename.encode("utf-8") + b"\x00"
        )
        path_pairs.append((info1_idx, file_idx))

    # Build BOMPaths B-tree (chunk leaves at 256 entries so large bundles stay well-formed).
    leaf_chunk_size = 256
    chunks = [
        path_pairs[i : i + leaf_chunk_size]
        for i in range(0, len(path_pairs), leaf_chunk_size)
    ] or [[]]

    leaf_indices: list[int] = [alloc_block(b"") for _ in chunks]
    for pos, (leaf_idx, chunk) in enumerate(zip(leaf_indices, chunks)):
        prev_idx = leaf_indices[pos - 1] if pos > 0 else 0
        next_idx = leaf_indices[pos + 1] if pos + 1 < len(leaf_indices) else 0
        leaf_buf = bytearray(struct.pack(">HHII", 1, len(chunk), next_idx, prev_idx))
        for info1_idx, file_idx in chunk:
            leaf_buf.extend(struct.pack(">II", info1_idx, file_idx))
        block_payloads[leaf_idx] = bytes(leaf_buf)

    if len(leaf_indices) == 1:
        root_paths_idx = leaf_indices[0]
    else:
        internal_buf = bytearray(struct.pack(">HHII", 0, len(leaf_indices), 0, 0))
        for pos, leaf_idx in enumerate(leaf_indices):
            key_file_idx = chunks[pos][0][1] if chunks[pos] else 0
            internal_buf.extend(struct.pack(">II", leaf_idx, key_file_idx))
        root_paths_idx = alloc_block(bytes(internal_buf))

    paths_tree_idx = alloc_block(
        struct.pack(">4sIIIIB", b"tree", 1, root_paths_idx, 4096, len(nodes), 0)
    )
    bom_info_idx = alloc_block(
        struct.pack(">IIIIIII", 1, len(nodes), 1, 0, 0, regular_file_count, 0)
    )

    def _alloc_empty_tree() -> int:
        empty_leaf = alloc_block(struct.pack(">HHII", 1, 0, 0, 0))
        return alloc_block(struct.pack(">4sIIIIB", b"tree", 1, empty_leaf, 4096, 0, 0))

    hlindex_idx = _alloc_empty_tree()
    size64_idx = _alloc_empty_tree()
    vindex_idx = _alloc_empty_tree()

    # Lay out data blocks starting immediately after the 512-byte BOMHeader.
    data_region = bytearray()
    block_table_entries: list[tuple[int, int]] = [(0, 0)]
    cursor = BOM_HEADER_SIZE
    for payload in block_payloads[1:]:
        block_table_entries.append((cursor, len(payload)))
        data_region.extend(payload)
        cursor += len(payload)

    index_offset = cursor
    block_table = bytearray(struct.pack(">I", len(block_table_entries)))
    for addr, length in block_table_entries:
        block_table.extend(struct.pack(">II", addr, length))
    # Append BOMFreeList (0 free entries + 2 null sentinel pairs).
    block_table.extend(struct.pack(">I", 0))
    block_table.extend(struct.pack(">IIII", 0, 0, 0, 0))
    index_length = len(block_table)

    vars_list: list[tuple[bytes, int]] = [
        (b"Paths", paths_tree_idx),
        (b"HLIndex", hlindex_idx),
        (b"Size64", size64_idx),
        (b"BomInfo", bom_info_idx),
        (b"VIndex", vindex_idx),
    ]
    vars_offset = index_offset + index_length
    vars_buf = bytearray(struct.pack(">I", len(vars_list)))
    for var_name, var_block_idx in vars_list:
        vars_buf.extend(struct.pack(">IB", var_block_idx, len(var_name)))
        vars_buf.extend(var_name)
    vars_length = len(vars_buf)

    num_allocated_blocks = len(block_table_entries) - 1
    header_core = struct.pack(
        ">8sIIIIII",
        BOM_MAGIC,
        1,
        num_allocated_blocks,
        index_offset,
        index_length,
        vars_offset,
        vars_length,
    )
    header = header_core + b"\x00" * (BOM_HEADER_SIZE - len(header_core))
    return header + bytes(data_region) + bytes(block_table) + bytes(vars_buf)


def _build_bom(source_path: Path, nodes: list[_PayloadNode], work_dir: Path) -> bytes:
    """Build Bom using `mkbom` if available on Linux PATH, else pure-Python BOMStore v1."""
    mkbom = which_linux_tool("mkbom")
    if mkbom and os.name != "nt":
        stage_dir = Path(tempfile.mkdtemp(prefix="pkg-bom-stage-", dir=str(work_dir)))
        bom_out = work_dir / "Bom.tmp"
        try:
            dst = stage_dir / source_path.name
            if source_path.is_dir():
                shutil.copytree(source_path, dst, symlinks=True)
            else:
                shutil.copy2(source_path, dst)
            proc = run_cmd(
                [mkbom, "-u", "0", "-g", "0", str(stage_dir), str(bom_out)],
                check=False,
                capture_output=True,
            )
            if proc.returncode == 0 and bom_out.is_file():
                raw = bom_out.read_bytes()
                if raw.startswith(BOM_MAGIC):
                    return raw
        except OSError:
            pass
        finally:
            shutil.rmtree(stage_dir, ignore_errors=True)
            bom_out.unlink(missing_ok=True)
    return generate_bom_bytes(nodes)


def _detect_bundle_metadata(source_path: Path) -> dict[str, str]:
    """Read optional bundle Info.plist metadata for PackageInfo <bundle> tag."""
    if not source_path.is_dir():
        return {}
    info_plist = source_path / "Contents" / "Info.plist"
    if not info_plist.is_file():
        return {}
    try:
        data = plistlib.loads(info_plist.read_bytes())
        if isinstance(data, dict):
            return {
                "id": str(data.get("CFBundleIdentifier") or "").strip(),
                "version": str(data.get("CFBundleVersion") or "").strip(),
                "short_version": str(data.get("CFBundleShortVersionString") or "").strip(),
            }
    except Exception:
        pass
    return {}


def _build_package_info_xml(
    *,
    bundle_id: str,
    version: str,
    install_location: str,
    num_files: int,
    install_kbytes: int,
    source_path: Path,
    script_names: list[str],
) -> bytes:
    lines: list[str] = [
        '<?xml version="1.0" encoding="utf-8"?>',
        (
            f'<pkg-info format-version="2" identifier="{xml_escape(bundle_id)}" '
            f'version="{xml_escape(version)}" '
            f'install-location="{xml_escape(install_location)}" auth="root">'
        ),
        f'  <payload numberOfFiles="{num_files}" installKBytes="{install_kbytes}"/>',
    ]

    bundle_meta = _detect_bundle_metadata(source_path)
    if bundle_meta.get("id"):
        b_id = xml_escape(bundle_meta["id"])
        b_ver = xml_escape(bundle_meta.get("version") or version)
        b_short = xml_escape(bundle_meta.get("short_version") or version)
        b_path = xml_escape(f"./{source_path.name}")
        lines.append(
            f'  <bundle id="{b_id}" CFBundleIdentifier="{b_id}" '
            f'path="{b_path}" CFBundleVersion="{b_ver}" '
            f'CFBundleShortVersionString="{b_short}"/>'
        )
        lines.append("  <bundle-version>")
        lines.append(f'    <bundle id="{b_id}"/>')
        lines.append("  </bundle-version>")

    if script_names:
        lines.append("  <scripts>")
        if "preinstall" in script_names:
            lines.append('    <preinstall file="./preinstall"/>')
        if "postinstall" in script_names:
            lines.append('    <postinstall file="./postinstall"/>')
        lines.append("  </scripts>")

    lines.append("</pkg-info>")
    return ("\n".join(lines) + "\n").encode("utf-8")


def _build_distribution_xml(
    *,
    title: str,
    bundle_id: str,
    version: str,
    install_kbytes: int,
    component_pkg_name: str,
) -> bytes:
    esc_title = xml_escape(title)
    esc_id = xml_escape(bundle_id)
    esc_ver = xml_escape(version)
    esc_comp = xml_escape(component_pkg_name)
    xml_text = (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<installer-gui-script minSpecVersion="1">\n'
        f"  <title>{esc_title}</title>\n"
        '  <options customize="never" require-scripts="false" hostArchitectures="arm64,x86_64"/>\n'
        "  <choices-outline>\n"
        '    <line choice="default">\n'
        f'      <line choice="{esc_id}"/>\n'
        "    </line>\n"
        "  </choices-outline>\n"
        '  <choice id="default"/>\n'
        f'  <choice id="{esc_id}" visible="false">\n'
        f'    <pkg-ref id="{esc_id}"/>\n'
        "  </choice>\n"
        f'  <pkg-ref id="{esc_id}" version="{esc_ver}" '
        f'installKBytes="{install_kbytes}" auth="root">#{esc_comp}</pkg-ref>\n'
        "</installer-gui-script>\n"
    )
    return xml_text.encode("utf-8")


@dataclass(frozen=True)
class _XarEntry:
    name: str
    data: bytes | None = None  # None indicates a directory node
    mode: str = "0644"
    children: tuple["_XarEntry", ...] = ()


def _build_xar_archive(entries: list[_XarEntry]) -> bytes:
    """Pack entries into a genuine XAR v1 archive with SHA-1 TOC and file checksums."""
    now_iso = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    # Heap offset 0..20 is reserved for the 20-byte SHA-1 checksum of the compressed TOC.
    heap = bytearray(20)
    next_id = 1

    def _emit_entry(entry: _XarEntry, indent: str) -> str:
        nonlocal next_id
        fid = next_id
        next_id += 1
        esc_name = xml_escape(entry.name)
        if entry.data is None:
            parts = [
                f'{indent}<file id="{fid}">',
                f"{indent}  <name>{esc_name}</name>",
                f"{indent}  <type>directory</type>",
                f"{indent}  <mode>0755</mode>",
                f"{indent}  <uid>0</uid>",
                f"{indent}  <gid>0</gid>",
                f"{indent}  <user>root</user>",
                f"{indent}  <group>wheel</group>",
                f"{indent}  <ctime>{now_iso}</ctime>",
                f"{indent}  <mtime>{now_iso}</mtime>",
                f"{indent}  <atime>{now_iso}</atime>",
            ]
            for child in entry.children:
                parts.append(_emit_entry(child, indent + "  "))
            parts.append(f"{indent}</file>")
            return "\n".join(parts)

        offset = len(heap)
        payload = entry.data
        heap.extend(payload)
        sha1_hex = hashlib.sha1(payload).hexdigest().lower()
        return "\n".join(
            [
                f'{indent}<file id="{fid}">',
                f"{indent}  <name>{esc_name}</name>",
                f"{indent}  <type>file</type>",
                f"{indent}  <mode>{entry.mode}</mode>",
                f"{indent}  <uid>0</uid>",
                f"{indent}  <gid>0</gid>",
                f"{indent}  <user>root</user>",
                f"{indent}  <group>wheel</group>",
                f"{indent}  <ctime>{now_iso}</ctime>",
                f"{indent}  <mtime>{now_iso}</mtime>",
                f"{indent}  <atime>{now_iso}</atime>",
                f"{indent}  <data>",
                f"{indent}    <length>{len(payload)}</length>",
                f"{indent}    <offset>{offset}</offset>",
                f"{indent}    <size>{len(payload)}</size>",
                f'{indent}    <encoding style="application/octet-stream"/>',
                f'{indent}    <archived-checksum style="sha1">{sha1_hex}</archived-checksum>',
                f'{indent}    <extracted-checksum style="sha1">{sha1_hex}</extracted-checksum>',
                f"{indent}  </data>",
                f"{indent}</file>",
            ]
        )

    file_blocks = "\n".join(_emit_entry(e, "    ") for e in entries)
    toc_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        "<xar>\n"
        "  <toc>\n"
        f"    <creation-time>{now_iso}</creation-time>\n"
        '    <checksum style="sha1">\n'
        "      <offset>0</offset>\n"
        "      <size>20</size>\n"
        "    </checksum>\n"
        f"{file_blocks}\n"
        "  </toc>\n"
        "</xar>\n"
    ).encode("utf-8")

    toc_compressed = zlib.compress(toc_xml)
    heap[0:20] = hashlib.sha1(toc_compressed).digest()

    header = struct.pack(
        ">4sHHQQI",
        XAR_MAGIC,
        28,  # header_size
        1,  # version
        len(toc_compressed),
        len(toc_xml),
        1,  # SHA-1 checksum algorithm
    )
    return header + toc_compressed + bytes(heap)


def _find_rcodesign() -> str:
    explicit = os.environ.get("RCODESIGN_PATH", "").strip()
    if explicit and Path(explicit).is_file():
        return explicit
    wsl = is_wsl_environment()
    found = which_linux_tool("rcodesign", is_wsl=wsl)
    if found:
        return found
    raise FileNotFoundError(
        "Required tool 'rcodesign' not found on PATH or RCODESIGN_PATH."
    )


def _write_secret_file(path: Path, data: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    if os.name != "nt":
        os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
    register_scrub_path(path)
    return path


def _decode_private_key_pem(raw_key: str) -> bytes:
    stripped = raw_key.strip()
    if "BEGIN PRIVATE KEY" in stripped or "BEGIN EC PRIVATE KEY" in stripped:
        return (stripped + "\n").encode("utf-8")
    return base64.b64decode(stripped)


def _extract_notarize_fields(notarize_opts: Mapping[str, Any] | Any | None) -> tuple[str, str, str] | None:
    if not notarize_opts:
        return None
    if isinstance(notarize_opts, Mapping):
        if notarize_opts.get("enabled") is False or notarize_opts.get("notarize") is False:
            return None
        key_id = str(
            notarize_opts.get("asc_key_id") or notarize_opts.get("key_id") or ""
        ).strip()
        issuer_id = str(
            notarize_opts.get("asc_issuer_id") or notarize_opts.get("issuer_id") or ""
        ).strip()
        private_key = str(
            notarize_opts.get("asc_private_key") or notarize_opts.get("private_key") or ""
        ).strip()
    else:
        if getattr(notarize_opts, "notarize", True) is False:
            return None
        key_id = str(
            getattr(notarize_opts, "asc_key_id", "")
            or getattr(notarize_opts, "key_id", "")
        ).strip()
        issuer_id = str(
            getattr(notarize_opts, "asc_issuer_id", "")
            or getattr(notarize_opts, "issuer_id", "")
        ).strip()
        private_key = str(
            getattr(notarize_opts, "asc_private_key", "")
            or getattr(notarize_opts, "private_key", "")
        ).strip()

    if not (key_id and issuer_id and private_key):
        raise ValueError(
            "notarize_opts requires asc_key_id, asc_issuer_id, and asc_private_key."
        )
    return key_id, issuer_id, private_key


def _mask_secret(secret: str | None) -> None:
    fn = getattr(_common, "mask_secret", None)
    if callable(fn):
        fn(secret)
        return
    if not secret:
        return
    if os.environ.get("GITHUB_ACTIONS", "").strip().lower() == "true":
        for line in str(secret).splitlines():
            if line:
                print(f"::add-mask::{line}", flush=True)


def _sign_and_notarize_pkg(
    pkg_path: Path,
    *,
    p12_file: str | Path | None = None,
    p12_password_file: str | Path | None = None,
    p12_base64: str | None = None,
    p12_password: str | None = None,
    notarize_opts: Mapping[str, Any] | Any | None = None,
    work_dir: Path,
) -> None:
    _mask_secret(p12_base64)
    _mask_secret(p12_password)
    has_p12 = bool(
        (p12_file is not None and str(p12_file).strip())
        or (p12_base64 is not None and str(p12_base64).strip())
    )
    notary_fields = _extract_notarize_fields(notarize_opts)
    if notary_fields is not None:
        _mask_secret(notary_fields[2])

    if not has_p12 and notary_fields is None:
        return
    if notary_fields is not None and not has_p12:
        raise ValueError(
            "Apple notarization of .pkg requires a Developer ID Installer certificate (p12_file or p12_base64)."
        )

    rcodesign = _find_rcodesign()
    secrets_dir = Path(tempfile.mkdtemp(prefix="pkg-secrets-", dir=str(work_dir)))
    register_scrub_path(secrets_dir)

    try:
        resolved_p12: Path | None = None
        if p12_file is not None and str(p12_file).strip():
            resolved_p12 = Path(p12_file).resolve()
            if not resolved_p12.is_file():
                raise FileNotFoundError(f"Installer p12_file not found: {resolved_p12}")
        elif p12_base64 is not None and str(p12_base64).strip():
            resolved_p12 = _write_secret_file(
                secrets_dir / "installer-cert.p12",
                base64.b64decode(p12_base64.strip()),
            )

        resolved_pw: Path | None = None
        if p12_password_file is not None and str(p12_password_file).strip():
            resolved_pw = Path(p12_password_file).resolve()
            if not resolved_pw.is_file():
                raise FileNotFoundError(
                    f"Installer p12_password_file not found: {resolved_pw}"
                )
        elif p12_password is not None and p12_password != "":
            resolved_pw = _write_secret_file(
                secrets_dir / "installer-cert.pass",
                p12_password.encode("utf-8"),
            )

        if resolved_p12 is not None:
            cmd = [rcodesign, "sign", "--p12-file", str(resolved_p12)]
            if resolved_pw is not None:
                cmd.extend(["--p12-password-file", str(resolved_pw)])
            cmd.append(str(pkg_path))
            log_info(f"Signing Flat .pkg installer with Developer ID Installer: {pkg_path.name}")
            run_cmd(cmd)

        if notary_fields is not None:
            key_id, issuer_id, private_key = notary_fields
            p8_path = _write_secret_file(
                secrets_dir / f"AuthKey_{key_id}.p8",
                _decode_private_key_pem(private_key),
            )
            api_key_json = secrets_dir / "asc-api-key.json"
            register_scrub_path(api_key_json)

            run_cmd(
                [
                    rcodesign,
                    "encode-app-store-connect-api-key",
                    "--output-path",
                    str(api_key_json),
                    issuer_id,
                    key_id,
                    str(p8_path),
                ]
            )
            if os.name != "nt" and api_key_json.exists():
                os.chmod(api_key_json, stat.S_IRUSR | stat.S_IWUSR)

            log_info(f"Notarizing & stapling Flat .pkg: {pkg_path.name}")
            run_cmd(
                [
                    rcodesign,
                    "notary-submit",
                    "--api-key-path",
                    str(api_key_json),
                    "--wait",
                    "--staple",
                    str(pkg_path),
                ]
            )
    finally:
        if secrets_dir.exists():
            shutil.rmtree(secrets_dir, ignore_errors=True)


def build_flat_pkg(
    source_path: str | Path,
    output_pkg: str | Path,
    *,
    bundle_id: str,
    version: str,
    install_location: str = "/Applications",
    scripts_dir: str | Path | None = None,
    distribution_title: str | None = None,
    p12_file: str | Path | None = None,
    p12_password_file: str | Path | None = None,
    p12_base64: str | None = None,
    p12_password: str | None = None,
    notarize_opts: Mapping[str, Any] | Any | None = None,
    work_dir: str | Path | None = None,
) -> Path:
    """Build a genuine Apple Flat `.pkg` installer on Linux (and optionally sign & notarize)."""
    src = Path(source_path)
    if not src.exists():
        raise FileNotFoundError(f"Flat .pkg source_path not found: {src}")
    if not bundle_id.strip():
        raise ValueError("bundle_id is required to build a Flat .pkg")
    if not version.strip():
        raise ValueError("version is required to build a Flat .pkg")

    clean_loc = install_location.strip() or "/Applications"
    if not clean_loc.startswith("/"):
        clean_loc = "/" + clean_loc

    out_path = Path(output_pkg)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    owns_work = work_dir is None or not str(work_dir).strip()
    staging_work = (
        Path(tempfile.mkdtemp(prefix="macos-cross-pkg-"))
        if owns_work
        else Path(work_dir)
    )
    staging_work.mkdir(parents=True, exist_ok=True)

    try:
        payload_nodes = _collect_payload_nodes(src, include_root_name=True)
        payload_bytes = build_cpio_odc_gz(payload_nodes)
        bom_bytes = _build_bom(src, payload_nodes, staging_work)

        total_bytes = sum(n.size for n in payload_nodes if n.is_regular)
        install_kbytes = max(1, (total_bytes + 1023) // 1024)
        num_files = len(payload_nodes)

        scripts_bytes: bytes | None = None
        script_names: list[str] = []
        if scripts_dir is not None and str(scripts_dir).strip():
            sdir = Path(scripts_dir)
            if not sdir.is_dir():
                raise FileNotFoundError(f"pkg scripts_dir not found: {sdir}")
            script_nodes = _collect_payload_nodes(
                sdir,
                include_root_name=False,
                force_scripts_exec=True,
            )
            script_names = [
                n.basename
                for n in script_nodes
                if n.is_regular and n.parent_path == "."
            ]
            scripts_bytes = build_cpio_odc_gz(script_nodes)

        pkg_info_bytes = _build_package_info_xml(
            bundle_id=bundle_id.strip(),
            version=version.strip(),
            install_location=clean_loc,
            num_files=num_files,
            install_kbytes=install_kbytes,
            source_path=src,
            script_names=script_names,
        )

        component_entries: list[_XarEntry] = [
            _XarEntry(name="Bom", data=bom_bytes, mode="0644"),
            _XarEntry(name="PackageInfo", data=pkg_info_bytes, mode="0644"),
            _XarEntry(name="Payload", data=payload_bytes, mode="0644"),
        ]
        if scripts_bytes is not None:
            component_entries.append(
                _XarEntry(name="Scripts", data=scripts_bytes, mode="0644")
            )

        if distribution_title is not None and distribution_title.strip():
            comp_slug = re.sub(r"[^A-Za-z0-9._-]+", "-", src.stem).strip("-") or "Component"
            comp_pkg_name = f"{comp_slug}.pkg"
            dist_bytes = _build_distribution_xml(
                title=distribution_title.strip(),
                bundle_id=bundle_id.strip(),
                version=version.strip(),
                install_kbytes=install_kbytes,
                component_pkg_name=comp_pkg_name,
            )
            xar_entries = [
                _XarEntry(name="Distribution", data=dist_bytes, mode="0644"),
                _XarEntry(
                    name=comp_pkg_name,
                    data=None,
                    mode="0755",
                    children=tuple(component_entries),
                ),
            ]
        else:
            xar_entries = component_entries

        xar_bytes = _build_xar_archive(xar_entries)

        # Stage on native ext4 before optional rcodesign signing if destination is DrvFS/9p.
        on_drvfs = is_wsl_environment() and is_drvfs_or_9p_path(out_path)
        active_pkg = (staging_work / out_path.name) if on_drvfs else out_path
        active_pkg.write_bytes(xar_bytes)

        _sign_and_notarize_pkg(
            active_pkg,
            p12_file=p12_file,
            p12_password_file=p12_password_file,
            p12_base64=p12_base64,
            p12_password=p12_password,
            notarize_opts=notarize_opts,
            work_dir=staging_work,
        )

        if on_drvfs and active_pkg != out_path:
            shutil.copy2(active_pkg, out_path)

        log_info(
            f"Built Flat .pkg installer: {out_path} "
            f"({out_path.stat().st_size} bytes, {num_files} entries, install-location={clean_loc})"
        )
        return out_path
    finally:
        if owns_work and staging_work.exists():
            shutil.rmtree(staging_work, ignore_errors=True)


def _read_xar_member_bytes(
    fp: io.BufferedReader, heap_offset: int, file_el: ET.Element
) -> bytes:
    data_el = file_el.find("data")
    if data_el is None:
        return b""
    rel_off = int(data_el.findtext("offset") or "0")
    archived_len = int(data_el.findtext("length") or "0")
    fp.seek(heap_offset + rel_off)
    raw = fp.read(archived_len)
    enc_el = data_el.find("encoding")
    style = (
        enc_el.attrib.get("style", "application/octet-stream").strip().lower()
        if enc_el is not None
        else "application/octet-stream"
    )
    if style in ("application/x-gzip", "application/gzip"):
        return gzip.decompress(raw)
    return raw


def verify_flat_pkg(pkg_path: str | Path) -> dict[str, Any]:
    """Verify a Flat `.pkg` archive: XAR header/TOC/checksums, Payload CPIO, BOMStore, PackageInfo."""
    path = Path(pkg_path)
    if not path.is_file():
        raise FileNotFoundError(f"Flat .pkg not found: {path}")

    files: list[str] = []
    bom_bytes = b""
    package_info: dict[str, Any] = {}
    has_scripts = False
    has_distribution = False
    signed = False
    script_entries: list[str] = []
    script_modes: dict[str, int] = {}
    payload_entries: list[str] = []

    with open(path, "rb") as fp:
        # 1. Verify XAR header & TOC structure.
        header = fp.read(28)
        if len(header) != 28:
            raise ValueError("Truncated XAR header in .pkg")
        magic, header_size, xar_version, toc_comp_len, toc_uncomp_len, _alg = (
            struct.unpack(">4sHHQQI", header)
        )
        if magic != XAR_MAGIC:
            raise ValueError(f"Invalid .pkg XAR magic: {magic!r}")
        fp.seek(header_size)
        toc_xml_bytes = zlib.decompress(fp.read(toc_comp_len))
        if len(toc_xml_bytes) != toc_uncomp_len:
            raise ValueError("XAR TOC size mismatch")
        heap_offset = header_size + toc_comp_len

        root = ET.fromstring(toc_xml_bytes)
        toc_el = root.find("toc")
        if toc_el is None:
            raise ValueError("Missing <toc> in XAR XML")

        if toc_el.find("signature") is not None or toc_el.find("x-signature") is not None:
            signed = True

        for file_el in toc_el.iter("file"):
            name = (file_el.findtext("name") or "").strip()
            ftype = (file_el.findtext("type") or "").strip()
            if not name:
                continue
            files.append(name)
            if ftype != "file":
                continue
            if name == "Bom":
                bom_bytes = _read_xar_member_bytes(fp, heap_offset, file_el)
            elif name == "PackageInfo":
                pi_raw = _read_xar_member_bytes(fp, heap_offset, file_el)
                pi_root = ET.fromstring(pi_raw)
                payload_tag = pi_root.find("payload")
                package_info = {
                    "format_version": pi_root.attrib.get("format-version", ""),
                    "identifier": pi_root.attrib.get("identifier", ""),
                    "version": pi_root.attrib.get("version", ""),
                    "install_location": pi_root.attrib.get("install-location", ""),
                    "auth": pi_root.attrib.get("auth", ""),
                    "number_of_files": (
                        int(payload_tag.attrib["numberOfFiles"])
                        if payload_tag is not None and "numberOfFiles" in payload_tag.attrib
                        else 0
                    ),
                    "install_kbytes": (
                        int(payload_tag.attrib["installKBytes"])
                        if payload_tag is not None and "installKBytes" in payload_tag.attrib
                        else 0
                    ),
                }
            elif name == "Distribution":
                has_distribution = True
            elif name == "Scripts":
                has_scripts = True
                scripts_raw = _read_xar_member_bytes(fp, heap_offset, file_el)
                for entry in iter_cpio_odc(iter_pbzx_chunks(io.BytesIO(scripts_raw))):
                    script_entries.append(entry.name)
                    script_modes[entry.name] = entry.mode

        # 2. Full round-trip Payload & checksum verification via src.fetch_apple_clt.iter_xar_payloads.
        fp.seek(0)
        for payload_stream, _size in iter_xar_payloads(fp):
            for entry in iter_cpio_odc(iter_pbzx_chunks(payload_stream)):
                payload_entries.append(entry.name)

    # 3. Verify BOMStore v1 header and Paths variable table.
    bom_magic = bom_bytes[:8]
    if bom_magic != BOM_MAGIC:
        raise ValueError(f"Invalid Bom magic in .pkg: expected {BOM_MAGIC!r}, got {bom_magic!r}")
    if len(bom_bytes) < BOM_HEADER_SIZE:
        raise ValueError(f"Truncated BOMStore header ({len(bom_bytes)} bytes)")
    _bm, bom_ver, _nblocks, idx_off, idx_len, vars_off, vars_len = struct.unpack(
        ">8sIIIIII", bom_bytes[:32]
    )
    if bom_ver != 1:
        raise ValueError(f"Unexpected BOMStore version: {bom_ver}")
    if idx_off + idx_len > len(bom_bytes) or vars_off + vars_len > len(bom_bytes):
        raise ValueError("BOMStore block table or vars table out of bounds")
    if b"Paths" not in bom_bytes[vars_off : vars_off + vars_len]:
        raise ValueError("BOMStore missing required 'Paths' tree variable")

    if not package_info.get("identifier"):
        raise ValueError("PackageInfo missing required identifier attribute")
    if not payload_entries:
        raise ValueError("Payload cpio archive is empty")

    return {
        "valid": True,
        "xar_version": xar_version,
        "files": files,
        "bom_magic": bom_magic,
        "bom_version": bom_ver,
        "package_info": package_info,
        "payload_entries": payload_entries,
        "has_scripts": has_scripts,
        "script_entries": script_entries,
        "script_modes": script_modes,
        "has_distribution": has_distribution,
        "signed": signed,
    }
