# Ethernet PHY review — v1

Load only for an Ethernet interface. First apply the general procedure.

Use the exact variant/package documentation. Search for power-domain requirements,
pin descriptions, reserved/DNU/NC distinctions, reset, strap sampling, clock and
interface voltage limits. Inspect every documented supply domain and return path.
Trace clock/reset/strap support to actual sources, querying omitted endpoints.
Inspect magnetics and transmit/receive terminations only against applicable device
requirements. Do not infer firmware strap overrides or internal regulators.

Completion: state which supply, clock, reset, strap and reserved-pin checks have
evidence, which depend on operating conditions, and which remain unchecked.
