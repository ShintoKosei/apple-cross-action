from __future__ import annotations

import base64
import io
import json
import plistlib
import struct
import subprocess
import urllib.request
import zipfile
from pathlib import Path

from src import (
    apple_asset_compilers,
    bom_car_writer,
    provision_and_sideload,
    swift_macro_plugin_server,
    xcassets_compiler,
)


def _pb_varint(v: int) -> bytes:
    out = bytearray()
    while True:
        b = v & 0x7F
        v >>= 7
        if v:
            out.append(b | 0x80)
        else:
            out.append(b)
            break
    return bytes(out)


def _pb_len(field_num: int, payload: bytes) -> bytes:
    return _pb_varint((field_num << 3) | 2) + _pb_varint(len(payload)) + payload


def _pb_int(field_num: int, val: int) -> bytes:
    return _pb_varint((field_num << 3) | 0) + _pb_varint(val)


def test_bom_car_writer_and_generated_asset_symbols(tmp_path: Path) -> None:
    xca = tmp_path / "Assets.xcassets"
    cset = xca / "AccentBrand.colorset"
    cset.mkdir(parents=True)
    (cset / "Contents.json").write_text(
        json.dumps(
            {
                "colors": [
                    {
                        "idiom": "universal",
                        "color": {
                            "color-space": "srgb",
                            "components": {"red": "0x25", "green": "0x75", "blue": "0xFC", "alpha": "1.0"},
                        },
                    },
                    {
                        "idiom": "universal",
                        "appearances": [{"appearance": "luminosity", "value": "dark"}],
                        "color": {
                            "color-space": "display-p3",
                            "components": {"red": "0.40", "green": "0.70", "blue": "1.00", "alpha": "1.0"},
                        },
                    },
                ]
            }
        ),
        encoding="utf-8",
    )
    dset = xca / "DefaultConfig.dataset"
    dset.mkdir(parents=True)
    (dset / "cfg.json").write_text('{"ok":true}\n', encoding="utf-8")
    (dset / "Contents.json").write_text(
        json.dumps({"data": [{"idiom": "universal", "filename": "cfg.json"}]}),
        encoding="utf-8",
    )
    iset = xca / "StatusIcon.imageset"
    iset.mkdir(parents=True)
    import zlib

    def _chunk(tag: bytes, d: bytes) -> bytes:
        return struct.pack(">I", len(d)) + tag + d + struct.pack(">I", zlib.crc32(tag + d) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", 8, 8, 8, 6, 0, 0, 0)
    raw_rows = b"".join(b"\x00" + (b"\x25\x75\xfc\xff" * 8) for _ in range(8))
    (iset / "dot.png").write_bytes(
        b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", zlib.compress(raw_rows)) + _chunk(b"IEND", b"")
    )
    (iset / "Contents.json").write_text(
        json.dumps({"images": [{"idiom": "universal", "filename": "dot.png", "scale": "2x"}]}),
        encoding="utf-8",
    )

    out_res = tmp_path / "res"
    gen_dir = tmp_path / "gen"
    res = xcassets_compiler.compile_xcassets(
        xca,
        out_res,
        platform="ios",
        codegen_dir=gen_dir,
    )
    car_out = out_res / "Assets.car"
    raw_car = car_out.read_bytes()
    assert raw_car[:8] == b"BOMStore"
    assert b"CARHEADER" in raw_car
    assert b"RENDITIONS" in raw_car
    assert b"FACETKEYS" in raw_car

    sym_out = Path(res["generated_swift_path"])
    assert sym_out.is_file()
    swift_code = sym_out.read_text(encoding="utf-8")
    assert "static let accentBrand = " in swift_code and "ColorResource(" in swift_code
    assert "static let statusIcon = " in swift_code and "ImageResource(" in swift_code
    assert "#elseif os(macOS) && canImport(AppKit)" in swift_code


def test_storyboard_xib_nskeyedarchiver_compiler(tmp_path: Path) -> None:
    sb = tmp_path / "Main.storyboard"
    sb.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<document type="com.apple.InterfaceBuilder3.CocoaTouch.Storyboard.XIB" version="3.0" initialViewController="VC-1">\n'
        "  <scenes>\n"
        '    <scene sceneID="SC-1">\n'
        "      <objects>\n"
        '        <viewController id="VC-1" storyboardIdentifier="RootVC" customClass="RootVC" customModuleProvider="target">\n'
        '          <view key="view" id="VW-1">\n'
        '            <rect key="frame" x="0" y="0" width="390" height="844"/>\n'
        "            <subviews>\n"
        '              <label id="LB-1" text="Hello"/>\n'
        '              <button id="BT-1" title="Go">\n'
        "                <connections>\n"
        '                  <action selector="onTap:" destination="VC-1" eventType="touchUpInside" id="AC-1"/>\n'
        '                  <segue destination="VC-2" kind="show" identifier="ShowDetail" id="SG-1"/>\n'
        "                </connections>\n"
        "              </button>\n"
        "            </subviews>\n"
        "            <constraints>\n"
        '              <constraint firstItem="LB-1" firstAttribute="top" relation="equal" secondItem="VW-1" secondAttribute="top" constant="48" id="CS-1"/>\n'
        "            </constraints>\n"
        "          </view>\n"
        "          <connections>\n"
        '            <outlet property="titleLabel" destination="LB-1" id="OT-1"/>\n'
        "          </connections>\n"
        "        </viewController>\n"
        "      </objects>\n"
        "    </scene>\n"
        "  </scenes>\n"
        "</document>\n",
        encoding="utf-8",
    )
    out_res = tmp_path / "res"
    ib_res = apple_asset_compilers.compile_ib_asset(sb, out_res, module_name="DemoApp", platform="ios")
    sbc = out_res / "Main.storyboardc"
    assert sbc.is_dir()
    info = plistlib.loads((sbc / "Info.plist").read_bytes())
    entry_nib = info["UIStoryboardDesignatedEntryPointIdentifier"]
    assert info["UIViewControllerIdentifiersToNibNames"]["RootVC"] == entry_nib

    nib_files = list(sbc.rglob("*.nib"))
    keyed_candidates = [p for p in nib_files if p.is_file()]
    assert keyed_candidates, f"Expected compiled .nib file in {sbc}"
    nib_data = plistlib.loads(keyed_candidates[0].read_bytes())
    assert nib_data["$archiver"] == "NSKeyedArchiver"
    objs_dump = repr(nib_data["$objects"])
    assert "_TtC7DemoApp6RootVC" in objs_dump
    assert "UIRuntimeOutletConnection" in objs_dump
    assert "UIRuntimeEventConnection" in objs_dump
    assert "NSLayoutConstraint" in objs_dump


