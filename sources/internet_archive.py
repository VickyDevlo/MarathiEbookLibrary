import csv
import re
import time
import threading
import requests

from collections import Counter

from pathlib import Path
from urllib.parse import quote
from concurrent.futures import ThreadPoolExecutor, as_completed

from database.db import is_downloaded, mark_downloaded, count_downloaded
from config import (
    BOOKS_DIR,
    TARGET_DOWNLOADS,
    MAX_WORKERS,
    MAX_FILE_SIZE,
    REQUEST_TIMEOUT,
)

SEARCH_URL = "https://archive.org/advancedsearch.php"
METADATA_URL = "https://archive.org/metadata/"

PDF_DIR = BOOKS_DIR / "Marathi_PDF"
PDF_DIR.mkdir(parents=True, exist_ok=True)

REPORT_FILE = BOOKS_DIR / "download_report.csv"

HEADERS = {"User-Agent": "MarathiEbookLibrary/1.0"}

# Internal API pagination; no PAGE_SIZE setting is needed in config.py.
API_ROWS = 200
MAX_SEARCH_PAGES = 50

ALLOWED_LICENSES = (
    "creativecommons.org/licenses/by/",
    "creativecommons.org/licenses/by-sa/",
    "creativecommons.org/licenses/by-nd/",
    "creativecommons.org/publicdomain/zero/",
    "creativecommons.org/publicdomain/mark/",
)

GENRES = {
    "कादंबऱ्या": ["कादंबरी", "novel", "कादंबऱ्या"],
    "कथा": ["कथा", "गोष्टी", "story", "stories"],
    "कविता": ["कविता", "काव्य", "poem", "poetry"],
    "चरित्रे": ["चरित्र", "आत्मचरित्र", "जीवनचरित्र", "biography"],
    "संत साहित्य": ["संत", "अभंग", "गाथा", "भक्ती", "वारकरी"],
    "ऐतिहासिक": ["इतिहास", "ऐतिहासिक", "history"],
    "शैक्षणिक": ["शिक्षण", "शैक्षणिक", "education", "textbook"],
    "स्पर्धा परीक्षा": ["स्पर्धा परीक्षा", "competitive exam", "MPSC", "UPSC"],
}

counter_lock = threading.Lock()
report_lock = threading.Lock()

downloaded_count = 0  # cumulative completed count, including previous runs
run_downloaded_count = 0
active_downloads = 0
report_rows = []
used_names = set()
skip_reasons = Counter()


def _skip(reason):
    with counter_lock:
        skip_reasons[reason] += 1


def _as_list(value):
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return [value]


def is_marathi(values):
    """Accept only explicit Marathi language labels/codes."""
    accepted = {"mar", "marathi", "mr"}
    for value in _as_list(values):
        normalized = str(value).strip().lower()
        if normalized in accepted:
            return True
    return False


def has_allowed_rights(metadata, search_license=""):
    metadata_license = metadata.get("licenseurl", "")
    values = _as_list(metadata_license) + _as_list(search_license)
    combined = " ".join(str(value).strip().lower() for value in values)
    return any(license_url in combined for license_url in ALLOWED_LICENSES)


def detect_genre(metadata):
    text = " ".join(
        str(value)
        for value in (
            _as_list(metadata.get("title"))
            + _as_list(metadata.get("subject"))
            + _as_list(metadata.get("description"))
        )
    ).lower()

    for genre, keywords in GENRES.items():
        if any(keyword.lower() in text for keyword in keywords):
            return genre

    return "इतर साहित्य"


