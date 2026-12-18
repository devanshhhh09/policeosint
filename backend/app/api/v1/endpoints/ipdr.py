"""
IPDR (Internet Protocol Detail Record) Analyzer
Extracts IPv4/IPv6 from uploaded PDFs and enriches with GeoIP data.
Standard LEA tool — used under Section 91 CrPC for court-ordered IP records.
"""
import re, io, csv, asyncio, hashlib
from datetime import datetime, timezone
from typing import Any
from fastapi import APIRouter, Depends, UploadFile, File, Form
from fastapi.responses import JSONResponse
import httpx

from app.db.models.user import User
from app.api.deps import get_current_user, require_perm
from app.core.config import settings

router = APIRouter()

# ── Regex patterns ─────────────────────────────────────────────────────────────
IPV4_PATTERN = re.compile(
    r'\b(?:(?:25[0-5]|2[0-4]\d|[01]?\d\d?)\.){3}(?:25[0-5]|2[0-4]\d|[01]?\d\d?)\b'
)
IPV6_PATTERN = re.compile(
    r'\b(?:[0-9a-fA-F]{1,4}:){7}[0-9a-fA-F]{1,4}\b'
    r'|\b(?:[0-9a-fA-F]{1,4}:){1,7}:\b'
    r'|\b::(?:[0-9a-fA-F]{1,4}:){0,6}[0-9a-fA-F]{1,4}\b'
    r'|\b(?:[0-9a-fA-F]{1,4}:){1,6}:[0-9a-fA-F]{1,4}\b'
)

# IPs to skip (private, loopback, reserved)
SKIP_RANGES = [
    re.compile(r'^10\.'),
    re.compile(r'^172\.(1[6-9]|2\d|3[01])\.'),
    re.compile(r'^192\.168\.'),
    re.compile(r'^127\.'),
    re.compile(r'^0\.'),
    re.compile(r'^169\.254\.'),
    re.compile(r'^255\.'),
    re.compile(r'^224\.'),
    re.compile(r'^::1$'),
    re.compile(r'^fc'),
    re.compile(r'^fd'),
    re.compile(r'^fe80'),
]

def _is_private(ip: str) -> bool:
    return any(p.match(ip.lower()) for p in SKIP_RANGES)


def _extract_text_from_pdf(pdf_bytes: bytes) -> str:
    """Extract text from PDF using pypdf."""
    try:
        import pypdf
        reader = pypdf.PdfReader(io.BytesIO(pdf_bytes))
        text   = ""
        for page in reader.pages:
            text += page.extract_text() or ""
        return text
    except ImportError:
        pass
    try:
        import pdfminer.high_level as pdfminer
        return pdfminer.extract_text(io.BytesIO(pdf_bytes))
    except ImportError:
        pass
    # Last resort: raw text extraction
    text = pdf_bytes.decode("utf-8", errors="ignore")
    return text


# ── CSV support ────────────────────────────────────────────────────────────────
_CSV_IP_HEADERS = {
    "ip", "ipaddress", "sourceip", "srcip", "destinationip", "dstip", "destip",
    "publicip", "remoteip", "clientip", "ipv4", "ipv6",
    "sourceipaddress", "destinationipaddress", "publicipaddress",
}
_CSV_FORMAT_HELP = (
    "CSV must have a header row with at least one IP column, e.g. "
    "'ip', 'ip_address', 'source_ip', 'public_ip', 'destination_ip', 'ipv4' or 'ipv6'. "
    "Comma, semicolon or tab delimiters are accepted."
)
_CSV_RESULT_CAP = 2000   # max rows returned to the UI for pre-enriched CSVs

def _norm_header(h: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (h or "").lower())


def _read_csv(csv_bytes: bytes) -> tuple[list[str], list[list[str]]]:
    """Decode + sniff delimiter + read. Raises ValueError with a friendly message."""
    if not csv_bytes.strip():
        raise ValueError("The CSV file is empty.")
    try:
        raw = csv_bytes.decode("utf-8-sig")
    except UnicodeDecodeError:
        raw = csv_bytes.decode("latin-1")
    try:
        delimiter = csv.Sniffer().sniff(raw[:4096], delimiters=",;\t").delimiter
    except csv.Error:
        delimiter = ","
    try:
        reader = csv.reader(io.StringIO(raw), delimiter=delimiter)
        header = next(reader, None)
        if not header or not any(c.strip() for c in header):
            raise ValueError("The CSV has no header row. " + _CSV_FORMAT_HELP)
        return [c.strip() for c in header], list(reader)
    except csv.Error as e:
        raise ValueError(f"Malformed CSV: {str(e)[:120]}. " + _CSV_FORMAT_HELP)


