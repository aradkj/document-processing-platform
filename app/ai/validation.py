"""Strict validation, sanitization, and provenance rules for AI and OCR outputs."""

from __future__ import annotations

import hashlib
import ipaddress
import json
import math
import re
import socket
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse, urlunparse

from app.ai.exceptions import AIValidationError

_HTML_TAG_RE = re.compile(r"<\s*[a-zA-Z/!][^>]*>", re.IGNORECASE)
_UNCLOSED_DANGEROUS_TAG_RE = re.compile(
    r"<\s*(script|iframe|object|embed|style|svg|img|a)\b.*",
    re.IGNORECASE | re.DOTALL,
)
_DANGEROUS_URI_RE = re.compile(
    r"(javascript|vbscript)\s*:|data\s*:\s*(text/html|image/svg\+xml|application/xhtml\+xml)",
    re.IGNORECASE,
)
_INLINE_EVENT_RE = re.compile(r"\bon[a-z]{2,20}\s*=", re.IGNORECASE)
_CONTROL_CHAR_RE = re.compile(
    r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u200b-\u200f\u202a-\u202e\u2066-\u2069\ufeff]"
)
_METADATA_HOSTNAMES = frozenset({"metadata.google.internal", "metadata"})
_CGNAT_NETWORK = ipaddress.ip_network("100.64.0.0/10")


def _validate_resolved_ip(
    ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address,
    *,
    allow_private_networks: bool = False,
) -> bool:
    """Validate an IP address (unwrapping IPv4-mapped IPv6) and return `is_loopback`."""
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        raise AIValidationError("IPv4-mapped IPv6 addresses are forbidden in provider endpoints.")
    if ip_obj.is_link_local or str(ip_obj) in ("169.254.169.254", "100.100.100.200"):
        raise AIValidationError("Link-local/cloud metadata provider IP is forbidden.")
    if ip_obj.is_unspecified:
        raise AIValidationError("Unspecified bind IP cannot be used as provider endpoint.")
    if ip_obj.is_multicast:
        raise AIValidationError("Multicast IP cannot be used as provider endpoint.")
    if ip_obj.is_loopback:
        return True
    if isinstance(ip_obj, ipaddress.IPv4Address) and ip_obj in _CGNAT_NETWORK:
        raise AIValidationError("Carrier-grade NAT (100.64.0.0/10) provider IP is forbidden.")
    if ip_obj.is_reserved:
        raise AIValidationError("Reserved non-global IP cannot be used as provider endpoint.")
    if ip_obj.is_private or not ip_obj.is_global:
        if allow_private_networks and ip_obj.is_private:
            return False
        raise AIValidationError(
            "Private or non-global IP addresses are forbidden for provider endpoints."
        )
    return False


def _is_alternate_numeric_ip(host: str) -> bool:
    """Detect obfuscated integer, hex, octal, or shortened IPv4 hostnames (e.g. 2130706433)."""
    labels = host.split(".")
    if not labels or not all(
        re.fullmatch(r"(?:0x[0-9a-f]+|0[0-7]*|[1-9][0-9]*)", lbl, re.IGNORECASE) for lbl in labels
    ):
        return False
    try:
        socket.inet_aton(host)
        return True
    except OSError:
        return len(labels) == 1 and labels[0].isdigit()


@dataclass(frozen=True, slots=True)
class ExtractionSchemaDefinition:
    """Versioned extraction schema specification."""

    name: str
    version: str
    field_descriptions: dict[str, str]
    field_types: dict[str, str]  # 'string', 'number', 'string_list'