def search_books():
    queries = [
        "mediatype:texts AND language:mar AND licenseurl:http*by*",
        "mediatype:texts AND language:mar AND licenseurl:http*zero*",
        "mediatype:texts AND language:mar AND licenseurl:http*mark*",
        "mediatype:texts AND language:marathi AND licenseurl:http*by*",
        "mediatype:texts AND language:marathi AND licenseurl:http*zero*",
        "mediatype:texts AND language:marathi AND licenseurl:http*mark*",
    ]

    found = {}
    session = requests.Session()
    session.headers.update(HEADERS)

    for query in queries:
        print(f"\nSearching: {query}")

        for page in range(1, MAX_SEARCH_PAGES + 1):
            params = [
                ("q", query),
                ("fl[]", "identifier"),
                ("fl[]", "title"),
                ("fl[]", "creator"),
                ("fl[]", "language"),
                ("fl[]", "licenseurl"),
                ("fl[]", "subject"),
                ("fl[]", "year"),
                ("rows", API_ROWS),
                ("page", page),
                ("output", "json"),
                ("sort[]", "downloads desc"),
            ]

            try:
                response = session.get(
                    SEARCH_URL,
                    params=params,
                    timeout=REQUEST_TIMEOUT,
                )
                response.raise_for_status()
                docs = response.json().get("response", {}).get("docs", [])

                if not docs:
                    break

                for doc in docs:
                    identifier = doc.get("identifier")
                    if identifier:
                        # Keep the richest candidate if an identifier appears
                        # in more than one search query.
                        previous = found.get(identifier, {})
                        merged = {**previous, **doc}
                        found[identifier] = merged

                print(f"Page {page} | Unique candidates: {len(found)}")
                time.sleep(0.3)

            except (requests.RequestException, ValueError) as error:
                print(f"Search request failed: {error}")
                break

    # The API search is a candidate list; metadata is checked again per item.
    candidates = [
        doc for doc in found.values()
        if is_marathi(doc.get("language"))
    ]

    print(f"\nTotal Marathi candidates: {len(candidates)}")
    return candidates


def get_metadata(identifier, search_license="", search_language=None):
    try:
        response = requests.get(
            METADATA_URL + quote(identifier, safe=""),
            headers=HEADERS,
            timeout=REQUEST_TIMEOUT,
        )
        response.raise_for_status()

        data = response.json()
        metadata = data.get("metadata", {})
        files = data.get("files", [])

        if str(metadata.get("is_dark", "")).lower() == "true":
            return None, "Restricted item"

        if str(metadata.get("access-restricted-item", "")).lower() == "true":
            return None, "Access restricted"

        metadata_language = metadata.get("language")
        if not (is_marathi(metadata_language) or is_marathi(search_language)):
            return None, "Marathi language not confirmed"

        if not has_allowed_rights(metadata, search_license):
            return None, "No approved license"

        return (metadata, files), None

    except (requests.RequestException, ValueError) as error:
        return None, str(error)



def find_pdf(files):
    """Return the best public PDF: original first, else Archive's derived PDF."""
    originals, derived = [], []

    for item in files:
        name = str(item.get("name", ""))

        if not name.lower().endswith(".pdf"):
            continue

        if name.lower().endswith("_encrypted.pdf"):
            continue

        if str(item.get("private", "")).lower() == "true":
            continue

        try:
            size = int(item.get("size", 0))
        except (TypeError, ValueError):
            continue

        if size <= 0 or (MAX_FILE_SIZE is not None and size > MAX_FILE_SIZE):
            continue

        if str(item.get("source", "")).strip().lower() == "original":
            originals.append(item)
        else:
            derived.append(item)

    candidates = originals or derived
    if not candidates:
        return None

    return max(candidates, key=lambda item: int(item.get("size", 0)))


def safe_filename(value):
    value = re.sub(r'[<>:"/\\|?*]', "_", str(value))
    value = re.sub(r"\s+", " ", value).strip().strip(".")
    return (value or "Marathi_Book")[:110]


