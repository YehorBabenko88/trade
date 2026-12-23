# Vendored browser libraries

Served by Terminan from `/static/vendor/...` so the UI works offline on the
LAN (no CDN). Loaded lazily, only when the 3D view is opened.

## three.js 0.188.0 (MIT, see `three/LICENSE`)

Source: npm package `three@0.188.0`,
`https://registry.npmjs.org/three/-/three-0.188.0.tgz`
(npm integrity `sha512-GaivmqgAanchd5Jcw3qV2BY6HwWjkJsYDIuG7MHFNAiVFqrJJjgUtZR+wfCNNIfoWb7pFGcI5nywzfeyvCamYg==`,
tarball sha256 `6a831e501974e52888e996ef7f02dd6e4d964e469717f3171249a14049d8b8d9`).

Files copied unmodified from the tarball:

| file | from | sha256 |
|---|---|---|
| `three/three.module.js` | `package/build/three.module.js` | `39285d39d35cc2200d6f702a4ecdd72289ee905fdc47efee823b3b254221e25d` |
| `three/three.core.js` | `package/build/three.core.js` | `d1b39908842386771ba74ea324af1e0e9778f9c3667a95fb2e4bef07038519a7` |
| `three/OrbitControls.js` | `package/examples/jsm/controls/OrbitControls.js` | `8801a6fbfe0775849c8f2abb0708c102517168520a777ee91c7770d8fa03de01` |
| `three/LICENSE` | `package/LICENSE` | `8b378ebe60e2fe500158cb0ac71cb5e8b7d92953c2abcc63a0eb90499653b5bc` |

`OrbitControls.js` imports the bare specifier `three`; `index.html` maps it
to `/static/vendor/three/three.module.js` with an import map. The test
`tests/test_geometry_view.py` checks these hashes.

To upgrade: download the new tarball from registry.npmjs.org, compare its
`dist.integrity`, copy the same four files and update this table.