EXTRACTION_SCHEMAS: dict[str, ExtractionSchemaDefinition] = {
    "invoice": ExtractionSchemaDefinition(
        name="invoice",
        version="invoice.v1",
        field_descriptions={
            "vendor_name": "Legal supplier or issuer name, or null if absent",
            "invoice_number": "Invoice identifier string, or null if absent",
            "invoice_date": "ISO-8601 date string (YYYY-MM-DD) if present, or null",
            "due_date": "ISO-8601 due date string if present, or null",
            "currency": "3-letter ISO currency code if present, or null",
            "total_amount": "Numeric grand total if present, or null",
            "line_items": "List of concise line item description strings (max 50)",
        },
        field_types={
            "vendor_name": "string",
            "invoice_number": "string",
            "invoice_date": "string",
            "due_date": "string",
            "currency": "string",
            "total_amount": "number",
            "line_items": "string_list",
        },
    ),
    "receipt": ExtractionSchemaDefinition(
        name="receipt",
        version="receipt.v1",
        field_descriptions={
            "merchant_name": "Merchant or store name, or null if absent",
            "transaction_date": "ISO-8601 transaction date, or null if absent",
            "currency": "3-letter currency code, or null if absent",
            "total_amount": "Numeric total paid, or null if absent",
            "payment_method": "Payment method summary, or null if absent",
        },
        field_types={
            "merchant_name": "string",
            "transaction_date": "string",
            "currency": "string",
            "total_amount": "number",
            "payment_method": "string",
        },
    ),
    "contract": ExtractionSchemaDefinition(
        name="contract",
        version="contract.v1",
        field_descriptions={
            "title": "Agreement title, or null if absent",
            "parties": "List of named contracting parties",
            "effective_date": "ISO-8601 effective date, or null if absent",
            "termination_notice": "Summary of termination or renewal terms, or null",
            "governing_law": "Jurisdiction/governing law clause, or null if absent",
        },
        field_types={
            "title": "string",
            "parties": "string_list",
            "effective_date": "string",
            "termination_notice": "string",
            "governing_law": "string",
        },
    ),
    "generic_key_value": ExtractionSchemaDefinition(
        name="generic_key_value",
        version="generic_key_value.v1",
        field_descriptions={
            "document_title": "Observed document title or heading, or null",
            "key_dates": "List of explicit dates found in the text",
            "key_entities": "List of organizations/people explicitly named",
            "identifiers": "List of document IDs or reference numbers found",
        },
        field_types={
            "document_title": "string",
            "key_dates": "string_list",
            "key_entities": "string_list",
            "identifiers": "string_list",
        },
    ),
}


def get_extraction_schema(schema_name: str) -> ExtractionSchemaDefinition:
    """Resolve a registered extraction schema cleanly or fail closed."""
    normalized = (schema_name or "").strip().lower()
    schema = EXTRACTION_SCHEMAS.get(normalized)
    if schema is None:
        raise AIValidationError(
            f"Unsupported extraction schema '{schema_name}'. "
            f"Allowed: {', '.join(sorted(EXTRACTION_SCHEMAS))}."
        )
    return schema


def validate_provider_endpoint_url(
    raw_url: str,
    *,
    require_https_external: bool = False,
    allow_private_networks: bool = False,
) -> tuple[str, bool]:
    """Validate provider HTTP(S) endpoint URL and return `(normalized_url, is_external)`.

    Blocks non-HTTP(S) schemes, embedded URL credentials, IPv6 zone IDs, alternate numeric
    IP encodings, link-local/cloud metadata, unspecified, multicast, reserved, and (by default)
    private/non-global IP ranges. Classifies only loopback addresses as non-external local host.
    """
    cleaned = (raw_url or "").strip()
    if not cleaned:
        raise AIValidationError("Provider endpoint URL cannot be empty.")
    parsed = urlparse(cleaned)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise AIValidationError(
            f"Unsupported provider URL scheme '{scheme or 'none'}'; expected http or https."
        )
    if parsed.username is not None or parsed.password is not None:
        raise AIValidationError("Provider URL must not contain embedded userinfo credentials.")
    if "%" in (parsed.netloc or ""):
        raise AIValidationError("Provider URL must not contain IPv6 zone identifiers.")
    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise AIValidationError("Provider endpoint URL must include a valid hostname.")

    if host in _METADATA_HOSTNAMES:
        raise AIValidationError("Link-local/cloud metadata provider endpoints are forbidden.")

    is_loopback = host == "localhost"
    try:
        ip_obj = ipaddress.ip_address(host.strip("[]"))
        is_loopback = _validate_resolved_ip(ip_obj, allow_private_networks=allow_private_networks)
    except ValueError:
        if _is_alternate_numeric_ip(host):
            raise AIValidationError(
                "Alternate numeric IP representations are forbidden in provider URLs."
            ) from None

    is_external = not is_loopback
    if require_https_external and is_external and scheme != "https":
        raise AIValidationError(
            "External non-loopback AI/OCR provider endpoints must use HTTPS in production."
        )
    return cleaned.rstrip("/"), is_external