def test_coredata_momd_metal_coreml_and_intents_compilers(tmp_path: Path) -> None:
    xcd_root = tmp_path / "Model.xcdatamodeld"
    v1 = xcd_root / "Model.xcdatamodel"
    v1.mkdir(parents=True)
    (xcd_root / ".xccurrentversion").write_bytes(plistlib.dumps({"_XCCurrentVersionName": "Model.xcdatamodel"}))
    (v1 / "contents").write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<model documentVersion="1.0">\n'
        '  <entity name="NoteItem" representedClassName="NoteItem" codeGenerationType="class">\n'
        '    <attribute name="body" optional="NO" attributeType="String"/>\n'
        '    <attribute name="count" optional="YES" attributeType="Integer 32" usesScalarValueType="YES"/>\n'
        "  </entity>\n"
        "</model>\n",
        encoding="utf-8",
    )
    res_dir = tmp_path / "res"
    gen_dir = tmp_path / "gen"
    cd_out = apple_asset_compilers.compile_coredata_asset(xcd_root, res_dir, codegen_dir=gen_dir)
    momd = res_dir / "Model.momd"
    vinfo = plistlib.loads((momd / "VersionInfo.plist").read_bytes())
    assert vinfo["NSManagedObjectModel_CurrentVersionName"] == "Model"
    assert len(vinfo["NSManagedObjectModel_VersionHashes"]["Model"]["NoteItem"]) == 32
    assert (gen_dir / "NoteItem+CoreDataClass.swift").is_file()
    assert "@NSManaged public var body: String" in (gen_dir / "NoteItem+CoreDataProperties.swift").read_text(encoding="utf-8")

    # Metal preprocessor + runtime ObjC shim
    (tmp_path / "Shared.h").write_text("struct Param { float gain; };\n", encoding="utf-8")
    mfile = tmp_path / "Audio.metal"
    mfile.write_text('#include "Shared.h"\nkernel void run() {}\n', encoding="utf-8")
    m_out = apple_asset_compilers.compile_metal_shaders([mfile], res_dir, codegen_dir=gen_dir, include_dirs=[tmp_path])
    assert "struct Param" in (res_dir / "default.metal.src").read_text(encoding="utf-8")
    assert "newLibraryWithSource:options:error:" in (gen_dir / "__apple_cross_metal_shim.m").read_text(encoding="utf-8")

    # CoreML Protobuf -> Swift wrapper
    ml = tmp_path / "Ranker.mlmodel"
    double_ft = _pb_len(2, b"")
    str_ft = _pb_len(3, b"")
    desc = _pb_len(1, _pb_len(1, b"score") + _pb_len(3, double_ft)) + _pb_len(10, _pb_len(1, b"label") + _pb_len(3, str_ft))
    ml.write_bytes(_pb_int(1, 4) + _pb_len(2, desc))
    ml_out = apple_asset_compilers.compile_coreml_asset(ml, res_dir, codegen_dir=gen_dir)
    ml_swift = Path(ml_out["generated_swift_file"]).read_text(encoding="utf-8")
    assert "class RankerInput" in ml_swift
    assert "func prediction(score: Double) throws -> RankerOutput" in ml_swift

    # Siri / WidgetKit .intentdefinition -> INIntent codegen
    idf = tmp_path / "Quick.intentdefinition"
    idf.write_bytes(
        plistlib.dumps(
            {
                "INIntentClassPrefix": "QK",
                "INEnums": [{"INEnumName": "Mode", "INEnumValues": [{"INEnumValueName": "fast", "INEnumValueIndex": 1}]}],
                "INIntents": [{"INIntentName": "Refresh", "INIntentParameters": [{"INIntentParameterName": "tag", "INIntentParameterType": "String"}]}],
            }
        )
    )
    in_out = apple_asset_compilers.compile_intentdefinition_asset(idf, res_dir, codegen_dir=gen_dir)
    in_swift = next(gen_dir.glob("*Quick*.swift")).read_text(encoding="utf-8")
    assert "class QKRefreshIntent: INIntent" in in_swift
    assert "enum QKMode: Int" in in_swift


