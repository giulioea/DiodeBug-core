"""Regression and adversarial checks for KiCad-to-EDIF import."""

import copy
import json

import pytest

from diodebug import kicad_netlist
from diodebug.kicad_netlist import parse_kicad, parse_sexpr, to_edif
from diodebug.netlist_formats import children, properties, sexpr
from diodebug.parser import MAX_NETLIST_BYTES, NetlistError, parse_netlist


def partition(graph):
    return sorted(
        tuple(sorted((p["ref"], p["pin"]) for p in n["pins"]))
        for n in graph["nets"].values()
    )


def synthetic():
    return rb"""(export (version E)
      (design (source "/a/board.kicad_sch") (date "today") (tool "test"))
      (components
        (comp (ref "U-1") (value "line\nquote\" slash\\ percent%34% micro\xc2\xb5")
          (footprint "lib:fp") (libsource (lib "L") (part "P"))
          (fields (field (name "MPN") "part-123")
                  (field (name "Manufacturer") "Vendor")))
        (comp (ref "u_1") (value "other") (libsource (lib "L") (part "P"))))
      (libparts (libpart (lib "L") (part "P")
        (pins (pin (num "A1") (name "Supply") (type "power_in"))
              (pin (num "2") (name "Out") (type "output"))
              (pin (num "3") (name "Unused") (type "passive")))))
      (nets
        (net (code 1) (name "collision+")
          (node (ref "U-1") (pin "A1") (pintype "power_in"))
          (node (ref "u_1") (pin "A1") (pintype "power_in")))
        (net (code 2) (name "collision-")
          (node (ref "U-1") (pin "2") (pintype "output"))
          (node (ref "u_1") (pin "2") (pintype "output")))
        (net (code 3) (name "ordinary singleton")
          (node (ref "U-1") (pin "3") (pintype "passive")))
        (net (code 4) (name "arbitrary name")
          (node (ref "u_1") (pin "3") (pintype "passive+no_connect")))))"""


def test_escapes_identifiers_pin_numbers_and_identity_metadata():
    graph = parse_kicad(synthetic())
    edif = to_edif(graph)
    parsed = parse_netlist(edif.encode())
    assert partition(graph) == partition(parsed)
    comp = parsed["components"]["U-1"]
    assert comp["value"] == 'line\nquote" slash\\ percent%34% microµ'
    assert comp["part_number"] == "part-123"
    assert comp["manufacturer"] == "Vendor"
    assert len(parsed["nets"]) == 4  # collision+ and collision- stay distinct
    assert {n["name"] for n in parsed["nets"].values()} == {
        "collision+",
        "collision-",
        "ordinary singleton",
        "arbitrary name",
    }
    assert not parsed.get("property_string_repairs")
    assert edif == to_edif(graph)  # deterministic, no timestamps generated


def test_no_connect_selection_uses_flags_and_retains_inventory():
    graph = parse_kicad(synthetic())
    graph["nets"]["00003"]["name"] = "unconnected-looking-but-not-flagged"
    parsed = parse_netlist(to_edif(graph, omit_explicit_no_connect=True).encode())
    assert len(parsed["nets"]) == 3
    assert any(
        n["name"] == "unconnected-looking-but-not-flagged"
        for n in parsed["nets"].values()
    )
    assert {(p["ref"], p["pin"]) for p in parsed["unconnected_pins"]} == {("u_1", "3")}


def test_pin_metadata_is_in_edif_even_when_production_reader_ignores_it():
    graph = parse_kicad(synthetic())
    root = sexpr(to_edif(graph))
    pins = []
    for lib in children(root, "library"):
        for cell in children(lib, "cell"):
            for view in children(cell, "view"):
                for interface in children(view, "interface"):
                    pins.extend(children(interface, "port"))
    values = [json.loads(properties(pin)["KiCadPin"]) for pin in pins]
    assert len(values) == 6
    assert sum(v.get("explicit_no_connect", False) for v in values) == 1
    supply = next(v for v in values if v["ref"] == "U-1" and v["pin"] == "A1")
    assert supply["name"] == "Supply" and supply["type"] == "power_in"


