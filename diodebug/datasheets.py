"""Public PDF acquisition, identity validation, and immutable local cache."""

import hashlib
import ipaddress
import json
import re
import socket
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import httpx
from pydantic import Field

from .db import identifier, now
from .models import StrictModel

MAX_PDF_BYTES = 20 * 1024 * 1024
MAX_PDF_PAGES = 1000
MAX_BRAVE_QUERIES = 12


class Candidate(StrictModel):
    url: str
    manufacturer: str
    reason: str


class Discovery(StrictModel):
    candidates: list[Candidate] = Field(max_length=5)
    limitations: list[str]


def normalize(text):
    return re.sub(r"[^A-Z0-9]", "", text.upper())


def validate_pdf(raw, part_number, aliases=()):
    if len(raw) > MAX_PDF_BYTES:
        raise ValueError("PDF exceeds the 20 MiB document limit.")
    if not raw.lstrip().startswith(b"%PDF-"):
        raise ValueError("File is not a PDF.")
    from .document_identity import exact_identity, read_document

    try:
        pages, texts, truncated = read_document(raw)
    except Exception as exc:
        raise ValueError("Unreadable PDF: " + str(exc)) from exc
    return exact_identity(part_number, texts, pages, truncated, aliases)


def is_public_address(address):
    ip = ipaddress.ip_address(address)
    return ip.is_global and not (
        ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
        or getattr(ip, "is_site_local", False)
    )


def public_url(url, resolver=socket.getaddrinfo):
    parsed = urlsplit(url)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.port not in (None, 443)
    ):
        raise ValueError(
            "Datasheet URLs must use public HTTPS on port 443 without credentials."
        )
    addresses = resolver(parsed.hostname, 443, type=socket.SOCK_STREAM)
    if not addresses or any(not is_public_address(a[4][0]) for a in addresses):
        raise ValueError(
            "Private, local, and reserved network destinations are blocked."
        )
    return parsed, addresses[0][4][0]


def download_pdf(url, client=None, validator=public_url):
    # Validate each redirect independently; do not automatically follow redirects.
    owns_client = client is None
    client = client or httpx.Client(
        timeout=30,
        trust_env=False,
        follow_redirects=False,
        limits=httpx.Limits(max_keepalive_connections=0),
    )
    try:
        for _ in range(6):
            resolved = validator(url)
            destination, headers, extensions = (
                url,
                {"User-Agent": "DiodeBug/0.1 datasheet-review"},
                {},
            )
            if resolved:
                parsed, address = resolved
                # Pin the validated address. TLS still verifies the original hostname.
                # This avoids a second DNS lookup racing into a private destination.
                destination = httpx.URL(url).copy_with(host=address)
                headers["Host"] = parsed.netloc
                extensions["sni_hostname"] = parsed.hostname
            with client.stream(
                "GET", destination, headers=headers, extensions=extensions
            ) as response:
                stream = response.extensions.get("network_stream")
                peer = stream.get_extra_info("server_addr") if stream else None
                if peer and not is_public_address(peer[0]):
                    raise ValueError(
                        "Datasheet connection reached a private network destination."
                    )
                if response.status_code in (301, 302, 303, 307, 308):
                    location = response.headers.get("location")
                    if not location:
                        raise ValueError("Redirect has no destination.")
                    url = urljoin(url, location)
                    continue
                response.raise_for_status()
                if int(response.headers.get("content-length", "0")) > MAX_PDF_BYTES:
                    raise ValueError("Datasheet download exceeds 20 MiB.")
                data = bytearray()
                for chunk in response.iter_bytes():
                    data.extend(chunk)
                    if len(data) > MAX_PDF_BYTES:
                        raise ValueError("Datasheet download exceeds 20 MiB.")
                return bytes(data), url
        raise ValueError("Too many datasheet redirects.")
    finally:
        if owns_client:
            client.close()


