# Regulator and buck review — v1

Load only for a power-conversion target. First apply the general procedure.

Establish input/output domains and the exact package pin map. Inspect VIN, ground,
enable, switch, bootstrap and feedback connections where those functions exist.
Search manufacturer evidence for operating/absolute ratings, enable thresholds,
feedback reference, bootstrap and support-network requirements. Trace feedback
and derive its conditional output target from the actual divider. Confirm capacitor
and inductor connections without making PCB-placement claims. Do not assume input
voltage, load, switching mode or installed optional components from a net label.

Completion: distinguish checked requirements from missing evidence or operating
conditions; report unresolved paths rather than declaring the supply verified.