@pytest.mark.parametrize(
    ("old", "new", "message"),
    [
        (b'(ref "U-1") (pin "A1")', b'(ref "missing") (pin "A1")', "Unknown endpoint"),
        (b'(ref "U-1") (pin "A1")', b'(ref "U-1") (pin "999")', "Unknown endpoint"),
        (
            b'(ref "U-1") (pin "2")',
            b'(ref "U-1") (pin "A1")',
            "assigned more than once",
        ),
        (b"(code 2)", b"(code 1)", "Duplicate net code"),
        (b'(ref "u_1") (value', b'(ref "U-1") (value', "Duplicate component"),
        (b'(num "3")', b'(num "2")', "Duplicate library pin"),
        (b'(part "P"))))', b'(part "missing"))))', "Undefined library part"),
        (b'(pintype "power_in")', b'(pintype "power_in+no_connect")', "multi-pin net"),
        (b"(version E)", b"(version UNKNOWN)", "Unsupported KiCad export version"),
    ],
)
def test_rejects_invalid_connectivity_and_schema(old, new, message):
    raw = synthetic()
    assert old in raw
    with pytest.raises(NetlistError, match=message):
        parse_kicad(raw.replace(old, new, 1))


@pytest.mark.parametrize(
    "raw",
    [
        b"",
        b"(export",
        b"(export))",
        b"(export) (export)",
        b"outside (export)",
        b'(export (value "unterminated))',
        rb'(export (value "unknown\q"))',
        b'(export (value "literal\nnewline"))',
        b'(export (x "\xff"))',
        rb'(export (x "\x00"))',
        b"(" * 257 + b")" * 257,
        b" " * (MAX_NETLIST_BYTES + 1),
    ],
)
def test_rejects_malformed_or_excessive_inputs(raw):
    with pytest.raises(NetlistError):
        parse_sexpr(raw)


def test_comments_hex_octal_bom_and_literal_percent():
    tree = parse_sexpr(
        b'\xef\xbb\xbf# header\n(export (x "\\303\\274 %34% # literal"))'
    )
    assert tree == ["export", ["x", "ü %34% # literal"]]


def test_absent_pin_is_not_inferred_as_intentional_no_connect():
    raw = synthetic().replace(
        b'(net (code 4) (name "arbitrary name")\n'
        b'          (node (ref "u_1") (pin "3") (pintype "passive+no_connect")))',
        b"",
    )
    graph = parse_kicad(raw)
    assert graph["unconnected_pins"] == [
        {
            "ref": "u_1",
            "pin": "3",
            "name": "Unused",
            "type": "passive",
            "status": "absent_from_nets",
        }
    ]
    parsed = parse_netlist(to_edif(graph).encode())
    assert len(parsed["unconnected_pins"]) == 1


def test_topology_comparison_detects_miswire_on_common_pins():
    graph = parse_kicad(synthetic())
    changed = copy.deepcopy(graph)
    changed["nets"]["00001"]["pins"][0], changed["nets"]["00002"]["pins"][0] = (
        changed["nets"]["00002"]["pins"][0],
        changed["nets"]["00001"]["pins"][0],
    )
    parsed = parse_netlist(to_edif(changed).encode())
    assert partition(graph) != partition(parsed)
    assert {p for net in partition(graph) for p in net} == {
        p for net in partition(parsed) for p in net
    }


def test_nonempty_groups_fail_closed():
    raw = synthetic().replace(b"(version E)", b"(version E) (groups (group example))")
    with pytest.raises(NetlistError, match="Nonempty groups"):
        parse_kicad(raw)


