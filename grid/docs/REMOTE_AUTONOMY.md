# Remote autonomy target

After one local Administrator/UAC installation, normal operation requires no physical access.

Coordinator responsibilities:
- discover/reconcile Bybit universe
- assign symbols
- receive node telemetry
- issue allow-listed commands
- coordinate strategy jobs
- coordinate release channels
- expose Telegram control

Worker responsibilities:
- keep collecting when coordinator/GitHub is temporarily unavailable
- report health on heartbeat
- apply assignment diffs without restart
- execute structured commands
- run simulations at lower priority than collection
- reject work under resource pressure
- self-restart under OS supervision

Release safety:
1. build immutable release bundle
2. compile/test in CI
3. publish checksum
4. canary node download
5. checksum and local preflight
6. activate and restart
7. heartbeat health window
8. stable rollout or automatic rollback

Never use live git checkout as the production runtime. Never expose a generic remote shell through Telegram.

Workers authenticate only with their own per-node credential (one-time enrollment token via `/enroll`, or `POST /nodes/{node_id}/credential` with the administrative token, used by `uni/scripts/cluster.py`). CONTROL stores only the credential's hash, bound to the node id. `GRID_SHARED_TOKEN` stays on CONTROL and is refused on worker endpoints (audit H1). Terminan uses `GRID_READ_TOKEN` for reads and `GRID_OPERATOR_TOKEN` for exactly its buttons: `/fleet/pause`, `/fleet/resume`, `/nodes/{id}/commands` with `pause`/`resume`/`restart`, `POST /compute/jobs`, `/compute/jobs/{id}/cancel` and `POST /control/runtime-policy`.