def resolve_and_validate_provider_host(
    raw_url: str,
    *,
    require_https_external: bool = False,
    allow_private_networks: bool = False,
    resolver: Callable[..., Sequence[Any]] | None = None,
) -> tuple[str, dict[str, str], dict[str, Any]]:
    """Resolve provider hostname via DNS, validate every IP, and return pinned connect params.

    Returns `(pinned_url, extra_headers, request_extensions)` so the HTTP client connects
    directly to the validated IP (preventing DNS rebinding TOCTOU) while preserving `Host`
    and TLS `sni_hostname` verification.
    """
    normalized_url, _ = validate_provider_endpoint_url(
        raw_url,
        require_https_external=require_https_external,
        allow_private_networks=allow_private_networks,
    )
    parsed = urlparse(normalized_url)
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").strip().lower()
    port = parsed.port or (443 if scheme == "https" else 80)

    try:
        ipaddress.ip_address(host.strip("[]"))
        return normalized_url, {}, {}
    except ValueError:
        pass

    resolve_fn = resolver if resolver is not None else socket.getaddrinfo
    try:
        records = list(resolve_fn(host, port, type=socket.SOCK_STREAM))
    except OSError as exc:
        raise AIValidationError(f"Failed to resolve provider hostname '{host}'.") from exc
    if not records:
        raise AIValidationError(f"Provider hostname '{host}' returned no DNS addresses.")

    validated_ips: list[tuple[ipaddress.IPv4Address | ipaddress.IPv6Address, bool]] = []
    for rec in records:
        sockaddr = rec[4]
        raw_ip = str(sockaddr[0]).split("%", 1)[0]
        ip_obj = ipaddress.ip_address(raw_ip)
        ip_is_loopback = _validate_resolved_ip(
            ip_obj, allow_private_networks=allow_private_networks
        )
        if host != "localhost" and ip_is_loopback:
            raise AIValidationError(
                f"Provider hostname '{host}' resolved to prohibited loopback IP."
            )
        validated_ips.append((ip_obj, ip_is_loopback))

    if host == "localhost" and not all(lb for _, lb in validated_ips):
        raise AIValidationError("Localhost provider hostname resolved to non-loopback IP.")

    chosen_ip = validated_ips[0][0]
    ip_host = f"[{chosen_ip}]" if isinstance(chosen_ip, ipaddress.IPv6Address) else str(chosen_ip)
    pinned_netloc = f"{ip_host}:{parsed.port}" if parsed.port else ip_host
    pinned_url = urlunparse(parsed._replace(netloc=pinned_netloc))
    headers = {"Host": parsed.netloc}
    extensions: dict[str, Any] = {"sni_hostname": host} if scheme == "https" else {}
    return pinned_url, headers, extensions


def sanitize_rendered_text(value: str, *, max_len: int) -> str:
    """Remove control/bidi chars and neutralize HTML tags, event handlers, and script URIs."""
    no_ctrl = _CONTROL_CHAR_RE.sub("", value)
    safe = _HTML_TAG_RE.sub("[filtered_tag]", no_ctrl)
    safe = _UNCLOSED_DANGEROUS_TAG_RE.sub("[filtered_tag]", safe)
    safe = _DANGEROUS_URI_RE.sub("[filtered_uri]:", safe)
    safe = _INLINE_EVENT_RE.sub("[filtered_attr]=", safe).strip()
    if len(safe) > max_len:
        raise AIValidationError("AI output exceeded maximum allowed text length.")
    return safe


def parse_classification_categories(raw: str) -> tuple[str, ...]:
    """Parse comma-separated classification allowlist cleanly."""
    cats = tuple(dict.fromkeys(c.strip().lower() for c in (raw or "").split(",") if c.strip()))
    return cats or ("general",)