def test_version_d_without_units_and_nonunique_labels():
    raw = (
        synthetic()
        .replace(b"(version E)", b"(version D)")
        .replace(b"collision-", b"collision+")
    )
    graph = parse_kicad(raw)
    parsed = parse_netlist(to_edif(graph).encode())
    assert partition(graph) == partition(parsed)
    assert sum(n["name"] == "collision+" for n in parsed["nets"].values()) == 2


@pytest.mark.parametrize(
    "prefix", [b"", b"\xef\xbb\xbf", b"  # export comment\n\n# second comment\n"]
)
def test_content_detection_converts_through_edif_and_preserves_provenance(
    prefix, monkeypatch
):
    import hashlib

    raw = prefix + synthetic()
    actual_edif_reader = kicad_netlist.parse_edif
    calls = []

    def traced(raw, **kwargs):
        calls.append(raw)
        return actual_edif_reader(raw, **kwargs)

    monkeypatch.setattr(kicad_netlist, "parse_edif", traced)
    graph = parse_netlist(raw)
    assert len(calls) == 1 and calls[0].startswith(b"(edif ")
    assert graph["source_format"] == "kicad-sexpr"
    assert graph["source_sha256"] == hashlib.sha256(raw).hexdigest()
    assert graph["conversion"]["sha256"] == hashlib.sha256(calls[0]).hexdigest()
    assert partition(graph) == [
        (("U-1", "2"), ("u_1", "2")),
        (("U-1", "3"),),
        (("U-1", "A1"), ("u_1", "A1")),
        (("u_1", "3"),),
    ]
    pin = graph["nets"]["00001"]["pins"][0]
    assert pin["name"] == "Supply" and pin["type"] == "power_in"
    assert graph["nets"]["00004"]["pins"][0]["explicit_no_connect"]
    context = json.loads(graph["text"])
    assert context["source_format"] == "kicad-sexpr"
    assert context["nets"]["00004"]["pins"][0]["explicit_no_connect"]
    assert "KiCadComponent" not in graph["text"]  # raw grammar is not model context


def test_pipeline_preserves_unknown_absence_and_source_organization():
    raw = synthetic().replace(
        b'(net (code 4) (name "arbitrary name")\n'
        b'          (node (ref "u_1") (pin "3") (pintype "passive+no_connect")))',
        b"",
    )
    raw = raw.replace(
        b'(footprint "lib:fp")',
        b'(footprint "lib:fp") '
        b'(sheetpath (names "/child/") (tstamps "/uuid/")) (tstamps "part-uuid")',
    )
    graph = parse_netlist(raw)
    assert graph["unconnected_pins"] == [
        {
            "ref": "u_1",
            "pin": "3",
            "name": "Unused",
            "type": "passive",
            "status": "absent_from_nets",
        }
    ]
    comp = graph["components"]["U-1"]
    assert comp["library"] == {"name": "L", "part": "P"}
    assert comp["footprint"] == "lib:fp" and comp["part_number"] == "part-123"
    assert comp["source_uid"] == "part-uuid"
    assert comp["sheet"] == {"path": "/child/", "tstamps": "/uuid/"}
    assert graph["source_groups"][0]["refs"] == ["U-1"]


def test_pipeline_preserves_multi_unit_component_timestamps():
    raw = synthetic().replace(
        b'(footprint "lib:fp")', b'(footprint "lib:fp") (tstamps "unit-a" "unit-b")'
    )
    graph = parse_netlist(raw)
    assert graph["components"]["U-1"]["source_uid"] == "unit-a unit-b"
    assert graph["nets"] == parse_netlist(synthetic())["nets"]


def test_pipeline_rejects_conversion_miswire(monkeypatch):
    original = kicad_netlist.to_edif

    def miswired(graph):
        changed = copy.deepcopy(graph)
        changed["nets"]["00001"]["pins"][0], changed["nets"]["00002"]["pins"][0] = (
            changed["nets"]["00002"]["pins"][0],
            changed["nets"]["00001"]["pins"][0],
        )
        return original(changed)

    monkeypatch.setattr(kicad_netlist, "to_edif", miswired)
    with pytest.raises(NetlistError, match="changed connectivity"):
        parse_netlist(synthetic())