def _csv_ip_columns(headers: list[str]) -> dict[int, str]:
    """Return {column_index: 'source'|'destination'} for IP columns."""
    cols: dict[int, str] = {}
    for i, h in enumerate(headers):
        n = _norm_header(h)
        if n in _CSV_IP_HEADERS or n.endswith("ipaddress"):
            cols[i] = "destination" if n.startswith(("destination", "dst", "dest")) else "source"
    if not cols:
        raise ValueError(
            "No IP address column found. Columns detected: "
            + ", ".join(h or "(blank)" for h in headers[:15])
            + ". " + _CSV_FORMAT_HELP
        )
    return cols


def _extract_text_from_csv(csv_bytes: bytes) -> str:
    """Plain CSV → newline-separated IP text for the existing _extract_ips() pipeline."""
    headers, rows = _read_csv(csv_bytes)
    cols = _csv_ip_columns(headers)
    values = [r[i].strip() for r in rows for i in cols if i < len(r) and r[i].strip()]
    if not values:
        raise ValueError("The CSV has an IP column but no data rows.")
    return "\n".join(values)


def _truthy(v: str) -> bool:
    return str(v).strip().lower() in ("true", "1", "yes", "y", "t")


def _analyze_enriched_csv(csv_bytes: bytes, filename: str, badge: str):
    """
    If the CSV already carries a 'country' column, build the full analysis straight
    from the CSV (no IPinfo, no 50-IP cap). Returns None for plain IP-only CSVs.
    """
    import ipaddress
    headers, rows = _read_csv(csv_bytes)
    norm = [_norm_header(h) for h in headers]

    def find(names):
        return next((i for i, n in enumerate(norm) if n in names), None)

    c_country = find({"country", "countrycode", "sourcecountry"})
    if c_country is None:
        return None                      # not pre-enriched → normal IPinfo flow
    ip_cols = _csv_ip_columns(headers)
    c_isp   = find({"isp", "org", "organization", "provider"})
    c_asn   = find({"asn"})
    c_city  = find({"city"})
    c_risk  = find({"riskscore", "risk"})
    c_vpn   = find({"isvpn", "vpn"})
    c_proxy = find({"isproxy", "proxy"})
    c_tor   = find({"istor", "tor"})

    def cell(row, i):
        return row[i].strip() if i is not None and i < len(row) else ""

    agg: dict[str, dict] = {}
    for row in rows:
        for i, role in ip_cols.items():
            ip = cell(row, i)
            if not ip:
                continue
            try:
                ipaddress.ip_address(ip)
            except ValueError:
                continue
            rec = agg.get(ip)
            if rec is None:
                rec = agg[ip] = {
                    "ip": ip, "version": "IPv6" if ":" in ip else "IPv4",
                    "status": "no_geo", "hostname": "", "city": "", "region": "",
                    "country": "", "org": "", "asn": "", "isp": "",
                    "is_vpn": False, "is_proxy": False, "is_tor": False,
                    "abuse_contact": "", "google_maps": "",
                    "risk_score": 0, "risk_label": "LOW", "records": 0, "role": role,
                }
            rec["records"] += 1
            if role != "source":
                continue                 # country/ISP columns describe the source IP
            country = cell(row, c_country)
            rec["status"]  = "csv"
            rec["country"] = "IN" if country.lower() in ("india", "in") else country
            rec["isp"]     = rec["isp"]  or cell(row, c_isp)
            rec["org"]     = rec["isp"]
            rec["asn"]     = rec["asn"]  or cell(row, c_asn)
            rec["city"]    = rec["city"] or cell(row, c_city)
            rec["is_vpn"]   = rec["is_vpn"]   or _truthy(cell(row, c_vpn))
            rec["is_proxy"] = rec["is_proxy"] or _truthy(cell(row, c_proxy))
            rec["is_tor"]   = rec["is_tor"]   or _truthy(cell(row, c_tor))
            try:
                csv_risk = int(float(cell(row, c_risk))) if c_risk is not None else None
            except ValueError:
                csv_risk = None
            if csv_risk is not None:
                rec["risk_score"] = max(rec["risk_score"], csv_risk)

    if not agg:
        raise ValueError("The CSV has an IP column but no valid IP addresses.")

    for r in agg.values():
        if r["status"] == "csv":
            if not r["risk_score"]:      # no risk column → same rules as the IPinfo path
                risk = (40 if r["is_tor"] else 0) + (25 if r["is_proxy"] else 0) + (20 if r["is_vpn"] else 0)
                if r["country"] not in ("IN", ""):
                    risk += 15
                r["risk_score"] = min(risk, 100)
            r["risk_label"] = "HIGH" if r["risk_score"] >= 60 else "MEDIUM" if r["risk_score"] >= 30 else "LOW"

    all_recs = list(agg.values())
    geo      = [r for r in all_recs if r["status"] == "csv"]
    countries: dict[str, int] = {}
    isps: dict[str, int] = {}
    for r in geo:
        c = r["country"] or "Unknown"
        i = r["isp"] or "Unknown"
        countries[c] = countries.get(c, 0) + 1
        isps[i]      = isps.get(i, 0) + 1

    high_risk = sorted((r for r in geo if r["risk_score"] >= 60), key=lambda r: -r["risk_score"])
    ranked    = sorted(all_recs, key=lambda r: (r["status"] != "csv", -r["risk_score"]))
    shown     = ranked[:_CSV_RESULT_CAP]

    return {
        "filename":    filename,
        "file_size":   len(csv_bytes),
        "text_length": 0,
        "source":      "csv_columns",
        "analyzed_at": datetime.now(timezone.utc).isoformat(),
        "analyzed_by": badge,
        "summary": {
            "total_ips_found":       len(all_recs),
            "ipv4_count":            sum(1 for r in all_recs if r["version"] == "IPv4"),
            "ipv6_count":            sum(1 for r in all_recs if r["version"] == "IPv6"),
            "successfully_enriched": len(geo),
            "high_risk_count":       len(high_risk),
            "foreign_ips":           sum(1 for r in geo if r["country"] not in ("IN", "")),
            "tor_vpn_proxy":         sum(1 for r in geo if r["is_tor"] or r["is_proxy"] or r["is_vpn"]),
            "unique_countries":      len(countries),
            "unique_isps":           len(isps),
            "top_countries":         dict(sorted(countries.items(), key=lambda x: x[1], reverse=True)[:8]),
            "top_isps":              dict(sorted(isps.items(),      key=lambda x: x[1], reverse=True)[:8]),
        },
        "results":       shown,
        "high_risk_ips": high_risk[:50],
    }