class Datasheets:
    def __init__(self, store, provider, review_id=None):
        self.store, self.provider, self.review_id = store, provider, review_id
        self.directory = store.folder(review_id) / "pdfs" if review_id else None
        if self.directory:
            self.directory.mkdir(parents=True, exist_ok=True)
        self.catalog = []
        self.assessment_cache = {}
        self.brave_searches = {}

    def for_review(self, review_id):
        return type(self)(self.store, self.provider, review_id)

    def download(self, url):
        return download_pdf(url)

    def prepare_parts(self, review):
        """Select available evidence without requiring human PDF approval."""
        from .db import atomic_json

        for part in self.store.rows(
            "SELECT * FROM parts WHERE review_id=? ORDER BY rowid", (self.review_id,)
        ):
            self.provider.check_budget(review)
            if part["status"] != "unresolved":
                continue
            result = (
                self.acquire(review, part)
                if part["part_number"].strip()
                else {
                    "id": None,
                    "identity_confirmed": False,
                    "note": "No component identifier exported.",
                }
            )
            if (
                result["id"]
                and result["identity_confirmed"]
                and not part["identity_ambiguous"]
            ):
                status, note = "resolved", result["note"]
            elif result["id"]:
                status = "selected"
                note = "Best available datasheet selected automatically. Exact device/package coverage remains unverified and must be checked during review."
            else:
                status = "missing"
                note = "No usable datasheet retrieved automatically. Review continues with unverified device requirements."
                note += " " + result["note"]
            if part["identity_ambiguous"]:
                note += " The exported component identity is ambiguous; the fitted device has not been inferred."
            folder = self.store.folder(self.review_id) / "document-selection"
            folder.mkdir(exist_ok=True)
            atomic_json(
                folder / (hashlib.sha256(part["ref"].encode()).hexdigest() + ".json"),
                {
                    "ref": part["ref"],
                    "part_number": part["part_number"],
                    "status": status,
                    "acquisition": result,
                },
            )
            self.store.execute(
                "UPDATE parts SET document_id=?,status=?,note=? WHERE review_id=? AND ref=?",
                (result["id"], status, note, self.review_id, part["ref"]),
            )

    def entry(self, part):
        return next(
            (
                e
                for e in self.catalog
                if normalize(part)
                in {
                    normalize(s)
                    for s in [e["part_number"], *e.get("aliases", [])]
                    if not re.search(r"\s", s)
                }
            ),
            None,
        )

    def ingest(
        self,
        raw,
        part_number,
        manufacturer="",
        source_url="manual upload",
        final_url="",
        aliases=(),
    ):
        if not self.review_id:
            raise ValueError("A review scope is required.")
        if (
            self.store.review_bytes(self.review_id) + len(raw)
            > self.provider.settings.max_review_bytes
        ):
            raise ValueError("Local review storage limit reached.")
        identity = validate_pdf(raw, part_number, aliases)
        document_id = hashlib.sha256(self.review_id.encode() + raw).hexdigest()
        path = self.directory / (document_id + ".pdf")
        if not path.exists():
            temporary = path.with_suffix(".tmp-" + identifier())
            try:
                temporary.write_bytes(raw)
                temporary.replace(path)
            finally:
                temporary.unlink(missing_ok=True)
        self.store.execute(
            """INSERT OR IGNORE INTO documents
            (id,part_number,manufacturer,source_url,final_url,pages,filename,created,identity,review_id)
            VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (
                document_id,
                part_number,
                manufacturer,
                source_url,
                final_url,
                identity["pages"],
                path.name,
                now(),
                json.dumps(identity),
                self.review_id,
            ),
        )
        return {"id": document_id, **identity}

    def document(self, doc_id):
        rows = self.store.rows(
            "SELECT * FROM documents WHERE id=? AND review_id=?",
            (doc_id, self.review_id),
        )
        if not rows:
            raise ValueError("Datasheet document does not exist.")
        doc = rows[0]
        doc["path"] = str(self.directory / doc["filename"])
        return doc

    def assess(self, review, part, document):
        from .document_identity import (
            IDENTITY_PROMPT,
            OrderingIdentity,
            exact_identity,
            ordering_candidates,
            read_document,
            validate_ordering,
        )

        raw = Path(document["path"]).read_bytes()
        pages, texts, truncated = read_document(raw)
        result = exact_identity(part["part_number"], texts, pages, truncated)
        component = review["graph"]["components"].get(part["ref"], {})
        candidates = (
            ordering_candidates(part["part_number"], texts)
            if not result["identity_confirmed"]
            else []
        )
        if candidates and component.get("footprint"):
            key = (
                "identity:"
                + document["id"]
                + ":"
                + hashlib.sha256(
                    json.dumps(
                        {
                            "part": part["part_number"],
                            "footprint": component.get("footprint"),
                        },
                        sort_keys=True,
                    ).encode()
                ).hexdigest()[:16]
            )
            if key in self.assessment_cache:
                return self.assessment_cache[key]
            relevant = sorted({c["page"] for c in candidates})
            from .provider import ProviderError

            try:
                proof = self.provider.call(
                    review,
                    key,
                    IDENTITY_PROMPT,
                    {
                        "part_number": part["part_number"],
                        "manufacturer": part.get("manufacturer", ""),
                        "component": {
                            k: component.get(k, "")
                            for k in (
                                "value",
                                "footprint",
                                "description",
                                "part_number",
                            )
                        },
                        "candidate_ordering_codes": candidates,
                        "document_id": document["id"],
                        "extracted_pages": [
                            {"page": page, "text": texts[page - 1][:18000]}
                            for page in relevant[:12]
                        ],
                    },
                    OrderingIdentity,
                    [document],
                    validator=lambda value: validate_ordering(
                        value, part["part_number"], component, texts
                    ),
                )
            except ProviderError:
                result["note"] = (
                    "Automatic package/suffix coverage could not be established. The PDF remains available as unverified evidence."
                )
                answer = {"id": document["id"], **result}
                self.assessment_cache[key] = answer
                self.store.execute(
                    "UPDATE documents SET identity=? WHERE id=? AND review_id=?",
                    (json.dumps(result), document["id"], self.review_id),
                )
                return answer
            if proof.covered:
                result.update(
                    identity_confirmed=True,
                    method="documented_suffix",
                    ordering_code=proof.ordering_code,
                    footprint=component["footprint"],
                    evidence=[e.model_dump() for e in proof.evidence],
                    note="Document coverage verified automatically: "
                    + proof.explanation
                    + " Source part identifier preserved; exact pin/package behavior remains subject to circuit review.",
                )
            else:
                result["note"] = proof.explanation
            self.assessment_cache[key] = {"id": document["id"], **result}
        self.store.execute(
            "UPDATE documents SET identity=? WHERE id=? AND review_id=?",
            (json.dumps(result), document["id"], self.review_id),
        )
        return {"id": document["id"], **result}

    def cached(self, part, review=None):
        part_number = part["part_number"] if isinstance(part, dict) else part
        rows = self.store.rows(
            "SELECT * FROM documents WHERE review_id=? ORDER BY created",
            (self.review_id,),
        )
        self.pending_document = None
        # All documents remain review-scoped. Recheck text rather than guessing aliases.
        attached = part.get("document_id") if isinstance(part, dict) else None
        rows.sort(
            key=lambda row: (
                row["id"] != attached,
                normalize(row["part_number"]) != normalize(part_number),
            )
        )
        for row in rows:
            path = self.directory / row["filename"]
            if not path.exists():
                continue
            identity = json.loads(row["identity"])
            footprint = (
                review["graph"]["components"].get(part["ref"], {}).get("footprint", "")
                if review and isinstance(part, dict)
                else None
            )
            different_package = (
                identity.get("method") == "documented_suffix"
                and footprint is not None
                and identity.get("footprint") != footprint
            )
            if (
                identity.get("identity_version") != 2
                or normalize(identity.get("part_number", "")) != normalize(part_number)
                or different_package
            ):
                identity = validate_pdf(path.read_bytes(), part_number)
            result = {"id": row["id"], **identity}
            if not result["identity_confirmed"] and review and isinstance(part, dict):
                result = self.assess(review, part, self.document(row["id"]))
            self.store.execute(
                "UPDATE documents SET identity=? WHERE id=? AND review_id=?",
                (
                    json.dumps({k: v for k, v in result.items() if k != "id"}),
                    row["id"],
                    self.review_id,
                ),
            )
            if result["identity_confirmed"]:
                return result
            if normalize(row["part_number"]).startswith(normalize(part_number)):
                self.pending_document = self.pending_document or result
        return None

    def discover_brave(self, review, part):
        number = part["part_number"].strip()
        manufacturer = part["manufacturer"].strip()
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.+_/#-]{2,63}", number):
            return [], "No suitable manufacturer part number for Brave Search."
        if not re.fullmatch(r"[A-Za-z0-9 .&-]{1,48}", manufacturer):
            manufacturer = ""
        query = f'"{number}" {manufacturer} datasheet filetype:pdf'
        query_key = query.casefold()
        if query_key in self.brave_searches:
            return self.brave_searches[query_key]
        if len(self.brave_searches) >= MAX_BRAVE_QUERIES:
            return [], "Brave Search query limit reached."
        self.provider.check_budget(review)
        try:
            response = httpx.get(
                "https://api.search.brave.com/res/v1/web/search",
                headers={
                    "X-Subscription-Token": self.provider.settings.brave_search_key
                },
                params={"q": query, "count": 5, "result_filter": "web"},
                timeout=8,
                follow_redirects=False,
            )
            response.raise_for_status()
            results = response.json().get("web", {}).get("results", [])
            urls = list(
                dict.fromkeys(
                    item["url"]
                    for item in results[:5]
                    if isinstance(item, dict)
                    and isinstance(item.get("url"), str)
                    and item["url"].startswith("https://")
                )
            )
            result = urls, "No matching PDF found with Brave Search."
        except (httpx.HTTPError, ValueError, AttributeError, TypeError):
            result = [], "Brave Search is temporarily unavailable."
        self.brave_searches[query_key] = result
        return result

    def acquire(self, review, part):
        cached = self.cached(part, review)
        if cached:
            return cached
        pending = self.pending_document
        entry = self.entry(part["part_number"])
        urls = list(entry.get("urls", [])) if entry else []
        errors = []
        hint = (
            review["graph"]["components"].get(part["ref"], {}).get("datasheet_url", "")
        )
        if hint.startswith("http://"):
            hint = "https://" + hint[7:]
        if hint.startswith("https://"):
            try:
                raw, final = self.download(hint)
                result = self.ingest(
                    raw, part["part_number"], part["manufacturer"], hint, final
                )
                if not result["identity_confirmed"]:
                    result = self.assess(review, part, self.document(result["id"]))
                if result["identity_confirmed"]:
                    return result
                pending = pending or result
            except (ValueError, httpx.HTTPError, OSError):
                errors.append("Could not download or read the netlist datasheet.")
        if not urls and self.provider.settings.brave_search_key:
            urls, note = self.discover_brave(review, part)
            errors.append(note)
        elif not urls and review["settings"]["backend"] == "openrouter":
            from .provider import ProviderError

            try:
                discovered = self.provider.call(
                    review,
                    "discover:" + part["part_number"],
                    "Find the best available manufacturer datasheet PDF for this component. Use web search once. "
                    "Rank HTTPS PDF URLs backed by observed search citations: official exact-device datasheet first, "
                    "then the applicable manufacturer family datasheet. Prefer complete documents with ordering and "
                    "package information over summaries or application notes. Do not invent URLs or substitute a different device.",
                    {
                        "part_number": part["part_number"],
                        "manufacturer": part["manufacturer"],
                    },
                    Discovery,
                    search=True,
                )
            except ProviderError:
                errors.append("OpenRouter datasheet search is temporarily unavailable.")
            else:
                urls = [c.url for c in discovered.candidates]
                errors.extend(discovered.limitations)
        elif not urls:
            errors.append("Set BRAVE_SEARCH_API_KEY to discover missing datasheets.")
        for url in urls[:5]:
            try:
                raw, final = self.download(url)
                result = self.ingest(
                    raw, part["part_number"], part["manufacturer"], url, final
                )
                if not result["identity_confirmed"]:
                    result = self.assess(review, part, self.document(result["id"]))
                if result["identity_confirmed"]:
                    return result
                pending = pending or result
                errors.append(result["note"])
            except (ValueError, httpx.HTTPError, OSError):
                errors.append("Could not download or read a candidate datasheet.")
        if pending:
            # Use the best available PDF as evidence without claiming verified identity.
            return pending
        return {
            "id": None,
            "identity_confirmed": False,
            "note": "; ".join(errors)[-2000:] or "No validated datasheet found.",
        }
