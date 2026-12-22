# r82 package compatibility disposition (review, not release approval)

Baseline: main 5553d21fd7fecb9427af0571178c352db11d1cfc; candidate 7b3697dc0a007a9ef5c783f5446abf1b4522c0c3.

| Public contract | main | candidate | disposition |
|---|---|---|---|
| Distribution name | unified-math-kernels | math-sdk | incompatible metadata lookup; no alias claimed |
| Version | 0.1.0 | 0.1.1.dev41 | distinct distributions, not drop-in |
| Requires-Python | >=3.11 | >=3.13,<3.14 | 3.11/3.12 install compatibility unproven and currently refused |
| Canonical kernel imports | six py-modules | those module names retained | callable presence is not numerical parity |
| Cross-module consumers | direct wheel imports | still undergoing API migration | move consumers to X's authenticated versioned provider; no second kernel or shared venv |

Existing independent witness: unified-system#117 comment 7745198567 (32 callable names retained, Terminan metadata lookup fails) and 7746075197 (3.11 main install accepted, candidate rejected). Claude math#143 comment 7747174769 qualifies the joint worker on Python 3.13, not older interpreters.

Keep current metadata unchanged until owner/X disposition. Do not silently relax the Python floor or publish a second kernel distribution. API-only consumers may use their own supported interpreter independently of the Math service. Existing direct Python callers need explicit migration or a separately qualified compatibility policy before retiring main; 3.11/3.12 support is not thereby proved. Legacy workflows and package-identity assertions must not be copied as if they were candidate acceptance. Preserve pinned historical byte-profile scripts/tests as historical evidence, not a proof of current semantic parity. J/F coordinate replacement workflow selection with original test IDs and no skipped gates.

Installed scientific bundle evidence command, from the candidate's isolated installed interpreter outside checkout:

    python -I /absolute/source/scripts/verify-scientific-wheel.py /absolute/source EXACT_HEAD

The receipt verifies installed RECORD, exact Git bytes and module origin, not physical runtime, authentication, or the remaining main behavioral parity. Run on Linux and Windows with the exact admitted wheel and source ref; retain receipt and wheel digest. Then execute original timed/joint cases and remaining parity tests without source shadowing.