def _extract_ips(text: str) -> dict[str, list[str]]:
    """Extract all unique IPs from text, separated by version."""
    ipv4s = list(dict.fromkeys(
        ip for ip in IPV4_PATTERN.findall(text)
        if not _is_private(ip)
    ))
    ipv6s = list(dict.fromkeys(
        ip for ip in IPV6_PATTERN.findall(text)
        if not _is_private(ip)
    ))
    return {"ipv4": ipv4s, "ipv6": ipv6s}


async def _lookup_ip(ip: str, session: httpx.AsyncClient) -> dict[str, Any]:
    """Look up a single IP via IPinfo."""
    result: dict[str, Any] = {
        "ip":       ip,
        "version":  "IPv6" if ":" in ip else "IPv4",
        "status":   "pending",
    }
    try:
        params = {"token": settings.IPINFO_TOKEN} if settings.IPINFO_TOKEN else {}
        resp   = await session.get(
            f"https://ipinfo.io/{ip}/json",
            params=params,
            timeout=8,
        )
        if resp.status_code == 200:
            d   = resp.json()
            org = d.get("org", "")
            result.update({
                "status":    "found",
                "hostname":  d.get("hostname", ""),
                "city":      d.get("city",     ""),
                "region":    d.get("region",   ""),
                "country":   d.get("country",  ""),
                "org":       org,
                "asn":       org.split()[0] if org else "",
                "isp":       " ".join(org.split()[1:]) if org else "",
                "timezone":  d.get("timezone", ""),
                "loc":       d.get("loc",      ""),
                "postal":    d.get("postal",   ""),
                "is_vpn":    d.get("privacy",  {}).get("vpn",   False),
                "is_proxy":  d.get("privacy",  {}).get("proxy", False),
                "is_tor":    d.get("privacy",  {}).get("tor",   False),
                "abuse_contact": d.get("abuse", {}).get("email", ""),
                "google_maps": f"https://maps.google.com/maps?q={d.get('loc','')}" if d.get("loc") else "",
            })
            # Risk scoring
            risk = 0
            if result.get("is_tor"):   risk += 40
            if result.get("is_proxy"): risk += 25
            if result.get("is_vpn"):   risk += 20
            if result.get("country") not in ("IN", ""):
                risk += 15  # Foreign IP in Indian IPDR
            result["risk_score"] = min(risk, 100)
            result["risk_label"] = (
                "HIGH"   if risk >= 60 else
                "MEDIUM" if risk >= 30 else "LOW"
            )
        else:
            result["status"] = "not_found"
    except Exception as e:
        result["status"] = "error"
        result["error"]  = str(e)
    return result


