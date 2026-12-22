# trade

One repository for the four modules of the trading system. Each module keeps its
own folder, its own packaging and tests, and its full Git history.

| Folder | Module | Former repository | Role |
|---|---|---|---|
| `uni/` | UNI (unified-system) | YehorBabenko88/unified-system | infrastructure, lifecycle, installer, supervisor |
| `grid/` | Grid | YehorBabenko88/bybit-cluster-grid | market data, storage, cluster; serves `/market/v1` |
| `math/` | Math | YehorBabenko88/math | all computation, strategies, backtest, paper execution; Math service HTTP API; `math-sdk` wheel |
| `terminan/` | Terminan | YehorBabenko88/Terminan | UI only; reaches Math only through the Math service API and Grid only through `/market/v1` |

The former repositories are kept read-only for reference. Development happens here.

## Running on several PCs

[docs/CLUSTER.md](docs/CLUSTER.md) (in Russian) covers the multi-PC setup:
- one coordinator PC and any number of worker PCs, managed over SSH with `uni/scripts/cluster.py` (`check`, `deploy`, `start`, `status`, `stop`);
- downloads, live collection and Math jobs are distributed by each PC's measured capacity;
- Terminan is reachable from every PC with an access token and shows the whole cluster.

## History

Each module was imported with a subtree merge whose second parent is the former
repository's `main`. Every commit of the four former repositories keeps its SHA
inside this repository, so a commit pinned anywhere (CI, evidence, manifests) can
still be checked out from here:

```bash
git log --oneline -- grid/            # history of one module
git show 212afc37:README.md           # a former Grid commit, paths at its own root
```

Import commits (all four trees are byte-identical to the former mains):

| Module | Former main |
|---|---|
| uni | `e0fe2cc2` |
| grid | `212afc37` |
| math | `4b488ceb` |
| terminan | `49d56f98` |

## Links between modules

Inside this repository the modules use each other from the same commit:

- Grid builds the `math-sdk` wheel from `math/` and uses `uni/` as `UNIFIED_SOURCE_ROOT`.
- Terminan's tests install Math from `math/` and Grid from `grid/`; the paper-source
  parity check compares against `math/` of the same commit.
- Pinned qualification checkouts of a former commit that is in a module's imported
  history now read that commit from this repository. Pins to commits that never
  reached a former `main` still read the (public) former repository.

## Working on a module

Run a module's commands from its folder, as before:

```bash
cd grid && python -m pytest -q
```

```bash
cd math && npm ci --ignore-scripts && node --test tests/*.test.mjs
```

```bash
cd terminan && python -m unittest discover -s tests
```

```bash
cd uni && python scripts/ci_unittest.py
```

Git reads paths from the repository root. Code that reads a committed file uses
`git show HEAD:./<path>`, which resolves from the current folder and works both
here and in a standalone checkout.

## CI

GitHub runs workflows only from the root `.github/workflows`. Each module's
workflows are there as `<module>-<name>.yml`, named `<module>: <name>`. They run
with `working-directory: <module>` and the environment variable
`MODULE_WORKSPACE` (`$GITHUB_WORKSPACE/<module>`). Path filters a workflow had keep
their meaning inside its module folder; a workflow without filters still runs on
every change.

## Real-machine smoke

`uni/scripts/real_machine_smoke.py --grid-src` accepts the `grid/` folder of this
repository; the Grid application is exported from that folder's tree only.
