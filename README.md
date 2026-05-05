# Website Migration Tester

Automated testing tool to verify website migrations. Compares source vs destination:
- ✅ Page titles & H1 headings
- ✅ Meta descriptions
- ✅ Content word count (flags big differences)
- ✅ Broken links (internal, optionally external)
- ✅ Broken images
- ✅ Beautiful HTML report + CSV export

---

## Setup (one time)

```bash
pip install playwright
playwright install chromium
```

---

## Usage

### 1. Auto-crawl & test (recommended for small-medium sites)
```bash
python migration_tester.py \
  --source https://old-site.com \
  --dest   https://new-site.com
```

### 2. Limit pages (for large sites, start small)
```bash
python migration_tester.py \
  --source https://old-site.com \
  --dest   https://new-site.com \
  --max-pages 500
```

### 3. Provide a URL list (best for thousands of pages)
Create a file `urls.txt` with one source URL per line:
```
https://old-site.com/page-1
https://old-site.com/about
https://old-site.com/products/item-1
```
Then run:
```bash
python migration_tester.py \
  --source https://old-site.com \
  --dest   https://new-site.com \
  --urls   urls.txt
```

### 4. Also check external links
```bash
python migration_tester.py \
  --source https://old-site.com \
  --dest   https://new-site.com \
  --check-external
```

### 5. Adjust concurrency (faster = more CPU/memory)
```bash
python migration_tester.py \
  --source https://old-site.com \
  --dest   https://new-site.com \
  --concurrency 6 \
  --max-pages 1000
```

---

## All Options

| Flag | Default | Description |
|------|---------|-------------|
| `--source` | required | Source site base URL |
| `--dest` | required | Destination site base URL |
| `--max-pages` | 200 | Max pages to crawl/test |
| `--concurrency` | 3 | Parallel browser tabs |
| `--diff-threshold` | 20 | % word count diff to trigger warning |
| `--check-external` | off | Also validate external links |
| `--urls` | — | Path to URL list file (skips crawl) |
| `--output-dir` | reports | Where to save reports |

---

## Output

Reports are saved in the `reports/` folder:
- `report_YYYYMMDD_HHMMSS.html` — Interactive visual report
- `report_YYYYMMDD_HHMMSS.csv` — Spreadsheet-friendly data

### Status meanings
| Status | Meaning |
|--------|---------|
| ✅ PASS | All checks passed |
| ⚠️ WARN | Minor issues (content diff, meta mismatch) |
| ❌ FAIL | Broken links/images, or title mismatch |
| 💥 ERROR | Page failed to load on source or dest |

---

## Tips for Large Migrations (1000s of pages)

1. **Export URLs from your CMS/sitemap** instead of crawling:
   ```bash
   # From sitemap:
   curl https://old-site.com/sitemap.xml | grep -oP '(?<=<loc>)[^<]+' > urls.txt
   ```

2. **Run in batches** to avoid memory buildup:
   ```bash
   split -l 200 urls.txt batch_
   for f in batch_*; do
     python migration_tester.py --source https://old.com --dest https://new.com --urls $f
   done
   ```

3. **Increase concurrency** on a powerful machine:
   `--concurrency 8` works well on 8+ core machines

4. **Run headless on a server** — already headless by default!
