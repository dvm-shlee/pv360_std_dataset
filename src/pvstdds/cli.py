from __future__ import annotations

import argparse
import platform
import subprocess
import sys
import tempfile
import urllib.request
import zipfile
from urllib.parse import urlsplit
from pathlib import Path
from typing import Optional, Any

import yaml
from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright


DEFAULT_URL = (
    "https://www.bruker.com/protected/en/services/communities/"
    "pci-community/paravision-versions/paravision-standard-datasets.html"
)

APP_DIR = Path.home() / ".pvstdds"
DEFAULT_STATE = APP_DIR / "storage_state.json"
DEFAULT_OUT = Path.cwd() / "dataset_links.yaml"

YamlDatasetMap = dict[str, dict[str, dict[str, Optional[str]]]]


def _print_install_hint() -> None:
    print("")
    print("Playwright browser binaries are missing.")
    print("Install with:")
    print(f"  {sys.executable} -m playwright install chromium")
    if platform.system().lower() == "linux":
        print("On Linux CI, you may need:")
        print(f"  {sys.executable} -m playwright install --with-deps chromium")
    print("")


def ensure_playwright_browsers(auto_install: bool, with_deps: bool) -> None:
    try:
        with sync_playwright() as p:
            b = p.chromium.launch(headless=True)
            b.close()
            return
    except Exception:
        if not auto_install:
            _print_install_hint()
            raise

    cmd = [sys.executable, "-m", "playwright", "install"]
    if with_deps:
        cmd.append("--with-deps")
    cmd.append("chromium")

    print("Playwright browsers not found. Installing chromium...")
    try:
        subprocess.check_call(cmd)
    except subprocess.CalledProcessError:
        _print_install_hint()
        raise


def fetch_html(url: str, storage_state_path: Path, headless: bool = True) -> str:
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=headless)
        context = browser.new_context(storage_state=str(storage_state_path))
        page = context.new_page()
        page.goto(url, wait_until="networkidle")

        # Most datasets fit on one page if we set the table length to ~100 or 500.
        _set_table_length_custom(page, 100) 
        
        html = page.content()
        browser.close()
        return html
    

def login_and_save_state(url: str, storage_state_path: Path) -> None:
    storage_state_path.parent.mkdir(parents=True, exist_ok=True)

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=False)
        context = browser.new_context()
        page = context.new_page()
        page.goto(url, wait_until="domcontentloaded", timeout=120_000)

        print("")
        print("1) Finish logging in through the browser")
        print("2) Return to this terminal and press Enter")
        input()

        context.storage_state(path=str(storage_state_path))
        browser.close()

    print(f"Saved session state: {storage_state_path}")


def _set_table_length_custom(page, length: int = 30) -> None:
    try:
        # Locate the table length selector.
        selector = "select.dataTable-selector"
        page.wait_for_selector(selector, timeout=10000)
        
        # Pass all arguments as a single object.
        arg_obj = {
            "selector": selector,
            "value": str(length)
        }

        page.evaluate("""
            (args) => {
                const sel = document.querySelector(args.selector);
                if (sel) {
                    // Check if the option already exists
                    let option = Array.from(sel.options).find(o => o.value == args.value);
                    
                    // If not, create and inject a new option
                    if (!option) {
                        option = document.createElement('option');
                        option.value = args.value;
                        option.textContent = args.value;
                        sel.appendChild(option);
                    }
                    
                    // Update value
                    sel.value = args.value;
                    
                    // Trigger change so the table library reloads
                    sel.dispatchEvent(new Event('change'));
                }
            }
        """, arg_obj) # Pass only arg_obj here.
        
        # Wait long enough for the table to re-render.
        page.wait_for_timeout(3000)
        print(f"Changed table length to {length} and reloaded data.")
    except Exception as e:
        print(f"Warning: failed to change table length: {e}")


def _link_or_none(td) -> Optional[str]:
    if td is None:
        return None
    a = td.find("a")
    if not a:
        return None
    href = a.get("href")
    return href or None


def _normalize_header(s: str) -> str:
    return " ".join(s.strip().lower().split())


