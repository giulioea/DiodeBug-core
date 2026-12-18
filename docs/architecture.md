# DiodeBug Core architecture

The standalone CLI accepts a PCB netlist and an optional description of the
circuit's intended behavior. `diodebug inspect` stops after parsing.
`diodebug review` selects one of two review paths.

```mermaid
flowchart TD
    Input[Exported netlist] --> Graph[Parse and normalize connectivity]
    Graph --> Inspect[Offline inspection]
    Graph --> Backend{Review backend}

    Backend -->|Gemini or OpenRouter API| Plan[Identify components and plan review tasks]
    Plan --> PDFs[Resolve and validate datasheets]
    Search[Brave Search or OpenRouter Exa] --> PDFs
    PDFs --> Tasks[Subsystem and interface checks using scoped evidence]
    Tasks --> Verify[Validate and verify findings]
    Verify --> Merge[Consolidate findings]

    Backend -->|Codex or Antigravity CLI| Agent[Review with signed-in vendor CLI]
    LocalPDF[User-supplied PDF excerpts] --> Agent
    Agent --> Citations[Check component references and quoted citations]

    Merge --> Reports[Markdown and JSON reports]
    Citations --> Reports
```

## From export to circuit graph

[`parser.py`](../diodebug/parser.py) detects supported formats and builds a
normalized graph of components, pins, and nets. The KiCad converter checks that
connectivity survives conversion. The graph preserves component identity fields,
datasheet links, and available provenance. Missing pin information can limit
what the review can conclude about an apparent unconnected pin.

## Gemini and OpenRouter API path

[`engine.py`](../diodebug/engine.py) runs the review. The default engine in
[`advanced_engine.py`](../diodebug/advanced_engine.py) validates a proposed
decomposition against the graph and creates subsystem and interface tasks.

[`datasheets.py`](../diodebug/datasheets.py) reuses review-scoped documents and
tries datasheet links from the netlist. When a usable link is unavailable, Brave
Search can provide up to five candidates per query and up to 12 distinct queries
per review. The same query reuses its result within that review. Without a Brave
key, the OpenRouter backend retains Exa discovery. The Gemini adapter retains
Google grounding code with an explicit guard disabling it. The download path
checks HTTPS destinations and redirects, enforces PDF limits, and checks
document identity. Missing or uncertain identity is recorded as an evidence gap.

[`evidence.py`](../diodebug/evidence.py) and
[`review_tools.py`](../diodebug/review_tools.py) expose scoped, read-only tools
for graph connections, PDF text and images, and engineering procedures. The
engine validates references against the graph and the evidence available to the
task. It independently reviews candidate findings before consolidation and
tracks uncertainty and coverage in the report.

[`provider.py`](../diodebug/provider.py) manages provider selection, call and
time budgets, and usage records. The API path keeps its SQLite state and
downloaded files in a temporary working directory. The CLI copies Markdown and
JSON reports to the requested output directory.

## Codex and Antigravity CLI path

[`native_review.py`](../diodebug/native_review.py) packages the normalized
netlist, review description, and bounded excerpts from manually supplied PDFs.
The signed-in vendor CLI runs the review using the user's own account. DiodeBug
checks the structured response, verifies component references and quoted PDF
citations, and writes the reports. This path has its own output contract and
uses a single vendor CLI review instead of the API engine's specialist stages.

## Verifying changes

Run the offline checks in [CONTRIBUTING.md](../CONTRIBUTING.md). Use
[`examples/minimal-inverter.json`](../examples/minimal-inverter.json) to check
the installed CLI. Provider-facing tests use controlled responses so that
contributors can exercise the review contract without a paid account.
