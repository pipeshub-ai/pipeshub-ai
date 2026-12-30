"""OCR behind one contract: any backend's ``OcrResult`` is written as a hidden text layer into a derived PDF.

``result`` is the contract, ``provider`` the backend interface, ``selection`` picks a backend from the AI mode,
``detector`` and ``preflight`` decide which pages are read, and ``text_layer`` writes the layer with OCRmyPDF.
``pipeline.add_text_layer`` ties them together.
"""