def parse_dataset_table_to_yaml_dict(html_list: str) -> YamlDatasetMap:
    # Parse concatenated HTML from one or more pages.
    soup = BeautifulSoup(html_list, "lxml")
    
    # Scan all tables and rows to collect dataset links.
    tables = soup.find_all("table", class_="dataTable-table")
    if not tables:
        raise RuntimeError("No tables found. Check login state.")

    out: YamlDatasetMap = {}

    for table in tables:
        ths = table.find_all("th")
        if not ths: continue

        header = [_normalize_header(th.get_text(strip=True)) for th in ths]
        
        # Resolve required column indices.
        try:
            i_method = header.index("method")
            i_protocol = header.index("protocol")
            i_35 = next(i for i, h in enumerate(header) if "pv360-3-5" in h)
            i_36 = next(i for i, h in enumerate(header) if "pv360-3-6" in h)
            i_37 = next(i for i, h in enumerate(header) if "pv360-3-7" in h)
        except (ValueError, StopIteration):
            continue

        for tr in table.find_all("tr"):
            tds = tr.find_all("td")
            if not tds or len(tds) < 5: continue

            method = tds[i_method].get_text(strip=True)
            protocol = tds[i_protocol].get_text(strip=True)
            
            if not method or not protocol: continue

            links = {
                "v360_3_5": _link_or_none(tds[i_35]),
                "v360_3_6": _link_or_none(tds[i_36]),
                "v360_3_7": _link_or_none(tds[i_37]),
            }
            
            # Merge duplicates by filling only missing links.
            m_dict = out.setdefault(method, {})
            if protocol not in m_dict:
                m_dict[protocol] = links
            else:
                # Update only if the incoming link is not None.
                for k, v in links.items():
                    if m_dict[protocol].get(k) is None and v is not None:
                        m_dict[protocol][k] = v

    return out


def dump_yaml(data: YamlDatasetMap, path: Path, sort_keys: bool = True) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as f:
        yaml.safe_dump(
            data,
            f,
            sort_keys=sort_keys,
            allow_unicode=True,
            default_flow_style=False,
        )


def load_yaml(path: Path) -> Optional[YamlDatasetMap]:
    if not path.exists():
        return None
    with path.open("r", encoding="utf-8") as f:
        return yaml.safe_load(f)


def summarize_diff(old: Optional[YamlDatasetMap], new: YamlDatasetMap) -> str:
    if old is None:
        return "No previous YAML found. Wrote fresh output."

    def flatten(x: YamlDatasetMap) -> dict[tuple[str, str], dict[str, Optional[str]]]:
        flat: dict[tuple[str, str], dict[str, Optional[str]]] = {}
        for method, protocols in x.items():
            for protocol, links in protocols.items():
                flat[(method, protocol)] = links
        return flat

    old_f = flatten(old)
    new_f = flatten(new)

    added = sorted(set(new_f) - set(old_f))
    removed = sorted(set(old_f) - set(new_f))
    changed: list[tuple[tuple[str, str], Any, Any]] = []
    for k in sorted(set(new_f) & set(old_f)):
        if old_f[k] != new_f[k]:
            changed.append((k, old_f[k], new_f[k]))

    lines: list[str] = []
    lines.append(f"Added: {len(added)}")
    for (m, p) in added[:20]:
        lines.append(f"  + {m} / {p}")
    if len(added) > 20:
        lines.append(f"  ... ({len(added) - 20} more)")

    lines.append(f"Removed: {len(removed)}")
    for (m, p) in removed[:20]:
        lines.append(f"  - {m} / {p}")
    if len(removed) > 20:
        lines.append(f"  ... ({len(removed) - 20} more)")

    lines.append(f"Changed: {len(changed)}")
    for (m, p), o, n in changed[:20]:
        lines.append(f"  * {m} / {p}")
        lines.append(f"    old: {o}")
        lines.append(f"    new: {n}")
    if len(changed) > 20:
        lines.append(f"  ... ({len(changed) - 20} more)")

    return "\n".join(lines)


def build_argparser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="pvstdds")
    ap.add_argument("--url", default=DEFAULT_URL, help="Target Bruker page URL")

    ap.add_argument(
        "--state",
        default=str(DEFAULT_STATE),
        help="Path to Playwright storage_state.json (default: ~/.pvstdds/storage_state.json)",
    )
    ap.add_argument(
        "--out",
        default=str(DEFAULT_OUT),
        help="Output YAML path (default: ./dataset_links.yaml)",
    )

    ap.add_argument("--login", action="store_true", help="Interactive login and save state")
    ap.add_argument("--diff", action="store_true", help="Print diff summary vs existing YAML")

    ap.add_argument("--no-sort", action="store_true", help="Do not sort keys in YAML")

    ap.add_argument(
        "--install-browsers",
        action="store_true",
        help="Auto install Playwright chromium if missing",
    )
    ap.add_argument(
        "--with-deps",
        action="store_true",
        help="Use 'playwright install --with-deps chromium' (useful for Linux CI)",
    )
    return ap