def choose_marathi_title(doc, metadata, identifier):
    """
    Prefer a title containing Devanagari characters.
    Never translate or invent a Marathi title.
    """

    title_fields = [
        "title",
        "title_alt",
        "alternative_title",
        "original_title",
        "title_original",
    ]

    # Check fetched metadata first.
    for field in title_fields:
        for value in _as_list(metadata.get(field)):
            value = str(value).strip()

            if re.search(r"[\u0900-\u097F]", value):
                return value

    # Then check the search result.
    for value in _as_list(doc.get("title")):
        value = str(value).strip()

        if re.search(r"[\u0900-\u097F]", value):
            return value

    # No Marathi title found: preserve the original title.
    original = metadata.get("title") or doc.get("title") or identifier

    if isinstance(original, list):
        original = original[0] if original else identifier

    return str(original).strip()

def _valid_pdf(path):
    path = Path(path)
    if not path.is_file() or path.stat().st_size < 10:
        return False

    try:
        with path.open("rb") as file:
            if file.read(5) != b"%PDF-":
                return False
            file.seek(max(0, path.stat().st_size - 4096))
            return b"%%EOF" in file.read()
    except OSError:
        return False


def download_pdf(identifier, title, file_info):
    original_name = file_info["name"]
    # Title only; add the identifier just when another book has the same name.
    base = safe_filename(title)[:90]
    # If name and ID differ only in punctuation/case, show the ID.
    if re.sub(r"[\W_]+", "", title).lower() == re.sub(r"[\W_]+", "", identifier).lower():
        base = safe_filename(identifier)[:90]
    with counter_lock:
        filename = base + ".pdf"
        if (PDF_DIR / filename).exists() or filename.lower() in used_names:
            filename = f"{base} ({identifier[:80]}).pdf"
        used_names.add(filename.lower())
    destination = PDF_DIR / filename
    temporary = PDF_DIR / f"{filename}.part"

    if _valid_pdf(destination):
        return True, filename

    # A stale partial file is never treated as a completed download.
    if temporary.exists():
        try:
            temporary.unlink()
        except OSError:
            return False, filename

    url = (
        "https://archive.org/download/"
        + quote(identifier, safe="")
        + "/"
        + quote(original_name, safe="/")
    )

    for attempt in range(1, 4):
        try:
            total = 0
            header_checked = False

            with requests.get(
                url,
                headers=HEADERS,
                stream=True,
                timeout=REQUEST_TIMEOUT,
            ) as response:
                response.raise_for_status()

                content_type = response.headers.get("Content-Type", "").lower()
                if "text/html" in content_type:
                    raise ValueError("Server returned HTML, not a PDF")

                with temporary.open("wb") as output:
                    for chunk in response.iter_content(chunk_size=128 * 1024):
                        if not chunk:
                            continue

                        if not header_checked:
                            if not chunk.startswith(b"%PDF-"):
                                raise ValueError("Invalid PDF header")
                            header_checked = True

                        total += len(chunk)
                        if MAX_FILE_SIZE is not None and total > MAX_FILE_SIZE:
                            raise ValueError("File exceeds configured size limit")

                        output.write(chunk)

            if total == 0 or not header_checked:
                raise ValueError("Empty or invalid PDF")

            if not _valid_pdf(temporary):
                raise ValueError("PDF appears incomplete (missing %%EOF)")

            temporary.replace(destination)
            return True, filename

        except (requests.RequestException, OSError, ValueError):
            try:
                if temporary.exists():
                    temporary.unlink()
            except OSError:
                pass

            if attempt < 3:
                time.sleep(attempt * 2)

    return False, filename


def _record_report(row):
    with report_lock:
        report_rows.append(row)



