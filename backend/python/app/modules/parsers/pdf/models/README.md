# pp_doclayout_s.onnx

Page gate for the pdfplumber PDF parser's layout model (see `../table_detector.py`):
a small layout detector that decides which pages are worth sending to heron.

- Source: [PaddlePaddle/PP-DocLayout-S](https://huggingface.co/PaddlePaddle/PP-DocLayout-S),
  revision `8ac289e66575bb9bba6e15c53719d8b15cc9b3b2`.
- License: Apache-2.0 (as declared by the model card).
- Converted from the Paddle inference model to ONNX with `paddle2onnx`; inputs are
  `image` (1×3×480×480, ImageNet-normalised RGB) and `scale_factor`.
- SHA-256: `e3f62a17e6d5a3e8334e979001a69bdc3c79bc45a55c0d6a98f33e657903b327`

# Docling PDF models (in the image, not in this folder)

`/opt/pipeshub/docling-models` holds the two models Docling's PDF pipeline loads. They are downloaded at image
build time at the commits pinned in `../docling_models.py`, checked against the sizes and SHA-256 listed there, and
shipped with the full licence texts (`LICENSES/`) and a `NOTICE`.

- [docling-project/docling-layout-heron](https://huggingface.co/docling-project/docling-layout-heron), revision
  `8f39ad3c0b4c58e9c2d2c84a38465abf757272d8`. License: Apache-2.0.
- [docling-project/docling-models](https://huggingface.co/docling-project/docling-models), tag `v2.3.0`, revision
  `fc0f2d45e2218ea24bce5045f58a389aed16dc23` (TableFormer, `model_artifacts/tableformer/{accurate,fast}`).
  License: CDLA-Permissive-2.0.
