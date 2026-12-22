# Offline research port

This additive `codex/math-donor-research-20261213` candidate starts at
`2b6ba5b07d99aacbc3a96bf7198d7b7b644e632c`. It does not integrate Claude's
separate Strattester, market-data or Meta candidates.

`math_research.alphafold_training` owns offline continuous-return baseline
comparison, purged splits, walk-forward evaluation and independent calibration
checks. Its exploratory turnover arithmetic is not a portfolio simulator.
`math_research.mwi_offline` contains an experimental synthetic three-class model,
disjoint temperature calibration, permutation controls and block intervals.
`math_research.oracles` contains independent numerical, temporal and provenance
reference checks. Local digest verification is not source authentication.

```python
from math_research.alphafold_training.baselines import MeanReturnBaseline
baseline = MeanReturnBaseline().fit([[0.], [1.]], [.01, .03])
assert baseline.predict([[2.]]) == [.02]

from math_research.mwi_offline.synthetic_evaluation import evaluate_synthetic
report = evaluate_synthetic(seed=20261112, n=6000)
assert report['execution_authority'] is False
```

The core modules use the standard library. NumPy and CPU PyTorch reference
oracles are optional: install `math-sdk[research-oracles]` to run them. No GPU,
exchange client, market-data writer, job service, protected admission, database
or live execution is provided by this package.

`provenance.json` binds each source/test file to donor repo, branch, full commit
and blob, lists adaptations and target SHA256. Unchanged donor tests retain
their exact bytes. The test-only conftest maps historical import names into
Math; the calibration producer-side import uses existing
`financial_structure.calibrated_scores_review(scale_multiplier=1.)`, a real
canonical counterpart. This comparison does not execute donor gaussian_scores.

`triage-codex-research.tsv` covers all 83 flagged paths from archive
`3cafa1a697a9b5425d581eb00684a886440a739e`. PORT rows have actual target files.
OWNER_DECISION preserves explicit cross-owner or experimental-contract work;
it is never equivalent to implementation or retirement approval. Only pinned
donor versions were ported; all historical variants are not claimed equivalent.

Run the full suites with Python 3.13 and the repository's locked Node packages:

```powershell
$env:PYTHONPATH = 'python'
python -m pytest -q
node --test 'tests/*.test.mjs'
```

Full PRE/POST, original-test hash verification, parent inverse and installed
wheel evidence are recorded in the accompanying implementation report.
RELEASE HOLD / RETIRE_APPROVED=0. No merge, deployment or deletion is authorized.