def validate_classification_output(
    raw_json: dict[str, Any],
    *,
    allowed_categories: tuple[str, ...],
    max_output_chars: int,
) -> dict[str, Any]:
    """Validate and normalize document classification output strictly."""
    if not isinstance(raw_json, dict):
        raise AIValidationError("Classification provider returned a non-object JSON payload.")

    cat = raw_json.get("category")
    if not isinstance(cat, str) or cat.strip().lower() not in allowed_categories:
        raise AIValidationError("Classification output category is invalid or outside policy.")
    normalized_cat = cat.strip().lower()

    confidence = raw_json.get("confidence")
    if confidence is not None:
        if isinstance(confidence, bool) or not isinstance(confidence, (int, float)):
            raise AIValidationError("Classification confidence must be a finite number in [0, 1].")
        conf_f = float(confidence)
        if not math.isfinite(conf_f) or conf_f < 0.0 or conf_f > 1.0:
            raise AIValidationError("Classification confidence must be within [0.0, 1.0].")
        confidence_val: float | None = round(conf_f, 4)
    else:
        confidence_val = None

    rationale_raw = raw_json.get("rationale", "")
    if rationale_raw is None:
        rationale_raw = ""
    if not isinstance(rationale_raw, str):
        raise AIValidationError("Classification rationale must be a string.")
    rationale = sanitize_rendered_text(rationale_raw, max_len=min(2000, max_output_chars))

    evidence_raw = raw_json.get("grounding_evidence", [])
    if not isinstance(evidence_raw, list) or len(evidence_raw) > 20:
        raise AIValidationError("Classification grounding_evidence must be a bounded list.")
    evidence: list[str] = []
    for item in evidence_raw:
        if not isinstance(item, str):
            raise AIValidationError("Classification grounding_evidence items must be strings.")
        evidence.append(sanitize_rendered_text(item, max_len=400))

    return {
        "category": normalized_cat,
        "confidence": confidence_val,
        "rationale": rationale,
        "grounding_evidence": evidence,
        "categories_evaluated": list(allowed_categories),
        "is_inferred": True,
        "content_origin": "ai_generated",
    }


def validate_extraction_output(
    raw_json: dict[str, Any],
    *,
    schema: ExtractionSchemaDefinition,
    source_document_id: str,
    max_output_chars: int,
) -> dict[str, Any]:
    """Validate structured extraction payload against strict schema types and provenance."""
    if not isinstance(raw_json, dict):
        raise AIValidationError("Extraction provider returned a non-object JSON payload.")

    fields_raw = raw_json.get("fields")
    if not isinstance(fields_raw, dict):
        raise AIValidationError("Extraction response missing valid 'fields' object.")

    unknown_keys = set(fields_raw.keys()) - set(schema.field_types.keys())
    if unknown_keys:
        raise AIValidationError("Extraction response contains unexpected fields outside schema.")

    validated_fields: dict[str, Any] = {}
    for fname, expected_type in schema.field_types.items():
        val = fields_raw.get(fname)
        if val is None:
            validated_fields[fname] = None
            continue
        if expected_type == "string":
            if not isinstance(val, str):
                raise AIValidationError(f"Extraction field '{fname}' must be string or null.")
            validated_fields[fname] = sanitize_rendered_text(
                val, max_len=min(2000, max_output_chars)
            )
        elif expected_type == "number":
            if isinstance(val, bool) or not isinstance(val, (int, float)):
                raise AIValidationError(f"Extraction field '{fname}' must be numeric or null.")
            num_f = float(val)
            if not math.isfinite(num_f):
                raise AIValidationError(f"Extraction field '{fname}' must be finite.")
            validated_fields[fname] = num_f
        elif expected_type == "string_list":
            if not isinstance(val, list) or len(val) > 50:
                raise AIValidationError(f"Extraction field '{fname}' must be a bounded list.")
            cleaned_list: list[str] = []
            for item in val:
                if not isinstance(item, str):
                    raise AIValidationError(
                        f"Extraction list field '{fname}' elements must be strings."
                    )
                cleaned_list.append(sanitize_rendered_text(item, max_len=500))
            validated_fields[fname] = cleaned_list

    inferred_raw = raw_json.get("inferred_notes", [])
    if not isinstance(inferred_raw, list) or len(inferred_raw) > 20:
        raise AIValidationError("Extraction 'inferred_notes' must be a bounded list.")
    inferred_notes = [
        sanitize_rendered_text(str(n), max_len=500)
        for n in inferred_raw
        if isinstance(n, str) and n.strip()
    ]

    prov_raw = raw_json.get("provenance", [])
    if not isinstance(prov_raw, list) or len(prov_raw) > 50:
        raise AIValidationError("Extraction 'provenance' must be a bounded list.")
    provenance: list[dict[str, Any]] = []
    for entry in prov_raw:
        if not isinstance(entry, dict):
            raise AIValidationError("Extraction provenance entries must be objects.")
        f_ref = entry.get("field")
        quote = entry.get("quote")
        page_hint = entry.get("page_hint")
        if not isinstance(f_ref, str) or f_ref not in schema.field_types:
            raise AIValidationError("Extraction provenance references unknown schema field.")
        if not isinstance(quote, str):
            raise AIValidationError("Extraction provenance 'quote' must be a string.")
        if page_hint is not None and (not isinstance(page_hint, int) or page_hint < 1):
            raise AIValidationError("Extraction provenance 'page_hint' must be positive integer.")
        provenance.append(
            {
                "field": f_ref,
                "quote": sanitize_rendered_text(quote, max_len=400),
                "page_hint": page_hint,
            }
        )

    return {
        "source_document_id": source_document_id,
        "schema_name": schema.name,
        "schema_version": schema.version,
        "fields": validated_fields,
        "inferred_notes": inferred_notes,
        "provenance": provenance,
        "content_origin": "ai_generated",
    }