def test_swiftdata_macros_and_query_macro() -> None:
    cls_src = (
        "@Model\n"
        "final class Book {\n"
        "    @Attribute(.unique) var isbn: String\n"
        "    var pages: Int = 100\n"
        "    @Transient var scratch: String = \"\"\n"
        "}\n"
    )
    ext_srcs, _ = swift_macro_plugin_server.expand_swiftdata_model_macro(
        macro_role="extension", decl_source=cls_src, extended_type_source="Book"
    )
    assert "extension Book: SwiftData.PersistentModel {}" in ext_srcs
    mem_srcs, _ = swift_macro_plugin_server.expand_swiftdata_model_macro(
        macro_role="member", decl_source=cls_src
    )
    joined_mem = "\n".join(mem_srcs)
    assert "schemaMetadata" in joined_mem
    assert 'name: "isbn"' in joined_mem
    assert "scratch" not in joined_mem

    acc_srcs, _ = swift_macro_plugin_server.expand_swiftdata_persisted_property_macro(
        macro_role="accessor", decl_source="var isbn: String"
    )
    assert "@storageRestrictions(accesses: _$backingData, initializes: _isbn)" in acc_srcs[0]

    q_peer, _ = swift_macro_plugin_server.expand_swiftdata_query_macro(
        macro_role="peer",
        decl_source="@Query(sort: \\Book.pages, order: .reverse) private var books: [Book]",
        attr_source="@Query(sort: \\Book.pages, order: .reverse)",
    )
    assert "_SwiftData_SwiftUI.Query<Book, [Book]> = .init(sort: \\Book.pages, order: .reverse)" in q_peer[0]
    q_acc, _ = swift_macro_plugin_server.expand_swiftdata_query_macro(
        macro_role="accessor",
        decl_source="@Query private var books: [Book]",
    )
    assert "_books.wrappedValue" in q_acc[0]