@router.post("/analyze")
async def analyze_ipdr(
    file:         UploadFile = File(...),
    include_private: bool    = Form(False),
    current_user: User       = Depends(require_perm("investigate:run")),
):
    """
    Upload an IPDR PDF. Extracts all IPv4/IPv6 addresses,
    enriches with GeoIP, ISP, ASN, and risk scoring.
    """
    # Validate file (PDF or CSV)
    fname = (file.filename or "").lower()
    is_pdf, is_csv = fname.endswith(".pdf"), fname.endswith(".csv")
    if not (is_pdf or is_csv):
        return JSONResponse(status_code=400, content={"error": "Unsupported file type. Please upload a PDF or CSV file."})

    pdf_bytes = await file.read()   # raw upload bytes (PDF or CSV)
    if len(pdf_bytes) == 0:
        return JSONResponse(status_code=422, content={"error": "The uploaded file is empty."})
    if len(pdf_bytes) > 50 * 1024 * 1024:
        return JSONResponse(status_code=413, content={"error": "File too large — max 50MB"})

    # Extract text
    if is_csv:
        try:
            enriched_resp = _analyze_enriched_csv(pdf_bytes, file.filename, current_user.badge_number)
            if enriched_resp is not None:
                return enriched_resp
            text = _extract_text_from_csv(pdf_bytes)
        except ValueError as e:
            return JSONResponse(status_code=422, content={"error": str(e)})
    else:
        text = _extract_text_from_pdf(pdf_bytes)
        if not text.strip():
            return JSONResponse(status_code=422, content={"error": "Could not extract text from PDF"})

    # Extract IPs
    ips     = _extract_ips(text)
    all_ips = ips["ipv4"] + ips["ipv6"]

    if not all_ips:
        return JSONResponse(status_code=404, content={
            "error": "No public IP addresses found in the PDF",
            "tip":   "Ensure the PDF contains IP address logs in standard format",
        })

    # Enrich all IPs concurrently (max 50)
    all_ips = all_ips[:50]
    async with httpx.AsyncClient() as session:
        tasks   = [_lookup_ip(ip, session) for ip in all_ips]
        results = await asyncio.gather(*tasks, return_exceptions=True)

    enriched = []
    for r in results:
        if isinstance(r, dict):
            enriched.append(r)

    # Summary stats
    countries = {}
    isps      = {}
    for r in enriched:
        c = r.get("country", "Unknown") or "Unknown"
        i = r.get("isp",     "Unknown") or "Unknown"
        countries[c] = countries.get(c, 0) + 1
        isps[i]      = isps.get(i, 0) + 1

    high_risk = [r for r in enriched if r.get("risk_score", 0) >= 60]
    foreign   = [r for r in enriched if r.get("country","") not in ("IN","")]
    tor_vpn   = [r for r in enriched if r.get("is_tor") or r.get("is_proxy") or r.get("is_vpn")]

    return {
        "filename":       file.filename,
        "file_size":      len(pdf_bytes),
        "text_length":    len(text),
        "analyzed_at":    datetime.now(timezone.utc).isoformat(),
        "analyzed_by":    current_user.badge_number,
        "summary": {
            "total_ips_found":   len(all_ips),
            "ipv4_count":        len(ips["ipv4"]),
            "ipv6_count":        len(ips["ipv6"]),
            "successfully_enriched": len(enriched),
            "high_risk_count":   len(high_risk),
            "foreign_ips":       len(foreign),
            "tor_vpn_proxy":     len(tor_vpn),
            "unique_countries":  len(countries),
            "unique_isps":       len(isps),
            "top_countries":     dict(sorted(countries.items(), key=lambda x: x[1], reverse=True)[:8]),
            "top_isps":          dict(sorted(isps.items(),      key=lambda x: x[1], reverse=True)[:8]),
        },
        "results": enriched,
        "high_risk_ips": high_risk,
    }


@router.post("/lookup")
async def lookup_single_ip(
    payload: dict,
    current_user: User = Depends(get_current_user),
):
    """Look up a single IP address."""
    ip = payload.get("ip","").strip()
    if not ip:
        return JSONResponse(status_code=400, content={"error": "IP address required"})
    async with httpx.AsyncClient() as session:
        return await _lookup_ip(ip, session)
