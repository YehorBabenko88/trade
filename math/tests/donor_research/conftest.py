"""Import migration harness for exact-byte historical donor tests.

Only tests receive legacy import aliases; none are installed with the SDK.
Calibration's old gaussian_scores import is deliberately bound to the existing
canonical Math scorer, not a copied producer or a fabricated oracle.
"""
import functools
import importlib
import importlib.util
import pathlib
import sys
import types

if importlib.util.find_spec('math_research') is not None:
    import math_research
    sys.modules['research'] = math_research
    for package in ('alphafold_training', 'oracles', 'mwi_offline'):
        actual = importlib.import_module('math_research.'+package)
        prefix = 'mwi_offline' if package == 'mwi_offline' else 'research.'+package
        sys.modules[prefix] = actual
        for path in pathlib.Path(actual.__file__).parent.glob('*.py'):
            if path.stem == '__init__':
                continue
            # Optional numerical modules are loaded only by their tests.
            if package == 'oracles' and path.stem == 'independent_numpy_oracles':
                continue
            module = importlib.import_module('math_research.'+package+'.'+path.stem)
            sys.modules[prefix+'.'+path.stem] = module
            if package == 'oracles':
                sys.modules['research.'+path.stem] = module
    from financial_structure import calibrated_scores_review
    producer = types.ModuleType('strattester.research.financial_evaluation')
    producer.gaussian_scores = functools.partial(calibrated_scores_review,scale_multiplier=1.)
    for name in ('strattester', 'strattester.research'):
        namespace = types.ModuleType(name)
        namespace.__path__ = []
        sys.modules[name] = namespace
    sys.modules[producer.__name__] = producer