def build_download_argparser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="pvstdds download")
    ap.add_argument(
        "--yaml",
        required=True,
        help="Input YAML path created by pvstdds",
    )
    ap.add_argument(
        "--out-dir",
        default=str(Path.cwd()),
        help="Output directory (default: current working directory)",
    )
    ap.add_argument(
        "--overwrite",
        action="store_true",
        help="Overwrite existing files",
    )
    return ap


def _common_root_dir(paths: list[str]) -> Optional[str]:
    parts_list = [Path(p).parts for p in paths if p]
    if not parts_list:
        return None
    first = parts_list[0][0] if parts_list[0] else None
    if not first:
        return None
    if all(parts and parts[0] == first for parts in parts_list):
        return first
    return None


def _download_file(url: str, dest_path: Path) -> None:
    with urllib.request.urlopen(url) as resp, dest_path.open("wb") as f:
        while True:
            chunk = resp.read(1024 * 1024)
            if not chunk:
                break
            f.write(chunk)


def _extract_zip_strip_root(zip_path: Path, dest_dir: Path, overwrite: bool) -> int:
    with zipfile.ZipFile(zip_path) as zf:
        file_infos = [info for info in zf.infolist() if not info.is_dir()]
        if not file_infos:
            return 0
        root = _common_root_dir([info.filename for info in file_infos])
        written = 0
        for info in file_infos:
            rel_parts = Path(info.filename).parts
            if root and rel_parts and rel_parts[0] == root:
                rel = Path(*rel_parts[1:])
            else:
                rel = Path(*rel_parts)
            if not rel.parts:
                continue
            target = dest_dir / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists() and not overwrite:
                continue
            with zf.open(info) as src, target.open("wb") as dst:
                while True:
                    chunk = src.read(1024 * 1024)
                    if not chunk:
                        break
                    dst.write(chunk)
            written += 1
        return written


def download_from_yaml(yaml_path: Path, out_dir: Path, overwrite: bool) -> None:
    data = load_yaml(yaml_path)
    if not data:
        raise RuntimeError(f"No data found in YAML: {yaml_path}")

    version_dirs = {
        "v360_3_5": out_dir / "v360_3_5",
        "v360_3_6": out_dir / "v360_3_6",
        "v360_3_7": out_dir / "v360_3_7",
    }
    for d in version_dirs.values():
        d.mkdir(parents=True, exist_ok=True)

    for _, protocols in data.items():
        for _, links in protocols.items():
            for version_key, url in links.items():
                if not url:
                    continue
                dest_dir = version_dirs.get(version_key)
                if dest_dir is None:
                    continue
                filename = Path(urlsplit(url).path).name or "download.zip"
                with tempfile.TemporaryDirectory() as tmpdir:
                    tmp_path = Path(tmpdir) / filename
                    print(f"Downloading: {url}")
                    _download_file(url, tmp_path)
                    if zipfile.is_zipfile(tmp_path):
                        extracted = _extract_zip_strip_root(tmp_path, dest_dir, overwrite)
                        print(f"Extracted {extracted} files into {dest_dir}")
                    else:
                        target = dest_dir / filename
                        if target.exists() and not overwrite:
                            print(f"Skipped existing file: {target}")
                        else:
                            tmp_path.replace(target)
                            print(f"Saved: {target}")


def main() -> None:
    if len(sys.argv) > 1 and sys.argv[1] == "download":
        ap = build_download_argparser()
        args = ap.parse_args(sys.argv[2:])
        yaml_path = Path(args.yaml).expanduser()
        out_dir = Path(args.out_dir).expanduser()
        download_from_yaml(yaml_path=yaml_path, out_dir=out_dir, overwrite=args.overwrite)
        return

    ap = build_argparser()
    args = ap.parse_args()

    url: str = args.url
    state_path = Path(args.state).expanduser()
    out_path = Path(args.out).expanduser()

    ensure_playwright_browsers(auto_install=args.install_browsers, with_deps=args.with_deps)

    if args.login:
        login_and_save_state(url=url, storage_state_path=state_path)
        return

    if not state_path.exists():
        print(f"Missing state file: {state_path}")
        print("Create it locally with:")
        print("  pvstdds --login")
        print("Then copy it into CI and pass --state <path>.")
        sys.exit(2)

    old = load_yaml(out_path) if args.diff else None

    html = fetch_html(url=url, storage_state_path=state_path, headless=True)
    data = parse_dataset_table_to_yaml_dict(html)

    dump_yaml(data, out_path, sort_keys=(not args.no_sort))

    if args.diff:
        print(summarize_diff(old, data))

    print(f"Wrote: {out_path}")


if __name__ == "__main__":
    main()
