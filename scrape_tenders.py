#!/usr/bin/env python3
"""Find Spanish public tenders published on a date and build a review pack.

Primary source: the two official PLACSP open-data Atom/ZIP collections:
  * syndication 643 (contracting profiles hosted by PLACSP)
  * syndication 1044 (aggregated regional platforms)

The script deliberately does not treat an Atom ``updated`` timestamp as the
publication date. It filters the notice publication dates inside CODICE XML,
keeps call-for-tender notices (not award notices), and downloads the linked
PCAP/PPT documents for human verification.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from datetime import date, timedelta
from io import BytesIO
from pathlib import Path
from typing import Iterable
import unicodedata
from xml.etree import ElementTree as ET


FEEDS = {
    "perfiles": {
        "zip": "https://contrataciondelsectorpublico.gob.es/sindicacion/sindicacion_643/licitacionesPerfilesContratanteCompleto3_{year}{month}.zip",
        "atom": "https://contrataciondelestado.es/sindicacion/sindicacion_643/licitacionesPerfilesContratanteCompleto3.atom",
    },
    "agregadas": {
        "zip": "https://contrataciondelsectorpublico.gob.es/sindicacion/sindicacion_1044/PlataformasAgregadasSinMenores_{year}{month}.zip",
        "atom": "https://contrataciondelestado.es/sindicacion/sindicacion_1044/PlataformasAgregadasSinMenores.atom",
    },
}

USER_AGENT = "RetoScrapingLicitaciones/1.0 (educational use)"
DOWNLOAD_TIMEOUT = 60
NOTICE_TENDER_CODES = {
    "CN", "DOC_CN", "DOC_CD", "CONTRACTNOTICE", "CONTRACT_NOTICE",
    "INVITATION", "INVITATIONTOTENDER", "INVITATION_TO_TENDER",
}
RELEVANT_TERMS = re.compile(
    r"\b(software|programa informatico|aplicacion informatica|"
    r"desarrollo web|pagina web|portal web|sitio web|web|saas|ia|"
    r"inteligencia artificial|artificial intelligence|machine learning|"
    r"aprendizaje automatico|algoritmo|digitalizacion y clasificacion|"
    r"licencia.{0,30}(?:software|informatica)|(?:software|informatica).{0,30}licencia)\b",
    re.IGNORECASE,
)
NAME_TERMS = re.compile(r"pcap|ppt|pliego|prescrip|invitacion|caracteristicas", re.I)


def local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].split(":")[-1]


def norm(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", value.casefold())


def fold_text(value: str) -> str:
    """Normalize accents so Spanish text matching is independent of encoding."""
    return unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode("ascii").casefold()


def text_content(node: ET.Element) -> str:
    return " ".join(t.strip() for t in node.itertext() if t and t.strip())


def elements(root: ET.Element, *names: str) -> list[ET.Element]:
    wanted = {norm(n) for n in names}
    return [e for e in root.iter() if norm(local_name(e.tag)) in wanted]


def first_text(root: ET.Element, *names: str) -> str:
    for element in elements(root, *names):
        value = text_content(element)
        if value:
            return value
    return ""


def parse_iso_date(value: str) -> date | None:
    value = value.strip()
    if not value:
        return None
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        match = re.search(r"(\d{2})/(\d{2})/(\d{4})", value)
        if match:
            return date(int(match[3]), int(match[2]), int(match[1]))
    return None


def parse_amount(value: str) -> float | None:
    value = value.strip().replace("\u00a0", " ")
    if not value:
        return None
    # CODICE feeds use plain decimal numbers; tolerate localized strings too.
    if "," in value and "." in value:
        value = value.replace(".", "").replace(",", ".")
    elif "," in value:
        value = value.replace(",", ".")
    match = re.search(r"-?\d+(?:\.\d+)?", value)
    return float(match.group()) if match else None


def get_text_in(node: ET.Element, *names: str) -> str:
    return first_text(node, *names)


def budget_amounts(root: ET.Element) -> tuple[float | None, float | None]:
    """Read both amounts from the same CODICE BudgetAmount block."""
    for node in root.iter():
        if norm(local_name(node.tag)) == "budgetamount":
            without = parse_amount(get_text_in(node, "TaxExclusiveAmount"))
            with_vat = parse_amount(get_text_in(node, "TaxInclusiveAmount"))
            if without is not None or with_vat is not None:
                return without, with_vat
    # Some aggregated records flatten amounts or omit the wrapper.
    return (
        parse_amount(first_text(root, "TaxExclusiveAmount", "BudgetAmountWithoutTaxes", "BudgetAmountWithoutTax")),
        parse_amount(first_text(root, "TaxInclusiveAmount")),
    )


def submission_deadline(root: ET.Element) -> str:
    for node in root.iter():
        if norm(local_name(node.tag)) in {"tendersubmissiondeadlineperiod", "tendersubmissiondeadline"}:
            day = get_text_in(node, "EndDate", "Date")
            hour = get_text_in(node, "EndTime", "Time")
            if day:
                return f"{day} {hour}".strip()
    return ""


def notice_publications(root: ET.Element) -> list[tuple[date, str, str]]:
    """Return (PLACSP publication date, notice code, publication time).

    In CODICE syndication the main date is NoticeIssueDate. Some records omit
    it and instead expose IssueDate below the "Perfil del Contratante"
    AdditionalPublicationStatus, so that is the scoped fallback.
    """
    result: list[tuple[date, str, str]] = []
    for node in root.iter():
        if norm(local_name(node.tag)) != "validnoticeinfo":
            continue
        code = get_text_in(node, "NoticeTypeCode", "NoticeType", "TypeCode")
        date_text = get_text_in(node, "NoticeIssueDate")
        pub_date = parse_iso_date(date_text)
        if pub_date:
            result.append((pub_date, code, ""))
            continue

        for status in node.iter():
            if norm(local_name(status.tag)) != "additionalpublicationstatus":
                continue
            media = fold_text(get_text_in(status, "PublicationMediaName"))
            if "perfil" not in media or "contratante" not in media:
                continue
            status_date = parse_iso_date(get_text_in(status, "IssueDate", "PublicationDate"))
            if status_date:
                result.append((status_date, code, ""))
    if result:
        return result

    # Fallback for feed revisions which flatten publication metadata.
    for node in elements(root, "NoticeIssueDate", "PublicationDate", "NoticePublicationDate"):
        pub_date = parse_iso_date(text_content(node))
        if pub_date:
            parent_code = ""
            # Find code in closest parent is unavailable in ElementTree; use all
            # codes as a conservative fallback and let tender-code filtering run.
            codes = [text_content(e) for e in elements(root, "NoticeTypeCode")]
            parent_code = codes[0] if len(codes) == 1 else ""
            result.append((pub_date, parent_code, ""))
    return result


def atom_entry_payload(entry: ET.Element) -> ET.Element:
    contents = elements(entry, "content")
    if contents:
        # Atom content may contain XML elements or a serialized XML string.
        for child in list(contents[0]):
            if local_name(child.tag).casefold() not in {"div", "summary"}:
                return child
        if contents[0].text and contents[0].text.strip().startswith("<"):
            try:
                return ET.fromstring(contents[0].text)
            except ET.ParseError:
                pass
    return entry


def links_in(entry: ET.Element, payload: ET.Element) -> list[dict[str, str]]:
    links: list[dict[str, str]] = []
    for node in list(entry) + list(payload.iter()):
        if local_name(node.tag).casefold() != "link":
            continue
        href = node.attrib.get("href") or node.attrib.get("URI") or ""
        title = node.attrib.get("title") or node.attrib.get("name") or ""
        rel = node.attrib.get("rel", "")
        if href:
            links.append({"url": urllib.parse.urljoin("https://contrataciondelestado.es", href), "title": title, "rel": rel})
    # CODICE document references commonly store URI as element text.
    for node in elements(payload, "URI"):
        href = text_content(node)
        if href.startswith(("http://", "https://")):
            links.append({"url": href, "title": "", "rel": "document"})
    # Stable de-duplication.
    seen: set[str] = set()
    output = []
    for item in links:
        if item["url"] not in seen:
            output.append(item)
            seen.add(item["url"])
    return output


def parse_entry(entry: ET.Element, channel: str, target: date, threshold: float) -> dict | None:
    payload = atom_entry_payload(entry)
    publications = notice_publications(payload)
    matching = [(d, c, t) for d, c, t in publications if d == target]
    if not matching:
        return None

    title = first_text(payload, "ProcurementProjectName", "Name", "Title")
    # Some feeds repeat the procurement title elsewhere. Prefer the first title
    # below ProcurementProject if present.
    for node in payload.iter():
        if norm(local_name(node.tag)) == "procurementproject":
            preferred = get_text_in(node, "Name", "Title")
            if preferred:
                title = preferred
                break
    description = first_text(payload, "Description", "ProcurementProjectDescription", "Object")
    subject = " ".join(part for part in (title, description) if part)
    # CPV divisions 48 (software packages) and 72 (IT services) are candidate
    # signals even if the tender title contains only a product/brand name. Keep
    # them for manual screening; the CPV 72 family is intentionally broad.
    raw_cpv = [text_content(x) for x in elements(payload, "ItemClassificationCode", "CPVCode") if text_content(x)]
    cpv_codes = re.findall(r"\b\d{8}\b", " ".join(raw_cpv))
    cpv_candidate = any(code.startswith(("48", "72")) for code in cpv_codes)
    if not RELEVANT_TERMS.search(fold_text(subject)) and not cpv_candidate:
        return None

    amount, budget_with_vat = budget_amounts(payload)
    if amount is None or amount >= threshold:
        return None

    codes = [c.strip() for _, c, _ in matching if c.strip()]
    # Keep notices whose code indicates a call/invitation. If the code is absent,
    # retain it for manual review rather than silently dropping a real tender.
    is_tender = not codes or any(norm(c) in {norm(x) for x in NOTICE_TENDER_CODES} for c in codes)
    if not is_tender:
        return None

    atom_id = first_text(entry, "id")
    updated = first_text(entry, "updated")
    organ = first_text(payload, "ContractingPartyName", "BuyerProfileURI", "PartyName", "Name")
    # Prefer the name inside LocatedContractingParty.
    for node in payload.iter():
        if norm(local_name(node.tag)) == "locatedcontractingparty":
            organ = get_text_in(node, "Name") or organ
            break
    deadline = submission_deadline(payload)
    duration = first_text(payload, "DurationMeasure", "PlannedPeriod")
    cpv_values = raw_cpv
    files = []
    for item in links_in(entry, payload):
        label = item["title"] or item["url"].rsplit("/", 1)[-1]
        if item["rel"] == "document" or NAME_TERMS.search(fold_text(label)) or any(x in item["url"].casefold() for x in ("document", ".pdf", ".docx")):
            files.append({"name": label, "url": item["url"]})
    return {
        "channel": channel,
        "expediente": first_text(payload, "ContractFolderID", "ProcurementProjectID", "ContractFolderIdentifier"),
        "organ": organ,
        "title": title,
        "description": description,
        "publication_date": target.isoformat(),
        "publication_time": next((t for d, _, t in matching if t), ""),
        "notice_codes": codes,
        "budget_without_vat": amount,
        "budget_with_vat": budget_with_vat,
        "duration": duration,
        "deadline": deadline,
        "cpv": sorted(set(cpv_values)),
        "official_url": next((l["url"] for l in links_in(entry, payload) if l["rel"] == "alternate"), atom_id),
        "source_entry": atom_id,
        "atom_updated": updated,
        "documents": files,
        "review_status": "pendiente de comprobación manual en PCAP/PPT",
    }


def request_bytes(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/atom+xml,application/xml,application/zip,*/*"})
    with urllib.request.urlopen(req, timeout=DOWNLOAD_TIMEOUT) as response:
        return response.read()


def xml_documents(data: bytes, filename: str, target: date) -> Iterable[ET.Element]:
    if filename.casefold().endswith(".zip") or data[:4] == b"PK\x03\x04":
        with zipfile.ZipFile(BytesIO(data)) as archive:
            names = [name for name in archive.namelist() if name.casefold().endswith((".atom", ".xml"))]
            by_basename = {Path(name.replace("\\", "/")).name.casefold(): name for name in names}
            preferred_roots = (
                "licitacionesperfilescontratantecompleto3.atom",
                "plataformasagregadassinmenores.atom",
            )
            current_name = next((by_basename[name] for name in preferred_roots if name in by_basename), None)
            if current_name is None:
                raise ValueError(f"No se encontró el ATOM raíz oficial dentro de {filename}")

            visited: set[str] = set()
            while current_name and current_name not in visited:
                visited.add(current_name)
                try:
                    root = ET.fromstring(archive.read(current_name))
                except ET.ParseError:
                    break
                page_entries = elements(root, "entry")
                for entry in page_entries:
                    yield entry

                entry_updates = [parse_iso_date(first_text(entry, "updated")) for entry in page_entries]
                known_updates = [value for value in entry_updates if value]
                if known_updates and max(known_updates) < target - timedelta(days=1):
                    break

                next_href = ""
                for node in root.iter():
                    if local_name(node.tag).casefold() == "link" and node.attrib.get("rel", "").casefold() == "next":
                        next_href = node.attrib.get("href", "")
                        break
                next_basename = Path(urllib.parse.urlparse(next_href).path.replace("\\", "/")).name.casefold()
                current_name = by_basename.get(next_basename, "")
    else:
        root = ET.fromstring(data)
        for entry in elements(root, "entry"):
            yield entry


def download_source(channel: str, target: date) -> list[tuple[bytes, str]]:
    month = f"{target.month:02d}"
    url = FEEDS[channel]["zip"].format(year=target.year, month=month)
    try:
        return [(request_bytes(url), url)]
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        # Archives are published monthly; if the ZIP is not available, use the
        # official live Atom feed as a fallback and follow its backward links.
        print(f"Aviso: no se pudo descargar {url}: {exc}", file=sys.stderr)
        current_url = FEEDS[channel]["atom"]
        pages: list[tuple[bytes, str]] = []
        seen_urls: set[str] = set()
        while current_url and current_url not in seen_urls and len(pages) < 1000:
            seen_urls.add(current_url)
            data = request_bytes(current_url)
            pages.append((data, current_url))
            root = ET.fromstring(data)
            entry_dates = [
                parse_iso_date(first_text(entry, "updated"))
                for entry in elements(root, "entry")
            ]
            # Atom pages are newest-first; once this page is entirely older than
            # the target by more than a day, older pages cannot contain its notice.
            known_dates = [d for d in entry_dates if d]
            if known_dates and max(known_dates) < target - timedelta(days=1):
                break
            next_url = ""
            for node in root.iter():
                if local_name(node.tag).casefold() == "link" and node.attrib.get("rel", "").casefold() == "next":
                    next_url = urllib.parse.urljoin(current_url, node.attrib.get("href", ""))
                    break
            current_url = next_url
        return pages


def download_document(url: str, destination: Path) -> bool:
    try:
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(request_bytes(url))
        return True
    except Exception as exc:  # noqa: BLE001 - individual unavailable docs must not stop run
        print(f"Aviso: no se pudo descargar documento {url}: {exc}", file=sys.stderr)
        return False


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", default="2026-11-24", help="Fecha de publicación YYYY-MM-DD (default: 2026-11-24)")
    parser.add_argument("--limit", type=float, default=70000, help="Límite exclusivo de PBL sin IVA")
    parser.add_argument("--output", type=Path, default=Path("salida"), help="Carpeta para JSON, CSV y documentos")
    parser.add_argument("--download-docs", action="store_true", help="Descargar PCAP/PPT enlazados en los registros")
    args = parser.parse_args()
    target = date.fromisoformat(args.date)
    args.output.mkdir(parents=True, exist_ok=True)

    records: list[dict] = []
    for channel in FEEDS:
        seen: set[tuple[str, str]] = set()
        entry_count = 0
        date_count = 0
        candidate_count = 0
        for data, source_url in download_source(channel, target):
            print(f"Leyendo {channel}: {source_url}", file=sys.stderr)
            for entry in xml_documents(data, source_url, target):
                entry_count += 1
                payload = atom_entry_payload(entry)
                if any(d == target for d, _, _ in notice_publications(payload)):
                    date_count += 1
                record = parse_entry(entry, channel, target, args.limit)
                if not record:
                    continue
                candidate_count += 1
                identity = (record["channel"], record["source_entry"] or record["expediente"])
                if identity in seen:
                    continue
                seen.add(identity)
                records.append(record)
        print(
            f"Diagnóstico {channel}: {entry_count} entradas leídas; "
            f"{date_count} con aviso fechado {target.isoformat()}; "
            f"{candidate_count} pasan tema e importe antes de deduplicar.",
            file=sys.stderr,
        )

    records.sort(key=lambda r: (r["organ"].casefold(), r["expediente"].casefold(), r["title"].casefold()))
    for index, record in enumerate(records, start=1):
        record["id"] = f"T{index:03d}"
        if args.download_docs:
            for doc_index, item in enumerate(record["documents"], start=1):
                suffix = Path(urllib.parse.urlparse(item["url"]).path).suffix or ".bin"
                path = args.output / "documentos" / record["id"] / f"{doc_index:02d}{suffix}"
                item["local_path"] = str(path)
                item["downloaded"] = download_document(item["url"], path)
                if item["downloaded"] and suffix.casefold() == ".pdf":
                    try:
                        from pypdf import PdfReader
                        reader = PdfReader(str(path))
                        text_path = path.with_suffix(".txt")
                        page_text = [
                            f"--- Página {page_number} ---\n{page.extract_text() or ''}"
                            for page_number, page in enumerate(reader.pages, start=1)
                        ]
                        text_path.write_text("\n\n".join(page_text), encoding="utf-8")
                        item["extracted_text_path"] = str(text_path)
                    except ImportError:
                        item["extraction_note"] = "Instala pypdf para extraer texto PDF: python -m pip install -r requirements.txt"
                    except Exception as exc:  # noqa: BLE001
                        item["extraction_note"] = f"Extracción de texto fallida: {exc}"

    (args.output / "candidatas.json").write_text(json.dumps(records, ensure_ascii=False, indent=2), encoding="utf-8")
    columns = ["id", "channel", "expediente", "organ", "title", "publication_date", "budget_without_vat", "budget_with_vat", "deadline", "official_url", "review_status"]
    import csv
    with (args.output / "candidatas.csv").open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=columns)
        writer.writeheader()
        writer.writerows({key: record.get(key, "") for key in columns} for record in records)
    review_lines = [
        f"# Fichas de revisión · {target.isoformat()}",
        "",
        "Candidatas detectadas por el feed oficial. Completa o corrige cada campo citando pliego y página. Elimina las que no superen la revisión del objeto o del anuncio.",
        "",
    ]
    for record in records:
        review_lines += [
            f"## {record['id']} — {record['title']}",
            "",
            f"- Expediente: {record['expediente'] or 'No indicado en el XML'}",
            f"- Órgano: {record['organ'] or 'No indicado en el XML'}",
            f"- PBL sin IVA: {record['budget_without_vat']:.2f} €",
            f"- PBL con IVA: {record['budget_with_vat'] if record['budget_with_vat'] is not None else 'No indicado en el XML'}",
            f"- Publicación / aviso: {', '.join(record['notice_codes']) or 'código no indicado'}; {record['publication_date']} {record['publication_time']}".rstrip(),
            f"- Cierre (dato preliminar XML): {record['deadline'] or 'No indicado en el XML'}",
            f"- URL de origen: {record['official_url']}",
            "- Documentos descargados/enlazados:",
        ]
        if record["documents"]:
            review_lines += [f"  - [{d['name']}]({d['url']})" for d in record["documents"]]
        else:
            review_lines += ["  - No se encontraron enlaces a documentos en esta entrada; abrir anuncio oficial."]
        review_lines += [
            "",
            "### Qué piden",
            "Pendiente: resumen fiel de objeto y trabajos en 3–4 líneas. Referencia PCAP/PPT y página: ",
            "",
            "### Cuánto pagan",
            "Pendiente: importe sin/con IVA, duración, prórrogas y forma de pago. Referencia y página: ",
            "",
            "### Baremo",
            "| Criterio | Puntos | Cómo se calcula |",
            "|---|---:|---|",
            "| Pendiente de extraer literalmente del PCAP | | |",
            "",
            "Fórmula de precio: pendiente. Criterio de oferta anormal: pendiente. Referencia y página: ",
            "",
            "### Cierre",
            "Pendiente de confirmar fecha, hora y canal de presentación en anuncio/PCAP: ",
            "",
            f"Atom id: `{record['source_entry']}` · actualización del registro: `{record['atom_updated']}`",
            "",
        ]
    (args.output / "fichas_revisar.md").write_text("\n".join(review_lines), encoding="utf-8")
    print(f"Candidatas: {len(records)}. Archivos: {args.output / 'candidatas.csv'} y candidatas.json", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
