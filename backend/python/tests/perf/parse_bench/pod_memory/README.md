# Parse pod memory bench

Measures what a parse pod holds, in the governor probe's unit, while it parses (`docs/parse-memory-estimate.md`, "Parse pod").
`gen_corpus.py OUT` and `gen_mixed.py OUT` write the seeded corpus (text PDFs of 10, 30, 31, 49 and 49 x 14 paragraphs
pages, a mixed text+image PDF, a DOCX, an XLSX); `run_container.sh` runs it in one container beside the real Docling
service app. Not run in CI (it needs the models and a container): re-run it on x86 before the doc's table is called
measured there, and when a row of `pod_footprint.py` changes; `test_pod_footprint.py` pins the table to the doc.