def process_book(doc):
    global downloaded_count, run_downloaded_count, active_downloads

    identifier = doc.get("identifier")
    if not identifier:
        return

    title = doc.get("title", identifier)
    if isinstance(title, list):
        title = title[0] if title else identifier
    title = str(title)

    if is_downloaded(identifier):
        _skip("Already downloaded")
        return

    search_license = doc.get("licenseurl", "")
    search_language = doc.get("language", [])

    result, error = get_metadata(
        identifier,
        search_license=search_license,
        search_language=search_language,
    )

    if not result:
        _skip(error)
        return

    metadata, files = result

    # Prefer Marathi title for filename.
    title = choose_marathi_title(doc, metadata, identifier)

    if not (
        is_marathi(metadata.get("language"))
        or is_marathi(search_language)
    ):
        return

    if not has_allowed_rights(metadata, search_license):
        return

    pdf = find_pdf(files)
    if not pdf:
        _skip("No public PDF within size limit")
        return

    with counter_lock:
        if downloaded_count + active_downloads >= TARGET_DOWNLOADS:
            return
        active_downloads += 1

    try:
        success, filename = download_pdf(identifier, title, pdf)

        if success:
            output_path = PDF_DIR / filename

            if not mark_downloaded(identifier, title, output_path):
                return

            genre = detect_genre(metadata)

            with counter_lock:
                downloaded_count += 1
                run_downloaded_count += 1
                current = downloaded_count

            _record_report({
                "title": title,
                "author": metadata.get("creator", ""),
                "genre": genre,
                "license": metadata.get("licenseurl", ""),
                "identifier": identifier,
                "filename": filename,
                "status": "Downloaded",
            })

            print(
                f"\n[{current}/{TARGET_DOWNLOADS}] DOWNLOADED: {filename}",
                flush=True,
            )

        else:
            _skip("Download failed")
            _record_report({
                "title": title,
                "author": metadata.get("creator", ""),
                "genre": detect_genre(metadata),
                "license": metadata.get("licenseurl", ""),
                "identifier": identifier,
                "filename": filename,
                "status": "Failed",
            })

    finally:
        with counter_lock:
            active_downloads -= 1

def save_report():
    fields = [
        "title", "author", "genre", "license",
        "identifier", "filename", "status",
    ]

    with REPORT_FILE.open("w", newline="", encoding="utf-8-sig") as file:
        writer = csv.DictWriter(file, fieldnames=fields)
        writer.writeheader()
        writer.writerows(report_rows)


def download_books():
    global downloaded_count, run_downloaded_count, active_downloads

    # Resume from the number of valid PDFs already recorded in SQLite.
    with counter_lock:
        downloaded_count = count_downloaded()
        run_downloaded_count = 0
        active_downloads = 0

    with report_lock:
        report_rows.clear()

    skip_reasons.clear()

    print("=" * 60)
    print("MARATHI EBOOK LIBRARY - BULK DOWNLOADER")
    print("=" * 60)
    print(f"Total target: {TARGET_DOWNLOADS}")
    print(f"Already downloaded: {downloaded_count}")
    print(f"Remaining to target: {max(0, TARGET_DOWNLOADS - downloaded_count)}")
    print(f"Parallel downloads: {MAX_WORKERS}")
    print("Duplicate protection: SQLite identifier + PDF validation")
    print("PDF selection: Original PDF, else derived PDF")

    if downloaded_count >= TARGET_DOWNLOADS:
        print("\nTarget already reached. No new downloads needed.")
        save_report()
        return

    documents = search_books()
    print("\nStarting bulk downloads...")

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
        futures = [executor.submit(process_book, doc) for doc in documents]

        for future in as_completed(futures):
            try:
                future.result()
            except Exception as error:
                print(f"Worker error: {error}")

    save_report()

    print("\n" + "=" * 60)
    print("BULK DOWNLOAD FINISHED")
    print("=" * 60)
    print(f"Newly downloaded this run: {run_downloaded_count}")
    print(f"Total completed books: {downloaded_count}/{TARGET_DOWNLOADS}")
    print(f"PDF folder: {PDF_DIR}")
    print(f"Report: {REPORT_FILE}")

    print("\nSkipped items:")
    for reason, count in skip_reasons.most_common():
        print(f"  {count:>5}  {reason}")