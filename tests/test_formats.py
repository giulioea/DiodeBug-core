import json
from pathlib import Path

import pytest

from diodebug.parser import NetlistError, parse_netlist


def test_wirelist_synthetic():
    widths = [14, 8, 14, 14]

    def row(values):
        return (
            "".join(str(value).ljust(width) for value, width in zip(values, widths))
            + values[-1]
        )

    raw = (
        "Wire List\n<<< Component List >>>\n"
        + "1k".ljust(31)
        + "R1 RES\n<<< Wire List >>>\n"
        + row(["REFERENCE", "PIN #", "PIN NAME", "PIN TYPE", "PART VALUE"])
        + "\n[00001] VCC\n"
        + row(["R1", "1", "A", "PASSIVE", "1k"])
        + "\n[00002] GND\n"
        + row(["R1", "2", "B", "PASSIVE", "1k"])
        + "\n"
    ).encode()
    graph = parse_netlist(raw)
    assert graph["components"]["R1"]["value"] == "1k"
    assert graph["nets"]["00002"]["pins"][0]["pin"] == "2"


def test_json_example_and_duplicate_assignment():
    path = Path(__file__).resolve().parents[1] / "examples" / "minimal-inverter.json"
    graph = parse_netlist(path.read_bytes())
    assert len(graph["components"]) == 3 and len(graph["nets"]) == 4
    data = json.loads(path.read_bytes())
    data["nets"][1]["connections"].append(data["nets"][0]["connections"][0])
    with pytest.raises(NetlistError, match="more than once"):
        parse_netlist(json.dumps(data).encode())


def test_flat_edif_synthetic():
    raw = b"""(edif Example (edifVersion 2 0 0)
    (library Parts (cell Resistor (view Pins (viewType NETLIST)
      (interface (port P1) (port P2)))))
    (library Board (cell Circuit (view Nets (viewType NETLIST) (interface)
      (contents (instance R1 (viewRef Pins (cellRef Resistor (libraryRef Parts))) (property Value (string "1k")))
        (net VCC (joined (portRef P1 (instanceRef R1))))
        (net GND (joined (portRef P2 (instanceRef R1))))))))
    (design Example (cellRef Circuit (libraryRef Board))))"""
    graph = parse_netlist(raw)
    assert graph["source_format"] == "edif"
    assert graph["components"]["R1"]["value"] == "1k"
    assert len(graph["nets"]) == 2
