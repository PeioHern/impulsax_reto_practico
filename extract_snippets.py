from pathlib import Path
import re
import unicodedata

from pypdf import PdfReader

IDS = ["T001", "T002", "T005", "T006", "T008", "T009", "T010", "T011", "T012", "T013", "T014", "T015", "T016", "T017", "T019", "T021", "T022"]
PATTERN = re.compile(
    r"presupuesto base de licitacion|duracion del contrato|prorrogas?|"
    r"abono de los trabajos|forma de pago|facturacion|criterios de adjudicacion|"
    r"oferta.*anormal|anormalmente baja|temeridad|plazo de presentacion de proposiciones|"
    r"finalizara a las|fecha limite",
    re.I,
)

out = []
for tender_id in IDS:
    folder = Path("salida/documentos") / tender_id
    if not folder.exists():
        continue
    out.append(f"\n### {tender_id}")
    for path in sorted(folder.glob("*.bin")):
        if not path.read_bytes().startswith(b"%PDF"):
            continue
        try:
            pages = [page.extract_text() or "" for page in PdfReader(str(path)).pages]
        except Exception:
            continue
        out.append(f"FILE {path.name} {len(pages)} pages")
        for page_num, page in enumerate(pages, 1):
            ascii_page = unicodedata.normalize("NFKD", page).encode("ascii", "ignore").decode()
            lines = [re.sub(r"\s+", " ", line).strip() for line in ascii_page.splitlines() if line.strip()]
            hits = []
            for i, line in enumerate(lines):
                if PATTERN.search(line):
                    snippet = " ".join(lines[max(0, i - 1):min(len(lines), i + 2)])
                    if snippet not in hits:
                        hits.append(snippet)
            if hits and page_num <= 25:
                for snippet in hits[:4]:
                    out.append(f"p{page_num}: {snippet[:260]}")

Path("salida/extracto_claves.txt").write_text("\n".join(out), encoding="utf-8")
