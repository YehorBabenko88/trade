# Windows dependency candidate — receivers only — NOT ADMITTED

Successor candidate for `integration/windows-candidate/` (which stays unchanged as
historical provenance). Its inputs are only the four receiving modules; the donor
manifests `strattester/pyproject.toml` and `meta_analyse/requirements.lock` are no
longer inputs (`donor_inputs: []` in `input-provenance.json`).

Inputs (SHA256 in `input-provenance.json`):
- `bybit-cluster-grid/requirements.txt` + constraints derived from Grid `pyproject.toml`
  (`grid-pyproject-constraints.txt`; `math-sdk` is the local Math wheel, not on the index);
- `math/scripts/book-ingestion-requirements.txt` (Math `math-sdk` itself is dependency-free);
- `uni-runtime.in`: the third-party imports of `unified_system/*` and `scheduler_components/*`
  (cryptography, httpx, jsonschema, psutil, tzdata), previously satisfied only through donor
  manifests or not at all;
- Terminan: standard library only (no input).

Compared with the historical candidate, dropped: PySide6/shiboken6 (Meta desktop, superseded
by the Terminan HTML UI), torch/sympy/networkx/mpmath/fsspec/filelock/jinja2/markupsafe/numpy
(Strattester torch research; OWNER_DECISION, not adopted by Math), requests/urllib3/
charset-normalizer (no receiver imports requests), pynacl/colorama/setuptools, and test-only
pytest/hypothesis and their deps. Added: cryptography, jsonschema (+referencing, rpds-py,
jsonschema-specifications). The optional Grid ML profile (`requirements-ml.txt`: numpy, scipy,
scikit-learn, xgboost, lightgbm for `grid/ml_boost_backend.py`) is out of scope here, as before.

Same status as before: no native Windows install, no `pip check`, no import test, no
admission. RELEASE HOLD applies; this is review input only.