def test_converter_bounds_expansion_before_copying_pin_inventories(monkeypatch):
    monkeypatch.setattr(kicad_netlist, "MAX_PHYSICAL_PINS", 5)
    with pytest.raises(NetlistError, match="physical-pin limit"):
        parse_netlist(synthetic())


def test_converter_bounds_generated_edif(monkeypatch):
    monkeypatch.setattr(kicad_netlist, "MAX_CONVERTED_BYTES", 4_000)
    with pytest.raises(NetlistError, match="conversion limit"):
        parse_netlist(synthetic())


def test_converter_bounds_value_amplification_before_edif_reader(monkeypatch):
    raw = synthetic().replace(b'(value "other")', b'(value "' + b"x" * 50_000 + b'")')
    monkeypatch.setattr(kicad_netlist, "MAX_CONVERTED_BYTES", 200_000)

    def no_edif_call(*args, **kwargs):
        raise AssertionError("Amplified graph should be rejected before parsing EDIF.")

    monkeypatch.setattr(kicad_netlist, "parse_edif", no_edif_call)
    with pytest.raises(NetlistError, match="normalized-graph limit"):
        parse_netlist(raw)


def test_expanded_edif_uses_internal_limit_while_uploads_remain_bounded():
    raw = synthetic().replace(
        b'(value "other")', b'(value "' + b"x" * 1_100_000 + b'")'
    )
    assert len(raw) < MAX_NETLIST_BYTES
    converted = kicad_netlist.convert_kicad_to_edif(raw)
    assert len(converted) > MAX_NETLIST_BYTES
    graph = parse_netlist(raw)
    assert graph["conversion"]["bytes"] == len(converted)
    with pytest.raises(NetlistError, match="2 MiB upload limit"):
        parse_netlist(converted)


def test_standalone_converter_cli(tmp_path, capsys):
    import sys
    from unittest.mock import patch

    source, output = tmp_path / "input.net", tmp_path / "output.edf"
    source.write_bytes(synthetic())
    with patch.object(sys, "argv", ["converter", str(source), str(output)]):
        kicad_netlist.main()
    assert output.read_bytes().startswith(b"(edif ")
    assert partition(parse_netlist(output.read_bytes())) == partition(
        parse_netlist(source.read_bytes())
    )
    assert "2 components, 4 nets" in capsys.readouterr().out
    with (
        patch.object(sys, "argv", ["converter", str(source), str(source)]),
        pytest.raises(SystemExit),
    ):
        kicad_netlist.main()
    assert source.read_bytes() == synthetic()


def test_identity_candidates_survive_kicad_edif_roundtrip():
    raw = synthetic().replace(
        b'(field (name "MPN") "part-123")',
        b'(field (name "PartNumber") "990000001") '
        b'(field (name "MANUFACTURER_CODE") "DEMO-MPN-42")',
    )
    comp = parse_netlist(raw)["components"]["U-1"]
    assert comp["part_number"] == "DEMO-MPN-42"
    assert comp["part_number_source"] == "MANUFACTURER_CODE"
    assert any(c["value"] == "990000001" for c in comp["identity_candidates"])


def test_conflicting_identity_survives_kicad_edif_roundtrip():
    raw = synthetic().replace(
        b'(field (name "MPN") "part-123")',
        b'(field (name "MPN") "part-123") '
        b'(field (name "MANUFACTURER_CODE") "other-part")',
    )
    comp = parse_netlist(raw)["components"]["U-1"]
    assert comp["identity_conflict"] and comp["part_number"] == ""
    assert {
        c["value"] for c in comp["identity_candidates"] if c["kind"] == "manufacturer"
    } == {"part-123", "other-part"}