def validate_summary_output(
    raw_json: dict[str, Any],
    *,
    source_document_id: str,
    truncated_input: bool,
    chars_analyzed: int,
    max_output_chars: int,
) -> dict[str, Any]:
    """Validate bounded document summary payload cleanly."""
    if not isinstance(raw_json, dict):
        raise AIValidationError("Summary provider returned a non-object JSON payload.")

    summary_raw = raw_json.get("summary")
    if not isinstance(summary_raw, str) or not summary_raw.strip():
        raise AIValidationError("Summary response must include a non-empty 'summary' string.")
    summary = sanitize_rendered_text(summary_raw, max_len=max_output_chars)

    key_points_raw = raw_json.get("key_points", [])
    if not isinstance(key_points_raw, list) or len(key_points_raw) > 20:
        raise AIValidationError("Summary 'key_points' must be a bounded list.")
    key_points: list[str] = []
    for pt in key_points_raw:
        if not isinstance(pt, str):
            raise AIValidationError("Summary key_points items must be strings.")
        key_points.append(sanitize_rendered_text(pt, max_len=600))

    uncertainties_raw = raw_json.get("uncertainties", [])
    if not isinstance(uncertainties_raw, list) or len(uncertainties_raw) > 20:
        raise AIValidationError("Summary 'uncertainties' must be a bounded list.")
    uncertainties: list[str] = []
    for u in uncertainties_raw:
        if not isinstance(u, str):
            raise AIValidationError("Summary uncertainties items must be strings.")
        uncertainties.append(sanitize_rendered_text(u, max_len=500))

    return {
        "source_document_id": source_document_id,
        "summary": summary,
        "key_points": key_points,
        "uncertainties": uncertainties,
        "truncated_input": truncated_input,
        "chars_analyzed": chars_analyzed,
        "is_ai_generated": True,
        "content_origin": "ai_generated",
    }


def validate_and_normalize_embeddings(
    vectors: tuple[tuple[float, ...], ...] | list[list[float]],
    *,
    expected_count: int,
    expected_dimensions: int,
) -> list[list[float]]:
    """Verify exact embedding dimensions, finiteness, non-zero norm, and L2-normalize."""
    if len(vectors) != expected_count:
        raise AIValidationError(
            f"Embedding provider returned {len(vectors)} vector(s) for {expected_count} chunk(s)."
        )
    normalized: list[list[float]] = []
    for vec in vectors:
        if len(vec) != expected_dimensions:
            raise AIValidationError(
                f"Embedding vector dimension mismatch: expected {expected_dimensions}, "
                f"got {len(vec)}."
            )
        floats: list[float] = []
        sq_sum = 0.0
        for val in vec:
            if isinstance(val, bool) or not isinstance(val, (int, float)):
                raise AIValidationError("Embedding vector contains non-numeric component.")
            f = float(val)
            if not math.isfinite(f):
                raise AIValidationError("Embedding vector contains NaN or Inf.")
            floats.append(f)
            sq_sum += f * f
        norm = math.sqrt(sq_sum)
        if norm <= 1e-12:
            raise AIValidationError("Embedding provider returned a zero-magnitude vector.")
        normalized.append([round(x / norm, 8) for x in floats])
    return normalized


def enforce_result_size_budget(payload: dict[str, Any], *, max_bytes: int) -> dict[str, Any]:
    """Reject serialized JSON result payloads exceeding AI_MAX_RESULT_SIZE_BYTES."""
    encoded = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    if len(encoded) > max_bytes:
        raise AIValidationError(
            f"AI result size ({len(encoded)} bytes) exceeds max budget ({max_bytes} bytes)."
        )
    return payload


def sha256_text(text: str) -> str:
    """Compute SHA-256 hex digest of normalized UTF-8 text."""
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()
