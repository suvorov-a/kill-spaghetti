---
type: llm
focus: trace
weight: 1
---

plan.json keeps all six non-reroute nodes of ApplyBoost.t3d (the function entry, Branch, Play Boost Fx, Update Boost Level, Control Booster, Finish Effect): it only repositions them (moves, by NodeGuid) and deletes none; the only nodes it removes are the two old reroute nodes (in unknots), and the only nodes it adds are the argument getters (in copies)
