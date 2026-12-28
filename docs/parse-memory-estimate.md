# Parse memory estimate: what a spooled record's parse holds, and what it reserves

A record whose body is a spool file (a download at or above `INDEXING_SPOOL_THRESHOLD_BYTES`, [indexing-service.md, 4.4a](./indexing-service.md#44a-the-record-spool-large-downloads-go-to-disk)) reserves memory from the governor's `MemoryBudget` before its parse. The figure used to be `size x 4` for every type. It is now read from a table of measurements, by reader, size and the *shape* of the file. This page is that table, how it was measured, how it is used, and how to measure it again. The code is `app/services/resource_governor/shape_estimate.py` (the table and the estimate), `shape_scan.py` (the density scan) and `memory_budget.shaped_cost` (the reservation).

## Method
- **One cell, one process, one cgroup scope.** Each file ran through the in-process parse path of the indexing consumer (the registry's parser for the type, blocks built, no LLM) in its own `systemd-run --user --scope` with `CPUQuota=400%`, `MemoryMax=8G` and `MemorySwapMax=0`, so an out-of-memory kill is visible. No other work shared the scope.
- **What is measured.** A sampler outside the process reads, every 50 ms, `RssAnon` and `VmHWM` of every pid in the scope and the scope's `memory.stat` anon, `memory.current` and `memory.peak`. *Tree* cost is the larger of the sampled scope anon and the kernel's `memory.peak` bound, over the settled baseline just before the record: the parent and every worker it started. *Parent* cost is the parent process alone (plus the sampling gap, capped at the tree). Both are in MiB.
- **First record, cold.** Each cell ran two records of the same file one after the other. The table uses the larger of the two (the first, which also pays for imports, models and worker start; up to 1.6 times the second). A process's first record is therefore covered.
- **Sizes.** 1, 30 and 190 MiB for the text readers; the table is fitted on 1 and 30 MiB only, so 190 MiB is out of sample for every shape. Binary readers: 1, 30 and about 185 MiB. List shapes of JSON: 1, 16 and 30 MiB, first record only.
- **Host.** 8 vCPU (Xeon Platinum 8171M), 31 GB, Python 3.12.3, Linux cgroup v2, the work pinned to 4 CPUs, started only while host CPU and memory were below 70 %. The idle baseline of the measurement process was 248 MiB. All corpora are generated, with a fixed seed.
- **Killed cells** (OOM at the 8 GiB scope, about 8.1 GiB sampled) give a floor, not a value, and are not used in a least-squares fit.

## Text readers
Parse cost of a text file follows the number of *parse units* per byte, which the scan counts over the whole spool file before the parse reads it. The right unit differs by reader, and two obvious candidates were measured and do not predict:

| Reader | Density (per byte) | r2 of cost slope against density | A candidate that failed |
|---|---|---|---|
| csv | newlines (rows) | 0.984 | commas plus newlines (cells): 0.76, because `CSVParser` builds blocks per row |
| html | `<` | 0.992 | |
| md and txt | newlines plus 2 x list starts | 0.967 | markers `#`, `\|`, list: 0.874; newlines alone: 0.839 |
| json | colons plus 0.25 x `[` | 0.960 over nine shapes | `{ [ , :` tokens: 0.32; colons alone cannot see arrays (see "JSON lists") |

A *list start* is a `-`, `*` or `+`, or one to nine digits and `.` or `)`, then a space, at the start of a line after at most 32 spaces or tabs, and at the start of the file. The measured Markdown corpora used `- ` lists only; the other markers were checked later on a 6 MiB file of each (below) and cost the same per block.
`.txt` is read by the same parser as `.md` and takes the Markdown scan and rows.

**Cost model.** Per reader, `cost = intercept + slope(density) x size`, in MiB, where the slope is a piecewise-linear function of density through the measured shapes (the running maximum of their slopes, so it never falls as density rises). Below the first breakpoint the slope is the first one; beyond the last it is the larger of the last breakpoint and the fitted line `a + b x density` (otherwise a denser file than any measured would be estimated at the last row while the line keeps rising). The intercept is the smallest that puts every fitted point under the line. Slopes below are MiB of the whole process tree per MiB of file, unmargined:

| Reader | Intercept (MiB) | Breakpoints: density to slope | Fitted line beyond the last |
|---|---|---|---|
| csv | 36 | 0.0013 to 8.4, 0.0089 to 33.8, 0.0148 to 58.4, 0.0235 to 93.0, 0.0312 to 131.1 | 3.00 + 4098 d |
| html | 30 | 0.0108 to 14.9, 0.0363 to 39.1, 0.0464 to 42.7, 0.1213 to 113.6, 0.1604 to 132.9 | 14.99 + 813 d |
| md, txt | 50 | 0.0037 to 17.3, 0.0312 to 68.7, 0.0321 to 68.7, 0.0474 to 75.5, 0.0946 to 133.1, 0.1949 to 270.0 | 33.89 + 1211 d |
| json | 11 | 0.0 to 15.6, 0.0024 to 15.6, 0.0042 to 15.6, 0.0215 to 22.9, 0.0313 to 30.5, 0.0625 to 57.0, 0.0755 to 57.0, 0.0833 to 71.6, 0.1538 to 140.8 | 17.76 + 800.1 d |

The shapes behind the breakpoints, each at 1, 30 and (where it completes) 190 MiB:
- **csv.** `L` five-row groups of long quoted text cells with an embedded newline (density 0.0013); `A` id, title, quoted sentence, amount, date (0.0089); `M` six columns of short words and numbers (0.0148); `S` eight short columns (0.0235); `X` sixteen single-digit columns (0.0312). Held out: `H`, quoted note cells with embedded commas (0.0102). Mixed: long-cell rows for the first 40 % of the bytes, one-digit rows for the rest.
- **html.** `P` headings and paragraphs (0.0108); `Q` paragraphs with four `<b>` per forty words (0.0363); `L` link lists (0.0464); `X` spans and `<em>` (0.1213); `T` eight-column tables (0.1604). Held out `C`: cards with a heading, a link list, a table and a paragraph (0.0619). Mixed: paragraphs, then tables.
- **md.** `P` paragraphs (0.0037); `A` a generated document of headings, lists and code with a small table (0.0312); `N` one-sentence paragraphs (0.0321); `J` list items of one sentence (0.0474); `H` headings with a short paragraph (0.0946); `I` list items of one to three words (0.1949, killed at 30 MiB, so a lower bound). Held out: `C` front matter, code fences, quotes, lists (0.0310) and `G` paragraphs hard-wrapped at 30 columns (0.0379). Mixed: paragraphs, then short list items.
- **json.** `T` records of an id and a paragraph (0.0024); `V` arrays of twenty numbers (0.0042 with the bracket term); `A` records of an id, name, three tags, a body and a score (0.0215); `N` nested objects with a number array (0.0755); `K` four small key-value pairs per object (0.1538). Held out `G`: records with a name, five tags, a score, a flag and a sentence (0.0419). Mixed: records with a paragraph, then number arrays. The list shapes of the next section complete the set.

**Parent column.** Where lane admission charges the worker memory (`PARSE_LANES=on` with a measured heavy working set), the reservation uses the parent-only column, which is lower for csv and html:

| Reader | Intercept (MiB) | Breakpoints: density to slope |
|---|---|---|
| csv | 3 | 0.0013 to 4.3, 0.0089 to 29.4, 0.0148 to 37.3, 0.0235 to 79.5, 0.0312 to 90.9 |
| html | 11 | 0.0108 to 14.9, 0.0363 to 36.2, 0.0464 to 43.4, 0.1213 to 114.1, 0.1604 to 133.4 |

json's parent equals its tree. md and txt have no parent row: their parent fit is poor (r2 0.774, and the rows end at density 0.0946), the tree is an upper bound for them in lanes mode, so they are reserved on the tree in every mode. The refusal (below) always reads the tree.

## Binary readers
PDF, DOCX, PPTX and XLSX vary little with content, so each has one row, `max(floor, base + slope x size)` MiB, measured on the first record of a process (cold) with the file spooled. DOCX and PPTX cost 3.1 to 3.2 times as much cold as warm at 30 MiB (Docling and its models load once), PDF 2.2, XLSX 1.2, which is why the cold figure is used.

| Reader | Floor (MiB) | Base (MiB) | Slope (MiB per MiB) | Parent: floor, base, slope |
|---|---|---|---|---|
| pdf | 1084.9 | 736.2 | 6.324 | 170.9, 45.8, 3.052 |
| docx | 398.8 | 340.0 | 4.346 | 398.7, 340.0, 4.345 |
| pptx | 372.7 | 336.4 | 4.403 | 372.7, 336.2, 4.404 |
| xlsx | none | 123.9 | 35.547 | 93.5, 15.050 per MiB |

The floor is the cost of a text-dense one-MiB file of the type (a PDF with a text layer holds 1.1 GiB in its layout worker whatever its size). The same PDF read into memory instead of spooled costs `728.8 + 8.204 x size` MiB, about 440 MiB more at 190 MiB; a record that fell back to memory keeps the flat factor and is not shaped. A binary reader is admitted on this row and never refused on it.

## Margin and refusal
- **Reservation = 1.25 x the estimate.** No measured point, over 276 points across the four text readers (fit, held-out and mixed shapes, warm and cold), exceeded the margined line; the largest measured-to-estimate ratio was 1.07.
- **Before the download** (size known, at or above the spool threshold) the reservation is the reader's *median measured shape* (csv 0.0089, html 0.0108, md 0.0037, json 0.0215), so the queue is ordered sensibly. The densest shape would be 31 GB for a 190 MiB csv and serialise every download behind it. The shape is only needed before the parse: nothing parses until the record holds the shaped figure, where there is one (next bullet).
- **Where the shaped figure and the refusal apply.** Only to a spooled record this process parses itself, while a governor runs here: the handler then sends the reader and `spooled` with START_PARSING, and the density only for a text reader. A reader that opens the spool file (PDF, DOCX, PPTX, XLSX) gets no density and is reserved by its per-type row; a reader given the file's bytes (CSV, JSON, HTML, Markdown, `.txt`) has its density counted over the spool file before the parse. A record read through the parsing service (`USE_PARSING_SERVICE`), scanned for secrets, or a `.log`/`.cfg` the parse reads capped to its head and tail (`TEXT_LOG_MAX_BYTES`) gets none of these fields: at the parse its size-only figure from the download stage becomes the flat figure (`size x 4`), and it is never refused, so it can still be admitted and run out of memory. With no governor in the process nothing is reserved at all.
- **The scan** runs in a worker thread, in 4 MiB pieces, over the spool file before the parse reads it, and only while a governor runs in the process. For 190 MiB it took 0.05 to 0.35 s for csv, html and json, 0.25 s for ordinary Markdown, 0.4 s for Markdown of list lines (17 % of its bytes) and 0.7 s for the extreme of indented ordered lines (13 % of its bytes), a density that is refused anyway.
- **A scan that fails**, times out (10 s), meets text that is not valid UTF-8 or has no numpy (Markdown only) reserves the densest row and is never refused on it: a refusal needs a completed measurement.
- **Refusal.** When the *unmargined tree estimate plus the governor's idle baseline* is above a fraction of the memory limit, the record ends at once as a non-retryable failure, with a reason that names the file's size and the limit, instead of being admitted and killing the process. The limit is the cgroup `memory.max` (the host's total without one); the idle baseline is the lowest working set the governor has sampled. The margin is for admission only: a file whose true peak fits must not be refused for it.
  - **0.84 for csv and json.** The worst measured under-prediction was 1.07, and a record must leave 10 % of the limit free, so the line is 0.9 / 1.07.
  - **0.80 for md, txt and html.** Their dense shapes have no completing 190 MiB point to validate the slope against, and the nearest killed html shape (0.0363 tags per byte) sat only 4.7 % above the 0.9 line.
- **A reservation above half the budget is exclusive**: it waits until nothing else is reserved, and while it is held nothing else is admitted, even when the budget's limit (resampled from free memory) rises meanwhile. It holds its own figure, not the limit; the exclusivity is the budget's state until the reservation is released. Work with no reservation of its own (small records) is unchanged.

## Held-out and mixed shapes
Held-out shapes (never in a fit) and mixed-shape files (sparse first, dense for the rest) are inside the margined line for every reader. Worst measured-to-unmargined ratio: 1.07, for a held-out or mixed point. At 190 MiB:

| Outcome | Shapes (reader, density) |
|---|---|
| Completes, admitted | csv `L` 0.0013 (1617 MiB), csv `A` 0.0089 (5559), html `P` 0.0108 (2597), md `P` 0.0037 (2970), json `T` 0.0024 (1964), json `A` 0.0215 (4027), json `V` 0.0042 (2411), json mixed 0.0035 (1796) |
| Killed, refused (all of them, 0 kills) | csv 0.0148 / 0.0235 / 0.0312 / mixed 0.0333; html 0.0363 / 0.0619 (and, from their 30 MiB cost, 0.0464 / 0.1004 / 0.1213 / 0.1604, not run at 190 MiB); md 0.0310 / 0.0321 / 0.0379 / 0.0474 / 0.0946 / mixed 0.12 (md 0.0312 was killed at 190 MiB in an earlier run and 0.1953 at 30 MiB); json 0.0755 / 0.1538 |

Densities at which a 190 MiB file stops fitting 8 GiB, on the measured shapes: csv between 0.010 and 0.015 rows per byte, json between 0.04 and 0.07 colons per byte, md between 0.004 and 0.031, html between 0.011 and 0.036 tags per byte. A 190 MiB Markdown file of anything but long paragraphs cannot be parsed on an 8 GiB installation.

Markdown list markers, one file of 6 MiB parsed by `MarkdownItParser`, density, estimate and measured peak over the baseline (MiB):

| Line repeated | Density | Estimate | Measured |
|---|---|---|---|
| `- item text here` | 0.1765 | 1519 | 1528 |
| `* item text here`, `+ item text here` | 0.1765 | 1519 | 1528 |
| `1. item text here` | 0.1667 | 1439 | 1445 |
| `item text here` (no list) | 0.0667 | 644 | 359 |

## JSON lists
A JSON file of arrays has few or no colons, and its cost is not small: one block per element. Four shapes were measured (each wrapped as `{"items":[...]}`), one replicate, first record, at 1, 16 and 30 MiB; all completed:

| Shape | `[` per byte | 1 MiB | 16 MiB | 30 MiB | MiB per MiB |
|---|---|---|---|---|---|
| arrays of small arrays `[[1],...]` | 0.250 | 56 | 911 | 1708 | 57.0 |
| arrays of doubly nested arrays `[[[1]],...]` | 0.333 | 72 | 1146 | 2147 | 71.6 |
| arrays of short number arrays `[[1,2,3],...]` | 0.125 | 32 | 484 | 916 | 30.5 |
| arrays of short strings | 0 | 14 | 261 | 467 | 15.6 |

The density is `(colons + w x '[') / bytes`. The fit sweeps `w` and measures the r2 of cost slope against density over the five original fit shapes together with these four:

| w | 0 | 0.25 | 0.5 | 1 | 2 |
|---|---|---|---|---|---|
| r2, original five | 0.964 | 0.962 | 0.958 | 0.947 | 0.908 |
| r2, original five and the four lists | 0.660 | **0.960** | 0.731 | 0.350 | 0.164 |

`w = 0.25`. Every new cell and every held-out and mixed JSON cell is inside the estimate (new cells 0.52 to 0.999 of it), and the five original shapes stay inside (up to 0.997). The sparse end of the table rose from 13.4 to 15.6 MiB per MiB because the short-string shape costs that much with no colons and no brackets.

## Known false refusals
The refusal line errs to the safe side, so a few files that complete are refused at 190 MiB on an 8 GiB limit. Two are measured:
- a CSV of four columns with quoted, comma-containing text notes (density 0.0102, a held-out shape): it completed at 6080 MiB, its estimate is 7487 MiB;
- a JSON of records with a name, five tags, a score, a flag and a sentence (density 0.0419, a held-out shape): it completed at 6406 MiB, its estimate is 7517 MiB.

A file whose true peak lies between about 5.7 GiB (the limit over the margin) and the refusal line cannot be told from the killed ones by any predictor built on this density. With a 16 GiB limit both are admitted.

## Not measured
- Readers not in the table stay on the flat figure and are shown as `unshaped` in `/health` (`record_memory.estimates`): code, logs, TSV, MDX, YAML, and any record read through the parsing service or scanned for secrets (this process then holds only the bytes).
- Not run: 190 MiB for the other html shapes (inferred from their 30 MiB cost), PDF, DOCX, PPTX at 190 MiB with their own text-dense content, XLSX above 30 MiB, sizes between 30 and 190 MiB, a different CPU count, real (not generated) corpora, JSON lists at 190 MiB, replicates beyond 1 MiB, lane and thread modes beyond two shapes per reader at 30 MiB (default mode was an upper bound for lanes, within 1 %, and within 6 % of threads).
- CSV with one huge row, Markdown with tables of many columns, HTML with inline scripts and styles, JSON arrays of arrays of objects: each shape drives cost in a way the density only partly sees.
- Text that is not UTF-8 is not scanned (dense row, never refused).
- Feedback is not built: an estimate that proves too low is not raised from what a finished record used, and a record in flight when the process was killed is not charged to the largest reservation. Both are planned.

## Re-measuring
The bench is `backend/python/tests/perf/parse_bench/` (its README describes the harness). To measure a shape:
1. Make the file. The shapes above that are not in `one_file.py` are generated by `shape_files.py` (the JSON list shapes and the Markdown list-marker files), `python -m tests.perf.parse_bench.shape_files KIND SIZE_MIB OUT`. `one_file.py gen --type csv|html|json|txt` makes the base shapes. Every other shape is described above precisely enough to regenerate: pick the text, the unit that repeats and the density it gives.
2. Run it in a scope with the limits of "Method": `python -m tests.perf.parse_bench.spool_matrix` (or `scope_run` around `one_file run --type T --file F --copies 1`) from `backend/python`, with the host quiet (CPU and memory below 70 %). `spool_sampler` reads the tree's anon and `memory.peak`.
3. Count the density with `shape_scan.scan_file(path, reader)` and compare the tree peak with `shape_estimate.estimate(reader, size, density)`: the measured value must be at or below the unmargined estimate (and always below the reservation).
4. A new shape that exceeds its row, a parser change for a reader in the table, or a change to which routes read the spool file means the row is measured again: `test_shape_estimate.py` pins the readers, and a failing pin is the trigger.

## Parse pod
A parse pod (`PIPESHUB_ROLE=parsing`) runs the parsing service, the Docling service (its models are in its own process) and a parse-pool worker in one cgroup. The memory guard in front of the parse (`resource_governor/pod_memory.py`, `parsing.py`) answers whether one more PDF or Office file fits in that cgroup before it runs. Every figure here is the governor probe's unit (`memory.current` minus all page cache, `probe.py`), from a Linux container (1.5 CPUs, `OMP_NUM_THREADS=2`, docling 2.142.1, arm64) running the real Docling service app and the real parsing registry, governor and parse pool; a 100 ms thread read the probe during each parse. Not measured: x86, the OCR (VLM) path, vector-heavy or 600 dpi scans, two Docling parses at once, `PARSE_LANES=on`. A figure that changes needs a new measurement: `test_pod_footprint.py` pins this table to the code.

| Quantity | Figure |
|---|---|
| Docling PDF intercept (MiB) | 540 |
| Docling PDF slope (MiB per MiB of file) | 10 |
| Docling models (MiB), added while Docling is down or has not loaded them | 1024 |
| Pool PDF intercept (MiB), a PDF over the page limit | 870 |
| Pool PDF slope (MiB per MiB of file) | 6.324 |
| Fallback after Docling fails, intercept (MiB), one measurement | 940 |
| Pod base (MiB), the NeverFits floor | 1024 |
| Highest settled reading (MiB) | 1589 |
| Highest in-parse reading of any measured parse (MiB) | 2618 |
| Headroom floor (MiB) | 256 |
| Headroom (percent of the limit) | 5 |
| Documented minimum limit (GiB) | 3 |

What was read (MiB; the probe's working set): parsing process built and Docling loaded, nothing parsed 1118 to 1158; after a 10-page or a 30-page text PDF through Docling 1344 and 1349 to 1489, peak during a 30-page PDF with images 1545 and during a 30-page text PDF 1653; a 49-page text PDF of 166 KB through the parse pool peaks at 2181 (the worker stays 60 s, 603 to 845 RSS); a pool parse and a Docling parse together peak at 2498 (+1111 over the settled 1387); 60 s after the last pool job the reading is back to 1349 to 1442; a DOCX converted in the parsing process added about 140 and stayed; in the recycled worker (below) it adds 440 to 456 while the worker lives and nothing after it exits.

**Footprint of a parse** (above what the pod already holds): a PDF is priced by the parser the request resolves to (`SmartPDFParser.pdf_route`), from the page count that parse routes on: the parser's one look at the file (`SmartPDFParser.look`, pdfplumber's count; unknown when pdfplumber cannot open it) is taken before admission and carried to the parse, so no second counter can price a different parser than the one that runs. the explicit `docling` provider sends every text PDF to Docling in page batches, and `ENABLE_PDFPLUMBER_PROCESSOR=true` sends every one on the default provider to PdfPlumber. On the default provider, a PDF of up to `PDF_DOCLING_MAX_PAGES` pages (or an unknown count) is priced `540 + 10 x size` MiB, Docling's own growth, because Docling is the lightest path and the one it takes. A longer PDF goes to the parse pool and is priced `870 + 6.324 x size` MiB (the pool worker measured +794 in-parse (166 KB) and +774 to +858 after the parse (69 KB and 44 KB, one worker reused), so the intercept is at or above every reading; the slope is the PDF row's). The PdfPlumber fallback that runs when Docling cannot serve a short PDF (a Docling error, or Docling unavailable) is **priced when it starts**: `SmartPDFParser` asks the guard for `940 + 6.324 x size` MiB (`fallback_pdf_bytes`; one measurement) above what is resident then. If the pod holds only this parse, reclaim gives back what it can and the fallback is admitted against the 160 MiB idle headroom; if it still does not fit, the fallback **runs anyway** as it did before the guard existed (a text PDF is never sent to OCR because of memory, and a 429 would come back on every retry, since Docling's memory stays), and its bytes stay on the ticket so a second parse waits beside it. If other parses are in flight it is a 429 `pod_memory` (waiting may help). The occupied figure is the one `admit` uses, less the ticket's own share. Measured (the real parsing registry, governor and parse pool beside the real Docling service, 2560 MiB cgroup, `recycle_docx_then_long_pdf_and_fallback_2560.txt` in the programme's measurement notes): Docling's memory is **not released** before the fallback starts (313 MiB over idle after its 30-page parse), and the pool parse then grew the pod by +936 MiB over that reading, so the two add (sum, not max). One run, one 42 KB PDF.

**The rule.** `occupied = max(used, settled + tickets)` while `settled` (the reading taken when nothing was running) is under 60 s old and from the same generation; otherwise `used + tickets`, which never under-counts. A generation ends at every release, at the start and end of a parse with no ticket, and when the Docling service restarts (a new start id; a failed or timed-out health read has none and is not a restart) or its models change. Docling down or without its models adds 1024 MiB. A parse is admitted if `occupied + footprint + headroom <= limit`. Before it is refused the pod gives back idle parse workers and reads again; a give-back that does not finish in its bound (a worker still shutting down) is a 429, since it may still free the room, and it is not cancelled: later decisions wait for that same give-back until the worker has exited; if it finished and nothing else runs, waiting frees nothing and one parse is admitted against 160 MiB instead of the full headroom. The 160 MiB is page cache the probe does not count (`cg_file` read 160 to 168 MiB in every 2560 MiB run): slack for the kernel, not room for a price that is too low, so the pool intercept is set at or above every measured growth.
- **Full** (429, `reason: pod_memory`, `Retry-After`): another parse holds memory, or memory is about to be given back. Counted as saturation.
- **Never fits** (422 `POD_MEMORY_TOO_SMALL`, final for the record). One rule, from one price: the price admission uses. It applies when nothing is running (no ticket, no parse without one), Docling is ready, idle parse workers were given back and the pod was read again, the price rests on a measurement (the PDF is not one the look sends to OCR, unless OCR then declines and its text route runs, and the file is no larger than the sizes its row was measured at: Docling 22.9 MiB, pool 0.2 MiB, DOCX and PPTX 30 MiB; XLSX has no pod measurement), and `pod base + price + 160 MiB > limit`, where the pod base is the lowest reading a freshly started pod showed (1024 MiB), never a reading taken after leftovers. So a freshly started pod of the same limit refuses the same file, and every pod of one limit answers it alike; the answer names the limit the file needs, at least the documented minimum. A pod of 2560 MiB never gets it for a measured file (a 157 KB PDF of 30 pages needs 1024 + 542 + 160 = 1726 MiB, a long one 1024 + 871 + 160 = 2055 MiB); a pod under about 1.7 GiB never fits a PDF of 30 pages or fewer.
- **A pod that runs nothing and cannot fit the price now, but a fresh pod could.** The answer is never a 429 that cannot clear and never a false 422. A price that is an extrapolation (a file above the measured sizes, any XLSX) is admitted at once when the pod is alone after reclaim (`parse.admitted_unpriced`, as before the guard existed); with other parses in flight it waits (429). A measured price waits five minutes of refusals (the run restarts after a 30-minute gap or a Docling restart; a file parsed in between does not restart it, so the wait is paid once per pod, not once per file), then the file is admitted with the flag `persistently_full` in `/health` and an ERROR line (`parse.memory_persistently_full`): the pod holds leftovers (Docling's own residue, 1349 to 1489 MiB measured after PDF conversions) and needs a restart or a larger limit; the flag clears when the pod admits normally again. A request that has been refused for a minute and keeps coming back keeps its place in line: other newcomers get a 429 until it is admitted (for at most ten minutes), so a file that only fits when the pod is alone is not starved by another caller's steady stream. If Docling does not report its models loaded for ten minutes on a pod whose reading is at least the base, the reading is taken as the truth (`docling_models_unreported`). A Docling that reports a conversion in flight for ten minutes while nothing of ours runs is flagged `docling_stuck` and stops holding the pod busy.
- **Observe mode** (every role but parsing, or `POD_MEMORY_GUARD=observe`) only reads memory: no reclaim, no call to Docling; it prices the same route from the parser's look, which the parse then reuses (the work base does, taken earlier); it counts what it would have refused (`would_refuse`).
- **Whether an idle pod admits a PDF** depends on what it already holds. DOCX, PPTX, Markdown, HTML and OCR text convert in a worker process that exits when idle and when the guard asks (`LOCAL_DOCLING_RECYCLED`, set by the parsing role), so the parsing process never imports `docling` for them and the memory comes back: at 2560 MiB the idle reading was 1140, 1599 with the DOCX worker alive (the parsing process held 336 MiB RSS), 1149 after the guard's reclaim, and a 49-page PDF was then admitted (settled 1149). The worker itself costs 440 to 456 MiB while it lives: DOCX and PPTX are priced at least 460 MiB in their ticket (the parse route marks that request, `mark_worker_priced`), and a conversion that holds no ticket for it (Markdown, HTML, OCR text, and DOC, ODT, RTF, PPT and the OOXML package kinds, which the same local converter reads) asks the guard for 460 MiB when it starts the worker (429 if other parses run; if the pod holds only this parse it goes on).

**Sizing, from a run at that size.** The corpus (DOCX first, then a 166 KB 49-page PDF, a 31-page, a 30-page and a mixed text and image PDF, then the pairs text49b + mixed and text49b + a second 49-page PDF, two parses in flight each) ran in a **3 GiB container** with the DOCX conversion worker recycled (`corpus_3g_recycled.txt` in the programme's measurement notes): every parse was answered, `oom_kill` stayed 0, the highest in-parse reading was 2618 MiB (the pair of pool parses, one after the other in the pool's single worker, the guard not in front; the DOCX worker had exited by then, and with it alive beside a pool parse the reading was 2390 MiB), the highest reading after a parse 2412 MiB. No fallback ran in that container (it ran at 2560 MiB: 2299 MiB after the fallback, 1469 + 936 by arithmetic at the start of the fallback). 2618 + 256 MiB of headroom is 2874 MiB, which leaves 198 MiB under 3072 MiB: **3 GiB is the documented minimum for the measured corpus.** The run stopped before its last repeat of the 30-page PDF (the owner's stack needed the VM). At 2560 MiB one parse at a time ran without a kill (the reading after the last parse was 2274 MiB), and the guard admits it while idle (up to the boundary above), but it has no room for a second parse or for the fallback. The figures were measured on arm64 with synthetic text PDFs of 15 to 166 KB; they are re-run on x86 before they are called measured there. Docling's own residue after PDF conversions (1349 to 1489 MiB) is what stays in the settled reading; a pod that stays full with nothing running for five minutes admits the measured file it was refusing (422 is only for a file a fresh pod of that limit cannot hold) and `/health` `pod_memory.persistently_full` says so. The chart's request is 2Gi (the warm settled reading is 1.1 to 1.6 GiB) and its limit 8Gi.

**Recycled conversion worker.** The worker is a spawned process that imports the application and docling (567 MiB RSS), so a DOCX that converts in 0.06 s costs a cold start of 4 to 12 s (7.1 s in the 3 GiB container) once per gap of 60 s and once per reclaim; at a 2560 MiB limit every long-PDF admission with the worker alive reclaims it (1599 + 871 + 256 > 2560), at 3 GiB it does not (2726). A request that is cancelled or runs out of time while its conversion runs stops the worker with it, so the ticket and the permit are released against memory that is free; a conversion still queued behind it is dropped. The setting reaches every caller of `DoclingProcessor.parse_document` in the parsing service (DOCX, PPTX, Markdown, HTML, OCR text), not the Docling service, whose conversions stay in its own process; with `PARSE_LANES=on` the lane path decides instead.

**Modes.** `POD_MEMORY_GUARD=enforce|observe|off`. The default enforces on a parsing-role pod whose probe reads a cgroup limit and runs one worker of each service; everywhere else it observes (it logs `parse.would_refuse_memory` and refuses nothing). `POD_MEMORY_HEADROOM_FRACTION` and `POD_MEMORY_HEADROOM_MIB` set the headroom. The scanned-PDF (OCR) path is unmeasured: a PDF the parser's look sends to OCR (`PdfLook.needs_ocr`, carried to `admit` as `needs_ocr`) is priced by its text route, but admission does not treat that price as measured, since OCR may run instead. So it follows the extrapolation rule: admitted at once when the pod is alone after reclaim, a 429 beside other parses, never a 422 `POD_MEMORY_TOO_SMALL`. When OCR then declines (no model that can read images is set up, or the org's AI mode is private) and `SmartPDFParser` reads the text layer instead, it asks the guard first (`request_text_route_price`, `PodMemoryGuard.price_text_route`): the same price is decided again, measured when its row says so, with the ticket's bytes left out of that decision only (they stay on the ledger until the answer, so an admission already waiting does not take them; refused, the ticket gives them back), so the text route gets a text PDF's answer: a 429 on a pod that cannot hold it now, a 422 `POD_MEMORY_TOO_SMALL` when a fresh pod of that limit never could. OCR itself runs after the guard has admitted the file and counts idle workers' memory as available on its own.