def test_zero_keychain_provisioning_and_sideload_audit(tmp_path: Path) -> None:
    p8_path = tmp_path / "AuthKey_TESTKEY123.p8"
    subprocess.run(
        ["openssl", "ecparam", "-name", "prime256v1", "-genkey", "-noout", "-out", str(p8_path)],
        check=True,
    )
    jwt_token = provision_and_sideload.build_asc_es256_jwt(
        key_id="TESTKEY123",
        issuer_id="00000000-0000-0000-0000-000000000000",
        private_key_pem=p8_path.read_text(encoding="utf-8"),
    )
    assert len(jwt_token.split(".")) == 3

    cert_pem = tmp_path / "mock_ca.pem"
    key_tmp = tmp_path / "ca_key.pem"
    subprocess.run(
        [
            "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
            "-keyout", str(key_tmp), "-out", str(cert_pem),
            "-subj", "/CN=Apple Development: Test CI/O=Test", "-days", "1",
        ],
        check=True,
        capture_output=True,
    )
    prof_b64 = base64.b64encode(b"MOCK_MOBILEPROVISION_CMS").decode("ascii")

    class _FakeResp:
        def __init__(self, obj: object) -> None:
            self._raw = json.dumps(obj).encode("utf-8")

        def read(self) -> bytes:
            return self._raw

        def __enter__(self) -> "_FakeResp":
            return self

        def __exit__(self, *args: object) -> None:
            return None

    class _FakeOpener:
        def open(self, req: urllib.request.Request, timeout: float = 30.0) -> _FakeResp:
            url = req.full_url
            if req.get_method() == "GET" and "/v1/bundleIds" in url:
                return _FakeResp({"data": [{"id": "BID1", "attributes": {"identifier": "com.example.demo"}}]})
            if req.get_method() == "GET" and "/v1/devices" in url:
                return _FakeResp({"data": [{"id": "DEV1"}]})
            if req.get_method() == "POST" and url.endswith("/v1/certificates"):
                payload = json.loads((req.data or b"{}").decode("utf-8"))
                csr_b64 = payload["data"]["attributes"]["csrContent"]
                csr_file = tmp_path / "req.csr"
                csr_file.write_text(
                    "-----BEGIN CERTIFICATE REQUEST-----\n" + csr_b64 + "\n-----END CERTIFICATE REQUEST-----\n",
                    encoding="utf-8",
                )
                signed_der = tmp_path / "signed.der"
                subprocess.run(
                    [
                        "openssl", "x509", "-req", "-in", str(csr_file),
                        "-CA", str(cert_pem), "-CAkey", str(key_tmp), "-CAcreateserial",
                        "-outform", "DER", "-out", str(signed_der), "-days", "1",
                    ],
                    check=True,
                    capture_output=True,
                )
                sb64 = base64.b64encode(signed_der.read_bytes()).decode("ascii")
                return _FakeResp({"data": {"id": "CERT1", "attributes": {"certificateContent": sb64}}})
            if req.get_method() == "POST" and url.endswith("/v1/profiles"):
                return _FakeResp({"data": {"id": "PROF1", "attributes": {"profileContent": prof_b64}}})
            raise AssertionError(f"Unexpected ASC request: {req.get_method()} {url}")

    prov_out = provision_and_sideload.provision_via_app_store_connect(
        key_id="TESTKEY123",
        issuer_id="00000000-0000-0000-0000-000000000000",
        private_key_input=str(p8_path),
        bundle_id="com.example.demo",
        out_dir=tmp_path / "prov-out",
        p12_password="secret123",
        opener=_FakeOpener().open,
    )
    assert Path(prov_out["p12_path"]).is_file()
    assert Path(prov_out["mobileprovision_path"]).read_bytes() == b"MOCK_MOBILEPROVISION_CMS"

    ipa_p = tmp_path / "Demo.ipa"
    macho_pie = struct.pack("<IIIIIIII", 0xFEEDFACF, 0x0100000C, 0, 2, 1, 16, 0x00200085, 0) + struct.pack("<IIII", 0x1D, 16, 48, 16) + (b"\x00" * 16)
    with zipfile.ZipFile(ipa_p, "w") as zf:
        zf.writestr(
            "Payload/Demo.app/Info.plist",
            plistlib.dumps(
                {
                    "CFBundleIdentifier": "com.example.demo",
                    "CFBundleName": "Demo",
                    "CFBundleExecutable": "Demo",
                    "CFBundleShortVersionString": "1.6.0",
                }
            ),
        )
        zf.writestr("Payload/Demo.app/Demo", macho_pie)

    feed_p = tmp_path / "apps.json"
    res = provision_and_sideload.generate_sidestore_source_feed(
        ipa_p,
        feed_p,
        download_url="https://example.com/Demo.ipa",
    )
    assert res["audit"]["livecontainer_ready"] is True
    assert res["audit"]["sidestore_ready"] is True
    parsed_feed = json.loads(feed_p.read_text(encoding="utf-8"))
    assert parsed_feed["apps"][0]["bundleIdentifier"] == "com.example.demo"


def test_swiftpm_dep_builder_language_mode_and_dotfiles(tmp_path):
    from src.swiftpm_dep_builder import _resolve_spm_swift_version

    assert _resolve_spm_swift_version({"toolsVersion": {"_version": "6.0.0"}}, []) == "6"
    assert _resolve_spm_swift_version({"toolsVersion": {"_version": "5.9.0"}}, []) == "5"
    assert _resolve_spm_swift_version({"toolsVersion": {"_version": "6.2.0"}, "swiftLanguageModes": ["5"]}, []) == "5"
    assert _resolve_spm_swift_version({"toolsVersion": {"_version": "6.0.0"}}, ["-swift-version", "5"]) is None
