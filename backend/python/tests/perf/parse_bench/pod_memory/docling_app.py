import logging
import os
from unittest.mock import MagicMock

import uvicorn

import app.utils.runtime_threads
from app.services.docling.docling_service import (
    DoclingService,
    app,
    set_docling_service,
)

svc=DoclingService(config_service=MagicMock(), logger=logging.getLogger("dw"))
set_docling_service(svc)
if os.environ.get("PRE")=="1":
    from app.modules.parsers.pdf.docling_processor import warm_up_pdf_models

    warm_up_pdf_models()  # what DOCLING_PRELOAD_MODELS does, so /health says models_loaded
if __name__=="__main__":
    uvicorn.run(app, host="127.0.0.1", port=8081, log_level="warning")
