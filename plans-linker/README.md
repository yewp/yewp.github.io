# Standard Plans Linker

Builds one linked PDF from the contract plans, the special provisions and the Standard Plans book, for Acrobat on a phone or tablet.
It runs entirely in the browser: the PDFs are read on the device and never uploaded.

**Open it:** https://yewp.github.io/plans-linker/

- **Samsung / Android:** open the link in Chrome and tap **Install as an app** at the bottom of the page (or ⋮ › Add to home screen › Install).
- **iPad / iPhone:** open the link in Safari, tap Share › Add to Home Screen.

Open it once with internet so it can save the PDF engine (about 39 MB); after that it also works offline.

The PDF engine is [Pyodide](https://pyodide.org) with [PyMuPDF](https://pymupdf.readthedocs.io) (AGPL-3.0) and [Tesseract](https://github.com/tesseract-ocr/tesseract) for reading scanned sheets, loaded from the jsDelivr CDN.
