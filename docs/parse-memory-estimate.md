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
